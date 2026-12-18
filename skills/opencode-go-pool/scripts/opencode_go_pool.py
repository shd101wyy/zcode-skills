#!/usr/bin/env python3
"""Manage ZCode subagent profiles for the OpenCode Go provider pool.

Every model that is enabled on at least one OpenCode Go provider in
~/.zcode/v2/provider_config.json gets one user-scope agent profile per
provider that offers it, in ~/.zcode/agents (oc-go-<model>-1.md,
oc-go-<model>-2.md, ...). The Agent tool has no per-call model parameter,
so these profiles are how a subagent gets pinned to a specific model on a
specific OpenCode Go account.

`sync` (re)builds the profiles: plain `sync` covers every enabled model,
`sync --model X` only X. `next` picks profiles for one model, by default
the account with the most allowance left across the rolling / weekly /
monthly usage windows, with accounts that are about as full taking turns
(`--by rr` is plain round-robin). `usage` shows each
account's windows. Slots, cursors and settings live in
~/.zcode/cli/opencode-go-pool/state.json; every command holds a lock next
to that file from load to save, so concurrent runs don't overwrite each other.
"""
import argparse
import contextlib
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

try:
    import fcntl  # POSIX
except ImportError:  # Windows
    fcntl = None
try:
    import msvcrt  # Windows
except ImportError:
    msvcrt = None

DEFAULT_MODEL = "deepseek-v4.1-flash"
HOME = Path.home()
DEFAULT_PROVIDER_CONFIG = HOME / ".zcode" / "v2" / "provider_config.json"
DEFAULT_AGENTS_DIR = HOME / ".zcode" / "agents"
DEFAULT_STATE = HOME / ".zcode" / "cli" / "opencode-go-pool" / "state.json"

PROFILE_PREFIX = "oc-go-"
LEGACY_PROFILE_NAME_RE = re.compile(r"^oc-go-(\d+)$")  # single-model scheme, before per-model profiles
PROFILE_ON_DISK_RE = re.compile(r"^" + re.escape(PROFILE_PREFIX) + r"(.+)-(\d+)$")  # a per-model profile's file name
MANAGED_MARKER = "managed-by: opencode-go-pool"

# ZCode refuses to start a subagent whose profile has no thoughtLevel ("No reasoning
# level selected"), and the valid levels differ per model without being stored anywhere
# this script can read (ZCode's model list shows them). A model therefore only gets
# profiles once it has a level: one set with `sync --model X --thought-level L`, else
# the built-in default below. Other models are skipped with a message.
DEFAULT_THOUGHT_LEVELS = {
    "deepseek-v4.1-flash": "high",
    "muse-ember-1.1-free": "enabled",
}

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
# Cloudflare rejects urllib's default User-Agent on this endpoint.
HTTP_USER_AGENT = "zcode-skills-opencode-go-pool/1.0"
USAGE_WINDOWS = ("rolling", "weekly", "monthly")
USAGE_CACHE_TTL = 60  # seconds an account's usage result (success or failure) is reused, whatever asks for it
RATE_LIMIT_BACKOFF = 600  # seconds to hold a result after the endpoint answered HTTP 429
# Rank accounts in a single currency: monthly-equivalent percent points. Each window
# holds only a share of the monthly allowance (rolling 20%, weekly 50%, monthly 100%),
# so 50% left in rolling is 10 points, not 50. An account's capacity is the least left
# in its tightest window, in these points.
WINDOW_SHARE = {"rolling": 0.20, "weekly": 0.50, "monthly": 1.0}
DEFAULT_RESERVE = 5  # monthly-equivalent points that must be left in every window to be a first-choice pick
DEFAULT_TOLERANCE = 2  # monthly-equivalent points: accounts this close to the fullest take turns (2 = 10% of rolling)
LOCK_TIMEOUT = 30  # seconds to wait for another sync / next / usage to release the state lock

SYSTEM_PROMPT = """You are a general-purpose subagent running on the OpenCode Go provider pool.
Complete the task assigned by the caller using the tools available to you.
Be concise; report the result to the caller. Never create files unless the task requires it."""


def log(msg):
    print(msg)


def note(msg):
    print(msg, file=sys.stderr)


# ------------------------------------------------------------------- helpers

def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None
    except Exception as exc:
        raise SystemExit(f"error: cannot read {path}: {exc}")


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=path.suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def as_dict(value):
    return value if isinstance(value, dict) else {}


def as_list(value):
    return value if isinstance(value, list) else []


def to_number(value):
    """value as a finite number when it is a number (bools excluded), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:  # an int too large for a float
        return None
    return value if math.isfinite(value) else None


def clean_text(value):
    """One line without double quotes: safe anywhere in a profile's frontmatter."""
    return re.sub(r"[\r\n\t]+", " ", str(value)).replace('"', "'").strip()


@contextlib.contextmanager
def state_lock(state_path):
    """Hold an exclusive lock next to the state file for the duration of a command.

    Two `next` calls racing each other would both read the same cursor and pick the
    same account, and whichever saved second would silently drop the other's picks
    and cached usage. With the lock the second call sees the first one's result.
    The OS releases the lock if a process dies; if it can't be taken within
    LOCK_TIMEOUT seconds the command goes on without it.
    """
    path = Path(str(state_path) + ".lock")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+b")
    except OSError:
        yield
        return
    with fh:
        deadline = time.monotonic() + LOCK_TIMEOUT
        while True:
            try:
                fh.seek(0)
                if fcntl is not None:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    note(f"another process still holds {path.name} after {LOCK_TIMEOUT}s; continuing without the lock")
                    break
                time.sleep(0.05)
        yield


# ---------------------------------------------------------------- providers

def config_object(config, obj, key, path, config_path):
    """obj[key] as an object. A missing key means empty; a wrong type means a malformed config."""
    value = obj.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SystemExit(f"error: provider config is malformed ({path} is not an object): {config_path}")
    return value


def config_rules(config, obj, key, path, config_path):
    """obj[key] as a list of objects, with the same missing-versus-malformed rule."""
    value = obj.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise SystemExit(f"error: provider config is malformed ({path} is not a list of objects): {config_path}")
    return value


def load_provider_config(config_path):
    config = load_json(config_path)
    if not isinstance(config, dict):
        raise SystemExit(f"error: provider config not found or invalid: {config_path}")
    root = config_object(config, config, "config", "config", config_path)
    provider_rules = config_rules(config, config_object(config, root, "providerConfigRules", "config.providerConfigRules", config_path),
                                  "providerRules", "config.providerConfigRules.providerRules", config_path)
    model_rules = config_rules(config, config_object(config, root, "modelConfigRules", "config.modelConfigRules", config_path),
                               "providerModelRules", "config.modelConfigRules.providerModelRules", config_path)
    order = [str(p) for p in as_list(root.get("providerOrder"))]
    return provider_rules, order, model_rules


def is_opencode_go(rule):
    pid = str(rule.get("providerId") or "")
    name = str(rule.get("providerName") or "")
    template = str(rule.get("templateId") or "")
    hay = f"{pid} {name} {template}".lower()
    return "opencode-go" in hay or "opencode go" in hay


def enabled_models(pid, rule_cfg, model_rules):
    """Models switched on for a provider: personalModelIds plus model rules with
    enabled=true, minus rules with enabled=false (those win, whatever their order),
    in the provider's modelOrder."""
    enabled = {str(m) for m in as_list(rule_cfg.get("personalModelIds")) if m}
    off = set()
    for mr in model_rules:
        if mr.get("providerId") != pid or not mr.get("modelId"):
            continue
        flag = as_dict(mr.get("config")).get("enabled")
        if flag is True:
            enabled.add(str(mr["modelId"]))
        elif flag is False:
            off.add(str(mr["modelId"]))
    enabled -= off
    ordered = [str(m) for m in as_list(rule_cfg.get("modelOrder")) if str(m) in enabled]
    return ordered + sorted(enabled - set(ordered))


def discover_providers(config_path):
    """Enabled OpenCode Go providers in providerOrder, each with its enabled models."""
    rules, order, model_rules = load_provider_config(config_path)

    def order_pos(pid):
        try:
            return order.index(pid)
        except ValueError:
            return len(order) + 1

    providers = []
    seen = set()
    for rule in rules:
        if rule.get("enabled") is False or not is_opencode_go(rule):
            continue
        pid = str(rule.get("providerId") or "").strip()
        if not pid or pid in seen:
            # A duplicated id would take a new slot number on every sync.
            continue
        seen.add(pid)
        providers.append({
            "providerId": pid,
            "providerName": str(rule.get("providerName") or pid),
            "templateId": str(rule.get("templateId") or ""),
            "models": enabled_models(pid, as_dict(rule.get("config")), model_rules),
        })
    providers.sort(key=lambda p: (order_pos(p["providerId"]), p["providerId"]))
    return providers


def enabled_model_list(providers):
    """Every enabled model, in the order the providers list them."""
    models = []
    for p in providers:
        for m in p["models"]:
            if m not in models:
                models.append(m)
    return models


def provider_api_keys(config_path):
    """Map of enabled OpenCode Go provider id -> API key or None (never log the values).

    Same provider test as discover_providers, first rule winning on a duplicate id, so
    every provider that can have a profile is reported.
    """
    keys = {}
    for rule in load_provider_config(config_path)[0]:
        if rule.get("enabled") is False or not is_opencode_go(rule):
            continue
        pid = str(rule.get("providerId") or "").strip()
        if not pid or pid in keys:
            continue
        key = as_dict(as_dict(rule.get("config")).get("access")).get("apiKey")
        keys[pid] = key.strip() if isinstance(key, str) and key.strip() else None
    return keys


def fetch_usage(api_key, timeout=15):
    """GET the OpenCode Go usage endpoint. Returns (status, payload_or_error_text)."""
    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": f"Bearer {api_key}",
            "User-Agent": HTTP_USER_AGENT,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(body)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:200]
        return exc.code, f"HTTP {exc.code}: {detail}"
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


# ------------------------------------------------------------------ profiles

def model_slug(model):
    """Model id as it appears in profile names: lower-case letters, digits, dot, dash."""
    return re.sub(r"[^a-z0-9.-]+", "-", model.lower()).strip("-.")


def profile_name(model, slot):
    return f"{PROFILE_PREFIX}{model_slug(model)}-{slot}"


def is_managed(path):
    """True if path is an existing file carrying this tool's managed marker."""
    try:
        return path.is_file() and MANAGED_MARKER in path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False


def slots_on_disk(agents_dir):
    """(providerId, slot) pairs read from the managed profiles in agents_dir.

    state.json is the record of slot numbers; the profiles are the fallback for when
    it was lost, so a provider keeps its number in every model.
    """
    found = []
    directory = Path(agents_dir)
    if not directory.is_dir():
        return found
    for path in sorted(directory.glob(f"{PROFILE_PREFIX}*.md")):
        match = PROFILE_ON_DISK_RE.match(path.stem)
        if not match or not is_managed(path):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        model_line = re.search(r"(?m)^model:\s*(\S+?)/", text)
        if model_line:
            found.append((model_line.group(1), int(match.group(2))))
    return found


def render_profile(slot, thought_level):
    name = clean_text(slot["profile"])
    pid = clean_text(slot["providerId"])
    model = clean_text(slot["modelId"])
    desc = clean_text(f"OpenCode Go pool: {model} on {slot['providerName']} ({pid}), slot {slot['slot']}.")
    desc = desc.replace("\\", "\\\\")  # a double-quoted YAML string reads a lone backslash as an escape
    return "\n".join([
        "---",
        f"name: {name}",
        f'description: "{desc}"',
        f"model: {pid}/{model}",
        f"thoughtLevel: {clean_text(thought_level)}",
        'tools: "*"',
        f"# {MANAGED_MARKER}",
        "---",
        SYSTEM_PROMPT,
        "",
    ])


# --------------------------------------------------------------------- state

def normalize_slot(record):
    """A slot record as the commands expect it, or None if it isn't one."""
    if not isinstance(record, dict):
        return None
    pid = str(record.get("providerId") or "").strip()
    profile = str(record.get("profile") or "").strip()
    if not pid or not profile:
        return None
    slot = to_number(record.get("slot"))
    if slot is None or slot < 1 or slot != int(slot):
        # Not a usable number: take it from the name, as written by the single-model
        # versions (oc-go-<N>), else leave it unset.
        m = LEGACY_PROFILE_NAME_RE.match(profile)
        slot = int(m.group(1)) if m else None
    return {
        "providerId": pid,
        "providerName": str(record.get("providerName") or pid),
        "templateId": str(record.get("templateId") or ""),
        "modelId": record.get("modelId") if isinstance(record.get("modelId"), str) else None,
        "slot": int(slot) if slot is not None else None,
        "profile": profile,
    }


def valid_windows(windows):
    if not isinstance(windows, dict) or set(windows) != set(USAGE_WINDOWS):
        return False
    for w in windows.values():
        if not isinstance(w, dict):
            return False
        pct = w.get("percent")
        # resetsAt gets compared and hashed, status printed: both have to be text.
        if pct is not None and to_number(pct) is None:
            return False
        if any(w.get(k) is not None and not isinstance(w.get(k), str) for k in ("status", "resetsAt")):
            return False
    return True


def valid_cache_entry(entry):
    if not isinstance(entry, dict) or to_number(entry.get("ts")) is None or to_number(entry.get("ttl")) is None:
        return False
    return valid_windows(entry["windows"]) if "windows" in entry else isinstance(entry.get("error"), str)


def load_state(state_path):
    """The state file in the current format, whichever format it was written in.

    version 1: one pool, profiles named oc-go-<N>, top-level modelId / thoughtLevel / cursor
    version 2: models[model] = {thoughtLevel, cursor, slots}
    version 3: models[model] = {cursor, slots} and levels[model] = thought level, so a
               model's level survives it losing all of its providers
    Badly shaped records are dropped rather than crashing the command that reads them.
    """
    raw = load_json(Path(state_path))
    if not isinstance(raw, dict):
        raw = {}

    levels = {str(k): v for k, v in as_dict(raw.get("levels")).items() if isinstance(v, str) and v}
    raw_models = as_dict(raw.get("models"))
    if "models" not in raw:  # version 1
        legacy = [normalize_slot(s) for s in as_list(raw.get("slots"))]
        legacy = [s for s in legacy if s]
        first = str(raw.get("modelId") or DEFAULT_MODEL)
        level = raw.get("thoughtLevel")
        if isinstance(level, str) and level:
            levels.setdefault(first, level)  # kept even when the pool was empty
        raw_models = {}
        if legacy:
            raw_models[first] = {"cursor": raw.get("cursor"), "slots": legacy}

    models = {}
    for model, entry in raw_models.items():
        if not isinstance(entry, dict):
            continue
        slots = [normalize_slot(s) for s in as_list(entry.get("slots"))]
        slots = [s for s in slots if s]
        cursor = to_number(entry.get("cursor"))
        cursor = int(cursor) if cursor is not None and cursor >= 0 else 0
        level = entry.get("thoughtLevel")  # version 2 kept the level with the pool
        if isinstance(level, str) and level:
            levels.setdefault(str(model), level)
        models[str(model)] = {"cursor": cursor % len(slots) if slots else 0, "slots": slots}

    def numbered(mapping):
        out = {}
        for key, value in as_dict(mapping).items():
            num = to_number(value)
            if num is not None and num >= 0:
                out[str(key)] = int(num)
        return out

    return {
        "version": 3,
        "slotOf": numbered(raw.get("slotOf")),
        "levels": levels,
        "picked": numbered(raw.get("picked")),
        "pickSeq": numbered({"n": raw.get("pickSeq")}).get("n", 0),
        "usageCache": {str(k): v for k, v in as_dict(raw.get("usageCache")).items() if valid_cache_entry(v)},
        "models": models,
    }


def save_state(state_path, state):
    atomic_write(Path(state_path), json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def effective_level(state, model):
    return state["levels"].get(model) or DEFAULT_THOUGHT_LEVELS.get(model)


def default_model(state):
    synced = [m for m, e in state["models"].items() if e["slots"]]
    if DEFAULT_MODEL in synced:
        return DEFAULT_MODEL
    if len(synced) == 1:
        return synced[0]
    raise SystemExit(
        "error: pass --model <model>"
        + (f"; synced models: {', '.join(synced)}" if synced else "; run `sync` first")
    )


# --------------------------------------------------------------------- usage

def parse_windows(payload):
    """The three windows of a usage response, or None when it isn't shaped as expected."""
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None
    windows = {}
    for win in USAGE_WINDOWS:
        w = usage.get(win)
        if not isinstance(w, dict):
            return None
        pct = w.get("percent")
        windows[win] = {
            "status": w.get("status") if isinstance(w.get("status"), str) else None,
            "percent": pct if to_number(pct) is not None else None,
            "resetsAt": w.get("resetsAt") if isinstance(w.get("resetsAt"), str) else None,
        }
    return windows


def fetch_usage_map(keys, provider_ids, cache, refresh):
    """providerId -> {"windows": {...}} or {"error": text}.

    Each account is asked at most once per USAGE_CACHE_TTL seconds, whichever
    command asks first: successes and failures are both cached in state.json, so
    a rejected key is not re-queried on every call. A 429 is held longer.
    """
    now = time.time()
    result = {}
    todo = []
    for pid in provider_ids:
        hit = cache.get(pid) or {}
        ts, ttl = to_number(hit.get("ts")), to_number(hit.get("ttl"))
        # A timestamp from the future is a damaged entry, not a result that never expires.
        fresh = (not refresh and ts is not None and ttl is not None and 0 <= now - ts < ttl
                 and ("windows" in hit or "error" in hit))
        if fresh:
            result[pid] = {"windows": hit["windows"]} if "windows" in hit else {"error": hit["error"]}
        else:
            todo.append(pid)

    def work(pid):
        key = keys.get(pid)
        if not key:
            return pid, {"error": "no apiKey in provider config"}
        status, payload = fetch_usage(key)
        windows = parse_windows(payload) if isinstance(payload, dict) else None
        if status != 200 or windows is None:
            res = {"error": f"malformed usage response: {str(payload)[:200]}" if status == 200 else str(payload)}
            if status == 429:
                res["ttl"] = RATE_LIMIT_BACKOFF
            return pid, res
        return pid, {"windows": windows}

    if todo:
        with ThreadPoolExecutor(max_workers=min(4, len(todo))) as pool:
            for pid, res in pool.map(work, todo):
                result[pid] = res
                cache[pid] = {"ts": now, "ttl": res.pop("ttl", USAGE_CACHE_TTL), **res}
    return result


def note_shared_accounts(slots, usage):
    """Providers whose billing-cycle reset matches are most likely one account."""
    by_reset = {}
    for s in slots:
        windows = (usage.get(s["providerId"]) or {}).get("windows") or {}
        reset = (windows.get("monthly") or {}).get("resetsAt")
        if reset:
            by_reset.setdefault(reset, []).append(s["providerId"])
    for reset, pids in by_reset.items():
        if len(pids) > 1:
            note(f"{', '.join(pids)} report the same billing-cycle reset ({reset}): most likely one OpenCode Go "
                 "account, which shares a single allowance, so spreading work between them adds no headroom")


def usage_left(windows):
    """Monthly-equivalent percent points left per window (rolling 0-20, weekly 0-50,
    monthly 0-100), or None when a window has no usable percent."""
    left = {}
    for win in USAGE_WINDOWS:
        pct = to_number((windows.get(win) or {}).get("percent"))
        if pct is None:
            return None
        left[win] = (100.0 - pct) * WINDOW_SHARE[win]
    return left


def window_spent(window):
    pct = to_number(window.get("percent"))
    return window.get("status") == "rate-limited" or (pct is not None and pct >= 100)


def is_limited(windows):
    return any(window_spent(windows.get(win) or {}) for win in USAGE_WINDOWS)


def freed_at(windows):
    """When a rate-limited account has allowance again: the latest reset among its spent
    windows. The earliest reset of all three would name a window that isn't the blocker."""
    times = [w.get("resetsAt") for w in windows.values()
             if isinstance(w, dict) and isinstance(w.get("resetsAt"), str) and window_spent(w)]
    return max(times) if times else "unknown"


def fmt_pct(value):
    value = to_number(value)
    if value is None:
        return "?"
    if value.is_integer():
        value = int(value)
    return f"{value}%"


def rank_slots(slots, usage, picked, reserve, tolerance):
    """Order accounts for picking. Returns [(tier, slot)], best first.

    tier 0: usage known and every window has at least `reserve` monthly-equivalent
            points left
    tier 1: usage unknown (no API key, the usage request failed, or a window has no percent)
    tier 2: usage known but some window is nearly exhausted
    tier 3: rate-limited in some window; only reported, never picked

    Windows hold different shares of the monthly allowance, so remaining percents
    are converted to monthly-equivalent points (see WINDOW_SHARE) before comparing.
    An account's capacity is the least left in its tightest window. Within tiers 0
    and 2 the account with the most capacity goes first, so no window is run into
    the ground while another account has room. Accounts within `tolerance` points
    of that capacity count as equally full and take turns, least recently picked
    first. Usage is reported in whole percents and lags behind running subagents,
    so without this the least used of a few similar accounts would be picked every
    time until its numbers moved past the others.
    """
    left_of = {}  # providerId -> monthly-equivalent points left per window, for accounts that can be picked
    for s in slots:
        windows = (usage.get(s["providerId"]) or {}).get("windows")
        left = usage_left(windows) if windows and not is_limited(windows) else None
        if left is not None:
            left_of[s["providerId"]] = left
    fullest = {}  # tier -> the most capacity (least left in its tightest window, monthly-equivalent)
    for left in left_of.values():
        tier = 0 if min(left.values()) >= reserve else 2
        fullest[tier] = max(fullest.get(tier, 0.0), min(left.values()))

    def key(slot):
        pid = slot["providerId"]
        tail = (picked.get(pid, 0), slot.get("slot") or 0)
        left = left_of.get(pid)
        if left is None:
            windows = (usage.get(pid) or {}).get("windows")
            return (3 if windows and is_limited(windows) else 1, 0, 0, 0.0, 0.0, 0.0) + tail
        head = min(left.values())
        tier = 0 if head >= reserve else 2
        similar = head >= fullest[tier] - tolerance
        return (tier, 0 if similar else 1, picked.get(pid, 0) if similar else 0,
                -head, -left["monthly"], -left["weekly"]) + tail

    ranked = sorted(((key(s), s) for s in slots), key=lambda pair: pair[0])
    return [(k[0], s) for k, s in ranked]


# ------------------------------------------------------------------ commands

def cmd_sync(args):
    state = load_state(args.state)
    providers = discover_providers(args.provider_config)
    enabled = enabled_model_list(providers)
    levels = state["levels"]

    if args.thought_level is not None and not args.model:
        raise SystemExit("error: --thought-level applies to one model; pass --model <model> as well")
    explicit = clean_text(args.thought_level) if args.thought_level is not None else None
    if args.thought_level is not None and not explicit:
        raise SystemExit("error: --thought-level needs a level, e.g. --thought-level high, or none")
    if args.model:
        if args.model not in enabled:
            raise SystemExit(
                f"error: no enabled OpenCode Go provider offers {args.model} "
                f"(enabled models: {', '.join(enabled) or 'none'}). Pool left unchanged. "
                f"Enable {args.model} for a provider in ZCode (Settings > Providers), then re-run sync."
            )
        wanted = [args.model]
    else:
        wanted = enabled

    # Slot numbers stick to a provider, even one that leaves a pool and comes back;
    # a new provider gets the next free number.
    slot_of = dict(state["slotOf"])
    for entry in state["models"].values():
        for s in entry["slots"]:
            if s["slot"]:
                slot_of.setdefault(s["providerId"], s["slot"])
    for pid, num in slots_on_disk(args.agents_dir):
        slot_of.setdefault(pid, num)  # for when state.json was lost
    next_num = max(slot_of.values(), default=0) + 1

    kept = {} if not args.model else {m: e for m, e in state["models"].items() if m != args.model}
    names = list(kept) + wanted
    if len({model_slug(m) for m in names}) < len(set(names)):
        raise SystemExit("error: two models map to the same profile name: " + ", ".join(sorted(set(names))))

    built = {}
    no_level = []
    for model in wanted:
        if explicit is not None and explicit.lower() == "none":
            levels.pop(model, None)  # back to the built-in default, if there is one
            level = DEFAULT_THOUGHT_LEVELS.get(model)
        elif explicit is not None:
            level = explicit
            levels[model] = level
        else:
            level = effective_level(state, model)
        if not level:
            no_level.append(model)
            continue
        slots = []
        seen = set()
        for p in providers:
            if model not in p["models"]:
                continue
            pid = p["providerId"]
            num = slot_of.get(pid)
            if num is None or num in seen:
                num = next_num
                next_num += 1
            slot_of[pid] = num
            seen.add(num)
            slots.append({
                "providerId": pid,
                "providerName": p["providerName"],
                "templateId": p["templateId"],
                "modelId": model,
                "slot": num,
                "profile": profile_name(model, num),
            })
        prev = state["models"].get(model) or {}
        built[model] = {"level": level, "cursor": prev.get("cursor", 0) % len(slots) if slots else 0, "slots": slots}
    models = {**kept, **{m: {"cursor": e["cursor"], "slots": e["slots"]} for m, e in built.items()}}
    active_names = {s["profile"] for entry in models.values() for s in entry["slots"]}

    agents_dir = Path(args.agents_dir)
    agents_dir.mkdir(parents=True, exist_ok=True)

    # Never replace a profile this tool doesn't manage.
    for entry in built.values():
        for s in entry["slots"]:
            path = agents_dir / f"{s['profile']}.md"
            if path.exists() and not is_managed(path):
                raise SystemExit(
                    f"error: refusing to overwrite {path}: it is not managed by opencode-go-pool. "
                    "Remove or rename it, then re-run sync."
                )

    # Write the new profiles first, so a failure here leaves the previous ones in place.
    changed = []
    for model, entry in built.items():
        for s in entry["slots"]:
            path = agents_dir / f"{s['profile']}.md"
            content = render_profile(s, entry["level"])
            old = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
            if old != content:
                atomic_write(path, content)
                changed.append(s["profile"])

    # Then remove managed profiles that are no longer in any pool (this also retires the
    # oc-go-<N> profiles of the single-model versions). Scan the directory rather than
    # the old state, so orphans go too if state.json was lost. A --model sync only
    # sweeps that model's own profiles: another model's are "stale" only because the
    # lost state no longer lists them.
    removed = []
    sweep = PROFILE_PREFIX + (model_slug(args.model) + "-" if args.model else "")
    for path in sorted(agents_dir.glob(f"{sweep}*.md")):
        if path.stem in active_names or not path.stem.startswith(PROFILE_PREFIX) or not is_managed(path):
            continue
        try:
            path.unlink()
            removed.append(path.stem)
        except OSError:
            pass

    state["slotOf"] = slot_of
    state["levels"] = levels
    state["models"] = models
    save_state(args.state, state)

    for model in no_level:
        log(f"skipped: {model} has no thought level, and ZCode refuses to start a subagent on a profile without "
            f"one ('No reasoning level selected'). Set it with: sync --model {model} --thought-level <level> "
            "(ZCode's model list shows a model's valid levels: e.g. max or high for a reasoning model, "
            "enabled for a simple on/off)")
    if not wanted:
        log("warning: no enabled OpenCode Go provider or model found, so the managed profiles were removed. "
            "Thought levels and slot numbers are kept for when a provider is enabled again")
    for model, entry in built.items():
        log(f"model {model}  thought level: {entry['level']}  pool: {len(entry['slots'])}")
        for s in entry["slots"]:
            log(f"  {s['profile']}: {s['providerId']} ({s['providerName']})")
        if args.model:
            in_pool = {s["providerId"] for s in entry["slots"]}
            for p in providers:
                if p["providerId"] not in in_pool:
                    log(f"  skipped: {p['providerId']} ({model} not enabled)")
    if kept:
        log(f"unchanged: {', '.join(sorted(kept))}")
    if changed:
        log(f"written: {', '.join(changed)} ({agents_dir})")
    if removed:
        log(f"removed stale: {', '.join(removed)}")
    return 0


def cmd_status(args):
    state = load_state(args.state)
    if not state["models"]:
        log("no models synced; run `sync`")
        return 0
    for model, entry in state["models"].items():
        slots = entry["slots"]
        level = effective_level(state, model) or f"none (set one: sync --model {model} --thought-level <level>)"
        log(f"model {model}  thought level: {level}  pool: {len(slots)}")
        for i, s in enumerate(slots):
            mark = "*" if i == entry["cursor"] % len(slots) else " "
            log(f"{mark} {s['profile']}: {s['providerId']} ({s['providerName']})")
    return 0


def cmd_next(args):
    state = load_state(args.state)
    model = args.model or default_model(state)
    entry = state["models"].get(model)
    if not entry or not entry["slots"]:
        raise SystemExit(f"error: no pool for {model}; run `sync --model {model}` first")
    slots = entry["slots"]
    each = str(args.count).lower() == "each"
    try:
        count = len(slots) if each else int(args.count)
    except ValueError:
        raise SystemExit("error: count must be a number or 'each'")
    if count < 1:
        raise SystemExit("error: count must be at least 1")

    usage_col = {s["providerId"]: "round-robin" for s in slots}
    if args.by == "usage":
        cache = state["usageCache"]
        usage = fetch_usage_map(provider_api_keys(args.provider_config),
                                [s["providerId"] for s in slots], cache, args.refresh)
        tiers = rank_slots(slots, usage, state["picked"], args.reserve, args.tolerance)
        usable = [s for tier, s in tiers if tier < 3]
        if not usable:
            resets = ", ".join(
                f"{s['profile']} at {freed_at(usage[s['providerId']]['windows'])}" for _, s in tiers
            )
            # Keep what was just fetched, so a retry within the minute makes no new request.
            save_state(args.state, state)
            raise SystemExit(f"error: every account offering {model} is rate-limited (resets: {resets})")
        ranked = usable
        for s in slots:
            info = usage.get(s["providerId"]) or {}
            if info.get("windows"):
                usage_col[s["providerId"]] = "used " + " ".join(
                    f"{win[0]}={fmt_pct(info['windows'][win].get('percent'))}" for win in USAGE_WINDOWS
                )
            else:
                usage_col[s["providerId"]] = "usage unknown"
                note(f"{s['profile']}: usage unknown ({info.get('error', 'no data')}); "
                     "used after the accounts whose usage is known to be healthy")
        for tier, s in tiers:
            if tier == 3:
                note(f"{s['profile']}: skipped, rate-limited (resets at {freed_at(usage[s['providerId']]['windows'])})")
            elif tier == 2:
                note(f"{s['profile']}: low on allowance ({usage_col[s['providerId']]})")
        if tiers[0][0] == 2:
            note("every account with known usage is low on allowance; picking the least used")
        note_shared_accounts(slots, usage)
        picks = ranked if each else [ranked[i % len(ranked)] for i in range(count)]
        for s in picks:
            state["pickSeq"] += 1
            state["picked"][s["providerId"]] = state["pickSeq"]
    else:
        cursor = entry["cursor"] % len(slots)
        picks = [slots[(cursor + i) % len(slots)] for i in range(len(slots) if each else count)]
        entry["cursor"] = (cursor + len(picks)) % len(slots)

    save_state(args.state, state)
    for s in picks:
        log(f"{s['profile']}\t{s['providerId']}\t{s.get('modelId') or model}\t{s.get('providerName') or s['providerId']}\t"
            f"{usage_col[s['providerId']]}")
    return 0


def cmd_usage(args):
    state = load_state(args.state)
    keys = provider_api_keys(args.provider_config)
    names, profiles = {}, {}
    for entry in state["models"].values():
        for s in entry["slots"]:
            pid = s["providerId"]
            names.setdefault(pid, s.get("providerName") or pid)
            profiles.setdefault(pid, []).append(s["profile"])
    slot_of = state["slotOf"]
    pids = sorted(keys, key=lambda p: (slot_of.get(p, 10 ** 6), p))
    if not pids:
        raise SystemExit("error: no enabled OpenCode Go provider in the provider config")

    usage = fetch_usage_map(keys, pids, state["usageCache"], args.refresh)
    save_state(args.state, state)
    results = []
    for pid in pids:
        base = {"providerId": pid, "providerName": names.get(pid) or pid,
                "slot": slot_of.get(pid), "profiles": profiles.get(pid, [])}
        info = usage.get(pid) or {}
        if "windows" in info:
            results.append({**base, "usage": info["windows"]})
        else:
            results.append({**base, "error": info.get("error", "no data")})
    note_shared_accounts([{"providerId": pid} for pid in pids], usage)

    if args.json:
        log(json.dumps(results, ensure_ascii=False, indent=2))
        return 0

    for r in results:
        tag = f"slot {r['slot']}  " if r.get("slot") else ""
        log(f"{tag}{r['providerId']} ({r['providerName']})")
        if r.get("error"):
            log(f"  error: {r['error']}")
            continue
        for win in USAGE_WINDOWS:
            w = r["usage"][win]
            log(f"  {win:<8} {fmt_pct(w.get('percent')):>4} used  status={w.get('status')}  resetsAt={w.get('resetsAt')}")
    return 0


def build_parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--provider-config", default=str(DEFAULT_PROVIDER_CONFIG))
    p.add_argument("--agents-dir", default=str(DEFAULT_AGENTS_DIR))
    p.add_argument("--state", default=str(DEFAULT_STATE))
    sub = p.add_subparsers(dest="command", required=True)

    s = sub.add_parser("sync", help="(re)build agent profiles for every enabled model, or just --model")
    s.add_argument("--model", default=None,
                   help="only sync this model (default: every model enabled on an OpenCode Go provider)")
    s.add_argument("--thought-level", default=None,
                   help="reasoning level for --model, e.g. high, or enabled for a model with a simple on/off; "
                        "remembered for that model. 'none' returns to the built-in default")

    sub.add_parser("status", help="show every model's profiles, thought level and round-robin cursor")

    n = sub.add_parser("next", help="pick profiles for a model: most allowance left first (default) or round-robin")
    n.add_argument("count", nargs="?", default="1",
                   help="number of picks, or 'each' for one per account that is not rate-limited")
    n.add_argument("--model", default=None,
                   help=f"model to pick for (default: {DEFAULT_MODEL}, or the only synced model)")
    n.add_argument("--by", choices=("usage", "rr"), default="usage",
                   help="usage: rank by allowance left in the rolling/weekly/monthly windows; rr: round-robin")
    n.add_argument("--reserve", type=float, default=DEFAULT_RESERVE,
                   help=f"monthly-equivalent points that must be left in every window to be a first-choice pick "
                        f"(default {DEFAULT_RESERVE}; rolling holds 20%% of the monthly allowance, weekly 50%%, "
                        f"monthly 100%%)")
    n.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE,
                   help=f"accounts whose capacity is within this many monthly-equivalent points of the most left "
                        f"take turns (default {DEFAULT_TOLERANCE}, 10%% of a rolling window; "
                        f"0 means only exactly equal usage does)")
    n.add_argument("--refresh", action="store_true",
                   help=f"do not reuse usage fetched in the last {USAGE_CACHE_TTL} seconds")

    u = sub.add_parser("usage", help="fetch OpenCode Go usage limits for each account's API key")
    u.add_argument("--json", action="store_true", help="print raw JSON results")
    u.add_argument("--refresh", action="store_true",
                   help=f"do not reuse results fetched in the last {USAGE_CACHE_TTL} seconds")
    return p


COMMANDS = {"sync": cmd_sync, "status": cmd_status, "next": cmd_next, "usage": cmd_usage}


def main(argv=None):
    args = build_parser().parse_args(argv)
    with state_lock(args.state):
        return COMMANDS[args.command](args)


if __name__ == "__main__":
    sys.exit(main())

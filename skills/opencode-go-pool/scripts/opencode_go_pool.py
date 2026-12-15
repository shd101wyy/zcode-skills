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
the accounts with the most allowance left across the rolling / weekly /
monthly usage windows (`--by rr` is plain round-robin). `usage` shows each
account's windows. Slots, cursors and settings live in
~/.zcode/cli/opencode-go-pool/state.json.
"""
import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFAULT_MODEL = "deepseek-v4.1-flash"
HOME = Path.home()
DEFAULT_PROVIDER_CONFIG = HOME / ".zcode" / "v2" / "provider_config.json"
DEFAULT_AGENTS_DIR = HOME / ".zcode" / "agents"
DEFAULT_STATE = HOME / ".zcode" / "cli" / "opencode-go-pool" / "state.json"

PROFILE_PREFIX = "oc-go-"
LEGACY_PROFILE_NAME_RE = re.compile(r"^oc-go-(\d+)$")  # single-model scheme, before per-model profiles
MANAGED_MARKER = "managed-by: opencode-go-pool"

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
# Cloudflare rejects urllib's default User-Agent on this endpoint.
HTTP_USER_AGENT = "zcode-skills-opencode-go-pool/1.0"
USAGE_WINDOWS = ("rolling", "weekly", "monthly")
USAGE_CACHE_TTL = 60  # seconds an account's usage result (success or failure) is reused, whatever asks for it
RATE_LIMIT_BACKOFF = 600  # seconds to hold a result after the endpoint answered HTTP 429
DEFAULT_RESERVE = 5  # percent that must be left in every window to be a first-choice pick

SYSTEM_PROMPT = """You are a general-purpose subagent running on the OpenCode Go provider pool.
Complete the task assigned by the caller using the tools available to you.
Be concise; report the result to the caller. Never create files unless the task requires it."""


def log(msg):
    print(msg)


def note(msg):
    print(msg, file=sys.stderr)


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


# ---------------------------------------------------------------- providers

def load_provider_config(config_path):
    config = load_json(config_path)
    if not isinstance(config, dict):
        raise SystemExit(f"error: provider config not found or invalid: {config_path}")
    root = config.get("config") or {}
    rules = (root.get("providerConfigRules") or {}).get("providerRules") or []
    model_rules = (root.get("modelConfigRules") or {}).get("providerModelRules") or []
    return rules, root.get("providerOrder") or [], model_rules


def is_opencode_go(rule):
    pid = str(rule.get("providerId") or "")
    name = str(rule.get("providerName") or "")
    template = str(rule.get("templateId") or "")
    hay = f"{pid} {name} {template}".lower()
    return "opencode-go" in hay or "opencode go" in hay


def enabled_models(pid, rule_cfg, model_rules):
    """Models switched on for a provider: personalModelIds plus model rules with
    enabled=true, minus rules with enabled=false, in the provider's modelOrder."""
    enabled = {str(m) for m in (rule_cfg.get("personalModelIds") or []) if m}
    for mr in model_rules:
        if mr.get("providerId") != pid or not mr.get("modelId"):
            continue
        flag = (mr.get("config") or {}).get("enabled")
        if flag is True:
            enabled.add(str(mr["modelId"]))
        elif flag is False:
            enabled.discard(str(mr["modelId"]))
    ordered = [str(m) for m in (rule_cfg.get("modelOrder") or []) if str(m) in enabled]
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
    for rule in rules:
        if rule.get("enabled") is False or not is_opencode_go(rule):
            continue
        pid = str(rule.get("providerId") or "").strip()
        if not pid:
            continue
        providers.append({
            "providerId": pid,
            "providerName": str(rule.get("providerName") or pid),
            "templateId": str(rule.get("templateId") or ""),
            "models": enabled_models(pid, rule.get("config") or {}, model_rules),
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
    """Map enabled OpenCode Go provider id -> API key (never log the values)."""
    config = load_json(config_path) or {}
    root = config.get("config") or {}
    rules = (root.get("providerConfigRules") or {}).get("providerRules") or []
    keys = {}
    for rule in rules:
        if rule.get("enabled") is False:
            continue
        pid = str(rule.get("providerId") or "").strip()
        name = str(rule.get("providerName") or "").lower()
        template = str(rule.get("templateId") or "").lower()
        if not pid or not ("opencode-go" in pid.lower() or "opencode-go" in template or "opencode go" in name):
            continue
        access = (rule.get("config") or {}).get("access") or {}
        key = access.get("apiKey")
        if isinstance(key, str) and key.strip():
            keys[pid] = key.strip()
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


def clean_text(value):
    return str(value).replace('"', "'").replace("\n", " ").strip()


def is_managed(path):
    """True if path is an existing file carrying this tool's managed marker."""
    try:
        return path.is_file() and MANAGED_MARKER in path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False


def render_profile(slot, thought_level=None):
    name = slot["profile"]
    pid = slot["providerId"]
    model = slot["modelId"]
    desc = clean_text(
        f"OpenCode Go pool: {model} on {slot['providerName']} ({pid}), slot {slot['slot']}."
    )
    lines = [
        "---",
        f"name: {name}",
        f'description: "{desc}"',
        f"model: {pid}/{model}",
    ]
    if thought_level:
        lines.append(f"thoughtLevel: {thought_level}")
    lines += [
        'tools: "*"',
        f"# {MANAGED_MARKER}",
        "---",
        SYSTEM_PROMPT,
        "",
    ]
    return "\n".join(lines)


# --------------------------------------------------------------------- state

def load_state(state_path):
    state = load_json(Path(state_path))
    if not isinstance(state, dict):
        state = {}
    if "models" not in state:
        # State from the single-model versions: one pool, profiles named oc-go-<N>.
        legacy = state.get("slots") if isinstance(state.get("slots"), list) else []
        legacy = [s for s in legacy if isinstance(s, dict)]
        models = {}
        if legacy:
            models[str(state.get("modelId") or DEFAULT_MODEL)] = {
                "thoughtLevel": state.get("thoughtLevel") or None,
                "cursor": int(state.get("cursor") or 0) % len(legacy),
                "slots": legacy,
            }
        state = {"slotOf": state.get("slotOf") or {}, "models": models}

    models = {}
    raw_models = state.get("models") if isinstance(state.get("models"), dict) else {}
    for model, entry in raw_models.items():
        if not isinstance(entry, dict):
            continue
        slots = [s for s in (entry.get("slots") or []) if isinstance(s, dict)]
        cursor = entry.get("cursor")
        cursor = cursor if isinstance(cursor, int) and cursor >= 0 else 0
        models[str(model)] = {
            "thoughtLevel": entry.get("thoughtLevel") or None,
            "cursor": cursor % len(slots) if slots else 0,
            "slots": slots,
        }

    slot_of = state.get("slotOf") if isinstance(state.get("slotOf"), dict) else {}
    picked = state.get("picked") if isinstance(state.get("picked"), dict) else {}
    cache = state.get("usageCache") if isinstance(state.get("usageCache"), dict) else {}
    return {
        "version": 2,
        "slotOf": {str(k): v for k, v in slot_of.items() if isinstance(v, int)},
        "picked": {str(k): v for k, v in picked.items() if isinstance(v, int)},
        "pickSeq": state.get("pickSeq") if isinstance(state.get("pickSeq"), int) else 0,
        "usageCache": {str(k): v for k, v in cache.items()
                       if isinstance(v, dict) and (isinstance(v.get("windows"), dict) or isinstance(v.get("error"), str))},
        "models": models,
    }


def save_state(state_path, state):
    atomic_write(Path(state_path), json.dumps(state, ensure_ascii=False, indent=2) + "\n")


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
    usage = payload.get("usage") or {}
    windows = {}
    for win in USAGE_WINDOWS:
        w = usage.get(win) or {}
        windows[win] = {
            "status": w.get("status"),
            "percent": w.get("percent"),
            "resetsAt": w.get("resetsAt"),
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
        fresh = (not refresh and now - float(hit.get("ts") or 0) < float(hit.get("ttl") or 0)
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
        if status != 200 or not isinstance(payload, dict):
            res = {"error": str(payload)}
            if status == 429:
                res["ttl"] = RATE_LIMIT_BACKOFF
            return pid, res
        return pid, {"windows": parse_windows(payload)}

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
    """Percent left per window, or None when a window has no usable percent."""
    left = {}
    for win in USAGE_WINDOWS:
        pct = (windows.get(win) or {}).get("percent")
        if isinstance(pct, bool) or not isinstance(pct, (int, float)):
            return None
        left[win] = 100.0 - float(pct)
    return left


def is_limited(windows):
    for win in USAGE_WINDOWS:
        w = windows.get(win) or {}
        pct = w.get("percent")
        if w.get("status") == "rate-limited" or (isinstance(pct, (int, float)) and pct >= 100):
            return True
    return False


def earliest_reset(windows):
    times = [w.get("resetsAt") for w in windows.values() if w.get("resetsAt")]
    return min(times) if times else "unknown"


def fmt_pct(value):
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return f"{value}%"


def rank_slots(slots, usage, picked, reserve):
    """Order accounts for picking. Returns [(tier, slot)], best first.

    tier 0: usage known and every window has at least `reserve` percent left
    tier 1: usage unknown (no API key, or the usage endpoint failed)
    tier 2: usage known but some window is nearly exhausted
    tier 3: rate-limited in some window; only reported, never picked

    Within a tier the account with the most left in its tightest window goes
    first (ties: most monthly left, then weekly, then least recently picked),
    so no window is run into the ground while another account has room.
    """
    def key(slot):
        pid = slot["providerId"]
        tail = (picked.get(pid, 0), slot.get("slot", 0))
        windows = (usage.get(pid) or {}).get("windows")
        if not windows:
            return (1, 0.0, 0.0, 0.0) + tail
        if is_limited(windows):
            return (3, 0.0, 0.0, 0.0) + tail
        left = usage_left(windows)
        if left is None:
            return (1, 0.0, 0.0, 0.0) + tail
        head = min(left.values())
        tier = 0 if head >= reserve else 2
        return (tier, -head, -left["monthly"], -left["weekly"]) + tail

    ranked = sorted(((key(s), s) for s in slots), key=lambda pair: pair[0])
    return [(k[0], s) for k, s in ranked]


# ------------------------------------------------------------------ commands

def cmd_sync(args):
    state = load_state(args.state)
    providers = discover_providers(args.provider_config)
    enabled = enabled_model_list(providers)

    if args.thought_level is not None and not args.model:
        raise SystemExit("error: --thought-level applies to one model; pass --model <model> as well")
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
            num = int(s.get("slot") or 0)
            if not num:
                m = LEGACY_PROFILE_NAME_RE.match(str(s.get("profile") or ""))
                num = int(m.group(1)) if m else 0
            if s.get("providerId") and num:
                slot_of.setdefault(s["providerId"], num)
    next_num = max(slot_of.values(), default=0) + 1

    kept = {} if not args.model else dict(state["models"])
    names = list(kept) + wanted
    if len({model_slug(m) for m in names}) < len(set(names)):
        raise SystemExit("error: two models map to the same profile name: " + ", ".join(sorted(set(names))))

    built = {}
    for model in wanted:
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
        level = prev.get("thoughtLevel")
        if args.thought_level is not None:
            level = None if args.thought_level.lower() == "none" else args.thought_level
        built[model] = {
            "thoughtLevel": level,
            "cursor": (prev.get("cursor") or 0) % len(slots) if slots else 0,
            "slots": slots,
        }
    models = {**kept, **built}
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

    # Remove managed profiles that are no longer in any pool (this also retires the
    # oc-go-<N> profiles of the single-model versions). Scan the directory rather
    # than the old state, so orphans go too if state.json was lost.
    removed = []
    for path in sorted(agents_dir.glob("*.md")):
        if path.stem in active_names or not path.stem.startswith(PROFILE_PREFIX) or not is_managed(path):
            continue
        try:
            path.unlink()
            removed.append(path.stem)
        except OSError:
            pass

    changed = []
    for model, entry in built.items():
        for s in entry["slots"]:
            path = agents_dir / f"{s['profile']}.md"
            content = render_profile(s, entry["thoughtLevel"])
            old = path.read_text(encoding="utf-8") if path.is_file() else None
            if old != content:
                atomic_write(path, content)
                changed.append(s["profile"])

    state["slotOf"] = slot_of
    state["models"] = models
    save_state(args.state, state)

    if not wanted:
        log("warning: no enabled OpenCode Go provider or model found; no profiles written")
    for model, entry in built.items():
        log(f"model {model}  thought level: {entry['thoughtLevel'] or 'model default'}  pool: {len(entry['slots'])}")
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
        level = entry["thoughtLevel"] or "model default"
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
        tiers = rank_slots(slots, usage, state["picked"], args.reserve)
        usable = [s for tier, s in tiers if tier < 3]
        if not usable:
            resets = ", ".join(
                f"{s['profile']} at {earliest_reset(usage[s['providerId']]['windows'])}" for _, s in tiers
            )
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
                note(f"{s['profile']}: skipped, rate-limited (resets at {earliest_reset(usage[s['providerId']]['windows'])})")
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
    pids = sorted(set(names) | set(slot_of) | set(keys), key=lambda p: (slot_of.get(p, 10 ** 6), p))
    if not pids:
        raise SystemExit("error: no OpenCode Go providers found; run `sync` first")

    results = []
    usage = fetch_usage_map(keys, pids, state["usageCache"], args.refresh)
    save_state(args.state, state)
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
            log(f"  {win:<8} {str(w.get('percent')):>3}% used  status={w.get('status')}  resetsAt={w.get('resetsAt')}")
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
                   help="reasoning level for --model (e.g. high); remembered; 'none' removes it")

    sub.add_parser("status", help="show every model's profiles, thought level and round-robin cursor")

    n = sub.add_parser("next", help="pick profiles for a model: most allowance left first (default) or round-robin")
    n.add_argument("count", nargs="?", default="1",
                   help="number of picks, or 'each' for one per account that is not rate-limited")
    n.add_argument("--model", default=None,
                   help=f"model to pick for (default: {DEFAULT_MODEL}, or the only synced model)")
    n.add_argument("--by", choices=("usage", "rr"), default="usage",
                   help="usage: rank by allowance left in the rolling/weekly/monthly windows; rr: round-robin")
    n.add_argument("--reserve", type=float, default=DEFAULT_RESERVE,
                   help=f"percent that must be left in every window to be a first-choice pick (default {DEFAULT_RESERVE})")
    n.add_argument("--refresh", action="store_true",
                   help=f"do not reuse usage fetched in the last {USAGE_CACHE_TTL} seconds")

    u = sub.add_parser("usage", help="fetch OpenCode Go usage limits for each account's API key")
    u.add_argument("--json", action="store_true", help="print raw JSON results")
    u.add_argument("--refresh", action="store_true",
                   help=f"do not reuse results fetched in the last {USAGE_CACHE_TTL} seconds")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "sync":
        return cmd_sync(args)
    if args.command == "status":
        return cmd_status(args)
    if args.command == "next":
        return cmd_next(args)
    if args.command == "usage":
        return cmd_usage(args)
    return 2


if __name__ == "__main__":
    sys.exit(main())

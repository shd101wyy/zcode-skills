#!/usr/bin/env python3
"""Sync ZCode subagent profiles for the OpenCode Go provider pool.

Each enabled OpenCode Go provider in ~/.zcode/v2/provider_config.json that
exposes deepseek-v4.1-flash gets a user-scope agent profile in ~/.zcode/agents
(oc-go-1.md, oc-go-2.md, ...). The Agent tool has no per-call model parameter,
so these profiles are how a subagent gets pinned to a specific OpenCode Go
account. `next` rotates through the pool round-robin using a cursor in
~/.zcode/cli/opencode-go-pool/state.json.
"""
import argparse
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_MODEL = "deepseek-v4.1-flash"
HOME = Path.home()
DEFAULT_PROVIDER_CONFIG = HOME / ".zcode" / "v2" / "provider_config.json"
DEFAULT_AGENTS_DIR = HOME / ".zcode" / "agents"
DEFAULT_STATE = HOME / ".zcode" / "cli" / "opencode-go-pool" / "state.json"

PROFILE_NAME_RE = re.compile(r"^oc-go-(\d+)$")
MANAGED_MARKER = "managed-by: opencode-go-pool"

USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
# Cloudflare rejects urllib's default User-Agent on this endpoint.
HTTP_USER_AGENT = "zcode-skills-opencode-go-pool/1.0"
USAGE_WINDOWS = ("rolling", "weekly", "monthly")

SYSTEM_PROMPT = """You are a general-purpose subagent running on the OpenCode Go provider pool.
Complete the task assigned by the caller using the tools available to you.
Be concise; report the result to the caller. Never create files unless the task requires it."""


def log(msg):
    print(msg)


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


def discover_pool(config_path, model):
    config = load_json(config_path)
    if not isinstance(config, dict):
        raise SystemExit(f"error: provider config not found or invalid: {config_path}")
    root = config.get("config") or {}
    rules = (root.get("providerConfigRules") or {}).get("providerRules") or []
    order = root.get("providerOrder") or []
    model_rules = (root.get("modelConfigRules") or {}).get("providerModelRules") or []

    def order_pos(pid):
        try:
            return order.index(pid)
        except ValueError:
            return len(order) + 1

    def is_opencode_go(rule):
        pid = str(rule.get("providerId") or "")
        name = str(rule.get("providerName") or "")
        template = str(rule.get("templateId") or "")
        hay = f"{pid} {name} {template}".lower()
        return "opencode-go" in hay or "opencode go" in hay

    def model_available(pid, rule_cfg):
        for mr in model_rules:
            if mr.get("providerId") != pid or mr.get("modelId") != model:
                continue
            mr_cfg = mr.get("config") or {}
            if mr_cfg.get("enabled") is False:
                return False
            if mr_cfg.get("enabled") is True:
                return True
        personal = rule_cfg.get("personalModelIds") or []
        order_ids = rule_cfg.get("modelOrder") or []
        return model in personal or model in order_ids

    pool = []
    for rule in rules:
        if rule.get("enabled") is False:
            continue
        if not is_opencode_go(rule):
            continue
        pid = str(rule.get("providerId") or "").strip()
        if not pid:
            continue
        rule_cfg = rule.get("config") or {}
        if not model_available(pid, rule_cfg):
            continue
        pool.append({
            "providerId": pid,
            "providerName": str(rule.get("providerName") or pid),
            "templateId": str(rule.get("templateId") or ""),
            "modelId": model,
        })
    pool.sort(key=lambda p: (order_pos(p["providerId"]), p["providerId"]))
    return pool


def opencode_go_provider_ids(config_path):
    """All enabled OpenCode Go provider ids, regardless of model availability."""
    config = load_json(config_path) or {}
    root = config.get("config") or {}
    rules = (root.get("providerConfigRules") or {}).get("providerRules") or []
    ids = []
    for rule in rules:
        if rule.get("enabled") is False:
            continue
        pid = str(rule.get("providerId") or "").strip()
        name = str(rule.get("providerName") or "").lower()
        template = str(rule.get("templateId") or "").lower()
        if pid and ("opencode-go" in pid.lower() or "opencode-go" in template or "opencode go" in name):
            ids.append(pid)
    return ids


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


def clean_text(value):
    return str(value).replace('"', "'").replace("\n", " ").strip()


def render_profile(slot, thought_level=None):
    name = slot["profile"]
    pid = slot["providerId"]
    model = slot["modelId"]
    desc = clean_text(
        f"OpenCode Go pool slot {slot['slot']} - provider {slot['providerName']} "
        f"({pid}), model {model}."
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


def load_state(state_path):
    state = load_json(Path(state_path))
    if not isinstance(state, dict):
        state = {}
    if not isinstance(state.get("slots"), list):
        state["slots"] = []
    if not isinstance(state.get("cursor"), int) or state["cursor"] < 0:
        state["cursor"] = 0
    state.setdefault("version", 1)
    return state


def save_state(state_path, state):
    atomic_write(Path(state_path), json.dumps(state, ensure_ascii=False, indent=2) + "\n")


def cmd_sync(args):
    pool = discover_pool(args.provider_config, args.model)
    agents_dir = Path(args.agents_dir)
    agents_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(args.state)
    old_by_pid = {s.get("providerId"): s for s in state.get("slots", []) if s.get("providerId")}

    # Reuse profile slot numbers from previous state; allocate fresh ones after max.
    used_nums = set()
    for s in state.get("slots", []):
        m = PROFILE_NAME_RE.match(str(s.get("profile") or ""))
        if m:
            used_nums.add(int(m.group(1)))
    next_num = max(used_nums) + 1 if used_nums else 1

    new_slots = []
    seen_nums = set()
    for p in pool:
        pid = p["providerId"]
        prev = old_by_pid.get(pid)
        if prev:
            m = PROFILE_NAME_RE.match(str(prev.get("profile") or ""))
            if m and int(m.group(1)) not in seen_nums:
                num = int(m.group(1))
            else:
                num = next_num
                next_num += 1
        else:
            num = next_num
            next_num += 1
        seen_nums.add(num)
        slot = dict(p)
        slot["slot"] = num
        slot["profile"] = f"oc-go-{num}"
        slot["modelId"] = args.model
        new_slots.append(slot)

    active_pids = {s["providerId"] for s in new_slots}
    removed = [s for s in state.get("slots", []) if s.get("providerId") not in active_pids]
    removed_profiles = []
    for s in removed:
        name = str(s.get("profile") or "")
        if not PROFILE_NAME_RE.match(name):
            continue
        path = agents_dir / f"{name}.md"
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="ignore")
                if MANAGED_MARKER in text:
                    path.unlink()
                    removed_profiles.append(name)
        except OSError:
            pass

    changed = []
    for slot in new_slots:
        path = agents_dir / f"{slot['profile']}.md"
        content = render_profile(slot, args.thought_level)
        old = path.read_text(encoding="utf-8") if path.is_file() else None
        if old != content:
            atomic_write(path, content)
            changed.append(slot["profile"])

    state["slots"] = new_slots
    state["modelId"] = args.model
    state["version"] = 1
    if new_slots:
        state["cursor"] = state["cursor"] % len(new_slots)
    else:
        state["cursor"] = 0
    save_state(args.state, state)

    log(f"pool: {len(new_slots)} provider(s) for {args.model}")
    for s in new_slots:
        log(f"  {s['profile']}: {s['providerId']} ({s['providerName']}) -> {s['providerId']}/{s['modelId']}")
    for pid in opencode_go_provider_ids(args.provider_config):
        if pid not in active_pids:
            log(f"  skipped: {pid} (model {args.model} not enabled/available)")
    if changed:
        log(f"written: {', '.join(changed)} ({agents_dir})")
    if removed_profiles:
        log(f"removed stale: {', '.join(removed_profiles)}")
    if not new_slots:
        log("warning: no OpenCode Go providers matched; no profiles written")
    return 0


def cmd_status(args):
    state = load_state(args.state)
    slots = state.get("slots", [])
    log(f"model: {state.get('modelId', DEFAULT_MODEL)}")
    log(f"cursor: {state.get('cursor', 0)}")
    log(f"pool: {len(slots)}")
    for i, s in enumerate(slots):
        mark = "*" if i == (state.get("cursor", 0) % len(slots)) else " " if slots else ""
        log(f"{mark} {s.get('profile')}: {s.get('providerId')} ({s.get('providerName')}) {s.get('modelId')}")
    return 0


def cmd_next(args):
    state = load_state(args.state)
    slots = state.get("slots", [])
    if not slots:
        raise SystemExit("error: pool is empty; run `sync` first")
    cursor = state.get("cursor", 0) % len(slots)
    picks = []
    for _ in range(args.count):
        picks.append(slots[cursor])
        cursor = (cursor + 1) % len(slots)
    state["cursor"] = cursor
    save_state(args.state, state)
    for s in picks:
        log(f"{s['profile']}\t{s['providerId']}\t{s['modelId']}\t{s['providerName']}")
    return 0


def cmd_usage(args):
    state = load_state(args.state)
    slots = state.get("slots", [])
    keys = provider_api_keys(args.provider_config)
    providers = []
    seen = set()
    for s in slots:
        pid = s.get("providerId")
        if pid and pid not in seen:
            seen.add(pid)
            providers.append((pid, s.get("providerName") or pid, s.get("profile") or ""))
    for pid in keys:
        if pid not in seen:
            seen.add(pid)
            providers.append((pid, pid, ""))
    if not providers:
        raise SystemExit("error: no OpenCode Go providers found; run `sync` first")

    results = []
    for pid, name, profile in providers:
        key = keys.get(pid)
        if not key:
            results.append({"providerId": pid, "providerName": name, "profile": profile,
                            "error": "no apiKey in provider config"})
            continue
        status, payload = fetch_usage(key)
        if status != 200 or not isinstance(payload, dict):
            results.append({"providerId": pid, "providerName": name, "profile": profile,
                            "error": str(payload)})
            continue
        usage = payload.get("usage") or {}
        windows = {}
        for win in USAGE_WINDOWS:
            w = usage.get(win) or {}
            windows[win] = {
                "status": w.get("status"),
                "percent": w.get("percent"),
                "resetsAt": w.get("resetsAt"),
            }
        results.append({"providerId": pid, "providerName": name, "profile": profile,
                        "usage": windows})

    if args.json:
        log(json.dumps(results, ensure_ascii=False, indent=2))
        return 0

    for r in results:
        tag = f"{r['profile']} " if r.get("profile") else ""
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

    s = sub.add_parser("sync", help="discover OpenCode Go providers and write agent profiles")
    s.add_argument("--model", default=DEFAULT_MODEL)
    s.add_argument("--thought-level", default=None, help="optional reasoning level (e.g. high)")

    sub.add_parser("status", help="show current pool slots and cursor")

    n = sub.add_parser("next", help="pick next N profiles round-robin and advance cursor")
    n.add_argument("count", nargs="?", type=int, default=1)

    u = sub.add_parser("usage", help="fetch OpenCode Go usage limits for each provider's API key")
    u.add_argument("--json", action="store_true", help="print raw JSON results")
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

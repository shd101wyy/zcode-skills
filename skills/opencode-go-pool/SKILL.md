---
name: opencode-go-pool
description: Use when the user wants to run work on every OpenCode Go provider/account in turn (round-robin), e.g. "spawn one deepseek-v4.1-flash subagent from each OpenCode Go provider", "spawn subagents from the OpenCode Go pool", "use the next OpenCode Go account", "check OpenCode Go usage limits/remaining quota", or when adding/removing OpenCode Go providers in the pool or changing its model. Covers syncing per-provider agent profiles, spawning subagents pinned to each provider, and reading each account's OpenCode Go usage limits from its API key.
---

# OpenCode Go provider pool

ZCode's `Agent` tool has **no per-call model parameter**: a subagent's model comes from its agent profile (or inherits the parent session's model). So to run subagents on specific OpenCode Go accounts, we keep one **user-scope agent profile per provider** in `~/.zcode/agents/` and rotate through them.

The helper script is `scripts/opencode_go_pool.py` next to this file. Run it with a Python 3 interpreter (`python3 -I` on macOS/Linux, `python -I` on Windows; if `python3` is missing, try `python`). Shell variables and functions don't carry over between Bash calls, so write the command out in full each time:

```bash
python3 -I "<this skill directory>/scripts/opencode_go_pool.py" <command>
```

Runtime state (slots + round-robin cursor) lives outside the skill, in `~/.zcode/cli/opencode-go-pool/state.json`. Override with `--state <path>` if needed.

## The fast path (profiles already synced)

The profiles are user-scope (`~/.zcode/agents/oc-go-<N>.md`), so they exist in every workspace and are listed in the session's "Available agent types" as `oc-go-1`, `oc-go-2`, ...

1. Check the session's available agent types (the ambient listing) or run:
   ```bash
   python3 -I "<this skill directory>/scripts/opencode_go_pool.py" status
   ```
2. If the user names a model and it isn't the pool's model (the `model:` line of `status`, or the model in a profile's description), switch first:
   ```bash
   python3 -I "<this skill directory>/scripts/opencode_go_pool.py" sync --model <model>
   ```
   - Rewrites every `oc-go-<N>` profile to that model. There is one pool, so the previous model is no longer available from it.
   - Fails without changing anything when no enabled OpenCode Go provider offers the model: enable it in Settings → Providers, then re-run.
   - Wait a turn before spawning (see Timing rule).
3. Pick slots round-robin:
   ```bash
   python3 -I "<this skill directory>/scripts/opencode_go_pool.py" next <N>
   ```
   - Prints `profile<TAB>providerId<TAB>modelId<TAB>providerName`, one per line, and advances the cursor.
   - For "one subagent from **each** provider", set `N` to the pool size (the `pool:` count from `status`). `next` wraps, so it still returns one per provider from any cursor.
4. Spawn one `Agent` tool call per line, **all in a single message** so they run concurrently, with `subagent_type` = the profile name (e.g. `oc-go-1`). Never pass a model — the profile pins it.
5. Report each subagent's answer plus the provider from the `next` line (profile → providerId).

Note: `status`/`next` are Bash calls, which may prompt for approval depending on the session's permission mode. If the session's agent listing already shows the pool profiles and the user just wants "one from each provider", you can skip `next` and use the listed `oc-go-*` profiles directly (one each) — `next` is for round-robin "next account" requests across turns.

## When the pool may have changed (sync)

Run sync when the user added/removed/disabled an OpenCode Go account, asked to refresh the pool, or asked for another model:

```bash
python3 -I "<this skill directory>/scripts/opencode_go_pool.py" sync --thought-level high
```

- Source of truth: `~/.zcode/v2/provider_config.json` → `config.providerConfigRules.providerRules`.
- A provider joins the pool when: `enabled !== false`, id/name/template contains `opencode-go` / `opencode go`, and the pool's model (default `deepseek-v4.1-flash`) is enabled or listed for it (`modelConfigRules.providerModelRules`, `personalModelIds`, `modelOrder`).
- Pool order follows `config.providerOrder`, then provider id.
- Writes/updates `~/.zcode/agents/oc-go-<N>.md` (marker `managed-by: opencode-go-pool`); stale managed profiles are removed. A provider keeps its slot number across syncs, even when it leaves the pool and comes back.
- `--model` and `--thought-level` are remembered from the previous `sync`, so pass them only to change them (`--thought-level none` removes the level). An explicit `--model` that no enabled OpenCode Go provider offers fails and leaves the pool unchanged.

### Timing rule

Agent profiles are snapshotted at the **start of a turn**. If `sync` just created a *new* profile file during this turn, the `Agent` tool reports `Agent type 'oc-go-N' not found` until the next turn.

- In a fresh session with existing profiles: spawn immediately; `sync` is a no-op.
- If a new provider was added and `sync` created a new profile: tell the user the profile is ready and ask them to send any message (e.g. "continue") so the next turn picks it up, then spawn.
- If `sync --model` switched the pool: wait the same way. This turn's snapshot was taken before the rewrite, so spawning now could use the old model.

## Commands

- `sync [--model deepseek-v4.1-flash] [--thought-level high|none]` — discover providers, write profiles, update state. Omitted flags reuse the previous `sync`'s values; an explicit `--model` that no provider offers fails without changing anything.
- `status` — show model, thought level, pool, cursor, and which slot is next (`*`).
- `next <N>` — print next N slots round-robin and advance the cursor.
- `usage [--json]` — query OpenCode Go's usage endpoint for each provider's API key: `rolling` (5-hour window, 20% of the monthly allowance), `weekly` (50%, resets Monday 00:00 UTC), `monthly`. `percent` is **used** (0–100), `status` is `ok` or `rate-limited`, `resetsAt` is ISO 8601. Use this before spawning when the user asks which account has headroom, or to skip a rate-limited account.

Global options: `--provider-config <path>`, `--agents-dir <path>`, `--state <path>`.

### Usage endpoint notes

- URL: `GET https://opencode.ai/inference/go/v1/usage`, header `Authorization: Bearer <apiKey>`.
- The script reads each provider's key from `provider_config.json` (`providerRules[].config.access.apiKey`) at runtime. It **never prints or logs the key** — do not echo provider config contents or pass keys on a command line.
- Cloudflare blocks Python's default urllib User-Agent (HTTP 403 `error 1010`); the script sets its own `User-Agent`. Anything else calling the endpoint (curl is fine) needs a non-default UA.
- All paid models share one allowance per account; a `rate-limited` window means switch to another slot (another account) or wait for `resetsAt`.

## Verifying which provider actually ran

After the subagents finish, check ZCode's session DB (read-only) for `model_usage`:

```bash
python3 -I -c "import sqlite3,os; p=os.path.expanduser('~/.zcode/cli/db/db.sqlite'); c=sqlite3.connect(f'file:{p}?mode=ro',uri=True); print(*c.execute(\"select session_id,provider_id,model_id,count(*) from model_usage where session_id like '%<agentId>%' group by 1,2,3\").fetchall(), sep='\n')"
```

Subagent child sessions are `sess_subagent_<agentId>`; `model_usage.provider_id` is the ground truth for which account was billed.

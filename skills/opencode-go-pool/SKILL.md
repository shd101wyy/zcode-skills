---
name: opencode-go-pool
description: Use when the user wants to run subagents on OpenCode Go accounts and models, e.g. "spawn one deepseek-v4.1-flash subagent from each OpenCode Go provider", "spawn subagents from the OpenCode Go pool", "use the next OpenCode Go account", "hard tasks go to one model and easy ones to another", "check OpenCode Go usage limits/remaining quota", "which account has the most allowance left", or when adding/removing OpenCode Go providers or models. Covers syncing per-model, per-provider agent profiles, picking the account with the most allowance left, spawning subagents pinned to each provider, and reading each account's OpenCode Go usage limits from its API key.
---

# OpenCode Go provider pool

ZCode's `Agent` tool has **no per-call model parameter**: a subagent's model comes from its agent profile. So for every model that is enabled on the OpenCode Go providers, we keep one **user-scope agent profile per provider** in `~/.zcode/agents/`, named `oc-go-<model>-<slot>`, and choose among the accounts by usage.

The helper script is `scripts/opencode_go_pool.py` next to this file. Run it with a Python 3 interpreter (`python3 -I` on macOS/Linux, `python -I` on Windows; if `python3` is missing, try `python`). Shell variables and functions don't carry over between Bash calls, so write the command out in full each time:

```bash
python3 -I "<this skill directory>/scripts/opencode_go_pool.py" <command>
```

State (slots, cursors, per-model thought level) lives outside the skill, in `~/.zcode/cli/opencode-go-pool/state.json`. Override with `--state <path>` if needed. Every command holds a lock next to that file while it runs, so sessions using the pool at the same time don't overwrite each other's picks. If another command still holds the lock after 30 seconds, the command goes on without it and says so.

## Pick and spawn

1. See what exists. Check the session's available agent types (the ambient listing) or run:
   ```bash
   python3 -I "<this skill directory>/scripts/opencode_go_pool.py" status
   ```
   Every synced model has one profile per provider that offers it, e.g. `oc-go-deepseek-v4.1-flash-1`, `oc-go-muse-ember-1.1-free-2`. The slot number belongs to the provider, so `-1` is the same account in every model.
2. Decide the model for each task: the model the user names, or — when the user gives a routing rule such as "hard tasks to deepseek, easy ones to muse-ember" — your own classification of each task. If a named model has no profiles, see the sync section below.
3. Pick accounts for that model, most allowance left first:
   ```bash
   python3 -I "<this skill directory>/scripts/opencode_go_pool.py" next <N|each> --model <model>
   ```
   - `N` picks, or `each` for one per account that isn't rate-limited. With no `--model`, `next` uses `deepseek-v4.1-flash` (or the only synced model).
   - Prints `profile<TAB>providerId<TAB>modelId<TAB>providerName<TAB>usage` per pick. `usage` is the percent used in the rolling/weekly/monthly windows, `usage unknown`, or `round-robin`. Warnings about skipped or low accounts go to stderr — relay them.
   - If every account is rate-limited, `next` fails and prints when each one has allowance again: wait, or tell the user.
4. Spawn one `Agent` tool call per line, **all in a single message** so they run concurrently, with `subagent_type` = the profile name. Never pass a model — the profile pins it.
5. Report each subagent's answer plus the provider it ran on (the `providerId` column).

`status`/`next` are Bash calls and may prompt for approval depending on the session's permission mode. Usage is requested at most once per account per minute and cached in `state.json` — successes and failures alike, whichever of `next` / `usage` asks first; `--refresh` forces a request.

## How accounts are ranked

`next` reads each account's usage from OpenCode Go. All models on an account share one allowance, split into three windows: `rolling` (5 hours, 20% of the monthly allowance), `weekly` (50%, resets Monday 00:00 UTC) and `monthly` (the full allowance). Because the windows hold different shares of the allowance, remaining percents are compared as **monthly-equivalent points**: rolling counts ×0.20 (max 20), weekly ×0.50 (max 50), monthly ×1.0 (max 100). An account's capacity is the least left in its tightest window in those points. Without the weighting, a well-used weekly or monthly window would look worse than an equally tight rolling window, and a fresh account would take every pick.

1. **Rate-limited** in any window: never picked.
2. **Healthy** — at least `--reserve` monthly-equivalent points (default 5) left in *every* window. The account with the most capacity (most left in its tightest window) goes first, so no window is run into the ground while another account has room. Accounts within `--tolerance` points (default 2, i.e. 10% of a rolling window) of that capacity count as equally full and take turns with it.
3. **Usage unknown** (no API key, the usage request failed). Used after the healthy ones and before the nearly exhausted ones.
4. **Nearly exhausted** — under the reserve in some window. Used only when nothing healthier is left, least used first.

Accounts with about the same capacity left take turns, least recently picked first, across models: within a tier, those within the tolerance of the fullest account go in that order. So a few similar accounts all get used instead of only the least used one — usage is reported in whole percents and lags behind running subagents, so without this one point of difference would give every pick to the same account. Usage is read when `next` runs, so it can't see subagents that are still running — for a batch, prefer one `next each` (or one `next <N>`) over many `next 1` calls. If no usage can be read at all (offline), `next` rotates by least-recently-used; `--by rr` is always plain round-robin.

## When something changed (sync)

Run sync when the user enabled or disabled a model or an OpenCode Go account, or a named model has no profiles:

```bash
python3 -I "<this skill directory>/scripts/opencode_go_pool.py" sync
```

- Plain `sync` covers **every model enabled on any OpenCode Go provider**: new models get profiles, models disabled everywhere lose them, stale profiles are removed. `sync --model <model>` touches only that model: it writes or removes that model's profiles and leaves every other model's alone.
- Source of truth: `~/.zcode/v2/provider_config.json` → `config.providerConfigRules.providerRules`. A provider is an OpenCode Go account when `enabled !== false` and its id/name/template contains `opencode-go` / `opencode go`. A model is enabled when it is in the provider's `personalModelIds` or has a model rule with `enabled: true` (a rule with `enabled: false` wins).
- A model that no enabled provider offers is refused: `sync --model X` fails, lists the enabled models and changes nothing. Ask the user to enable it in Settings → Providers first.
- Every profile carries a thought level, because ZCode refuses to start a subagent without one (`No reasoning level selected`). The level is per model: `sync --model <model> --thought-level <level>` sets it and it is remembered. A model without a setting falls back to a built-in default (`high` for `deepseek-v4.1-flash`, `enabled` for `muse-ember-1.1-free`); any other model gets no profiles and `sync` prints how to set one. ZCode's model list shows a model's valid levels — for `deepseek-v4.1-flash` that is `disabled` / `low` / `high` / `max`, for `muse-ember-1.1-free` it is `disabled` / `enabled`. `none` returns a model to its built-in default (a model without one gets no profiles until a level is set).
- Profiles carry the marker `managed-by: opencode-go-pool`. A file the tool didn't write is never replaced, and a provider keeps its slot number even after leaving and coming back. With nothing enabled, a plain `sync` removes the managed profiles but keeps slot numbers and thought levels.

### Timing rule

Agent profiles are snapshotted at the **start of a turn**. If `sync` just created a *new* profile file during this turn, the `Agent` tool reports `Agent type '…' not found` until the next turn.

- In a fresh session with existing profiles: spawn immediately; `sync` is a no-op.
- If `sync` created new profiles: tell the user they are ready and ask them to send any message (e.g. "continue") so the next turn picks them up, then spawn.

## Commands

- `sync [--model <model>] [--thought-level <level>|none]` — (re)build profiles for every enabled model, or for just `--model`; update state.
- `status` — show every model's profiles, thought level and round-robin cursor.
- `next <N|each> [--model <model>] [--by usage|rr] [--reserve <points>] [--tolerance <points>] [--refresh]` — pick profiles for one model, most allowance left first (in monthly-equivalent points); accounts within `--tolerance` points (default 2) of the fullest take turns.
- `usage [--json]` — for every OpenCode Go provider in the provider config, query OpenCode Go's usage endpoint with its API key: `rolling`, `weekly`, `monthly` with `percent` **used** (0–100), `status` (`ok` or `rate-limited`) and `resetsAt` (ISO 8601). Use it when the user asks which account has headroom or how much quota is left.

Global options: `--provider-config <path>`, `--agents-dir <path>`, `--state <path>`.

### Usage endpoint notes

- URL: `GET https://opencode.ai/inference/go/v1/usage`, header `Authorization: Bearer <apiKey>`.
- The script reads each provider's key from `provider_config.json` (`providerRules[].config.access.apiKey`) at runtime. It **never prints or logs the key** — do not echo provider config contents or pass keys on a command line.
- Cloudflare blocks Python's default urllib User-Agent (HTTP 403 `error 1010`); the script sets its own `User-Agent`. Anything else calling the endpoint (curl is fine) needs a non-default UA.
- All paid models share one allowance per account; a `rate-limited` window means switch to another account or wait for `resetsAt`.
- The docs state no rate limit for this endpoint. The script still asks at most once per account per minute and caches failures, so a rejected key is not re-queried on every call; a 429 is held for 10 minutes.
- HTTP `401` means the key is invalid, `403` that Go doesn't cover it. Such an account ranks as *usage unknown* — tell the user instead of retrying.
- Keys of one account share its allowance. Providers reporting the same billing-cycle reset are most likely one account; `next` and `usage` warn about it, because spreading work between them adds no headroom.

## Verifying which provider actually ran

After the subagents finish, check ZCode's session DB (read-only) for `model_usage`:

```bash
python3 -I -c "import sqlite3,os; p=os.path.expanduser('~/.zcode/cli/db/db.sqlite'); c=sqlite3.connect(f'file:{p}?mode=ro',uri=True); print(*c.execute(\"select session_id,provider_id,model_id,count(*) from model_usage where session_id like '%<agentId>%' group by 1,2,3\").fetchall(), sep='\n')"
```

Subagent child sessions are `sess_subagent_<agentId>`; `model_usage.provider_id` is the ground truth for which account was billed.

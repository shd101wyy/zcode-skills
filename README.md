# zcode-skills

Personal collection of skills for [ZCode](https://zcode.z.ai).

| Skill | What it does |
|---|---|
| [`opencode-go-pool`](skills/opencode-go-pool/SKILL.md) | Run subagents pinned to each OpenCode Go provider/account and model — one user-scope agent profile per model and provider, `next` picks the account with the most allowance left, `sync` to rescan providers and models. |

## Layout

```
skills/<name>/
  SKILL.md               # skill definition (frontmatter: name, description)
  scripts/               # helper scripts the skill runs
  tests/                 # stdlib unittest files; no network, no API keys
```

Skills are plain directories: `SKILL.md` plus any helper scripts. Runtime state and generated files never live inside a skill directory — the skill's `SKILL.md` says where they go (e.g. `~/.zcode/agents/`, `~/.zcode/cli/...`).

## Development

Run the tests from the repository root. They use only the standard library and need no network or API keys — the usage endpoint is replaced with a fake:

```bash
python3 -m unittest discover -s skills/opencode-go-pool/tests -v
```

GitHub Actions runs them on every push and pull request (`.github/workflows/ci.yml`).

## Quick start on a new machine

Prerequisites:

- **ZCode Desktop** installed and signed in, with at least one **OpenCode Go provider** configured (Settings → Providers). The skills read ZCode's local config at `~/.zcode/v2/provider_config.json` (same path on macOS, Linux and Windows).
- **Python 3**: macOS ships `python3` with the Xcode command line tools (`xcode-select --install` if missing) or `brew install python`; Linux has `python3`; on Windows use `python` (or `py -3`).

Then, from a terminal (or just ask the agent on that machine to do this):

```bash
git clone https://github.com/shd101wyy/zcode-skills.git ~/Workspace/zcode-skills
cd ~/Workspace/zcode-skills
./install.sh                                   # link skills into ~/.zcode/skills
python3 -I skills/opencode-go-pool/scripts/opencode_go_pool.py sync
python3 -I skills/opencode-go-pool/scripts/opencode_go_pool.py sync --model deepseek-v4.1-flash --thought-level high   # optional
```

On Windows PowerShell use `powershell -ExecutionPolicy Bypass -File .\install.ps1` and `python -I ...` instead. If `./install.sh` is not executable after cloning, run `bash install.sh`.

After that: **open a new ZCode session** (ZCode scans skills at session start), and the agent profiles (`oc-go-deepseek-v4.1-flash-1`, `oc-go-muse-ember-1.1-free-2`, ...) appear in the session's agent list from the next turn. Then ask:

> Use the opencode-go-pool skill to spawn one deepseek-v4.1-flash subagent from each OpenCode Go provider and ask them what time it is.

If the new machine has no OpenCode Go providers configured yet, `sync` warns that no profiles were written — configure the providers in ZCode and enable a model for each, then re-run `sync`.

## Install a skill

ZCode discovers skills from, in precedence order:

1. `skills.roots` entries in `~/.zcode/cli/config.json` (explicit roots)
2. `~/.zcode/skills/<name>/SKILL.md` (user scope)
3. `~/.agents/skills/<name>/SKILL.md`
4. `<repo>/.zcode/skills/<name>/SKILL.md`, `<repo>/.agents/skills/<name>/SKILL.md` (workspace scope)
5. enabled plugins

Pick one of the install methods below.

### Option A — installer (recommended: link to the repo, edits apply immediately)

From the repo root:

```bash
./install.sh            # macOS / Linux: symlink; Windows/Git Bash: runs install.ps1
./install.sh --copy     # copy files instead of linking
```

```powershell
# Windows PowerShell
powershell -ExecutionPolicy Bypass -File .\install.ps1          # link (symlink, else NTFS junction — no admin needed)
powershell -ExecutionPolicy Bypass -File .\install.ps1 -Copy    # copy files
```

The installer links every skill directory under `skills/` into `~/.zcode/skills/<name>`. On Windows it tries a symbolic link first and falls back to a directory junction (which works without Developer Mode / administrator rights). It refuses to overwrite a real directory unless `-Copy`/`--copy` is passed; links are removed without touching the repo target.

### Option B — manual copy

Copy a skill folder into `~/.zcode/skills/`:

```bash
cp -r skills/opencode-go-pool ~/.zcode/skills/
```

Re-run the copy after pulling repo updates.

### Option C — explicit root (no symlink, no copy)

Add the repo's `skills` directory to `~/.zcode/cli/config.json`:

```json
{
  "skills": {
    "roots": ["/Users/you/Workspace/zcode-skills/skills"]
  }
}
```

(Use `C:/Users/you/Workspace/zcode-skills/skills` on Windows.)

The root must contain skill directories (`<root>/opencode-go-pool/SKILL.md`). This is convenient when you keep several skills in one repo. Restart ZCode (or open a new session) after changing config.

### Verify the skill is loaded

- In a new session, the skill appears in the **skills available** notice / `/` menu.
- Ask the agent: `Use the opencode-go-pool skill to ...` and it should invoke `Skill` with `opencode-go-pool`.
- Or list from the shell: `ls ~/.zcode/skills/opencode-go-pool/SKILL.md`.

## Configure a skill

Some skills read configuration or generate files. Install the prerequisites and run the skill's setup (`sync`) before first use.

### `opencode-go-pool`

Prerequisites:

- **Python 3** on `PATH` (the helper script is stdlib-only; use `python3` on macOS/Linux, `python` on Windows).
- At least one **enabled OpenCode Go provider** in ZCode with a model enabled for it. Providers and their models are configured in **Settings → Providers** and read from `~/.zcode/v2/provider_config.json`.
- The path `~/.zcode/agents/` is ZCode's user-scope subagent profile directory (created automatically by `sync` if missing).

Build or refresh the profiles after enabling or disabling a model or an OpenCode Go account:

```bash
python3 -I <skill-dir>/scripts/opencode_go_pool.py sync
```

This discovers every model that is enabled on at least one OpenCode Go provider and writes one user-scope agent profile per provider that offers it. A model counts as enabled when it is in the provider's `personalModelIds` or has a model rule with `enabled: true` (a rule with `enabled: false` wins):

| Profile | Provider / model |
|---|---|
| `~/.zcode/agents/oc-go-deepseek-v4.1-flash-1.md` | `<provider-1>/deepseek-v4.1-flash` |
| `~/.zcode/agents/oc-go-deepseek-v4.1-flash-2.md` | `<provider-2>/deepseek-v4.1-flash` |
| `~/.zcode/agents/oc-go-muse-ember-1.1-free-1.md` | `<provider-1>/muse-ember-1.1-free` |
| ... | ... |

The profile's frontmatter pins the provider/model (`model: <providerId>/<model>`) — ZCode's `Agent` tool has no per-call model parameter, so this is the only way to make a subagent run on a specific OpenCode Go account. Profiles are marked `managed-by: opencode-go-pool`: stale managed profiles are removed when a provider or model disappears, and `sync` refuses to overwrite an `oc-go-*.md` it didn't write.

Profiles, the per-model thought level and the round-robin cursor are persisted in `~/.zcode/cli/opencode-go-pool/state.json` (outside the skill directory).

To use another model, enable it for each OpenCode Go provider in **Settings → Providers** and run `sync` (or `sync --model <model>` for just that model). If no enabled provider offers it, `sync --model` fails, lists the enabled models and leaves everything unchanged. Every profile carries a thought level, because ZCode refuses to start a subagent without one. The level is per model: `sync --model <model> --thought-level <level>` sets it and it is remembered; a model without a setting uses a built-in default (`high` for `deepseek-v4.1-flash`, `enabled` for `muse-ember-1.1-free`), and any other model gets no profiles until you set one — `sync` prints how. ZCode's model list shows a model's valid levels — for `deepseek-v4.1-flash` that is `disabled` / `low` / `high` / `max`, for `muse-ember-1.1-free` it is `disabled` / `enabled`; `none` returns a model to its built-in default (a model without one gets no profiles until a level is set). Slot numbers belong to the provider, so `-1` is the same account in every model. If nothing is enabled, a plain `sync` removes the managed profiles but keeps slot numbers and thought levels.

Useful script options:

```bash
python3 -I <skill-dir>/scripts/opencode_go_pool.py status
python3 -I <skill-dir>/scripts/opencode_go_pool.py next 2                                  # 2 picks for the default model, most allowance left first
python3 -I <skill-dir>/scripts/opencode_go_pool.py next each --model muse-ember-1.1-free  # one per account that is not rate-limited
python3 -I <skill-dir>/scripts/opencode_go_pool.py next 1 --by rr                         # plain round-robin
python3 -I <skill-dir>/scripts/opencode_go_pool.py next 2 --tolerance 0                    # only exactly equal capacity takes turns
python3 -I <skill-dir>/scripts/opencode_go_pool.py usage            # per-account usage limits
python3 -I <skill-dir>/scripts/opencode_go_pool.py usage --json
python3 -I <skill-dir>/scripts/opencode_go_pool.py sync --model deepseek-v4.1-flash --thought-level high
# global overrides:
python3 -I <skill-dir>/scripts/opencode_go_pool.py --provider-config <path> --agents-dir <path> --state <path> ...
```

`usage` prints the limits of every OpenCode Go provider in `provider_config.json`, from `https://opencode.ai/inference/go/v1/usage` (asked with each provider's own API key, which is never printed):

```
slot 1  opencode-go-responses (OpenCode Go (Responses))
  rolling    1% used  status=ok  resetsAt=2026-12-15T17:22:16.000Z
  weekly    30% used  status=ok  resetsAt=2026-12-21T00:00:00.000Z
  monthly   29% used  status=ok  resetsAt=2027-01-09T05:58:53.000Z
```

`percent` is **used** (0–100). `rolling` is the 5-hour window (20% of the monthly allowance), `weekly` resets Monday 00:00 UTC (50%), `monthly` is the full allowance. `status=rate-limited` means that window is exhausted.

`next` ranks accounts with these numbers. Because the windows hold different shares of the allowance, remaining percents are compared as **monthly-equivalent points**: rolling ×0.20 (max 20), weekly ×0.50 (max 50), monthly ×1.0 (max 100). An account's capacity is the least left in its tightest window in those points. Rate-limited accounts are never picked. Among the rest, the account with the most capacity goes first, so no window is run into the ground while another account has room — but accounts within 2 points of it (`--tolerance`, i.e. 10% of a rolling window) count as equally full and take turns, least recently picked first. A few accounts with similar capacity therefore all get used, not only the least used one: usage is reported in whole percents and lags behind running subagents, so one point of difference would otherwise give every pick to the same account. An account with less than 5 monthly-equivalent points left in any window (`--reserve`) is only used when nothing healthier exists, and an account whose usage can't be read (for example a rejected key) comes between the two. If no usage can be read at all, `next` falls back to rotating by least-recently-used; `--by rr` is always plain round-robin.

Usage is requested at most once per account per minute. `next` and `usage` share that cache in `state.json`, failures included, so a rejected key is not re-queried on every call; `--refresh` forces a request. OpenCode documents no rate limit for the endpoint itself. A `401` means the key is invalid and a `403` that Go doesn't cover it — such an account ranks as *usage unknown*. Providers that report the same billing-cycle reset are most likely one account, whose keys share a single allowance; `next` and `usage` print a warning then. Commands lock `state.json` while they run, so sessions using the pool at the same time can't overwrite each other's picks; a command that still can't get the lock after 30 seconds goes on without it and says so.

**Timing rule:** ZCode snapshots agent profiles at the start of a turn. If `sync` created a *new* profile during the current turn, it becomes selectable from the next turn (send any message, e.g. "continue"), then spawn. Profiles that already existed are selectable immediately in a new session.

## Use

### `opencode-go-pool`

In a ZCode session, ask the agent:

> Use the opencode-go-pool skill to spawn one deepseek-v4.1-flash subagent from each OpenCode Go provider and ask them what time it is.

What the agent does:

1. Reads the available agent types (or runs `... opencode_go_pool.py status`) to see which models have profiles.
2. Runs `... opencode_go_pool.py next each` to pick one account per provider — most allowance left first, skipping any that are rate-limited.
3. Spawns one `Agent` call per pick in a single message, with `subagent_type` set to the profile name (`oc-go-deepseek-v4.1-flash-1`, ...).
4. Reports each subagent's answer plus which provider it ran on.

Several models in one request (enable each model for every OpenCode Go provider in **Settings → Providers** first, then `sync`):

> Use the opencode-go-pool skill to spawn subagents of model deepseek-v4.1-flash or muse-ember-1.1-free depending on the difficulty of the task — hard tasks go to deepseek. Tasks: ...

The agent classifies each task, runs `next <N> --model <model>` once per model, and spawns. All models coexist: each has its own profiles, one per provider.

Across turns:

> Use the opencode-go-pool skill to spawn the next 2 subagents from the pool on muse-ember-1.1-free and ask them what time it is.

Verify which provider a subagent actually used (ZCode session DB, read-only):

```bash
python3 -I -c "import sqlite3,os; p=os.path.expanduser('~/.zcode/cli/db/db.sqlite'); c=sqlite3.connect(f'file:{p}?mode=ro',uri=True); print(*c.execute(\"select session_id,provider_id,model_id,count(*) from model_usage where session_id like '%<agentId>%' group by 1,2,3\").fetchall(), sep='\n')"
```

Subagent child sessions are named `sess_subagent_<agentId>`; `model_usage.provider_id` is the ground truth for which account was billed.

## Uninstall

```bash
# Remove the installed skill (only the link; do NOT use rm -r on a junction)
rm ~/.zcode/skills/opencode-go-pool                         # libc symlink (macOS/Linux)
cmd /c "rmdir %USERPROFILE%\.zcode\skills\opencode-go-pool" # Windows junction/symlink (if not using Git Bash rm)
rm ~/.zcode/agents/oc-go-*.md                               # generated profiles (every oc-go-*.md, managed or not)
rm -r ~/.zcode/cli/opencode-go-pool                         # cursor/state
```

If you installed via `skills.roots` (Option C), also remove that entry from `~/.zcode/cli/config.json`.

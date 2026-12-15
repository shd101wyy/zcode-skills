# zcode-skills

Personal collection of skills for [ZCode](https://zcode.z.ai).

| Skill | What it does |
|---|---|
| [`opencode-go-pool`](skills/opencode-go-pool/SKILL.md) | Run subagents pinned to each OpenCode Go provider/account — one user-scope agent profile per provider, round-robin `next`, `sync` to rescan providers. |

## Layout

```
skills/<name>/
  SKILL.md               # skill definition (frontmatter: name, description)
  scripts/               # helper scripts the skill runs
```

Skills are plain directories: `SKILL.md` plus any helper scripts. Runtime state and generated files never live inside a skill directory — the skill's `SKILL.md` says where they go (e.g. `~/.zcode/agents/`, `~/.zcode/cli/...`).

## Quick start on a new machine

Prerequisites:

- **ZCode Desktop** installed and signed in, with at least one **OpenCode Go provider** configured (Settings → Providers). The skills read ZCode's local config at `~/.zcode/v2/provider_config.json` (same path on macOS, Linux and Windows).
- **Python 3**: macOS ships `python3` with the Xcode command line tools (`xcode-select --install` if missing) or `brew install python`; Linux has `python3`; on Windows use `python` (or `py -3`).

Then, from a terminal (or just ask the agent on that machine to do this):

```bash
git clone https://github.com/shd101wyy/zcode-skills.git ~/Workspace/zcode-skills
cd ~/Workspace/zcode-skills
./install.sh                                   # link skills into ~/.zcode/skills
python3 -I skills/opencode-go-pool/scripts/opencode_go_pool.py sync --thought-level high
```

On Windows PowerShell use `powershell -ExecutionPolicy Bypass -File .\install.ps1` and `python -I ...` instead. If `./install.sh` is not executable after cloning, run `bash install.sh`.

After that: **open a new ZCode session** (ZCode scans skills at session start), and the agent profiles (`oc-go-1`, `oc-go-2`, ...) appear in the session's agent list from the next turn. Then ask:

> Use the opencode-go-pool skill to spawn one deepseek-v4.1-flash subagent from each OpenCode Go provider and ask them what time it is.

If the new machine has no OpenCode Go providers configured yet, `sync` reports `pool: 0 provider(s)` — configure the providers in ZCode first, then re-run `sync`.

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
- At least one **enabled OpenCode Go provider** in ZCode with the chosen model (default `deepseek-v4.1-flash`) enabled/listed. Providers are configured in **Settings → Providers** and read from `~/.zcode/v2/provider_config.json`.
- The path `~/.zcode/agents/` is ZCode's user-scope subagent profile directory (created automatically by `sync` if missing).

Configure / refresh the pool after adding or removing an OpenCode Go account:

```bash
python3 -I <skill-dir>/scripts/opencode_go_pool.py sync --thought-level high
```

This discovers every enabled OpenCode Go provider that exposes the model and writes one user-scope agent profile per provider:

| Profile | Model |
|---|---|
| `~/.zcode/agents/oc-go-1.md` | `<provider-1>/deepseek-v4.1-flash` |
| `~/.zcode/agents/oc-go-2.md` | `<provider-2>/deepseek-v4.1-flash` |
| ... | ... |

The profile's frontmatter pins the provider/model (`model: <providerId>/deepseek-v4.1-flash`) — ZCode's `Agent` tool has no per-call model parameter, so this is the only way to make a subagent run on a specific OpenCode Go account. Profiles are marked `managed-by: opencode-go-pool`: stale managed profiles are removed when a provider disappears, and `sync` refuses to overwrite an `oc-go-<N>.md` it didn't write.

Pool slots, the round-robin cursor and the last `--model` / `--thought-level` are persisted in `~/.zcode/cli/opencode-go-pool/state.json` (outside the skill directory). Omit either flag to reuse the previous value; pass `--thought-level none` to drop the level.

To switch the pool to another model, enable it for each OpenCode Go provider in **Settings → Providers**, then run `sync --model <model>`. If no enabled provider offers it, `sync` fails and leaves the pool unchanged. Slot numbers belong to the provider and persist in `state.json`, so `oc-go-1` keeps meaning the same account across model switches.

Useful script options:

```bash
python3 -I <skill-dir>/scripts/opencode_go_pool.py status
python3 -I <skill-dir>/scripts/opencode_go_pool.py next 2
python3 -I <skill-dir>/scripts/opencode_go_pool.py usage            # per-account usage limits
python3 -I <skill-dir>/scripts/opencode_go_pool.py usage --json
python3 -I <skill-dir>/scripts/opencode_go_pool.py sync --model deepseek-v4.1-flash --thought-level high
# global overrides:
python3 -I <skill-dir>/scripts/opencode_go_pool.py --provider-config <path> --agents-dir <path> --state <path> ...
```

`usage` prints each OpenCode Go account's limits from `https://opencode.ai/inference/go/v1/usage` (keyed by the API key already in `provider_config.json`; the key is never printed):

```
oc-go-1 opencode-go-responses (OpenCode Go (Responses))
  rolling    1% used  status=ok  resetsAt=2026-12-15T17:22:16.000Z
  weekly    30% used  status=ok  resetsAt=2026-12-21T00:00:00.000Z
  monthly   29% used  status=ok  resetsAt=2027-01-09T05:58:53.000Z
```

`percent` is **used** (0–100). `rolling` is the 5-hour window (20% of the monthly allowance), `weekly` resets Monday 00:00 UTC (50%), `monthly` is the full allowance. `status=rate-limited` means that window is exhausted.

**Timing rule:** ZCode snapshots agent profiles at the start of a turn. If `sync` created a *new* profile during the current turn, it becomes selectable from the next turn (send any message, e.g. "continue"), then spawn. Profiles that already existed are selectable immediately in a new session. A `sync --model` switch rewrites existing profiles; this turn's snapshot was taken before the rewrite, so spawn from the next turn there too.

## Use

### `opencode-go-pool`

In a ZCode session, ask the agent:

> Use the opencode-go-pool skill to spawn one deepseek-v4.1-flash subagent from each OpenCode Go provider and ask them what time it is.

What the agent does:

1. Reads the available agent types (or runs `... opencode_go_pool.py status`).
2. Runs `... opencode_go_pool.py next <N>` to pick `N` slots round-robin (for "each provider", `N` = pool size) and advances the cursor in `state.json`.
3. Spawns one `Agent` call per slot in a single message, with `subagent_type` set to the profile name (`oc-go-1`, `oc-go-2`, ...).
4. Reports each subagent's answer plus which provider it ran on.

Round-robin across turns:

> Use the opencode-go-pool skill to spawn the next 2 subagents from the pool and ask them what time it is.

Skip `next` when you just want one per provider and the profiles are already listed: the agent can use `oc-go-1`, `oc-go-2`, ... directly.

Another model (enable it for each OpenCode Go provider in **Settings → Providers** first):

> Use the opencode-go-pool skill to switch the pool to grok-4.7, then spawn one subagent from each OpenCode Go provider and ask them what time it is.

The agent runs `sync --model grok-4.7`, which rewrites every `oc-go-<N>` profile to that model — there is one pool, so the previous model is no longer available from it — and spawns from the next turn.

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

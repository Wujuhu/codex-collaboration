# codex-collaboration

[简体中文](README_ZH.md)

Bring local Codex into a coding agent’s work and **step in directly from Codex App whenever you need to**. The same skill works with Antigravity, Claude Code, Pi, OpenCode, and other local agents with Agent Skills or a shell. It supports Windows, macOS, and Linux with Python 3.9+ and uses only the Python standard library.

By default, `new` starts a short-lived `codex app-server --listen stdio://` to create an interactive `source: "vscode"` thread eligible for the default Codex App sidebar, automatically sets a concise telegraphic thread title via `thread/name/set` when `--title` is provided, calls `thread/unsubscribe`, and exits the server so the app can take over the thread writer lock. Use `writer_lock_released` to distinguish a confirmed release from an unverified one. The app’s account, project filters, and local history determine exactly where the thread appears.

Follow-up requests go through `codex queue` for Codex App to consume in the loaded thread. You can watch them run and type a correction, constraint, or question in that same thread. The synchronization cursor used by `sync` stays separate from the listener position used by `watch` and `send`. Before sending the next request, the agent reads the intervening user messages and Codex replies from the local rollout, so the conversation continues on the same Thread ID.

## Prerequisites

- **Python 3.9+** must be installed before using this skill (standard library only; no `pip` packages required). macOS and Linux usually ship with `python3`; on Windows, install Python 3.9+ first (for example `winget install Python.Python.3.12` or from [python.org](https://www.python.org/downloads/)).
- Local **Codex Desktop** or **Codex CLI** with `queue` and `app-server` support.

## Install with an agent (Recommended)

Replace `<TARGET_AGENT>` with the agent you want to install for (for example `Antigravity`, `Claude Code`, `Pi`, or `OpenCode`), then paste the whole prompt into your coding agent.

```text
Install the codex-collaboration skill for <TARGET_AGENT> from https://github.com/Wujuhu/codex-collaboration.

1. Clone or download https://github.com/Wujuhu/codex-collaboration (or use an existing local checkout if I gave you one). Copy the complete skills/codex-collaboration directory (including scripts and references) as a real directory named codex-collaboration into the default out-of-the-box global skills root for <TARGET_AGENT>—do not use a Windows directory junction for Antigravity, because Antigravity skips junctions when scanning directories on Windows:
   - Antigravity: ~/.gemini/config/skills (only use ~/.agents/skills if ~/.gemini/config/skills.json already registers it)
   - Claude Code: ~/.claude/skills (Claude Code does not scan ~/.agents/skills by default)
   - Pi: ~/.pi/agent/skills (or ~/.agents/skills)
   - OpenCode: ~/.config/opencode/skills
   - Other agents: the agent's documented global skills directory (for example ~/.agents/skills)
2. Verify that Python 3.9+ is available on this machine (on Windows, ignore the Microsoft Store `python.exe` stub). If Python 3.9+ is missing, tell me how to install it first (for example `winget install Python.Python.3.12` on Windows) and stop until Python is ready. Otherwise run python (or python3) <installed-skill>/scripts/codex_bridge.py doctor and report the selected executable, watcher backend, queue and App Server capabilities. If installation or doctor fails, report the actual error. Keep Codex’s global state and SQLite files read-only.
3. After the check, proactively give me a short guide tailored to <TARGET_AGENT>. Include a one-sentence trigger, how to choose a project or resume a Thread ID, how to open the thread in Codex App and step in, how to update the skill later, and how to troubleshoot runtime or discovery errors (noting if I need to refresh the skills panel or open a new session). Stop after installation and the guide. Wait for my instruction before starting or enqueueing a conversation.
```

## Manual install

Find your host agent below and run the commands for your OS. Each command copies `skills/codex-collaboration` into that host’s **out-of-the-box global skills root** (no extra configuration needed). Do not assume `~/.agents/skills` works for every host: Antigravity and Claude Code do **not** scan `~/.agents/skills` by default.

| Host | Default global skills root (out-of-the-box) | Auto-loads `~/.agents/skills`? | Host guide |
| --- | --- | --- | --- |
| Antigravity | `~/.gemini/config/skills` | No (requires `~/.gemini/config/skills.json`; copy real files on Windows) | [Antigravity](skills/codex-collaboration/references/hosts/antigravity.md) |
| Claude Code | `~/.claude/skills` | No | [Claude Code](skills/codex-collaboration/references/hosts/claude-code.md) |
| Pi | `~/.pi/agent/skills` | Yes | [Pi and shell agents](skills/codex-collaboration/references/hosts/pi-and-generic.md) |
| OpenCode | `~/.config/opencode/skills` | Yes (also checks `~/.claude/skills`) | [Pi and shell agents](skills/codex-collaboration/references/hosts/pi-and-generic.md) |
| Other agents | Host’s documented root (e.g. `~/.agents/skills`) | Depends on host | [Pi and shell agents](skills/codex-collaboration/references/hosts/pi-and-generic.md) |

Host documentation for skill discovery is available for [Claude Code](https://code.claude.com/docs/en/skills#choose-where-skills-load), [Pi](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/skills.md#add-it-to-pi), and [OpenCode](https://opencode.ai/docs/skills/#discovery).

### Antigravity

Target: `~/.gemini/config/skills/codex-collaboration`

Windows PowerShell:

```powershell
git clone https://github.com/Wujuhu/codex-collaboration.git
Set-Location codex-collaboration
$dst = Join-Path $HOME '.gemini/config/skills/codex-collaboration'
if (Test-Path -LiteralPath $dst) { throw "Skill already exists at $dst" }
New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
Copy-Item -LiteralPath 'skills/codex-collaboration' -Destination $dst -Recurse
python (Join-Path $dst 'scripts/codex_bridge.py') doctor
```

macOS / Linux (`bash` / `zsh`):

```bash
git clone https://github.com/Wujuhu/codex-collaboration.git
cd codex-collaboration
dst="$HOME/.gemini/config/skills/codex-collaboration"
if [ -e "$dst" ] || [ -L "$dst" ]; then
    printf 'Skill already exists at %s\n' "$dst" >&2
else
    mkdir -p "$(dirname "$dst")" &&
        cp -R skills/codex-collaboration "$dst" &&
        python3 "$dst/scripts/codex_bridge.py" doctor
fi
```

### Claude Code

Target: `~/.claude/skills/codex-collaboration`

Windows PowerShell:

```powershell
git clone https://github.com/Wujuhu/codex-collaboration.git
Set-Location codex-collaboration
$dst = Join-Path $HOME '.claude/skills/codex-collaboration'
if (Test-Path -LiteralPath $dst) { throw "Skill already exists at $dst" }
New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
Copy-Item -LiteralPath 'skills/codex-collaboration' -Destination $dst -Recurse
python (Join-Path $dst 'scripts/codex_bridge.py') doctor
```

macOS / Linux (`bash` / `zsh`):

```bash
git clone https://github.com/Wujuhu/codex-collaboration.git
cd codex-collaboration
dst="$HOME/.claude/skills/codex-collaboration"
if [ -e "$dst" ] || [ -L "$dst" ]; then
    printf 'Skill already exists at %s\n' "$dst" >&2
else
    mkdir -p "$(dirname "$dst")" &&
        cp -R skills/codex-collaboration "$dst" &&
        python3 "$dst/scripts/codex_bridge.py" doctor
fi
```

### Pi

Target: `~/.pi/agent/skills/codex-collaboration` *(Pi also auto-discovers `~/.agents/skills/codex-collaboration`)*

Windows PowerShell:

```powershell
git clone https://github.com/Wujuhu/codex-collaboration.git
Set-Location codex-collaboration
$dst = Join-Path $HOME '.pi/agent/skills/codex-collaboration'
if (Test-Path -LiteralPath $dst) { throw "Skill already exists at $dst" }
New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
Copy-Item -LiteralPath 'skills/codex-collaboration' -Destination $dst -Recurse
python (Join-Path $dst 'scripts/codex_bridge.py') doctor
```

macOS / Linux (`bash` / `zsh`):

```bash
git clone https://github.com/Wujuhu/codex-collaboration.git
cd codex-collaboration
dst="$HOME/.pi/agent/skills/codex-collaboration"
if [ -e "$dst" ] || [ -L "$dst" ]; then
    printf 'Skill already exists at %s\n' "$dst" >&2
else
    mkdir -p "$(dirname "$dst")" &&
        cp -R skills/codex-collaboration "$dst" &&
        python3 "$dst/scripts/codex_bridge.py" doctor
fi
```

### OpenCode

Target: `~/.config/opencode/skills/codex-collaboration`

Windows PowerShell:

```powershell
git clone https://github.com/Wujuhu/codex-collaboration.git
Set-Location codex-collaboration
$dst = Join-Path $HOME '.config/opencode/skills/codex-collaboration'
if (Test-Path -LiteralPath $dst) { throw "Skill already exists at $dst" }
New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
Copy-Item -LiteralPath 'skills/codex-collaboration' -Destination $dst -Recurse
python (Join-Path $dst 'scripts/codex_bridge.py') doctor
```

macOS / Linux (`bash` / `zsh`):

```bash
git clone https://github.com/Wujuhu/codex-collaboration.git
cd codex-collaboration
dst="$HOME/.config/opencode/skills/codex-collaboration"
if [ -e "$dst" ] || [ -L "$dst" ]; then
    printf 'Skill already exists at %s\n' "$dst" >&2
else
    mkdir -p "$(dirname "$dst")" &&
        cp -R skills/codex-collaboration "$dst" &&
        python3 "$dst/scripts/codex_bridge.py" doctor
fi
```

### Other Agent Skills or shell-only agents

Copy `skills/codex-collaboration` to your agent’s documented global skills directory (for example `~/.agents/skills/codex-collaboration`) and run `python <installed-skill>/scripts/codex_bridge.py doctor`. Shell-only agents can read [SKILL.md](skills/codex-collaboration/SKILL.md) and run the script directly from a local checkout.

After copying, refresh your agent’s skills panel or start a new session if the skill does not appear immediately.

This example shows a macOS `doctor` result with all queue capabilities available.

```json
{
  "status": "ok",
  "platform": "darwin",
  "watch_backend": "macos_kqueue",
  "codex_exe": "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex",
  "queue_supported": true,
  "resume_supported": true,
  "remote_supported": true,
  "app_server_supported": true
}
```

## Updating

Updating replaces only the skill files and does not touch `~/.codex/` history, projects, or state files. Wait for any active `watch` or `send` command to finish before replacing `codex_bridge.py`.

1. **Update with an agent prompt (recommended).** Replace `<TARGET_AGENT>` with your agent name and paste into your coding agent:

```text
Update the installed codex-collaboration skill for <TARGET_AGENT> to the latest version from https://github.com/Wujuhu/codex-collaboration.

1. Locate the installed codex-collaboration skill directory for <TARGET_AGENT>.
2. Fetch or pull the latest version from https://github.com/Wujuhu/codex-collaboration, then replace the installed codex-collaboration directory cleanly with the latest skills/codex-collaboration files (if there are uncommitted local edits in the skill directory, report them first instead of overwriting).
3. Run python (or python3) <installed-skill>/scripts/codex_bridge.py doctor to verify the updated skill, summarize what changed, and keep ~/.codex/ read-only.
```

2. **Manual update.** Pull or download the latest repository, replace `<skills-root>/codex-collaboration` with `skills/codex-collaboration`, and re-run `doctor`:

```sh
cd /path/to/codex-collaboration
git pull --ff-only
# Replace <skills-root>/codex-collaboration with skills/codex-collaboration, then verify:
python <skills-root>/codex-collaboration/scripts/codex_bridge.py doctor
```

3. **Skill manager.** If installed via an Agent Skills CLI manager, run its update or reinstall command and re-run `doctor`.

## Walkthrough

1. **Bring in Codex.** Say “Ask Codex to review this migration plan,” “Use GPT to review this plan,” or “Have GPT-6.2 Astra review this plan with max reasoning.” All three use local Codex. Discussing model options or asking how to integrate the GPT API does not trigger a call.
2. **Choose where to work.** Specify a project, path, Recent or Thread ID to use it directly. Otherwise, the agent selects a project automatically only if exactly one project has the same path as the current workspace. If there’s no unique match, the agent asks you to choose.
3. **Open the shared thread.** The host names new threads after the task and adds its own prefix, for example `[CC] Review migration plan`. Find the thread in the Codex App project or Recent. Continuing a thread keeps its title.
4. **Step in from Codex App.** Type directly in that thread, for example, “Keep the migration reversible and leave API signatures unchanged.” You can ask questions or redirect the work. For a thread already open in the app, let the app consume the queue and leave ownership of the thread with the app.
5. **Continue with your host agent.** Tell Antigravity, Claude Code, Pi, or your other agent, “Use that constraint and continue with the rollout checklist.” The agent runs `sync` first, reads your note and Codex’s response, and sends the next request to the same Thread ID.

Short tasks start with `new`. For a long first turn with a specific model or reasoning level, the agent prefers background `new --timeout 0` with the actual task. If you want to open the thread and step in as early as possible, the agent can use `new --init-only`, then `sync` and `send` the task.

New threads inherit the local Codex defaults for model and reasoning effort. For a generic GPT request, the agent checks that the default is a GPT model. If “GPT-6.2” matches both Astra and Sol, the agent asks you to choose. New threads default to `read-only`. The agent uses `workspace-write` when you explicitly request edits.

If a named model cannot use the inherited reasoning effort, the agent uses the model's recommended level and tells you. If a model or effort you explicitly request is unavailable, the agent asks you to choose before sending the task.

Follow-ups reuse the thread when settings match. Asking only for a different reasoning level keeps the original model. If support is unclear, the agent checks before proceeding. A queued message cannot change the model, reasoning level or sandbox. To edit after a read-only review, start a `workspace-write` thread or change settings in Codex App and have the agent verify them.

Before switching models, increasing permissions or replacing a thread, the agent runs `sync` on the original. A replacement receives only the goal, constraints you added, decisions, open questions and original Thread ID.

When mentioning a Codex thread in the reply body, the agent uses its readable title instead of a raw Thread ID (unless you ask for the ID). The default footer follows the answer in your language on one line. GUI hosts use `<sub>...</sub>` and terminals use `*...*`.

<sub>Codex · Payment · [AG] Review payment callbacks · gpt-6.2-astra (max) · 38s · 01a2501f-1bc8-7690-a917-d95cc7b6e7ec</sub>

*Codex · Payment · [AG] Fix callback signatures · new · gpt-6.2-astra (high) · workspace-write · 24s · 01a2501f-1bc8-7690-a917-d95cc7b6e7ec*

The footer uses the confirmed project or Recent and title. It shows `new` only when a new thread is created and omits the status label on continued threads. Only the matching `turn_id` supplies `effective_model`, `effective_reasoning_effort`, `effective_sandbox` and `duration_ms` (or measured `elapsed_ms`). It shows `workspace-write` only when observed and omits unverified fields, read-only labels and approval policy. It never borrows requested settings or another turn's details.

You can say “Ask me which project to use this time, skip the title prefix and show only the model and full Thread ID” or hide the footer entirely. The agent still mentions when you can open a new thread in Codex App (`desktop_source_eligible: true`) and briefly flags fallbacks, timeouts, gaps, uncertain delivery or unverified lock release. The skill keeps no extra configuration file and does not automatically resume work or carry these preferences across sessions.

```mermaid
flowchart LR
    U["User asks Codex or GPT to do a task"] --> A["Host agent chooses a project or Thread ID"]
    A --> B["Create or bind the thread"]
    B --> C["User opens the thread in Codex App"]
    B --> S["Host reads new context with sync"]
    S --> W["Host sends with atomic send"]
    W --> C
    C --> D["User adds a correction or question"]
    D --> R["Local rollout records user messages and Codex replies"]
    R --> S
```

## Find a conversation or check an interrupted wait

Try “Find the migration review Claude Code joined, even if I renamed it. Check whether it finished without sending it again.” From the repository root, you can also run these commands. Replace `THREAD_ID` and `CORRELATION_ID` with the original `thread_id` and full `correlation_id`.

```sh
python skills/codex-collaboration/scripts/codex_bridge.py recent --agent claude-code --cwd .
python skills/codex-collaboration/scripts/codex_bridge.py pending --agent claude-code --cwd .
python skills/codex-collaboration/scripts/codex_bridge.py recover --thread THREAD_ID --tag CORRELATION_ID --wait 150
```

`recent` and `pending` check the most recently updated threads first, reading the last 512 KiB of each by default. `--limit` counts threads inspected, so a page may contain fewer matches or none. Use `--skip` for earlier threads or `--deep` to scan all readable records on the page.

`recent --search "migration plan"` matches a title or tagged request. Use the corresponding `tag` in `matching_tasks` for recovery. For a title-only match, check `history` to confirm the intended turn. If several turns share a tag or a receipt cannot be linked to an earlier result, `recover` reports `ambiguous`.

`recover` checks one delivery and supplies no sync cursor. Continue `sync` from your saved cursor to catch messages written while waiting. If you lost it, rebuild context with `history` before adopting its cursor. A null cursor allows a preview only. Keep sync cursors, tags, receipts and background task IDs separate by `thread_id`. Send one request at a time within a thread.

`pending` skips initialization handshakes. For queued items it reports `last_turn_status` and `queue_likely_paused` (`null` when evidence is insufficient). When `queue_likely_paused` is true, the previous turn was interrupted and the queue may be paused. Check in Codex App. If `send` times out with `target_seen: false` and `enqueued: null`, delivery is unknown. Check the original tag before taking further action.

The five-file skill scans Codex session records on demand. It adds no separate storage directory, configuration file, database or background service. An unfinished record does not prove a process is still running. Incomplete or compressed history and unreadable queues can leave the outcome unknown. `recover` never resends a message or restarts a process.

## Commands

Run the following subcommands with `python path/to/codex_bridge.py`, or `python3` on macOS or Linux when that is the installed Python command.

Use `--agent HOST` with `new`, `send` or `queue` to identify the sender. For `new --title`, the default prefixes are `antigravity` → `[AG]`, `claude-code` → `[CC]`, `pi` → `[Pi]`, `opencode` → `[OC]` and `codex` → `[Codex]`. Use either `--prefix LABEL` to customize the title prefix or `--no-prefix` to omit it. Existing scripts that omit `--agent` get no inferred host prefix.

With `--agent`, the bridge generates a tag or uses the fresh UUID you supply via `--tag`. For example, `--agent claude-code --tag <uuid>` produces `cc.<uuid>`. Keep the full returned `correlation_id` for follow-up checks. Older tags without a host prefix still work unchanged. The marker appears on the first line of the message and cannot authenticate the sender.

| Command | Purpose |
| --- | --- |
| `doctor` | Report the selected Codex binary (preferring full `queue` + `app-server` support), missing capabilities, and native watcher. |
| `projects --match PATH` | List Desktop projects and identify the matching workspace. |
| `open-project --path PATH` | Request project registration via Codex Desktop. Read the returned status to distinguish confirmed registration, a submitted launch, and an unavailable desktop. |
| `resolve-model --model NAME [--effort LEVEL] [--cwd PATH] [--thread ID]` | Match a generic GPT request or a named model against available models and check the requested effort. This read-only lookup returns `new_args` for `new` and, with `--thread`, guidance on reusing the thread. |
| `new [--cwd PATH] [--title TITLE] [--agent HOST] [--tag UUID] [--prefix LABEL \| --no-prefix] [--model SLUG] [--effort LEVEL] (--message-file FILE \| --init-only)` | Create an interactive thread, set its sidebar title via `thread/name/set`, and run the first turn (`--timeout 0` supported) or a fast `--init-only` handshake. Pass the exact model slug to `--model`. Set reasoning effort with `--effort`. Omit `--cwd` for Recent. |
| `rename --thread ID --title TITLE` | Rename an existing local Codex thread via `thread/name/set` without acquiring its writer lock. |
| `list [--cwd PATH] [--search TEXT] --limit 8` | List recent local threads (with optional workspace, keyword search, and `--skip` pagination) including compressed entries. |
| `recent [--agent HOST] [--cwd PATH] [--search TEXT] [--limit 5] [--skip 0] [--deep]` | Find signs of participation in title prefixes and message tags. Tags can still identify a thread after a manual rename. |
| `pending [--agent HOST] [--cwd PATH] [--limit 20] [--skip 0] [--deep] [--no-queue]` | Find tagged deliveries with no confirmed end or still in the queue. Use `--no-queue` to check history alone. |
| `recover --thread ID --tag TAG [--queue-id ID] [--wait 150]` | Check the original delivery once by default. If it is running or queued with no sign of a paused queue or history gap, `--wait 150` keeps listening for up to 150 seconds. |
| `history --thread ID [--turns 5]` | Read local rollout shards first, fetching missing metadata as needed. Without readable local history, page through App Server turns for a preview without a sync cursor. |
| `status --thread ID [--tag TAG] [--queue-id ID]` | Diagnose a tagged delivery, queue receipt, or latest observed turn (`completed`, `in_progress`, `queued` when supported, `pending_or_unknown`, `gap`) including `last_turn_status` and `queue_likely_paused`, without blocking or taking a writer lock. |
| `find --thread ID` | Resolve a thread’s rollout and return its synchronization cursor when readable. |
| `sync --thread ID --cursor-file FILE` | Read newly recorded messages and return the next synchronization cursor. |
| `queue --thread ID [--agent HOST] [--tag TAG] --message-file FILE` | Low-level one-shot enqueue. Prefer atomic `send` for normal turns. |
| `watch --thread ID --resume-state-file FILE` | Native filesystem watcher, primarily for resuming a timed-out `send` or `watch` via `resume_state`. |
| `send --thread ID [--agent HOST] [--tag TAG] [--require-sandbox MODE] --cursor-file FILE --message-file FILE` | Arm the watcher, check the synced cursor, enqueue once and wait. Gaps and unread human or agent input require another sync. An interrupted previous turn blocks delivery unless explicitly allowed with `--allow-interrupted`. |

For edits, `send --require-sandbox workspace-write` checks the latest observed sandbox. A mismatch (`sandbox_mismatch`) or an unknown mode (`sandbox_unknown`) prevents enqueueing. This check grants no permissions.

Antigravity and Claude Code run `send` in the background. Pi and shell-only hosts run it synchronously. For manual recovery with a saved `resume_state`, check `status` first. If needed, save just that object to `watch-resume.json` and run `watch --thread ID --resume-state-file watch-resume.json`. Advance the separate synchronization cursor only after reading each `sync` page, continuing while `has_more` is true.

## Design boundaries and troubleshooting

- The bridge reads `.codex-global-state.json` for local discovery and leaves that file and the SQLite databases to Codex. Project registration, thread creation, and queueing use Codex’s own commands or interfaces.
- The user opens the thread in Codex App. The bridge uses native file notifications and direct Codex interfaces without a reverse proxy or simulated GUI clicks and window switching.
- Use the Desktop connection for a thread the app has already loaded. Running a second App Server on that thread can cause writer lock contention. For an unloaded thread, follow the direct, loopback-only Headless procedure in the [skill](skills/codex-collaboration/SKILL.md) when the required capabilities are available.
- `doctor` can identify missing capabilities in an older CLI. Use the same binary, Codex home, and session store throughout a binding. If eligible history is missing or compressed, open the thread in Codex App and use `find` to verify that the readable rollout is available. Inspect any reported rollout gap or unverified writer lock status before dispatching further work.
- The supported backends are Windows ReadDirectoryChangesW, macOS kqueue, and Linux inotify. The upstream bridge work has been exercised with native Windows watches and on an Apple silicon Mac with Python 3.9.6 and native kqueue. This repository adds native `send` scenarios to the test suite for each platform. The CI matrix is configured to exercise them. A Linux desktop handoff and live Codex account are outside the automated tests.

## Tests and CI

Run both commands from the repository root.

```sh
python -m py_compile skills/codex-collaboration/scripts/codex_bridge.py tests/test_codex_bridge.py
python tests/test_codex_bridge.py
```

The [CI workflow](.github/workflows/test.yml) runs both commands on Windows, macOS, and Linux with Python 3.9 and 3.12. Tests use temporary rollouts and simulated CLI processes, and exercise native filesystem events on the matching runner. Each test’s output identifies any platform-specific skips.

## Credits and license

Thanks to the contributors of [CCYYHHCYH/agy-codex-collaboration-skill](https://github.com/CCYYHHCYH/agy-codex-collaboration-skill), the MIT-licensed project that began this collaboration workflow. This repository is distributed under the [MIT License](LICENSE).

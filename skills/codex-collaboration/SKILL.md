---
name: codex-collaboration
description: >-
  Connect a coding agent to local OpenAI Codex on Windows, macOS, or Linux.
  Use when the user asks to collaborate with Codex, select or register a
  Codex Desktop project, create a conversation eligible for the Codex App
  sidebar, or continue the same conversation after the user intervenes in Codex App.
---

# Codex Collaboration

Use the [bridge script](scripts/codex_bridge.py) with Python 3.9+. Set `BRIDGE` to its installed path in the examples below. Use `python3` where that is the local Python command. Keep the same Codex executable, home, and sessions directory throughout a binding. Pass `--codex-bin`, `--codex-home`, or `--sessions-dir` to the commands that support them when using nondefault locations.

Load only the adapter for the active host.

- [Antigravity](references/hosts/antigravity.md)
- [Claude Code](references/hosts/claude-code.md)
- [Pi, OpenCode, and other shell-based agents](references/hosts/pi-and-generic.md)

## Choose a project or thread

If the user already specified a complete Thread ID, an explicit project path, or Recent, skip the generic menu and proceed directly. If the user asks by topic or title to continue an existing conversation in the current workspace (without pasting a UUID), run `list --cwd "<workspace>" --search "<keyword>" --limit 5` to find matching threads (do not add extra items to the primary menu); bind directly only on a unique exact title match—otherwise ask the user to confirm or choose among matches, and if none match, stay in the resume flow to accept another keyword or a complete Thread ID. Otherwise, run `projects --match "<workspace>"` for the current workspace, or `projects` when none is active. When multiple workspaces are active, use the one the user named or ask which one to use. If project discovery fails, report it and accept an absolute path, a Thread ID, or an explicit Recent choice.

Present the choices for the matching situation. Each menu lets the user enter a Thread ID through `Other`.

1. **Workspace matches a Codex project.** Offer a new thread in the matched project first, with its name and path. Also offer Recent and another existing project or a custom path.
2. **Workspace has no matching project.** Offer to register that workspace under its name and start a thread first, with its path. Also offer Recent and an existing project or a custom path.
3. **当前不在任何特定项目之下** (no specific workspace is active). Offer Recent first, then an existing project or a custom path. Omit the same-name project option.

Use the second menu to list all existing projects with their paths. Preserve the returned order and paginate only for a host limit. Omit project counts and unrelated recommendations. When the list is empty, open a separate prompt for an absolute path or Thread ID and offer to go back. In every `Other`, accept an absolute or home-relative local path and a complete Thread ID. Match a project name only when it is unique. Ask about ambiguous input before acting. Cancellation or an empty answer leaves the thread unbound.

## Create and bind

For a new project, run `open-project --path "<path>"`. Use `--git-init` when the user asks for Git initialization. A registered result confirms the project was read back. For `launch_submitted` or `timeout`, check `projects --match "<path>"` or ask the user to confirm the sidebar. A path-only start is available if they accept unconfirmed sidebar registration or Desktop is unavailable.

For a new thread, use `new --cwd "<path>" --title "<concise-title>" [--model "<slug>"] [--effort "<level>"] --sandbox read-only --message-file "<prompt-file>"`, or omit `--cwd` for Recent. Always derive and pass a concise, telegraphic `--title` automatically from the user's task (match the user's language, drop filler words, keep action + target + key qualifier, single line without trailing punctuation, roughly 8–18 Chinese characters or 3–7 English words; do not ask the user to name it). When the user specifies a model and reasoning level (e.g., `6.2 Astra max` / `6.2 Astramax`), check `~/.codex/models_cache.json` (`slug` and `supported_reasoning_levels`) and pass both `--model` and `--effort` explicitly so the thread does not silently inherit a heavier global default such as `ultra` from `config.toml`; verify `effective_model` and `effective_reasoning_effort` in the result. For heavy reasoning or long-running tasks (such as `max`/`ultra` analysis), avoid stuffing the heavy prompt into a short-timeout `new`: prefer initializing a clean thread first with `new --cwd "<path>" --title "<concise-title>" [--model "<slug>"] [--effort "<level>"] --sandbox read-only --init-only` (a few seconds, ends cleanly as `completed` and appears in the Codex App sidebar) and then delivering the heavy prompt via `send` + `watch` (whose timeouts never issue `turn/interrupt`), or pass `--timeout 0` to `new` when running the heavy first turn directly. Use `workspace-write` when the user explicitly asks Codex to edit. The default backend starts a short-lived official stdio App Server. It creates a desktop-eligible `source: "vscode"` when available, applies the title via `thread/name/set` (even when the first turn times out after creating a rollout), issues `thread/unsubscribe`, and exits. Check `desktop_source_eligible`, `project_membership`, `title_applied`, `writer_lock_released`, and `queue_likely_paused` for the observed state. The user can open the eligible thread from the appropriate Codex App project or Recent. When `thread_creation_uncertain` is true, check the app or `list` before trying again. Keep any returned `thread_id`, even for an incomplete or timed-out first turn—**however, if `turn_status` is `interrupted`/`aborted` or `queue_likely_paused` is `true`, do not silently queue follow-ups with `send` and wait**: Codex Desktop pauses queued messages on interrupted threads until the user clicks Continue in Codex App (ask the user to click Continue in Codex App, or start a fresh thread if the interrupted first turn produced no useful context).

When binding to an existing thread ID, run `history --thread "<thread-id>" --turns 5` (or `find --thread "<thread-id>"` when only rollout location and cursor are needed) to obtain verified metadata (`title`, `project_name`), recent context across shards, and the initial `cursor`. If `history` returns `cursor: null`, treat it as a read-only preview that cannot enter `sync`/`send` until a readable local rollout is available. If `complete` is `false`, note that older compressed or unpaged history was not read. On `compressed`, ask the user to resume the thread so Codex can materialize the text rollout. On `not_found`, verify the ID and the local store. Only call `rename --thread "<thread-id>" --title "<concise-title>"` on an existing thread when the user explicitly asks to rename it (calls `thread/name/set` directly without acquiring the thread writer lock). Keep a binding identifier so delayed output from a prior binding can be ignored.

## Sync, then send

1. Before each follow-up, save the current `cursor` object to a UTF-8 file and run `sync --thread "<thread-id>" --cursor-file "<file>"`. Incorporate `desktop_or_human` messages and the matching Codex replies. Advance only to the returned `cursor` after reading a page. Repeat until `has_more` is false. If `gap` or `blocked` indicates missing context, resolve it before depending on that history.
2. Record a unique tag such as a UUID and save the latest synced `cursor` object to a UTF-8 file. Pass `--cursor-file` to one atomic `send` invocation (in the background on hosts that support background tasks, or synchronously on shell-only hosts). Prefer a UTF-8 message file for long or multiline prompts.

   ```bash
   python "$BRIDGE" send --thread "<thread-id>" --tag "<tag>" --cursor-file "<sync-cursor-file>" --message-file "<prompt-file>" --timeout 150
   ```

   If `send` returns `status: "resync_required"` (rollout gap or new desktop/human messages arrived since the last sync), nothing was enqueued—run `sync`, absorb the new context, and then decide the next send. If `send` returns `status: "queue_paused_likely"` (`reason: "last_turn_interrupted"`, `enqueued: false`), nothing was enqueued because the previous turn ended as `interrupted`/`aborted` and Codex Desktop pauses queued items until Continue is clicked—ask the user to click Continue in Codex App (or start a fresh thread; only pass `--allow-interrupted` if the user explicitly wants to queue anyway).
3. Consume the result only if it belongs to the current binding, thread, and tag. An `enqueued` value of `true` is a queue receipt (keep `queue_id` with the pending delivery). Report a matching `completed`, `failed`, or `aborted` turn when it arrives. A value of `null` means the delivery outcome is uncertain. Keep the original tag and continue observing that turn. For `false`, report the error and any nested `queue` diagnostics, then correct the cause before another send.
4. If the result includes `resume_state`, save just that object as UTF-8 JSON and resume with `watch --thread "<thread-id>" --tag "<tag>" --resume-state-file "<file>" --timeout 150`. After an interrupted host wait or restart, run `status --thread "<thread-id>" --tag "<tag>" [--queue-id "<queue-id>"] --cursor-file "<sync-cursor-file>"` first (pass `--tag` to inspect a specific delivery, `--queue-id` alone for a queue-receipt check, or neither for the latest observed turn) to check whether the turn already finished, is in progress, is still queued (when supported by the local App Server), or remains unknown before reattaching `watch`. When `status` returns `queued` (or `send` times out) with `target_seen: false`, inspect `last_turn_status` and `queue_likely_paused` to distinguish two causes and tell the user clearly: (1) `queue_likely_paused: true` (`last_turn_status: "interrupted"`) means the previous turn was interrupted and Codex Desktop paused the queue—the user must click Continue in Codex App; (2) `queue_likely_paused: false` means the thread is likely not open/loaded in Codex App yet (or an earlier turn is still running). A timeout or uncertain receipt is insufficient reason to queue the prompt again.

Keep the `sync` cursor separate from the listener state. An `end_offset` from `send` or `watch` is for listening. The next `sync` must start from its own previously saved cursor to pick up human messages written while listening.

Continue using the same thread for follow-ups on the same task, honoring new user instructions from either interface. Before sending another prompt, resolve any pending delivery. On pause, disconnect, or rebind, retire the current binding and use the adapter to stop its owned wait task if appropriate. Stopping a wait cannot withdraw a queue item.

## Thread footer

After each Codex turn, present the substantive answer first and append a single-line compact footer at the bottom (use `<sub>...</sub>` in HTML-capable GUI hosts; use Markdown italics `*...*` in plain-terminal hosts; match the user's language). Only display fields backed by observed tool output.

- **New thread (first turn)**: include `Codex:`, confirmed title (when present), location (project name or `Recent` / `最近聊天`), `new` (`新对话`; omit sandbox labels such as read-only or workspace-write), the full Thread ID without any `ID` prefix, and turn duration in seconds when available. Note that the user can open it from the Codex App sidebar to step in when `desktop_source_eligible` is `true`, and append a brief status note immediately if `exec` fallback, timeout, or unverified writer lock release occurred.
- **First bind to an existing thread**: include `Codex:`, verified title and project name only when observed (omit unknown title or project), `continue existing` (`继续旧对话`), the full Thread ID without any `ID` prefix, and turn duration in seconds when available. Append a brief status note only on timeout, rollout gap, or uncertain delivery.
- **Follow-up turns on the same thread**: keep it minimal with `Codex:`, thread title (when known), `continue …<last 8 chars of ID>` (`续聊 …<后8位ID>`; no `ID` prefix—use the **last 8 characters** because UUIDv7 shares its prefix within ~65.5s), and turn duration in seconds when available. Omit synced human message counts. Append a brief status note only on timeout, rollout gap, or uncertain delivery.

## Local execution boundaries

Use Codex's own CLI and App Server interfaces. Use the ordinary Desktop queue when the user has that thread open. For an unloaded thread, `--remote ws://127.0.0.1:<port> --resume` can target an already prepared official loopback App Server using the same Codex store. Start a separate server only when the thread has no active Desktop owner. The bridge performs no direct writes to `.codex-global-state.json` or Codex SQLite. Leave opening the thread and switching windows to the user.

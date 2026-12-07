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

If the user provided a complete Thread ID, go straight to binding. Otherwise, run `projects --match "<workspace>"` for the current workspace, or `projects` when none is active. When multiple workspaces are active, use the one the user named or ask which one to use. If project discovery fails, report it and accept an absolute path, a Thread ID, or an explicit Recent choice.

Present the choices for the matching situation. Each menu lets the user enter a Thread ID through `Other`.

1. **Workspace matches a Codex project.** Offer a new thread in the matched project first, with its name and path. Also offer Recent and another existing project or a custom path.
2. **Workspace has no matching project.** Offer to register that workspace under its name and start a thread first, with its path. Also offer Recent and an existing project or a custom path.
3. **当前不在任何特定项目之下** (no specific workspace is active). Offer Recent first, then an existing project or a custom path. Omit the same-name project option.

Use the second menu to list all existing projects with their paths. Preserve the returned order and paginate only for a host limit. Omit project counts and unrelated recommendations. When the list is empty, open a separate prompt for an absolute path or Thread ID and offer to go back. In every `Other`, accept an absolute or home-relative local path and a complete Thread ID. Match a project name only when it is unique. Ask about ambiguous input before acting. Cancellation or an empty answer leaves the thread unbound.

## Create and bind

For a new project, run `open-project --path "<path>"`. Use `--git-init` when the user asks for Git initialization. A registered result confirms the project was read back. For `launch_submitted` or `timeout`, check `projects --match "<path>"` or ask the user to confirm the sidebar. A path-only start is available if they accept unconfirmed sidebar registration or Desktop is unavailable.

For a new thread, use `new --cwd "<path>" --title "<concise-title>" --sandbox read-only --message-file "<prompt-file>"`, or omit `--cwd` for Recent. Always derive and pass a concise, telegraphic `--title` automatically from the user's task (match the user's language, drop filler words, keep action + target + key qualifier, single line without trailing punctuation, roughly 8–18 Chinese characters or 3–7 English words; do not ask the user to name it). Use `workspace-write` when the user explicitly asks Codex to edit. The default backend starts a short-lived official stdio App Server. It creates a desktop-eligible `source: "vscode"` when available, applies the title via `thread/name/set`, issues `thread/unsubscribe`, and exits. Check `desktop_source_eligible`, `project_membership`, `title_applied`, and `writer_lock_released` for the observed state. The user can open the eligible thread from the appropriate Codex App project or Recent. When `thread_creation_uncertain` is true, check the app or `list` before trying again. Keep any returned `thread_id`, even for an incomplete first turn.

Run `find --thread "<thread-id>"` on the selected or returned thread. Save its ID and `cursor` when `status` is `found`. If a newly bound thread has no title (or only a raw prompt snippet) or the user asks to retitle it, run `rename --thread "<thread-id>" --title "<concise-title>"` (calls `thread/name/set` directly without acquiring the thread writer lock; do not overwrite a user-chosen title unless requested). If the user asks to read existing history, start `sync` with `--path` and `--offset 0` instead. On `compressed`, ask the user to resume the thread so Codex can materialize the text rollout. On `not_found`, verify the ID and the local store. Keep a binding identifier so delayed output from a prior binding can be ignored.

## Sync, then send

1. Before each follow-up, save the current `cursor` object to a UTF-8 file and run `sync --thread "<thread-id>" --cursor-file "<file>"`. Incorporate `desktop_or_human` messages and the matching Codex replies. Advance only to the returned `cursor` after reading a page. Repeat until `has_more` is false. If `gap` or `blocked` indicates missing context, resolve it before depending on that history.
2. Record a unique tag such as a UUID and the latest synced rollout path and byte position. Pass them to one `send` invocation, synchronously or as one host background task. Prefer a UTF-8 message file for long or multiline prompts.

   ```bash
   python "$BRIDGE" send --thread "<thread-id>" --tag "<tag>" --path "<rollout-path>" --offset "<offset>" --message-file "<prompt-file>" --timeout 150
   ```

3. Consume the result only if it belongs to the current binding, thread, and tag. An `enqueued` value of `true` is a queue receipt. Report a matching `completed`, `failed`, or `aborted` turn when it arrives. A value of `null` means the delivery outcome is uncertain. Keep the original tag and continue observing that turn. For `false`, report the error and any nested `queue` diagnostics, then correct the cause before another send.
4. If the result includes `resume_state`, save just that object as UTF-8 JSON and resume with `watch --thread "<thread-id>" --tag "<tag>" --resume-state-file "<file>" --timeout 150`. For an interrupted command with no resume state, reattach `watch` from the recorded start position with the same tag and verify the existing delivery. A timeout or uncertain receipt is insufficient reason to queue the prompt again.

Keep the `sync` cursor separate from the listener state. An `end_offset` from `send` or `watch` is for listening. The next `sync` must start from its own previously saved cursor to pick up human messages written while listening.

Continue using the same thread for follow-ups on the same task, honoring new user instructions from either interface. Before sending another prompt, resolve any pending delivery. On pause, disconnect, or rebind, retire the current binding and use the adapter to stop its owned wait task if appropriate. Stopping a wait cannot withdraw a queue item.

## Local execution boundaries

Use Codex's own CLI and App Server interfaces. Use the ordinary Desktop queue when the user has that thread open. For an unloaded thread, `--remote ws://127.0.0.1:<port> --resume` can target an already prepared official loopback App Server using the same Codex store. Start a separate server only when the thread has no active Desktop owner. The bridge performs no direct writes to `.codex-global-state.json` or Codex SQLite. Leave opening the thread and switching windows to the user.

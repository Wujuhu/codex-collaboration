# Claude Code

Use the [core protocol](../../SKILL.md) from a local Claude Code session with shell access to the same Codex store as Codex App.

## Project selection with `AskUserQuestion`

Map the core primary choices to a single `AskUserQuestion` with a short header, `multiSelect: false`, and one option per applicable choice. Put the one applicable recommendation first. Include a Thread ID hint in the question and accept a path or UUID from the built-in `Other`. The no-workspace question uses 「当前不在任何特定项目之下」 in Chinese and omits same-name project creation.

For the existing project submenu, include each project name and path. Use the option description for the full path if a short name fits the label better. Page only to respect the tool's option limit. When the list is empty, open a separate question that asks for a path or Thread ID in `Other` and offers Back and Cancel. A cancelled or unanswered question leaves the thread unbound. Use the [text choices](pi-and-generic.md) if the tool is unavailable. [Claude Code question tools](https://code.claude.com/docs/en/tools-reference#askuserquestion-tool-behavior)

## Background command

Run the core `send` command with `Bash(run_in_background: true)` and keep the returned task ID with the bridge binding and tag. Use a shell timeout that allows the bridge to return its own JSON, for example `timeout: 180000` for a bridge listener timeout of 150 seconds. Read the task's completed output through `Read` on the returned output file, or the host tool for task output if that version exposes one. When background tasks are disabled, run `send` in the foreground with enough time for its own timeout. [Claude Code background commands](https://code.claude.com/docs/en/tools-reference#background-commands)

The split `watch` and `queue` path is available when the host can verify that the native watcher is registered before queueing. Background acceptance and completion notifications have separate meanings. Without the readiness signal, keep both operations in one `send` task.

On cancel or rebind, stop the bridge-owned task by ID with `TaskStop` where available, or use the local `/tasks` stop control. This stops the shell wait. An already accepted or uncertain queue item must be recovered with the original tag. [Claude Code tools reference](https://code.claude.com/docs/en/tools-reference)

## Thread footer

Render the core [thread footer](../../SKILL.md#thread-footer) as Markdown italics (`*...*`) so terminal sessions do not print raw `<sub>` tags.

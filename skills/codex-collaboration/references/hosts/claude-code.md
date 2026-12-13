# Claude Code

Use the [core protocol](../../SKILL.md) from a local Claude Code session with shell access to the same Codex store as Codex App.

## Project selection with `AskUserQuestion`

Use `--agent claude-code` on `new`, `send` and `queue`. Skip the picker for a unique automatic project match or an explicit destination unless the user asks to choose.

After a restart, use [previous work and recovery](../../SKILL.md#find-previous-work-or-recover-a-result) to find the original delivery with `recent` or `pending`. For this host's tasks filter by `claude-code`. Pass the full tagged ID to `recover`, never a host shell task ID.

Map the core primary choices to a single `AskUserQuestion` with a short header, `multiSelect: false`, and one option per applicable choice. Put the one applicable recommendation first. Include a Thread ID hint in the question and accept a path or UUID from the built-in `Other`. The no-workspace question uses 「当前不在任何特定项目之下」 in Chinese and omits same-name project creation.

For the existing project submenu, include each project name and path. Use the option description for the full path if a short name fits the label better. Page only to respect the tool's option limit. When the list is empty, open a separate question that asks for a path or Thread ID in `Other` and offers Back and Cancel. A cancelled or unanswered question leaves the thread unbound. Use the [text choices](pi-and-generic.md) if the tool is unavailable. [Claude Code question tools](https://code.claude.com/docs/en/tools-reference#askuserquestion-tool-behavior)

## Background command

Use `Bash(run_in_background: true)` for background `new` or `send`. Keep the task ID with the binding, thread and tag. Allow time for the bridge to return JSON, for example `timeout: 180000` for `send --timeout 150`. Read the returned output file with `Read` or use the host's task output tool. When background tasks are disabled, allow enough time in the foreground. [Claude Code background commands](https://code.claude.com/docs/en/tools-reference#background-commands)

On cancel or rebind, stop the bridge-owned task by ID with `TaskStop` where available, or use the local `/tasks` stop control. Stopping the wait leaves any accepted delivery in place. Check the original tag using the core recovery procedure. [Claude Code tools reference](https://code.claude.com/docs/en/tools-reference)

## Thread footer

Wrap the [single-line footer](../../SKILL.md#thread-footer) in Markdown italics (`*...*`), including the full Thread ID. Use the user's language.

# Pi, OpenCode, and other shell-based agents

Load the [core protocol](../../SKILL.md). Run the bridge through the host's local shell tool. Resolve the full script path once and pass paths as individual arguments using the current shell's quoting rules.

## Text selection

Use `--agent pi`, `--agent opencode` or `--agent codex` on `new`, `send` and `queue` when that host is active. Leave unknown hosts unlabeled unless the user specifies a prefix. Skip the picker for a unique automatic project match or an explicit destination unless the user asks to choose.

After a restart, use [previous work and recovery](../../SKILL.md#find-previous-work-or-recover-a-result) to find the original delivery with `recent` or `pending`. For this host's tasks filter by the active host ID. Pass the full tagged ID to `recover`, never a host shell task ID.

When the host has a native structured picker (such as OpenCode's `question` tool), map the core three scenarios directly to it. Otherwise show one short menu in chat and wait for a reply. Number the choices displayed for the current situation. Also say that the user can enter a Thread ID or an absolute path directly. Apply the core three scenarios and use 「当前不在任何特定项目之下」 for the no-workspace case in Chinese. Offer same-name creation only when a workspace exists without a matching Codex project.

If the user selects an existing project or a custom path, display a second menu with every project name and full path. For an empty list, send a new prompt asking for a path or a Thread ID and offer to return to the first menu. Keep project counts and unrelated recommendations out of the options. Accept an exact option number or route free text as `Other`.

## Synchronous send and recovery

Run the core `sync` before the follow-up. Then run the whole `send` command in one synchronous shell call. Give the shell call a longer timeout than the bridge, for example at least 180 seconds for `send --timeout 150`. If the shell has a hard cap, choose a shorter bridge timeout so its recovery JSON can return.

On bridge timeout, use the returned `resume_state`, if present, with `watch --resume-state-file`. If the shell stops before returning JSON, check the original tag with `status` or `recover` first. Keep the independent `sync` cursor. If it was lost, read `history` before accepting a new one.

## Thread footer

Render the [single-line footer](../../SKILL.md#thread-footer) in the user's language, including the full Thread ID. Use Markdown italics (`*...*`) in terminals and `<sub>...</sub>` in HTML-capable GUIs.

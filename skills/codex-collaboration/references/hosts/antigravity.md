# Antigravity

Use the [core protocol](../../SKILL.md). Resolve the workspace from Active Workspaces. When the active workspace is ambiguous, ask the user which path to use or accept a Thread ID before checking projects.

## Project selection with `ask_question`

Use `--agent antigravity` on `new`, `send` and `queue`. Skip the picker for a unique automatic project match or an explicit destination unless the user asks to choose.

After a restart, use [previous work and recovery](../../SKILL.md#find-previous-work-or-recover-a-result) to find the original delivery with `recent` or `pending`. For this host's tasks filter by `antigravity`. Pass the full tagged ID to `recover`, never a host shell task ID.

Use `question` and `options`. Let Antigravity supply `Other`. The bullets below describe option labels, with no number prefixes in the dialog.

- If the workspace matches a Codex project, ask 「选择 Codex 工作区（续接对话请在 Other 输入 Thread ID）」.
  - `(Recommended) 在「<matched_project.name>」下新建对话（<matched_project.root_path>）`
  - `不指定项目（在最近聊天新建对话）`
  - `其他已有项目 / 自定义路径新建项目`
- If the workspace has no match, ask 「选择 Codex 工作区（续接对话请在 Other 输入 Thread ID）」.
  - `(Recommended) 新建同名项目「<suggested_name>」并开新对话（<workspace>）`
  - `不指定项目（在最近聊天新建对话）`
  - `其他已有项目 / 自定义路径新建项目`
- If no specific workspace is active, ask 「当前不在任何特定项目之下，请选择方式（续接对话请在 Other 输入 Thread ID）」.
  - `(Recommended) 不指定项目（在最近聊天新建对话）`
  - `已有项目 / 自定义路径新建项目`

For the existing project choice, open a second `ask_question`. Ask 「选择 Codex 已有项目（自定义路径或 Thread ID 请在 Other 输入）」 and list all returned projects in order with labels `「<name>」（<root_path>）`. If the tool caps options, reserve a navigation choice and show the rest on subsequent pages. Keep `Other` available on every page. Project counts and unrelated recommendations stay out of all options.

If the project list is empty, open a separate `ask_question` asking for a path or Thread ID in `Other`, with a return option and a cancel option if the tool requires multiple choices. In each dialog, route an `Other` path or UUID through the [core selection rules](../../SKILL.md#choose-a-project-or-thread). If `ask_question` is unavailable, ask the same choices in text and wait for an answer.

## Background command

Use `run_command` with `WaitMsBeforeAsync: 500` for background `new` or `send`. Allow enough time for the command to finish and return JSON. For `send --timeout 150`, set `NotificationTimeoutSeconds: 180`. Keep the task ID with the binding, thread and tag, and accept only matching completion notifications.

Use `manage_task` to stop an owned wait task if the user cancels or rebinds. Treat cancellation after an attempted send as a delivery whose result may be uncertain, and follow the core `status` / `watch` recovery steps with the original tag if the user asks to recover it.

## Thread footer

Wrap the [single-line footer](../../SKILL.md#thread-footer) in `<sub>...</sub>`, including the full Thread ID. Use the user's language.

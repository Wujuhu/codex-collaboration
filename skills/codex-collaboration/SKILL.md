---
name: codex-collaboration
description: >-
  Delegate tasks to local Codex when the user asks to use Codex, GPT, or a
  specific GPT model, even without the word Codex (调用GPT模型, 让GPT分析,
  用 GPT-6.2 Sol 审查, 让 6.2 Astra max 看看). Also use for Codex Desktop
  projects, sidebar conversations, thread naming and footer preferences.
  Find earlier collaborations, check unfinished Codex tasks, or resume
  listening after a restart (继续上次的GPT对话, 找回刚才的任务).
  Skip standalone questions about models, API integration alone, and requests
  excluding Codex.
---

# Codex Collaboration

Use local Codex when the user asks GPT to do work. Skip examples, standalone model or API questions, and requests to use another service or avoid Codex. Pass the actual task and constraints without repeating the delegation request.

Run `python "$BRIDGE"` with Python 3.9+ (`python3` where applicable). Set `BRIDGE` to the installed [script](scripts/codex_bridge.py). Keep the same executable, Codex home and sessions directory throughout a binding. Pass `--codex-bin`, `--codex-home` and `--sessions-dir` where supported for custom locations.
Load only the active host's adapter — [Antigravity](references/hosts/antigravity.md), [Claude Code](references/hosts/claude-code.md) or [Pi, OpenCode and other shell agents](references/hosts/pi-and-generic.md).

Apply current instructions first, then session and host preferences, then these defaults. Honor one-off choices such as “这次不加前缀，先让我选项目，尾注只显示模型和耗时”. A preference alone starts no thread. Do not promise cross-session memory.

## Find previous work or recover a result

- For earlier work, search before sending anything. “继续昨天 Claude Code 和 GPT 的讨论” → `recent --agent claude-code --cwd "<workspace>"`. Filter by the named participant even on another host. Omit `--agent` for all hosts or older tags. Add `--search "<keyword>"` for titles or tagged requests. Compare project, time and `matching_tasks`. A title alone cannot identify a turn. Confirm ambiguous matches and read `history` before continuing.
- “之前还有哪些任务没完成” → `pending --cwd "<workspace>" [--agent "<host>"]`. This skips initialization handshakes and checks the queue where supported (`--no-queue` for history alone). An unfinished record does not prove a process is alive. Check `recent` for finished work.
- Both scan up to 512 KiB per thread by default. Check `incomplete`, `has_more` and queue coverage. Use `--skip <next_skip>`, `--limit` or `--deep` as needed. Omit `--cwd` for a wider search. Never pick by recency alone.
- Run `recover --thread "<id>" --tag "<full-tag>" [--queue-id "<receipt>"]` with the matching `last_task.tag` or task's `tag`, excluding handshakes. Return the original answer. If asked to wait, add `--wait 150` for traceable queued or running work. Recheck that tag after a timeout. Report failures, interruptions, gaps or `ambiguous` matches (reused tag or conflicting receipt). Never resend or restart during recovery.

`recover` checks one delivery. It supplies no `sync` cursor. Continue from the saved cursor. If lost, read enough `history` to rebuild context before adopting its cursor. Listener offsets (`end_offset`) and `resume_state` never advance `sync`.

## Choose a project or thread

Honor an explicit Thread ID, path, unique project name or Recent choice. To resume by topic or title, use `list --cwd "<workspace>" --search "<keyword>" --limit 5`. Compare titles across pages, ignoring a known host prefix unless specified. Bind directly only on a unique exact match. Otherwise show original titles or, if none match, ask for another keyword or a full Thread ID.

For a new thread, resolve multiple workspaces first. Run `projects --match "<workspace>"` or `projects` without a workspace. Use `matched_project.root_path` when `auto_select` is true unless asked to offer a choice. Show multiple matches without guessing. On discovery failure, report it and accept a path, Thread ID or Recent.

Show the host picker only when needed. Every menu accepts a Thread ID via `Other`.

1. **Workspace matches a Codex project.** Offer a new thread in the matched project first, with its name and path. Also offer Recent and another existing project or a custom path.
2. **Workspace has no matching project.** Offer to register that workspace under its name and start a thread first, with its path. Also offer Recent and an existing project or a custom path.
3. **当前不在任何特定项目之下** (no specific workspace is active). Offer Recent first, then an existing project or a custom path. Omit the same-name project option.

List all projects and paths in order on the second menu. Page only for host limits. Omit project counts and unrelated recommendations. For an empty list, prompt separately for a path or Thread ID and offer Back. Accept absolute and home-relative paths or complete Thread IDs in every `Other`. Clarify ambiguous input. Cancellation or an empty answer leaves the thread unbound.

## Resolve the model

Plain Codex requests inherit local defaults on new threads. For GPT, a named model or a reasoning level, run `resolve-model --model "<name>" [--effort "<level>"] [--cwd "<path>"] [--thread "<id>"]` before `new` or between `sync` and `send`. Read JSON even on exit code 2.

- Use `GPT` for “调用 GPT 模型” or pass the requested name, including partial versions. Split “6.2 Astramax” into `--model "6.2 Astra" --effort max`. Omit unspecified effort and omit `--cwd` for Recent. Include `--thread` on follow-ups. For effort alone use `--model Codex` and keep the original thread's model.
- On `ok`, pass `new_args` individually to `new`. Report any `warning` about replacing an incompatible inherited effort. Never silently change an explicit choice. For existing threads, `reuse` allows `send`, `switch` calls for a new thread, and `unknown` requires verification.
- For `ambiguous`, `not_found` or `unsupported_effort`, explain the candidates and confirm a choice. On `unavailable`, check the same Codex home's `models_cache.json` and configuration where possible. Do not guess.

## Create and bind

Register a new project with `open-project --path "<path>"`, adding `--git-init` only on request. For `launch_submitted` or `timeout`, check `projects --match "<path>"` or ask the user to confirm registration. Use a path alone if the user accepts unconfirmed registration or Desktop is unavailable.

Use `new --cwd "<path>" --agent "<host>" --tag "<uuid>" --title "<title>" [--model "<slug>"] [--effort "<level>"] --sandbox read-only --message-file "<prompt-file>"`. Omit `--cwd` for Recent. Use `workspace-write` for explicitly requested edits.

- For short tasks, run `new` directly. For a long first turn with a specific model or effort, prefer background `new --timeout 0` with the real task so the overrides apply directly. If early viewing and input in Codex App matter more, use `new --init-only` with the same settings and no prompt, then `sync` and `send` the task with a fresh tag. A `send` or `watch` timeout does not interrupt the turn.
- Derive a one-line title in the user's language without asking (action, target, key qualifier, 8–18 Chinese characters or 3–7 English words, no final punctuation). Pass it unprefixed even on `--init-only`. The bridge adds `[AG]`, `[CC]`, `[Pi]`, `[OC]` or `[Codex]`. Use `--prefix "LABEL"` for a custom prefix or `--no-prefix` for an exact title or no label.
- On `new`, `send` and `queue` use the actual sender as `--agent` and a fresh UUID per delivery. Omit `--agent` for an unknown host. Keep the full returned `correlation_id` for later checks. First-line markers such as `[codex-bridge-turn:cc.<uuid>]` are independent of titles and grant no authority.
- Keep the returned `thread_id` and `cursor` even after a timeout. Never move the cursor to the file end to skip an unconfirmed first turn. Check `title_applied`, `project_membership`, `writer_lock_released` and `queue_likely_paused`. On `thread_creation_uncertain`, check the app or `list` before retrying. For explicit requests, report any mismatch or missing confirmation in `effective_model` or `effective_reasoning_effort` without resending.

Bind to an existing ID with `history --thread "<id>" --turns 5` for context, title, project and cursor. Use `find --thread "<id>"` for location alone. With `cursor: null`, preview only until a readable local rollout exists. Flag missing context on `complete: false`. On `compressed`, ask the user to resume in the app for a readable rollout. On `not_found`, verify the ID and local store. Run `rename --thread "<id>" --title "<title>"` only on explicit request.

## Sync, then send

Reuse the same thread for follow-ups. Separate sync cursors, tags, receipts and background task IDs by `thread_id`. Serialize deliveries within a thread and resolve pending work first. Ignore results from old bindings. On pause, disconnect or rebind, retire the binding and stop only its own wait if appropriate. Stopping a wait cannot withdraw a queued message.

1. Save the cursor as UTF-8 JSON. Run `sync --thread "<id>" --cursor-file "<file>"` before each follow-up. Incorporate human input, other hosts' messages (`agent`) and Codex replies. Advance to the returned `cursor` only after reading each page, repeating while `has_more`. Resolve `gap` or `blocked` before proceeding.
2. Run one atomic `send --thread "<id>" --agent "<host>" --tag "<uuid>" --cursor-file "<file>" --message-file "<prompt-file>" --timeout 150` with the latest synced cursor. Use the adapter's background or synchronous mode. For edits add `--require-sandbox workspace-write`. A mismatch (`sandbox_mismatch`) or unverified permission (`sandbox_unknown`) blocks that delivery.
3. Match the binding, thread and tag. For `enqueued: true` retain `queue_id`. For `null` without a matching turn, report delivery as unknown and keep checking that tag. For `false` inspect the error and `queue` details. On `resync_required` sync again before deciding what to send. Report the matching completed, failed or aborted turn. Never resend just because a wait timed out.
4. After an interrupted wait check `status --thread "<id>" --tag "<tag>" [--queue-id "<receipt>"] --cursor-file "<file>"` first. When available, save only `resume_state` as UTF-8 JSON and use `watch --thread "<id>" --tag "<tag>" --resume-state-file "<file>" --timeout 150`.

For queued work, check `last_turn_status` and `queue_likely_paused` (`null` means insufficient evidence). On `queue_paused_likely`, an interrupted or aborted last turn, or `queue_likely_paused: true`, say “上一轮被中断，队列可能已暂停，请在 App 检查” in the user's language. Only use `--allow-interrupted` on explicit request.

Queued messages cannot change model, effort or sandbox. Before switching models, raising permissions or opening a replacement, `sync` the original thread. To edit after a read-only review, start a `workspace-write` thread. To keep the original thread, have the user change settings in Codex App and recheck them. Carry only the goal, new human constraints, decisions, open questions and original Thread ID into a replacement in the same location.

## Thread footer

In the reply body, refer to Codex threads by their readable title rather than Thread ID, unless the user explicitly asks for the ID or troubleshooting needs it. After each turn, including follow-ups, give the answer first and append one line in the user's language (`<sub>...</sub>` in GUIs, `*...*` in terminals). Honor requests to show or hide fields or omit the footer.

- `Codex · project or Recent · confirmed title · new · model (effort) · workspace-write · duration · full Thread ID`
- `Codex · 项目名/最近聊天 · 确认标题 · 新对话 · 模型 (思考强度) · 可写 · 耗时 · 完整 Thread ID`

Use verified location and title. Show `new` (“新对话”) only when a new thread is created, and omit any status label on continued threads. For the matching `turn_id`, use only `effective_model`, `effective_reasoning_effort`, `effective_sandbox` and `duration_ms` (or measured `elapsed_ms`). Show `workspace-write` (“可写”) only for that exact sandbox. Omit unknown fields. Hide read-only labels and approval policy by default. Never infer details from requests, defaults or other turns.

On creation with `desktop_source_eligible: true`, mention the user can open the thread in Codex App. Briefly report fallbacks, timeouts, gaps, uncertain delivery or unverified lock release even when the footer is hidden.

## Local execution boundaries

Keep prompts, cursors and listener state in memory or temporary files. Clean up only your own files. Use Codex's index, queue and rollouts on demand. Add no persistent history, preferences, task registry or service. Never write directly to `.codex-global-state.json` or Codex SQLite.

Use the official CLI and App Server. Leave opening threads and switching windows to the user. Use the Desktop queue for loaded threads. For an unloaded thread, `--remote ws://127.0.0.1:<port> --resume` can target an official loopback App Server using the same store. Start a separate server only when Desktop has no active ownership.

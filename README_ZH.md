# codex-collaboration

[English](README.md)

让本机 Codex 加入 Coding Agent 的工作，**你随时可以在 Codex App 里直接插话**。同一份技能适用于 Antigravity、Claude Code、Pi、OpenCode，以及支持 Agent Skills 或本地 Shell 的其他 Agent。支持 Windows、macOS 和 Linux，需要 Python 3.9 或更新版本，脚本只使用 Python 标准库。

`new` 默认通过短生命周期的 `codex app-server --listen stdio://` 创建交互源为 `source: "vscode"` 的线程，符合 Codex App 侧边栏的默认显示条件；传入 `--title` 时会顺带通过官方 `thread/name/set` 写入简洁的电报式标题，随后显式调用 `thread/unsubscribe` 并退出该服务，让 App 能接管线程写锁。可通过 `writer_lock_released` 核实释放状态。线程具体出现在哪里取决于 App 的账户、项目筛选和本地历史状态。

后续请求通过 `codex queue` 交给 Codex App，由它在已加载的线程中消费。你可以实时关注进展，并在同一个线程里直接补充要求、纠偏或提问。`sync` 使用的同步游标独立于 `watch` 和 `send` 的监听位置。Agent 下次投递前会从本地 rollout 读取这段时间的人工发言和 Codex 回复，继续沿用同一个 Thread ID。

## 前置要求

- 使用前请确保本机已安装 **Python 3.9 或更高版本**（仅用标准库，无需 `pip` 安装第三方包）。macOS 和 Linux 通常自带 `python3`；Windows 需先自行安装 Python 3.9+（例如执行 `winget install Python.Python.3.12` 或从 [python.org](https://www.python.org/downloads/) 下载）。
- 本机已安装支持 `queue` 与 `app-server` 的 **Codex Desktop** 或 **Codex CLI**。

## 交给 Agent 一键安装（推荐）

将 `<TARGET_AGENT>` 替换为你要安装的 Agent 名称（例如 `Antigravity`、`Claude Code`、`Pi`、`OpenCode`），再把整段提示发给你的 Coding Agent 即可。

```text
请从 https://github.com/Wujuhu/codex-collaboration 为 <TARGET_AGENT> 安装 codex-collaboration 技能。

1. 克隆或下载 https://github.com/Wujuhu/codex-collaboration（若我已提供本地路径则直接使用）。将完整的 skills/codex-collaboration 目录（包含 scripts 和 references）作为真实目录复制到 <TARGET_AGENT> 开箱即用的默认全局技能目录下并命名为 codex-collaboration（在 Windows 上不要对 Antigravity 使用目录联接 Junction，Antigravity 扫描时会跳过联接）：
   - Antigravity：~/.gemini/config/skills（仅当 ~/.gemini/config/skills.json 已显式登记 ~/.agents/skills 时才可用后者）
   - Claude Code：~/.claude/skills（Claude Code 默认不扫描 ~/.agents/skills）
   - Pi：~/.pi/agent/skills（或 ~/.agents/skills）
   - OpenCode：~/.config/opencode/skills
   - 其他 Agent：其文档指定的全局技能目录（例如 ~/.agents/skills）
2. 先检查本机是否存在可用的 Python 3.9+（Windows 注意区分 Microsoft Store 占位符 `python.exe`）。若未安装 Python 3.9+，先提示我安装 Python（例如 Windows 上 `winget install Python.Python.3.12`）并暂停等待装好后再继续；若已就绪，运行 python（或 python3）<已安装技能目录>/scripts/codex_bridge.py doctor，报告选中的 Codex 可执行文件、监听后端、队列和 App Server 能力。安装或自检失败时报告实际错误。Codex 全局状态和 SQLite 文件只读。
3. 自检结束后，主动给我一份适配 <TARGET_AGENT> 的简明用法。包括如何一句话触发、怎么选项目或用 Thread ID 续接、怎么在 Codex App 点开并随时介入、后续如何更新以及异常时怎么排查（并提示如需生效请刷新技能列表或新开会话）。完成安装和说明后停下，等我指示再新建对话或投递消息。
```

## 手动安装

在下方找到你使用的 Agent，直接复制对应系统的命令执行即可。每组命令都会将 `skills/codex-collaboration` 复制到该宿主**开箱即用、无需额外配置**的全局技能目录。注意不要默认把所有 Agent 都装进 `~/.agents/skills`：Antigravity 和 Claude Code 默认不会扫描该目录。

| 宿主 | 开箱默认全局路径（无需额外配置） | 是否默认加载 `~/.agents/skills` | 宿主说明 |
| --- | --- | --- | --- |
| Antigravity | `~/.gemini/config/skills` | 否（需在 `~/.gemini/config/skills.json` 登记；Windows 须复制真实文件） | [Antigravity](skills/codex-collaboration/references/hosts/antigravity.md) |
| Claude Code | `~/.claude/skills` | 否 | [Claude Code](skills/codex-collaboration/references/hosts/claude-code.md) |
| Pi | `~/.pi/agent/skills` | 是 | [Pi 与 Shell Agent](skills/codex-collaboration/references/hosts/pi-and-generic.md) |
| OpenCode | `~/.config/opencode/skills` | 是（全局同时兼容 `~/.claude/skills`） | [Pi 与 Shell Agent](skills/codex-collaboration/references/hosts/pi-and-generic.md) |
| 其他 Agent | 按宿主文档的全局根目录（如 `~/.agents/skills`） | 视宿主而定 | [Pi 与 Shell Agent](skills/codex-collaboration/references/hosts/pi-and-generic.md) |

有关技能发现机制，可查阅 [Claude Code](https://code.claude.com/docs/en/skills#choose-where-skills-load)、[Pi](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/skills.md#add-it-to-pi) 和 [OpenCode](https://opencode.ai/docs/skills/#discovery) 的官方说明。

### Antigravity

目标目录：`~/.gemini/config/skills/codex-collaboration`

Windows PowerShell：

```powershell
git clone https://github.com/Wujuhu/codex-collaboration.git
Set-Location codex-collaboration
$dst = Join-Path $HOME '.gemini/config/skills/codex-collaboration'
if (Test-Path -LiteralPath $dst) { throw "技能已存在：$dst" }
New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
Copy-Item -LiteralPath 'skills/codex-collaboration' -Destination $dst -Recurse
python (Join-Path $dst 'scripts/codex_bridge.py') doctor
```

macOS / Linux（`bash` / `zsh`）：

```bash
git clone https://github.com/Wujuhu/codex-collaboration.git
cd codex-collaboration
dst="$HOME/.gemini/config/skills/codex-collaboration"
if [ -e "$dst" ] || [ -L "$dst" ]; then
    printf '技能已存在：%s\n' "$dst" >&2
else
    mkdir -p "$(dirname "$dst")" &&
        cp -R skills/codex-collaboration "$dst" &&
        python3 "$dst/scripts/codex_bridge.py" doctor
fi
```

### Claude Code

目标目录：`~/.claude/skills/codex-collaboration`

Windows PowerShell：

```powershell
git clone https://github.com/Wujuhu/codex-collaboration.git
Set-Location codex-collaboration
$dst = Join-Path $HOME '.claude/skills/codex-collaboration'
if (Test-Path -LiteralPath $dst) { throw "技能已存在：$dst" }
New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
Copy-Item -LiteralPath 'skills/codex-collaboration' -Destination $dst -Recurse
python (Join-Path $dst 'scripts/codex_bridge.py') doctor
```

macOS / Linux（`bash` / `zsh`）：

```bash
git clone https://github.com/Wujuhu/codex-collaboration.git
cd codex-collaboration
dst="$HOME/.claude/skills/codex-collaboration"
if [ -e "$dst" ] || [ -L "$dst" ]; then
    printf '技能已存在：%s\n' "$dst" >&2
else
    mkdir -p "$(dirname "$dst")" &&
        cp -R skills/codex-collaboration "$dst" &&
        python3 "$dst/scripts/codex_bridge.py" doctor
fi
```

### Pi

目标目录：`~/.pi/agent/skills/codex-collaboration` *（Pi 也原生自动发现 `~/.agents/skills/codex-collaboration`）*

Windows PowerShell：

```powershell
git clone https://github.com/Wujuhu/codex-collaboration.git
Set-Location codex-collaboration
$dst = Join-Path $HOME '.pi/agent/skills/codex-collaboration'
if (Test-Path -LiteralPath $dst) { throw "技能已存在：$dst" }
New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
Copy-Item -LiteralPath 'skills/codex-collaboration' -Destination $dst -Recurse
python (Join-Path $dst 'scripts/codex_bridge.py') doctor
```

macOS / Linux（`bash` / `zsh`）：

```bash
git clone https://github.com/Wujuhu/codex-collaboration.git
cd codex-collaboration
dst="$HOME/.pi/agent/skills/codex-collaboration"
if [ -e "$dst" ] || [ -L "$dst" ]; then
    printf '技能已存在：%s\n' "$dst" >&2
else
    mkdir -p "$(dirname "$dst")" &&
        cp -R skills/codex-collaboration "$dst" &&
        python3 "$dst/scripts/codex_bridge.py" doctor
fi
```

### OpenCode

目标目录：`~/.config/opencode/skills/codex-collaboration`

Windows PowerShell：

```powershell
git clone https://github.com/Wujuhu/codex-collaboration.git
Set-Location codex-collaboration
$dst = Join-Path $HOME '.config/opencode/skills/codex-collaboration'
if (Test-Path -LiteralPath $dst) { throw "技能已存在：$dst" }
New-Item -ItemType Directory -Force -Path (Split-Path $dst) | Out-Null
Copy-Item -LiteralPath 'skills/codex-collaboration' -Destination $dst -Recurse
python (Join-Path $dst 'scripts/codex_bridge.py') doctor
```

macOS / Linux（`bash` / `zsh`）：

```bash
git clone https://github.com/Wujuhu/codex-collaboration.git
cd codex-collaboration
dst="$HOME/.config/opencode/skills/codex-collaboration"
if [ -e "$dst" ] || [ -L "$dst" ]; then
    printf '技能已存在：%s\n' "$dst" >&2
else
    mkdir -p "$(dirname "$dst")" &&
        cp -R skills/codex-collaboration "$dst" &&
        python3 "$dst/scripts/codex_bridge.py" doctor
fi
```

### 其他 Agent Skills 或纯 Shell Agent

将 `skills/codex-collaboration` 复制到该宿主文档指定的全局技能目录（例如 `~/.agents/skills/codex-collaboration`），然后运行 `python <已安装技能目录>/scripts/codex_bridge.py doctor`。纯 Shell Agent 也可直接阅读 [SKILL.md](skills/codex-collaboration/SKILL.md) 并从本地仓库目录运行脚本。

复制完成后，若界面中未立即出现该技能，刷新技能面板或新开一次会话即可。

以下示例展示 macOS 上 `doctor` 报告的可用队列能力。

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

## 更新

更新只会替换技能文件，不会改动 `~/.codex/` 中的历史对话、项目或状态数据。替换 `codex_bridge.py` 前，请先等正在执行的 `watch` 或 `send` 轮次结束。

1. **交给 Agent 一键更新（推荐）。** 将 `<TARGET_AGENT>` 替换为你的 Agent 名称后发给它：

```text
请从 https://github.com/Wujuhu/codex-collaboration 将 <TARGET_AGENT> 已安装的 codex-collaboration 技能更新到最新版本。

1. 定位 <TARGET_AGENT> 已安装的 codex-collaboration 技能目录。
2. 从 https://github.com/Wujuhu/codex-collaboration 拉取最新版本，并用最新的 skills/codex-collaboration 目录完整替换已安装的技能文件（若技能目录内有未提交的本地修改，先如实报告，不要直接覆盖）。
3. 运行 python（或 python3）<已安装技能目录>/scripts/codex_bridge.py doctor 验证更新结果并简要说明变更，过程中保持 ~/.codex/ 只读。
```

2. **手动更新。** 拉取最新仓库，用 `skills/codex-collaboration` 覆盖 `<技能根目录>/codex-collaboration`，再重跑 `doctor` 验证：

```sh
cd /path/to/codex-collaboration
git pull --ff-only
# 用 skills/codex-collaboration 覆盖 <技能根目录>/codex-collaboration 后运行自检：
python <技能根目录>/codex-collaboration/scripts/codex_bridge.py doctor
```

3. **技能管理器更新。** 若通过支持 Agent Skills 标准的 CLI 管理器安装，运行其对应的更新或重装命令，随后重跑 `doctor`。

## 使用案例

1. **请 Codex 介入。** 你可以说“请让 Codex 审查这份迁移方案”，也可以说“调用 GPT 模型审查这份方案”或“用 GPT-6.2 Astra 的 max 档审查这份方案”。这三种说法都可以调用本机 Codex。只讨论模型选型或询问如何接入 GPT API 时不会发起调用。
2. **选择项目或对话。** 你明确指定的项目、路径、最近聊天或 Thread ID 优先。未指定时，只有恰好一个项目的路径与当前工作区完全一致，Agent 才会自动选中。没有匹配或匹配到多个项目时，会请你选择。
3. **打开共享对话。** Agent 按任务给新对话命名，默认加上来源前缀，例如 `[CC] 审查迁移方案`。你可以在 Codex App 的对应项目或最近聊天中找到它。续聊时保留原标题。
4. **在 Codex App 直接介入。** 在对话输入框补一句：“迁移必须可回滚，保持现有 API 签名。”也可以随时提问或调整方向。对 App 已经打开的线程，继续由 App 消费队列并持有线程。
5. **回到原 Agent 继续。** 对 Antigravity、Claude Code、Pi 或其他 Agent 说：“沿用这个约束，继续整理上线检查清单。”Agent 会先用 `sync` 读回你的补充和 Codex 的回复，再向同一个 Thread ID 发出下一轮请求。

普通短任务直接用 `new`。首轮耗时较长且指定了型号或思考强度时，Agent 优先在后台用 `new --timeout 0` 执行实际任务。若你更想尽早在 Codex App 打开对话并插话，可以先用 `new --init-only` 初始化，再用 `sync` 同步、`send` 投递任务。

新对话沿用本机 Codex 的默认型号和思考强度。只说“调用 GPT”时，Agent 会核对默认型号是否为 GPT。若“GPT-6.2”同时匹配 Astra 和 Sol，Agent 会请你选择。新对话默认只读（`read-only`），明确要求修改文件时才使用工作区写入权限（`workspace-write`）。

只指定型号时，若该型号不支持本机默认的思考强度，Agent 会采用该型号的推荐强度并告知你。若你明确指定的型号或强度不可用，Agent 会先请你选择。

设置相符时继续原对话。只调思考强度时会保留原型号，无法确认是否支持时先核实。队列消息无法改变型号、思考强度或沙箱权限。从只读审查转为修改代码时，需新建 `workspace-write` 线程，或由你在 Codex App 调整原线程设置后让 Agent 核对。

切换型号、提升权限或重开对话前，Agent 会先对原线程执行 `sync`。新线程只带上目标、你新增的约束、已定结论、未决项和原 Thread ID。

回复正文中提及 Codex 线程时，默认使用可读的线程名称（标题）而非一长串 Thread ID（除非你明确索要 ID）。回复末尾默认用你的语言加一行尾注，图形界面用 `<sub>...</sub>`，终端用 `*...*`。

<sub>Codex · Payment · [AG] 审查支付回调 · gpt-6.2-astra (max) · 38s · 01a2501f-1bc8-7690-a917-d95cc7b6e7ec</sub>

*Codex · Payment · [AG] 修复回调签名 · 新对话 · gpt-6.2-astra (high) · 可写 · 24s · 01a2501f-1bc8-7690-a917-d95cc7b6e7ec*

位置（项目名或最近聊天）和标题以核实结果为准。仅在开新对话时显示“新对话”，继续旧对话时直接省略该字段。执行信息只取匹配 `turn_id` 的 `effective_model`、`effective_reasoning_effort`、`effective_sandbox` 和 `duration_ms`（或实测 `elapsed_ms`）。仅在确认 `workspace-write` 时标“可写”。默认省略只读标签和审批策略，缺失的字段直接略过，不从请求参数或其他轮次推断。

你可以说“这次先让我选项目，标题不加前缀，尾注只显示模型和完整 Thread ID”，也可以隐藏整条尾注。新建时若 `desktop_source_eligible: true`，Agent 仍会提示可在 Codex App 打开。遇到回退、超时、历史缺口、投递不确定或无法确认写锁释放，也会简短说明。技能不另建配置文件，不跨会话保存这些要求，也不会在重启后自动恢复任务。

```mermaid
flowchart LR
    U["用户请 Codex 或 GPT 执行任务"] --> A["宿主 Agent 选择项目或 Thread ID"]
    A --> B["创建或绑定线程"]
    B --> C["用户在 Codex App 打开线程"]
    B --> S["宿主用 sync 读回新消息"]
    S --> W["宿主用原子 send 投递"]
    W --> C
    C --> D["用户提出修正或追问"]
    D --> R["本地 rollout 记录人工发言和 Codex 回复"]
    R --> S
```

## 找回对话或继续等待

可以直接说“找一下 Claude Code 参与的迁移方案审查，我改过标题。查查有没有结果，别重发。”也可以在仓库根目录运行下面的命令。将 `THREAD_ID` 和 `CORRELATION_ID` 换成原投递的 `thread_id` 和完整的 `correlation_id`。

```sh
python skills/codex-collaboration/scripts/codex_bridge.py recent --agent claude-code --cwd .
python skills/codex-collaboration/scripts/codex_bridge.py pending --agent claude-code --cwd .
python skills/codex-collaboration/scripts/codex_bridge.py recover --thread THREAD_ID --tag CORRELATION_ID --wait 150
```

`recent` 和 `pending` 按最近更新时间分批检查，每条对话默认读取末尾 512 KiB。`--limit` 指每批检查的对话数，实际命中可能更少或为零。可用 `--skip` 翻到更早的对话，或加 `--deep` 读取本批对话的全部可读记录。

`recent --search "迁移方案"` 会匹配标题或带标记的任务正文。恢复时用 `matching_tasks` 中对应的 `tag`。只命中标题时，先用 `history` 确认目标轮次。多个轮次共用同一标记，或无法确认队列回执属于旧结果时，`recover` 会返回 `ambiguous`。

`recover` 只核对原投递，不生成代表已读进度的同步游标。继续从原游标执行 `sync`，读回等待期间的插话。游标丢失时，先用 `history` 重建上下文，再采用它返回的游标。游标为空时只能预览。并行任务按 `thread_id` 分开保管同步游标、标记、回执和后台任务 ID，同一线程串行投递。

`pending` 默认跳过初始化握手，为排队项附上 `last_turn_status` 和 `queue_likely_paused`（证据不足时为 `null`）。若 `queue_likely_paused` 为真，上一轮被中断，队列可能已暂停，请在 App 检查。若 `send` 超时且 `target_seen: false`、`enqueued: null`，投递结果未知，请按原标记核对。

技能安装包仍只有 5 个文件，按需扫描 Codex 会话记录，不另建存储目录、配置文件或数据库，也没有后台常驻服务。缺少结束记录不能证明进程仍在运行。历史不全、已压缩或队列不可读时，可能无法确认结果。`recover` 不会重发消息或重启进程。

## 子命令速查

以下子命令由 `python path/to/codex_bridge.py` 执行。macOS 和 Linux 上可按实际安装使用 `python3`。

`new`、`send`、`queue` 均可用 `--agent HOST` 标明发送方。`new --title` 的默认前缀为 `antigravity` → `[AG]`、`claude-code` → `[CC]`、`pi` → `[Pi]`、`opencode` → `[OC]`、`codex` → `[Codex]`。可用 `--prefix LABEL` 自定义标题前缀，或用 `--no-prefix` 省略，两者互斥。旧脚本省略 `--agent` 时，桥接器不会猜测宿主。

传入 `--agent` 后，桥接器会自动生成标记，也可以在每次投递时用 `--tag` 指定新的 UUID。例如 `--agent claude-code --tag <uuid>` 会生成 `cc.<uuid>`。请保留返回的完整 `correlation_id`，后续核对时原样传入。旧标记没有来源前缀时也用原值。标记在消息正文首行可见，不能用来验证发送者身份。

| 子命令 | 用途 |
| --- | --- |
| `doctor` | 报告选中的 Codex 可执行文件（优先同时支持 `queue` 与 `app-server`）、缺失能力提示及原生监听后端。 |
| `projects --match PATH` | 列出 Desktop 项目并定位匹配当前工作区的项目。 |
| `open-project --path PATH` | 请求 Codex Desktop 注册项目。按返回状态区分已确认注册、已提交启动请求和桌面不可用。 |
| `resolve-model --model NAME [--effort LEVEL] [--cwd PATH] [--thread ID]` | 只读查询当前可用模型，匹配“GPT”或指定型号并核对思考强度。返回可传给 `new` 的 `new_args`，提供 `--thread` 时还会建议是否沿用原线程。 |
| `new [--cwd PATH] [--title TITLE] [--agent HOST] [--tag UUID] [--prefix LABEL \| --no-prefix] [--model SLUG] [--effort LEVEL] (--message-file FILE \| --init-only)` | 创建交互线程，通过 `thread/name/set` 设置侧边栏标题，执行首轮任务（支持 `--timeout 0`）或用 `--init-only` 快速初始化。`--model` 接受精确模型标识（slug），`--effort` 指定思考强度。省略 `--cwd` 可在最近聊天中创建。 |
| `rename --thread ID --title TITLE` | 通过官方 `thread/name/set` 重命名已有本机线程，不抢占 Codex App 写锁。 |
| `list [--cwd PATH] [--search TEXT] --limit 8` | 列出近期本机线程（支持按项目路径、关键词 `--search` 筛选及 `--skip` 分页），包括压缩历史。 |
| `recent [--agent HOST] [--cwd PATH] [--search TEXT] [--limit 5] [--skip 0] [--deep]` | 从标题前缀和消息标记查找 Agent 参与过的对话。手动改名后仍可通过消息标记查找。 |
| `pending [--agent HOST] [--cwd PATH] [--limit 20] [--skip 0] [--deep] [--no-queue]` | 查找尚未确认结束或仍在排队的带标记投递。加 `--no-queue` 时只查历史。 |
| `recover --thread ID --tag TAG [--queue-id ID] [--wait 150]` | 默认只核对一次原投递。若任务正在运行或排队，且没有队列暂停迹象或历史缺口，加 `--wait 150` 可继续等待最多 150 秒。 |
| `history --thread ID [--turns 5]` | 优先从本地 rollout 跨分片读取对话和同步游标，按需补查标题、项目等信息。没有可读本地记录时，按需分页读取 App Server，结果仅供预览，无同步游标。 |
| `status --thread ID [--tag TAG] [--queue-id ID]` | 非阻塞诊断指定 tag 投递、队列回执或最近观察到的回合状态（`completed`、`in_progress`、支持时返回 `queued`、`pending_or_unknown`、`gap`），并附带 `last_turn_status` 与 `queue_likely_paused` 诊断，不占写锁。 |
| `find --thread ID` | 定位线程 rollout，可读时返回同步游标。 |
| `sync --thread ID --cursor-file FILE` | 读取新记录的消息，返回下一页应使用的同步游标。 |
| `queue --thread ID [--agent HOST] [--tag TAG] --message-file FILE` | 底层单次入队命令。常规投递优先使用原子 `send`。 |
| `watch --thread ID --resume-state-file FILE` | 原生文件事件监听器，主要用于携带 `resume_state` 续挂超时任务。 |
| `send --thread ID [--agent HOST] [--tag TAG] [--require-sandbox MODE] --cursor-file FILE --message-file FILE` | 启动监听，校验同步游标，投递一次并等待结果。发现历史缺口或未读的人工、Agent 消息时需先同步。上一轮中断也会拦截，明确要求放行时可加 `--allow-interrupted`。 |

修改代码时，可用 `send --require-sandbox workspace-write` 核对最近观察到的沙箱权限。权限不符（`sandbox_mismatch`）或无法确认（`sandbox_unknown`）时均不入队。这项检查不会改变权限。

Antigravity 和 Claude Code 在后台运行 `send`，Pi 及纯 Shell 宿主同步运行。用已有的 `resume_state` 手动恢复时，先用 `status` 核对原投递。需要继续监听时，将该对象单独存入 `watch-resume.json`，再运行 `watch --thread ID --resume-state-file watch-resume.json`。读完 `sync` 返回的一页消息后才推进独立的同步游标，`has_more` 为真时继续读下一页。

## 设计边界与排查

- 桥接器只读取 `.codex-global-state.json` 来发现项目，状态文件和 SQLite 由 Codex 自己维护。项目注册、建线程、投递都通过 Codex 自身的命令或接口执行。
- 用户自行在 Codex App 打开对话。桥接器采用原生文件通知和直连的 Codex 接口，无反代，不模拟 GUI 点击或强制切窗。
- 线程已经在 Codex App 加载时，继续走桌面连接。同一个线程再启动第二个 App Server 会争抢写锁。线程尚未加载且能力满足时，可按[技能说明](skills/codex-collaboration/SKILL.md)使用只监听本机回环地址的 Headless 流程。
- `doctor` 可帮助识别旧 CLI 缺少的能力。一次绑定使用同一个可执行文件、Codex 主目录和会话存储目录。历史未定位或已压缩时，在 Codex App 打开线程，再用 `find` 确认可读 rollout。出现历史缺口或写锁释放未核实时，先核对状态，再继续投递。
- 支持 Windows ReadDirectoryChangesW、macOS kqueue 和 Linux inotify。前序桥接版本已在 Windows 上验证原生监听，也在 Apple silicon Mac 的 Python 3.9.6 上通过了原生 kqueue 用例。本仓库为各平台新增了原生 `send` 用例，并配置 CI 执行。Linux 桌面接管及真实 Codex 账户运行不属于自动测试范围。

## 测试与 CI

在仓库根目录运行以下两条命令。

```sh
python -m py_compile skills/codex-collaboration/scripts/codex_bridge.py tests/test_codex_bridge.py
python tests/test_codex_bridge.py
```

[CI 工作流](.github/workflows/test.yml)在 Windows、macOS 和 Linux 上分别用 Python 3.9 与 3.12 运行上述两条命令。测试使用临时 rollout 和模拟的 CLI 进程，并在对应运行平台验证原生文件事件。测试输出会标明按平台跳过的用例。

## 致谢与许可证

感谢采用 MIT 许可证的上游项目 [CCYYHHCYH/agy-codex-collaboration-skill](https://github.com/CCYYHHCYH/agy-codex-collaboration-skill) 及其贡献者提供最初的协作流程。本仓库采用 [MIT 许可证](LICENSE)。

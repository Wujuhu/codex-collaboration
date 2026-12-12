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
2. **选择项目或对话。** 可在已有项目中开新对话，在指定路径注册新项目，不指定项目直接在最近聊天开始，或输入 Thread ID 续接。当前工作区在 Codex 中没有匹配项目时，Agent 才建议新建同名项目。项目列表同时显示项目名和路径。
3. **打开共享对话。** Agent 创建线程或绑定你给出的 ID，并告诉你 Thread ID。你可以在 Codex App 的对应项目或最近聊天中手动点开。App 消费后续队列时，进度会显示在同一个对话里。
4. **在 Codex App 直接介入。** 在对话输入框补一句：“迁移必须可回滚，保持现有 API 签名。”也可以随时提问或调整方向。对 App 已经打开的线程，继续由 App 消费队列并持有线程。
5. **回到原 Agent 继续。** 对 Antigravity、Claude Code、Pi 或其他 Agent 说：“沿用这个约束，继续整理上线检查清单。”Agent 会先用 `sync` 读回你的补充和 Codex 的回复，再向同一个 Thread ID 发出下一轮请求。

新对话沿用本机 Codex 的默认型号和思考强度。只说“调用 GPT”时，Agent 会核对默认型号是否为 GPT。若“GPT-6.2”同时匹配 Astra 和 Sol，Agent 会请你选择。新对话默认只读（`read-only`），明确要求修改文件时才使用工作区写入权限（`workspace-write`）。

只指定型号时，若该型号不支持本机默认的思考强度，Agent 会采用该型号的推荐强度并告知你。若你明确指定的型号或强度不可用，Agent 会先请你选择。

型号相同且思考强度符合要求时，继续原对话。`send` 无法切换型号或思考强度，因此换型号或指定不同强度时，Agent 默认带上必要上下文新开对话。若要保留原线程，请先在 Codex App 中切换到所需设置。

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

## 子命令速查

以下子命令由 `python path/to/codex_bridge.py` 执行。macOS 和 Linux 上可按实际安装使用 `python3`。

| 子命令 | 用途 |
| --- | --- |
| `doctor` | 报告选中的 Codex 可执行文件（优先同时支持 `queue` 与 `app-server`）、缺失能力提示及原生监听后端。 |
| `projects --match PATH` | 列出 Desktop 项目并定位匹配当前工作区的项目。 |
| `open-project --path PATH` | 请求 Codex Desktop 注册项目。按返回状态区分已确认注册、已提交启动请求和桌面不可用。 |
| `resolve-model --model NAME [--effort LEVEL] [--cwd PATH] [--thread ID]` | 只读查询当前可用模型，匹配“GPT”或指定型号并核对思考强度。返回可传给 `new` 的 `new_args`，提供 `--thread` 时还会建议是否沿用原线程。 |
| `new [--cwd PATH] [--title TITLE] [--model SLUG] [--effort LEVEL] (--message-file FILE \| --init-only)` | 创建交互线程，通过 `thread/name/set` 设置侧边栏标题，执行首轮任务（支持 `--timeout 0`）或用 `--init-only` 快速初始化。`--model` 接受精确模型标识（slug），`--effort` 指定思考强度。省略 `--cwd` 可在最近聊天中创建。 |
| `rename --thread ID --title TITLE` | 通过官方 `thread/name/set` 重命名已有本机线程，不抢占 Codex App 写锁。 |
| `list [--cwd PATH] [--search TEXT] --limit 8` | 列出近期本机线程（支持按项目路径、关键词 `--search` 筛选及 `--skip` 分页），包括压缩历史。 |
| `history --thread ID [--turns 5]` | 按 ID 回读已有线程的最近几轮对话、标题/项目元信息与初始同步游标（支持跨分片回退）。 |
| `status --thread ID [--tag TAG] [--queue-id ID]` | 非阻塞诊断指定 tag 投递、队列回执或最近观察到的回合状态（`completed`、`in_progress`、支持时返回 `queued`、`pending_or_unknown`、`gap`），并附带 `last_turn_status` 与 `queue_likely_paused` 诊断，不占写锁。 |
| `find --thread ID` | 定位线程 rollout，可读时返回同步游标。 |
| `sync --thread ID --cursor-file FILE` | 读取新记录的消息，返回下一页应使用的同步游标。 |
| `queue --thread ID --tag TAG --message-file FILE` | 底层单次带标记入队命令；常规投递优先使用原子 `send`。 |
| `watch --thread ID --resume-state-file FILE` | 原生文件事件监听器，主要用于携带 `resume_state` 续挂超时任务。 |
| `send --thread ID --cursor-file FILE --message-file FILE` | 全宿主默认投递命令：校验同步游标（遇缺口、未读人工插话或上一轮处于中断态时默认中止入队，可用 `--allow-interrupted` 显式放行），先启动原生监听，就绪后投递一次并等待结果。 |

四个宿主均统一使用原子 `send` 作为常规投递路径（Antigravity 和 Claude Code 后台运行 `send`，Pi 及纯 Shell 宿主前台运行 `send`）。结果含有 `resume_state` 时，把**该对象**单独存入 `watch-resume.json`，然后运行 `watch --thread ID --resume-state-file watch-resume.json`。等待被中断后，先用 `status` 核对原投递状态再决定是否续挂 `watch`。处理完 `sync` 返回的一页消息后才推进独立的同步游标，`has_more` 为真时继续读下一页。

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

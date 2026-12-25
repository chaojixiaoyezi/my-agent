# my-agent

## 2026-10-18 前端范围撤回

按用户明确要求，删除独立 `frontend/`、未接生产 Gateway 的 Python 只读仪表盘、两份前端计划及三份专属测试。TUI、CLI、飞书、Gateway API，以及 YAML/dataclass/parameter_registry 的配置权威和 owner/actor/凭据边界保持。后续前端结合用户已有方案，在多进程改造完成后另行讨论。

一个可以长期值守的本地个人智能体：一台机器一个常驻 Gateway，终端 TUI 和飞书等通道都接到它上面；
主代理能拆出多层子代理协作，工具在系统沙箱里执行，插件可以用任何语言写，每一步都有可核对的结构化账。

[![Test](https://github.com/chaojixiaoyezi/my-agent/actions/workflows/test.yml/badge.svg)](https://github.com/chaojixiaoyezi/my-agent/actions/workflows/test.yml)
[![Lint](https://github.com/chaojixiaoyezi/my-agent/actions/workflows/lint.yml/badge.svg)](https://github.com/chaojixiaoyezi/my-agent/actions/workflows/lint.yml)
[![License: Proprietary](https://img.shields.io/badge/license-Proprietary%20(All%20Rights%20Reserved)-red.svg)](LICENSE)

- 宿主运行需要 Python 3.14 或更新版本。当前维护的两种构建是标准 CPython 3.14 和关闭 GIL 的 CPython 3.14t，支持 macOS、Linux 和 Windows 安装。
- 模型、密钥、权限都在 TUI 里配置，或者直接对代理说一句让它自己配；软件不预选任何模型。
- 面向“把任务交给它、过一会儿回来看结果”的使用方式，而不是一问一答的聊天窗口。

当前哪些能力稳定、哪些仍有边界，以 [产品能力与边界](docs/PRODUCT_FACTS.md) 为唯一权威；发布风险见 [STATUS](STATUS.md)。

## F4/F5 组合候选（2026-10-16，未发布）

当前独立组合候选接入用户规则与学习分离、人工记忆候选确认和只读 `self_map`。本人在终端或 IM 中用 `/agents` 维护规则；用 `/memory candidates` 查看候选，`/memory candidates preview <候选ID>` 完整预览后复制确认命令。裸 `/memory [查询内容]` 仍仅终端搜索。自动学习只产候选，来源可学不代替正式内容确认。

自我目录从现有模块读当前可见工具、Skill、目录、模型、权限与工作状态，不执行、不授权；unknown/partial 不等于没有。原 `list_tools/tool_search`、凭据卡与群共享引用、群监控授权、机器人订阅、原生及引用图片继续服从 main 当前合同。详见[命令用法](CLI_REFERENCE.md#人工规则与记忆候选控制组合候选未发布)、[自我目录](docs/design/SELF_MAP.md)和[合并设计](docs/design/SEVEN_FEATURE_INTEGRATION.md)。

分线与非作者证据分别保留；组合 R2 发现的 Linux bwrap 保护次序 P1 已由准确独立补丁修复并通过非作者离线复核，CLI 模块定义顺序缺口也已修；这些源码合同证据不代替真实 Linux 内核或发行验收。最终组合 focused、全仓及严格 gate、准确包和真实 IM 验收尚未完成。本段不表示已推 main、已更新本机服务或已启用全部七块功能。

## 它解决什么问题

普通聊天助手每次对话都从零开始，任务一长就丢上下文，跑命令没有隔离，做了什么也无法回溯。
my-agent 把这些当成底座问题来解：

| 你遇到的情况 | my-agent 的做法 |
| --- | --- |
| 任务要跑几十分钟，中途还要插话、改方向、停下来 | 常驻 Gateway 持有会话；TUI 可随时插话、停止、恢复，工作片冻结配置，后台续跑有唤醒链 |
| 一个人干不完，想拆给几个“同事”并行 | 主代理创建子代理、子代理再拆孙代理；每个运行都有身份、状态、终态和通知，父级按结构化事实调度 |
| 让模型跑命令、装依赖、开服务，怕它碰到不该碰的 | 命令走 bwrap（Linux）或 Seatbelt（macOS）沙箱，沙箱不可用就拒绝执行；后台服务默认只监听回环；owner 家目录墙 |
| 上下文越聊越大，图片、长文件、大输出把窗口撞爆 | 自动 Compact、含图历史的视觉摘要、大工具输出外置、按余量提前外置；主子孙代理各有自己的压缩协议 |
| 想扩展能力，又不想被 Python 绑死 | 插件是独立进程：Python、Go、Node 或任意可执行文件都行；装、配、启、停、卸、更新全在 TUI 里完成 |
| 事后想知道“它到底做了什么、为什么失败” | SQLite/FTS5 本地事实源、运行时账本、工具操作幂等与未知副作用对账、事件时间线、`my-agent status` / `timeline` / `local-doctor` |

## 能力一览

### 常驻 Gateway 与多客户端

- 每台机器一个 Gateway，服务多个用户和多个客户端；TUI、IM 通道、HTTP 入口都是它的客户端。
- 每个用户有自己的 canonical home（`~/.my-agent/owners/<provider>/<user>`），会话、记忆、模型目录、插件互相隔离。
- 停机时在途模型调用会被结清并留下结构化事实；启动时对遗留运行做对账，不把坏账当成“没有任务”。

### 终端 TUI

- 流式回答、工具记录、思考折叠、历史分页、拖选复制、粘贴多行。
- 插话、停止、恢复、目标模式与任务清单；子代理有独立子页面，可以进去看、插话、停止。
- `/model` 配模型、`/permissions`（或 F4）选权限模式、`/plugins` 管插件；插件面板显示在输入区上方。

### 模型接入

- 从零配置模型、切换会话模型、设新会话默认、调智能程度、删除、共享与对话式管理，见给用户的 [模型管理使用说明](docs/guides/MODEL_GUIDE.md)，每个功能都有小例子。
- 三种生成协议：OpenAI Chat Completions、OpenAI Responses、Anthropic Messages；MiniMax、Qwen 以及任何兼容这三种协议的服务都能接。
- 账号登录：ChatGPT 订阅设备码授权与通用 OAuth 设备码流程，见 [模型账号登录](docs/design/MODEL_OAUTH.md)。
- 模型目录按用户私有保存；`/model` 顶层五项：新增模型（填地址和密钥后勾选，或登录 ChatGPT 账号）、选择模型（对话/决策）、管理已有模型、连接测试、默认模型与共享；“对话模型”只改当前会话，“我的新会话默认模型”只改以后新开的会话；管理员可逐个共享模型、指定其他用户的初始模型，密钥留在服务端。
- 代理可以自己管目录：对它说“帮我加个模型”“这个会话换成 X”“测一下这个模型通不通”，它通过 `manage_models` 工具完成；删服务商需要你确认一次，密钥只在你那句话里出现一次，回执和归档都不回显。
- 可选的决策模型（TypeSafe 决策接口）：在有来源的候选之间做选择、分类、评分；它不是权限门、不是记忆事实源，也不裁判任务完成。

### 多层子代理

- 主代理按需创建子代理，子代理可递归协作；创建、进入、插话、停止、结果通知全部按结构化父子身份执行。
- 每次运行有 run / task / attempt 身份和账本；终态、通知、恢复都可去重、可重放。
- 子代理继承或显式指定本用户可用的模型，工具与文件范围只能收窄、不能越出父级。

### 工具与安全

- 文件读写、搜索、结构化补丁、大输出引用；批处理命令、交互 PTY、受管后台进程三类句柄分开管理。
- 命令沙箱：Linux 用系统或随包的 bubblewrap，macOS 用 Seatbelt；自检失败返回 `SANDBOX_UNAVAILABLE`，不会悄悄退回无隔离执行。
- 后台服务默认只监听 127.0.0.1；要对局域网开放，由用户长期授权一次，宿主每两秒复核监听范围，越界即结束。
- 三档权限模式：默认确认 / 自主工作 / Full Access（仅本机管理员）；审批可原地续跑，禁用工具、灾难命令保护和人格文件确认不受自主模式影响。
- 网络请求带私网、`file://` 等 URL 门；MCP 服务器和技能按当前工具快照加载。

### 插件系统

- 完整用法（命令清单、`/plugins info` 四段、样例插件与写插件技能、屏幕观察只看档、G2b 本机凭据开关、锁与私有文件口径）见给用户的 [插件与安全开关使用说明](docs/guides/PLUGIN_GUIDE.md)。
- 插件是独立 MCP 进程，通过本地包安装：Python 包用隔离 venv 运行；任意语言（Go、Node、脚本、可执行文件）用 v6 包格式，启用前给出确认码，解释器路径与哈希被钉住，被替换即拒绝启动。
- 逐次下发工作区读写范围，插件拿不到宿主其他目录；可选的进程级 OS 沙箱试点（`plugin_process_sandbox`，默认关）。
- 插件可以带 Skill、显示面板、调用宿主只读 API；停用、卸载、换代后下一次快照自然生效。
- 自带 13 个插件：`workspace-peek`（工作区预览）、`genui-lite`（表格与图表）、`browser-lite`（受控无头浏览器）、`image-text`（本地 OCR）、
  `savepoint-lite`（文件快照）、`design-lite`（HTML 设计稿）、`desktop-lite`（系统通知/剪贴板）、`harness-console`（工作台网页）、
  `context-inspector`、`activity-line`、`status-pet`、`worktable-lite`、`web-board`；另有 `hello-go`、`hello-node` 两个跨语言示例。
- 新版（v8）插件可以**订阅宿主事件**（提示提交、回合开始/结束、工具开始/结束、命令执行共六类），也可以**在工具执行前收紧一次**：要求确认或直接拒绝；它只能更严，不能放宽权限、改参数或替你执行。`event-watch`、`rm-guard`、`rm-guard-node` 是随包的三个样例，写插件的内置技能是 `write-my-agent-plugin`。
- 屏幕观察有"只看档"：`computer_use_enabled` 保持关、只开 `computer_use_observation_enabled`，就只交出 `observe_window`——能看不能点，适配器进程不加载鼠标键盘依赖；锁屏时返回 `screen_locked`。
- 插件 SDK 与一致性测试套件见 [plugins/sdk](plugins/sdk/)，打包与生命周期见 [插件包](docs/design/PLUGIN_PACKAGES.md)、[任意语言插件](docs/design/PLUGIN_ANY_LANGUAGE.md)。

### 能力包（开发候选）

- 安装、启用、停用、更新、回退、卸载和派子代理授权的完整用法，见给用户的 [能力包使用说明](docs/guides/CAPABILITY_PACK_GUIDE.md)；`/plugins`、`/plugins@<插件ID>` 与能力包专用的 `/plugins#<包名>` 在 TUI、IM 共用插件服务，管理动作仅管理员；含可执行程序的包先预览再按确认码启用。
- 把外部项目的专业方法、流程、脚本和模板打成独立、可版本化的能力包；短剧等领域只是样例，通用功能面向不同任务。
- 包内资源保持独立，不计入个人或公共 Skill 目录。模型先看到包级摘要，再按任务需要读取方法和资源；脚本沿现有工具链执行。
- 通过已有 `/plugins` 命令安装、启用、停用、升级、回退和卸载；纯内容包不启动插件进程。来源、固定版本、迁移范围和验证记录随包维护。
- 默认推荐包级摘要；可选的首轮选包与入口准备默认关闭，开启后会增加模型调用和任务记录。配置入口及生效方式见[使用与配置说明](docs/design/CAPABILITY_MIGRATION.md#6-通过原生-tui-安装启用和使用)。
- 本功能仍在候选验收中，长任务和最终发布状态见[STATUS](STATUS.md)；构建与迁移见[迁移手册](docs/design/CAPABILITY_MIGRATION.md)，数据边界见[能力包合同](docs/design/CAPABILITY_PACKS.md)。

### 记忆、人格与技能

- 长期记忆走“候选 → 晋升”链，代理用 `remember` 保存“需要时才想起”的具体事实。
- 人格三件套 SOUL / USER / AGENTS 每轮注入：用户画像和长期工作约定由代理自主维护，改 SOUL 必须用户确认。
- Skill 三级加载：索引 → 正文 → 引用资源，优先级 workspace > user > builtin。
- 自学习默认关闭；开启后主代理完成的多轮工具任务会在后台自动总结成 owner 的 `skills/learned/` Skill，子代理经验提案也自动安装；不需要逐条确认，发布前经自动闸门（重名、安全扫描、脱敏、只改自己生成且你没改过的 Skill），每次写入都留账，可用 `my-agent skills learned` 回滚或删除。

### 上下文与压缩

- 同一用户同一会话只有一份 canonical transcript；展示分页、子代理通知、后台恢复都不另造模型历史。
- 达到阈值自动 Compact；含图片的历史用独立的视觉摘要请求处理；单条工具输出超过距压缩点的余量时立刻外置，模型只看预览和恢复锚点。
- Context、累计 token、缓存读写、输出速率是分开的指标，TUI 状态行逐项显示。

## 架构一览

```text
  终端 TUI        飞书等 IM 通道        HTTP / ASGI 入口        CLI (my-agent run/gateway ask)
      \                 |                     |                        /
       +----------------+----------+----------+-----------------------+
                                   |
                        Gateway（每台机器一个，常驻）
            会话与回合 · 审批 · 控制事件 · Compact · 唤醒/续跑 · 停机结清与启动对账
                                   |
        +--------------------------+---------------------------+
        |                          |                           |
   工具执行层                   子代理 runner                 插件 MCP 进程
   文件 / 命令 / PTY /          run·task·attempt 账本          Python venv 或
   后台进程宿主 / 网络 / MCP     递归协作 · 结构化通知          任意语言可执行文件
   bwrap / Seatbelt 沙箱                                       逐次工作区权限
                                   |
                     模型后端（OpenAI Chat / Responses / Anthropic / 决策模型）
                                   |
              ~/.my-agent：每个用户的 canonical home · runtime_db(SQLite/FTS5)
                         · 记忆 · 模型目录 · 插件环境 · 发布与回滚副本
```

## 快速开始

### 安装

已有 Linux 离线 `.run` 安装时，不需要再装下面的容器或开发环境。请按[离线更新和回退指南](docs/guides/PRIVATE_OFFLINE_RELEASE.md)使用原安装目录；1208 上的 `update --package … --check` 不是预检。

推荐一键容器安装（Linux，或已装 Docker/Podman 的 macOS/WSL）：

```bash
curl -fsSL https://raw.githubusercontent.com/chaojixiaoyezi/my-agent/main/install.sh | bash
```

安装器构建受限容器，在容器内完成 bwrap 自检，再装一个透明的 `my-agent` 包装器：`~/.my-agent` 持久挂载，
当前目录作为唯一工作区挂入，不挂 Docker socket；自检失败就不会装出一个降级运行的版本。

宿主开发安装（macOS / Linux）：

```bash
cd /path/to/my-agent
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -U pip
python -m pip install -e .        # 开发者用 -e ".[dev]"
my-agent --help
```

Windows PowerShell：

```powershell
cd C:\你的路径\my-agent
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1      # 提示不允许执行脚本时先运行 Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
python -m pip install -U pip
python -m pip install -e .
my-agent --help
```

宿主 venv 只推荐开发使用：没有 bwrap 的 Linux 上，owner-scoped 命令会安全拒绝而不是无隔离执行。

### 第一次运行

```bash
my-agent
# 默认入口：确保后台 Gateway 存活，然后进入 TUI。
```

1. 在 TUI 输入 `/model`，新增一个服务商和模型：选择协议（Chat / Responses / Messages），填模型名、接口地址、密钥和上下文窗口，保存后选中。
   也可以直接对代理说“帮我加一个模型，地址是……，密钥是……”，它会自己写进目录并切换。
2. 输入 `/permissions` 或按 F4 选权限模式；默认是“默认确认”，敏感操作会问你。
3. 说一句任务试试，例如“看看当前目录有什么，写个 README 草稿”。

软件不预填任何模型或地址；未配置时可以打开 TUI 和设置，但不会调用任何模型，也不会退回到别的模型。

### 部署式配置（可选）

无人值守部署可以在 `agent_py_agent/config/agent_config.yaml` 里给出显式连接，密钥只放环境变量：

```yaml
model_backend: "anthropic_compatible"      # 或 openai_compatible / openai_responses
api_base: "https://api.example.com/anthropic"
model_name: "your-model"
model_context_window_tokens: 200000
api_key: ""
api_key_env: "AGENT_API_KEY"               # 只写“去哪个环境变量读”
```

```bash
read -rsp "AGENT_API_KEY: " AGENT_API_KEY; echo; export AGENT_API_KEY   # macOS / Linux，当前终端有效
```

```powershell
[Environment]::SetEnvironmentVariable("AGENT_API_KEY", "你的 key", "User")  # Windows，新窗口生效
```

显式部署连接会出现在 `/model` 的可选列表里，但用户自己保存的模型不受它影响。`.env` 不会被自动读取。

## 权限模式

输入 `/permissions`，或按 **F4** 打开菜单；审批框出现时也能按 F4。

| 模式 | 含义 |
| --- | --- |
| 默认确认 | 在自己家目录内工作，敏感工具操作询问用户；家目录内读写文件属于普通工具操作，默认确认不逐次询问；执行命令另行判定 |
| 自主工作 | 在自己家目录内自动执行，主代理和子代理不逐次询问普通工具操作 |
| Full Access | 仅本机管理员可选，可访问家目录外，不逐次询问普通工具操作 |

选择保存到当前用户的工具策略，适用于该用户的会话与子代理；已挂起的审批可原地继续，路径权限在下一工作片生效。
`/permissions ask`、`/permissions auto`、`/permissions full-access` 可直接切换。

## 常用命令速查

完整参数见 [CLI_REFERENCE.md](CLI_REFERENCE.md)。下面每条后面标了是否会调用模型。

```bash
my-agent                                  # 默认入口：确保 Gateway 存活并进入 TUI
my-agent status                           # 全局总览：gateway、本地事实源、子代理、最近事件；不调用模型
my-agent status --json                    # 机器可读输出；不调用模型
my-agent timeline --limit 20              # 最近 20 条本地审计事件；不调用模型
my-agent run "总结当前项目状态" --no-save   # 脚本入口，前台跑一次请求；调用模型
my-agent gateway start|status|stop        # 后台 Gateway 启停与状态
my-agent gateway ask "继续推进当前任务"     # 给后台 Gateway 发同步请求；调用模型
my-agent gateway ask "跑个长任务" --no-wait # 异步投递，返回 request_id
my-agent gateway result <request_id>      # 读异步结果；不调用模型
my-agent gateway logs --lines 80          # 最近日志；不调用模型
my-agent feishu connect --scan            # 扫码接入飞书，自动建应用
# 让 agent 用短信、电话加急提醒你，或用通知机器人通知别人：见 docs/guides/FEISHU_NOTIFY_GUIDE.md
my-agent memory-list --limit 20           # 最近长期记忆；不调用模型
my-agent memory-search "关键词"            # 搜索长期记忆；不调用模型
my-agent local-doctor                     # 诊断记忆、gateway、子代理、本地事实源是否一致；不调用模型
my-agent subagents                        # 子代理红绿灯看板；不调用模型
my-agent runtime-stale-attempts           # 列出无身份的悬挂运行轮，--settle 显式结清；不调用模型
my-agent skills learned list              # 查看自动总结的 Skill、待处理请求和今日调用次数；不调用模型
my-agent skills proposals list            # 查看子代理经验 Skill 提案；不调用模型
# TUI 与飞书等 IM 里同样可用：发 /skills 查看待确认提案和自动总结的 Skill，按回执里给出的命令确认、拒绝、回滚或删除
# 参数中心（管理员）：发 /settings 查看常用参数，/settings all 看全部；/settings search|show|set|reset|history|revert 查找、修改、恢复默认与回滚
```

默认的长期数据都在当前用户的 owner home 下：

```text
~/.my-agent/owners/local/main/memory/long_term/memory.jsonl
~/.my-agent/owners/local/main/workspace/runtime/workspaces/<workspace-scope>/local_store/
~/.my-agent/owners/local/main/tasks/<yyyy-mm-dd>/<task-slug>/{output,work}/
```

无论从哪个 shell 目录启动，相对路径都从自己的 owner home 或任务目录解析，不会把源码树或 `/root` 自动变成工作区；
只有本机 `local/main` 显式选择 Full Access 才能访问外部目录，且子代理仍保持 owner/task 范围。

## 配置文件

- `agent_py_agent/config/agent_config.yaml`：主配置。模型连接、owner home 与记忆路径、Gateway 与 runner 参数、工具开关、
  Compact 与外置阈值、后台进程监听范围、决策模型开关、`enable_self_learning`（默认关）、`enable_model_profile_tool`（默认开）等，每项都有中文注释。
- `agent_py_agent/config/capability_config.yaml`：能力配置的随包默认模板，管能力包推荐与选择、能力申请下发上限、
  子代理巡检阈值与活动提醒；数字限制项 `0` 表示不限制。实际生效的是 agent 根目录下的 `config/capability_config.yaml`：
  没有指定工作区时就是 owner home，Gateway 读到的这一份被所有 owner 共用；找不到文件时用与模板一致的默认值。
  daemon、subagents 等 CLI 子命令默认直接读模板，可用 `--capability-config` 覆盖。
- 用户级配置：`~/.my-agent/config/`，模型目录在 `config/model-profiles/`（0700 目录、0600 文件），权限模式在各用户的 `tool_policy.json`。

### 后台代理额度与空闲退役

| 参数 | 默认值 | 修改与生效 |
| --- | --- | --- |
| `max_background_agents_per_user` | 每个普通 owner 2 个 | 由部署管理员编辑宿主实际加载的 `agent_config.yaml`，重启 Gateway 后生效。0 表示不限制该档的后台身份数。 |
| `max_background_agents` | 管理员或本机主身份 8 个 | 同样由部署管理员通过宿主配置修改并重启。0 表示不限制该档的后台身份数。 |
| `background_agent_idle_retire_hours` | 48 小时 | 宿主管理员可在参数中心使用 `/settings set background_agent_idle_retire_hours 48`，或通过管理员会话的 `user_config` 修改。接受非负整数小时，设为 0 关闭自动退役。保存后热生效，后续 owner 维护轮次使用新值。 |

普通用户和群会话无权改动宿主退役时限。两个额度参数由部署配置维护，`/settings` 和 `user_config` 均不提供写入。档位以已认证的 owner 为准，绑定至 `local/main` 的管理员私聊沿用管理员档。额度统计尚未退役的身份，空闲和暂停身份仍占名额。调低额度时，已有身份和任务继续保留，新建与恢复退役身份仍需通过配额检查。身份数设为不限时，其他执行并发上限仍生效。

自动退役由后台维护分批执行。只有空闲已超过时限且能够确认没有未决工作、结果或持久计划责任的身份才会退役。状态不明时保留身份。退役写入原会话的身份状态，保留会话记录、正式记忆和已交付产物。需要继续使用时，可由有权限的调用者按原入口恢复，恢复时重新核对配额。[后台维护和准入合同](DESIGN_LEDGER.md#2026-11-22-后台代理额度与空闲退役)

## 安全边界

- 密钥不进仓库：模型密钥只在用户私有目录或环境变量里；工具回执、归档和日志按字段名脱敏。
- 命令必须隔离：多用户或 owner-scoped 的前后台命令必须经过 bwrap / Seatbelt；自检失败统一 `SANDBOX_UNAVAILABLE`，不允许无隔离回退。
- 后台服务默认回环：`background_listen_scope` 默认 loopback，开放局域网需用户一次性长期授权，宿主持续复核。
- 默认容器安装只挂当前工作目录和 `~/.my-agent`，不挂 Docker socket。
- 子代理只看得到执行上下文里授权的工具与技能；未授权工具在工具层被拒绝；子代理不能越出父级范围。
- 自学习只写自学目录（`skills/learned/`、`skills/lesson-*`），不改内置、共享、插件或你手写的 Skill；每次写入都留账、可回滚；人格文件 SOUL 的修改仍必须用户确认。
- 未知副作用不冒充成功：工具操作、进程终止、插件停用都要有可核对的回执，拿不到就记为未知并保留对账入口。
- 更多边界见 [产品能力与边界](docs/PRODUCT_FACTS.md)。

## 项目状态

- 十步重构 / 插件 Goal 的第 1—7、10 步已按真实 TUI 验收收口，第 8、9 步（模型与工具循环拆分、TUI 拆分）仍在进行，见 [执行 Goal](docs/tasks/REFACTOR_PLUGIN_GOAL.md)。
- 每次发布都要先过本地严格 gate（focused pytest、Ruff、导入边界、带实际基线的文档同步、diff、打包洁净度），再推送并双机同版部署；线上 CI 只作参考，不是验收来源。2026-10-28 起不再以代码行数、参数数或 Mixin 数量设数值门，治理依据是职责、边界及真实合同回归。
- 真实验收方法、历史证据和已知问题见 [TESTS.md](TESTS.md) 与 [STATUS.md](STATUS.md)。

## 测试

```bash
python3 -m pytest -q -m "not slow and not e2e" --tb=short --timeout=60   # fast suite，CI 同款，托管 runner 上约 40 分钟
python3 -m pytest agent_py_agent/tests/test_plugin_*.py -q                 # 某个模块
python3 -m pytest -m slow -q                                              # 压力测试
python3 -m pytest agent_py_agent/tests/test_architecture_guardrails.py -q # 架构护栏，每次提交前都跑
```

- 1,100 多个测试文件、两万余项用例，覆盖合同单测、fake tool / fake LLM、回放和少量真实环境验收；真实 TUI 验收单独记录在 [TESTS.md](TESTS.md)。
- Test 使用标准 Python 3.14 的 12 个分片，`run_command` 用例在 runner 上真实使用 bubblewrap。Cross-platform guard 使用标准 3.14，独立的 3.14t 工作流覆盖自由线程运行时。Full Tests 每日定时运行，也可手动触发。
- 测试分层与规范见 [TESTING_POLICY.md](TESTING_POLICY.md)，提交前的严格 gate 见 [开发规则](docs/development/DEVELOPMENT_RULES.md)。

## 参与开发

- 新开发者（人或 AI）从 [ONBOARDING.md](ONBOARDING.md) 开始，规范在 [AGENTS.md](AGENTS.md) 和 [LLM_GUIDE.md](LLM_GUIDE.md)。
- 提交前必须通过本地严格 gate；PR 合并到 `main` 需要维护者审阅，首次贡献者的工作流需要维护者批准后才会运行。
- 并行开发线用独立 worktree，见 [WORKSTREAMS.md](docs/WORKSTREAMS.md) 和 [交接模板](docs/tasks/HANDOFF_TEMPLATE.md)。
- 发现安全问题请使用仓库的私密漏洞报告入口，不要开公开 issue。

## 文档导航

| 文档 | 说明 |
| --- | --- |
| [docs/PRODUCT_FACTS.md](docs/PRODUCT_FACTS.md) | 当前产品能力与边界（唯一权威） |
| [CLI_REFERENCE.md](CLI_REFERENCE.md) | 全部命令、TUI 斜杠命令与参数 |
| [docs/design/TUI_DESIGN.md](docs/design/TUI_DESIGN.md) | TUI 交互规范 |
| [docs/design/TUI_MODEL_PROFILES.md](docs/design/TUI_MODEL_PROFILES.md) | 模型目录、会话选择与代理自助管理 |
| [docs/design/GATEWAY_DESIGN.md](docs/design/GATEWAY_DESIGN.md) | Gateway 设计 |
| [docs/modules/subagent/SUBAGENT_RUNBOOK.md](docs/modules/subagent/SUBAGENT_RUNBOOK.md) | 子代理、能力路由与 runner 手册 |
| [docs/guides/PLUGIN_GUIDE.md](docs/guides/PLUGIN_GUIDE.md) | 插件命令、`/plugins info` 四段、屏幕观察只看档、G2b 本机凭据开关 |
| [docs/design/PLUGIN_PACKAGES.md](docs/design/PLUGIN_PACKAGES.md) · [PLUGIN_ANY_LANGUAGE.md](docs/design/PLUGIN_ANY_LANGUAGE.md) | 插件包、任意语言插件与沙箱 |
| [docs/architecture/MY_AGENT_HOME_LAYOUT.md](docs/architecture/MY_AGENT_HOME_LAYOUT.md) | `~/.my-agent` 家目录布局 |
| [DESIGN_LEDGER.md](DESIGN_LEDGER.md) | 设计想法、落地状态与后续方向 |
| [CODEBASE_TREE.md](CODEBASE_TREE.md) | 目录树逐文件说明 |
| [docs/ROADMAP.md](docs/ROADMAP.md) · [docs/COMPLETED.md](docs/COMPLETED.md) | 待做与已完成清单 |
| [docs/decisions/](docs/decisions/) | 架构决策记录 |

## 许可

Copyright 2026 超级小叶子 (chaojixiaoyezi)。All Rights Reserved（保留所有权利，详见 [LICENSE](LICENSE)）。随包提供的 bubblewrap 沙箱二进制保留其自身许可、源码归档与来源说明，见 [NOTICE](NOTICE) 与 `agent_py_agent/vendor/bubblewrap/`。

# 插件宿主只读 API

状态：第 10 步本地实施（包描述 v4）。上位合同见 [可装卸插件方案](PLUGIN_LIFECYCLE.md)，与 [插件展示](PLUGIN_DISPLAY.md) 共用同一套公开投影。

## 解决问题

网页控制台、桌面窗口这类"界面型"插件需要持续读取宿主运行状态（活动、上下文、会话、插件），
但插件不能拿 owner 身份去调 Gateway 内部接口，也不能读宿主私有目录。展示面板只能被 TUI 轮询时拉取，
不适合插件自己的界面。这里给界面型插件一条受控的只读通道，让插件可以挂接各种形态的界面，而宿主只维护一个接口。

## 协议

- 包描述 v5 在 v4 基础上允许工具项声明 `observation` / `observation_ref`（观察候选，见[插件观察候选结构](PLUGIN_OBSERVATION_CANDIDATES.md)）；宿主 API 名单不变。
- 包描述 v4 在 v3 基础上增加 `host_api` 名单，目前只允许 `"read"`。只有声明了它的插件，启动时环境里才有
  `MY_AGENT_HOST_API_URL`（`http://127.0.0.1:<Gateway端口>/plugin-host/query`）与 `MY_AGENT_HOST_API_TOKEN`。
- 令牌在插件客户端构造时发放，绑定该插件激活；每个请求都复核激活仍是同一代，停用、卸载、换代或 Gateway 停止即失效，失效后不复活。
  直连模式（没有 Gateway HTTP 服务）不发放。
- 请求：`POST`，头 `X-Plugin-Host-Token`，正文支持两种模式（只接受回环来源）：
  1. 批量主题查询：`{"topics": [...], "thread_id": "..."}`。
  2. 单动作 Broker 查询：`{"action": "assets.list" | "assets.get" | "assets.topology" | "telemetry.tasks.list" | "telemetry.tasks.get" | "telemetry.tool_calls.list" | "telemetry.tool_calls.get" | "telemetry.tool_stats" | "telemetry.workflows.runs.list" | "telemetry.workflows.runs.get", "payload": {...}}`。
- 主题白名单：`threads`（最近 20 个线程的编号、截短标题、状态、更新时间、压缩代次）、`activity`（指定线程的
  activity/run_state/context，与面板主题同一投影）、`plugins`（插件 ID、版本、启用状态、简介）、`gateway`（进程号与端口），以及一等公民资产与遥测主题：`assets_summary`（四类一等公民描述符列表）、`topology`（`Monitor`/`Workflow`/`Script`/`Skill` 自由组合拓扑图 `nodes + edges`）、`recent_tasks`（最近布置任务的调用摘要）、`recent_tool_calls`（最近工具调用耗时明细）、`tool_stats`（各工具与各固化脚本的调用次数、成功率、均值/P50/P95/Max `duration_ms`；工具分组的 P50/P95 来自 1% 相对误差的按日对数分桶，逐工具以 `percentiles_approximate: true` 标明，脚本分组由明细精确计算）、`workflow_runs`（工作流运行状态与断点摘要）。
  owner 未加载时线程与活动为空并标注 `owner_loaded=false`，不为插件加载 owner 实例。
- 宿主内受控网关入口 `PluginBrokerService`（`agent_py_agent/agent/gateway_parts/plugin_broker_api.py`）对已认证 Gateway 请求还支持同 Owner 的 `assets.save`、`assets.update_sources`、`assets.bind` 与受控执行 `execute.tool`、`execute.script`、`execute.workflow`、`execute.workflow_resume`（插件只读 `grant` 令牌调用写操作将返回 `BROKER_SCOPE_DENIED`）。

## 边界

`/plugin-host/query` 只提供只读查询，没有提交消息、审批、停止、配置或文件访问，返回数据也不含消息正文、摘要、路径、设置或密钥。
插件把令牌放进自己的网页时必须留在服务端（浏览器只拿插件自己的会话令牌），不能把宿主令牌下发给浏览器。
v2 的写入和控制能力使用独立权限，`"read"` 仍只授予读权限。

## v2 会话请求终态

具备相应权限的插件通过 `/plugin-host/v2/call` 轮询会话请求，也可通过 `/plugin-host/v2/stream` 订阅。同一份 Gateway 规范终态决定 `request.state`、`terminal.status` 和流中的终态事件。正常封存后，这些状态及 revision 继续从同一规范记录读取。历史回执沿 Gateway 原判据解释待续与核验失败。

- `succeeded`、`failed`、`cancelled` 沿用原公开状态。`interrupted` 保留原 `INTERRUPTED` 错误码，适用于已中断的请求。
- `work_pending` 表示前台回合已关闭且后台工作待续。针对该请求再次取消会返回原终态，定向插话返回 `409 REQUEST_NOT_RUNNING`。`resources_stopped` 为 `null` 时，资源退出仍待核实。

## 全局 MCP 调用者身份凭据（#202）

- **开关**：只有管理员全局 `desktop.yaml` 的 `mcp_servers.<name>.host_identity_mode` 能开启，取值只认带引号的字符串
  `"off"`（缺省）或 `"owner_readonly"`（区分大小写）；其它任何值（布尔、空值、大小写变体）整条服务 `MCP_CONFIG_INVALID`
  不启动。开启时该条目的 `env` 不得自带 `MY_AGENT_HOST_API_URL` / `MY_AGENT_HOST_API_TOKEN`。参数中心对 `mcp_servers`
  按安全边界拒绝模型/子代理；管理员业务入口 `mcp_servers.create` 先核管理员再用同一解析器严格校验；插件/能力包客户端
  直接构造配置，永远是 `off`。
- **缺省关闭**：未开启的条目子进程环境与原来逐字节相同（`build_safe_env`），不会得到任何宿主身份变量，父进程里有也不继承。
- **发放**：开启后，每个 owner 自己的 `SimpleAgent` 启动该条目的子进程时，由注册层把本注册表冻结的规范 owner（`core`
  按本 Agent 配置解析）绑定到客户端，在同一令牌表（`plugin_host_api._GRANTS`）登记一枚与（该 owner, 该客户端/子进程）
  绑定的身份凭据，地址固定为回环 `/plugin-host/v2/call`。群 owner、未绑定 owner 或 HTTP 服务未运行时不发放、不注入。
- **唯一能力**：只允许 `user_space.identity.resolve`，且 payload 必须为空对象：结果是绑定 owner 本人的规范 `owner_id`、
  `identity`、只读 `role`（`admin` / `user`）与 `in_audit_group`（管理员与审计组本地账号为 true）。非空 payload、`as_user`、
  `X-Plugin-User-Session` 一律 403 `HOST_IDENTITY_TARGET_DENIED`；其它 v2 动作、`/plugin-host/v2/stream`、`/plugin-host/query`
  任一主题一律 403 `HOST_IDENTITY_SCOPE_DENIED`；全部 `outcome=not_started`。非回环来源不查身份凭据，与无效令牌同一拒绝。
- **失效**：每次请求现读账号启用状态、维护状态和管理员停用标记，停用后下一次请求即 403 `USER_DISABLED`；客户端 `stop`、
  子进程断开/替换（重连）、子进程退出（读端 EOF）、客户端被回收，以及 Gateway HTTP 服务停止（`set_host_api_base(None)`）都会
  使旧令牌立即失效。不设额外 TTL；令牌表大小只随存活客户端增长（每客户端至多一枚）。实现见 `plugin_host/mcp_identity.py`，
  测试见 `test_mcp_host_identity_credential.py`。

## 样本

`plugins/harness-console`（本地，待发布）是首个使用本 API 的界面型插件：网页与桌面应用窗口共用插件进程内只绑回环的服务，
服务端带宿主令牌调本 API 并做 1 秒缓存，浏览器只拿插件自己的会话 cookie；403 时页面提示"插件已停用或令牌失效"并停止轮询。

# 受信任门户的会话与出站管理接口

## 受托只读

门户先按自己的身份系统验证用户及 API Key。对审计角色或只读 Key，在原 Gateway 请求中显式提交 `"delegated_scope":{"mode":"read_only"}`。Gateway 的 G1／部署凭据校验传输来源。原生 Gateway 角色为 USER 和 ADMIN，上游 Key 到只读标记的绑定由受信任门户负责。应由门户按已验证身份构造委托字段和身份头。

普通 `/ask` 可携带该字段并查询当前工作区。委托请求单独排队。工具效果以冻结运行策略和补全后的参数为准，只有 `effect=read_only` 且 `mutates_workspace=false` 的工具能进入原审批。委托不授予新的文件或网络访问权。只读控制包括 `/status`、`/help`、模型查看与思考力度查看。写控制、生命周期、任务命令和工具拒绝使用 `DELEGATED_SCOPE_DENIED`，输入标记不合法使用 `DELEGATED_SCOPE_INVALID`。工具拒绝记录 `effect_outcome=not_started` 和 `handler_executed=false`。

受托请求可以查看权限、记忆、模型和插件。对同一接口的写操作，Gateway 在处理前核验委托范围。工具直接调用或嵌套调用 `restart_gateway` 都需要宿主生命周期权限；只读状态查询可使用 `gateway_status`。已安装插件的工具执行沿用宿主的 `dangerous` 分类；查看插件目录、状态和帮助属于不同的只读动作。

受托调用 `POST /client/models` 可以读取 `list`、`auxiliary_list`、`embedding_list`、`decision_read`、`decision_models`、`auth_status` 与 `auth_parameters`。会话已有绑定时读取本人当前设置，首次查看沿用本人的默认值。受托的 `/model`、`/effort`、`/help` 直接返回文字，已有探测通知保留给本人确认。受管本地账号发起对话仍须使用下述业务入口。

## 显式工作区与活跃输入

普通文本 `POST /ask` 显式携带 `workspace` 时单独排队。受理回执返回规范 `workspace_path` 和 `workspace_roots`。复用线程或继续执行时，Gateway 复核受理路径、目录身份及线程已有的工作区绑定。目录移动、同名替换、越界或与既有绑定冲突时返回 `GATEWAY_WORKSPACE_INVALID`。

原生 TUI 对已观察的活跃回合补充文字时，使用可信凭据调用 `POST /client/turn-input`，提供 `metadata.message_id` 与精确的 `metadata.expected_turn_id`。可带同回合的 `metadata.expected_execution`。工作区与执行选项仍经原回执检查，重试使用原消息编号。旧 Gateway 明确返回路由未注册时，新版 TUI 可在本次剩余预算内用同一消息走旧入口。受托请求使用普通提交入口。

## 受管本地账号提交工作区会话

对已启用的 `local/<uid>`，门户携带受信任 Gateway 客户端凭据以及本人通道/身份，经 `POST /client/business` 提交 `sessions.submit`。使用原凭据头 `X-Gateway-Token`、本人 `X-User-Id`、`X-Channel: local` 和当前门户会话的 `X-Conversation-Id`。受限账号沿本人的执行工厂使用其原有权限。下面的目录是接口示例，部署者应使用该账号已有个人工作区里的绝对目录。

```json
{
  "action": "sessions.submit",
  "request_id": "portal-example-01",
  "idempotency_key": "portal-example-01",
  "params": {
    "goal": "查看项目中的 README 并概括启动方式",
    "delegated_scope": {"mode": "read_only"},
    "workspace": {
      "cwd": "/srv/example/owners/local/alice/workspace/project",
      "roots": ["/srv/example/owners/local/alice/workspace/project"]
    }
  }
}
```

受理返回 HTTP 202，`data` 包含 `owner_id`、`thread_id`、`request_id`、`workspace_path`、`workspace_roots`。门户应保存确认的目录和线程。原请求重试复用同一幂等键；输入已变时换用新键。显式工作区从受理到线程绑定与执行都复核规范路径和目录身份。同名重建、悬空链接、越过本人工作区或与已绑定线程的工作区不一致，返回 `GATEWAY_WORKSPACE_INVALID`。禁用账号返回 `USER_DISABLED`；正常受管账号走通用 `/ask` 返回 `MANAGED_USER_BUSINESS_SCOPE_REQUIRED`，应改用上述业务动作。

`rbac.permissions.list` 将 `sessions.submit` 列为 `dispatch`。建线程后先查看模型或选择会话空间，门户仍可在同一条尚未绑定工作区的线程上首次提交。若两个不同目录竞争首次绑定，以宿主确认的目录为准，冲突方应核对回执。

## 管理员查改出站策略

| 方法与路径 | 作用 |
| --- | --- |
| `GET /admin/network-policies` | 逐页列出 owner 的显式配置、生效模式和受信宿主 broker 状态；使用返回的 `next_cursor` 继续。 |
| `GET /admin/network-policies/get?owner_id=local%2Falice` | 查看指定 owner 的校验结果、策略来源与当前 `permissions_sha256`。 |
| `POST /admin/network-policies/update` | 按当前权限文件指纹核验并原子更新 `enabled`、`egress`；保留其它权限字段。 |
| `GET /admin/network-policies/audit` | 按可选 `owner_id`、`decision` 筛选，单页 `limit` 上限为 100，原样传回 `cursor` 续页。 |

管理员应先读取指定 owner，复制其 `permissions_sha256` 到更新体的 `expected_sha256`。权限文件此前不存在时取返回的 `absent`。例如停用一个已纳管 owner 的出站权限时，提交 `owner_id`、`expected_sha256`、`enabled=false` 和 `egress=null`。冲突返回 409，先复核最新值；无效策略返回 422，按字段诊断修正。云元数据和 Gateway 已绑定端口继续受运行时拒绝规则保护。出站已经建立的传输与后续的策略判定有不同的生效时点。

四个入口使用原 Gateway 客户端凭据及具名管理员身份。通过受保护的回环连接或 TLS，发送已有的 `X-Gateway-Token`（或部署启用的等效本地凭据）、`X-User-Id`、`X-Channel` 以及本机既有管理员密码头 `X-My-Agent-Admin-Password`。身份、角色、请求来源和管理员密码均由宿主复核。密码不放在 URL、请求体、操作日志或审计事件里。个人账号、群聊、子代理和受托的非管理操作收到 403。

更新返回的 `changed` 和 `audit_recovered` 分别表示写入了新权限、补齐了先前已生效变更的审计。若 503 带 `effect_outcome=committed`，权限已经生效，应保留原请求全部字段和原摘要，照回执原样补记审计。若返回 `unknown`，先读取当前权限和审计记录核对。忽略副作用状态直接用新摘要再次更新可能提交另一项变更。

管理员查询策略、列表或审计时若超过读取期限，Gateway 返回 HTTP 503 和 `GATEWAY_HTTP_READ_DEADLINE_EXPIRED`，可重试同一查询。下一次根代理执行按当前策略生成网络工具列表，显式禁用和子代理已有的授权上限仍然生效。

管理员可在已绑定的私聊主会话用 `admin_controls(action="get_network_policy", owner_id="local/alice")` 查看策略，再用 `update_network_policy` 传入同一个 owner、原摘要、`enabled` 与目标 `egress`。身份沿现有管理员绑定核验，更新提交前再核验一次。群聊、子代理与受托调用会在执行前拒绝。

新建受管普通用户时，宿主默认保存 `enabled: false` 与 `egress: {mode: "public_only", allow: []}`。开启后允许公网和 `allow` 指定的内网目标。若已有出站对象省略 `mode`，按 `allowlist` 只使用该名单。普通 owner 的 `open` 仍经过永久基线核验，宿主消息适配和模型后端继续使用其原有出站配置。

Linux L2 部署项可在参数中心查询。宿主修改 `netns_*` 设置后重启，现有对应环境变量仍可覆盖。规则编译前先核验 owner 权限以及本次调用上界。域名使用宿主解析结果，通配允许只包含能核验的具体名称与地址。物理代次退出后，现有维护按原租约补账并回收资源；内核身份不明或审计未提交时保留待处理记录。实际后端可用性和所用配置来源由状态接口分别报告。

宿主审计只记录 owner、时间、判定、原因、已验证的主机和端口，策略更新另记操作者及前后权限指纹。审计读取用与筛选范围绑定的游标。Broker 写审计异常时通过本进程的 `audit_write_failures_total` 报告缺口。分页的覆盖范围仅为已落盘事件；该计数的作用域是返回状态的 broker 进程。新请求按当前权限与原路由授权上限重新裁决，已经批准并传输的响应可正常结束。

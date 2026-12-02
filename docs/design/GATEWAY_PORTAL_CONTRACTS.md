# 受信任门户的会话与出站管理接口

## 飞书登录账号名

飞书普通用户在机器人私聊用 `/account` 查看登录账号名，用 `/account set` 管理账号名，用 `/account password` 更改解锁密码。账号名取 2–32 位 ASCII 字母、数字、点、下划线或连字符，以字母或数字开头，去除首尾空白后统一存为小写。`admin`、`main`、`root`、`system`、`local`、`feishu`、`websoc`、`apagent`、`auditor` 和 `ingest` 为保留词。同名检测忽略大小写，且与本地普通账号互斥。已有账号名的修改要在卡片中验证当前解锁密码。密码只在密码框输入。

`feishu_login_username_policy` 可经配置热更新。默认 `required` 在普通用户下次私聊时暂存消息。已解锁存量用户补设账号名，已锁定存量用户在同一张卡填写原密码和账号名，成功后续送原消息。`on_unlock` 在下一次闲置解锁时要求补设。`optional` 的解锁卡可以留空，仍可主动补设。已绑定的飞书管理员沿用纯密码卡。解除绑定后适用普通用户规则。

受信任的门户调用插件宿主 `users.auth.login`，提交 `account_source="feishu"`、`password` 以及 `login_username` 或 `user_id` 中的一项。门户账号名表单用 `login_username`，由宿主忽略大小写匹配。既有 `user_id` 支持原 `open_id`、显式的 `providers/feishu/users/<open_id>` 和无冲突账号名。裸字符串与原 `open_id` 重合时，`user_id` 优先保留精确原 ID 的行为。未知账号名和错密统一返回 HTTP 401 `INVALID_CREDENTIALS`。登录页提示用户用飞书私聊设置的登录账号名与解锁密码登录，尚未设置时可先发私聊消息或 `/account`。

`users.auth.login` 和 `users.auth.verify` 返回 `owner_id`、`open_id`、`login_username`、`display_name`、`revision` 及原有会话字段。门户已验证该会话后，转发业务请求时使用 `X-Channel: feishu` 和 `X-User-Id: <open_id>`，并保留原有传输凭据。门户应对飞书来源隐藏本地改密按钮，引导用户回飞书私聊。账号名存于 `session_lock/private_chat_locks.db`，不改变飞书 owner、历史、工作区或记忆目录。账号名修改或清空、密码修改均撤销旧 Web 会话。Web `admin` 使用原独立凭据，已绑定的飞书管理员通过普通飞书登录时仍返回 HTTP 403 `ADMIN_OWNER_FORBIDDEN`。

管理员可以用 `my-agent credentials feishu-info|feishu-bind|feishu-clear`，或在原 `/users` 命令使用 `feishu-info <目标>`、`feishu-bind <目标> <登录账号名>`、`feishu-clear <目标>`。`admin_controls` 提供 `get_feishu_login_username`、`set_feishu_login_username` 和 `clear_feishu_login_username`。目标可以是规范 owner ID、飞书 `open_id`、账号名或全局唯一显示名，含空格的命令行目标使用引号。绑定与清除仅处理指定的既有飞书密码记录。

飞书可信入站、卡片点击者及既有资料接口提供的显示名写入 `identity/provider_identity/feishu.jsonl`。账号名仍由原 SQLite 提供。管理列表、单条读取和策略回执只组合返回公开身份字段。重名或不同标识同字时返回 `OWNER_IDENTITY_AMBIGUOUS`、`effect_outcome="not_started"` 和可供核对的 `candidates`。管理员可用规范 owner ID 重试，也可用 `login_username:<账号名>`、`open_id:<飞书ID>` 或 `display_name:<显示名>` 明确指定标识类型。显示名匹配需要完整读到原身份来源，超出核验预算或来源损坏时仍可使用已知规范 owner ID。

身份账本采用原文件追加协议。登录、管理和既有身份读口复用按文件代次核验的内存投影，并按主体、租户或公开显示名索引取得当前结果。复用时读取固定长度的文件首尾，避免同一时间刻度内的同长写入绕过代次校验。正常增长只需从上次核验的位置续读，单条非法或损坏记录仍有诊断。受控修复历史应替换账本文件，以便所有进程识别新代次。读取和查询不另外持久化身份数据。

消息携带可信姓名且身份账本的写锁繁忙时，接收端保留原事件供运输重投，本次尚未派发。已确认的事件继续走现有去重保护。姓名按已核验的原事件时间更新，未提供原观察时间的事件可以建立初始姓名。晚到的旧事件可以正常投递正文，姓名仍沿原主体的最新观察。若可丢弃的同名观察占原文件过半且超过一个顺序读取块，原写者在同一把锁内流式压实。保留实际变化、每个租户的首次出现顺序和最新水位，核验原代次后耐久替换同一文件。网络策略的规范文件是 `owners/providers/feishu/users/<open_id>/permissions.json`。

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

## 业务上传登记与备份

业务上传沿原 owner 写锁判重并冻结 `artifacts/business/data/artifacts/registry.jsonl` 的旧登记字节。后续登记写入 `registry-segments/`，由同级 `registry.head.json` 提交。读者沿同一逻辑字节偏移分页，原有版本授权继续适用。分段启用后，所有写进程须使用支持提交头的版本。

备份应在原业务写锁下保存完整 `artifacts/business/` 子树。恢复时保留旧登记字节、提交头和已提交分段。冷核验与精确行读取可发现分段损坏。外部原地改写无关旧分段时，已预热的上传路径可能直到读到该行或重建索引才发现。

## 管理员查改出站策略

| 方法与路径 | 作用 |
| --- | --- |
| `GET /admin/network-policies` | 逐页列出 owner 的显式配置、生效模式和受信宿主 broker 状态；使用返回的 `next_cursor` 继续。 |
| `GET /admin/network-policies/get?owner_id=local%2Falice` | 查看指定 owner 的校验结果、策略来源与当前 `permissions_sha256`。 |
| `POST /admin/network-policies/update` | 按当前权限文件指纹核验并原子更新 `enabled`、`egress`；保留其它权限字段。 |
| `GET /admin/network-policies/audit` | 按可选 `owner_id`、`decision` 筛选，单页 `limit` 上限为 100，原样传回 `cursor` 续页。 |
| `GET /admin/network-policies/defaults` | 查看新 owner 网络默认模板（`external`、`local` 与固定的 `audit_group`）、当前 `revision`、来源和最近一次修改 `last_change`。 |
| `POST /admin/network-policies/defaults/update` | 按 `expected_revision` 核验后原子替换 `external` 和/或 `local` 模板，每次修改在出站审计账本记一条 `kind=defaults_update`。 |

策略管理接收的 `owner_id` 参数也支持上述账号名、`open_id` 和全局唯一显示名。写入前解析并固定原规范 owner，继续核验前台管理员和 `expected_sha256`。用账号名或显示名写入时，更新体还须带读取回执中的规范 owner_id 作为 `expected_owner_id`；该名字已改指其他 owner 时返回 409，不写入。成功回执带真实解析后的公开身份，出现歧义时保持权限文件及原审计账未动。

管理员应先读取指定 owner，复制其 `permissions_sha256` 到更新体的 `expected_sha256`。权限文件此前不存在时取返回的 `absent`。例如停用一个已纳管 owner 的出站权限时，提交 `owner_id`、`expected_sha256`、`enabled=false` 和 `egress=null`。冲突返回 409，先复核最新值；无效策略返回 422，按字段诊断修正。云元数据和 Gateway 已绑定端口继续受运行时拒绝规则保护。出站已经建立的传输与后续的策略判定有不同的生效时点。

四个入口使用原 Gateway 客户端凭据及具名管理员身份。通过受保护的回环连接或 TLS，发送已有的 `X-Gateway-Token`（或部署启用的等效本地凭据）、`X-User-Id`、`X-Channel` 以及本机既有管理员密码头 `X-My-Agent-Admin-Password`。身份、角色、请求来源和管理员密码均由宿主复核。密码不放在 URL、请求体、操作日志或审计事件里。个人账号、群聊、子代理和受托的非管理操作收到 403。

更新返回的 `changed` 和 `audit_recovered` 分别表示写入了新权限、补齐了先前已生效变更的审计。若 503 带 `effect_outcome=committed`，权限已经生效，应保留原请求全部字段和原摘要，照回执原样补记审计。若返回 `unknown`，先读取当前权限和审计记录核对。忽略副作用状态直接用新摘要再次更新可能提交另一项变更。

管理员查询策略、列表或审计时若超过读取期限，Gateway 返回 HTTP 503 和 `GATEWAY_HTTP_READ_DEADLINE_EXPIRED`，可重试同一查询。下一次根代理执行按当前策略生成网络工具列表，显式禁用和子代理已有的授权上限仍然生效。

新 owner 网络默认模板只影响之后首次初始化的 `permissions.json`：飞书等外部来源首条消息建档时取 `external`，没有账号登记的本地 owner（`local/<uid>`，如瘦 TUI 首次连入）同样取 `external`；新建本地普通用户（已启用的账号登记）取 `local`，审计组账号固定关网（`audit_group`，不可修改）；本地普通账号的权限文件被删后重建时同样按这一规则，账号登记不可读或未启用时按关网。三种模式只用 #195 `network` 字段表达：`default_open` 为 `{"enabled": true}`，`default_closed` 为 `{"enabled": false}`，`allowlist` 为 `{"enabled": true, "egress": {"mode": "allowlist", "allow": [...]}}`。修改后下一个新 owner 立即生效，无需重启；既有 owner 的权限文件不会被改写，批量改既有 owner 不在此入口。更新体为 `expected_revision`（GET 回执的 `revision`，随包默认时为 0）加至少一个模板；修订号已变返回 409 `NEW_OWNER_NETWORK_DEFAULTS_CONFLICT`，allow 覆盖云元数据、回环、未指定地址或 localhost 时返回 422 `NEW_OWNER_NETWORK_DEFAULTS_BASELINE_PROTECTED`，均未写入。503 `NEW_OWNER_NETWORK_DEFAULTS_AUDIT_PENDING`（`effect_outcome=committed`）表示模板已生效、审计待补记，原样重发同一请求即补记且不会再次修改。入口与上述四个入口同一管理员核验，参数在核验通过后才读取；`agent_config.yaml` 的 `new_owner_network_template_external/local` 只登记随包默认，参数中心、`/settings` 与模型都只读。

管理员可在已绑定的私聊主会话用 `admin_controls(action="get_network_policy", owner_id="local/alice")` 查看策略，再用 `update_network_policy` 传入同一个 owner、原摘要、`enabled` 与目标 `egress`。身份沿现有管理员绑定核验，更新提交前再核验一次。群聊、子代理与受托调用会在执行前拒绝。

新建受管普通用户时，宿主默认保存 `enabled: false` 与 `egress: {mode: "public_only", allow: []}`。开启后允许公网和 `allow` 指定的内网目标。若已有出站对象省略 `mode`，按 `allowlist` 只使用该名单。普通 owner 的 `open` 仍经过永久基线核验，宿主消息适配和模型后端继续使用其原有出站配置。

Linux L2 部署项可在参数中心查询。宿主修改 `netns_*` 设置后重启，现有对应环境变量仍可覆盖。规则编译前先核验 owner 权限以及本次调用上界。域名使用宿主解析结果，通配允许只包含能核验的具体名称与地址。物理代次退出后，现有维护按原租约补账并回收资源；内核身份不明或审计未提交时保留待处理记录。实际后端可用性和所用配置来源由状态接口分别报告。

宿主审计只记录 owner、时间、判定、原因、已验证的主机和端口，策略更新另记操作者及前后权限指纹。审计读取用与筛选范围绑定的游标。Broker 写审计异常时通过本进程的 `audit_write_failures_total` 报告缺口。分页的覆盖范围仅为已落盘事件；该计数的作用域是返回状态的 broker 进程。新请求按当前权限与原路由授权上限重新裁决，已经批准并传输的响应可正常结束。

## 门户统一认证（/portal-auth/*）

受信任门户不再直接读取宿主的管理员密码文件、`local_users/<uid>.json` 或 `session_lock/private_chat_locks.db`，改为调用 Gateway 的只读身份接口。三个入口登记在独立控制车道，不排在普通请求、模型推理或会话执行之后。

**门户凭据。** 宿主管理员在本机主用户配置下运行 `my-agent credentials portal-create <portal_id>`，命令只在这一次输出中显示门户令牌 `<portal_id>.<secret>`，管理员把它存入门户的密钥存储。宿主只在 `config/portal-credentials.json`（0600）保存 scrypt 加盐散列与公开元数据，之后任何命令或接口都不能取回明文。`portal-rotate` 换发新令牌并让旧令牌立即失效，`portal-revoke` 吊销，`portal-list` 只列编号、修订与时间。`portal_id` 只取自已验证的令牌，请求体不能自报。门户令牌不能访问其它 Gateway 路由，宿主客户端凭据 `X-Gateway-Token` 也不能代替门户令牌。

**调用要求。** 每个请求携带唯一的 `X-My-Agent-Portal-Token` 头。只接受本机回环或直接 TLS 连接；当前 Gateway 没有 TLS 监听，跨主机部署应在门户所在侧经同机反向代理以回环访问，跨主机明文调用返回 403 `PORTAL_TRANSPORT_FORBIDDEN`。带 `Origin` 头的浏览器请求返回 403 `PORTAL_ORIGIN_FORBIDDEN`。缺少、错误或已吊销的令牌返回 401 `PORTAL_AUTH_REQUIRED`。传输与令牌核验先于读取请求体；正文须为长度明确的 `application/json`，字段集合闭合，不合规返回 400 `PORTAL_AUTH_REQUEST_INVALID`。

| 方法与路径 | 请求 | 成功回执 |
| --- | --- | --- |
| `POST /portal-auth/verify-password` | `username`、`password`、`client_ip`（终端用户 IP），可选 `totp_code` | `{"ok": true, "principal": {...}}` |
| `POST /portal-auth/introspect` | `owner_id`、`username`、`auth_source`、`revision`、`pwd_fp`（均取自上次核验的 principal） | `{"ok": true, "active": true/false, "reason_code": "...", "principal": {...} 或 null}` |
| `GET /portal-auth/status` | 无 | `{"ok": true, "initialized", "multi_user", "supported_sources": ["admin", "local_user", "feishu_portal"]}` |

`verify-password` 按来源依次认领用户名：`admin` 用原管理员密码与失败节流（每个门户单独计数，10 分钟内错 5 次锁 10 分钟）；已登记的本地账号先按门户与账号单独计数的失败节流（同为 10 分钟内错 5 次锁 10 分钟）验原账号密码（验密期间并发失败已触发锁定时，正确密码同样返回 429 `AUTH_LOCKED_OUT`），密码正确后才做停用与 owner 检查（账号状态不向错误密码公开），账号启用了 TOTP 时须同时提交 `totp_code`；其余用户名按飞书登录账号名解析，沿 #200 私聊锁库的解锁密码与飞书卡片共享的失败退避，只核验不刷新私聊活跃时间。飞书账号的停用、未接入或已绑定管理员等状态只在密码正确后才公开。

`principal` 只含 `username`、`display_name`、`role`（`admin`、`user` 或 `auditor`）、`owner_id`、`auth_source`、`status`、`revision`、`pwd_fp`、`can_write`、`read_only` 与 `in_audit_group`，不含密码散列、盐或宿主路径。审计组本地账号的 `role` 为 `auditor`、`read_only=true`，门户转发其请求时应按前文"受托只读"提交只读委托。`pwd_fp` 是宿主会话密钥下对原凭据指纹的 HMAC 截断值，改密、启停第二因素后改变；它不是散列，门户只应原样保存和回传。`revision` 始终在 JSON 安全整数内（小于 2^53；飞书账号取原 63 位修订的低 53 位），JS/TS 与 Go 解码后原样回传即可复核。主体由验密时的同一份凭据构造；验密过程中凭据或认证设置被改动时本次返回 401 `PASSWORD_CHANGED`，让用户重新登录。飞书账号验密后按当前有效身份重读复核：验密期间被绑定为管理员或被停用时分别返回 403 `ADMIN_CHANNEL_BOUND_FORBIDDEN`、`ACCOUNT_DISABLED`，身份绑定换代返回 401 `PASSWORD_CHANGED`。

`introspect` 不需要密码，按当前事实重建主体。`active=false` 时 `principal` 为 `null`，门户应结束本地会话并要求用户重新核验。`reason_code` 为 `ACTIVE`、`PASSWORD_CHANGED`（改密或认证设置变化）、`REVISION_CHANGED`（启停、审计组角色或 owner 变化）、`ACCOUNT_DISABLED`、`AUTH_LOCKED_OUT`、`ADMIN_CHANNEL_BOUND_FORBIDDEN` 或 `PRINCIPAL_NOT_FOUND`（账号删除或登录名变更）。`initialized` 表示管理员密码已设置；`multi_user` 表示已有本地账号或飞书私聊锁库。

| 错误码 | HTTP | 含义 |
| --- | --- | --- |
| `INVALID_CREDENTIALS` | 401 | 用户名或密码不正确（未知用户名同样返回此码）。 |
| `ACCOUNT_DISABLED` | 403 | 账号已停用或不可在此通道登录。 |
| `AUTH_LOCKED_OUT` | 429 | 失败次数过多，按 `retry_after_seconds` 等待后再试。 |
| `ADMIN_CHANNEL_BOUND_FORBIDDEN` | 403 | 飞书账号已绑定为管理员，应改用 `admin` 登录。 |
| `TOTP_REQUIRED` / `TOTP_INVALID` / `TOTP_RATE_LIMITED` | 401/401/429 | 本地账号已启用第二因素；限速时附 `retry_after_seconds`。 |
| `PASSWORD_CHANGED` | 401 | 核验过程中凭据或认证设置被并发改动，请重新登录。 |
| `PORTAL_AUTH_UNAVAILABLE` | 503 | 宿主身份存储或审计账不可用，本次未完成核验，可稍后重试。 |

每次核验、复核以及门户凭据失败都追加到 `data/portal-auth/audit.jsonl`（0600，按段轮转，每段最多 5000 条），只记录门户编号、对端 IP、门户报告的 `client_ip`、目标用户名、来源与结果码，不记录密码、散列或令牌。目标用户名只记能解析为现存账号的规范名；解析不到的输入（例如误填进用户名框的密码）不记原文，只记宿主会话密钥下的截断 HMAC `target_digest` 供关联。门户令牌仍按 scrypt 散列存放；同一进程内验过的令牌按（门户、当前散列、令牌 HMAC）缓存，轮换与吊销立即生效。成功结论无法入账时返回 503，不把未留痕的结果交给门户。原有同机文件读取方式在过渡期保持可用，本接口不改变上述文件格式。

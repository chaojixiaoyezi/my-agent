# 无人值守 IM、私人输入与受控飞书 CLI

状态：2026-10-14，P01–P12 代码集成中，综合 gate、发行及本机部署尚未登记完成。此前只读评估中的缺陷与事实保留为历史，当前行为以本文件和正式工具合同为准。

## 正常执行与止损

共享 `home/config/capability_config.yaml` 是新增部署边界的唯一配置源。`owner_default_permission_mode: auto` 仅在 owner 未显式选择时继承，显式 ask/auto/full-access 保持；非法策略拒绝，auto 不扩大路径、网络、角色、资源或插件范围。仅可信本机 local/main 的管理和重启操作免可选确认，普通/群/子代理不能借发起人身份得到宿主权限。

本人取消子代理、托管进程及会话停止沿原控制链免可选审批；跨 owner、非父子或错误执行身份仍拒绝。群与无人值守剩余人工确认在发布 pending 前终止为 `APPROVAL_NONINTERACTIVE`。交互确认使用共享 `tool_approval_timeout_seconds: 1800` 的绝对截止；运输失败、无人可批和超时分别形成不可自动重询的原操作结果，不用新 call/attempt 重开期限。需要新授权时由明确用户控制重新发起任务，不能用模型正文清拒绝账。

卡片回调按 kind/reference/action 去重；未解锁或无效点击不消耗合法决定。原人、原调用、期限和取消状态仍在各处理器重核，重复已决定的回调保持幂等。

## 私人输入、凭据和恢复

`request_credentials` 可声明必要字段，并查询、更新、撤销自己的准确引用。群中发起后给原发起人私聊卡，群不显示密码表单。值加密保存在原私人交互目录，只返回不透明 cref；不下发到脚本环境、普通文件、模型或子代理上下文。

原 SessionTask 引用输入依赖，工具调用完整归档后退出工作片，结清 claim 并释放当前聊天执行权。输入回调与原输入截止使用原 runtime Wake；核验准确人、任务、子树、取消及现行权限后恢复一次。待输入不是常驻 worker；每根最多32个原子输入槽，重复不新增槽、终态立即释放，超额无新私卡/秘密残留。不新增每员工等待线程或历史扫描。停止原任务同时取消待输入，不误撤销已单独授权的可用凭据。

宿主 HTTP 引用使用支持原 Basic/Bearer/header 及声明式登录 JSON、Cookie/CSRF、一次401刷新、受控签名。认证、跳转和回显仍走原网络及秘密净化合同；未知写入不自动重放。不能把任意脚本加密计算当作秘密不可见通道。

## 渐进发现与飞书使用

`list_tools` 返回本人真实审批模式、来源、路径/网络边界及可用/折叠/未配置原因；`tool_search`按需加载具体 schema，沿当前线程跨 Compact 保持。普通主/子/后台工具集合沿父级、角色和 owner/任务交集；leaf 不获得宿主管理或派工能力。`/help` 和 `/status`给同源导航与权限事实，查询不会修改权限。

`feishu_cloud` 仍是云文档操作入口，消息和文件继续沿原 Delivery。新增后端采用固定官方 lark-cli v1.0.98 提交的公开 Go 扩展，仅接宿主冻结的方法/官方路径/身份和私有 stdin；不开放任意 CLI 参数、登录缓存、宿主密钥导出或程序下载。本人模式先用同一UAT做一次固定userinfo只读验证，并核对宿主actor；业务仅发一次，阻止自动重试/重定向，保留 HTTP 和供应商 code；CLI失败不会切换另一后端重放写入。

默认 `feishu_cli_backend_enabled: true`，完整安装包内含对应平台程序、来源与许可证。开发源码没有发行二进制时如实显示未安装。部署者显式关闭此键才使用原宿主 HTTP 后端，权限合同不变。

群使用应用身份，只能操作当前群已共享或准确管理员授权的资源。普通私人用户也可使用应用身份处理已共享文档；个人资源选择 `identity=user`，先用渐进工具 `feishu_auth` 建立本人 OAuth。元数据、资源权限、表格保护及正式业务操作使用同一本人身份，不能先借应用或管理员查资源。本人token只在宿主密文记录中，刷新仍核验原open_id与范围；群不能共用管理员或某成员个人登录。

## 部署配置与验收边界

新增六项部署参数均只由部署者修改，模型不能写 owner 局部覆盖：

```yaml
owner_default_permission_mode: auto
tool_approval_timeout_seconds: 1800
feishu_cli_backend_enabled: true
feishu_user_oauth_enabled: true
feishu_oauth_redirect_uri: ""
feishu_oauth_scopes:
  - offline_access
```

本人OAuth须部署者配置准确的 `/feishu/oauth/callback` 回调（公网用 https；内网见下节）并在飞书开放平台登记，发布对应用户权限及 scope。空回调明确未配置，不能伪称已可本人登录；应用身份的现有群文档操作不依赖个人回调。浏览器公开回调先验原交互MAC，再验owner/actor、期限及任务；授权代码和token不进入日志或模型。

开发验收沿合同→真工具/假模型→隔离后台/IM回调→少量真实环境；Go包装测试使用合成运输执行真实官方命令。合成接口证明本仓库主链，不能替代真实租户权限、首次私人发卡、移动端表单或OAuth后台登记，也不证明几十万用户吞吐。更广安全专项仍暂停，本文只记录本期批准的正常执行和权限接缝修复。

## 权限帮助与本人会话读取（2026-11-09，源码集成中）

`feishu_auth action=permissions/status` 现在返回当前部署应用的 `permission_settings_url`、
`event_settings_url`、各能力所需 scopes/events、本人 OAuth 状态和准确配置阻塞。
没有应用或 OAuth 回调时仍可发现只读帮助；申请入口始终标记 `permission_status=not_verified`，
不能把配置、链接或模型声明当成飞书已授权限。实际 authorize/revoke 继续要求原私人 owner、
应用凭据、部署范围、原任务/网络及本人 OAuth 合同；群只能查询配置帮助，不能共享个人 OAuth。

后台申请、租户审核/发布和本人 OAuth 为不同步骤。首次用户授权仍需本人点击卡片，之后沿原
密文授权刷新。新模板默认申请本人会话发现与单聊/群历史读取范围；部署定制 scope 列表继续
作为宿主上界，不因模型调用扩权。旧模板迁移及真实内网权限验收另记，不把源码测试作为
应用后台已经开通或内网问题已修复的证据。

申请清单按实际接口区分：会话枚举的 `im:chat:read` 不能代替精确群信息读取的
`im:chat:readonly`。接收所有用户群消息使用 `im:message.group_msg`，包含其他机器人则使用
`im:message.group_msg.include_bot:read`；精确消息读取和群成员核验仍各守原平台权限。
接收事件需在同应用事件配置订阅 `im.message.receive_v1`，不能只申请接口权限而漏掉事件配置。

## 内网本人授权与本人云文档只读（2026-12-09）

回调地址规则（`redirect_uri_problem` 单一实现）：路径必须正好是 `/feishu/oauth/callback`，不带查询、片段或账号密码；
https 不限主机；http 只接受回环（127.0.0.0/8、::1、localhost）或内网 IP 字面量（10.0.0.0/8、172.16.0.0/12、
192.168.0.0/16、fc00::/7），域名一律要求 https，避免授权码明文出内网。不合格时 `feishu_auth authorize` 的拒绝原样
给出具体问题与接受的形式，不发卡。

`feishu_oauth_callback_listen`（部署键，默认空=关闭）填 `IPv4:端口` 或 `[IPv6]:端口` 时，Gateway 启动同时开一个
只服务 `GET /feishu/oauth/callback` 的监听（复用原回调处理器；其它路径与方法一律 404，不经此端口暴露任何
Gateway API），随 Gateway 停止并登记进沙箱端口表。监听端口与回调地址端口不一致、回调地址不合格、与 Gateway
同端口或格式不对时，在任何 bind 之前拒绝启动（`OAUTH_CALLBACK_LISTENER_INVALID`，消息给出改法）。部署配置
本身读不到时不开监听，只记警告。

浏览器打不开内网回调页时，用户可把地址栏完整地址私聊发给机器人：适配器在会话锁、暂存与派发之前截下
（不进模型、会话、暂存或日志），经 `/client/feishu-oauth-paste`（适配器凭据 + 私聊 + 已认证发送者）走同一验签与
兑换路径；发送者必须就是原授权人。回执固定：成功同浏览器回执；他人地址 `FEISHU_OAUTH_PASTE_ACTOR_MISMATCH`；
已过期/已被新卡替换/签名不符 `FEISHU_OAUTH_PASTE_STATE_STALE`（提示重新点最新授权卡）；不完整
`FEISHU_OAUTH_PASTE_INVALID`。私聊正文只要含回调路径加查询串就截下（主机可为 IPv6 方括号形式）；缺 `http(s)://`
等认不出完整地址时也截下并回复 `FEISHU_OAUTH_PASTE_INVALID`，不交给模型。群聊永不用于本人授权：群里贴出的同类地址
（无论是否 @机器人）在群观察记录、会话与派发之前截下，不调用 Gateway、授权码不被使用，只回复原消息“请撤回并改在与机器人的
私聊里发送”；同一地址随后私聊发送仍可完成授权。授权卡第三行提示这一兜底。

默认申请清单加入 `search:message`、`search:docs:read`、`im:chat.members:read`、`drive:drive:readonly`、
`wiki:wiki:readonly`、`docx:document:readonly`、`sheets:spreadsheet:readonly`、`bitable:app:readonly` 及通讯录
`contact:contact.base:readonly`、`contact:user.base:readonly`；清单变化让已保存授权显示 `configuration_changed`，
用户须重新点授权卡后新能力才可用。各本人能力所需 scope 只登记在 `settings/capability_config.py` 的
`FEISHU_USER_SCOPES` 一张表：默认清单（`offline_access` + 表内全部 scope）、`feishu_auth status` 的
`required_scopes`/`missing_requested_scopes`、消息查询与云文档读取的权限事实和报错都由它生成。
`drive:drive.metadata:readonly` 是可选 scope（`FEISHU_USER_OPTIONAL_SCOPES`），默认不申请——管理员未开通的 scope
会让一键授权失败；未申请时云文档搜索不发元数据请求，链接按类型拼出并在 coverage.notes 说明，结果仍算完整。
安装器迁移 `feishu-oauth-default-scopes-v2` 把安装配置里恰好等于某个旧版默认（`["offline_access"]`、旧 5 项、
旧 6 项；v1 迁移曾把模板清单写进配置）的 `feishu_oauth_scopes` 改成一行注释（写明旧值），此后跟随版本默认；
定制清单与空列表不动。回退到上一版时该版按自己的默认（即原 6 项）运行，它的 v1 迁移见到键不存在不做改动。

本人身份（`identity="user"`）的只读动作由飞书平台按本人可见性判权，授权事实记为
`{"source": "feishu_user_token", "permission": "platform_enforced_read"}`，不再要求宿主协作者核验；写入仍走原资源授权。
平台拒绝映射为带改法的错误：99991679/99991672 → `FEISHU_USER_SCOPE_REQUIRED`；HTTP 403、131006、1254302 →
`FEISHU_USER_RESOURCE_FORBIDDEN`；1770033 → `FEISHU_CLOUD_CONTENT_TOO_LARGE`；1061045 与 HTTP 429 →
`FEISHU_CLOUD_RATE_LIMITED`。`identity="user"` 的调用会先把当前回合绑定为任务（与 `feishu_auth authorize` 同一晋升
机制），本人 token 只发给有准确任务与执行权的回合；此前普通 Gateway 回合里的本人读取会因没有任务而报授权不可用。
`channel_messages` 的 `selector="user"`（search、list_chats、list、status）同样在本人身份调用处晋升。晋升对用户不可见：
一轮最多晋升一次，回合结束任务即完成；/status、im_task_status、`my-agent task list` 与飞书回复都和普通回合一致，
只在宿主留下一条已完成的任务记录和 owner `runs/<日期>/` 下一份约 5 KB 的运行归档（与执行过命令或写文件的回合相同；
`my-agent background-main-agent status` 的任务计数会随之增加）。
`docs_search` 结果超过宿主 4000 字预览时，另给不超过 10000 字的模型视图（命中顺序、`url`、`resource_id`、摘录与
coverage），完整 JSON 仍归档。

## 当前云工具覆盖

| 能力 | 当前公开动作或边界 |
|---|---|
| 已有电子表格 | `sheet_meta`、`sheet_read`、`sheet_append`、`sheet_update`、`sheet_add`、`sheet_rename` |
| 已有文档 | `document_read`、`document_append`；本人只读 `document_text`（docx 纯文本，字符上限与续读位置） |
| 本人云文档检索 | `docs_search`（仅 `identity="user"`；每条带 `url`；`with_excerpts` 读前 N≤5 篇给关键词摘录与位置，失败与超时进 coverage） |
| Wiki准确节点定位 | `wiki_resolve`，定位结果不自行授予底层对象权限 |
| 样式、行列及文档块修改 | 尚无公开动作；后续可沿同资源编辑权限扩展，但仍需对应参数、验证和未知写入恢复合同 |
| 新建文档或整个工作簿 | 尚未实现；须先定义目标文件夹/根目录创建权、对象归属与原操作恢复，已有文档 edit 不能代表容器 create |
| 多维表 | 本人只读 `bitable_tables`、`bitable_search`（游标绑定 owner/应用/本人/查询；高级权限可能返回空）；写入与创建尚未实现，表、字段、记录及应用创建分别需要准确资源与归属合同 |
| 导入、导出 | 尚未实现；导入涉及上传和创建，导出涉及异步任务、下载与产物登记 |

功能缺失由工具 Schema 和上述覆盖事实表达，不能通过向用户索取应用密钥、把共享凭据写到
任务脚本或开放任意 HTTP 来补。官方范围参见[云文档概述](https://open.feishu.cn/document/server-docs/docs/docs-overview)。

## 建议下一步

先完成集成 gate 与包内主链验收，再按同一提交部署本机和发布Linux更新包。真实个人OAuth验收需要部署者登记回调与专用测试资源；可独立于群应用身份验收并行，不改变生产监控或替员工授权。

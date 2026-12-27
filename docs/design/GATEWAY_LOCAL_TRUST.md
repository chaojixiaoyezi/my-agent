# Gateway 本机来源信任与模型命令沙箱（GATEWAY_LOCAL_TRUST）

> 当前实现（2026-10-13，待同源最终 gate）：原 G2b 强制期完成，gateway_require_local_credential 已退休；任何来源均需有效 G1/部署 token 才采用身份头。客户端读取失败零请求，无降级。原路由档在业务前守门，插件 host-API 令牌保持独立。真实 Agent 或中间件启动必须有正确宿主根；仅无 Agent、无中间件的独立运输监听器可报告凭据不可用，这不提供用户隔离。下方两阶段/开关说明为历史迁移记录；详见 [本期安全复核](IM_SECURITY_AUDIT_20261013.md)。


- **状态**：3a 2026-10-03 定稿，实施中（be 起草，分支 `claude/be-gateway-local-trust` 头 `37a5a2ba7`，基于 `claude/3a-step17h` `a602d6ad6`；并入 step17i）。分工：G4、G5 由 be 实现、ae 评审；G1+G2a、G6 由 my-agent 会话实现、9b 评审；G3 在 G1 之后；G2b 等生产计数归零。ae（第 (1) 层）、9b（第 (2) 层 + 端点清单）评审意见已并入本版。
- **评审**：ae（Seatbelt/Landlock 实测，4 条必须改）、9b（代码核对 + 26 条路由档位，3 条必须改 + 4 条建议）均已采纳并入。
- **方向**（3a 定）：两层都要。
  1. 模型的命令沙箱连不到本机 Gateway：按端口结构化拒绝；macOS 用 Seatbelt，Linux 写清办法和实测计划。
  2. Gateway 的特权入口只认宿主自己持有、模型读不到的凭据。
- **关联**：
  - `HOST_CONFIG_WRITE_GUARD.md`（H3：宿主文件对模型只读、凭据对文件工具不可读）；
  - `PLUGIN_EVENT_HOOKS.md` 8.1 节与第 17 节（`call_origin=host_command` 免收紧的可信度依赖本设计，已列为 3a 待定项）；
  - `ADMIN_CHANNEL_IDENTITY.md`“已知边界”（本机回环调用方即本机管理员）；
  - `HOST_COMMAND_EXECUTION.md`（“网络可信来源不等于操作授权”）；
  - `PLUGIN_HOST_API.md`（插件宿主 API 按激活发令牌、只读、回环）。
- **证据**：
  - be：`~/.my-agent/decision-evidence/gateway-local-trust-20261003/`（Seatbelt 端口拒绝探针；`mapped_v4_verify.py` 独立复核 IPv4 映射绕过与 `*:<port>` 修复——`localhost:<port>` 放行 `::ffff:127.0.0.1` 且服务端认成 `127.0.0.1`，`*:<port>` 全拒）。
  - ae：`~/.my-agent/decision-evidence/review-gateway-local-trust-514d2e934/`（`seatbelt_mapped_v4_probe.py`、`landlock_probe.py`、`landlock_bwrap_probe.py` 等，Linux 车道内核 6.12/ABI 6）。
  - 9b：同目录 `README.md`、`ENDPOINT_TIERS.md`（26 条路由档位）。
  - 所有探针都只连自起的随机端口假服务，没碰生产 8420，无外网流量。

## 0. 结论摘要

1. 缺口是一句话：Gateway 判断“可信”只看对端是不是回环地址（`auth/middleware.py:66`），不带身份头的回环请求直接当本机管理员（`:82`）；而模型命令的沙箱默认联网、不区分回环（`attempt/sandbox.py:67`）。两件事叠加，模型在 `run_command` 里发一个本机 HTTP 请求就落在“本机管理员”这一侧。
2. 文件通道已经被 H3 挡住了（审批决定文件、请求队列都在 `workspace/runtime/` 下，对模型只读）。剩下的缺口全在 HTTP。
3. 权威修复是第 (2) 层：Gateway 每次启动生成一份“本机客户端凭据”，放在模型读不到的位置；回环来源不再自带信任，可信改成“持有这份凭据，或持有原有的 `gateway_auth_token`”。本机的真实客户端（TUI、IM 适配器、CLI 薄客户端）启动时从宿主拿这份凭据；模型命令既读不到凭据、也（第 (1) 层）连不到端口。
4. 第 (1) 层是纵深防护：在模型命令沙箱里按端口拒绝连 Gateway。macOS 已实测可行（见第 2 节）；Linux 用 Landlock 的网络规则，先在 Linux 车道实测再定，内核不支持时如实报结构化事实、绝不悄悄退回放行。
5. 两层的关系：第 (2) 层保证“连上了也没用”，第 (1) 层保证“根本连不上”。任一层单独都不够——只做 (1)，别的本机进程仍能无凭据驱动 Gateway；只做 (2)，凭据分发多一环且 IPv6/未来传输仍可能绕过端口直觉。两层一起上才闭合。

## 1. 第 (2) 层：Gateway 特权入口认宿主持有的凭据

### 1.1 本机客户端凭据

- **是什么**：一个随机串（`secrets.token_urlsafe(32)`），存在模型读不到的位置，本机真实客户端读它、放进请求头。
- **持久化，而不是每次启动换新串**（3a 定，be 核过利弊）：凭据写进数据根 `secrets/` 下的文件，**只在文件缺失时生成**，存在就复用。
  - 为什么不每次启动换：每次部署都要重启 Gateway，客户端若只在启动时读一次凭据，换新串就会让所有在跑的 TUI、适配器在部署后全部失效。持久化后，重启不改串，老客户端继续有效。
  - 换串不白挡什么：Full Access 下文件本来就不是秘密（模型能读数据根），真正的防线是第 (1) 层端口拒绝；其它档下文件模型读不到，每次换并不多挡。所以持久化不降低安全，只去掉部署即失效的坑。
  - 对比另一条路（每次请求或遇到鉴权失败就重读文件再重试）：也能解决部署失效，但要给每个客户端加“401 后重读重试”的分支，复杂且多一次往返。持久化更简单，选它。
  - **轮换**：不做自动轮换。需要换时（例如怀疑泄露）由宿主显式删文件再重启，下次启动重新生成；这是运维动作，不进自动路径。
- **放哪**：数据根 `secrets/` 下一个文件，`0600`、父目录 `0700`，和 `admin-password.json` 同一套权限写法（`user_space/admin_password.py:172-175`）。选 `secrets/` 是因为 H3 已经把“数据根里 owner home 之外任何一层叫 `secrets` 的目录”整个当凭据目录：文件工具连读都拒（`path_access_policy.py` 的 `HOST_SECRET_DIR_NAME`），模型命令在隔离 owner 下也看不到数据根（H2 的 `private_read_roots`）。
  - 已知边界：Full Access（本机管理员、无 owner 墙）下模型命令能读数据根，凭据文件在这一档不是秘密；该档靠第 (1) 层端口拒绝兜底。文档和用例都写明，不夸大凭据在 Full Access 下的作用。
- G1 加固（g1h）：Gateway 只用 `home_paths.owner_home_dir` 经共享 `agent_home_root_for_owner` 推导数据根，并校验它与 `home_paths.root` 一致；插件沙箱沿同一 helper 得到相同数据根。非空 Agent 缺少或不符合同属性时报结构化 `unavailable:agent_contract`。
- 没有 Agent 时没有可信 home 根，G2a 记 `unavailable:LOCAL_CLIENT_CREDENTIAL_NO_DATA_ROOT`、照常启动和观察回环流量，但不从 Gateway 队列路径反推或创建凭据；标准 owner 布局里的凭据文件只落在数据根 `secrets/`，并与 H2 隐藏路径一致。
- 已知边界：文件队列（`submit_gateway_ask`）不改——能写队列目录就等于持有凭据，是同一个信任圈。
- 从已验证数据根到 `secrets/` 的目录链、锁文件和凭据文件均经 no-follow 原语；目录或叶子符号链接拒绝并返回 `LOCAL_CLIENT_CREDENTIAL_INVALID`，在任何凭据生成/目录 chmod 前拒绝，不触及链接目标。既有目录权限错误继续拒绝，不静默修复。
- **谁生成、谁读**：Gateway 宿主进程启动时确保文件存在（缺则生成）；本机客户端用一个稳定的宿主侧读取函数 `load_local_client_credential(data_root)` 读它（见 1.3）。不随停机删除（持久化）。
- **凭据等同宿主身份，按 admin-password 同级对待**（9b）：持有方可声明任意 `X-User-Id`/`X-Channel`，无头即管理员。所以：
  - 不进日志；不放进环境变量或命令行参数（环境会被模型命令和插件子进程继承，命令行参数 `ps` 就能看到）；不出现在 `/status`。
  - 用例要有一条：**模型命令的环境里没有这份凭据**。
- **进插件沙箱的 H2 隐藏路径**（9b，见第 4 节）：G1 把凭据文件路径加进插件进程沙箱的隐藏路径，任何档都登记（打开插件沙箱时生效），让打开沙箱的插件也读不到。

### 1.2 Gateway 怎么认

改 `auth/middleware.py`（唯一入口），分两步上线（见 1.4，强制那步由开关 `gateway_require_local_credential` 控制、见 1.5）：
- **可信** = 请求带的 `X-Gateway-Token` 等于本机客户端凭据，或等于已配置的 `gateway_auth_token`（暴露部署用，保留）。强制打开后，回环地址本身不再等于可信。
- **不带凭据的回环请求**：强制打开后降为匿名 USER，和现在对待“不可信远程来源”一样（`extract_identity` 已有这条分支，`:74`），不认身份头、绝不给管理员；强制打开前只计数、不拦（第一版）。
- **去掉“取不到对端地址就当可信”这一支**（9b）：`_peer_trusted` 现在 `peer_ip is None` 也返回可信。G2b 强制时一起去掉——生产 handler 都有 `client_address`，只有测试替身没有，留着等于一条按“来源未知”放行的旁路。
- **G2b 后旧客户端的错误码**（9b 建议）：要凭据的路由对降匿名/被拒的旧客户端返回结构化码 `LOCAL_CREDENTIAL_REQUIRED`，TUI 和适配器据此提示“请重启客户端”，不让人对着 403 或匿名行为摸不着头脑。
  - **已实现（g2bfix1，2026-10-04）**：响应体格式为 `{"error": "forbidden", "message": "...", "error_code": "LOCAL_CREDENTIAL_REQUIRED"}`，HTTP 状态码保持 403，`error`/`message` 两个既有字段原样保留，只在末尾追加 `error_code`。
  - 判定只在“强制档 + 回环来源 + 没有有效凭据”这一格成立：回环没带凭据、带了错的或过期的凭据都带这个码（处置同为重启本机客户端换新凭据，两者回的一样，不多出判别信号）；远程不可信来源、来源未知、开关关着（迁移档）都不带这个码。
  - 覆盖两类入口：① 挂 `require_trusted_source` 的端点（`/ask`、`/control`、`/client/notices`、插件面板与控制等）由 `AuthMiddleware.needs_local_credential` 判定后补码；② `/progress`、`/input-status`、`/result` 三个不挂该闸、先把身份降匿名再由端点自己判 403/404 的读端点，经共享 `_denial_body` 补码——否则客户端无法区分“没带凭据”与“这条记录真的不存在”。
  - ② 这一类里，端点自己判的每一处拒绝都走 `_denial_body`：`/progress` 的读权限拒绝，`/input-status` 的读权限拒绝，`/result` 的读权限拒绝、队列记录损坏、队列记录属于别人、归档终态属于别人（最后三处由 g2bfix1b 补齐）、**归档读不出（g2bfix1c 补齐；管理员那一侧仍是 500 + 诊断，不受影响）**（`/control-status` 的 403 不在此列——它前置已挂 `require_trusted_source`，没带凭据的请求到不了该分支）。
  - 判定只读结构化事实（开关档位、对端 IP、凭据比对结果），不解析路径、正文或 message。
- **公开只读端点保持公开**：`/status`、`/metrics` 维持无需凭据（它们本来就只读、无副作用，监控要用）。这是显式白名单，不是“回环豁免”。
- **插件令牌档**：`/plugin-host/query` 单列为“插件令牌”档，第一道关换成“`X-Plugin-Host-Token` 有效”，不看回环、不要客户端凭据（见 1.3、3.1 第 13 条）。
- **没有中间件时**（`auth_enabled=false`）现在默认管理员（`:129`）。保持：此时 `_guard_network_exposure` 已强制只能绑回环（`http_service.py:384`），是历史单机无鉴权档。当前唯一配置门只允许 scope=false 且无 IM 声明，真实 auth=true 漏 middleware 自动接线；其它组合拒绝启动。

### 1.3 本机客户端清单与取凭据的办法

- **统一入口**：G3 提供一个稳定的宿主侧读取函数 `load_local_client_credential(data_root)`（新 `gateway_parts/local_client_token.py`）。所有本机客户端、以及仓库外的本机工具都用它取凭据、放进请求头，和它们现在附加 `X-User-Id`/`X-Channel` 同一处。接口稳定，仓库外工具才能依赖。
- **仓库内在宿主侧跑的客户端**（直接读文件）：
  - TUI（`cli/chat_client_context.py`、`cli/chat_parts/*`）；
  - IM 适配器（`agent/adapter/manager.py`，它经回环调 Gateway，凭据和现在的身份头一起带）；
  - CLI 薄客户端（`cli/gateway_client.py` 等走 `submit_gateway_ask`/`/control` 的入口）。
  - 它们都在宿主进程里、不在模型沙箱里，读 `secrets/` 下的文件是普通宿主文件读。
- **仓库外的本机工具也是客户端**（3a 指出）：
  - 派活工具 `claude-tools/myagent-dispatch`（走 `submit_gateway_ask` 和 `/control`）；
  - 切换脚本 `switch_gateway.py`（用 `/status` 加信号）——注意 `/status` 在公开白名单里、不需要凭据，但它若还调别的特权入口就要带。
  - 这些工具调 `load_local_client_credential(data_root)` 取凭据，所以这个函数必须是稳定的公开宿主接口。
- **网页端（2026-10-18 已撤出）**：按用户要求删除独立前端和未接生产 Gateway 的只读仪表盘。现有宿主客户端凭据、owner 身份及 HTTP 控制面合同保持；后续前端接入结合用户已有方案另行设计，本期不新增网页端授权入口。
- **插件宿主 API 受影响，要单独处理**（9b 发现）：`/plugin-host/query` 现在第一道关就是 `require_trusted_source`（`plugin_host_api.py:145`），通过后才验自己的 per-activation 令牌 `X-Plugin-Host-Token`。插件进程拿得到这个令牌，但拿不到本机客户端凭据。G2b 一强制，`require_trusted_source` 要凭据，插件宿主 API 第一关就断；G2a 阶段这些请求也会被当成“不带凭据的回环”，计数永远归不了零。
  - 修法：`/plugin-host/query` 这一条路，把“持有效 `X-Plugin-Host-Token`”也当成满足可信来源——它是宿主按激活发的、模型读不到的强凭据，比通用客户端凭据更强。实现上让这条路的可信判定接受“客户端凭据 **或** 有效 host-API 令牌”二者之一（顺序上先认 host-API 令牌、它有效就放行这条路）。
  - G2a 的计数要相应排除：带有效 host-API 令牌的 `/plugin-host/query` 算“已凭据”，不计进 `uncredentialed_loopback_by_endpoint`。
  - 这块并进 G2（见 3 节表）；G2b 的用例要有一条“插件进程只带 host-API 令牌、不带客户端凭据，`/plugin-host/query` 仍通”。

### 1.4 分阶段上线（最重要）

生产现在开着十几个 TUI 会话和飞书适配器，跑的都是旧代码、不会带凭据。如果 G2（回环不再自带信任）和 G3 同一版上线，切换那一刻它们全部变成匿名、全都断。所以分两步：

- **第一版：只上 G1 + G3（不强制）**。
  - Gateway 生成并持有凭据；本机客户端开始附带凭据；但中间件**不强制**——不带凭据的回环请求仍按老规则（可信、无头即管理员）。
  - Gateway 在 `/status` 里加一个结构化计数 `uncredentialed_loopback_by_endpoint`：不带凭据的回环请求有多少。**计数键用路由模板**（`/result/*`、`/sessions/*/bind`），不用原始路径——否则请求编号会进公开的 `/status`、键也没有上界。schema：路由模板 → {计数, 最近一次时间}。只计数、不拦截。
  - **计数范围**：只计“要凭据”和“要管理员”两档；公开路由（`/status`、`/metrics`）不计；插件令牌路由（`/plugin-host/query`）带有效 host-API 令牌的不计（否则永远归不了零）。
  - 观察到计数归零、并确认在跑的旧客户端都重启过（都带上凭据了），再上第二版。
  - **上线前补充（flc，2026-10-03）**：`scripts/feishu_limit/` 四个脚本的 11 处 curl 已补本机客户端凭据（复用 `gateway_script_headers()`）；`scripts/` 下指向本机 Gateway 的调用有常驻守卫（`test_architecture_guardrails.py::test_scripts_gateway_http_calls_carry_credentials`）。
- **第二版：打开 G2 强制**。不带凭据的回环请求降匿名；同时去掉 `_peer_trusted` 的 `peer_ip is None` 旁路（见 1.2）。
- 第 (1) 层（G4、G5 端口拒绝）是纵深防护、和客户端凭据无关，可以独立先上，不受这个两步约束。

### 1.5 G2 强制迁移开关（历史，已按退场计划删除）

- **建议：做一个开关 `gateway_require_local_credential`，默认 `false`，第二版上线时由宿主显式置 `true`。**
  - 理由：G2 改变安全边界、且有“存量客户端全断”的惊险切换，AGENTS.md 规定这类要有开关；两步上线天然需要一个“现在开始强制”的结构化切点，开关就是它。
  - 不让它变成长期旁路：开关只是上线闸，不是“永久可关的宽松档”。第二版稳定、生产确认后，下一个版本把默认值改成 `true`，再往后把开关连同不带凭据的旧分支一起删（主链路优先、确定不用的旧兼容分支要删）。设计稿和配置注释都写明这个退场计划。
  - 开关要三处同步：`agent_config.yaml`（中文注释）、`AgentConfig` dataclass、`test_constants_catalog` 若涉及常量。
- **不建议**把它永久留成可开可关：那会变成“回环永远可信”的旁路，违背本设计目的。

## 2. 第 (1) 层：模型命令沙箱连不到 Gateway

### 2.1 macOS（已实测，规则用 `*:<port>`）

- 在模型命令的 Seatbelt 配置里加一条按端口的拒绝规则：`(deny network-outbound (remote tcp "*:<port>"))`。
- **为什么不是 `localhost:<port>`**（ae 实测、be 独立复核，证据 `seatbelt_mapped_v4_probe.py`/`seatbelt_mapped_v4_report.json`、be 的 `mapped_v4_verify.py`）：Gateway 只绑 IPv4 `127.0.0.1`。沙箱里用 IPv6 socket 连 `::ffff:127.0.0.1`（IPv4 映射地址）能绕过 `localhost:<port>` 和 `ip` 两种写法，而且 Gateway 看到的对端是 `127.0.0.1`——在 G2b 强制前就是本机管理员。改用 `*:<port>` 后，`127.0.0.1`、`::ffff:127.0.0.1`、`::ffff:7f00:1` 三种目标全被拒（be 复核：server 认出的对端始终是 `127.0.0.1`，`*:` 规则下全部 EPERM）。
- **代价**：`*:<port>` 也会拒掉外部主机的同号端口。Gateway 端口（8420 一类）影响很小，写进已知边界。
- **只对模型命令沙箱置位，不进共用的 `_network_rules`**（9b 发现）：插件进程沙箱复用同一个 `AttemptExecutionSandbox.build_argv` / `_network_rules`。若把端口拒绝直接加进 `_network_rules`，插件沙箱一打开，插件就连不到 `/plugin-host/query`。所以做成一个结构化 spec 字段（如 `deny_gateway_ports: tuple[int, ...]`），只在模型命令沙箱（`tooling/shell._sandbox_exec` 构造的那条）置位；插件沙箱不置位，它的网络由 M 线 B7 管（v8 声明 `network:false` 时连回环都断，带 host_api 的插件只能连 `/plugin-host/query`）。规则放在整份配置最后（Seatbelt 后写覆盖先写，`attempt/sandbox.py:484,514`）。
- 端口用**运行中 Gateway 实际绑定的端口**（`server_address`），不只是 `gateway_port` 配置——覆盖命令行改端口和测试随机端口。
- **G4 用例**：连 `127.0.0.1`、`::1`、`::ffff:127.0.0.1`、`::ffff:7f00:1`、`0.0.0.0`、本机局域网地址各一条；每个“本来能连上”的目标都要断言**服务端认出的对端地址**（只看客户端 errno 不够，要看 Gateway 认成了谁）；断网档行为不变；`full_access=True` 也加（见 2.3）。

### 2.2 Linux：Landlock（ae 在车道镜像实测可行）

- bwrap 现在对模型命令用 `--share-net`（和宿主共享网络命名空间，`tooling/sandbox.py`），回环直达；`--unshare-net` 会连外网一起断，不符合“只挡 Gateway、别的网络不变”。
- **用 Landlock 的 CONNECT_TCP 限制**（`LANDLOCK_ACCESS_NET_CONNECT_TCP`）。ae 车道实测：内核 6.12、ABI 6、Docker 默认 seccomp 下可用（`landlock_probe.py`、`landlock_bwrap_probe.py`）。
- **白名单语义**：Landlock 网络规则只能写“允许哪些端口”。一旦声明管 CONNECT_TCP，没列的端口全被拒。所以“只拒 Gateway 端口”= 给其余 65534 个端口各加一条允许规则（ae 实测 ctypes 加完 0.045 秒）。正因为它按端口、不看地址，IPv4 映射也挡得住；代价和 Seatbelt `*:<port>` 一样，外部同号端口也连不了。
- **挂法**：在 exec bwrap 之前用一个小启动器进程先上 Landlock（需要 `no_new_privs`）再 exec bwrap；限制会传进 bwrap 和其中所有子进程（ae 实测）。
  - **不要用 `subprocess` 的 `preexec_fn`**：Gateway 是多线程进程，Python 文档写明 `preexec_fn` 在多线程下可能死锁。
- **前提（就绪探针逐项探，各出结构化原因码）**：内核 ABI ≥ 4（6.7+）且 Landlock 在 LSM 列表里启用；bwrap 不是 setuid（setuid 的 bwrap 遇到 `no_new_privs` 拿不到特权、起不来）。
- **代价**：每条命令多一个启动器进程 + 约 0.05 秒加规则，合计 < 0.1 秒；G5 用例要量。
- 端口来源同 2.1：用实际绑定端口。

### 2.3 覆盖范围：第 (1) 层挡得住什么、挡不住什么

- **挡得住**：`run_command`、PTY 会话、后台命令都走 `tooling/shell._sandbox_exec`（生产所有 shell spawn 的唯一隔离门，Full Access 也走），端口拒绝 spec 字段在这条路上置位即可全覆盖（含 `full_access=True`——Full Access 下凭据文件模型读得到，这一档恰恰只剩第 (1) 层）。**不置位于插件沙箱**（见 2.1）。
- **挡不住、写进已知边界（见第 4 节）**：宿主侧 `web_fetch` 一类（在 Gateway 进程里发请求、不经沙箱，私网放行后能连回环）、沙箱外的本机转发器（SSH 隧道、socat、本地代理）、同机其它 Gateway 实例（端口规则只知道自己这个 Gateway）。前者建议单独拒 Gateway 端口（见第 4 节并入 G2 的那块）；后两类只能靠第 (2) 层，所以 G2b 不能拖。

### 2.4 “unavailable” 的两种情况（分开处理，各一条用例）

“内核不支持”和“这次施加失败”是两件事，不能一句“由第 (2) 层兜底”带过：

1. **环境没有这个能力**（ABI < 4、Landlock 没启用、bwrap 是 setuid）：命令**照常执行**；结构化事实 `gateway_isolation=unavailable` 加原因码，写进沙箱就绪/边界事实和 `/status`，启动时记一次日志。这个事实**要被机器读**：它为 unavailable 时，G2b 不能一直关着不上，M 线 `call_origin=host_command` 免收紧也要读它。用例：模拟 ABI < 4 → 命令照跑、事实是 unavailable。
2. **能力有、但这次施加失败**（ruleset / add_rule / restrict_self 报错）：这是故障，**fail-closed**，命令不执行，报 `SANDBOX_UNAVAILABLE` 一类的码，绝不在没限制的情况下照跑。用例：模拟 `restrict_self` 失败 → 命令被拒、没执行。

## 3. 实施拆分

| 块 | 内容 | 主要改动 | 用例 | 评审 |
| --- | --- | --- | --- | --- |
| G1 | **已实现（worker/sol1-g1-g2a；cbb80b4360c168e50473d9371a73b497b6bf3c9d + ds1g 返工 db1334395，待 9b 复核）**：缺则生成、secrets/私有持久保存、统一宿主读取；插件H2隐藏凭据文件与目录；**返工：凭据读不到（坏文件/权限/无数据根）降级不拦启动，/status 记 `local_credential` 状态码** | 新 `gateway_parts/local_client_token.py`、`http_service.py` 启动钩子与降级状态、`http_handlers.py` status 投影、`plugin_sandbox.py` | tmp_path缺文件/复用/权限/重启、读取失败原因码、env/log/status不泄露与H2声明、**坏文件/权限/无数据根照常启动且不覆盖**；真实平台隔离未验证，Full Access/关插件沙箱边界保留 | 另一my-agent会话初审、9b终审 |
| G3 | **已实现 + 返工完成（worker/sol1-g3-clients，g3f，待复审）**：仓库内 TUI/CLI、IM、插件普通与交互运输、开发 HTTP 脚本在原身份头附唯一凭据；仓库外工具留给 3a。**返工**：凭据读不到时按 `gateway_require_local_credential` 分流——开关关（默认，G2a）降级为不带凭据继续发送并只记一次原因码 warning，开关开（G2b）才在发请求前拒绝 | 新 `gateway_parts/client_credentials.py`、`cli/gateway_client_headers.py`；`cli/chat_client_context.py`、`agent/adapter/manager.py`、`cli/adapter.py`、`cli/chat_parts/*`、五类 HTTP 验收脚本、`settings/config.py` 与 `agent_config.yaml`（开关）；`cli/gateway_client.py` 是文件队列，不改 | 三类原因 × 开关关降级（不带头照发 + warning 只记一次）/ 开关开拒绝（零请求 + 原因码）× TUI/CLI/IM；保留成功附凭据、配置 token 优先唯一、direct 不变；变异与命令见 TESTS | 9b |
| G2a | **已实现（worker/sol1-g1-g2a；ff9d0db5d0b024489b5521b735e53e1619cbb116 + ds1g 返工 db1334395，待 9b 复核；不强制）**：本机/配置凭据沿原身份；无凭据回环照旧放行，`/status` 按实际路由模板观察；公开/插件令牌档均不计；**返工：空密钥不匹配空请求头（补用例）、凭据不可用时回环请求照常计数** | `auth/middleware.py`、新 `http_routes.py` 唯一分发表、`http_service.py`、`http_handlers.py`；插件令牌实现未改 | 随机端口真实分发26条路由；身份不变、两种凭据不计、模板有界与线程安全、公开/插件豁免、无鉴权不变；**空凭据/空头与凭据不可用场景**；原五变异 + 返工七项（含 9b 的 G1）全部抓到并原字节还原 | 另一my-agent会话初审、9b终审 |
| G2b | **已实现（g2b，worker/g2b-enforce，开关默认关，待 9b 终审）**：开关 `gateway_require_local_credential` 打开后，不带/错/空凭据回环降匿名（`peer_ip=None` 按不可信）；`/plugin-host/query` 接受有效 host-API 令牌当可信、不要求客户端凭据；凭据不可用（坏文件/权限/无数据根/不可生成）拒绝启动（fail-closed，`GatewayLocalCredentialRequired` 带 G1 原因码）；缺失仍「缺则生成」照常启动；TUI 启动预检同口径 | `auth/middleware.py`、`gateway_parts/http_service.py`、`cli/gateway_process.py`、`plugin_host_api.py`、`cli/chat_client_context.py`、`settings/config.py`（开关默认 false）、`agent_config.yaml` | 开关开：不带凭据回环=匿名 USER、不认身份头、非管理员；**插件进程只带 host-API 令牌、不带客户端凭据，`/plugin-host/query` 仍通**；开关关：行为同 G2a；无中间件档行为不变；五项变异（开关关也强制/空凭据当有效/插件令牌要凭据/None 当回环/按原始路径）全抓 | be、9b |
| G6 | 宿主侧抓取工具（`web_fetch`、`watch_stream`）对 Gateway 本机端口独立拒绝；私网授权不能绕过 | `contracts/gates/network_safety.py` 使用 G4 的 `gateway_bound_ports()` 并合并正数配置端口；每个命中端口的解析 IP 以无缓存 UDP bind 判本机 | 端口 0/缺失时不适用；端口非法或不可读时仅拒本机目标；bind 成功判本机、`EADDRNOTAVAIL` 判非本机、其它错误 fail-closed；每跳 DNS/重定向复查，私网授权仍可访问其它目标，授权在 registry clone 注入后生效 | luna1g6 已并入 step17i（ae 首审 2 条必须改已修，ds4 再审通过，3a 沙箱外复跑）；分支 `worker/luna1-g6-fetch-port`，WIP 提交 `d0f4f8b0e7a979a130fbd9247f9adeeb46e4ffb0` |
| G4 | macOS 端口拒绝（`*:<port>`，用实际绑定端口；`full_access` 也加） | `attempt/sandbox.py`（`_network_rules` 旁加 `*:<port>` 拒绝）、从 `server_address` 读端口 | 真沙箱：`127.0.0.1`/`::1`/`::ffff:127.0.0.1`/`::ffff:7f00:1`/`0.0.0.0`/局域网地址都被拒、断言服务端认出的对端；其它端口通、自测监听通；断网档不变；`full_access=True` 也拒 | be、ae |
| G5 | Linux 端口拒绝（Landlock CONNECT_TCP，启动器 exec 前上规则） | 新启动器 + `tooling/sandbox.py`、沙箱就绪探针（三前提逐项探） | Linux 车道：支持时被拒（含 IPv4 映射）、其它端口通、传进 bwrap 子进程；ABI<4/未启用/setuid → 命令照跑且事实 unavailable；restrict_self 失败 → fail-closed 不执行 | ae |

- 排序：G1 → G3 → G2a（第一版上线、观察计数归零）→ G2b（第二版强制）；G4、G5、G6 是纵深防护、与凭据无关，可独立先上（G4/G5 挡沙箱内命令，G6 挡宿主侧抓取工具）。
- 每块完成后跑相关测试 + guards9（照 3a 工作规则）。
- 新增错误码、配置项进常量目录与 `agent_config.yaml`（中文注释）+ `AgentConfig` dataclass，并跑 `test_constants_catalog.py`。预计新增：开关 `gateway_require_local_credential`（默认 false）；结构化事实键 `gateway_isolation`（`unavailable` 等，机器可读）；`/status` 字段 `uncredentialed_loopback_by_endpoint`（schema：路由模板 → {计数, 最近一次时间}）；错误码 `LOCAL_CREDENTIAL_REQUIRED`。

### 3.1 G2 的访问控制清单（9b 已产出，作 G2b 用例依据）

四档定义：
- **公开**：无需凭据、只读、无副作用。仅 `/status`、`/metrics`。
- **要凭据**：带本机客户端凭据或 `gateway_auth_token` 才按请求头身份（`X-User-Id`/`X-Channel`）处理，否则降匿名。
- **要管理员**：在“要凭据”之上，解析出的 owner 还必须是本机管理员。
- **插件令牌**（新增一档）：只认 per-activation 的 `X-Plugin-Host-Token`，不认也不要求客户端凭据。仅 `/plugin-host/query`。

9b 对着 514d2e934 的 `http_service.py` `do_GET`（8 条）/`do_POST`（18 条）逐条填了 26 条路由的档位，全文见 `~/.my-agent/decision-evidence/review-gateway-local-trust-514d2e934/ENDPOINT_TIERS.md`。要点：
- 公开 2 条（`/status`、`/metrics`）；插件令牌 1 条（`/plugin-host/query`）；要管理员 4 条（`/sessions/*/channels`、`/admin/summary`、`/stop`、`/sessions/*/bind`）；`/control` 里 `/restart`、`/settings`、`/recover` owner 级、`/endtask`、`/wakes`、`/permissions full-access`、`/plugins` 管理操作在各命令服务内按本机管理员判定；其余为要凭据。
- 最敏感的用户级写入是 `/client/agent-permission`（写审批决定、能放行等待中的工具调用），G2b 用例必须覆盖。
- 横向规则（G2b 用例）：要凭据/要管理员路由在不带凭据时一律降匿名、不认身份头、绝不给管理员；去掉 `peer_ip is None` 旁路；公开路由与插件令牌路由不进计数、不参与归零；无鉴权档（`auth_enabled=false`）只断言“不变”。
- 本稿和清单都不写利用步骤，只给档位与逐条对照结论。

## 4. 风险与边界

- **Full Access**：模型命令能读数据根，凭据文件在这一档不是秘密；该档下的防线是第 (1) 层端口拒绝。文档和用例都要写明，不夸大 G1 在 Full Access 下的作用。
- **无鉴权档**（`auth_enabled=false`）：仅限关闭 owner 隔离且无 IM 声明的回环单机，默认管理员且不提供多用户承诺；IM 共享 owner 已被配置门拒绝。
- **第 (2) 层真正能防谁**（9b 更正，不是“唯一防线”那么宽）：凭据文件是 0600，**同一系统用户下没进沙箱的进程都读得到它**，而且这类进程还能绕开 HTTP 直接写文件队列（`gateway_parts/request_client.submit_gateway_ask` 走的是文件队列，是 Gateway 的**第二个入口**，不经中间件）。所以第 (2) 层能防的是两类：**非 Full Access 档下的模型命令**（读不到数据根），和**其它系统用户**的本机进程（现在它们连回环就被当管理员，这是凭据要修的真缺口）。它**防不住**同一用户、没进沙箱的进程——这类靠的是操作系统的用户隔离，不是本设计。
  - 文件队列入口（第二入口）对模型命令由 H3 的 `workspace/runtime` 写保护挡住；同一用户的宿主进程能写它，属于上面“防不住”的范围，写进边界。
- **G2b 已落地后的口径（g2b，2026-10-03）**：端口上的凭据门只作用 HTTP——`submit_gateway_ask` 文件队列入口不走端口、管不到，它靠文件权限自己把关（本次不改它）；文案与逻辑都不写成「有凭据就全挡住」（0600 凭据多挡的是非 Full Access 模型命令与其它系统用户）。强制档的可信只由有效凭据决定：`peer_ip` 拿不到按不可信（去掉旧的「来源未知放行」旁路）；插件令牌路由（`/plugin-host/query`）不受本开关影响：先验 `X-Plugin-Host-Token`，有效即放行、不要求客户端凭据。
- **插件沙箱关着时插件与宿主同信任域**（9b）：插件进程沙箱默认关。关着时插件就是“同一用户、没进沙箱的进程”，读得到凭据。所以 G1 要把凭据路径加进插件沙箱的 H2 隐藏路径（任何档都生效，打开沙箱时才有意义），并在 `PLUGIN_EVENT_HOOKS.md` 8.1 节加一句引用，供 `call_origin=host_command` 定档用。
- **第 (1) 层挡不住、靠第 (2) 层的三类路径**（ae 实测/点明）：
  - **宿主侧抓取工具**（`web_fetch`、`watch_stream`）：在 Gateway 进程里发请求、不经沙箱，且永不带凭据。默认网络安全闸拒回环，但 `MY_AGENT_ALLOW_PRIVATE_URLS=1` 或 `allowed_private_hosts` 放开私网后，模型能让宿主自己去连 Gateway 端口，对端是回环、G2b 前即管理员。→ G6：安全闸对 Gateway 端口单独拒绝，不受私网放行影响；端口来源复用 G4 注册表。
  - **G4/G5 unavailable 的边界**（ae/3a）：操作系统沙箱不可用时，模型仍可能通过 `run_command` 连 Gateway；G6 只保护宿主侧 `web_fetch`、`watch_stream`，不替代 G4/G5。
  - **G6 不等于 isolation 状态**：G6 是工具内纯 Python 检查，无 OS sandbox `applied/unavailable` 状态，不与 `gateway_isolation` 或 `/status` 事实绑定；G4 注册表只作为实际 Gateway 端口来源。
  - **同机其它 Gateway 实例**：端口规则只知道“自己这个 Gateway”的端口；测试车道 Gateway 里的模型命令能连到生产 8420。可选做法：从结构化的本机 Gateway 实例登记表读出全部端口一起拒；不做就靠第 (2) 层——所以 G2b 不能拖。
- **IPv4 映射地址**：Seatbelt 规则必须用 `*:<port>`（不是 `localhost:<port>`），否则 `::ffff:127.0.0.1` 能绕过且服务端认成 `127.0.0.1`（2.1，ae 实测 + be 复核）。Landlock 按端口不看地址，天然覆盖。
- **`*:<port>` 的代价**：沙箱内也连不了外部主机的同号端口；Gateway 端口影响很小，接受。
- **未来传输**：若以后加 unix socket 传输，第 (1) 层要同步按 socket 路径拒绝（现在只有 TCP，`http_service.py`）。
- **监控**：`/status`、`/metrics` 保持公开是刻意的；若未来它们开始带敏感字段，要重新评估白名单。
- **逐接口核对**：哪些端点在新规则下各自落在“公开/要凭据/要管理员”，由评审人（9b）在实施阶段对着 `http_service.py` 的路由分发逐条核对（见 3.1），本稿不展开清单。
- **存量客户端切换**：分阶段上线（1.4）就是为这个——第二版强制前必须确认 `/status` 的不带凭据回环计数归零、旧客户端都重启过，否则切换会把在跑的会话全断。
- **部署即失效**：凭据持久化（1.1）后重启不换串，老客户端读一次即长期有效；不采用“每次启动换新串”。

## 5. 客户端怎么处理 401/403（g2bfix2，2026-10-04）

G2b 强制档打开后，**本机客户端没带凭据**会被 Gateway 拒绝。客户端要按"确定性拒绝"处理，不能当暂时性错误反复重试——否则用户要么永远看不到消息、要么永远等在"发送中"。

**服务端拒局长什么样**（g2bfix1 落地）：响应体带结构化 `error_code`：

- `LOCAL_CREDENTIAL_REQUIRED`：**强制档 + 回环 + 没带有效凭据**这一格专有。挂 `require_trusted_source` 的端点（`/ask`、`/control`、`/client/notices` 等）回 403；`/progress` 回 403；`/input-status`、`/result` 在没带凭据时回 **404**（记录不存在先于身份判定）。
- 远程不可信来源、来源未知的 403 **不带**这个码，按普通鉴权失败处理；回环带错或过期凭据与没带凭据一样**带**码（9b 终审口径，3a 挑入时更正）。
- 所以判断"是不是没带凭据"**必须看 `error_code` 字段，不能只看状态码**——尤其 `404` 有两种含义。

**客户端各入口**（本条只做客户端这一半；服务端是 g2bfix1）：

| 入口 | 处理 |
| --- | --- |
| 飞书轮询（`/progress`、`/input-status`、`/control-status`、`/result`） | 收到 401/403，或收到**带 `LOCAL_CREDENTIAL_REQUIRED` 的 404** → 收成隔离终态，并**给用户回一条可见的失败原因**（复用 G3 凭据拒绝那条路），提示重启客户端。其它类别的隔离照旧静默（只清"正在输入"占位、写终态）。 |
| 飞书 `/ask` 提交 | 收到 401/403 → 不再无上限退避重发，转成终态并按上一条回用户一句。5xx、429 等暂时性错误照旧退避重试。 |
| TUI 插话 | 收到 401/403，或带码的 404 → 按 `REJECTED` 处理并提示重启；持久 outbox 里的这类条目收成终态，**重启后不再重发**。不带码的 404 仍是"未知、继续对账"。 |

**用户看到的提示**：`LOCAL_CREDENTIAL_REQUIRED` → "Gateway 拒绝了这个请求：本机凭据无效或缺失。请重启客户端让它重新读取凭据。"；其它鉴权失败 → "Gateway 拒绝了这个请求（鉴权失败）。请重启客户端；若仍失败，检查本机凭据。"

**判断只看结构化事实**：状态码 + `error_code` 字段，不解析 `message` 文案。

**判据落在哪一层（g2bfix2b）**："这条隔离要不要给用户回一句"由**结构化类别字段**决定，不是拿原因字符串做正则匹配：

- `manager._gateway_poll_quarantine_category(status_code, denial_code)` 判定一次：401/403 → `auth`；带 `LOCAL_CREDENTIAL_REQUIRED` 的 404 → `auth`；其余（含不带码的 404、400 等）→ `config`。
- 该类别随 `GatewayReplyQuarantineError(reason, denial_code, category)` 一起传给 `delivery`，`_terminalize_quarantine` 只比较 `category == "auth"` 决定是否发可见回复。原因串（`gateway_<endpoint>_<category>_http_<code>`）与类别由同一函数生成，只用于诊断与展示，不再被当作判据。
- 这样 401/403 与 `/input-status`、`/result` 的**带码 404** 三种形态走同一条可见回复路径；不带码的 404 保持静默（它是"记录还没出现"，不是鉴权失败）。

## 6. c3 第一阶段 shell 提速（2026-10-23）

本次只合并一次命令准备中的宿主路径投影、POSIX 单 selector 管道读取/事件等待，以及安全全读之后的精确 raw 解析缓存。没有 C helper、ruleset FD 运输或新隔离 fallback。

- Gateway 端口仍取宿主实际绑定集合；Full Access 同样带原按目标端口的 CONNECT_TCP 拒绝。没有缩窄成只拒 IPv4 loopback，没有减少 Landlock 补集规则。
- 宿主保护 roots 不跨请求缓存；新 owner 或托管目录在下次准备重新发现。解析缓存不缓存权限、文件内容核验、操作提交或旧的成功读取。
- 前台仍经原出生身份和进程树清理后才 reap；EOF/采集停止/线程退出均不能替代进程树死亡证明。同步 attempt 的有界 wait 不挪进前台清理入口。
- 真实 Linux/bwrap 隔离及完整回归未验证，不能把本地 POSIX 管道用例或 mock syscall 用例当成目标平台的端口拒绝证据。实施文件、冷暖微测与复现命令见 [Linux shell 提速](LINUX_SHELL_LATENCY.md)。

## 7. 第 (3) 层：owner 出站策略（Layer 3，Option B，2026-11-27）

用户选定 Option B：`permissions.v1` 的 `network` 段是**全部工具与沙箱进程**的单一出站控制点。前两层只管“连不到 / 连上也没用”的 Gateway；这一层管“owner 能连到哪里”。

### 7.1 语义

| 配置 | 行为 |
|---|---|
| `network.enabled: false`（含 `OWNER_PERMISSIONS_INVALID`） | 宿主在 DNS 解析和发送前以 `NETWORK_DISABLED` 拒绝通知。命令和插件在操作系统断网边界内运行。工作流与资产验证使用原 owner 的有效授权；需要断网的脚本必须能证明本次启动已施加相应的操作系统边界，否则在执行前返回结构化 `not_started`。 |
| `enabled: true` + `egress.allow` 非空（缺省 `mode` 即 `allowlist`） | 只有白名单目标可达；条目支持 `host`、`*.suffix`、`IP`、`CIDR`、`IP:PORT`、`host:port`、`[IPv6]:port`。 |
| `enabled: true` + 无 allow / 无 mode（Option B 默认） | 非本机管理员（provider / local user / 群 owner）= `public_only`：公网可达，本机回环、RFC1918、ULA、链路本地、CGNAT 一律拒绝；内部服务须显式写进 `allow`（如 `"127.0.0.1:5432"`）。本机管理员 `local/main`（`owner_access.is_local_admin_owner`）= `open`，argv 与 Seatbelt profile 与旧版逐字节相同。 |
| 任意 owner 显式 `mode: "open"` 且无 deny | 旧行为。显式 `deny` / `denied_ports` 在任何 mode 下都生效。 |

永久拒绝、任何白名单都不能放行：云 metadata（`169.254.0.0/16`、`metadata.google.internal` 等）与 `gateway_bound_ports()`（登记表为空时 8420 仍受保护）。这是 Layer 3 判定（宿主工具与出站代理）的永久项；开放模式不施加 Layer 3（见 7.7），沙箱进程的 Gateway 端口隔离仍由第 (1)/(2) 层按进程内登记端口施加（Gateway 进程启动绑定端口即登记）。

- **默认只按结构化身份推导，不改种子**：`local_user_lifecycle.seed_policies` 把“已存在文件 ≠ 种子”判为 `STORE_UNAVAILABLE`，改种子会让既有用户重种失败；所以默认在解析时由 `is_local_admin_owner(home_paths)` 推导，策略文件保持原样。
- **严格校验、坏值关网**：`contracts/gates/network_safety.validate_network_egress` 由 `owner_policy` 与 `plugin_host/execution_policy` 两个读取端共用。任何非法字段或条目（未知 mode、URI、含糊数字、`/0`、metadata 进 allow、IPv6 带端口不加方括号、端口越界）都让整份 permissions 记为 `OWNER_PERMISSIONS_INVALID` → 网络关闭；`detail` 写明哪一项坏了。每个列表 512 条的上限只约束 owner 单份文档；宿主由合法文档封顶得到的有效快照（子代理快照、出站规划记录，`deny` 并集可超过 512）经 `NetworkEgressPolicy.from_record` 回读时逐条严格校验但不限条数，不会被误判为损坏而关网（H09）。
- **父子封顶**（子代理、`cap_network_egress`；Agent 创建期快照 ∩ 实时策略也用它）：更严模式胜出（`open` < `public_only` < `allowlist`），`deny` 与 `denied_ports` 取并集。`allow` 在 `allowlist` 下是可达集合、在 `public_only`/`open` 下是私网授权，两种含义都只取交集：只有一边是“`open` 且无条目”（不施加限制）时取另一边原样，双方条目相同时原样保留，其余逐对求精确交集（H08）——地址维：主机 ∩ 主机须相同，主机 ∩ `*.后缀` 保留属于该后缀的主机，后缀 ∩ 后缀保留更深的后缀，IP/CIDR 取被包含的那一段（同协议族）；端口维：一边不限端口取另一边端口，两边端口不同为空；主机名条目与 IP/CIDR 条目不同维，交集保守舍弃；被另一结果条目严格覆盖的结果去掉。例：`*.lab.example.com` ∩ `*.example.com:443` = `*.lab.example.com:443`（任一侧单独拒绝的目标仍拒绝）。任一边为空即为空；`public_only` × `allowlist` 混合时结果为 `allowlist` + 交集条目（保守，宁少放不多放）。子快照只在收窄时带 `network_egress`；坏记录直接关网。 索引按单次计算建立，主机后缀、地址段和端口分别求交集（C6），沿用既有顺序及快照格式。
- **生效时机**：收窄（含关网、删 allow 条目、改更严 mode）在下一次工具入口立即生效；放宽（新增 allow 条目、改宽 mode）以 Agent 创建期快照为上界，需重建 Agent / 新会话后生效（与 L1 `network.enabled` 相同）。路由按启动时策略快照裁决，已运行进程沿用启动时策略。插件同理：每次实际启动（首启与重连）现读 owner 网络段，收窄在下一次启动生效，放宽以插件客户端创建期记录为上界（H02）。

### 7.2 统一判定 `egress_decision`

宿主工具与出站代理共用 `contracts/gates/network_safety.egress_decision`，顺序固定：目标合法 → 永久 metadata 主机 → `denied_ports` → 主机名 deny → 解析（字面 IP 不查 DNS）→ 解析结果中的 metadata → Gateway 端口 → IP deny（含 IPv4 映射 IPv6 投影）→ 显式 allow → 主机名条目命中但解析到回环（防 DNS 重绑定，`EGRESS_HOSTNAME_LOOPBACK_BLOCKED`）→ `allowlist` 全拒 → `public_only` 私网拒绝（宿主 `allowed_private_hosts` 与基准测试段例外沿用）→ 放行。解析结果整组都要通过，放行时给出第一个地址作固定连接 IP。

原因码：`EGRESS_DESTINATION_INVALID`、`EGRESS_METADATA_BLOCKED`、`EGRESS_PORT_DENIED`、`EGRESS_DENYLISTED`、`EGRESS_DNS_FAILED`、`EGRESS_GATEWAY_PORT_BLOCKED`、`EGRESS_GATEWAY_LOCAL_ADDRESS_UNAVAILABLE`、`EGRESS_HOSTNAME_LOOPBACK_BLOCKED`、`EGRESS_NOT_ALLOWLISTED`、`EGRESS_PRIVATE_BLOCKED`（放行为 `EGRESS_ALLOWLISTED` / `EGRESS_ALLOWED`）。拒绝说明一律含原因码、目标 `host:port`、策略 mode 与下一步（可授权项给出 `network.egress.allow` 的准确条目写法；永久项明确说不能授权）。

宿主工具：`web_fetch`（逐跳）、`watch_stream`（逐跳，收割线程沿用启动时副本）、`notify`（配置、测试与投递都过同一判定，拒绝只公开 host:port、mode 与下一步，不含 URL 令牌；owner 关网时按 `NETWORK_DISABLED` 拒绝，不解析 DNS）、`web_search`（每个 provider 的固定端点先过判定，被拒记为该 provider 的失败；策略收窄时内置 provider 的真实请求改走与 `web_fetch` 相同的逐跳传输 `web_fetch_runtime.fetch_raw_response`：每跳含重定向都先过同一判定、只连判定给出的固定 IP、Host/SNI 保持原主机名，整次预算、取消与 2 MiB 上限不变；不声明受检传输 `checked_transport` 的自定义 provider 在收窄策略下失败关闭为 `EGRESS_TRANSPORT_UNCHECKED`，不调用其自带传输（H03）；未收窄时 `urlopen` 路径逐字节不变）。owner `allow` 中端口相符的条目并入原私网白名单，再叠加 owner 层；未收窄时原闸逐字节不变。带 owner 策略时 URL 端口非法或越界返回结构化拒绝 `NETWORK_PORT_INVALID`（不抛异常）。

### 7.3 宿主出站代理（`attempt/egress_broker.py`）

- 创建私有目录时把进程号和启动时刻记在目录内。只检查同一位置、同一系统用户的目录。新目录须核实持主已退出，旧目录须整棵目录一天没有变化。两者都要所有 socket 明确拒绝连接才回收，避免误删共享目录中其他容器的监听。链接和无法核实的目录保留。
- 只用标准库；运行模型命令的进程按需懒启动一个代理（`default_egress_broker`，`atexit` 关闭）。每个“owner × 策略 × 宿主私网授权”一条路由：macOS 为 `127.0.0.1` 临时端口 + 每路由随机令牌（`HTTP(S)_PROXY=http://egress:<令牌>@127.0.0.1:<端口>`）；Linux 为每路由独占 0700 子目录里的 Unix socket。
- **C2、C3**。`CONNECT` 将双向隧道绑定到已经裁决的地址，并保留半关闭。明文 HTTP 为每条请求重新授权，按 `Content-Length` 或分块编码及尾字段读取本条正文，拒绝歧义帧，删除逐跳头，从已裁决的目标重建 `Host`。前一条响应完成后才处理下一条请求。受限搜索与抓取逐跳使用同一固定地址连接器；`NO_PROXY` 判断使用原主机名，上游代理只收到连接到固定 IP 的请求，代理认证停留在该跳，目标主机名用于 HTTP Host 和 TLS SNI。
- 拒绝返回 `403 my-agent egress denied: <CODE> <host:port> mode=<mode>`、`X-My-Agent-Egress: <CODE>` 头与中文正文；令牌缺失或不符返回 407；畸形请求 400；并发满（全局 256、单路由 64，见常数目录）立即 503，不排队。这些短回复之后延迟关闭（先发 FIN，再在回复期限内读掉对端已发出的字节），否则回复后才到的请求字节会让内核回 RST、客户端读不到 403/503。
- 每条隧道一条结构化审计日志（logger `agent_py_agent.egress`，JSON：route、owner_id、mode、method、code、destination、resolved_ips、pinned_ip、decision、字节数、耗时；不含令牌）。
- **C8**。可恢复的 `accept` 错误留在原监听端点，描述符耗尽时按已有监听周期等待。单连接设置或工作线程启动失败时只归还该连接的资源。监听器确定失效后由既有取路由入口重建；`close()` 负责收尾端点与在途隧道。
- **路由租约与退役**（H05）：`plan_sandbox_egress` 返回的规划携带 `RouteLease`；持有规划（或其租约）即保活，`release()`、规划被回收（`weakref.finalize`）或 `bind_process(句柄)` 绑定的进程 `returncode` 非空都视为释放。释放只往无锁队列追加（不取代理锁），由取路由、快照、`reap_idle_routes()` 与监听线程空闲周期（约 0.5 s）在锁内排空。未钉住、无存活租约、无在途隧道的路由由自己的监听线程在下一个空闲周期退役（关闭监听、删除私有目录），在途隧道结束后才退役；路由数上限只计存活路由（达到上限前先回收）。兼容入口 `route_for` 仍钉住路由（旧语义）。消费方：前台命令由执行帧持有；后台命令在启动成功后绑定到宿主进程句柄；PTY 绑定到原始 Popen（路由随会话退役释放）；工作流脚本在 `_prepare` 退出时（进程组已回收）显式释放；插件的实际 transport 代次持有本代规划。进程结束被确认后归还本代租约，清理结果未知时保留。`/status.egress.broker` 增加 `route_leases` 与 `routes_retired_total`。
- **事务化发布**（H06）：新路由只有在监听线程成功启动后才进入路由表；线程启动失败关闭 socket、删除目录并返回 `unavailable:EGRESS_BROKER_THREAD_UNAVAILABLE`，下一次取路由可正常重建。`close()` 之后才到达的连接或上游 socket 不登记、不计为放行（审计 `code=EGRESS_BROKER_CLOSED`）；监听 bind/listen 失败关闭 socket 并删除本次建的目录。
- **请求成帧**（H04 / Neon P1-2）：请求行不得含控制字符；头名必须是 RFC 9110 token；头值除 HTAB 外不得含控制字符（裸 CR/LF 一律 400 `EGRESS_REQUEST_INVALID`）；`CONNECT` 目标含 `?` 或 `#` 拒绝；绝对形式请求丢弃客户端全部 `Host` 头，按目标 authority 只发一个 `Host`（紧跟请求行）。可达性仍只由判定给出的固定 IP:端口决定。

### 7.4 强制路由

- **macOS**（`attempt/sandbox._macos_egress_rules`）：在全部规则最后依次追加 `(deny network-outbound (remote ip "*:*"))`、`(deny network-outbound (remote unix-socket))` 与只放行本次写根内 socket 的规则（宿主数据库 / 守护进程 socket 与本机 DNS 都不可达），最后一条网络规则是 `(allow network-outbound (remote tcp "localhost:<代理端口>"))`（`localhost` 只匹配 `127.0.0.1`/`::1`，实测 `::ffff:127.0.0.1` 被拒）。代理端口放行必须排在最后：实测 unix-socket 拒绝规则对约 1/6 的端口值也命中 TCP connect（按端口值确定、可复现），排在其后会把代理端口盖成 EPERM（回归用例 `test_live_seatbelt_route_port_reachable_for_unix_socket_quirk_ports`）。命令经 `/usr/bin/env -u ALL_PROXY -u all_proxy HTTP_PROXY=… HTTPS_PROXY=… http_proxy=… https_proxy=… NODE_USE_ENV_PROXY=1 NO_PROXY= no_proxy=` 启动，覆盖所有启动路径。`NO_PROXY` 为空：macOS 没有网络命名空间，回环目标也必须经代理得到明确 403——**命令自己起的本机服务同样需要显式 `allow` 条目**（这是没有命名空间的平台事实）。端口隔离由 Seatbelt 按端口放行保证，令牌是纵深防护（同 uid 进程理论上可观察令牌，但 Seatbelt 只放行本路由端口）。
- **Linux**（`attempt/sandbox._linux_egress_spec` + `tooling/sandbox.build_bwrap_argv`）：改 `--unshare-net`（复用 L1 已验证的命名空间），按原路径 `--ro-bind` 本路由 socket 子目录（connect 不受只读挂载影响；allowlist 读挂载形态在 `--remount-ro /` 之前为该目录及其父目录预建挂载点，Neon P0-3），只读挂入解释器基础前缀与转发器脚本；命令前加 `python -I -S -B egress_forwarder.py --uds <socket> --max-tunnels <本路由额度> -- <命令>`。转发器（`attempt/egress_forwarder.py`，自包含、只用标准库）在命名空间回环上起代理端口，注入 `HTTP(S)_PROXY`/`http(s)_proxy`、`NODE_USE_ENV_PROXY=1`、`NO_PROXY=localhost,127.0.0.1,::1`（命名空间回环是自己的，宿主回环整体不可达）并清 `ALL_PROXY`，然后 fork：子进程脱离会话、`PR_SET_PDEATHSIG` + 轮询父进程，随命令退出；父进程 `exec` 原命令，PID、退出码、PTY 与信号语义不变。不支持代理的程序在命名空间里连不上任何地址（fail-closed）。转发器的单连接失败（线程启动失败、设置超时失败）只关闭该连接；accept 瞬时错误（EMFILE/ENFILE/ECONNABORTED 等）按父进程轮询间隔退避后继续，只有监听真正关闭或父进程变化才退出（H07）。 **C5**。启动参数携带本路由的并发额度。命名空间代理先准入，再建工作线程或打开上游描述符；超额仅关闭本次连接，成功、拒绝和故障均按实际所有权回收描述符与名额。 启动器遇到未指定额度的旧路由时读取现有 broker 默认值。独立运行旧格式的转发命令时，以单槽保留有界转发。
- **C helper**：`scripts/sandbox_helper/sandbox_helper.c` 尚未内置转发器（本机 macOS 无法编译验证），Linux 一律走上面的标准库 Python 转发器；把转发循环移进 helper 是后续项。

### 7.5 失败关闭与事实

- 统一入口 `egress_broker.plan_sandbox_egress`：无记录或策略不收窄 → 原样（`route=None`，argv 逐字节不变）；记录损坏、平台不支持、转发器缺失、代理关闭或监听失败 → `network_access=False` 断网运行，事实 `egress=unavailable:<原因码>`；只有拿到路由才经代理开网。
- 命令结果的 `sandbox.egress`、工具尾部摘要、`network_self_context.egress` 和 `/status.egress` 提供同一裁决的可读投影。工作流脚本在执行前检查操作系统网络边界（R2-08）。需要受限或断网且无法施加本层边界时，只有能够证明同一 owner 和所需策略的宿主继承事实可作为依据；其余情况在进入用户代码前返回已有原因、`not_started` 和下一步。 关网的普通脚本在实际的 Linux 网络命名空间或 macOS Seatbelt 断网档内可运行离线计算。
- 接线：`agent_core/tool_runtime_ledger._attach_owner_network_scope`（宿主下发 `boundary.network_egress`，含 owner_id 与宿主 `allowed_private_hosts`）→ `tooling/registry_invoke`（命令工具 `_sandbox_network_egress`、宿主工具 `network_egress_policy` 请求副本）→ `tooling/shell`（前台 / 后台 / 携卡）、`tooling/pty_sessions`、`workflows/script_runner`（经 `self_map_bootstrap._script_runtime_options`）、`business_spaces/v13_w7_scripts`、`plugin_sandbox` / `plugin_runtime`。

### 7.6 插件（Phase A1）

- Linux `network:true` 插件不再无条件拒绝：`plugin_sandbox_problem` 与命令沙箱、`/status` 用同一个 `landlock_net_readiness(spec.bwrap_path)`；就绪才放行，否则仍是 `gateway_port_isolation_unavailable`。启动时 `sandboxed_plugin_argv` 再按 `gateway_isolation_fact()` 复核，有登记端口而事实不是 `applied` 即 `SANDBOX_UNAVAILABLE: PLUGIN_GATEWAY_PORT_ISOLATION_UNAVAILABLE` 失败关闭。
- 联网插件按其 owner 的出站策略走同一代理（`plugin_owner_egress_record`）；插件运行上下文没有宿主全局 `allowed_private_hosts`，只认 owner 自己的 `allow`（更严）。owner 关网时记录为 `{"mode": "disabled"}`，插件按 L1 断网启动（不经代理、不记代理失败）；读不到策略为 `{"mode": "invalid"}`，按 `EGRESS_POLICY_INVALID` 断网启动。
- **C4**。客户端构造和预检计算规格。每个实际开始的运输代次重新读取 owner 权限并受创建期上界约束，独占本代路由租约。启动失败、确认退出或永久关闭时归还一次。清理未确认时保留本代租约；旧代回执按本代身份结算。

### 7.7 已知边界与后续

- **开放模式按契约不加 Layer 3**（H10 复审结论）：本机管理员 `local/main` 的默认 `open` 与任何 owner 显式 `mode: "open"` 且无 deny，命令沙箱 argv 与 Seatbelt profile 与旧版逐字节相同，沙箱内进程不经出站代理（L1 断网开关、L2 Gateway 端口隔离照旧；宿主工具仍走原网络闸）。需要限制的 owner 显式写 `public_only` 或 `allowlist`。macOS Seatbelt 无 CIDR 级网络过滤、Landlock 只按端口过滤，开放模式下不存在不改变 argv 的私网拦截手段，这是用户选定 Option B 的已知代价，不是缺陷。
- 明文代理支持的 HTTP 消息边界见 §7.3 C3。收到歧义长度或不支持的帧时，当前连接给出既有的结构化拒绝。
- 只覆盖 HTTP(S) 代理感知的客户端；`git` 走 https 可用，`ssh://` / SOCKS5 / `GIT_SSH_COMMAND` 辅助未实现（非代理协议在收窄策略下连不上，属 fail-closed）。
- **C1**。脚本晋升、工作流晋升和演进回放均从原 owner 解析有效网络权限，再与继承上界取交集。staging 只决定验证文件位置。权限无效、关网与不可执行的边界按实际启动合同返回带副作用状态的既有回执；普通 owner 与本机管理员分别沿其授权办理。 新草案的等价校验复用同一原 owner 的暂存绑定。后台学习把原任务宿主绑定传入资产演进服务。只把有结构化 `not_started` 证明的拒绝结算为跳过或保留草案，记录拒绝原因并推进学习队列；启动后结果未知的异常继续传播，保留原请求。
- Web 终端（`business_spaces/gap158_w9_web_terminal`）的 PTY 不接出站规划，只在宿主 `ShellTool._sandbox_network_access` 为假时断网（既有边界，后续项）。
- Linux full_access（本机管理员显式收窄时）能看到宿主 `/dev/shm` 下其它路由目录；非 full_access 形态的 `/dev` 是新 tmpfs，只挂本路由目录。
- Linux 的外网、Landlock ABI 和完整进程树场景仍以以下原生验收为准。W02 离线边界、W05 命名空间准入/额度归还和 W00 原监听恢复由 P-7 分项核验。
  1. `public_only` owner：`run_command curl -sS https://example.com` 成功；`curl -sS http://127.0.0.1:<本机服务端口>` 得到 403 `EGRESS_PRIVATE_BLOCKED`；`curl --noproxy '*' https://example.com` 失败（命名空间无出口）。
  2. `allowlist` + `"127.0.0.1:<端口>"`：经代理可达；其它端口 403 `EGRESS_NOT_ALLOWLISTED`；`gateway_isolation=applied` 即使 Landlock 不就绪。
  3. 后台命令与 PTY：同上，命令结束后转发子进程退出（`ps --ppid` 无残留）。
  4. 停掉代理（关闭进程级 broker）后新命令断网，结果信封 `sandbox.egress=unavailable:EGRESS_BROKER_CLOSED`，`/status.egress.last_unavailable` 一致。
  5. Landlock ABI ≥ 4 的主机：`network:true` 插件可启用，连 Gateway 端口被拒、其它端口可达；ABI < 4：启用阶段 `gateway_port_isolation_unavailable`。

具名管理员网络策略接口、受管普通用户的工作区会话及其只读委托规范见 [受信任门户接口](GATEWAY_PORTAL_CONTRACTS.md)。

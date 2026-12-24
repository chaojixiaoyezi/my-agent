## R9 Batch 3 收口的请求回执与恢复

- `requests/terminal` 保留原回执。客户端按冻结的前台与操作证据投影 `work_pending` 或核验失败。`work_pending` 的文件投影归入 `done`，待续后台仍由原运行账本负责。
- `processing_recovery_pending` 表示启动扫描仍有续片。后续片沿同一启动代次继续，等候忙锁时也保留原计划重启的语义。
- Gateway 的请求正文索引与规范事件、审计回执继续走原入口。额外的 LocalStore Gateway 事件镜像已退役，历史镜像仍由既有留存策略管理。

## S2-W6 的 Gateway 运行入口（2026-11-28）

`cli/gateway_process.py` 在生命周期文件锁内核验已有来源，再建立本进程的 HTTP、派发与后台维护线程。`cli/gateway_loops.py` 用同一请求租约执行停泊和续作。恢复积压请求、单 owner 的公平派发和受管 owner 的代次核验继续沿原入口工作。工具子进程、服务监护者及外部 CLI 共享的文件锁仍按操作系统进程身份工作。下文带日期的协调器与工作进程实现为当时的实验记录。当前配置和旧目录拒绝条件见[公开启动与生命周期](../../design/GATEWAY_PUBLIC_TOPOLOGY_AND_STANDALONE.md)。

## Gateway 工作线程寿命配置

`gateway_worker_idle_retire_seconds` 由启动时的宿主配置读取，默认 1 秒，可配置为 0 至 86400 的有限数值。正数用于空闲线程自然退出，0 保留空闲线程。已有任务结束后才开始计空闲时间；停机继续沿现有排空和回收流程。安装包示例、范围和只读展示共用原参数中心。写入由宿主配置负责，重启 Gateway 分别初始化 HTTP、模型、工具和请求执行池。当前进程的运行值可用 `/settings show gateway_worker_idle_retire_seconds` 核对。

## 2026-10-29 存储治理 R2：原权威、封存读口与维护责任

当前为未生产部署的 R2 修复源码候选。本节区分已实现的配额恢复/维护栅栏与未完成的 writer/reader 切换，不将文档或注释审计视作运行验收。

### 终态副本：原请求锁核验，段与索引负责定位

1. `GatewayPaths.terminal` 从原 Gateway 根派生 `requests/terminal`；`done`/`failed` 仍是结果投影。`seal_gateway_receipts_slice` 仅扫描该根终态目录，候选读取在 `processing_metadata_scope` 的原请求转换边界内执行。`_receipt_bundle` 核规范 schema、准确请求号、指纹、关闭 phase、可信完成时间、投影标记及未结保护字段；活跃、未知、年轻或无法核实的对象不封存。
2. 归档组包含存在的 canonical、done/failed、response、投影完成标记及对应 chunk 原始字节。单文件上限 1 MiB；切片按目录项/单调时间/原文字节预算推进，编码后段另受 8 MiB 上限约束。这些是当前实现的读取与准入边界，不把“扫描结束”解释成所有终态均可安全删除。
3. `_publish_receipt_segment` 将多请求合成 `archive/receipts-seg-<序号>.jsonl`。每条记录保存相对路径、请求号、原文字节的 base64 与 SHA256；段发布后更新 `receipts-manifest.json`，最后在一次 SQLite 事务中发布 `receipts-index.sqlite3` 的偏移/长度/摘要。多文件发表不等于跨文件原子事务；失败须保留原件和错误，不能称整组已完成删除。
4. `lookup_sealed_receipt` 先验证相对路径和有界索引字段，再沿同根目录 FD no-follow 读取准确片段，核记录路径及正文 hash。manifest 已存在但索引缺失/损坏不能降级成“没有历史”。`read_json_file_report` 在热文件缺失时借 `lookup_gateway_receipt_bytes` 识别原规范布局回读，不重新制造热文件；并非所有直接文件读者或目录枚举者都已迁移。
5. 普通 owner 维护固定 `remove_loose=False`，以副本方式归档，发布 `deletion_enabled=False` 和读口切换欠账。只有显式删除路径才会在重新进入原请求锁、重核保护事实、全部原文及索引读回一致后尝试移除；此分支存在不表示默认维护可删除，默认保留原件的边界保持。

### 写前 header：有界读取不等于任意 JSON 入口安全

`write_json_file_atomic` 与 `update_json_file_atomic` 在原 per-path 事务中调用 `_read_json_dict_unlocked_report`，用 `O_NOFOLLOW`/`O_NONBLOCK` 打开目标，`fstat` 确认普通文件后最多读 1 MiB，再比对读前/后及当前路径的版本。这样 FIFO 等特殊文件不能因读 header 卡住写者，变化或超限不能降级覆盖未知 header。`require_schema_generation` 在业务 updater 前检查旧值，并检查新值后才提交；更高代际沿 `STORE_SCHEMA_NEWER` 拒写。

`blocking=False` 只选择原非阻塞锁入口，`deadline` 只约束 IO 步骤，不授予执行身份或跳过 CAS。报告型读口继续保留 `lock_busy` 与 `load_error` 区分。普通展示读口、日志尾读以及其它模块的 JSON reader 各有原合同，不因这里改进就宣称全仓 no-follow/nonblocking 已覆盖。

### 多 owner：分页发现与每 owner 原状态分工

- `_GatewayOwnerMaintenanceController.tick` 先处理已加载实例的安全恢复，非紧急维护保留单调启动保护；其后维护基础 owner，再沿 `discover_owner_home_page` 的 `OwnerWakeCursor` 处理一页 scoped owner。只解析规范 home，不为冷 owner 构造 Agent；原 stop_event、退避与隔离错误保持。
- `run_storage_maintenance_slice` 只编排 `storage_kind_registry` 中真实领域 adapter；`cursors` 与 `next_kind` 由已返回的结构化回执推进。items、bytes、deadline、主动让位都能导致 partial；未接线类别列入 `unbound_kinds`，错误可能已产生副作用时停止重分配本拍预算。每 owner 预算与发现页上限共同限制工作量，不是全体 owner 或单次整拍的完成证明。
- `run_owner_storage_maintenance_slice` 普通分支绑定全登记类别：配额对账与终态副本两个实际推进入口，其余专门模块类别为显式 `preserve_only` 锚点元数据核验；host `global_indexes` 为 `coordinator_deferred`。锚点父目录绑定 no-follow FD，叶 stat 不跟链接；`complete` 不代表正文核验或清理许可。原 `maintenance.json.storage_maintenance` 保存 `cursors/next_kind/pending_kinds`，区分前周期完成与本周期未执行，避免旧 complete 吞掉真实待续。动作前、游标发表前及最终状态落盘复核 `schema_generation/maintenance_epoch`，坏维护头在任何领域动作前拒绝。默认配额预算 256 项/10 ms，可显式覆盖；法律保留及坏策略原边界不变。
- C/W `run_with_transition` 先固定原状态完整字节及策略指纹，每写沿原 transition→state 锁→领域步骤，最终同一文件 CAS。存储 adapter 尚缺对应逐写协议时，`coordinator=True` 明确返回 `coordinator_adapter_protocol_required`；这不阻断原已接入的 runtime 安全清理，也不新增绕过原 claim 的后台 writer。

### 配额：策略权威、观察账本与写域闭合分开

`owner_quota.py` 保留唯一 quota 策略与 owner quota→领域/JSON 锁序；`.owner-quota-ledger.json` 是用量、预留与对账观察账，不是第二份策略。`reconcile_owner_quota_slice` 在原锁内按目录项/时间预算扫描元数据，记录 `reconcile_cursor` 及 revision/dirty；不稳定目录 offset 不是重启后的权威位置，展示 TTL 缓存也不参与写入准入。

R2 使用最多 16 个 owner 扫描的 LRU，未完成游标持久保存 `last_relpath/scanned/partial_used_bytes/partial_inode_count/epoch`、起始时间、根身份及 revision；缓存丢失后恢复有效续点，过期/修订变化重扫，完成才发布合计并处理遗留预留。每层排序保留最多 128 个候选，准备阶段逐项让回时间及 `max(1024,4*max_entries)` 枚举预算；挂起只保留当前目录流，淘汰关闭，单个系统调用仍不可抢占。其准确验证状态以组合源码和根记录为准。所有跨域 writer 尚未统一接入，后台扫描完成/账本 clean 仅是观察事实，不能代替封闭写域证明或为未登记写入放行。不得据此在生产删除事实源、重置未知预留或扩张 owner 范围。

本轮未生产部署；生产多 owner 长期推进、正 C/W 存储维护、全部 reader 切换、全部跨域 writer 及跨平台行为未在本节验收。测试结果只引用根目录 [TESTS](../../../TESTS.md)，不从实现存在推导通过。
## 2026-10-29 e905-sol-13 R2：冷检查点根与消息冷转接线

- `SimpleAgent.__init__`→`ConversationStore`→`ConversationStorage`保存唯一owner compact根；`_commit_compact_candidate`→`ThreadStore.update_compact_state`→`rotate_committed_transcript`显式传同一个`_compact_root`。只读打开不为该根创建目录，默认嵌套布局可由存储解析，旧同级夹具保持兼容。
- `rotate_committed_transcript`在原消息锁与获胜CAS后先恢复布局、核虚拟边界与阈值；需冷转时才核已提交冷副本的schema/scope/source_kind/generation/消息边界/摘要封印和carried metadata。缺失或无效统一为`DataCorruptionError`，由原线程层只给同head记pending维护事实，不新增CAS提交权威或撤销已发布摘要。
- `request_context._load_gateway_compact_context`的注释明确force=False排除当前请求中段，force=True保留同请求已完成检查点并剥离未提交尾部，过滤器实现不变。相关测试与未验证边界见[TESTS](../../../TESTS.md)R2小节。

## 2026-10-29 e905-sol-13：Gateway 压缩历史选择器与主种子同源结构

- `gateway_parts/request_context.py::_load_gateway_compact_context` 通过 `partial(history_projection.history_row_selected, current_request_id="" if force else inputs.request_id, work_scope=work_scope)` 构造 `selector_factory`，与 `_gateway_history_source` 共用唯一单行过滤规则，保证 `capture_transcript_prefix` 校验时主种子与 `compact_source.messages` 前缀严格一致。
## 2026-10-29 e905 sol-14 Round 1：只读观察与范围围栏

- `background_process_owner.canonical_observation_owner_id` 从完整 local/provider home 后缀推导候选根，经原 resolver 回验；不使用最近同名祖先，不扫描、不物化目录。
- `background_process_view` 的 list/inspect 可选 `expected_owner_id` 每次在缓存前核对当前上下文；旧 v1 兼容仅改观察归属，不改原生执行 reader，也不授予控制权。
- `http_handlers` 通知响应携带独立机器状态；`tui_threading._BackgroundPollReport` 固定本次 context，刷新在原锁内校验及初始化范围，IO 保持锁外，发表与成功/异常清理出口再核对完整 scope；已有 scope 只校验、不重认领。`chat_client_context` 不将结构化快照失败误升级为权限失信。
- `background_process_launch.validate_launch_owner_scopes` 在启动两入口的副作用前核对两份 scope；终态 TTL 仍只由 `ProcessSessionStore` 原维护负责，观察没有隐式删除。
- `recovery` 正 MP 运输来源仍是未完成项，不把本次观察修复当作恢复协议已补齐。见 [进度](02-progress.md) 与 [TESTS](../../../TESTS.md)。

## 2026-10-29 e905 sol-14：展示缓存与原队列恢复结构

- `tui_view`：每块摘要缓存、稳定元组索引和副作用后 UIContent 单槽缓存；完整来源行计算不改。
- `tui_threading` / `gateway_client`：可唤醒静默退避、原通知游标/reset 校验、可见 chunk 与续租分离；插话保留条件绑定同一前台 durable 请求。
- `multiprocess_native_executor_client` / `mcp_transport`：初次 poll、EOF 和取消分类不变，仅限制后续等待到剩余预算。
- `recovery._finish_interrupted_queue_move`：在原 `recover_stale_processing` 与 `processing_metadata_scope` 中完成半途运输；终态先走原补投影，冲突保留文件并报告，不授予新执行权限。
- `gateway_process`：子进程复制环境加 PYTHONSAFEPATH，cwd 固定原状态根；入口只清外来同名包搜索路径，不能纠正上层已经导入的错误包。

## 2026-10-28 Wave 9 A1 Round 2：单向推送接线与隔离

- `http_routes.py` / `http_service.py` 将 `POST /remote-agent/push` 分派给 `remote_push_service.handle_remote_push`，其余路由携带push Token立即拒绝。`authenticate_push` 核独立Token的SHA256验证器、目标owner/action/IP、准确原文HMAC和时间窗；`consume_push_nonce` 在独立锁下耐久防重放。`accept_remote_push` 先保存prepared短回执，再经 `enqueue_remote_push`、`write_gateway_request_once`、`prepare_coordinator_input` 沿原T→C末门一次提交，不新增执行队列。
- 业务键仍是 `(token_id, target_owner, idempotency_key)`；线程派生另将模式前缀与对应标签一起hash。已存在的prepared/accepted回执沿用其原线程ID，不改旧会话或旧幂等事实；升级后首次接受的 `reuse_key` 使用新命名空间，不自动续接旧版复用线程。原账本容量与超限拒绝不变。
- 出站 `tooling/remote_agent_push_tool.py` 从owner/显式host节点库解密固定端点的Token；`execute_scoped` 消费原Registry的 `ToolInvocationContext.execution_permission_context`，与当前owner持久权限及冻结上界求交，不修改共享handler。`remote_push_pin` 对所有DNS回答的原生地址和嵌入IPv4分别检查，永久拒绝任何一侧的link-local/元数据；别名白名单只豁免准确非全局目标，显式URL不继承。一次调用只提供一次固定连接pin，同址307也不能重发POST。
- 所有 `ToolHandlerOutcome` 文本字段及嵌套键值在离开推送工具、进入操作账之前移除本次Token（含HTTP编码规范化的大小写变体）；替换后重检，若标记与相邻文本重新拼出Token则清空整字段。远端错误正文不返回。`conversation/remote_push_context.py` 与 `thread_fork_service.fork_untrusted_context` 只复制有界、脱敏的普通历史，导入 `input_origin=remote_push` / 不可学习来源，不能取得USER/SOUL/AGENTS写授权。

准确验证和未验证边界见 [TESTS](../../../TESTS.md) 本轮小节。此接线不增加网络权限、真人确认或查询远端报告的能力，未部署。

## 2026-10-28 Wave 8 T2 W2 Round 3：原子租约与预检后容量回队

- `OwnerScopedAgentPool.acquire_pinned` 在同一次池锁临界区内完成实例命中/软升级/构建发布与 `_pins` 登记；`request_worker._requeue_owner_capacity` 在业务执行前捕获瞬时 `PoolCapacityExceededError` 并原子回队 `inbox`（`status="pending", admission_wait_reason="owner_capacity"`）。

## 2026-10-28 Wave 9 A2 Round 3 v2：同源DTO与调试模式结构

`models.StepDebugResult.to_dict()` 从已脱敏旧字段生成output/error/suppressed及固定persisted=False，engine提供原mode作step_type，Host原样透传。`assets/workflow_store.WORKFLOW_STEP_MODES` 是唯一模式目录；condition_branch共用有界AST、script沿原runner，approval_wait仅构造待审批值，notification显式通过门后复用原Owner通知出口。SHA两字段在闭合schema只核字符串，在substrate领域同时校验并统一400。测试观察真实stderr/入口计数及输出，不改内外沙箱判定。正式运行与原授权结构不变，详见[通用Host底座](../../design/GENERIC_HOST_SUBSTRATE.md)。

## 2026-10-28 Wave 9 A2 Round 2：Host底座安全结构

`plugin_host/action_specs_substrate.py` 闭合声明allow_side_effects，`substrate.py` 缺省False透传；`workflows/engine.py` 先映射/前置条件再核副作用，`models.StepDebugResult` 始终返回输入/分支字段。新 `workflows/debug_nodes.py` 仅做有界AST与固定mock（函数对象身份例外），外部执行器仅来自可信组合根。`user_space/totp_sso_auth.py` 复用原锁和认证记录，在 `local_users_auth/.keys/<uid>.key` 保存独立私钥、JSON只存认证封套；坏封套/丢钥包括pending重新setup均失败关闭。详细合同见[通用Host底座](../../design/GENERIC_HOST_SUBSTRATE.md)；六generic mode不隐式进入正式DAG。

## 2026-10-28 Wave 9 B3 Round 4：父页/子页独立围栏与锁外取数

`_consume_gateway_background_snapshot` / `_consume_local_background_snapshot` 的父页回调只做内存发表，成功返回后才调用 `_consume_selected_agent_view`。后者在根 `TuiRuntime._lock` 冻结 `(generation, run_id, child_cursor)`，释放后走原HTTP/本地详情读取，再由原 `apply_conversation_snapshot` 验代次并核当前选择后更新子页。传入父页 `expected_generation` 防止已丢弃的旧父页继续取子页；不创建新锁或第二状态源。`_prepare_local_agent_permissions` 在锁外预取原审批列表，返回纯面板提交闭包，用户决定仍经原回写事务。测试与观察边界见 [TESTS](../../../TESTS.md) R4小节。

## 2026-10-28 Wave 9 B3 Round 3：采样、reset、提交共锁

`tui_threading.py::_capture_background_poll_state` 只在 `TuiRuntime._lock` 内读取 `(generation, message_after, event_after, event_stream_id)`；两种 poll 都在起始网络/文件取数前调用，后续只消费这份不可变起点。该锁就是现有 `publish_conversation_reset` 与 `apply_conversation_snapshot` 使用的锁，不新增并行状态锁，采样助手不持锁执行 HTTP/文件读取。原提交回调内部行为不在本轮改动范围；旧代响应不会进入该回调，显示、去重和游标均不回填。测试及观察边界见 [TESTS](../../../TESTS.md)。

## 2026-10-28 Wave 9 B3 Round 2：会话继任与通知提交结构

- `conversation/store_threads.py` 的 `succession_by_binding` 使用 `channel\x1faccount_id\x1fchat_id` 键；解析、索引重放和定时通知都按准确三元组查后继，保持 owner/home、双向前任、环和最多 16 跳校验。新候选仍先隐藏；前任事务提交后再写 `succession_published`，`plugin_host/conversations.py::check_archive` 阻止发表窗口删除锚点。
- `cli/chat_parts/control_runtime.py` 先读绑定，再调用原继任事务并在原文件锁内复核 owner/home。`tui_actions.py` 把同一 runtime 交给 Direct slash，`tui_worker.py` 注册同一历史引用；`TuiRuntime.publish_conversation_reset` 清理原内存历史并递增代次。`tui_threading.py` 在 HTTP/本地整页读取后验证原代次，在同一 reset 锁内提交显示快照，不更换 transport session 或取消后台资源。
- `plugin_host/gateway_composition.py` 向通知处理器显式传原 `AuthorizedCall`；`monitor_delivery_v2.py` 逐次重核 issuer、准确 owner/home/动作/载荷，再向 `ScheduleTool` 注入仅宿主可提供的授权器。非管理员使用独立请求视图承接原 creator/群校验；模型参数不能构造该授权器。只更新原仓库策略与 CAS，不新建 Agent 或借别人的运行上下文。
- `scheduler/delivery_policy.py` 统一封闭策略、跟随开关及等级过滤；`execution.py` 在 run 首次准备时为固定模式冻结原目标线程，执行/creator/模型来源仍不迁移；`notification_binding.py` 保留管理员认证代次。`alert_delivery.py` 将稳定 wake/事件/幂等键（缺失才使用业务摘要）归一为事件键，逐目标复用原 sender 和事件发送前 CAS。
- `scheduler/repository.py` 在原 quota/store 事务中写 `delivery_outbox[run_id:event_key][target_key]`。旧单事件只读接口可兼容；多事件必须明确指定，不能猜最新事件来授权。每事件保存完整计划角色，部分登记/部分提交不清正文；fallback 在已外发但 canonical 异常时停止推进，未补账不得结算。等级过滤后无目标的事件走原内部留档合同。完整业务冻结、目标 sent 回执、canonical 提交分别记账，wake 首次业务快照仍不可覆盖，不承诺跨系统 exactly-once。准确验证范围见 [TESTS](../../../TESTS.md)。

## 2026-10-28 Wave 9 B4 Round 3：局部接受后的本轮观测重锚定

`_fit_native_ir_to_shared_budget`及`compact_request_recovery._restore_optional_preflight`将冻结校准与同次prompt传入`_continue_after_compact_failure`。局部候选接受并通过取消检查后，调用既有`context_pressure.rebase_provider_context_observation`，仅在`params.live_archive_state`中把候选raw/校准值设为预检基准；无校准不创建观测，表面指纹边界及下一次供应商响应覆盖仍沿原链。它与15%解锁使用的失败压力baseline是不同事实，不新增持久状态源。共享恢复删去重复类型门，软错资格只由原分类器裁决。当前是本地源码候选，组件证据和未验证范围见[TESTS](../../../TESTS.md)Round 3。

## 2026-10-28 Wave 9 B4 Round 2：压力基线与出站投影同源

下方初版结构沿用，本轮在同一权威入口返修：`compact_guard`先按四字段硬码裁决；`ToolLoopExecuteParams`新增失败压力基线，新失败更新、普通续轮保留，`_fit_native_ir_to_shared_budget`在增长15%边界重新摘要。`_continue_after_compact_failure`区分新失败/旧锁存，Level1最多局部缩一条，避免无新输入却连续换桩扰动逻辑身份；完整native shared恢复复用同一实现，原安全无prompt回退也记基线及统一告警别名。

`stub_old_native_tool_results`对原正文UTF-8生成bytes/SHA256/marker，并用完整投影重估逐项拒绝无收益候选；其canonical隔离/尾四对/失败回滚不变。`provider_messages_fingerprint`先调用与真实发送一致的`project_native_prompt_history`再哈希，原`logical_model_call_id`自然反映视图变化，无第二身份源或新持久字段。冻结、materializer与最终原IR序列化仍沿初版隔离边界，详见[TESTS](../../../TESTS.md)Round 2。

## 2026-10-28 Wave 9 B4：共享分类与回合局部模型视图

`conversation/compact_guard.py::compact_failure_is_degradable`是中途Compact及`agent_core/compact_request_recovery.py`的唯一降级分类口。`_tool_loop_service.py`只捕获摘要准备阶段，正常候选提交及提交后错误仍走原CAS/回滚边界。`ToolLoopExecuteParams`保存本轮锁存与四元来源覆盖，不挂在Agent或线程上；`tool_ir_compact.py`产生确定性桩，`tool_ir_history.py`仅投影到出站副本，system、用户、摘要和尾四对不被覆盖。

`tool_request_capture.py`与`ToolLoopRequestInput`分别冻结原IR和覆盖，`context_pressure.py`的内容键包含覆盖；preflight在已降级本轮的92%安全线内放行但仍守真实容量。`tool_model_generation.py`固化动态事实时排除覆盖，实际后端消息再应用；`runtime/loop_support.py`原canonical序列化不改。`request_execution.py`仅按原结构化触发来源传递force，共享恢复以当前完整请求重新计量，失败不伪造提交或复活超限请求。测试及未验证边界见[TESTS](../../../TESTS.md)，不增加配置、权限或持久状态源。

## 2026-10-28 Wave 9 B1 Round 2：只读控制、活动观察与消息CAS

- `conversation/control_commands.py` 将精确 `status` 解析为只读操作；`compact_threshold_policy.py::compact_status_result` 供Gateway与CLI共用政策/闲置状态投影。`control_service.py` 在摘要注册前分派status及threshold，CLI保留原操作运输；reset/default同归清除覆盖，原管理员锁与线程revision保持。
- `gateway_parts/compact_operations.py` 通过TaskStore、ClaimStore及 `subagents.list_runs_report` 保留读错误，读取原工具审批与私卡记录，不续租或消费。旧空模型选择在 `settings/model_scope.py::selected_model_scope(initialize_thread=False)` 中只读使用默认模型；维护外层不再先执行迁移。配置上限控制同一易失owner/thread游标，不另建队列或Agent。
- `conversation/store_messages.py::canonical_message_tail_marker` 顺序校验原JSONL并流式生成末ID/总数/字节数/SHA256；读取前后文件身份或内容变更拒绝。Options和原Compact请求透传冻结指纹；ThreadStore仅闲置提交额外取原消息追加锁，再在原线程CAS内核活动代/Compact代。`metadata.idle_auto_compact` 保存联合幂等标记，原始消息零修改，普通压缩提交合同保持。
- `settings/config_layers.py` 识别三种管理员强制键；加载源归一、原运行覆盖隔离和治理政策合并仍各守原权威。新增每拍上限同步AgentConfig/MemorySettings/校验/YAML，不新增权限或持久状态源。

普通Compact请求在来源冻结前记录消息标记，仅供后续普通去重；显式旧来源无可信标记则不补造，避免认领新消息。闲置仍额外执行原append锁内CAS。CLI序列化对status/threshold分别保留原操作，不借value猜子命令；审批观察明确到期只读跳过、损坏期限失败关闭，run归属沿原attributes读取。

组件验证和未验证边界见[TESTS](../../../TESTS.md)，未对生产Gateway或真实供应商作验收结论。

## 2026-10-28 Wave 8 T2 W1：冷管理上下文与执行构造分离

`cli/common.py::agent_configuration` 继续作为CLI构造配置和工作目录的共同解析口；`make_lightweight_cli_agent_context` 复用原owner身份、持久化权限模式和runtime path resolver，返回 `gateway_parts/request_client.py::GatewayClientContext`。上下文保留constructor根、有效工作区、owner home及原服务路径，不执行Home初始化、凭据预检、模型/工具/记忆装配；仅在原CLI派生日志实际写入时惰性构造同一owner索引，日志关闭仍不建库。

`gateway_client` 的ensure/ask/result、adapter的file/start/status/stop、Gateway进程管理命令和supervisor管理命令改用轻上下文。显式paths保持对象原样传递，显式替换的原工厂仍是注入边界；真实Gateway执行、supervisor run及direct/plain聊天组合根不变。`common.make_agent` 只在真正构造时导入core，旧构造类型的显式访问按需导入；`gateway_loops` 只作类型注解的Agent导入移入 `TYPE_CHECKING`，不改变循环、调度、执行或收尾函数。

路径、工厂兼容、冷进程和日志组件回归见 [TESTS](../../../TESTS.md)。这里不表示生产Gateway、真实TUI/IM、跨平台或全仓已通过，也不改变owner权限、认证、拓扑和停止协议。

## 2026-10-28 Wave 8 T2 W2 Round 2：活实例预算与准入接线

- `owner_scoped_pool.py` 的 `_pool_reserve_build` 在调用builder前预留Future；`_store` 在池锁内消费同一预留。`_pool_make_room_locked` 优先清理已无pin的退役项，只逐出未租用缓存；`get(force_reload=True)` 满池复用同owner在途代。`gauges()` 导出 `total_live_instances` / `max_agents`，`can_acquire(owner)` 只提供准入提示，构造和pin仍负责最终重查。
- `cli/gateway_loops.py::_RequestDispatcher` 用 `AdmissionLimits.from_config(config, agent=bootstrap_agent)` 绑定实时池预检；`request_worker.py::_request_pool_has_capacity` 复用原owner解析器且不创建池。普通 `GatewayAdmission.try_acquire_report` 保留global/user/会话计数与原claim，追加池预算检查；MP C仍走原canonical持久准入，未增加影子占用账或跨进程池快照协议。
- `agent_core/runner/worker.py` 为原生Agent构造配置资源投影，经原dispatch授权和模型/overlay入口取得最终配置；最终Agent仍完整核W bootstrap/home/roots。`tooling/registry.py` 将视图、共享、快照和生命周期入口委托同模块辅助函数，在丢弃client引用前撤销对应代理。借用归还与owner最终关闭分离，GC仍只向原安全队列入队。组件证据、未过的原生总门和验收边界见根目录 `TESTS.md`。

## 2026-10-27 CI C8 & Linux 工作区边界结构

`conversation/background_tool_policy.py`只折叠首轮重工具；`agent_core/compact_request_recovery.py::_restore_optional_preflight`在原typed quota判定后拒绝恢复业务调用。`conversation/task_promotion.py`在跨目录切走时结束旧代为interrupted，返回后沿原继任链与CAS分配新代；`cli/chat_parts/tui_view_model.py::_align_history_timing`已对齐时不重分配显示槽位。`gateway_parts/workspace_scope.py`、`cli/workspace_resolution.py` 与 `cli/chat_client_context.py` 对齐 `CAP-DIR` 规则，`local/main` 在 `workspace-write`/`full-access` 下允许外部安全项目根，在 `restricted`/`workspace-only` 下仅允许 `owner_home` 内目录。没有增加状态源、工具、配置或文件；计时、消息回执、neutral退避仍各读原事实源。测试与验收边界见[TESTS](../../../TESTS.md)。

## 2026-10-27 Wave 7 W1：Broker 只读主题与能力包/工作流恢复结构

- `gateway_parts/plugin_broker_api.py` 在 `READ_ACTIONS`、`_route` 与 `_dispatch_host_v2` 中挂载 `capability_packages.list` 与 `user_space.identity.resolve`；`adapter/feishu_profile.py::_identity_local_name` 限制单行匹配并拒绝 `#` 标题，`seed_call_name` 解析父目录真实路径防 macOS `/var` 符号链接报错；`capability/package_snapshot.py::package_assets` 按相对成员路径去重消歧。
## 2026-10-27 Wave 7 W2-R3：自学 registry 冷维护时钟结构

- `gateway_parts/multiprocess_background_discovery.py::_owner_sources` 对 `learning_registry` 的既有 source ref 调用原 `read_source`，只从同代正文读 `last_maintenance_at`；缺省为 0，随后调用原 `learning_maintenance_due(interval/dayhour/timezone)`。mtime/input_revision 只保留运输层 CAS 身份，不再兼任业务维护时间。
- 发现和实际消费分工不变：旧代引用由原读取/C claim 拒绝，实际维护仍按原锁和 due 再核，不从发现结果扩大 owner 或执行权限。静态与定向组件证据见根目录 `TESTS.md`，生产 Gateway 链路未验证。

## 2026-10-26 全量跨模块对向审计收口结构（Bot 执行约束、全库引用保护与协调路径派生清理）

- `gateway_parts/request_execution.py::_gateway_run_params` 接收 `bot_request_allowed_tools(..., return_constraints=True)` 返回的 `(allowed_tools, bot_constraints)`，通过 `_bind_bot_execution_policy` 将结构化约束绑定至当前 worker agent 并设置 `learning_excluded`；`conversation/bot_tool_policy.py::wrap_bot_tool_registry` 对多动作工具按 `READONLY_TOOL_ACTIONS` 校验只读子操作、强校验物理 `workspace_root` 与 `max_tool_calls` 预算。
- `user_space/owner_maintenance.py::_prune_local_store_derived_records` 先调用 `local_storage/records.py::owner_protected_ref_ids` 收集当前 Owner 的活跃引用 ID 并透传给所有候选 LocalStore（含 `workspace/runtime/workspaces/*/local_store/local.db`）；`user_space/owner_maintenance_transition.py::run_with_transition` 同步接入派生清理；`conversation/process_events.py` 在进程 TTL 清理前按 `record["completion_target"]["store_root"]` 定位实际会话库检查未消费唤醒；`cli/gateway_loops.py::_store_messages_activity` 通过 `_thread_learning_excluded` 过滤禁学线程消息分片。

## 2026-10-26 Wave 5 Track A Round 2 冷 Curator 输入结构
## 2026-10-26 WT-AG2-R2B 原worker消费Bot策略结构

- `gateway_parts/request_execution.py::_gateway_run_params` 调用 `conversation/bot_tool_policy.py::bot_request_allowed_tools`；验证本owner规范存储及线程metadata后，冷读原 `gateway_input_receipt.v2/v3` 的prepared策略，与请求全量比较，防止队列扩充白名单。再核当前账号、治理、权限与审计成员，通过原 `snapshot_for_bot_request` / `build_bot_snapshot` 收窄真实父快照，向RunParams传准确工具列表（空列表仍无工具，不降级None）。
- Host `action_specs_audit_bots.py` 与 `audit_bot_v2_handlers.py` 透传rule_id并增加history的before_cursor/15条消息合同；`conversation/bot_sessions.py` 从canonical日志完整行逆读同owner/模式代次，原MAC codec同时排除before_cursor自身，旧摘要分页不变。
- `audit_group/blackbox_execution.py` 只在invocation独占临时workspace扫描输出，先全批验证净化，再经caller quota预留及目录原子发表；临时原输出在回执保存前清理。这里不授原生文件写权限，真实隔离单元仍只读，二进制产物不支持。测试及仍未验证链路见[TESTS.md](../../../TESTS.md)。

## 2026-10-26 网关安全重启交接、看门狗双日志分离、管理员日志只读策略与维护事件裁剪结构

- `_cold_curator_activity(home)` 继续先检查原候选非空事实，再对消息与 `home/audit` 调用同一 `_directory_activity(..., ".jsonl")`；至多采样 65 个名字，非空为 due、预算/读取未知为 unknown，两者都不当空输入。
- 该入口只读元数据，不承担执行授权、游标推进或记忆晋升；原 `_cold_curator_precheck` 和 Curator 主链仍独立复核。回归与未验证边界见 [TESTS](../../../TESTS.md)。
## 2026-10-26 Wave 6 B2 Round 3：owner后台事件维护接线

- `owner_maintenance.py::_maintain_local_store_events` 只读发现显式/兼容data位置与固定深度workspace runtime已有库；`_maintain_event_store` 调用原 `LocalStore.maintain_events(max_batches=1, before=now)`，多库结果保留逐库执行事实及累计成功计数。空owner不初始化数据库，发现阶段拒绝静态目录/文件符号链接，普通IO故障单列而不阻止其它来源。
- 普通入口保持原owner状态锁和due复核；`owner_maintenance_transition.py::run_with_transition` 保持原claim、原policy/state完整字节CAS与最终状态写口，辅助调用位于短门外。临时 `global_write_commit_scope(commit)` 只运输原来源，不持续持T或保存回调到Store；LocalStore原C策略负责SQL/发表逐叶入门，文件读取/事件锁等待仍门外。
- 回执新增 `local_store_events_maintenance`。`reason=error` 不是零副作用证明；库失败的 `side_effects_unknown` 与 `counts_complete=False` 标识无法取得的阶段结果，多库不推算失败库计数。发现缺口记 `discovery_errors` 并令辅助 `ok=False`；retention的旧status/apply_outcome不因此重定义。法律保留/原保留拒绝不新增事件删除。
- 不新增持久维护租约、线程或全库VACUUM，不修改LocalStore R2流式坏字节保留与pending算法；外置自定义路径、生产启动、多机及检查后并发路径替换不作验收保证。状态和门禁证据见 [TESTS](../../../TESTS.md)。
## 2026-10-26 Wave 6 B3-R3 网关派生全文准入与维护结构

- `gateway_parts/logging.py::_index_gateway_payload` 在 `log_record` 前执行归档 TTL 准入；`local_storage/records.py::derived_terminal_expired` 持有共享状态与时间语义，避免重建路径自己复制状态表。归档文件只提供缺省时间兜底，原请求/响应仍是事实源。
- `local_storage/schema.py` 声明 `(source_type, updated_at DESC, id DESC)` 复合索引并进入原指纹迁移；`search.py::list_recent` 使用同样的稳定时间/ID 降序。裁剪在原事务中同步 records 与 FTS，正文删除在提交后按欠账重试；不是将网关事实源移到 SQLite。
- 当时的 `logging.py::log_gateway_event` 镜像保存了明确 payload 状态或精确宿主终态映射及 `recorded_at`，该写口已在 R9 Batch 3 收口退役。共享 `derived_terminal_expired` 使用原完成或更新时间，缺省时按原合同使用 mtime。状态或时间无可信依据则保留。
- `user_space/owner_maintenance.py::run_owner_retention_if_due` 在原允许的 retention 分支调用 `_prune_local_store_derived_records`，后者仅为已有普通数据库构造 `LocalStore(enable_fts=False)`。结果放入原 effects 的 `derived_records_pruned`，普通故障记结构化未执行原因；原四类执行上下文/结果未知异常透传，C/W transition 仍从原入口提前返回。
- `records.py::_records_fts_table_exists` 在同一连接每批探测物理 table/view；关闭检索开关不跳过已有 FTS 删除。`_derived_delete_row` 以 SAVEPOINT 隔离单行失败并保留 records/正文；`_derived_file_hash` 在原 FD 上按至多 65536 字节流式核验，首个大文件可超过 8 MiB 软预算，后续超预算欠账留待下一批。
- B3-R3 的 `_derived_file_hash` 仅在读前预算不足时返回 `None`；`_derived_cleanup_file` 的 `True` / `False` / `None` 分别表示已结算、保留、预算延期。`_derived_cleanup_files` 仍只检查原数量上限内的条目，再按“预算延期→未选中→尝试后保留”写回同一欠账列表；不增加持久队列或字段，不取消原路径、hash、共享引用与活跃组门。
- `cli/gateway_loops.py::_GatewayOwnerMaintenanceController` 的 `_startup_started_at` / `_startup_grace_active` 使用 `time.monotonic()`，与 retention 的墙钟 `now` 分离。R2-docsync 仅修测试时钟夹具；R3 不修改控制器、启动保护或安全恢复路径。

## 2026-10-26 Wave 4 Round 4 单任务资产事务与冷通知结构

- `assets/__init__.py::asset_root_lock` 复用原跨进程根锁，以线程本地持锁标记阻止调度恢复递归；标记不是权限。`scheduler/repository.py` 将规范 `data/scheduler` 的写 scope 纳入 quota→root→store，snapshot/投影先恢复 pending；读锁窗口中新出现的事务先释放读锁，再恢复并有限重读。正常冷查询不新建根锁文件。
- `workspace_assets.py` 保留原资产叶的 stage/undo 机制；v2 增加 `scheduler_jobs`、`scheduler_runs`、`scheduler_history` 和布尔 `committed`。`_recover_batch` 在同一 canonical 锁集合内分流：未提交恢复资产及准确任务，已提交补 due/原历史再清日志。禁止把 `store.json` 作为文件 undo 叶；只含原资产叶的 v1 保留，旧 whole-store 日志拒绝回放。
- `script_store_support.py` 在原 Scheduler store 中合并变化，保留其它 job/run；Owner 由可信根布局推导，实际写入字节沿当前 quota 准入核验。`delivery_service.py` 的接收预提交信封保存资产 hash 与 `expected_scheduler_jobs`，安装辨识沿原 root/store 锁读取单任务定义，不比较整库 SHA。
- `delivery_sanitizer.py::_scan_and_redact_yaml_structure` 使用缩进及引用/flow 词法状态，在行匹配前定位完整块和多行标量。替换保留块头及集合闭合；`_json_string_scan` 对 JSON token 解码、扫描并整 token 重编码，无新增解析器依赖。
- `gateway_parts/http_handlers.py::_read_cold_owner_notice_projection` 在选择候选线程前检查 `resolve_failed`；任一真实库损坏都返回失败，而非从其它旧库构造正常成功。

## 2026-10-26 网关安全重启交接、看门狗双日志分离、管理员日志只读策略、维护事件裁剪与 TUI 后台观察线程绑定结构

- `gateway_parts/http_handlers.py` 新增 `_resolve_gateway_notice_thread`，在 `read_gateway_client_notices` 与 `_read_cold_owner_notice_projection` 响应中输出 canonical `thread_id` 并在候选存储解析异常时标记 `ok=False`；`cli/chat_parts/tui_threading.py` 新增 `_record_gateway_watch_thread_binding` 与 `_clear_background_watch`，由 `_consume_gateway_background_snapshot`、`_background_watch_thread_id` 与 `_sync_background_watch` 协同区分未建线程正常空态、空闲已建线程观察与真实通信/解析故障。
- `gateway_parts/supervisor.py` 新增 `_restart_drain_handover_active`、`_standalone_state_identity_status`、`_reap_wedged_predecessor` 与连续健康计时字段 `_healthy_since_at`，并将看门狗默认日志路径指向 `GatewayPaths.supervisor_log`（`logs/supervisor.log`）；`gateway_parts/standalone_lifecycle.py` 在 `coordinator.lock` 文件描述符上写入与读取有界持锁者诊断元数据；`gateway_parts/standalone_stop.py` 在 `planned_restart` 停机收尾阶段跳过重复阻塞清单扫描以缩短持锁时间。
- `path_access_policy.py::PathAccessPolicy._is_admin_readable_service_log` 对 `local/main` 主管理员（含显式 `active_owner_home` 与单工作区根 `workspace_root`）放行 `logs/gateway.log` 与 `logs/supervisor.log` 的单链接普通文件只读访问；`tooling/gateway_status.py` 与 `gateway_parts/status_rendering.py` 提供 `_gateway_log_tails` 有界尾读、生命周期过滤与凭据脱敏。
- `gateway_parts/io.py` 在清理幂等记录后调用 `try_unlink_idle_lockfile` 回收孤立 `.lock` 文件；`user_space/owner_maintenance.py` 与 `owner_maintenance_transition.py` 对 `events.jsonl` 执行有界尾窗保留与原子替换。

## 2026-10-25 五大核心底座能力、Host v2 20 项扩展动作与网关看门狗延迟晋升结构

- `gateway_parts/workspace_scope.py` 与 `control_service.py` 协同 `conversation/workspace_context.py`、`thread_fork_service.py` 及 `cli/workspace_resolution.py` 承载管理员专属显式项目目录（`--dir` / `/dir`，普通模式下保留显式项目与 `owner_home` 双根，非管理员严格限制在 `owner_home`）与主会话安全分叉（`/fork`）；`gateway_parts/plugin_broker_api.py`、`plugin_host_broker_topics.py` 与 `agent/plugin_host/`（`action_specs_v2_ext.py`、`capabilities_v2_handlers.py`、`observations.py`）扩展 20 项 Host API v2 与 Broker 动作。
- `gateway_parts/hang_diagnostics.py` 在保留测试替身与短超时同步 `faulthandler` 语义的前提下，对生产长超时（`>= 1.0s`）采用常驻延迟晋升器，仅当 dispatch tick 持续在途满延迟阈值后才注册底层 C `faulthandler.dump_traceback_later`，消除常态 `<1ms` tick 高频建毁内核线程。

## 2026-10-25 管理员三面用户管理、双源认证与公私插件隔离结构

- `gateway_parts/users_control_service.py` 提供 `manage_local_users` 与 `execute_users_direct`，承载 `/users create|password|list|info|get|enable|disable` 控制动作；`gateway_parts/control_service.py`、`cli/chat_parts/control_runtime.py`、`conversation/control_commands.py`（`persisted_control_command_text` 口令脱敏）与 `settings/command_catalog.py` 构成 `/users`（别名 `/user`）斜杠命令完整控制链路；`gateway_parts/control_operation_service.py` 通过 `_is_admin_owner` 守卫网关级控制动作并将 `plugins` 控制分流至管理员或本地普通用户私有插件存储；`gateway_parts/agents_control_service.py` 在 `/agents` 写入前对本地普通用户校验 `read_user_admin_controls` 与 `max_disk_mb`。
- `user_space/user_auth.py` 提供 `validate_password_policy`、`hash_local_user_password`、`verify_local_user_password`、`issue_user_session_token`、`verify_user_session_token` 与 `authenticate_user_credentials`，统一桥接本地普通用户（`LocalUserStore`）与飞书首连用户（`identity/provider_identity/feishu.jsonl` + `SessionLockStore`）；`agent/plugin_host/`（`action_specs.py`、`schemas.py`、`contracts.py`、`composition.py`、`local_users.py`、`authorization.py`、`http_transport.py`、`execution_policy.py`、`owner_context.py`）配合 `plugin_installation.py`、`plugin_management.py`、`plugin_activation_ref.py` 与 `plugin_permissions/host_grants.py` 实现 45 动作目录与 `installation_scope`（`public` / `private`）双向隔离。

## 2026-10-24 第二波（W2-1 / W2-3 / W2-4）网关热路径 CPU 减负、Pending 增量索引与内网白名单结构

- `backends/cache_diagnostics.py` 维护 `_ROW_DIGEST_CACHE`（含单条累计字节预算短路、序列化载荷反解复核防内层 ABA 突变及 `finally` 清理 TLS）；`agent_core/tool_ir_history.py` 维护受 `_MAX_PROJECTION_CACHE_ENTRIES = 64`、`_MAX_PROJECTION_CACHE_BYTES = 2 MiB` 与 `_MAX_SINGLE_PROJECTION_BYTES = 256 KiB` 约束的 `_PROJECTION_CACHE`（对隔离快照调用适配器并在 `finally` 清理 TLS，以 `_BorrowedPriorSlot` 标记借用 `prior_messages` 槽位）；`gateway_parts/stream_writer.py` 与 `stream_events.py` 提供 `begin_thinking_flush`、`complete_thinking_flush`、`claim_deferred_closeout`、`_release_publishing_tid`、`drain_orphaned_deferred_events`、`wait_thinking_flush_idle`（按 `_THINKING_FLUSH_IDLE_SLICE_SECONDS` 与 `_THINKING_FLUSH_IDLE_MAX_TURNS` 轮询存活发布线程并返回空闲布尔值，超时且发布线程或显式字段 `_closeout_running_tid` 仍存活时由 `claim_deferred_closeout` 置 `_defer_prepare_final` / `_defer_close_sinks`、自动回收已死收口线程 `tid`，并在发布线程正常或异常释放 `tid` 时经 `_release_publishing_tid` 与 `_run_deferred_closeout` 的 `finally` 块按 `prepare_final -> close` 顺序收口）、`schedule_thinking_flush_timer`（守护 `threading.Timer` 尾延迟刷新）与 `drain_thinking_delta_text`（在可重入 `RLock` `_commit_lock` 与 `_thinking_cond` 内原子摘取批次、优先排空在途思考尾部再有序冲刷延迟事件并保留敏感标识符尾部真前缀防跨分片脱敏断裂）。
- `gateway_parts/request_worker.py` 维护进程级 `_PENDING_INDEX`（`_PendingDirectoryIndex`），按目录物理四元指纹与单文件 `os.open(..., O_RDONLY | O_NONBLOCK | O_NOFOLLOW)` + `os.fstat(fd)` + 有界头部读取提取 `_PendingEntryMeta`，通过 `os.lstat` 识别并拒绝非普通 `.lock` 侧车文件，驱动 `claim_next_pending` 与 `_pending_admission_Order` 增量扫描。
- `contracts/gates/network_safety.py` 导出 `always_blocked_host`、`is_private_host_or_ip`、`host_matches_allowed_private_hosts` 与 `evaluate_network_safety_gate`（永久封禁云元数据、`0.0.0.0/8`、回环与 `fe80::/10` 链路本地，禁止非显式回环白名单借域名解析放行回环 IP，统一处理 `64:ff9b::/96` NAT64 前缀转换及 `_local_address_status` 投影地址本机探测，限制 `_is_benchmark_proxy_ip` 仅适用原生 IPv4 与固定前缀转换防 ULA/ISATAP 绕过，校验 `http`/`https` 协议及 `previous_resolved_ips` 跨跳 DNS 重绑定），由 `path_url_command.py`、`offline_security_boundary_contract.py`、`tooling/web.py`、`web_fetch_tools.py`、`action_policy.py` 与 `ingestion/watch_tool.py` 共用；`settings/runtime_scope_config.py` 强制 `owner`/`task`/`run` 运行时覆盖层不得突破宿主 `base_config.allowed_private_hosts`。

## 2026-10-24 第一波（W1-1..W1-6）稳定性、并发治理、缓存命中率与后台完成唤醒结构

- `gateway_parts/supervisor.py::kill_pid` 与 `_force_stop_gateway` 使用 `getattr(signal, "SIGKILL", signal.SIGTERM)` 兼容 Windows 进程强杀；`tests/test_supervisor.py` 通过 `raising=False` 兼容非 POSIX 信号与进程组桩。
- `tooling/owner_tool_scheduler.py` 维护宿主级 `_GLOBAL_LIMIT`（由 `resolve_max_parallel_tool_calls_global` 从宿主根配置解析，忽略非管理员私有配置覆盖，并在 `_drain`/`_take_next` 中于全局槽满且存在其他可运行等待 Owner 时将当前 Owner 轮转至 `_GLOBAL_WAITERS` 队尾按项公平让槽）与每 Owner 双优先级等待队列（`priority="control"` 排在普通工具前，由 `tooling/models.py::ConcurrencyPolicy` 的 `control_lane`/`control_lane_actions`、运行时快照 `ToolRuntimeSnapshot.runtime(...)` 及内置控制白名单驱动），并在 `Condition.wait_for` 中联动 `cancellation_requested()` 即时唤醒与队列节点摘除。
- `gateway_parts/loop_health.py` 在 `GatewayLoopHealth` 中记录 `_tick_started_monotonic`、`_tick_finished_monotonic`、`_tick_inflight` 并提供 `note_dispatch_tick_progress`（返回布尔值表示是否在途）与 `evaluate_dispatcher_stall`；`cli/gateway_loops.py::_RequestDispatcher._note_segment_progress` 在相邻维护段前仅当 `_tick_inflight` 为真时同步刷新单调进展与 `DISPATCHER_STALL_TIMEOUT_SECONDS`（`120s`）看门狗定时器，`_write_gateway_heartbeat_payload` 与 `gateway_parts/http_handlers.py::handle_status` 共用该函数输出 `dispatcher_state`（`"running"` / `"stalled"`）、`dispatcher_stalled` 与 `dispatcher_stall_reason`；`cli/gateway_process.py` 启动时安装 `hang_diagnostics` 并在首次检测到 `dispatcher_stalled` 时触发一次性 `dump_all_threads_snapshot`。
- `scheduler/repository.py::queued_runs(exclude_active_lanes=True)` 与 `dispatchable_queued_runs` 按 `(job_id, rule_id)` 过滤存在活动实例的同车道排队项，由 `scheduler/dispatch.py::enqueue_ready_runs` 调用，配合 `scheduler/event_effects.py` 与 `scheduler/store_snapshot.py` 保持 `queued_runs` 只读语义、锁外 4KB 首尾双锚点增量历史去重（含同粗糙 `ctime` 锚点复核与小文件增量扩展 `head_digest` 刷新）与 `read_atomic_store_bytes` 基于 `NoFollowPathError.transient_open_race`（覆盖 `open` 前后及 `fstat` 期间零链接旧 inode 窗口）的原子替换竞争有界重试；`tooling/sandbox.py` 通过 `ResourceLimits`、`wrap_resource_command` 与 `_resource_launcher` 在子进程 `exec` 前应用 `os.nice`、`/proc/self/oom_score_adj` 与可选 `RLIMIT_AS`/`RLIMIT_NPROC`。
- `backends/openai_chat.py::_session_cache_key` 注入稳定 `prompt_cache_key`；`conversation/tool_discovery.py::active_tools_for_compact` 默认保留上限设为 `MAX_SESSION_DISCOVERED_TOOLS`（`32`）；`capability/method_carry.py::_prepare_discovered_tool_carry`（经 `method_thread_id` 校验配置开关与子代理边界）与 `agent_core/tool_loop/deferred_schema_reload.py` 提供远距离已发现工具的尾部 Micro-Schema 摘要构造与注入。
- `tooling/background_process_host.py` 与 `process_registry.py` 采用自适应退避轮询；`tooling/shell.py` 与 `process_sessions.py` 输出结构化 `completion_wake` 事实；`agent_core/tool_loop/completion.py` 保持普通后台命令单轮 `plain-final` 正常完成并在阶段回执事实中携带 `active_background_process_count` 与 `completion_wake`。

## 2026-10-23 插件宿主 API v2、本地普通用户隔离、带图插话与非阻塞设置切换结构

- `agent/plugin_host/` 提供统一 42 动作路由与契约验证：`action_specs.py`、`schemas.py`、`errors.py`、`cursors.py`、`authorization.py`、`contracts.py`、`composition.py` 与 `http_transport.py` 负责请求解码、Manifest v9 授权核验（`plugin_manifest_host_v9.py`、`plugin_permissions/host_grants.py`）、MAC 游标与有界 HTTP/SSE 传输；`local_users.py`、`owner_context.py`、`execution.py`、`execution_policy.py`、`revocation.py` 配合 `user_space/local_user_store.py`、`user_space/local_user_lifecycle.py` 与 `user_space/owner_quota.py` 实现本地普通用户生命周期及 `act_as_user` 非管理员执行上下文冷解析；`conversations.py`、`history.py`、`requests.py`、`streams.py` 配合 `gateway_parts/plugin_request_source.py`、`gateway_parts/plugin_request_submission.py` 提供会话线程、历史分页、消息提交、轮询、SSE 流与取消；`interactions.py`、`tasks.py`、`goals.py`、`artifacts.py`、`memory.py` 配合 `gateway_parts/private_interaction_service.py`、`goal_control_service.py`、`model_control_cards.py` 提供交互、任务、目标、产物与记忆接口。
- `gateway_parts/control_guidance_payload.py`、`input_guidance_payload.py`、`multiprocess_active_input.py` 与 `conversation/active_turn_input.py` 承载活动回合插话的 `input_media` 结构化验证与持久化，由 `agent_core/runtime/guidance.py`、`loop_support.py`、`tool_ir_history.py` 在安全点注入原生多模态内容块并通过 `store_guidance_acknowledgements.py` 记账确认。
- `gateway_parts/session_setting_control.py`、`model_metadata_transaction.py`、`multiprocess_local_control.py` 与 `cli/chat_parts/tui_setting_enqueue.py`、`tui_model_selection_wait.py` 构成独立于慢控制队列的模型/思考档位短事务通道；`agent_core/model/selection_refresh.py` 与 `settings/reasoning_effort.py` 在每次模型请求边界原子冻结 `(model_spec, reasoning_effort)`。
- `cli/turn_completion.py` 为 `cli/chat_parts/plain_worker.py`、`tui_worker.py`、`tui_block_renderer.py` 提供回合完成时刻与单调耗时格式化块。

## 2026-10-22 线上性能归因四项优化与网关每日安全重启/主进程 Hang 事故治理结构（0.3.0-tui-preview.20261021.7）

- `tooling/sandbox.py` 维护 `_PROTECTED_DESTINATIONS_CACHE`、`_SEATBELT_SUPPORTS_PARAMS` 与 `_BWRAP_CAPABILITIES_CACHE`，并在 `sandbox_full_access_other_owner_homes == "read_only"` 时仅对非当前 Owner 的既有目录挂载 `--ro-bind`；`tooling/shell.py::_terminate_foreground_process_group_if_needed` 在子进程正常退出且进程组无残留时跳过 150ms 等待；`runtime_db/managed_operation_store.py::begin_tool_operation` 在 `skip_blocking_scan=True` 时跳过 `list_blocking_operations` 全表扫描。
- `backends/message_adapter.py::adapt_messages_for_backend` 与 `agent_core/tool_ir_history.py::build_tool_ir_conversation` 支持 `copy_prior=False` 只读零深拷贝；`agent_core/model/context_pressure.py` 通过 `_model_visible_surface_fingerprint` 缓存字符统计；`agent_core/model/call_runtime.py`、`settings/model_selection_status.py`、`tooling/gateway_status.py` 与 `observability/task_call_inspector.py` 暴露 `context_assembly_ms`、`inter_round_gap_ms`、`estimated_input_tokens`、`uncached_input_tokens` 等结构化字段。
- `runtime_db/sqlite_scope.py` 提供 `new_persistent_sqlite_scope`、`activate_sqlite_scope`、`close_persistent_sqlite_scope`，由 `cli/gateway_loops.py::_BackgroundMainSupervisor` 跨拍复用单线程规划连接并在拍末 `commit()` 释放读快照；`cli/gateway_loops.py` 对空闲 Owner 实施指数退避（上限 `background_idle_owner_max_backoff_seconds`）；`gateway_parts/input_delivery_service.py` 与 `scheduler/repository.py` 增加目录/文件物理四元指纹缓存。
- `conversation/background_shutdown.py::BackgroundShutdown.active_slice_count` 纳入 `cli/gateway_restart_handover.py::drain_for_requested_restart` 的 `active_turns` 计数；`gateway_parts/restart_service.py` 支持 `force_on_drain_timeout`、`concurrency/restart_gate.py::executing_tool_snapshot` 占门工具快照与独立定时线程取消通知转交 `origin_thread_id`；`gateway_parts/daemon_metadata.py::_linux_proc_start_time_ticks` 使用 `rfind(")")` 解析含空格 `comm`；新增 `gateway_parts/hang_diagnostics.py`；`gateway_parts/supervisor.py` 接入启动期 `quiet_unconfirmed`、`SIGTERM` 超时后升级 `SIGKILL`、健康运行满 `RESTART_BUDGET_RESET_SECONDS`（600s）自动清零 `_restart_count` 与子进程默认 `MALLOC_ARENA_MAX=2`；`gateway_parts/recovery.py` 维护 `_TERMINAL_CANDIDATES_CACHE`（上限 `_TERMINAL_CANDIDATES_CACHE_MAX_COUNT`）。

## 2026-10-22 适配器停止信号轮询、回执对账短路、调度预筛与 Skill 控制面结构（0.3.0-tui-preview.20261021.6）

- `cli/adapter.py::_wait_for_adapter_shutdown` 通过 `_stop_request_matches_current_process` 按 0.2s 轮询 `adapter_stop_path(gpaths.root)` 并核对同代目标 PID（自动清理异代残留标记）；`cli/adapter_daemon.py::stop_adapter_daemon` 写入带 `pid` 的停止请求并在 `SIGTERM` 后等待 15.0s；`cli/supervisor.py::cmd_supervisor_stop` 默认预算设为 25.0s；`scripts/private_release/installer.py::_run_update_commands` 通过 `_wait_legacy_adapter_exited` 兼容旧版 CLI 5s 超时退出。
- `gateway_parts/input_delivery_service.py::_reconcile_receipt_path` 通过 `_is_settled_terminal_unknown` 对已归档无热文件或关联 guidance 非 `pending` 的无错 `terminal_unknown` 回执直接短路，并在 `reconcile_gateway_input_receipts` 的 `finally` 中按已完成项单次调用 `_commit_reconcile_cursor`，保留原异常 `__cause__`。
- `scheduler/repository.py` 在 `reserve_due_runs` 中先执行 `_snapshot_due_candidates_exist` / `_collect_due_job_keys` 无锁预筛，在 `prepare_run_context` 中对已冻结且无显式迁移上下文直接深拷贝；`owner_wake_discovery.py::_has_due_scheduler_fact` 通过 `_waiting_scheduler_run_needs_wake` 与 `_find_waiting_run_task_status` 为关联 `TaskLink` 已终态的 `waiting` 调度保留冷恢复入口；`cli/gateway_loops.py::_GatewaySchedulerDueController.tick` 仅对新进入 `ActiveOwnerRegistry` 的 owner 打印宣告日志。
- `gateway_parts/skill_control_service.py` 在 `_overview`、`_proposals` 与 `_learned` 中接入 `list_learning_proposals`（含溢出区）与 `skill_usage` 统计，配合 `capability/skill_feedback_tool.py`、`capability/skill_transfer.py`、`capability/skill_usage_ledger.py` 与 `capability/skill_learning_store.py` 形成完整只读查询与 20+100 有界队列。

## 2026-10-21 高基数目录投影缓存、线程记录缓存与沙箱启动减负结构（0.3.0-tui-preview.20261021.4）

- `owner_wake_discovery.py` 使用 `_DirectoryProjection`、`_LEDGER_DATE_DIR_CACHE` 与 `_FACT_DIRECTORY_CACHE` 缓存按日期分片工作目录及扁平目录的条目投影，并在 `_directory_scan`、`_refresh_directory_projection`、`_build_directory_projection`、`_ledger_directory_scans` 与 `_conversation_task_link_scan` 中复用已沉淀终态与 `os.scandir` 的 `DirEntry.stat()`，同时保留损坏/非终态记录的实时重检；`_curator_input_newer_than` 使用 `os.scandir` 在发现首个较新条目时立即短路。
- `conversation/store_threads.py::_read_thread_record_report` 按物理文件四元指纹（`st_ino, st_size, st_mtime_ns, st_ctime_ns`）查询 `_THREAD_RECORD_CACHE`，命中时由 `_clone_cached_thread` 复制 `ThreadRecord` 的可变字典/列表字段，失败或异常保持原诊断返回且不入缓存。
- `tooling/sandbox.py::prune_transient_bwrap_sidecar_mounts` 解析 `bwrap` 标准错误中的易失侧车挂载路径并从参数向量中精确剥离对应 `--ro-bind-try` / `--ro-bind` 三元组；`tooling/shell.py::_run_attempt_sandboxed_shell_command` 与 `attempt/process_run.py::run_sandbox_process` 在剩余超时预算与取消令牌有效的前提下最多有界重试 3 次。
- `attempt/landlock_launcher.py::_NetPortAttr` 采用自然对齐的双 `c_uint64` 结构并在 `_add_allow_rules` 中单次分配复用；`tooling/process_registry.py::_process_group_map` 在 Linux `/proc` 可读时直接解析 `/proc/<pid>/stat` 的 `(pid, pgid)`，`_signal_process_snapshot` 对 `stat == "Z"` 的僵尸快照跳过信号发送。

## 2026-10-21 网关热循环与沙箱/产物保护减负结构（0.3.0-tui-preview.20261021.2 / 20261021.3）

- `cli/gateway_loops.py::_BackgroundMainSupervisor._submit_ready_thread_ticks` 在单 owner 规划窗口内按 `sqlite_connection_reuse` 配置在 `sqlite_connection_scope(...)` 内执行 `prepare_tick(include_orphan_supervision=False)` 与 `ready_thread_ids`，并在进入 `_submit_thread_candidates` 前退出连接作用域；`gateway_parts/input_delivery_service.py::reconcile_gateway_input_request` 对 `guidance.status == "rejected"` 且已沉淀 `terminal_unknown`（无热队列文件）的回执保持幂等不回刷 `queued`；`agent_core/orchestration/dispatch/capability_auto_sweep.py::supervise_stalled_orphans` 在 `sqlite_connection_scope(True)` 内运行并对 `_reconcile_conversation_parent_lifecycle`、`_reclaim_dead_running_runs`、`auto_start_stalled_orphans` 与 `_redispatch_stalled_subagents` 先做活跃/可派候选筛选；`conversation/process_events.py::reconcile_process_completions` 仅对非终态且非 `unknown` 的后台进程通过 `_process_completion_status` 调用 `process_registry.get(process_id)`，不再在高频巡检中读盘日志尾部。
- `runtime_db/schema.py` 在 `_RUNTIME_MIGRATION_SQL` 与 `_RUNTIME_SCHEMA_SQL` 中确保 `idx_agent_runs_run_id ON agent_runs(run_id, created_at DESC)` 与 `idx_tool_operations_status ON tool_operations(status)`，并用 `_RETIRED_INDEX_NAMES` 删掉九个没有查询在用的旧索引（每次写入少改九棵树）；`runtime_db/repository.py::reconcile_superseded_attempts` 先通过只读 `_has_reconcilable_superseded_or_terminal_ops` 探测候选再进入 `BEGIN IMMEDIATE` 写事务；`local_storage/runtime_gate_ledger.py::list_runtime_gate_ledger` 先按 `created_at DESC, operation_id DESC LIMIT ?` 截取最新记录再按升序返回。
- `conversation/store_tasks.py::_read_task_link` 与 `owner_wake_discovery.py::_read_cached_task_status_fields` 维护按物理文件四元指纹（`st_ino, st_size, st_mtime_ns, st_ctime_ns`）索引的有界内存快照（损坏/不匹配绝不入缓存）；`conversation/store_wakes.py::_wake_signal_from_payload` 按 `ScanIndex` 返回的同一 `payload` 字典对象复用冻结 `WakeSignal`；`gateway_parts/request_context.py::_gateway_workspace_lineage_task_ids` 在单次调用内去重缓存 `task_path` 解析；`scheduler/repository.py::attach_wake_signal` 在 `wake_signal_id` 未变时直接返回；`owner_wake_discovery.py::_has_pending_wake_signal` 使用 `os.scandir` 首项短路探测。
- `tooling/sandbox.py` 通过 `_is_ephemeral_readonly_sidecar` 区分持久只读路径（`--ro-bind`）与易失侧车（`--ro-bind-try`），`_mount_snapshot` 与 `_remove_shadowed_mount_arguments` 对二者保持同等只读语义。
- `artifacts/shell_protection.py` 的 `_post_shell_status` 在受管 FD 上先算 `sha256`，仅当哈希不同于快照时才调用 `_write_validation_copy` 落盘 `.postcheck` 副本；`reconcile_shell_artifact_operation_items` 使用 `artifact_operation_recorded_ids` 单次扫描账本并批量写回 `unchanged` 状态。

## 2026-10-21 三层看门狗维护锁、Adapter自愈与插件宿主扩展接口（paths / supervisor / plugin_broker_api）

`gateway_parts/paths.py` 提供 `maintenance_lock` 与 `supervisor_service` 只读属性；`gateway_parts/supervisor.py` 实现 `write_maintenance_lock` / `read_maintenance_lock` / `clear_maintenance_lock` 与 `_check_and_recover_adapter`（仅在无有效维护锁、Gateway 健康且 `adapter_state.json` 记录 `running` 意图但原 PID 不存活时按单调时钟冷却恢复）。`gateway_parts/plugin_broker_api.py` 封装 `PluginBrokerService`，按冻结 `owner_id` / `owner_home` 隔离挂载 `assets.*`、`telemetry.*` 与 `execute.*` 主题（含 `patched_step_output` / `updated_data_sources` 续跑参数），并与 `plugins/plugin_host_api.py`、`plugins/plugin_host_broker_topics.py` 对齐；`scheduler/tool_work.py::execute_scheduled_tool` 对 `workflows`/`scripts` 的 `paused_for_resume` / `needs_repair=True` 返回做结构化 `record_rule_result` 写入并在配置 `prompt` 时调用 `notify`。

## 2026-10-20 strict snapshot 的零链接copyout（源码候选）

实际原生观察证明，原子发表期间stat可返回regular且nlink0的copyout；旧首次/读前/读后拒绝会把安全观察窗口当硬错。共享nofollow reader现在只废弃本轮，不接受零链接正文：首次regular0在open前丢弃；current0保原类型、多链接及A/B身份拒绝，准确原FD须同opened inode、regular0且mode/size/mtime稳定。已观察附着阶段四字段仍稳定；仅已脱链样本容unlink本身ctime变化。current1原路径、默认reader、最多三次、初始父链、预算及清理首因不变，无配置、依赖或领域分支。

## 2026-10-20 strict snapshot 的FD采样后发表窗口（源码候选）

common/nofollow_fs._snapshot_leaf_identity接收_read_snapshot_leaf的同一准确descriptor；只在既有current-diff硬拒位置精确复采已知原FD，条件不足仍原硬拒。复用原_SnapshotLeafChanged、_close_snapshot_fds与_verify_snapshot_parents，叶/父目录FD、重读预算和领域权限来源不变。测试入口test_nofollow_fstat_publication.py覆盖读前/后采样窗口；原role/P4/closure/raw校验不变。

## 后台宿主完成回调（2026-10-20，源码候选）

`conversation/background_execution.py`保持原`(result, RunParams)`及上层二项返回，完成回调只交最后真实RunParams；`conversation/runtime.py`在本次调用局部保存身份并显式交collector。业务结果属性和显示字典不能提供权限，没有全局scope、持久状态或模型字段。未发表绑定的run/task/attempt为空；`test_background_result_identity.py`覆盖不可变结果、末次Compact身份和异常零交接。候选修复r02包验暴露的AttributeError，包验失败不改绿，后续由根重验。

## 2026-10-20 Python 3.10 的 SQLite 只读错误码兼容

线上3.10 collection暴露sqlite3模块未导出结果码常量。原审批只读重试现在直接比较SQLite固定协议主码BUSY=5；错误码仍须来自真实异常的严格int属性并取低8位。Python3.10原生异常没有sqlite_errorcode时，保持原对象失败、只校验一次、零等待，不按异常文字或版本补码。不改变三次及5/10ms预算、默认C/Count0、权限复核、input写入或Root消费边界，无新配置/依赖/兜底。

原两测试文件节点保持：合成结构化5/261继续验证重试与中断，真实WAL物理锁按本次原异常是否带码验证；无码时证明该operation无input写，其余合法控制保持，重新个人锁定仍全部拒绝。没有skip/xfail，也没有给真实物理异常补code。完整准确解释器、JUnit及现有依赖来源留在仓外候选交接；远端CI仍需根重新验证。

## 2026-10-20 后台通知共用原回复槽（源码候选，待独审及实际复验）

解决问题：同一后台工作已用消息工具回原会话，普通或需用户处理的收尾仍可能再次发送。两个出口现共核原成功操作、执行信封、owner/home、执行及来源线程、发起人、渠道/目标与准确 request/run/task/attempt；失败、UNKNOWN、未执行、旧标志及其它目标不能占槽。原control关闭发布后固定末次工作身份，通知新轮不能覆盖它。审计事件继续要求原schema/资格与完整evidence_refs，正文不参与去重。

已发生外发沿原FrozenOwnerDelivery/external_sent只补canonical；追加前冻结原wake整封回执，补账异常保留原wake并释放原claim，异常及原有界退避/隔离记账保留。无新队列、权限账、模型参数或配置开关。此处仅源码候选；真实飞书复验、根集成、最终严格门及发行由根另验，不把切片focused写成整体通过。

## 2026-10-20 完整角色组的旧W发表边界（646候选）

`multiprocess_takeover_sources._closed_role_coverage`保首次root/workers原FD及完整绑定，私有`_closed_role_coverage_once`每轮执行原全量验证；仅已核旧闭包W→同P4完整当前W的`_ClosedWorkerPublished`可最多三次整组读，任何其它错误仍传播。此观察结构不持业务权，不刷新controller基线或清隔离。验证入口为`test_gateway_closed_worker_publication.py`，必须最终两OS普通运行。

## native控制负回执的唯一来源

`multiprocess_worker_commit.WorkerCommitIssuer.begin`只对本次显式dispatch引用、callback未入、明确blocked且pinned空产生`WorkerCommitNotStarted`；`NativeShortOperation.apply`原样运输该引用。`NativeCommitSession`在原同包peer认证/strict seq之后核原事件issuer/peer/token，并拒当前seq已有handle，沿原sender回一次有限NACK；不根据异常文字或_handles为空单独推断。NACK发送不在捕获分支内重试，失败保持未知。

`NativeCommitClient`同父/seq strict消费，`NativeCommitNotStarted`只报告RPC未登记；`_rejections`只保存乱序本地RPC回执，类似原完成ACK关联，不是业务状态或许可。该seq phantom可移除不等于P3、名额、TaskLink或执行账结清。原执行器与_reap保持，caller恢复另审。

## 2026-10-20 迁移run未知与停止摘要窄后继（待非作者复核）

原只读责任核对补用`RUN_STATUS_LEGACY_CREATED`与`AGENT_RUN_TERMINAL_STATUSES`，task_runs/agent_runs未知协议状态拒绝；原空串/created和done/failed/cancelled不因状态本身被判物理busy，TaskLink active/future输入继续保留。后继当前完整责任摘要必须等于正常stop-v1的sources.digest，再沿原本次snapshot/首publisher CAS，不能用停止后变化的新来源替换旧摘要。原2个UNKNOWN+done准确反例复用，原冻结不改；没有补terminal或改deadline。

建议下一步：独审这两生产叶精确后继；根仅增量合并后以支持版0桥接再N，原卡deadline过期也保持事实，不人工延长或重发业务。

## 2026-10-20 Count0正常停止与精确迁移候选

在原同锁/真实身份之上，原停止writer明确准备SQLite读取设施后双读规范责任，保存stop-v1而不自证物理quiet。后继fresh确认准确旧实例dead，严格只读原owner RuntimeDB与native完整退出证据，保留历史created/active和未来待填意图。原takeover的standalone variant只剔除准确旧state，原publisher保完整preimage并CAS首个真实新C；prepared磁盘记录自身不授权，不造旧P4/closure或改旧状态。缺birth、alive/unknown、混MP、坏源或漂移行动拒绝。默认0及逆迁移拒绝保持。

SQLite仅在真实0停止设施准备阶段允许原API创建WAL/SHM，不改业务行；后继缺设施拒绝，不使用immutable或忽略WAL。详见[最小合同](../../design/GATEWAY_PUBLIC_TOPOLOGY_AND_STANDALONE.md)。这是独立源码候选，定向fake不代表真实0→N、未来卡恢复或发行通过。

## 2026-10-20 Count0 scope原资源绑定

`standalone_lifecycle._HELD`只登记实际guard捕获的(handle,FD)，require_held先核同一对象/原FD未关闭再沿原PID/path/inode门。收尾使用guard活栈的原capture，不读取可替换属性决定close目标。原状态CAS、数量配置、来源拒绝及MP生命周期不改。

## 2026-10-20 公开拓扑与 Count0 入口（旧阶段存档）

settings/gateway_topology.py提供唯一严格数量判据；cli.common.frozen_gateway_arguments只接受实际YAML；standalone_lifecycle.py持原coordinator.lock并在原state事务CAS有限身份观察；standalone_sources.py复用原nofollow/严格JSON/MP codec作逆迁移拒绝。Count0不借GatewayDrainRuntime、CoordinatorStopScope或C/W身份。

## 2026-10-20 原输入结算工作轮的通用软指导（候选，待新源真实复验）

`task_input_resolved`继续沿原typed Wake/TurnTrigger进入工作轮的Host Event，原input_id/provider/status/result_available、origin refs及权限不变。只在共用`current_turn_text`中将此事件从“子代理变化”准确说明为输入状态结算，并提醒模型：已经执行过的一次申请不是再申请/自动续期授权，不能把历史原要求当本次新请求；ready且有结果才表示可沿原授权继续，expired不等于cancelled，不能把用户的旧叙述说成自己本片执行了取消。缺失或未知事实仍未确认，不因此授予新请求。

这是工作轮文本/native IR/cache共用的软指导，不是凭据专项分支或工具硬拦；不改事件JSON/状态/期限/调度/模型次数，也不删除历史或原root_user_prompt。此前input_wait表达指导仍在工具之后，不能用表达轮指导冒称已经约束了本片工具决策。旧ordinary、child与session-task渲染字节保持。

675原期限已消费，但模型恢复后再次request创建新卡且误述取消，原失败保留；未取得当次实际wire，不能称全部facts确到或丢失。新35项只证明原producer到RunParams/IR/text及两协议fake HTTP接线和原事实矩阵；新源模型遵循及正常停止仍由根实际复验，先源码实际功能、最后统一严格总门和一次包验。

## 2026-10-20 策展发现与执行的时间/配置一致性（独立候选，待真实复验）

策展 consumer 与 owner 发现共用 `memory_store/curator_due.py` 的纯本地时间、日终和间隔判据。C 从原 owner 配置解析实际 interval、daily_finalize_hour 与 timezone；空 timezone 继续使用宿主本地时区，未来日界重新按该日期的时区规则计算，避免当前固定 offset 跨 DST。失败退避基数与 consumer 同为 `max(30,min(300,interval_seconds))`，原特殊失败码一小时不变。mtime 仍只是来源粗筛，不代表真实 batch、排除名单或 turn_threshold 已满足。

引用本身不携带配置授权：`_submit` 入口按当前可信配置重读完整原来源并重新判资格，冻结本次预期；原 T→controller/lease→runtime 短门内部，在实际 queue 写入前再核完整配置及 timezone、source/hash/input_revision 和当前时间资格。单纯时间失格/禁用以私有同步控制流退出本次未写提交，不增加耐久状态；配置/来源变化及未知仍原拒绝。W/Count0 的 `read_source`、原 busy/not_due 结果、pending 重排、P3 和停止合同均不改。

671 的 pending 细分结果未保存，不能把静态 UTC/配置分叉直接认定为那次 drain 失败的确切原因；本片不清旧 pending、不把 not_due 改 handled、不释放 P3。源码隔离真实功能先行，最终统一 strict/full 与一次发行验收；本地 fake/时间矩阵不代实际停止通过。

## 派工回执表达范围

`im_delegation.prepare_dispatch_ack`仍是原SessionTask事实producer；`natural_user_reply._reply_guidance`只对原`kind=background_dispatch`补后台已受理/当前只确认的软指导。原零工具模型参数、provider组包、退出/重试及任务生命周期均不改。真实模型遵循须新源实际验收，canonical history与request_surface摘要不是独立wire正文。

## 本地ask唯一宿主准备入口

`request_client.submit_gateway_ask`接受显式提交callable；正式本地三类调用统一`request_http_client`认证HTTP，原受控内部队列不作失败fallback。`input_identity.http_input_identity`为唯一纯ID公式，`http_handlers`重导出原名保调用边界；服务器仍唯一owner/route权威。原chunk与canonical terminal观察、Count0默认及强权限门不改。新增回归见`test_local_ask_owner_transport.py`。

## 2026-10-19 closed角色读取接线

`multiprocess_takeover_sources._check_role_marker`新增内部keyword-only snapshot_retries=0，默认时保原reader kwargs；仅_closed_role_coverage当前role第三次读显式2。实际有界重读仍唯一归common/nofollow_fs原strict机制，不新增reader、registry或writer权限。首末_role_snapshot与原完整身份/schema/P4/raw校验不变；`test_gateway_role_marker_snapshot.py`补原producer真实stat/open窗口、三次上限、默认kwargs及危险叶运行回归。

## 2026-10-19 原Gateway在线安全诊断（587候选）

原 `gateway_status` 继续限local/main管理员主代理。`gateway_log_diagnostics`保原当前生命周期与64KiB尾读，复用纯 `native_diagnostic_projection` 验证原 `gateway_native_diagnostic.v1`：每行4KiB、准确字段/enum、拒重复键/非有限数/动态正文，最多返回末8条固定stage/op/type/code/reason/field，不返回raw、request/attempt/hash/owner/路径。未知保持未知，metadata_only仍不读日志；统计不反向改变健康、任务或权限。

producer/reader共用原已审拒绝literal集合；原exact资源异常只加resource_missing与owner_home及原26项目录枚举，目录0是规范owner根，其它名称/路径/子类不公开。原服务队列目录不开放，具体请求归属仍走audit_records原scope及跨owner显式许可。新正式回归含真实主RunParams/claim/ToolExecutor、名称与中文工具发现、安全形状/界限/原producer，须在双OS包内普通运行；真实服务与现场原因另验。原IM私人审批入口已有实现与组件证据，旧待实施状态仅作勘误，真实送达与原执行恢复不代验。

## 2026-10-18 最终正文投影入口（554候选）

`backends.assistant_messages` 共用阶段选择与独立安全可分性判据；
`model.visible_response` 保原 sealed 来源门并传递渲染方式。
`FinalizationService` 保内部结果及整次 model_response，不从公开净化结果反推失败。
`cli.run_output`、`tui_runtime`、`plain_ui` 与 `scenario` 原公开入口负责完整净化；
TUI 的完整committed候选随原 active 生命周期清除，local TUI/plain callback 均等同 call 提交。
原 Gateway `request_history`/`stream_events` 的公开投影、空投影权威及部分事实收口不变。

`test_final_response_projection_roles.py` 覆盖无 phase 内部原文、跨 phase 安全上下文、
真实 CLI/TUI/plain/scenario 出口、实时拆标签和原边界/取消/超时后的当前正文。
`test_background_reply_after_foreground_failure` 明确空 error carrier 的原请求/native 身份，
后续后台汇总、Wake 与消息页原断言保持。

## 2026-10-18 凭据表单类型化出口（已实现，发行验收另记）

`user_space/task_credential_forms.py::CredentialFormValidationError`只承载固定码、提示和
fields/target_url字段枚举；由原卡授权后的parser产生。`private_interaction_service`
先捕获该实际类型返回400，原503/403分类及Count0/C事务门不变。
`adapter/private_controls.py`仅把新固定码映射form和静态toast，丢弃任意HTTP消息，
失败不替换原卡。`task_credentials.py::credential_card`按精确username展示text，其余
凭据password、不预填，内部form/button name以下划线开头避免自定义字段冲突。
`test_credential_card_validation.py`覆盖两链错误后改正、原硬门先行、单Wake/终态重放、
恶意HTTP正文丢弃及adapter实际回环；不新增权限、恢复状态或第二凭据存储。

538后继在adapter读取HTTP错误码后先核字符串类型，未知类型沿原HTTP固定失败；
新增15节点保持536原反例函数文本，533原36节点和断言结构不变。

## 2026-10-18 关闭范围消费结构（409候选）

`multiprocess_generation_metadata.require_closed_generation`保留两次严格完整库存与原分类，新增同模块纯比较叶只保expected/covered/固定committed全额原件及集合外current分类；不读terminal、不改writer/reader/seal或新增权限状态。`test_gateway_closed_generation_progress.py`用原心跳/归档writer及临时格式fixture验证当前推进、旧固定来源和未知拒例；新行为须最终双OS新包pyc实跑。

## 待确认候选与策展派发资格（362，已实现待独审）

待用户确认的候选不再单独唤醒owner或创建interval策展批次；host的auto_eligible来源资格、原候选selector和正式提交确认门保持。真实消息/审计、原pending reason、有效或旧lease恢复、原时间/日终仍按既有链处理；完整source SHA、P3/额度和停止门不变。原conservative_v1仅保留已合法触发批次中的候选处理尝试和结构化回执，manual_only跳过尝试，两者均不授自动正式发布。

语义边界：候选only也不再偶然触发已提交删除墓碑清理；原显式remember/review恢复及真实输入/日终提交后的selector保持，不新增cleanup scheduler或fallback，也不宣称所有自动恢复调度不变。组件与严格门另见TESTS；实际352失败和snapshot内部reason未知保持，不以切片回归代整体/发行验收。

## 原native传输失败的安全诊断（349独审通过，已集成待真实定位）

原C `NativeCommitSession.serve_once`只附original_source/receive/authenticate/decode/identity/dispatch/send固定阶段；identity成功后才有op/有限seq，materialize定位仅SHA256与字符/字节长度。认证/identity前全null。原W `_reap`只在原Future异常出口绑定本轮原claim摘要并bare raise。空receive的exact KernelMessageError TIMEOUT静默；dispatch/send同码记录。

共用安全logger不调用runtime_error_report、异常str/repr/to_payload或通用args展开；exact WorkerCommitRejected仅已审生产literal reason展示，未知及子类省略。exact WorkerSharedResourceError保留(resource_unsafe_path,owner_home)，587后继另仅公开resource_missing与owner_home及原26项目录机器枚举；未知资源/路径/子类仍省略。所有编码/日志失败只能省诊断。原ACK、pins、futures、P3、5秒RPC、unknown/no-retry/恢复合同全不变；日志不授权、不证明C未执行，不把336失败改判通过。新测试是纯fake，运行义务仍属于双OS包内普通case，不能划source-only。

## 2026-10-17 原话备份收缩使用完整投影实测（253候选）

完整候选与局部备份 token 不保证可相减；移除据此跳过收缩实测的估算门。候选超目标且备份尚可收缩时，保原带符号预算，只沿同 projector 与冻结校准重算一次，严格变小才采用；最小备份及无备份仍零重算。原容量接受门、保护材料、取消、CAS 和摘要模型调用次数不变。原140字符临时路径 mixed 失败留档；新增真实投影、未变小不采用、仍超限拒绝和中断传播回归。两OS新包须实际执行相关运行节点，43旧source-only不扩；候选不代表整体全仓、真实任务或发行验收通过。

## 2026-10-17 精确设施自然消失窗口（243后继，待独立复核）

仅在237原generation显式投影的设施比较叶收紧：同名设施两轮实际identity均非None才比较是否替换；None仍只来自精确设施的FileNotFound。原writer成功同字节replace或失败finally自然清stage不再误判source变化。两轮实际身份替换、危险形状/多link、未知名、canonical缺失、责任raw/名字集合、完整root父链及旧expected摘要仍原样拒；不加重试、cleanup或权限。237其余实现/默认P6完整AST继承不动，不重复计作新实现。

新增两原writer运行反例保原断言，须最终双OS新包pyc实际执行；237原78运行义务和43source-only分类保持。原237/241及243原两红完整保留，组件通过不代实际220/full/发行验收。

## 2026-10-17 ready receipt来源分界（238候选）

`multiprocess_local_control` 只在原固定回执链区分原ready lease-only与完整controller。构造捕获原controller，ready专用predicate/window/readback不接泛callback或外部授权bool；JSON正文、状态图和fullcontroller三helper仍唯一。新 `test_ready_control_receipt_source.py` 与原真人Memory入口测试验证边界，不在领域层新增专项合同。

## 2026-10-17 generation规范责任库存投影（237候选，待独立复核）

generation显式读取原四类已发表责任；原processing多条chunks JSONL、固定.commands/.approvals设施和原writer精确UUID/token暂存不再作为单JSON责任读取。分类在同一原父FD的首末完整列名及raw之前，设施仍核nofollow真实类型/单链接，重复观察身份替换、未知名、责任变化和root/父链变化继续拒绝；无重试、按内容猜测或新写者权限。默认original_directory_snapshot及P6完整names/raw消费不变，旧closure expected完整集合/全raw摘要和原codec/角色/fresh P2门不投影、不补封。

本片仅临时组件、原writer和受控线程；公开归档JSONL匹配Extra data类别，但当次220首badraw未留，不能据组件绿宣称该次根因已确认。0B暂存为另一独立库存缺口。新增runtime测试必须最终两OS新包pyc实际执行，原43 source-only不扩；真实服务/全仓/发行仍根另验。

## 2026-10-17 来源拒绝诊断入口（228候选）

`multiprocess_takeover_runtime._log_source_refusal` 是原拒绝后唯一安全日志叶，尾12函数:行和JSON数值元信息只供定位，不新增状态或writer。`test_gateway_source_refusal_diagnostics.py` 覆盖隐私、有界链、原异常与隔离不变；reader/P4/旧closure及真实清理链均未改。

## 2026-10-17 当前C元数据发表锁序（204候选）

`cli/gateway_coordinated_run.publish_coordinated_state`从原actual control捕获同controller/lease，按controller._mutex→lease._lifecycle_gate末核原引用、根、count/gen后原atomic write；不改变payload或从quarantine/recheck/Root closing新增禁写。`gateway_restart_handover._cancel_internal_restart`同序包围原取消→state读取→publisher，首次写前核canonical目标，避免lease→controller逆序。原完整角色reader、Count0和v2seal不改。新`test_gateway_c_state_publication.py`为双OS包pyc运行合同，不列source-only。

## 2026-10-17 ordinary末发表关闭边界（194候选）

`multiprocess_drain_runtime.retain_admission`只登记并反向运输同一实际Root/gate/原tuple；`multiprocess_admission`的ordinary新建与同代补齐固定caller，在原lease末门之后持同Root门跨A1预留和A2route。默认共用takeover/recovery叶不改变，原释放/ack/终态不被closing一刀拦截。新`test_gateway_admission_closing.py`为组件运行合同，不列source-only。

## 原子发表snapshot读原语（186候选）

`common/nofollow_fs.read_bytes_beneath(snapshot_retries=0)`默认不变，正值只走原strict dirfd入口。私有snapshot helper记录root及逐prefix身份，验证FD只比较关闭，不替换原parent锚；仅本次实测regular替换A/B抛专用类型后有限重读，全部硬错不捕捉为重试。原_openat_file及append/write/private lock/open_readonly_file不变；原max_bytes逐次保留。读后FD0link只在完整B下丢bytes，不返回脱名内容；不承诺任意原位写的事务快照。

`multiprocess_takeover_sources._role_snapshot`仅原规范marker显式opt-in2（最多3叶尝试），不重试整个role/P2判决、不重捕P4/closure/旧账。`test_nofollow_atomic_snapshot.py`以原atomic writer和原W producer/受控物理端点确定性交错验证A/B、硬路径/父链/FD/首因边界，属于运行行为回归，不能source-only。

## 当前W角色双读（172候选）

`multiprocess_bootstrap_ready.current_worker_identity`只复用原完整record/当前代/P4 entry/instance/fullprocess_identity匹配，返回独立副本，不读OS或授予ready；`require_current_worker`仍追加原15秒健康与端口核验。`multiprocess_takeover_sources`双读对当前规范wN仅剔除原producer五动态字段，先完整schema校验并按filename/index/count/gen/PID/instance/出生匹配同一P4；C/旧代/集合/P4全raw保持。reader不另查活issuer，保原P4发表后attach前及drain已退出待封存的时序；实际准入/提交/lease/关闭门未变。

`test_gateway_role_heartbeat_stability.py`覆盖原producer交错、旧版准确拒绝、身份/schema/filename/集合/P4/旧raw晚变、非ready不得盖章、部分P4及退出角色分类。全部是运行行为测试，最终两OS新包pyc须实际执行，不列source-only。

## 2026-10-17 原ready本机审批回执收口（154候选，待复核）

原既有ready-actualAgent本机审批两测试在136及154早期同红，根保留该合法能力。只将原PrivateInteractionTransaction.perform内prepared/executing/settlement固定写接入同完整raw叶，原tool_approval/local_main/实际同owner Agent及签卡op/digest/action逐次精确核；不构造Agent，不借model权限。GET仅原private reconcile返回变化时，把expected与actual typed updated送固定对账叶，保unknown错误更新及实际决定后的completed，普通commit FSM不放开。Count0 source=None、远端dispatch、W、permission/input和原首异常收口保持。

无actual、假Agent、错owner仍原503/COORDINATOR_BUSINESS_NOT_READY且不写控制账；合法ready Agent沿原P3/claim/waiter，不能因为正式冷C当前agent=None就删除原合同。新增插话/私卡回归均为runtime，最终两OS新包pyc必须执行。

## 2026-10-17 本机插话原对账修复（154候选，待独立复核）

原插话callee返回非None结构化结果后，实际本机source将完整expected receipt及原ConversationControlResult送固定对账写叶，由叶派生updated；同source/controller/lease/op/T/完整raw CAS/readback和原增量仍逐次核。普通commit状态图不放开，投递accepted/rejected/unknown均保原值，wrapper completed不代表投递成功。None不写，不新增token/schema/registry或HTTP/model/私卡权限；Count0继续原直接写。

152原同字节反例及136/154原红保留，新增行为回归必须在最终Mac/Linux新包pyc实际执行；正式正count C本机server.agent=None的私卡仍业务未就绪，非local沿原远端分派，未借构造Agent扩大来源。真实服务/包/整体F3结果另验，详见[生命周期合同](../../design/GATEWAY_ROLE_LIFECYCLE_CLOSURE.md)。

## 2026-10-17 后继生命周期关闭修复（136候选，待复核）

原typed管理/model/local source在同C/lease/op原锁窗写控制回执，完整raw CAS/readback只登记本项增量，P1/P3/role旧基线不刷新。整体封存需合法v2完整角色与本次fresh P2，原v1局部恢复不加门；同closing成功观察仅消费一次native close，失败不得回退再assess。旧控制由本次核过的captured真实producer v2完整原件做纯责任传递分类，默认空仍拒，不推导祖代角色或替代物理证明。

多代非空P1、原W控制及实际固定来源链仅在受控组件验证；新增五份生命周期行为回归必须随最终两OS新包pyc实跑。129原红、OLD03默认拒绝及开发中源码变化批次保留，最终同源真实行为与发包尚未通过；详见[生命周期合同](../../design/GATEWAY_ROLE_LIFECYCLE_CLOSURE.md)。

## 2026-10-17 F3 最终写入闭包已整合（待统一验收）

USER/SOUL沿原人格库、配额、版本CAS和恢复顺序，仅C本地写叶消费当前原source.perform；默认False原调用形状与120项默认AST保持。105独立复核发现的两个FD清理出口会盖掉失源错误，108已修且109独立1409项、原同字节两反例及112无源码origin夹具通过；固定close只尝试一次，必要FD释放不授予补偿写入。三个原调用方同bool透传，不保存source或增加异常状态。

最后接通原冷C记忆候选dispatcher：与原factory共用同一command对象，七动作共用原真人seal、source、完整raw CAS和回执；原ExitStack覆盖耐久completed和单次事件发布，退出后才归还同holder借用和global scope。103独立158项及真实HTTP寿命/未知/重放复核通过；Count0、原父未知收口、跨owner和群actor权限不变。冷search/remember、候选确认与人格写叶现已在候选树接齐，不再以旧not-ready回执充数。

固定后台启动入口同时已恢复并支持同包.py/.pyc。当前仍未提交、部署或发包；最终focused、全仓、严格gate、双平台同源包及真实任务结果另记，不能从切片数字外推。公开启动仍保持默认Count0，正count沿原内部验收入口，未新增用户配置或扩大网络/权限。详见[冷记忆闭包](../../design/COORDINATOR_CLIENT_MEMORY_CLOSURE.md)与[人格IO合同](../../design/PERSONA_COORDINATOR_IO.md)。

## 2026-10-17 固定后台入口已合候选（发行待验）

补回固定来源的两个executor/native host bootstrap，原main完整AST、FD、身份校验及失败退出125不变；两个launcher沿既有Landlock的固定字面模块find_spec.origin定位同包.py/.pyc，native只提取纯argv函数，Count0先于发现及进程效果。没有任意模块参数或源码备用入口。

来源闭包原5参数断言绑定实际agent_py_agent包根，保留隔离home与原身份检查。Astra110独立144项及7项只读边界通过，上一版发行Python仅用于临时只读.pyc发现/125解析检查；这些不代真正后台业务验收。旧缺入口、独立bytecode路径和包外QA失败分别保留。最终同源新包还须实跑后台、停止和控制；本机服务尚未切换，详见[集成设计](../../design/SEVEN_FEATURE_INTEGRATION.md)。

2026-10-17：coordinator_memory_candidates只组合同holder原领域与活source，memory_preview_transaction只消费原双T/rawCAS；真人seal由原factory ExitStack保至父收口，原shared services保持默认host三实参，C仅加实际domain引用作惰性构造。

## 2026-10-17 冷记忆C2与holder借用修复已合候选

根83按精确前像合61组件及76修复：server唯一有界owner holder、原source固定client模式、严格访问snapshot成功后清理。Astra74实证的构造发布/借用登记竞态，由原condition内先预留borrower、同finally归还解决；Astra82独立339项与5项退出边界通过，旧同字节反例1红转1绿。原默认Count0、recent、管理写源不变；holder不保存请求/source/actor，不代其它用户flush。J3装配及候选管理尚未全部接通，search/remember当前仍旧未就绪回执，不宣称F3完成。

根80将J1/J2合当前工作树后403项通过（0F/E/skip、7.542秒，完整输入不变）。1839原组合中的一次审批SQLite锁竞争仍保留定位记录；此处不称最终组合或发布已验收。

## 2026-10-17 冷记忆J1六写叶已合候选

Astra72独立189项与两项实际SQLite回滚边界通过后，根78按精确前像合候选/quota/policy锁、原候选/operations单次raw写及原账本脱敏六路径；没有重套67或覆盖其它网关变更。默认136函数AST已独核，C只保IO策略bool并消费原当前scope。扫描/序列化/embedding仍在Root外，formal→index→mark→condense与原partial保持，完整raw CAS和O(N)本地事务不称恒短。后继J2、JSONL/builder和HTTP仍待闭合，不能据切片绿称整项可用。详见[写叶合同](../../design/MEMORY_J1_WRITE_PORTS.md)。

根70组合1839项中1838通过、1项审批并发SQLite锁竞争失败，已保留原账和测试结果，正在定位，尚未提交、发布或部署。C2另有独立复核发现的holder借用预留竞态，修复另片进行。

## 2026-10-17 群配置锁出生末门修复70（候选）

记忆接线核对发现原assistant.configure虽不查额外群监控授权，仍会取得原tool_policy文件锁；冷规则入口此前未给锁文件出生传当前资源写门。现仅给原group_capability_guard增加默认None的birth_commit，默认调用形状与身份/群监控语义保持；实际冷规则使用已绑定本人owner_home的原writer partial。FD创建/chmod在原owner P2/Root短门，线程/OS锁等待在Root外，不把整业务包Root。

旧A43实际HTTP两用例复现2失败，修后2项通过，核实际policy锁inode对应FD、出生持准确群owner P2、flock门外，以及出生前拒绝不打开锁、不completed、不重放。中间首次裸writer遗漏owner_home keyword的TypeError已保留，准确partial后通过，非放宽权限。统一原群/规则/存储组合及非作者复核另记；F3尚未发行。

## 2026-10-17 冷C规则管理A43已合候选，记忆链仍待闭合

A43经过Astra63独立189项及额外5项边界通过，按函数hunk合当前F，保D33/C1与当前main功能；本地、普通飞书与群规则查看/预览/准确nonce确认、重放、显式管理员target分别沿原actor/target P2。领域原执行拒绝/运输未结不再被消费未知回执洗成completed；普通IO partial仍保原事实。原事件在completed耐久后由当前server单发。旧红保留，根组合仍待本次实跑，不代最终发行。

原LocalControlCoordinatorUnavailable及OwnerManagementIngressUnavailable仅将类定义搬到common/owner_write_errors.py，Gateway公开导入保持同class；原AST/基类/构造/错误属性不变，不增加slot/码/授权。__module__自然变化已记录，3个fresh进程导入顺序通过。底层领域可依赖common真实类型传播，禁止反向依赖Gateway或按异常文字判定。记忆C2/C3仍由独占副本实施，尚未就绪、未发布/部署。详见[冷C合同](../../design/COORDINATOR_COLD_REQUEST_PUMP.md)。

## 片A共享纯叶

`gateway_parts/owner_resources.py`只计算原owner的home/config/paths并保留foreign overrides清空；`private_interaction_transaction._owner_resource_configuration`委托该唯一算法。配置与路径不是权限，不构造Store/Agent/HCM/线程。真正C末writer和HTTP接线不属于本次提取。

## 2026-10-17 默认配置路径与内部快照

`agent/common/config_paths.py::default_config_path` 持有实际默认路径选择：调用时读取并strip `MY_AGENT_CONFIG`，非空只expanduser，空值回随包YAML；不提前resolve相对路径、不读配置、不创建状态。`cli/bootstrap.py`和`gateway_parts/multiprocess_worker.py`直接引用同一实现，前者保轻启动，后者不反向依赖CLI；显式参数与原freeze_worker_bootstrap先后不变。`AgentConfig.host_home_snapshot`以已有host_only元数据排除参数中心，来源白名单继续拒绝YAML注入，dataclass replace/deepcopy继续保同源快照。

## 2026-10-17 冷C普通控制运输

`coordinator_control_transport.py`只持实际HTTP work、原upper/lower/control/runtime/lease、认证输入与本次pin/lifetime；没有perform(callback)。`control_operation_service.prepare_coordinator_control_operation`受精确类型限制，只try原op锁，复用原builder/codec，既存同ID全状态不重选/重发。`multiprocess_control_forward`共用唯一纯route builder；最后controller→lease→Root内用原JSON try锁核完整raw字节并一次发布。`multiprocess_control_target`显式config/home叶子只读已有canonical Store；`execution_target`仅可选blocking/deadline透传原foreground reader，claim/thread/task原读取不取写锁。默认调用仍原算法与形状。

## 2026-10-17 F3当前依赖方向

- `http_input_receipt.handle_coordinator_input`只接原七个显式输入字段；`CoordinatorInputReceiptSource.prepare`接唯一GatewayInputPreparation，固定commit仍在原真实source内。
- `conversation/guidance_injection.py`保存原已注入ID实际读写；`conversation/input_resource_retry.py`保存固定probe/drain/finish及同次资源预算。runtime和Gateway直接引用，不以转发facade隐藏反向依赖。
- `common/runner_thread_origin.py`提供原native出处的唯一实现；Gateway观察后仍在原T核当前完整claim，不能运行旧Context或由出处授恢复/释放权限。
- `conversation/input_dependencies.input_dependency_owner_resources`真实组装原quota、child loader、existing-only repo；`private_interaction_transaction`只传原owner/Store/路径与逐次commit并冻结返回资源，不再跨层导入子代理持久服务。

## 2026-10-16 F6/F7 组合接缝

- request_context._gateway_compact_model_surface 由原 history_projection 冻结同源历史，保留 F4 learning_source；compact_request_recovery 在解绑前接线，不改变原取消、reserve 或提交。
- agent_core.compact_transcript_prefix 只验证连续覆盖与保护事实；compact_provider_surface 同时保留 F5 self_map 资格和 F6 内存历史载体，不查询目录或签发权限。
- compact._summarize 的 typed 本地容量分路复用原来源/媒体/分段与单一 checkpoint；compact_request_budget 负责完整冻结请求预检与空摘要有界恢复。
- context_usage.ContextUsageBinding 只在真实生成准备或调用账本自行估算入口捕获，model.context_pressure 的 typed snapshot 只携带它；call_runtime 发布时沿原 store_usage 双版本 CAS 保存，缺失绑定只弃持久遥测。
- F7 直接沿原 cache_layout、message_adapter、model_call_ledger/model_metrics 与 F2 请求作用域验证，不加缓存或权威清单。
## 2026-10-16 F4/F5 控制与目录接缝

- `http_handlers._handle_persistent_control_operation` 使用原认证结果包裹 AGENTS/Memory 活 seal，保留原请求/进度读口；`control_operation_service` 先持 C 锁写 executing，只首次绑定当前 seal，completed/terminal_unknown 仍走原对账。
- `agents_control_service` 沿原 owner/HostActor 组合规则来源服务；`memory_candidate_control` 只解析显式 candidates，复用原 owner agent、会话与当前群租约，不注册模型写工具。`memory_candidate_review` 的 nonce 就是原预览 receipt，无第二审批账；严格 no-follow 有界取回，非阻塞 preview 锁避免互等。
- `command_catalog` 同源声明 `/memory candidates` 与 `/agents`，普通/群 `/help` 准确可见；裸 memory 查询只保留终端原 handler。`cli/chat_parts/control_runtime` 序列化与 direct/Gateway 使用同一结构命令，不把确认文本送给模型执行。
- `conversation/learning_source` 经既有 ingress/request/worker/background/scheduler 与子线程持久归档传递，媒体、owner 与 actor 字段保持原权威；`pty_process_lifecycle` 复用原资源退役回执，不允许 unknown 退役后发布新来源。
- F5 装配在 `agent_core/self_map_bootstrap`；`tooling/self_map_registry/tool/display/availability` 仅读领域贡献，`conversation/self_map_work/context` 只读绑定工作/上下文。队列缺少 owner 公共读口就未知，不读全局记录。权限仍来自原执行快照和公开 self_context，不归 Gateway 地图管理。

2026-10-16 F2复用backends/request_scope的有界owner队列与lease，Gateway流只投影白名单阶段/计数，不保存请求正文或另建状态源。配置贯通AgentConfig/YAML/BackendOptions，部署边界禁止模型改额度；与F1 SQLite/增量进度顺序组合。

## 2026-10-16 减负读写入口

- `gateway_parts/progress_reader.py` 只缓存每文件最多1024锚点的行号→字节位置，全进程64文件LRU，原chunk仍唯一正文；http_handlers 只在原身份核验后调用并沿 main 白名单投影。
- `gateway_parts/io.update_json_file_atomic` 与 `common/json_io.serialize_private_json_no_newline` 共用精确序列化；force_write 只供显式需要写动作信号的调用点，不能按Python对象相等吞掉持久化。
- recovery 原 terminal_cursor 承载目录观察、追平和整轮欠账，不授予任务终态；gateway_loops 首轮强制扫描，日常派发/取消/输入恢复仍走原入口。
- `io/sqlite_scope`/`sqlite_lease`/`sqlite_connection`/`sqlite_schema` 分别管理有界生命周期、借用失效、游标回收和纯schema声明摘要；schema摘要不缓存数据库或owner授权结论。

2026-10-15 `.12`监控成功回执：原policy guard退出后复用creator_display_rows补create/mutation的自有JSON.job展示；只替换output、保creator/effect/错误，姓名网络在锁外，list/get/metadata_only不重做。真实`.11`列表及原账正确、裸成功回执占位的证据保留，补丁1664项联合回归通过。

2026-10-15 group_authorization/control保留原tool_policy与人工grantor；protocol/feishu_mentions仅将准确平台目标提及规范成member:ID。feishu_provider_facts共用完整成员分页，authority与显示快照形状分开；scheduler/creator_access只补显示、不授予代删。诊断固定字段到显式控制回执，无秘密或第二状态源。

2026-10-15 图片输入接线：adapter/inbound_images.py负责本次图片预算与no-follow导入，conversation/input_media_images.py核真实格式/解码；manager/ingress仍是唯一准备和冻结状态机。原request_execution及HostMessageContext传递当前输入，model_control_cards沿原档案服务读写input_modalities，不建第二模型或图片权威。见[图片合同](../../design/FEISHU_NATIVE_IMAGES.md)。

2026-10-15 委派监控来源规范化（源码实施、待统一验收）：scheduler create继续以当前工作线程核HostActor，job来源复用原ExecutionOrigin指向聊天；计划执行与通知不改owner/topic/creator。可证同源旧job保持历史，只有未领取queued run可在原prepare上下文CAS中规范来源并记录原work/plan证明；暂停/取消/终态不复活。原strict来源门保留，不增加队列或投递旁路，见[执行策略](../../design/SCHEDULER_EXECUTION_POLICIES.md)。

2026-10-15 创建者姓名数据流：`adapter/feishu_provider_facts._group_authority_snapshot`只投影原完整open_id成员的可选姓名；`user_space/group_authorization_context.current_group_authority`先核provider/chat，再best-effort调用原`identity_store.remember_provider_display_names`。原索引非阻塞锁内保留字节前缀、关联及扩展字段，只追加变化展示快照；无名字不读、未变化不写，缺记录仅默认user投影。`scheduler/creator_access.creator_display_rows`继续读该唯一索引，名字不进入权限、owner路由或actor核验，既有关联解析语义保持；不增contact请求或另一身份库，见[群治理](../../design/IM_GROUP_GOVERNANCE.md#创建者姓名展示2026-10-15源码已修复待新版验收)。

2026-10-15 逻辑会话与运输地址分离：原/model来源保留完整topic，binding_delivery_target仅在可信group事实下解析basechat；私聊表单恢复原签名thread对应唯一绑定。原群授权和最终配置写门不复用展示名或模型metadata。协议地址解析和真实边界见[群治理](../../design/IM_GROUP_GOVERNANCE.md)。

2026-10-15 输入依赖收尾：response_renderer 只对已认证的 input_dependency / TASK_INPUT_CANCELLED、TASK_INPUT_SUPERSEDED 退休当前表达；原 needs_user_input 和原 Wake 待消费仍走既有等待合同。工具归档、零工具自然表达、原输入复读与 RuntimeDB attempt CAS 各守原模块边界，不能把静默控制别名为 user_stop。见[入口与收尾交接](../../tasks/IM_CREDENTIAL_LIVE_ENTRY_HANDOFF.md)。

2026-10-14 结构：`feishu_oauth_service.py` 只验证原交互MAC、准确owner/actor及依赖后兑换本人凭据；`http_routes.py`仍是唯一路由表。`permission_bridge/stream_approval`处理有期限的确认结果，不建立第二个权限源；`status_projection`读取原self_context事实。输入等待的到期/恢复使用原runtime wake_queue。

2026-10-13 宿主主体修复：原 GatewayConversationContext.scope 在入口产生专有 actor 字段，conversation/host_actor 校验准确 owner/thread/root 来源；ScheduleTool、执行线程冻结和私人审批复用，子孙只继承父宿主事实。模型 raw attributes 与最新群绑定不能成为认证主体；同群创建人拒绝与本 owner 编号不存在分别表达。

2026-10-13 当前安全入口：原 G2b 强制与客户端 G1 读取始终生效，迁移开关及空头降级删除；原 route.access_tier 在处理 body 前校验 credential/admin，公开与插件令牌档独立。安全 HTTP、日志、附件冻结和 Session 目标复核见 [安全说明](../../design/IM_SECURITY_AUDIT_20261013.md)。本文此前开关/迁移档记录保留为历史，不能作为当前操作指引。


2026-10-13 入站重投和回执修复：feishu/WS 沿原 seen 与 GatewayIngressStore 区分已受理、稳定不触发和暂不可验证；reaction 不作为请求是否进入的依据。显式后台公开完成只沿原 AgentRunResult 与 channel_delivery 冻结/重投，不增加另一个消息账本；通知策略依原 job/run 保存。

2026-10-13 离线发行服务控制：scripts/private_release/installer.py 从原 configured_home_root → owner resolver → runtime_paths_for_agent 获得 GatewayPaths；安装器的 HOME、cwd 和外部 MY_AGENT_HOME 不能另造服务地址。原 adapter 心跳保留 requested_channel，旧发行仅按 channels[].name 的精确注册快照迁移，不从日志或自然语言猜通道。

2026-10-13：R20 原资源策略/云工具与 R21 入站冻结 owner、H2 服务队列和 chat_id 发送实施中，见 [设计](../../design/HOST_CLOUD_RESOURCE_ACCESS.md)。管理员私人 IM 可 `/sessions control <thread_id> /approve <密码>` 或 `/deny` 决定本人原 TUI pending；原审批账及 waiter 不变，嵌套密码在入站/控制/TUI 历史均遮蔽，普通用户/群不能跨接管理员 TUI。

# Gateway Structure

事件采样/投递开始裁决使用 `scheduler/event_effects.py` 的原job有界租约，经 `effect_scope.py` 接原模型、后台最终/冻结重投及显式消息入口；控制与begin在原store锁内排序，锁不跨慢I/O。原run/history及Delivery仍为结果权威，普通前台任务不写scheduler；已准入在途与尚未开始分开显示。

2026-10-15：group_authorization_control只接受认证人工slash，原HostActor与provider当前事实组合原策略锁；配置仓库最终写入口消费同调用活租约。channel_observations在原route表注册credential档且处理器再次核宿主凭据，bot不带真人user_id；Ingress类型与原scheduler event_source store/run维持唯一事实源，原generation阻断退休执行/投递。见[群治理合同](../../design/IM_GROUP_GOVERNANCE.md)。

引用附件沿 `adapter/manager._ChannelIngressCoordinator.prepare_payload` → `feishu_quoted_media` 精确父证明 → 原 `_download_inbound_media_refs`。FeishuAdapter 只增加单条 GET，CLI 接线原 feishu_quoted_media_enabled；parent.sender/text 不搬到当前 IncomingMessage。逐资源 source ID 只来自本次证明，当前 media 任意 source 字段不能选择另一消息；路径始终由当前 `/ask` owner resolver 和原私有写入口生成。失败结构与供应商边界见 [设计](../../design/FEISHU_QUOTED_MEDIA.md)。

2026-10-13 新接线：schedule_control 为原 job/run 的用户视图，按原 creator 和 admin 绑定查询，冷群仅元数据读取、实际修改加载原 owner Agent；scheduler/rules、monitor_state、tool_work 只扩展原仓库和执行器。task_credentials 属于原 H2 私密交互，private_interaction_service 沿 MAC/actor/锁/实际卡身份接收输入；web_fetch 只在准确 origin 注入。restart_service 的 stop_for_update 复用原排空身份，Gateway CLI 区分停止与重启。adapter/manager 的入站附件使用原 request_worker owner resolver，共用 conversation/input_media 目录合同。

私人控制复用 `delivery/control_cards` 的能力/目标前检与 native 回执、`adapter/private_controls` 的已验证 SDK actor 和原 G1 凭据。Gateway 在加载签名 owner 前核对 MAC/actor/expiry/密码与当前管理员绑定，最终调用 `conversation/im_tool_approval` 写原 pending；没有另一审批队列。新私人控制入口不沿 G2a 无凭据回环兼容放行，普通接口仍保留原协议。签名本身不是用户批准。

2026-10-13 命令/进度接线：`adapter/feishu_mentions` 与 `protocol.feishu_to_incoming` 共用可信 bot 提及规范化；`command_catalog.CommandAccessContext`/原声明被 TUI 帮助和 Gateway 控制共用。`settings.AgentConfig.im_stream_preview_max_chars` 经 request_execution/BufferedChunkStreamWriter 的结构字段，沿 http_handlers 和 GatewayProgressBatch 下发；原 progress_draft 在 dispatch 冻结之前裁短，重放和最终投递保持原正文。R04、调度查询/控制和 IM 审批仍待实施，见 [记录](../../tasks/IM_MONITOR_PERMISSIONS_IMPLEMENTATION.md)。

2026-10-12 私聊首设门：飞书 WS/webhook 共享入站必须先设置个人密码；未设/锁定消息进入原有界队列，设置或解锁成功按准确用户续送。认证只读原服务结构化 ok，卡片颜色不能授权；初始化/状态/提示失败不放行。原主动告警出站不受个人锁影响，不更新用户活跃。

2026-10-12 发布依赖边界：Gateway 的 IM 路由调用 `conversation/session_task_dispatch.py` 的原耐久派发流程；模型派活工具也调用同一入口，原身份/链深/配额/正文/wake 不改。状态展示调用 `conversation/im_task_status.py`，由会话领域读取原子代理终态集合；Gateway 不导入 agent_core 工具或 subagents。发行 AST 边界测试曾实际发现两个新依赖，修复不增加豁免或动态导入。派活/消息测试现在共用完整生产 worker 收尾与正式 BackgroundRunRequest，原停止授权与消息消费断言保留。

L/T/IM 整合：`scheduler/execution_policy.py` 共用 IM 放置和显式策略规范；`scheduler/execution.py::_origin_bindings` 只桥接 canonical 计划来源。无第二个 scheduler 队列/安装账，来源模型与执行线程分开。见 [整合记录](../../tasks/L_T_IM_INTEGRATION_HANDOFF.md)。

新增 `im_dispatch_policy.py`（受理快照）、`im_task_routing.py`（结构化选择与原任务派发）、`delegation_control.py`（显式当天命令）；执行策略存在原 ThreadStore，偏好存在 owner config/im_preferences.json，均不复制任务状态。`status_projection.py` 补后台任务与当天偏好。

## 插话生命周期与精确结算

input_delivery_service._reconcile_bound_input 复用 guidance 回执的目标类型/编号，按 Gateway T、guidance M、task 锁顺序复核后结算，再释放目标锁进入入口对账。GuidanceRecovery.settle_turn_locked 接收原 TurnEndSettlement 的可选精确 target；调用方须已持 guidance 回合锁。请求终态和持久任务终态分开，不新增第二份绑定账本。

## 实际执行与原回执

execution_target 只投影原 claim、原 request write-ahead 绑定和 task link；后台 core 经 claim_execution_binding CAS 发布 run/attempt，控制服务在 T→M→task→claim 原锁边界复核。notices 只返回身份字段，TUI job/活动卡只负责观察与显示。普通输入 outbox v3 用显式 sequence，控制回执摘要 v4 覆盖 expected_execution；旧版本走明确读取/迁移。后台异常仅释放已退出精确 attempt 的 reserved，不重放 submitted 未知。
长任务 L 线（2026-10-10，候选待复审）：请求边界切模、Goal 来源/CAS/进度、纯元数据、S1–S3 与 T 固定快照已实现；真实目录、子代理来源及等待最终投递缺陷已修。组合 1190 项、增量回归及严格 gate 通过，最终子代理原生 TUI 正确交付 12/686。固定同版 M2.7/200K/90% 长测自然运行 6 小时 00 分 27 秒，续接通过；公开 600/600、保留 1197/1200，单测和 README 仍失败。完成回执、交付缺口及 T/S11 待办见 [交接](../../tasks/LONG_TASK_RUNTIME_HANDOFF.md)；未推送或发布生产。

## 长任务诊断元数据边界（2026-10-10）

`conversation/models.ThreadGoal.public_dict(metadata_only=True)` 是 Goal 的白名单展示入口；`goal_tools.GetGoalTool` 在绑定、歧义列表和读取错误分支保留此边界。`scheduler/tool` 的 job/run 白名单先排除自由文本再输出，查询不会写入；元数据模式仅接受 list/get/history/status。名字、目标、提示词、回复预览、skill 名称及原始异常均不进入此模式，执行和交付状态分别保留。完整计划见 `docs/design/LONG_TASK_RUNTIME_REVIEW.md`。

## 空回复只读诊断（wsempty4，2026-10-09）

- Responses最终payload/原始output→request-local模型诊断→原工具循环计数→AgentRunResult；原request_history抛错点读取canonical compact_updated_at，缺证据None。
- UserReplyUnavailableError只携带白名单诊断；gateway_provider_error_projection→原request_execution失败response→worker既有response/terminal_response落账。无额外模型调用，不进入模型输入或用户正文。

## 探测用途传递（wsempty2，2026-10-09）

- `ProviderRequestOptions.is_probe` → `_OpenAIGenerateRequest.is_probe` → Responses 空输出分类；默认业务 false，探测入口 true，请求局部且不进入供应商 payload。
- `http._probe_tool_capability_uncached`/`vision_capability.probe_vision_capability` 仍独占阴性/不确定、nonce/颜色阳性、重试缓存和失败传播；旧视觉后端按既有 typed-options 能力位保留调用形态。

## Responses 空输出边界（wsempty，2026-10-09）

- `backends.responses._checked_response_fields`：完整纯空工具响应转 MODEL_EMPTY_RESPONSE；原生 reasoning/compaction 与原失败原因不改。
- `_tool_loop_service._model_turn_or_retry`：沿原一次空响应恢复保留真实历史，持续空上抛；WS 瞬断仍沿原 TransientError 路由。
- channel 不区分 final/commentary，非空 commentary 仍交付正文；聚合用量不是末次条目证据，线上效果未验证。

## 会话方法沿用命令（w1 第 2 步，2026-10-08）

- `conversation/control_commands._skills_using_command` 与 `command_catalog` 共同声明 `/skills using` / `remove`，保留名字大小写；TUI 沿原 `_command_text` 往返，IM 同一控制入口。
- `gateway_parts/skill_control_service._execute_using_control`：同 learned 的 owner 裁决和配置位置，通过 `owner_conversation_store` 查 scope 的原线程绑定；不从文本或 metadata 猜线程，不读取方法正文。
- `capability/method_carry.render_conversation_methods` / `remove_conversation_method` 是唯一账本读写处，删除在原 `threads.update_atomic` 锁内精确匹配名字或 stable_id；重名拒绝，授权/安装/pins 不变。
- 开关 `conversation_method_carry_enabled` 由管理员设置、现读；关闭时两条命令只回关闭提示。联测 `test_conversation_method_commands.py`，真实渠道待部署复核。

## 能力包命令 /plugins#（learnpack 第 4 步，2026-10-06，3a）

- `gateway_parts/plugin_command_service._action_name`：拒绝日志的子命令名，能力包入口（`plugin_namespace(...).kind == "pack"`）记 `pack`，插件业务调用仍记 `plugin_call`；只看结构化命名空间，不回显原文。
- IM 侧没有新增分支：`/plugins#` 文本经 `parse_conversation_control` 认作 `plugins` 命令，与 `/plugins` 同一 `_scope_management` 管理服务执行。

## 锁失败语义补钉（obsfix34c，2026-10-05，worker/obsfix34c；待初审）

- `agent/gateway_parts/io.py`：`GatewayJsonReadReport` 新增 `lock_busy` 字段；`read_json_file_report` 在 catch-all 前单独识别 `BlockingIOError`/`InterruptedError`（锁忙保留可重试语义，load_error 仍带诊断）。
- `agent/gateway_parts/input_delivery_service.py`：新增 `_raise_for_input_read_report`（锁忙→BlockingIOError；其余 load_error→DataCorruptionError），receipt 读取/已有请求/turn 索引四处共用。

## IM 插件命令 scope 投影（opp-final-fix2，2026-10-05，3a）

- `gateway_parts/plugin_command_service.execute_plugin_control`：只对 dataclass 形态的 scope 用 `replace` 补 `event_hub`；其它形态原样交给 `_scope_management`。此前 `replace(None)` 抛 TypeError，被兜底吞成 `OUTCOME_UNKNOWN`，管理员看到“未能确认插件请求结果”而不是真实回执。

## 管理员完整结果附续跑关联投影（contref，2026-10-05，ds9 实现、3a 审查收尾；随 17p 集成）

- `agent/gateway_parts/http_handlers.py`：`_send_archived_terminal_result(handler, paths, access, *, repair_response_projection=False, agent=None)`——管理员分支在 `terminal_response` 上追加 `continuation` 键（`_continuation_result_projection` → `conversation/continuation_refs.read_continuation_projection`）；公开分支保持 `_public_result` 白名单过滤，`handle_result` 两处调用点传 `agent=server.agent`。
- 投影只读任务档案的 `continuation_refs`（结构化指向：turn/message id、字符数、时间、交付原因），不复制正文；无关联或读取失败时无该键。

- 返回体拼装在 `http_handlers._archived_result_body(server, access, terminal_response)`：管理员分支附 `continuation`，公开分支走 `_public_result`；`_send_archived_terminal_result` 收 `server`（取 paths 与 agent）。

## Adapter dispatch 状态（slp5，2026-10-05；已实现，待初审）

## 请求锁 sidecar 周期安全清理（obsfix34 问题3，2026-10-05，worker/obsfix34；待非作者初审）

- `agent/gateway_parts/io.py`：新增 `cleanup_orphan_lock_files(directory)`（清扫一个目录的孤儿 `<name>.lock`）、`_cleanup_one_orphan_lock`（单文件三判据早返回）、`_remove_orphan_lock_file`（非阻塞试锁后删名）与 `gateway_lock_sidecar_dirs(paths)`（inbox/processing/done/failed/terminal/responses/turn_transitions 清单）；常数 `_ORPHAN_LOCK_MIN_AGE_SECONDS=24h`。
- `cli/gateway_loops.py`：`_RequestDispatcher.tick` 新增 `_LOCK_SIDECAR_CLEANUP_SITE` 段（`_LOCK_SIDECAR_CLEANUP_INTERVAL_SECONDS=1h`），`_cleanup_lock_sidecars_once` 遍历上述目录调清理；失败走段退避、不拖垮派发。

## 逻辑引用编号误当写路径守卫（artrefguard，2026-10-05，worker/artrefguard；待初审）

- `agent/common/logical_reference_ids.py`：逻辑引用前缀（gwreq-/run-/subagent- + call_）的唯一共享常量与形态判定；`gateway_parts/io.new_gateway_request_id`、`agent_core/runtime/run_params.py`、`agent_core/_finalization_service.py` 的生成点引用同一常量。
- 文件写工具统一入口 `FileSystemTool.resolve_write_path`（write_file/apply_patch/edit_file 共用）先过 `logical_reference_write_path_error`：相对路径命中即 `ARTIFACT_REF_AS_WRITE_PATH` 拒绝、零落盘；绝对路径与 blobs/tool_outputs 重定向保持原样。

`adapter/delivery.py` 的标记与 claim 共存在原 pending，记录 owner/process、epoch、message_sequence/key、SHA256、首次开始时间和下一游标；终态仍写原 sent。claim 不把 expiry 当死亡，外发前 CAS 写意图，恢复先查询或核渠道去重窗口，不可确认收 unknown。进度游标与 final 回执分别消费身份，不增加平行存储；`_terminal_claim_receipt` 只装配原回执，`_dispatch_auth_denial` 沿同一发送栅栏，不建影子链路。当前离线回归、三变异及门禁已补齐，真实渠道/Gateway 未验证；详见 TESTS。

## SLP-4B stale-waiting closeout 流程（slp4b，2026-10-05；已实现，待审）

- 入口仍是 `scheduler/service.py::reconcile_waiting_run` → `scheduler/active_run_closeout.py::settle_stale_waiting`；本片没有新增 executor/恢复状态源。
- settle 先比较同进程墙钟/单调钟样本，检测到超过 60 秒的暂停差值时重置两次缺失确认（样本与重置同锁）；没有前样本时不推断暂停。
- 再读精确 TaskLink：foreground 选共享 claim lane，结构化 `cancellation_scope == "detached"` 时选 `detached_task_claim_scope_id(thread_id, task_id)`；其它未知/错误保持 waiting。
- ClaimStore 返回记录先核对 thread、scope、task、claim_id；身份不完整不因 terminal label 结算。目标 running claim 只在 `process_identity_is_live(owner_process) is False` 才被认作死亡；True、None、异常均等待。合法空 claim 按原读取合同代表无当前 claim。
- 执行者判定通过后，继续原 follow-up 重读、两次缺失确认、unreadable 六倍宽限、active→blocked CAS 与 waiting-run finish CAS。
- 聚焦覆盖与基线 fixture 失败见 `TESTS.md` 的 SLP-4B 条目；真实 Gateway 与生产恢复链未验证。

## 插件事件 thread_ref 统一（tref2/tref2b，2026-10-05，worker/tref2b；待非作者初审）

- `agent/gateway_parts/event_points.py`：Gateway 侧四事件的 `thread_ref` 来源统一——`turn_started` 接收调用方解析的会话线程，`prompt_submitted` 在提交时点解析线程（与执行路径同一预检入口；非空）+ `channel_conversation_ref` 有值，`command_executed` 用回执 `conversation_thread_id`；`gateway_event_context` 透传渠道会话号。
- `agent/gateway_parts/request_execution.py`：`_gateway_turn_thread_id` 在 `_handle_gateway_request` 里做一次只读 preflight（与执行路径同一解析入口）供 `turn_started`/`turn_ended` 使用。
- `agent/gateway_parts/control_operation_service.py`：回执新增 `conversation_thread_id`，新执行路径写盘前解析一次（`_with_control_conversation_thread` / `_control_operation_thread_id` / `_control_operation_agent`）。
- tref3：`gateway_event_context` 在开关开启后统一拒绝未解析会话线程并记固定原因 `PLUGIN_EVENT_THREAD_UNRESOLVED`；`restart_resume` 与 `provider_transient_resume` 的回合结束事件都标记为 `interrupted`。

## 启动指纹三态比较（starttime3 3a 终审修复，2026-10-05）

- `common/heartbeat.start_time_relation` 是启动指纹比较的唯一三态实现；`start_time_matches` 是它的布尔投影，`scheduler/repository._runner_liveness` 只在 different 时判死，格式不可比（数字 vs macOS lstart）、空串、坏值都按不可核验处理。

## 授权头凭据清洗（rejectdiag4，2026-10-05）

- `common/log_redaction._redact_authorization_values` 是授权头清洗的唯一入口（`redact_sensitive_text` 调用）：`_AUTHORIZATION_KEY_RE` 定位键，`_authorization_value_end` 按结构字符定值边界（上限为下一个授权键），`_mask_authorization_value` 保留方案名、其后过 `_mask_secret_value`。
- `backends/gateway_helpers._dump_provider_rejection` 落盘前用 `_dump_header_value` 与 `redact_sensitive_text` 清洗头和正文（正文扫描窗口 `_DUMP_SCAN_CHARS`）。

## 供应商拒绝诊断收尾（rejectdiag2，2026-10-05，基于 `54b48b625`；待非作者初审）

- `agent/backends/rejection_diagnostics.py`：`body_excerpt` 先过统一凭据清洗（`sanitize_credentials`）再折叠截断；`rejection_headers` 加条数/总量双上限并返回截断标记，诊断带 `headers_truncated`；固定名单优先于 `x-ratelimit-*`。
- `agent/common/log_redaction.py`：凭据词表补 `cookie`（HTTP 凭据头）。
- `agent/gateway_parts/request_errors.py`：新增 `provider_rejection_user_notice`——失败提示（user_error）追加"原因码 + 请求编号类字段 + 已清洗的服务端说明"；投影函数键集合不变。
- `agent/gateway_parts/request_execution.py`：失败分支 `error` 过同一清洗、`user_error` 在投影合流后追加展示摘要。
- 详见 `02-progress.md` 同名节与 `TESTS.md`。

## 供应商拒绝诊断（rejectdiag，2026-10-05，基于 17l 头 `6145136a8`；待终审）

- `agent/backends/rejection_diagnostics.py`（新）：拒绝诊断唯一构造点——白名单响应头、`rejection_cause_code`（429→rate_limited / 402→quota / 401→auth / 403→forbidden_unknown）、正文摘要（去控制字符、200 字）；`public_rejection_diagnostic` 是投影/持久化共用清洗。
- `agent/backends/gateway_helpers.py`：`_runtime_http_error` 各分支携带 `rejection_diagnostic`；`agent/backends/errors.py`：`ProviderTransientError` 支持可选 `details`。
- `agent/gateway_parts/request_errors.py`：`gateway_provider_error_projection` 对拒绝族追加 `cause_code`+诊断、对瞬时族只追加诊断（不改 user_error 与恢复语义）。
- 详见 `02-progress.md` 同名节与 `TESTS.md`。

## G2b 客户端收尾小修（g2bfix4，2026-10-05，基于 g2bfix3 头 `51b3efb20`；待终审）

- `agent/gateway_parts/http_handlers.py`：`_can_read_finished_request` 由 bool 改三态枚举 `_FinishedRequestAccess`（ALLOWED / NOT_FOUND / DENIED）；`handle_progress` 未找到回 404、无权限保持 403，两者都经 `_denial_body` 补缺凭据码；`_all_user_access` 分支不变。与 `/result`、`/input-status` 的"记录不存在 404 / 别人 403"口径统一。
- `agent/adapter/delivery.py`：`_run` 显式放行 `InterruptedError`/`BlockingIOError`（OSError 子类，项目约定的中断信号），BaseException 穿过兜底；新增 `_log_loop_error` 按 60 秒窗口对同一异常限频。
- 详见 `02-progress.md` 同名节与 `TESTS.md`。

## jb6联合观察点（2026-10-04）

从jb5迁入的 `test_plugin_m1_joint_e2e` 保留原样stdio/B3/B2/展示，手工processing不代自动worker。`test_plugin_m1_joint_tool_gate` 要求本17j的reviewer必备字段，用同一池各插件独立激活核目标观察/审批/归档/info。两ask空决定用专用strict xfail等待worker/b5fix9b；本线不带工具轮或其他产品修改，不新建writer。安装/启用/B7/生产入口未验。

## 插件有限读路径链与 cwd（rdfloor2，2026-10-05，已实现，待外部复验）

- 仍由既有 plugin spec 接入唯一 AttemptExecutionSandbox；attempt/sandbox.py 统一投影根一级读取及链节点精确元数据，不新造插件专用执行器或配置。
- Linux 映射只恢复授权入口，不挂父目录；两种 macOS 读模式共用 40 次解引用上限。allowlisted_directory 从插件移到 tooling 唯一位置，插件工厂/Attempt.run 共用；run 经 SandboxProcessOptions 向现有 process_run 传 Darwin cwd，Linux 不抢先切宿主目录。未覆盖 cwd 结构拒绝，无第二事实源/执行链。局部参数已测，真实进程仍待外部复验；失败与基线记录见 TESTS。

## G2b 拒绝路径的客户端收口（g2bfix2 + g2bfix2b，2026-10-04；9b 终审通过，已并入 step17j）

- `adapter/delivery.py`：`GatewayReplyQuarantineError` 带 `denial_code`，`_terminalize_quarantine` 对 auth 类隔离（g2bfix2b 起只读结构化 `category` 字段，manager 按状态码与 `error_code` 生成）先发可见原因再写终态；`adapter/manager.py` 轮询入口把 403 响应体的 `error_code` 带进隔离，`/ask` 提交把 401/403 转成 `LocalClientCredentialError`（复用 G3 收口）。
- `cli/chat_client_context.py`：`ActiveTurnInputResult` 增 `reason_code`，401/403 解码为 REJECTED；`cli/chat_parts/tui_input_delivery.py` + `tui_actions.py` 新增 `on_auth_rejected` 收终态并提示重启。
- 详见 `02-progress.md` 同名节与 `TESTS.md`。

- b4gs（2026-10-04）：`plugin_events.points.warn_event_assembly_failure` 是唯一装配诊断入口，只接宿主固定原因码，以进程内集合与锁去重；logging 不持集合锁，日志异常隔离。Gateway 各入口仅在确认开关严格 True 后调用；不读取配置值、正文、安装表或第二份业务状态，关闭仍短路。

## B5第5段组合装配（b5s5，2026-10-04，整体WIP）

审批仍走原StreamApproval/AgentToolApprovalSinkMixin、canonical claim/child attempt；本轮只加独立换轮/停止与I4引用断言。Registry→唯一Executor→原archive_tool_call_record→persist_tool_runtime_ledger写门决定，B6原info消费者只读同一owner库；没有替代展示/路由或第二批准源。sol2事件装配点保持17j，真实宿主启用与客户端未验。

## B5/B4共用执行接缝（b5r，2026-10-04，迁到17j、整体WIP）

`plugin_panels_http.current_plugin_channel_pool` 只读原HTTP服务实例，复用原 `plugin_channel_pool`，不建第二server/pool；原B3 hub发布仍保留。`core`把单一reviewer交Registry，宿主显式管理构造独立标记host_command，其余默认model。审批请求只在原binding/ID后附插件引用；原拒绝、无人审批与精确重跑同源消费。事件仍由唯一handler入口发；第5段写账另叠，真实客户端未验。

## 私有写整包 9b 终审修复（pbfix，2026-10-04）

- `gateway_parts/io.write_json_file`、`scheduler/repository` 的建目录点改 `nofollow_fs.ensure_private_dir`（缺失段逐级 0700、已存在一律不动）。
- 锁只剩 5 处调用方，"找最近的已存在祖先"循环收进 `nofollow_fs.split_existing_anchor`；`open_private_lock_beneath_tightened` 加 `hasattr(os, "fchmod")` 守卫（Windows 无此函数不再抛 AttributeError）。
- 详见 `02-progress.md` 同名节与 `TESTS.md`。

- b4g（2026-10-04）：`gateway_parts/event_points._enabled_event_config` 为可选观察的安全开关读取；提示/回合/命令入口只在开启后读取事件字段，各自隔离观察装配异常。不会吞掉调用方的入队、权限或回合执行异常，缺上下文的收口直接返回。
## Gateway 写入点私有写第三批（pw3/pw3r，2026-10-04）

- `http_handlers.py` 旧 /ask inbox、`stream_writer.py` 流事件与 chunk 目录、`adapter.py` outbox 与目录、`adapter_late.py` 迟到登记、`request_history.py` message_repairs 统一走私有写（0600/原子/0700）；`scoped_locks.py` 锁记录由 sclk 覆盖。序列化格式与读取路径逐字节不变。详见 `02-progress.md` 同名节。

- G6 网络出口：`tooling/web.py` 将 G4 `gateway_bound_ports()` 进程注册表与正数 `gateway_port` 配置后备结构化传入 `contracts/gates/network_safety.py`；命中端口后用逐目标、无缓存 UDP bind 判本机，`web_fetch`/`watch_stream` 每个重定向跳沿固定 IP 重验，不能附本机客户端凭据。G6 与 G4/G5 `gateway_isolation` 状态无关；OS 沙箱不可用时，`run_command` 仍可能访问 Gateway。

- （mtc，2026-10-03）`response_renderer` 的两个“文件就绪才读”入口（未处理响应投影、唯一终态归档）改用 `common/cache_freshness` 的五元指纹，并且 mtime 在 2 秒窗口内时不信任上次签名、总是重读；调用方都是“读到就退出”的等待循环，重读幂等。

## 私有写只动自己建的东西（pdp，2026-10-03）

- `common/json_io._ensure_private_dir`：缺失目录按 0700 新建、已存在的目录一律不动；`gateway_parts/io.write_json_file` 与 `scheduler/repository` 的建目录点同步 `mkdir(..., mode=0o700)`。
- 已存在的 Gateway 数据目录（含配置指向的用户路径）不再被任何私有写收紧；详见 `02-progress.md` 同名节。

## Gateway JSON 写入口的私有权限（pw2，2026-10-03）

- `gateway_parts/io.write_json_file_atomic` / `update_json_file_atomic` / `write_gateway_request` 现在委托给 `common/json_io` 的私有原子写原语；原函数签名、锁协议与序列化格式不变，只有落盘权限收紧到 0600/0700。
- 队列文件、状态文件、会话/任务存储都属宿主数据；`locked_file_transition` 等锁路径此前已私有，本次补齐数据文件一侧。

## G2b 服务端强制（2026-10-03，g2b，待 9b 终审）

- `agent/auth/middleware.py`：`AuthMiddleware` 新增 `require_local_credential` 参数；`_peer_trusted` 分档——强制档只认 `has_gateway_credential`（回环不带信任、`peer_ip=None` 不放行），迁移档保持 G2a 旧分支；`observe_loopback_request` 只按路由模板计数。
  - g2bfix1：新增模块级 `LOCAL_CREDENTIAL_REQUIRED` 与 `AuthMiddleware.needs_local_credential(peer_ip, headers)`（只读开关档位、对端 IP、凭据比对结果，回答"这一格拒绝该不该带结构化码"）；`require_trusted_source` 在该格给 403 响应体补 `error_code`，状态码与 error/message 不变。
  - g2bfix1b：`http_handlers` 里 `/result` 自判的三处 403（`_send_archived_terminal_result` 的 `_can_read_payload` 失败、`_send_pending_state` 的记录损坏与记录属于别人）统一改走共享 `_denial_body`，与 `/progress` 的 403 同口径；这三处是该共享判定的唯一合法出口，新增同类分支时不得再手写裸 403。
  - g2bfix1c：`_send_archived_terminal_result` 的 `load_error` 分支（归档读不出）同样改走 `_denial_body`——它在同一条降匿名读路径上，普通用户 403 必须带码；管理员侧 500 + `result_load_error` 不受影响（加码只在普通用户那个 403 格成立）。至此 `/result` 自判的每一处拒绝都与 `/progress` 同口径。
- `agent/gateway_parts/http_service.py`：`GatewayHTTPServerParams` 新增 `require_local_credential`；新增 `GatewayLocalCredentialRequired(RuntimeError)`（带 reason_code）；`_degrade_or_refuse` 在开关开且凭据不可用时拒绝启动，开关关走原降级。
- `cli/gateway_process.py`：`_build_gateway_auth_middleware` 与 `_start_gateway_http` 从同一份 AgentConfig 读开关传入。
- `agent/plugin_host_api.py`：`handle_plugin_host_query` 先验插件令牌，有效即放行，令牌无效才回落 `require_trusted_source`。
- `cli/chat_client_context.py`：新增 `preflight_gateway_credential(agent)`，`make_gateway_chat_client` 构造后调用（TUI 启动预检）。
- 开关 `gateway_require_local_credential`（默认 false，服务端与客户端两边同时生效）在 `settings/config.py` 与 `config/agent_config.yaml` 登记。

## G3 返工：凭据降级与 G2b 开关（2026-10-03，g3f，待复审）

- `gateway_parts/client_credentials.py`：新增 `GatewayClientCredentials.require_local_credential`（从同一份 AgentConfig 的 `gateway_require_local_credential` 取，默认 False）与 `_warn_credential_degraded`（模块级去重集合 + 锁，同一原因只记一次）。配置 token 非空仍优先且不读文件；本机凭据失败时开关关返回 `{}`、开关开抛 G1 原因码。
- 所有原身份头调用点（chat_client_context、control_runtime、plugin_command_client/stream、tui_goal_editor、adapter.manager、cli/adapter、gateway_client_headers）不改接口，语义随上面的分流变化；注释已同步。
- `settings/config.py` 与 `config/agent_config.yaml` 加开关默认 false；`user_config_capability._CREDENTIAL_SWITCH_KEYS` 把该开关排除在“凭据脱敏”之外（回显要能看到 true/false），它仍是安全边界项。

## G3 CLI / IM 客户端运输（2026-10-03，sol1c，待 9b 终审）

- gateway_parts/client_credentials.py 的 GatewayClientCredentials.headers：原 Agent.home_paths.root 为数据根，轻量脚本走 configured_home_root；配置 token 优先，否则只调用 G1 load。错误保留 reason_code/error_code，文案不含路径/内容/秘密。
- CLI/TUI：chat_client_context._gateway_headers 是 GET/POST 与 plugin_command_stream 共用的原身份头构造点；post_gateway_json 接宿主对象以取同一配置和根，不新增 HTTP 运输。control_runtime 原 /control 与 /control-status 头同样加凭据；tui_goal_editor 保留本机拒绝原因码。
- IM：cli/adapter 在启动通道前调用 adapter.manager.configure_gateway_client，提交与 _GatewayReplyPollClient 的 progress/input-status/control-status/result 同源。凭据从不进入 durable ingress/reply；已登记但未发送时故障交原 worker 明确拒绝并安全回复，不重放 POST。
- scripts 的 send_ask、gateway_pressure、run_channel_e2e_group、run_r1_gate、run_r1_02_gate 在原身份头处用 cli/gateway_client_headers 复用部署配置。metrics 公开探针与代理健康不附秘密；故障注入、真实压测和生产端口未执行。
- cli/gateway_client 与 chat_parts/gateway_client 的 submit_gateway_ask 是文件队列，不是 HTTP，保持原 H3 合同；direct 不读凭据。G2a/G2b、网页与仓库外工具未改，Full Access/同系统用户/关插件沙箱边界见设计第4节。

## G1+G2a 宿主凭据与同源路由观察（2026-10-03，sol1g，待初审/9b 终审）

- gateway_parts/local_client_token.py 是凭据路径、生成与读取的唯一权威；common/directory_lock 与 common/nofollow_fs 提供 no-follow 锁、逐层读取和原子写，目录/文件符号链接拒绝，权限错误不静默修复。
- GatewayHTTPServer.start → _prepare_local_credential → ensure_local_client_credential；真实 Agent 的 owner_home_dir 经 agent_home_root_for_owner 推导，并与 home_paths.root 校验，不随队列/执行 cwd 移动。缺少 Agent 合同记 agent_contract；agent=None 记 LOCAL_CLIENT_CREDENTIAL_NO_DATA_ROOT、照常启动但不创建凭据，不从队列路径回退。
- plugin_sandbox_spec 从可信 owner 路径反推数据根，登记凭据文件和 secrets 父目录；Linux目录空覆盖/macOS拒读写都由原H2实现。Full Access 和关闭插件沙箱的边界见 GATEWAY_LOCAL_TRUST。
- `_prepare_local_credential` 把严读凭据绑定到 `AuthMiddleware`，与原配置凭据常量时间比较，不进入模型环境、命令参数或状态对象。
- `http_routes.GATEWAY_HTTP_ROUTES` 同时决定 GET/POST 的处理器及观察模板/档位；`GatewayHTTPHandler._dispatch_route` 在原业务处理前观察一次，原处理器内部的权限判定不变。守卫用随机端口遍历全部路由的真实分发，不维护另一份计数白名单。
- `AuthMiddleware.observe_loopback_request` 仅计未携合法凭据的真实回环 credential/admin 请求；线程锁保护计数和只读快照，`http_handlers.handle_status` 仅投影模板/count/last_at。无中间件和未知peer旧行为保持，不做G2b强制。

## M1 B4 HTTP / owner 安全边界（m1b4，2026-10-04）

- `event_points._prompt_has_base_owner` 复用 `request_worker._resolve_request_owner_identity`，和 worker 同一身份规则；等于基础 owner 才发，解析异常不发。prompt_queued 严格开关先返回，保留首次入队时点，不新增 owner 映射或 scoped Agent。
- `test_plugin_event_e2e` 的新增路径为真 GatewayHTTPServer→HTTP /ask→真 worker 扫描/claim→owner 装配→回合→canonical terminal→HTTP /result；安装表仅基础 owner 有假插件。正例三事件有顺序与精确集合，两个负例定位跨 owner 错投；清理只关闭本测试句柄，不操作生产 Gateway。

## M1 B4 尾补边界（m1b4，2026-10-03）

- gateway_event_context 与 emit_event 各有独立关闭断言；观察输入隐私检查不依赖投影白名单。protocol.normalize_event_fact 在发布入口剥非提示 content，不增加正文许可或池。
- test_plugin_event_e2e 在客户端边界写原审批文件，保留真实发布/等待/核 binding；canonical 被动记录，策略与用户拒绝须零工具事件。重启每次真实执行一对 turn；生产未验范围见 TESTS。

## 模型调用在途状态与 /status 投影（luna3a，2026-10-03）

- `gateway_parts/http_handlers.handle_status` 直接调用 `contracts.model_call_ledger.model_call_inflight_snapshot()`；该函数快照进程原有准入注册表里的账本，只统计 `started` / `first_token`，按账本同源单调时钟计算最老年龄。
- 响应只增加 `in_flight_model_call_count` 和 `oldest_in_flight_model_call_age_seconds` 两个数值字段；不投影模型名、请求号、run/thread 身份或正文，不新建计数器/持久状态。
- 调用结算由原账本终态字段自然移出在途统计；墙钟守卫仍在 `tool_model_generation` 负责 abandon 与 timeout，具体传输取消由 SSE response guard、Responses WebSocket `close_socket()` 作用于当前连接。
- 传输等待边界、DNS 解析的 OS 级限制和本地假服务验证范围见 `DESIGN_LEDGER.md` 顶部及 `docs/design/MODEL_OAUTH.md`。
## M1 B4 阶段实现（m1b4，2026-10-03，WIP，待复审；续做已变基 step17i）

- `plugin_events/points` 提供精确六类事实投影、会话哈希和宿主 actor；关闭先返回，不读安装表，发布异常不反噬业务。
- `tooling/event_observation` 在唯一执行器真实 handler 开始/结果收口观察；本次开始位区分重放，参数准备失败不发，内部重试只发一对。
- `gateway_parts/event_points` 已将提示首次成功排队、请求执行/收口、新控制 completed 回执接到 B3 发布口；关闭先返回，只用宿主已冻结路径，不读安装表。幂等重放/活动插话不重复发提示；控制重放不重复发观察。
- `agent_core/tool_call_runtime` 复用已冻结 RunScope 装配主/子身份；`ToolCallExecuteParams.actor` 由宿主自动执行与审批重入传决策身份，Registry 严格接类型正确的事件对象，不从工具参数选身份。三来源入口和六事件正常回合的握手假插件链已验证，拒绝组合仍有一个假模型断言失败。多用户入队尚无冻结 owner 时保守不发布提示；正文清单与真实确认码组合未验，不可声称完整 B4 或生产启用。
## M1 B5 第4段批准源（2026-10-04，接471b7b4fc，整体WIP）

- 原轮保持request/approved_binding/execute_one链；tooling从write_boundary.approved_actions复制引用，plugin_events纯合同核六身份，共用池原review循环复读安装。没有第二审批账、缓存或恢复入口。
- GateCall尾字段approved_gate_refs默认空，GateReview尾字段approval_applied默认False；True仅为宿主批准跳门投影、无协议征询，ds2记账时排除。tighten_plugin_decision(request,call,host)和PluginToolGate.merge(host_status,reviews)参数未变。
- 原轮拒绝复用同源插件前缀；重跑未获allow不贴AppliedToolApproval，保留原停机/取消/用户拒绝顺序。完整B5及上线验收仍未完成。

## M1 B5 第3段恢复身份（2026-10-04，本地隔离验证、整体WIP）

- conversation/tool_approval_scope 从canonical child.runner_active_attempt_id投影execution_attempt_id；agent_tool_approval原pending行冻结它，原schema、路径不改。展示/用户决定/等待重新核对，跨轮旧行不能批准，main仍冻结claim。
- test_plugin_gate_consumers覆盖执行器/B2池→原轮审批→真实store/notices/所属用户决定；I4复用Gateway原请求恢复链，不新建恢复器。
- 本轮不改plugin_gate_policy/tool_gate合并函数签名，便于ds2基于57f465dca接第5账本。第4六身份精确重跑另段继续；不是已上线。

## M1 B5 第3段执行端（2026-10-03，WIP）

- tooling/plugin_gate_policy生成JSON引用和同源前缀，agent_core原轮审批在旧ID生成后附加；不建第二审批源。
- StreamApprovalRequestOptions包装交互/provider/token，writer与command_stream迁移原参数，五点plugin_gate_required先守门；无consumer/unavailable返回独立权限码。
- 精确批准重跑/runtime_events未做，真实消费者/I4未验。

## M1 B5 第 3 段消费端合同（2026-10-03，部分接线、整体 WIP）

- `contracts/tool_approval.plugin_gate_required` 是插件强制确认的唯一判定，`ToolApprovalWaitOptions` 是固定的宿主等待选项，不接收任意关键字服务接口。
- `StreamApproval.request` 与 `AgentToolApprovalSinkMixin.request_permission` 先守门再查旧授权；Gateway 与主/子后台的两个等待入口在调用任何自主提供者前独立守门。
- `user_space.approval_mode.autonomous_tool_decision` 同源拒绝插件自动批准；执行端引用附加、前缀和账本尚未接线，不能作为完整链验收。

## M1 B5 第 2 段：征询装配（2026-10-03，整体 WIP）

- `core._build_plugin_gate_reviewer` → `plugin_events/tool_gate_review.PluginGateReviewer`：只装配规范 owner、真实超时配置、安装快照读取器和共用池提供方。
- `gateway_parts/plugin_panels_http.current_plugin_channel_pool` → 原 `plugin_channel_pool(server)`：只复用当前 server 的唯一池，构造时不启动插件。
- `tooling/executor` 的宿主 decide 后调用 `tooling/plugin_gate_policy.tighten_plugin_decision`；只收紧 status/证据，不改原参数、沙箱或资源。后续审批/精确批准/账本归 B5 第 3–5 段，未实施。

## 续跑上限收口时的插话结算（step17h，分支 `claude/38-limit-steer-note`，9b 复审补本节）

- 插话收口只有一个分流点：`gateway_parts/recovery._settle_turn_guidance`。terminalize 经 `_settle_terminal_guidance`，
  已封存热记录的启动补交也经它。
  - 答复错误码是 `TURN_RESUME_LIMIT_EXCEEDED`（`_limit_closeout`）时，走 `conversation/store_guidance_recovery.GuidanceRecovery.settle_dead_turn`；
  - 其余收口照旧 `reject_pending(reject_reserved=True)`。
- `settle_dead_turn` 等于 `reject_pending(reject_reserved=True)`，再把确认批次修复后仍是 submitted 的插话交给 `settle_dead_submission` 定终态：
  - 历史里已有它的去重键（`store_guidance_acknowledgements.transcript_dedupe_key`）：记成 consumed；
  - 没有：按未消费拒收或释放。
  - 两种都在 `migration.dead_submission` 记下死掉的那次提交。
- 计数名只由 `turn_end_labels` 从结构化终态推出（`dead_submissions` / `recorded_in_transcript` / `backup_turns`，见
  `TURN_END_SUMMARY_KEYS`）。`_apply_limit_settlement` 把它们写进答复的 `guidance_settlement`，并按
  `conversation/turn_resume_notice.turn_resume_limit_notice` 选提示句，同步写进 `user_error` 和 `error`。
- 回归：`test_turn_resume_limit_steer.py`。

## owner 维护里的 memory_archive 权限收紧（luna3，2026-10-03，待 9b 复审）

- `user_space/owner_maintenance.run_owner_retention_if_due` 在 retention 与两项缓存/索引整理之后新增一步：
  `_tighten_archive_permissions(home)` 调 `memory_archive.storage.tighten_memory_archive_permissions`，
  只读 owner 自己 home 下的 `memory_archive/`；结果作为 `memory_archive_permissions` 写进维护状态文件。
- 该步不改变维护状态旧口径（`status`/`last_success_at`/`apply_outcome` 等键含义不变，只加键）；抛异常时回执里带 `error`，维护照常写状态。
- 调用链：`cli/gateway_loops._GatewayOwnerMaintenanceController.tick` → `run_owner_retention_if_due` → `memory_archive.storage`。

## owner 维护里的历史悬挂 run 补收口迁移（rcb，2026-10-04，待复审）

- `user_space/owner_maintenance.run_owner_retention_if_due` 在 retention 与权限收紧之后新增一步：
  `_backfill_hung_runs(home)` 调 `runtime_db/run_closeout_backfill.apply_run_closeout_backfill`，
  对当前 owner 的 runtime.db 执行一次性补收口迁移（记录写 `metadata` 键 `run_closeout_backfill.v1`，
  重复调用空操作；处理幂等，崩溃后重跑只补剩余）。
- 判定只读结构化字段：run 未终态 + attempt 已静止（终态去掉 unknown）+ 无未结算操作
  （`unsettled_attempt_operations`）+ 无活跃执行权锁（`has_active_exec_lock`）+ 结束超过 6 小时宽限；
  分族与 rco 同口径（不可续跑族→failed、取消族→cancelled、可续跑/等用户族不动）；recovered
  （人工处置过 unknown）且无未结算操作/无锁/超宽限时补成 cancelled（runtime_reason=attempt_recovered）。
  每条补收口写 `agent_run.completed` 与 `run_closeout.backfilled` 事件；task_run 用树终态 CAS 补关（link 闸留给发现层）。
- 只读预览 `preview_run_closeout_backfill(db_path)` 用 `RuntimeRepository(read_only=True)` 只读打开、
  不改任何字节；回执写维护状态文件的 `run_closeout_backfill` 键（只加键，旧口径不变）。测试与门禁见 TESTS.md 顶部。

## 没有入口回执的插话在收口时的两级出口（step17i，2026-10-03，分支 `worker/ds2-steer-noreceipt`）

- 上面那条“拒收后由入口回执排成备用下一轮”只对有 `gateway_input_request_id` 的插话成立；`/steer` 控制命令且 scope 里没带
  入口请求号的插话（IM 多是这种）原来收口后既没有下一轮也没有说明，内容会丢。现在两级处理，两条收口（
  `recovery` 的 terminalize 与已封存热记录补交）都经 `input_delivery_service.settle_gateway_inputs_for_turn`，所以同一个分流同时覆盖。
- 挑选待办只按回执级结构化字段：`conversation/store_guidance_recovery.closeout_replay_pending`
  （`status=rejected` + `migration.closeout_replay=pending` + 绑定本回合 + 没有入口请求号）。
  `GuidanceRecovery.closeout_replay_receipts` 列出、`mark_closeout_replay` 落终值（`replay_queued` / `replay_unavailable`）。
- 可重放（`gateway_parts/steer_closeout_replay.py`）：`steer_replay_input` 从 `entry.metadata` 取会话/渠道/会话 ID/用户身份与回执
  去重键，`SteerReplayInput.identity()` 按插话身份推出稳定的 `steer-replay-<hash>` 请求号，
  `queue_steer_replay` 经同一个 `load_or_prepare_gateway_input_locked` + `queue_gateway_input_locked` 排进入口队列；重放请求
  不绑旧回合（去掉 `expected_turn_id` / `gateway_input_request_id`）。同一插话重放两次只排一条。
- 重放不了：`notice_steer_closeout` 给该会话排一条宿主提示（`source=gateway_steer_closeout`、
  `code=steer_closeout_unavailable`，正文 `conversation/turn_resume_notice.STEER_CLOSEOUT_UNAVAILABLE_NOTICE`），
  TUI 灰行与 IM【提示】都从 `conversation/host_notices` 渲染。
- 计数：`settle_gateway_inputs_for_turn` 的 `steer_replay_queued` / `steer_replay_unavailable`；续跑上限收口由
  `_apply_limit_settlement` 一并写进答复 `guidance_settlement`。
- 回归：`test_steer_closeout_replay.py`（含 `host_notices_from` 认 `HostNotice` 的渲染回归）。

## M1 B6：插件账本与展示（2026-10-03，分支 `worker/m1-b6-ledger-display`，初审 M1 修复 `b6f`，待复审）

- `plugin_management` 的 `PluginManagementContext.event_hub` 是展示用的只读事件中心句柄；`runtime_db/repository` 的 `plugin_gate_decisions(plugin_id, limit=10)` 只投影设计第 9 节的 15 个字段（+`created_at`），`plugin_gate_unavailable_count(plugin_id)` 单独统计“无法审批”次数。
- **事件中心只有一个来源**：hub 由 `gateway_parts/plugin_panels_http.plugin_event_hub(server)` 懒建并挂在 **Gateway server** 上（`server.plugin_event_hub`）；`http_service.GatewayHTTPServer.self.agent` 是另一个对象，**不许再挂一份**。
  - TUI 入口 `plugin_command_service.plugin_http_response` / `_management` 从 `getattr(server, "plugin_event_hub", None)` 取，**放进 `GatewayControlScope.event_hub`**。
  - IM 链从 `http_handlers._handle_persistent_control_operation` 取同一个 server 属性放进 scope，经 `execute_gateway_control_operation` → `_receipt_scope` → `execute_gateway_conversation_control` → `execute_plugin_control` 带下去（原先的 `_hub_for_control(base)` 已删）。缺省 `None` 时展示“暂无记录”，**绝不为了展示新建 hub**。
  - **不许给 `_scope_management` 之类的可打桩内部函数加必传关键字参数**：`execute_plugin_control` 曾传 `event_hub=` 关键字，打桩替身（`lambda *_: service`，只收位置参数）直接 `TypeError`，又被紧邻的 `except Exception` 吞成 `PLUGIN_COMMAND_OUTCOME_UNKNOWN`——命令根本没走到插件服务。现在 hub 一律走 `scope.event_hub`，调用点不传关键字。
  - `GatewayControlScope.event_hub` 声明 `compare=False, hash=False, repr=False`：展示依赖不参与相等、哈希和 repr。
- 回归：`test_plugin_event_display.py`（12 项；其中 `test_tui_http_and_im_render_byte_identical_text` 按真实拓扑——TUI 走 `/client/plugins`、IM 走 `_handle_persistent_control_operation`，只在 server 上挂 hub——断言两条入口计数逐字相同且不是“暂无记录”，并反向断言没挂 hub 时降级不报错）；`test_plugins_chat_control.py` 的 `test_scope_management_stub_without_keyword_args_is_not_turned_into_outcome_unknown`（用只收位置参数的替身跑真实控制链，钉住确认门不再被打成 unknown）与 `test_scope_equality_and_hash_ignore_display_only_event_hub`。

## M1 B3：插件事件中心（2026-10-03，分支 `worker/m1-b3-event-hub`，待 9b 复审）

- `plugin_events/protocol` 固定观察事件的公共字段与 `my-agent/events` 握手能力门（`MAX_BATCH_EVENTS` 直接引用清单的订阅类型上限）；`plugin_events/hub` 的 `PluginEventHub` 按 owner 分区、按事件类型只留最新（`dropped_before` 只算槽建立之后被合并的条数；`seq` 按（owner, 插件激活）各自计数、换代从 1 重新开始）、一批最多 6 条一次 `events.observe`、每个（owner, 激活）同时只有一个发送任务（单在途；线程池 4 个、与面板服务同档，一个插件挂住不拖别的插件）；publish 永不阻塞、永不抛异常，投递在后台线程池；hub 每轮顺手对自管连接做空闲关闭；发送/收尾/记账与池维护拆成模块级函数（首参 hub，`815151369` 拆平、行为不变），类保留发布/调度/收集/生命周期核心。
- 投递走 B2 的 `plugin_channel.PluginChannelPool`：每次发送前 `acquire` 刷新使用时间（用与池同基准的 `pool_clock`，默认 monotonic）、发送前后由通道复核激活代次；退避分级（连接级故障退避整条连接、请求级错误只算这一次）由通道裁决；事件中心只回收自己 acquire 过的失效连接（`RetireScope.managed` + 读表前取 `current_seq` 时间界），不碰面板服务的连接；空闲关闭每轮顺手跑一次。
- `gateway_parts/plugin_panels_http`：`plugin_event_hub(server)` 懒建唯一 hub 挂 server、与面板服务共用同一个池（不建第二个池）；`publish_plugin_event` 是事件点统一入口（拿不到 hub 即丢弃；取用阶段任何异常也兜底记 warning，绝不抛回主流程）；`close_plugin_channel` 停机时一并关闭 hub。事件点接线在 B4，本块不含。
- 计数（`delivered`/`coalesced`/`failed`/`unavailable`/`last_error_code`/`last_delivered_at`）只在内存，`hub.stats(owner_key)` 供 B6 展示；回归 `test_plugin_event_hub.py`（32 项 + 15 变异）。

## M1 B1：静态订阅声明边界（2026-10-03，待集成）

- `plugin_events/declarations` 是 v8 不可变声明与严格校验的唯一位置；`plugin_manifest` 仅按显式新协议接入，不读取 owner 或宿主设置。
- 3a 2026-10-03 裁定落实在原声明域：观察 text 仅提示提交；工具参数留给精确 full 收紧门。v8 的非空订阅算贡献，允许没有工具/面板；旧协议不放宽。
- `plugin_events/confirmation` 将同一声明投影为四项确认事实和中文范围；`plugin_runtime_facts` 并入原确认码。`PluginEnableTool` 在确认前对 `permissions` 非空包按关闭拒绝，构造不生成 v8 计划；v1–v7 保持原确认/CAS 路径，安装链不变。
- 构建器沿同一读包器验证后排他发布，旧 v1–v7 字节保持；该域没有通道、事件中心或执行器钩子。
- `sandbox=required` 表示强制要求，非运行状态。B7 须同时替换 B1 暂时拒绝与构造期计划排除，接入真正开关、local/main、强制沙箱、断网与收窄读；B1 不伪装这些门已落地。

## 管理员判定统一入口（P14 第 6 条，2026-10-02，待集成）

- `gateway_parts/settings_control_service._is_admin` → `user_space/owner_access.is_complete_local_admin_owner`。
  后者要求身份完整且是本机 local/main；`cli/memory_admin_commands._vectors_rebuild_payload` 用的是同一个函数。
- 收拢（2026-10-02）：`gateway_parts/plugin_command_service._scope_management`（IM 插件管理）与
  `tooling/user_config_tool._is_main_owner`（本机配置动作）也改为调用它，不再各写一份。
- `_scope_management` 另把 `resolve_loaded_gateway_scope_agent` 找到的已加载 owner 实例的工具注册表交给
  `PluginManagementContext.live_registry`（J16 片 F，2026-10-02）：只给 `/plugins list` 的 MCP 段投影运行与发布事实，被动查找，冷 owner 为 None。

## Anthropic 预算回执的同源裁决（2026-10-02，本地待集成）

- `backends/reasoning_control._anthropic_budget_decision` 只读用户档位预算与输出上限，给冻结的预算或 `reasoning_budget_interval_empty`；出站与回执共用，不创建状态/配置/通知链。
- 具体请求使用实际 max_tokens，空区间省略 thinking；`describe_config_reasoning_effect` 读取 `settings.defaults.effective_max_output_tokens`，与工厂构造的常规 cap 相同，不误用配置原始值。
- `control_service` 与参数中心仍消费原效果函数；短 JSON/强制工具等请求局部覆盖不由常规回执代替，关闭优先级不变。
- 新测试经真实工厂、builder、所选模型和原控制服务；只有传输用替身，真实 TUI/IM 与供应商未验证。完整合同见智能程度设计第 10 节。

## 设置服务 P8/P17 验收后续（P18 缺陷修复，2026-10-02，ds2，分支 `worker/ds2-p17-p8-followups`，已上线 step17a，main de222698b，2026-10-02）

- `gateway_parts/settings_control_service`：`show` 的 capability 来源键覆盖判断扩展到来运行时 capability 文件
  （`_override_text`）；runtime_guard 键“能否修改”文案与 `parameter_changes._writable_spec` 拒绝文案一致；
  set/revert 回执默认值文案无多余空格。`_internal` 接住 `capability_path` 关键字参数（P18 失败项已修）。
- `capability/runtime_config_reload`：`default_capability_config_path` 只返回 `<root>/config/capability_config.yaml`
  （唯一用户位置）；新增 `bundled_capability_config_path`（随包默认，只读）与 `resolve_capability_config_path`
  （用户位置优先、缺失回落随包默认）。`parameter_changes` 对解析成随包默认的 capability_path 拒绝写入
  （`CAPABILITY_IS_PACKAGED`），新建目录 0700。`parameter_metadata` 的读取方统计排除定义/规范化/登记类文件。

## 设置服务与嵌入档案（P13，2026-10-02，ds1，已上线 step17a，main de222698b，2026-10-02）

- `gateway_parts/settings_control_service`：`/settings show embedding_model_profile` 经 `embedding_profile_description`
  投影编号/模型名/失效原因；`BOUNDARY_KEYS` 收录 `embedding_model_profile`，模型与聊天动作写入被 `PARAMETER_BOUNDARY` 拒绝。

## 常数整改第三批（P10，2026-10-02，分支 `worker/ds2-p10-batch3`）

gateway_parts 28 个常数合规：`_SCAN_LIMIT→_SCAN_LIMIT_COUNT`、`_CAPABILITY_OBSERVATION_LIMIT→_CAPABILITY_OBSERVATION_LIMIT_COUNT`、
`_MAX_RECENT_TASK_WORKSPACES→_MAX_RECENT_TASK_WORKSPACES_COUNT`、`_REALIZED_NAME_LIMIT→_REALIZED_NAME_LIMIT_COUNT`、
`_LIST_LIMIT→_LIST_LIMIT_COUNT`、`_QUARANTINED_LIST_LIMIT→_QUARANTINED_LIST_LIMIT_COUNT`、`_DEFAULT_MAX_SCOPES/_DEFAULT_MAX_KEYS_PER_SCOPE`
补 `_COUNT`，`_BRIEF_MAX→_BRIEF_MAX_CHARS`、`_SHORT_ID→_SHORT_ID_CHARS`；时间/长度类补中文说明。数值不变。

## P10 第四批常数整改（2026-10-02，ds1，已上线 step17a，main de222698b，2026-10-02）

cli 目录内缺单位/缺说明的常数统一按生成器后缀表改名并补中文说明：`gateway_loops.py`（`_BACKGROUND_OWNER_WORKER_COUNT`、
`_BACKGROUND_PER_OWNER_THREAD_COUNT`、`_MEMORY_CURATOR_WORKER_COUNT`、`_CURATOR_DAILY_QUOTA_COUNT`）、
`gateway_loop_backoff.py`（`LOOP_ERROR_PRINT_EVERY_COUNT`）、`gateway_lane_retry.py`、`gateway_restart_handover.py`；
数值不变，随包目录投影与源码一致。

## Curator 档案控制 P12（2026-10-01，已上线 step17a，main de222698b，2026-10-02）

- `settings_control_service.execute_settings_control` 从可信 scope 解析完整管理员 home；只有原身份校验通过，才进入
  `parameter_changes.user_settings_write_scope` 执行同步设置命令。作用域不读取 actor/client 标志，退出即清理，不授予其它边界项。
- `run_settings_control` 在新键的 show 分支调用 `_curator_profile_text`，展示仍走 `settings/curator_profile` 唯一连接解析，
  只给编号、型号和结构化失效原因，不显示连接秘密，不探针；可信 home 缺失时明确未验证，不按客户端路径找目录。
- 运行值来自启动 `AgentConfig`，保存值来自原用户配置；修改未重启时两者分别显示，保存成功不承诺运行后端热切换。
- `model_profile_service.render_model_choices`、`tui_model_menu` 与 `tui_provider_menu` 展示原 catalog 的稳定 id，
  私有/共享权限和会话选择编号合同不变；跨 owner 引用仍由原共享目录解析器授权。

## 常数整改第一批（P10，2026-10-01，分支 `worker/ds2-p10-batch1`）

- ingestion/scheduler/session_lock/user_space/adapter 5 个模块 115 个待整改常数补中文说明、按后缀表补单位后缀改名；
  数值不变，引用全仓同步（含测试）；无物理单位常数（倍数/指数/深度）只补说明进白名单单独组。
- 白名单 685→575＋7；`_ALLOWED` 删 TIMEOUT_S、加 REQUEST_TIMEOUT_SECONDS；`constants_catalog.json` 重新生成 799 项 `--check` 一致。

## P10 第二批常数整改（2026-10-02，已上线 step17a，main de222698b，2026-10-02）

`gateway_parts/request_context.py::DEFAULT_VISIBLE_SUBAGENT_COMPLETION_COUNT`（原 DEFAULT_VISIBLE_SUBAGENT_COMPLETIONS，子代理完成回执最多展示条数）与 `owner_wake_discovery.py` 的常数改名/补中文说明；数值不变，目录投影随源码一致。

## 五阶段只读插件 C14 M-B1（2026-10-01，本地候选）

- `plugins/shuohao-novel-gates/declaration.json` 是五工具和动作的唯一声明；`src/server.js` 只提供 MCP stdio 与读取扩展 v1。
- `src/workspace_read.js` 移植原 Node 路径裁决；`workspace_files.js` 对业务文件逐份裁决、no-follow 打开并复核。
- `src/gates.js` / `cast.js` 调固定原样 ESM 导出函数，分镜不进入 logGates，不提供写工具/付费服务。
- 安装、本人确认、启用和模型工具调用继续走宿主原安装表与 Registry；插件不能凭声明扩大权限。
- `test_shuohao_novel_gates.py` 保留完整宿主调用测试，分层解析 output 信封/内层 JSON，环境失败不旁路；
  `fixtures/shuohao_skills/` 仅供自检和沙箱 report 子进程验证，不进生产插件 ZIP。
- 本片未修改 Gateway 生产模块；真实 TUI/模型调用和固定提交沙箱外宿主复验由集成者负责。

## 决策实验晋升提示 J6（2026-10-01，已上线 step17a，main de222698b，2026-10-02）

- `request_experiment_promotion.py`：原请求回执仍是唯一幂等权威，新增 promotion_id 和冻结的 evaluation.rule；只返回本次新写入的回执。
- `request_experiment_notice.py`：只读回执生成中文宿主提示，notice_id 复用 promotion_id，排入授权所绑定会话的原 pending_host_notices。
- `request_pack_verification_notice.py`：只读本轮 `AgentRunResult.pack_verifications` 生成能力包宿主核验提示（`source=pack_verification`；检查结果、被改的输入原件、缺的交付物、本回合核验被取消任一为真就发），同来源同 code 替换旧提示，排入本会话原 pending_host_notices 并返回给当轮收尾批次；`request_history` 另把同一事实写进 `channel_delivery.pack_verifications`（不公开投影）。
- `request_experiment_records.finish_decision_experiment_turn`：新 applied 回执才产生返回提示；旧回执、skipped、uncertain、无晋升均为空。
- `request_execution._publish_gateway_host_notices`：开轮读取原队列，收尾只发布传入的新提示；两批合并后由 request_history 原提交按编号消费。
- `request_execution._turn_tool_notices`（2026-10-07）：收尾批次另并入本轮工具经 `host_notices.queue_turn_host_notice` 排的提示（details.turn_request_id 等于本请求编号），去掉本轮已发布的；别的来源回合中途排的提示不带本请求编号，仍留给下一轮。
- 原 `host_notice` 流 → TUI 灰行/历史恢复；原 final metadata/channel_delivery → IM 原最终回复/DeliveryService，模型输入不含提示。
- 原请求回执和线程队列非跨文件事务，不补投旧回执；IM 重试保持原 final/sent 幂等身份，不新增通知账。

## IM 插件命令（C10，2026-10-01）

- `conversation.control_commands` 只用 `plugin_namespace` 识别协议边界，将完整原文封进 `kind=plugins`；
  引号、参数、插件 ID 大小写和非法输入仍由唯一插件解析器处理，不进入模型或默认停止。
- `/ask`、`/control` 统一沿 `control_operation_service` 的原消息 ID 去重；会话结果保持 `status=control`、
  `disposition=system_command`，重送完成消息只读原结果，不再运行插件命令。
- `plugin_command_service.execute_plugin_control` 与 TUI `/client/plugins` 的 `_management` 共用
  `_scope_management`，沿 `owner_conversation_store(initialize=False)` 组装原 `PluginManagement`，冷用户不加载完整 Agent。
  IM 无 Tab 目录握手，宿主冻结当前目录版本；TUI 仍校验客户端提交版本，安装表 CAS 和工具策略都不变。
- HTTP 管理保留原认证角色规则；IM 管理用与 `/settings` 相同的完整已解析管理员 owner，
  `scope.metadata` 中的 is_admin、owner、actor 不能授权；业务调用不借管理员资格。
- IM 只投影原服务的纯文本、请求编号和结构化错误码；含可执行程序/外部解释器的启用预览及确认码不重写。
  插件 `display` 动作仍是 TUI 本地面板，不在 IM 执行；普通工具审批没有新增 IM 运输。
- 2026-10-02（C14 后续，ds1）：`plugin_command_service._log_rejection` 对确认预览回执
  （`details.reason == "confirmation_required"`）不再追加“错误码：X”，回执带 `state=confirmation_required`
  与 `PLUGIN_CONFIRMATION_REQUIRED`；TUI 与 IM 一致。管理动作可用性按结构化原因渲染：
  `CommandActionSpec.unavailable_reason`（admin_only → “（仅管理员可用）”，其它 → “（尚未开放）”），
  `plugin_command_catalog` schema v3→v4 增加该字段，旧载荷缺字段时宽容回退。
  安装包越界时按路径策略 `policy.owner_scope_root` 提示当前允许放置的根目录，不泄露其它 owner 私有路径。

## /effort 八档控制 C7（2026-10-02，已上线 step17a，main de222698b，2026-10-02）

- `conversation.control_commands._effort_command` 与派工 schema 读取 `backends/reasoning_control.REASONING_LEVELS`，
  用户八档与标签、协议候选、预算均由唯一换算表派生；TUI/IM 共用解析，不新增 Gateway 路由或第二份白名单。
- `control_service._execute_effort_control` 保留原线程设置、清除和探测入口；查看 `/effort` 时附加
  `reasoning_control.describe_level_choices()` 的八档提示，不把档位可选性当模型能力。TUI 菜单仍归客户端
  `cli/chat_parts/tui_effort_menu.py`，只提交用户选择，Esc 不提交。
- `/effort` 和参数中心的实际效果共用 `describe_config_reasoning_effect`，模型声明只在原协议组包时筛选；
  xhigh/ultra 降档明确写出实际发送值，无声明交集时不发 effort。线程和子线程仍保存用户档，不保存父模型降档值。
- `gateway_model_adoption` 与子代理首轮投影仍沿 `settings.reasoning_effort.request_reasoning_options` 和真实后端 builder；
  八档进入同次冻结载荷，预算使用本次输出上限及原夹紧规则。Responses 缺完整容量投影时继续拒绝自动采用，
  不为新档借用 Chat 投影。组件回归与真实客户端/服务商的未验边界见 `TESTS.md` 的 C7 节。

`user_space/owner_maintenance.run_owner_retention_if_due` 是 owner 维护的唯一入口（默认 24 小时一次，已在 `locked_json_path` 内执行）：
它先跑 retention 计划，再调 `_reclaim_text_vector_cache_orphans` 回收 `memory_text_vectors.json` 里不属于任何 active 记忆的键。
**路径取自 canonical 的 `home.owner_memory_long_term_jsonl`**（此前手拼 `memory/memory.jsonl`，在生产布局下不存在）。
回收按缓存键里的**正文哈希**比对 active 记录的 `index_text` 哈希，**不加载嵌入模型、不联网**；
成功时结果写入 `text_vector_cache_reclaimed`。

**失败与"没有孤儿"必须分得开**（2026-09-29 第四轮）：该函数改为返回 `(回收数, 错误码)`，
建缓存或读记忆失败时回收数同样是 0，但错误码非空并写进 `text_vector_cache_reclaim_error`。
缓存文件本身读不出内容（坏 JSON）也算这一类：`_load` 记下 `last_read_error`，
`reclaim_text_cache_orphans` 把读/写错误一并带出，避免"缓存读不了"被误当成"确实没有孤儿"。
此前只有一个 `text_vector_cache_reclaimed: 0`，两种截然不同的情况看起来一模一样。
`user_space/home_index_compact.py` 压缩所有者 home 的四份 `global_index/*.jsonl`（纯投影，可重建）：
`run_owner_retention_if_due` 每次维护 tick 调 `compact_global_indexes_if_due`，对每份文件按
`max(64 MB, 2 × 上次压缩后大小)` + 6 小时冷却决定是否压缩；压缩为**两遍流式**（第一遍只按 LF 记
每个 key 最后一次出现的行号，第二遍原字节流式写出），峰值内存与文件大小无关、只与 key 数量同阶
（实测 145.4 MB 文件峰值增量 22.9 MB）。上次压缩结果记在同目录 `compact_state.json`；坏行计数进
维护状态的 `indexes_compacted`，"试了但失败"（`io_error` / `identity_changed`）进单列的
`indexes_compact_failed`，「没到期」不出现。**身份核对在锁内做两次**：扫描前记 `(st_ino, size)`，
锁外核对一次（挡扫描期间换文件），拿到锁之后再核一次（挡 rebuild 落在核对与拿锁之间）。
四份索引的键定义只有一处权威：`home_indexes.INDEX_KEY_FIELDS_BY_FILE`，写入侧与压缩侧都从它派生。
手动 `home-index-rebuild --apply` 仍是权威修复工具，不变。

**宿主级唯一压缩者**（WB-P1，2026-11-30）：四份共享索引的物理压缩不再挂在任何 owner 的维护里。各 owner 的
`global_indexes` 存储通道（`home_index_rebuild.maintain_home_indexes_lane`）只做本 owner 的位置引用对账，对账走完即本轮完成；
升级前留下的压缩游标（`{'compact': ..., 'file': 0|1}`）按完成收尾。压缩由 `home_index_compact.run_global_index_compaction_slice`
承担：状态与选举锁在 `global_index/compaction_lane.json`（及其 `.lock`），非阻塞拿锁者推进同一份游标、拿不到只回
`compactor_busy` 回执；`_GatewayOwnerMaintenanceController._tick_maintenance` 每拍在任何 owner 的 `maintenance.json` 锁之外、
经同一后台提交门推进一页（不受 local/main 的 `retention.json` 到期约束），`maybe_run_cli_owner_maintenance` 在 CLI 准入后同样推进一页。
开新一轮沿用 `should_compact`（64 MiB 下限、2 倍增长、6 小时冷却）；每页预算取 `retention_scan_slice_bytes` / `retention_scan_slice_ms`，
不设条数上限；同一时刻至多一份文件在压。提交阶段不再因窗口期追加超过一片就整轮重扫：锁外按片把快照之后追加的完整行原字节接到输出，
剩余尾差不超过一片才进共享追加锁核身份、接尾差并原子替换。某份文件的页出错时整组暂存删除、该文件按冷却期退避，其它文件照常轮到；
陈旧暂存（含旧版各 owner 漂下的组）按原锁+年龄双门一次 scandir 清扫，最多每个冷却期一次；空闲调用只做 stat/sidecar 预检，不取锁、不扫目录。

**维护状态只加键、不改旧键含义**（2026-09-29，基于 step16l、待合并）：`O/data/maintenance.json` 的 `status` / `last_success_at` 仍是旧汇总口径
（有任何错误就 `policy_unavailable`）。「到底执行了没有」看三个新键：
- `apply_outcome`：`applied` / `refused` / `legal_hold`，只由 `report.applied` 与 `legal_hold` 推出，不看错误列表；
- `isolated_error_count`：`MemoryRetentionReport.isolated_errors` 的条数，是 apply 隔离掉的扫描期路径级错误，按错误条数计，不按子树计；
- `last_applied_at`：最近一次 `applied` 的时刻，旧文件缺这个键时按 0。

同一轮的审计事件 `owner_retention_applied` 带 `isolated_error_count` 与 `isolated_error_codes`（按码计数）。
Gateway 维护摘要 `[gateway-owner-maintenance]` 只打印、不落盘。其中：
- `failed` 只算整次被拒（`apply_outcome=refused`，即 retention 用 `_POLICY_LEVEL_ERROR_CODES` 判定的整份拒绝）与执行期动作失败
  （`failed_action_count>0`）；「执行了、只有路径级隔离错误」不算 failed（3a 补充裁定）；
- 另有 `refused`（整次被拒）与 `isolated`（执行了、有被隔离的错误）两个计数。

`SchedulerService.claim_wake`核对wake与canonical run身份，在原repository领取后准确回读pending，再调用`_prepare_task_link`：原TaskStore任务锁内只为首次新运行建立链接，已有链接只读复核。合法冻结只保留原claim用于原回复交付；无冻结的active任务才标记running并交后台模型，无冻结终态按唯一既有映射结算。无法确认pending时释放claim并保留待处理；准入结算只有原CAS实际成功才返回stale，claim已被接手时返回busy，不能确认掉新持有者的wake。TaskStore仍唯一保存pins/选包marker，不新增调度专用任务账或Skill豁免。

`SchedulerRepository.claim_run` 与 `recover_interrupted_executions` 共用 runner PID/starttime tri-state proof；只有 expired runner 被证明死亡后才先 CAS 为 `queued`，再由 claim 路径递增 `claim_epoch` 并生成嵌入 epoch 的 `claim_id`。旧 claim 的 heartbeat、release、running transition 与 finish 统一按 identity+epoch 拒绝。历史 run 缺 epoch 按 0 读取；SLP-2A 已实现，待 3a 复审。最终 19 文件 sweep 的 9 个 fixture failures 在基线 `812828b98` 复现，其余相关测试通过；guards9 前 11 项通过，静态与尺寸门禁通过，详情见 `TESTS.md`。operation_id 接线归 SLP-2B。

`scheduler/repository` 的 runner 判活启动指纹唯一取自 `common/heartbeat.process_start_time`（字符串；Linux /proc ticks、macOS sysctl“秒.微秒”，不起子进程、不随语言时区变化，其它平台 None），记录与比较同一种表示；旧数字记录只在当前指纹可转数字时核验，取不到或不可比一律 unverifiable、不判死。`runtime_db/repository` 与 `runtime_db/executor_liveness` 的复用方同源取指纹；executor_liveness 的 replaced 判定字符串直接比、数字仅在可转时比，不可比不报替换（schedstart，2026-10-05，待初审）。

`goal_control_service._create_goal`复用`capability.package_selection_scope.new_task_capability_selection`为真正新建任务提供可选typed pending；原Goal存储、任务bind和wake顺序保持，入口选择在后续真实主业务请求前发生。

`request_context._gateway_history_source` 把已裁决的来源行冻结为只读 `ConversationHistorySource`（地址视图加 `history_projection` 原单行选择与投影），`GatewayConversationContext.history_source` 是唯一历史载体，不再同时持有具体 history/canonical 副本。`request_prompt.gateway_conversation_history_seed` 把来源交给种子，恢复候选沿同一规则；只在原 native/text 准备边界解析，纯 `ToolLoopRequestInput` 投影不读盘。摘要期旧完整请求的释放属于 2b。

12.4保留历史完整投影已本地实现：Gateway、后台和child的Compact来源/候选不再套普通字符窗，完整材料统一进入原容量门；普通展示保持原规则。73项联合及416项相邻回归通过（含重叠，不累加），整项12.4及11/18不变。见[容量审计](../../tasks/DECISION_MODEL_CONTEXT_AUDIT.md)。

Gateway Compact的原visible范围规则现编译成逐行selector，公共message_selection沿固定完整尾界两遍验证/筛选；后台通过原Store延后正文，共用同次任务范围。writer/CAS与执行身份不变。12文件326项通过，4项主线独占后台fake Store签名待集成，整体gate未通过；12.4仍开放，详见[容量审计](../../tasks/DECISION_MODEL_CONTEXT_AUDIT.md)。

`background_compact_context.py` 选择原后台thread/task/turn范围，`background_history_seed.py` 从完整原文按范围及实际覆盖准备seed/source；临时AppliedCompactContext沿原参数链交给摘要与工具过滤。
`compact_scope.py` 定义冻结适用范围；`compact_summary_view.py` 只沿已提交的适用摘要base链解析覆盖；`compact_checkpoint.py` 统一v3来源、版本封印及追加，提交仍走原thread CAS。此底座不拥有任务权限，宿主完整恢复接线仍由原执行入口负责。

后台上下文的 `prepare_background_context` 保留原事实读取与进度对账，`render_background_context` 只消费冻结值并调用原预算器；`BackgroundHistoryProjection` 保存同次任务范围与摘要投影，纯种子投影不重读任务。完整后台Compact接线仍待作用域检查点边界闭合，不能把全局新摘要给detached或窄审计事件。

`gateway_compact_recovery.py` 只构造原来源和Gateway历史投影回调，并把调用方给出的结构化触发来源（`trigger_source`，来自溢出结果的 `runtime_source` 或首次准备的 `preflight`）透传给公共恢复器；一次冻结/摘要/原CAS及历史参数替换共用 `agent_core/compact_request_recovery.py`，校准观测在其 `select` 冻结。普通Gateway选模和child首请求也共用 `tool_request_capture.py`，纯renderer与目录仍各自唯一。
`request_execution.py` 的首次准备与 overflow 入口都只在 `conversation.compact_source` 存在时调用 `prepare_gateway_compact_recovery`；无会话来源的请求没有恢复宿主，也不参与自动 Compact。

`bounded_http_server.py` 统一 HTTP 容量、传输空闲和排队期限；`io.gateway_request_counts` 只读目录类型计数，不派生准入。`owner_scoped_pool.py` 合并同身份首次构建并记录精确实例租用；`owner_retention.py` 复核原持久硬事实、在途线程及版本时刻，只回收进程内引用。`gateway_loops.py` 限频触发回收，巡检通过 `touch=False` 不把自身变成用户活动。任务、权限和副作用仍由原 request/attempt 合同管理。

`command_stream.py` 的进程内 CancellationToken 统一来自 `common/cancellation.py`；请求线程及消息流仍由本模块管理，令牌不拥有持久任务状态。

## 子代理插话重放边界

`conversation/agent_control.py` 只决定准确旧/新轮和启动需求；`GuidanceRecovery.prepare_pending_replay` 一次排序锁定两轮，
先修旧批次，再在原回执锁下复读和预留。`RuntimeRepository.queue_pending_attempt` 成对 CAS 原 current/候选，
单条改绑复用原回执与索引写入；不引入新的邮箱或执行器，启动在所有这些控制锁之外。

## 公共命令边界

显式命令交互使用 `command_stream_protocol.py` 的有界 JSONL；首帧固定服务端规范 owner，所有帧绑定原命令编号。
`command_stream.py` 在原 HTTP 线程调用原服务，独立心跳只更新当前连接取消位；不增加执行队列、操作状态或重放器。
原 StreamApproval/permission_bridge 读写同机共享地址：父目录由可信 GatewayPaths、规范 owner 哈希及原编号派生。
客户端不能提交路径，面板等待与读流分离；关闭只取消本命令，原结果和资源退出分别裁决。
命令审批与聊天审批共用原 TUI FIFO，但不创建聊天回合或借主/子任务身份。该接线尚待产品实际 TUI 验收。

`agent/command_catalog.py` 提供核心名称、别名、会话尾部语法及保留命名空间的唯一声明。
插件宿主只读 API 经 `plugin_host_api.py` 处理 `/plugin-host/query`；插件面板经 `plugin_panels_http.py` 进入 `plugin_display/service.py`，只读活动投影和按需的会话列表、不写状态；面板连接与业务连接共用配置 `plugin_process_sandbox` 的插件进程沙箱开关（见 PLUGIN_PROCESS_SANDBOX）；
面板与以后的事件中心共用同一个插件通道池（`agent/plugin_channel/pool.py`，B2）：池由 `plugin_panels_http.plugin_channel_pool` 惰性建在唯一 HTTP server 上、固定创建客户端的沙箱开关，`GatewayHTTPServer.stop` 负责关池；面板服务只持有注入进来的池，close 不会关掉共用池。四轮返工后：停机是终态（`close_plugin_channel` 在 `_SERVICE_LOCK` 内置标记并摘引用，之后两个入口一律抛 `PluginChannelRevoked`，不会再建出没人关的池）；回收要有正面过期证据（`retire_stale(owner, valid, scope)` 的 `RetireScope(managed, created_before)` 只摘自己管的、且建在时间界之前的连接）；在途请求撞上停用/关闭按 `PluginChannelRevoked` 抛且不标退避；交给池的有效激活集合是 owner 全部已启用的激活（不只带面板的插件），安装表读不到时一条都不回收；`before_send` 用的客户端在池锁内取并复核；退避分级——连接级故障按连接退避，请求级错误仍按面板退避（远端错误码 `MCP_REMOTE_ERROR`、启动失败 `PluginChannelStartFailed`）；调用方每次请求前必须先 `acquire` 刷新使用时间再 `request`，遍历连接表用 `pool.owner_keys` 快照；
HTTP ask/control 在原鉴权之后先经 `plugin_command_service.py` 读取可信 owner 目录并核对输入版本，其余控制继续经原会话解析器；
`request_client.py` 在分配请求编号前拒绝普通队列中的系统命令，
`request_execution.py` 在追加用户历史和调用模型前再次校验旧队列。三处沿原入口顺序，不增加队列或控制类型。
`/client/plugins` 使用同一服务提供显式 catalog/command，目录反序列化共用 `agent/plugin_command_catalog.py`；
帮助、参数和补全同源，只读目录不初始化冷 owner、不写会话或任务。摘要绑定当前 owner/通道/会话及完整声明，不是授权或持久安装状态。
普通回执与交互命令流两条命令路径都经 `plugin_command_service._log_rejection`：结果为 rejected 时按 WARNING 记一行
`PLUGIN_COMMAND_REJECTED error_code=… action=… request_id=…`（只含码、子命令名和请求编号），进入 gateway.log。
旧或缺失业务版本明确拒绝并返回新目录；客户端不能改版本自动重放。原认证和群聊路由保持，不能从 argv 取得权限。
本地管理安装由 `agent/plugin_management.py` 接原运行与执行器；当前管理员检查与来源读取授权分别执行，正文不能提供管理身份。
配置共用同一管理链，`plugin_configure_tool.py` 在内部读一次文件并按原 schema 验证；`plugin_sources.py` 统一安装/配置的授权读取。
安装表由 `plugin_installation_state.py` 明确读取 v1/v2，配置与版本提交仍归原 `plugin_install_store.py`，没有第二套表。
目录 v2 的 `installation_revision` 与原子安装记录同源；组装配置 handler 时目录和目标来自同一次读取，写入在原锁内 CAS。
首次获授权安装才创建原线程和独立宿主运行；`/plugins status <请求编号>` 使用只读原数据库，不创建 attempt、不自动恢复。
`owner_conversation_store.py` 统一模型菜单和插件入口的轻量 Store 组装，沿原 owner 路径，旧模型菜单私有组装函数删除。
完整装卸仍未发布；独立环境已有内部准备器，激活贡献和撤销仍待接线，并须在原执行门再核对准入与撤销。
准备器复用 `OwnerQuotaEnforcer.admission(blocking=False)`；它与普通写入使用原线程锁、原 `.owner-quota.lock` 和原 OS 锁，
只对准备器在竞争时立即返回，原调用方默认等待及锁序保持。固定候选目录不是安装/激活权威，也不创建独立 Gateway。

## 请求准备、绑定与历史边界

Gateway overflow 通过内部 `GatewayConversationLoadRequest.defer_compact` 只读保留 canonical 来源，repair、索引和作用域读取仍按原顺序执行；该字段不从用户 JSON 获取，也不等同于 `force_compact=False`。
应用层 `gateway_compact_recovery.py` 沿原 `gateway_model_observation.py` 的 render/select 安全点冻结一次真实恢复输入；`conversation/compact_projection.py` 仅声明内存来源、候选视图和投影回调，不保存第二套历史。
候选只替换历史、证据和代次，以原请求投影计量；原 checkpoint/CAS 成功后才交回对应参数，同次运行继续生成。取消复用原 run token/线程检查，摘要错误不进入普通业务瞬时重试，恢复边界事件在业务发送前发布。其它宿主及初次/手动入口尚未接入该完整投影。

`request_execution.py` 只编排已领取请求的租约、模型工作片、超窗恢复和收尾。
`request_context.py` 在原车道内按补交、索引、Compact、历史、任务顺序准备快照；
`request_binding.py` 保留精确 request/thread/task/run/attempt 绑定、T 锁与原子写前登记，并负责模型观察与能力推荐观测两个观察键的写入；模型观察在 observe 转后台时先记 deferred，后台完成后若回合仍活动，经 `complete_deferred` 补记（只替换同一观察的 started/deferred 标记）；
`request_experiment.py` 只在 `/experiment` 冻结的 `system_task` 存在时，由 `GatewayTaskBindingWriter.grant_decision_experiment` 在主轮绑定 run/attempt 后、首个模型调用前于同一 T 锁内写 `experiment_grant`（granting→granted/rejected）并调用 E1 授权原语；回执存在即不再授权，失败只经本轮 `on_chunk` 提示；回执可选字段用显式关键字参数，不用 `**kwargs`；回执 v2 另记 thread、授权动作（observe 或 observe+apply）与被替换信封的来源请求 `previous_request_id`；
`request_audit_records.py` 只供统一审计工具读取：按会话→owner 映射只读扫描窗口内请求记录的两个决策观察键，白名单投影、一次最多 300 份、不写文件；由 `request_binding.GatewayTaskBindingWriter.decision_audit_observations` 以写入器的请求路径定位队列；
`request_experiment_records.py` 是实验对照记录在请求记录里的唯一写入/读取点：能力观察出口拆出 `experiment_record` 追加进 `experiment_records.entries`（record_id 去重、最多 8 条、盖执行代次，回合关闭/停止时抛中断不写），`_execute_gateway_conversation_turn` 在模型回合正常返回后调用 `finish_decision_experiment_turn` 按结构化工具账补写实际用量；跨请求证据只沿授权回执指针回读原请求记录（最多 16 条、编号按文件名规则校验）。普通请求在观察与收尾处都零 I/O；
`request_experiment_promotion.py` 只在本请求 apply 授权回执存在时由收尾调用：锁外只读评估，锁内复读设置核对授权/期限/revision/点模式后经原设置 patch 的完整 CAS 写 thread 覆盖，回执写在 `experiment_records.promotion`（先 promoting，已有即不再试）；
`request_history.py` 负责正文投影、canonical 追加、request/part 去重和原样延迟 repair；
宿主提示（`conversation/host_notices.py`）在这里按本轮发布过的编号取走（提交即已读），进最终元数据 `host_notices` 与 `channel_delivery.host_notices`，
repair 沿同一 `GatewayAssistantTurn.metadata()` 带上；发布在 `request_execution._publish_gateway_host_notices`（用户消息落账后、模型执行前）；
近期产物、追加去重与补写去重经 `MessageStore.recent_projection_report` 逐条倒读，与原 `recent_report` 同窗同错，只保留产物引用或 `_DedupeFacts`，不驻留正文；搜索索引经 `visit_all_report` 两遍正向流式扫描，有坏行时一条都不索引。
`request_prompt.py` 只渲染已取得的事实，历史种子不重读磁盘；已结束历史与压缩摘要只经会话种子在 native/text 准备边界提供，`_conversation_prompt_section` 只渲染操作证据、子代理交付、近期产物和工作索引。
共同的完整行窗口归 `conversation/history_projection.py`，后台历史种子也从会话领域直接调用。
组件没有第二份状态，原持久字段、路径、锁、CAS 与提交顺序保持，调用方不再从旧执行文件取私有入口。

## 流式输出与请求编排

`gateway_parts/stream_writer.py` 维护每请求的缓冲、候选分段及发布顺序；`write_host_notice_events` 是类外的模块函数（类已近尺寸上限），
只经同一事件出口发 `host_notice`，`/progress` 不转发这种 kind；`stream_events.py` 清洗公开载荷，
长思考继续使用绑定 sink 的原归档；`stream_approval.py` 只引用 owner 缓存并沿原 permission bridge 等待。
请求执行器负责绑定 owner/thread、控制和持久提交，流关闭不决定任务成功；结束后保留 chunk 供客户端补读。
正常请求和恢复从 `paths.claimed_request_chunk_path` 取得同一队列路径，恢复不反向加载请求执行器。
`conversation/compact_carry.py` 共用前后台工具快照替换与插话合并/释放编号排除，mailbox 释放时机仍在原调用方。
CLI 增量归档合并及前台延迟 repair 的语义不同，保持各自合同。

## 后台上下文与历史准备

`conversation/background_context.py` 负责有界上下文、结构化任务范围、模型可见 wake 与展示字段排除；
`BackgroundContextRequest` 只声明准备所需的 thread/task/reason/wake，不持有第二份请求状态。
原 `task_runtime_state` 对账仍可能写任务进度，调用顺序不变，不能把模块整体视为纯读取。
`background_history_seed.py` 复用 canonical 未压缩行、相同任务范围及既有 provider 投影，
读取失败返回明确错误并阻止缺历史调用；不消费事件、不推进 Compact，也不提交或投递消息。
二者加载不依赖调度运行时；展示快照仍由原 `background_history.py` 维护。

## 控制请求的执行目录

TUI 的控制载荷复用普通消息 workspace 投影；HTTP、持久回执、Goal 服务传递同一声明。
`workspace_scope.py` 是请求与控制共用的 owner/path 校验；声明没有授权能力。
首次 Goal 通过 store 的原子通道绑定初始化空目录，已有目录保持；恢复不会改写或搬迁旧任务产物。
`control_operation_service.py` 的 v3 摘要签入目录，旧 v1/v2 禁止带此字段；无目录输入仍用 v2，
保证已有回执重试一致。回执不是新 workspace 权威，运行时仍读 canonical thread。

`request_errors.py::gateway_client_error_message` 对 `COMPACT_REQUEST_NON_TEXT` 与 `COMPACT_VISION_SUMMARY_FAILED` 各给专用文案，再落通用 `COMPACT_` 前缀；
后者说明随图摘要失败后同代次下一次压缩会自动改走归档引用，原历史与附件保留，不建议换模型或原样重试。

## 后台工具策略边界

`conversation/background_tool_policy.py` 独占工具目录计算、策略标签与用途展示；显式 request 携带
配置、owner/task 策略、Goal/wake 及投递能力，不读取会话、不产生网络/文件副作用。
`runtime.py` 只消费结果并继续原执行、取消和投递主链。执行器仍是最终权限边界，展示文案不授予权限。
模块可独立加载而不导入 runtime/HTTP；旧实现和无引用的生命周期包装函数已删除，持久旧事件恢复规则保留。

默认 profile 只能枚举核心控制/工作工具，而插件与普通 MCP 代理是随安装变化的开放目录，禁止写进封闭名单。
决策因此多出 `extension_tools` 字段（`background-tool-policy.v2`）：默认 profile 为 `inherit`，
`runtime._background_run_allowed_tools` 构造后台 RunParams 时调用 `ToolRegistry.extension_tool_names()`，
按注册对象类型（`MCPProxyTool` 代理，经与新运行相同的 `prepare_for_run` 同步）把当前已启用插件/MCP 工具名并入白名单；
显式 `background_main_agent_allowed_tools` 或任务 `allowed_tools` 是精确名单，标 `none` 不并入。
owner 禁用表、激活撤销和连接断开仍由注册表与 `runtime_snapshot` fail-closed；定时任务续跑继续返回完整目录。
真实断链（2026-09-24）：子代理生命周期唤醒后的 attempt 只有 17 个核心工具，模型继续调用前台刚用过的插件导出工具，
三次 `TOOL_UNAVAILABLE` 协议违规后整轮中断；修复后由 `test_background_extension_tools.py` 守住。
子代理整合档（`subagent_integration`）与 goal 子代理两档不再手写直属下级管理工具，而是由 `_with_direct_child_controls`
从 `subagents/role_templates.DIRECT_CHILD_CONTROL_TOOLS` 派生，原目录顺序不变、末尾补缺（2026-09-28 补上只读的 `list_agents`，
T3 观察 2）；其它后台档不变，策略收紧仍只做减法，锁测在 `test_background_child_control_tools.py`。
子代理生命周期唤醒片记为宿主事件（2026-09-28，T3 观察 2 的 A）：`_background_model_inputs` 在生命周期续跑时构造回合触发类型
`agent_core/runtime/turn_trigger.TurnTrigger`，事实由 `conversation/lifecycle_wake_event.py` 从唤醒信封字段确定性投影，
经 background_execution → RunParams → RuntimeLoopParams → ToolLoopExecuteParams 传递。原生 IR 当前回合以
`RuntimeFactsTurn(source=host.lifecycle_wake)` 开头，缓存布局 canonical 与文本协议任务节用 `# Host Event` 加固定首句；
推荐区用固定短名单（`list_agents` 第一）；唤醒片保存原生历史时去掉本片的 `prompt.runtime_injection`。`origin_request_ids`
只放真实历史请求，已核实的 Goal 任务来源与无请求编号的唤醒改附有界 `origin_task`。`user_prompt` 仍是原任务，
宿主决策只读 `turn_trigger` 与 `wake_signal`；旧数据不迁移。

## 本地来源与 owner 身份

TUI worker 收到已经持久入队的 `gateway_request_id` 时，直接接原 terminal，不再以前台 PID
快照否认该回执。只有未入队路径检查服务活性；重启不自动复制请求，超时/取消仍走同一协议。

文件队列由 `submit_gateway_ask` 写入精确 `source=cli_chat/cli_gateway`；
`metadata.channel` 在多用户 TUI 中承载 owner provider，不能同时决定本地输出脱敏。
`request_history.py::gateway_request_channel` 只把这两个宿主来源投影为 `chat/gateway-cli`，
流式、final、普通追加和 repair 使用同一决定。保存消息的 channel 供历史重放使用，
请求 metadata 与 thread 绑定仍不变；这不是鉴权或外部主动投递的路由更改。
HTTP/IM/未知来源不能凭 rich transcript 获得私有路径展示，后台外部投递仍由原 DeliveryContext 决定。
标识遮蔽也必须使用同一展示通道：本机私有正文中的独立内部编号照常遮蔽，路径里的 owner/request
不能被替换为“当前空间/当前请求”而破坏地址。外部通道仍先去除宿主路径，再按原策略遮蔽标识。

## IM 管理员身份与聊天内审批

- owner 解析：`request_worker._resolve_request_owner_identity` 在逐用户路由前调用 `admin_channel_identity_for_request`。
- 请求结果审计：`request_execution._handle_gateway_request` 给响应写 `owner_id`；`request_audit_records.request_outcome_records`
  只读、白名单、有界并按编号去重，经 `GatewayTaskBindingWriter.request_audit_outcomes` 给 `audit_records` 的 requests 主题。
- 未绑定提示：`request_worker.admin_binding_hint_for_request` 是 `/admin` 指引的唯一判定（只看开关、全局数据根的密码文件与绑定表，不看执行 agent 的 owner 字段），失败回复经 `request_execution._gateway_user_error`（仅 `MODEL_NOT_CONFIGURED`），`/model` 空列表经 `model_profile_service._admin_hint`。
  该函数的判据全部是结构化字段：`private_channel_identity` 只取认证后的 user_id、`metadata.channel` 与 adapter 给出的
  `channel_chat_type`（p2p/private），本机基础通道一律排除；`admin_channel_identity_enabled` 要求开关开启且 base owner
  为 local/main；绑定表 `user_space/admin_channel_identity.py` 按 `(channel, user_id)` 精确匹配，读失败按未绑定处理。
  命中时返回 base owner。控制作用域的两个 owner 解析入口经同一函数，所以请求与控制的结果一致。
- 控制：`control_service` 把 `admin/approve/deny` 延迟分派给 `admin_control_service.py`，只用 base agent 的 home/config
  和 Gateway 队列，不构造 scoped Agent。`skills` 延迟分派给 `skill_control_service.py`（在 steer/stop 默认路径之前），
  按 `resolve_gateway_scope_owner` 解析 owner，只读写该 owner 的技能提案与自动总结 Skill，回执不含本机路径。`settings` 延迟分派给 `settings_control_service.py`（不带参数只列参数中心常用层级，`all` 列全部参数；列表、计数与搜索都走 `listed_parameters`，不含配置路径/来源/分层/告警这类加载器元数据）：同一 owner 解析，只有完整身份的本机 local/main（含已绑定管理员私聊）可用，读写走参数中心 `settings/parameter_registry.py` 与 `parameter_changes.py`，回执脱敏，普通异常不承诺“没有改动”；总览（`/settings` 与 `/settings all`）在 `_config_warning_lines` 里合并 `AgentConfig.config_warnings` 与 `CapabilityConfig.config_warnings`（先把两个来源压成一层扁平列表再过滤空项，嵌套不超过两层），按来源逐条列出被忽略的配置键，0 条时不出这行；这些告警回显配置值时统一走 `settings/services/_normalize.describe_raw_value`——凭据键只写“已隐藏”，其他键截到 80 字符，`show` 对登记了派生规则的参数（`applied_value`）按默认模型多给一行“实际效果”，`set`/`reset`/`revert` 另附新值在默认模型上的实际效果（`parameter_changes.applied_after_change`）；回显脱敏走 `mask_value` 的结构脱敏（请求头与环境变量只留键名、凭据开关与网址密码遮值），值文字也只由它给出（布尔 true/false、数字照实，与 user_config、`config get` 同一口径，不另写特判；空值在聊天里显示“（空）”），历史行先经 `displayed_change`。`control_operation_service.execute_gateway_control_operation` 在计算摘要、
  按 `resolve_gateway_scope_owner` 解析 owner，只读写该 owner 的技能提案与自动总结 Skill，回执不含本机路径。
  `skill_control_service.execute_skill_control` 按结构化 operation 区分写入和查询的普通异常：confirm/reject/learned_revert/learned_remove 只报告结果未完整确认，提示先查当前状态；查询异常报告暂时读不到。写后追加事件失败不能据异常倒推出“没有改动”，此层不补偿、不自动重放，也不另建事务状态；原服务的可预期失败原因继续保留。
  `settings` 延迟分派给 `settings_control_service.py`（不带参数只列参数中心常用层级，`all` 列全部参数；列表、计数与搜索都走 `listed_parameters`，不含配置路径/来源/分层/告警这类加载器元数据）：同一 owner 解析，只有完整身份的本机 local/main（含已绑定管理员私聊）可用，读写走参数中心 `settings/parameter_registry.py` 与 `parameter_changes.py`，回执脱敏，普通异常不承诺“没有改动”；`show` 对登记了派生规则的参数（`applied_value`）按默认模型多给一行“实际效果”，`set`/`reset`/`revert` 另附新值在默认模型上的实际效果（`parameter_changes.applied_after_change`）；回显脱敏走 `mask_value` 的结构脱敏（请求头与环境变量只留键名、凭据开关与网址密码遮值），历史行先经 `displayed_change`。`control_operation_service.execute_gateway_control_operation` 在计算摘要、
  写回执之前，用 `control_commands.persisted_control_command_text` 把密码换成 `******`；明文只随内存中的 command 交给执行服务。
  `show` 另有四个可选的参数元数据行（单位/范围/归属模块/读取方，只显示有值的，来源 `settings/parameter_metadata.py` 的自动推导，见 02-progress 2026-10-01 条）。
`internal`（`/settings internal <关键词>`）只读查代码常数：`settings_control_service._internal` 调 `settings/constants_catalog.search_constants`
（读随包 `config/constants_catalog.json` 投影，权威位置是源码那一行；**目录不存行号**，显示的文件:行由运行时 `locate_line` 按名字只读打开那一个文件定位，
定位不到只显示文件，不扫描整个包；目录唯一失效时机是常数增删、改名、改值、改说明或改单位/类别），按名字/说明/文件搜索显示文件:行、值、单位、类别、说明；`control_commands._settings_command` 词法与 search 相同。

  `show` 另有四个可选的参数元数据行（单位/范围/归属模块/读取方，只显示有值的，来源 `settings/parameter_metadata.py` 的自动推导，见 02-progress 2026-10-01 条）。参数中心登记表自 P17（`worker/ds2-registry-sources`）起带来源维度：每条参数有 `source`（agent/capability/runtime_guard），search/view/history/revert 三来源全覆盖；`show` 加“来源：<source>_config.yaml”行，非 agent 键运行值走 `running_value`（从随包文件实时读）；写入口 `parameter_changes._write_target` 按来源重定向到用户配置同目录 `<source>_config.yaml`，`_effective` 按来源选正式加载器回读校验（capability→`load_capability_config`、runtime_guard→`runtime_guard_policy`），写后回读不一致恢复原文件并记 settings-changes 账本，不另设写入路径。

  `show` 另有四个可选的参数元数据行（单位/范围/归属模块/读取方，只显示有值的，来源 `settings/parameter_metadata.py` 的自动推导，见 02-progress 2026-10-01 条）。参数中心登记表自 P17（`worker/ds2-registry-sources`）起带来源维度：每条参数有 `source`（agent/capability/runtime_guard），search/view/history/revert 三来源全覆盖（log_analysis_config.yaml 已于 2026-10-01 删除，见 `worker/ds2-del-log-analysis`）；`show` 加“来源：<source>_config.yaml”行；写入口 `parameter_changes` 仍是唯一一套——agent 写在用户配置（user_path），capability 写在运行时实际读取的那份文件（`capability_config_for_agent` 同一路径，由 `capability_config_path_for` 解析，文件不存在时新建、只写被改的键），`_effective` 按来源选正式加载器回读校验（capability→`load_capability_config`、runtime_guard→`runtime_guard_policy`），写后回读不一致恢复原文件（或删除新建文件）并记 settings-changes 账本；runtime_guard 运行时没有用户覆盖层，修改一律拒绝（PARAMETER_SOURCE_READ_ONLY），`running_value` 对 capability 按运行时路径读（owner 有覆盖时显示覆盖值）、对只读来源显示随包默认并标“（随包默认、不可覆盖）”。
  总览与 `all` 视图的配置告警：capability 来源由 `execute_settings_control` 经 `capability_config_for_agent(base_agent)` 取得后显式传给这两个视图（主配置对象上没有 capability_config）；文件不存在时是默认实例，不出告警行。
- 审批：`request_execution._gateway_request_interactive_approvals` 在客户端声明 `tool_approval`，或服务端核实为已绑定的
  管理员私聊且执行 owner 为本机管理员时，开启原 `StreamApproval`。`http_handlers._read_public_progress_events` 把
  `permission_requested` 投影成 `{kind, tool, summary}`。`/approve`、`/deny` 经 `pending_tool_approvals` 核对以下各项，
  再用 `write_gateway_permission_decision` 写唯一决定文件，由原等待方核对 binding：
  - 本会话开放回合；
  - owner 一致；
  - 请求号一致；
  - 事件发布于本次认领之后；
  - 该审批尚未有决定文件。
- 适配器：`adapter/manager.route_message` 对命令目录声明 `sensitive_input` 的命令不建持久入站记录，在一次性线程里直接
  POST `/ask` 并回复结果。其余消息仍按原持久状态机处理。设计见 `docs/design/ADMIN_CHANNEL_IDENTITY.md`。

## 异常回合历史

`request_execution.py` 在同一 Gateway 用户回合内仅用内存回调携带已评估标记与能力展示选择；
宿主回合编号来自原 `execution_attempt_id`（缺省 `request_id`），不借用每次 `agent.run` 可轮换的 DB attempt。
`request_context.py` 只在原 Compact 调用传该面，`compact_provider_surface.py` 用当前请求身份、工具快照、
必需动作和连接版本复核后生成动态 Skill 名卡及原生 schema；失效清空携带值，仍保持本回合已评估，
后续重试不重复调用 Jev。动态展示沿 typed `RuntimeFactsTurn` 进入摘要请求，不挪进稳定缓存前缀；
手动 Compact 和新请求没有内存载体时继续原默认面。该选择不进入会话持久状态，也不授予执行权。

Gateway 的同一活动请求与后台工作片各自持有 `RunParams.runtime_rejected_actions`，Compact 重建参数时共享原列表。
该宿主内存只记录用户拒绝/取消的工具名和参数指纹，沿公共运行参数进入原审批判断；不从模型历史重建，也不承接批准。
新调用默认独立，子代理由自己的 attempt 持有；它不是持久授权表，不能替代 `/stop` 或 Goal 状态。

`RunParams.partial_turn_callback` 由调用宿主绑定精确 owner/thread/request。共享工具循环在异常退出前
把当前 IR 交回原宿主，再抛回原异常；Gateway 使用 `_persist_gateway_partial_result` 复用普通 final
和 `message_repairs`。正常返回的 user-stop 也经过同一历史出口，频道投递仍静默。
空正文原生信封不是用户回复；工具缺结果时只记录未知，不重放命令、不伪造成功、不建立第二份会话历史。

后台 `BackgroundRunRequest.conversation_turn_id` 为本次宿主执行分配独立编号，task/wake/工具身份不变。
`_persist_background_native_turn` 在原 transcript 写空正文 native 行，公开 final 共用编号，模型投影只回放一次。
公开投递重试沿冻结 metadata，不触发第二次模型调用；窄范围审计事件保留原隔离协议，不纳入普通续接。

## 受管命令完成交接

`cli/gateway_lane_retry.py` 管理会话车道的 typed 失败退避：普通错误记录单调时钟 retry-after，
本地缺模型/无效模型引用则等待当前 thread 配置恢复；环境级故障（`backends/errors.is_provider_environment_fault`，
缺模型先归配置等待）与额度用完（车道这层显式并入，按 `conversation/compact_guard.is_provider_quota_failure` 判定，含压缩调用撞额度的包装）按车道暂停，`thread_model_fingerprint` 变化立即放行，否则 60 秒起翻倍、封顶 900 秒探测一次，
探测失败翻倍、成功清除，取指纹出错按未知只等探测，暂停与恢复各打一行 `[gateway-lane-retry]`；`gateway_loops.py` 只规划、执行与记录诊断。
`thread_model_selection.py::thread_model_is_configured` 复用 owner 校验及规范引用，后端工厂共用
`model_configuration_missing`，不建立默认模型或第二份配置。配置读取失败只影响精确车道。
候选数只补偿同 owner 的失败条目，保留后排健康会话；进程内短锁保护共享字典，网络不在锁中。
冷却不改持久状态，成功/owner 淘汰后删除，不用 sleep 占线程，不干涉正在执行的慢模型。
会话 scheduler 遇同一 typed 本地配置异常时仅释放 claim，不消费 wake、不把 active Goal 改成 blocked，
不累计周期策略退休次数；已暂停/受阻的旧目标仍需显式恢复。其它错误维持原行为。

`conversation/process_events.py` 复用受保护 ProcessSessionStore 与原 ConversationStore wake。
工具执行器注入不可变收件地址，原 tick/安全点收割真实退出；先去重入队，再确认发布。
owner 发现层签名进程记录，不因热缓存淘汰丢唤醒；显式停止不重启，子代理仍走直属生命周期。

## 中断与持续目标

主资源停止的源码接线遵循 Goal→task→Gateway T：先结束入口 T 临界区，再持 Goal 锁串行显式恢复，
任务锁内由 `conversation/task_resources.py` 校验正式运行绑定，调用 `runtime_db/run_cancellation.py` 关闭原执行轮权限。
热请求缺失或过期的绑定不借用持久主链当前 attempt；无热请求才从原任务唯一主链定位。
同一任务临界区写停止状态并通过 `tooling/process_resource_stop.py` 冻结后台清单，随后暂停原 Goal；耗时清理在全部控制锁外。
后台 claim 领取前登记原命名中断，运行绑定前再检查，旧片不能因显式恢复而开始新副作用。
冻结/PTY 部分失败保留固定回执并报告未确认。`freeze_task_resources` 在原 task/creation 边界组合主与原子树，
异步 worker 只消费 batch，不持 agent 或重新选择后来恢复的孩子；子树由 `subagents/cancellation.py` 准备。
持久主控制短读 T 后释放，再进入 creation→子 Goal；跨进程 runner 沿原 session 心跳转交精确取消，宿主退出单独核对。
无持久 task link 的热请求同样可能已有 RuntimeDB main。控制在 T 内 fresh 读取正式绑定并关闭发布门，释放 T 后才等待 task guard；
再核对 canonical link/Goal 尚未晋升后关闭精确权限并冻结。错代次、不可读、未发布或已晋升不能当空任务，也不能追随 current attempt。
direct/plain/TUI 由 `conversation/local_run_control.py` 接收同一 core 回调；每条 job 原子发布独立句柄，Compact 复用句柄。
本地停止在原 task guard 内再读真实绑定；启动前中断、结束后的迟到回调以及旧新消息隔离均由该调用句柄协调，持久权威仍归 RuntimeDB。

`control_service.py` 区分显式 `/interrupt` 与 `/stop`：前者保留 active Goal 及原 task，
经原 owner wake 去重续接；后者暂停目标并收停子树。`request_execution.py` 和 task transition
锁维护 exact attempt，迟到取消不覆盖活动目标的新执行。`request_errors.py` 将绑定冲突独立报告，
不把完好的会话历史误报为无法读取。前后台共享 canonical task/history，不新增恢复会话。
`conversation/goal_progress_fuse.py` 按工具调用、Goal revision/status 与任务状态快照判断空片；计数保存在 Goal metadata，达到配置上限后复用 `paused` 状态并落 `GOAL_CONTINUATION_NO_PROGRESS`。
`gateway_parts/goal_control_service._resume_goal` 显式恢复时清计数、原因和旧 host notice，再经 `goal_runtime.py` 发布 wake；用户新消息只重置计数，不隐式恢复目标；Gateway 前台在 `request_execution._execute_gateway_conversation_turn` 写入用户消息成功后
调用 `reset_goal_progress_fuse`（默认保留暂停原因，写入失败不清），Goal 自动续跑片走后台 wake，不经过这里。
网关前台车道带 `carries_user_input`，排队和执行期间在 `conversation/run_claim` 登记“用户回合在场”；`background_goal` 记账时遇到用户回合在场的空片不计入（C5/O4 用户消息先处理）。读“在场”和落账都在 `run_claim.user_input_turn_gate` 持有的车道闸里完成，登记（+1）也要过同一把闸，锁顺序是车道闸 → GoalStore 锁（C5 剩余竞态）。
后台输入使用原 task 邮箱及持久消息回执；`control_service.py` 核对同会话执行 claim，
TUI 的背景 task ID 仅作 expected-target 提示。`runtime_db/repository.py` 在新 attempt 成功取得执行权后
同事务重开旧 TaskRun 并追加事件，不把历史关闭状态当作当前状态，也不绕过原执行锁。
后台 `_run_params` 沿用精确 task 作为输入 request ID，scheduler 独立 run ID 不变；否则核心自动编号会使邮箱与模型认领不匹配。
`goal_recovery.py` 只分离多个未结束 Goal 的共享冲突；已完成历史不阻止当前目标沿原任务恢复。
`runtime.py::_goal_runtime_context` 先读取同线程精确 Goal，再让 `_background_request_objective`
排除已核实的持久 task 输入编号；普通请求没有消息仍是错误，不按编号前缀或自然语言猜归属。
`runtime_mixin.py::_bind_main_agent_authority` 成对回填数据库的 run/attempt，当前消息 `request_id` 保留。
宿主恢复发布区分 invocation 消息与实际 run，Compact 再入不以已绑定 run 替换 invocation；工具门不解析身份别名。

## 模型统计投影

`stream_writer.py::BufferedChunkStreamWriter.write_model_metrics` 发布 `model_metrics_updated`，
只含统一白名单数字。前台 TUI 直接消费；后台和子代理通过所属 `ConversationThread.model_metrics`
的数值快照读取。调用账本仍为权威，不新建收费账或模型状态机。详细口径见 [TUI 规范](../../design/TUI_DESIGN.md)。

## 未配置模型与当前调用身份

随包配置不预填协议、模型名和接口地址。`backends/factory.py::get_backend` 对空配置创建未配置适配器，
允许 Gateway/TUI 设置入口启动，但模型生成与工具能力探针返回 `MODEL_NOT_CONFIGURED`，不请求网络、
不回退到其他服务。`request_errors.py` 将其投影为明确的 `/model` 配置提示。
`status_rendering.py` 仅生成 Gateway 健康事实；`tooling/gateway_status.py` 绑定当前执行配置生成
`caller_model`，不再返回易与当前会话混淆的启动默认模型。用户显式保存的模型选择保持不变。
`status_rendering.render_gateway_status` 另在 state.json 的 `unidentified_stale_attempts` 大于 0 时输出
`gateway unidentified_stale_attempts=N`（`_append_unidentified_stale_attempts`），只投影 Gateway 启动写下的计数，
不查 runtime.db、不结清；CLI `my-agent status` 的 Gateway 段与 `--json` 载荷同源同规则。
GET `/status`（`http_handlers.handle_status`）除 `loop_health` 快照外另带 `usage_accounting` 段：`unaccounted_probe_attempt_count`
（`backends/http.py`）与 `unknown_purpose_keys`（`conversation/store_usage.py`），都是进程内只读计数，直接读内存，不进 owner 审计。

## 2026-09-14 R291 收口待重试事实必须进入硬事实发现层（否则恢复链跑不到）

**问题（本轮自查发现）**：runner 终态收口的待重试事实落在子代理 canonical task 的 attributes 上，
而 Gateway 的 reconcile 车道只扫"硬事实 owner"（`_owner_has_hard_facts`）。收口写库失败或
"收口后通知前中断"时，run/task 都已是终态、也**没有** pending wake 信号，因此该 owner 不构成硬事实
——待重试事实虽然持久化了，却永远不会被推进，恢复链形同虚设。这是"持久化了但没人来读"的可达性缺口。

**修法（结构化投影 + 发现层同一个判据）**：

1. `build_owner_agent_projection` 增加结构化布尔量 `runtime_closeout_pending`（权威仍是 canonical
   task 的 attributes；投影只是让 owner 级扫描不用猜 workspace slug）。
2. `_has_unfinished_subagent_run` 除 `_UNFINISHED_RUN_STATUSES` 外，把
   `runtime_closeout_pending=true` 也算作未完成硬事实 → owner 重新进入 reconcile 车道，
   `recover_pending_closeouts()` 才能补收口与补通知。

**边界**：只投影一个布尔量，不把 WAL 全文写进 owner 投影；终态且无待重试收口的 run 仍不是硬事实
（反向用例固定），避免每次 reconcile 无意义扫全量 owner。

## 2026-09-13 R283 JSONL 记录边界统一为物理 LF（真实事故修复）

**事故**：子代理 transcript 的 JSON 字符串里含 U+0085(NEL)，`path.read_text().splitlines()` 在 NEL
处把一条完整记录切成两条 → 2026-09-13 三个 child（`subagent-1789309101-d6832a68/-72be5b55/-ec2d50a9`）
的 `runner_result`/`final_report` 报 `conversation transcript is unreadable`，`append_message_once`
因 `recent_messages_report` 的 load_errors 抛 `DataCorruptionError`，整个 child 判 FAILED。
同一批文件按物理 LF 读：175/162/154 条记录、0 错误；按 `splitlines()` 读：190/163/158 行、19/2/5 个 JSON 错误。

**修复边界**：唯一实现 `common/json_io.py::jsonl_lines()`——只按物理 LF 切记录（末尾容忍一个 `\r`），
保留字符串内的 NEL/U+2028/U+2029/VT/FF/FS 等字符；**不清洗字符、不吞坏行**。真正的半行、截断、
非法 JSON、非对象行仍然逐条产生结构化 `load_errors`（守卫测试两侧都锁）。所有 JSONL 读取点统一改用它，
包括会话账本全量/尾部倒读、协作账本、审计账本读取与重写、memory_archive 各分片、gateway history/late/
http 事件、takeover readiness、CLI resume、identity/daily memory。会按行重写文件的路径（审计清理、
task workspace 摘要同步）同样改用它，避免"读时切开、写回落成 LF"的静默改写。

## R279 复审补丁：声明级归属、整封 envelope 与就绪预算

- **归属只读声明**：`background_delivery.background_route_ownership(channels, channel)` 返回 `local`（transcript 路线，
  canonical 即交付）/ `external`（部署声明过该通道且声明支持 proactive）/ `undeclared`（未声明，永不外发）。
  它必须读 `declares_channel()` + `declared_proactive()`，**禁止**改用 `supports_proactive()` 这类
  受 adapter 生命周期影响的探测——否则一次暂不可用就会把外发义务抹掉、吞掉通知。
- **义务不可被能力抹掉**：`external` + 有 target ⇒ `_background_delivery_obligation` 为真，唤醒
  `wake_handled=false`，冻结整封载荷等重投；未声明通道不欠外发但必须留 canonical 记录。
- **整封 envelope 冻结**：`cache_pending_wake_delivery` 的载荷是 `wake-owner-delivery.v2`
  （正文/`delivery_artifacts`/`assistant_commentaries`/`evidence_refs`/`message_metadata`/
  `external_sent`/`receipt_id`/`ownership`）。触发条件只有两条：外部义务未完成，或该路线本该靠 canonical
  交付却没落账。`external_sent=true` 的重投**只补落账、不二次外发**；`cache_pending_wake_delivery` 返回
  None（唤醒不存在/已非 pending）时冻结不算成功。
- **就绪预算**：`gateway start --ready-timeout`、`gateway restart --ready-timeout|--timeout` 决定
  `_gateway_ready_budget_seconds`；只改等待时长，不改 `gateway_readiness` 的判据与 exit code 语义。

## R279 后台答复的 canonical 记录与外部投递解耦

- **任务终态与交付分离**：pending筛选保留通过原`cached_owner_delivery`校验的冻结信封；执行入口先准确回读pending身份，再尝试冻结重投，普通过期任务判断只决定是否允许重新工作。能力预扫后的第二次回读及缓存识别仍保留；取消抑制和是否确认wake继续由原交付层读取当前任务与真实回执裁决。
- **canonical 记录不再由渠道能力决定**：`conversation/background_delivery.py::record_background_response` 只要拿到模型产出的
  可交付正文（非空投影或附件），且该路线以本地权威会话为交付面（`transcript` 路线）或**本来就没有外发
  目标**（未注册渠道、无 target），就必须把 final 写进所属 thread。渠道能力只决定"能不能外发"，
  不决定"要不要记账"；未注册渠道继续 fail-closed，`DeliveryService._prepare` 仍返回
  `not_applicable/CHANNEL_PROACTIVE_UNSUPPORTED`，绝不因为渠道名像 IM 就打开一条新外发通道。
- **欠外发却没送达的正文冻结在唤醒上**：`cache_pending_wake_delivery` 的适用范围从"审计容量通知"扩展到
  "任何有外发义务但未 `sent` 的唤醒"。这类唤醒**不确认**（`wake_handled=false`），下一 tick 由
  `_execute_wake_signal → redeliver_cached_wake` 只重投冻结正文，**不再花一次模型轮**；重投再次失败时
  冻结载荷保持不变，不允许退化成重跑业务。有外发义务的真实 IM 路线保持原有边界——失败草稿不写进本地
  transcript，靠冻结重投兜底。
- **唤醒确认是结构化事实判定**：`background_delivery.background_owner_delivery_committed` 不按事件类型默认返回 True。
  只有 `delivery_status == "sent"`，或"没有外发义务且 `BackgroundDeliveryCommit.persisted` 为真"才算
  完成；两者都不成立的唤醒留在队列里重投。投递层显式 `suppressed` 的正文既不外发也不落账。
- **审计回执不得冒领**：`_record_transcript_audit_refs` 只在 `transcript_route` 为真时写；外发路线失败
  的报告不能把 canonical 追加当成"已上报"，否则审计台账会记下一次并不存在的交付。
- **`_record_background_main_reports` 日志必须带真实投递事实**：payload 包含
  `delivery_status`/`delivery_reason`/`wake_handled`/`commit_kind`/`message_id`/`response_chars`/
  `task_status`/`route_ownership`。只打印 reason/task/thread 会让"答复到底有没有出去、是不该发还是没发
  成"无法事后复原（R279 真实故障的排障盲区）。`BackgroundDeliveryCommit` 与报告上的
  `route_ownership` 是这条链路的唯一结构化事实源，日志与报告都从它们投影。

## R274 scheduler 只读路径的锁边界（GW-03 收尾）

- **只读投影一律走 `SchedulerRepository._store_snapshot()`**：锁外读一次字节 + 解析，锁内只用一次
  `_store_stat_key()` 复核"这份字节仍是当前文件"；复核不过或探针不可用才退回锁内权威读取
  `_load_store_unlocked()`。覆盖 `queued_runs`（每个调度 tick）、`list_jobs`、`get_job`、
  `active_runs_by_job`、`corruption_report`、`runtime_snapshot`。**禁止**在这些路径上恢复
  "锁内 `_load_store_unlocked()` + 全量逐条解析"。
- **写路径不适用**：`_mutation_scope` 必须保持锁内读-改-写（claim/heartbeat/finish/reserve 的 CAS 语义），
  它是已测量的残余（N=10000 条 run 时锁持有约 21ms，调用频率为每个调度事件一次），本轮未改。
- 单次读者用 `_probe_store_bytes(..., digest=False)`：这类读者不复用结论，摘要算出来没人比对，
  4-5MB 账本上 blake2b 要几毫秒。**跨调用缓存（waiting 投影）必须保持 `digest=True`**，它的命中判定
  依赖内容摘要兜住"同 stat 不同内容"。

# Gateway Structure

## R272 合法排队必须有结构化等待信号

- 请求因准入限流(`global_inflight`/`user_inflight`/`conversation_busy`)或恢复退避留在 inbox 时，
  worker 每次扫描都会在**请求文件本身**写 `admission_wait_at` + `admission_wait_reason` +
  `admission_wait_count`（首次还写 `admission_wait_since`）。**禁止**在这条路径上写
  `status`/`lease_heartbeat_at`/`lease_started_at`/`lease_epoch`/`execution_attempt_id` 或任何模型字段——
  等待只证明"队列条目仍在合法等待准入"，不得伪装成已认领或模型在推进。
- 写入只做**节流**（`_ADMISSION_WAIT_REFRESH_SECONDS`），**没有累计等待上限**：健康网关只要还在证明
  "仍在合法等待"，等待就不能因为总时长被判失败（慢模型/长回合占用车道是正常工作状态）。**禁止**加
  "等够多久停止续期"的到点策略——那等于"前台报失败、后台照常执行"的隐式语义。若将来确实需要用户可选的
  等待截止策略，必须单独提案，不作为 bug 修复的默认行为。
- 客户端不需要新字段：它已经按 chunk/inbox/processing 三种文件的活动续期，因此这些写入天然成为
  "合法存活"信号。收口只来自**权威事实**：网关停写（真失活）→客户端按自己的空闲窗口收口；取消→队列
  条目消失→同样收口；权威终态→读到终态记录；崩溃恢复→新网关继续写，真死则停写。**禁止**改成"队列
  文件存在就无限续期"（那只证明文件在，不证明有人在推进）。
- 没有进队时间戳的老请求/旁路生产者：第一次写等待信号时必须把**改写前的文件 mtime** 钉成
  `created_at`，否则排序回退用 mtime 会让它每轮都被挤到更后面（自己制造饥饿）。
- `GatewayAdmission.try_acquire_report()` 是唯一的结构化准入判定（空串=已获取），`try_acquire()`
  只是它的布尔包装；新增准入分支时必须同时给出原因码，禁止再从调用顺序推断原因。

# Gateway Structure

## 插话随失败调用退回、后台目标收尾（2026-09-28，分支 `claude/be-steer-loss`）

- 模型调用失败即退回：`tool_model_generation._generate_with_wall_timeout` 在一次调用抛异常后（含墙钟超时、用户停止；
  流中止换成合成回复、上下文超限走原恢复链，这两类除外），按**这次调用编号**调
  `runtime.guidance.restore_turn_input_after_failed_provider_call`：提交批次记 `rejected`，回执回到本尝试的 `reserved`，
  清掉在途编号 `_guidance_submission_id`。失败调用的回复从未被采纳、插话也没进历史（后端 `store: False`，不存服务端
  会话），所以同一尝试的重试按新调用编号重新提交，模型只看到一次。当前在途已是别的调用时不动。
- 重试守卫：`active_turn_input_has_unconfirmed_delivery` 只看在途提交编号。已注入未提交的预留、以及失败调用退回的预留
  都不再挡住模型轮瞬断重试和物理超时重试。进程崩溃来不及退回，仍按提交不明处理，不自动重发。
- 后台目标收尾：`input_delivery_service._input_target_lifecycle` 在目标回合没有 Gateway 请求文件（定时任务 `srun_*`）时，
  改按会话任务链接判断：`task_state.conversation_task_link_is_terminal` 为真才算终态，读不到或未终态（包括两次尝试之间）
  一律按未知处理。周期对账因此能把终态目标里未认领的插话拒绝并转成下一轮请求。以前这类回执永远停在 `active_pending`，
  TUI 会一直轮询。
- 回归：`test_steer_delivery_recovery.py`。

## R270 插话三段状态：排队 / 已提交 / 已确认

- 插话（active turn input）有**三个**彼此独立的结构化边界，展示层必须分开表达，禁止合并成一个"已送入"：
  · **排队**：`steer_added`（`enqueue_active_turn_input`）——已进入 Gateway 收件队列，还没进 prompt。
  · **已提交**：`active_turn_input_submitted`（`mark_injected_turn_input_submitted` →
    sink `submit_active_turn_input`）——账本已 committed `submitted`、提供方调用即将发出。
    它证明"这批输入进入了这次 prompt"，**不**证明模型处理过、**不**结算回复欠账、**不**清任何回执。
  · **已确认**：`active_turn_input_consumed`（`acknowledge_injected_turn_input`，发生在整次模型响应
    返回之后）——唯一可以清等待项、写回复欠账、写 guidance transcript 的边界。
- 身份只用 `channel_message_id`（→ guidance metadata → 事件 `client_message_ids`）+ `request_id` +
  `provider_call_id`；**禁止**按正文匹配、按长度或顺序猜消费。正文只用于展示与重连重放，并受
  `BACKGROUND_TRANSCRIPT_TEXT_LIMIT_CHARS` 约束。
- 展示规则（TUI）：已提交后用户消息**立刻**按原提交序号进入可见历史（`created_seq=pending.seq`），
  等待区改成"已送入当前回合，等待模型回应"且不再重复正文；已确认只收起标记，**不得再插第二行**；
  回合终态仍未确认时降级为"已送入但未获模型确认；不会自动重发"；Gateway 入口回执收成 `terminal_unknown` 后，
  客户端解出 `UNCONFIRMED`，停止对账、撤下等待项，历史写一行“未获模型确认，不会自动重发”。重连靠持久事件重放
  （`active_turn_input_submitted` + `active_turn_input_consumed`），按块 ID 去重，不丢不重。
- 禁止事项：不得把已提交当成已消费（会让回复欠账提前消失）、不得为了显示提前置 `consumed`、
  不得自动重发结果不明（在途或进程崩溃）的插话。调用已明确失败的批次按上一节退回预留，由同一尝试的重试重新提交，
  这不算重发。

# Gateway Structure

## R269 两类缓存的绑定与原子性（验收反馈 A/B/C 的合同）

- **owner 事实缓存必须把 kind 与 signature 绑在同一份快照上**：先取"判定前签名"→ 现读判定 → 再取一次签名，
  两次一致才允许写缓存；不一致说明判定期间 owner home 被改写，本次结论可能是旧快照的，**有界地**用新快照
  重判一次（最多一次，禁止无界重试），仍不一致就只返回结论、不写缓存（下次现读）。**禁止**回到"先判定、
  后签名"的顺序——那会缓存出 `(kind=none, digest=有新 wake 的状态)` 这种从未同时成立的组合，后续按摘要
  命中它，最长 `_FACT_TTL_SECONDS`（600s）看不到新 wake。计数 `racing`/`unstable` 用于观察该路径。
- **waiting 投影的命中判定与 LRU 更新必须同锁原子**：投影缓存是多 owner 共享的（不同 owner 的 store.json
  文件锁互不互斥），上限只有 `_WAITING_PROJECTION_MAX_ENTRIES` 条。**禁止**"先 lookup 释放锁、再单独
  move_to_end"——中间任何其它 owner 的写入都能把该 key 挤掉，随后 `move_to_end` 直接 KeyError 冒到等待任务
  对账路径。唯一入口是 `_lookup_waiting_projection()`：读条目 + 核对 stat 键 + 核对内容摘要 + 提到最新，
  四件事同一把锁内完成，并区分"有条目但摘要变了"（guard 回退）与"没有条目"。
- **坏探针 ≠ 坏账本**：`runtime_snapshot` 锁外解析探针字节失败时（旧字节/瞬时截断），必须退回锁内权威读取
  `_load_store_unlocked()`，不得直接把 `unavailable` 返回给调用方；只有**当前**账本本身不可读才允许
  `unavailable`。三种情况（复核不通过、探针为 None、探针解析失败）走同一条回退路。

# Gateway Structure

## R267 scheduler status 的锁内全量解析边界

- `scheduler/repository.py::runtime_snapshot`（模型 `scheduler status` 的唯一实现）**禁止**在持锁期间做
  store.json 的读取、JSON 解析或逐 run 解析。正确形状是：锁外 `_probe_store_bytes()` 读一次字节+摘要 →
  锁外 `_load_store_from_bytes_unlocked()` + `_runtime_summary_from_store()` 算出字段元组 → 锁内只用一次
  `_store_stat_key()` 复核"探针字节仍是当前文件"，通过即返回锁外结论。
- 复核不通过、探针为 None（文件缺失/不可读）或解析异常时，一律退回锁内权威读取 `_load_store_unlocked()`；
  返回字段（state/health/active_jobs/paused_jobs/active_runs/load_error_codes/schedule_kinds）必须与改动前逐字一致，
  坏账本仍返回 `unavailable`。jobs 侧必须保持 `list_jobs(include_deleted=False)` 的同源同过滤（`schedule_kinds`
  不含已删除 job），runs 侧必须保持 `_parse_run(raw)[0] is not None and status in _ACTIVE_RUN_STATUSES`。
- 这条路径**不新增缓存**：单次调用绑定单次读到的字节，因此不需要 waiting 投影那套跨调用摘要比对；
  跨调用复用会重新引入"投影与当前字节不一致"的风险，不要再加。

## R265 两类扫描缓存的边界

- `scheduler/repository` 的 waiting 投影缓存：键=(store.json 路径, owner 身份)，命中需**锁内 stat 键 + 锁外探针 stat 键 +
  内容摘要(blake2b-128)** 三者一致；行数>512 或条目>4 不缓存；解析异常/身份不符/文件缺失一律回退 `_load_store_unlocked()`。
  **禁止**把内容摘要换成"只看目录/文件 mtime"——那会重新引入"等长原地改写不失效"的错判。
- `owner_wake_discovery` 的事实判定缓存：键=owner home 下**判定实际读到的路径**的逐条目 (mtime_ns,size,ino) 折叠摘要 +
  时间边界；命中前提是签名一致且未过边界。**禁止**为了提速删掉逐条目 stat（目录 mtime 不足以捕捉原地改写）。
  可调旋钮只有 `_FACT_TTL_SECONDS` 与 `_FACT_MIN_CACHED_SECONDS`，两者都是纯性能参数、不改变结论。
- 发现页的安静依据（`_ActivityDiscovery._settled`，每个 owner 一条、只在内存）：两次隔开一个读缓存最长复用时间（60 秒）的
  完整探测签名相同、结论是 none/soft 且没有未核清的来源，此后到最早重判时刻之前只重算签名。
  - 签名是 `_owner_proof_digest`：完整探测读的每个文件都按 设备/inode/大小/写时间/ctime 计，原位恢复旧内容也算换代；
    `-wal` 有内容才计，且不看 ctime（以 root 运行时只读打开也会改它）；消息只看 `messages`、`threads` 两个目录的代次
    （同 `curator_dispatch.dispatch_stamp`）。谓词新增读源时必须同时加进这里和 `_owner_fact_signature`；
    没读完、读不出或取决于签名之外状态的判定必须置 `_FACTS_UNSETTLED`。
  - 到期行每圈照读照布防，一页一次（`quiet_due_page`）；同一快照里核对来源登记标记，整圈的（`event_source_discovery_v1`）
    或该户自己的有一个就行。**不要**只等整圈的：1,100 户的网关每圈都有几户正忙，它可能一直不来；也不要只认自己的：
    整圈完成之后才建的户没有自己的标记。
  - 排队次序和 75ms 分片不变，签名轮到该户才算；先读事实，安静了才算第一份签名，忙户不付签名的钱。
  - 随时间翻转的结论一律由判定给出绝对时刻（含每天收尾的整点）；满 600 秒后轮流兜底完整重读，每页一户。
  - 表满时不挤掉仍成立的依据，未入册的户照旧完整探测。
  - **禁止**让已订阅目录通知的 owner（macOS）走这条路：它只因事件或抽查才被看到，必须完整探测并重新订阅。
    Windows 的 ctime 是创建时间，不建依据。
- 两侧都必须保留结构化计数与告警事件（`_WAITING_PROJECTION_STATS`/`scheduler_waiting_projection_guard`、
  `_OWNER_FACT_STATS`），异常路径要能看出来；缓存丢失只应让成本回到改动前。

# Gateway Structure

## R263 就绪判据的记录优先级与心跳代际

- `gateway_readiness` 仍是**唯一权威**；记录选择由 `_record_precedence`/`_record_replaces` 显式决定，
  与读取顺序无关：state 越过 starting 占位时 state 权威（后台周期心跳不得把 failed/http_server_error
  改写成 ready）；state 仍 starting 时允许 heartbeat 的 running 胜出（发布顺序 HTTP bind→heartbeat→state）。
  **不要**恢复"running 优先"的旧梯子，也不要新增第二套判据。
- 心跳载荷现在带 `started_at`（写入函数内部从同 pid 的 state/旧心跳继承，取不到写 0.0 = 兼容"无法证明陈旧"）。
  改心跳写入时不得改调用方签名（历史踩坑：签名漂移会被 `except Exception` 吞掉并挂死等待）。
- `_GATEWAY_FAILED_STATUSES` 含 `http_server_error`：HTTP 服务线程已死属服务自身失败。

# Gateway Structure

## R261 就绪判据的唯一权威

- **ready 只在 `status_rendering._gateway_record_facts()` 定义一次**：state/heartbeat 任一记录 pid 匹配、
  代际校验通过、`status == "running"`。`_readiness_state()` 再把进程存活合进来得到四态。
  任何新调用方都必须走 `gateway_readiness()` / `wait_for_gateway_readiness()`，**不得**再写
  "PID 活就算就绪"的第二套判据。
- 代际锚点 `gateway_generation_anchor()` 只读 PID 记录的结构化时间字段（started_at/spawned_at/ISO updated_at），
  **不得用文件 mtime** 推断代际；容差 2.0s 是既有契约，不要在别处复制或改动它。
- `cli/gateway_process.py` 仅转发导入上述判据（`__all__` 导出），其 HTTP bind → heartbeat → state 的发布顺序
  与 `cmd_gateway_start` 退出码语义是硬约束。

# Gateway Structure

## R258 owner 目录快照的边界

- `discover_owner_home_page` 现在读**有界快照**（`_OwnerHomeSnapshot`）：命中条件 = 结构签名一致
  且未超 `_SNAPSHOT_TTL_SECONDS`(30s)；缓存条目上界 4，进程重启即为空。快照只是查询投影，
  不得被当作权威 owner 台账；owner 事实（policy/wake/curator/账本）永远逐盘现读，不进快照。
- 游标是排序键 `(provider, kind, owner_id)`，不是下标：改分页实现时不得把它换成 offset，
  否则新增/删除 owner 会导致丢项或重复。

# Gateway Structure

## R256 启动就绪的边界

- `cli/gateway_process.py` 的就绪判据是"**state 或 heartbeat 任一**匹配 PID 且声明 running"，
  并在 `_wait_for_gateway_start_ready` 里额外要求 `started_at` 属于本次 spawn 之后这一代
  （`_record_is_current_generation`，容差 2 秒；缺字段的旧格式按兼容处理）。不要改成"两个文件都要匹配"，
  那会制造新的竞态；也不要把代际校验搬到心跳侧。
- `gateway_parts/daemon_metadata._get_process_start_time` 的返回值只用于**同一进程前后相等比较**：
  Linux 是 `/proc` 的 clock ticks 整数，其它平台是 `ps -o lstart=` 字符串，取不到就是 None。
  任何调用方都不得把它当时间戳参与排序或与 `time.time()` 混算。
- ready 发布顺序（HTTP bind → heartbeat → state）保持不变，它是防"绑定失败却谎报启动成功"的硬约束。

## R254 compact 失败的 typed 传播

`control_service` 手动 compact 分支对 `ConversationCompactError` 单独处理：返回 `error_code=exc.error_code`
与原始 message，只有未知异常才回落到通用 `COMPACT_FAILED` + "请稍后重试"。判定只看 typed 异常类型，
不解析文案。

## R249/R248 出口投影与插话归属

`conversation.channels.project_host_paths_for_channel` 是"正文里的宿主绝对路径要不要保留"的唯一判定：
只读通道事实（本机私有通道保留，外部/未知收敛成 basename），不解析正文。Gateway 的流式 writer、
交付投影、commentary 落账、HTTP commentary 回放与投递服务都调用它；`thread_channel` 从会话库读取
持久通道事实。
`ConversationStore.release_unclaimed_guidance_for_turn` 只改回执级 `migration.released_turn_ids`，
不动 entry metadata（它参与回执/投影一致性与正文指纹）；`claim_guidance_once_for_turn` 仅对已释放的
回执允许跨轮认领。
`tooling.operation_verification.redact_executed_operation_labels` 只遮蔽 `tool/action` 组合，裸工具名
属于用户可读功能名，不遮蔽。

## R229 错误与显示边界

`request_errors.gateway_client_error_message` 只按结构化错误码选择文案，PROVIDER_REQUEST_REJECTED
不等同配置或凭据错误，不声称此前没有工具执行；内部异常仍不直接公开。
PROVIDER_REQUEST_SHAPE_INVALID 是出站协议合同在发送前查出的消息结构违规（请求没有发出），文案说明属于组装缺陷、请反馈诊断，
不让用户改密钥或重做任务；来源与规则见 `docs/design/PROVIDER_WIRE_CONTRACT.md`。
`COMPACT_REQUEST_NON_TEXT` 先于通用 `COMPACT_` 前缀匹配，说明是会话里的图片等非文本内容使压缩不可用。
前台 request 所有权只用于客户端显示去重，不能改变 Gateway canonical 消息、执行状态与消费游标。
`runtime_error_report` 在配置父类之前归类 typed 请求拒绝；`provider_error_http_status` 只读合法整数属性，
供分类与 `gateway_provider_error_projection` 共用。私有 response body/details/headers 不进入公开错误提示。
`provider_transient_auto_resume` 对配置/拒绝先上抛，不能经正文 capacity/timeout 扩大重试范围。
该模块另有总时长上限 `provider_transient_auto_resume_total_budget_seconds`（默认 1800 秒，0 不限；坏值/NaN/负数回落默认；
见 `DESIGN_LEDGER` 与 `test_provider_transient_retry_budget.py`）：从本次逻辑模型调用的第一次尝试起算，含尝试耗时与退避等待；
再退避一次就会越界时不再重试，先经 `_emit_retry_notice`（final）发一条"已到总时长上限、本轮不再重试"的进度提示，
再给触发判断的原异常就地补 `error_code=PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED` 与 `retry_budget_seconds` 后原样抛出
（异常类型不变，后台 claim 结算、子代理失败类型、Goal 判定与跑满阶梯同口径）；只看时刻与尝试次数，不读报错文字；
`/stop` 的中断检查仍先于预算判断。用户可见文案在 `gateway_client_error_message` 与 `runtime_errors._provider_supply_template`
按结构化码登记，不再说"会自动退避重试"。

## R228 快照写入与摘要请求边界

`context_usage.save_context_usage_snapshot` 复用 ConversationStore 的 generation CAS；Gateway 仅消费
`compact_progress.context_window_tokens`，不重复解析模型容量。`compact_request_budget` 的可容纳单次请求
保持原缓存面；分段请求改用纯摘要 system、空工具和结构化 tool_choice=none，保留原摘要指令和连续源数据。
失败形状分为 EMPTY/TOOL_CALL/TRUNCATED，不保存模型正文；无效摘要不推进源覆盖或持久压缩代次。
`compact._bounded_landmark_section` 在原预算内先按最近顺序选择用户原话，再分配助手结论，最终仍按时间输出；
只按原角色标签选择，不从自然语言推断权限/任务状态，不把全文混排后拦腰裁掉用户要求。

## R227 跨模型窗口与错误分层

`conversation/compact_guard.py` 用原生请求投影计量近期尾部；`compact_request_budget.py` 负责当前
窗口的摘要请求预算、连续原文片段和 typed overflow 缩小请求；编码进片段的来源经 `compact_message_source.summary_source_message`
去掉 Responses 思考密文（保留可读摘要，2026-09-30）。原 transcript/checkpoint/CAS 仍由
`compact.py` 单一入口负责，辅助请求继续进入同一本模型账，不新增工具执行权限或记忆存储。
`request_context._load_gateway_compact_context` 保留独立压缩异常，`request_errors` 渲染对应安全提示。
`compact_tool_refs.py` 从原生工具参数与匹配成功回执生成原样路径线索，在同一 checkpoint/CAS 保存；
`observed_tool_paths` 只是历史定位数据，不替代 cwd、权限或文件是否仍存在。旧 task link 的内部 runs 路径
不会再成为业务项目候选。开始压缩时先发当前模型用量事件，分段完成时更新真实覆盖进度。

## R226 审批模式和当前模型事实

`approval_mode_service.handle_client_approval_mode` 复用现有 HTTP 认证及 scope owner 解析，
`user_space/approval_mode.py` 锁内读改写唯一 tool_policy.json 可选 permission_mode；正文身份无授权效力。
ToolRegistry 每调用读取审批模式，ActionPolicy 保留硬门，仅略过 auto 下非 always 的交互确认。
permission_bridge 和 agent_tool_approval 接受宿主绑定的同 owner 模式提供者，精确拒绝/取消优先，不改原调用参数。
selected_model_scope 冻结 config/backend/prompts/tools，基础工具视图复用连接与存储；并行线程独立复制 Context。
gateway_runtime_snapshot.v2 的 deployment_defaults 标明非当前模型，GatewayStatusTool 加入 caller_model 白名单。

## R223 工具一致性与资源界限

`common/text_file_window.py` 为普通/按行/按字符读取提供同一编码和有界索引；
`common/file_version.py` 给 read_file 暴露观察版本，write/edit 的 expected_version 与 patch 的
expected_versions 在提交前复核。它们不建立任务锁、不改变 owner 权限，也不是覆盖外部写入者的内核 CAS。
`tooling/process_output_capture.py` 负责前台进程的有界内存排空；截断后不能把保留的前缀称作完整归档，
需要完整大输出的任务应写入自己的文件后分页读取。PTY 会话使用预留容量及有期限非阻塞写入。
`mcp_client.py` 的 canonical content 与 preview 分离；发现分页及协议锁共享 deadline，通知取消只记录
已发送意图。MCP/PTY/HTTP 的资源界限属于执行层，不增加 Gateway 或按任务新建守护进程。

## 规模入口与工具状态依赖归一

`scale_downstream` 通过现有 `write_gateway_request_once → _process_gateway_request_path` 执行，
claim 的 execution_attempt_id/lease_epoch 与标准 Gateway 相同，不另建后台 Gateway 或放松 active turn。
owner 快照包含 canonical queue，公开 response 读取后才提交快照和投递。缺结果/未知仍报错，不盲目重放。
`tooling/tool_search_state.py` 承担纯结构化归档读取；Gateway、后台主代理、child 和运行循环均依赖它。
公开检查点 writer 与 `/model` 请求参数改为明确输入对象，不再开放 `**fields/**payload` 服务入口。

## R221 逐块公开过程检查点

`conversation/display_checkpoint.py` 校验公开事件并由sink写入同thread的messages JSONL；role=display、content为空、
schema=conversation_display_event.v1。主/子writer在投递前保存完整块，工具started仅供静态未知占位。
`ConversationMessageStore`的模型/Compact/Memory读取统一跳过display；history_page和顺读字节游标仍读原文件。
`history_display`按精确Gateway请求/child attempt组合，完整final快照覆盖同片检查点；无快照保留未提交过程。
`NoticeDisplayCapabilities`是readonly显示协议快照，独立于审批能力。新客户端声明display_checkpoints后，
`message_stream`返回无正文process_event；冷owner使用同一路径，不加载Agent，不把display写成第二份assistant。
TUI共享reducer以history_incomplete布尔标记识别工具未知占位，只允许同block完整工具结果原位补齐。
其余已知终态仍不可覆盖；检查点不是完整工作片，不提前把同request的后续活动流标记为已恢复。

## R219 代次化 Context

`call_runtime` 在同一 preflight 保存公开数字到 `ConversationThread.model_context_usage`；
`context_usage` 共用 schema 清洗、exact thread 与 generation 检查，`store.update_compact_state` 原子清除。
`agent_activity` 独立投影 main 数字，child 名册/详情共用同次读取；`tui_threading/runtime/view_model` 区别
未知字段、显式清空和读取失败。不触发模型调用、不延长活动、不读取另一 owner；模型 bundle 主/最小路径排除字段。

## R218 工具预览的唯一投影

`_structured_tool_progress` 已在各阶段保留脱敏 detail；`BackgroundTranscriptSink` 与 TUI adapter 均直接转发。
`tui_view_model._public_metadata` 仅对工具的文本 detail 建立 invocation，显式 invocation 优先；终态快照及旧
canonical 恢复复用同一 reducer，因此不要求重写历史、保留started副本或从模型原始参数重新推导标题。

## R217 公开过程与 final 交接

`GatewayForegroundTranscriptSink` 适配前台 chunk，复用 `BackgroundTranscriptSink` 工具/思考/Compact 映射；
`TranscriptSource` 聚合显示来源，Gateway ID 不混进正文 payload。candidate delta 使用同片稳定编号，
typed 插话丢弃半句，真正 final 把完整快照交给 `_GatewayAssistantTurn` 的正常提交/repair 共用 metadata。
`background_display_turn_from_row` 按前台 request 或后台 task 分别校验，`history_group_identity` 保持前台
user/commentary/final 同组；metadata 不进入 provider history。客户端先处理 canonical 消息，再补未覆盖流；
原子候选替换只影响 active assistant，流关闭不影响权限或业务状态。旧客户端需明确 foreground_transcript。

## R216 已提交消息的同会话投影

`submit_gateway_ask` 在原子入队前调用可选 on_request_allocated，TUI 仅登记显示去重，运行控制引用
仍等提交成功才发布。`request_background_notices` 声明 foreground_messages，HTTP 热/冷路径原样传给
`message_stream`。仅有宿主 Gateway request 绑定的 user/final 扩入原消息页；无来源消息及 Audit 不开放。
`history_display.foreground_gateway_request_id` 统一排除后台续片；用户块使用 message ID。
原发送页按 exact ID 跳过已走本地流的副本，观察页使用恢复同款静态卡片；不新增持久正文或模型调用。

## R210 main 标量共用

`BufferedChunkStreamWriter._write_event` 保持原 chunk 落盘，再交 `GatewayMainActivitySink` 消费已清洗
typed kind。`publish_main_activity` 是前后台唯一标量写入点；`MainActivitySource` 只在显示层隔离工作片，
新任务不继承旧 task 的上下文，旧工作片迟到事件不盖新状态。正文/权限/生命周期仍走原路径。

R215：同一 sink 的未决 permission ID 集合只控制 waiting_permission 展示。最后对应回执解除等待，
缓存批准/无关回执不清其他等待；关闭流释放集合。TUI main 渲染静态等待，不建新的授权入口。

## R212 模型配置不经过执行池

`handle_client_models` 沿 `resolve_gateway_scope_owner` 获取可信身份，`resolve_owner_home/home_paths_with_owner`
派生唯一配置位置，使用部署默认配置提供默认选项。配置读写不调用 owner pool、不加载工具或记忆服务。
实际任务仍通过原执行入口构造owner Agent；HTTP保护线程显式复制已冻结的Context，禁止回落部署默认模型。
此改动不放宽权限，不改变模型记录格式、原子保存、同ID幂等或现有任务/历史来源。

## R209 展开装饰保留实时提示

`TuiFrameProvider.frame` 将实时 context 健康作为 `preserve_footer` 传给 transcript decorator；冻结正文和
搜索状态照常维护，故障时不覆盖原底栏，不从文案判断健康，不修改 Gateway/业务状态。

## R208 刷新健康单一投影

`_background_notice_loop` 的已有 bool 结果经 `publish_background_sync_status` 发布变化事件；唯一 reducer
保存 `background_sync_failed`，独立于 `TuiStatus`，健康变更不触碰活动时钟。context factory 在子页仍读
root 健康；renderer 显示旧快照警告，沿既有退避恢复，不写任何 Gateway/业务状态。

## R207 静态历史不发布实时清单

`_publish_recovered_display_events` 共用 `_HISTORY_LIVE_PLAN_FIELDS` 撤掉显示副本的实时 Todo 字段，
保留 tool 详情、block ID、原顺序与完整后台 final 覆盖信息；原 metadata 不改，实时工具/活动快照仍是面板来源。

## R206 无选区不是复制异常

`tui_view._selected_text` 将 None 视为正常空选区，与 终端交互 `selection.ts:getSelectedText` 一致；
调用方仍只复制非空文本，鼠标坐标/中文切片不改。它是客户端显示修复，不新增 Gateway 请求或修改运行账。
失联时旧活动快照的健康标记和恢复 Todo 来源仍待独立修复，不靠本片推断任务状态。

## R205 模型长度与交付状态分离

轻量 worker 的 `_model_length_error` 复用 `turn_end.result_turn_end_reason/turn_end_notice`；summary.ok
反映未完整响应，adapter.finalize 保留正文。Gateway 的 `_GatewayAssistantTurn` 把原生消息与结束原因
一起交给正常 append/repair；后台从实际结果的展示快照交接，在 final metadata 保存同一原因。
`history_display` 按 canonical message ID 另投影提示，message_stream 的快照覆盖标记不依赖末事件。
这些展示 metadata 不进入模型上下文，不推进 Compact、不增加模型请求。

## R204 后台原文定位

`_goal_runtime_context` 的生命周期分支使用 `_background_request_objective`，按 wake 的请求编号在
canonical transcript 分页定位 user 输入；`history_page_report` 只提供无副作用读取，临时游标不写入状态。
稳定 task link 继续提供路径与旧事件目标，原文缺失抛出 DataCorruptionError，不能回落错误旧目标。

## R203 Todo 动画活动源

`TuiViewSnapshot.has_active_work` 是显示与刷新共用的只读活动谓词；`_render_fixed_todo` 只增加本地
`active_execution` 投影。renderer 缓存键纳入它，空闲时不纳入 spinner；runtime 不再由 Todo 状态单独驱动刷新。
该字段不进入 Gateway、模型、计划账或持久化，不修改任何任务状态。

## R201 客户端详细正文来源

`TuiFrameProvider.set_state_store` 是导航换显示仓库的唯一入口；详细模式的冻结 snapshot 通过
`TuiTranscriptModeState.rebind_view_snapshot` 同步重绑。界面来源不改变 Gateway 控制或模型会话。

## R199 显示历史双向游标

- `ConversationMessageStore.history_page_report` 使用 `history_page.py` 在 canonical JSONL 中向前读取，
  与 display 投影共用结构化工作片身份；目标行数边界不拆最早连续工作片。
- `GatewayClientHistoryResult` 的 `before_message_cursor/has_older` 只供更早显示页，`message_cursor`
  仍是实际已读末行的实时位置。`handle_client_history` 拒绝非法游标；路径和 owner 不由游标决定。
- 薄客户端和本地显示恢复共用分页合同；TUI 旧页不写入 conversation_history、任务队列或模型请求。

## R198 恢复执行归属

- `_GatewayTaskBindingWriter.bind_conversation_claim` 在请求原子锁内保存 request/thread/claim-task，
  不允许恢复改绑会话；`ConversationRunLaneRequest.acquire_transition` 将领取与请求终态串行。
- `ConversationClaimStore` 的 `recover_same_task_only` 只约束未结束的宿主专属 claim，普通 claim 不变。
  Gateway 车道在模型返回后不提前释放；普通后台继续在 finally 按 claim ID 结束。
- 正常终态和 `_recover_committed_terminal_processing` 均调用 `_finish_gateway_conversation_claim`，
  由 owner-scoped store 在一个原子更新内核对 thread/task/恢复标记/运行态；不会删除后来请求的 claim。
  释放写入失败保留完整 sealed 请求等待补交，执行身份与 UNKNOWN 规则仍独立核对。


## R196 UNKNOWN 恢复的安全公开错误

- `_recover_gateway_active_turn_authority` 仍核对真实 runtime binding 和工具终态，仅按返回的结构化
  reason 选择 `ActiveTurnOutcomeUncertainError`；不解析异常正文，不更改旧工具账本或释放 UNKNOWN。
- `request_errors.gateway_client_error_message` 将该错误投影成“结果未确认，停止自动恢复，避免重做”；
  通用 `ConversationPersistenceError` 说明会话记录读写不可用，provider 错误继续保持各自含义。
- shell/ToolOperation 的确定失败依赖共享进程终止回执，Gateway 不另行猜测命令内容或补造退出事实。

## R194 展示与执行双字段、单权威

- `runtime_mixin::_bind_main_agent_authority` 取得 RuntimeDB 真身份，调用现有 binding callback 的
  `bind_runtime_authority`；异常沿原 exact-attempt 收口入口处理，尚未进入任何模型或工具。
- `_GatewayTaskBindingWriter` 在原 active-turn transition 与 JSON 原子更新内保存 `runtime_authority`
  v1，不覆盖 heartbeat、停止位或 `conversation_runtime` 展示链接。
- `_gateway_runtime_authority` 核对 request 与 current/dead transport 代次、完整结构字段；恢复与
  `_gateway_run_params` 共用。坏凭据报错，不回退猜另一个 task/run。
- `RuntimeRepository.recover_recorded_active_turn_attempt` 核对 exact task+run 和预期 agent/attempt；
  `_mark_dead_runner_attempt_unknown` 与启动扫描共用 PID/start+CAS，再应用原工具/资源完整性证明。

## R193 唯一恢复计数来源

- `recovery.py::_gateway_processing_failure_count` 读取 processing 请求的非负整数；缺字段是未记录过失败，
  从 0 开始，不把旧 attempts 或 last_error 拆解为历史失败。非法类型不回退。
- `_recover_one_processing_request` 仅非 startup 的真实租约失效消耗 max_attempts；重排在回合锁内重读
  exact attempt/epoch/heartbeat 再保存计数，active_turn_recovery.cause 为宿主枚举，不解析模型或错误正文。
- 总 attempts 保留用于诊断，lease epoch/attempt ID 仍独立承担执行 fence；terminal_response 及其终态投影
  同步保存 processing_failure_count，重启/停止/未知副作用不会被新的计数入口绕开。

## R191 状态来源与纯请求投影

- `PromptCacheLayout.volatile_sections` 是宿主提供的唯一分段正文；`volatile_suffix` 仅由其渲染，拒绝同时
  提供两份正文或重复来源。未分段的直接调用仍作为单段输入，不分析 Markdown。
- `RuntimeFactsTurn.source` 是开放来源字符串，不获得权限。`record_runtime_facts_turn_ir` 只比较同来源
  最后一个保留项，不维护 ever-seen 集合；旧消息不重排，变化返回旧值也追加。
- `project_native_prompt_history` 在浅副本上投影本次变化和会话状态；context pressure 只读该副本，模型
  生成才提交同一 IR。Compact 仍走原整对回收入口，但保留每个来源最新项；回滚恢复 IR 即恢复基线。

## R190 摘要覆盖范围与状态快照

`tool_ir_history.drop_tool_call_pairs` 的完整摘要参数同时授权回收旧 assistant 轮和连续退休前缀内的旧运行
快照。`_summarized_runtime_fact_indexes` 从 typed 调用/结果顺序找边界，不读正文；遇到任何保留调用即停止，
并始终保留最新快照。`_native_compact_floor_tokens` 与实际压缩共用此规则，取消/CAS 失败恢复原列表。
原始 transcript/工具账不参与删除，普通窗口化与孤儿清理不传摘要授权。

## R189 易失过程与持久消息的两种游标

- `background_transcript.read_background_transcript_events` 在 owner Agent 锁内分配进程实例 stream ID，
  同流按序读取；流不同则从当前保留事件接续。LRU 清理仍沿用该实例的全局单调序号。
- `/client/notices` 增加成对的 `event_stream_id` 请求/响应字段；薄客户端与本地模式共享换代消费合同。
  `cursor` 仍是 canonical 消息字节位置；两者不互相重置。仅在发布成功后确认新事件身份和序号。
- `conversation_agent_view` 把 canonical child `thread_id/final_response_message_id` 与 request ID 同时投影；
  request 用于合并 typed final，message ID 用于历史块，正文不充当任何身份。

## R185 后台正文与恢复快照交接

- `ConversationStore.message_page_after_offset_report` 从完整 JSONL 行后的字节位置顺序读一页，不回扫旧前缀；
  `message_stream.read_background_response_page` 只投影同 thread 已提交且公开的后台 final，不写新存储。
- `/client/history.message_cursor` 是实际读到的最后一条消息之后的位置，不能取稍后的文件大小或当前时间。
  `/client/notices.after/cursor` 使用该整数位置；过程事件仍有独立 `event_after/event_cursor`，不能混用。
- TUI 在历史恢复后接续读取，前后台 final 共用 `history:thread_id:message_id:assistant`，不靠正文或时间去重。
  未发布成功不确认游标；游标倒退/非完整行/损坏显式失败并沿用既有读取退避，不生成空历史假成功。
- 旧 notices 只保留为历史现场，不再接入新的消息主链；匹配版本 Gateway/TUI 一起升级。页面之外的历史读取和
  原生过程完整归档仍为独立 P1，不能宣称这些旧数据已经恢复。

## R184 执行身份与用户目录分离

Gateway 解析并校验会话 cwd，但不再把 `workspace_task.task_path` 覆盖为工具 cwd。任务晋升仅登记运行身份，
不按写目标切换 task、不递归改写工具参数。新运行归档位于 `owner_runs_dir/日期/身份哈希`，旧 tasks 链接保持
原处可恢复；wake/索引识别两种已知归档，不迁移用户文件。普通文件范围仍由 canonical owner 决定。


## 会话恢复的显示与模型预览

- 显示转换只投影调用方已经限定的 raw rows，不再按 `max_turns` 对 request/message 分组二次裁剪；后台
  commentary 可能没有独立 request id，不能被误算为一个用户回合。真正分页属于存储/读取层，不属于渲染器。
- `client_service.read_gateway_client_history` 在 authenticated scope 内解析唯一 owner/thread；同一批 canonical
  rows 分别产生 `turns` 问答预览与 `display_events` 公开类型正文。客户端不能选择内部文件或其它 owner。
- `conversation/history_display.py` 消费已保存 native envelope 与可见消息，不改变 provider replay 或 Compact；
  内部 user 注入和 thinking signature 不外发。恢复事件只接受终态显示 kind，不支持权限、控制或活动恢复。
- CLI history snapshot 将两者分别传给 `TuiRunParams`；TUI 事件进入现有 reducer，预览才进入原本的本地上下文
  helper。该显示修复不会产生额外模型调用、工具执行或历史写入。raw 之外已裁掉的 native 原文不得伪造。

## Gateway 历史任务引用投影

- `requests/{state}/<request_id>.json` 内的 `conversation_runtime` 是 request/thread/task/path 的宿主权威；
  response 和 LocalStore 都不能独立发明或修改它。completion 写同一 `gateway_request` 索引行时必须从原
  request 携带该字段，不能因最终 response 本身没有路径就覆盖丢失。
- LocalStore metadata 只保存上述字段的 owner-local 搜索投影。`session_search` 仅在记录来源确为
  `gateway_request`、状态是 `done/failed/interrupted`、task_id 非空且 task_path 为绝对路径时返回
  `task_ref`；普通聊天、Memory、当前占位请求、标题、摘要和
  模型回复都不能生成该引用。discover/scroll/browse 使用同一投影函数，避免切换检索模式丢路径。
- `task_ref` 只帮助模型定位历史工作，不是写授权。R184 已删除按业务目录重新绑定任务；工具实际参数保留，
  文件读写只认 canonical owner 边界和结构化安全策略，不因属于另一个 task 拦截。
- 历史任务定位有两层有界入口：Gateway 会把同 owner/thread 最近四个 completed canonical task-path 作为
  动态尾部候选，帮助模型直接识别最近 A/B；更旧或候选不足时仍走按需工具发现。候选按 path 去重，排除
  当前 request/task、detached、缺失目录和 owner 外路径，只携带 exact id/path/status 与短目标预览；它既不
  设置 workspace selection，也不取得读写授权。
- `session_search` 的
  `ToolModelHints` 覆盖“刚才/先前/回到/原项目”等自然续作说法，并提供限定 `gateway_request` 的查询示例；
  hints 只影响模型侧软推荐排序，不参与路径、owner、thread 或终态裁决。
- discovery 对宽检索在本地最多超采样 20 条，将带合法 typed `task_ref` 的结果稳定提到普通文本前，
  然后再按用户 limit 截断。这只是搜索结果展示优先级；两个分组内保留 FTS 原顺序，不产生第二次模型
  请求，也不把历史任务常驻注入 prompt。
- 模型可把已返回的绝对 task_path 复用为 owner-relative `tasks/...`。该形式只在工具参数入口从
  宿主 `canonical_owner_home_root` 还原，不从进程 cwd 或模型文本猜 owner；旧内部入口只为兼容回退
  `effective_owner_scope_root`。两个字段分别表示“地址基准”和“实际安全墙”，Full Access 下前者存在而
  后者可以为空。地址还原后仍顺序经过 owner 墙、工作区读写根、
  同 thread 历史 link 与 exact mutation rebind；任一层不匹配就拒绝，所以规范化本身没有权限语义。
- 首轮任务晋升可以把启动 cwd 的普通绝对路径重定向到正式 task root，但不得改写已经位于 canonical
  `<owner>/tasks/...` 下的显式历史地址。该保护仅在 target 的结构化形状证明 source 是 owner home 时启用；
  后续 task-to-task 重定向不套用这条例外。路径是否可读、可写或可续接仍由后续统一工具门裁决。
- 真 TUI 中，历史地址命中后仍按既有两阶段生命周期工作：本轮占位 task 转 `superseded`，原历史目录内创建
  同 request id 的 continuation successor。业务文件只写 successor 的 canonical task root；successor、sticky
  selection、request binding 和 Todo 迁移均成功后，底座只删除 identity 精确匹配且整棵树仍为原始脚手架的
  占位物理目录。任意用户文件、陌生目录、symlink 或身份冲突均不删除；superseded link 继续保留完整审计事实。
- 如果本轮已在占位 task-path 建立 `task_progress`，上述 successor 切换还必须迁移同一 request 的
  `display_plan.generation_id`。迁移只使用 task-path 指纹、request generation 和 exact item ids：先合并并验证
  目标 canonical `progress.json`，再移除源文件。不同 generation、缺失源或同路径不迁移；final、pytest 文本和
  Todo 标题都不参与。

## ConversationTaskLink 与 TaskRun 收口

- `ConversationTaskLink` 表示用户会话任务是否仍有执行意图；`TaskRun/AgentRun` 表示这一轮真实执行树是否已经
  结束。TaskRun 只有在 link 进入结构化不可复活终态、并且 exact TaskRun 下所有 AgentRun 都已终态或静止且只有一个
  root 时才可关闭；“静止”指非根 run 的 current attempt 已结算（done / failed / cancelled / recovered，不含 unknown）且执行锁已不在
  （BLOCKED / unfinished 只关 attempt、删锁、run 留 created 是设计），根 run 仍须终态。模型回复里的“完成/失败”、一轮内临时属性和任务质量都没有终态权限。
- root、child 的普通与异常收口边都调用同一幂等 CAS，因此“link 先终态”和“最后一个 child 后终态”两种顺序
  都能闭环。`owner_wake_discovery` 在 Gateway 启动/周期发现时只扫描仍开放 TaskRun，并以唯一、无冲突的
  canonical link 状态重放该 CAS；缺失、活跃、未知或互相冲突的 link 状态一律保持开放。
- 没有会话任务的请求（2026-09-30，D3）：TaskRun 的任务身份在会话存储里确实没有关联文件（`tasks.load` 返回空；
  只调只读工具或不调工具、从未升格成会话任务的 Gateway 请求）时，这条总账只归本次代理树管，收口边用同一个树终态 CAS 关闭，
  事件 `operator=agent-runtime`、`reason=no_conversation_task`。关联读坏（DataCorruptionError）、没有会话存储、任务身份为空、
  关联未终态都保持开放；unknown attempt 仍挡住关闭。进程在主 run 收口与关闭之间崩溃的窗口，发现层目前不补（它看不出“没有关联”
  与“关联读坏”），记待定。
- TaskRun 的最终 status 来自唯一 root AgentRun；一次成功关闭只追加一条 `task_run.closed` 事件，payload 带
  `quiescent_agent_run_count` / `quiescent_agent_run_ids` 说明哪些子 run 是靠静止而不是终态被算作结束的；静止子 run 之后
  `create_attempt` 仍经 `task_run.reopened` 重开。该投影不修改
  ToolOperation，UNKNOWN 工具副作用仍由原有恢复/人工审计协议处理。

## Compact generation 与动画 operation

- `compact_generation` 是 ConversationThread 成功提交历史替换的持久代次；`operation_id` 是一次摘要候选/动画
  的身份。同一待提交 generation 可以先出现 live-tool 候选，再由 transcript fallback 接管，二者不能共享
  百分比、block id 或终态。
- TUI 只用 generation 拒绝旧代事件；同一 operation 内百分比取单调高水位。旧 operation 已 failed 或
  superseded 后，新 operation 从自身 started 百分比开始，随后到达的旧事件不再更新当前块。只有 canonical
  checkpoint/CAS 后的 completion/boundary 推进界面 Compact 次数。
- 每个进度事件还必须携带成对的来源和提交权：
  `conversation_transcript/conversation_thread`、
  `active_turn_tool_archive/conversation_thread` 或 `turn_local_tool_ir/turn_local`。三类生产者、Gateway、
  后台 transcript 与 TUI 只调用 `conversation/compact_progress.py` 这一份白名单；不得从 operation id 前缀、
  阶段或中文文案猜。双字段都缺失的历史事件只投影成 `legacy/legacy`，不能据此推进 generation。
- transcript、active-turn archive 与 native IR 共享同一个 typed interruption callback。慢摘要、内存候选、
  checkpoint 和 generation CAS 各自在副作用前后复核；CAS 前的停止只把 operation 标成
  `superseded/candidate_discarded`，恢复未提交 IR/tool-context，不推进 generation/cursor/failure circuit。
  checkpoint 已写而 CAS 未赢的候选没有 live authority；CAS 赢后不回滚，避免持久 thread 与 TUI 分叉。

## ThreadGoal 与 workspace 物化边界

- `ThreadGoal` 是 thread 上的持久控制 overlay；创建 Goal 不等于已经进行文件工作，也不要求立即创建 task
  workspace。其 exact task link 可以保留空 `task_path`，下一 foreground turn 继续从 thread 的可信 cwd 运行。
- `_gateway_workspace_task` 必须区分“从未配置工作区”和“配置过非空工作区但目录已消失”。前者返回
  `workspace_task=None` 且保留 Goal；后者写入 `gateway.conversation.workspace_task` load error，让请求按
  `CONVERSATION_PERSISTENCE_UNAVAILABLE` fail closed。该分流只读结构化路径字段，不从 Goal 正文推断。

## TUI transcript channel 与后台回复提交

- `conversation/channels.py` 的 transcript-capable 集合表示“该 channel 的 authenticated thread 由
  ConversationStore 承载模型历史”，不是“存在外部发送 adapter”。本地 `tui` 属于前者；未知外部 channel
  仍不自动取得该语义。
- background main 经统一 transcript sink 生成 commentary/final 后，先用 exact wake id 与
  `assistant_part_id` 幂等写入 thread，再独立发布 notice/delivery projection。即使 TUI 没有 adapter、发送
  结果为 `not_applicable`，canonical history 也必须存在；重试只得到同一行，不能重复 final。
- 下一前台轮只从 ConversationStore/Compact checkpoint 恢复这些正文，不从 notice、footer 或屏幕回放猜
  模型看过什么。该边界对齐 会话运行时 的 response item 先记录、UI event 后投影顺序。

## provider context observation

- `conversation_thread.v8` 在 exact thread 保存一份 provider 数值观察。观察附带稳定 backend/model/protocol/
  system/prompt/tools 指纹与 Compact generation；写入使用同 generation CAS，且不推进 thread `updated_at`。
- context pressure 只在指纹、代次与数值都可信时用它校准 reconstructed durable slice；动态 messages、guidance
  不进稳定指纹。缺失或不匹配时回退原始估算，成本继续由 ModelCallLedger 负责，不能混成第二份 token 总账。
- 指纹持久化在线程上，必须跨 Gateway 重启不变（2026-09-30 起）：连接部分只收模型档案、地址、鉴权方式等不含凭据的分词身份，
  不能用 `decision_policy.connection_revision` 这类进程加盐摘要，否则每次部署后第一次调用都显示未校准估算（真机偏高约 28%）。
- 线程观测对不上时（新会话、换过模型的线程、压缩提交后、稳定表面变化）回落 owner 级按分词身份的比值缓存
  `O/data/context/calibration.json`（`agent_core/model/context_calibration_carry.py` 唯一读写，只有数字、最多 32 条），
  作用域 `owner_ratio` 只按比例折算、不低于 50%；预检、状态条与压缩候选门同一个数（2026-09-30 起）。

## pending conversation 的模型 cwd 投影

- 普通 conversation 在没有 `run_workspace` 时仍不创建 task；owner home 是既有资料与权限边界，不是新产物
  默认落点。模型短提示不得把该绝对目录标成“当前工具工作目录”，也不得通过 context bundle 摘要再次泄露成
  placement hint。
- 首个 `ToolRuntimePolicy.promotes_task=true` 的调用继续在唯一执行缝隙建立 task link 和 run workspace；
  完成后 `conversation_execution_cwd/run_workspace/write_boundary` 同步到本轮工具快照，后续 main、child、
  approval 与 sandbox 复用同一 canonical root。pending 阶段只告诉模型使用相对路径，不能扫描或改写 goal
  来补救路径。

## 工具目录与停止入口的单一事实

- `ToolRuntimeSnapshot` 在 request/run 边界完成 owner、显式 allowlist、availability 和 exposure 收敛。
  `tool_manifest_payload` 只读取其中 `model_visible` runtimes；它不得回读全局 registry，也不得拿主体
  `owner_type` 去匹配代理角色。provider specs、`tool_search`、`list_tools`、ActionPolicy 和 Executor 因而看到
  同一集合，执行时的 owner/path/effect/approval 门保持不变。
- agent-stop HTTP 入口只负责同步授权、终态短路、幂等 admission 和启动唯一后台工作；
  `conversation.agent_control` 的 canonical cancel 仍是写终态的唯一入口。响应必须携带 accepted/terminal
  typed 状态，客户端不能把 transport timeout 当业务拒绝，也不能把 accepted 当 terminal。
- exact child runner 的 session、snapshot 保存和 heartbeat 在每次写入前读取 canonical state；发现更新的
  终态立即退出。显式 recovery 的 reopen 标志只在结构化 user-stop 恢复路径传入，普通保存默认 false。
- runtime.db 的 `AgentRun/Attempt` 与 `SubAgentTask` 是同一执行的权威生命周期和文件投影，不是两套可互相
  猜测的状态。Gateway 重启发现 task 仍 RUNNING 时，exact `agent_run.completed` 若带宿主 `runtime_status`，
  必须复用普通 runner-result finalizer 补投影和父级通知，不得 abandon/requeue；orphan reclaim 产生且没有
  `runtime_status` 的 terminal event 只表示旧执行轮已封存，仍可把同一逻辑 run 放回 PENDING。

## 完成回合 canonical native envelope

- `gateway_parts/request_execution.py` 在同一次最终化中写入用户可见 transcript、canonical native envelope 和
  artifact refs。`conversation/native_history.py` 只接收结构化 `UserTurn/AssistantTurn/ToolCall/ToolResult`
  事实，序列化时保持 provider 顺序与 call id；它不是第二份会话，也不从模型正文猜工具语义。
- 下一轮先由 ConversationStore 选择同一批有界 rows，再从每个 assistant transcript metadata 恢复 envelope；
  旧行没有 envelope 时只保留原展示文本。当前 user 与 runtime facts 由本轮 IR 单独追加，因此已完成前缀保持
  append-only，供应商 prompt cache 可以跨普通追问复用。
- `conversation/compact.py` 是历史替换的唯一入口：成功 checkpoint/CAS 后才用新 summary 代替旧前缀；普通
  final、后台 wake、自然语言插话和 TUI 重连不得暗中重写既有 envelope。

## 后台工作片的统一发布边界

- child wake、observation 与 due progress policy 可以用不同触发源运行，但结果统一进入
  `conversation.runtime._append_background_report`。它先保留 scheduler report，再走唯一 notice projector；
  ConversationStore 仍是正文权威，notice 只是附着 TUI/渠道读取的新消息投影。
- exact background task slice 会设置 `conversation_transcript_authoritative=true`。它的 `save=False` 只关闭
  `Agent.run` 的旧式回复/记忆保存，不能关闭该 ConversationThread 的 live-tool Compact；presentation-only
  或没有 exact thread 的 no-save 调用仍无 Compact 写权。
- background main 与 foreground Gateway、child runner 共用“当前 run 返回 context_overflow，外层 Compact
  唯一 ConversationThread，再携带 typed archive/active-turn input 原地续跑”的控制语义。scheduler wake
  只负责真正的新事件，不充当 Compact 重试器；一个公平 slice 最多推进 8 代。达到 8 代且每代都有进展时
  发内部 typed yield：当前 claim 正常结束、来源保持未消费，下一 slice 从 canonical checkpoint 续跑；没有
  generation 变化或普通异常仍失败，不能被 yield 吞掉。
- native live Compact 的完整 replacement summary 覆盖的是旧 assistant/tool/result 工具轮；只有该摘要存在
  时才可连同被删工具对所属的 assistant 正文整轮回收。无摘要窗口不能删除 thinking-only/assistant 正文，
  UserTurn 与 carried handoff 继续独立保留。
- transcript 与 live-tool Compact 都只向客户端发送 `conversation_compaction_progress.v1` 的阶段、百分比、
  generation、token 计数和失败时可选的 typed `error_code`。live-tool 在慢摘要前创建块，在真实 checkpoint
  后才进入 committing；TUI 不读日志文案猜进度。完成块收起后保留原有 content-free Compact 结果行；未提交
  但已恢复 IR 的候选发送 `superseded/candidate_discarded` 并静默收起，只有真实异常发送红色 `failed`。
  Gateway 和 TUI 都只允许有界字母数字错误码，异常 message、摘要和 prompt 不能穿过该边界。
- 候选过大失败（`COMPACT_CANDIDATE_TOO_LARGE`）另带白名单里的整数容量计量：最小被拒候选的完整下一请求 token、
  输入上限、摘要估算 token、实测固定开销、保留条数、保留原生 IR 条数与 token、试过的候选数。计量来自
  `ConversationCompactError.capacity`（`CompactCapacityFacts`），字段名以 `compact_progress.COMPACT_CAPACITY_PROGRESS_FIELDS` 为准；
  TUI 失败行显示“候选 X / 上限 Y tokens（摘要约 Z）”，固定开销实测大于 0 时再追加“ · 固定开销约 W”。
  - 固定开销走恢复宿主的“只计量、不提交”入口：transcript 入口是带 `measure_only` 的视图，活动回合入口是
    `ActiveTurnArchiveCompactRequest.fixed_request_projector`；只有这条路允许空摘要，交回的材料不能提交。只在真正抛出失败时量一次，
    成功路径不多投影；测不出为 `None`，公开进度里整项缺失。
  - 保留 IR 取候选投影交回的 `ConversationCompactProjection.retained_ir_history`（候选实际发送的原生 IR），
    经 `compact_tool_summary.sent_retained_ir` 去掉 `applied_compact` / `carried_tool_handoff` 两种载体，其它条目照算。
- 同 thread 前台与后台模型工作片共用 durable run claim，一次只执行一个真实 slice。用户普通输入命中 live
  foreground 时作为 typed steer 在最近 provider 安全点进入；父代理已经让出等待 child 时，新 foreground
  slice 不等待所有 child，最多等待正在执行的单个后台片释放 lane。

## 会话历史与 provider 缓存前缀

- `request_context.gateway_conversation_context` 先通过 Conversation Compact 取得唯一 committed summary
  与完整消息边界收缩后的 raw tail；`_gateway_conversation_history_seed` 再把这份结果冻结为 immutable
  `ConversationHistorySeed`。Gateway 不把 transcript 重复渲染进 `runtime_injections`，runtime 也不重新读取
  ConversationStore。
- native runtime 的固定时间顺序是 committed summary、已结束 user/assistant、当前 user、本轮
  ToolCall/ToolResult 与插话；text runtime 从同一个 seed 只渲染一次。`CacheStructuredPrompt` 的当前 user
  字符串只服务诊断/归档，provider adapter 在 native messages 已携带该 turn 时必须省略副本。
- 记忆召回、推荐工具、工作区、wake/runtime injection 和执行事实属于本次请求的动态尾部，不得移动到旧
  messages 之前。普通回合只追加消息，真正 Compact 才能以 committed summary 一次替换旧前缀并推进
  generation；TUI Context、模型正文或字符数不能充当 cache-read 证据。
- transcript Compact 也必须使用普通轮同一 tool snapshot、stable PromptBuilder 前缀、provider system 和
  canonical native messages，摘要指令是最后一条 synthetic user 输入。候选分区共用一次冻结的缓存面；
  摘要调用没有工具循环，返回 ToolCall 时改用机械摘要。provider overflow 后尚未消费的 `tool_search` Schema
  只由 carried archive 的 typed envelope 恢复，成功轮已经消费的临时工具不得跨轮复活。
- child/grandchild 通过各自 ConversationThread 生成相同 seed，保持 thread、Compact、workspace 与权限独立。
  presentation-only 辅助调用默认不携带长期历史，避免一次任务上下文被复制到第二个模型表达轮。

## 模型流式存活边界

- `backends/gateway_helpers.py` 为每个请求分别保存短 connect、first-event 和 rolling idle。响应头与首个有效
  SSE data 使用按本轮输入量估算的首事件窗口；第一条 data 后把 socket 与 watchdog 一起切回普通 idle。
- 有效 `data:` 才刷新 liveness；SSE 注释、空行和半行不能续命。流式路径没有隐式 total wall，健康慢流
  可以跨小时；非流式调用仍由模型线程有界墙钟守卫。
- `ProviderRequestOptions.first_event_timeout_seconds` 是 request-local，不修改共享 `HttpBackend`。主代理、
  child 和孙代理共用同一条 typed 请求合同，超时按 `first_event/stream_idle/wall_clock` 落唯一调用账本。
- `/stop` 仍通过 provider interrupt callback 关闭 connect/header/body/退避中的当前 attempt；超时分相不得
  变成关闭取消能力或无限重试。

## provider 工具参数生成进度

- `backends/stream_parsers.py` 继续独占 Anthropic `partial_json` 累积与 stop 后解析；同一 StreamEvent 只附带
  `provider_tool_input_progress.v1` 的阶段、stream index、tool name 和累计字符数。`usage_metadata.py` 在
  provider 层按首条、1 秒/8,192 字符、ready 合批，observer 异常 fail-open。
- `conversation/tool_input_progress.py` 是公开 schema 与 transient block identity 的唯一合同。
  `BackgroundTranscriptSink`、后台 main 和直接 TUI 复用 projector；Gateway 前台只传同一白名单后的 rich
  chunk。任何调用方都拿不到 partial JSON、文件内容、命令、路径或凭据。
- `tui_view_model.py` 的 `tool_input` role 只存在于 active blocks；`tool_input_completed` 直接删除，不冻结历史。
  `tui_block_renderer.py` 将其画成灰色动画计数行并暂时隐藏笼统 Thinking。真实 `tool_started` 与 turn terminal
  另有兜底清理，因此丢一条易失 ready 也不会留下永久 Working。
- 这套投影不属于 tool protocol：只有完整 `content_block_stop` 后形成的既有 tool_use block 才能进入
  ToolCall、权限和 handler；字符数/ready 不参与任务状态、完成裁决、恢复、Compact、缓存或 timeout。

## 流式读取上限的唯一位置

`gateway_parts/io.read_complete_utf8_rows` 要求调用方显式给 `max_bytes`；流式 chunk 文件的上限统一用同文件的
`STREAM_CHUNK_READ_MAX_BYTES`（CLI `cli/gateway_client.py` 与 TUI `cli/chat_parts/gateway_client.py` 共用），剩余部分下一拍按字节游标续读。

## Owner WorkspaceOnly 与管理员 Full Access

- owner-scoped Shell 的结构化 cwd 先由 path policy 校验，命令正文仍交给 OS 沙箱，不解析重定向、管道或
  任意字符串中的路径。命令正文进入策略前先过顶层命令源长度闸门（`contracts/gates/command_policy` 的模块常量
  `_COMMAND_SOURCE_MAX_CHARS`=64K；超长直接结构化报 `COMMAND_SOURCE_TOO_LARGE`、不做 shlex 解析——1MB 纯 Python
  解析要 18 秒，会卡住策略线程；子代理受控执行网关与子代理文本解析点共用同一判定，阈值是常量不是配置项）。Linux bwrap 下另一 owner/未授权宿主路径不会被挂载，进程内 `ENOENT`/`EACCES` 只证明当前
  scope 不可访问；macOS Seatbelt 是 allow default 加写拒绝，宿主上的一般路径读得到，但 owner 隔离时先拒绝读取 my-agent
  家目录、再放行本 owner 家目录与授权读写根（`attempt/sandbox._private_read_rules`，拒读根来自 `ToolRegistryParams.host_private_roots`），
  其它 owner、配置与密钥读不到；根与放行目录之间的各级目录只放行元数据（git 等规范化路径要逐级 lstat），仍列不出内容。
  开关 `shell_sandbox_hide_user_home`（默认关）打开时，非本机管理员的 owner 在 macOS 上还拒读用户家目录
  （`user_space/owner_access.owner_hidden_host_roots`），子进程 HOME 改指到 owner home（`tooling/shell._redirected_home`）。Shell 结果无论成功失败都向
  模型投影 `owner_workspace_only`、`host_path_absence_proven=false`，`external_host_paths_hidden` 按平台沙箱的结构化事实
  `attempt/sandbox.sandbox_hides_host_paths()` 取值（Linux 为 true，macOS 为 false），回执文本与之同源；macOS 版写明工作区外
  的路径不在任务授权内。该投影解释可见性，不参与授权、operation 终态或副作用裁决。
- 宿主托管存储（H2，2026-10-01）：唯一声明 `path_access_policy.HOST_MANAGED_OWNER_STORE_PARTS`（现为插件安装库 `data/plugins`，守卫用例钉住与 `owner_resolver` 的 `plugins_dir` 一致）。文件工具经 `PathAccessPolicy.check` 最先拒绝（`PATH_HOST_MANAGED_STORE_BLOCKED`，owner 墙、Full Access、数据根豁免都不放行），`list_files`/`find_files` 遍历用 `PathAccessPolicy.host_managed_store` 过滤；shell 由 `tooling/shell._host_managed_hidden_paths` 填 `AttemptSandboxSpec.hidden_paths`（owner 隔离只盖本 owner 的，Full Access 盖全部），Linux 用只读空 tmpfs 盖住、macOS 在 Seatbelt 规则最后拒读写；插件进程沙箱不填。
- `run_command` 的唯一机器退出事实仍是 shell 最终 return code。供应商若在失败动作后追加恒成功命令，底座
  不从 stdout 或自然语言猜中间动作；model spec 明确要求直接使用工具自带退出码，避免 `; echo $?` 遮蔽。

## 会话发现与恢复边界

- `/sessions` 从当前 owner 的 `SessionManager` 读取 canonical 会话记录，倒序、有界展示并生成精确
  `my-agent resume <session_id>`；坏记录只计数，不中断其余列表。命令不写 transcript、不调用模型、不触碰
  其他 owner。
- CLI `resume` 遇到登记缺失时只可按当前 owner 的精确 `chat/local-agent + session_id` thread 绑定恢复；thread 的 `owner_id` 与 `owner_home` 都必须匹配，恢复前追加不含正文的审计。任一事实缺失、损坏、跨 owner 或审计关闭均拒绝，不由 Gateway 请求正文补造登记。
- 当前 TUI 不支持只替换 session id 的原地切换。完整 picker 需要像 会话运行时/终端交互 一样同时重建
  transcript、active turn、Compact、task link、权限和视图滚动状态；在该合同落地前，退出再 resume 是唯一
  正确恢复路径。

- 每个 Gateway 请求先冻结结构化 owner 身份和 owner home。WorkspaceOnly 的文件、Shell、PTY 与 LSP 都以
  owner home 为硬墙，进程启动 cwd 不是权限来源；这道文件墙不关闭外网，网络仍由工具自己的网络合同裁决。
- owner 磁盘发现每个 controller tick 只处理一页，避免大用户量启动时阻塞；只要该页返回 continuation
  cursor，下一 tick 立即继续相邻页，完整一轮结束后才进入配置的稳态重扫间隔。否则后页 owner 的恢复延迟
  会错误放大成 `页数 × 60/120 秒`。runner 心跳仍是默认判活事实；仅当 session 明确记录进程形态且 OS 已
  证明 exact PID 死亡时，最后一拍新鲜心跳不阻止重启回收。
- 通知轮询不得为 cold owner 构造完整 Agent，也不得因此丢掉已提交 final。被动读先用 exact
  owner identity 定位 owner home，只查固定深度的已存在 conversation roots 与 exact channel binding；
  只读 store 禁止 `mkdir`，volatile activity/approval 保持空，直到 owner 因真实任务或控制请求被加载。
- 运行 child 的用户插话使用 exact attempt/message id；provider 真正接受后才同时提交 child
  ConversationThread 与 durable display event。当前 TUI 从 pending map 提升，新 TUI/Gateway 从持久事件
  重建相同 user block；普通文本不得越过 provider boundary 提前写成已消费。
- `full-access` 只有 `local/main` 管理员配置可以生效。远程 owner 即使复制配置或在正文里声称管理员也会降为
  WorkspaceOnly；Full 主代理创建 child/grandchild 时重新加 owner 墙，并只保留结构化 task/product 写根。
- Full 模式下的外部路径意图属于 prompt 软约束：用户明确指定外部目录或系统排障时才离开 owner home；涉及
  其他 owner 必须明确点名，默认先只读、尽量少改。自然语言永远不负责授权，真正裁决只读 owner/config/boundary。
- 配置了 `self_dev_worktree`（边界项）且本片是 local/main + Full Access、该路径确是 git 工作树时，Owner Scope 追加
  “my-agent 自身代码”：正在运行的包目录（只读参考）、开发工作树、改完提交到当前分支交集成者合并。子代理继承时降为
  workspace-write，看不到这段；它同样只是软约束，不改变任何写边界。
- 正在运行的 my-agent 安装目录（开关 `protect_running_runtime`，默认开）对任何代理、任何模式都只读，Full Access 也不例外，
  部署是唯一更新方式。`agent_core/runtime_write_guards` 按进程事实认定（虚拟环境整体；装在 site-packages 时只保护包目录；
  源码检出运行不保护），写入独立边界键 `runtime_install_roots`：文件工具在 `tooling/write_boundary` 里无条件先查，
  更深的允许目录也不能穿过；`registry_invoke` 把它与 `forbidden_write_roots` 一起并入 Shell/终端沙箱只读路径。
  不借用 `forbidden_write_roots` 本身：它是写入范围键，会让没有 `allowed_write_roots` 的 Full Access 调用变成全部拒写。
- owner home 内用户文件可正常使用，但 `permissions/quota/retention/policy`、运行账本、Compact 与审计目录作为
  宿主控制面保持只读。每次工具调用复制 request-local handler/path policy，单 Gateway 多 TUI 不共享可变权限。

## 跨回合工具终态折叠

- `request_history.persist_gateway_assistant_result` 从本轮 `archive_tool_calls` 构造唯一
  `conversation_terminal_tool_fold.v2`，与公开 assistant 正文同一次写入 ConversationStore metadata；repair
  队列携带同一份值。用户 transcript、channel delivery 和最终正文不拼接该投影。
- V2 metadata 同时固定保存有界 hot-tail、cold-fold 与 typed deadline。`_gateway_conversation_context` 读取 raw
  tail 时，默认 300 秒热期内附加 hot-tail，过期后附加 cold-fold；它不重写 metadata、不调用模型，也不推进
  Compact。旧 V1 只按 cold-fold 读取。完整输出继续由 owner archive 掌权，
  operation/artifact refs 继续是副作用与产物事实源。
- `conversation/compact.py` 计量并摘要正文加 fold，但普通 fold 不推进 generation。当前尾部 fold 次数与
  `compact_source_tool_pairs` 分栏，后者仍只表示运行中 native IR 真压掉的完整工具对。
- 普通续轮 history 只在末尾追加新 user/assistant/fold；冷热期内部的旧前缀不得按新预算重写。唯一一次
  hot→cold 变化只允许发生在配置的 cache-cold deadline，真正 Compact 才原子替换旧 history 为 checkpoint
  summary；替换后的新前缀继续保持稳定。
- 手动 `/compact` 的 Gateway 控制结果把 canonical generation 放在 typed `task_status`，operation receipt
  原样保存，CLI adapter 只恢复结构化字段。TUI 收到成功代数后发布 `compact_boundary`、撤下失效的压缩前
  Context snapshot，并显示“下次模型调用刷新”；下一次真实模型 preflight 才写入新用量，不为 UI 单独发模型请求。
- `/client/notices.agent_activity.compact_count` 是 TUI 启动/恢复的 typed 水合入口。即使 active task 为 0、
  没有 Working block，completed display frame 也要更新 status；controller 与 reducer 都按 max 合并代数，
  只防迟到帧回退，不把客户端投影升级成新的 Compact 权威。

## 普通续轮的直属子代理完成输入

- `request_context.gateway_conversation_context` 在加载 sticky workspace 后，从同一 thread 的
  ConversationStore observation 构造 `conversation-subagent-completions.v1`。普通追加轮会换 task id，
  所以 `_gateway_workspace_lineage_task_ids` 以同 thread、非 detached task link 的 exact canonical
  `task_path` 等值形成持续 workspace lineage；cwd、goal 和用户正文都不参与。
- 只有 event `root_task_id` 属于该 lineage，且 exact `parent_agent_id == root_task_id` 的
  `subagent_runner_finished` 才能进入。每项保留自己的 root id，便于审计多个分批 follow-up root。
- 同 child 的多条终态按 observation 时间取最新，详细项最多 12 条并显式报告 total/omitted_count。
  Gateway 只投影 `subagent-completion.v1` 的 status、turn-end、最终回复和 refs，永不投影
  `runner_result_json/output_json`。普通前台 prompt 在历史后注入这批整合输入；named Audit prepare 不注入。
- 这是 会话运行时 child completion message 在现有文件协议上的适配：后台 wake、前台续轮和递归父级共用一个
  completion schema，Gateway 不复制 child lifecycle、权限或验收状态。

## 后台过程事件传输

- `conversation/background_transcript.py` 是 Gateway 进程内的有界公开事件环：每个 thread 最多 1024 条，
  序号单调，新任务清旧正文但不回退序号。它只保存已脱敏显式 thinking、真实工具边界前的过程段、公开
  tool/display、重试计数和数值 Compact；不保存 hidden reasoning、权限、任务状态或最终回复权威。
- Anthropic thinking 由 parser 的原 `content_block_stop` 形成 typed terminal，严格早于后续 text delta；完整
  response 只为没有流内 completion capability 的 backend 兜底。TUI 对旧 Gateway 在正文后到达的完整
  thinking 只消费一次，不创建新块；这层兼容只读事件相位，不比较模型正文。
- `/client/notices` 在原 `after/cursor` 最终通知流旁增加 `event_after/event_cursor` 过程流。客户端只能按
  已鉴权 conversation 读取，不能指定内部 thread/task。慢客户端丢 start 后可由携带完整内容的 terminal
  event 恢复稳定块；Gateway 重启允许丢中间过程，持久 `background_notice.v2` final 不受影响。
- `cli/chat_parts/tui_threading.py` 同步推进两个游标，`TuiRuntime` 只接受冻结 schema 和 `bg-main:` 命名空间，
  再交给原 sequencer/reducer/renderer；因此没有第二套 Working、完成状态或业务 transcript。

## 后台会话车道与公平调度

- `conversation.runtime.BackgroundMainAgentScheduler.prepare_tick()` 只做无模型的维护与到期入队；直接调用者
  默认附带 inline orphan supervision 作为无 Gateway 时的恢复兜底。单 Gateway 已由独立
  `_GatewayOrphanReconciler` 按 owner 有界恢复，supervisor 因而必须传
  `include_orphan_supervision=False`；否则同步重复扫描会在历史账或磁盘变慢时先堵住所有 ready lane。
  `ready_thread_ids()` 只投影持久 wake/observation/policy 中的 thread identity，不领取或消费来源。
- `tick_thread(thread_id)` 只能消费一个 durable thread 的来源。同 thread 的前台、后台唤醒、
  progress policy 和 scheduled continuation 继续由 `conversation/run_claim.py` 的唯一执行 lane 串行。
- `cli/gateway_loops.py::_BackgroundMainSupervisor` 用 `(owner_key, thread_id)` 作进程内 in-flight 键，
  按 owner 轮询提交。`background_owner_workers` 是全局后台会话池，
  `background_threads_per_owner` 限制单 owner 并发；超出者保留在持久队列等后续 tick。
- scheduler 的 policy 诊断是 worker thread-local，不同会话不会互相污染运行事实。

Gateway 的 active-turn 工具恢复从 `user_space.runtime_paths.runtime_owner_root` 读取唯一 owner 根；该 helper
位于 Gateway 与 agent-core 都能依赖的下层。旧 `agent_core.runtime.owner_roots` 只兼容 re-export，同一目录
选择不能在 Gateway 内复制，也不能形成 gateway-parts 反向 import agent-core 的分层环。

## TUI 后台活动投影

2026-08-22 起，activity endpoint 公开 `conversation_agent_activity.v5`：Gateway 后台主代理把最近一次
thinking、tool、provider retry 或 finalizing 阶段和同一次 provider preflight 的数字 context usage 写入
进程内有界 display sink；直属 child 的职责短标题与当前上下文 token 从 exact canonical run 只读，
Compact 次数则精确加载其 `agent_thread_id` 对应 ConversationThread generation。持久 native IR reduction
先提交同一 thread generation，display sink 只投影结果；presentation/no-save 临时事件不计数。当前 token
快照也不是累计计费用量。当前 active task 的 Todo 则从
canonical `task_progress.v1` 账本只读投影为 `id/title/status`；
主代理累计 Compact 次数只读 ConversationThread 的 `compact_generation`。客户端首次立即查询，正常时
每秒轮询并只接收白名单字段；传输或合同失败按 0.5/1/2/4/8 秒退避，下一份有效快照会重置周期。main 快照可易失；child
数值与 Todo 仍由各自 canonical ledger 持有，全部展示字段都不参与任务结束、恢复或授权，真实 task
link/run/turn_end 仍是唯一生命周期事实。

main 行的 task identity 与耗时不由易失 sink 或客户端面板年龄决定。activity projector 精确选择
`ConversationThread.workspace_task_id` 对应的 active root，并用该 `ThreadTaskLink.created_at` 作为当前普通
回合起点；sink 只补 thinking/tool/context 阶段。Gateway 重启使 sink 为空时仍从这个 root 恢复 waiting 行，
而缺少结构化 root 起点的旧数据只显示 `0:00`。较晚 child link 不得抢占主时钟，该投影也不参与续跑或收口。

`gateway_parts/bounded_http_server.py::GatewayBoundedHTTPServer` 是这些客户端共享的唯一 HTTP 并发入口；
accept backlog 与在途请求上限均为 128，16 个 daemon worker 在进程生命周期内复用。容量满时入口在进入
产品 handler 前返回 `503 GATEWAY_HTTP_BUSY + Retry-After: 1`，让客户端沿现有失败退避重连；它不能改变
handler 内的 owner/thread 鉴权、turn 串行、operation 幂等或状态权威。停机时未开始的排队连接会被取消
并关闭，正在执行的 daemon handler 不得拖住 Gateway 退出。JSON 与 metrics 响应统一声明
`Connection: close`，防止空闲 keep-alive 永久占用固定 worker；后台 notice 请求 2 秒无响应仍由客户端转入
退避，避免一个失联窗口长期占住连接。JSON/metrics 的 header/body 写回共用唯一 transport boundary：只将
EPIPE、ECONNRESET、ECONNABORTED 解释为客户端已离开并结束该 socket；已经进入 handler 的持久业务照常
收尾。序列化失败和其它 OSError 继续进入 server error path，不能用断连收口掩盖产品错误。

多用户公平分层处理：未鉴权 socket 只受全局 16/128 transport 上限约束，不能相信 header 猜 owner；handler
鉴权以后，模型任务沿 `GatewayAdmission` 的每用户/全局/同会话三层准入进入持久队列，后台会话再按 owner
轮询。对照中 通道运行时 更适合多通道入口（pre-auth IP budget、auth scope 限流、device/IP 控制面限流），
长期助手 更适合会话一致性（resolved session lease、profile 独立 DB）。未来接 Web/飞书仍共用一个 Gateway，
只在各自层适配这两类合同，不按用户启动 Gateway，也不把共享 IP 当成 owner 身份。

累计成本另走 `ModelCallLedger`：按 request/run 记录 provider input、output、cache read、
cache creation 和真实/估算调用数，再投影到 runtime fact、`AgentRunResult` 与 Gateway result。一次 request
可能在 overflow→Compact 前后多次 finalization；每次都以 `physical_model_attempt_count` 作为累计 snapshot
cursor，`store.model_usage` 的 `ModelUsageStore` 在唯一追加锁内减去同 scope 既有增量，把 delta 幂等写入 exact
owner/thread 的 `model_usage/<thread_id>.jsonl`。事件保存原 snapshot digest；重放同 cursor 幂等、异值复用
fail closed。后台 main 即使 `do_save=false` 也只跳过普通档案，不丢真实模型用量。供应商真值和本地估算分栏
汇总，损坏账本不能降成零成本。它不会反向改动 Context 行，也不会参与 Compact、任务完成或权限触发。

薄 TUI 的 audit hook 与 workspace 传递相互独立：客户端无需构造第二个完整 Agent，仍必须把当前绝对
cwd/roots 放进首次 ask。服务路径继续固定到 owner 唯一 Gateway；workspace 只属于 thread v6，不能因
audit Agent 为空而回退 daemon cwd。

后台轮只有在 delivery contract 已形成可交付正文时才追加 `background_notice.v2`，TUI 将
`display_kind=assistant_response` 投影为普通 assistant transcript；内部 suppressed 轮和空正文不生成消息。
旧 v1 notice 继续只作为灰色系统显示兼容，不取得新的语义。

- `gateway_parts/http_handlers.py::read_gateway_client_notices` 在可信 owner/session 解析出的同一
  `ConversationThread` 上读取 active task link，再通过 `conversation/agent_activity.py` 从 canonical run
  账本投影这些 root 的 depth=1/parent 精确直属 child，与 after-cursor 之后的 notice rows 一次返回。
  客户端不能指定 thread/root id，也不能从通知正文推断活跃状态。
- notice 是高频被动投影，不是 owner Agent 的加载入口。已驻留 owner 通过
  `OwnerScopedAgentPool.peek()` 查询，冷 owner 返回 `ok=true/owner_state=cold` 的空活动投影；该路径
  不构造 Agent、不提升 hard residency、不触碰 LRU。历史、Memory、消息、控制和工具继续走
  `resolve_gateway_scope_agent()` 的完整身份/权限装配，不能为了省内存改成 cold lookup。
- `cli/chat_parts/tui_threading.py` 只有在 `ok=true` 时消费该快照；传输或解析失败保持当前投影，避免把
  “暂时查不到”伪造成任务结束。直连本地模式调用同一个只读 activity projector。
- `TuiRuntime`、reducer 和 renderer 只维护一个 session-scoped `background` 活动块。前台 thinking 优先，
  前台让出后在 composer 附近显示灰色闪动 Working 标题、实时 main context、Todo 与直属 child 行；真实
  root 计数归零时删除 Working/child。最终后台 notice 会先携带最后一份 Todo 快照再显示 assistant final，
  因而完成勾选不会随 active link 收口一起丢失。Todo 快照采用 replace-all：字段缺失保留旧投影，明确
  空列表收起旧清单；后者只清 UI，不删除账本。整个区域不进入 transcript，也没有调度、重试、停止或
  完成裁决权。
- Todo 默认是四条状态窗口：最近完成、全部当前运行项和下一待办按优先级占位，超出部分由 `Ctrl+T`
  展开。运行项复用 Working 的全局动画帧；该本地展开状态不写回账本。常驻 Context 只显示总量、窗口占比、
  已提交 Compact 次数和明确命名的自动压缩点，prompt/messages/tools 的协议构成留在 `/context`。若下方
  coordinator panel 仍有 typed active child、但它没有 explicit progress id 映射到可见 Todo，标题单独显示
  `子代理运行中 N`；该数字不进入 Todo 完成数、不写回 ledger，也不从展示文案猜关联。
- transcript 的 `follow` 仍是每个 main/child viewport 的 process-local 展示状态：被动事件仅在原本位于尾部
  时自动推进，用户上翻后保留阅读位置。一次通过输入长度与 child 只读检查的真实提交则复用唯一 `end()`
  显式 return-to-live；空输入且当前 viewport 已离尾时，`Down` 同样先复用该 `end()`，已经贴底时才进入
  child selection/history。按键层只读 typed `follow`，不解析未读提示文案；无效输入不能移动 viewport，
  命令/消息也不创建第二个滚动事实源。

## 回合终态与 Compact 进度投影

- `gateway_parts/request_execution.py::_update_response_from_result` 只把运行时已经确定的
  `turn_end_reason` 写入最终 response；Gateway 不拥有第二套完成判定器。
- `BufferedChunkStreamWriter.write_conversation_compact_progress` 是 rich 客户端唯一的持久会话 Compact
  进度出口。`_public_conversation_compact_progress_payload` 对 schema、phase、stage、数值字段和可选 typed
  `error_code` 做白名单投影，再写入 `conversation_compaction_progress` chunk；其中
  `superseded/candidate_discarded` 是未提交候选的中性终态，客户端只撤下活动块，不生成失败历史或 Compact
  代次。真正 `failed` 会冻结“原上下文已保留 + error_code”，但不推进 generation。
- `_gateway_compact_progress_callback` 只在当前 chunk writer 明确实现上述 typed 方法时向
  `conversation/compact.py` 传回调；普通 callable、CLI 和 IM 客户端不会收到展示事件。
- ConversationStore 的 summary/checkpoint/generation 仍是权威事实，百分比只是同一操作的展示投影，
  不参与完成、恢复或 CAS 裁决。

## TUI 活动回合输入确认与 rich context 事件

- `cli/chat_client_context.py::GatewayChatClientAgent.request_active_turn_input` 是薄 TUI 的活动输入 HTTP
  入口；它只调用本机 `/control`，携带 owner conversation 与 opaque `message_id`，返回值只表示 steer 是否
  被 Gateway 接收，不能创建 fallback request。
- `agent_core/runtime/guidance.py` 从持久 guidance 的结构化 `channel_message_id` 提取本批关联 ID；正文和
  FIFO 位置均不参与身份。`begin_active_turn_input(ids)` 只切分新的用户回复段；只有
  ConversationStore 在 provider 成功后把 exact receipt 推进为 consumed，才调用 sink 的
  `complete_active_turn_input(ids)` 写 `active_turn_input_consumed`。普通客户端不扩大公开面。
- `cli/chat_parts/tui_runtime.py` 保存 session-local pending receipt，Gateway event 只提升本 TUI 已登记的
  精确 ID；未知外部 ID 被消费但不创建本地消息。`tui_view_model.py` 分开保存 `pending_steers` 与
  `queued_inputs`，`tui_block_renderer.py` 把两者固定在 composer 上方，不放进滚动 transcript。
- `model_visible_context_usage.v1` 与 `model_visible_context_compaction.v1` 都只允许数字白名单穿过 rich
  chunk。usage 是最新模型调用前的展示快照；compaction 是 active-turn native IR 的事实，只在当前 sink
  存活期间展示，不再写 child run。child 常驻次数只来自 ConversationThread；两种 rich 事件均不获得
  ConversationStore compact 权威。
- Gateway transcript、message repair 与 delegated agent attempt 都写 canonical `conversation_request_id`；
  Compact 只排除尾部尚无 assistant checkpoint 的当前 user 输入；一旦同 request 已经产生并持久化 assistant
  checkpoint，该完成前缀就是合法 Compact 来源，不能因 request id 相同而把整段历史隐藏。
  `gateway_request_id` 只保留为旧 Gateway 行的显式迁移读取与请求账本
  join，不是第二种 Compact identity。
- usage 的 `compact_trigger_tokens` 是会话统一策略，不是单次请求的权限投影；no-save 仅让
  preflight 使用完整 context window 作当轮硬限，不把 TUI 的 90% 压缩点改成 100%。

## 最终效果裁决与 owner-scoped 命令环境

- Gateway 最终 presentation 同时保留两类结构化事实：完整 `operation_verification` 供审计；最近
  effect-bearing mutation 供“是否必须改写 final”裁决。handler 前的 `not_started` 尾部属于前者，不能
  覆盖此前 succeeded effect；unknown/failed/cancelled/incomplete 仍拥有阻断权。required action 使用
  独立 gate，任何层都不能从模型正文判断。
- owner-scoped `run_command` 继续由 sandbox 提供只读 home 与 task `/tmp` 映射。子进程环境在 secret scrub
  后设置 `TMPDIR=/tmp`、`XDG_CACHE_HOME=/tmp/.cache`，并为标准 npm 增加
  `NPM_CONFIG_CACHE=/tmp/.cache/npm`。admin/无 owner scope 不改环境，`HOME` 也不被伪造；Gateway 不按
  项目名、目标语言或命令文本扩展写权限。

## TUI 工具审批、Compact 边界和传输中断

- `cli/chat_parts/tui_preflight.py` 只负责真实 Gateway readiness 到 typed connection block 的启动门；它不创建
  request、不读取 key，也不在 ready 前启动 worker。`cmd_chat` 的同步 wait 只供 plain/non-TUI 路径。
- `agent/contracts/tool_approval.py` 定义共享 `ToolApprovalRequest/ToolApprovalDecision`。授权只认
  `tool_name/run_id/operation_id/idempotency_key/args_hash` 组成的 binding 和有限 decision 枚举；标题、
  option label、feedback 都只用于展示或后续模型上下文。
- `run_command` 的 command parser 与结构化 effect mapping 由同一 `EffectResolverPolicy` 取最高风险。
  sandbox 包含性另由 canonical `SandboxPolicy.contained_by_parameter` 正向显式声明：
  `run_in_background=true` 和 `terminal_session.action=start` 都越过单次 handler 存活，且当前
  bwrap 共享主机网络，因此不能用 `sandbox=required` 免掉 exact approval。这条门只读
  typed 工具参数和 binding，不解析 prompt 或命令的业务含义。PTY 的 `resize/close` 可声明为受管会话内动作；
  `write` 能在既有终端执行新命令，不能因为 start 曾获批就一概豁免新的危险效果。
- child capability grant 与 `approved_actions` 分账：前者只投影允许的工具、命令、路径和网络 scope，
  后者才按 exact `tool_name/run_id/operation_id/idempotency_key/args_hash` 批准一次具体副作用。
  `controlled_exec` 当前经 `subprocess.Popen` 执行且没有 OS sandbox，因此声明 `sandbox=none`；即使 grant
  完整匹配，`apply=true` 仍必须进入同一 ToolExecutor/permission bridge，未批准时 handler 不运行。
- `agent/conversation/agent_tool_approval.py` 是后台 child 到 owner UI 的唯一 pending/decision 账本。记录位于
  owner ConversationStore 的 root/run 哈希路径，发布、决定和清理共用 exact transition lock；
  `.consumer.json` 只表示显式交互客户端的短租约，不是批准。无租约、取消、终态、损坏和 identity mismatch
  全部关闭式失败。
- `/client/notices.agent_permission_requests` 只向同 conversation 的有界 root 投影返回；客户端必须显式声明
  `client_capabilities.tool_approval=true` 才续租。`/client/agent-permission` 经过统一 agent control owner/
  thread/root/current-attempt 门，并再次比较完整 request。HTTP 错误不能回退成普通聊天或批准。
- `cli/chat_parts/tui_permission_queue.py` 将前台和多个 child 控制器排入 root runtime 的同一 FIFO。只有队首
  发布 overlay/接收按键；child 名称只装饰标题，writer 捕获服务端原始 request。详情页只切正文 store，
  root overlay provider 不切换，因此导航不能隐藏安全确认。
- `agent/gateway_parts/permission_bridge.py` 是跨进程决定桥。目标固定为 processing chunk 同级的
  `.approvals/<sha256(request_id)[:24]>/<sha256(permission_id)[:24]>.json`；路径不接受外部 id 拼接，
  原子文件在 schema、request id、permission id、完整 binding 全部匹配后才消费。
- `stream_writer.BufferedChunkStreamWriter` 是 Gateway typed 事件唯一出口：模型 delta、工具 progress、
  `permission_requested/resolved`、`conversation_compacted`、`turn_resumed` 共用同一 chunk cursor。writer 是否等待审批只读
  请求的显式 `client_capabilities.tool_approval`；没有该能力时不得按 source、终端在线或文案猜测。
- `cli/chat_parts/gateway_client.py` 把 chunk object 交给 TUI typed consumer；consumer 成功时不再走 legacy
  文本投影，最终 response file 仍是请求终态事实。坏行有界跳过，cursor 继续前进，不能重放已消费事件。
- Gateway server 是模型历史注入的唯一位置；TUI resume 的 `load_gateway_chat_history()` 只做显示投影，按
  `channel=cli_chat/source=cli_chat/gateway_request_id` 成对恢复 foreground user/assistant，不把这些行再次
  发给 Gateway worker，也不接受 background/半回合/其它 channel 混入。
- `agent/backends/gateway_helpers.py` 在真实 HTTP 读边界惰性注册 interrupt callback，header 等待和 SSE
  阻塞都关闭同一 response/socket；任务结束注销回调。该传输清理只使当前调用退出，不替代 conversation
  `/stop`、task 状态或 Gateway response 终态。

## Memory Curator 后台接线

- `cli/gateway_loops.py::_run_memory_curator_if_due` 使用当前 owner scheduler 已持有的 scoped agent，不能
  重新创建 Agent、ToolRegistry、owner identity 或独立线程系统。
- `gateway_parts/control_service.py` 把已认证 session close/reset 转成 typed lifecycle request；
  `owner_wake_discovery.py` 负责重启后重新发现 durable pending work。二者都不直接生成 Daily/Candidate。
- Curator 的 provider/model、strict schema、lease、cursor、批提交和运行审计由 Memory 模块拥有；Gateway
  只提供生命周期触发和现有 owner maintenance 执行位置，因此聊天、飞书、本地入口不会形成不同记忆语义。
- 自学习 S3（自动总结 Skill）复用同一条策展车道：`_BackgroundMainSupervisor._safe_run_curator` 先按原条件
  （`_curator_run_allowed`：全局 `memory_curator_enabled`、owner 记忆总闸、紧急原因或当日配额）跑记忆整理，
  再调 `_run_skill_learning` 处理 `agent.skill_learning` 最早的一条请求，两者异常互相隔离。准入
  `_curator_candidate_is_admitted` 在原条件之外多认一个结构化事实：`skill_learning.has_pending()`；车道开关
  `_background_curation_enabled` 为记忆整理或 `enable_self_learning` 任一开启。Gateway 不解析学习内容，
  运行锁、前台让路、每日上限、闸门与账本都归 `capability/skill_learning*.py`。

Gateway 负责把外部请求落成可审计队列，并由 worker 调用 SimpleAgent。它不负责模型业务决策。

2026-07-09 P0 维护仅清理 gateway 文件的 import/type lint，不新增入口或结构层。

## 2026-07-29 模型工作节奏与 standalone 状态边界

- 工具循环只把真实工具请求、结果、错误恢复和 Compact 事实带给模型，不再维护按读取轮数触发的
  `exploration_fuse` 或分段读取后的自动 checkpoint prompt。计划、草稿与阶段记录是模型可按任务
  自主调用的普通能力，不是 read 工具的隐式后置动作。
- `runtime_mixin._run_with_params` 是 standalone 顶层运行的终态缝隙。所有 Compact 自动续接结束后，
  它把 typed `AgentRunResult` 交给 `run_task_workspace_writer.finish_run_task_workspace_if_needed`；
  后者只允许 owner-scoped 当前工作区，并排除 conversation、control-plane 和 task-local 生命周期。
- `user_space.run_workspace.finish_run_workspace` 是该投影的唯一写入口：精确核对
  request/run/task identity，在 `state.json` 锁内幂等写终态，再追加 `run_workspace_finished`
  timeline。自然语言回复、目录内容和旧索引都没有状态变更权。

## 2026-07-28 工作目录、task lifecycle 与 model attempt（2026-09-02 R155 更新）

- `request_execution._gateway_task_attributes` 把 thread 最近工作区投影与本轮 live
  `conversation_task_id` 分栏。只有 exact request binding、未结束 Goal 或 active task 才能在模型首采样前
  投影 `conversation_execution_cwd/runtime_workspace_roots`；普通 terminal link 不再取得新回合 cwd 权威。
- `conversation.task_promotion` 为没有精确绑定的新工作懒建本轮目录。若写工具携带同 thread 旧项目内的
  显式结构化目标，统一 tool runtime 在 effect 前按 canonical `task_path` 回绑并建立 successor：同根多代
  terminal execution 只算一个项目，多个不同根或同根多个 active executor 时不猜。`/goal` 的精确持久记录
  仍是唯一允许原 id resume 的例外。`run_task_workspace_writer` 只在本轮工作工具已设置 active 标志后归档
  task workspace；task-local child 携带父 conversation id 只作 lineage。
- 新会话没有 sticky workspace 时仍保持惰性晋升，但首个 `promotes_task` 工具必须在冻结该调用的
  write boundary、审批 cwd、沙箱根和 handler cwd 之前完成晋升。materialize 后由 conversation seam 原子同步
  `run_workspace`、`conversation_execution_cwd`、runtime roots 和旧 cwd rebase source，再重建当前 call；
  不能只让第二个工具看到新目录。该顺序与 会话运行时 在工具前固定 `TurnContext.cwd` 的边界一致，普通纯聊天
  不因此创建任务目录。
- `user_space.run_workspace.activate_run_workspace` 是新建与复用 task 目录的同一激活入口。它原子更新
  当前执行在 `task.yaml`、`run_workspace.json`、`state.json` 和 artifact manifest 的投影，保留
  `output/`、既有 artifact 条目与 append-only timeline；相同 request/run/task 重入幂等。旧
  conversation task link 只能在身份仍与当前 `state.json` 一致时同步终态，不能让旧执行覆盖新执行。
- `conversation.runtime` 在 background claim 后复核终态，关闭 lost-race wake/policy；它保留同一 thread
  的完整 summary/raw tail，同时把 task link、observation 与 progress 等运行投影收敛到精确 current task
  及其持久 child lineage，不从正文分类任务，也不向模型重建历史任务菜单。
- `_finalization_service` 把 `ModelCallLedger` 的 logical turn、物理 model attempt 与 provider HTTP
  attempt 计数写入内部 run result 和 runtime facts；这些字段只观测，不参与任务完成裁决。ledger 的
  `records()` 只保留最近 128 条诊断明细，按 request/run 的同源 aggregate 单独累计完整计数，不能再用
  retained detail 长度冒充总量；aggregate 不保存 prompt、response、请求体或 key。
- 普通代码任务的验证新鲜度只读工具结果 `metadata.handler_details` 内的 typed verification envelope：
  成功 workspace mutation 使最近验证 stale，read/search 不改变该事实。completion soft followup 以
  root + durable verification event ID/status 去重；它不执行测试、不把普通任务改成硬门，也不解析正文。

## 2026-07-27 工具轮窗口与持久会话 Compact 的边界

- `agent_core._tool_loop_service.build_tool_loop_prompt` 是主代理、子代理和 Gateway conversation
  共用的每轮模型输入入口；文字协议使用 `conversation.tool_context_window` 的字符近似，原生协议使用
  `model_visible_context_tokens` 的完整模型输入 token 估算。两者读取同一
  `RuntimeCompactPolicy`，但不再把字符数误当成原生 IR 的预算。
- 原生入口达到精确配置阈值时，`tool_ir_compact.compact_native_ir_to_token_budget` 只从最旧
  ToolCall/ToolResult 整对回收，保留最新一对和所有运行中 `UserTurn`。回收前复用
  `memory_archive.compact_semantic_summary` 读取同一 native messages，并用最多一条
  `CompactionSummary` 替换旧段；后续压缩原位替换旧摘要。`conversation.tool_context_window` 仍只写一条
  有界 archive handoff。summary、handoff marker 和近期尾部共同进入同一完整 token 预算，
  都不是第二个 Compact ledger。
- Gateway 的 `conversation/compact.py` 当前只管理 owner/thread 持久 transcript 的
  summary + raw tail + checkpoint。每轮工具历史窗口仍是同一模型请求的内部阶段；迁移期间 exact child
  attributes 只保存其纯数字展示计数，不形成第二份摘要、transcript 或恢复状态。
- Gateway 请求在 provider/tool 回合中途崩溃时，`gateway_active_turn_recovery.v1` 只证明“同一 request 被
  reconciler 重排”。恢复器从当前 owner 的 canonical 工具索引按 exact `conversation_request_id` 重建
  `carried_archive_tool_calls`，再复用上面的同一 IR/Compact 续接链；不把未提交 assistant 正文当历史，也不
  扫描 child 工作区。工具索引缺失表示尚无已归档调用；索引存在但不可读则 fail closed，不能退回原 prompt
  自动重做副作用。
- 跨工作片恢复时，`carried_archive_tool_calls` 始终是预算、去重、已执行工具、未知副作用和审计的完整权威；
  `conversation.active_turn_compact` 只从模型可见重建中排除当前 thread 已提交 checkpoint 链里的 exact
  `source_tool_call_ids`。provider overflow 且 transcript Compact 无来源时，它复用 live-tool checkpoint/CAS
  提交一代完整替代摘要与有界近期记录；未提交候选、损坏链和其它 thread 不能改变模型视图。
- provider overflow 的既有最终保险仍可成对回收最旧 native IR；任何路径都不得留下孤立
  tool-use 或 tool-result。

## 核心文件

- `agent/gateway_parts/io.py`、`agent/conversation/store.py`：文件锁与线程锁组合的
  `locked_file_transition` / `task_transition_guard` / `goal_transition_guard` 是单任务或单目标状态迁移临界区；`/btw`、`/stop`、`/goal` 与完成关闭共用，不各自维护竞态规则。
- `agent/gateway_parts/control_service.py`：当前 processing turn 已绑定 task 时，`/status`、`/btw`、`/stop`
  以该精确绑定为 expected-task guard；没有活跃 turn 时才按 owner/thread 解析控制候选。普通 active 根直接
  进入候选；task projection 已是 `completed` 但同 thread 的 exact claim/enabled policy 仍证明执行中的
  交接窗口也可进入。每次解析只取一份 thread execution snapshot；`interrupted`、过期或不可读状态不复活。
  失去当前任务竞态的 guidance 当场退休，既不进入旧任务也不污染新任务。linked live turn 存在时
  `/btw` 只写持久 guidance，由该 turn 在下一安全点消费；只有没有 live execution 的空闲根任务才
  发布 wake，不允许引导启动第二个主执行器。
- `agent/gateway_parts/http_handlers.py`、`agent/adapter/manager.py`：普通 `/ask` 先按可信 owner/channel/thread
  查询 live processing turn；命中时复用上方同一 guidance 主链并返回 typed `status=steered`，adapter 不再
  新建或覆盖第二份待回送记录。只有 durable task、没有 live turn 时保持普通入队，使这条消息拥有正常回复。
  该决定只看结构化身份和运行状态，不检查消息文字，也没有 Feishu 专用分支。
- `agent/adapter/feishu.py`、`agent/adapter/feishu_unlock_queue.py`：私聊闲置锁在 adapter 入站边界保存
  被拦消息的原 `IncomingMessage`，按 user + conversation + `message_id` 去重并进入有界 FIFO。正确
  密码卡回调只取得一次 drain 所有权，再沿 adapter 原 `_dispatch` 回调续送；错误密码、身份不匹配、
  重复回调和平台迟到重投均不创建第二次执行。队列只做进程内短期接力，不拥有 Gateway thread/task
  状态；跨进程恢复尚未承诺。
- `agent/concurrency/interrupt.py`：线程级 typed interrupt 除了供工具安全点轮询，还允许
  正在阻塞的传输注册短命、幂等的关闭回调。回调在共享锁外执行，执行线程退出时连同中断旗
  一起清理，避免线程复用携带旧任务状态。对齐 会话运行时 的中断边界：状态立即立旗，协作式传输清理
  最多阻塞控制调用 `100 ms`；慢关闭在 daemon thread 继续，不能把 `/stop` 拖到 provider 超时。
- `agent/backends/gateway_helpers.py`：模型 JSON/SSE 响应读取在真正发请求时惰性挂接中断回调；
  `/stop` 会关闭正在读取的响应并报为 `InterruptedError`，不得包装成可重试的 provider 网络故障。
  系统级 `ConnectionRefusedError/ECONNREFUSED` 与异常链中的 typed `socket.gaierror` 属于可恢复供应故障，
  先按 `2/5/15` 秒执行三次物理 HTTP 退避；三次 DNS 仍失败时返回 transient 供模型轮恢复。畸形 URL、
  认证/额度和代理配置错误仍快速失败。每次物理 attempt 把 retry 序号和等待值写入同一 model-call ledger，
  不从异常文本决定是否重试。
  流式 `request_timeout` 按 会话运行时 语义是有效 SSE `data:` 事件之间的 idle timeout（空闲超时），不是整轮
  总墙钟上限；注释、空行、半行和静默不能续期。与 concurrency 的依赖保持请求时惰性解析，避免
  backend/runtime 初始化环。
- `agent/agent_core/tool_model_generation.py`：外层 Gateway/background worker 持有任务中断身份，
  真正的 provider 请求运行在可中断 guard 子线程。流式 HTTP backend 由传输层拥有 idle timeout，外层
  不得把同值重新解释成整轮总时长；非流式或不拥有 idle timeout 的 backend 仍由外层执行总时长保护。
  模型调用边界必须注册一次中断转发，
  将外层 `/stop` 精确传给该子线程，并有界等待其收回；不得只在 provider helper 的子线程
  登记回调，否则任务名中断无法到达真正连接。
- `agent/agent_core/runtime/guidance.py`：`/btw` UserTurn 与精确匹配 durable task 的子代理生命周期 wake
  共用 active-turn 安全点。当前 tool-loop state 保证每条输入只注入一次；provider 生成前后检查新输入，
  丢弃过期响应。用户输入和运行事件都只在模型成功读取其 prompt 后确认，provider 失败时保持可重试；
  只负责模型自然回执的 auxiliary round 显式禁止消费 active-turn input，新输入会先淘汰旧回执草稿，再由
  真实任务轮读取。前台 request 已结束但输入尚未确认时，后台轮按精确 durable task id
  继续读取原 request inbox；确认后的输入已经写入同一 thread transcript，不再作为“新输入”重复注入。启动当前后台轮的 wake id
  留给 scheduler 确认，避免双消费。
- `agent/gateway_parts/request_execution.py`：live turn 注入新的真实用户输入时，只重新开放一次模型自然
  commentary 段；普通工具轮仍不会反复把碎碎念送给用户。旧模型片段先丢弃，新的 commentary/final 继续
  由同一个 request 的原回复投递链送出。显式 rich writer 还把 transport/model-turn retry 的结构化
  层级、序号和等待值投影成即时 system block；不公开原始异常、endpoint 或 key，也不混入模型 commentary。
- `agent/agent_core/tool_loop/natural_user_reply.py`：非阻塞 `wait` 等需要中途回复时，短回复仍由模型按
  结构化事实自然撰写；它不建立第二个执行上下文，也不改变 thread/task 状态。
  presentation-only 参数明确把 `allowed_tools` 和 native tool IR 置空；部分兼容模型仍可能违规返回
  结构化 tool call，因此第一轮仍拒绝并重试。有界重试后只丢弃这份未授权机器调用，保留通过统一协议
  边界的自然正文；没有安全正文则返回 `user_reply_unavailable`，不能伪装成正常空回复。
- `agent/agent_core/runtime/task_identity.py`：区分一次 request/run 与持久 conversation task，为 guidance、
  进度账本、派工 seed、wait 和监督提醒提供唯一的结构化任务/账本键解析。Gateway 普通对话使用的
  `context_scope=conversation` 仍属于 main-agent turn，必须采用已经结构化选择的
  `conversation_task_id`；task-local child 和 control scope 继续只认自己的 run，不能继承父任务身份。
  task-path 指纹算法只在这里定义，Task Runtime State、Goal continuation、dispatch child 终态同步和
  TUI activity 必须复用同一 ledger id，不能按 durable request id 另读一本空账。
- `agent/agent_core/parameters.py`、`tool_call_runtime.py`、`runtime/loop_support.py`：一次性编排工具同时使用
  exact payload key 和结构化 child intent key 去重；同一 assistant turn 的 batch + overlapping singles
  只执行首份副作用，compact continuation 重建相同 key 集合。子代理生命周期唤醒片按唤醒信封的精确
  `conversation_request_id` 从 owner 根索引（前台 Gateway 轮）和任务 work 索引重建同一回合的 key 集合；owner
  根只取任务 `run_workspace.json` 的 `owner_home`，前台记录带 `carried_runtime_only`，只进运行时状态，不进本片
  工具账与模型可见交接（2026-09-28，T3 观察 2）。
- `agent/local_storage/tool_operations.py`、`agent/tooling/tool_operation_coordinator.py`：所有模型可调用的
  mutating/dangerous 工具在真实实现前共用 owner/run/operation 原子 claim；成功或失败结果可精确重放，
  活跃副本不并发执行，持有者死亡或终态不明时 fail-closed 为 unknown。Gateway audit ledger 只观测，
  不再承担执行授权；裸 Registry 默认没有权威 store 就拒绝副作用。提供方返回后只有权威 operation
  store 成功保存终态，`ok=true` 才能继续交给模型；终态保存失败必须降级为
  `TOOL_OPERATION_OUTCOME_UNKNOWN`，原提供方结果只作为脱敏旁证且不能恢复自动重试权。
- `agent/agent_core/tool_call_archive_record.py`、`tool_runtime_ledger.py`、
  `runtime/loop_support.py`、`agent/memory_archive/compact_semantic_summary.py`：operation status/action、
  replay 与 effect outcome/source ref 共用一份 typed 投影进入归档、观测事件和 compact 续跑。语义摘要
  可以折叠普通中段过程，但必须额外保留中段非成功副作用的精确事实块；它不是第二份执行账本，也不能
  改写 operation store 的结论。
- `agent/agent_core/tool_call_runtime.py`、`agent/tooling/write_boundary.py`：写文件、编辑和补丁调用若声明的
  所有绝对变更路径只落在同一 thread 的一个旧 task 内，可在 effect 执行前结构化选回该 task；读操作、
  相对路径、多个候选或 lifecycle 阻塞均不自动选择，也不解析自然语言。
- `agent/tooling/registry_invoke.py`、`agent/tooling/write_boundary.py`：相对 `output/...`、`work/...`
  只按当前结构化任务目录解析；显式绝对路径不改写，直接以原目标进入 owner/allowed roots/危险目录
  硬门。旧 escape-relocate 静默搬运链已经删除，因此一次拒绝不会伪装成写到另一位置的成功。
- `agent/agent_core/_finalization_service.py` 与子代理 typed result/event 主链：普通任务最终回复直接来自模型；
  子代理自然结果和 artifact refs 只作为当前 request/run/task 的结构化事实交给主代理汇总，不再生成完成
  marker、目标覆盖判官或独立验收报告。后台轮按真实 `params.task_id` 认领子代理，任务目录的可读标题只作
  旧数据兼容。
- `agent/conversation/user_visible_text.py`：所有用户出口共用的内部协议净化器，覆盖 bracket tool block、
  XML function/tool envelope、模型以工具名直接降级成 XML 标签以及截断尾块；不得由各 IM adapter 另建
  deny list。判定只按结构认、标签名精确匹配：前缀类标记必须在行首，完整方括号标签必须独占本行，
  方括号工具块必须行首开标签加成对闭标签；正文里的方括号下标（含行内代码、代码块位置的字典取值、
  列表索引）一律当正文放行，缺闭标签的开标签不再吞掉后文（2026-10-03 vtm 修误判截断）。
- `agent/gateway_parts/request_execution.py`：执行单个 request，并读取/写回同一 conversation 的
  累计消息历史；复用 runtime compact policy/token estimator/backend 在 owner+thread 内自动 compact，
  raw transcript 保留，thread summary/message+byte cursor/generation/checkpoint pointer 是唯一 live compact
  状态；首次 compact
  后从 byte cursor 读取新增尾部，不重复扫描旧前缀。尾部尚无 assistant checkpoint 的当前 user message
  在持久写入后仍作为 active turn 单独传入，不进入本次历史摘要；同 request 已完成的 user/assistant checkpoint
  可进入后续 Compact。provider 明确返回 `context_overflow` 时，Gateway 会强制推进同一 thread
  的 compact generation 后重试同一 user turn，generation 没有前进或八次后仍溢出则 fail closed。
  Compact 先尝试保留最多四个近期完整回合，近期尾部受统一 token 上限约束；若完整下一轮候选仍会越过
  精确阈值，则退回压缩全部旧段。候选先验证、写完整 checkpoint，再用一次 CAS 提交；失败不推进
  summary/cursor/generation。当前消息始终是独立 root
  prompt。thread 持久保存 `workspace_task_id` 作为最近状态/导航投影；后续 turn 只有 exact request、未结束
  Goal 或 active task 才继承原 cwd。普通 terminal task 后的新工作从 owner home 起步，第一个文件、执行、
  派工或 wait 等 `promotes_task` 工具建立本轮 task id/目录；旧 link 始终保持终态。只有精确持久 `/goal`
  可以原 id 恢复。普通模型上下文不注入活跃/已完成任务菜单；
  `task_progress` 只保留 `read/update`，不承担会话、目录或任务生命周期控制。若写工具携带同 thread
  既有目录中的精确结构化路径，统一执行入口可无歧义绑定该目录；正文不参与身份判断。根 task workspace 不再保存 recovery compact
  指针、continue packet 或第二份任务对话恢复包；主 thread 的 summary + raw tail 是唯一主会话 compact，
  `conversation_thread.v7` 还在同一 compact CAS 中保存 `compact_operation_evidence`、checkpoint pointer、
  经 Gateway 校验的客户端 `cwd/runtime_workspace_roots`
  和连续失败状态，只作为摘要旁边
  的程序事实 metadata，不形成第二份会话。当前 task-local child 的旧持久 compact 数据仍写入各自
  agent run workspace；目标是为每个 child 建独立 ConversationThread 并复用同一引擎，接线完成后删除旧
  apply/continuation，而不是长期双写。thread 创建与
  compact 准备由独立 loader 报告各自错误，避免
  主组装函数吞掉边界。assistant 写回前将用户正文和近期产物 metadata 分栏；公开
  response 使用同一用户投影且不暴露服务器 path。typed tool progress、真实 model delta 与 runtime notice
  分栏写 chunk；工具事件以 `phase` 做机器判断、`status` 只做本地化展示。第一次工具开始前已有的模型
  正文只投影一条 `assistant_commentary`，不改变请求终态，
  provider/runtime notice 不得进入。执行轮
  本轮第一个工作工具激活 sticky task，或模型结构化 `select`/新建 task 时，会把 `thread_id/task_id/task_path` 原子写入
  当前 processing record；多用户 Gateway 无法保存该绑定时阻断工作工具，不能继续产生一个控制不到的任务。
- `agent/conversation/task_promotion.py`、`agent/conversation/store.py`：`ConversationThread.workspace_task_id`
  是耐久状态/导航投影，store 在写入前核验同一 thread 的精确 task link。普通聊天没有本轮 task-active
  标志，因而不会重开生命周期或获得任务归档；第一个工作工具才在 exact/Goal/active task 上继续，或为
  普通新工作创建新目录。写工具精确命中旧 canonical root 时才回绑并建立 successor。模型用 `select`
  切换其他旧 workspace/task 候选时只切换结构化
  lineage；本轮用户消息早已属于同一权威 thread transcript，
  不复制到 task guidance ledger，正文不参与任务身份判断。
  conversation task link 是生命周期权威，`work/state.json`
  只投影同一 task path 的状态；状态文件最终解析目标必须仍在该 task 根内，符号链接越界直接拒绝。
  完成、停止或重新打开后同步更新。workspace 懒建通过共享
  `durable_task_id` 读取已选择任务，不能把新的 gateway request id 写成另一个任务身份。
- `agent/gateway_parts/request_worker.py`：worker loop、认领、完成、失败写回；准入按同会话单飞、
  每用户上限、全局上限三层记账。owner 只从 adapter 的结构化 channel identity 构造：
  `p2p/private -> provider_user(user_id)`，群聊 -> `provider_group(chat_id)`；远程 owner 建立失败终态
  fail-closed，不从 conversation 字符串或首个发言人猜归属。
- `agent/conversation/control_commands.py`：CLI/IM 共用的 `/status`、`/btw`、`/stop`、`/goal`、`/audit`
  唯一 typed command parser、状态 DTO 与确定性用户文本；自然语言不参与硬控制判断。命名 Audit/Goal 的
  `kind/name/duration/cancellation_scope` 在入口一次解析，后续不再从任务正文反推；旧的未命名 Audit
  语法和重复正则入口已删除。`/status` 的
  task/recent-progress 在这一共享渲染边界
  对确定性文字和结构化 DTO 都统一脱敏宿主绝对路径，内部 task authority 仍保留完整路径。
- `agent/gateway_parts/control_service.py`：按可信 user/channel/conversation 解析同一 thread；有 processing
  record 时优先读取其精确 task binding，避免更新但无关的旧 task link 抢走控制权；没有绑定时才选择
  上述 control-active 根 task，尚未晋升则回落 processing request。`/stop` 按所选 link 的真实旧状态做 CAS，
  同时持久中断根 task 和当前 turn，并向两种 interrupt id 发信号；`/status` 只在 processing record、活跃
  子代理或 claim/progress policy 证明有执行器时显示 running 与时长/进度。仅剩可续接 durable link 时保留
  当前任务但显示 idle；同时显示子代理与唯一 thread compact generation，不把 task recovery package 当作
  第二种上下文。
- `agent/gateway_parts/goal_control_service.py`、`agent/conversation/named_work.py`：按已解析的
  owner/thread 执行持续目标的查看、创建、修改、暂停、恢复和清除。旧未命名 Goal 保持单目标兼容；
  显式命名 Goal 可并存，并以独立 goal/task ID 续跑。命名 Audit/Goal 的停止共用 exact
  owner/thread/kind/name 选择器，最终中断、task 状态、子代理和进度策略仍按 task ID 落账。
- `agent/gateway_parts/audit_control_service.py`、`agent/conversation/audit_tools.py`、
  `agent/conversation/workspace_paths.py`：`help/status/clear` 走确定控制面；prepare turn 临时绑定精确
  `audit_id` 与 owner 的 `audits/<audit_id>/`，普通下一轮不继承。`pending_prompt` 与生效要求分离，
  只有当前 prepare scope 中的 `publish_audit_update` 能携带 owner-local 证据发布；名称、task id 和
  工作区均来自可信上下文，不由模型参数选择。
- `agent/agent_core/tool_runtime_ledger.py`、`agent/tooling/write_boundary.py`：远程普通 owner 在已有结构化
  task workspace 时，把文件工具、shell、PTY、LSP 的可写域统一收窄到当前 `task_root`；同 owner 旧任务
  可读不可写，子代理窄授权不放大，畸形根或空解析结果 fail-closed。local 与显式 admin bypass 不自动
  收窄；任务身份只读 runtime facts，不读自然语言。
- `agent/tooling/registry_invoke.py`、`agent/tooling/shell.py`：`run_command` 和 PTY start 没有显式
  `working_dir` 时使用结构化 `task_root` 作为进程 cwd；显式目录优先，ShellTool 仍按注入的 workspace roots
  验证。LSP 和已存在 PTY 的后续动作不被重写，命令正文不参与判断。
- `agent/conversation/goal_tools.py`：持续目标轮的 `get_goal` / `create_goal` / `update_goal`；工具只能读写
  当前结构化 thread+task 绑定，模型只能通过 update 写 `complete` 或 `blocked` 终态。
  三个工具默认首轮可见；显式工具授权和用户延迟配置仍生效。新增命名目标不复用已有目标任务。
  create/get 回执提供当前目标及兄弟目标状态，后台目标已有执行通道不意味着当前回合还要重复派工。
- `agent/conversation/goal_prompting.py`：目标回合展示 exact goal/task 与其他目标状态，子代理回报后
  使用当前 Goal 正文作为本轮目标；原用户历史及后续插话仍保留，不按任务过滤历史。
- `agent/conversation/goal_clock.py`：同一进程、canonical store 路径内共用计时字典和锁；多个 Store
  实例轮流结算同一目标时不重复累计，同名 Goal 不跨 owner 共享。时钟为进程内状态，不计停机时间。
- `agent/conversation/goal_recovery.py`：用户以名称或编号显式 resume 旧目标时检查共享任务冲突，
  源任务已完成且执行释放后才准备独立任务并原子保存来源快照。查询或服务启动不自动迁移。
- `agent/conversation/background_history_seed.py`：每个后台续接 turn 都读取同一 thread 的 compact summary 与完整 raw tail；
  普通会话不按 task 过滤历史，只有显式 detached named task 沿既有创建锚点与精确 lineage 限定范围。
- `agent/conversation/runtime.py` 与 `background_goal.py`：调度器在原来源确认后调用目标组件，后者读取精确 goal/task 状态并经原入口发布去重续跑 wake，或沿原事务结算异常。
  组件只接收原领域与精确能力；scheduler 只有在没有 linked live turn 时才能启动续接，定时或生命周期 wake 在精确 task 已终态时直接退休。
- `agent/conversation/background_routing.py`：通过线程、owner 路径与身份三个只读能力选择地址；外呼绑定优先，owner 惰性读取。
  观察批次、普通唤醒、冻结重投与额度通知共用该实现，路由选择不替代权限门或送达回执。
- `agent/conversation/run_claim.py`：foreground Gateway turn 与 background scheduler turn 共用的唯一
  per-thread 持久执行 lane。它复用 `ConversationStore` 的 claim 文件、租约、进程身份接管与 heartbeat；
  不按 IM、提示词或任务类型分流。Gateway 可等待当前 lane，scheduler 拿不到 lane 则跳过并由既有 due/wake
  事实重试。claim 终态只说明本次执行权已释放，不替代 task/thread 生命周期。
- `agent/scheduler/active_run_closeout.py` 与 `agent/conversation/task_follow_up.py`：定时执行一轮结束后任务仍是 active 时，
  只有结构化后续工作事实（活跃 Goal、待处理 guidance、未终态子代理、指向该任务的待处理唤醒、未通知的后台命令、启用的进度策略）
  存在才进 waiting；已终态但完成结果还没交回父级的子代理也算；读不到按仍有后续工作处理。没有后续工作就把任务 CAS 成
  blocked、排 `scheduler:<job_id>` 宿主提示、run 记 failed（`SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN` / `SCHEDULED_TASK_UNFINISHED`），
  job 周期不变。存量 waiting 停满宽限期（`max(600, 5 × orphan_supervision_interval_seconds)`）且无后续工作时，对账按
  `SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP` 结算（要隔 60 秒两次确认，盖住 Goal 续跑等发布间隙）；Goal、guidance、进度策略过了宽限期不再计入；同一 run 的判定 60 秒最多算一次。某一项读不出来时先按归属限定
  （读到本任务的匹配就算存在，坏记录属于别的任务就不计入），剩下的按“仍有后续工作”继续等并打节流告警，从首次观察到“只剩读不出”起满宽限期的 6 倍才按
  `SCHEDULED_TASK_FOLLOW_UP_UNREADABLE` 结算；收口 CAS 失败只释放租约并退避 30 秒。管理员的人工出口是 `/endtask`。
  设计见 `DESIGN_LEDGER.md` 同名条目。
- `agent/scheduler/repository.py`、`agent/scheduler/due_index.py`：前者的 owner-local `store.json`/history
  是 job/run 唯一权威；后者的全局 SQLite 只投影 owner 身份、最早到期时间和短租约。repository 在返回
  create/update 成功前同步投影；Gateway claim 投影后仍必须回到 owner 账本 reserve，不能从投影读取 prompt、
  Persona、Memory 或直接执行任务。旧账本修复遇到不可读文件时不写完成标志，下次重启重试，且不跟随
  provider/owner symlink。`reserve_due_runs` 的轮询只有真正预留 run 或推进 misfire 时才写 owner 账本；
  没有状态变化时保持只读，不刷新 `updated_at`、不重建 due 投影，也不触发 owner logical-byte 配额扫描。
  这与 通道运行时 `cron/service/jobs.ts::nextWakeAtMs`、`cron/service/timer.ts::armTimer` 只按最早到期事实
  唤醒并对 past-due tight loop 设置最小重触发间隔的边界一致；my-agent 仍保留自己的 owner JSON 权威和
  SQLite wake 投影，没有复制另一套调度事实源。
- `cli/gateway_loops.py::_GatewaySchedulerDueController`：按最早到期时间有界 claim owner，只把结构化
  owner identity 写回现有 active-owner registry；不实例化 scoped Agent，不扫描全部 owner prompt，也不新建
  scheduler 执行队列。原 owner discovery 仍处理其他 wake/维护事实，Scheduler 快速到期不再依赖其分页周期。
- `agent/capability/channel_message_tool.py`、`agent/agent_core/_finalization_service.py`、
  `agent/conversation/runtime.py`：消息工具成功后在内部 archive 提交 receipt、实际用户投影和附件引用；只有
  `scheduled_job_due` 的 source reply 会消费该证据并按 receipt 幂等镜像到同一 transcript，随后跳过自动
  DeliveryService 兜底。没有成功证据时仍走原单一自动出口；普通任务中途主动消息不会抑制最终完成答复。
- `agent/agent_core/runtime/guidance.py`、`agent/agent_core/runtime/active_turn_input.py`、
  `agent/backends/tool_ir.py`、
  `agent/backends/message_adapter.py`：`/btw` 在安全点按 typed guidance id 进入当前执行 turn；内容以
  `UserTurn` 留在 provider-neutral 历史的真实时间位置，并映射为 provider `role=user`。模型成功接收后，
  guidance id 幂等追加到同一 thread transcript；它不伪装成 runtime injection。compact 创建新工具循环时
  通过 typed active-turn packet 续接，不解析自然语言、不建立任务专属历史。
- `agent/common/audit_activation.py`、`agent/gateway_parts/request_execution.py`、`agent/ingestion/watch_tool.py`：
  `/audit` 只在请求前缀显式激活，并把 guarantee/window/objective 及 name/duration 写入 task attributes；
  命名项在模型和工具产生副作用前先登记，重名活跃项 fail-closed。后台轮只从自己的 exact task link
  恢复原 root task id、任务正文和 Audit 属性；同 owner 的普通任务不会因另一条 Audit 正在运行而继承
  保证档。准备后启动复用稳定 `audit_id`，已发布要求优先于启动文字。watch 不再从 prompt、goal 或
  summary 重新猜测；同 URL 的不同 Audit 使用独立 watch id。harvester 在领取新批次时才读取新要求，
  已领取批次及其 redelivery 保持旧要求，全部结论落账后下一批才安全切换。
  运行时不指定必须由主代理或哪一个子代理消费，也不固定来源和子代理的映射；模型根据任务、积压、
  可用工具和当前协作状态自主决定。
- `agent/ingestion/harvester.py`、`agent/ingestion/watch_payloads.py`、
  `agent/common/structured_output.py`：保证档先把完整事件写 owner-scoped spool，再按时间、条数或累计体积
  组成有界批次。每条记录带稳定 `ack_id/source_ref/hash`；只有合法 verdict 原子写入结论账后才签收。
  常规模型视图不截断，极端超窗单条只在临时模型视图中保留明确标注的头尾，完整原文仍可由
  `source_ref` 和 inspect 动作查回。程序校验结构和引用，不替模型判断业务结论或选择后续处理路线。
- `agent/agent_core/runner/context.py`：前台聊天与后台任务共用 Agent 时，当前 prompt/run/task/tool-loop 按线程与 agent 弱引用身份隔离；对象销毁即清理，禁止 Python object id 复用把旧工作区带给新 Agent。
- `agent/adapter/manager.py`：把 `channel_chat_type/channel_chat_id` 与 user/message/conversation identity
  一起写入 gateway ask metadata；provider 专有字段在 adapter 边界归一，request worker 不依赖 Feishu
  payload 细节。控制命令在 `/ask` 前走 `/control`，不进入普通单飞队列。
- `agent/gateway_parts/queue_service.py`：request/response/history/index 文件队列。
- `agent/gateway_parts/request_worker.py`：认领、执行和终态归档。归档请求的 `status` 以最终 response 为
  权威，不能让 processing lease 的旧状态覆盖 `done/interrupted/failed`；lease 只保留运行期计数与心跳。
- `agent/gateway_parts/lease_service.py`：processing lease 和 heartbeat。
- `agent/gateway_parts/adapter.py`：文件 adapter 到 gateway ask 的转换，直接调用 `request_worker`。
- `agent/gateway_parts/channel_health.py`：把 adapter daemon 的 PID、heartbeat 与逐通道 JSON 状态投影为
  registry health；状态缺失、损坏、进程死亡或心跳过期均 fail-closed，不读取日志正文。
- `agent/core.py`、`agent/owner_scoped_pool.py`、`agent/gateway_parts/request_worker.py`：adapter health 是
  基础 Gateway 进程的只读事实，由 composition root 显式传给 scoped owner；各 owner 仍持有独立 registry、
  凭据配置和 conversation binding，禁止从 owner 私有 gateway 目录重新推导共享进程是否运行。
- `agent/gateway_parts/recovery.py`：processing 恢复，直接读取 `lease_service` 判断 heartbeat。
- `agent/gateway_parts/http_handlers.py`：HTTP 入口；`POST /ask` 在普通 active-turn steer 或入队前
  调用唯一 typed slash dispatcher，剥离 `/audit` 命令词并拒绝未知 `/XXXX`；调用方传入的
  `system_task` 没有权限，只有入口生成的白名单载荷可进入请求。`/result/<request_id>` 的 USER 权限始终从请求记录
  读取 owner，排队/执行态查 pending/processing，完成态查 done/failed，禁止把 response 正文当身份源；
  `/progress/<request_id>?since=` 复用同一 owner 权限并只返回 thread 已启用的 typed progress；
  `POST /control` 是用户会话任务的即时控制入口，管理员 `POST /stop` 仍只停止 Gateway 服务。
- `agent/gateway_parts/control_service.py`：按可信 owner/channel/conversation 解析精确 live request。
  会话 `/stop` 先触发命名中断和 transport abort，再持久 cancel/task/subagent 清理；`/verbose`
  直接读写当前 thread 设置，二者都不调用模型或写 transcript。
- `agent/gateway_parts/request_worker.py`、`request_execution.py`：CLI 文件协议只接受已规范化 task
  command；worker 执行前再次拒绝任何 slash 命令，防止旧队列或旁路把系统命令送进模型。
- `agent/gateway_parts/response_renderer.py`：响应渲染、响应文件结构化读取、客户端轮询状态去重。
- `agent/delivery/registry.py`：channel adapter、懒工厂、capabilities、配置状态、运行健康、当前结构化
  binding 和 target validator 的唯一注册表；新增 IM 通过注册扩展，不修改投递服务或能力工具。
- `agent/delivery/service.py`：普通最终回复、后台主动消息和显式发送的统一出口；组合可信
  `DeliveryContext` 与无收件人的 `ReplyEnvelope`，净化正文后走原生 text/reply/image/file API，
  返回 `DeliveryReceipt` 并对相同失败做有界去重。
- `agent/user_space/owner_quota.py`：管理员显式非零磁盘上限的跨进程准入锁；`max_disk_mb=0` 表示不限制并
  直接退出热路径，不扫描 owner 全树。启用时在锁内按完整 multi-file mutation 的最终字节判断，
  policy/usage/lock 不可读时 fail-closed。
- `agent/user_space/home_retention.py`：只按 typed retention policy、terminal authority 和时间生成/执行
  plan；task/scratch 使用执行前状态复验、trash tombstone、legal hold 和 audit。
- `agent/user_space/owner_maintenance.py`：记录 owner 上次维护尝试/成功和结果；损坏 policy 不执行删除。
- `cli/gateway_loops.py::_GatewayOwnerMaintenanceController`：用 owner discovery cursor 有界轮询，不创建
  scoped Agent；全局扫描频率与每 owner policy 的实际维护间隔分离。
- `agent/conversation/channels.py`：通道 typed context/envelope/attachment 与统一 user-facing reply projection。
  内部运行协议在此从外部正文中移除；宿主绝对路径只在真实通道出口显示 basename，内部 transcript
  保留原路径供后续工作续接。
- `agent/agent_core/tool_loop/natural_user_reply.py`：派工与 wait 的辅助自然回复出口；不携带旧 tool
  context/native IR/runtime injection，只按 typed runtime status、结构化工具调用、空正文和内部协议
  做机器形态校验；不再用自然语言正则猜完成、ETA 或大小。普通任务最终回复不经过第二次验收或摘要
  重写，直接使用主模型自然正文。Gateway 对 `user_reply_unavailable + 空正文` fail-closed，不写空
  assistant 修复队列，也不把请求标成成功；通道运行时 的空 final/streamed text 回退与 长期助手 的
  commentary/final-delivery 分离只作为边界对照，my-agent 仍由同一个模型回复投影负责正文安全。
- `agent/conversation/runtime.py`：后台唤醒继续使用内部协议做运行裁决，但在写普通 assistant transcript
  和返回后台 report 前必须经过同一 user-facing projection；原始内部协议只交投递服务做抑制判定，
  不得进入 compact 或 owner-local 会话搜索。主/子代理续接只消费 typed child lifecycle wake、active-turn
  input 和真实工具进展，不再运行一套无人接线的全树进度指纹判官。后台根任务轮按 durable task id 注册
  协作中断，发送前抑制 cancelled/abandoned/superseded 任务的迟到正文。
- `agent/capability/channel_message_tool.py`：主代理唯一 `send_message` 工具。收件人由 scoped owner
  决定，附件必须通过 task registry、owner 边界、ready 状态与 hash 校验；执行前占位和结果重放由
  通用 tool operation 账本负责，不再维护消息工具自己的第二份回执。
- `agent/adapter/delivery.py`：交互消息提交后的持久化异步回送；pending/sent receipt 支持重启恢复，
  只轮询既有 request_id，不重新运行 Agent；同一 pending 记录保存 progress cursor，进度和最终答复均
  通过统一 DeliveryService 回送。commentary/工具进度失败时仍前移 cursor，防止重复刷屏或阻塞最终答复；
  最终答复继续由独立耐久 receipt 保证。
- `agent/conversation/compact.py`、`compact_guard.py`、`compact_checkpoint.py`、`history_index.py`、
  `control_commands.py`：分别承载 owner/thread 唯一自动 compact、结构化近期尾部与失败熔断、
  完整恢复点、owner-local 旧聊天检索投影，以及 CLI/IM 共用 typed slash/task command；
  `/context` 只读自动压缩同一估算，`/compact` 复用同一 run lane/checkpoint/CAS；`/effort` 与 `/verbose` 共用
  `control_service._settings_thread` 取或建会话线程，档位写 thread 的 `reasoning_effort`（`default` 清除），回执按当前会话
  模型的运行配置说明实际效果（`reasoning_control.describe_config_reasoning_effect`，与发送同一换算：不支持、Responses 未声明
  none/minimal 的 off 都如实说明不改变请求，max 实际发 high 时写明，见 docs/design/REASONING_EFFORT.md）；检测相关
  （set 时的自动检测、`/effort probe`、`/effort revert <编号>`）全交给 `settings/reasoning_probe.effort_probe_lines`，先执行再渲染，
  检测在后台线程跑，控制命令不等网络；
  `/verbose off|on|full` 的持久状态仍在唯一 thread schema 中，不从自然语言推断 owner 或 compact 成败。
- `agent/capability/channel_message_tool.py`：`send_message` 的模型可见性与执行前检共用 owner provider/target、
  owner root 和 registry proactive capability；无外部通道的本地 transcript 只隐藏当前快照，不删除唯一工具实现。
- `agent/conversation/authority.py`、`task_promotion.py`：普通 transcript 唯一权威标记，以及任务候选的
  结构化选择、已完成或已中断任务重开、误建占位任务 supersede、提升和完成关闭。
- `agent/gateway_parts/supervisor.py`：gateway supervisor 的启动、停止、重启、heartbeat 健康判断和
  runtime status 写入；不拆成 facade/operation 影子文件。
- 旧 `chunk_service.py` / `context_tokens.py` facade 已删除；请求正文压缩、上下文显示和响应渲染走当前 request execution / renderer 主链路。
- `cli/gateway_loops.py`：gateway request worker 池、后台主代理 tick、heartbeat loop、owner maintenance 与
  Scheduler due-owner 有界唤醒；各 controller 只负责编排，不保存业务事实源。
- `cli/gateway_process.py`、`cli/gateway_client.py`：
  启动、停止、状态和客户端命令；`gateway_process.py` 直接承载公开 gateway 命令实现，不再转发到 `_gateway_commands.py`。
  停机后存活的后台会话（2026-09-24 深夜）：`_cmd_gateway_run_cleanup` 在模型调用结清之后调用 `_record_surviving_background_sessions`，经 `gateway_parts/background_sessions.surviving_background_sessions` 只读列出 owner 后台会话权威目录（`process_session_store_root(registry.workspace_root, registry.owner_scope_root)`，与 ProcessSessionTool 同源）里仍未终态的受管进程，每条带 session_id/status/started_at/uptime_seconds/command(≤200)/lan_reachability/listener_observation；有则写事件 `gateway_background_sessions_surviving`，收尾后 `_record_surviving_background_sessions_state` 把条数并进 state.json 的 `surviving_background_sessions`，`my-agent status` 在 Gateway 未运行时投影为 `background_sessions_after_stop`；扫描出错只记 `gateway_background_sessions_scan_failed` 的异常类型。受管后台进程按设计跨 Gateway 存活，停止仍走显式 `/stop` 或 `background_process stop`，停机不杀进程。
  停止收尾 `_cmd_gateway_run_cleanup` 的顺序：置位停止事件 → 取消本进程在途决策（决策线，出错只记异常类型；取消后最多等 2 秒让 observe 后台执行器落账，等待单独隔离，出错记 gateway_decision_drain_failed）→ 停 HTTP → 收三条循环 → 关闭本进程模型调用准入并结清仍在途的模型调用（唯一账本记 failed/`MODEL_CALL_INTERRUPTED_HOST_SHUTDOWN`，用量按缺报；关门后新登记的调用被拒 `MODEL_CALL_ADMISSION_CLOSED`；有在途才写 `gateway_model_calls_interrupted` 事件，账本出错只记 `gateway_model_call_settlement_failed{error_type}`）→ 给本进程仍在执行区间里的子代理执行器在各自 attempt 上打停机记号（`runtime_db/executor_liveness.mark_in_process_executors_host_shutdown`，重启收尾据此记 `host_shutdown_interrupted`，个数进收尾载荷 `host_shutdown_executors`，出错只记 `gateway_executor_shutdown_mark_failed{error_type}`）→ 列出停机后存活的后台会话 → 把决策点到达计数的尾巴落盘（决策线 `_flush_decision_reach_counts`，出错只记 `gateway_decision_reach_flush_failed{error_type}`）→ 清 pid/停止请求 → 写心跳与收尾事件（载荷含 `interrupted_model_calls` 条数）。覆盖本进程全部账本：账本构造时就登记进 `contracts/model_call_ledger` 的进程准入表（弱引用，J17 停机准入栅栏），Gateway agent、进程内 runner worker、owner 池作用域 agent 都在内；local/main 子进程 runner 各自收口。
  watch 返回必须分类为计划 stop、signal shutdown、有限轮完成或意外返回；SIGTERM/SIGINT 先落 typed
  stop request/forensics 再走同一 drain，意外返回非零退出，cleanup 另记 drain 结果。
- `cli/chat_parts/control_runtime.py`：终端 Gateway 模式调用同一 `/control`；本地直跑模式使用同一 typed
  command/状态渲染，并读取 plain/TUI worker 写入的锁保护 request id 控制本进程当前窗口；不得跨线程
  读取 thread-local `RunParams`。
- `cli/gateway_service.py`：systemd/launchd service unit 生成和安装/卸载入口；服务 cwd 固定为
  `<MY_AGENT_HOME>/service-cwd` 中性目录，不能继承安装命令所在源码 checkout，也不把该目录当 owner workspace；
  不再拆成私有 facade helper。
- `agent/gateway_parts/process_control.py`：进程存活、终止和等待退出的唯一进程控制模块。
  `daemon_control.py` 只处理 PID record、后台化、锁和 shutdown request，不再作为进程控制转口。
- `agent/tooling/process_registry.py`、`agent/tooling/process_sessions.py`、`agent/tooling/shell.py`：模型命令
  进程的独立生命周期权威。前台超时、
  用户中断、后台 kill 和日志上限都复用 registry 的完整后代树终止；POSIX 会快照后代及进程出生标识，覆盖
  bwrap `--new-session` 建出的嵌套 session。shell 只负责 2 秒有界 pipe drain，不能用无界
  `communicate()` 等待可能被孙进程继承的 stdout/stderr。后台启动把 host 注入的 owner/TUI session scope
  冻结进记录；模型只通过统一 `process_session` list/status/wait/network_status/stop 续接，不能用可猜 session id 跨用户读
  日志或停止，也不再用 shell sleep 轮询。子代理最终工具快照把它作为 `run_command` 的依赖闭包，覆盖动态
  capability grant 与旧任务恢复；owner 显式禁用列表仍做最后收窄。
- `agent/gateway_parts/scoped_locks.py`：机器级【进程单例】锁（pid+进程启动时间判归属，
  长期助手 风格）。用于"同一台机器同一 scope+identity 只有一个活进程持有"的网关身份独占；
  持有进程重复 acquire = 刷新心跳，死进程残留锁自动接管。`daemon_control.py` 是它的
  公共 API 转口。锁文件与锁目录走统一私有原语（`open_private_lock_beneath(exclusive=True)`，
  sclk 2026-10-04）：新锁文件 0600、新目录 0700，已存在目录不动权限，`O_EXCL` 先到先得语义保留。
- `agent/gateway_parts/daemon_metadata.py`：统一提供 process-domain（machine-id / macOS 硬件 UUID / 主机名 + PID namespace）、
  PID 和 start_time 身份。后台会话 claim 与 gateway PID record 共用，不复制一套存活判定。`process_host_id` 一个进程只算一次
  （`_cached_process_host_id`），macOS 硬件 UUID 走 libc `gethostuuid`（`_macos_platform_uuid`），不起子进程。
  工具操作持有者的同主机判定（`local_storage/tool_operations.tool_operation_host_id`，`runtime_db/managed_operation_store` 共用）也用它。
  写文件走 `_write_json_file`（temp + `os.replace` 原子替换）并在同目录 sidecar `.wlock` 上加 flock 串行化；
  临时文件由 `_write_private_tmp` 按 0600 排他新建，替换后的正式文件也是 0600，上级目录走 `ensure_private_dir`（缺失 0700、已存在不动；sclk3 2026-10-04，修“锁心跳刷新后变回 0644”）；
  该 sidecar 与其余锁同口径私有（文件 0600、缺失目录按 0700 新建、已存在的目录一律不动（lkp 2026-10-03 修正）、不跟随符号链接，已存在 0644 下次加锁即收紧），
  由 `_open_private_wlock_descriptor` 经 `common/nofollow_fs.open_private_lock_beneath_tightened` 打开后只在 fd 上 flock。
  写锁后缀刻意用 `.wlock` 而非 `.lock`：`scoped_locks` 的 `release_all_scoped_locks` 用 `glob("*.lock")` 扫描锁目录。
- `cli/gateway_process.py` 的信号处理：`_install_gateway_signal_handlers(paths, process_identity)` 把启动身份交给
  `_record_gateway_signal_stop_request`，与 `_run_gateway_service_loop` 比对的是同一份身份。

## 路径

gateway 服务运行态写当前 owner 的固定 service runtime，不再按 TUI cwd 哈希：

```text
owner_home/workspace/runtime/services/gateway/
|-- requests/
|-- responses/
|-- history/
|-- workers/
|-- leases/
`-- index/
```

不同 TUI/CLI 的项目范围随每个 ask 的结构化 `workspace={cwd, roots}` 进入请求；Gateway 只允许本地 owner
设置存在的绝对目录，并把结果持久化到 `conversation_thread.v7`。后续前台、后台 main、工具与子代理从
同一 thread 字段恢复，不读取守护进程 cwd，也不从 prompt 猜目录。Gateway/adapter 的显式相对配置以
owner workspace 解析，防止另一个项目目录派生出第二套 pid、队列或监听端口。

流式响应 chunk 写入被认领请求所在的 `requests/processing/<request-id>.chunks.jsonl`；即使执行者是
per-owner Agent，也必须跟随基础 Gateway 的权威队列记录，不能改从 owner Agent root 推导。请求结束时
随 request 归档到 `requests/done/` 或 `requests/failed/`，最终 response 会记录 `chunk_stream_path`。
移动前必须把最终 response 的 `done/interrupted/failed` 写回 request JSON，确保目录、请求记录、
`/result` 与 `/status` 不会一边终态、一边仍显示 processing。
客户端补读 chunk 时按 processing -> done -> failed 的结构化候选路径查找，不靠日志文本猜测。

## 规则

- `scoped_locks.py` 只提供进程对进程互斥，【不提供】进程内线程互斥：同进程任意线程
  acquire 同一把锁都是持有者重入（刷新心跳），任意线程 release 都按进程维度删锁。
  单进程多线程的临界区（如 request worker 池内共享状态）禁止复用这把锁，应使用
  `threading.Lock`（见 `agent/io/jsonl.py` 的线程锁与文件锁双层模式）。回归入口：
  `tests/test_real_io_concurrency.py::test_scoped_lock_process_singleton_reentrant_threads_and_cross_process_mutex`。
- request/response/history 损坏要显式报告 load_error，不能渲染成“没有记录”。
- USER 读取完成响应必须先用 pending/processing/done/failed 中的请求记录校验 owner；同 request id
  出现多份记录时必须全部归于同一 owner。归档缺失、损坏或任一身份不匹配时 fail-closed；只有具备
  all-user 权限的可信管理员可读取无请求归档的孤立 response。普通 USER 的完成 response 必须再经
  顶层字段白名单投影，新增内部字段默认不公开；损坏请求记录不得把 load report 路径返回给 USER。
- status/doctor 要能看到当前 processing request 的结构化租约事实，包括 request id、
  lease owner、attempts、lease/heartbeat/update age 和 chunk stream 路径；这些只用于观察，
  不作为调度或验收硬门。
- worker 秒退、参数错、import 错要立即标记失败状态，不能伪装成 processing/planning。
- 无限 gateway watch 没有 stop request 却返回时必须写 `GATEWAY_WATCH_UNEXPECTED_RETURN` 并返回非零；
- 后台主代理 claim 默认 TTL 90 秒（`background_claim_ttl_seconds`），续约心跳始终按 TTL 自动取安全
  间隔（默认 30 秒，2026-09-27 起不再有单独的心跳配置），不是 50ms 热写。同一进程域旧 owner 已死可立即接管；跨 Pod/旧 claim 无法证明时
  等待 TTL，保证 RWX 事实源上不会双执行。
  三个后台线程任一未在 drain deadline 内结束时写 `GATEWAY_DRAIN_INCOMPLETE`。计划停止与有限轮完成
  保持 exit 0，但 termination kind/reason 必须持久化。
- CLI `gateway ask` 和 HTTP `/ask` 都必须写 `conversation` 结构化字段；本地 CLI 默认使用
  `gateway-cli/default`，HTTP 使用请求体里的 `conversation_id` / `session_id` /
  `thread_id`，缺省为 `default`。Feishu 必须传真实 `chat_id`，话题再叠加 `thread/root`，不得退化成
  user id 或“该用户最近 thread”。
- ordinary channel input 始终走同一 thread：是否调用文件、派工或定时工具由模型决定，不预先根据
  文本分“聊天/任务”，也不接受外部 lane/task selector。`/audit`、`/goal` 只是同一 thread 上的显式
  overlay；多个命名项不建立第二份 transcript/compact。普通前台 turn 不猜多个 Goal 中谁是当前目标，
  后台续跑通过 exact `thread_goal_id + task_id` 只读取自己的目标。
- `task_progress` 是当前 workspace 的可选恢复笔记，普通模式和 Goal 模式都不以 open item 覆盖模型
  最终回复。只有精确 active Goal 在安全回合边界发布一个去重 wake，既不依赖 Todo 也不依赖工具数量；
  子代理等待只由生命周期事件接续。旧 Goal 周期策略到期时迁移为同一 wake，不再另起模型轮询。
- 持久提醒由 `agent/scheduler/` 的 owner job/run 事实源和 `schedule` action tool 管理。
  到期时以 typed wake metadata 回到创建时的同一 thread，不读取用户文本推断身份或会话；
  `wait` 只负责 active task 内让出，两者不共享第二份 transcript/compact。
- `SchedulerRepository` 仍是唯一公开 facade；内部按 job CRUD、run claim/lifecycle、store/quota 三个职责
  mixin 组合，避免一个超大类同时承担全部状态转换，但不会产生第二份 store 或替代入口。
- 普通 turn 不预建 task workspace；只有注册表 `promotes_task` 或结构化任务动作能惰性晋升。派出子代理
  本身不自动结束当前 turn；模型可继续协调，只有显式非阻塞 `wait` 或正常最终回复结束本轮。用户正文由
  LLM 自然表达，子代理执行和命令记录留在 TaskRun，不直接写普通 transcript。
- conversation context 只包含同 thread 已完成的 user/assistant raw tail 与该 thread 的 compact summary，
  并明确是历史参考；当前 `# User Task` 优先。固定 `conversation_history_max_turns` 只决定 compact 后
  优先保留多少近期 turn，不得在 compact 前截断累计历史。工具执行产生后台任务时用结构化 task link，
  不把旧 goal 拼进普通消息。
- assistant 历史正文不得保存或重放 `MAIN_AGENT/RUN/SUBAGENT` 内部协议；完成轮次的产物引用写入
  message metadata。后续“发我”使用 `Recent Artifact Refs.path` 调 `send_message`，不得重做旧任务。
- transcript 持久化对 user 消息 fail-closed；assistant 消息失败走持久 repair。conversation-backed
  run 禁止再自动写 owner-global dialogue memory，稳定偏好继续由 USER/preference authority 提供。
- 入站请求只从 exact request binding、未结束 Goal 或 active task 继承 cwd；thread 的
  `workspace_task_id` 本身只保留最近状态/导航投影。旧 v1/v2 thread 只在持续目标的精确 task id 或仅有一个
  合法 active 根任务时无歧义迁移；多候选时不猜。普通聊天不会改变 task lifecycle；新工作由首个工作工具
  懒建目录，精确旧项目写路径才允许回绑。`subagent-*` 和 `bg-main-*` 内部链接不能替代根工作目录。所有
  `promotes_task` 工具共享
  同一个执行冲突门；只有另一个真实 live executor 会阻止第二执行器，历史 task/open checklist 不会阻止
  当前消息开始工作。精确路径绑定会同步 run workspace；该决策不解析用户自然语言。
- 同一 `canonical_user_id + channel + channel_conversation_id` 同时最多执行一条前台 request；此外同一
  durable `thread_id` 的 foreground、scheduled progress、scheduled job 和 wake continuation 必须再共用
  `conversation/run_claim.py` 的执行 lane。Gateway 在 lane 内重新读取 compact/history/task state，避免
  排队期间形成旧快照；完成、失败、中断都必须成对释放并记录结构化终态。不同 thread 不共用此 lane。
- 子代理完成 wake 在消费前校验结构化 root task link；已 completed/superseded 的根只归档迟到信号，
  不再启动后台主代理或写普通会话。
- 成功完成 wake 可短暂按 thread 合并，但失败/阻塞必须立即处理；后台主代理的内部整合回复和用户通知是
  两个不同结果面。部分成功只更新内部任务事实，全部结束/异常/需决策才写普通 transcript 和外呼 IM。
- 每个后台整合轮在模型调用前只冻结一次子树阶段。只有采样时已存在的同 root DONE 通知可以随该轮合并
  确认；采样后新建的通知必须保留并触发下一轮。新鲜轮看到全部直接/递归下级终态后可直接发送模型自然
  回复，不能再等待 root task link 的 completed 状态作为机器验收。
- observation + wake 的生产顺序必须由 store 统一封装为 wake-first 发布；消费者不得依赖两个独立文件
  “通常会挨着写完”。内部 continuation policy 只有在 root 不再存在运行中子任务时才允许进入公开结果面。
- 后台主代理准入在 wake、observation、policy 和 claim 后最终边界都读取 RuntimeRepository 的同一份
  `main-agent-recovery-block.v1`。run/current attempt 为 `unknown` 或权威不可读时，来源保持 pending、模型
  与工具不启动，状态不变时不重复打日志；恢复后下一 tick 自然消费。observation 按
  `thread_id + root_task_id` 分批，blocked 项不计入每轮 runnable limit，避免旧任务堵住同线程新任务。
- 后台 task record 必须从 `ThreadTaskLink` 恢复权威 goal 与 workspace；任何 background prompt、wait reason
  或继承父 conversation task id 的子代理 prompt 都无权覆盖这两个持久字段。
- `run_command` 启动长期服务时只认结构化 `run_in_background=true`，并返回 process registry 的
  `session_id/pid/output_file`。命令文本里的独立 shell `&` 在 spawn 前拒绝为
  `BACKGROUND_PROCESS_MODE_REQUIRED/not_started`；这样 foreground shell 的退出或取消不会留下无账进程，
  模型也不能用同一命令内的一次 curl 探活冒充持续监听。
- `bind_task` 是 task identity 的唯一创建/补空入口：已有 goal/task_path/created_at 不可覆盖，跨 thread
  重绑 fail-closed；状态变化走显式 status/update 接口。调用者不再各自实现“记得保留旧字段”的软约定。
- 开启 per-user owner（发布默认）后，远程 channel 的 owner 解析/创建失败不得回退基础 agent；
  必须写 `OWNER_SCOPE_UNAVAILABLE` 失败响应并归档，避免重试期间或故障时串户。
- 私聊 owner 固定落 `owners/providers/<provider>/users/<user_id>`；群聊固定落
  `owners/providers/<provider>/groups/<chat_id>`。群聊必须同时有结构化 group chat type 和 chat id；
  缺少群 id 时不能凭 conversation id 猜一个 group owner。
- gateway 内部实现直接引用 owner 模块：ask 队列走 `request_worker`，lease/heartbeat 走
  `lease_service`，不保留单独的 `runtime.py` re-export 层。
- gateway ask 请求 ID 由 `new_gateway_request_id()` 生成；所有 CLI/chat/adapter 入口都应走
  `submit_gateway_ask()` 或同一生成器，不能用时间戳截断值自行拼 ID。ID 是队列、response、
  chunk stream 和审计记录的结构化关联键。
- gateway request worker 空闲轮询间隔是 `cli/gateway_loops.GATEWAY_REQUEST_POLL_INTERVAL_SECONDS`（0.2 秒；参数减量第 3 批起不再是配置项）；
  心跳节奏 `lease_service.GATEWAY_HEARTBEAT_INTERVAL_SECONDS`（5 秒）与心跳陈旧判定 `status_rendering.GATEWAY_STALE_SECONDS`（120 秒）
  同样是代码常量，后台主循环每拍取轮询与心跳的较小值并夹在 1～5 秒之间。
- 多 chat/gateway client 共享同一队列时，本地 IO 不应成为瓶颈；慢点应主要来自模型或外部服务。
- processing 目录只表示当前正在处理的 request；完成后的 request JSON 和 chunk stream 都必须进入
  done/failed 归档，便于多客户端观察和后续排障。
- 外部 channel 的目标结果使用 `conversation/channels.py` 的 typed decision 表达，provider validator
  由 `delivery/registry.py` 注册；投递服务不得把任意字符串交给 provider 后再依赖 HTTP 400 纠错。
  Feishu 当前使用 `receive_id_type=open_id`，因此主动外呼目标必须是 `ou_`。
- 外部附件发送不得接受模型指定的任意 channel/target，也不得只凭现存 path 发送；必须命中当前 owner
  的 artifact registry，发送前重新核对真实路径和 hash。公开 Gateway response 只返回文件名，不返回
  绝对路径；跨轮内部引用只存 owner transcript metadata。DeliveryService 从可信 request/operation
  身份为正文和每个附件生成稳定去重键；provider adapter 只能消费该键，模型参数和 ReplyEnvelope
  无权提供或覆盖。
- Feishu adapter 只有在请求已带官方 UUID 时才对 408/429/5xx 和传输超时做有界重试；同一正文、引用
  回复、分片或媒体消息的所有尝试必须复用同一个 UUID。4xx 明确错误或无 UUID 的请求不自动重试。
- adapter service 日志必须安装公共 log redaction factory/formatter；SDK 日志不因来自第三方模块而绕过
  secret 清理。投递失败日志禁止打印完整目标或消息正文。

## 2026-06-10 空闲 IO 与队列观测

- `GatewayInboxScanGate`（gateway_parts/request_worker.py）：inbox 目录 mtime 未变且上轮扫描为空时
  跳过 glob+逐文件读；带 2 秒粗粒度文件系统保护与 deferred（not_before_at）例外。每个 worker
  持有自己的门，空闲时单轮成本从全目录扫描降为一次 stat。
- worker-0 的 stale lease 恢复扫描改为按 `gateway_processing_timeout_seconds/3`（至少 2 秒）节流
  （cli/gateway_loops.py `_RecoverThrottle`），不再每个轮询周期全量扫 processing 目录。
- `conversation/runtime.py::_related_subagent_runs` 是后台完成合批、投递与 goal child-phase 的共用读取缝。
  managed 主链调用 `SubAgentManager.list_runs_for_root_report(root_task_id)`，由 LocalStore 根索引选择 exact
  run ids 后重读 canonical task；索引/load error 保守返回 unknown。只有没有 LocalStore 的显式
  local-unmanaged/fake manager 才使用全量 canonical fallback，Gateway 正常 tick 不得复制无关历史树。
- heartbeat 新增 `queue_ages`（gateway_parts/io.py `gateway_queue_ages`）：最老 pending 等待秒数、
  最老 processing lease 年龄，只读文件 mtime，仅用于观测展示，不参与调度或恢复决策。
- `agent/io/jsonl.py` 路径锁改为引用计数 + 容量水位回收，长驻 gateway 进程不再无限增长；
  Windows（无 fcntl）下线程锁仍是唯一互斥，引用计数保证不会出现双锁并行写。

## 2026-07-18 owner quota 扫描竞态边界

- `agent/user_space/owner_quota.py::owner_logical_usage_bytes` 是结构化 owner 写入口共用的逻辑用量事实。
  原子 JSON writer 与 SQLite 会在目录枚举后删除临时/WAL 文件；单 entry 随后 `stat` 返回
  `FileNotFoundError` 表示它当前已不占配额，应只跳过该 entry，不能让整个 owner 的 Scheduler/Memory/
  Persona/文件写入都误报 `OwnerQuotaUnavailable`。
- 仅 `FileNotFoundError` 可被当成并发消失：owner 根权限错误、非目录、目录遍历错误和单文件
  `PermissionError` 继续 fail-closed；regular file 只做一次 `stat(follow_symlinks=False)`，symlink 不计入也
  不跟随。锁内最终用量与整批变化的准入语义不变。
- 该分流对照 会话运行时 `会话运行时-rs/exec-server/src/local_file_system.rs::read_directory` 对枚举后 metadata 已失效
  entry 的跳过，以及 通道运行时 `src/security/installed-plugin-dirs.ts` 对 `ENOENT/ENOTDIR` 与其他读取错误
  的区分；没有按文件名、运行日志或自然语言猜“这是临时文件”。
- 回归分别制造枚举后原子删除、单文件权限失败和 owner 根权限失败，证明只放过真正不存在的 entry。
## 2026-08-21 cwd、控制根与 TUI 活动投影

- `ConversationThread` 的根 task link 是控制事实源；`/stop` 优先定位 `workspace_task_id` 对应的普通根任务，再由统一控制链递归取消其运行树，不把直属 child 当成新的用户任务。
- Tool Registry 的 cwd 来自服务启动时的项目根，或宿主显式注入的 `execution_cwd`；隐藏 task state 只保存账本与恢复材料，不能替代用户 cwd。
- `/client/notices` 的活动数量由 task link 的 `status=active` 投影，只负责展示，不参与调度、重试或恢复裁决。
## 2026-08-21 主会话 cwd 与写边界同源

- 本地/admin 普通会话进入持久任务后，`ToolRegistry.workspace_root` 同时写入可信 `execution_cwd` 并追加到
  `allowed_write_roots`；隐藏 task `work/output` 仍用于账本、临时工作和显式内部交付。
- 该扩展只发生在 default-scope 的主 conversation run。`cli_run`、task-local child 与 transient Audit
  不继承；远程 provider 的 owner/task wall 在后续步骤覆盖项目写根，继续 fail-closed。
## 2026-08-22 会话入口与恢复控制面

- `cli/parser.py` 把裸启动与显式 `chat` 都路由到轻量 fresh-session 入口；`resume` 必须携带唯一 session
  ID。`cli/gateway_client.py::cmd_default` 仅保留完整 parser 的兼容入口，不读取全局 task board。
- `cli/bootstrap.py::default_config_path` 是 CLI 与 service 共用的进程级配置默认入口：优先
  `MY_AGENT_CONFIG`，否则回到随包 YAML；显式 `--config` 做本次命令覆盖。
- `agent/startup_recovery.py` 虽保留历史文件名，但职责已冻结为 `status` 的只读投影；它不能改任务、attempt
  或队列。普通 attempt 启动恢复位于 `cli/gateway_process.py::_cmd_gateway_run_setup`（另把没有 runner 身份、无法证实死活的 current attempt 只读列进 `state.json` 与启动事件的 `unidentified_stale_attempts`，结清只能经显式命令 `runtime-stale-attempts --settle`），subagent 失联恢复位于
  `cli/gateway_loops.py::_GatewayOrphanReconciler`，两者都由同一 Gateway 持有。
- `agent_core/orchestration/dispatch/lock.py` 的权威是打开文件描述符上的 OS advisory lock。持有者 JSON
  只用于观测，不能授权抢占、拒绝恢复或判断进程生死；释放时禁止 unlink 共享 inode。

## Agent View And Control Service

`conversation/agent_control.py` 是 TUI、Gateway 与未来 Web 查看/控制代理树的唯一通道中立入口。
`view` 先用 owner、conversation root 与 canonical ancestry 证明 exact run 属于当前树，再返回
`conversation_agent_view.v1`；结束 attempt 不影响历史可见性。`guidance` 和 `stop` 在相同只读证明之后继续
执行 mutation gate，必须命中当前 active binding，不能凭历史关系修改已经结束或被替换的 run。

guidance 在入 canonical ledger 前还必须解析 exact current AgentAttempt：managed 模式只接受 RuntimeDB
中状态为 `pending/running` 的 attempt，task 文件里的 `runner_active_attempt_id` 只做冲突栅栏；
local-unmanaged 只接受已有的 task-local active pointer。解析成功后同一 attempt id 写入
`metadata.expected_turn_id`，供 runtime reserve、provider submission 和 consume 三段复用。拿不到 exact
attempt 时服务明确拒绝且不落消息，不能让下一代 attempt 继承无归属 guidance，也不能放宽 store 校验。

HTTP handler 只负责可信来源、`GatewayControlScope`、字段类型和错误状态映射。guidance 的稳定 operation id
进入 canonical guidance ledger，重试不重复插入。HTTP 成功只报 `queued/pending`，provider 消费由
child 的 `active_turn_input_consumed` 展示事件另行确认；stop 调用现有 `cancel_subagent_task`。客户端返回父视图只是
本地 navigation stack 变化，不会调用 stop；`Esc` 才向当前 exact run 发停止。终态 resume 不属于这组三个
入口，后续若实现必须另设显式 typed 合同。

## 模型可见的本机 Gateway 诊断面

`agent/tooling/gateway_status.py` 是本机管理员主代理唯一的模型可见 Gateway 诊断工具。它不接受路径、PID 或
端口参数，而从当前 Agent 的 canonical Gateway paths 读取 validated PID、state、heartbeat 与 hot queue。
`main_agent` 之外的 owner registry 不注册该工具，因此多用户请求不能读取宿主 PID、配置路径或全局日志。

`gateway_parts/status_rendering.py::gateway_runtime_snapshot` 是 CLI/工具可共同复用的结构化投影。Gateway 每次
启动把实际 config/model/bind/port 与 `log_start_offset_bytes` 写进 state；日志诊断只扫描该偏移后的有界尾部，
只返回计数，不返回日志正文。`no_new_log_bytes` 与 `quiet` 必须分开：前者表示没有文件观察证据，后者表示已
观察到本生命周期日志且没有异常签名。以上均为只读观测，不能反向改变任务、请求或进程终态。

## 本机多用户 thin TUI 的 owner 路由

所有 thin TUI 都连接基础 `local/main` 的同一个 Gateway 服务目录和 8420 listener，但请求身份不因此合并。
客户端把配置中的 `OwnerIdentity` 投影为结构化 `channel/user_id/chat_id`；Gateway 仅把固定
`user_id=local-agent` 的 `local/chat/cli/http` 历史入口留在 base Agent。显式
`channel=local,user_id!=local-agent` 必须进入 `OwnerScopedAgentPool`，群组使用 chat id，个人使用 user id。

scoped Agent 的 effective owner home 是 tasks、Memory、Persona、sessions、subagents、LocalStore 与审计的
共同根。请求正文中的 cwd、模型文字和 TUI 启动目录都不能覆盖它。客户端 probe 的仍是 base Gateway paths；
请求执行的则是 scoped Agent，这两个事实必须同时成立。

子代理后台 autostart 只有 exact `local/main` 使用基础 config 的 durable subprocess。任何其它 owner 都在当前
Gateway 内使用已绑定 owner 的 daemon dispatcher；原因是旧 subprocess 协议没有序列化请求级 owner，直接
复用会静默退回 `local/main`。daemon 只持有运行执行体，canonical task/attempt/lease/recovery 继续落该 owner
磁盘，Gateway 重启由统一恢复链接管。该规则按结构化 provider/kind/id 判定，不按 provider 名称粗分。

## Active-turn restart recovery boundary

`gateway_parts/recovery.py` 只负责证明旧 processing lease 的执行者已失效，并把同一 request id 写回 pending；
`request_execution.py` 只在该请求携带匹配的 `gateway_active_turn_recovery.v1` 时读取 owner-local tool index。
这两个事实都不能单独释放 RuntimeDB unknown。

最终恢复权威在 `RuntimeRepository.recover_recorded_active_turn_attempt`：调用方必须给出 request 文件中持久化的
exact task id、同值 run/request id，以及 carried archive 中的 operation id/status/tool 投影。仓储在一个 SQLite
事务里重新读取 root main/current attempt、tool operations 和 resource mutations；只有所有已启动工具均有
确定终态及匹配记录、资源稳定时，才执行 unknown→recovered、run unknown→created、exact exec lock release。
generic `create_attempt` 和 `recover_attempt_unknown` 不感知 transport marker，继续保持普通 unknown 人工恢复。

普通 unknown 的人工恢复入口是会话控制 `/recover`（`gateway_parts/turn_recovery_control.py`，由 `control_service` 按 kind 分派）。不带编号时保持原顺序：先按已认证 scope 对应 thread 的 `workspace_task_id` 经 `main_agent_recovery_block_for_task` 找根主代理；无参数只读列出 `unsettled_attempt_operations`，带处置值以 `conversation-control:/recover` 为 operator 调用 `recover_attempt_unknown`。主链不阻塞时，再由 `runtime_db/child_recovery.unknown_child_attempts_for_thread` 按 `tasks.thread_id` 列出未关 TaskRun 里 current attempt=unknown 的非根代理；恰好一条才处置，多条列清单并以 `RUN_RECOVERY_REJECTED` 拒绝无编号写入。

C8 的 `/recover <处置> <编号>` 只接受 `common/opaque_id.py` 的 opaque ID。空或纯空白 thread 无法证明会话归属，`recover_thread_attempt_unknown` 在打开写事务前直接返回 `target_out_of_scope`，因此不能拿新 IM 会话的空 thread 或历史纯空白 thread 命中 owner 历史。非空 thread 不使用锁外查看清单选择目标，而在同一个 `BEGIN IMMEDIATE` 事务里按编号重新定位并复核：仍属本 thread、TaskRun 未关、current attempt 仍为 unknown；失败分别给 `target_not_found`、`target_out_of_scope`、`target_ambiguous`、`target_not_unknown`，同范围重号不替用户挑第一条。成功复用主链 `_recover_unknown_attempt_conn`，事件按根/子写 `recovery_target`；根目标回执与无编号主链共用继续原任务提示。子代理随后仍经 `owner_agent.subagents.taken_over_successor` 判断 TAKEN_OVER，用 `settle_taken_over_run` 收成 cancelled，再用会话层 `conversation/task_run_closeout.settle_terminal_task_run` 走原 TaskRun 树收口；本层不导入 `agent_core` 或 `subagents`。`create_attempt` 的两处 unknown 闸和 `RUN_RECOVERY_REQUIRED` 客户端合同不变。

C9 的 `/recover owner` 是同一个 Gateway 控制服务里的管理员历史入口，TUI 只还原原命令，飞书也经 `control_service` 分派。管理员判定与 `/settings` 共用 `is_complete_local_admin_owner`：`owner_provider`、`owner_kind`、`owner_id` 都必须是非空可信字段，且为本机 `local/main`；正文自述、actor 和 metadata 不授权。`runtime_db/owner_recovery.owner_unknown_attempts` 只投影本 owner、`tasks.thread_id=''`、current attempt=unknown 的根/子代理编号、角色、开始时间、未确认操作数，不读 title、goal 或会话正文；历史 TaskRun 的 closed_at 不替代 current attempt 的 unknown 状态。

owner 处置分两步：`/recover owner <处置>` 只读预览并生成 12 位确认码，摘要绑定 owner、处置及排序后的完整 `(target_id, attempt_id)` 集合；`/recover owner <处置> --confirm <确认码>` 才在 `BEGIN IMMEDIATE` 里重读集合。集合变化返回 `target_set_changed` 且不写库；一致时逐条调用同一个 `_recover_unknown_attempt_conn`。每条 `attempt_recovered` 事件带根/子 `recovery_target`、`recovery_source=owner_history`、owner、确认码和目标总数，批次事件保存目标/成功/跳过/原因码。服务层按 `success_count` 回执：全成功沿原文案，部分成功返回已处理/跳过和原因码计数且 `ok=True`，零成功才说“没有恢复”。相同确认重送先读批次事件，返回 `idempotent=true`，全成功和部分成功回执都以“该确认已处理过”开头，计数复用原批次且不再次 CAS 或追加事件；事件 LIKE 只作粗筛，并显式依赖 `_append_event_conn` 当前默认 JSON 分隔符，最终仍逐字段精确核对。所有查看与预览只读；没有自动处置、过期规则、跨 owner 读取或 TaskRun 树规则变化。

生命周期命令的托管自停闸在 CLI 侧（`cli/gateway_host_guard.py`）：`cmd_gateway_run` 第一步写 `MY_AGENT_HOSTING_GATEWAY_PID`，
`cmd_gateway_stop` 与 `cmd_gateway_start --force` 在写停止请求前调用 `refuse_stopping_hosting_gateway(pid)`；`restart` 经 stop 继承同一拒绝。
`/model vector` 查看时，`model_profile_service._vector_text_control` 对管理员（`listing.can_change`）追加 `render_embedding_usage(EMBEDDING_USAGE.snapshot())`：进程内嵌入用量与召回方式计数（`retrieval/embedding_usage`，S7），只有数字和原因码。
聊天 `/model` 文字控制由 `control_service` 按 kind 分派到 `model_profile_service.execute_model_text_control`，
与 `/client/models` 共用 `_scoped_model_host`；为避免循环导入，分派处延迟导入该模块。

安全重启分三层：状态在 `gateway_parts/restart_service.py`（请求文件、进程内排空阶段、完成标记、冷却与防循环、发起方通知），
工具关口在 `concurrency/restart_gate.py`（`execute_tool_operation` 全程处在准入之内，只读工具不经过），进程动作在
`cli/gateway_restart_handover.py`（服务循环排空、接班或退出码 75、`--after-pid` 等旧进程、启动时消费标记与续跑通知）。
入口只有两个：`tooling/gateway_restart_tool.py`（仅 main_agent 注册，受 `enable_gateway_restart_tool` 控制）与
`gateway_parts/restart_control.py`（`/restart`，只认 local/main owner，使用 control_service 传入的权威 Gateway 路径）。
管理员另有 `/endtask`（`gateway_parts/end_task_control.py`，同样只认 local/main owner、由 control_service 按 kind 分派；列表与预览附后续工作事实码，直接调 owner 的 `scheduler_service.follow_up`，与定时执行收口同一个判定；`GRACE_BOUND_FACTS` 里的码加“（宽限期内才算）”）：只处理定时账本里 waiting、会话任务 active、运行库执行树没有未结束 attempt 的定时会话任务；确认时会话任务按 `expected_status=active` 改为 `cancelled`，再调 `SchedulerService.reconcile_waiting_run` 结算，不改运行库，也不停止任务启动的受管后台命令（预览与结果如实写明）；拒绝码 `END_TASK_*` 均登记在 `ERROR_CONTRACTS`。

后台 supervisor 的 `shutdown()`（`cli/gateway_loops._BackgroundMainSupervisor`）在关主会话与记忆策展两个执行池之前调 `wake_attempt_tracking.mark_inflight_attempts_stopping(now=...)`（毒丸 C6）：只给本进程在途、claim 与进程身份都对得上的尝试写停机标记，写失败逐条吞掉，停机本身不会因此失败。
管理员另有 `/wakes`（`gateway_parts/wake_ops_control.py`，同样由 control_service 按 kind 分派、只认管理员 owner）：列出唤醒毒丸已结案的后台唤醒（`store.wakes.attempts.quarantined()`），`/wakes replay <ID>` 只读预览，带 confirm 经 `attempts.replay` 按原 ID 与冻结内容写回 pending；来源（`attempts.replay_source`，结案记录读不出、还原不成信封或 ID 对不上都算读不出）、pending 冲突与领域终态（C4 的 `wake_domain_terminal`，唯一判定）核对不过就拒绝且不改文件，成功打 `[background-wake-poison]` 的 `wake_replayed` 事件。`/status` 的 `ConversationTaskStatus.quarantined_wakes` 与 `gateway_status` 的 `quarantined_wakes` 取 `attempts.quarantined_count()`，只数文件、不含已归档。
`recover_gateway_processing_requests(planned_restart=True)` 只在消费到新鲜完成标记的启动时使用；
`_pending_request_entry_sort_key` 按 `active_turn_recovery.cause` 把安全重启续跑排在新请求之前。
续跑边界：`request_execution._publish_gateway_turn_resumed` 在 `_handle_gateway_request` 创建 chunk writer 之后、执行本代之前，
对带续跑标记的请求经 `write_turn_resumed` 写一次 `turn_resumed{cause}`；TUI `tui_runtime._close_resumed_turn_generation`
据此收口上一执行代次的审批、思考、回复和未终态工具卡，续跑代次的工具卡与审批块号带 `:resume<代次>`。
排空期间 `dispatch_pending_requests(hold_reason=...)` 只写等待事实不认领；终端 `gateway restart` 默认走
`cmd_gateway_stop`（kill=True、stop_background=False）+ `cmd_gateway_start` 先停后起，被打断的回合由启动恢复续跑；
显式 `--drain`（且未给 `--force`）才走 `gateway_restart_handover.safe_restart_from_cli`（2026-12-07 起）。

模型输出、异常字符串、PID 年龄、目录内容和“看起来已完成”都不是恢复证据。恢复后新 generation 仍走普通
`_bind_main_agent_authority`；旧操作不会被 RuntimeDB 重开，模型只从 carried records 获得已做事实。任何
EXECUTING/UNKNOWN、已启动但未 settle、缺 archive、operation 字段冲突或 DIRTY/MUTATING 资源都返回结构化
blocked，由 Gateway 停止该 request，避免重复副作用。

执行换代与升级调和只把未确认的旧资源标为 DIRTY；已确认 STABLE 的资源记录、版本和确认时间保持，
下一代仍须通过原 fence 和 mutation CAS 才能再次写入。旧 attempt 失去执行权不撤销已确认的副作用。
既有 DIRTY 原因和时间也保持；不能按整个旧 attempt 已完成而跳过未完成资源，更不自动修复历史脏账。

# R211 模型菜单接口

`model_profile_service.handle_client_models` 为 `/client/models` 提供 owner 认证后的 list/add/select。
密钥不进入 ask/control/notice 队列；私有配置文件和运行快照分别由 settings/model_profiles 与 model_scope 负责。
这里不设操作白名单，operation 原样交给 `execute_model_profile_operation`（09-30 新增的 `add_models`、带 `connection` 的 `discover`、
`set_initial` 都由它分派，未知操作在 settings 层拒绝）。聊天 `/model` 渲染「默认」行时按结构化 `default_source` 区分部署默认与
管理员指定的初始模型，空列表提示指向 TUI 的「默认模型与共享」。

## 会话模型选择版本（P5-D Stage A）

`ConversationThread.model_profile_id` 仍是唯一有效模型引用。原 `conversation_thread.v10` 加法保存
`model_selection_revision`、`model_selection_source`、`model_selection_last_explicit_revision`：旧三字段全缺时
归一为 `0/unknown/0`，读取不写盘、不推断过去的手动意图；部分缺失、坏类型或矛盾事实拒绝，不能静默清零。
首次真实默认/继承绑定记 `1/default/0` 或 `1/inherited/0`，已有非空旧模型不能冒充新初始化。

`thread_model_profile_id(select=...)` 先验证原模型权限，在原 `ThreadStore.update_atomic` 中从最新版本加一。
同值显式选择也写 `source=explicit`、`last_explicit_revision=本次版本`，并在同一提交终结原 pending 建议；
实际模型引用改变才清上下文校准。普通读取、Compact 和其他线程状态更新不增加选择版本。
`update_atomic` 拒绝选择回退、跳号、未增版本就换引用，以及改写已发生的显式覆盖版本。

宿主后续自动采用可以在原 updater 比较预期 version/profile 和原 pending/workpiece 身份，再写
`source=automatic` 并保留最近显式版本；这些字段本身不授权采用、不表示容量足够，也不构成永久 pin。
旧请求迟到与配置/连接变更仍要分别复核，禁止把选择版本当连接版本。所有增强由宿主在原设置边界内自动运行，
失败保留原合法模型；不增加用户逐工作片确认。该片未改变 Gateway 当前模型冻结时点或正在执行的 backend。

## 2026-09-22 主会话首次请求自动采用（P5-D Stage C）

后续 Stage C 已把采用点移至准确 Gateway 车道内、原 PromptBuilder 完整准备之后。应用层 `gateway_model_observation.py` 只产生
本请求的一次 Jev 建议；`gateway_model_adoption.py` 用原模型请求回调检查同一冻结材料、provider payload、工具与历史，
在实际发送前按模型目录 generation guard → Gateway active-turn T → 原 thread CAS 的顺序提交。
同一事务保存 `source=automatic`、递增选择版本和 `send_intent_uncertain`；该状态只证明发送意图，HTTP 事实仍读原观察账。
这个状态**故意不在请求终态时结清**（2026-10-02 复核）：请求标记只是采用事务的投影，“实际发往哪个模型、供应商是否收到”只在原调用观察账（model_usage）里有权威事实，标记不另存第二份。审计投影给它和 `commit_unknown` 附一句固定 `status_note`。
发送前明确拒绝可沿原模型执行一次；提交后或写盘结果未知不跨模型重发。容量记录为有余量的工程估计，
未知模态/协议保持原模型。fake HTTP 联合302项通过，真实供应商主会话仍待验；细节见
`docs/tasks/DECISION_MODEL_MAIN_MODEL_ADOPTION_HANDOFF.md`。
集成时把跨 Gateway/core 的模型选择与 Compact 重载编排移至 `agent/` 应用层，并把 Tooling、Conversation、core 共用的线程本地 runner 身份移至 `runtime_context.py`。底层 Gateway/Tooling 不再反向导入 core；当前 import-boundary 守卫零发现，相关 10 文件 **268 passed、4 xfailed**。这项结构整理不改变原车道/发送 CAS 或已测真实请求结论。


## 完整恢复的应用摘要视图

`GatewayConversationContext.compact_context` 与 `AgentThreadTurnContext.compact_context` 保存本次原checkpoint解析的只读view，经RunParams交给历史、活动工具过滤及恢复器。scope显式传给原`load_conversation_compact_source`；thread与窄审计turn来源分别绑定真实宿主身份，不从最新局部摘要推断全线程历史。

`PreparedCompactRecovery`在原render/select捕获一次完整准备，候选只替换既有注入位置和历史；其拥有本次Compact时原自动压缩不能抢先写代次。成功CAS后按返回的获胜thread补齐实际checkpoint/base/coverage，已计量payload不重渲染。后台也通过该入口，新增的`background_compact_recovery`仅持请求内候选，不拥有wake/Goal/投递。初次/手动及其它活动归档入口仍按容量审计迁移，不能将现有本地切片当成全部宿主完成。


Gateway/child的carried活动归档恢复现由各自已准备参数投影历史和活动交接，均走PreparedCompactRecovery。child第0注入槽即使为空也保留，渲染仍为空串，确保纯替换位置固定；清除后的能力展示同步到下一次恢复surface，不能复活旧推荐。混合来源由公共恢复器先完成宿主历史替换，再统一替换已标记工具交接，最终投影与实际发送共用同一材料；原完整归档不裁剪，未知身份保留。

GatewayModelObservation现承接render/prepare_request/select三个顺序点：公共PreparedCompactRecovery先交回已确认上下文，再构建选模和拒绝回退基线；不重跑业务准备、不改变选择revision守门。control_service的手动入口按同一THREAD_COMPACT_SCOPE来源执行原writer/CAS，没有未来业务容量承诺。

`request_execution.py`沿原RunParams/结果传递临时native_compact_carry和逻辑turn；`conversation/compact_carry.py`负责身份/view校验、精确释放ID与IR深复制，`runtime/loop_support.py`在真实工具循环边界捕获。observer仍拥有完整恢复安全点及原CAS，无新增持久表。

<!-- 媒体来源片 3adb61904 的既有记录；不代表当前 Compact 集成已验。 -->
媒体原件权威位于 owner_home/media/input/<sha256>，通用实现为 agent/conversation/input_media.py。GatewayAskExecutionOptions / GatewayAskParams 携带小 refs，request_execution 在认证 owner 下验证后写入 task_attributes.input_media，UserTurn.media 保留原生历史；后端网络边界才编码，不新增队列或 provider 状态库。

## 2026-09-25 审批链的 owner 长期授权（operation grants）

- 声明：工具 runtime policy 的 `ApprovalPolicy.owner_grant_parameters=(("参数", ("值", …)),)` 说明哪些结构化参数值代表"可被用户长期允许的一类操作"；
  `_validate_runtime_policy` 要求参数是 schema 里的公开参数。首个使用方：`run_command` 的 `background_listen_scope=lan`。
- 请求：`tool_loop/round_execution._owner_grant_key` 从本次 `tool_runtime_snapshot` 的该工具策略算出 `grant_key`
  （`contracts.tool_approval.operation_grant_key`，形如 `run_command:background_listen_scope=lan`），`build_tool_approval_request` 把它写进 binding
  并追加选项 `allow_owner`（decision `approved_owner`）。host command 审批不提供该选项。
- 决定：`user_space/operation_grants.py` 是唯一权威（owner `tool_policy.json` 的 `operation_grants`）。`autonomous_tool_decision` 对带 grant_key 的请求
  只在已授权时返回批准，未授权返回 None——自主模式不会替用户放开这类边界。`StreamApproval.request` 在发布面板前先问宿主提供者，已授权则直接
  `permission_resolved(owner_granted=true)`；用户选 `approved_owner` 后经 `request_execution` 注入的 `grant_recorder` 落盘。子代理/后台的
  `AgentToolApprovalSinkMixin.request_permission` 做同样的预检与落盘。
- 边界：会话级缓存（`approval_session.py`）仍然只是本 Gateway 进程内的一次授权复用，不会被扩成 owner 级；owner 级授权只来自用户在面板上的显式选择。
- `cli/gateway_process._build_run_state` 写入 `runtime_prefix=sys.prefix`，`gateway_parts/http_handlers.handle_status` 原样投影；这是客户端比对安装的唯一结构化事实，不写版本文案（2026-09-25）。

## 能力包的原任务状态接线（2026-09-25，首片）

`scheduler/tool` 从当前快照选中 capability:<id>；`scheduler/repository` 规范和持久保存完整引用，
`scheduler/service` 对同内容重装后的不同 activation_id 也拒绝自动启动。
`conversation/models.ThreadTaskLink` 和 `store_tasks.TaskStore.pin_skill_reference` 是主任务包版本的唯一持久位置，
不复制插件安装状态。`capability/task_references` 组合可信运行身份与原任务库；普通后台沿原任务链接恢复。

## gateway stop 的遗留后台进程事实（2026-09-28）

`gateway_parts/background_resource_report.py` 只读 `ProcessSessionStore`（由 `process_session_store_root(workspace, owner_home)`
这一条口径算出，与写入端同源），把记录投影成结构化事实：`session_id`、`status`、`pid`、`host_pid`、`started_at`
与 `execution_scope` 的 `thread_id`/`root_task_id`/`run_id`/`attempt_id`；命令正文、cwd、输出路径一律不进投影。
停止只按已登记的精确执行身份冻结意图（`ProcessExecutionScope.matches` 要求 owner 加 thread+root task 或 run，
空目标被拒绝而不是变成通配），实际回收仍由原 host 完成；`cli/gateway_process.py` 默认只打印，`--stop-background`
才调用它。`gateway restart` 的停止阶段显式传 `stop_background=False`。

## 受管后台资源的两个停止入口（2026-09-28）

`gateway_parts/background_resource_report.py` 是唯一的事实投影与停止入口，被两处复用：
`cli/gateway_process.cmd_gateway_stop`（默认只列，`--stop-background` 才停）与
`cli/chat_parts/control_runtime._stop_session_background_resources`（会话内 `/stop` 在无运行中回合时）。
两者的差别只在**筛选范围**：gateway 侧列出本 gateway 全部登记资源，会话侧用
`session_background_processes` 按精确 `thread_id` 收窄到本会话，绝不退化成 owner 全量。
登记表根地址两侧都必须用 `process_session_store_root(workspace, owner_home)`（写入端见
`tooling/shell.py:1199`），换成 `agent.root` 或 `owner_home` 会读到不同目录。

## 受管后台资源的第三个停止入口：Gateway 会话级 /stop（2026-10-01，C12a）

`gateway_parts/control_service._stop_session_leftovers` 是 Gateway `/stop` 在"没有热请求、也没有可控根任务"时的出口（TUI 与飞书共用）。
选择交给 `background_resource_report.freeze_session_leftover_processes`：本会话精确 `thread_id`，减去保护集——本会话仍 active 的任务
关联加执行状态里仍在跑的任务（`_session_protected_task_ids`；任一来源读不出就抛错，入口报 `TASK_RESOURCE_STOP_UNCONFIRMED`）。
冻结走任务停止同一个 `tooling/process_resource_stop.freeze_process_stop`（按记录自己的 thread/root_task/run，空 run 不停），回收在锁外线程
调 `cleanup_session_leftover_processes`。与本地入口的差别：本地入口仍走 `stop_background_processes`，同步等 host 回收、按真实终态
报告；Gateway 入口不在控制请求里等待（控制请求有 30 秒客户端上限），回执只说"已受理、正在按进程组回收"。没有运行中回合时的
`/interrupt` 两个入口都不进这里。

# Gateway Structure

## 派发线程存活账本与扫描门取样时机（2026-09-28）

- `gateway_parts/loop_health.py` 的模块级 `loop_health` 是派发线程健康的**唯一事实源**：只记内存、不做 IO。
  `dispatcher_alive` = 已登记、未记退出、登记的线程 ident 仍在 `threading.enumerate()`；四态 not_started/running/vanished/exited。
  心跳（`_write_gateway_heartbeat`）与 `/status`（`http_handlers.handle_status`）都只是把 `snapshot()` 扁平并入载荷，
  **不得**各自另算存活或复制第二份状态。
- `cli/gateway_loops._print_gateway_loop_error` 是所有后台循环错误打印的唯一入口，且**绝不抛异常**；打印失败记入
  `loop_health.note_print_failure`。新增后台循环的错误处理必须走它，不要自己 print。
- 派发循环结构：`_gateway_request_loop`（起停、兜底、退出记录）→ `_run_request_dispatch`（主循环）→ `_guarded_dispatch_tick`
  （tick 守卫 + 起止记账）。tick 各段自己的 except 只负责打印，逃逸出来的一律由守卫接住；线程真的退出只可能是派发者构造/关闭失败
  （Exception，吞掉）或 BaseException（上抛），两者都留 `gateway_request_loop_exited` 事件。
- `GatewayInboxScanGate.should_scan` 总是先取样 inbox mtime，`record_scan` 以该扫描前样本为基线；扫描期间目录再变则置
  `_scan_required`。改扫描门时不要把取样挪回扫描之后；2 秒粗粒度保护只是补充，不是这个竞态的修复。
- 适配器常驻进程（`cli/adapter.py`）：`_write_adapter_state_guarded` 是常驻循环里**唯一**允许调用的状态写入口（OSError 记账不抛，
  其它异常照常上抛）；退出收尾只走 `_finish_adapter_process`，顺序固定为停适配器 → 删 pid 文件 → 状态写非 running，不要调换
  （删 pid 文件不需要磁盘空间，是磁盘写满时最后的结构化痕迹）。状态文件用 `write_json_file_atomic`，不要改回 `write_text`。
- `/status` 的适配器存活只信 `channel_health.adapter_process_facts`（按 `adapter.pid` 的进程存活），状态文件的 `state=running`
  不能单独当作"活"；`channel_health.adapter_runtime_health` 仍是 registry 健康投影的入口，两者共用同一套 pid/状态读取，不要再长第三套。
- 循环出错节奏只由 `cli/gateway_loop_backoff.LoopErrorBackoff` 决定：`_guarded_dispatch_tick` 与 `_supervisor_tick_survives` 都返回
  "下一拍前要等的秒数"（有活 0、空闲轮询间隔、出错退避），循环体只负责 `stop_event.wait`。新增后台循环要接同一个工具，
  不要各自 sleep 常量或无限打印；打印限流不影响 `loop_health` 的计数。
- 对外错误字段：`loop_health`/适配器状态里的 message 一律经 `common.log_redaction.redact_sensitive_text`；`/status` 的读取错误只暴露
  `category`/`context`（`channel_health._load_error_subset`），不带 `path`/`message`。

# Gateway Structure

## 后台循环盘点：谁接了退避/限流/记账（2026-09-29）

| 循环 | 入口 | 接入方式 |
| --- | --- | --- |
| 派发循环 | `_gateway_request_loop` → `_run_request_dispatch` → `_guarded_dispatch_tick` | 逃逸异常与派发段失败共用 `dispatcher.backoff`：有派发不减速，空闲且派发段失败等 `max(0.2s, 退避)`；恢复/终态投影/输入回执调和三段各自一份退避（`_run_segment`），失败只推迟自己的下次到期，派发轮询不动 |
| 后台主循环 | `_run_background_main_ticks` → `_supervisor_tick_survives` | `LoopErrorBackoff`，出错等 `max(poll_interval, 退避)` |
| owner 维护循环 | `_GatewayOwnerMaintenanceController.run` | `_run_loop_with_backoff`（interval 默认 60s） |
| 调度器到期循环 | `_GatewaySchedulerDueController.run` | `_run_loop_with_backoff`；启动时的一次性 legacy 修复仍单独打印一次 |
| 孤儿恢复循环 | `_GatewayOrphanReconciler.run` | `_run_loop_with_backoff`（poll = interval/10），finally 仍回收线程池 |
| 心跳循环 | `_gateway_heartbeat_loop` | 记账 + 限流打印，**不退避**（节奏本身就是限流） |
| 请求租约心跳 | `lease_service._run_heartbeat_loop_body` | 不接：每请求短命线程，自带连续失败停机（`_should_stop_heartbeat`） |
| supervisor 进程 | `supervisor._monitor_until_stopped` | 不接：独立进程，按 check_interval 一次健康检查最多一条日志 |
| 后台主循环内的 owner 车道（curator / skill learning / owner_build） | `_BackgroundMainSupervisor` | 不接：`BackgroundLaneRetry` 按车道冷却 30 秒，环境级故障按车道暂停 |
| 请求执行 / 终态化 | `_RequestDispatcher._execute` | 不接：每请求一次性错误，不是循环 |

- 规则：单一 tick 的后台循环一律走 `_run_loop_with_backoff(stop_event, tick, _LoopSite(...))`；出错等待 = `_wait_after_loop_error(backoff, interval)`
  = `max(interval, 退避)`，永远不比循环自己的节奏快。`_LoopSite.loop` 是 `loop_health` 的计数键，`context` 是错误报告上下文。
- `loop_health.snapshot()` 的 `loop_error_counts`/`last_loop_errors` 按 loop id 分开；`dispatch_tick_errors` 只投影 `dispatcher`。
- 错误归因：`runtime_errors.environment_cause_fields` 只沿显式 `__cause__` 找 `OSError`/`sqlite3.OperationalError`，命中补
  `cause_type`/`cause_category`，**不改 category**（category 参与控制流：`cancel._explicit_target_is_absent` 只认
  `error_type == "FileNotFoundError"`，不要再拿 category 当存在性判据）；不沿 `__context__`。新的包装异常必须 `raise ... from exc`
  保住原因链，不要把根因塞进消息文本再靠文本判断。

# Gateway Structure

## 持久化指纹的版本约束与对账错误的出口（2026-09-29）

- 插话幂等回执的指纹口径由 `store_guidance_records.GUIDANCE_INPUT_DIGEST_VERSION` 定版；改口径 = 加新版本 + 保留旧版本计算 +
  在 `test_guidance_receipt_digest_compat.py` 钉新的固定样本值。判定是否同一条输入只准调 `guidance_receipt_input_matches`
  （校验与 `append_once` 重试共用），不要再直接比较 `input_digest` 字符串。
- `reconcile_gateway_input_receipts` 的 summary 是结构化事实：`terminal_unknown_errors`/`last_terminal_unknown_error` 表示"试过但因坏账/IO
  无法收口"，派发者对账段必须经 `raise_if_input_reconcile_unsettled` 上报；`_write_terminal_unknown` 只在状态或错误变化时落盘。

## 普通消息入口回执（input_receipts）的状态语义（2026-09-29）

`GatewayInputReceipt.state` 只有五个值，含义按结构化事实读，不要按字面猜：

| state | 含义 | 是否终态 |
|---|---|---|
| `pending` | 已入账，作为 guidance 行等目标会话的活动回合认领（delivery=current_request/next_turn） | 否 |
| `active_pending` | 已绑定到某个活动回合（`target_turn_id`），等它认领 | 否 |
| `consumed` | 活动回合认领并消费 | 是 |
| `queued` | **已提升为普通 inbox 请求**：`queue_gateway_input_locked` 把回执里冻结的 `prepared_request` 原样物化成同 `request_id` 的普通请求，由派发器按前台回合执行（会话被后台 claim 占着就等车道）。不是"还在等送达"；它对应的请求记录在 `requests/{done,failed,terminal}` | 是 |
| `terminal_unknown` | 已认领但无法证明消费，或回执坏账；不送达，等对账（带 `reconcile_error` 的会计入 summary 并上报循环守卫） | 对账前是 |

- 提升点只有 `queue_gateway_input_locked` 一处：回合结束未被认领（`settle_gateway_inputs_for_turn`）和对账时目标已终态且 guidance 被拒绝
  （`reconcile_gateway_input_request`）都走它；物化幂等（inbox/processing/terminal 已有同 id 请求就只核对指纹）。
- 没有任何过期规则：提升与物化不看年龄。回执本身没有 `created_at`，`updated_at` 是状态变更时间；原始提交时间在 `prepared_request.submitted_at`/`created_at`。
  真实送达延迟 = 对应请求的 `ended_at` − `prepared_request.submitted_at`，不能用回执 `updated_at` 距今的时间当"等待时长"。
- 模型执行一条被提升的请求时只看到 runtime facts 里的 `current_local_time`，看不到这条输入的提交时间（信封没有 promoted_at/延迟字段，历史消息不带时间戳）。
  迟到送达只发生在"提升时刻远晚于提交"：目标回合跑很久未认领、或回执卡在 pending/terminal_unknown 事后被对账提升（2026-09-27 那条插话）。改法见 DESIGN_LEDGER「普通消息迟到送达」条目（待定）。

## 后台会话任务回合的停止定位与专用可中断名（2026-09-28）

派活/消息回合由 `background_claim.run_claimed` 在**后台片**里执行，不在 `paths.processing` 的前台窗口请求集合中，
也没有 ConversationThread 的线程任务关联，认领记录的 `task_id` 还是空串——所以
`_running_background_input_target` 对这类回合**恒不成立**（真实链路实测确认）。

停止定位因此改走 `_bound_background_turn_is_running`：只读两件真实存在的结构化事实——
①目标会话里某条会话任务的 `conversation_request_id` 等于这个 turn（由 `session_tasks.bind_turn` 在认领时写入）；
②目标会话的后台认领记录仍在 `running`。两条都成立才算"这一轮确实在跑"。

中断名由 `conversation/control_commands.session_task_interrupt_name` 生成（前缀 `session-task-turn:`），
**只由这条派活片注册**，与前台 `conversation-request:{id}` 在任何 id 取值下都不可能相等；
`run_claimed` 一进来就注册（覆盖领取、准入与执行全程），退出 `with` 时自动注销，其它唤醒来源的注册逻辑逐字不变。

另：会话消息唤醒（`SESSION_MESSAGE_WAKE_REASON`）必须和派活一样把本片的会话身份写进
`task_attributes["conversation_thread_id"]`，否则 thread 邮箱查不到目标队列里那条消息，
注入被 `if entries and turn_id` 短路——消息不认领、不确认，回执一直 pending，下一轮又被注入一遍（同一消息处理两次）。

`_background_wake_source_admission` 增加一条"内容已被消费就不开回合"的准入 `session_message_consumed`
（常量 `background_claim.SESSION_MESSAGE_CONSUMED_ADMISSION`）：只有回执为 `consumed`（模型已对带着这条消息的调用作出返回）才算。
`reserved`、`submitted` 可逆（调用失败退回 `reserved`，`release_reserved` 把提交前死掉的预留写回 `pending`）；
`rejected` 也不算——目标忙时消息已注入、在途调用未返回就被 `/stop`，终结时 `reject_reserved` 把它改成 `rejected`，
这条消息仍要靠唤醒回合交给目标。读不到回执或读取抛异常一律照常开回合（fail open）。
准入命中时 `run_claimed` 结 claim 之后还经 `retire_source`（与 `terminal_task_link` 同一条路径）把唤醒结案——只结 claim 不结唤醒时，
唤醒会留在 pending 每拍被重新认领（空转，2026-09-29 实测 10 拍 10 次）；其它准入码（变化、读不出、已不在队列）不动来源。
判据所需的 guidance store 由 `_background_claim_dependencies` 直接传 `scheduler.store.guidance`（不用 `getattr` 兜底，
替身缺属性由测试夹具补）：早先实现用 `pending_one.__self__` 反查，拿到的是 WakeStore，没有 `.agent`，判据因此从未生效。

补充消息的回合收尾：前台 `request_execution._handle_gateway_request` 在 finally 里调 `_settle_pending_gateway_guidance(agent, request_id, failure)`，
后台片异常结束时 `runtime._settle_unconsumed_background_turn_input(agent, request, failure)`；两处都把回合抛出的异常交给
`reject_pending(failure=...)`，会话消息与派活正文这次释放计不计次只按唤醒毒丸的 `verdict_for_error` 判（只计会让回合崩溃的失败）。
开跑前还有一道：`_execute_wake_signal` 解析交付路线之前调 `_retire_cancelled_task_wake`，只对派活唤醒按信封自带的
`session_task_id` 直接 `session_tasks.load` 读会话任务是否已 `cancelled`（不按绑定反查：排队中取消的任务还没绑定回合），
命中就释放定时租约、结案唤醒，不开模型回合（重试等待中或排队中被取消的任务都不再开跑一片）。
交付前的取消判定有两处：`background_claim.run_with_heartbeat` 在 `run_once` 之后再查一次本线程中断旗，把认领结算成 cancelled；
`runtime._run_agent` 在交付前读持久的结构化事实（会话任务是否已 `cancelled`，按派活唤醒自带的任务号读，与开跑前判定同一个
`_session_task_turn_was_cancelled`），不依赖本线程的 `is_interrupted()`
（per-thread，停止旗不在本线程时读不到）。
`run_with_heartbeat` 里 `run_once` 之后的二次检查**只对绑定了会话任务的回合生效**
（`_host_delivery_bound_turn(kwargs)` 非空）；其它唤醒来源逐字保持原返回——普通后台运行能被普通 `/stop` 打到，
对它套这道检查会丢掉已交付的答复、认领记成 cancelled。

唤醒毒丸接线（第 3 步 C2/C3）：唤醒车道的批次消费包在 `wake_attempt_tracking.track_wake_attempt` 里，调度器按会话登记这次尝试，
`_execute_wake_signal` 经 `current_wake_attempt` 取到它，作为 `BackgroundClaimDependencies.attempt` 交给 `run_claimed`
（领到 claim 先 `begin`，片结束回调 `settled`）；执行路径用 `_note_wake_execution`/`_note_wake_error` 填入结果路径（claimed、
只重投、额度回退）与异常。跳过阶段 `_skip_pending_wake_signal` 先问 `wake_attempt_deferred`（持久退避、preflight、坏账结案），
就绪扫描 `_wake_waits_this_tick` 用只读的 `wake_attempt_waiting`，与跳过阶段同一判据、同一时间基准。尝试账是失败计数的唯一权威；
内存里的 `_wake_retry_after` 照旧只管本进程的 30 秒重试间隔，两者取较晚的一个。观察、策略车道不经过这里。
领域收尾（C4）在 `wake_domain_closeout.py`：`quarantine_wake` 结案成功后调 `close_out_quarantined_wake`，停滞提醒调 `notify_stalled_wake`；
`BackgroundClaimDependencies.close_out_source` 由 runtime 绑定 `close_out_abandoned_source`，在 `retire_source` 之前执行。

## 发现层的执行总账重放：两条规则同运行时收口边（2026-10-01，C12c）

`owner_wake_discovery.unfinished_task_ids` 扫完会话任务关联后调 `_reconcile_terminal_conversation_task_runs(repo, link_statuses, links_root)`，
每条开放 TaskRun 由 `_task_run_reconcile_reason` 决定原因：唯一可读的终态关联 → `conversation_task_<状态>`；没读出状态时，
`_conversation_task_link_dirs` 列全规范目录（根不存在算空、列目录出错返回 None 不补关）、任何目录都没有 `<task_id>.json`
（读坏的文件算"有"）、根主执行轮已终态 → `no_conversation_task`。两条都只经仓库的 `settle_task_run_if_agent_tree_terminal`
写（operator `wake-discovery-task-run-reconcile`），与 `conversation/task_run_closeout.settle_terminal_task_run` 的运行时收口边同口径。

## 对外通道的路径脱敏说明（2026-10-02）

- `conversation/channels.py` 的 `project_host_paths_report` 返回脱敏后正文和替换处数。
- `project_message_paths_for_channel` 只给整条消息出口用：`DeliveryService.deliver`、`request_history` 的最终回复与逐条说明、消息工具的投递记录。替换过路径就在末尾附 `HOST_PATH_REDACTION_NOTE`。
- 摘要片段与流式进度仍用 `project_host_paths_for_channel`，不附说明。

## 用户中断的续接窗口：控制入口与账本自愈怎么对上（2026-10-02，第 7 条）

- 事实源只有一个：`runtime_db/user_interrupt.py` 的 runtime_events `agent_run.user_interrupted`，绑定被中断的主执行代次（`current_attempt_id`），payload 记 task_id、来源（`gateway_interrupt` / `local_interrupt`）和当时的窗口秒数。
- 写方：Gateway `control_service._stop_active_task(interrupt_only=True)`（按任务取主执行轮当前代次）与本地 `control_runtime._execute_local_stop`（用 `LocalRunControl` 已发布的精确身份）。只在真的中断到一轮时写；写失败退回旧行为。
- 读方：发现层 `_filter_by_runtime_authority` → `_user_interrupt_still_resumable`。主执行轮 cancelled 且当前代次有事件、未过 `USER_INTERRUPT_RESUME_SECONDS`（24 小时）时跳过；过期后 `_ledger_heal_reason` 给收口记 `user_interrupt_expired`。
- 续接走原路：关联一直是 active，`request_context._gateway_workspace_task` 照常选中原任务；新代次开出后事件不再匹配，自然失效。

## /status 子代理计数与异常细分（2026-10-02）

- `_SubagentStatusCounts(total, running, done, other, other_labels)`：前四项与旧四元组同位同义（`_control_record_is_executing` 按下标读），`other_labels` 是异常子代理按界面标签的计数，按数量降序。
- 标签只经 `conversation.agent_activity.subagent_display_label` 取得（转调 `runner_display_projection`），网关层不直接导入 subagents（import 边界）。渲染在 `conversation/control_commands._subagent_label_breakdown`，TUI 走 Gateway 时由 `control_runtime._label_counts` 有界解析。

## 工具默认收起声明（2026-10-02）

- 持久提醒工具 `schedule`（`agent/scheduler/tool.py`）带 `default_deferred=True` 与 `deferred_summary`；是否真的收起由 ToolRegistry 按 `tool_default_deferral_enabled` 统一决定（`tooling/registry._declared_deferred_names`），调度器本身不感知。

## G4 本机 Gateway 端口拒绝（2026-10-03）

- 进程内注册表 `attempt.sandbox` 的 `register_gateway_bound_port` / `unregister_gateway_bound_port` / `gateway_bound_ports`：Gateway `http_service.start/stop` 登记与注销实际绑定端口；模型命令在 Gateway 进程内执行，所以 `tooling/shell._sandbox_exec` 读得到。
- `AttemptSandboxSpec.deny_gateway_ports` 只由模型命令沙箱填写；macOS 由 `_gateway_port_denies` 生成 `*:<port>` 出站拒绝、排在 `_spec_rules` 最后。插件进程沙箱不填（它要连 `/plugin-host/query`）。
- 不在 Gateway 进程里（CLI run、测试）注册表为空，不加规则；同机其它 Gateway 实例不在第 (1) 层范围（靠第 (2) 层）。

## 修法 B 收口提示的结构化通道（2026-10-03，rfs）

- 重试进度事件 `provider_retry_event` 的 `retry` 载荷新增可选 `final/error_code`：`final=True` 表示「已到总时长上限、本轮不再重试」，`text` 用 `request_errors.gateway_client_error_message` 的已登记用户文案；普通重试载荷字段不变。
- typed sink 协议（`write_provider_retry`）新增可选收口参数包 `params={"final": True, "error_code": ...}`：正常重试不传（老 sink 照常工作），收口时传；不认识的旧签名会因未知参数抛 TypeError，由 `provider_transient_auto_resume` 吞掉并退回文本回调。
- 消费方：TUI 读 chunk 的 `runtime_progress.text`（`tui_runtime._publish_runtime_progress`）；前台转录 `GatewayForegroundTranscriptSink._consume_event` 把 `retry` 转给 `BackgroundTranscriptSink.write_provider_retry`；`GatewayMainActivitySink.__call__` 的状态行按 `retry.final` 显示收口文案。
- 初审补齐（rfsf）：状态行收口短句统一登记 `request_errors.PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED_STATUS_TEXT`（`AgentActivity`/`GatewayMainActivitySink` 引用）；ast 守卫用例（`tests/test_provider_retry_final_sink.py`）扫产品代码所有 `write_provider_retry` 实现方，必须显式声明 `params`、不得用 `**kwargs` 静默收下；协议约定写在 `provider_transient_auto_resume._publish_typed_retry_notice` 注释。

## 插件账本与展示 B6（2026-10-03，m1b6，`worker/m1-b6-ledger-display`）

- `plugin_command_service._scope_management(base, scope, is_admin=None, *, event_hub=None)`：`event_hub` 是唯一新增的只读依赖，写进 `PluginManagementContext.event_hub`；TUI 的 `/client/plugins` 从 `server.plugin_event_hub` 取（没有就是 None）。
- `plugin_command_service._hub_for_control(base)`：IM 控制链（`execute_plugin_control`）读 `base.plugin_event_hub`；IM 没有 handler，只能读已有实例，不新建。
- `control_service.execute_gateway_conversation_control` / `control_operation_service.execute_gateway_control_operation` / `http_handlers._handle_persistent_control_operation`：签名与语义不变，B6 未在这三处加参数（尺寸守卫限制，且 hub 可从 base 取到）。

## 供应商故障自动续跑的接线（tresume，2026-10-05）

- `gateway_parts/request_execution.py`：`_provider_transient_turn_resume_marker`（失败收口判定；白名单在 `request_errors.PROVIDER_TRANSIENT_TURN_RESUME_CODES`；`provider_resume_count` 从请求的 active_turn_recovery 读，坏值 fail-closed；用满时给失败答复附 `PROVIDER_RESUME_LIMIT_NOTICE` 提示后按失败收口）；`_handle_gateway_request` 失败路径按 `resume_field` 区分 `restart_resume`（等重启）与 `provider_transient_resume`（worker 主动重排）。
- `gateway_parts/request_worker.py`：`_finish_claimed_gateway_request` 见到 `provider_transient_resume` 标记时调 recovery 重排；重排失败退回正常失败归档（退回前清掉标记，不落进终态响应与 responses 投影）。
- `gateway_parts/recovery.py`：`requeue_provider_transient_processing`（写回 inbox、固定退避 30/120 秒、写 cause=provider_transient_resume 与累计次数）、`provider_resume_count`（唯一读法）；`_active_turn_recovery_marker` 重启重排保留该计数。
- `conversation/turn_resume_notice.py`：新增 cause `provider_transient_resume` 文案；`PROVIDER_RESUME_LIMIT_NOTICE`（供应商续跑用满时的失败答复提示，TUI/IM 同源 user_error/error）。
- 配置：`provider_transient_turn_resume_max_count`（agent_config.yaml / AgentConfig，0=关闭）。
- `request_worker._finish_claimed_gateway_request` 重排失败退回分支：清标记后显式 `_settle_fallback_turn_guidance`（按 request_id 收口本回合插话，覆盖归档失败形态；收口失败静默，留给 recovery 兜底）；重排成功路径不变。
# 长任务预检与采用字段

`scheduler/execution_policy.py` 定义可直接用于 create/update 的预检对象，`scheduler/tool.py` 提供完整通用例子；prompt 不触发配置推断。`settings/model_scope.py::model_selection_snapshot` 为普通请求明确记录当前选择线程，定时执行在同一快照上替换来源。

`scheduler/precheck.py` 的宿主 RunParams 使用原 `conversation.runtime._background_task_attributes` 装配 cwd/roots/Skill/任务身份，错误观察仅加原 tool_error_code 与 call_id；不建立另一套工作目录合同。

定时生命周期续接：`conversation/runtime.py` 复用原 scheduler repository 核实持久任务来源，与 Goal 共用 durable_task_id/objective；历史查找及宿主事件一致排除该持久编号，普通额外用户请求缺失仍报错。真实第四候选失败记录保留，新增八项红绿回归及十文件 436 项通过，真机重验中。

发布门补充：`im_dispatch_policy.capture_im_dispatch` 只在真实 Agent owner 存在时冻结偏好；显式 agent=None 的队列宿主保持原请求，不制造 owner 或偏好。执行目标换代的错误在 contracts/error_taxonomy 单点分类为不可自动重放。
2026-10-13 追加接线：schedule_diagnostics 是原控制的纯参数/无正文失败投影；scheduler/store_snapshot 只读原子代次，recovery 共用原 claim/run/history 终态，creator_migration 仅按不可变 execution_origin 取证。status_projection 将原 model_metrics 的 request 整数白名单跨 IM/TUI 传输，不新建用量账或请求；权限、控制与重启仍沿原 owner/CAS。云工具使用当前准确主体协作者和表格保护证据，宿主凭据不下发；缺证据明确拒绝。详情见 [核查报告](../../design/IM_CLOUD_SCHEDULE_LATENCY_REVIEW.md)。

B 接线：`agent_core/model/im_wait_activity.py` 从实际 RunParams 的 typed IM sink 和原配置构建观察，物理 call_id 必须存在；`_CallLiveness` 管理其开始与收回。`tooling/liveness.ActivityHeartbeat` 为工具/模型共用的无持久状态观察，`stream_liveness.StreamLiveness` 由原 BufferedChunkStreamWriter 组合并写原事件出口；HTTP 与 adapter 只传输受限等待字段，不发思考、不建立新的投递或调用账。
# 群引用资料的 Gateway 边界（2026-10-14）

`cli/adapter._feishu_adapter_config` 传递原文字与附件开关；`_ChannelIngressCoordinator.prepare_payload` 仍只在原 prepared 阶段读取准确 parent。Gateway prompt 的引用文字 JSON 是外部数据，命令和宿主 actor/owner 继续只取当前请求。引用文字也共用当前消息/parent/chat证明，混合附件完整准备前不提交；payload_ready 是唯一重投载荷，不建 quote 缓存、第二队列或后台 bot 订阅。

各类引用追加：可见文字、媒体与同次已证转发成员仍沿原 prepared/payload_ready；当前 owner/actor 不从源 sender/chat 转换。卡片隐藏回调不作为正文，逐子资源用自己的准确ID下载；覆盖、省略和截断有结构事实，不新增历史查询、权限表或队列。见[引用消息合同](../../design/FEISHU_QUOTED_MEDIA.md)。

根任务必要输入在 `control_service._prepare_main_task_stop` 的原准确停止提交之后回收，不从自然语言识别。孩子取消由共同子代理取消原语按 exact run 接同一输入模块；控制结果继续携带原资源与输入回收的未确认事实。

`conversation/im_task_status.py` 将原已接单SessionTask的准确目标root与输入refs投影成waiting_input，运行数扣除待输入；原子树BLOCKED单列等待。`control_commands.render_conversation_task_status`只渲染这些typed事实，未知/坏账显示不可用，不读任务文字或表单秘密。输入容量与登记共用原TaskStore锁，每根32条引用，不新增执行槽、输入队列或定时线程。

监控人类控制共用 `scheduler/control.py`：命令和工具先验证准确 owner/creator，再由原 repository 写 job/run CAS；`notification_binding.py` 只校验原 job/run 的未来通知绑定与管理员登录代次，不建立收件人账。删除及当前取消复用 TaskLink、RuntimeDB、输入依赖、冻结整树资源，service 冷启动/周期回读原取消意图；execution 只投影已经冻结的目标，原来源和群地址保留。协议与验收边界见[监控人类控制](../../design/SCHEDULER_HUMAN_CONTROL.md)。
2026-10-14 卡片维护入口：`adapter/private_controls.py` 只运输已验证 SDK 表单到准确宿主端口，`gateway_parts/private_interaction_service.py` 按原类型/来源验权；`conversation/input_dependency_index.py` 沿原任务锁处理必要输入的容量替换，输入行仍是唯一状态源。凭据阶段诊断/提交版本留在 `user_space/task_credential_*`，无新 Gateway 队列或凭据库；详见 [统一实施记录](../../tasks/IM_22_ITEM_IMPLEMENTATION.md)。

2026-10-14 当前空间监控：默认只读当前owner，群展示全部创建者，所有控制共用原HostActor与creator_access；仅完整实时成员事实证明创建者离开时允许本群成员停删。status累计用量沿原public_model_metrics，不新增模型调用。见SCHEDULE_OWNER_SCOPE_HANDOFF。


本期Skill维护统一原registry、当前owner与人工确认；模型只登记采用，宿主原验证账提交后才登记准确run/hash效果。显式投递/复刻复用原IM控制的双端真人确认，接收不继承源权限或秘密。参见 [维护交接](../../tasks/SKILL_MAINTENANCE_HANDOFF.md) 与 [投递交接](../../tasks/SKILL_TRANSFER_HANDOFF.md)。


本期所有交互卡提供取消：凭据、模型、审批、密码首设/解锁/改密、OAuth与人设。签名/实际actor/群归属仍校验，只退休原卡/输入，不撤回已生效值；过期取消可免锁但不授权其它动作。原行CAS记录首个点击人、姓名与时间，迟到OAuth成功/模型子卡不能越过取消。见 [卡片取消交接](../../tasks/CARD_CANCELLATION_HANDOFF.md)。

## 2026-10-15 认证需要用户处理的后台通知

认证明确拒绝的首次宿主事实独立于普通结果 `local/none` 静默：precheck、NO和后台LLM共用原 owner/thread/task/HostActor，finalization 前把义务冻结原 Wake。已有公开LLM回执可复用，否则仅走原零工具模型表达；实际外发前再核原来源、当前代次/撤销、active任务与原job状态。未发缓存重投必须在原 BackgroundClaim 内，业务和认证不重跑；已发回执只补canonical，后续换代不会重复外发。既有wake重投期限耗尽沿原quarantine及queued claim/finish CAS收失败片，不能抢其它活跃claim、复活终态、停计划或删除凭据。通知开关默认开启，关闭后原义务退休而不回落业务。详见 [模块交接](../../tasks/CREDENTIAL_REJECTION_NOTICE_HANDOFF.md)。

`request_owner_binding.py` 的身份解码复用 OwnerIdentity 工厂并逐字段核对规范形式；local provider 的 user/group 与其它 provider 走同一拒绝式校验，不回退管理员。

### F6 前缀容量与释放边界（2026-10-16）

`agent_core/compact_transcript_prefix.transcript_prefix_exceeds_capacity` 只消费同次 source_ids/joint_end 截出的可覆盖输入，使用原预算与校准函数求保守下界；不读新 owner/线程事实，不吞其它错误。`compact_request_recovery._transcript_summary_surface` 在解绑前拒用必超量前缀并原样返回原 tool_source；`conversation/compact._resolved_provider_surface` 在自动 preflight 发布前采用同一检查。原 `_require_transcript_prefix_capacity` 仍是带全部真实指令的精确门，未新增来源或 checkpoint。`test_host_summary_phase_lifetime.py` 保持三宿主旧历史释放阈值，`test_compact_prefix_lifetime.py` 补校准边界、受保护尾项、原精确门和弱引用释放合同。

`declared_transcript_prefix_media_decision` 只作同次可覆盖前缀的原声明判定；ConversationCompactProviderSurface 的可选 media_decision 只携原类型、不存历史。`compact._candidate_prefix_media_decision` 在 `_build_compact_candidate` 的视觉探针之前按本候选 canonical 媒体事实复核，再沿原摘要与 checkpoint 决定流转；不新增 reason、来源账或批准。
## F3-a 纯合同位置（2026-10-16，Count0）

- `gateway_parts/multiprocess_record_schema.py`：记录 v1/v2 的声明与精确字段集合，不执行运行时校验，不证明 ready、死亡或排空。
- `gateway_parts/multiprocess_route.py`：只用原宿主 owner 与完整请求指纹计算分区和绑定；纯函数不查配置、不创建 owner、不写盘。route 不是第二身份或准入权威，当前生产入口尚不消费。
- B2 首次受理先在原安全绑定读取中一起冻结 owner/管理员版本，再生成完整 prepared 摘要；盖章只消费该版本，不补 metadata、不重签指纹。F3-a 旧的摘要后补版本方式已在此接缝替换，原 golden wire 不变。

### B1 唯一纯记录入口（Count0）

- `multiprocess_records.py` 持有全部版本分派、严格编解码、FSM 和规范终态校验；不触发进程探测、OS 操作、锁或持久化。
- `multiprocess_bootstrap_schema.py` 只核 registry/heartbeat 字段语义；`multiprocess_executor_domain_schema.py` 只核显式 v2 namespace 与原进程身份，结构本身不证明 ready、内核引用或整树退出。
- `multiprocess_session_key.py` 只从结构化三元组投影独立版本摘要，不读取会话仓库、创建 owner 或拆分有歧义的串联键。
- `multiprocess_stop_schema.py` 是取消结构和观察时间的唯一纯实现；未来真实 stop/dispatch 必须导同一对象。原取消授权、P5 binding、启动和终态责任均不在本片开放。

### B2 启动来源组件位置（Count0）

- `multiprocess_mode.py` 保存唯一进程内 worker 分区，`multiprocess_bootstrap.py` 冻结并重复核对不可变的 WorkerLaunch；两者不创建 home、不查 ready，也不启动进程。
- `common/executor_registration.py` 保存带创建 PID 的原 launcher 作用域及工具 call-id；缺范围和复制进程引用均拒绝，不提供 P1 登记或进程存活证明。
- `common/global_write_guard.py` 复用同一只读模式查询，另保留托管宿主不可逆的全局写限制；只拒绝直写，不授予 C、管理员或 owner 私有写权限。
- 原 C 真实启动作用域、认证 owner 与管理员版本的同次安全冻结、registry/resource 发布和真实 ready 尚待后续闭包；不在本片接正 count 入口，不用临时角色属性、文件标记或空端口冒充来源。

### B2 真实 C 首次输入闭包（实施中，正数启动仍未开放）

`multiprocess_coordinator` 保留原 flock/PID/FD/代次与提交 pin；`control_plane.GatewayControlPlane` 绑定原 lease/controller 同一对象。首次 receipt 的 T 外层不变，C 依次持原 controller 决策门与 lease 最终门，完成安全同次绑定读取、host 只读准备及原 receipt writer；准备失败或撤权不发表半份回执。原 `agent_root` 与可选 capability 路径只由可信启动组合根注入，用于保持原 Agent constructor 的实际配置来源，不能从 owner home 或请求推断。

`input_delivery_service` 先读并核原 client digest，只有 fresh 或明确旧版缺载荷修复运行准备回调；v2 重放不重读 role、绑定、偏好或配置。完整 metadata/actor/media 摘要及 materializer 原门保留，不移植来源中回填候选 metadata 的旁路。`multiprocess_admission` 不再持另一份热绑定版本；只投影每份原 prepared 输入的版本，原 P3 预留先耐久发表、终态释放规则不变。

`io.write_gateway_request_once` 的原 commit cell 限本次 T/PID/thread 单次同步消费；保存、复制线程和退出后调用拒绝，callback 本身不授 C/P1 权。`control_service` 在原 owner 解析点把同一身份保存到 guidance，`_replay_request_payload` 只按原 host owner codec 恢复；正 C 遇缺历史归属的旧 steer 不按 sender 或新绑定猜属。Count0 原缺字段恢复仍保持原合同。HTTP 延后 host 准备到 fresh 分支，原认证摘要、legacy 私有写者、控制与媒体路径保持。

114 个固定来源新模块目前是同一真实闭包的 WIP 输入，不是按 import 宣告执行可用。真实来源、资源发布、ready、完整 claim/ports/native/排空消费者仍按依赖逐函数适配；Count0 默认及六项既有功能保留，不启 Count2，不以 JSON/state 或空 callback 证明 ready/死亡/释放。

`capture_im_dispatch_for_owner` 仍显式接收真实 constructor `capability_root` 与可选原 override；IM03 的唯一 loader 将本次选中 user 来源的事实与结果一起返回。原 Agent 缓存读者和 C 冷读者共用该选择，不在失败后重新查询文件存在性来切回默认，owner home 不成为 capability 来源权威。

`context_usage`、`model_metrics` 与 `auxiliary_model_call` 的原 best-effort 捕获先调用 common 同一 typed 未知重抛门；遥测的 Binding/CAS 与用量原事件不变。短事务门前未进入操作的未知与 bounded 线程可能已执行的独立未知保持不同类型，最终请求/P3 消费者仍须在真实运行闭包接入，不用遥测测试代替终态证明。

`GatewayControlPlane.prepare_input` 的版本对未冻 owner 与解析共享同次安全读；对原宿主已冻结 owner 则只是本次观察，不能当作重新授权证明。HTTP `_build_ask_request` 不复制 body 顶层宿主字段；metadata owner 仅和实际解析结果比对。guidance 只用原存储的准确字段恢复 owner，已有 v2 receipt 不调用 fresh 准备。后台 source/ref 和内部 IO 生产者仍守各自原来源门。

`cli/common.agent_configuration` 是 CLI 与冷 C 唯一配置/owner 权限/constructor roots 解析，`make_agent` 使用同一结果；`cli/gateway_control_plane.build_control_plane` 只在真实原 lease 上核 Gateway 根并捕获配置/roots，不创建业务 Agent。`core.configure_canonical_background_contracts` 连接原 canonical child 元数据规则与缺端口拒绝 producer，规则仍由唯一 `subagents/canonical_source.py` 维护；这不是已安装后台执行消费者或 ready 的声明。

`queue_service.GatewayClaim` 的可选 `coordinator_snapshot` 只运输同次原准入观察，`claim_request` 在原 T 中经 `multiprocess_queue.require_worker_claim_locked` 或原 C claim scope 复核，再完成原 rename/fence；没有新账或弱化恢复围栏。`request_binding.GatewayActiveTurnTransition` 捕获实际 C/W 执行对象，新增 `scope` 给原同步文件事务使用，`__call__` 仍在同一门内执行原 callback。Count0 原函数路径、关闭阶段白名单和终态拒绝不变；完整 claim/执行/终态消费者继续逐函数接线。

`control_plane.prepare_input` 在首次完整 metadata 摘要之前写入原 `host_request_owner.v1` 断言；观察版本仍不重新授权旧宿主 owner。`input_delivery_service.require_gateway_prepared_identity` 是原 T 内只读比较入口，存在原 InputReceipt 时核 typed owner、精确 owner_id 和完整原摘要；materializer 共用同一比较。`multiprocess_admission` 在任何 P3 写入前消费该入口，损坏/漂移暂停准入；`multiprocess_route` 只校对可选的受保护 metadata 断言，不造第二归属来源。明确旧无 receipt 路径仍不补假回执。

`cli/gateway_control_plane.build_control_plane` 唯一创建 `ConfiguredHomeSnapshot`，只是把原 `configured_home_root` 同次解析出的规范 Path 与配置值一起冻结到 `AgentConfig.host_home_snapshot`。该内部非用户字段不进入 public 配置键，repr 不展示；配置/owner replace 保留原事实，关联漂移拒绝。原 home 读口对没有快照的配置仍保持旧 config/env/default 优先级，有快照则不重新读环境；真实 SimpleAgent 与原 owner 权限/工作区校验共用它，不增加第二 home 解析或权限来源。

`request_worker.dispatch_pending_requests` 的可选原 admission gate 分流到持久准入；`_durable_request_owner` 只认 main 宿主冻结身份，后台另核同 owner canonical ref，不按热绑定重分组。C 领取用原 CoordinatorClaimSnapshot，W 只盖章并留 pending；未知或提交失败不释放 P3。等待投影沿原 T→controller→lease→JSON，含顶层 owner 的 CAS 仍须一致。`cli.models.GatewayRunContext` 只承运原可选资源，`_RequestDispatcher` 使用原池和 gate；Count0 不安装 C execution，不改变原内存释放/公平、分页恢复或初始化失败收口。可选 drain 引用必须是真正组合根，None 不冒充已排空。
### F3 输入恢复短写接缝（候选，未启用正数启动）

`input_delivery_service.gateway_input_transition` 在实际 processing 恢复期间复用 `processing_metadata_scope`，其关联回执检查和 T→controller→lease 末门仍在唯一平台来源；普通 Count0 仍走原 `gateway_turn_transition`。结算读取/写入遇原 typed unknown 不转普通 errors 或空结果，输入 reconcile 游标不越过未核实的节点；坏 by-turn 索引按原欠账计数。`gateway_loops._project_terminals_once` 只向已有 projector 参数运输本 dispatcher 的原 gate，不能靠终态文件或缓存 Agent 补来源。终态 canonical 与 post 回执欠账分别观察：前者已封口不允许重跑业务，后者必须保原 pending 标记、输入与执行责任，等待同源安全补投影。

原请求未知出口由 `request_errors` 的精确类型/原 tuple 比对和 `request_worker` 的原位 T/CAS 观察组成。`request_execution` 在本次已核来源尚活时先记原 `execution_outcome`，再保持同异常退出；W invocation 也在 scope 关闭前覆盖同一出口，不能等 Future 抛到已失效上下文后重绑。common 错误保未进入短门事实；BoundedCallExitUnconfirmedError 只读原 `_CALLS` 中自产错误的原 Context，与当前原 C/W execution 及完整 claim、生命周期同时相等才产生观察，退出状态和执行是否进入保持未知。外层遇既存相同观察只保占用，来源已失效且没有原位证据时也不编造事件或普通 failed。原普通失败投影、审批 Agent、owner/actor/media 和 F6/F7 表面保持，诊断不成为释放 P3 或重跑依据。

`SimpleAgent.__init__` 在最早参数消费点核 `require_worker_construction`，再沿 main 原凭据来源冻结；有 W bootstrap 时 `_resolve_home_paths` 交现有 `initialize_worker_home`，不走共享 ensure/owner 首建/全局登记。`OwnerScopedAgentPool` 的 builder 只向原 SimpleAgent 运输同一冻结载体，get/peek 前后通过原 P4 检查分区及对象的真实 home，不新建 pool 或 owner 权威。`WorkerSchedulerDueIndex` 继承 main 原索引业务，只把构造/打开限于已有共享 DB，不能初始化 schema 或改变 journal；main 原 scheduler alias 迁移与取消 handler 保留。普通 Count0 仍承担原初始化，内部 bootstrap 不是 YAML 开关。原 orphan consumer、W8 factory 与 native/P1 运行组合继续各自接真实生产者，不能由构造成功宣称整链 ready。

## 2026-10-16 F3 后台原入口 10a（候选，未启物理W）

内部规范后台来源经原host owner冻结、完整prepared摘要、P3与C/W claim进入真实消费者；公共HTTP仍仅接受原ask/session_lifecycle。暂忙只重排同请求并保P3、receipt与原来源，不建立continuation或新任务。Curator正常提交和source漂移运输已直接验证；撤权后真实提交器尚缺短写门的两条红保留，独立writer片负责关闭，不能据入口已接称后台链已完成。原Count0、F4候选确认与六项功能不变。

## 2026-10-16 F3 W 构造工作根跟随 10（未启动物理W）

C沿原CLI一次解析并校验的constructor roots以原tuple进入控制面和WorkerLaunch，再由内部argv/环境同载荷核对；W原bootstrap、真实池和最早SimpleAgent构造只消费该tuple。home只定位数据，不补作业务root；缺失/换序/替换/非法载体在构造副作用前拒绝。原owner effective workspace权限墙、F5路径事实和cwd语义继续由main原逻辑裁决，构造根不是新增授权。旧空roots的纯launch合同不代表可实际构造；原09延后native-client透传节点在真实factory合入后纳入本片，仍非实际native通信验收。

## 2026-10-16 F3 心跳停止未知原请求收口 12（候选，未启物理W）

Curator原心跳停止异常只从producer的同一原异常/heartbeat/Thread/Context/PID锚点读取出处与构造lease_id；marker、错误文案和复制异常均不成为来源。request_errors复用原Call的同对象C/W、活lifetime和完整claim核验，原handler在T/CAS内写同一processing.execution_outcome：TASK_RESOURCE_STOP_UNCONFIRMED、operation_entered=null、原lease_id；不伪造Bounded call_id或未进入事实。原异常同对象上抛，P3/租约/pending保留；finally关闭scope后只维持已存观察，已失效原来源不补新事件或普通终态。构造lease_id只作诊断，不查询新租约或增加权限。

真实C/W和后台原入口17项先为7红10绿，接线后同测试字节全部通过；包含原线程仍活、跨claim/复制/伪造marker/退出后晚到负例。与原bounded/common unknown、Curator撤权、输入与重排的相邻合同一起验证，10a原两条撤权红在独立writer组合下保持原体通过。旧10a来源漂移测试只把新trigger生产调用改为真实C/原端口，保所有source_changed和P3断言，独立fixture跟随片留证。Thread.join原无期限是继承边界，未由TTL假称排空；原生进程、完整drain、Count2和发行验收仍未完成。

## 2026-10-16 F3 原进程身份同源跟随 13（候选，只读身份）

main旧PS出生字符串与F3原kernel出生值不能混比；真实当前活PID因此误判死亡的红已保留。daemon_metadata仅在原MP生产/核验选择同kernel来源，Darwin强kernel格式跨模式仍读kernel，旧PS/缺出生/异类型/EPERM保持unknown；只有精确ESRCH或同来源出生不同才证明旧身份已死。原host_id/pid/start_time字段与Count0的_get_process_start_time主体保持，不新增身份账或停止权，不启动探针子进程。25项前像22红3绿，C来源/claim/roots与原host回归6文件104普通通过；无物理进程启动、停止信号或Count2结论。

## 2026-10-16 F3 原child入口与runner跟随 11（候选，未启物理W）

原canonical orphan ref进入唯一独立request/P3/P5，core只接实际consumer；原runner保main授权、attempt、可恢复工作片、直属父级和F4候选确认。canonical/结果/closeout短写按T→原业务锁，取消或换代后即使模型已返回也不写迟到结果；Count0原行为保留。原Call未知在实际child scope退出前写原processing观察，父层不重绑旧Call、不发终态或释放P3，operation_entered保持null；同错误码普通异常仍走原失败。工作与设施线程实际未退出时运输不冒称排空，原kernel同源身份由独立13片提供，不从TTL/裸PID授接手/终止许可。

原11节点全部原体通过，含模型等待后撤权完整canonical字节、迟到scope、真实超时与心跳线程生命周期；新增原Call/普通同码负例与Count0 runner/持久化/closeout相邻共13files172唯一节点，170普通通过、2既有xfail。所有原红及新probe过强‘活scope全字节冻结’断言红均保留，最终只要求真实责任/活动轮不变，保main合法进度遥测。CLI/完整drain/Count2/native/full仍待整链验收。


## F3 学习registry原来源与维护边界（14）

`multiprocess_background_discovery`优先原FIFO；仅空队列、自主模式与原一天到期判据同时成立时发现canonical registry。`multiprocess_background_sources.learning_registry_snapshot`复用原严格no-follow普通单链接fd，完整有限读并核同fd前后identity/mtime/ctime，拒绝竞态、链接和超预算。registry的mtime只提供幂等/CAS代次；不授新权限或推导owner。

原`gateway_background_source.v1`字段和learning kind保持，registry路径只准owner的`data/skill_learning/registry.json`，源完整SHA、同fd mtime_ns和source_id必须一致，复读改变/缺失即拒绝原运输。原FIFO payload validator与main registry解析器各守唯一规范。消费者在实际C/W/背景scope内重读原来源，再调用原service维护段；内部maintenance_only默认False，仅真实registry结构分支选择True，处理过程中即使新FIFO入队也不消费它。普通Count0 `has_pending`仅把原86400秒判据下移到共享纯函数，默认开关与模型预算不变。

短事务仍原T/C/P5/lifetime负责，所有原写者末门继续核；本片不新增定时器、业务队列、模型调用或人工确认入口。


## F3 C-only请求等待、来源节拍与心跳（15）

`gateway_loops._require_coordinator_loop_source`只核原GatewayControlPlane/GatewayDrainRuntime/paths对象及本次count，复用原current lease/controller/PID/FD，不创建权限来源。冷C request loop只等待并更新原loop_health，业务准入仍交原HTTP/C泵；C background入口在旧supervisor之前分支到`_run_coordinator_background_sources`，同后台线程复用原发现/退避节拍。原Count0 supervisor、三设施线程、模型公平和取消/学习确认保持。

心跳payload在门外读取metadata，`_commit_gateway_heartbeat`在原lease生命周期门内核paths捕获标记、lease.control_plane.paths和当前注册者全同后调用原writer；原标记缺失或新C替代不得重新授权。Count0无原C角色按原写入，不额外读取业务状态。新循环不签发业务执行、终态、P3释放或新排空证明，真实线程出生观察仍由原CLI组合根负责登记。


## F3 runner原Thread出处与未结消费（16）

`session_pool._RunnerThreadOrigin`是原producer在start之前固定的私有内存引用：实际Thread、原_started、Context、PID和固定phase/run/attempt；不是registry、持久账或授权令牌。原stop/join未确认时一次锚定同一原异常native字典，旧error不能绑定另一Thread。`runner_thread_error_origin`只读校验精确引用，不join/reap、运行Context或判死；复制/替换/跨PID不返回可观察来源。`runner_thread_exit_unconfirmed`仅凭原异常/observer同对象保守禁止普通收口，不能授新事件。

实际child scope沿现gateway_request_execution_unknown和原_original_execution_claim_matches再核current execution对象、lifetime与完整claim tuple，原T/CAS只附同一unknown诊断：TASK_RESOURCE_STOP_UNCONFIRMED、operation_entered=null、phase为child_runner_heartbeat_stop或child_runner_worker_stop，runner_run_id/runner_attempt_id取原捕获事实；无虚构Call id。父层退出后只核同claim已存诊断，不在旧Context执行或对新C补账。

正MP ACK失败的迟到timeout目标先读原abort事件，未进入业务就退出；确认原Thread退出后才允许原普通启动失败收口。原TIMEOUT attempt fence仍在网络等待期及时提交，fence不等于物理退出；默认Count0顺序/预算保持原样。没有新增状态机或清理许可，root将对原真实锚点同步唯一错误taxonomy展示，普通同码RuntimeError不升级。
## F3 冷C历史的同一Store分页叶子（18）

`client_service.read_gateway_client_history_from_store`只消费调用方已认证owner的原Store，保留`threads.resolve_report`、`messages.history_page_report`及原配对/媒体显示，不扫描第二账本或改变模型历史。原`read_gateway_client_history`仍先解析owner Agent再进入同一叶子，Count0接口、错误和结果字段保持。

`owner_conversation_store_from_config`仅将现有canonical Store组装段提取为显式config/home参数；原wrapper仍复用同owner已加载Store、清空foreign运行路径覆盖并注入同一默认模型回调。冷C沿原runtime解析器字段清空foreign覆盖，`initialize=False`只打开既有目录，不调用默认模型回调或`get_or_create`。路径没有第二公式，C配置/租约不是业务写权限。

`http_handlers._read_coordinator_client_history`在原可信源、headers/scope及游标门后校对实际HTTP runtime/control/paths/lease，直接沿原owner解析取得规范home，读后再次复核同对象来源；错误只保安全类型。`http_service._dispatch_route`仅放行此历史入口，其他卡片、记忆、控制、私人凭据和W协议不在本片范围。

## F3 原共享索引压缩实际提交（19）

`CoordinatorBackgroundRequests.tick`仍通过原`CoordinatorIndexCompact.run`调用共享压缩；`home_index_compact.compact_global_indexes_if_due`、`compact_index_if_due`与`compact_index_file`只透传原commit_transition，未造请求、local_main权限或维护账。原producer同步cell/controller/lease/runtime末门负责真实资格；callback存在不等于授权，保存后的回调不能再执行。维护源模块本片未改。

`_commit_compacted_file`是原提交体唯一职责提取：沿原`_append_tail_and_replace`在索引锁内重核inode/长度、复制窗口tail并rename，成功后才按main原时点更新`_LAST_COMPACT_BYTES/AT`和同目录sidecar。两遍扫描/临时输出位于C短门外；末门拒绝清本次未发布tmp，不回滚已发生的canonical事实或构造替代结果。sidecar仍原派生尽力OSError语义，不是新的任务状态权威。

所有公开共享写入口先调用纯模式拒门；`home_indexes.replace_home_index_snapshots`在共享锁、临时文件和写缓存前调用同一global guard。四类实际执行合同与GlobalWriteError/受限host类型跨聚合catch原样上抛；不用error_code升级普通异常。原registry键、四索引顺序、原流式helper/锁内tail全部保留，`register_owner_ref`等受控追加与rebuild apply=False未扩拒门。

## F3 CLI 的原资源运输与共享种子拒门

`gateway_coordinated_run` 仅在正数模式装配正式控制面和同一 `GatewayDrainRuntime`，沿原出生门登记 HTTP、W 与设施 Thread；`gateway_coordinated_shutdown` 消费这些原引用，不从 PID 投影重建责任。原 `GatewayThreadsRequest`/清理 DTO 只运输原资源。`coordinated_state_path` 在原 controller/lease/paths/count 末核后由租约 root 推导 canonical state；读写均消费同一捕获 Path，不在检查后再读可变 DTO。部分启动失败不伪造资源退出或重签来源；Count0 原主链保留。

`home_layout.ensure_my_agent_home/_write_seed_file/_write_seed_json`、`builtin_seed._mirror_builtin/sync_skill_index` 和 `declarative_index._write_index` 复用 `require_global_writer`，在 mkdir、chmod、锁和替换前拒绝非全局写者。该拒门不授予 C 写权，真实原 C 提交门仍由各调用方负责。owner_resolver/run_workspace 的独立私有 seed helper、只读使用和原受控 register 不改。

## F3 健康C历史的统一选择（20）

`handle_client_history`只按实际control/runtime任一存在选择18的原C历史叶子，不再以agent是否为空区分；两者均None才沿Count0原wrapper。原叶子再次校验完整同源control/runtime/lease/paths，部分失配不能借已存在baseAgent返回正文。没有新Store路径、分页器、权限或foreign池。

## F3 冷C实际元数据消费者与client recent

`cli/gateway_coordinator_request_pump.CoordinatorMetadataRequestPump`保存同一原control/Root/controller/lease/PersistentAdmission，仅进行原release_settled/dispatch与独立周期recovery/terminal repair；不建Agent、线程池或副本队列。实际ControlPlane准入对C route在P3/claim前保持等待；真实业务Agent gate与Count0原实现保持。恢复source的`_recovery_base_home`是纯typed路径投影，不授写权；实际写仍在原issued scope/P2/P3/RuntimePolicy/CAS末门。

`jsonl._read_memory_events_from_path`是原唯一scanner下移，`read_memory_records_from_path`共用原版本/删除/过期物化；原self虚方法读取链保持。`client_service.read_gateway_client_memory_from_path`只做原限额/公开字段投影；HTTP C recent沿原owner resolver/runtime memory_path读并前后核原来源。其它C memory操作明确未接；不能把路径、纯read helper或control字段当写许可。完整边界见[冷请求泵](../../design/COORDINATOR_COLD_REQUEST_PUMP.md)和[记忆只读](../../design/GATEWAY_CLIENT_MEMORY_READONLY.md)。

## 2026-10-17 F3 正式C启动恢复（候选未发行）

正式C在原Root建立后、HTTP/W/循环出生前沿原P3门和startup=True处理旧processing，不以首个周期tick猜启动预算。活PID原门保留；准确旧身份退出时保原failure_count、unplanned_resume_count与10秒退避。B4有效计划标记按原资格判据只读预检后明确拒绝且保留，Count0默认消费/删除顺序不变；不假报requester continuation。新5项同字节原产品全红后转绿，18文件238项普通通过。临时fixture中活PID及错误字段期待的失败均保留并修正夹具，未放宽产品门。组件不证明Count2/native或独立input已完成。

## F3 冷C私有交互领域边界（21）

`private_interaction_service.validated_private_interaction` 是原验签/actor/群/个人锁/管理员前缀的唯一实现；原Agent wrapper与冷C共用，G1拒绝仍先于读body。`http_service._dispatch_route` 本片仅新增 private-interaction 等待例外，history保留；记忆等平行切片由root按hunk合并，不能整文件覆盖。

新增 `private_interaction_transaction.py` 只组织真实HTTP/C设施、原规范owner资源和同步提交器。每次原行、输入、refs、Wake、deadline写均核对原寿命和完整输入，再消费原controller目标owner门；保存callback或复制Context不延长许可。关闭后不从新C/新claim补写，部分持久事实保留供原卡重放。新增资源服务 `InputDependencyAccess` 承载原路径/状态算法，旧Agent入口仍是资源wrapper，不提供假Agent接口。

`task_credentials.submit_credential_card_for_owner`、`task_credential_replay` 和 `task_credential_forms` 共用原凭据生成、身份、加密、同卡回放及静默取消实现；`feishu_oauth.cancel_oauth_card_for_owner` 仅提取原取消事务，网络交换与刷新未改。`load_subagent_task`/`task_from_payload` 是原canonical reader和normalizer职责提取，不初始化manager。原SessionLock库和RuntimeDB新增显式只读/现存库模式；正常调用默认值与SQL主体保持。

非阻塞仅为原锁接口增可选blocking=True并透传，False竞争必须明确失败，不跳过paired半边。Wake仍由原prepared/install/published记录恢复同一原信号/观察；audit仍为原账，不新增“事务审计”第二真相。原严格quota扫描、数据库/文件系统读写本身的时间不是新硬实时保证。

C凭据加密只读原MAC已核验的同一既存key，复用原interaction_key(create=False)，不等原key创建锁、也不在末核后缺钥时重建。Count0仍原create=True，Fernet派生公式不变；该内部资源选择只缩小创建行为，不签权限。

### F3 C queued/cursor 来源（2026-10-17）

- `gateway_parts/multiprocess_input_reconcile.py`：只持当前原C/control/Root/controller/lease和retained admission引用，复用原input receipt扫描、queue物化与cursor格式；没有新队列/身份表/权限账。同步窗口末核完整receipt/prepared与原源，退出的callback、复制/跨线程/失效Root不得写。
- `input_delivery_service._materialize_prepared_request_locked` / `_commit_reconcile_cursor`：仅增加内部可选`write_request` / `write_cursor`末写者；None完整保Count0原写路与原校验，不创建新摘要/签名。queued与cursor各自准确事务，绑定输入不在此source范围。
- `cli/gateway_coordinator_request_pump.py`：dispatch先行后，queued输入段同恢复/terminal独立节流；`_last_input_report`仅诊断。`gateway_loops._RequestDispatcher._reconcile_inputs_once`仅C分支共用该消费者，Count0仍原完整对账。deferred不计settled，typed故障不越过该行cursor；原canonical/P3释放与真实W后续合同不变。

### C queued/cursor非阻塞资源选项（2026-10-17）

- `io.read_json_file_report(...,blocking=True)`只向原gateway读锁透传；`io.write_json_file_atomic(...,blocking=True)`的False分支复用common原写锁与原no-newline unlocked原语，默认完整保留。两种原锁职责不重构，不略过锁。
- `input_delivery_service.read_gateway_input_receipt(...,blocking=True)`和原materialize叶子`read_blocking=True`只运输reader资源选项，不改codec/schema/摘要/owner/actor/media。queued来源显式False，末writer同原锁False。
- `multiprocess_input_reconcile`仅将实际BlockingIOError列入停止本行的类别，保同对象和cursor位置；普通同码异常仍走原轮转，Count0 scanner完整不变。完整C receipt CAS窄门尚待单独裁定，不向本queued source塞通用callback授权。

## 2026-10-17 D22 模型卡逻辑提交候选

本片相对准确X+47+21，冷C只新增原已签名模型卡的select/set_default/save/cancel逻辑提交。原G1、SDK/MAC、私人锁、管理员绑定及群HostActor依旧在先；模型能力开关关闭仍可取消。模型host只复用原home/config/Store，不构造Agent或foreign pool。

完整非网络逻辑先取原C/owner T末门，再沿原群策略→card→catalog/thread锁链。ThreadStore.update_atomic、group_capability_guard与原模型操作仅透传可选blocking=True；C明确False，Count0默认调用形状与等待语义不变。卡/目录/线程/群锁忙立即失败，不把失败当成功或补另一账。目录代次、管理员/共享代次、线程CAS、选择清F6观测/usage、同提交HMAC重放、同endpoint空key以及取消首次点击审计保持原算法。

本片没有闭合首次/model菜单、/client/models或add/edit私人表单Delivery；这些冷C入口依然waiting。不能把本片callback通过称为整个模型卡端到端。D3/D4、memory、W运输、Count2/native、真实模型/网络/日常服务均不包含。

全局TREE只需登记新增test_coordinator_model_card_transactions.py；TESTS可记录本片原红→绿及准确最终命令，最终数字以FINAL_RESULT.json/XML为准。后续Delivery需唯一paths健康reader（C不清PID），显式原registry+Delivery依赖，准备/外发/active/finish分段且不持T发网络。

建议下一步：非作者从PREPARATION准确重建复验本片，再串行接真实菜单与Delivery；可并行只读核对原caller，不能并行改这8个产品前沿或把waiting免成授权。

## 2026-10-17 D23 无Agent通道健康只读叶子（候选）

原Agent的adapter_runtime_health仍用原Gateway路径、原带锁状态读取和默认陈旧PID清理；唯一健康计算主体提取为adapter_runtime_health_for_paths。冷C未来显式cleanup_stale=False：PID仅读且原adapter_state.json原子发布快照使用既有common.read_json_object_report，不创建state锁或清PID。真实PID、30秒陈旧判据、坏JSON/目录/PID复用/缺失均沿原安全健康投影，不把缺provider当健康；没有第二健康状态、Agent或新IO API。

本片仅开放资源显式读取leaf，尚未接首次模型菜单、/client/models或Delivery；原registry+Delivery后续必须传这个真实provider且门外构造/发送。原两个reader均Path.read_text，未新增或宣称绕过no-follow合同。只用隔离pytest，未执行真实模型、网络、日常服务、W/native或Count2。

建议下一步：非作者复验纯提取后，再由root确认首次菜单/控制入口同源producer与原receipt闭包；不得用现成MAC卡回调来源伪装首次菜单，不能并发覆盖D22冻结锁链。

## 2026-10-17 D24 模型卡完整签名投影一致性

相对冻结D22的独立followup，不改D22/D23。原模型卡行是原MAC payload加生产writer实际添加的9个运行/运输字段；新纯投影只剔除这9项。提交、取消、completed重放和dispatch prepare前，原锁内完整JSON投影必须与原验签payload一致；dispatch finish比较同次已验证prepare捕获的投影。包含owner/actor/thread/mode/profile/目录与选择版本/parent/expiry及未知签名扩展，不只核profile，也不补猜缺省字段或重新签名。原逻辑HMAC、签名公式、行字段、目录/CAS和取消竞争不变。

原合成私有行目标漂移P2来自非作者既有证据；未证外部写私有row路径。该探针被自动审核以possible cybersecurity risk拦下，本片不重跑、不复制到其它位置执行、不新增同类损坏探针。只保留原红引用与SHA，不能记修后该探针通过；验证为静态调用/投影证明及普通合法模型选择、保存、取消、同参数重放和原相邻回归。

没有新增schema/摘要账/授权类型；未触首次菜单、Delivery、D3/D4/网络/native/Count2。全局TREE新增test_model_control_signed_projection.py，TESTS记准确普通合法回归与受限验证未执行，由root统一。

建议下一步：非作者静态核对完整投影与合法回归；明确保留受限探针未重跑限制，再在独立新片串行接已批准add/edit分段Delivery，不能拿正常通过声称整个/model端到端。

## 2026-10-17 D25 已有模型卡分段投递候选

本节覆盖D22“已有选择卡add/edit尚未接”的限定，首次/model菜单和/client/models仍未闭合。基底是准确X+51：原D22、D23只读健康及D24完整签名投影；D24叠D23仅两模块docs上下文适配，生产/测试仍原冻结字节。

已有MAC/SDK actor/原thread选择卡，在同一原21 producer/lifetime下完成prepare dispatching→列表/签名准备→门外原registry+Delivery→active发布→同dispatch_id finish。C每次RMW先原T再原非阻塞锁；门外明确require_current，Delivery不持T/card/catalog锁。ModelCardDelivery只保存原service/perform/require_current三个引用，不带owner/role/许可/第二账，不能自行授权或延长原来源。

原模型host只含home/config/Store，原签名payload与完整不可变投影保持，群HostActor/assistant.configure仍不查询成员网络或授监控权。C明确使用原daemon只读健康provider，不把None假作健康；registry/Delivery只在门外构造和发送。已有MAC子卡只读原key签名，key缺失即拒不重建；Count0签名默认create=True/原八参数send虚调用缝保持。新函数拆分按真实职责，不涨尺寸baseline。

成功外发后才原active行，parent保持原dispatch_id/逻辑HMAC/parent_control_id与取消赢先；已失败或未知同dispatch不重发，child保存仍核原父决定。实际四类common/Bounded/Tool异常穿过Delivery及dispatch同对象上抛；C实际GlobalWriteError也直接上抛，禁止失活后用finish(None)制造第二个拒绝或普通failed。已外发但C关闭保parent dispatching、不晚写active/finish，不能回滚外部事实。

投递失败保原ControlCardDeliveryReceipt结构事实：明确未发送保原error_code/安全provider_code/effect_outcome=not_started，真正运输unknown保持unknown，均同dispatch_id不自动重发。原Count0消费同一receipt；直接发送函数仍ValueError族失败，不把忽略返回值的原菜单调用变成假成功。只在原result中投影，不增加状态schema、队列或副作用协议。

D22旧未接功能测试只在D25副本一个函数适配：缺adapter确为not_started、原错误码CHANNEL_ADAPTER_UNAVAILABLE、parent dispatch_failed、完整签名投影/消息身份不变、零子卡且重放不发送。保原75两红；原D22/23/24目录零写。原FOCUSED中“明确未发送被抹为未确认”的继承行为已经本片修正，没有把它称为实际物理unknown。

受限D24 row目标改写探针继续未重跑；本片只做正常功能、取消竞争、源退出与原合同回归，无模型/外网/日常服务/native/Count2。全局TREE登记test_coordinator_model_card_delivery.py；TESTS与主导航由root统一，实际最终数字见FINAL_RESULT。

建议下一步：非作者按PREPARATION准确复验本片，重点原receipt事实、门外Delivery和同source末门；root顺序收片后再接首次/model与client/models真实HTTP scope来源/ThreadStore构造。可并行只读核对首次入口，不在缺源时补Agent、伪MAC或新会话队列。

### 原启动消费者与缺失会话收口（2026-10-17）

`cli/parser.main` 仅在普通构造前调用原 `dispatch_worker_entry`；`multiprocess_worker.create_request_pump` 使用原 `home_paths` 规范根比较。`multiprocess_drain_trees._original_objects` 对尚未出生的 executor session 明确抛原可收口 ValueError，不将 None 当空集合；`GatewayDrainRuntime.assess` 原未知分支及 P3/内核证明要求不变。`test_gateway_worker_parser_entry`、worker Agent 原 home 测试与 `test_gateway_partial_startup_drain` 分别锁住解析、别名和清理边界。

### HTTP current-work原寿命（2026-10-17）

- `multiprocess_http_transport`仅新增原finish区间薄载体及ContextVar当前pointer，无新registry/队列/授权层。`capture_http_request_work(handler)`只捕获原lower server与同一连接handler，`require_http_request_work(work,handler=...)`只读复核原对象/当前区间/PID/Thread/Root/Pool/group；退出、复制Context、换池/换Root/跨线程均不续权。opaque work不进JSON或报告，关闭不代表资源已退出。
- `GatewayBoundedHTTPServer._process_request_worker`只为正C包住原finish_request；Count0继续原直接调用。C constructor只另存原executor引用；不持Root跨body、不等待资源，也不改变Timeout/ConnectionError/Exception/BaseException出口或socket finally。
- actual handler的`handler.server`是lower bounded server，HTTP领域函数第二参是upper`GatewayHTTPServer`；领域源必须另比`upper.server is work.server`及upper的原runtime/control/paths，不能误把upper当lower或仅依赖全局指针。此薄载体只证明本次工作寿命，不替代actor/owner、F4活seal、P2/P3、RuntimePolicy和固定领域末门。


### BG claim 运输定位投影（2026-10-17）

- `BackgroundRuntimeBinding.publish_claim_runtime_authority` 固定调用原 publisher，无任意 callback 参数。publisher 的可选 `gateway_binding` 仅接受确切原类型，在原 BG T 中经 `claim_transport_reference` 核当前 execution/context/lifetime、原 fence 与已发布 processing authority；字典本身不能调用投影写路。
- 原 claim 顶层 `gateway_transport_reference`：`schema=gateway_claim_transport_reference.v1`，平铺 `request_id/gateway_execution_attempt_id/lease_epoch/lease_owner/core_task_id/core_run_id/core_agent_run_id/core_attempt_id/invocation_run_id/claim_id/thread_id`。lease_epoch 必须精确 int；前四运输值只取原 C execution.claim 或 W execution.binding.claim，core 值取本次实际 callback，claim/thread 取原领取句柄。
- 原 task guard 内发布顺序保持：previous.bind_runtime_authority 写原 Gateway authority → LocalRunControl 接受 → 原 BG 短 T 内同 claim CAS 一次写 core/transport。原 task→claim 相对锁序不动；已有 T 时只复用原 same-object 窗口。两文件不是跨文件原子事务，间隙/丢失/换代仍由 C 读侧保 unknown，不补新权。
- 原 claim CAS 同时核 claim_id/thread_id/running 与原 task/run/agent_run；已有 transport 的字段/类型必须一致，只有 core_attempt_id 可随 Compact 更新。定位只是查找原 processing 的 projection，不能代替该请求、原 GatewayClaim/P3/P5、owner、实际 source/transition 的最终裁决。
- Count0 调用原 publisher 且无额外字段/IO；不新增 registry、authority 类型、配置开关、队列或 Agent。执行目标消费归另一片 `execution_target.py`，本片不实现它。

### F3 D26：首次模型菜单的真实C领域来源（候选，未部署）

首次 `/model` 的 view/select/set_default 与 `/client/models` 的原非网络 owner 目录操作共用本次真实 HTTP work、原 control/runtime/paths/controller/lease 与21同一 transaction.perform/close。没有原私卡的首菜单从实际 G1 header/scope和唯一配置 owner 解析取源，不伪造 MAC、Agent、current execution 或会话队列；已有卡仍按 D24完整签名载荷与 D25分段外发。

首次线程沿原 ThreadStore get_or_create→create/write/bind/index链，默认模型 callback仍取原目录，F4 learning_source与原选择CAS均保。C只显式非阻塞抢原锁，原Count0默认True、调用形状和初始化次序不变。原io trylock02及HTTP current-work片作为准确前置；C短门不等待模型/网络/Delivery，不声称同步文件系统操作硬实时。

文字入口继续使用原control receipt/schema/operation_id/完整摘要及prepared→executing→completed/terminal_unknown；同消息重放不重发卡。首次交互key只在实际source门内沿原create=True/trylock建立；后续签名只读。registry健康使用D23 canonical paths、cleanup_stale=False，Delivery在门外，成功后同原source发布active。已知not_started与真实unknown沿原ControlCardDeliveryReceipt安全字段保存，unknown/typed拒绝不得自动重发。实际五类typed在领域producer同对象上抛，最终HTTP仅固定503，原executing/部分事实保留，不能伪造完成或签发恢复权。

本片不开放/client/models中的OAuth、连接探测、embedding/decision或共享全局设置；其它/control kind仍等待。Count0原领域与虚调用缝保留。原两真实HTTP503红和后续普通focused证据在仓外交接；没有真实模型、外网、日常数据、W/native/完整Count2验收，受限私有row探针未执行。

原 `/control-status/<operation_id>` 对model回执只做实际work/Root前后核、严格schema/ID与原完整ACL的纯读，不reconcile、不创建.lock或冷owner目录；实际unknown仍unknown。正count即使已有业务Agent也走同一model producer，避免foreign pool；状态投影仅复用已加载事实，冷运行不猜W当前状态。其它控制与Count0默认reader/虚调用仍沿原分支。

### F3 D27：冷C签名审批取消（候选，未部署）

冷C的原 `/client/private-interaction` 现在只为 `tool_approval + cancel` 增加真实领域接线。原MAC/操作者/个人锁/admin先行，在本次实际HTTP work、同control/Root/controller/lease与owner末门中，复用原ConversationStore、permission哈希路径、transition锁及首次点击审计。允许关闭原过期/失活等待；取消不停止任务、不批准当前执行、不释放P3，不改其它卡片或凭据输入。重复取消只回原点击事实，已批准/拒绝不能被取消覆盖。

Count0原Agent wrapper、审批路径虚调用缝和阻塞锁默认保留；新的Store leaf只定位原账，不成为执行权限。原JSON原子写增加 `blocking=True` 内部可选参数，C显式False抢原同一锁，锁忙按实际不可用返回，释放后仍走原绑定重放。实际typed异常原样上抛；来源关闭后不落取消行。无新配置开关、无新审批账/队列。

本片先保真实503未接线原红；定向验收/准确输入见仓外交接D27。批准/拒绝仍未接本片：前台必须复核原typed writer/current RunParams/RuntimeDB，child必须原canonical active attempt，后台必须原claim；私卡JSON和MAC不能替代这些事实。后续不能把另一条 `/approve` permission-chunk 通路误认成当前私卡消费者。未运行真实平台、模型、外网、W/native/Count2或受限row探针。


### C 普通输入与前台运输

- `input_transport.py`：v3完整运输纯codec；v2不隐式升级，定位不授权。
- `multiprocess_input_receipt.py`：实际HTTP work内三个固定CAS动作，整raw/typed期望与原Root末门。
- `http_input_receipt.py`：C普通幂等HTTP consumer；Count0仍原handler，未知不解析foreign Agent。
- `input_target_observation.py`：原owner Store(initialize=False)/会话claim/唯一processing只读观察，明确idle/exact/unknown。
- `control_guidance_payload.py`、`input_guidance_payload.py`：原control与输入共用payload，输入附原完整运输；纯构造不授写权。
- `input_guidance_observation.py`：原v4唯一纯读codec，不执行迁移、投影修复或认领。
- `multiprocess_active_input.py`：原foreground invocation安全点适配；opaque来源生命周期、本turn定位/full canonical probe、原短门drain及可修复binding。
- `common/request_execution_ports.current_request_execution_source`：先核原cell再只读返回原source；None仅既有无source路径，不能据此获得写许可。

原`input_delivery_service`仍唯一input receipt、queue/refs/cursor协议；原`GuidanceStore`仍唯一追加/预留/提交/确认账。新适配器不持有第二队列、P3、lease、owner注册表或物理退出状态。


### 冷C失败发布的可选业务索引

原失败归档后的 `recovery._publish_gateway_failure_response` 先写 response、history 和 request_aborted 流事件，再做 LocalStore 搜索索引。真实 `GatewayControlPlane` 不是业务Agent，没有 LocalStore；这里只显式跳过该原C对象的末段可选索引，不改整个恢复 context.agent、不创建Agent/Store，也不把请求正文转到控制日志。其它业务宿主仍按原同一对象进入原logger，索引失败仍保留原副作用诊断。

原canonical、claim/CAS、P2/P3、恢复预算及发布顺序不变；部分投影失败由原归档修复，跳过索引不代表终止执行或释放责任。仓外普通回归用原queue/claim/canonical producer、真实冷C单例/控制器及实际Echo Agent证明接缝：原版可复现 `gateway_request_processing_failed → log_gateway_payload → AttributeError(local_store)`；这不是对旧线上日志同因的判定。无新增配置、权限、队列或fallback；不改通用logging策略。


### 前台输入安全点的资源与封口顺序

- `agent_core/runtime/input_resource_retry.py`：同一捕获source的probe/drain/finish本地动作共用固定deadline；普通busy门外等原interrupt，不重试模型，实际typed先同对象上抛。预算只缩短，不刷新原provider绝对期限。
- `multiprocess_input_receipt._publish_transport`：原input T→try target T→Root，预定位先于transport完整CAS；目标原事实变更则走原完整prepared queue，不热选其它回合。
- `input_delivery_service.transport_turn_input_references`：仅本turn原by_turn目录、严格ref/filename/canonical定位；原Count0 reader/codec仍唯一。`multiprocess_input_reconcile`只在原C scan末门补已有v3漏ref，不造完整性barrier。
- `OriginalPendingTurnInput.finish`：原target T/P3内置自身closing，尝试各input T；仅严格无guidance且原pending未binding项经唯一materializer排完整prepared。queue不表示执行完成或物理排空。
- `request_execution._settle_pending_gateway_guidance`：新的同源finish在原静默except之外；实际finally抛typed时由原request runner留unknown，不被旧reject_pending计次吞掉。
- `input_target_observation`：在原foreground closing早退之前完整核owner/peer/route/claim/fence，确认closing只能走完整queue；probe/drain/append继续拒closing。

单次安全点/收口覆盖全部refs/retry的总资源等待最多5秒，provider余额更少则缩短，停止可唤醒；不是整任务预算，也不在T/Root内阻塞。原BG locator schema不改，尚未接消费；旧缺运输或晚发现漏ref的P2/post恢复不在本片，不把hint缺失当全canonical空证明。


### repair03 资源参数的实际callee边界

- runtime/input_resource_retry把同一deadline交给固定probe/drain/finish并在返回前核；OriginalPendingTurnInput每ref、原guidance/queue及末binding都核同一来源/预算。
- CoordinatorInputReceiptSource在target观察前捕获原预算，input T/try target T/Root与原完整CAS保留；queue/locator/binding的固定scope可try原input T，过期不热选目标。
- GuidanceStore.append_once→GuidanceLedger的receipt/delivered/turn/input/queue投影全链显式False；原默认True/None分支保原调用形状，JSONL读仍纯读，原ACK协议未改。
- gateway_parts.io的read_report/write_atomic/update_atomic只加可选纯deadline；common/json_io在原私有writer内序列化后与最后replace/append前末核，不另建writer/锁名/状态表。None不新增时间/写入语义。
- http_input_receipt.handle_coordinator_input是actual typed到安全503的唯一新外边界；只白名单error_code/request_id/status waiting/terminal false，KeyboardInterrupt/SystemExit不吞，不修改canonical或执行权。

部分canonical guidance写成但投影失败仍保原v4唯一ID与pending事实，解锁重放仅修原账；新资源参数不是授权callback。原pending旧数据/实际BG/物理drain不在本片。

2026-10-17 HTTP只读观察复用：multiprocess_http_transport.capture_http_handler_work/require_http_handler_work核同一次原finish_request及upper/lower/control/runtime/paths/controller；不形成writer或owner权。model_metadata_transaction保原错误映射wrapper；http_handlers.handle_control_status正count普通receipt经原ACL后只投影，Count0和ready v5私审批领域对账不被截断。

2026-10-17 control-status02：按独立评审保原公开GLOBAL_WRITE_REJECTED错误码；只回退两处generic work ValueError的展示码，不调用模型授权源。新增普通HTTP失效一红转绿，九文件130普通通过；D28组合与最终Git严格gate仍由根验收。


## 2026-10-17 BG active input B1/B2（仓外未发布候选）

只接实际主BG binder/原claim/core callback与原Gateway source；v2完整保存Gateway fence/route、task target及原claim_transport_reference，两组attempt严格分开。v1 request语义不变；业务by_turn是invocation，Gateway T/processing键只取gateway_claim.request_id。C按唯一reference定位，并对原TaskLink/claim/processing/thread全JSON末核，task锁只try；合法raw漂移保pending/deferred，不热选目标，锁忙才按同一预算门外重试。

实际BG安全点只追加等价纯文字，沿原guidance.append_once及reserve→submit→ACK；媒体、files、inject、workspace等不扩大active范围。原ClaimExecutionBinding词法scope覆盖heartbeat.stop之后的原finish；同claim输入接受关闭由原ClaimStore.finish updater内完整expected running CAS线性化，Gateway turn_phase保持open。已成功finish后的短忙只持本栈actual terminal快照续结，不再finish、不释放P3。最终只投影原consumed事实或将严格未append的完整prepared排原inbox，未知预留/提交不重排。

G0未批准、未实现：首拍unknown和旧无transport pending仍deferred，没有新的C扫描、None-as-absence或legacy迁移。late同key原control writer与queued receipt的互斥设计另审。此候选不证明整个BG/F3、物理停止、Count2/native或发布；测试与准确SHA由独立工件记录。


### BG G0 原去向互斥（未发布）

`input_target_observation`只区分正常未发布BG与unknown，返回原完整claim/task/thread观察；`multiprocess_input_receipt`仅凭本次actual fresh创建来源、同input T和原锁下canonical严格缺席提交完整队列。`control_service`为同ordinary input收窄末append：input T覆盖queued检查到原append_once末写；两caller直接返回原queued/busy结果。没有新扫描、来源恢复或通用callback；旧pending不迁移。


### queue唯一去向08接合（未发布）

`http_handlers.http_input_identity`为HTTP与正count显式steer共用的原ID纯公式，digest保持原函数。`control_service`同message_id写者共input T至末append；`multiprocess_input_receipt.prepare`在load/_seen后固定恢复既存未绑定pending，created=False。本actual HTTP source的fresh及pending固定queue共原canonical去向叶子，Store已/未物化分别原M或零mkdir纯读，原input T和完整source/raw排除并发同key写者；无新registry/authority/扫描，旧rolling边界由原退出/撤权事实另证。

### D30A 原等待方纯负向退休（候选，尚未完整验收）

D29 非作者在真实已受理 input 与另一线程合法持 operation 锁时，确认原 wait 普通返回 cancelled 却留下 pending permission、并关闭唯一批准 callback。D30A 将纯 cancelled/unavailable、denied＋APPROVAL_TIMEOUT 与批准路径分离：只取原 permission transition→JSON 的 try 锁，完整核对原 scope/request；不取 operation、Root 或业务写门，也不授执行权。四种结果明确区分 no_input（同锁内已完成精确删除）、prior_decided（保原决定）、committed（原负向已落盘）、unconfirmed（未确认）。真实取消仍返回 cancelled，不能因为历史 approved 而继续工具。

带 input 的负向决定原子增加可选 decision_origin=waiter_retirement，operation_id/input_digest 与旧行不改。原 poll 仅对账同一事实：executing 可以完成负向处理；terminal_unknown 加纯退休事实仍为 unknown，不把历史副作用解释为已确认。旧用户决定、v1-v4 金样与普通 Count0 hook 保留。

permission/JSON 锁忙立即抛局部 ApprovalRetirementUnconfirmedError，持不可变原负向结果、scope/path/request/input refs 及同原对象出处；不含批准 callback、writer、Call ID、新事件、全局表或队列。finally 只关闭批准能力。裸 wait 的准确未结出口尚不代表原请求 Future 已接收责任；D30B 的 runtime/父子/宿主命令传播与原 Future 完成点接收仍待实施，D29 的整链 request_changes 不因 A 的定向通过撤销。未宣称重启耐久恢复、物理 W/native/Count2 或真实平台验收。

### D30B 原请求观察与 Future 核收（候选，未发行）

纯审批退休未确认沿原插件、宿主命令、主 Agent.run、子代理外层及原请求 Future 同对象上抛，普通同码 RuntimeError 不升级。Agent.run 仍先完成原模型 usage 结算，不能把该清理义务写成普通 failed 后丢失。原 Gateway handler 在词法有效区间只捕获原 Agent、路径、完整 claim、请求指纹、PID/Thread 与当前指针，Params 恢复后不重挂旧运行对象；该载体只能观察原未结责任，不能批准、签发 writer 或补造执行来源。

同原 T 末写保持 gateway_execution_outcome.v1 的 unknown/operation_entered=null，附加 approval_retirement={permission_id,negative_digest} 白名单诊断。C/W 保原真实 source、P3/P5 与生命周期末门。原 Count0 executor 和 WorkerRequestPump 只在本实例保留真实 submit Future/claim，每轮对原负向退休尝试一次；准确原 canonical 已接收同 claim/指纹/负向摘要且退休真完成，才删除 Future。permission/JSON 仍忙不阻塞独立控制、不重投 input、工具或模型。原异常若同时持有真实 common/Bounded/心跳/runner 物理未知，优先保留原设施诊断和 Future；许可退休成功不能证明线程退出。

本片的真实 Agent.run 证据仍显示 attempt running、活 PID exec 资源锁保留；原请求 processing/unknown 及会话 claim/P3 也未被强行释放。Future 可回收不等于后续同 thread 已恢复，更不代表“群卡死已彻底解决”。原 recovery 的 stale fail/requeue 与未知观察兼容、原 run 安全 failed/cancelled 与资源释放仍待后续独立生命周期裁决；不得以 TTL、缺行、普通 cancelled、清锁或改断言替代。没有新增持久事件、队列、全局 registry、审批状态 schema 或模型调用；完整 Count2/native/平台验收仍未覆盖。

### D32 原审批清理与终态核收接缝（候选）

- `conversation/agent_tool_approval.py`：原 native obligation 仍唯一；当前 ask 的未入 handler 事实、原 run 结算读回和原词法终态核收槽只作只读出处。原 Future 只有同一错误、准确 canonical/fullclaim/FP、原会话 claim 已结且负向清理确认时才移除；有界异常链查询仅保债，不授新写权。
- `agent_core/tool_loop/round_execution.py`、`tooling/host_commands/approval.py`：在原 ask catch、批准重执行之前比完整原请求和真实未执行事实。`runtime_mixin.py` 沿当前实际参数做原结算再读回，不恢复旧 Params；`subagent/run_flow.py` 只用该 child 本身的原 attempt 与原 FAILED 生命周期，父子不能互相结账。
- `gateway_parts/request_execution.py` 与 `request_worker.py`：原 source 活区间覆盖正常失败／取消响应及原 finish；实际终态接收成功后才把同一清理错误交原 submit Future。原 provider/restart 不为 pure 债务续跑，公开 response 不藏执行对象。
- `runtime_db/repository.py::get_agent_run_exec_lock`：沿原连接／exec scope 纯读原行，与原 `has_active_exec_lock` 共读。getter 不按 TTL 判死、不 reclaim 或清锁。首次接收严格无锁；晚收债允许准确更高代 current 的合法新锁，旧锁、错代和旧 attempt 归属变化继续保留责任。
- Count0/W 两个原 collector 保原 Future/claim 表、独立 controls 与一次 try。`session_pool.py` 只改原 `_raise_transport_unknown` 的同对象运输；其 std-only native observer 由根迁到 common 后仍按这个函数 hunk 合并，不覆盖整文件或复制 observer。没有新 executor、持久队列／事件或权限来源。

相邻验证必须区分已核收的实际业务终态、许可清理债务以及物理资源未确认。旧 D30B 普通绿不证明会话恢复；D32 的普通离线回归也不替代 Count2/native/真实平台整链验收。

### 2026-10-17 D33 原审批清理债务的收尾异常运输（独立候选，未集成／未部署）

原审批等待方已返回负向事实且关掉批准回调后，业务生命周期正常失败／取消与 permission 清理债务仍分别核收。真实 handler 接收的同一 native 债务保存在原请求词法观察中；finish 和严格 canonical 读回在该原异常的活 except 区间执行，收尾故障自然保留 Python context，实际 outer 对象、类型及已有 cause 均不改写。handler 的 finally／审计等接收后窗口也只沿仍活的原观察保同一债务，不能新签来源、执行或终态。

Dispatcher 和 unhandled terminalizer 对原 native 异常链只做保债防御，不能将 outer IO 故障吞成普通失败。原 Future 的清理仍只 try 原负向决定；即使 permission 已退休，缺准确 canonical／完整 claim／旧 attempt 终态核收或仍有实际物理未知，也不得删除 Future、释放 P3 或重放旧业务。已提交 canonical 但 projection 失败的责任继续由原 Future 保留，本片不新增 projection repair／recovery 接口。正常 Count0／W 的核收与后继消息、owner／actor／F4 确认和原 Count0 普通错误路径不变。

验证记录见本轮仓外 D33 HANDOFF：保留 D32 600 及 Astra39 四条同字节原红；新增实际 HTTP／W 收尾故障、cause 保留与 physical/common outer 对照。普通 focused 不能代替完整 F3／Count2／native／平台验收。

## 正Count原角色关闭范围候选（127，待复核）

沿原generation唯一历史路径显式v2保存完整原C/W关闭范围，先原producer完整collector/W waitstatus/native close，再历史raw CAS/读回，最后原C marker raw CAS。新C保原角色/旧责任完整绑定，非空P1仍fresh P2；旧v1/旧93不追补，Count0/B4拒绝不变。两份新增运行测试支持同包pyc，真实native/同源stop后再起仍由root串行后置。合同见[生命周期关闭](../../design/GATEWAY_ROLE_LIFECYCLE_CLOSURE.md)。


## 2026-10-18 首次远端控制owner物化（487仓外候选）

cold/ready正Count普通远端HTTP控制统一使用原固定HTTP producer；ready保存并末核同一Agent、home与控制面。首次raw CAS确认为缺失且可发表dispatch后，在原controller owner门/lease/Root内复用native规范owner初始化，再发表原回执，W只读资源合同不变。全部既存状态、GET、重放与拒目标不补建；Count0、本机、管理/model、私卡和legacy非HTTP入口保持。离线回归仅fake HTTP工作片/鉴权，无真实服务或模型；原486失败保留，待独审、根集成及同源真实验收，不能签发行。

## 2026-10-18 普通 MCP 的当次 full 投影

`core._build_tool_registry` 通过默认None的新只读 `permission_state_reader` 绑定原owner状态；旧 `approval_mode_reader` 保持字符串协议，展示与选包调用方原样。`tooling.registry` 每调用读取一次原状态并核有效边界；`ToolExecutorRequest` 与 `ActionPolicyRequest` 只运输默认False的当次宿主事实。`ActionPolicy` 仅准确普通MCPProxyTool免always，插件子类及后续PluginToolGate仍守原合同。模型参数和恢复JSON不是此字段来源，未新增权限表。


### 委派主sender单发话489（本地候选）

真实host派工后主session仅model final受理；后台/child内部汇总由原SessionTask终态guidance+同key wake回主sender自身模型最终通知，主忙只沿同key原ACK/consumed判据，不抢claim。原claimed scope下终态欠账只补元数据，失败保原wake；原SendMessage目录和末门收紧origin，普通scheduler canonical run不因旧work标记被静默。未启动真实服务/模型，边界和配方见IM_TASK_EXECUTION_POLICY与489工件。

## 2026-10-18 原 Agent 缓存与后台 sink

`conversation.agent_tool_approval.AgentToolApprovalSinkMixin` 统一复用 `gateway_parts.approval_session` 原缓存；`_agent_approval_session_scope`只从canonical scope、真实registry和原执行上下文生成摘要。无效源不缓存，等待结束重核后才保存approved_session，sink私有set退出授权链。旧pending记录与运输/退休来源合同不改。

会话缓存来源补充：主代理只有typed RunParams、原宿主control/writer及RuntimeDB当前执行链一致才生成缓存scope；缺失时保留单次审批，不从claim投影恢复批准。


## 2026-10-18 已采纳响应的显示接缝（515 P2）

`agent_core/model/visible_response.py` 只在原已验边界将同一 sealed call 投影交给 sink；`backends/assistant_messages.py` 保存原逐消息元数据及保守阶段投影，不拥有循环决定。`gateway_parts/stream_events.committed_model_events` 使用既有 public_model_text，整段安全上下文与分段不一致时合并投影，不制造 provider 消息身份。writer、foreground_transcript、TUI 和后台 transcript 沿原块 replace/commit；CLI 候选仍私有而确认过程可见。`request_history` 空终答失败前走原 partial/commentary 持久化；canonical 回放不重复展示段，F3 final_only 与唯一主发言人仍由原出口控制。协议和安全降级详情见 [出站协议合同](../../design/PROVIDER_WIRE_CONTRACT.md) 与 [上下文设计](../../design/CONVERSATION_CONTEXT_DESIGN.md)。

输入失效上限补充：原上限分支保留原失效计数和待输入记录，清空旧公开text/工具调用并以既有failed/error收口，原blocks仍可审计但不能复活。空公开回复已确定抛原USER_REPLY_UNAVAILABLE时，partial carrier显式携host error使原空终态追加门可保存；provider completed/stop和native原文不改，不生成替代回复。新测试 `test_pending_input_public_boundary.py` 已在准确pre-P2源码红、候选绿；诊断旧测试改用真实GatewayAskRunContext/会话库，原精确诊断断言全保留并增加partial断言。


### 515 P2 REV02：唯一冻结边界

foreground_transcript._consume_event的typed final保原candidate_id并发active-only全文更新；prepare_final原live_final_block_id继续由canonical历史接替。TUI reducer只给当前active assistant_delta的显式replace_text替换能力，stable重放门不变；本地/Gateway延后显示均由原adapter守住。Responses done真实索引仅在原collector内部typed属性运输，不进provider JSON或新状态源。


### 554 REV03：唯一已确认正文入口与退休candidate消费

local on_chunk与Gateway旧model_delta均只计量；只有原完整committed assistant_commentary/final或summary进入正文。committed consumer在defer之后复用原thinking完成/late标记，保持active-only替换与summary唯一freeze，不借raw结束展示生命周期。

writer.write_model必须保留以消费原ToolBoundaryChunkFilter优先接口，不能删除后让raw落回write/runtime_progress；raw缓存、草稿、增量flush和边界commentary支路均退休。原commit_visible_response仍从已验工具准入与最终收口提交同sealed-call payload；不新增同义门或provider phase。

/progress原白名单只接已确认commentary；IM renderer拒退休draft/delta且poll不再以draft截断合法前文；CLI _emit_chunk_line在typed callback之前消费退休行并正常推进游标；foreground sink不再将raw delta写同会话显示。原native/chunk私档、canonical消息、断连游标与未知未来事件语义不改。main_activity只投影阶段、control /status只给固定文案，没有额外正文出口。


## /ask 与 /control 的唯一远端控制物化链

`http_handlers.handle_ask`只在原合法普通远端slash选择点适配原goal/prompt为既有控制运输输入，不能让body.command改变已解析命令。`coordinator_control_transport`仍唯一绑定实际HTTP work、认证scope与原C依赖；`multiprocess_control_forward.prepare_coordinator_remote_control`仍在原controller owner门及完整回执CAS内先调用`multiprocess_native_materialize.materialize_coordinator_owner_home`。原`prepare_remote_control`无新增资源创建权。`user_space.worker_home.initialize_worker_home`仍只消费C已建目录/种子，缺失或不安全路径失败关闭；`WorkerControlPump`原claim/terminal_unknown/异常传播保留。

控制身份仍唯一由control_operation_service.gateway_control_operation_identity检查；/ask不新增缺ID回退。缺稳定message_id沿原typed异常映射400，cold/ready相同，保持凭据先拒绝及零owner/dispatch副作用；这是显式错误优先级迁移。

### /ask 与 /control 合法控制的唯一分派（588候选）

http_handlers的两个入口保各自认证、原语法和正文权威，合法控制统一进入_dispatch_parsed_conversation_control；_handle_cold_owner_management_control只容纳原管理服务的错误/回执投影。冷管理、model元数据和普通远端仍消费各自原来源，ready管理及Count0复用原persistent入口。model_metadata_transaction按实际route分别取/ask goal优先prompt、/control command优先prompt；文本只view/select/set_default，不能借/client/models操作或vector进入模型元数据。原C唯一物化/W existing-only及owner/lease/Root事实不移位。


### 同步控制结果的运输投影

规范控制回执仍唯一保存prepared、claimed、executing、completed、terminal_unknown。`gateway_control_operation_status_payload`是HTTP/TUI/adapter唯一结果投影：仅完整非空result、completed且非steer，并且原result严格没有`delivery_status`键时，补`accepted`表示同步控制回执可回送；不改持久结果，不推导命令ok或provider已sent。显式空、None、坏值、unknown和steer未声明状态一律不补。无活动任务stop的原DTO显式空会被既有to_dict省略，归入这个已验证同步结果合同。

adapter提交验证、watcher选择、typed结果schema与投递WAIT均接受原claimed阶段；prepared/claimed/executing只等待同operation。completed仍必须通过原accepted/rejected与非空正文发送门，provider成功后才写schema8 sent；权限、原owner/actor/目标绑定、幂等、unknown语义不变。

## 2026-10-19 PID发现按原出生来源读取（候选）

`daemon_control.get_running_pid_report`复用原`daemon_metadata._process_start_observation(pid, recorded_start)`，先选同来源，再沿既有`heartbeat.start_time_relation`区分same/different/unverifiable；仅text/text的different追加双方canonical kernel或原PS格式可解析证明，number沿原唯一`_start_fingerprint`正规化，不另复制数值规则。Darwin正count的kernel冒号指纹不能和PS日期、heartbeat点号互换。仅确证同来源different或POSIX ESRCH可清旧PID；已确认活但缺/不可读birth保留原发现PID，Win原OpenProcess兼容保持，不把发现投影当同代stop/identity许可。

显式foreign host及POSIX权限/IO等未知保留原记录，report返回None及固定`GATEWAY_PID_IDENTITY_UNVERIFIABLE`；原`get_running_pid`只对该新增结构码拒绝启动，避免caller将未知当空槽。旧bad JSON/read_error返回与强stop/身份门不改。start继承原exist_ok目录准备，但三启动caller在此拒绝后不spawn、不write_pid、不产生业务效果；不声明start零mkdir。

本片只修共享PID消费者，不手补pid、不改readiness/UI/状态/配置/模型或控制协议。离线76新普通节点覆盖真实写者到readiness、原平台/未知/复用及启动边界，并验证text同格式证明和原number kind不同处理；实际服务、整源、双平台包与发行须根重绑新commit另验，662原失败不改绿。


### 凭据查询与输入等待表达（2026-10-19）

`tooling/task_credential_tool.py`是唯一模型查询声明与参数拒绝入口：已有ref走原`user_space/task_credentials.manage_credential(status)`安全元信息门，find只传真实URL；find+ref字段冲突用原schema互斥组和execute前置拒绝，不扩大查询或群共享权限。`agent_core/tool_loop/natural_user_reply._reply_guidance`仅为input_wait/input_resume_pending解释发卡不等于提交、ref不等于内容和产物需真实工具证据；不改facts、采样、工具和生命周期。其余表达种类保原字节，包括同批后台接单指导。


### RuntimeDB字条来源与输入退休（2026-10-19）

`runtime_wake_source`在原owner页只读冻结runtime.db准确行，原background_source增加通用runtime_wake载体；摘要不是整个DB文件，引用不授执行权。C依旧只发现/提交，P5 owner W在原short operation里精确claim，`conversation/runtime_wake`沿原quota→SQL窗口核claim后才expire/publish。原`runtime_db/input_lifecycle`同事务守住重排、迟到complete/release/lease回收和全树UNKNOWN；Count0保原节拍/默认算法，仅共用单行CAS，upsert重排claimed回pending使新安排可立即认领。

`InputDependencyAccess.read/schedule/reconcile`共用原输入schema和绑定，坏行不能当无pending。`task_run_closeout`是唯一领域取消执行账判据：原卡callback和core attempt完成边共同调用，完成边使用既有archive_tool_calls.tool_result_envelope.input_dependency.input_id作lookup，复读原行/精确代次；不新建ref账或直接取消任务。私卡C资源末核继续绑定同一RuntimeRepository，不建业务Agent。


### generation责任leaf有限原子读取（2026-10-20候选）

`multiprocess_drain_sources._published_directory_snapshot`仅显式已发表责任leaf接原`read_bytes_beneath(snapshot_retries=2)`，missing不当空，外层完整目录链、名称与设施核验保留；默认P6的`_descriptor_child_bytes`原样。共享`nofollow_fs._snapshot_leaf_identity`同inode size/mtime/ctime漂移硬拒，不重试；原A/B与硬路径边界不变。旧关闭源完整raw比较仍是唯一内容门。675实际只定位读叶变化，未知不消账，详见角色关闭合同。


异常W角色结束仍由`multiprocess_drain_runtime._require_generation_roles`唯一核P4/原observer；私有`_original_abnormal_worker_exit`只消费OriginalWorkerExitObservation真实reap后的非零内核码和整数cache，不从文件造观察者，不写新账/心跳。其外完整P6/P2和最终v2 CAS保持；同C slot换实例与supervisor新代恢复没有借此取得执行权。


### 2026-10-20 I01/I02：服务环境及监护角色健康（实现候选，待实机）

服务文件与监护拉起的Gateway显式运输原解析的绝对`MY_AGENT_CONFIG`和`MY_AGENT_HOME`；systemd的参数/环境/工作目录转义及launchd XML转义保原值。渲染不建home，坏配置不回落另一默认配置；安装渲染与cwd共用同一次解析。

`GatewayPaths.supervisor_pid/supervisor_state`是监护者独立位置；监护者不再覆盖`gateway.pid/gateway_state.json`。健康只读核原`my-agent-gateway`角色、PID/出生身份、同代state/heartbeat的pid与started_at、原ready及活dispatcher；Count0与MP C共用。新鲜心跳或监护者活着不足以ready。旧数字监护PID仍保守阻止重复启动，但展示身份未确认；本平台/旧记录无法核birth时也不伪签同代。状态读取不清PID，已有活/未知资料不视空槽。

重启保原次数/冷却预算；原Gateway停止失败不得spawn。共同targeted stop writer仅在显式expected_identity时持原PID锁核同record/role/真实birth，再写原停止协议；普通调用默认语义不变，TERM前再核原代次。原120秒启动预算超时不返回Popen.pid冒成功。监护者自身singleton锁/重试预算、whole-generation故障恢复、RSS限制与实机自愈不属于本片；无服务/真实业务通过声明。


### 2026-10-20 WorkingDirectory字段窄修

I01初稿在1.18原生systemd255被拒为非绝对路径：WorkingDirectory不对外加JSON引号执行unquote。该字段使用原绝对路径文本，仅将`%`编码为`%%`并拒绝CR/LF/NUL；内部空格、引号和反斜线直接保留。原ExecStart/Environment转义与所有其它unit行保持逐字节。假夹具原错误去引号与1条引号assert准确迁移，新增两路径/三注入普通回归；真实renderer的原生verify和属性roundtrip另留独立证据，不等于服务实际通过。

依据：[systemd.exec工作目录](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#WorkingDirectory=)、[systemd.syntax仅对允许字段应用quoting](https://www.freedesktop.org/software/systemd/man/latest/systemd.syntax.html)、[v255原生解析器](https://github.com/systemd/systemd/blob/v255/src/core/load-fragment.c)。原JSON编码器仍用于原允许去引号的参数/环境，不通过改坏ExecStart或Environment来绕过本缺陷。

### 后台执行片收尾

`conversation/background_shutdown.py`保存本次原claim/worker的进程内停止观察；`GatewayRunContext.background_shutdown`只运输同代引用。`gateway_loops`关闭原提交门、精确中断并有界等待；`gateway_process`汇总未结与原模型drain。`tool_model_generation`只在存在当前后台观察时记录同一wall Thread的真实退出，默认路径保持。见[合同](../../design/GATEWAY_BACKGROUND_SLICE_SHUTDOWN.md)。


## 2026-10-20 监护当前配置与Count0来源预核后继

监护启动不再只读缓存Agent数量：沿原load_config/runtime环境解析当前选定YAML，首末核原字节，要求当前N等缓存/本次Observed N、configured_home_root与实际spawn的MY_AGENT_HOME一致、原owner运行路径解析所得Gateway根等同本监护路径。显式变更N/home/root必须先重新解析正确监护对象；不把新raw摘要当旧C启动历史，也不修改用户配置。

正N冷start若没有P4但已有state，只复用原S2 `_validate_stop`与strict单进程来源双读作负向预核：准确支持版Count0正常stop才允许继续原公开CLI启动尝试，缺stop或混MP拒绝。父supervisor不造controller/lease/variant，不检查并宣称Count0完整quiet已通过；真实旧PID死亡、native/SQL责任双读、digest、持原锁capture和首次publisher CAS仍由子C唯一原S2入口完成。已有MP仍严格完整P6关闭，未知/源漂移不补封、不重放。

本片只追加8个配置/来源运行节点与必要2旧正常节点；原65不重复执行。原49组件测试只在新后继显式补YAML/home_paths/规范Gateway根装配，全部业务assert/decorator保持；原冻件与独审失败证据不改。旧helper同最终新测试的N/home/root反例和支持版preflight正例形成窄红绿，不等于真实迁移或发行通过。


## 2026-10-20 监护整代恢复（候选，待同源实机验收）

监护保留原次数、冷却、连续失败与公开 Gateway run/stop 入口。Count0 沿原 C 角色门；正 N 健康还须当前 P4 全 N 个实例、同 C 代次与出生、每个 W 的真实出生和原 15 秒 ready/端口读回，首末 C/P4 不变。新鲜 C 心跳不能掩盖死 W。15 秒是健康窗口，不是死亡证明；不承诺故障发生瞬间即发现。

正 N 恢复先冻结本次原 C/P4 和配置原字节，再把准确 C birth 运输给原 targeted-stop；换代后的新 C 不能被旧恢复动作停止。旧代必须真实物理死亡、原完整 v2 closure/全角色/全责任来源/整树证据首末稳定，才可沿同配置的公开入口尝试新 C；新代须不同 c_run_id/真实身份且同 N，仍经完整健康门。冷监护首次 start 也不能绕过旧代关闭门。未知、缺封存、原责任或配置漂移均零新 spawn，不补旧封存、不伪造 stopped 心跳、不重放未知责任。

原 W 异常退出仅在原 Popen 出生与 WNOWAIT/实际 reap 精确一致时，可由既有 P6 接受非零退出事实；正常零退出仍需原终止心跳。该窄修不绕任何 native/责任/UNKNOWN 门。同 C 换 slot 和历史扩展不在本片；R01 多进程 planned restart 拒绝保持，普通监护 stop 不创建 planned marker。配置原字节只约束本次恢复窗口，不反推旧 C 启动时未保存的配置 hash；owner 路由继续原 owner digest 合同。

实现读口为 `gateway_parts/supervisor_generation.py`，只读原 P4/P6，内存 ObservedGeneration 不持久化、不授 C/owner 执行权。原 PID 门与 CLI coordinator_guard 继续守 Gateway 单例；监护自身单例/I10 预算独立问题不顺带修复。受控组件与实机结果分开：旧 1.4 W0 故障后 30 秒无补位、原 stop drain incomplete/closure null 保留，不能由本片组件绿回填。


本监护者在实际 spawn 返回后立即保留原 Popen 和出生观察，readiness 超时也不丢弃仍活 child；ready 另核同 PID/birth。原 stop 对该准确直接 child 用 Popen.poll 实际 reap，仍须原身份已死才作目标退出事实；其它 C 继续原 OS 等待。此内存对象不是新执行权，不按 PID 重建 Popen，不依赖 subprocess._active，也不以回收自身 child 替代完整 P6。真实 POSIX 子进程微例分别证明正常/非零退出的僵尸回收和错误 child/复制引用/冲突出生拒绝；它不是整代服务验收。1.18 当次未留 waitid，故本片不冒认该实际唯一原因。


## 2026-10-20 正count终态保留原生命周期身份（600候选）

`_record_gateway_service_termination` 在 Count0 与正 N 两种拓扑都从本次原 `GatewayRunContext` 写入 `process_identity`、`started_at`，覆盖 details 中同名值；Count0 仍显式 `worker_count=0`，正 N 仍由原 lease publisher 写同代次和数量。无 context 的原调用不变，不从旧 state/P4 推断身份，不修改 schema、权限或关闭门。

1.4 source-s02 一次 W0 故障后，原完整 P6 已关闭且旧 S/C/W 全死，但监护冷启动因终态 state 缺 identity 拒绝，整代恢复仍为失败。组件准确复现 writer→P6→cold capture 的拒绝；本候选只修写者，不放宽完整 P4/P6、全责任来源或 UNKNOWN。真实恢复须根合入准确新源后在新 case 唯一故障验收，不能回填旧失败，也不宣称模型、图片或发行通过。


## 2026-10-20 W末心跳的关闭阶段与退出原因（600候选）

`run_worker` 只在原正常体首次 `pump.close()`、原 finally 再次 pump/control 关闭、native client 关闭和信号恢复全部成功后，发表 `loop_health=stopped` 并返回0；`reason` 保留原 `not_ready`/`drained`/`stopped` 等运行退出原因。原两次 close 不去重，不吞 finally 异常；启动早拒仍原 return2。末心跳是本 W 设施生命周期事实，不是完整 P6、native 整树、责任排空或物理死亡证明。

P6 仍要求原精确内核退出与完整全域证据，正常0不得把 not_ready/drained 当 stopped 别名；pump/native 任意关闭失败不得发布 stopped。C终态发布时间、http_port、超时、P4/P6 reader及 UNKNOWN 均不改。本片不混原 cleanup 失败诊断字段，C-only 内部首拒未保存仍是已知诊断缺口。

1.4 S03 唯一故障的旧代完整关闭、新代51.23秒ready是实证；最终新代正常stop的 closure=null/drain_incomplete 与全部物理消失并存，仍整体验收失败。末W0 not_ready与原零返回路径机制可复现，但内部首拒未保存，不把组件结果补签 S03 或称唯一现场原因已证。下一次先准确新源/新case单纯正常stop，全closure通过后才另作唯一故障。


## 2026-10-20 监护Agent装配分层修复（仓外候选，待主线整合）

原生产导入边界检查在 `gateway_parts/supervisor.py` 检出三处 runtime→CLI 反向依赖。现在只有 `cli/supervisor.py` 沿原 `make_agent` 解析实际 Agent；`GatewaySupervisor`/`run_supervisor` 必须显式接收同 Agent 和相符配置路径，延迟路径读取只投影这个对象。监护选项不再携带第二工作区解析字段；`is_supervisor_running`/`stop_supervisor` 只消费 CLI 同 Agent 的 `GatewayPaths`，不重建 Agent、不接 factory/callback。

原 Count0/正 N、当前 YAML/home 预核、角色身份、P4/P6、准确 Popen 回收、换代拒停、重启预算和停止门保持。缺失 Agent 或配置路径冲突拒绝；组件 metadata 夹具显式装配，产品唯一 CLI 仍使用真实 Agent。未新增边界豁免或导入 facade；原 S04 全仓的三项 findings 保留，候选定向绿不回填旧源，也不代表服务、全仓、双平台包或发行通过。


## 2026-10-20 宿主通知执行范围

`agent_core/host_turn_scope.py` 复用原 core 绑定、current_prompt_scope 和准确 attempt 结算；`tool_only_execution.py` 的工具工作和有界表达共享该生命周期。`conversation/host_notification_scope.py` 在原 claim 下组合现有后台运输与 control，拒绝词法范围副本、跨线程、换 owner/actor/request/claim 或关闭句柄；它不是持久许可账。

scheduler precheck/NO 的 typed 失败在同轮内冻结并发送，`required_user_action` freshness 读取活参数；runtime 对未 sent 缓存外送包同一范围。原 background_delivery 末门、去重、owner/channel/group/job/source 检查保持，已 sent 分支不再绑定。四类 actual 保未结，不新增 endpoint、队列、执行器或旁路权限。


## 2026-10-20 公开监护日志父目录责任

`cli/supervisor.py::cmd_supervisor_start`是唯一新增准备落点：配置/身份预核成功且无已活/未知监护记录后，`ensure_private_dir(paths.root, canonical_root=paths.root.anchor)`创建缺失0700子链；已有目录权限不改。`_spawn_daemon`的原log打开/Popen、等待预算、PID读者、角色/健康和P4/P6均不改。rooted原语拒绝子链symlink，不用通用mkdir跟随链接，也不要求合法workspace必须位于MY_AGENT_HOME。

本入口在原配置/身份预核之后、目录准备之前拒绝service路径的`..`组件，提示使用无上级跳转的规范绝对服务目录；不静默resolve或改common normalize。filesystem anchor仅为原可信配置路径的no-follow准备起点，不认证owner、不新增路径权限；普通绝对override保留，链接拒绝，不修改其它启动入口。

## 已发表来源的稳定名称读取

`multiprocess_drain_sources` 仅内部 `_PublishedNamesChanged` 可触发完整有界重读；每轮结果整体丢弃，首次父链和设施身份不刷新。`multiprocess_generation_metadata` 的 expected/covered/committed 全 raw 与代次门、默认 P6 和 common strict 叶实现均不改。`test_generation_source_stable_names.py` 是新增普通运行入口；原 namespace 文件仅迁移四个已批准名称预期，保留完整历史拒绝和其它安全刺激。


## 2026-10-20 首次 native 物化明确拒绝的原终态出口

仅原注册表的首次 `owner_materialize`、原完整新 claim（`attempts=1/lease_epoch=1`）、同原 C/实际 W 出生/路由/P3 摘要，以及无本请求 P1、同 owner pin、会话 claim 或 runtime authority 时，消费本次 `begin` 可证 pre-pin typed 拒绝。原 request T → controller → lease 内复用原 FAILED writer 与无 owner P3 release，不重放物化、不解除隔离、不造恢复来源或新账。旧 attempt／来源未知继续原受控停止与恢复，未准入 pending 不在本片。

原 canonical/P3 与输入结算分责。无 Store 不是输入已结算证明：不调用 `_complete_gateway_terminal_projection(None)`，T 外固定 response/history projector 显式 `settlement_ok=False`，原 marker 保留 `settlement_pending=True`。prepared GatewayInputReceipt 可原样存在；本片不扫描 guidance 或冒签输入/P6。释放写失败保 canonical 与 occupied 原责任，由原 terminal-based 消费者重试；发送、投影或撤权失败均不洗未知。

W 仅在原 `materialize_owner` 词法调用里，用同 client/self/creator/seq/call token 和 canonical fullclaim/原 P3 纯合同核收，返回原 `True` 给 `_reap`；不包 finish/get，不构造 Agent、不在 W 释放 P3。原 wire-only NACK、四 actual、Count0 和旧代完整门保持。

本片只有隔离临时目录、原 writer 和受控 peer/P4 边界的组件测试；不代表真实 native、681 旧失败恢复、P6、全仓或发行通过。原 T 普通 processing reader 对人为 FIFO 的阻塞探针保留，本片不宣称修复该既有读取路径；新 strict source/P1 FIFO、链接和 hardlink 都拒绝。


## 2026-10-20 首拒出口的完整原lease pin来源后继

原首片只遍历当前issuer._pins，漏看同lease其它producer责任；独立原pin API同owner反例保留。首拒资格现在只读整个原lease._commit_pins：exact原pin对象必须由当前原issuer，或原original_drain_sources逐is校验的当前W原issuer持有，同controller/lease/launch/Popen与原current检查持续一致；同owner任何pin拒绝。C-short、旧facade或缺原producer引用的foreign-looking标签仍unknown拒，不凭scope字符串推owner；已知其它owner的原W pin保留。没有新pin registry、清pin、授权或终态扩展。

本后继只改原source guard及一个私有只读helper；终态/P3/response-history/pending marker/W核收、旧50节点与原99回执都保持，后继只新增6节点加必要原2节点实跑8P，不称重跑99、native、旧681或未准入pending已通过。初轮新fixture在foreign begin时原refresh重算unproven后误入正常pin的失败/中断保留；最终明确原_scope_keys负向隔离并经原finish清自己的fixture pin，不改生产门或业务断言。


## 2026-10-20 私卡宿主失败安全诊断（600）

private_interaction_service原503 catch调用同叶_report_private_interaction_failure，只投影异常类型/宿主已知固定机器码/整数errno/尾12函数行号。沿原source/native安全诊断模式，但不调用会读取args的native分类器；未知码、描述符、自定义异常属性和任意正文均不入日志。任何诊断故障吞并，原响应和部分提交边界保持。


### 2026-10-20 已发表责任在首读前离名（候选）

仅generation显式快照将reader返回None记到末次完整names/chain/facilities核验；缺名确实离开才沿原同FD/固定链最多三轮整读。同名仍列、reader自身异常及其它硬错误保持拒绝，默认P6和旧expected完整raw门不变。原终态writer受控红例及10新/20旧节点另存仓外，683原现场未清隔离或补封，真实后继由根另验。见[角色生命周期](../../design/GATEWAY_ROLE_LIFECYCLE_CLOSURE.md)。

## MP ProcessSession完成源

`gateway_parts/process_completion_source.py` 将原owner规范ProcessSession记录作为`gateway_background_source.v1`的process_completion载体，C只读nofollow整记录，不执行redo或构造Agent。`multiprocess_background_discovery.py`复用原有限分页与可信owner配置；request模块保整来源摘要运输。`multiprocess_background_execution.py`在原P5/短T后调用单记录消费者，后取原process事务核整snapshot，再用`conversation/process_events.py::publish_process_completion`发布原去重Wake及notice；实际模型续接仍由既有Wake车道完成。

锁序T/C→process事务→原Wake写；不能持process锁反取T、不能把原source prehash用于否定自己的notice写。Count0原reconcile外层循环/异常隔离保持，发布/receipt故障与actual未知分开，不额外调用模型。

### receipt安装异常分责

`process_completion_source.consume_process_completion`只在原CommitPending的直接`__cause__`是既定四actual或NoFollow/Permission/NotADirectory时抛原对象，不解析文本、不更改`process_session_commit`包装默认。其它原本地已提交redo仍返回原pending，由原request重排与Wake dedupe补齐，不伪终态。

### 请求修订去重与上下文用量来源（2026-10-23）

`gateway_parts/request_prompt.py` 按结构化版本指纹省略重复修订块；`gateway_parts/stream_events.py` 的 `public_context_usage_payload` 直接委托 `conversation/context_usage.py:public_context_usage`。`gateway_parts/stream_writer.py` 的 `_commit_model_response` 经实例级 `_commit_lock` 串行化 `_committed_model_calls` 去重与 `assistant_commentary` 落盘，消除并行工具 Worker 同时发出 `started` 事件时的说明文本重复提交竞态；`flush_thinking_delta` 支持 `final=False` 保留末尾敏感前缀并在 `_thinking_publishing_tid` 发布窗口内暂存并发非 thinking 事件以保持流式事件顺序，`gateway_parts/request_worker.py` 在 `_PENDING_SCAN_CACHE` 热命中分支通过 `_lock_sidecar_is_safe` 二次核对伴随 `.lock` 安全性。

### 存量 RuntimeDB 的工具去重索引

新建空库随原 schema 事务创建等价操作索引。已有库继续由原操作账查找等价的 UNKNOWN 或结果明确未知的 FAILED，普通读取和写入均不会为此建索引。需要为现有库加速时，先安排维护窗口并关闭使用该库的 Gateway、工作进程和其他客户端，再从安装目录执行：

```bash
python -m agent_py_agent.agent.runtime_db.operation_index_maintenance --db /绝对规范路径/runtime.db
```

命令只接受有原身份的现存库，复用运行库代次排他锁，原地使用 SQLite 事务安装。需要平台支持逐段打开目录 FD（例如 macOS、Linux）。`installed` 或 `already_present` 表示可以恢复服务。若返回 `deferred` 和 `effect_outcome=not_started`，根据原因结束该库的使用或查看原恢复意图，再用同一路径重试。命令只增加索引，不改操作账记录。维护期间可能扫描完整历史，停机窗口应涵盖该次安装。

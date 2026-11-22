## 2026-11-21 X 高并发集成

A 负责本地 Gateway 的入口、控制、通知、让槽、快照、退出和维护。B 负责会话、工作流、记忆、工具运行、投递、分布式队列及配额。X 负责共享配置、合同、验收和发行材料。功能试测版 `8fd86dc8` 已包含 B13、18 席封盘分片及 B03/B04/B06/B07/B08/B12 跨模块接线。双版本新回归对 193 个文件按完整选择器分工。交替运行的实际负载保留各自的提交和原始计数。

B11 的历史投影在通过原提交顺序、崩溃恢复和删除重建测试后，在支持有界目录游标的平台以 `NORMAL` 写入，权威数据继续使用 `FULL`。L10 的运行架构保留为阶段 3 决策。

重叠文件由单一写者合成，保留共同父到两个来源的改动及生产入口。组件、真实子进程、本地 HTTP、外部依赖、真实模型与发行各按冻结候选记录。文件职责见 [CODEBASE_TREE](../CODEBASE_TREE.md#2026-11-21-x-高并发新增模块)，分组结果见 [TESTS](../TESTS.md#2026-11-21-x-高并发集成验收)。

## 2026-11-16 UWave 当前协作

当前 18 片以 `5a072c8b1` 为实施基线，W1–W18 的模块边界见 [UWave 管理员运维](design/UWAVE_ADMIN_OPS.md)。分片独立 worktree、独占源码与 focused 验证，主代理统一接线、配置、共享文档、真实 Gateway/TUI 验收和发布。旧章节的分支、数量与验收只属于原轮次，不作为本轮已通过证据。新增闭环报告按当前源码确认后归入原负责人，禁止直接覆盖近期 Skill/记忆修复。

## 2026-11-14 Workstream B（工具表面收敛与副作用错误契约 W0–W6）分片收口

来源为 `astra-arch-tool-slimming-ux-kit/workstreams.json` 的零重叠白名单（`overlap_count = 0`，`configuration.added = []`）：

| 分片 | 核心职责与独占范围摘要 |
|---|---|
| W0 | 运行时工具契约、`effect_outcome="unknown"` 非可重试不变量、持久化脱敏 `next_action`、104 项双版本别名解码、单调 `tool:action` 动作上界、原生 `# Recommended Tools` 去重、$O(1)$ 快照索引及 `test_tool_slimming_w0_contracts.py` |
| W1 | 104 个业务叶工具归并为 `business_space`（40）/ `business_execution`（26）/ `business_activity`（38）、保留独立真人确认 `business_assets_versions_accept` 与核心 `read_business_asset`、移除 `BusinessSpacesTool` 及 `test_tool_slimming_w1_business_domains.py` |
| W2 | 核心文件/会话/编排工具嵌套 Schema 说明、`apply_patch` `TOOL_PARTIAL_COMMIT` 部分提交证据、写前确定性 `not_started` 归因及 `test_tool_slimming_w2_core_contracts.py` |
| W3 | 12 个延迟领域工具嵌套 Schema 说明、无秘密合规示例、`scripts`/`workflows` 提交后读回异常 `TOOL_POST_COMMIT_READBACK_FAILED` 防重放及 `test_tool_slimming_w3_domain_schemas.py` |
| W4 | 6 个管理配置工具嵌套 Schema 说明、无秘密示例、写前拒绝证明及 `test_tool_slimming_w4_admin_schemas.py` |
| W5 | Computer Use 上游已知工具简明中文说明（保持原签名）、按键成对释放引导、MCP 三段式错误契约（`MCP_REMOTE_ERROR`）及 `test_tool_slimming_w5_computer_use.py` |
| W6 | 组合往返验收 `test_tool_slimming_w6_wire_acceptance.py`、渐进披露推荐断言对齐、设计文档 `docs/design/TOOL_SURFACE_ERROR_CONTRACT.md` 与共享台账收口 |

集成边界：W0–W5 已在 `3e68158ef4` 合入；由于四大核心状态机（`SessionTaskStore`、`ClaimStore`、`PtySessionRegistry`、`WorkflowEngine`）未在本工作流发生变更，`test_tla_formal_state_machines.py` 与 `test_deterministic_simulation_replay.py` 保持未改动。分片仅在独立 worktree 本地提交，合并 `main`、跨分片存量快照单测对齐、双路终审与远端 CI 由总控统一执行。

## 2026-11-01 当前 MEGA 唯一派工入口

本轮 4 波/17 片的完整 SHA、分工、依赖、精确写白名单投影与真实验收欠账统一见 [MEGA_DISPATCH_PROGRESS](tasks/MEGA_DISPATCH_PROGRESS.md)。写权仍只来自本轮冻结 `workstreams.json`，本页不复制活跃权限表，不解析自然语言扩权；read_only_tests 无写权。

W16 只维护修订后的 12 个授权文件；新增写权仅为总控 W16-fix 明确批准的 `tests/fixtures/constants_catalog_pending_fixes.json`，只登记指定10项欠账，不改其它 owner 的生产源码或测试断言。各波交集实测均 0，跨波共享文件依原 ownership_transfers 互斥交接。局部通过不代替最终组合、原生平台或真实模型验收。总控独占 integration 引用，分片只本地提交，不自行合并、推送、部署、发消息或关 Issue。

### 历史分工（以下原记录保留，不是当前授权）

旧 W0–W12、sol-* 与后续历史席位不映射为本轮同名 owner；旧白名单、分支状态和通过数仅保留来源，不可用于本轮派工或验收。

## 2026-10-31 W0–W12 零交集所有权与合并收口

来源为 `07-tasks/plan-w0.md` 至 `plan-w12.md` 的显式白名单；对 13 份清单逐对取交集，结果为空。下表 `agent/`、`cli/`、`config/`、`tests/` 均相对 `agent_py_agent/`；W0 的五份 Markdown 路径相对仓库根。清单只声明本轮唯一写者，不扩大业务权限，也不允许为修跨片失败修改其它片的生产文件。

| 分片 | 独占修改/新增文件白名单 |
|---|---|
| W0 | `DESIGN_LEDGER.md`<br>`CODEBASE_TREE.md`<br>`TESTS.md`<br>`docs/WORKSTREAMS.md`<br>`docs/design/IM_PROGRESS_RECOVERY.md`<br>`tests/test_plan_w0_integration.py` |
| W1 | `cli/gateway_process.py`<br>`cli/gateway_restart_handover.py`<br>`agent/gateway_parts/restart_service.py`<br>`agent/gateway_parts/restart_control.py`<br>`agent/gateway_parts/request_worker.py`<br>`agent/gateway_parts/status_rendering.py`<br>`agent/concurrency/restart_gate.py`<br>`agent/conversation/background_shutdown.py`<br>`tests/test_plan_w1_lifecycle.py` |
| W2 | `cli/gateway_loops.py`<br>`cli/gateway_loop_backoff.py`<br>`cli/gateway_lane_retry.py`<br>`agent/owner_wake_discovery.py`<br>`agent/gateway_parts/multiprocess_background_discovery.py`<br>`agent/gateway_parts/multiprocess_background_sources.py`<br>`agent/gateway_parts/multiprocess_background_execution.py`<br>`agent/conversation/runtime.py`<br>`agent/conversation/background_recovery.py`<br>`agent/conversation/background_claim.py`<br>`agent/conversation/store_wake_attempts.py`<br>`agent/agent_core/runtime_mixin.py`<br>`agent/runtime_db/repository.py`<br>`agent/local_storage/maintenance.py`<br>`agent/local_storage/records.py`<br>`agent/user_space/owner_maintenance.py`<br>`agent/conversation/background_im_progress.py`<br>`tests/test_plan_w2_recovery_budget.py` |
| W3 | `agent/memory_store/candidates.py`<br>`agent/memory_store/candidate_commit_lock.py`<br>`agent/memory_store/promotion.py`<br>`agent/memory_store/curator.py`<br>`agent/memory_store/jsonl.py`<br>`agent/memory_store/_jsonl_indexing.py`<br>`agent/retrieval/vector_store.py`<br>`tests/test_memory_text_cache_removal.py`<br>`tests/test_memory_remove_shared_content.py`<br>`tests/test_plan_w3_memory_batch.py` |
| W4 | `agent/io/sqlite_scope.py`<br>`agent/io/sqlite_connection.py`<br>`agent/io/sqlite_lease.py`<br>`agent/runtime_db/managed_operation_store.py`<br>`agent/tooling/executor.py`<br>`agent/tooling/tool_operation_coordinator.py`<br>`agent/local_storage/schema.py`<br>`agent/local_storage/tool_operations.py`<br>`tests/test_local_store.py`<br>`tests/test_plan_w4_storage_errors.py` |
| W5 | `agent/adapter/feishu.py`<br>`agent/adapter/feishu_ws.py`<br>`agent/adapter/feishu_ws_observation.py`<br>`agent/adapter/ingress.py`<br>`agent/adapter/delivery.py`<br>`agent/adapter/manager.py`<br>`agent/delivery/service.py`<br>`agent/delivery/progress.py`<br>`agent/scale_downstream.py`<br>`agent/adapter/feishu_attachment.py`<br>`agent/capability/channel_message_tool.py`<br>`agent/capability/channel_message_target.py`<br>`agent/delivery/registry.py`<br>`agent/adapter/feishu_typing.py`<br>`agent/adapter/progress_draft.py`<br>`agent/session_lock/admission.py`<br>`tests/test_plan_w5_channel_lifecycle.py`<br>`tests/test_plan_w5_host_delivery.py`<br>`tests/test_plan_w5_topic_progress.py` |
| W6 | `cli/chat_parts/tui.py`<br>`cli/chat_parts/tui_preflight.py`<br>`agent/gateway_parts/request_errors.py`<br>`agent/gateway_parts/wake_ops_control.py`<br>`agent/assets/skill_adapter.py`<br>`agent/gateway_parts/loop_health.py`<br>`tests/test_tui_stateful.py`<br>`tests/test_plan_w6_error_projection.py`<br>`agent/delivery/execution_view.py`<br>`agent/adapter/feishu_progress_card.py`<br>`tests/test_plan_w6_execution_card_projection.py` |
| W7 | `agent/workflows/script_runner.py`<br>`agent/workflows/engine.py`<br>`agent/tooling/scripts_tool.py`<br>`agent/tooling/workflows_tool.py`<br>`agent/attempt/sandbox.py`<br>`agent/workflows/run_store.py`<br>`agent/assets/descriptor.py`<br>`agent/assets/script_store.py`<br>`agent/assets/workflow_store.py`<br>`agent/plugin_host/gateway_assets.py`<br>`agent/agent_core/self_map_bootstrap.py`<br>`agent/conversation/auxiliary_model_call.py`<br>`agent/tooling/shell.py`<br>`tests/test_plan_w7_workspace.py`<br>`tests/test_plan_w7_execution_receipts.py` |
| W8 | `agent/scheduler/tool.py`<br>`agent/scheduler/execution_policy.py`<br>`agent/scheduler/repository.py`<br>`agent/scheduler/service.py`<br>`agent/scheduler/execution.py`<br>`agent/scheduler/dispatch.py`<br>`agent/scheduler/control.py`<br>`agent/scheduler/creator_access.py`<br>`agent/scheduler/creator_migration.py`<br>`agent/gateway_parts/schedule_control.py`<br>`agent/scheduler/monitor_state.py`<br>`agent/scheduler/rules.py`<br>`tests/test_plan_w8_schedule_target.py`<br>`tests/test_plan_w8_definition_generation.py` |
| W9 | `agent/conversation/message_scan.py`<br>`agent/memory_store/retention_apply.py`<br>`agent/memory_store/retention_scan.py`<br>`tests/test_plan_w9_transcript_retention.py` |
| W10 | `agent/settings/config_io.py`<br>`agent/settings/parameter_changes.py`<br>`agent/settings/secret_ref.py`<br>`cli/feishu_cmd.py`<br>`tests/test_plan_w10_config_entries.py` |
| W11 | `agent/plugin_management.py`<br>`agent/plugin_enable_tool.py`<br>`agent/plugin_permissions/enable.py`<br>`agent/plugin_permissions/grants.py`<br>`agent/plugin_permissions/paths.py`<br>`agent/plugin_permissions/sandbox.py`<br>`agent/plugin_sandbox.py`<br>`tests/test_plan_w11_plugin_scope.py` |
| W12 | `agent/settings/config.py`<br>`config/agent_config.yaml`<br>`agent/settings/parameter_registry.py`<br>`agent/contracts/error_taxonomy.py`<br>`agent/runtime_errors.py`<br>`agent/adapter/protocol.py`<br>`agent/plugin_host/execution_policy.py`<br>`agent/workflows/models.py`<br>`agent/agent_core/runtime/loop_models.py`<br>`cli/models.py`<br>`agent/conversation/channels.py`<br>`agent/tooling/models.py`<br>`agent/path_access_policy.py`<br>`agent/core.py`<br>`agent/workflows/runtime_sdk.py`<br>`tests/test_plan_w12_public_interfaces.py` |

**集成状态（2026-10-31，验收基线 `plan/w0@7fa990672`）**：W1–W12 的当前已集成实现和新增回归文件存在；W0 四条组合验收六节点全通过，五份全局文档和当前集成批次的本地收口已完成。起点 `6af0a1437` 后，上游补入 `aac5e91b8`（W1/W4 兼容）和 `7fa990672`（W5/W6 卡片实际投递接线）；这些生产变更不是 W0 所写。

**分支边界**：实际祖先检查中，W1、W3–W12 分支尖端在本基线内。W2 已合入的快照为 `af8eab2e5`，但后续尖端 `288fa99e8` 不在本基线内，二者差异仅 `agent/user_space/owner_maintenance.py`；这项后补生产变更仍由集成者另线核对/集成，不计作本次已验内容，W0 不自行合并或修改。不能把当前批次完成写成全部分支最新尖端已合并。

**验收范围**：历史卡片等值失败保留为回归断言，上游接线后同一入口转绿；未跳过、未用测试补接。真实 Gateway/飞书/在线模型未验证，不运行真实服务。W0 只提交上述六个文件，规定静态门全绿后提交，不推送、不部署。测试命令与边界见 [TESTS](../TESTS.md)。

建议下一步：集成者另核 W2 后补尖端，并在最终选定的集成提交上运行完整分片集合与真实通道复核；不可并行写同一生产入口。

## 2026-10-20 strict snapshot 的零链接copyout（源码候选）

实际原生观察证明，原子发表期间stat可返回regular且nlink0的copyout；旧首次/读前/读后拒绝会把安全观察窗口当硬错。共享nofollow reader现在只废弃本轮，不接受零链接正文：首次regular0在open前丢弃；current0保原类型、多链接及A/B身份拒绝，准确原FD须同opened inode、regular0且mode/size/mtime稳定。已观察附着阶段四字段仍稳定；仅已脱链样本容unlink本身ctime变化。current1原路径、默认reader、最多三次、初始父链、预算及清理首因不变，无配置、依赖或领域分支。

notice_fix仅写新独立普通copy，notice_review只读独审；root单写集成树、Git、真实服务及发行，release_prepare并行准备下一代静态输入。原失败、包链及现场不改写，不执行新native stress。

## 2026-10-20 strict snapshot 的FD采样后发表窗口（源码候选）

release_prepare仅在独占普通源码副本实施通用nofollow一叶修复、两测试文件和必要文档；notice_review只读独审安全边界/精确patch，notice_fix等待冻结后准备发布输入。root单写F/Git、真实服务与包/部署；所有旧候选、B687失败和运行现场保留。定向组件不代后续真实验收，各新节点仍保双平台运行义务。

## 2026-10-20 native拒绝wire片（600独立S07副本）

600只在仓外S07普通副本改原issuer/session/client/short-operation四叶、新增wire测试及原diagnostic fake签名；515并行source snapshot，646独占机器及Home独审，根单写F/Git/真实服务。pure内存token只做本次dispatch归属，不授权限/不持久化。consumer未获实现授权，永久_active占槽方案不实施；本片冻结后只读核原C精确终态/代际核收。旧失败、真实现场不变。

## 2026-10-20 公开Agent构造Home顺序（600独立候选）

600仅在S07完整普通副本修改core两个原函数的目录创建顺序、新增定向测试与文档；515负责Mac native/sourceguard，646独占远端，根单写F/Git/真实服务。原Home/owner初始化不重复、同一home对象不变；原W和既有权限拒门不改。该组件不补签S07失败，也不对新源全仓/包/原生生命周期签绿。

## 2026-10-18 前端范围撤回

按用户明确要求，删除独立 `frontend/`、未接生产 Gateway 的 Python 只读仪表盘、两份前端计划及三份专属测试。TUI、CLI、飞书、Gateway API，以及 YAML/dataclass/parameter_registry 的配置权威和 owner/actor/凭据边界保持。后续前端结合用户已有方案，在多进程改造完成后另行讨论。

## 2026-10-17 F3统一集成与最终验收约束（根254）

已整合已发表责任与辅助流/原子暂存的严格区分、自然消失窗口、ready实际Agent固定管理回执，以及完整投影的原话备份重测；原Count0默认、owner/actor/凭据、完整角色历史及未知副作用边界保持。独立复核仅批准各准确切片，不授整体发行通过。正常进度/最终回答仍由模型依结构化事实生成。

213完整全仓为37,783普通通过、2失败、0错误，旧89条件skip、32xfail、5XPASS分别保留；两失败对应本次已独审的管理回执和压缩误拒，原失败不改绿。最终组合必须重新验收，555项双平台运行义务、原43源码专用及native/formal分别核真实阶段；通过数、准确commit、包与部署以最终同源发行回执为准。旧home不重投/重置/补封，网络安全只记录。

F5真实数量与文件操作正确，名称/用途漏答仍是模型遵循限制，不称真实任务全部通过；没有为该样例增加任务专用硬门。实现6.1-sol，Astra独立复核，根单点整合、真实服务与发行。

## 2026-10-17 F3统一源冻结与最终发行验收入口（根213）

F3生产改动已统一整合，根206固定组合728项普通通过、零失败/错误/跳过，五项严格门全0；207独立复核两C状态发表路径，209批准正式425项双OS运行义务。当前默认Count0及既有owner/actor/凭据边界保持，新增内部协调运行不由展示或JSON授予权限。最终通过数、准确commit、包字节与部署结论以同源发行的结构化验收回执为准，不从分片通过数推导整体完成；未通过最终全仓、包验与实际链路前不发布。

205新普通首请求及子代理实际完成：task与全部agent/attempt/tool规范终态、wake/入站/processing/P1/活动target空；原后台session为exited/0。观察器把原合法.launches目录当普通元数据文件导致ValueError，属于QA库存形状错误，原失败保留、不改产品迎合。根核原spec已删、只原规范0字节锁残留后，沿精确PID/出生身份targeted-stop正常收尾，C/W三身份false，原producer自然产生v2完整closure；零直接信号/强杀，无手工补封、重投、重置或把失败改绿。三代验收仍未通过，修正只读观察器后用独立新home另验。

旧111全仓失败及169/177/190/195失败仍留档；最终全仓将在此冻结源上单次完整运行，普通通过、原XPASS/xfail/skip分开记录，不加新豁免。最终两OS新包pyc须实际执行425个mandatory节点及原native/formal义务，原43source-only不扩。F5真实数量及文件操作正确，名称/用途漏答仍是模型遵循限制，不称真实任务全部通过。网络安全只记录；日常配置和旧失败home保持。实施6.1-sol，Astra独立复核，根单点服务/合并/发行。

## 2026-10-17 当前C状态发表锁序修复已合（根206，待最终验收）

207非作者按准确198正反重建204，独立同字节两原失败到364项普通通过；根逐一合入两生产函数、一运行测试及八文档，完整4918文件后像一致。正常C state发表与完整角色双读共原controller→lease，取消内部重启同序并在首取消写前核原canonical目标；原atomic写叶和取消→读→发表顺序保持。C/旧角色/P4完整raw、当前W五动态、186严格snapshot、194准入关闭、Count0和v2末封不变，closing/隔离/recheck停止仍可保存失败元数据。

195真实首请求的完整raw误隔离失败保留；当次两raw未捕获，不能推断具体字段变化。原精确targeted-stop已收起自有三身份，零直接信号/强杀；旧queued与无closure不重投、不重置、不补封。新15运行用例及194十正夹具158旧节点须最终两OS新包pyc实际call passed，43旧source-only不扩。下一步新home正常普通生命周期、最终全仓及严格gate、同源双平台包与本机部署均另验；当前尚未提交/推送/部署/发包。F5真实名称/用途漏答仍是模型遵循限制，网络安全只记录。

## 2026-10-17 普通准入关闭末门已合（根198，待最终验收）

200非作者按准确194正反重建、默认AST及原断言核验，旧版同字节两例失败到候选独立358项通过后，根按20路径准确合入。新责任只在原ordinary末发表持同一实际Root关闭门跨预留和路由；配额准备在门外，原终态、释放、恢复、takeover及后台入队不改。新16运行回归与10原正夹具登记变化须最终双平台包pyc实跑，43旧source-only不扩。

190第一次真实后台计时和回读已完成并有7条实际记录，但新的维护预约使正常关闭失败，原失败、occupied和无closure保留；不能把该轮算成正常重启通过。源代码上的停止后新准入窗口已修，接下来新home普通生命周期和最终全仓、同源双平台发行另验。停止前已admitted但无规范终态的占用仍按原合同incomplete，不补终态或旧closure，不声称解决所有忙态关闭。194中间混合输入与并行尺寸报告QA报错保留，最终固定源矩阵及静态门另记；网络安全只记录，F5真实名称/用途漏答仍为模型遵循限制。

## 2026-10-17 原子发表读取竞争修复已合（根191，待最终验收）

188非作者独立复核准确186两生产路径：原同字节交错反例1失败到212项通过，默认读写/锁及31原定义AST保持；根按10路径准确合入，保留全部当前心跳、角色关闭与审批修复。角色快照只在原strict目录和同一父FD内有限重读已证安全的原子叶替换；硬链接、目录变化、权限和清理失败继续拒绝，新31项须两OS新包pyc实跑。

177真实首请求的nofollow窗口隔离失败保留：没有重投、重置或补封；原精确目标正常stop-request收起自有三进程，零直接信号/强杀/P1。169旧隔离失败、168根QA驱动失败与167系统解释器缓存误用均保留，不能计通过。接下来以新的规范完整导出进行普通业务三代正常生命周期及最终全仓、同源双平台发行；这些尚待验收。F5名称/用途漏答仍是模型遵循限制，不称全部通过。网络安全只记录；根单点整合与真实服务，实施6.1-sol、Astra独立复核。

## 2026-10-17 当前工作进程心跳误隔离修复已合（根179，待最终验收）

178非作者以准确172重建，原合法心跳交错同字节反例1失败到170通过、默认ready内联AST等价后，根准确合入两生产、一运行测试与七文档路径。当前W只经原完整schema及同一P4身份匹配区分五项原心跳投影；C state、旧代角色、完整registry、名字集合及其它身份字段仍严格，原健康/准入/租约门不变。新增23项运行回归必须在最终双平台新包pyc实际执行，不能归source-only。

根168组合4185项：4181普通通过、1原XPASS、2原skip、1 QA驱动失败；失败是驱动缺少main保护导致spawn在测试前创建既存PHASES文件，175标准pytest入口同字节原节点单次1通过，产品锁和测试未改，原失败留档。真实169首条请求仍记执行前隔离失败，未重投；原精确身份正常stop-request收起三进程，零强杀/P1，原v2关闭范围仍空，不补封。随后只读元数据诊断误用系统解释器产生的源导出附加缓存另记QA问题；后继验收仅新规范文件完整导出和项目Python3.12-B，不清旧现场充通过。旧111、129、152及169失败均保留。

最终全仓、修复后的普通业务/正常关闭重启、双平台发行和本机部署仍另验，当前不能称完成或已发布。F5真实能力名称/用途漏答仍是已记录模型遵循限制，未增加提示词专项硬门；网络安全只记录。根独占生产整合和真实服务，6.1-sol实施、Astra独立复核。

## 2026-10-17 生命周期与审批回执修复已统一合入（根162，待最终验收）

156独立复核限定批准127+136+154准确组合；根以三十路径hunk合入当前候选，生产和测试后像逐项一致，共4914规范文件。三个共享文档只追加准确前缀，保留128前台/后台输入适用范围、134路径索引内存、135输入身份错误分类及146其余回归修复。正常关闭沿原角色历史v2、完整责任账与当次物理事实；固定写叶只登记本次已核回执完整raw增量，不能刷新原权限或角色基线。原本机插话对账、ready实际Agent审批回执沿原合法入口恢复，冷C未就绪、假Agent、错owner、来源不符和普通未知状态跃迁继续拒绝。

旧111全仓失败、129原拒绝反例和152原对账失败记录保留，不追补旧93/117角色证明。组件和独立复核不等于最终全仓、真实关闭重启或双平台发行通过；尚未提交、部署、打包。F5真实复测已正确读写和回答能力数量，但名称/用途仍漏答，属于模型遵循缺口，不能写成全部通过。下一步由根执行准确冻结源的组合、全仓、正常三代业务及同源双平台验收；实施用6.1-sol，关键独立复核可用Astra，真实服务单一负责人。网络安全只记录，旧受拒探针不重跑。

## 2026-10-17 余项回归已合根146

142非作者批准128最后十路径，根逐项前像/后像合入，未重复前九路径；十二文件136通过/2原skip，输入4907字节与模式保持。根继续独占F与共享文档/真实服务；136仍在独立127基线修生命周期，145由Astra只读复核旧已完成控制的原作用域接缝，144仅准备最终源绑定的普通三代真实验收，不启动服务。实现继续6.1-sol，评审按用户授权用Astra；旧D24/P6不重跑，网络安全只记录。

## 2026-10-17 全仓回归与生命周期后继分工

根单写F、集成/严格gate/真实服务/最终main和双平台发行。128独立源收口全仓原90项中除性能和错误码之外的回归，已冻结五fixture与前台输入适用范围两个patch，不再改对应九路径。134性能窄修经137非作者复核后已准确合根；根135三输入错误分类另由141独立复核。136从准确127副本按132限定设计修生命周期，只碰原七路径及获批固定writer接缝，不写F或日常配置。Astra承担关键架构/独立复核，实施继续6.1-sol high。旧D24/P6受拒探针不重跑、不搬迁，网络安全只记录。

## 2026-10-17 F3 最终写入闭包已整合（待统一验收）

USER/SOUL沿原人格库、配额、版本CAS和恢复顺序，仅C本地写叶消费当前原source.perform；默认False原调用形状与120项默认AST保持。105独立复核发现的两个FD清理出口会盖掉失源错误，108已修且109独立1409项、原同字节两反例及112无源码origin夹具通过；固定close只尝试一次，必要FD释放不授予补偿写入。三个原调用方同bool透传，不保存source或增加异常状态。

最后接通原冷C记忆候选dispatcher：与原factory共用同一command对象，七动作共用原真人seal、source、完整raw CAS和回执；原ExitStack覆盖耐久completed和单次事件发布，退出后才归还同holder借用和global scope。103独立158项及真实HTTP寿命/未知/重放复核通过；Count0、原父未知收口、跨owner和群actor权限不变。冷search/remember、候选确认与人格写叶现已在候选树接齐，不再以旧not-ready回执充数。

固定后台启动入口同时已恢复并支持同包.py/.pyc。当前仍未提交、部署或发包；最终focused、全仓、严格gate、双平台同源包及真实任务结果另记，不能从切片数字外推。公开启动仍保持默认Count0，正count沿原内部验收入口，未新增用户配置或扩大网络/权限。详见[冷记忆闭包](design/COORDINATOR_CLIENT_MEMORY_CLOSURE.md)与[人格IO合同](design/PERSONA_COORDINATOR_IO.md)。

## 2026-10-17 当前91/92收口分工

根单写F与全局文档/集成/真实验收/最终main及发行。77原作者`f3_memory_c_protocol`在准确77冻结副本独占Persona91六原模块、共享builder和C assembler一个策略参数；81作者只在自身副本做候选接口并复用77已冻helper。Astra `f3_bg_frozen_review`已冻结89批准J3，现独立只读87审批只读busy窄修并输出92。用户明确允许Astra做评审，实现继续6.1-sol；不得触碰日常服务或重跑历史受拒D24/P6。

## 2026-10-17 冷记忆C2与holder借用修复已合候选

根83按精确前像合61组件及76修复：server唯一有界owner holder、原source固定client模式、严格访问snapshot成功后清理。Astra74实证的构造发布/借用登记竞态，由原condition内先预留borrower、同finally归还解决；Astra82独立339项与5项退出边界通过，旧同字节反例1红转1绿。原默认Count0、recent、管理写源不变；holder不保存请求/source/actor，不代其它用户flush。J3装配及候选管理尚未全部接通，search/remember当前仍旧未就绪回执，不宣称F3完成。

根80将J1/J2合当前工作树后403项通过（0F/E/skip、7.542秒，完整输入不变）。1839原组合中的一次审批SQLite锁竞争仍保留定位记录；此处不称最终组合或发布已验收。

## 2026-10-17 冷记忆J2写叶已合候选

Astra78独立311项、原调用方反例1项及额外3项通过后，根80精确合四生产hunk：VectorStore成功后发布、TextVectorCache原乐观增量与诊断、lesson正文→routing/HOT→demote原partial保持；原Promotion唯一ValueError catch在C分支先透传实际来源类。默认138函数AST已独核。实例仅保存IO策略，不持请求/来源。J3和候选管理、人格写叶尚未全部闭合，未提交/部署/打包，不能称端到端已完成。详见[投影写叶合同](design/MEMORY_J2_PROJECTION_WRITE_PORTS.md)。

## 2026-10-17 冷记忆J1六写叶已合候选

Astra72独立189项与两项实际SQLite回滚边界通过后，根78按精确前像合候选/quota/policy锁、原候选/operations单次raw写及原账本脱敏六路径；没有重套67或覆盖其它网关变更。默认136函数AST已独核，C只保IO策略bool并消费原当前scope。扫描/序列化/embedding仍在Root外，formal→index→mark→condense与原partial保持，完整raw CAS和O(N)本地事务不称恒短。后继J2、JSONL/builder和HTTP仍待闭合，不能据切片绿称整项可用。详见[写叶合同](design/MEMORY_J1_WRITE_PORTS.md)。

根70组合1839项中1838通过、1项审批并发SQLite锁竞争失败，已保留原账和测试结果，正在定位，尚未提交、发布或部署。C2另有独立复核发现的holder借用预留竞态，修复另片进行。

## 2026-10-17 冷C存储60已合候选（非完整记忆链）

Astra66在项目Python3.12独立292项及2项事务边界通过后，根69按精确前像合七生产路径、三测试；J0一次replace分支已含在60，不能重复覆盖其锁出生/append提取。C实例仅保存coordinator_io策略，复用原global scope当次source.perform，连接零等待、原body→SQL/FTS/event→commit及必要FD清理保持；FTS全行/状态/正文代次CAS在DELETE前，完整本地事务O(N)，不称恒定短门。默认106原函数AST已独核兼容。LedgerRedaction完整擦账及其它未改mixins仍需后继闭合，不因连接出生已有门就声称所有SQL安全。

先前A43+67根组合1290唯一项通过（0F/E/skip、279.349秒）；本次追加60的统一组合结果另记。C2/C3-J候选/quota/formal/vector与冷memory candidates仍未全部就绪，未提交、部署或发包。详细合同见[LocalStore协调IO](design/LOCAL_STORE_COORDINATOR_IO.md)。

## 2026-10-17 冷C规则管理A43已合候选，记忆链仍待闭合

A43经过Astra63独立189项及额外5项边界通过，按函数hunk合当前F，保D33/C1与当前main功能；本地、普通飞书与群规则查看/预览/准确nonce确认、重放、显式管理员target分别沿原actor/target P2。领域原执行拒绝/运输未结不再被消费未知回执洗成completed；普通IO partial仍保原事实。原事件在completed耐久后由当前server单发。旧红保留，根组合仍待本次实跑，不代最终发行。

原LocalControlCoordinatorUnavailable及OwnerManagementIngressUnavailable仅将类定义搬到common/owner_write_errors.py，Gateway公开导入保持同class；原AST/基类/构造/错误属性不变，不增加slot/码/授权。__module__自然变化已记录，3个fresh进程导入顺序通过。底层领域可依赖common真实类型传播，禁止反向依赖Gateway或按异常文字判定。记忆C2/C3仍由独占副本实施，尚未就绪、未发布/部署。详见[冷C合同](design/COORDINATOR_COLD_REQUEST_PUMP.md)。

## 2026-10-17 第26轮后分工

根单点整合F并持最终服务/发布责任，BG04与冷C POST X03已组合，分别150/72普通通过。`f1_sqlite_merge`独占新32审批生命周期副本，按Astra D31原11路径上限修正pure清理欠账与业务正常收口，不写恢复/数据库旁路；`cli_worker_entry_review`已冻BG06窄G0，等待Astra复核统一queue与pending后继方案；`f3_bg_frozen_review`用Astra只读审06及后继计划；`f3_low_coupling_independent_review`已冻冷管理/记忆设计24，当前仅只读审根14–16实际接口/领域层/线程native出处。作者freeze与原红保持，跨片共享路径根逐函数叠加，不能将切片批准当发行批准。

## 2026-10-17 当前第19轮之后的文件分工

根独占集成树、文档、恢复链审计和最终验收/发行；根组合19已1693普通通过/4既有xfail。`f1_sqlite_merge`只在仓外冻结副本实施D30B，范围含已批准runtime_mixin原catch，不能顺手改恢复；`cli_worker_entry_review`只在source13副本实施BG B1/B2，G0另立最小原锁计划，不将普通输入改成新队列；`f3_low_coupling_independent_review`现负责source18副本冷C控制POST，获批execution_target原可选try/deadline入口。共享改动根逐函数叠加，作者不写正式树或真实服务。Astra可承担精确冻结版本的关键复核，实现仍用6.1-sol。

## 2026-10-17 当前 F3 文件分工

当前修复分工追加：`f1_snapshot_merge` 只在4804文件冻结副本实施active输入锁忙、原by_turn定位与同回合封口；`f1_sqlite_merge` 只在准确D27前置副本接原私卡批准/拒绝回传及原等待线程消费。根仍单点集成F、持有真实服务和发行责任。`cli_worker_entry_review` 只读审查冷C通用控制与BG消费缺口，不能把设计报告当已实现。用户已明确允许评审/复核使用Astra；实现继续6.1-sol high以上。native10两普通身份官网模型文件读写与实际执行重叠已独核，不代活动输入、审批、后台或接管验收。

此前组件阶段：根独占活动集成树、根文档、原启动诊断/collector 小修、逐片精确集成和真实验收；实现不写正式 main 或原脏 checkout。`f1_snapshot_merge` 独占仓外 HTTP 当前工作片、原 receipt/v3 codec 与前台文本安全点；`f1_sqlite_merge` 独占模型卡与首次模型元数据 producer；`cli_worker_entry_review` 完成原组件独立复验后独占 BG 三文件定位投影。共享文件先冻结准确前置再顺序叠加。

真实独占飞书账号可用于最终验收，但当前 Count2 仅空载已验；凭据、普通/群权限与已有 main 功能不得用组件数字外推。原自动审核阻断的测试轮保留，不重试原探针，不移地替代。

## 2026-10-16 F3 实施与 F5 独立复测

F3在准确已发布main `b4f5fbac` 的独立集成树 `merge-f3-combined-20261016` 推进，原脏开发目录和正式main保留。所有子代理使用用户指定6.1-sol high及以上。

- 根负责全局文档/错误合同、恢复报告、真实控制producer、工具片独立复验、最终集成/gate/远端/部署与真实验收；现另接Skill学习原FIFO/短写消费者。
- `f1_sqlite_merge` 独占运行链C/prepare/归属/claim、CLI与worker构造、request_execution/worker及后台来源/Curator/child/orphan主调用。现行main前沿逐函数适配，不整文件覆盖。
- `f1_snapshot_merge` 独占仓外W入口、状态、ready、dispatch/control泵、poller与drain九模块；原Thread句柄先归组合根再start，ACK异常不能丢清理责任。原有界调用已冻结并独立复核，当前不再混写。
- `f2_provider_merge` 已完成工具三路径冻结与root恢复/有界出处独立复核；现独占conversation/runtime.py、background_execution.py和background_claim.py必要真实callback/未结出口，不修改主作者request_execution。
- 每片记录准确X和冻结前置SHA、原红/新绿、非作者结论；共享文件仅在冻结边界按严格前像串行收片。出现实际拒绝时保留未知和原责任，不造fake scope、补权限或删测试。

F5真实任务及113项投影修复分别留证；旧完全漏答未重现，先后顺序和Skill说明仍非全通过。Count0默认及F2进程内限额不变；完整C/W、双owner/同owner单写、控制/后台/停止接管与物理终态另验。网络安全只记录，旧P6拒绝不借本轮重试。

2026-10-16 六项统一交付：根单点负责 canonical main、最终 gate、远端与生产服务；F1/F2/F4/F5/F6/F7 作者候选组合后统一冻结，旧 main CI 基线单独提交但不单独更新用户安装。测试修复按文件独占，生产无关夹具不降低权限；发行线只做仓外同源离线工件。F3 当前只读准备并后置，网络安全只记录。

## 2026-10-16 七块功能分批集成

用户已授权按 F1→F2→F4→F5→F6→F7→F3 推进；沿 main 的现行合同逐项合并，保留更优实现并补齐当前新增能力。普通实现与非作者复核用 6.1-sol high/xhigh，Astra 仅用于必要设计复核。网络安全差异只记录，F3 默认 Count0。

- 根独占 main 集成树、共享配置与全局文档、性能基线、F1-b/d/e 适配、组合严格 gate、main 推送、服务部署与发行。
- F1 快照线独占独立 `merge-f1-snapshots-20261016` 工作树的 context_bundle、tool_manifest、对应保留清理和直接测试；不移植 F3 写端口。
- F1 SQLite 线独占独立 `merge-f1-sqlite-20261016` 工作树的 SQLite scope/lease/schema、原数据库工厂及请求作用域和直接测试；配置差异交根，不修改后台廉价检查语义。
- F2 线独占独立 `merge-f2-provider-20261016` 工作树的 provider lease/可信 owner、backend 真实传输与模型等待事件和直接测试；配置差异交根，不变更 TLS/网络策略和 F3。

各线固定来源 072f929bd、目标基线 0457b0198，不提交、不推送、不操作真实服务；完成后提供完整路径差异与 HANDOFF_TEMPLATE 格式交接。根按功能顺序移植，F2 可先并行实现但在 F1 冻结后组合验收。全局 main 未提交评估文档保留，原开发目录保持原样。

2026-10-15 飞书原生图片：准确集成树281263885上建立`codex/feishu-native-images`，沿本任务已有共享树逐文件独占，全部子代理6.1-sol high。入站线独占adapter下载/准备/原ingress永久错误及直接测试；后台线独占HostMessageContext、原SessionTask/TaskLink输入恢复、IR媒体表达、自动委派与子孙授权及直接测试；模型线独占原模型卡/档案公开投影与直接测试。根独占图片解码校验、配置/依赖/全局文档、组合验收；各线不自行提交、部署或新开真实平台连接，冻结后统一非作者审阅。实施以[图片合同](design/FEISHU_NATIVE_IMAGES.md)为准。

2026-10-15 群公共凭据：继续准确main集成树逐文件独占，子代理为6.1-sol high。群线独占task_credential_groups及矩阵；发现线独占原request_credentials工具及发现测试；根独占原存储/表单/HTTP/配置/全局文档与最终gate。非作者独立只读审阅，发行线仅仓外同源工件。源码冻结后统一验收；唯一生产配置/服务/部署由根串行操作。

2026-10-15 凭据持续使用切片：根独占TTL/schema/tool、capability默认配置与全局文档/集成/发布；credential_live_preflight独占原HTTP/verification与test_task_credential_http_failures及模块交接；linux_group_release独占原调度/后台需用户处理通知及新回归，保持单outbox和原actor/topic；live_route_attribution只读参考/独立复核。子代理全部6.1-sol high；本轮不读生产凭据，不接新平台，不增加机器人连接。

2026-10-15 输入事件补验切片：根独占真实平台、服务与全局文档；credential_live_preflight 独占原输入唤醒/安全工具回执/薄表达和定向测试；live_route_attribution 只读独立复核；linux_group_release 只做仓外发行 runner 与 Linux 包准备。源码从 `.7` 的 `4f6aa346` 开始；新输入修复门、工件和真实重验未完成，不复用旧成功记录。

2026-10-15 `.7` 源码最终严格门通过：65 focused收集1497项，1492通过、4项既有runtime_guidance xfail、1项目标8420占用跳过；Ruff、doc-sync、strict code-size、导入边界、diff、clean-package、离线lock全部通过。独立来源复核59项通过，原两红及 `.6` 真实queued失败保留。`.6` 真实145秒命令在120秒已由同消息API与前台客户端同时证实更新，最终退出0；姓名展示通过。`.7` 精确双端工件、旧计划恢复与新计划创建/投递/删除后静默尚待验，不外推全仓CI或租户云文档写入。

2026-10-15 自动委派监控来源修复（实施中）：`.6` 真实单prompt已由子代理创建监控且正确显示群创建者姓名；但job保存委派work、计划线程保存原聊天，原严格来源门因此让事件run持续queued。根用原/schedule暂停，queued原run正常cancelled归档，未直接改账；停止入口不受阻。`.7` 在原创建点复用ExecutionOrigin规范来源，并仅在原未claim/未start/context未冻结的CAS里为可证同源旧run记录显式来源迁移；历史job与task/request审计不覆盖，错误owner/actor/topic仍拒绝。详见[调度执行策略](docs/design/SCHEDULER_EXECUTION_POLICIES.md)。新版统一gate、双端包和真实恢复/新建/投递/取消尚待验。

2026-10-15 `.6` 最终源码严格门：61 focused收集1396项，1391通过、4项既有runtime_guidance xfail、1项8420端口已占用跳过；Ruff、doc-sync、strict code-size、导入边界、diff、clean-package及离线lock全部通过。旧15夹具红与未暂存handoff的packaging阻断均保留，不覆盖为成功。长命令完整运输probe及服务端同消息读取证实编辑已发生，客户端旧视图切会话后恢复；不据此添加产品补丁。双端发行与 `.6` 真实自动派工订阅/姓名尚待验，线上旧全仓Test不作为通过来源。

2026-10-15 `.6` 分工冻结：姓名线独占 provider facts、group context、原 identity index 三生产文件及直接测试；IM 委派线独占 im_delegation 与直接测试、模块交接；非作者只读复核。根负责全局文档、严格 gate、main 推送与唯一生产实例/UI；发行线单点 shared freeze 后 Mac/Linux 独占并行。`.5` 真实委派失败保留，不能以工具可见测试冒充 `.6` 真实后台订阅已成。

2026-10-15 `.5` 源码冻结：input与topic两线已停写，独立只读复核未见可证P1/P2；根统一55 focused收集1255项，1250通过/4既有xfail/1端口占用跳过及全部严格门通过。共享freeze由发行线单点，Mac/Linux按平台独占并行；生产配置/服务/UI和原应用恢复由根独占。真实自然表达、订阅正例及取消未验，不计作通过。

2026-10-15 真实补验第三轮：输入线独占completion/input_tool_boundary及直接测试/原凭据文档，复用公开执行事实，不改native全局布局；话题线独占原protocol/群授权/context/channels/Delivery registry/Feishu与model_profile_service，保留完整actor/topic仅投影运输地址。发行线只写新`.5`仓外工件与离线输入；根独占真实双账号、配置/服务、全局文档与最终main。

2026-10-15 真实补验第二轮：凭据线独占原 input_tool_boundary、tool_loop自然表达、runtime收尾及其7份测试，冻结后非作者独立618通过/4既有xfail。引用线独占 Feishu 引用/manager、Gateway引用入参、scheduler event_source/rules/tool，随后获准沿原 TaskLink/SessionTask 增加受保护根输入引用，主子孙只核原根谱系，不放模型attrs。根独占真实双账号、配置/服务/发行与全局文档，引用线不得改凭据线冻结文件；模型配置与凭据测试仅使用合成值。

2026-10-15 首次 Gateway 凭据入口修复：沿根准确 main 集成树逐文件独占。凭据线负责原 tool_approval_scope、凭据/授权工具、获根批准的 OAuth status 小切片及直接测试；非作者只读核验 typed writer、基础队列来源、owner/thread/当前 attempt、停止与输入回调。作者及非作者独立同命令 343 项通过，不重复累计。该线另获授权独占本期七份全局文档最小同步；根独占真实 UI、私密配置、最终严格 gate、提交、部署与发行。无 writer 的独立 HTTP 审批回调不猜队列，真实租户凭据提交/取消/Wake 仍待验。文件和交接见 [IM_CREDENTIAL_LIVE_ENTRY_HANDOFF](tasks/IM_CREDENTIAL_LIVE_ENTRY_HANDOFF.md)。

2026-10-14 真实飞书连接追加：根独占应用鉴权、真实客户端、连接/部署/打包和全局文档；6.1-sol high运输线独占WS、依赖、日志与其回归，健康线独占FeishuAdapter/registry/health及旧密码fixture，发行准备线只写任务工件。源码冻结后根串行focused/strict，不让tracked-file测试与并行写入竞争。目标运行外网仅open.feishu.cn:443和msg-frontier.feishu.cn:443，既有服务不以同应用第二连接替代；真实身份、原卡回执与owner状态共同验收。

2026-10-14 全22项实施：根集成树 `main-release-gate-fix-20261012` 从56617f7a8起。首批storage/form/group三个独立worktree仅交patch，根整合交叉文件并统一gate/main提交。后续独占线为监控S01–05、云与后台S06–08、Skill S09–16，根负责工具S17–20及总集成；全部子代理6.1-sol，开发线不推送、不部署，不读生产凭据。每线保留原权威，完成按原交接模板写证据，真实飞书租户不在当前环境中。

2026-10-14 R01–R09 实施分工：用户授权九项全部实施、严格验收后合 main/推送/本机更新/发行，子代理统一 `gpt-6.1-sol`。沿本任务已附属 `codex/im-entry-update-assessment` 同线共享工作树逐文件独占；根负责统一配置、凭据 R04、脱敏 R09、总文档、集成测试与发布。进度线随后独占 R03 云保护与写后核对，并独立做 R04/R09 安全矩阵；模型线随后独占 R05 查询事实与 canonical prompt；进度线独占 liveness、progress_draft、进度投递重试、状态最近进度及相关测试；模型线独占模型卡片/控制回调、model_profile_service 和私人卡路由，改 R04 共享接口先协调；监控线独占 schedule 控制/仓库/工具/投递迁移及相关取消/路由适配。所有线不提交、不推送、不碰真实服务；新增配置/根台账/文件树/TESTS 由根合并。交接使用原模板，分别记录到 `docs/tasks/IM_R01_R02_HANDOFF.md`、`IM_R06_HANDOFF.md`、`IM_R07_R08_HANDOFF.md`，根统一审阅、验权与发包。

2026-10-14 此前同线分工（历史阶段）：显式 `gpt-6.1-sol` 三个子代理分别独占审批/卡片/host期限、发现目录及本人OAuth、持久输入/凭据/取消；根独占配置统一源、受控CLI/云接线、文档、综合验证和发布。对应交接为 `IM_UNATTENDED_APPROVAL_HANDOFF.md`、`IM_SELF_DISCOVERY_HANDOFF.md`、`IM_PERSISTENT_INPUT_HANDOFF.md`。

2026-10-15 群治理追加（`.20261015.1` 验证发行后）：继续使用准确 main 集成树，6.1-sol high 按文件独占共享工作树。授权线独占 `user_space/group_authorization*`、人工群授权服务、原设置最终写门及 `scheduler/control.py`；机器人线独占 adapter 观察与 provider facts、原 scheduler event_source/schema/store/run/投递接线；根独占配置、命令目录/解析/分发、HTTP 路由、`scheduler/tool.py`、`gateway_parts/schedule_control.py`、全局文档及最终验收发行。非作者只读审查 owner/actor、撤销竞争、取消与资源上限，不另造授权权威、队列或 WS 连接。真实飞书新增 scope 未获授权时不代开，以明确能力缺口记录，不以模拟测试冒充真实租户验收。

# Workstreams

这份文档定义并行开发工作台。

目标不是“多人同时乱改”，而是让多条开发线各自有清楚边界、独立目录、独立分支、独立交接记录，最后由主线统一集成。

## 核心规则

- 主工作区只做集成、验收和提交。
- 每条开发线使用一个独立 `git worktree`。
- 每条开发线只碰自己的职责范围；跨边界要先写进 handoff，不直接顺手改。
- 每条开发线完成后必须写交接说明，格式参考 `HANDOFF_TEMPLATE.md`。
- 并行线默认不直接合并、不直接推 main；由主线统一检查和收口。

默认 worktree 根目录：

```bash
../my-agent-worktrees
```

也可以用环境变量覆盖：

```bash
export MY_AGENT_WORKTREE_ROOT=/Users/example/my_agent/my-agent-worktrees
```

## 常用命令

创建一条开发线：

```bash
scripts/workstream_create.sh memory
scripts/workstream_create.sh framework-runtime
scripts/workstream_create.sh tools-boundary
scripts/workstream_create.sh live-lab-test
```

查看所有主仓库和 worktree 状态：

```bash
scripts/workstream_status.sh
```

打开某条线的可见终端：

```bash
scripts/open_workstream.sh memory
scripts/open_workstream.sh framework-runtime
scripts/open_workstream.sh tools-boundary
```

打开后直接执行一条命令：

```bash
scripts/open_workstream.sh memory "git status --short && python3 agent_py_agent/tests/run_tests.py"
```

## 预置开发线

| 名称 | 分支 | 默认目录 | 主要职责 | 不应该碰 |
| --- | --- | --- | --- | --- |
| `memory` | `workstream/memory` | `../my-agent-worktrees/memory` | 记忆、自学习草稿、LocalStore compact/rebuild/backup、检索体验 | gateway 进程控制、工具执行权限、runner 调度 |
| `framework-runtime` | `workstream/framework-runtime` | `../my-agent-worktrees/framework-runtime` | gateway scheduler、daemon、subagent dispatch、runner 并发和恢复 | 记忆语义、工具安全策略、UI 文档之外的测试台 |
| `tools-boundary` | `workstream/tools-boundary` | `../my-agent-worktrees/tools-boundary` | tools allowlist、写边界、权限、安全默认、输入/模型输出校验 | LocalStore schema、大规模 gateway 调度 |
| `live-lab-test` | `workstream/live-lab-test` | `../my-agent-worktrees/live-lab-test` | Live Lab、真实任务套件、长任务/问题任务回归、测试文档 | 核心业务逻辑，除非为了暴露测试入口 |

## 单条线的启动提示词

给并行 会话运行时/AI 时，可以直接复制下面的结构：

```text
你现在负责 workstream: <name>。
请先读 AGENTS.md、WORKSTREAMS.md、HANDOFF_TEMPLATE.md，以及本线相关源码。
只修改本线职责范围内的文件；发现跨线问题，写入 handoff 的“需要主线协调”。
不要提交，不要 push，不要合并 main。
完成后运行本线测试，填写 handoff，并告诉主线改了哪些文件、测试结果和剩余风险。
```

## 交接要求

每条线完成后，至少写清楚：

- 本线目标是什么。
- 实际改了什么。
- 改了哪些文件。
- 跑了哪些测试，结果是什么。
- 哪些地方需要主线合并时特别看。
- 哪些问题先记录，不在本线解决。

交接模板见 `HANDOFF_TEMPLATE.md`。

## 主线集成流程

1. 主线确认当前工作区干净，或者明确知道哪些改动属于当前集成批次。
2. 查看并行线状态：

```bash
scripts/workstream_status.sh
```

3. 逐条阅读 handoff 和 diff：

```bash
git -C ../my-agent-worktrees/memory diff main...HEAD
```

4. 按风险从小到大集成。
5. 每合并一条线，跑对应测试和 `git diff --check`。
6. 最后跑 Live Lab smoke，真实收口时再跑 `--suite real --real-llm`。

## 边界升级规则

如果某条线必须改另一条线的文件：

- 小改动：写在 handoff 里，主线集成时重点复查。
- 中等改动：先停下来，拆成新的 workstream 或交给对应线。
- 大改动：回到主线讨论，先更新本文件，再动代码。

## 当前能力包内化协作（2026-09-25）

跨开发线继续使用独立分支／工作树；能力包线在 `codex/capability-internalization`。
同一线内工具子代理共享该 checkout，以[当前 Goal](tasks/CAPABILITY_INTERNALIZATION_GOAL.md)的逐文件独占清单协作，
不同时写同一文件或提交；主代理统一组合和交接。该约定不允许覆盖其它线未提交内容。
能力包与自动总结个人 Skill 分线：前者由 Codex 负责，后者由 Claude 负责；交叉接口先明确归属。
main 集成、推送、部署和默认 Gateway 重启由集成方单独操作；真实验收使用独立数据及一个测试 Gateway，多个 TUI 共用。

## 当前 IM 群任务修复协作（2026-10-13）

本轮是一条修复线，使用已附属的 `codex/im-entry-update-assessment` 工作树；其它开发线的脏目录不参与集成。
同线子代理按下表独占文件，主代理统一审阅、验证、提交和打包；跨模块接口先协调，禁止同时修改同一文件。

| 负责人 | 独占范围 | 交接 |
| --- | --- | --- |
| 群任务主体子代理 | shared host actor、scheduler/tool 与 execution_policy、request_execution 的宿主主体冻结、child 创建/继承、IM 审批及相关测试 | [IM_SCHEDULER_ACTOR_HANDOFF](tasks/IM_SCHEDULER_ACTOR_HANDOFF.md) |
| 飞书入口子代理 | feishu/WS/mentions/typing/base/protocol、manager 的入站与 reaction、feishu_quoted_media 和 cli/adapter 引用附件接线、相关测试及模块文档 | [FEISHU_INGRESS_REPAIR_HANDOFF](tasks/FEISHU_INGRESS_REPAIR_HANDOFF.md)、[群引用附件](design/FEISHU_QUOTED_MEDIA.md) |
| 后台回执子代理 | background_execution/background_delivery/background_im_progress、收口/自然回复与必要调用来源、common 完整 JSON 解码和相关测试 | [BACKGROUND_PUBLIC_RECEIPT_HANDOFF](tasks/BACKGROUND_PUBLIC_RECEIPT_HANDOFF.md) |
| 主代理 | 错误分类、配置同步（quoted flag 的 config/YAML/normalize 及其配置测试）、根台账/文档导航、综合验收与发行 | 统一收口 |

沿原 owner、入站、调用和投递账本修复，不另造队列。只用隔离合成资料和独立测试安装；不读取生产聊天正文，不改现场监控或默认服务。
子代理完成后可以交换做非作者审计，但只报告问题，修复仍由原文件负责人执行。

群附件追加由飞书入口原负责人实施，另两位只读审查准确引用、owner/当前 actor、权限失败、开关/控制命令及冻结重投。仅验证本次明确的父消息资源，不建立群历史缓存，不借父发送者的管理员身份，不绕过飞书应用权限。`.8` 已通过发行验收但未交付，追加后 `.9` 重新按准确源码构建；主代理独占 main 推送和测试安装生命周期。

## 2026-10-13 本期安全追加

复用当前已附 worktree，由根串行集成；三条并行线按文件互斥，未创建新分支或新权限权威。根负责 G1/G2b 退场、原路由门、错误分类/文档/最终 gate 与发布；环境线负责准确 SecretRef 名上界和原子进程接线；运输线负责原认证 HTTP、日志及 Delivery 不可变附件；会话线负责原 Session 目标归属、攻击矩阵及独立复核。任一新生产失败保留证据，不能越过失败 gate 推 main。

交接：[安全设计](design/IM_SECURITY_AUDIT_20261013.md)、[会话/调度安全](tasks/IM_TASK_SCHEDULER_SECURITY_HANDOFF.md)、[停机模型来源](tasks/MODEL_SHUTDOWN_PROVENANCE_HANDOFF.md)。

## 2026-10-14 手动引用各类资料

根独占原引用证明、manager下载接线、配置、根文档、test_feishu_quoted_inputs/text/media和发布。内容线独占新增feishu_quoted_content及测试；成员线独占新增feishu_quoted_members及测试。两线冻结后由非作者交换审查，根统一focused/strict/native gate与main推送；无同时写同一文件。引用来源只作外部资料；无真实租户外发、生产监控修改或第二owner/状态权威。交接入口为[引用消息合同](design/FEISHU_QUOTED_MEDIA.md)和同包测试清单。

## 2026-10-16 F6/F7 正式组合独占

F1 SQLite 线独占 merge-f6-f7-combined-20261016 树，在准确 R2 候选上按 F6→P2→typed fixture→F7 组合及同步相关文档。全部 R2 工作文件预先冻结 SHA；生产仅 F6 与已批准 P2 范围，F5 compact self_map/F4 learning_source 按函数保留。根独占 R2/M/B、全仓与正式发布；本线不带 F3、不提交、不部署，只交相对 R2 的精确补丁与 before/after。只用显式临时 home 的 pytest，不操作真实模型/外网/日常服务。

## 2026-10-17 F3 startup 接收

根已顺序接收 startup 94d93f75 的四个源/测试/设计文件，按独立 238+8 复验和逐文件 SHA 核对；两份 gateway 文档仅追加作者 delta，未覆盖其他片。D1 私卡 665 项作者完成、独立复验中；D2 与 queued/cursor 分函数在隔离冻结输入推进，active W 仍方案阶段。根统一处理共享 HTTP/docs 及最终实际验收。

## 2026-10-17 F3 私卡21顺序合入

D0/D1 作者665、独立665+8完成后，根按20条精确源/测试SHA合入；http_service仅手工合并private例外与已有history/memory例外及对应注释，其余鉴权顺序不变。gateway/subagent文档按节追加。D2在独立X+47+21上继续，不能以现目录或卡签名获得业务权限。

### 2026-10-17 根组合后续

根137文件2,251普通通过（D26前），D26按函数合入并保memory/history集合，随后29文件组合运行；D27由cli_worker_entry_review在准确冻结副本独立复核，f1_sqlite_merge仅在D28新副本实现原W control receipt规范私卡决定。f1_snapshot_merge冻结active输入后再提BG/终态原消费者方案。F5真实03已结束，工具/Skill概要计数和任务先后顺序准确，所有测试进程正常关、日常配置保持；59普通独立复核已完成。共享文件继续根顺序合入，评审可按授权用Astra，网络安全受限旧探针不重试。

### 2026-10-17 独立审查后继续

Astra active01独立通过原指定回归但实际合法资源交错request_changes，f1_snapshot_merge在准确4804 source10新副本按8文件方案修复by_turn/门外重试/live封口；不触及原P3/ports授权。f1_sqlite_merge按Astra核过的D28 v3十路径实施原等待线程审批/同receipt/固定锁序，Count0真实HTTP原403保留。cli_worker_entry_review只读核重试/终态设计后复核native10事实。根已完成68文件组合及两个真实native Worker官网模型任务，测试服务已停；主候选仍不发布，根顺序合入，静态复核可并行。
## 2026-10-19 最终组合补验

根单点持有集成树、真实服务、Git与发行。603锁测试隔离、607 TUI活动指示、611角色快照、617接单表达事实各有独立普通副本复核；616安装包夹具及619 Linux测试环境另核，不放宽普通用户权限。620只准备原运行义务的追加与收集，不绑定未完成的最终源码或通过结果。所有子代理使用6.1-sol，旧失败与真实现场保留；本期同源focused、严格门、全仓、双平台包及真实链路须分别记录。

### 2026-10-19 控制回执闭合与最终发布

633 三个生产叶与新功能回归经600独立普通副本复核后，由根顺序合入；原测试字节、权限、provider 外发门不改。根独占 Git、真实飞书、本机服务和安装包，子代理仅做隔离候选与只读／fake复核。上一准确源的全仓38,783普通通过、5原XPASS、32原xfail、89原skip，零F/E；该结果不替新补丁同源验收。最终focused覆盖本次原消费者、全部原source-only文件及近期集成测试，全仓覆盖387文件清单及其余原测试；运行义务只从6856追加39为6895，包完整文件915，原42源码专用、158夹具、native16/9及formal3分类保持。


## 2026-10-20 监护当前配置与Count0来源预核后继

监护启动不再只读缓存Agent数量：沿原load_config/runtime环境解析当前选定YAML，首末核原字节，要求当前N等缓存/本次Observed N、configured_home_root与实际spawn的MY_AGENT_HOME一致、原owner运行路径解析所得Gateway根等同本监护路径。显式变更N/home/root必须先重新解析正确监护对象；不把新raw摘要当旧C启动历史，也不修改用户配置。

正N冷start若没有P4但已有state，只复用原S2 `_validate_stop`与strict单进程来源双读作负向预核：准确支持版Count0正常stop才允许继续原公开CLI启动尝试，缺stop或混MP拒绝。父supervisor不造controller/lease/variant，不检查并宣称Count0完整quiet已通过；真实旧PID死亡、native/SQL责任双读、digest、持原锁capture和首次publisher CAS仍由子C唯一原S2入口完成。已有MP仍严格完整P6关闭，未知/源漂移不补封、不重放。

本片只追加8个配置/来源运行节点与必要2旧正常节点；原65不重复执行。原49组件测试只在新后继显式补YAML/home_paths/规范Gateway根装配，全部业务assert/decorator保持；原冻件与独审失败证据不改。旧helper同最终新测试的N/home/root反例和支持版preflight正例形成窄红绿，不等于真实迁移或发行通过。


## 2026-10-20 600 独立监护恢复候选

- 状态：仓外普通副本实现与小集合验证，待非作者审核及根整合后 1.4 实机小核；不改 F/Git 或其它测试机。
- 范围：原 supervisor 健康/首次 start/整代 restart 接线、只读 P4/P6 helper、精确 stop birth 运输；依赖已批准死 W P6 窄片。
- 边界：不改 515 服务角色身份冻件、不写旧失败封存、不做同 C 换 slot、不绕 R01；Count0/S2/S3、监护单例与预算分别负责。
- 后续：根合准确 patch 后在 1.4 同源新隔离 home 单次 W 故障→旧代完整关闭→新 C/W 观察；未知或未结清必须拒绝恢复。


## 646监护CLI实际Agent运输（2026-10-20，独立候选）

唯一生产写域cli/supervisor.py，修复status/start-all健康读的原Agent运输；不改600整代恢复/systemd/共享F。候选与增量冻结在仓外，根精确集成；可由其它agent只读窄审，服务由根独占。


## 2026-10-20 正count终态保留原生命周期身份（600候选）

`_record_gateway_service_termination` 在 Count0 与正 N 两种拓扑都从本次原 `GatewayRunContext` 写入 `process_identity`、`started_at`，覆盖 details 中同名值；Count0 仍显式 `worker_count=0`，正 N 仍由原 lease publisher 写同代次和数量。无 context 的原调用不变，不从旧 state/P4 推断身份，不修改 schema、权限或关闭门。

1.4 source-s02 一次 W0 故障后，原完整 P6 已关闭且旧 S/C/W 全死，但监护冷启动因终态 state 缺 identity 拒绝，整代恢复仍为失败。组件准确复现 writer→P6→cold capture 的拒绝；本候选只修写者，不放宽完整 P4/P6、全责任来源或 UNKNOWN。真实恢复须根合入准确新源后在新 case 唯一故障验收，不能回填旧失败，也不宣称模型、图片或发行通过。


## 2026-10-20 W末心跳的关闭阶段与退出原因（600候选）

`run_worker` 只在原正常体首次 `pump.close()`、原 finally 再次 pump/control 关闭、native client 关闭和信号恢复全部成功后，发表 `loop_health=stopped` 并返回0；`reason` 保留原 `not_ready`/`drained`/`stopped` 等运行退出原因。原两次 close 不去重，不吞 finally 异常；启动早拒仍原 return2。末心跳是本 W 设施生命周期事实，不是完整 P6、native 整树、责任排空或物理死亡证明。

P6 仍要求原精确内核退出与完整全域证据，正常0不得把 not_ready/drained 当 stopped 别名；pump/native 任意关闭失败不得发布 stopped。C终态发布时间、http_port、超时、P4/P6 reader及 UNKNOWN 均不改。本片不混原 cleanup 失败诊断字段，C-only 内部首拒未保存仍是已知诊断缺口。

1.4 S03 唯一故障的旧代完整关闭、新代51.23秒ready是实证；最终新代正常stop的 closure=null/drain_incomplete 与全部物理消失并存，仍整体验收失败。末W0 not_ready与原零返回路径机制可复现，但内部首拒未保存，不把组件结果补签 S03 或称唯一现场原因已证。下一次先准确新源/新case单纯正常stop，全closure通过后才另作唯一故障。


## 2026-10-20 后台公平调度夹具显式停机协议（600）

`test_background_main_wake_recall` 两个阻塞车道公平性用例继续使用原事件刺激、1秒启动等待、5秒释放等待与全部原断言。它们通过 `object.__new__` 绕过真实构造器，现显式建立并绑定真实 `BackgroundShutdown`；三个调度器替身提供原公开 `runtime.agent` 协议，`subagents=None`明确仅线程编排、没有已发表RuntimeDB/claim。生产不加None fallback，不伪造执行身份/持久账，不改变并发、停止或时间预算。

精确S04原两节点本地2F，首异常tick提交缺_shutdown_control，finally shutdown重复同缺字段；尚不能拿本地trace替代原Linux full未完的longrepr，但此夹具缺口已独立复现。原shutdown片39旧消费者只选本文件真实constructor的并发正例，没有这两个手工构造夹具；窄覆盖不等于全文件兼容已验。本次补相关整个23节点为定向验证，原full四机仍用S04继续，任何后来通过均独立新test-only源/证据，不覆盖原红。

## 2026-10-20 后台审批测试装配窄修（515）

515只在独立s04副本补后台审批原测试的新claim绑定，保存真实acquire结果并复用已有canonical执行绑定helper；生产文件零变化，原assert/request/缓存键/2秒预算保持。原四机full运行不改输入/环境，原1F与候选定向结果分别保留；根仅逐hunk叠加测试和文档，不覆盖600的wake夹具或本期后续元数据。


## 2026-10-20 canonical orphan 发现测试配置装配（600）

原 canonical orphan 发现测试在 runtime.db 分支沿原 owner 配置解析进入 dataclasses.replace；旧 SimpleNamespace 不满足原 AgentConfig 合同，尚未到 orphan 业务断言即 TypeError。测试仅用 dataclasses.replace(base.config, memory_curator_enabled=False, enable_self_learning=False) 继承原 fixture 的真实配置、home 与路径，同时保持原两个关闭开关及全部业务断言。生产 resolver、owner 来源、P3/P5、工作库与权限均不改。

原准确单节点红保留，后继只核该节点与同文件必要 C 无 owner Agent 构造、原 child P3/P5 及取消／换代拒绝；组件结果不代 Linux full、真实角色或最终发行。三个 worker 文件本机首节点通过，不据此推定 Linux 约31个失败同因；仍等原 trace。根负责 hunk 集成与真实服务，外部候选不改 F 或四机。

## 2026-10-20 Gateway配置夹具窄修（515）

515在仓外准确s04副本只补host_guard和unsafe_auth两个原测试文件的真实YAML前置，不mock frozen_gateway_arguments、不回退旧private Namespace、不改生产或原安全断言。coldmodel原Linux失败仍待trace，本片不动；原四机full输入不变。根集成测试精确hunk与文档追加，避免覆盖600的其它fixture或根元数据变更。

## 2026-10-20 相邻G1/PID旧CLI夹具补齐（515）

515只在仓外s04副本补local_trust与pid_record_identity两个测试的真实YAML前置，start仍使用原gateway_paths，cold seam仅restart，不引入旁路或改生产。原G1/身份全部负链与预算保持，六原节点先红后绿；四机full输入不变，根仅逐测试hunk和文档追加合并，避免覆盖其它已审夹具。

## 2026-10-20 时钟测试夹具恢复与跨时区前置

策展最后写门的时间交错在内层 monkeypatch.context 内调用原 operation，退出立即恢复该层时钟，随后外围冻结时钟恢复真实进程时钟；不再由较外层 fixture teardown 把冻结时间重新装回。新增同原调用及 teardown 后的 time.time 身份回归。原整分片审批等待被此测试污染而卡住；准确原单节点本身通过但全局时钟未恢复的证据保留。审批生产循环、期限、权限与终态不改。

候选 only 的安静策展夹具按 UTC 创建当天状态，直接发现查询也显式使用同一 UTC；避免本机日界与 UTC 日界不同而误触日终资格。原真实本地日界与 DST 参数化不变。原 Linux 中断不得改成自然全量通过；后继只覆盖未执行节点与相关回归，并分别记录原失败和新源结果。


## 2026-10-20 规范Home创建权限与只读W消费（600候选）

C/默认初始化与只读W沿同一资源合同：新缺失受管目录以0700逐级创建，文本种子以O_EXCL/0600只建缺失、不覆盖已有普通内容。显式`canonical_root`只用于规范Home子目录，复用原POSIX no-follow目录FD和portable逐级校验；common默认私有目录锚点/既有符号链接语义保持。文本种子从同一已开parent FD创建叶，链接、特殊文件与多硬链接拒绝，竞争FileExists不回退打开。portable沿原no-follow预检，不能声称具备POSIX的父链替换竞态强度。

内置Skill完整镜像会删除重建`shared/builtin`，因此删除前后根与目标父目录都须同样rooted私有创建；copytree/copy2仍保原源资源权限，不靠末尾chmod修补。既有0775不自动迁移、不chmod，W的权限/属主/完整父链/资源/来源门继续拒绝；既有普通0755与自定义种子保持原内容和权限。用户显式Home根仍由原解析器选择，不改变全局umask、不chmod用户workspace，不扩W共享写权。

原S04/Linux umask0002探针证明C新目录0775、七个必读文本0664导致W `resource_permissions`；SQLite0644/JSON0600不属该首拒。另纯tmp反例证明受管templates链接在W之前已向外新增五个种子，故本片显式rooted预先拒绝，不能把W事后拒绝当作零副作用。组件及原full失败分别留存；此候选不代签Linux全仓、真实模型或最终发行，也不宣称所有其它C写路径竞态已完成加固。

## 2026-10-20 唤醒停机顺序测试的真实停止控制

`test_wake_attempt_wiring`的停机顺序夹具仍用原两池替身与原`mark,pool,pool`断言；只为绕过构造函数的supervisor装配并绑定真实`BackgroundShutdown`，保持正式初始化合同。原Linux缺字段失败留档，生产停止与等待预算不改；该原节点另作定向验证。


## 2026-10-20 委派运行测试的真实后台身份装配（600）

`test_im_delegation_runtime.runtime_fixture`在原core binder之前装配正式`_BackgroundRunControl`，由core决定并保存准确身份；原晋升/claim acquire后，在该task的原transition guard及短`bind_claim_execution`词法窗调用control原publisher，将同一身份发表到该准确claim。不从当前DB猜attempt，不写runtime_authority JSON、不mock scope。其它未持本fixture真实control的原helper caller不补猜身份；未晋升首片不借有效claim。

plain test helper仅用`monkeypatch.setattr(monkeypatch, 'undo', named_cleanup)`管理本测试control寿命：先finish，finally原公开undo；嵌套两control及finish抛错仍全部清理并恢复原undo。它是测试装配，不是生产hook、autouse桥或新执行器。原所有测试函数完整AST/业务断言及decorator保持；只有helper中acquire断言等价拆为保留返回值的赋值+原非空判据，另加强原publisher返回True校验。

原Linux19委派+11单speaker的UNKNOWN首因是缺已发布claim authority，原scope正确拒绝；本机S04原首node准确同红保留。后继精准34普通P（原30、未晋升媒体→晋升两节点、嵌套清理两节点），零F/E/skip，生产零改。未改预算、权限、投递、UNKNOWN或真实服务，不把原full结果回填通过。

## 2026-10-20 快照权限位不依赖时间戳精度

Linux原叶观察已确认同inode权限0664变0640时，size、mtime_ns、ctime_ns可能全部相同；原只比较三个字段会漏检。显式snapshot的同inode稳定核验增加st_mode，变化仍为原NoFollowPathError硬拒，不进入原子替换重读。默认read、角色/P4/P6、名字集合和其它来源门不变，不增加重试、sleep或放宽危险权限。

原Linux两个ctime参数失败与透明stat诊断分别保留；新合同用相同时间戳覆盖权限收紧与放宽，两准确反例在修复前失败。原真实chmod六参数、原子替换及no-follow负链随同文件复核。此片修的是客观元数据观察，不把测试改成等待更久或重复赌绿。


## 2026-10-20 原full余下输入/拒绝诊断夹具的正式API装配（515）

本片仅测试装配：两个coordinator拒绝诊断fake按真实ctor补`_standalone_migration=None`与`_standalone_origin=None`，不改变原quarantine/日志/异常断言。OAuth与凭据fake LLM的真实agent.run片从已领取的准确claim进入原`bind_claim_execution`和`_run_background_model_attempt`，由该适配器的正式`_BackgroundRunControl`接core原身份并经原publisher发表；不猜DB/current、不写authority JSON、不改原RunParams业务内容或权限。输入等待仍只允许一次申请、一次零工具表达和一个归档配对。

定时删除测试的输入登记前，显式RunParams补同scheduler root的`run_id`，保原`expires_at=time.time()+300`、原legacy无core-attempt单次作用域及原子孙/其它树取消范围。生产、scope门、等待预算和所有原断言/decorator均不变。四类代表原S04准确4F；六个原失败节点6P，另五个原权限/已结束claim/ready回放边界5P，分轮记录，不冒充整四文件/full或真实任务通过。原Linux失败保留。

建议下一步：根仅hunk叠加四测试及本文档追加，下一同源必要回归覆盖既有节点；真实功能仍先用隔离源码验收，跑通后才统一严格gate与最终发行构建，不以打包作为调试前置。


## 2026-10-20 监护runtime/CLI装配层次（600仓外候选）

- 生产域：仅 `agent/gateway_parts/supervisor.py` 与 `cli/supervisor.py`；唯一CLI构造真实Agent，runtime显式消费同Agent/Paths。原 `supervisor_generation.py`、配置读门、P4/P6及Popen收尾字节不变。
- 测试域：四个旧fixture/API传参迁移、一个新增11节点文件；保原全部断言/装饰器，不加导入白名单、facade或任意callback。
- 准确当前F普通快照首末4918文件相等后独立开发；F、四机full、包和真实服务未动。原checker1F与初轮测试夹具10F留档，最终31P+必要旧fixture2P；待根按准确patch合入后另作S06回归桥接，不能给S04/S05旧源补签。
- 建议下一步：非作者核明确必传API与原门AST后由根hunk合并；可和原远机full取证并行，不启动额外真实服务。


## 2026-10-20 cross-day scenario临时HTTP配置夹具（515）

`test_scenario_gateway_cross_day_resume_uses_real_gateway_process`仍经真实CLI gateway start/ask/stop与原memory-resume事实恢复，原一次prompt、30秒预算及全部恢复断言不变。正式local ask已统一认证HTTP，原echo输入显式gateway_port=0禁止监听，导致请求在发送前拒绝；测试现仅在该场景为临时YAML选择一个可用的127.0.0.1合法端口，原scenario config generator照常运输它。其它echo场景helper默认仍0，不把CLI换成文件队列/旁路client、不改权限或恢复合同。原准确node1F→候选1ordinaryP，原stop0/piddead失败现场保留；无新节点。

同轮scheduler_user_action_notice原20失败先保留：真实预检已经发表claim身份，但通知复核重建缺control/attempt的RunParams，被当前scope正确拒绝，已有纯fake结构证据；这是待裁生产身份接缝，不通过改fixture或mock freshness伪绿，本片未改该测试/生产。

建议下一步：根先hunk合本测试及文档追加；通知生产原因另按正式claim/control生命周期裁最窄修复，保持权限、no-auto通知、原失败与预算。源码功能先验收，统一最终gate后才发行构建。


## 2026-10-20 宿主通知阶段单写候选

515 仅在仓外独立当前主线快照实施通知阶段身份接线，600 只读独审；F、远机、真实 home 与原失败证据不改。两原宿主执行调用共用原 binder/prompt/settle；precheck、NO、通知与冻结重投只在明确 typed 义务时进入同一热阶段。根按精确补丁合并，文档并发追加逐 hunk 保留；真实源码功能通过后再统一总 gate/包验收。候选定向结果不表示全仓、实际、包或发行通过。


## 2026-10-20 公开监护首启设施窄片

515在独立S06规范副本只改cli/supervisor.py的公开start准备叶；根单点合并与真实服务、646唯一远机操作。原配置/身份拒绝先行，既有未知记录不准备目录或spawn。候选定向通过后仅精确delta合并，原S06失败保持，不整树覆盖F或真实home。

本入口在原配置/身份预核之后、目录准备之前拒绝service路径的`..`组件，提示使用无上级跳转的规范绝对服务目录；不静默resolve或改common normalize。filesystem anchor仅为原可信配置路径的no-follow准备起点，不认证owner、不新增路径权限；普通绝对override保留，链接拒绝，不修改其它启动入口。

## 2026-10-20 515 generation 稳定名称片

515 只在 S07 独立普通副本修改 published-source 名称读取与必要回归/文档；600 的 native 明确拒绝 wire、Home 顺序片和根实际服务独立。新增 20 普通义务，候选两完整文件 112P；只按精确 patch 整合，保原失败与运行账，不把组件结果当实际生命周期或发行通过。


## 2026-10-20 600 首次 native 拒绝出口候选

600 仅在准确 S09 规范普通副本组合原 first/fullclaim、原 locked FAILED/P3 和 W 词法核收；515 非作者窄审，根唯一整合/真实服务，646唯一远机。无 guidance 全树扫描、新账、恢复 source、未准入 pending 或 P6 豁免。生产与原 wire/旧测试断言不交叉改；所有失败和本片范围限制随冻件保留。

建议下一步：独立核同 T/C/lease、原 fullclaim/P3 和输入 pending 分责后，根仅 hunk 合入准确源，再新 case 原生验收；不补旧现场，不并发改同叶。


## 2026-10-20 600首拒pin增量后继

原564d冻结及515 request_changes/同owner1F不改；600仅独立普通副本修改原source guard与必要helper，515只审新增6与原关键2，不重复99。根唯一合并/服务，646唯一远机；release输入草案暂停，未改F/Q或实际home。

建议下一步：515核完整lease对象/原worker来源及精确红绿后，根只合准确guard和测试/文档增量，再新源实测；旧681及未准入pending不补签。


## 2026-10-20 native诊断测试fake协议迁移（600）

600仅在独立S10普通副本补两原native诊断fake的rejection_origin显式keyword签名及TESTS记录。根负责F精确合入，646独占四机与真实角色；本片不碰生产、旧失败、Q、远机或服务，原断言及参数刺激全保。


## 2026-10-20 私卡宿主失败安全诊断（600）

600仅在独立S10普通副本改private_interaction_service的原503安全诊断与新增fake安全回归；根独占F/683同卡真实操作，646独占远机。本片不读输入、不改H/配置/活C、不补submit或Wake，不代表现场cause已定位。

## 2026-10-20 MP完成通知515独立片

根单写F/真实683，515仅独立S10普通副本实现ProcessSession原完成源接线；约五生产路径，不触native/role publication并行片。C只读规范记录，W同原claim/短T内才事务发布原Wake。冻结精确patch后由根/646限域审，原失败现场不改；真实功能先验收，最后再总gate与一次发行构建。

## 2026-10-20 本轮停止开发并交接

用户要求新会话继续；原根已停止继续实现，生产基础为S11，最后回复槽草稿冻结为DRAFT_NOT_APPROVED，不能直接合。原684隔离C/W/adapter/HTTP与两TTY全部正常退出，日常部署保持。新会话先读仓外 `my-agent-seven-feature-integration-20261016/HANDOFF_F3_20261020.md`，接normal与required共同投递收口，再独审/最后增量/真实一次401，最后严格门、main与一次发行；不重开七块合并、不复跑已有160/1297或24–48小时长跑。新根独占服务/集成/发布，6.1-sol可并行实现与独审，不继续派本轮旧子代理。

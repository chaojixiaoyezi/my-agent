## 2026-11-21 X 高并发集成候选

- 普通业务、控制、线程通知和维护按原身份进入各自的有界执行路径。挂起让出物理执行槽，原请求、线程、尝试、领取代次和期限继续约束恢复；过期操作由原回执和终态路径查询。
- 终态收尾意图保存已确认的效果，遇到中断后沿同一请求恢复。状态和列表来自有界读取或已提交投影，读取错误明确报告，权限和撤权沿原 owner 复核。资产提示读取由提交后目录供给。
- 每 owner 和全局待领数量、字节有独立上限，首次持久接案前预约。待派发索引可重建，领取资格与原请求文件一致。请求续租复用原进程心跳。
- 终态归档读者兼容平铺与 UTC 月段。部署开关仅改变下一维护拍的新写入，升级参与读取的 Gateway 后再启用。回执定位重建暂存只按已确认废弃的范围清理。
- 单进程与正多进程运行各验入口及退出。可选分布式队列、入口、投递及额度使用自己的领取代次和确认记录。对比列见[验收台账](../../../TESTS.md#2026-11-21-x-高并发集成验收)，本地候选尚无生产切换结论。

## 2026-10-29 存储治理 R2：回执副本分段、读写栅栏与有界维护（源码候选，未生产部署）

本节记录当前 R2 修复候选及尚未闭合的边界，不是生产发布或整席验收回执。配额恢复使用 16 owner LRU 与持久字典序续点，已补交替及清缓存恢复回归；排序准备也逐项受时间/枚举额度限制。准确组合版本和验证结果见根目录 `TESTS.md`，不把组件测试外推生产。

- **Gateway 终态副本分段归档**：`gateway_parts/owner_retention.py::seal_gateway_receipts_slice` 在原请求转换锁内检查规范终态、不可变请求指纹、投影完成标记、完成时间及未结投递等保护事实，排除 inbox/processing 中的请求。按目录项、时间、字节预算收集准确原文，发布私有不可变 JSONL 段、manifest，再由 SQLite 索引发布相对路径/偏移/长度/摘要定位。索引是定位投影，不取代原终态合同；错误保留 `complete=False` 与可能已有副作用的事实，不写成空成功。
- **默认只存副本，不删除原件**：普通 owner 维护显式传 `remove_loose=False`，状态保留 `deletion_enabled=False`、`reader_cutover_required=True`。辅助归档函数自身的默认参数不等于生产维护删除许可；显式删除支路另有同一请求锁内的原文及索引读回复核。仅 `read_json_file_report` 的热文件缺失分支和 `lookup_gateway_receipt_bytes` 等读口接了封存回读，依赖文件存在性、目录枚举及其它直接读取者的全量切换尚未完成，不能宣称可删除全部松散事实源。
- **JSON header 安全读与代际拒写**：`gateway_parts/io.py::_read_json_dict_unlocked_report` 在原写事务内用 no-follow/nonblocking 打开，先以 FD 确认普通文件，再按最多 1 MiB 读取，并复核读前、读后及当前路径版本。特殊文件、超限和读取中变化不能当作缺失覆盖。原写口在 updater 前及提交前核 `schema_generation`，更高代际拒绝；非阻塞取锁失败仍分类为竞争，不绕过锁、不假报写入成功。这是写前 header 保护，不代表所有 JSON 读口都已经具备同一安全合同。
- **多 owner 有界维护**：原 `cli/gateway_loops.py::_GatewayOwnerMaintenanceController` 保留启动保护、安全恢复独立执行、基础 owner 加 scoped owner 分页及停止/退避机制，不为维护创建冷 Agent。每个 owner 的原 `maintenance.json` 承接存储类别游标、下一类别、完成回执、未接线类别及错误；预算耗尽只延期，未完整覆盖不能记为全完成。分页与每 owner 切片不是全体 owner 已完成的证明，也不承诺整拍严格墙钟上界。
- **配额对账与未完成写域**：`owner_quota.py::reconcile_owner_quota_slice` 是原 owner 锁内的有界元数据对账口，账本记录观察计数、预留、revision、dirty 与来源游标。展示缓存不参与准入；后台观察不证明所有写者已纳入配额事务。进程重启、跨 owner 轮换、结构变化和在途预留的正确恢复属于 R2 修复/复核范围，未以本节宣称全部完成。跨域 writer 尚未全部接入，不能把账本 clean 或扫描完成外推为封闭写域、全系统精确配额。
- **C/W 明确延期**：`owner_maintenance_transition.py` 仍沿原 claim 的逐写门、策略指纹和 `maintenance.json` 完整字节 CAS；存储归档/配额适配在 `coordinator=True` 时报告 `coordinator_adapter_protocol_required`，不旁路 T→原 state 锁→领域锁，不把长扫描塞进短提交窗口。法律保留、来源损坏及未接线类别继续保留，不据 partial 自动建立第二执行队列。

结构、读口与状态所有权见 [04-structure](04-structure.md)。生产 Gateway、正多进程 C/W 存储适配、真实多 owner 长期推进、跨平台和跨域 writer 全覆盖均未由本节验证；本轮未生产部署。
## 2026-10-29 e905-sol-13 R2：默认会话布局冷转收口（分支候选，未部署）

SimpleAgent将owner的compact根注入会话存储，Compact提交再显式传递同根。冷转不再假设会话库和compact同级；先核真实边界与阈值，再验证冷副本及carried metadata。达到阈值但副本缺失/无效只留下结构化维护pending，已提交摘要不回滚。新增真实默认布局与故障回归、窗口外工具重复来源以及独立任务pin测试；验证口径与局限见[TESTS](../../../TESTS.md)R2小节。

当前文档树没有单独的`docs/modules/conversation/`，会话提交接线随本Gateway模块记录，不为此次路径修复新增空模块。Gateway选择器force两种口径的注释现已明确，业务断言不变；未声称线上链路或原百万规模目标已验收。

## 2026-10-29 e905-sol-13：Gateway 压缩来源与主历史种子选择规则对齐（分支已实现，待集成）

- `gateway_parts/request_context.py::_load_gateway_compact_context` 将 `selector_factory` 统一收敛到 `history_projection.history_row_selected`，使自动预检与延迟压缩（`defer_compact=True`）排除后台审计、非聊天记录及当前请求中段行，与 `_gateway_history_source` 主种子逐 ID 对齐，消除 `COMPACT_SOURCE_CHANGED`；显式 `force=True` 强制压缩继续保留同请求内已完成检查点并由 `_without_current_request_suffix` 剥离未提交尾部用户输入。
## 2026-10-29 e905 sol-14 Round 1：观察兼容与通知状态（本地部分交付）

- 历史 v1 空 home 在规范 owner 回验及原生格式校验后只读兼容；跨 owner、现代格式缺 home 及多链接继续拒绝。新启动在任何副作用前拒绝不完整 home。
- 通知信封分离 snapshot_ok/binding_state/failure_kind；面板按完整 scope 保存可信帧和瞬态次数，旧代/换线程不发表，第三次瞬态提示去重且不续期；硬拒绝清帧，冷 owner 无 root 不再返回成功空绑定。
- 规范存储终态 TTL 沿原维护入口，TUI 不隐式维护或删除。生产历史 34 条保留，指定只读投影成功。真实 TTY 与生产加载效果未验证。
- 正 MP 运输来源 R1 尚未补齐；真实 publisher 的硬链接 EPERM 阻止业务红绿验证，新增用例不代表修复完成。指定组合的十个完成事件失败已在真正基线复现，整单未全绿、不可签收为全部完成。准确结果见 [TESTS](../../../TESTS.md)。

## 2026-10-29 e905 sol-14：唤醒与重启修复（本地候选，未部署）

- 默认单用户准入及缺省回退统一 50；WebSocket 同名多值头不再通过 Mapping.items 触发异常。
- CPU 优化限展示缓存和有界等待：保留 1ms lane 公平让出、1/5 秒通知发现、reset 代次和终态尾流，不做跨请求 notices TTL。
- 新恢复分支辨认 pending-in-processing 运输半态，原锁内比完整快照和指纹，禁止覆盖 pending/terminal；不重算预算，正 MP 仍要求原恢复来源。
- 前台插话仅在真实目标完全缺失时使用已提交请求 ID，已有 request/task 目标优先，等待准入不允许覆盖它，claim 仍由宿主复核；安全自举不把调用者源码 cwd 带入子进程。生产 CPU 与真实发布解释器启动未验证。

## 2026-10-28 Wave 9 A1 Round 2：单向远端推送（本地候选，未部署）

- `gateway_parts/remote_push_service.py` 承接唯一 `POST /remote-agent/push`。独立push Token仅允许目标owner的事件入队，时间窗/HMAC、跨进程nonce及持久业务幂等先于原Gateway输入T→C提交；回执不含消息正文，`run_id`仅指排队请求，不证明模型执行完成。其他路由不接受push Token作为读取或控制身份。
- `remote_agent_push` 仅投递到宿主加密配置的节点，不接受模型明文Token；Round 2在原操作账记录前统一清洗错误结果的所有文本和嵌套字段，别名与显式URL均遵守本次冻结禁网及当前owner权限。DNS同时检查原IPv6和IPv4投影，重定向即使同URL也不得产生第二次连接；线程hash加入 `new_thread:` / `reuse_key:` 防止同标签混线。
- 本机真实HTTP、原执行器/操作账、来源禁学和队列去重的证据及准确测试结果见 [TESTS](../../../TESTS.md) 本轮小节；结构见 [04-structure](04-structure.md)。未验证另一台主机、生产TLS/代理、真实模型完成或正多进程C/W生命周期，不把源码候选写成生产验收。

## 2026-10-28 Wave 9 A2 Round 3 v2：调试合同与真实执行夹具（源码候选）

四项修复：三处夹具用stderr+真实runner透传计数替代只读Owner写marker；调试新旧DTO键并存；条件/脚本别名及审批/通知受同一副作用门；两种包摘要字符串坏格式/冲突/不匹配统一领域HTTP400。通知显式许可沿原通知账/outbox，审批不自批，不写正式run/摘要；正式DAG未扩权。定向两文件94项通过，完整五门及平台局限见根TESTS.md，合同见[通用Host底座](../../design/GENERIC_HOST_SUBSTRATE.md)。未修改生产沙箱、外层Seatbelt判断、部署或外部服务。

## 2026-10-28 Wave 9 A2 Round 2：Host底座返工（源码候选）

TOTP种子在pending/active均为每Owner认证密文；默认debug不执行脚本/HTTP/工具/子流/外部模型，显式True仍无正式账本。Host已接通布尔schema、完整输入/分支DTO和固定mock fallback，上传摘要不匹配统一 `PACKAGE_SHA256_MISMATCH`。真实回环HTTP与原认证/工作流/Host合同共537项当前源码回归通过；准确分组、红绿证据及未验入口见根 `TESTS.md`。未部署，不外推生产IdP、live LLM或外部适配通过。

## 2026-10-28 Wave 9 B3 Round 4：详情取数不阻塞reset（源码候选）

父页内存提交并解锁后才读取选中子代理详情；详情自身在根锁内采样代次/选择/游标，锁外取数、同锁围栏提交。本地审批预取也移出提交回调；在途reset或改选的旧详情不回填，父页过期时不再请求子页。专项110例通过，准确命令及限制见 [TESTS](../../../TESTS.md) R4小节。未部署，真实网络/键盘及完整并发导航未验证。

## 2026-10-28 Wave 9 B3 Round 3：轮询原子起点（源码候选）

Gateway 与本地轮询在原 reset 锁内同时采样代次、消息游标和过程流位置，整页取数在锁外，提交继续沿同锁代次校验；防止旧游标配上新代次而越过 `/new`。已补双路径事件握手回归并翻译三处指定注释，准确验证及限制见 [TESTS](../../../TESTS.md) 的 R3 小节。未部署，不代表真实键盘或网络链路已验收。

## 2026-10-28 Wave 9 B3 Round 2：原地新会话与事件级多线通知（源码候选）

- Direct TUI 的 `/new` 成功后同时清空显示、游标和原 worker 内存历史；先解析现有绑定，不以 Agent 启动目录覆盖用户选定目录，并在继任事务内复核 owner/home。在途 Gateway 与本地文件通知页按单调 reset 代次提交，旧页不再恢复旧消息或游标。
- ThreadStore 按准确 `(channel, account/actor, chat)` 保存独立后继映射；旧单通道字段继续兼容。双向发表后标记后继已发表，Web 删除空闲归档前任不会令后继隐身；发表标记未完成时不允许删除锚点。
- Host v2 的通知更新使用原 issuer 认证的请求上下文，不依赖模型 run，也不修改 Agent 的共享运行参数。真正的本机管理员仅管理自己仓库；普通用户继续经过原 creator 与群能力门。`update_delivery` 的非通知字段在写前按专用错误码拒绝，版本 CAS 保留。
- 原 job outbox 按 `run_id:event_key -> target_key` 保存独立通知欠账，同一 run 的不同事件互不吞掉，同事件重试沿原 sender 补账。已外发主通道保留原回执，次目标独立投递；不新增执行身份、调度队列或业务重跑。
- `follow_latest_channel_session` 默认开启；关闭时保留原绑定线程。支持 `primary_only`、`dual_deliver`、`fallback_on_failure`、`severity_routed`，分别限定主线、全线、按序成功即停、结构化等级过滤；主线已发而历史失败只补该线，全部等级目标被过滤时按内部留档结算。专项102例通过；验证命令与尚未验证边界见根目录 [TESTS](../../../TESTS.md) 的 R2 小节。未推送、未部署；不代表实网 IM、真实浏览器或键盘链路已经验收。

## 2026-10-28 Wave 9 B4 Round 3：降级校准与解析入口对齐（本地候选）

修复c17真实链路探针发现的接受/预检口径漂移：native与共享恢复接受局部投影后，复用同次冻结校准重锚定本轮内存观测；不改全局回退、canonical、pin、失败压力基线或持久校准。共享恢复只认统一软错分类器，直接标记PARSE_FAILED的JSONDecodeError不再被第二道ValueError门误拒。真实计量和生成预检到fake后端覆盖两入口两级降级；红绿、相关402/64项回归、独立静态PASS及工单旧名映射见[TESTS](../../../TESTS.md)Round 3。未推送/部署，真实供应商、飞书/TUI与跨平台仍未验证。

## 2026-10-28 Wave 9 B4 Round 2：五项返修（本地源码候选）

本节替代下方初版的锁存/Level1描述：四字段硬停优先并补三类软码；失败压力增长至少15%才重新摘要，普通续轮不滑动基线；超过软阈值的Level1做有界模型局部裁剪，Level2保85%目标，均只采纳真实省token的候选。桩含原UTF-8字节/完整SHA256/marker，告警兼容两套字段；实际出站投影也参与逻辑调用指纹。真实IR、JSONL、pin及取消/额度边界不改。方法、工单测试旧名映射、红绿与当前验证边界见[TESTS](../../../TESTS.md)Round 2；未推送/部署或验证真实通道。

## 2026-10-28 Wave 9 B4：中途Compact续跑（本地源码候选）

瞬时摘要失败在92%真实输入安全线内原样继续，逼近窗口时只在本轮模型视图折叠旧工具结果并保留尾四对；无法达到85%目标仍拒绝发送。共享恢复与工具循环使用同一硬停分类，配额、取消、权限、pin/CAS和来源损坏不能降级；Gateway不再把soft preflight一律强制化，不裸重放工具。原IR、JSONL和summary pin不由临时桩替代，失败熔断元数据仍按原合同记账。冻结请求、实际发送、最终序列化和真实线程组件证据见[TESTS](../../../TESTS.md)本轮小节；未推送/部署，真实飞书/TUI及跨平台未验证。

## 2026-10-28 Wave 9 B1 Round 2：闲置压缩与政策控制返工（源码候选）

四层阈值仍为管理员强制 > 会话 > 用户 > 管理员默认（80%，50..95）。`/compact status` 走只读分支，返回生效比例、来源、强制状态、各层覆盖及闲置元数据，不进入摘要/模型迁移、不推进代数；`threshold reset/default` 都清除会话覆盖，管理员锁定仍拒绝。

维护先核禁用；模型范围显式禁止迁移旧空选择。任务、claim、子代理读报告有错即让位；BLOCKED、WAITING_APPROVAL、OPEN能力申请及原审批/私卡未决记录都阻止压缩。只读跳过的线程保持原字节；每拍检查上限由 `memory_compact_idle_max_per_tick`（默认2，0关闭）控制。基础与已加载owner轮换，不构造冷Agent。

闲置幂等及提交同时绑定用户活动代和规范JSONL的消息数、末ID、字节数及流式SHA256；摘要中直接追加或同长改写也会放弃。最终发布在原消息追加锁→线程锁内重核，冲突返回 `cas_aborted=true`，不推进代数或失败计数。管理员配置的三个强制开关名归一为原规范开关，owner运行覆盖不得解除。

新回归与原组件组合、文档同步及实际门禁结果见[TESTS](../../../TESTS.md)。本地假摘要后端和受控竞争不代替真实供应商、生产Gateway/TUI/IM、多进程或跨平台验收；未部署。

独立复核追加收口：CLI运输保留threshold子命令；普通去重也核来源冻结前规范消息状态，显式旧来源不补造去重标记；明确到期确认卡只读跳过、坏期限保守拒绝。原native run属性用于同线程定位，不将其他线程的BLOCKED状态误当本线程待办。53项指定与230项扩展回归通过，修复与证据同见TESTS。

## 2026-10-28 Wave 8 T2 W1 Round 2：管理CLI轻上下文（本地候选）

管理入口不再为配置/路径解析创建SimpleAgent；共用原owner权限、冻结配置及runtime paths，真实执行组合根不变。common与gateway_loops的传递core导入已解除，原工厂注入仍兼容；原日志索引只在实际写日志时按需构造，普通解析和关闭的事件镜像不建库。冷子进程、原路径对照和真实构造禁止回归，以及实际验证边界见[TESTS](../../../TESTS.md)本轮小节；结构见[04-structure](04-structure.md)。不代表生产Gateway、真实TUI/IM或跨平台已验收，尚未部署。

## 2026-10-28 Wave 8 T2 W2 Round 3：原子租用与容量竞争回队（源码候选）

- `acquire_pinned` 在命中/升级/构建发布的同一次池锁内登记 pin，原 `acquire` 共用；构造与 Future 等待锁外，归属后核拒绝/业务异常释放租用，原退役预算及强刷上限不变。
- 显式 `gateway_owner_inflight_limit` 优先，非正或无效时回退池预算；解析器保留瞬时容量异常类型。worker 固定原子租用至终态收尾，仅业务前容量不足在原 T/P5、claim 与不可变指纹 CAS 下回 inbox，写 `owner_capacity` 等待，不永久失败或重放已开始业务；P3、冻结路由和 SQLite 来源保持原合同。
- 新增 29 项确定性回归，指定四文件最终 165 通过/零失败/零跳过；相邻六文件 240 通过/3 项嵌套沙箱能力跳过。独审指出的 Future waiter 递归累栈已用 25 代真实交错确认并改成循环重查，局部静态复评未再发现已确认 P1/P2。未部署、未验证真实生产 MP/IM 或负载。起点、红绿、最终指定门及审阅边界见根目录 `TESTS.md` 的本轮小节；不运行已退休尺寸脚本。
- 文档同步门实际未通过：规则同时要求 `04-structure.md`，但它不在本任务六文件白名单内；没有擅自改动或用提交后空差异规避。集成方需先处理此范围冲突，再验完整差异；Ruff 和当前差异空白检查通过，不据此声称全部验收门已绿。

## 2026-10-28 Wave 8 T2 W2 Round 2：owner活实例预算（源码候选）

- owner池将硬/软缓存、仍被pin的退役实例和构建预留统一计入 `total_live_instances`；构造前预留，发布时替换预留，强制刷新不能累积在途旧代。普通派发在原global/user门之后检查原共享池是否可复用/有空间，不足仍留inbox；池内正式构造与pin继续重查。
- 原生worker先按原owner/home/workspace和canonical管理器取得授权后的最终配置，再唯一构造Agent；旧factory兼容延迟MCP选项。MCP关闭前撤销旧client代理，重开后真实本地echo工具可重新发布并调用。Registry辅助函数提取后严格尺寸门hard=0。
- 指定8文件当前181通过、29失败，未达全绿：MP硬链接EPERM与MCP进程身份/物理退出未确认仍保留原硬断言。未部署、未验证真实MP/生产负载。准确起点、变更与证据见根目录 `TESTS.md` 本轮小节。

## 2026-10-27 CI C8 & Linux 工作区边界收口（本地候选）

- 恢复后台重工具按需展示、完成计时回放幂等，禁止额度失败后的业务降级重试；工作区切走记interrupted，真实继任才发布superseded边。诊断仍测真实缓存读数，测试按持久neutral期限执行，不修改退避和两处其他cluster所有文件。指定11文件1340通过/0失败/3项原嵌套沙箱能力跳过；未部署或作真实TUI/跨平台验收。根因、测试调整与准确证据见[TESTS](../../../TESTS.md)的CI C8小节。
- `gateway_parts/workspace_scope.py`、`cli/workspace_resolution.py` 与 `cli/chat_client_context.py`：统一 `CAP-DIR` 策略，`local/main` 在 `workspace-write` 与 `full-access` 下可挂载安全的外部项目工作目录，而在 `restricted`/`workspace-only` 模式下拒绝挂载 `owner_home` 之外的目录。

## 2026-10-27 Wave 7 W1：Broker 身份解析、能力包目录、数据源声明门与工作流恢复收口

- `gateway_parts/plugin_broker_api.py` 与 `plugin_host_broker_topics.py` 接入 `capability_packages.list` 与 `user_space.identity.resolve` 只读 Broker 主题（并在 `from_host_v2` 下复用原发行器鉴权），`adapter/feishu_profile.py` 拒绝同行的 `# ...` Markdown 标题或跨行吞入并兼容 macOS 系统临时目录符号链接前缀。
- `capability/package_snapshot.py` 与 `package_provider.py` 对不同子目录下同名资源保留相对路径消歧并准确统计 `asset_counts`；`workflows/engine.py`、`datasource_runtime.py` 与内置插件作者合同对齐硬停错误与 `on_error: skip` 语义。
## 2026-10-27 Wave 7 W2-R3：自学冷维护独立时钟（源码候选）

- `multiprocess_background_discovery._owner_sources` 使用原只读来源引用读取同代 registry 顶层 `last_maintenance_at`，未维护时按 0 交给原 due 判断；热反馈/采用写入带来的文件 mtime 不再推迟冷维护。原 FIFO、来源代次 CAS、C claim 和实际维护复核保持不变，不新增队列或权限。
- 覆盖热 mtime/旧维护时钟、旧 mtime/新维护时钟和原 FIFO/C claim/代次拒绝等定向回归；准确结果见根目录 `TESTS.md` 的 W2-R3 小节。真实 Gateway 启动、生产定时触发和部署未验证。

## 2026-10-26 全量跨模块对向审计收口（H01..H16 & P2-1..P2-3 & P1-02 已落地）

- **网关 Bot 执行约束、只读操作级工具闸门与禁学贯通（`gateway_parts/request_execution.py`、`conversation/bot_tool_policy.py`、`plugin_host/gateway_runtime.py`）**：`bot_execution_policy` 与 `bot_request_allowed_tools` 冻结并传递 `bot_execution_policy`（含目标 Owner 物理 `workspace_root`、`max_tool_calls`、只读动作白名单与 `learning_excluded`）；`request_execution._gateway_run_params` 在构造 `RunParams` 时将 `bot_execution_policy` 挂载到运行实例并透传 `learning_excluded=True`，由 `wrap_bot_tool_registry` 在单次工具调用层拦截越权 action、超预算调用和越根路径。
- **网关派生索引、维护过渡、跨库唤醒保护与冷 Curator 输入（`gateway_parts/logging.py`、`user_space/owner_maintenance.py`、`user_space/owner_maintenance_transition.py`、`local_storage/records.py`、`conversation/process_events.py`、`cli/gateway_loops.py`、`memory_store/curator_inputs.py`）**：`log_gateway_event` 仅对显式状态字段或精确终态事件填充完成状态；`owner_maintenance.py` 在清理 4 个规范数据库（含 `workspace/runtime/workspaces/*/local_store/local.db`）前统一通过 `owner_protected_ref_ids` 汇总全 Owner 活跃引用保护集；`process_events.py` 按 `completion_target.store_root` 核查目标会话库的未消费唤醒；`cli/gateway_loops.py::_store_messages_activity` 与 `_cold_curator_precheck` 统一跳过 `learning_excluded=True` 的只读查询会话。

## 2026-10-26 Wave 5 Track A Round 2：audit-only 冷 Curator 预检
## 2026-10-26 WT-AG2-R2B Bot worker工具策略接线（源码候选）

- `request_execution._gateway_run_params` 不再一律拒绝Bot非空工具列表。只有同一owner规范ConversationStore中的受保护Bot线程、代次、禁学字段及原input receipt冻结策略全部一致时，才把 `bot_request_allowed_tools` 生成的真实快照交集交给原RunParams；普通插件非空策略仍拒绝。
- 执行前现查账号enabled、治理版本、owner权限/禁用工具和所需审计组成员资格；没有凭排队时的成员布尔值扩权。`execution`与`ops_config`归一为`action_avatar`。不新增handler、配置开关或第二执行队列，不修改隔离单元和授权模块。
- 新增37项R2B回归通过；指定双文件123通过、4失败，四项同节点在准确起点`4289922d083c94446d4eb23b65718b45c849b40a`独立worktree同现。原生网络隔离和三类授权状态码失败仍须对应负责人协调；临时文件产物仅替身边界验证，真实隔离单元仍禁写。未部署，详细证据与命令见[TESTS.md](../../../TESTS.md)。

## 2026-10-26 网关 04:00 安全重启死锁修复、看门狗日志分离、管理员日志自诊与维护账本裁剪（已实现）

- `cli/gateway_loops.py::_cold_curator_activity` 将 `home/audit` 非空 `.jsonl` 纳入原有界三态预检，只有审计输入的 owner 不再被误判为空；不创建 Agent、不读正文，不改变原 due/配置/租约与启动保护门。
- 回归覆盖空目录、无关后缀、空 JSONL、新增记录与原地更新。扩大组合结果 579 通过/5 失败，五项均在真实任务起点基线复现，详见 [TESTS](../../../TESTS.md)。未部署或验收真实 Gateway 唤醒链路。
## 2026-10-26 Wave 6 B2 Round 3：owner后台LocalStore事件稳态维护（源码及指定组件验收，未部署）

- `run_owner_retention_if_due` 与 `run_with_transition` 在原维护周期内调用事件辅助维护，将回执加到同一 `maintenance.json` 的 `local_store_events_maintenance`，不改变retention状态口径；法律保留或原保留拒绝时不删除事件。
- 兼容owner data库及当前真实的workspace runtime库，只维护已有库；每库每周期一批，默认保留20000条、最多删除5000条，不在事件热路径扫描，不自动VACUUM。协调路径只在SQL/发表叶借原commit，JSONL读取和事件锁等待不占短门。
- 普通错误显式区分完成失败、可能已有副作用和不完整计数；发现IO错误按来源隔离。四类实际执行未知原样上抛，R2坏字节和pending恢复算法不变。
- 原任务验收的旧测试失配已在精确起点独立复现；追加白名单授权后，只将Gateway业务测试观测时钟置于原180秒保护期之后，不修改生产保护或原业务断言。指定四套157项全部通过；详细证据、复现和验收边界见 [TESTS](../../../TESTS.md)。未做生产、跨平台或全仓验收。
## 2026-10-26 Wave 6 B3-R3 派生全文准入与到期维护（源码实现，未部署）

- `gateway_parts/logging.py::_index_gateway_payload` 在归档回填前复用 LocalStore 的终态/时间/待通知判定，跳过 30 天外且无未完成通知的终态请求；活跃、未知状态、缺可信时间及待收口请求继续保留。仅时间字段缺省时允许从归档文件 mtime 兜底，不以坏时间作过期证据。
- 实时 `log_gateway_payload` 不变；`log_gateway_event` 现在记录 `recorded_at`，优先使用 payload 的非空明确状态，仅对精确的 `gateway_request_completed`、`gateway_request_failed`、`gateway_request_cancelled`、`gateway_stopped` 补充终态。未知事件不靠名称子串、`ok` 或无错误猜测 done；九类派生来源缺失/空状态均保留。
- B3-R2 已将 `prune_derived_records` 接入默认单进程 owner 到期维护：原 retention 已应用、无法律保留且无来源加载错误时，才尝试裁剪已有普通 LocalStore。冷库不创建；data/db/files 符号链接拒绝；未到期、策略拒绝及 C/W transition 分支不新增旁路调用。不删除请求/响应事实源，不修改 canonical 状态；尚未在真实用户数据库执行。
- 清理默认尽力收集当前 owner 的保留引用，显式保护集继续合并；FTS 关闭也同步已有物理索引，单条 SQL 失败保留记录和正文。正文在原 nofollow FD 上流式核 hash，8 MiB 为可容纳本批首个大文件的软预算，文件检查数量上限不变。引用收集仍为 best-effort，不承诺完整覆盖外部引用。
- B3-R3 的共享准入补读 `closeout`、`notification`、`wake`、`metadata`、`scope`，并在 `attributes` / `metadata` 内多读一层声明容器；新增收口/通知别名与父通知未完成保护，不递归任意正文。任务根/父身份同样参与引用与活跃组保护。文件清理将读前预算延期与尝试后失败分开，前者和未选中项排在失败项之前，避免 hash 冲突或临时 unlink 错误反复耗尽预算；欠账仍完整保留。
- 维护控制器保留 180 秒单调时钟启动保护，墙钟 `tick(now=...)` 不跳过它，安全恢复不因保护期推迟。专属回归、维护时钟夹具及文档组合门禁的准确范围和结果见 [TESTS](../../../TESTS.md)；不等于部署、真实大库性能或端到端恢复已验证。

## 2026-10-26 Wave 4 Round 4 资产与冷通知修复（源码及指定组件验收，未部署）

- 监控安装/启停将 `.asset-batch.json` 改为单 job/run before/after，禁止将整 `store.json` 放入文件 undo 或安装 hash。原调度器写口按 quota→asset root→store 先恢复残留事务，查询及投影也先核 pending；恢复仅合并受影响任务，保留其它任务和运行。资产及 job/due 成功后耐久记录提交决定，再幂等补原取消历史；未决定回滚、已决定仅收口，不把已提交取消恢复成运行。
- 回执保存 `expected_scheduler_jobs`；资产仍核 SHA，监控核本任务安装定义。其它任务的正常 tick/运行和顶层时间变化不导致二次重命名或把已安装投递拒绝。
- 秘密扫描增加 YAML flow/跨行 flow、缩进标量/列表及块体边界；块头保留、块正文整体替换，块字符串不沿布尔/空值类型豁免，JSON 内嵌正文解码后同样扫描。生产未引入 YAML 依赖。
- `_read_cold_owner_notice_projection` 对任一规范候选库解析失败立即 `ok=False`，即使另一旧库有线程也不回放；仍只读，不初始化 Agent。当前真实通道索引是 `channel_bindings.json`。
- 指定四文件最终 575 项通过；追加调度组的 10 项失败已在真正起点独立复核，详见 [TESTS](../../../TESTS.md)。未做全仓、跨平台或部署验收。旧含整库快照的 v1 日志失败关闭，上线前需单独核对，不自动覆盖调度数据。

## 2026-10-26 网关 04:00 安全重启死锁修复、看门狗日志分离、管理员日志自诊、维护账本裁剪与 TUI 后台观察空闲线程解析修复（已实现）

- **TUI 后台进程观察空闲线程解析与冷启动静默空态（`gateway_parts/http_handlers.py`、`cli/chat_parts/tui_threading.py`）**：`read_gateway_client_notices` 与 `_read_cold_owner_notice_projection` 在通知投影回包中显式携带当前 `session_id` 解析出的 canonical `thread_id`（不存在线程时返回 `""`，底层索引加载报错时返回 `ok=False` 防止损坏冒充正常空会话）；`tui_threading.py` 缓存 `(session_id, thread_id)` 绑定，使空闲会话无在途 `execution_target` 时仍能按准确 `thread_id` 刷新后台进程列表，未建线程的新会话静默清空观察列表而不误报 `后台进程观察刷新失败：会话范围未确认，已暂停显示`，仅在响应损坏或已建会话范围失联时告警。
- **网关 04:00 安全重启死锁修复（`supervisor.py`、`standalone_stop.py`、`standalone_lifecycle.py`）**：`SupervisorConfig.max_restart_attempts` 默认提升至 `20`，看门狗自身日志默认写入独立 `logs/supervisor.log`；看门狗感知 `gateway_state.json` 的 `planned_restart` 交接期（带 180 秒陈旧上限或真实存活进程核验），在交接期内等待原进程退出而不消耗崩溃重启配额，若旧进程逾时未退则基于 `pid + birth_token` 执行 `SIGTERM -> SIGKILL` 有序回收；`coordinator.lock` 写入持锁者诊断 JSON 并在冲突日志中输出持锁方身份；连续健康运行满 600 秒才重置重启计数。
- **主管理员服务日志只读自诊（`path_access_policy.py`、`gateway_status.py`、`status_rendering.py`）**：允许主管理员（`local/main`）在 `full`/`auto`/`ask` 模式下通过文件工具只读自身 `logs/gateway.log` 与 `logs/supervisor.log`（保持禁止写入、禁止符号链接越界、禁止普通用户读取）；`gateway_status` 新增 `include_log_tail`、`log_source`、`log_scope`、`log_tail_lines`、`log_query` 参数返回有界脱敏日志尾段。
- **锁侧车清理与维护事件有界裁剪（`gateway_parts/io.py`、`owner_maintenance.py`）**：`gateway_parts/io.py` 在幂等记录删除或过期清理后同步回收孤立 `.lock` 侧车文件；`owner_maintenance.py` 在每次追加后将 `events.jsonl` 原子裁剪在 `2 MiB` / `2000` 行以内。

## 2026-10-25 七项底座控制接入、20 项 v2 动作与后台稳定性（工作区源码已落地，待组合验收）

- `/dir` 与 `/fork` 沿 Gateway 原控制服务接入 `conversation/workspace_context.py`，复核当前 owner、管理员权限、目录与线程修订；换目录不换 `owner_home`，分叉不复制源任务/运行授权。项目四类资产覆盖/晋升及全部准确动作名见 [设计台账本轮条目](../../../DESIGN_LEDGER.md)。
- `plugin_host/action_specs_v2_ext.py` 声明 20 个新增闭合动作，`capabilities_v2_handlers.py` 分发目录/资产、主会话分叉、数据源、回合检索/提炼、录制及后台观察。`PluginBrokerAPI.dispatch` 只向已绑定的 v2 ingress 转发；旧入口不能直调新增动作，写入幂等、原安装/当前 owner/线程/task 范围和秘密脱敏均保留。此处是新增集合，不把原 45 动作历史数字当当前总数。
- 连续后台唤醒修复：`task_promotion.py::_terminal_successor_task_id` 在同路径终态根下推进正常终态前代，活跃后继幂等；原跨目录/未知状态拒绝不放宽。`background_execution.py::_promoted_task_binding_attrs` 只把已发表的任务 ID、路径和来源绑定带到同片 Compact 重试，避免重试丢失新一代绑定。
- `hang_diagnostics.py` 的原生长 tick 延迟 1 秒晋升 C `faulthandler`，由单一常驻 Condition 线程管理；普通短 tick 不建毁 C 计时线程，晋升、disarm、close 共锁并核代次，防关闭后沿用旧 FD。短期限/替身仍走原同步合同，未测实际生产 CPU 降幅。
- `process_registry.py` 复用 macOS 原生内核存活/出生观察，按 `(pid, kernel_birth)` 缓存成功出生 token 并合并并发探针；未知或 PID 换代不复用，POSIX fallback 保留 `LC_ALL=C` 与关闭 stdin。
- TUI 完成计时行不覆盖 Footer；后台彩色尾标与只读观察页支持 `↑↓`、Enter、`Ctrl+G` / Esc。当前 TUI 是本用户全部会话聚合，不是当前会话专属；Host 接口另外按安装线程/task 收敛。`F6` / `F14` / `Esc+M` 兼容绑定已存在，真实 macOS Terminal 按键与界面验收未验证。
- [详细设计](../../design/PORTAL_AND_CORE_FIVE_CAPABILITIES_2026_10_25.md) 是目标规格；实现差异（私有明文凭据、SQLite SDK、提炼 DRAFT 落盘、录制不启动真实浏览器）以设计台账和当前源码为准，不能把组件或本地 HTTP 测试写成部署、门户或真实多用户验收通过。

## 2026-10-25 管理员三面用户管理（`/users` / Host v2 `users.local.*` & `users.auth.*` / `admin_controls`）与公私插件隔离（`CT-01..CT-10`）

- **管理员 `/users`（别名 `/user`）斜杠命令与控制操作分流**：新增 `gateway_parts/users_control_service.py` 并在 `gateway_parts/control_service.py`、`cli/chat_parts/control_runtime.py`、`conversation/control_commands.py`、`settings/command_catalog.py` 接入 `/users create|password|list|info|get|enable|disable`（`admin_only=True, sensitive_input=True`），在 `persisted_control_command_text` 中自动将口令参数脱敏为 `******`（含嵌套 `/sessions control ... /users ...`）；`gateway_parts/control_operation_service.py` 在执行网关级控制动作前强制校验 `_is_admin_owner`，并将 `plugins` 控制路由按管理员（`local/main`）与本地普通用户（`owners/local/<uid>`）分流；`gateway_parts/agents_control_service.py` 在 `/agents` 写入前对本地普通用户执行与外部 Provider 用户一致的 `read_user_admin_controls` / `max_disk_mb` 校验。
- **插件宿主 API v2 扩展至 45 动作与双源认证（`users.local.password.set`、`users.auth.login`、`users.auth.verify`）**：新增 `user_space/user_auth.py`，支持本地普通用户（`account_source="local"`，`LocalUserStore` `scrypt` 口令哈希）与飞书首连用户（`account_source="feishu"`，`identity/provider_identity/feishu.jsonl` + `SessionLockStore`）统一登录签发 `X-Plugin-User-Session` 会话令牌，并在用户停用或改密导致 `revision` 递增时自动吊销旧会话。
- **公共插件（`public`）与私有插件（`private`）安装及调用隔离**：`plugin_installation.py`、`plugin_management.py`、`plugin_activation_ref.py`、`plugin_permissions/host_grants.py` 与 `plugin_host/authorization.py`、`http_transport.py`、`execution_policy.py` 落地 `installation_scope`（`public` vs `private`），公共插件可凭 `X-Plugin-User-Session` 为任意已认证用户提供功能但强制收敛于调用者自身 `effective_owner` 并剥离 `users.manage`/`act_as_user`；私有插件由普通用户自助安装管理且仅限本人调用、固定运行于 `restricted` 沙箱。

## 2026-10-24 第二波（W2-1 / W2-3 / W2-4）网关热路径 CPU 减负、Pending 请求增量索引与内网白名单治理

- **网关出站序列化去重、历史投影缓存与流式 Thinking 250ms 攒批（`W2-1` / `P0-03`）**：`backends/cache_diagnostics.py` 对单条消息 canonical JSON 与 SHA256 引入基于浅结构指纹（含累计单条字节预算短路、序列化载荷反解比对防内层 ABA 突变及 `finally` 清理 TLS）的 LRU 缓存；`agent_core/tool_ir_history.py` 新增 `_PROJECTION_CACHE`（同时受 `64` 条目、`2 MiB` 总字节与 `256 KiB` 单条累计上限约束，对隔离快照执行适配器投影并在 `finally` 清理 TLS，以 `_BorrowedPriorSlot` 标记借用 `prior_messages` 槽位）；`gateway_parts/stream_writer.py` 与 `stream_events.py` 将 `on_thinking_delta` 合并为 `0.25s` / `512 chars` 批量写盘，使用可重入 `RLock`（`_commit_lock`）与 `Condition`（`_thinking_cond`）配齐后台 `threading.Timer` 尾延迟兜底刷新、`begin_thinking_flush` / `complete_thinking_flush` 锁内原子摘取（通过 `_release_publishing_tid`、`claim_deferred_closeout` 与显式字段 `_closeout_running_tid` 在正常排空与异常退出双路径原子移交、回收已死收口线程 `tid` 并在 `_run_deferred_closeout` 的 `finally` 中严格按 `prepare_final -> close` 顺序消费归属当前活跃发布线程的 `_defer_prepare_final` / `_defer_close_sinks` 延后收口标记）、在途尾部补刷、`drain_orphaned_deferred_events` / `wait_thinking_flush_idle`（存活发布线程多切片有界等待与返回布尔判据防过早冻结 `complete=True` 或提前关 sink）跨线程收口等待与延迟事件有序冲刷及跨分片敏感标识符前缀保留脱敏。
- **网关 `requests/pending` 增量索引与 O(1) 准入扫描（`W2-3` / `P1-05`）**：`gateway_parts/request_worker.py` 新增 `_PendingDirectoryIndex`，按目录 `(st_ino, st_mtime_ns, st_ctime_ns, st_size)` 与单文件 `os.open(..., O_RDONLY | O_NONBLOCK | O_NOFOLLOW)` + `os.fstat(fd)` + 有界头部读取提取轻量 `_PendingEntryMeta`，通过 `os.lstat` 识别并拒绝非普通 `.lock` 侧车文件，在保持完整 FIFO 与同会话保序语义下消除每拍全目录 `glob + json.loads` 放大。
- **受控内网白名单 `allowed_private_hosts` 与 SSRF 防重绑闭环（`W2-4` / `P1-06`）**：`contracts/gates/network_safety.py`、`path_url_command.py`、`offline_security_boundary_contract.py`、`tooling/web.py`、`web_fetch_tools.py`、`action_policy.py` 与 `ingestion/watch_tool.py` 统一支持 `allowed_private_hosts`（精确 IP、CIDR、主机名与 `*.corp.internal` 通配符），严禁 `owner`/`task`/`run` 运行时覆盖层突破宿主 `base_config` 扩权，永久封禁云元数据地址、`0.0.0.0/8`、回环（非显式回环白名单不可借普通域名解析绕过）与 `fe80::/10` 链路本地地址，统一处理 `64:ff9b::/96` NAT64 前缀转换（含 `_local_address_status` 对原地址与嵌入 IPv4 投影的双重本机探测）并限制 RFC2544 基准代理例外仅适用原生 IPv4 与固定前缀转换（阻止 ULA/ISATAP 低位投影绕过），并在重定向跳与 `watch` 重连全链路钉死逐跳已解析 IP（防止跨跳 DNS 重绑定）。

## 2026-10-24 第一波（W1-1..W1-6）稳定性、并发治理、缓存命中率与后台完成唤醒落地

- **Windows 平台进程终止与 Supervisor 26 项跨平台回归修复（`W1-1` / `P1-07`）**：`gateway_parts/supervisor.py::kill_pid` 与 `_force_stop_gateway` 使用 `getattr(signal, "SIGKILL", signal.SIGTERM)` 消除 Windows 缺少 `signal.SIGKILL` 的 `AttributeError`；`tests/test_supervisor.py` 注入 `monkeypatch.setattr(signal, "SIGKILL", getattr(signal, "SIGKILL", 9), raising=False)` 与 `monkeypatch.setattr(os, "killpg", lambda *_a, **_kw: None, raising=False)`，修复 Windows CI 26 项进程组信号单测报错。
- **工具调度器满队取消防挂死、全机工具总并发安全阀与控制面快车道（`W1-2` / `P1-01` + `P1-02`）**：`tooling/owner_tool_scheduler.py` 在排队阻塞等待槽位期间把 `cancellation_requested()` 纳入 `Condition.wait_for` 谓词并在唤醒后主动清理已取消 `_QueueItem`，配置 `max_parallel_tool_calls_global > 0` 时对串行与并行工具调用统一加全机信号量（宿主级只读 `load_capability_config(None)`，并在 `_drain`/`_take_next` 中于全局槽满且存在其他可运行等待 Owner 时将当前 Owner 轮转至 `_GLOBAL_WAITERS` 队尾按项公平让槽）；`tooling/models.py::ConcurrencyPolicy` 增加 `control_lane` / `control_lane_actions` 声明，`agent_core/tool_loop/round_execution.py`（通过 `snapshot.runtime(call.tool_name).runtime_policy.concurrency_policy` 解析运行时快照策略）为控制面轻量操作（`process_session` 的 `list`/`status`/`network_status`/`stop` 与 `list_agents`）标记 `priority="control"` 插入同 Owner 等待队列前部。
- **Gateway 派发器假死自检（`tick_wedged` / `pending_starved`）与 `hang_diagnostics` 生产接线（`W1-3` / `P0-02`）**：`gateway_parts/loop_health.py` 新增单调时钟字段、`note_dispatch_tick_progress`（保留拍首 `last_dispatch_tick_started_at` 时间戳，仅在 `_tick_inflight` 期间刷新单调时钟进展并返回在途布尔值）与 `evaluate_dispatcher_stall`（识别 `tick_wedged` 单拍卡死超 `120s` 与 `pending_starved` 有积压请求但超过 `120s` 未推进 `last_tick_at`，并在 `_RequestDispatcher._note_segment_progress` 中于相邻恢复/投影/对账/清理段之间同步刷新单调进展与 `120s` `faulthandler` 看门狗定时器避免相邻维护段累计耗时误报），同步注入 `cli/gateway_loops.py::_write_gateway_heartbeat_payload` 与 `gateway_parts/http_handlers.py::handle_status`（`dispatcher_state="stalled"`）；`cli/gateway_process.py` 在网关主循环启动时调用 `install_hang_signal_handler` 与 `install_gc_pause_diagnostics`，并在派发器首次进入 `stalled` 时触发一次性 `dump_all_threads_snapshot(reason=...)` 落盘全线程栈。
- **同 `(job_id, rule_id)` 定时任务防重入单飞锁与沙箱防糙脚本保护（`W1-4`）**：`scheduler/repository.py` 在 `queued_runs(exclude_active_lanes=True)` 与 `dispatchable_queued_runs` 按 `(job_id, rule_id)` 过滤已在 `running` 的重叠实例，并与 `scheduler/event_effects.py`、`scheduler/store_snapshot.py` 协同保留锁外 4KB 首尾双锚点增量历史去重（兼容 Linux 粗糙 `ctime` 时钟周期）及 `open` 期间结构化 `transient_open_race` 原子替换有界重试；`tooling/sandbox.py` 新增 `ResourceLimits`（默认 `oom_score_adj=300`、`nice_increment=5`，可选 `max_memory_mb`、`max_processes` 与 `MY_AGENT_TOOL_OOM_SCORE_ADJ`）与 `--resource-launcher` 最小标准库快速出口（软保护不支持时不污染子命令 `stderr`）。
- **99% Prompt Cache 前缀稳定、`prompt_cache_key` 粘滞路由与尾部 Micro-Schema 唤醒（`W1-5`）**：`backends/openai_chat.py` 为 OpenAI / 兼容网关注入会话级稳定 `prompt_cache_key`；`conversation/tool_discovery.py` 与 `tooling/tool_search_state.py` 将 `active_tools_for_compact` 默认保留上限对齐 `MAX_SESSION_DISCOVERED_TOOLS = 32`，避免 `15W` 压缩后丢失已发现工具导致中段 `tools` 数组变化破缓存；`capability/method_carry.py`（通过 `method_thread_id` 尊重 `conversation_method_carry_enabled` 与非子代理边界）与 `agent_core/tool_loop/deferred_schema_reload.py` 在距上次使用跨度 `>= 8` 轮或累计 `>= 80,000` 字符时于消息尾部追加轻量 `[Active Deferred Tool Micro-Schema Reminder]` 唤醒远距离工具注意力。
- **`claude-code` 风格非阻塞后台等待与 `completion_wake` 让出回合（`W1-6`）**：`tooling/background_process_host.py` 与 `process_registry.py` 将固定 `50ms`/`100ms` 轮询升级为自适应指数退避等待并保留非阻塞进程组观察（`_observe_unreaped_child`）；`tooling/shell.py` 与 `process_sessions.py` 在后台命令承载于持久会话线程且具备自动完成唤醒时返回结构化 `completion_wake` 事实；`agent_core/tool_loop/completion.py` 对普通后台命令保留单轮 `plain-final` 正常收口（使 `TaskLink` 进入 `completed` 以便后续 `reconcile_process_completions` 投递 `managed_process_exited` 唤醒下一轮），仅对仍有活跃采集窗口的命名 Audit 或工具轮上限生成阶段回执。

## 2026-10-23 插件宿主 API v2（42 动作 / v9 授权 / 普通本地用户隔离）、插话带图、非阻塞模型切换与待消费输入失效计数复位

- **插件宿主 API v2（42 动作目录、Manifest v9 与本地普通用户受限执行）**：新增 `agent/plugin_host/` 包（`action_specs.py`、`authorization.py`、`composition.py`、`contracts.py`、`cursors.py`、`errors.py`、`http_transport.py`、`schemas.py`、`conversations.py`、`history.py`、`requests.py`、`streams.py`、`local_users.py`、`owner_context.py`、`execution.py`、`execution_policy.py`、`revocation.py`、`interactions.py`、`tasks.py`、`goals.py`、`artifacts.py`、`memory.py`）、`plugin_manifest_host_v9.py`、`plugin_permissions/host_grants.py`、`user_space/local_user_store.py`、`user_space/local_user_lifecycle.py` 及 `gateway_parts/plugin_request_source.py`、`gateway_parts/plugin_request_submission.py`。支持读取完整聊天历史、发送消息、流式接收回复、创建/停用本地普通用户，以及由宿主鉴权强制收敛的 `act_as_user` 非管理员执行隔离（`is_admin=False`、独立 `owners/local/<user_id>` 目录与配额、禁止跨入管理员 `local/main`）。
- **活动回合带图插话（Active-Turn Media Interjection）**：`gateway_parts/control_guidance_payload.py`、`input_guidance_payload.py`、`multiprocess_active_input.py`、`conversation/active_turn_input.py`、`agent_core/runtime/guidance.py`、`agent_core/runtime/loop_support.py` 与 `agent_core/tool_ir_history.py` 打通插话图片引用（`input_media`）从 CLI/TUI 控制面到活动回合安全点、原生多模态 Provider 请求及 Compact 恢复的全链路传递与二次 SHA256 校验。
- **非阻塞运行时模型与思考档位切换（Non-Blocking `/model` & `/effort`）**：新增 `gateway_parts/session_setting_control.py`、`cli/chat_parts/tui_setting_enqueue.py` 与 `cli/chat_parts/tui_model_selection_wait.py`，配合 `gateway_parts/model_metadata_transaction.py`、`multiprocess_local_control.py`、`agent_core/model/selection_refresh.py` 与 `settings/reasoning_effort.py` 将运行时模型/思考档位切换从慢控制队列剥离为独立短事务 lane，菜单选择后立即关闭并恢复输入，下一模型轮安全点无缝切换且单次请求内冻结 `(model_spec, reasoning_effort)`。
- **CLI / TUI 回合完成时间与耗时显示**：新增 `cli/turn_completion.py`，在 Plain CLI 与 TUI 回合到达唯一终态时输出包含本地完成时间戳（`YYYY-MM-DD HH:MM:SS`）与单调时钟总用时的独立系统完成块，不污染 canonical assistant 历史。
- **长会话待消费输入失效计数器复位修复**：`agent_core/_tool_loop_service.py` 在 `inject_pending_turn_input` 成功消费待处理输入或当前无失效输入时将 `_pending_turn_input_invalidations` 归零，修复长时编码会话跨数十轮累计达到 8 次后台命令完成通知后误触发 `pending_turn_input_invalidation_limit`（`! 任务处理失败，请稍后重试`）的缺陷。
- **并发工具流式提交锁（`_commit_lock`）**：`gateway_parts/stream_writer.py::BufferedChunkStreamWriter` 新增 `_commit_lock`，将 `_commit_model_response` 的 `_committed_model_response` 检查与置位收进原子临界区，消除单轮并行工具（如 16 并发 `read_file`）同拍触发 `on_tool_start` 时重复落盘 assistant commentary 消息的竞态。

## 2026-10-22 线上性能归因四项优化与网关每日安全重启/主进程 Hang 事故治理（0.3.0-tui-preview.20261021.7）

- **每条命令沙箱与进程组收尾优化（`< 1.0s`）**：`tooling/sandbox.py` 缓存保护目标发现与 `bwrap`/`sandbox-exec` 探针，新增 `sandbox_full_access_other_owner_homes: "read_only"` 避免在 `full_access` 模式下递归枚举数十个其他 Owner 的海量任务目录；`tooling/shell.py` 前台命令正常退出且进程组无存活子进程时跳过固定 `150ms` 等待；`runtime_db/managed_operation_store.py` 在正常工具执行中跳过冗余 `list_blocking_operations` 扫描。
- **每轮模型上下文零深拷贝、表面指纹缓存与轮间耗时对账**：`backends/message_adapter.py` 与 `agent_core/tool_ir_history.py` 对历史轮次启用只读零深拷贝适配；`agent_core/model/context_pressure.py` 按模型可见表面指纹缓存字符统计；`call_runtime.py`、`model_selection_status.py`、`gateway_status.py` 与 `observability/task_call_inspector.py` 暴露 `context_assembly_ms`、`inter_round_gap_ms`、`estimated_input_tokens`、`uncached_input_tokens` 等结构化字段，并过滤 `None` 耗时防汇总报错。
- **多 Owner 空闲指数退避与持久规划 SQLite 作用域（空闲 CPU `< 0.2` 核）**：新增 `background_idle_owner_max_backoff_seconds: 10.0`，无到期任务且无唤醒的空闲 Owner 指数退避至 10 秒并在新唤醒/新消息到达时立即清零；新增 `runtime_db/sqlite_scope.py` 为单线程规划复用跨拍 SQLite 连接并在每拍末尾 `commit()` 释放读快照；`gateway_parts/input_delivery_service.py` 与 `scheduler/repository.py` 增加目录/文件指纹守卫避免每拍重扫。
- **网关每日 04:00 安全重启排空闭环与主进程 Hang 强杀/栈导出**：`conversation/background_shutdown.py::active_slice_count` 纳入 `cli/gateway_restart_handover.py` 第一段 `turn_wait` 计数，消除后台 `isolated` 定时回合发起 `restart_gateway` 后同回合后续工具被提前关闭的工具门卡住 600 秒的故障；`tooling/gateway_restart_tool.py` 设为 `read_only` 效应与 `operation` 幂等；新增 `gateway_restart_force_on_drain_timeout: true` 与 `concurrency/restart_gate.py::executing_tool_snapshot` 占门工具快照；独立定时会话取消重启时只写被动观测并将唤醒转交 `origin_thread_id` 防二次重跑；修复 `gateway_parts/daemon_metadata.py` 对 `/proc/<pid>/stat` 含空格进程名的 `rfind(")")` 解析；新增 `gateway_parts/hang_diagnostics.py`；`gateway_parts/supervisor.py` 抑制启动期 `_health_unconfirmed` 告警刷屏、在 `SIGTERM` 超时后升级 `SIGKILL` 并核实退出、稳定健康运行满 600 秒自动重置 `_restart_count` 配额，并为子进程默认注入 `MALLOC_ARENA_MAX=2`；`gateway_parts/recovery.py` 缓存终态请求候选列表（`_TERMINAL_CANDIDATES_CACHE_MAX_COUNT`）并补齐常数目录中文说明。

## 2026-10-22 适配器停止信号轮询、输入回执对账短路、调度无锁预筛与 Skill 提案控制面收口（0.3.0-tui-preview.20261021.6）

- `cli/adapter.py`、`cli/adapter_daemon.py`、`cli/supervisor.py` 与 `scripts/private_release/installer.py` 修复升级时 `adapter stop` 超时失败：启动前台适配器前清理遗留 `adapter_stop.request`，在 `_wait_for_adapter_shutdown` 中按 0.2s 轮询并校验绑定目标 PID 的停止请求（自动清理旧代残留请求防止跨代误停），将 `stop_adapter_daemon` 发送 `SIGTERM` 后的收尾等待从 5.0s 提高到 15.0s，`supervisor-stop` 默认超时提高到 25.0s，并在离线安装器中对旧版 CLI `adapter stop` 返回非零追加最多 15s 的进程退出核验。
- `gateway_parts/input_delivery_service.py` 在 `_reconcile_receipt_path` 中对无 `reconcile_error` 且恢复义务已结清（归档请求无热区文件或关联 guidance 非 `pending`）的 `terminal_unknown` 回执直接短路，消除每 0.75s 重入三把目标结算锁，并将 `reconcile_gateway_input_receipts` 的游标落盘移至批尾 `finally` 单次写入（遇 `RequestExecutionOutcomeUncertainError` 时停在前一已完成项）。
- `config/agent_config.yaml` 与 `settings/config.py` 默认开启 `sqlite_connection_reuse: true` 与 `background_tick_cheap_checks: true`；`scheduler/repository.py` 在 `reserve_due_runs` 加锁前执行快照级到期候选预筛、在 `prepare_run_context` 对已冻结且无显式迁移的运行上下文直接返回深拷贝，并在 `owner_wake_discovery.py::_has_due_scheduler_fact` 中复用 `due_index._earliest_due_at`，同时通过 `_waiting_scheduler_run_needs_wake` 为关联 `TaskLink` 已达终态的 `waiting` 调度保留冷恢复入口；`cli/gateway_loops.py` 对已在活跃池中的 owner 抑制重复 `[gateway-scheduler-due]` INFO 日志。
- `gateway_parts/skill_control_service.py`、`capability/skill_feedback_tool.py`、`capability/skill_transfer.py`、`capability/skill_usage_ledger.py` 与 `capability/skill_learning_store.py` 补齐 `skill_feedback` 读写动态幂等策略（`status` 只读免 `skill_id`，`adopted` 变更有幂等键）、`skill_transfer` 精确缺失字段提示与无参收发回执概览、`/skills` 与 `/skills proposals` 对自学习候选（`learning-proposal-*`）的展示与确认命令、20+100 双层有界学习请求/候选归档合并队列以及 `skill_usage.jsonl` 有效使用记账。

## 2026-10-21 网关高基数目录投影缓存、线程记录指纹缓存与沙箱侧车竞态裁剪（0.3.0-tui-preview.20261021.4）

- `owner_wake_discovery.py` 为 `runs/*/*/work/state.json`、`tasks/*/*/work/state.json`、`*/conversations/tasks/*.json` 与扁平 `messages/*.jsonl` 引入按目录物理四元指纹（`st_ino, st_size, st_mtime_ns, st_ctime_ns`）索引的有界内存投影缓存（`_LEDGER_DATE_DIR_CACHE`、`_FACT_DIRECTORY_CACHE`），对超过 32 项的高基数目录中已沉淀超过 5 秒的终态 `state.json` 与 `TaskLink` 在 60 秒窗口内直接复用终态事实，避免每轮发现对数千历史目录重复执行 `Path.glob` 与内核 VFS `stat`；同时 `_curator_input_newer_than` 改用 `os.scandir` 并在单条 `entry.stat().st_mtime > cursor_epoch` 时立即短路返回。
- `conversation/store_threads.py` 新增按线程 JSON 文件物理四元指纹索引的 `_THREAD_RECORD_CACHE`（上限 65,536），命中时通过 `_clone_cached_thread` 深拷贝可变容器字段，损坏记录绝不入缓存，消除 `ThreadStore.list_report(limit=0)` 在数千线程规模下的全量重读与 JSON 反序列化。
- `tooling/sandbox.py::prune_transient_bwrap_sidecar_mounts`、`tooling/shell.py::_run_attempt_sandboxed_shell_command` 与 `attempt/process_run.py::run_sandbox_process` 针对 `bwrap` 构建 rootfs 期间并发消失的 SQLite 易失侧车/锁文件（`-wal`/`-shm`/`-journal`/`.lock`）导致的挂载表/重挂失败，提供最多 3 次精确剥离该侧车挂载参数后的重试，且单次尝试超时、取消信号及用户命令自身的同文案输出绝不误判为重试。
- `attempt/landlock_launcher.py` 移除 `_NetPortAttr` 的 `_pack_ = 1` 以对齐内核 `struct landlock_net_port_attr` 自然 64 位布局，并在 `_add_allow_rules` 65,536 端口循环中复用单个结构体与 `ctypes` 指针；`tooling/process_registry.py` 在 Linux 下通过 `_linux_proc_process_group_map` 直接读取 `/proc/<pid>/stat` 替代 `fork` 网关进程执行 `ps -axo pid=,pgid=`，并在 `_signal_process_snapshot` 中跳过僵尸进程信号发送。

## 2026-10-21 网关热循环减负、草稿截断、沙箱侧车容错与离线包自检（0.3.0-tui-preview.20261021.2 / 20261021.3）

- `cli/gateway_loops.py::_BackgroundMainSupervisor._submit_ready_thread_ticks` 在单 owner 规划窗口内将 `scheduler.prepare_tick(include_orphan_supervision=False)` 与 `ready_thread_ids` 收进受 `sqlite_connection_reuse` 配置控制的 `sqlite_connection_scope(...)` 并在调用 `_submit_thread_candidates` 前退出作用域，`gateway_parts/input_delivery_service.py::reconcile_gateway_input_request` 在 `guidance.status == "rejected"` 且回执已沉淀为 `terminal_unknown`（无热队列文件）时保持幂等不回刷 `queued`，配合 `runtime_db/schema.py` 新增 `idx_agent_runs_run_id`、`idx_task_runs_closed_at` 与 `idx_tool_operations_status` 索引，以及 `runtime_db/repository.py::reconcile_superseded_attempts` 的只读前置探测与 `capability_auto_sweep.py::supervise_stalled_orphans` 的 `sqlite_connection_scope(True)` + 活跃候选预筛，消除高频 tick 与孤儿监督反复建连及全表/全历史扫描。
- `conversation/store_tasks.py::_read_task_link` 与 `owner_wake_discovery.py::unfinished_task_ids` 引入基于物理文件四元指纹（`st_ino, st_size, st_mtime_ns, st_ctime_ns`）的有界内存缓存，`conversation/store_wakes.py::_wake_signal_from_payload` 对 `ScanIndex` 未变化字典引用直接复用已建模 `WakeSignal`，`gateway_parts/request_context.py::_gateway_workspace_lineage_task_ids` 在单次调用内按原始 `task_path` 去重缓存 `Path.resolve(strict=True)`，`conversation/runtime.py` 在 `_ready_background_thread_ids` 中先去重 `seen` 线程并在 `_skip_pending_wake_signal` 中于 `thread_id in reported` 之前直接退役已离开 `active` 根任务的普通迟到唤醒，`scheduler/repository.py::attach_wake_signal` 在 `wake_signal_id` 未变时跳过整库重写与 `find` 配额扫描，`owner_wake_discovery.py::_has_pending_wake_signal` 改用 `os.scandir` 首项短路探测。
- `conversation/process_events.py::reconcile_process_completions` 跳过已持久化 `status == "unknown"` 的历史项，并在 `_process_completion_status` 中优先使用 `process_registry.get(process_id)`（内部刷新存活状态且不读取日志尾部）替代每次读取命令输出日志尾部的 `status()` / `inspect()`。
- `adapter/progress_draft.py::trim_draft_text` 在重绘前剥离旧 `更新于 HH:MM:SS` 页脚（`_DRAFT_FOOTER_RE`）并按 `_MAX_DRAFT_CHARS = 3500` 有界裁剪展示正文，防止内存与飞书草稿消息随重绘轮次无界膨胀。
- `tooling/sandbox.py::_is_ephemeral_readonly_sidecar` 对易失 SQLite 侧车与锁文件（`-wal`/`-shm`/`-journal`/`.lock`）使用 `--ro-bind-try`，修复 WAL checkpoint 并发消失导致 `bwrap` 启动失败。
- `artifacts/shell_protection.py` 与 `artifacts/registry.py` 在 `_post_shell_status` 中先流式计算 SHA256，未变化产物不再写 `.postcheck` 临时文件与 `fsync`，仅当哈希改变时才调用 `_write_validation_copy`，并批量收敛 `unchanged` 清单落盘与账本扫描。
- `scripts/private_release/build.py` 与 `installer.py` 强制打入并校验 Linux 飞书原生宿主 `feishu-cli-host.linux-x86_64` 与 `vendor/lark_cli/`（缺失任一均硬拒绝出包），同时在 `installer.py::_open_pidfd` 与 `_send_pidfd_signal` 中为旧版 glibc 便携 Python 提供 Linux x86_64 `SYS_pidfd_open = 434` 与 `SYS_pidfd_send_signal = 424` syscall 兜底，支持单条 `update` 命令完成遗留进程安全清理。

## 2026-10-21 三层看门狗维护锁、Adapter崩溃自愈与插件宿主扩展接口（supervisor / paths / plugin_broker_api）

新增 `gateway_parts/paths.py` 的 `maintenance_lock` 与 `supervisor_service` 路径属性；`gateway_parts/supervisor.py` 支持结构化 `maintenance_lock.json`（含 TTL 到期与坏锁防守）在离线升级或管理员维护期暂停自动拉起，并在 Gateway 健康且 Adapter 具有 `running` 意图而原 PID 死亡/缺失时按 30 秒单调冷却自动拉起 Adapter。同时新增 `gateway_parts/plugin_broker_api.py`，向插件宿主与内部网关提供 Owner 隔离、敏感字段脱敏的一等公民资产（`Skill`/`Script`/`Workflow`/`Monitor`）、自由组合拓扑、任务调用链（`TaskCallInspector`，含自动模型轮与 Token 投影）、工具耗时账本（`ToolTelemetryLedger`）及主动工具/脚本/工作流执行与断点续跑门面；`scheduler/tool_work.py` 支持 `use_llm=False` 规则零 Token 直接调度工作流与脚本，并在断点挂起（`paused_for_resume` / `needs_repair=True`）时持久化结构化结果、触发下游修复规则或上抛通知。详见 [插件宿主接口](../../design/PLUGIN_HOST_API.md)。

## 2026-10-20 strict snapshot 的零链接copyout（源码候选）

实际原生观察证明，原子发表期间stat可返回regular且nlink0的copyout；旧首次/读前/读后拒绝会把安全观察窗口当硬错。共享nofollow reader现在只废弃本轮，不接受零链接正文：首次regular0在open前丢弃；current0保原类型、多链接及A/B身份拒绝，准确原FD须同opened inode、regular0且mode/size/mtime稳定。已观察附着阶段四字段仍稳定；仅已脱链样本容unlink本身ctime变化。current1原路径、默认reader、最多三次、初始父链、预算及清理首因不变，无配置、依赖或领域分支。

## 2026-10-20 strict snapshot 的FD采样后发表窗口（源码候选）

本轮只在common/nofollow_fs.py两个原函数补FD采样后原子发表的typed分类，Gateway角色reader和controller不改。新40节点与原五直接文件138P；B687准确内核写者未单独留证，只证明同型错误可由合法原writer确定性产生。待独审/root新源实际验收，不清旧全域隔离或责任账。

## 后台宿主完成回调（2026-10-20，源码候选）

`conversation/background_execution.py`保持原`(result, RunParams)`及上层二项返回，完成回调只交最后真实RunParams；`conversation/runtime.py`在本次调用局部保存身份并显式交collector。业务结果属性和显示字典不能提供权限，没有全局scope、持久状态或模型字段。未发表绑定的run/task/attempt为空；`test_background_result_identity.py`覆盖不可变结果、末次Compact身份和异常零交接。候选修复r02包验暴露的AttributeError，包验失败不改绿，后续由根重验。

## 2026-10-20 Python 3.10 的 SQLite 只读错误码兼容

线上3.10 collection暴露sqlite3模块未导出结果码常量。原审批只读重试现在直接比较SQLite固定协议主码BUSY=5；错误码仍须来自真实异常的严格int属性并取低8位。Python3.10原生异常没有sqlite_errorcode时，保持原对象失败、只校验一次、零等待，不按异常文字或版本补码。不改变三次及5/10ms预算、默认C/Count0、权限复核、input写入或Root消费边界，无新配置/依赖/兜底。

原两测试文件节点保持：合成结构化5/261继续验证重试与中断，真实WAL物理锁按本次原异常是否带码验证；无码时证明该operation无input写，其余合法控制保持，重新个人锁定仍全部拒绝。没有skip/xfail，也没有给真实物理异常补code。完整准确解释器、JUnit及现有依赖来源留在仓外候选交接；远端CI仍需根重新验证。

## 2026-10-20 后台通知共用原回复槽（源码候选，待独审及实际复验）

解决问题：同一后台工作已用消息工具回原会话，普通或需用户处理的收尾仍可能再次发送。两个出口现共核原成功操作、执行信封、owner/home、执行及来源线程、发起人、渠道/目标与准确 request/run/task/attempt；失败、UNKNOWN、未执行、旧标志及其它目标不能占槽。原control关闭发布后固定末次工作身份，通知新轮不能覆盖它。审计事件继续要求原schema/资格与完整evidence_refs，正文不参与去重。

已发生外发沿原FrozenOwnerDelivery/external_sent只补canonical；追加前冻结原wake整封回执，补账异常保留原wake并释放原claim，异常及原有界退避/隔离记账保留。无新队列、权限账、模型参数或配置开关。此处仅源码候选；真实飞书复验、根集成、最终严格门及发行由根另验，不把切片focused写成整体通过。

## 2026-10-20 旧W首次当前发表读窗口（646候选，待独审）

在独立S09普通副本收口角色reader：只有已核旧闭包W→同固定当前P4的完整W发表可typed整组最多三轮。原root/workers FD、C raw、P4和旧闭包来源固定；其它变化硬拒，原reader/publisher锁关系、权限与最终P6不变。新增16定向普通节点；原682失败保留，不签真实恢复/包或release通过。

## 2026-10-20 native明确pre-pin负回执（wire候选，非恢复完成）

原已认证控制消息严格seq接受后，C的begin若原同步commit从未进入、decision明确blocked且无pin，可产生专用原producer事件。纯内存dispatch token沿原短操作显式运输，仅绑定本次issuer/peer/调用，不授执行权、不写新ledger。原sender同seq发送一次严格`op=rejected/seq/error_code=WORKER_COMMIT_REJECTED`无FD帧，然后原异常仍诊断/传播；旧token、source读异常、pin/effect后及发送失败不转成明确未执行。默认非native begin沿原异常。

W仅在原父kernel身份/出生、唯一键与精确在途begun/applied seq均匹配时接受负回执，清除该RPC phantom并抛本地typed拒绝。乱序拒绝归原seq，不转给当前调用或延长deadline；finish、已释放、已存在pin、坏/重seq仍拒绝。ACK、P3/claim、操作_used、四类原unknown出处、原native资源和未知保债门保持，不自动finish、重发或重排。

这是wire纠正，不是业务失败/成功终态。materialize在Agent/scope之前，原_reap仍会传播Future异常；本片不声称W因此存活或请求已结清。永久占槽不是最终恢复方案，调用方须另审原C有出处的拒绝/代际核收，不可自行清账。原真实失败保留，真实服务、最终组合和发行另验。

## 2026-10-20 迁移run未知与停止摘要窄后继（待非作者复核）

原只读责任核对补用`RUN_STATUS_LEGACY_CREATED`与`AGENT_RUN_TERMINAL_STATUSES`，task_runs/agent_runs未知协议状态拒绝；原空串/created和done/failed/cancelled不因状态本身被判物理busy，TaskLink active/future输入继续保留。后继当前完整责任摘要必须等于正常stop-v1的sources.digest，再沿原本次snapshot/首publisher CAS，不能用停止后变化的新来源替换旧摘要。原2个UNKNOWN+done准确反例复用，原冻结不改；没有补terminal或改deadline。

建议下一步：独审这两生产叶精确后继；根仅增量合并后以支持版0桥接再N，原卡deadline过期也保持事实，不人工延长或重发业务。

## 2026-10-20 Count0正常停止与精确迁移候选

在原同锁/真实身份之上，原停止writer明确准备SQLite读取设施后双读规范责任，保存stop-v1而不自证物理quiet。后继fresh确认准确旧实例dead，严格只读原owner RuntimeDB与native完整退出证据，保留历史created/active和未来待填意图。原takeover的standalone variant只剔除准确旧state，原publisher保完整preimage并CAS首个真实新C；prepared磁盘记录自身不授权，不造旧P4/closure或改旧状态。缺birth、alive/unknown、混MP、坏源或漂移行动拒绝。默认0及逆迁移拒绝保持。

SQLite仅在真实0停止设施准备阶段允许原API创建WAL/SHM，不改业务行；后继缺设施拒绝，不使用immutable或忽略WAL。详见[最小合同](../../design/GATEWAY_PUBLIC_TOPOLOGY_AND_STANDALONE.md)。这是独立源码候选，定向fake不代表真实0→N、未来卡恢复或发行通过。

## 2026-10-20 S1原handle来源窄后继

已在独立后继中固定scope真实handle/FD身份；同inode的替换句柄拒绝，原capture已关闭时收尾不重复unlock。只修内部对象生命周期，原S1冻结/失败保留，S2/S3未实现，尚待非作者复核。

## 2026-10-20 公开拓扑S1及Count0同锁/身份候选

公开YAML唯一数量、严格类型与模型不可写边界已接线；Count0同锁和正常停止真实身份已接线，有限观察明确complete=false。逆迁移冷读只拒绝，不替代P2/P4或补旧closure。S2完整quiet和S3迁移尚未完成，内部Count2真实测试不作为公开YAML实测。

## 2026-10-20 原输入结算工作轮的通用软指导（候选，待新源真实复验）

`task_input_resolved`继续沿原typed Wake/TurnTrigger进入工作轮的Host Event，原input_id/provider/status/result_available、origin refs及权限不变。只在共用`current_turn_text`中将此事件从“子代理变化”准确说明为输入状态结算，并提醒模型：已经执行过的一次申请不是再申请/自动续期授权，不能把历史原要求当本次新请求；ready且有结果才表示可沿原授权继续，expired不等于cancelled，不能把用户的旧叙述说成自己本片执行了取消。缺失或未知事实仍未确认，不因此授予新请求。

这是工作轮文本/native IR/cache共用的软指导，不是凭据专项分支或工具硬拦；不改事件JSON/状态/期限/调度/模型次数，也不删除历史或原root_user_prompt。此前input_wait表达指导仍在工具之后，不能用表达轮指导冒称已经约束了本片工具决策。旧ordinary、child与session-task渲染字节保持。

675原期限已消费，但模型恢复后再次request创建新卡且误述取消，原失败保留；未取得当次实际wire，不能称全部facts确到或丢失。新35项只证明原producer到RunParams/IR/text及两协议fake HTTP接线和原事实矩阵；新源模型遵循及正常停止仍由根实际复验，先源码实际功能、最后统一严格总门和一次包验。

## 2026-10-20 策展发现与执行的时间/配置一致性（独立候选，待真实复验）

策展 consumer 与 owner 发现共用 `memory_store/curator_due.py` 的纯本地时间、日终和间隔判据。C 从原 owner 配置解析实际 interval、daily_finalize_hour 与 timezone；空 timezone 继续使用宿主本地时区，未来日界重新按该日期的时区规则计算，避免当前固定 offset 跨 DST。失败退避基数与 consumer 同为 `max(30,min(300,interval_seconds))`，原特殊失败码一小时不变。mtime 仍只是来源粗筛，不代表真实 batch、排除名单或 turn_threshold 已满足。

引用本身不携带配置授权：`_submit` 入口按当前可信配置重读完整原来源并重新判资格，冻结本次预期；原 T→controller/lease→runtime 短门内部，在实际 queue 写入前再核完整配置及 timezone、source/hash/input_revision 和当前时间资格。单纯时间失格/禁用以私有同步控制流退出本次未写提交，不增加耐久状态；配置/来源变化及未知仍原拒绝。W/Count0 的 `read_source`、原 busy/not_due 结果、pending 重排、P3 和停止合同均不改。

671 的 pending 细分结果未保存，不能把静态 UTC/配置分叉直接认定为那次 drain 失败的确切原因；本片不清旧 pending、不把 not_due 改 handled、不释放 P3。源码隔离真实功能先行，最终统一 strict/full 与一次发行验收；本地 fake/时间矩阵不代实际停止通过。

## 2026-10-19 派工接单表达的角色软指导（待新源真实复测）

既有`background_dispatch`回执在`_reply_guidance`中明确区分宿主耐久派工受理与当前只写确认的表达片：按queued/accepted及continues事实说明已交后台自行继续，不把本回执零工具范围说成后台缺工具或等待下一轮；没有执行证据时不承诺worker已启动、正在执行或成功。只调整该原结构化kind的软指导，其它kind输出字节不变；不新增采样、工具权限、正文关键词硬门、重派或状态。

673同轮后台真实DONE/TaskLink completed且主final唯一成功，但初始接单文案误导，原事实保留。公开canonical native context是原业务存档，不能证明真实wire遗漏facts；现有request_surface只含请求链摘要/数量，purpose可区分表达用途但不能单独证明该kind。14fake验证原producer→两协议serializer的事实/角色指导传输，不证明真实模型遵循；新源必须由根真实复测接单表达，继续源码实际功能先行、最终统一strict/full与一次包验。

## 2026-10-19 本地ask共用宿主owner准备（独立候选，待复核）

普通TUI/plain、独立`gateway ask`和文件适配器统一经过原认证`POST /ask`，由原宿主/C `prepare_input`冻结owner并进入原队列/lease/CAS；客户端不填host owner，W不回退main。内部受控队列API仍仅供原内部用途，HTTP拒绝或未知结果不走文件旁路。

本地新job显式`delivery_intent=queue`复用原`allow_active_turn=False`，与旧HTTP默认`auto`区分；意图加入原内容摘要，稳定消息ID不能改意图重放。原ID公式抽到纯模块共用，显示登记先于一次POST；只在原同ID排队回执确认后接原终态观察，未知受理显式结束本地等待并保留ID查询，不自动GET、重送或取消宿主。`original_prompt`保存slash解析前用户原输入并核与typed任务一致，宿主按原命令重解析，不信任客户端system_task或显示摘要。

开发先在新源码与隔离home/Gateway/TUI/飞书完成真实功能验收，跑通后统一构建发行；包验负责最终依赖、pyc/资源、安装升级一致性，不能作为每个功能bug的调试前置。远端前本地严格gate和最终包内验收义务保持。此候选fake/合同结果不代表原668实际通过或已发行。

## 2026-10-19 同步控制回执与claimed回送闭包（633候选）

在既有状态投影内，仅对完整completed、非steer且规范结果没有delivery_status键的同步结果补accepted，含明确业务拒绝；它不等于provider已sent，也不改持久领域结果。显式空/None/坏值/unknown、空结果和steer缺失保持原门。adapter原五阶段补齐claimed：提交、watcher、typed结果和WAIT一致，原accepted/rejected发送与身份/幂等门不变。

新增功能回归覆盖实际领域结果经耐久回执、轮询、投递store到fake provider，并用原C/W登记与出生观察claimed后同op一次完成。离线组件与完整消费者验证不替代真实628、全仓、双平台发行或真实provider验收；原失败现场保留。详见[结构合同](04-structure.md)与TESTS。

## 2026-10-19 closed角色中间读取补齐strict snapshot（已独审合入本地候选）

只将当前role第三次校验接入既有snapshot_retries=2，解决原正常heartbeat原子发表落入stat/open窗口被永久隔离；默认CountNone kwargs与旧角色/P4/raw首末核验保持。原591同一真实atomic新节点1F后修绿，六文件153项通过；安全路径和原3次上限不放宽，不改底层reader。新增运行回归须最终双OS新包pyc实际执行，原608失败/未知leaf仍保留；详细见角色关闭合同。

## 2026-10-19 原Gateway在线安全诊断（587候选）

原 `gateway_status` 继续限local/main管理员主代理。`gateway_log_diagnostics`保原当前生命周期与64KiB尾读，复用纯 `native_diagnostic_projection` 验证原 `gateway_native_diagnostic.v1`：每行4KiB、准确字段/enum、拒重复键/非有限数/动态正文，最多返回末8条固定stage/op/type/code/reason/field，不返回raw、request/attempt/hash/owner/路径。未知保持未知，metadata_only仍不读日志；统计不反向改变健康、任务或权限。

producer/reader共用原已审拒绝literal集合；原exact资源异常只加resource_missing与owner_home及原26项目录枚举，目录0是规范owner根，其它名称/路径/子类不公开。原服务队列目录不开放，具体请求归属仍走audit_records原scope及跨owner显式许可。新正式回归含真实主RunParams/claim/ToolExecutor、名称与中文工具发现、安全形状/界限/原producer，须在双OS包内普通运行；真实服务与现场原因另验。原IM私人审批入口已有实现与组件证据，旧待实施状态仅作勘误，真实送达与原执行恢复不代验。

## 2026-10-18 最终阶段正文与公开投影分责（554候选）

原已采纳 `ModelResponse.text` 与 `AgentRunResult.model_response` 保整次当前正文，
`AgentRunResult.response` 继续内部最终段职责：无 phase/未知 phase 不因用户投影剥除内部
协议而改写宿主完成事实。只有同源、完整正文一致且结构化 commentary-only 缺最终候选，
才沿原 `USER_REPLY_UNAVAILABLE` 收口；不额外采样或续跑。

同一个阶段选择函数的渲染 `project` 可为内部 identity，安全可分性始终使用原完整 rows
及 `project_user_reply`。跨消息/phase 标签不可分时，内部保整次原文交公开门；默认公开
投影仍保原整段安全降级，不能丢前缀后发送秘密后缀或从旧 blocks 恢复已拒正文。

CLI run 最终去重、TUI summary、plain 最终/展开与 scenario direct 均在原显示入口完整
净化后显示。local plain/TUI 候选等原同 call 提交才显示过程，Gateway 沿同一完整响应提交。TUI
仅暂存完整committed正文的当前 active segment，整段复核后沿原 delta/active-only replace 校正，
工具、输入、续跑和终态清除候选；不进入状态、权限、历史 authority 或新持久账。

前台缺可交付回复可保空 `error` final carrier 与原 native，它不等于可见/成功前台终答，
不阻断后续后台汇总、单 Wake 和消息页投递。原真实失败与原断言证据保留，fake 不代真实验收。

## 2026-10-18 凭据表单错误与原卡重试（已实现，发行验收另记）

Count0和正Count继续共用原凭据保存叶。只有原授权后的本次表单/新链接错误使用
类型化固定码`CREDENTIAL_FORM_INVALID/form`，原HTTP400和adapter固定toast贯通；
原403身份/期限/代次/任务拒绝及503宿主故障保持。表单错误保留pending原卡，改正后
仅一个Wake；终态重放不重新解析fields。账号text、其它凭据password且无预填，内部
控件name避开业务字段。离线独立反例、两链和adapter原回环验证不等于真实租户验收，
见[凭据合同](../../design/IM_CREDENTIAL_COLLECTION.md)。

538后继先核HTTP错误码为字符串，再查固定码白名单；未知类型保持原固定HTTP失败，
不抛出成员查询TypeError，不复制任意错误码或message。533原冻结与失败记录保留。

## 2026-10-18 旧闭包消费末检分界（409候选）

原心跳及canonical先提交后退役processing可使两次完整库存不同；仅消费叶按固定旧范围immutable、本代集合外责任逐存在侧原current分类处理。旧history/角色/P4/身份/freshP2和本代P1/P3/drain/封存不变；402失败不追补，新组件与原生命周期focused不代实际/发行。详见角色生命周期设计本轮记录。

## 待确认候选与策展派发资格（362，已实现待独审）

待用户确认的候选不再单独唤醒owner或创建interval策展批次；host的auto_eligible来源资格、原候选selector和正式提交确认门保持。真实消息/审计、原pending reason、有效或旧lease恢复、原时间/日终仍按既有链处理；完整source SHA、P3/额度和停止门不变。原conservative_v1仅保留已合法触发批次中的候选处理尝试和结构化回执，manual_only跳过尝试，两者均不授自动正式发布。

语义边界：候选only也不再偶然触发已提交删除墓碑清理；原显式remember/review恢复及真实输入/日终提交后的selector保持，不新增cleanup scheduler或fallback，也不宣称所有自动恢复调度不变。组件与严格门另见TESTS；实际352失败和snapshot内部reason未知保持，不以切片回归代整体/发行验收。

## 345原native失败诊断（349独审通过，已集成待真实定位）

新增固定阶段/hash-only原C/W异常诊断；纯组件验证不替代实际修复、三代或发行门。ACK/pin/Future/P3/时限与no-retry全保持；336失败仍保留。精确合同见[角色生命周期说明](../../../docs/design/GATEWAY_ROLE_LIFECYCLE_CLOSURE.md)。

## 2026-10-17 原话备份收缩使用完整投影实测（253候选）

完整候选与局部备份 token 不保证可相减；移除据此跳过收缩实测的估算门。候选超目标且备份尚可收缩时，保原带符号预算，只沿同 projector 与冻结校准重算一次，严格变小才采用；最小备份及无备份仍零重算。原容量接受门、保护材料、取消、CAS 和摘要模型调用次数不变。原140字符临时路径 mixed 失败留档；新增真实投影、未变小不采用、仍超限拒绝和中断传播回归。两OS新包须实际执行相关运行节点，43旧source-only不扩；候选不代表整体全仓、真实任务或发行验收通过。

## 2026-10-17 精确设施自然消失窗口（243后继，待独立复核）

仅在237原generation显式投影的设施比较叶收紧：同名设施两轮实际identity均非None才比较是否替换；None仍只来自精确设施的FileNotFound。原writer成功同字节replace或失败finally自然清stage不再误判source变化。两轮实际身份替换、危险形状/多link、未知名、canonical缺失、责任raw/名字集合、完整root父链及旧expected摘要仍原样拒；不加重试、cleanup或权限。237其余实现/默认P6完整AST继承不动，不重复计作新实现。

新增两原writer运行反例保原断言，须最终双OS新包pyc实际执行；237原78运行义务和43source-only分类保持。原237/241及243原两红完整保留，组件通过不代实际220/full/发行验收。

## 2026-10-17 ready固定receipt writer（238候选待独审）

原实际Agent+正count lease无controller是已有ready组合，固定回执现按原factory/T/lease/Agent-owner事实单独落盘并完整读回，不造增量/P2。fullcontroller原CAS和记账、cold/client与perform的完整来源要求保持；232旧红保留、原Memory确认/重放测试不改。晚引用/closed/pin/假Agent拒绝及既有cold/私卡/steer/Count0定向回归由两OS包pyc另履行，真实后继与发行仍由根验收。

## 2026-10-17 generation规范责任库存投影（237候选，待独立复核）

generation显式读取原四类已发表责任；原processing多条chunks JSONL、固定.commands/.approvals设施和原writer精确UUID/token暂存不再作为单JSON责任读取。分类在同一原父FD的首末完整列名及raw之前，设施仍核nofollow真实类型/单链接，重复观察身份替换、未知名、责任变化和root/父链变化继续拒绝；仅责任leaf显式复用strict snapshot对安全原子替换最多重读2次，不重试同inode漂移或其它硬错、不按内容猜测或授新写者权限。默认original_directory_snapshot及P6完整names/raw消费不变，旧closure expected完整集合/全raw摘要和原codec/角色/fresh P2门不投影、不补封。

本片仅临时组件、原writer和受控线程；公开归档JSONL匹配Extra data类别，但当次220首badraw未留，不能据组件绿宣称该次根因已确认。0B暂存为另一独立库存缺口。新增runtime测试必须最终两OS新包pyc实际执行，原43 source-only不扩；真实服务/全仓/发行仍根另验。

## 2026-10-17 来源拒绝安全日志（228候选，待独审）

只增强原拒绝后的定位：尾12函数:行与实际JSONDecodeError严格数值位置/doc字符数。零正文和异常文字，logger/属性失败不改变首异常或隔离；无reader/authority/临时名过滤改动，不声称修复220未存raw的首因。新增合同待最终双OS包pyc实跑。

## 2026-10-17 C state与来源双读共门（204候选待独审）

正常C publisher原仅持lease，循环已start后running发表可撞后台首quota对账的controller角色双读。本片只用原controller→lease串行化publisher及restart取消固定caller，首取消写前核同源canonical目标；C完整raw reader/P4/旧closure/unknown及194均不改。失败/closing元数据不借业务隔离门拒写，真实后继与包验仍由根另验。

## 2026-10-17 ordinary准入与停止共门（194候选）

只把原ordinary新建/同代补齐末发表接入已登记实际Root的_gate，A1+A2同窗；原quota准备门外，T/controller/lease顺序保持。terminal/release/ack/recovery/takeover默认不接closing拒绝。190停止后新增pending P3的窗口是本片目标，停止前occupied无终态仍保incomplete/no closure；真实后继及发行待根验证。

## 2026-10-17 原子发表snapshot读窗口（186，待独立复核）

177首请求在执行前仍隔离，准确栈变为nofollow叶stat/open/fstat窗口，旧failed home/请求保持、不重投。原writer合法同父目录replace足以触发该合并拒绝，实际当次未存三份stat，不宣称已证具体替换。

只在原read_bytes_beneath加显式snapshot_retries，默认0沿原读写/锁/portable形状；角色snapshot固定2次重读（总最多3）。每次仍原strict目录入口逐prefix比较本次初始身份，叶始终最初parent FD。只有完整A（before单link A、FD/current单link B）或B（FD为原A但0link、current不同单link B）事实可丢弃有限重读，读后B也丢已读bytes。硬类型/链接/多link/根父链/权限/缺能力/超限/清理错误不洗成竞态；初次缺叶可None，已见存在或重读后missing拒绝。清理显式保本链primary并各FD只尝试一次，不能受调用方外层异常影响。172的current-W五动态分界及旧closure/C/P4/名字集合完整raw不放宽；snapshot不授ready/写者认证/物理证明。新增回归须最终两OS包pyc实际执行，不列source-only。

## 2026-10-17 当前W心跳与旧代关闭范围分界（172，待独立复核）

169首次真实请求在执行前被 OWNER_PARTITION_QUARANTINED 拒绝，原失败保留且不重投。来源栈定位角色首末全raw比较；原W每2秒合法更新足以使该门永久隔离。实际当次两份raw未保存，不能声称已证只变化timestamp或指定W。

本片只从原bootstrap ready纯提完整schema/current_generation/P4实例匹配，原健康与端口门保持。角色双读仅对同一首末完整P4绑定的当前规范W，允许updated_at/inflight/ready/loop_health/readiness五个原producer字段变化；全部其它字段、名字集合、C state、旧代marker、P4完整raw仍严格。未知schema/额外字段/缺entry/身份变化继续拒绝，不新增活issuer门、registry、重试、权限或旧代追补。新回归复用原guard/P4/心跳producer与既有受控物理端点，不启动真实服务/模型/native。组件结果不能代真实生命周期或双平台验收。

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

2026-10-17 根104：原候选服务接口81和实际binder首故障修复99已精确合候选，100独核419项通过；正式分派/Persona/发行入口后继尚未闭合，非端到端或已发布。

## 2026-10-17 审批只读SQLite暂忙窄修已合候选

根96按87准确前像合一生产与四直接测试，Astra92独立157项与2项取消/extended BUSY边界通过；旧源同实际WAL锁反例仍在原五回执断言失败并保留。仅W提交前的完整只读签卡/身份校验可对真实结构化SQLITE_BUSY最多尝试三次，原interruptible等待5/10ms；权限每次重新校验，input/决定/工具动作不重试。默认C/Count0、Root消费、ro0数据库与unknown/P3不变；15ms只是退避等待和，不承诺硬实时。历史现场具体锁持有者尚未知，最终组合、全仓及发行另验。

2026-10-17 根90：冷C search/remember五路径已按独立复核77合入候选；原默认和部分失败事实保留，候选确认及USER/SOUL闭包仍待后继，不作为完整F3/发行通过。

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

## 片A：原owner资源纯解析提取（根非作者复核通过，已组合）

owner_resources.resolve_owner_resource_configuration承接原配置/HomePaths/runtime_paths算法；私卡原内部入口仅委托，_resources及卡片/model来源/writer不改。本人/foreign和零创建用例及原私卡相邻focused结果见片A报告。没有新C来源、seal、HTTP或预算变更，冷管理缺口保持待闭合。

## 2026-10-17 审批未结候选与第19轮组合

根组合89份完整测试1693普通通过/4既有xfail，0失败/错误，源码未变；不代替最终全仓/严格发行门。D28/D29与D30A已叠加，原v5私卡批准交真实等待线程，纯负向退休不取operation锁，permission/JSON忙保native同对象未结，已批准不覆盖。错误展示APPROVAL_RETIREMENT_UNCONFIRMED登记state/不可盲重试/manual_review，22项相邻合同回归通过；同码普通异常不能取得清理权。

D30B仍在原Future/实际Agent生命周期补齐；canonical未结接收不能证明后续消息可处理。原恢复链尚不读该诊断就可能重排，需沿原claim和结构化状态核对，不能假terminal或直接放P3。后台B1/B2已冻结待独立Astra复核，G0与冷C控制POST仍开放；本轮未部署或发行。

## 2026-10-17 F3低耦合回归修复（独立候选，待根组合）

worker默认配置路径已直接复用common纯解析器，保显式config_path优先及bootstrap/home冻结顺序；原18个授权旧红已按真实fixture修正，17份完整文件及必要相邻回归412项普通通过。冷C矩阵分别验证history200、合法不存在receipt404、非法ID503与缺凭据403，并保整home零写、零foreign Agent与零模型调用。未运行真实模型/服务或D24/P6，未修改HTTP主链、身份判死或wake恢复算法；最终组合与发行仍归根。

## 2026-10-17 冷C普通控制POST候选

实际HTTP→固定coordinator_control_transport→原operation builder/codec→完整raw CAS→原WorkerControlPump→实际OwnerScopedAgentPool.get/pin Agent→原领域已接通。只有cold None正count非model非C管理分支进入；主owner仍waiting，model/私卡v5/活seal、GET、ready、Count0不改。原op T在Root外try，Root内JSON只try，同deadline贯穿target读与common末writer；typed同对象和部分prepared不重发。普通验收与已发布管理/记忆必须闭合缺口见[合同](../../design/COORDINATOR_COLD_REQUEST_PUMP.md#冷c普通控制post候选2026-10-17)。

## 2026-10-17 F3服务入口与领域依赖（候选）

普通C输入外层改显式字段，内部prepare接原GatewayInputPreparation；原摘要/actor/media/完整CAS、同一次资源预算和typed503保持。已注入集合/固定预算实际实现归conversation，runner native出处归common，原旧定义和反向core导入删除。私卡的quota/child loader/既存repo由输入依赖领域工厂组装，原owner、输入current、commit末门和单Wake不变。定向结果分别为180普通+4既有xfail、147普通、136普通，不相加，不代替新全仓或真实入口；原失败见根TESTS。

## 2026-10-16 F6/F7 正式组合候选（未发行、未部署）

在准确 R2 候选上顺序组合 F6、迟到遥测 P2、typed 旧夹具与 F7。冻结前缀只在容量可容纳时采用；本地 typed 超窗在模型发送前复用原完整来源与分段，保留小窗口可用性、媒体与单一 checkpoint/CAS。首次完整空摘要有界补一次；真实采样先捕获 generation/revision，迟到保存不得重新签版本。

F7 生产零新增路径，复用原缓存布局、工具状态、用途/物理尝试/耗时与 cache usage。F4 learning_source/source-CAS、F5 实际 self_map 资格、F2 scope/队列与当前宿主图片均保留。91 文件 1475 项定向组合通过，静态门结果见本轮 TESTS；无真实模型、外网、服务或日常 home 操作，不外推真实命中率、费用或容量。
## 2026-10-16 F4/F5 人工控制与目录（组合候选，未发布）

- `/agents` 与显式 `/memory candidates` 沿原 command_catalog→parser→HTTP/direct→control-once；当前认证活封印只在原 C 锁首次执行传给回执还原 scope，重放不重新签权或执行。
- 普通/群本人候选 list/show/preview/confirm/reject/cancel/receipt 已可达；600 秒预览绑定准确 owner/actor/topic/thread、完整候选 SHA 与目标 CAS。运输 accepted 与业务 consumed_unknown 分开，成功/拒绝/取消重放读原结果，unknown 永不重做。
- 原 typed HostActor 与群配置租约保持，额外群授权仍只管监控；不新增全机 admin 门、monitor grant、来源队列或权限库。学习来源贯穿原请求/后台/调度与归档，不按正文猜用户批准。
- F5 `self_map` 聚合原本人公开读口，保留 main list_tools/tool_search 渐进加载、不可用原因、凭据卡/群 cref、机器人订阅、原生/引用媒体、零查询复核；配置关闭同步移除入口与请求/Compact 指引。
- F1 的进度/JSON/SQLite 与 F2 的可信 owner 物理排队接缝不回退；TLS/网络安全不新增探测。阶段证据与最终未验见[TESTS](../../../TESTS.md)，详细[命令参考](../../../CLI_REFERENCE.md#人工规则与记忆候选控制组合候选未发布)及[自我目录](../../design/SELF_MAP.md)。

2026-10-16 F2候选已接线：排队发生在物理started/计时前，等待不记物理尝试，沿原typed进度和closed/still_current门展示；队列默认0，非零也不跨Python进程。组合严格门与发行尚未完成。

## 2026-10-16 F1 网关减负（集成验收中）

- JSON 更新在同锁下比较规范序列化后的精确字节与原私有文件状态；相同才跳过，数值类型变化、缺失损坏和需收紧的文件仍正常替换。主线 append 的 still_current 谓词保持。
- /progress 接有界稀疏位置索引，半行不消费，替换/截断重建，公开白名单、模型/工具等待、时间戳与脱敏保持；超限只带结构化行号/字节数。
- 终态投影追平后以目录观察跳过重复 glob，启动及每小时重核；错误/未结算欠账继续轮转，不重做业务。SQLite 复用只在当前请求原 owner 解析成功后的 scope，默认关闭。
- 新增开关、受影响合同和准确验收见七块合并设计与 TESTS；真实服务/发行另验。

2026-10-15 `.12`监控成功回执：原policy guard退出后复用creator_display_rows补create/mutation的自有JSON.job展示；只替换output、保creator/effect/错误，姓名网络在锁外，list/get/metadata_only不重做。真实`.11`列表及原账正确、裸成功回执占位的证据保留，补丁1664项联合回归通过。

2026-10-15 群监控简化：/group仅额外控制监控，全群显式grant覆盖未来实际成员，原个人快照不扩大。原provider安全诊断直接给IM可见错误，创建者缺名沿当前群成员接口补索引；普通聊天/配置原边界保持。联合验收待收口，见[群合同](../../design/IM_GROUP_GOVERNANCE.md)。

2026-10-15 飞书原生图片实施中：原owner媒体下载与payload_ready增加真实图片refs；坏图/超限沿原入站幂等错误结算。模型卡复用原模态声明，后台输入沿原HostMessageContext恢复；未发布，统一测试待验。见[图片合同](../../design/FEISHU_NATIVE_IMAGES.md)。

2026-10-15 委派监控来源规范化（源码实施、待统一验收）：scheduler create继续以当前工作线程核HostActor，job来源复用原ExecutionOrigin指向聊天；计划执行与通知不改owner/topic/creator。可证同源旧job保持历史，只有未领取queued run可在原prepare上下文CAS中规范来源并记录原work/plan证明；暂停/取消/终态不复活。原strict来源门保留，不增加队列或投递旁路，见[执行策略](../../design/SCHEDULER_EXECUTION_POLICIES.md)。

2026-10-15 姓名投影补线（源码已修复，待新包）：群授权读取的原完整members响应同时保留可选name，准确provider/chat校验后沿原provider索引仅补展示字段；未知名不擦已知、同名不重复写，索引失败仅记录无值异常类型，原授权及停止取消保持。5文件214项通过，真实姓名展示待新版验收；见[群治理](../../design/IM_GROUP_GOVERNANCE.md#创建者姓名展示2026-10-15源码已修复待新版验收)。

2026-10-15 话题卡片补验：群/model卡使用已核owner的group事实，将逻辑topic仅投影为实际运输群；签名thread仍沿原记录，私聊表单从精确原线程恢复唯一来源，撤权仍在最终写门复核。坏地址/跨群/歧义来源拒绝，真实新包卡片验收待收口，见[群治理](../../design/IM_GROUP_GOVERNANCE.md)。

2026-10-15 输入等待真实收尾修复：卡已发送后沿原零工具自然回复表达等待，pending 归 needs_user_input，不将持久输入判作业务失败；准确原 Wake 待消费时保留 TASK_INPUT_RESUME_PENDING，取消及已核后继只静默收当前执行片，不伪造 Goal 续跑。独立 24 文件 618 通过、4 项既有 xfail，真实新卡提交验收待新版部署，见[凭据入口交接](../../tasks/IM_CREDENTIAL_LIVE_ENTRY_HANDOFF.md)。

2026-10-15 群治理实施中：/group人工授权沿原tool_policy/CAS与provider事实；监控新工作与配置最终写门持同一策略锁，停止取消保持原权限。bot观察不走/ask，经原认证Ingress与scheduler event_source运行，不扩大普通无@人类消息。新scope与真实租户验收单列，见[群治理](../../design/IM_GROUP_GOVERNANCE.md)。

2026-10-14：审批终态与持久输入接线；群/无人值守在发布pending前拒绝剩余确认，交互等待有绝对截止。原stream桥区分真实Feishu和TUI恢复，/status共享本人权限投影。本人OAuth在原路由表新增验签回调，秘密不进入URL日志。发布状态见[实施合同](../../design/IM_UNATTENDED_IMPLEMENTATION.md)。

2026-10-13 群任务追加修复进行中：认证入口冻结宿主发起人，模型工具创建/查询/控制与子孙继承沿同一主体；缺失/冲突不返回假空清单。飞书暂时身份失败沿原入站重投，表情反馈与Gateway受理分开记录。公开回执仅显式策略启用，同源调用与内部结果分离；验收收口见本轮交接，未改现场监控。

2026-10-13 当前安全入口：原 G2b 强制与客户端 G1 读取始终生效，迁移开关及空头降级删除；原 route.access_tier 在处理 body 前校验 credential/admin，公开与插件令牌档独立。安全 HTTP、日志、附件冻结和 Session 目标复核见 [安全说明](../../design/IM_SECURITY_AUDIT_20261013.md)。本文此前开关/迁移档记录保留为历史，不能作为当前操作指引。


2026-10-13 离线更新补验：安装器使用原 owner/runtime 合同定位服务，默认空 workspace 不再漏掉 Gateway/adapter；旧周期状态按 registry channels 明确迁移，新的心跳保留 requested_channel。默认/相对/绝对服务目录、旧/新排空协议与非法状态拒绝纳入发行回归。

2026-10-13 R21 收口：定时来源空 owner 只投影原 run 的准确身份；发送前发现非空 origin owner 改变则拒绝。68 项最终路线补验通过，联合本机 1467 / Linux 313 通过，详见本期实施记录。

2026-10-13 收口补验：H2 拒绝码在原直接文件 handler 中保留；云写入后的响应投影失败记 unknown，进度线程在原 final 前等待有界运输完成。213 项相关验证通过。

2026-10-13：最终补验：两种调度模式统一冻结原目标，真实 HTTP 后原 worker 验证两人/群实际线程归属；wiki 的公开对象/分页编号与认证秘密分别投影，所有新恢复码已登记。

2026-10-13：R20 原资源策略/云工具与 R21 入站冻结 owner、H2 服务队列和 chat_id 发送实施中，见 [设计](../../design/HOST_CLOUD_RESOURCE_ACCESS.md)。管理员私人 IM 可 `/sessions control <thread_id> /approve <密码>` 或 `/deny` 决定本人原 TUI pending；原审批账及 waiter 不变，嵌套密码在入站/控制/TUI 历史均遮蔽，普通用户/群不能跨接管理员 TUI。

# Gateway 维护状态

2026-10-13 引用附件切片：群内引用文件消息并明确 @ 后，原 prepared 行持久再 GET 准确 parent；核验 ID/chat/deleted/topic 后复用资源下载，落当前 owner。控制、私聊、关闭开关零新增查取；读取失败以 quoted_media.v1 交原模型，不改身份/权限或新增队列。合成与原文件系统验收，真实飞书 scopes/payload 待实测；见 [引用设计](../../design/FEISHU_QUOTED_MEDIA.md) 和 [交接](../../tasks/FEISHU_QUOTED_MEDIA_HANDOFF.md)。

2026-10-13 当前实现切片：本人级 /schedule 汇总、详情/三条历史/原 CAS 控制与 /status 监控计数已接；多规则沿原 scheduler run/claim/恢复入口，NO 使用原 ToolExecutor。私人凭据复用已认证卡片控制，模型只见引用。后台委派的 120 秒短状态窗口仍复用原 DeliveryService；离线更新可请求原两阶段排空后停止，不拉起旧版本继任者。附件下载复用 /ask owner resolver 后落到 owner media/input。全部严格与真实验收仍进行中，见 [实施记录](../../tasks/IM_MONITOR_PERMISSIONS_IMPLEMENTATION.md)。

2026-10-13 R07 私人审批接线：原 DeliveryService 声明 control_cards，Feishu 创建返回真实 message/chat ID，SDK/webhook 保留实际点击来源；`/client/private-interaction` 必须有宿主凭据并复用原密码状态、管理员绑定、签名和原审批 scope。错误 actor/转发/旧 claim 不批准，不把按钮文字当权限。原 HTTP 与适配器回调联合通过，真 IM 和后台实际工具继续待验，见 [实施记录](../../tasks/IM_MONITOR_PERMISSIONS_IMPLEMENTATION.md)。

2026-10-13 R15：长工具无输出时，原 chunk 携带执行侧真实更新时间，原 pending 草稿编辑同条消息；默认 120 秒，IM off 也保留极简状态/时间，0 关闭。复用 `timezone`，不使用适配器轮询时间伪装执行活跃，不额外请求模型。进度净化路径但不附路径说明；最终结果净化合同保留。67 项长工具/进度/原运行时/控制组合通过；真实 Linux 待验。

2026-10-13 R01/R02/R03 实施中：可信 bot 前置提及在 text/post 转换之前规范化，敏感命令仍走原入站门；`command_catalog` 的角色/入口声明共用于帮助和控制，锁定只回基础帮助。短窗口默认 100，可配置上限由有效 owner 的 writer → 原 progress HTTP → 原投递 batch 传递，消息 ID/dispatch 与完整最终回复不变。基础组合通过，完整入站/配置和真实 IM 待继续验证，见 [实施记录](../../tasks/IM_MONITOR_PERMISSIONS_IMPLEMENTATION.md)。

2026-10-12 私聊首设门：飞书 WS/webhook 共享入站必须先设置个人密码；未设/锁定消息进入原有界队列，设置或解锁成功按准确用户续送。认证只读原服务结构化 ok，卡片颜色不能授权；初始化/状态/提示失败不放行。原主动告警出站不受个人锁影响，不更新用户活跃。

2026-10-12 发布依赖边界：Gateway 的 IM 路由调用 `conversation/session_task_dispatch.py` 的原耐久派发流程；模型派活工具也调用同一入口，原身份/链深/配额/正文/wake 不改。状态展示调用 `conversation/im_task_status.py`，由会话领域读取原子代理终态集合；Gateway 不导入 agent_core 工具或 subagents。发行 AST 边界测试曾实际发现两个新依赖，修复不增加豁免或动态导入。派活/消息测试现在共用完整生产 worker 收尾与正式 BackgroundRunRequest，原停止授权与消息消费断言保留。

2026-10-12 L/T/IM 本地整合完成：原 IM 后台线程与 L 每次隔离策略组合，inherit 读取原聊天，冻结通知沿原计划引用与索引复核。工作树已整合，79 文件 1801 项及真机 smoke 通过，未发布；见 [整合记录](../../tasks/L_T_IM_INTEGRATION_HANDOFF.md)。

2026-10-12 IM 多任务：原入口 receipt 冻结发送者 `/delegate` 模式；结构化辅助路由、短接单与独立 SessionTask/Wake 派工已接，后台原 ToolExecutor/G1 真建孩子，待终态后原模型汇总。联合验收见 [交接](../../tasks/IM_MULTI_TASK_PUBLIC_PACK_HANDOFF.md)。

## TUI 插话目标修复（2026-10-09，实施中）

T 线主链已修复：真实 claim/core 代次统一控制，typed 生命周期对账、FIFO、重复/失败回执接回和精确预留释放已覆盖。356 项最新组合通过；1.8 原生 TUI + MiniMax-M2.7 已证明三条输入均 consumed、Esc 换执行继续、stop 后 Goal paused/claim cancelled，Compact 为 0。两个 TUI 与等待 B 组合、真实长 shell 进程树停止、自动 Compact 三阶段输入、子代理停止及跨线程隔离也已通过；在途崩溃未知结果沿原合同暂停，恢复提示已修正。完整矩阵和公共 P6 drain 接线仍在进行，见 docs/tasks/TUI_STEER_CONTROL_HANDOFF.md。
长任务 L 线（2026-10-10，候选待复审）：请求边界切模、Goal 来源/CAS/进度、纯元数据、S1–S3 与 T 固定快照已实现；真实目录、子代理来源及等待最终投递缺陷已修。组合 1190 项、增量回归及严格 gate 通过，最终子代理原生 TUI 正确交付 12/686。固定同版 M2.7/200K/90% 长测自然运行 6 小时 00 分 27 秒，续接通过；公开 600/600、保留 1197/1200，单测和 README 仍失败。完成回执、交付缺口及 T/S11 待办见 [交接](../../tasks/LONG_TASK_RUNTIME_HANDOFF.md)；未推送或发布生产。

## L 线 O1 与控制绑定（2026-10-10，本地候选已实现）

get_goal、schedule 只读动作与 gateway_status 支持纯元数据模式，错误、候选列表及嵌套 run 同样排除正文。模型视图区分保存、绑定、待采用和实际请求；控制绑定导入 T 固定快照，原生停止的 Goal 事务补 user_control。双插话与停止已有原生 TUI 分项证据，T 完整矩阵仍按原交接继续。

## 不可交付回复诊断（wsempty4，2026-10-09，本地实现、待集成）

- 原USER_REPLY_UNAVAILABLE路径附白名单user_reply_diagnostic，最后调用形状/输出类型长度、原预算和canonical成功压缩间隔进入原结构化response/terminal记录。
- 不存正文、人格、密钥或密文；不改交付/重试，也未修改response_decision。真实循环配假供应商及原Gateway落账回归见TESTS；生产事故未验证。

## 探测与业务空输出分离（wsempty2，2026-10-09，本地实现，待复核）

- 工具/视觉探测显式携带请求局部 is_probe；完整空输出仍原有界阴性/不确定，不冒充能力成功，供应商失败不吞。
- 业务空工具恢复和 Gateway 正文合同不改；端点六失败与扩展矩阵见 TESTS，真实模型/生产未验证。

## Responses 空输出分类（wsempty，2026-10-09，本地实现，待复核）

- 纯空工具响应沿原供应商错误链修复一次，不改 Gateway 正文投影或伪造答复。
- fake WS/真实工具链覆盖恢复载荷，线上末次原始条目未留账，生产效果未验证，见 TESTS。

## 会话方法沿用命令（w1 第 2 步，2026-10-08，本地实现，待 3a 复核）

- `/skills using` 列当前会话登记的能力包与 Skill，包附已读资料数；`/skills using remove <名字>` 只移除会话登记，不停用包、不改授权或任务 pins。
- TUI 与 IM 共用 `skill_control_service.execute_skill_control → _execute_using_control`；owner 同 `/skills learned` 裁决，线程只取认证 scope 的 channel/conversation/user 绑定，忽略 metadata 自称的线程。
- `owner_conversation_store(initialize=False)` 不构造冷 Agent、不新建线程；隐藏字段统一经 `capability/method_carry` 的原线程锁内更新。新开关现读，关闭时命令回“会话沿用已关闭”且不改账本。
- 命令解析、TUI 文本往返与原 Gateway 控制服务的合成夹具已验；真实 TUI/飞书客户端、模型和生产部署未验证。测试细节见 TESTS.md 第 2 步节。

## 能力包命令 /plugins#（learnpack 第 4 步，2026-10-06，3a，分支 claude/3a-learnpack-p1；非作者复审无必须改）

- IM 的 `/plugins#[包名] …` 与 `/plugins`、`/plugins@` 走同一条 `execute_plugin_control → PluginManagement.command`，由 learnpack 分流到 `capability/pack_commands`；网关不新增入口，只在拒绝日志里把能力包命令的动作名记成 `pack`（`plugin_command_service._action_name`）。
- 详见 docs/design/LEARN_TO_PACK.md 11.1 与 TESTS.md 同名节。

## 锁失败语义与跨进程证明补钉（obsfix34c，2026-10-05，worker/obsfix34c；待初审）

- **必须改 1（luna4）**：`gateway_parts/io.read_json_file_report` 在 catch-all 前单独识别 `BlockingIOError`/`InterruptedError`，报告新增 `lock_busy` 标记；`input_delivery_service._raise_for_input_read_report` 把“锁忙→BlockingIOError（可重试）/其余 load_error→数据损坏”分流（receipt 读取/已有请求/turn 索引四处），锁忙不再被拒成损坏。
- **必须改 2（luna4）**：`test_lock_sidecar_cleanup_protocol.py` 新增 spawn 3 进程 × 20 轮的常驻跨进程互斥用例（enter/exit 日志断言 max_active==1）；补 `try_locked_file_transition` 身份不匹配 fail-closed 用例。
- 详见 DESIGN_LEDGER / TESTS 同名节。

## 管理员完整结果附续跑关联投影（contref，2026-10-05，ds9 实现、3a 审查收尾；随 17p 集成）

- `agent/gateway_parts/http_handlers.py`：`_send_archived_terminal_result` 新增 `agent` 参数；管理员分支（`_all_user_access`）在完整终态响应上附 `continuation` 投影（`read_continuation_projection`：`ref_count` + `latest` 结构化指向），读取失败按无续跑处理；公开投影 `_public_result` 与 TUI/IM 展示不变。
- 投影数据源在会话任务档案（`conversations/tasks/<请求>.json` 的 `continuation_refs`），本文件只做投影；写入与身份解析见 DESIGN_LEDGER「续跑产出回写原请求的结构化关联（contref）」。
- 用例与门禁见 TESTS.md 同名节。

## Adapter 外发恢复（slp5，2026-10-05；已实现，待初审）

## 请求锁 sidecar 周期安全清理（obsfix34 问题3，2026-10-05，worker/obsfix34；待非作者初审）

- **背景（结构化事实）**：生产 Gateway `requests/pending` 1435 个、`processing` 1588 个空 `.lock` 文件，最老超过 7 天，真正在跑的请求只有 19 个。
- **根因**：请求文件的每次读/写都经 `_locked_file_path` 给数据文件建同名 sidecar `<name>.lock`；flock 锁 inode，释放时不能顺手 unlink（会拆散等待者与后到者的互斥），全仓也没有任何删除路径，于是队列四个目录、终态副本、响应目录与 `turn_transitions` 都在累积。
- **改法**：派发 tick 新增第五个后台段（`cli/gateway_loops.py`，节拍 1 小时、独立退避），`gateway_parts/io.py:cleanup_orphan_lock_files` 只删**同时满足**“数据文件已不存在 + mtime 早于 24 小时宽限 + 非阻塞 flock 拿得到”的 sidecar；活锁、数据文件还在、宽限内的一律不动；单文件失败只跳过。
- 详见 DESIGN_LEDGER / TESTS 同名节。

## 兜底错误码映射到已登记码（obsfix34 问题4，2026-10-05，worker/obsfix34；待非作者初审）

- 请求失败兜底（`gateway_parts/request_execution.py`）与后台 wake 收口（`conversation/runtime.py`）不再把异常类名大写当 error_code；统一走 `runtime_errors.fallback_error_code` 映射到 `contracts/error_taxonomy` 登记码（timeout/transient/runtime conflict/unknown），异常自带 `error_code` 仍优先。
- 新增登记码 `RUNTIME_CONFLICT`（state、不可原样重试）；客户端文案与恢复语义从此有登记可依。
- 详见 DESIGN_LEDGER / TESTS 同名节。

## 逻辑引用编号误当写路径守卫（artrefguard，2026-10-05，worker/artrefguard；待初审）

- `agent/common/logical_reference_ids.py`（新增）：产品编号前缀的共享常量（gwreq-/run-/subagent- 与 call_ 前缀）与 `is_logical_reference_segment` 形态判定；`gateway_parts/io.new_gateway_request_id` 与 run 号生成点改为引用同一常量（禁止各写一份字面量）。
- `agent/tooling/filesystem_artifact_guard.py`：新增 `logical_reference_write_path_error`——相对路径里出现"产品前缀 + 冒号 + call 编号"段（scoped_call_id 形态）时给结构化拒绝消息。
- `agent/tooling/_filesystem_read.py`：写工具统一入口 `resolve_write_path` 在任何解析/落盘前调用守卫，命中即以 `ARTIFACT_REF_AS_WRITE_PATH` 拒绝（零落盘）；绝对路径与既有 blobs/tool_outputs 重定向不变。
- `agent/contracts/error_taxonomy.py`：登记 `ARTIFACT_REF_AS_WRITE_PATH`（artifact 类、参数可修复）。用例与变异见 TESTS。

原 pending/sent 外发前记 dispatch-started，旧进程活着/不可核验不接管；明确死亡后按查询或稳定键窗口恢复，否则 unknown。progress/final 分身份，飞书仅一小时去重，QQ 继承 Base 默认不支持。续做脚本刷新常数投影；35 文件相关回归 510 passed，十二守卫 190 passed，三变异全杀，完整本地门禁已执行，线上尺寸身份新增 0/消失 55。仅离线 fake process/provider 范围，未验真实渠道/Gateway，须独立初审和 3a 终审后再集成；详见 TESTS。

## SLP-4B stale-waiting 长暂停收口保护（slp4b，2026-10-05；已实现，待审）

- **问题与范围**：定时任务醒来时墙钟可能已跨过 stale grace，但单凭等待年龄与短暂读不到 follow-up 会误把仍有执行者的任务收口。本片以 `875eb7b74` 为基线，仅改 scheduler closeout 与聚焦测试，另外重生成只读常数目录；不改 scheduler repository/service 或 conversation/tooling 实现。
- **修复**：closeout 先按精确 TaskLink `cancellation_scope` 定位 shared/detached ClaimStore lane，检查 claim thread/scope/task/claim_id；live、无法核验、缺身份或读取报错均继续 waiting。匹配的 running claim 仅在 `process_identity_is_live` 明确 False 时视为无执行者。墙钟相对单调钟多走 60 秒只重置缺失确认，冷启动无旧样本；两次缺失、60 秒间隔、unreadable 六倍宽限和 blocked/finish CAS 保持。
- **验证**：stale-waiting 核心子集 39 passed；guards9 190 passed；其余 scheduler 文件组 142 passed，另外 5 个 claim/endtask/store 文件 117 passed。
- **已知隔离**：process-completion fixtures 有 `ValueError: managed process instance is partially bound`（`TestPendingProcessCompletion` 9 项、`test_process_completion_events.py` 7 项），在任务指定 detached 基线 `875eb7b74` 复现同类失败，见 `TESTS.md`；未把它们归因于 SLP-4B。
- **边界**：未做真实系统睡眠、Gateway、TUI/IM、生产部署或沙箱外验收；其余本地门禁与尺寸检查结果以 `TESTS.md` 收尾记录为准。

## 插件事件 thread_ref 统一（tref2/tref2b，2026-10-05，worker/tref2b；待非作者初审）

- `gateway_parts/event_points.py`：`prompt_queued` 在提交时点解析会话线程（与执行路径同一预检入口，`get_or_create` 幂等；解析不出线程时不发事件），`thread_ref` 非空；渠道会话号进 `channel_conversation_ref`；`turn_started` 增加 `thread_id` 参数（由调用方在回合解析后传入）；`command_completed` 用回执的 `conversation_thread_id`；`gateway_event_context` 透传渠道会话号。
- `gateway_parts/request_execution.py`：新增 `_gateway_turn_thread_id`（回合开始前只读 preflight 解析会话线程，与执行路径同一入口；取消/跳过路径不经过；失败留空），`turn_started` 用解析出的线程。
- `gateway_parts/control_operation_service.py`：`GatewayControlOperationReceipt` 新增 `conversation_thread_id`（执行时按冻结渠道身份只读解析一次，多 owner 先物化 owner agent，失败留空；重放/对账不回填旧行）。
- 详见 DESIGN_LEDGER / TESTS 同名节与 `docs/design/PLUGIN_EVENT_HOOKS.md` 第 6 节（事件目录 v2）。
- tref3：`gateway_event_context` 在开关开启后统一拒绝未解析会话线程并记固定原因 `PLUGIN_EVENT_THREAD_UNRESOLVED`；`restart_resume` 与 `provider_transient_resume` 的回合结束事件都标记为 `interrupted`。

## 启动指纹三态比较（starttime3 3a 终审修复，2026-10-05）

- `common/heartbeat.start_time_relation` 是启动指纹比较的唯一三态实现；`start_time_matches` 是它的布尔投影，`scheduler/repository._runner_liveness` 只在 different 时判死，格式不可比（数字 vs macOS lstart）、空串、坏值都按不可核验处理。

## 授权头凭据清洗泛化与转储清洗（rejectdiag4，3a，2026-10-05；随 17o 集成）

- 授权头（含 Proxy-Authorization）任意方案的整个凭据都遮，保留方案名；值边界线性扫描；`{`/`[` 开头的结构原样保留；调试转储落盘前清洗头与正文。rejectdiag/2/3 三个提交随本节一起进 17o（原线基于 17l，挑入时 `request_execution.py` 合并保留 HEAD 的 `fallback_error_code`）。详见 DESIGN_LEDGER 与 TESTS 同名节。

## 供应商拒绝诊断收尾（rejectdiag2，2026-10-05，基于 `54b48b625`；待非作者初审）

- **来源**：rejectdiag 初审必须改项（正文摘要未清洗，服务端回显密钥会原样进回执/落盘/审计）+ 两条小问题（头个数无上限、展示出口没有原因码）。
- **摘要清洗**：`_safe_body_excerpt` 固定"折叠→`sanitize_credentials`（与其它出站诊断同源）→截断"；`common/log_redaction.py` 凭据词表补 `cookie`（`set-cookie` 以 `-cookie` 结尾自动命中）。
- **头上限**：`rejection_headers` 返回 `(headers, truncated)`，条数 ≤16 / 总量 ≤1024 字符，固定名单优先于 x-ratelimit-* 前缀；诊断新增结构化 `headers_truncated`。
- **展示出口**（3a 裁定要显示）：失败提示唯一投影位置是 `user_error`（TUI/IM/CLI 同源）；`request_execution` 失败分支在投影合流后追加"原因码 + 请求编号 + 已清洗的服务端说明"（`provider_rejection_user_notice`），不另开通道；模型可见投影与瞬时族投影键集合不变。
- **error 字段**：`response["error"]` 入账前过同一清洗（它会随 response 落盘并进审计索引）。
- **验证**：见 TESTS「供应商拒绝诊断收尾（rejectdiag2）」；5 个变异全杀；单元 15 条 + 集成 1 条。
- **未验证**：真实供应商 403 端到端（沙箱不连真实 provider）。

## 供应商拒绝诊断（rejectdiag，2026-10-05，基于 17l 头 `6145136a8`；待终审）

- **背景**：17k 上线后 5 个 ChatGPT 订阅会话同分钟收到 HTTP 403 空响应体，回执只有“具体原因请查看请求诊断”，但投影里没有任何原因——`gateway_provider_error_projection` 刻意只暴露 typed `http_status`，诊断无处可取。
- **改法**：新增 `backends/rejection_diagnostics.py`（白名单响应头 + 状态码原因码 + 正文安全摘要）；`_runtime_http_error` 的每个分支（4xx/429/5xx/上下文超限）把 `rejection_diagnostic` 放进异常 details；`gateway_provider_error_projection` 对拒绝族追加 `cause_code` 与结构化诊断，对 429 等瞬时族只追加诊断与原因码（不改文案与恢复语义）；WebSocket 握手 403 走同一 `_runtime_http_error`，自动获得诊断。
- **安全**：只记白名单头（x-request-id/cf-ray/retry-after/x-ratelimit-*/www-authenticate 方案名）；认证、cookie、完整响应头一律不落；正文摘要去控制字符并截断 200 字。
- **错误码**：`PROVIDER_REJECTION_RATE_LIMITED / QUOTA / AUTH / FORBIDDEN_UNKNOWN` 登记进 error_taxonomy（error_code 本身仍是 PROVIDER_REQUEST_REJECTED）。
- **验证**：见 TESTS「供应商拒绝诊断（rejectdiag）」；3 个变异全杀；相关文件与 guards9（12 文件）全过，静态门禁全过。
- **未验证**：真实供应商 403 端到端（沙箱不连真实 provider）。

## G2b 客户端收尾小修（g2bfix4，2026-10-05，基于 g2bfix3 头 `51b3efb20`；待终审）

- **背景**：g2bfix3r 初审给 g2bfix3 判"小问题，可以交终审"：① 解码层 `auth_denied` 置位无直接断言；② 投递线程兜底会每秒一条 warning 刷屏，且 `except Exception` 会吞 `InterruptedError`/`BlockingIOError`；③ `/progress` 对不存在记录回无码 403，与 `/result`、`/input-status` 的"不存在回 404"不一致。3a 采纳服务端做法 A，本批由初审者直接修。
- **② 投递兜底加固**：`_run` 增加 `except (InterruptedError, BlockingIOError): raise` 显式放行中断类（两者都是 OSError 子类，项目里 `InterruptedError` 是真实中断信号）；新增 `_log_loop_error` 按 60 秒窗口对同一异常限频（窗口内只累计次数、下次真正记录时先输出被抑制条数）；KeyboardInterrupt/SystemExit 等 BaseException 穿过兜底并补护栏用例。
- **① 解码层置位断言**：新增直接调用 `_active_turn_input_result` 的五格用例（401/403/带码 404 置位；无码 404、普通 202 不置位），两条既有端到端用例补 `auth_denied` 断言。
- **③ /progress 三态**：`_can_read_finished_request` 由 bool 改三态枚举 `_FinishedRequestAccess`（ALLOWED / NOT_FOUND / DENIED）；`handle_progress` 未找到回 404、无权限保持 403，两者都经 `_denial_body` 补缺凭据码；`_all_user_access`（管理员）分支不变。
- **验证**：见 TESTS「G2b 客户端收尾小修（g2bfix4）」；6 个变异全杀；相关文件与 guards9 全过，静态门禁全过。
- **未验证**：真实 TUI/飞书端到端与真实 Gateway 仍由 3a 在沙箱外复核；本树覆盖解码层、投递循环与 `/progress` HTTP 层。

## jb6联合用例（2026-10-04，WIP，待worker/b5fix9b）

承接sol2 e388b85e7两个联合文件及旧边界。观察空根因为夹具同activation让共用池取错连接，已改独立激活并核event-watch目标三事件。3a将漏账/interactive/无法审批修复交ds6 worker/b5fix9b，本线已撤全部产品改动，两ask的空账本专用strict xfail不吞观察/审批错误。当前29文件589 passed/1缺Node样例skip/2 xfailed；两直接deny唯一行/info通过，完整ask链待修。手工processing不代自动worker/生产入口，详见TESTS。

## 断网时模型调用卡住不超时（hang，2026-10-04，调查阶段结论；产品代码未改）

- 3a 补充的 `pmset` 记录确认测试时段包含 Clamshell Sleep，8 个结构化失败结果均早于完全唤醒；睡眠期间的墙钟跨度不能当作连续运行的超时证据。SSE / 首事件、重试预算与压缩调用各自时钟及 DarkWake 对齐见 `TESTS.md` hang 节。
- 睡眠恢复仍是**未落地后续项，状态：待设计**；风险包括校时/长调度停顿误判、重复计费、重放已提交工具副作用、接受迟到结果，见 `DESIGN_LEDGER.md` 顶部。
- CAB 本机慢滴流复现确认 Compact auxiliary 预算缺口：首事件未传动态预算，慢 body 的非流式调用可超过 `request_timeout`，而主模型被总时长守卫截断。修法和 streaming 总时长取舍待 3a 决定；本轮只补测试/文档，没有改产品代码。

## 插件有限读最低启动读取与 cwd（rdfloor2，2026-10-05，已实现，待 3a 外部复验）

- 按 3a 外部实测补 macOS 根 read-data literal `/` 与链接节点 metadata；hide_home 共用，Linux 精确恢复含祖先别名的授权入口。
- 工厂和同步 run 共用唯一 allowlisted_directory；Darwin 显式传 spec cwd，Linux 保留 --chdir，未覆盖 Popen 前结构拒绝，不扩读写根。最终局部 20 passed、1 skipped，新两变异抓住；十一适用守卫 187 passed（基线缺第十二）。原真实测试仍失败/超时，基线同点复现；新版本真实插件/Gateway、getcwd/import 未验证。见 TESTS，不称生产可用。

## G2b 拒绝路径的客户端收口（g2bfix2 + g2bfix2b，2026-10-04；9b 终审通过，已并入 step17j）

- 强制档下 401/403 是确定性鉴权拒绝，客户端不再按暂时性错误处理：飞书轮询把 auth 类隔离转成一条用户可见的失败回复再写 quarantined 终态（其它隔离保持静默），`/ask` 提交把 401/403 收口成 G3 同款 credential_error 而不是无上限退避；TUI 插话按 REJECTED 处理并提示重启，持久 outbox 条目收终态、重启后不重发。
- 判据只用状态码与结构化 `error_code`（g2bfix1 约定 `LOCAL_CREDENTIAL_REQUIRED`）；5xx/429 等暂时性错误照旧退避重试。

## G2b 读路径补最后一处：归档读不出的 403 也带缺凭据码（g2bfix1c，2026-10-04，worker/g2b-denial-server-fix2）

- g2bfix1br 初审全面 grep 时查出：`_send_archived_terminal_result` 的 `load_error` 分支（归档文件存在但读不出）仍是裸 `_send_json(status, body)`，与已修的三处同在降匿名读路径上。
- 本次一处改动：`handler._send_json(status, body)` → `handler._send_json(status, _denial_body(handler, body))`。状态码、`error`、`request_id` 与管理员侧 500 + `result_load_error` 全不变——该格普通用户恒走 403，加码分支不可能命中管理员。
- 用例 21 → 23；变异 1 个（退回裸 `_send_json`）被抓。详见 TESTS.md 同名节。

## G2b 读路径补齐：/result 自判 403 也带缺凭据码（g2bfix1b，2026-10-04，worker/g2b-denial-server-fix）

- g2bfix1r 初审发现：`/result` 自己判的两处 403（队列记录损坏、队列记录属于别人）和归档终态那处 403 仍是手写裸 403，没走 `_denial_body`——同一条降匿名读路径上 `/progress` 带码、`/result` 不带，客户端仍分不清"没带凭据"和"真越权"。本次把这三处改成 `_denial_body(handler, {...})`。
- 状态码、`error`、`request_id` 全部不变，只在"强制档 + 回环 + 没带凭据"这一格追加 `error_code`。`/control-status` 的 403 保持裸返回（它前置已挂 `require_trusted_source`，没带凭据到不了那一支）。
- 用例 16 → 21；三个变异全红（两处 pending 403 退回裸、归档 403 退回裸、`_denial_body` 去掉判据）。详见 TESTS.md 同名节。

## G2b 本机凭据缺失的结构化拒绝码（g2bfix1，2026-10-04，worker/g2b-denial-server，待初审）

- 强制打开 `gateway_require_local_credential` 后，"回环 + 没带凭据"这一格的拒绝体加 `error_code: LOCAL_CREDENTIAL_REQUIRED`（状态码与既有 error/message 不变）。理由是 G2b 上线时客户端要能区分"本机客户端没换代码/没带凭据"（重启即可）和"远程来源真的越权"——只看 403 分不出来。
- 两类入口都覆盖：挂 `require_trusted_source` 的端点由中间件补码；`/progress`、`/input-status`、`/result` 三个不挂该闸、改为降匿名后由端点自判 403/404 的读端点，经共享 `_denial_body` 补码。判定只读结构化事实（强制档位、对端 IP、凭据比对结果），不解析路径或文案。
- 回环带错或过期凭据同样带这个码；远程不可信来源、来源未知不带；开关关着（迁移档）行为完全不变。

## B4 直接隔离与一次性诊断（b4gs，2026-10-04，待非作者复审）

- 直接上下文构造故障回归杀掉 ds2 存活的 M2；启用后的装配异常统一固定原因 warning，进程级锁+集合去重，不带配置值、正文或 traceback。关闭/未知开关静默，合法归属过滤不告警，坏日志 sink 不改变业务。
- 六份 plugin_event、managed_gate、十一份 guards9 合计十八文件 349 passed，六变异全部抓到且磁盘字节未变；工具局部导入故障的诊断也补了红→绿。生产与 B7 未验，完整命令/门禁见 TESTS。

## B5第5段与六条初审小项（b5s5，2026-10-04，已实施、整体WIP待复审）

- 接b5r `65f47f2c6`，三方叠源 `ff5d761d9..d517a8b7b`；原唯一审批、共用池及handler观察顺序不变，未新增Gateway服务或路由。
- 主claim换轮/子DONE后等待零轮询收口，resolve独立重查claim/attempt；I4门引用每个字段和参数哈希保持同源，新调用身份不继承旧批准。六项和变异回执见TESTS。
- rm-guard决定经真实执行器/归档/临时权威库由原info展示读取，组合三项转正；最终27文件563通过，完整11文件guards187。无交互混合门保真实deny、不误计无法审批。真实启用、TUI/IM/Gateway未验证，b4g保持17j保留点，由3a先叠再收本线。

## B5第1–4段迁到17j（b5r，2026-10-04，迁移已实施、整体WIP）

- 基于 `ebe621d87` 三方应用 `b6ede99e0..ff5d761d9`；B3/B4唯一事件hub与共用池原装配保持，只追加B5读取现有server池的入口，不造第二池。
- 原审批桥/轮/消费者继续守插件强制确认，17j动态审批读取与停机前后复核保留。B5宿主decide后只收紧，拒绝不发B4工具事件；sol2两处事件上下文配置读取保留17j，由3a后叠。
- 26相关+10guards回归678通过、13失败、5准备错误、1严格xfail；18项在真正17j基线同样失败。第5账本写入由ds2迁移、3a后叠；真实Gateway/TUI/IM和宿主启用未验证，详见TESTS。

## B4 全入口观察装配隔离（b4g，2026-10-04；ds2 初审可以挑入，已并入 step17j）

- 提示入队、回合开始/收口与命令观察统一安全检查开关，缺配置/getter/字段/装配异常不发事件、不反噬业务；关闭不读取请求、回执、响应或 owner。worker owner 同源门不变。
- 原 experiment 两个 HTTP 入队老例、正常真实 HTTP 与 Gateway 事件回归均纳入 33 文件 803 passed/2 skipped；跳过与未验边界见 TESTS，未动生产服务。

## 宿主私有 JSON 写保持 0600（sclk3，2026-10-04）

- `gateway_parts/daemon_metadata._write_json_file`（PID 记录 / 运行时状态 / 停止请求 / scoped lock 心跳刷新）临时文件按 0600 排他新建再替换，上级目录改 `ensure_private_dir`；修 9b 复核 sclk2 时发现的“刷新后锁文件变回 0644”。

## 私有写整包 9b 终审修复（pbfix，2026-10-04）

- `gateway_parts/io.write_json_file`、`scheduler/repository` 的建目录点改 `nofollow_fs.ensure_private_dir`（缺失段逐级 0700、已存在一律不动）。
- 锁只剩 5 处调用方，"找最近的已存在祖先"循环收进 `nofollow_fs.split_existing_anchor`；`open_private_lock_beneath_tightened` 加 `hasattr(os, "fchmod")` 守卫（Windows 无此函数不再抛 AttributeError）。
- 详见 `02-progress.md` 同名节与 `TESTS.md`。
## Gateway scoped lock 收私（sclk，2026-10-04，worker/scoped-locks-private，待复审）

- `gateway_parts/scoped_locks.py` 建锁文件与锁目录改走 `common/nofollow_fs.open_private_lock_beneath`：新锁文件 0600、新锁目录 0700（不再跟 umask 走），已存在的目录一律不改权限；`O_CREAT|O_EXCL` 的"已存在即失败"互斥语义由该函数新增的 `exclusive=True` 参数保留。
- 同批核对：`agent/task_progress.py:79` 是普通状态原子写（非锁创建点）；`concurrency/optimistic_lock.py:28` 是子代理工作区任务目录（非私有状态目录，未改）；`user_space/run_workspace.py:137` 是白名单集合（非创建点）。详见 DESIGN_LEDGER 同名节与 TESTS。
## Gateway 写入点私有写第三批（pw3，2026-10-04；pw3r 已搬到 17j 头 `35b1647e8`，待非作者初审，之后交 9b）

- 旧 /ask（无幂等 ID）inbox 写入 → `write_private_json_file_atomic_no_newline(sort_keys=False)`；流事件追加 → `append_private_text`、chunk 目录 0700；adapter outbox 三处 → 已私有的 `write_json_file_atomic`、adapter 五目录 0700；adapter_late 迟到登记追加/重写 → 私有 append/原子；message_repairs → 已私有的 `write_json_file_atomic`；scoped lock 由 17j sclk 覆盖（本批未重复改）。
- 格式与读取路径不变；建目录口径（显式准备目录已改用 pbfix 的 `nofollow_fs.ensure_private_dir`）与保留项见 DESIGN_LEDGER 同名节。

## G1 加固（2026-10-03，g1h，worker/g1-hardening，待 9b 核对）

- 真实 `home_paths` 合同作为凭据根来源；路径只经 `agent_home_root_for_owner` 从 owner home 推导并与 `home_paths.root` 核对。缺失属性是 `agent_contract`，没有 Agent 则 `LOCAL_CLIENT_CREDENTIAL_NO_DATA_ROOT`，不会从队列目录写入。
- G1 写锁、目录校验、读与原子写复用 no-follow 文件系统原语；目录符号链接在生成、锁文件写入或 chmod 前拒绝，既有权限错误不自动修复。验证命令与未覆盖边界见 TESTS.md 同名节。

## owner 维护挂历史悬挂 run 一次性补收口迁移（rcb，2026-10-04，分支 `worker/run-closeout-backfill`，已实现，已并入 step17j `39350230a`）

- Gateway 的 owner-maintenance 循环（`cli/gateway_loops._start_owner_maintenance_loop` → `user_space/owner_maintenance.run_owner_retention_if_due`）在跑 retention 的同时多做一步：对每个 owner home 的 runtime.db 执行一次历史悬挂 run 补收口迁移（`runtime_db/run_closeout_backfill.apply_run_closeout_backfill`）——把 rco 修好主链路前停在 created 的 run/task_run 按结构化分族补到终态。
- 迁移只执行一次（记录写 runtime.db metadata 的 `run_closeout_backfill.v1`，重复调用空操作；处理幂等，崩溃后重跑只补剩余）；判定与分族只读结构化字段（attempt 静止、无未结算操作、无活跃锁、结束超过 6 小时宽限；不可续跑族→failed、取消族→cancelled、可续跑/等用户族不动；recovered→cancelled、runtime_reason=attempt_recovered）；每条写 `run_closeout.backfilled` 审计事件，task_run 用树终态 CAS 补关。
- 回执写进 `O/data/maintenance.json` 的 `run_closeout_backfill` 键；只读预览 `preview_run_closeout_backfill(db_path)` 供生产副本核对数字。测试与门禁见 TESTS.md 顶部。

## 宿主侧抓取工具屏蔽本机 Gateway（G6，2026-10-03，luna1g6，`worker/luna1-g6-fetch-port`，ae 复审修正中，待复审/9b 终审）

- `tooling.web` 每跳读取 G4 的 `gateway_bound_ports()`，并合并正数 `gateway_port` 配置后备；端口 0 或无端口事实时 G6 不适用，端口无法读取/不合法时只拒确认的本机目标。
- 目标端口命中后用无缓存 UDP bind 分类解析 IP；成功表示本机，`EADDRNOTAVAIL` 表示非本机，其他错误为无法确认并拒绝。`web_fetch` 在每跳从调用副本当前属性重建私网授权，DNS pin 与重定向复查不变；不附本机凭据。
- G6 是宿主抓取层保护，不与 G4/G5 OS sandbox 的 `gateway_isolation` 状态关联；在 G4/G5 unavailable 时它不阻止模型从 `run_command` 连接 Gateway。详见 `TESTS.md` 的本轮结果与限制。

## 响应文件与终态归档的轮询去重改用文件代次指纹（mtc，2026-10-03，分支 `worker/mtime-cache-fix`，待 3a 复审）

- 起因：`response_renderer` 两个 when-ready 入口（`read_gateway_response_file_when_ready`、`read_gateway_terminal_response_file_when_ready`）
  的 `GatewayResponsePollState.stat_signature` 只看 `(mtime_ns, size)`，同时间片的原子替换会被当成“没变”而漏读一次；
  与子代理 `task.json` 事故同一类根因。
- 改动：签名改为 `common/cache_freshness.cache_stat_signature` 的五元指纹 `(dev, ino, size, mtime_ns, ctime_ns)`；
  即使指纹相同，mtime 距现在不足 `CACHE_TRUST_AGE_SECONDS`（2 秒）也一律重读（窗口内重复读取是幂等覆盖，
  CLI/chat 轮询循环拿到同样的终态只会再收口一次同样的结果，不会重复展示或重复收口）。
- 已知边界：窗口内对同一代文件会多读一次（代价是一次文件读取），换来确定性；窗口外行为与原来一致。
- 测试与变异见 `TESTS.md` 顶部同名节；真实 Gateway/TUI/飞书轮询未验证。

## 私有写只动自己建的东西（pdp，2026-10-03，分支 `worker/private-dirs-policy`，基于集成头 `3a42f457d`，9b 终审通过（含 pbfix 修复），已并入 step17j `2ad257314`）

- `common/json_io._ensure_private_dir` 改口径（3a 裁定，与锁收私 ds8 同口径）：缺失目录按 0700 新建（no-follow 逐段），已存在的目录一律不改权限。
- `gateway_parts/io.write_json_file`、`scheduler/repository` 的建目录点改 `mkdir(..., mode=0o700)`；Gateway 队列目录（inbox/responses/history 等）此前由普通 mkdir 先建、靠私有写收紧，现在建出来即 0700；已存在的目录（含用户指定路径）不再被收紧。
- 已知边界：inbox 的 `.lock` 文件会随请求累积，本次不改，清理留给 owner 维护后续项。

## Gateway 队列与通用 JSON 写入口私有写入（pw2，2026-10-03，分支 `worker/private-writes-batch2`，9b 终审通过（含 pbfix 修复），已并入 step17j `2ad257314`）

- `gateway_parts/io` 的三个通用写函数 `write_json_file_atomic` / `update_json_file_atomic` / `write_gateway_request` 改走私有原子写（目录 0700、文件 0600、存量宽权限下次写入收紧），内容逐字节不变（新增不带尾换行的私有原语以保持原格式）。
- 42 个调用方已逐个核对，写的是 Gateway 根下的宿主运行数据：请求队列（inbox/processing/done/failed/responses）、会话与任务存储、控制面/租约/实验记录状态、adapter 状态、停启请求与交接状态。读写方（TUI、适配器、派活工具、后台服务）都是同一个系统用户，收紧到 0600 不影响它们。
- 调度器历史账本 `scheduler/repository` 与任务 `timeline.jsonl` 同批改私有追加。用例与变异见 [TESTS](../../../TESTS.md)。

## 写锁 sidecar（.wlock）同批收私 + 初审三条小问题（lkf，2026-10-03，分支 `worker/ds3-lock-private`，基于 `199879045`，已实现，9b 终审通过（含 pbfix 修复），已并入 step17j `2ad257314`）

- **背景**：ds1（lockr）对 ds3 的锁收私交付做初审，结论「必须改 1 + 小问题 4」。3a 采纳后范围收缩：
  `gateway_parts/io.py` 的 `_locked_file_path`/`_open_lock_handle` 由 **ds9 的 `worker/private-writes-followup` `17dc9781b`** 负责，
  本分支不再动 io.py 的锁，3a 合并时用 ds9 的版本；本轮只收本分支归属的另一处旧写法。
- **本轮的必须改**：`gateway_parts/daemon_metadata._flocked_sidecar` 的写锁 `.wlock` 原来用 `lock_path.open("a+")`，
  按 umask 落成 0644（初审实测；父目录若是 Gateway 运行目录 0700 尚可，父目录一宽即可被同机他用户抢 flock）。
  现改经 `_open_private_wlock_descriptor` → `common/nofollow_fs.open_private_lock_beneath_tightened` 拿 fd：
  文件 0600、缺失目录按 0700 新建、已存在的目录一律不动（lkp 2026-10-03 修正，见 DESIGN_LEDGER 顶部）、
  锁叶子是符号链接或非单链接普通文件时抛 `NoFollowPathError`（不再静默跟随）、
  已存在的 0644 wlock 下次加锁即自愈收紧；只 flock 不写内容。阻塞加锁语义与 Windows 降级告警保持不变。
- **非阻塞语义用例**：`try_gateway_turn_transition` 走 `try_locked_file_transition`（线程锁 `acquire(blocking=False)` +
  `_try_flock_exclusive`），与阻塞入口 `gateway_turn_transition` 是两套实现。补 3 条用例钉住：锁被占用时立即返回 False、
  空闲时取得 True、持有者释放后可再次取得（`tests/test_gateway_io.py::TestTryGatewayTurnTransition`）。
- **初审三条小问题**：①TESTS.md 提交 2 的变异计数改准（实际是有 1 个被抓住，原来写成「2 个」又把第 2 个标「不适用」）；
  ②`memory/daily` 措辞改成「首次写入前有短暂的 0755 窗口，写入后是 0700」（现状：`DailyMemoryStore.__init__` 的 mkdir 按 umask，
  第一次 append 时 `_ensure_private_dir` 才收紧）；③两条已知边界写进台账（见下）。
- **已知边界（初审风险 2、3，3a 要求写进台账）**：
  - 锁路径的「向上找最近已存在父目录」会**穿过更高层的符号链接**：`_open_private_lock_descriptor` 系列先把绝对路径拆成
    「最近已存在的父目录 + 其余段」再交给 no-follow 原语，所以直接父目录是符号链接会被拒绝，但更高层（祖父级）是符号链接时
    锁会被建到那个链接指向的真实目录里，而不是报错。lkp 2026-10-03 已补用例钉住这条路径的权限行为（经符号链接进入的已存在目录权限不变），改这里的人要知道。
  - `open_private_lock_beneath_tightened` 的 `fchmod` 失败被 `except OSError: pass` 吞掉：设计上是「不让收紧失败拦住拿锁」，
    但因此「自愈没生效」在运行时完全不可观测——存量锁有没有真的收敛、下一次启动是否仍是 0644，没有任何埋点或 `/status` 口径能回答。
    只看最终收敛效果时需要另加只读计数。
- 测试与变异结果见 TESTS.md「三套锁写法统一成私有」一节的补充段。

## G2b 服务端强制：开关打开时回环无凭据按匿名（2026-10-03，g2b，worker/g2b-enforce，已实现，开关默认关，9b 终审通过，已并入 step17j `32551798d`）

- 开关 `gateway_require_local_credential` 打开后，鉴权只认有效本机/配置凭据：回环不再自带信任、`peer_ip` 拿不到按不可信、不带/错/空凭据回环请求降匿名（不认身份头、绝不给管理员），要身份的接口照原规则拒绝；开关关行为与 G2a 完全一致。
- 启动 fail-closed：凭据不可用（损坏/权限/数据根不可读或不可生成）时拒绝启动并给结构化原因码（`GatewayLocalCredentialRequired`）；凭据缺失仍是 G1 的「缺则生成」正常路径；开关关保持降级启动。
- 插件令牌路由（`/plugin-host/query`）先验 `X-Plugin-Host-Token`，有效即放行、不要求客户端凭据；令牌无效才回落原来源检查。
- TUI 启动预检（3a 插话）：`make_gateway_chat_client` 构造后调 `preflight_gateway_credential`，开关开且凭据不可用时拒绝启动并给原因码；开关关保持降级。
- 判定按路由模板（不是原始路径）、令牌常数时间比较；降级 warning 去重是进程级、有意的（凭据修好又坏时同一原因不再重复提示）。
- 已知边界（be 四条）：0600 凭据多挡的是非 Full Access 模型命令与其它系统用户；`submit_gateway_ask` 文件队列入口端口门管不到、靠文件权限自己把关、本次不改；插件令牌路由不受影响；`peer_ip=None` 不可信。详见 GATEWAY_LOCAL_TRUST 第 4 节与 DESIGN_LEDGER。
- 测试：19 项新用例 + 相关回归 13 文件 + guards9 全绿 + 5 项变异全抓；命令与结果见 TESTS.md 同名节。真实 Gateway/TUI/IM 与生产迁移未验证。
## 老格式插件权限管理展示（2026-10-03，opp，第一段 WIP）

## 老格式插件真实启用回归尾补（2026-10-04，opp4，WIP）

- 五文件原21条真实启用用例改按完整权限命令及授权请求身份确认，运行事实取嵌套runtime；宽权限仅在各自测试中显式选择，产品默认true不改，restricted缺B7继续拒启动。原成功/active、业务、沙箱写限制和退出/UNKNOWN判据保留。
- ds8准备前零prepare、撤旧前安装CAS零retire补专门时序用例；9b指出的跨方法刷新不变式写入原函数注释。结果与外部复核断点见TESTS。
- 第三段终审通过是3a/9b外部证据；B7第四段须逐次启动核事实与permission_json一致并覆盖候选/业务/面板/重连。本次未接B7，不降低默认，不拆v4上线，整系列等接线后同批17j或整体17k；当前真实链/OS/渠道未验证。

## 老格式插件权限确认漂移与 ds1 意见（2026-10-04，opp，第三段 WIP）

- 旧确认首句“启用前需要你确认”保留，后接完整管理员 R/W/N/E 段；原 C10 两条有效断言不改。基线取 origin/main/本分支的 merge-base `22e02c668` 定向实测两例通过，当前格式修复后相关范围含 C10 全文件通过，不称既有失败。
- 真实管理/HostCommand 在工具构造后再核路径/程序/解释器，候选准备、连接/发现及清理后发布继续核原固定授权；旧码遇合法漂移重给下一身份完整预览，无效根先拒、撤旧前核安装；退出未知保持 UNKNOWN、不发布。显式授权请求与前缀、非管理员携授权负例及原 release 提交事实补齐。
- 原客户端及 IM/HTTP handler 的32根长回执、原授权请求回填和重送合同已验证；实际 TUI 渲染/飞书分段送达和送达门未验证。相关337项/guards173项与八处单变异结果见 TESTS；B7/真实三路/OS/G2b/桌面/生产回滚及本段非作者/9b仍待，不可直接部署。

## 老格式插件权限管理与确认（2026-10-03，opp，第二段 WIP）

- 原 PluginManagement 的 list/info 调用 `plugin_permissions.display`，TUI 与飞书仍沿同一管理服务；管理员显示有限根/网络/程序前缀，普通身份仅状态，不新增接口或凭正文提升角色。
- 仅显式旧 v3 已启用激活显示“兼容中（重新启用后按新规则）”；缺授权不推导兼容。新授权策略与“OS 待 B7、隔离未验证”分开显示，不能说真实链路已经隔离。
- 原 `/plugins enable` 接四维参数、同源完整预览/下一授权身份与确认命令，沿 HostCommand 原请求账重送/查询；enabled 老进程不再直返，完整确认后撤旧、原退出未知不准备新代。新默认实际从 YAML 经管理上下文进入启用执行器，restricted 不因默认关而降级；B7 未接只拒候选，不宣称隔离。
- v4 表对17i不可读，会fail-closed；新运行时独立v3导出/损失确认及旧读取回归见设计稿6.4。真实 TUI/飞书、长预览完整送达、生产回滚、OS 退出及 B7 三路接入未验证，本段仍不可直接部署。

## G3 返工：凭据读不到时按 G2b 开关降级，不再提前拒绝（2026-10-03，g3f，worker/sol1-g3-clients，返工完成，待复审）

- 起因：现在是 G2a 阶段，服务端只计数、不拦；客户端在凭据读不到时发 HTTP 前就拒绝，等于提前做了 G2b。新 TUI 连上还没生成凭据的旧 Gateway（部署窗口）、或凭据权限被人改过时，TUI/飞书适配器/插件命令会全断。
- 改法：`client_credentials.GatewayClientCredentials.headers()` 读凭据失败时按新开关 `gateway_require_local_credential`（默认 false）分流——开关关（G2a）返回空头照常发送（服务端计“无凭据”），并记一条只带 G1 原因码的结构化 warning，同一原因同一进程只记一次；开关开才维持原行为，在网络请求前抛 G1 原因码、零请求。非空 `gateway_auth_token` 优先、direct 不读凭据这两条不变。
- 客户端与 Gateway 读同一份 `AgentConfig`，口径一致；开关是 G2b 上线闸，强制阶段稳定后连同旧分支一起退场。
- 测试：三类原因 × 开关关降级/开关开拒绝 × TUI/CLI/IM 全绿，另含 warning 去重、IM durable 两态、插件三运输、Goal 编辑器；见 TESTS.md 同名节。真实 Gateway、真实渠道与旧客户端迁移未验证。

## G3 本机客户端附凭据（2026-10-03，sol1c，worker/sol1-g3-clients，已实现，待 9b 终审）

- TUI/CLI 的原 GET/POST、控制/控制对账、插件目录/面板/交互命令流，以及 IM 的 ask/四条对账，在现有身份头入口加唯一 X-Gateway-Token。凭据只经 G1 load_local_client_credential 取，不生成、不修文件权限。
- gateway_auth_token 非空时沿配置部署合同只发该值，不先读本机凭据。缺失/权限/损坏拒绝且带 G1 原因码与安全处置提示；插件/Goal 不混成未知执行，IM durable 未发送故障只回复一次，不重放 POST。
- 仓库五类 HTTP 验收脚本也接原身份头；公开 metrics 和 R1-02 代理健康不读/不带凭据。文件队列客户端、本地 direct、浏览器、仓库外工具不改。
- 临时数据根、随机端口假服务和四项逐次变异有验证；真实 TUI、IM 平台和生产迁移未验证。G2a/G2b 不在本分支，凭据还不强制；详见 TESTS 与 GATEWAY_LOCAL_TRUST。

## G1+G2a 本机凭据与旧客户端观察（2026-10-03，sol1g，已实现，待初审/9b 终审）

- 数据根 secrets/ 下凭据缺失才生成；私有原子写后严读，已有损坏/权限不对就报结构化错误，不轮换。load_local_client_credential(data_root) 是宿主客户端统一读取接口。
- HTTP启动先用 canonical home_paths.root 准备凭据，再绑定监听；不进环境、日志或状态。插件沙箱 H2 同时隐藏凭据文件与 secrets 目录，开关关时插件与宿主同信任域。
- G2a 已实现：两种 Gateway 凭据按原身份处理且不计数；无凭据回环仍按原规则放行，只在 credential/admin 档按实际路由模板累计。公开 `/status`、`/metrics` 与插件令牌 `/plugin-host/query` 不计。
- `/status.uncredentialed_loopback_by_endpoint` 是本次进程启动以来的模板 → `{count,last_at}`，不含请求编号或身份；无中间件档保持原单机行为。观察账不持久化，不能仅凭重启后的空账判客户端迁移完成。
- tmp_path 与随机端口组件验证、五项独立变异见 TESTS；真实客户端和平台隔离未验。G3由集成者另派，G2b强制/端口拒绝尚未实施，不能称安全缺口已闭合。

## M1 B4 真实 HTTP 与提示 owner 尾补（m1b4，2026-10-04，已实施，待复审）

- 提示入队观察复用 worker 的结构化 owner 解析；local/tui 其它用户不再按频道白名单投给基础 owner。开关先检查、未知不发，不创建用户 Agent。
- 真实随机回环 HTTP 服务、扫描 worker 认领与原终态链新增三例，主用户三事件顺序/精确字段，两个其它 owner 无主用户观察；finally 验证测试服务与新线程清理。修前两负例红、修后聚焦两文件 19 项绿，源码变异抓到，最终门禁见 TESTS。
- 仅隔离 echo/握手假插件；生产服务、B7 与 TUI/IM 未验证。luna6 完整初审尾补待复审，不改其审查结论为已通过。

## M1 B4 拒绝组合尾补（m1b4，2026-10-03，待非作者初审）

- 真 Gateway/Agent/工具链保留正常及类型错误，补策略拒绝和原交互文件桥用户拒绝；canonical 精确码/阶段/handler 与零工具事件断言通过，聚焦四文件 78 项通过，收尾见 TESTS。
- ds9 提前初审无必须改；装配关闭和观察输入不带参数有独立用例；B3 非提示剥正文仅一处实现改动。turn 每次真实执行一对，不跨重启去重，真实生产与授权正文链未验证。

## M1 B4 请求身份续段（m1b4，2026-10-03，WIP，待交叉初审）

- 主/子/决策装配已接生产 Registry；J16 自动执行和审批重入携带宿主 actor。子代理用真实创建/激活父链及生产 recovery 验证，不再只测执行器接缝。
- 真 Gateway/Agent/原生工具循环与控制操作向 B3 握手假插件送齐六事件；默认不带正文。拒绝组合的假模型错误码断言尚失败，保留用例待查，不能写全绿。
- 原 22 文件加 4 新相关文件与 guards9 输出 555 passed/1 failed；本段尺寸差集新增 0、消失 17。真实网络、真实插件启用及非作者正式初审仍未验证。

## M1 B4 Gateway 事件点续做（m1b4，2026-10-03，WIP，待复审）

- 指定变基至 `0ae0efe5e`；原定向清单当前 492 项全过，尺寸差集新增 0、消失 17。
- 提示首次成功排队、回合执行开始/收口、新控制 completed 回执已接 B3 发布口；原幂等/审批/租约顺序不变，事件点不读取安装表、不等待插件。
- `test_plugin_event_gateway.py` 与投影、控制操作、请求异常回归共 121 项通过；模型边界使用离线替身，不宣称真模型或真实 Gateway 验收。
- 工具三来源生产装配及假插件六事件组合仍待后续段；多用户提示入队尚无冻结 owner 时保守不发，状态仍为 WIP。

## 回合失败后收回在途模型调用（luna3a，2026-10-03，待初审/9b 终审）

- **已完成**：wall-clock 失败时 abandon 原账本后通知精确 worker 中断，并按既有 1 秒窗口 drain；SSE/Responses WebSocket 取消直接关闭本次 socket，WebSocket 请求发送另有首事件预算；`/status` 由既有模型账本投影在途调用数和最老年龄两个数字。
- **解决的问题**：回合已向用户失败返回，但底层模型线程仍等网络数据、账本卡在 started/first_token 的状态；现在各传输读取超时后收口调用记录，回合放弃时主动取消底层连接。
- **下一步**：由另一 my-agent 会话初审、9b 终审；系统 DNS `getaddrinfo` 的 OS 级可取消性请复审方保留为边界。
- **已跑测试**：11 个直接相关文件执行至 100%、退出码 0；guards9 清单（含 `test_packaging.py`）至 100%、退出码 0。具体命令见仓库根目录 `TESTS.md` 同名节。
- **未跑测试**：按请求不跑全仓 pytest；未启动 Gateway、连接真实模型或真实网络。
- **风险**：同步系统 DNS 解析没有本请求级取消句柄；若解析器本身永久阻塞，不能保证模型 worker 在 1 秒 drain 内退出。
## M1 B5 第4段（2026-10-04，接471b7b4fc，整体WIP）

- 原用户决定进入runtime_approved_actions，唯一执行器自行核对引用六身份与鲜活安装；auto/宿主不要求确认也能跳当前已批门。主/子六字段分别变更后重新发布确认，旧批准不进入新调用；等待换代的ask/deny不贴已应用批准。
- 用户拒绝保留APPROVAL_REJECTED/未执行且回执带清洗后的插件/原因。当前539项含完整十守卫通过，六有效变异；实际TUI/IM/Gateway未验，第5由ds2做，不可上线。

## M1 B5 第3段主/子与 I4（2026-10-04，本地隔离验证、整体WIP）

- 执行器原引用接canonical主claim/子attempt、notices和所属用户决定；两身份四自动批准模式仍挂确认，不写旧授权，无消费者明确插件无法审批。
- child旧确认跨恢复轮红测后，在原scope/审批行冻结execution_attempt_id；与main claim同样由展示、决定和等待复核，不改旧schema/路径、不另建批准源。
- I4真实请求处理/重排入口+宿主对象重建、死claim观察、停机故障注入验证再征询；联合489项含完整十守卫通过。实际Gateway重启/TUI/IM未验，第4未做，第5由ds2独立树并行；不可上线。

## M1 B5 第3段执行端（2026-10-03，部署窗口WIP）

- 原审批链附执行器JSON引用，同源前缀、仅本次/拒绝；StreamApprovalRequestOptions与等待入口一样固定选项，五点先守门。
- 隔离执行器→原轮审批→Gateway首次回归468通过含完整十守卫；真实TUI/IM/主子/I4未验，精确重跑/账本未做，不可上线。

## M1 B5 第 3 段消费端守门（2026-10-03，m1b5，部分实施、整体 WIP）

- StreamApproval 和 permission_bridge 等待自主提供者之前使用同一 plugin_gate_required；已有会话/长期授权不能跳过插件要求，也不把本次决定写入旧授权。
- ToolApprovalWaitOptions 收拢固定等待选项，原默认常量与用户取消/精确决定优先级保持；后台主/子路径使用同一合同判定。
- 执行端尚未附加 plugin_gate_ref，前缀、选项和无人审批回执仍待接线；本次仅消费端反证，不是 TUI/IM 或完整链验收。

## M1 B5 第 2 段：共用池提供方（2026-10-03，m1b5，组件已实现、整体 WIP）

- 组合根只注入读取当前 Gateway 唯一 B2 池的提供方；不启动/停止 Gateway，不建立第二池，权限视图及同进程子代理共用接线。
- 不经 Gateway 时提供方返回无通道，匹配插件按 ask；已停止的 server 保留 B2 的终态，不能偷偷建新池。
- 征询按 acquire→request 刷新使用时间，并校准 B2 revoked：只有安装快照证明停用/换代才作废，通道不可用但激活仍在必须确认。
- 组件三文件 105、guards9 十文件 172 项通过；真实插件启动/沙箱、TUI/IM 未验证。第三段双审批入口仍待实施，不把本段当生产可用。

## owner 维护新增 memory_archive 权限收紧（luna3，2026-10-03，分支 `worker/luna3-archive-private`，已实现，待 9b 复审）

- Gateway 的 owner-maintenance 循环（`cli/gateway_loops._GatewayOwnerMaintenanceController`，默认每 60 秒检查、按 owner 的 `retention.json` 区间到期，默认每天一次）在跑 retention 的同时多做一步：
  `user_space/owner_maintenance.run_owner_retention_if_due` 调 `memory_archive.storage.tighten_memory_archive_permissions`，
  把该 owner `memory_archive/` 下已有文件收紧到 0600、目录收紧到 0700（只收紧不放松、不跟随符号链接、失败按原因码计数）。
- 回执写进 `O/data/maintenance.json` 的 `memory_archive_permissions` 键（`tightened_count/files/directories`、`failed_count`、`failure_codes`、`symlink_skipped_count`）；
  归档目录不存在时全零；导入或整体失败只写 `error` 字符串，不影响 retention 主流程与维护状态写入。
- 详见 DESIGN_LEDGER「记忆归档目录收紧权限」与 docs/modules/memory。

## 模型回合重试总时长上限（修法 B）返工：到上限保留原异常类型（ds1b，2026-10-03，分支 `worker/ds1-turn-retry-cap`，基于 `claude/3a-step17h` `880aee17b`，9b 终审通过，并入 step17i）

- 到上限不再新建 `ProviderTransientError`：给触发判断的原异常就地补 `error_code=PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED`
  与 `retry_budget_seconds` 后原样重新抛出。后台 claim 结算、子代理失败类型、Goal 的 `usage_limited` 判定与"跑满阶梯"完全同口径
  （返工前到上限会被当成 transient 释放 claim、唤醒后重跑，子代理失败类型也从 PROVIDER_TIMEOUT 变成 TRANSIENT_ERROR）。
- 收口时经 `_emit_retry_notice`（final）发一条"已到自动重试的总时长上限、本轮不再重试"的进度提示；用户可见文案在
  `gateway_parts/request_errors.gateway_client_error_message` 与 `agent/runtime_errors._provider_supply_template` 按结构化码登记，
  不再说"系统会自动退避重试"；`contracts/error_taxonomy` 登记同一码。
- 配置解析与注释对齐：坏值、NaN、负数都回落默认 1800 秒，只有 0 表示不限。
- 已知边界（3a 裁定）：子代理重派上限（`provider_transient_redispatch_limit`，默认 8）不因本上限收缩，最坏耗时≈重派上限×总时长上限，另立一项处理；
  次数耗尽时 `runtime_errors` 的"会自动退避重试"文案同样不准，属原有行为不在本次范围。
- 测试与变异结果见 TESTS.md"修法 B 返工"。

## M1 B1：订阅静态合同与确认码（2026-10-03，本地已实施、待集成）

- Gateway 原插件管理入口仍消费 `PluginManifest` 和原启用确认链；v8 四项订阅/权限事实加入确认码，不新增控制命令或启动 Gateway。
- 除声明、构建和权限预览，B1 按 ae 意见补过渡关闭门：v8 安装允许，启用在确认前返回 `plugin_events_disabled`、`not_started/not_committed`；不创建环境计划。B7 须替换该拒绝与计划排除，接入真正开关、local/main、强制沙箱。事件投递/握手归 B2/B3，事件点归 B4，不能把 B1 当完整事件能力。
- 3a 2026-10-03 两条裁定已追加实施、交 ae 复审：观察正文仅提示文字；工具参数只经精确 full 收紧门；v8 非空订阅可独立贡献，旧版本规则不变。
- ae 意见修订的合同 125 项、常数目录 11 项及 --check 877 项一致已有本轮证据；新增关闭门变异被抓到。ae 沙箱外基线 `274cedb1e` 与 B1 头 `bf520e911` 的旧启用文件均 35 passed，六失败来自 my-agent 命令沙箱环境（3a 转述，本线未亲自外部复验）。本轮收尾及真实 TUI/IM 未验边界见 TESTS。
- **M 线第一期真实验收手册（m1ar）已记录**：[详细手册](../../design/PLUGIN_EVENT_HOOKS_ACCEPTANCE.md) 给出 17j 前置、隔离 home/端口、三样例联合冒烟、TUI/飞书矩阵、账本字段与收尾；本文编写任务没有启动 Gateway 或做真实验收。B8 删除门仍须 ds2 将旧 `delete_file` 改成 `apply_patch` 删除段后才能开跑。

## B2 四轮返工：停机终态、回收的过期证据、在途摘除按撤销（9b 并发复审，ds4b2，2026-10-03，基于 `5aec88524`）

- 停机是终态：`plugin_panels_http.close_plugin_channel(server)` 在 `_SERVICE_LOCK` 内先置
  `server.plugin_channel_closed` 标记、再摘掉 `plugin_display`/`plugin_channel_pool` 引用，锁外才真正 close；
  之后的 `plugin_display_service`/`plugin_channel_pool` 一律抛 `PluginChannelRevoked`，不会再建出没人关的池。
  `GatewayHTTPServer.stop()` 改为调用它（幂等）。面板入口把撤销转成"通道已关闭"的空面板，不是 500。
- 回收要有正面过期证据：池加单调递增创建序号（`current_seq()`），`retire_stale(owner, valid, scope)` 的
  `RetireScope(managed, created_before)` 只在"归自己管、建在时间界之前、且不在 valid 里"时摘；
  面板服务在读有效集合之前取时间界。这样别的调用方为刚启用激活新建的连接不会被误摘。
- 在途请求撞上停用/关闭：`request()` 的通用 except 先 `holds()`，连接已不在表里就抛 `PluginChannelRevoked`
  且不标退避，避免 B5 把"插件已停用"当成"连接坏了"多弹审批。
- 合同注释补：客户端 `stop` 必须幂等（停用撞后台启动会 stop 两次）。

## B2 二轮返工：共用池召回范围与退避分级（ds4b2，2026-10-03，分支 `worker/ds1-b2-channel`，基于 `fcb638182`，be、ae、9b 复审通过，并入 step17i）

- 面板服务交给共用池的"有效激活集合"改成**这个 owner 全部已启用的激活**（原先只有带面板的插件），
  所以同一 owner 下已启用但没有面板的插件（只带事件的 v8 插件）连接不会再被面板查询摘掉、进程不会被停。
- 安装表读不到时（`_enabled_installations` 返回 `None`）**一条连接都不回收**：不再当成"没有启用插件"去
  `retire_stale`/`close_idle`，避免读表失败把整个 owner 在共用池里的连接全停掉。
- 退避改成分级：只有连接级故障（启动失败、超时、连接断开）才退避整条连接；请求级错误
  （插件对单个请求回的 JSON-RPC 错误、`before_send` 校验拒绝）只算这一次请求失败，由面板服务按面板退避。
  为此远端错误回复改用独立码 `MCP_REMOTE_ERROR`，连接启动失败统一包成 `PluginChannelStartFailed`。
- `before_send` 拿到的客户端改在池锁内取并复核，连接被并发摘除时按撤销处理，不再把 `None` 交出去。
- `_new_pool` 转发函数删掉，服务创建处直接调 `_locked_shared_pool`。

## B2 复审返工：共用通道的关闭竞态、注入式共用池、退避改为按连接（ds4b2，2026-10-03，分支 `worker/ds1-b2-channel`，基于 `af3dd299b`，be、ae、9b 复审通过，并入 step17i）

- `plugin_panels_http` 新增 `plugin_channel_pool(server)`：一个 Gateway 进程只建一个 `PluginChannelPool`，建在唯一 HTTP server 上，
  面板服务和以后的事件中心都从这里取；`plugin_display_service` 改成把池注入 `PluginDisplayService`，不再自己 new 一个。
  两个函数用了同一把 `_SERVICE_LOCK`，所以创建服务的路径改成在锁内调用不重入锁的内部函数（否则自死锁）。
- `GatewayHTTPServer` 多了 `plugin_channel_pool` 字段，`stop()` 里在关掉展示服务之后关池；池的创建和关闭都归 Gateway，
  面板服务 close 只清自己的待发槽与结果缓存。
- 池的身份不变：共用池仍然按 (owner, 激活代次) 一条连接、单在途、3 秒请求超时、5 秒退避、120 秒空闲关闭；
  沙箱开关在建池时固定成 `plugin_display_client(process_sandbox=…)`，同一进程不会出现两种插件进程形态。
- 行为变化一处（表述已在二轮返工修正为**分级**）：连接级故障按连接退避，请求级错误仍按面板退避。
- 细节与验证见 `docs/design/PLUGIN_DISPLAY.md` 的「退避分工」和 TESTS.md 顶部「B2 复审返工」小节。

## /plugins list 末尾加 MCP 服务段（J16 片 F，2026-10-02，ef，分支 `claude/ef-j16-slice-f`，基于 `claude/3a-step17h` `afb15947b`，待集成）

- `plugin_command_service._scope_management` 组装管理服务时多做一步：`resolve_loaded_gateway_scope_agent` 被动查找已加载的 owner 实例，
  把它的工具注册表放进 `PluginManagementContext.live_registry`；冷 owner 保持冷（不初始化、不记活跃），字段为 None。
- `/plugins list` 的回执末尾由 `plugin_commands.render_mcp_server_section` 追加一段：每个 MCP 服务的运行状态与发布状态
  （`tooling/mcp_registration.mcp_server_facts`：已发布 N 个工具 / 被拒绝（码：tool/code）/ 不可用（码）），publication 为 None 的插件客户端不列；
  实例未加载时写“当前实例未加载，没有运行事实”。TUI 直连入口（`cli/chat_parts/plugin_command_client._direct_manager`）交本进程注册表，IM 与 TUI 经 Gateway 走同一段。
- 测试见 TESTS.md“J16 片 F”。

## `/model vector` 显示嵌入用量与召回方式（S7，2026-10-02，分支 `claude/be-embedding-usage-facts`，已实现，待集成）

- 管理员查看 `/model vector` 时，末尾加“本次 Gateway 启动以来”几行：各用途的嵌入请求、条数、失败、供应商回报的 token，以及召回方式计数。TUI 与 IM 同一入口。普通用户看不到（计数是全进程的）。详见 DESIGN_LEDGER 同名条目。

## 能力包宿主核验结论随回合结束发宿主提示（2026-10-02，ae，能力包 v2 块 3，分支 `claude/ae-capability-packs-v2-b3-17f`，基于 `claude/3a-step17f` `f6b63ab35`，待集成）

- 回合正常返回后，`request_pack_verification_notice.queue_pack_verification_notice` 用 `AgentRunResult.pack_verifications`（核验账本的结构化事实）写一条宿主提示：`source=pack_verification`，`code=summary`。检查结果、被就地改的输入原件、缺的必需交付物、本回合核验被取消四类事实任一为真就发（能力包块 4/5 起，只有后两类的回合也发；块 6a 起，只剩“被取消”的回合也发），details 带三类计数。
- 提示排入原 pending_host_notices，和决策实验晋升提示同一批发布与提交；文字只拼结构化事实，模型看不到。
- `request_history.persist_gateway_assistant_result` 把同一份事实写进 `channel_delivery.pack_verifications`，不进 `_public_channel_delivery`/`_public_result` 白名单。没有核验事实时两处都不出现。
- 设计见 [CAPABILITY_PACKS_V2](../../design/CAPABILITY_PACKS_V2.md) 3.1 节，测试见 TESTS.md 同名节。

## GET /status 新增 usage_accounting 段：用量账两项进程内诊断计数（2026-10-02，ef，分支 `claude/ef-probe-usage-tails`，基于 `claude/3a-step16z` `c6f28b150`，待集成）

- `http_handlers.handle_status` 响应多一段 `usage_accounting`：`unaccounted_probe_attempt_count`（没绑记账范围的工具能力探测次数，
  来自 `backends/http.py`）和 `unknown_purpose_keys`（持久用量账里读到的未知用途键 `{keys, overflow_count}`，来自 `conversation/store_usage.py`）。
- 和 `loop_health` 一样直接读进程内存、不经磁盘；只读、不清零、不写盘。不进按 owner 范围的 `audit_records`，理由见设计台账同名节。

## 主机名变化后 SIGTERM 仍能停网关（2026-10-02，分支 `claude/38-host-id`，基于 `claude/3a-step16z` `a52ac109c`，待集成）

- 信号处理函数改用启动时记下的本代身份，和主循环比对同一份。
- `process_host_id` 在进程内缓存；macOS 用 libc gethostuuid 取硬件 UUID，取不到才退回主机名。
- 设计、跨进程表现和一次性过渡见设计台账同名节，测试见 TESTS.md 同名节。

## 插件管理的管理员判定改用统一函数（2026-10-02，分支 `claude/38-admin-fold`，基于 `claude/3a-step16z` `6980e5f41`，待集成）

- `plugin_command_service._scope_management` 的 IM 管理员判定改为 `owner_access.is_complete_local_admin_owner(home)`，与 /settings 同一条规则、同一种 home；
  user_config 工具的本机配置动作同样改用它。
- 唯一行为差别是纯空白身份字段，原来插件会认作管理员，现在不认（/settings 一直不认）。详见设计台账同名节。

## C5 剩余竞态：熔断判定与用户回合登记同闸（2026-10-02，分支 `claude/38-c5-fuse-race`，基于 `claude/3a-step16z` `4c624ecd4`，待集成）

- “在场”查询和熔断落账之间原来没有互斥。现在 `run_claim.user_input_turn_gate` 持车道闸，读在场和落账一次做完。
- 网关前台用户回合的登记也要过这把闸：要么在判定之前登记（空片不计入），要么等落账做完再登记（D4 只清计数）。
- 设计与锁顺序见设计台账同名节，测试与变异见 TESTS.md 同名节。

## IM 出口脱敏宿主路径时附统一说明（2026-10-02，分支 `claude/be-im-path-note`，基于 `claude/3a-step16z` `4c624ecd4`，待集成）

请求历史的最终回复正文与逐条说明消息改走 `project_message_paths_for_channel`：对外通道脱敏过宿主绝对路径时，末尾附一次“路径只显示最后一段，完整路径请在本机 TUI 查看。”。之后投递服务看到的正文里已没有路径，不会重复附。TUI 等本机通道不变。详见 DESIGN_LEDGER 同名条目。

## /settings 管理员判定改用统一函数（P14 第 6 条，2026-10-02，分支 `claude/38-p14-embedding-fixes`，基于 `claude/3a-step16z` `f8ae11fe5`，待集成）

- `settings_control_service._is_admin` 改为调用 `user_space/owner_access.is_complete_local_admin_owner`，规则不变：
  provider/kind/id 都是非空字符串，且是本机 local/main。
- 记忆向量重建入口 `my-agent memory vectors rebuild --confirmed` 共用这一条，不再各写一份。插件管理和 user_config 工具里还有两处同规则的内联写法，本轮没动。

## Anthropic 预算空区间回执（2026-10-02，sol2，本地已实施，待集成）

- 解决小输出 cap 下回执仍声称发送非法预算的缺口；`/effort` 与参数中心继续共用 `describe_config_reasoning_effect`，不增加路由。
- 上限与工厂同源，预算/原因与后端裁决同源；空区间说明未发送 thinking，不承诺服务商已关闭思考，不抬高 cap。
- 真实控制服务 chat/feishu 路由与所选模型后端、参数中心隔离组件有断言；十一文件 494 项与三个变异结果见 TESTS。
  实际终端、IM 收信及生产 Gateway 未验证，仍由 3a 集成后复核。

## C8/C9：/recover 编号与 owner 历史恢复（2026-10-02，sol56，本地已实现，待集成/真实入口核对）

- `/recover <处置> <编号>` 已接入共用 Gateway 控制服务：编号按 opaque ID 校验，写事务内复核 thread、未关 TaskRun、
  current unknown；不带编号的旧主链优先/唯一子代理行为保持。
- `/recover owner` 只信任与 `/settings` 共用的完整 local/main 管理员裁决；查看和预览只读本 owner 的空 thread 历史 unknown，
  确认码绑定完整目标集合，变化拒绝且零写入，重复确认只读原批次回执。
- TUI 仍发送原命令，飞书走同一 `control_service`。临时库聚焦测试与变异有本地证据；没有启动 Gateway 或验证真实渠道，
  也没有读取、预览或处置生产运行库，后续按 ROADMAP 在隔离 owner 验收。
- 审查返工已补：thread 解析为空或纯空白时，编号写入口都在事务前拒绝，避免绕过管理员门命中 owner 历史；同范围重复编号返回
  `target_ambiguous`；owner 批次部分成功如实返回已处理/跳过及原因码，同码重放先提示“该确认已处理过”；根编号回执与主链共用继续提示。

## P8/P17 验收后续（P18 缺陷修复，2026-10-02，ds2，分支 `worker/ds2-p17-p8-followups`，已上线 step17a，main de222698b，2026-10-02）

- `settings_control_service` 的 `/settings show` 修复三处：
  - capability 来源键的“用户配置里”计入 capability 文件（运行时路径）里的覆盖（`_override_text`）；
  - runtime_guard 来源键“能否修改”一行与 set 被拒同说法（“属于 runtime_guard 配置，运行时只读随包文件、
    没有用户覆盖层，改了也不会生效；只能查看和搜索。”）；
  - set/revert 回执“原来是默认值/现在是默认值”去掉多余空格。
- capability 配置文件唯一位置（`capability/runtime_config_reload`）：用户位置 `<owner home>/config/capability_config.yaml`，
  随包默认只读；旧候选非随包默认文件挂结构化告警。

## P13：/settings 展示嵌入档案（2026-10-02，ds1，已上线 step17a，main de222698b，2026-10-02）

- `settings_control_service` 新增 `embedding_model_profile` 的 show 支持：展示档案编号、模型名或失效原因，不含连接凭据；
  `_curator_profile_text` 泛化为 `_profile_text` 供两个档案共用。
- 该键在参数中心是 boundary / writable=False，仅可信管理员用户经 `/settings` 可改。

常数整改第三批（P10，分支 `worker/ds2-p10-batch3`，2026-10-02）：agent/gateway_parts 28 个＋agent/core.py 3 个待整改常数合规——
数量上限类补 `_COUNT` 后缀改名（如 `LOOP_GUARD_LIMIT→LOOP_GUARD_LIMIT_COUNT`、`_RECORD_LIMIT→_RECORD_LIMIT_COUNT`、
`_BRIEF_MAX→_BRIEF_MAX_CHARS`、`_SHORT_ID→_SHORT_ID_CHARS`），时间/长度类补上方中文说明（数值一律不变，改名引用全仓同步含测试）。

---

2026-10-02（分支 `worker/ds1-p10-batch4`）：常数整改第四批。cli 目录 41 个文件 100 个待整改常数已合规——按生成器后缀表补后缀改名
（如 `DAEMON_LIMIT`→`DAEMON_COUNT`、`_BACKGROUND_OWNER_WORKERS`→`_BACKGROUND_OWNER_WORKER_COUNT`、
`LOOP_ERROR_PRINT_EVERY`→`LOOP_ERROR_PRINT_EVERY_COUNT`、`TOOL_PREVIEW_MAX_LINES`→`TOOL_PREVIEW_MAX_LINE_COUNT`），
全部补上方中文说明；深度类无物理单位只补说明并挪入白名单单独组（reason“无物理单位”）。数值一律不变；白名单 497→398。

常数整改第一批（参数中心 P10，分支 `worker/ds2-p10-batch1`，2026-10-01）：agent/ingestion、agent/scheduler、
agent/session_lock、agent/user_space、agent/adapter 5 个模块 115 个待整改常数（无单位后缀或无中文说明）已合规——
时间/长度/个数类按生成器后缀表补后缀改名（如 `_RETIRE_STALE_WINDOWS→_RETIRE_STALE_WINDOW_COUNT`、`_KEY_LEN→_KEY_LEN_BYTES`），
全部补上方中文说明；无物理单位常数（倍数/指数/深度）只补说明并挪入白名单单独组（reason“无物理单位”）。
数值一律不变，改名引用全仓同步（含测试）。白名单 685→575＋7（无物理单位组）；`test_constant_names_unique._ALLOWED`
删 TIMEOUT_S（改名后不再重复）、加 REQUEST_TIMEOUT_SECONDS（飞书注册请求超时与推理探测等待上限含义不同）；
目录重新生成 799 项 `--check` 一致。详见 TESTS.md。

2026-10-02（分支 `worker/ds1-p10-batch2`）：常数整改第二批。`gateway_parts/request_context.py` 与 `owner_wake_discovery.py` 的常数改名/补说明，如 `DEFAULT_VISIBLE_SUBAGENT_COMPLETIONS`→`DEFAULT_VISIBLE_SUBAGENT_COMPLETION_COUNT`（网关轮内子代理完成回执展示上限），数值不变。

## C7：智能程度八档（2026-10-02，sol，已上线 step17a，main de222698b，2026-10-02）

TUI 菜单与 TUI/IM 共用命令均接受 xhigh/ultra，配置枚举与派工 schema 同步；用户档位不在入口提前降档。
回执与实际后端共用 reasoning_control 唯一表，依候选模型声明给实际发送值，无交集说明不改变请求。
Gateway 自动采用的候选与首发送字段有本地替身传输组件证据，未启动正式 Gateway 或验证真实客户端。
扩展回归旧失败见 TESTS；建议 3a 合入后核真实 TUI/IM 与模型出站字段。合同见 `docs/design/REASONING_EFFORT.md` 第 9 节。

`/settings internal <关键词>` 查代码常数（参数中心 P10，分支 `worker/ds1-constants-catalog`，2026-10-01）：
`settings_control_service._internal` 调 `settings/constants_catalog.search_constants`（只读随包
`config/constants_catalog.json`，由 `scripts/build_constants_catalog.py` 用 ast 静态扫描生成，799 项/328 文件；
**目录不存行号**，显示的文件:行由运行时 `locate_line` 按名字只读打开那一个文件定位，定位不到只显示文件，不扫描整个包），
按名字/说明/文件搜索，显示文件:行、值、单位、类别、中文说明，回执首行标“只读，改动需改代码”；TUI 与 IM 共用
Gateway 控制通道，与 user_config action=search 的 constants 结果同数据源。守卫见 `test_constants_catalog.py`
（目录与源码一致且**不比较行号**——目录唯一失效时机是常数增删、改名、改值、改说明或改单位/类别；待整改白名单只短不长、协议类排除；
只在常数上方插空行的行号漂移用例 `--check` 必须仍通过）。`control_commands._settings_command` 新增 internal 子命令（词法同 search）。

## P12：Curator 档案设置与编号展示（2026-10-01，sol，已上线 step17a，main de222698b，2026-10-02）

- `/settings show memory_curator_model_profile` 在原参数详情后补运行编号/型号；有未生效修改时另列保存编号/型号，TUI 与 IM 共用回执。
- `execute_settings_control` 只在原完整管理员身份校验后开启用户专属边界写作用域，退出还原；模型 set/reset/revert、伪造 actor 和普通 owner 仍拒绝。
- `/model` 的 IM 文本列表以及 TUI 选择/服务商管理列表展示稳定档案编号，区别于临时选择序号，不新增协议或路由。
- 定向与守卫结果见 TESTS；真实 Gateway、终端和 IM 客户端显示未验证，由 3a 集成部署后复核，不把组件渲染当收信验收。

C14 M-B1（2026-10-01，sol2，本地候选）：新增 `plugins/shuohao-novel-gates/` 五阶段只读工具，
复用原安装/本人解释器确认/Registry/HostCommand/ToolExecutor/MCP 链，不改 Gateway 或新增授权通道。
只从本次 `_meta` 读取上下文，门计算不写工作区；原样上游自检和来源摘要有仓库证据。
宿主启用失败与嵌套 Seatbelt 跳过保留，固定提交待 3a 沙箱外复验；真实 TUI/模型未验证，详见 TESTS 的 M-B1 节。
收尾补充（2026-10-02）：跨语言样例 2 passed、2 failed，Node/Go 均停在宿主启用确认处；
按 3a 明确范围只做定向文件与 guards9，不再跑全仓或无文件列表的-x，保持原安全校验与失败断言。

`/settings show` 显示参数元数据（参数中心 P8，分支 `worker/ds2-registry-metadata`，2026-10-01）：`settings_control_service._show`
对有值的参数补四行“单位／范围／归属模块／读取方”（`_metadata_line`，没推导出就不出现），来源是 `settings/parameter_metadata.py`
的自动推导：单位按键名后缀（_seconds/_ms/_chars/_bytes/_tokens/_percent 等，推不出留空）、范围取自现有规范化/校验规格
（_memory_coercion._FIELDS、runtime_tool_field_specs、services/_normalize 的 Service 规格与枚举、backends/sampling.validate_top_p）、
读取方与归属模块按 `test_config_field_readers` 同一套属性访问/字符串键引用扫描（decision_*/memory_decision_* 按
`decision_config_fields()` 映射补，读取方为 decision_settings_defaults）。user_config 的 view/search 同口径只在有值时带这四个字段。
回归见 `test_parameter_metadata.py`。

登记表增加来源维度（参数中心 P17，分支 `worker/ds2-registry-sources`，2026-10-01）：`parameter_registry.ParameterSpec` 加 `source` 字段，
三来源 `agent`（agent_config.yaml，224 键）/`capability`（capability_config.yaml，31 键）/`runtime_guard`（runtime_guard_config.yaml，22 键），
合计 277 键（log_analysis_config.yaml 已于 2026-10-01 删除：死配置、产品代码无任何读取点，见 `worker/ds2-del-log-analysis`）；
说明、类型、默认值从各随包 YAML 与 dataclass 取，规则与主配置一致。
写入口 `parameter_changes` 仍是唯一一套：agent 写在用户配置（user_path），capability 写在运行时实际读取的那份文件
（`capability_config_for_agent` 同一路径，由 `capability_config_path_for` 解析，文件不存在时新建、只写被改的键），
`_effective` 按来源选正式加载器（capability→`load_capability_config`、runtime_guard→`runtime_guard_policy`）
回读校验，写后回读不一致恢复原文件（或删除新建文件）并记 settings-changes 账本；capability 改动要重启 Gateway 才生效。
runtime_guard 运行时没有用户覆盖层，修改一律拒绝（PARAMETER_SOURCE_READ_ONLY，结构化原因“只能查看和搜索”），不新造写入口。
安全等级默认按边界（授权、权限、路径、执行权威链一律模型不可改），capability 的 17 个能力数值上限键为显式 free 名单（`_EXTRA_FREE_KEYS`，逐键带理由）。
`settings_control_service._show` 对每条参数加“来源：<source>_config.yaml”行，`_search/_all/_common_line` 运行值改走 `running_value`：
capability 按运行时路径读（owner 有覆盖时显示覆盖值），runtime_guard 显示随包默认并标“（随包默认、不可覆盖）”。
回归见 `test_parameter_sources.py`（16 项：三来源 search/view、capability 写运行时文件且运行时入口读到新值、文件缺失时新建、
只读来源结构化拒绝、回读失败恢复/删除、覆盖值显示、边界拒绝、user_config 工具链路）。

J6 决策实验自动晋升提示（2026-10-01，`worker/sol2-promotion-notice`，已上线 step17a，main de222698b，2026-10-02）：
- 原请求晋升回执追加唯一 `promotion_id` 与冻结规则；只返回新写入的 applied 回执，旧回执消费后重启不补投。
- 新 `request_experiment_notice.py` 只读结构化回执生成点位、前后模式、样本/门槛与真实恢复继承路径，排进原宿主提示队列。
- `finish_decision_experiment_turn` 返回本轮新提示；执行编排沿原发布 helper 追加并合入同批 final，保留开轮已发布提示且不捎带其它后台新提示。
- IM 仍走原 watcher/DeliveryService，无新线程、通道或通知账；沿原“提交即已读”与原队列失败口径。
- 111 项聚焦、166 项守卫与三项变异有本地证据；真实终端/飞书收信未验证，详细命令和风险见 TESTS 的 J6 节。

C10（2026-10-01，sol，已上线 step17a，main de222698b，2026-10-02）：飞书、QQ 等 IM 的 `/plugins` 与 `/plugins@<插件ID>` 已进入
会话控制，`/ask`、`/control` 先记原持久控制回执，不再走无回执的提前插件分路。执行复用 TUI 的
`plugin_command_service` / `PluginManagement`；IM 的管理员资格照 `/settings` 取可信解析 owner，
不从正文取得角色。错误码保留在结构字段和纯文本；可执行程序启用沿原预览、`--confirm`，不另开审批通道。
定向 155 项与三个独立变异已验，真实 IM 收发未验证；命令重放及边界见结构文档与 TESTS。

`/effort` 查看回执列出可选档位（分支 `claude/3a-effort-picker`，2026-09-30）：`control_service._execute_effort_control` 在查看
（operation=view）时于回执末尾追加 `reasoning_control.describe_level_choices()` 一行（可选档位与“/effort 加档位只改本会话、
/effort default 回到全局默认”），设置/检测/撤销回执不变。TUI 单独 `/effort` 改由本地档位菜单（`cli/chat_parts/tui_effort_menu.py`）
选好后发 `/effort <值>`，Gateway 收到的仍是同一控制命令。设计见 `docs/design/REASONING_EFFORT.md` 第 5 节。

/model 五项菜单与其他用户的初始模型（分支 `claude/3a-chatgpt-browser-login`，2026-09-30）：`/client/models` 不改路由，新操作
`add_models` / `set_initial` 与带 `connection` 的 `discover` 都经 `execute_model_profile_operation`。`model_profile_service.render_model_choices`
的「默认」行按 `default_source=admin_initial` 标「管理员指定的初始模型」，空列表提示改指「默认模型与共享」。
设计见 `docs/design/TUI_MODEL_PROFILES.md`「菜单结构」与 `docs/design/SHARED_MODEL_CATALOG.md`「其他用户的初始模型」。

唤醒毒丸第 3 步 C6（step16m，3a）：后台 supervisor 停机时先给本进程在途的唤醒尝试打停机标记
（`wake_attempt_tracking.mark_inflight_attempts_stopping`，写失败逐条吞掉），再关执行池；死进程那一片认领过的补充消息按尝试账里
持久化的回合号退回（`wake_domain_closeout.settle_abandoned_turn`）；结案顺序改为写记录 → 删 pending → 移坏账 → 删尝试账。

唤醒毒丸第 4 步复审跟进（step16m，3a）：`/wakes` 的领域终态改用 C4 的 `wake_domain_status` / `wake_domain_terminal`（唯一判定），
删掉本地版本，只在这里把裸状态拼成提示；重放来源的结案记录还原不成同 ID 信封时，重放与预览都返回 `WAKE_REPLAY_SOURCE_UNREADABLE`，
不再抛异常；归档清理须连同同键去重回执一起删（WAKE_POISON_PILL 第 8 节）。

出站协议合同的错误文案（分支 `claude/3a-wire-contract`，2026-09-30）：
- `request_errors.gateway_client_error_message` 新增 `PROVIDER_REQUEST_SHAPE_INVALID`：后端出口在发送前查出消息结构违规，
  请求没有发出、本轮停止，文案请用户反馈运行诊断。错误本身与规则见 `docs/design/PROVIDER_WIRE_CONTRACT.md`。

维护回收的错误码与缓存不可读时的行为（分支 `my-agent/self-dev-2-vcache`，2026-09-29）：
- **第五轮补充（2026-09-29）**：回收的错误码此前抓不到最可能出的错——缓存文件读不出内容时
  `_load` 静默返回空、`retain_matching` 把异常吞进 `last_write_error`，维护状态里的错误字段仍是空串
  （探针 V5）。现在 `_load` 对坏 JSON 记 `last_read_error`，`reclaim_text_cache_orphans` 把读/写错误
  一并带出来，`_reclaim_text_vector_cache_orphans` 直接透传它的 `(回收数, 错误说明)`。
  回归见 `test_v5_reclaim_reports_error_when_cache_corrupt`；变异 MY11/MY12 必须被杀掉。
- `_reclaim_text_vector_cache_orphans` 现在返回 `(回收数, 错误码)`。建缓存/读记忆失败同样返回 0，
  但与"确实没有孤儿"分得开——错误码写进维护状态 `text_vector_cache_reclaim_error`。
  此前只有 `text_vector_cache_reclaimed: 0`，两种情况看起来一样，又是一条假的结构化事实。
- 正文哈希缓存的"构造宽松、写入严格"见 memory 模块 04-structure。

owner 维护回收正文哈希缓存孤儿：改为 canonical 路径 + 不依赖 embedder（分支 `my-agent/self-dev-2-vcache`，2026-09-29）：
- `user_space/owner_maintenance._reclaim_text_vector_cache_orphans` 此前手拼 `owner_home/memory/memory.jsonl`（**生产实际在
  `home.owner_memory_long_term_jsonl`**，文件不存在 → 直接返回 0），且新建的 `JsonlMemory` 没有 embedder
  → `_text_vector_cache()` 为 None → 回收数永远是 0。后果是 `maintenance.json` 每天写
  `text_vector_cache_reclaimed: 0`，**看起来像"跑过、没有孤儿"，实为假的结构化事实**。
- 改用 canonical 路径；回收改走 `JsonlMemory.reclaim_text_cache_orphans()`，
  它按缓存键里的**正文哈希**（`DataTextVectorCache.retain_content_hashes`）比对 active 记录的
  `index_text` 哈希，不需要 embedder、不联网。
- 回归见 `test_memory_vector_cache.py::test_maintenance_reclaims_orphan_on_real_layout`；
  变异 MY1（回收函数开头直接 `return 0`）必须被杀掉——见 `scripts/mutate_text_vector_cache.py`。
global_index 只追加索引自动压缩（分支 `my-agent/self-dev-2-index`，2026-09-29，基于 `64f7ee64e`）：
- `user_space/home_index_compact.py`：四份 `global_index/*.jsonl` 在维护 tick 里按 key 内部压缩
  （纯投影，**不读任何权威源**；手动 `home-index-rebuild --apply` 仍是权威修复工具，不变）。
- **两遍流式**：第一遍只按 **LF** 切行、记下每个 key 最后一次出现的行号；第二遍按原顺序把那些行
  流式写进临时文件，**原字节照抄、不重新序列化**。读取方 `_latest_unique_refs` 是「先 reversed、
  再遇首次出现即取」，所以压缩后读取结果按构造逐条相同。
- **每个文件用自己的 key_fields**（owners 只有 owner_id；tasks/runs/agents 各自带自己的 id）。
  统一成一套 fields 会让 runs 的 task_id 版本被当成两个 key，出现"旧状态复活"。
- 峰值内存实测：**145.4 MB 文件 → 峰值增量 22.9 MB、0.7 秒**（第一版把整份前缀解析成 dict，
  同一文件是 952 MB、约 6.5 倍）。旧文档里"峰值 42 MB"是在小文件上量的数，已在 04-structure 更正。

38 复审跟进（2026-09-29）：
- **必须改：文件身份核对原本在锁外**，`_still_same_file` 通过之后才拿锁，而 rebuild 恰好能落在
  「核对通过 → 拿到锁」之间，把陈旧前缀盖到 rebuild 的新内容上（实测读回 `['B','A']`，
  rebuild 写的 `REBUILT` 丢了）。现在拿到锁之后**再核一次**，不一致就 `identity_changed` 并丢 tmp。
  锁外那次保留——它挡的是扫描期间换文件，两道作用不同。
- **失败原因单列**：`_compact_global_indexes` 原先只记 `compacted=True` 的结果，
  `io_error` / `identity_changed` 被静默丢掉，`maintenance.json` 分不清「没到期」和「压失败」。
  现在返回 `(成功摘要, 失败摘要)`，失败进 **`indexes_compact_failed`**；
  「没动手」的四个原因（`below_min_bytes` / `below_growth_ratio` / `in_cooldown` / `missing`）不算失败。
- **键定义单一来源**：`home_indexes.INDEX_KEY_FIELDS_BY_FILE` 是唯一权威，写入侧与压缩侧都从它派生。
- 触发用**零扫描判据**：当前大小 ≥ `max(64 MB, 2 × 上次压缩后大小)`；冷却 `COMPACT_COOLDOWN_SECONDS = 6 小时`。
  上次压缩结果**持久化到索引同目录的 `compact_state.json`**，否则 Gateway 每次重启后第一次 tick
  都会不受冷却限制地压一遍。
- 并发按长度切：锁内记 `(st_ino, prefix_len)` → 放锁压缩前缀 → 重拿锁核对 inode 与长度，
  把前缀之后新追加的字节接上，再原子替换。坏行计数上报在结果与维护状态 `indexes_compacted` 里，不静默。

停机时等 observe 后台执行器落账（分支 `claude/9a-jev-observe-async`，2026-09-28，dsh-ae 复审跟进）：
- `cli/gateway_process._cancel_active_decisions` 在 `cancel_active_decisions_for_shutdown` 之后，经 `wait_nonblocking_idle` 最多等 `_NONBLOCKING_DRAIN_SECONDS`（2 秒）。
- 取消与等待各在自己的 try 里（ae 复核建议）：取消的 try 与原来一致；执行器模块的导入与等待放在第二个 try，出错只记异常类型事件 `gateway_decision_drain_failed`，不会跳过取消，也不会被误记成 `gateway_decision_cancel_failed`。回归见 `test_gateway_decision_shutdown_cancel.py::test_gateway_cleanup_still_cancels_when_the_observe_drain_fails`（等待抛异常、执行器模块导入失败两组）。
- 被取消的调用不再等网络（排队中的不发送，在途的立即停止等待），通常几毫秒就写完；这一步只是防止丢掉最后一行结果和一条用量，等不到也照常收尾。
- 回归见 `test_decision_observe_nonblocking.py::test_gateway_shutdown_waits_briefly_for_background_rows`（写行被放慢时，返回前结果行已落盘）。
- 另核实：请求收口（terminalize）读的是盘上文件，Gateway 没有用内存副本整体回写请求记录的路径。`record_capability_presentation_observation` 与 `complete_deferred` 里同步更新内存副本，只是让同一请求里之后读内存的代码看到同一事实，注释已改正。

选模型观察转后台后的补记（分支 `claude/9a-jev-observe-async`，2026-09-28）：
- 决策设置 `observe_nonblocking_enabled` 打开时，选模型的 observe 当场返回 deferred；请求记录的观察标记先记 `deferred`，主模型不再等 Jev。
- 后台完成后，由 `GatewayModelObservation._complete_deferred` 经新增的 `GatewayModelObservationWriter.complete_deferred` 补记建议编号：
  - 只替换同一观察（op/claim 相同）的 started/deferred 标记，`adopted` 恒为 false；
  - 写入走原 active-turn 事务，回合已结束就不回写。
- 回归见 `test_decision_observe_nonblocking.py` 的三组选模型用例。
owner 维护顺带回收正文哈希缓存的孤儿键（分支 `my-agent/self-dev-2-vcache`，2026-09-28）：
- `user_space/owner_maintenance.run_owner_retention_if_due` 在既有维护事务（默认 24 小时一次、已在 `locked_json_path` 内）里
  多调一次 `_reclaim_text_vector_cache_orphans`，回收 `memory_text_vectors.json` 中不属于任何 active 记忆的键。
- 动因：这些孤儿键（换模型、迁移、绕过写入路径改正文留下）原先只有手动 `home-index`/`index_all` 才会清，
  挂进维护循环后不跑手动命令也能自动收口。回收只读 active 记忆算保留集合，不加载嵌入模型、不联网。
- 失败只返回 0 并照常写维护状态，绝不影响 retention 结果；新增字段 `text_vector_cache_reclaimed`。
- 回归见 `test_memory_vector_cache.py::test_index_all_reclaims_even_without_local_store`（无 LocalStore 时也必须回收）。

`/endtask` 结束卡在等待中的定时会话任务（分支 `claude/be-end-session-task`，2026-09-29）：
- 来源：2026-09-28 两个会话的定时运行里 `run_command` 结果未知，工作片停下而会话任务仍 active，定时运行停在 waiting 永不结算，同一 job 的到期派发被一直跳过。
- 新增会话控制 `/endtask`，由 `control_service` 按 kind 分派到 `gateway_parts/end_task_control.py`，TUI 与飞书共用；仅本机管理员可用。无参数列候选、只给任务 ID 只读预览、带 confirm 才写。
- 放行只认结构化事实：定时账本里是 waiting、会话任务链接是 active、运行库整棵执行树没有未结束的 attempt（运行库读不到按无法确认拒绝）。确认只写两处：`tasks.update_status(cancelled, expected_status=active)`，再对同一任务调 `reconcile_waiting_run`。
- 回归见 `test_end_task_control.py`。根因修复（只在确有后续工作时才进 waiting）另排，见 DESIGN_LEDGER。
- 9a 复审跟进：6 个 `END_TASK_*` 拒绝码登记进 `ERROR_CONTRACTS`（全仓守卫 `test_recovery_code_policy` 转绿，字典里的码另有模块测试钉住）；预览和确认结果固定写明“结束任务不会停止它启动的后台命令；这些命令结束后的通知会落到已取消的任务上”。
- 后续工作事实码（分支 `claude/be-endtask-follow-up-facts`，基于 `e850ceb04`）：列表每行和预览都附“后续工作”，直接调 owner 的 `scheduler_service.follow_up`（与定时执行收口同一个判定），只显示事实码与读不出的“项目:错误码”，没有写“无”，判定未注入写“判定不可用”；`GRACE_BOUND_FACTS` 里的码后面加“（宽限期内才算）”。

定时执行 waiting 死锁（分支 `claude/75-scheduler-waiting-deadlock`，2026-09-29）：一轮定时执行结束后任务仍是 active 时，
`_finish_scheduler_wake_claim` 改调 `scheduler/active_run_closeout.close_active_run`：`conversation/task_follow_up` 判定有结构化后续工作才进 waiting；
没有就把任务 CAS 成 blocked、排 `scheduler:<job_id>` 宿主提示、run 记 failed（工具结果无法确认为 `SCHEDULED_TASK_TOOL_OUTCOME_UNKNOWN`，
其它为 `SCHEDULED_TASK_UNFINISHED`），job 下一周期照常派发。`blocked` 进入任务终态映射；存量 waiting 停满 600 秒且无后续工作时由对账按
`SCHEDULED_TASK_WAITING_WITHOUT_FOLLOW_UP` 结算。报告新增 `runtime_status/runtime_reason`，来自 `AgentRunResult`。
设计见 `DESIGN_LEDGER.md` 同名条目，回归见 `test_scheduler_waiting_deadlock.py`、`test_tool_unknown_reason_preservation.py`。
复审修复 A：后续工作某一项读不出来时先按记录归属限定，剩下的继续等并按 run 节流打 `scheduler_follow_up_unreadable` 告警，
停满宽限期 6 倍按 `SCHEDULED_TASK_FOLLOW_UP_UNREADABLE` 结算；`_finish_scheduler_wake_claim` 收口没成（CAS 失败只释放租约）时退避 30 秒。
管理员的人工出口是 `/endtask`。
复审 A 的跟进：同类读错误不再遮住本任务确认存在的唤醒、进度策略或后台命令；后台命令坏记录的 `completion_target: {}` 按不欠通知跳过；
告警节流表清理先拍快照再遍历。
复审修复 B：已终态但完成结果还没交回父级的子代理算后续工作（修掉收口时子代理刚结束被误标受阻）；宽限期改为
`max(600, 5 × orphan_supervision_interval_seconds)`；Goal、guidance、进度策略只在宽限期内算；存量判定每 run 60 秒最多一次；
读不出从首次观察到“只剩读不出”起计时；子代理血缘记录按 id 精确读，缺失或损坏记为读不出。
复审 B 跟进：按“没有后续工作”结算要隔 60 秒两次确认（健康长 Goal 的续跑空隙不再被误结算）；本任务血缘子代理的坏完成唤醒按可能属于本任务处理。

SLP-2A scheduler claim 栅栏（2026-10-05，`worker/slp2a`；状态：已实现，待 3a 复审）：`claim_run` 与 `recover_interrupted_executions` 现共用 PID/starttime 三态死亡证明；expired+live/unverifiable 保留当前 claim，dead proof 后先 CAS 为 queued，再由普通 claim 生成递增 epoch token；迟到 heartbeat/finish 的 epoch 写入会被拒。misfire policy 和 `scheduler/service.py` 未变；SLP-2B 的 action operation identity 仍待实现。19 文件 sweep 的 9 项 `test_scheduler_waiting_deadlock.py` fixture 失败已在基线 `812828b98` 复现，其余相关用例通过；guards9 前 11 项通过（基线无第 12 项），静态与尺寸门禁通过。命令和未验证项见 `TESTS.md` 的 SLP-2A 小节。

schedstart scheduler 判活跨平台指纹（2026-10-05，`worker/schedstart`；状态：已实现，待初审）：`scheduler/repository` 的 runner 启动指纹改用 `common/heartbeat.process_start_time`（Linux 读 /proc、其它平台 `ps -o lstart`，统一字符串），记录与比较同一种表示；已落盘的旧数字记录只在当前指纹可转数字（Linux ticks）时核验，转不了（macOS lstart）一律 unverifiable、不判死。`runtime_db/repository` 与 `runtime_db/executor_liveness` 两处共用方随迁到 heartbeat（executor_liveness 的指纹比较改双口径：字符串直接比、数字仅在可转时比，不可比不报 replaced）。`test_scheduler_waiting_deadlock.py` 的 9 项 fixture 失败为沙箱内托管进程身份不可用的既有失败，失败节点与基线 `dea220623` 一致。命令与结果见 `TESTS.md`。

capability 配置缺文件用默认值（分支 `claude/9a-capcfg-missing-defaults`，2026-09-28）：
- `/settings` 与 `/settings all` 的配置告警原本从主配置对象上找 `capability_config`，但 AgentConfig 没有这个属性，所以 capability 文件里没生效的键在生产上从来显示不出来。
- 现在由 `execute_settings_control` 经 `capability_config_for_agent(base_agent)` 取得 capability 配置，作为关键字参数只交给这两个视图。
- 回归见 `test_settings_config_warnings_display.py`：告警来自真实的 capability 文件。

压缩触发来源与校准口径（分支 `claude/38-compact-calibration`，2026-09-28）：`request_execution` 首次准备按 `preflight` 安装恢复宿主；
溢出循环把结果的 `runtime_source`（`preflight` / `provider_error` / `tool_context_overflow`）写进 `RunParams.compact_trigger_source`，
`_gateway_compact_overflowing_turn` 再经 `prepare_gateway_compact_recovery(trigger_source=…)` 交给公共恢复器，压缩进度事件（含 started）
带 `trigger_source`。恢复器在 `select` 冻结校准观测后，候选与压缩前都按同一口径折算，压缩开始时写进线程快照的 `before_tokens`
不再是未校准值。设计见 `DESIGN_LEDGER.md` 同日一节，回归见 `test_compact_calibrated_candidate_gate.py`（含两回合假 LLM 复现）。

TUI 插话丢失修复（分支 `claude/be-steer-loss`，2026-09-28）：生产结构化事实显示，插话随模型调用提交后，这次调用以
`ProviderTransientError` 失败。当时两层重试都因为“有未确认插话”不重发，attempt 失败；新 attempt 又不重发“提交不明”的插话，
入口回执永远停在 `active_pending`，TUI 每 2–3 秒轮询。修复：失败调用按调用编号把插话退回预留，同一 attempt 的重试重新提交；
重试守卫只看在途提交；没有请求文件的后台目标（定时任务 `srun_*`）在会话任务终态后，未认领的插话转成下一轮。
结构见 `04-structure.md` 同日一节，回归见 `test_steer_delivery_recovery.py`。

`/settings` 列表隐藏加载器元数据（分支 `claude/9a-batch3-e`，2026-09-27）：`settings_control_service._overview`、`_all` 改用`parameter_registry.listed_parameters()`，总数、“改过”统计与分类清单都不再包含 `config_path/config_sources/config_layers/config_warnings/memory_config_warnings`（加载器写进 AgentConfig 的元数据，不是参数）；参数搜索与 user_config 的可改数量同口径。字段与登记表项不删，`/settings show config_warnings` 仍可查看。回归见 `test_settings_chat_control.py`。
参数减量第 3 批 B 组（分支 `claude/38-internal-constants-bd`，2026-09-27）：Gateway 心跳节奏、心跳陈旧判定、request worker 空闲轮询、后台普通异常冷却、磁盘级 owner 唤醒重扫间隔、控制命令 HTTP 等待上限、一次 tick 消费的未处理观察上限七项不再是配置项，降级为读取点旁的具名常量（值不变：`lease_service.GATEWAY_HEARTBEAT_INTERVAL_SECONDS`=5、`status_rendering.GATEWAY_STALE_SECONDS`=120、`gateway_loops.GATEWAY_REQUEST_POLL_INTERVAL_SECONDS`=0.2、`gateway_loops.BACKGROUND_MAIN_ERROR_BACKOFF_SECONDS`=30、`gateway_loops.BACKGROUND_OWNER_WAKE_RESCAN_SECONDS`=120、`chat_parts/control_runtime.GATEWAY_SERVICE_COMMAND_TIMEOUT_SECONDS`=30、`conversation/runtime.CONVERSATION_UNHANDLED_OBSERVATION_LIMIT_COUNT`=20）；用户配置里残留的旧键只在加载时告警。场景测试与 Live Lab 生成的配置不再写 `gateway_request_poll_interval: 1`（这两处的 Gateway 改按默认 0.2 秒轮询）。相关测试改为 patch 常量（`test_lease`、`test_gateway_loops_resilience`、`test_slow_model_liveness`、`test_chat_control_runtime`、`test_background_main_agent_runtime`）。

宿主提示（分支 `claude/be-host-notices`，2026-09-27）：前台回合在用户消息落账后、模型执行前发布会话待送达的 `host_notice` 流事件；正常回复提交时按编号取走（提交即已读），写进最终消息元数据与 `channel_delivery.host_notices`，`/result` 白名单放行、`/progress` 不转发；停止或失败不取走。飞书在同一条回复正文前加“【提示】”，TUI 与同会话窗口画成灰色系统行，历史回放排在用户消息之后。设计见 `docs/design/HOST_NOTICES.md`，回归见 `test_host_notices.py`。

`/settings` 值文字与其它回显出口统一（分支 `claude/9a-mask-value-display`，2026-09-27）：`settings_control_service._value` 删掉为绕开旧 `mask_value` 写的布尔、数字特判，值文字只由 `user_config_capability.mask_value` 给出（非凭据布尔 true/false、数字照实、None/空串/空列表/空映射为空串、凭据遮住），聊天里空值仍显示“（空）”。`mask_value` 根修后 user_config 的运行值/默认值/查看报告、改参回执的 `effective` 与命令行 `config get` 不再把 False、0 给成空串。回归见 `test_value_display_parity.py`。
`/effort` 智能程度检测（分支 `claude/be-effort-probe`，2026-09-27）：`_execute_effort_control` 在设置档位后调用 `settings/reasoning_probe.effort_probe_lines`（先执行再渲染回执）：档位设成 auto 以外、当前模型未声明且解析为不支持时后台自动检测一次；`/effort probe` 手动检测，`/effort revert <编号>` 撤销检测写入的档案修改，`/effort` 显示进度或结论。检测在后台线程跑，控制命令不等网络。回归见 `test_reasoning_probe.py`。
`/settings` 默认只看常用参数（分支 `claude/9a-settings-common-view`，2026-09-27）：`settings_control_service._overview` 只列参数中心
常用层级（`parameter_registry.COMMON_KEYS`，21 项）的当前运行值、是否改过、说明第一句，改了没重启注明“发 /restart 后生效”，常用以外
改过的只报个数；新子命令 `/settings all`（`_all`）是原总览加按分类的全部参数清单，［改过］［安全边界］标记。解析器 `all` 与不带参数同样
不接受多余参数，TUI 文本还原为 `/settings all`，命令目录补了帮助条目；IM 长回执由飞书适配器按行分片。回执里的布尔与数字不再经
`mask_value`（原来 False、0 显示成“（空）”；该特判已由最上面一条在 `mask_value` 根修后删除）。回归见 `test_settings_chat_control.py`、`test_parameter_registry.py`。
停止收尾补写决策点到达计数（分支 `claude/9b-owner-path-scope`，2026-09-27）：`_cmd_gateway_run_cleanup` 在结清在途模型调用、列出存活后台会话之后调用 `_flush_decision_reach_counts`，把 `conversation/decision_reach_counts` 里还没落盘的计数写出，部署重启不再丢最后一段；只接正常停止路径，不注册 atexit，出错只记 `gateway_decision_reach_flush_failed{error_type}`。原先内联的“取消在途决策”抽成 `_cancel_active_decisions`，行为与事件名不变。同分支修复 Gateway 用户读到本机主用户`memory_policy.json` 的作用域问题（`owner_resolver`）。回归见 `test_gateway_decision_shutdown_cancel.py`、`test_gateway_per_user_scoping.py`。
参数减量第 2 批（分支 `claude/9a-merge-config`，2026-09-27）：后台会话执行权只剩 `background_claim_ttl_seconds` 一个旋钮，续约心跳始终由 `run_claim.claim_heartbeat_interval_seconds(ttl_seconds=…)` 推导（90 秒时 30 秒）；手动 Compact 车道（`control_service._manual_compact_lane`）和前台请求车道（`request_binding`）不再读 `background_claim_heartbeat_interval_seconds`（已删除，旧键只告警并忽略），子代理 runner 会话心跳固定 5 秒。默认行为不变。

`/settings` 回显的结构脱敏（分支 `claude/be-structured-masking`，2026-09-27）：`show`、`search`、总览经 `mask_value` 结构脱敏，请求头与 MCP 服务器 env 的值只留键名、args 里凭据开关的值、名字是凭据的 `名字=值`、`--header`/`--env` 的值与网址密码遮值；`history` 行先经 `parameter_changes.displayed_change` 再遮一次，旧记录也不漏明文。回归见 `test_structured_masking.py`。

`/settings` 回执与脱敏补全（同一分支第二个提交，2026-09-27）：`show` 那一行由“实际使用值”改名为“实际效果”；`reset`、`revert`
回执与 `set` 同一口径附“按新值在默认模型上的实际效果”（回到默认时按登记默认值算，`parameter_changes.applied_after_change`）；
回显脱敏改用唯一的凭据判定 `user_config_capability.is_credential_key`，原先 `api_key`、`gateway_auth_token` 等 5 个凭据在
`/settings show` 与 `search` 里是明文。回归见 `test_settings_chat_control.py`、`test_parameter_registry.py`。

`/settings set` 附上新值的实际效果（分支 `claude/be-param-descriptions`，2026-09-27）：`settings_control_service._set` 对登记了派生规则的参数（`parameter_registry._APPLIED_RULES`：max_tokens、model_reasoning_effort）多一句“按新值在默认模型上的实际效果”，与 `show` 同一口径（Gateway 启动配置即默认模型，注明 /model 切换过的会话可能不同）；推理强度在不支持调节的模型上如实说“不改变请求”。计算经 `applied_value_with` 的只读新值视图，不另写判断；没有派生规则的参数回执不变。回归见 `test_settings_chat_control.py`。

参数中心同名常数收敛（分支 `claude/param-center-dup-constants`，2026-09-27）：流式 chunk 单次读取上限只在
`gateway_parts/io.STREAM_CHUNK_READ_MAX_BYTES` 定义（8 MiB），CLI 与 TUI 两个网关客户端改为导入；适配器入口不再另写领取时限，
直接用 `GatewayClaimLeaseConfig` 的默认值。数值不变。

`/settings show` 显示实际使用值（分支 `claude/settings-view-facts`，2026-09-27）：配置值会在运行时按规则派生的参数（目前只有
max_tokens，按模型窗口 ÷ 4 夹取）多一行“实际使用值”，按 Gateway 启动配置即默认模型计算，并注明 /model 切换过的会话可能不同；
派生函数来自参数中心 `parameter_registry.applied_value`。测试见 `test_settings_chat_control.py`。

聊天 `/settings`（参数中心阶段 2，分支 `claude/param-center-phase2`，2026-09-27）：用户希望 my-agent 与自己都能改更多参数、
改错能回滚，且用户几乎不用命令行。`control_service` 新增 `settings` 分派（在 steer/stop 默认路径之前），交给
`settings_control_service.execute_settings_control`：只有管理员可用；查找、查看、修改、恢复默认、修改记录与回滚都走参数中心，
修改写入当前加载的用户配置并记入 `settings-changes.jsonl`，重启 Gateway 后生效。TUI 本地模式明确拒绝，文本还原保留原值。
测试见 `test_settings_chat_control.py`，设计见 `docs/design/PARAMETER_CENTER.md`。

2026-09-27：新定时运行在原claim成功后、模型前准确绑定原TaskStore，旧任务/pins/marker保持。合法冻结回复经当前pending回读后优先走原交付；定时工作使用原终态映射，无法确认状态或结算CAS失败时不消费wake。独立复核发现的claim接手反例已复现并修复，最终14文件375项通过；完整组合全仓与原生验证仍待完成，见[回归记录](../../../TESTS.md#c16全仓回归修复2026-09-27验证中)。

`/skills` 异常回执修正（分支 `claude/skills-receipt-fix`，2026-09-27，Codex 静态复核发现）：`execute_skill_control` 的普通异常
原来一律回“原记录没有改动、请稍后重试”，但回滚/删除是先改目录和登记表、再追加账本，账本追加抛 OSError 时改动已经生效。
现在按子命令是否写入选回执：写子命令（confirm/reject/learned_revert/learned_remove）只说结果没能完整确认、先查当前状态，
只读子命令只说暂时读不到；可预期失败的回执不变。不加事务或新状态层。测试见 `test_skill_chat_control.py` 的提交后失败用例。

能力包第七候选：新Goal绑定任务时可初始化原TaskLink的一次选包pending（默认关闭）；只读当前owner的元数据资格，旧任务不补字段，不新增模型调用或Goal状态。组件与主流程组合验收中，未发布。

聊天 `/skills`（分支 `claude/skill-proposals-tui-im`，2026-09-27）：用户几乎不用命令行，技能提案与自动总结 Skill 原来只有
`my-agent skills …` 入口。`control_service.execute_gateway_conversation_control` 新增 `skills` 分派（在 steer/stop 默认路径之前），
交给 `skill_control_service.execute_skill_control`：按控制范围解析 owner，提案确认/拒绝必须带用户看到的版本号并由服务端锁内复核，
列提案时调用自学习审核顺序点，自动总结 Skill 走 `capability/skill_learning_report.py`（与 CLI 共用）。TUI 本地模式明确拒绝，
文本还原带上参数。测试见 `test_skill_chat_control.py`，设计见 `docs/design/SKILL_AUTO_SUMMARY.md` 第 10 节。

`/effort` 从空壳改为真实会话设置（分支 `claude/reasoning-effort`，2026-09-26）：`control_service._execute_effort_control`
读写当前 thread 的 `reasoning_effort`（auto/off/low/medium/high/max，`default` 清除回全局默认），回执说明当前会话模型的实际效果；
与 `/verbose` 共用新抽出的 `_settings_thread`（行为不变）。每轮请求在 `tool_model_generation._provider_request_options` 现读线程
档位，网关自动选模 `gateway_model_adoption._payload` 用同一函数投影（参数收进 `_PayloadSurface`），逐字核对保持一致。
设计见 `docs/design/REASONING_EFFORT.md`，测试见 `test_reasoning_effort.py`。

自学习 S3 接入后台策展车道（分支 `claude/skill-auto-summary`，2026-09-26）：`cli/gateway_loops.py` 的策展车道在记忆整理之后
处理自动总结 Skill 请求。owner 有待处理学习请求时，即使记忆总闸关闭或当日记忆配额用完也会被准入，但那时只跑自动总结、
不跑记忆整理（准入后按原条件重算）；`memory_curator_enabled=false` 而 `enable_self_learning=true` 时车道照常运转。
学习失败只写 `gateway_skill_learning.iteration` 诊断，不影响记忆整理与其它 owner。设计见 `docs/design/SKILL_AUTO_SUMMARY.md`，
测试见 `test_skill_learning_integration.py`。

Gateway 安全重启第三批：TUI 续跑边界与确认框作废（分支 `claude/turn-resumed-boundary`，2026-09-26）。
被重启或执行超时打断的回合由接班进程按原请求号续跑，TUI 读同一个 chunk 文件，以前没有任何“上一代已结束”的信号：
上一代开着的确认框让新确认在 `_TuiPermissionController.open` 报“已有待确认”被吞，回合可能一直等；旧回复、旧思考和续跑文本拼在一起；
死掉那一代的执行中工具卡一直显示运行中；续跑轮号按已落账调用数接着数，被打断那一轮没有落账时新卡与旧卡同号。现在：
- `request_execution._handle_gateway_request` 对 `request_binding.gateway_request_is_active_turn_recovery` 成立的请求，
  在创建 chunk writer 之后、执行本代之前经 `BufferedChunkStreamWriter.write_turn_resumed` 写一次 `{"kind": "turn_resumed", "cause": ...}`，
  cause 原样取 `active_turn_recovery.cause`（旧形式为空）；认领时已被停止的请求不执行也不写。
- TUI `tui_runtime._close_resumed_turn_generation`：旧审批按 cancelled 本地关闭、不写回；活动思考与回复按 interrupted 冻结；
  参数临时行与进行中的 Compact 进度收口；adapter 登记的未终态工具卡按中断收口，已终态的不重发；按 cause 显示“已自动续跑”提示；
  续跑代次的工具卡与审批块号追加 `:resume<代次>`。
- 旧版 TUI、普通 CLI 与 `gateway ask` 对该行投影为空；IM `/progress` 白名单忽略它。
- 未处理：同会话其它窗口经 `bg-main:` 后台显示流看到的旧代活动块；恢复放弃续跑时 TUI 终态仍不关闭运行中的工具卡。
回归见 `test_tui_runtime.py`、`test_tui_stateful.py`、`test_gateway_safe_restart.py`、`test_gateway_streaming.py`、
`test_gateway_client.py`、`test_gateway_verbose_progress.py`，设计见 `docs/design/GATEWAY_SAFE_RESTART.md` 文末第三批。

`/admin` 指引修正与审计软提示（主线，2026-09-26，真实验收发现）：执行飞书请求的是 owner 池里按用户隔离的 agent，其 owner 字段被改成该用户，原判定里的“基础 owner 是 local/main”永远不成立，指引没有出现；`admin_binding_hint_for_request` 改为只看开关、全局数据根的密码文件与绑定表。`audit_records` 的 requests 主题给管理员附软提示（查飞书用 all_owners、已设密码未绑定时发 /admin），`MODEL_NOT_CONFIGURED` 处理建议补上 `/admin`。真实验收里 my-agent 两轮工具即给出正确结论。

审计工具新增 `requests` 主题（主线，2026-09-26，用户要求“这种东西以后 my-agent 能帮我解决”）：每个请求开始执行时响应带 `owner_id`（宿主解析的执行 owner 规范编号，`request_execution._executing_owner_id`），`request_audit_records.request_outcome_records` 按 `OutcomeQuery` 读窗口内请求结果（状态、错误码与错误分类表的处理建议、渠道、私聊/群聊、耗时），归属优先 `terminal_response.owner_id`、旧记录退回会话，都没有的列为 `unattributed`；经 `GatewayTaskBindingWriter.request_audit_outcomes` 供 `audit_records`（`tooling/audit_requests_topic.py`）使用，跨用户沿用管理员两道门。回归见 `test_audit_requests_topic.py`。

未绑定管理员时的 `/admin` 指引（主线，2026-09-26，用户真实使用中发现）：管理员设好密码后在飞书私聊直接发消息，因为还没 `/admin` 绑定，按飞书普通用户运行得到 `MODEL_NOT_CONFIGURED`，提示只提 `/model`。现在 IM 私聊、开关生效、已设管理员密码且该私聊未绑定时，失败回复（`request_execution._gateway_user_error`）和 `/model` 没有可选模型的回复（`model_profile_service._admin_hint`）追加 `/admin <管理员密码>` 指引；判定唯一入口 `request_worker.admin_binding_hint_for_request`。回归见 `test_admin_identity_gateway.py` 末尾两例。

IM 管理员身份与聊天内审批（主线，2026-09-26 合入，用户决定“支持注册飞书账号为管理员、确认用管理员密码”）。
以前管理员只有本机 local/main：飞书用户永远是自己的 owner，IM 请求也不带审批能力，需要确认的工具一律被拒。现在：
- 本机 `my-agent admin-password set` 保存 scrypt 管理员密码（`config/admin-password.json`，0600）。
- 飞书一对一私聊发 `/admin <密码>`，把 `(channel, user_id)` 精确绑定为管理员（`config/admin-channel-identities.json`）。
  之后这个私聊的请求与控制作用域都经 `admin_channel_identity_for_request` 解析为 local/main。
- 同一渠道身份 10 分钟内错 5 次锁 10 分钟，节流记录持久化，拒绝文案不区分原因。
- Gateway 服务端为这些私聊开启原 `StreamApproval`。`/progress` 投影待确认工具，适配器提示 `/approve`、`/deny`。
  `/approve <密码>` 只批准本会话唯一待决的一次，`/deny` 拒绝；决定都写原 permission bridge 的精确决定文件。
- 密码不进回执（`/admin ******`）、会话记录、请求队列、日志、适配器持久入站或 TUI 输入历史；终端本地拒绝这三条命令。
- 开关 `admin_channel_identity_enabled`；新增错误码 `ADMIN_PASSWORD_REJECTED` 等 6 个。
- 已知边界：后台续跑与子代理的审批在 IM 里仍无人接收；飞书保留原消息，需要用户撤回。
回归见 `test_admin_identity_store.py`、`test_admin_identity_gateway.py`、`test_admin_identity_clients.py`，
设计见 `docs/design/ADMIN_CHANNEL_IDENTITY.md`。

Gateway 安全重启第二批（主线，2026-09-26）：终端 `gateway restart` 默认经 `cli/gateway_restart_handover.safe_restart_from_cli` 写 kind=cli 请求并按状态文件等新进程号 running 或本请求 cancelled（托管自己的工具进程仍拒绝），`--force` 保留先停后起；排空期间 `_RequestDispatcher` 以 `hold_reason=gateway_restart_draining` 调 `dispatch_pending_requests`，只给待处理请求写 `admission_wait_*` 等待事实、不认领，客户端据此续期；TUI `tui_upgrade_follow` 读 `restart_drain.phase` 在页脚提示正在安全重启。回归见 `test_gateway_safe_restart.py`、`test_tui_upgrade_follow.py`、`test_gateway_commands.py`（旧先停后起用例改为显式 `--force`）。

审计只读决策观察（决策线，2026-09-25，本地分支 `claude/decision-audit-controls`，已合入 main `2093631e5`）：新增 `gateway_parts/request_audit_records.py`，
为统一审计工具 `audit_records` 只读扫描请求记录里的 `model_selection_observation` 与 `capability_presentation_observation`，
按 `conversation_claim.thread_id` 归属调用方给出的 owner 会话，字段白名单投影（不含 prompt、工具名清单等），
只看窗口内修改过的记录、一次最多读 300 份，超出标 `truncated`，不写任何文件。入口是 `GatewayTaskBindingWriter.decision_audit_observations`：
队列位置只取写入器自己的请求路径，与实验证据读取同一做法，不信任 agent 自身的 Gateway 配置、不接受模型参数。
回归见 `test_decision_audit_controls.py`，设计见[决策开关、超时自调与审计](../../design/DECISION_AUDIT_AND_ADMIN_CONTROLS.md#5-统一审计工具-audit_records)。

Gateway 安全重启第一期（主线，2026-09-26，用户批准“代理要能自己重启且不出事”、full access 下免确认）：重启请求、两段排空、换进程、续跑与通知落地。`gateway_parts/restart_service.py` 是唯一状态源：`gateway_restart.request`（目标进程号、发起方结构化身份、原因；同一目标的重复请求合并为 `additional_requesters`）、进程内排空阶段、`gateway_restart.completed` 标记与 `gateway_restart_state.json`（冷却起点、近期请求）。服务主循环（`cli/gateway_restart_handover.drain_for_requested_restart`）发现指向本进程的请求后：第一段置 `restart_draining`，请求派发器不再认领新请求（留在 pending）、后台 supervisor 只回收已完成车道，等本进程 admission 在飞数归零，上限 `gateway_restart_turn_wait_seconds`；第二段关闭 `concurrency/restart_gate`，`tool_operation_coordinator` 的新副作用工具停在领取之前（被中断则按 not_started 的 `CANCELLED` 收口），等执行中的工具归零，上限 `gateway_restart_drain_timeout_seconds`（0 不限），超时撤销请求、恢复服务并给发起会话写取消通知。排空成功后写完成标记，按 `planned_restart` 收尾，再由旧进程拉起带 `--after-pid` 的接班进程（systemd 单元 cgroup 或 launchd 标签托管时改为退出码 75 交给管理器）；接班进程等旧进程退出后先消费标记，启动恢复以 `gateway_safe_restart` 原因立即重排旧回合（不加 10 秒延迟，排在新请求之前），再给发起会话写“重启已完成、不要再次重启”的持久唤醒。入口：管理员主代理的 `restart_gateway` 工具（effect=dangerous，只写请求立刻返回）与管理员 `/restart` 控制命令；托管自停闸的拒绝文案改为指向它们。冷却 `gateway_restart_cooldown_seconds`（默认 30 秒），同一会话 10 分钟内最多安排 3 次。回归见 `test_restart_gate.py`、`test_gateway_safe_restart.py`、`test_gateway_restart_tool.py`。未做（后续分期）：终端 `gateway restart` 与部署工具改走安全重启、重启窗口内 `/stop` 找续跑回合、TUI/IM 的重启提示与确认框作废。

托管自停闸与聊天 `/model`（主线，2026-09-25，用户确认 `/recover` 事故的两项后续）：`cli/gateway_host_guard.py` 让 Gateway 服务进程启动时把自身进程号写进 `MY_AGENT_HOSTING_GATEWAY_PID`，工具子进程经 `_subprocess_text_env` 继承（凭据擦洗不删它）；`gateway stop`、`restart`、`start --force` 在写停止请求前比对目标进程号，相等即拒绝并以 2 退出，回合不再被自己切断。`/model` 在命令目录增加会话后缀，成为 kind=model 的聊天控制：`control_service` 延迟导入 `model_profile_service.execute_model_text_control`，与 `/client/models` 菜单共用抽出的 `_scoped_model_host`（owner/线程解析）和 `execute_model_profile_operation`；只做 list/select/set_default，编号取同一列表的可选行，渲染不含接口地址和密钥。TUI 单独 `/model` 在 `_tui_submit_control_operation` 让回本地菜单。回归见 `test_gateway_host_guard.py`、`test_model_text_control.py`。

结果未确认的执行轮有了会话内显式出口 `/recover`（主线，2026-09-25，用户批准第 1 项）：真实会话里模型在回合中执行 `my-agent gateway restart`，Gateway 自杀后启动恢复把该回合 run/attempt 记为 unknown，那条 `run_command` 停在 EXECUTING；自动续跑按 `recover_recorded_active_turn_attempt` 拒绝（`ACTIVE_TURN_OUTCOME_UNCERTAIN`），之后每条新消息都续同一个 active 工作任务，在 `create_attempt` 的 unknown 闸被拒，而唯一人工出口 `recover_attempt_unknown` 没有任何用户入口，会话永久卡死。现在 `gateway_parts/turn_recovery_control.py` 按已认证 scope 解析 owner/thread，读 `thread.workspace_task_id` 的 `main_agent_recovery_block_for_task` 投影：`/recover` 只读列出 `unsettled_attempt_operations`（工具名、状态、开始时间，不读参数和结果正文）；`/recover recorded|confirmed_noop|abandoned` 以用户选定的结构化处置调用 `recover_attempt_unknown`，释放阻塞，下一条消息接着原任务新开一轮。处置取值表 `ATTEMPT_EFFECT_DISPOSITIONS` 放在 `runtime_db/operations.py`，解析器与仓储共用。`create_attempt` 的两处 unknown 闸改抛 `RuntimeRecoveryRequiredError`（`RuntimeConflictError` 子类，`error_code=RUN_RECOVERY_REQUIRED`），客户端文案指向 `/recover`，不再是“请稍后重试”；`ACTIVE_TURN_OUTCOME_UNCERTAIN` 文案同样指向 `/recover`。不自动重做旧操作，不改聊天记录，不按正文猜目标；状态不是 unknown attempt 的阻塞返回 `RUN_RECOVERY_REJECTED`。回归见 `test_turn_recovery_control.py`。

无进程身份的悬挂运行轮改为可见并可显式结清（主线，2026-09-24 晚，用户决定第 5 项自愈）：Gateway 启动的 `_recover_gateway_stale_attempts` 在原进程死亡证明之外，另经 `RuntimeRepository.unidentified_stale_attempts()` 列出 metadata 里没有 `runner_pid` 的 current attempt（旧版本写入、永远无法证实死活），写进 `state.json`/`gateway_run_started` 的 `unidentified_stale_attempts` 计数与 `gateway_stale_attempts_reconciled` 事件的 `unidentified` 列表；不自动判死（同一 owner 库可能被别的运行版本写入，原 RUN-01 合同保持）。结清走显式命令 `my-agent runtime-stale-attempts --settle [--older-than-days N]`，经 `settle_unidentified_attempts` 的 current_attempt CAS 记为 unknown 并在 metadata 记 `recovery_reason=no_runner_identity`。测试 `test_runtime_db_recover_stale.py`、`test_startup_commands.py`。

Gateway 停止时结清在途模型调用（主线，2026-09-24，用户决定第 4 项，已合入）：`_cmd_gateway_run_cleanup` 收完三条循环后调用 `agent_core/model/call_runtime.settle_open_model_calls_for_shutdown()`，把进程 agent 账本里仍是 started/first_token 的调用一次性记为 failed，错误码 `MODEL_CALL_INTERRUPTED_HOST_SHUTDOWN`、类型 `HostShutdownInterrupted`，用量继续按缺报处理（不补零）；有在途调用才写事件 `gateway_model_calls_interrupted`（call/request/run 身份、后端、模型、账本用途桶、是否见首 token、耗时、估算输入、HTTP 尝试数、是否探针、原因码，不含正文），收尾事件与控制台行新增 `interrupted_model_calls` 条数。账本模块出错只记 `gateway_model_call_settlement_failed{error_type}`，不中断收尾。边界：只覆盖 Gateway 进程 agent 自己的账本（2026-10-02 J17 起，同进程登记过的 runner worker 与 owner 池 agent 账本一并结清）；子代理 runner worker 的账本在其自身生命周期内结算，非正常退出（kill -9、断电）留给启动对账切片。测试 `test_gateway_model_call_shutdown_settlement.py`。

线程中断标志不再随 ident 复用串到新线程（已合入 main `761ef2ab2`，双机已部署 `runtime-step11b-240d0f70`）：`concurrency/interrupt.py` 的中断标志改为记住立旗时的线程对象（弱引用）。线程已退出或 ident 换了主人即视为过期并清除；给已退出线程立旗直接落空，关闭竞态里晚到的立旗不再残留。此前长期运行的 Gateway 里，新线程可能复用带脏标志的 ident，被静默、随机地取消。公共接口不变。

Gateway 停止时主动取消在途决策（已合入 main `25650830d`，主线 owner 同意的一行）：`_cmd_gateway_run_cleanup` 置位停止事件后，立即调用 `decision_policy.cancel_active_decisions_for_shutdown()`，让正在等待决策模型的前台/后台调用回到原方案，关闭后不再发新决策。它只取消本进程内登记的决策句柄，不读写持久状态；用 try/except 包住，出错只记异常类型事件 `gateway_decision_cancel_failed`，不中断后续清理。停止时后台模型请求的结构化"被中断"记录由主线 owner 紧接着另加。详见[接入设计](../../design/DECISION_MODEL_INTEGRATION.md)第 4.2 节。

决策实验对照记录与授权内自动晋升（本地分支 `claude/decision-experiment-records`，已合入 main `5306c9483`）：只观察实验调用经原账结算后，结构化对照条目（身份、配置版本、基线/候选名单、结算视图）经能力观察出口拆出写进同一请求记录的 `experiment_records`；回合正常收尾时按结构化工具账补写实际调用工具名，停止/关闭的回合不补写。`/experiment apply skill_tool …` 另授权宿主在证据规则（≥3 可比较样本、全部 charged、短名单召回 1.0、有节省）满足时，于回合收尾在精确回合锁内经原设置 CAS 把本会话 skill_tool 改为 apply，用户后改、撤销、到期、被替换都跳过不覆盖；回执写在 `experiment_records.promotion`，已有即不重试。普通请求零 I/O、请求字节不变。详见[E1 交接第三片](../../tasks/DECISION_MODEL_EXPERIMENT_E1_HANDOFF.md#第三片e2-对照记录f1-证据评估与授权内自动晋升2026-09-25)。

决策实验授权入口（本地分支 `claude/decision-experiment-send-gate`，已合入 main `2cf214bd5` 等）：HTTP `/ask` 与文件队列沿 `/audit … prepare` 同一任务命令机制接收 `/experiment observe skill_tool <时长> <HTTP次数> <输入token上限> <任务>`，参数冻结进排队请求的 `system_task`、模型只见任务正文；新增 `request_experiment.py` 在主轮绑定后、首个模型调用前于精确回合锁内写 `experiment_grant` 回执并调用 E1 授权原语，重放/重启不再授权，失败只提示用户、不阻断业务。发送硬门、经验输入上界与结算归决策服务和传输层，详见[E1 交接](../../tasks/DECISION_MODEL_EXPERIMENT_E1_HANDOFF.md#第二片experiment-授权入口经验输入上界与发送硬门2026-09-24)。

能力推荐观测写进请求记录（本地分支 `claude/decision-capability-observation`，已合入 main（P4-G 真实验收随 `7143ef631` 关闭 item 13））：真的发起过能力推荐决策时，结构化观测（码、版本、名称与计数，无正文）经独立 observer 追加到 `capability_presentation_observation.entries`，最多 8 条；与模型观察同一 active-turn 事务，回合终结时照原语义抛中断，其它写盘失败只放弃这一条，内存请求同步更新。原展示回调、已有键不变。

Gateway 消息文件流式读取（本地分支 `claude/decision-gateway-message-reads`，待审）：建索引、近期产物、追加与补写去重不再按行数整块物化尾部，改为与原实现逐项等价的字节有界流式读取；4.2M 字符夹具上准备期峰值 21.33→0.82MB、全程 22.65→10.03MB，每次请求三次读取约 122→19ms。详见[容量审计](../../tasks/DECISION_MODEL_CONTEXT_AUDIT.md#gateway-213mb-峰值来自整块读取消息文件2026-09-24已实施待审)。

媒体会话越过压缩点（本地分支 `claude/decision-media-preflight`，.9 真实验收已通过，待审）：未压历史带图时，preflight 只守窗口硬上限，越过压缩点也不再整轮失败；越过窗口时强制恢复报 `COMPACT_REQUEST_NON_TEXT`，客户端文案说明是图片等非文本内容使压缩不可用。详见[容量审计](../../tasks/DECISION_MODEL_CONTEXT_AUDIT.md#媒体会话越过压缩点2026-09-24本地修复)。

12.4来源生命周期首片仅机械兼容显式只读Sequence：`_gateway_conversation_refs`按是否给出来源启用完整投影，防止换容器后误走普通展示窗口；history_projection接受非字符串Sequence。宿主的完整请求冻结/释放尚未重构，相邻回归另行记录，不把本片当全链内存收口。12.7固定旧包的同会话压缩/显式跨模型真实缓存另有证据，详见[真实验收](../../tasks/DECISION_MODEL_REAL_VALIDATION.md)。

12.4 第二片 2a（本地分支 `claude/decision-12.4-2a`，未合入）：Gateway 上下文与恢复候选只保存只读历史来源，移除 `_gateway_conversation_refs` 和具体副本；4.2M 字符下种子准备驻留约 54KB，首次发送前峰值从 29.8MB 降到 21.3MB，摘要期峰值留给 2b。独立评审后：来源冻结投影时刻，终态折叠不随解析时间变化；删除 `_conversation_prompt_section` 生产不可达的 `include_transcript` 正文/摘要分支，原先断言该分支的两个用例改为断言生产路径（摘要只在种子历史段，操作证据只在上下文段）。详见[容量审计](../../tasks/DECISION_MODEL_CONTEXT_AUDIT.md#宿主历史种子只读来源2a2026-09-23本地)。

12.4保留历史完整投影已本地实现：Gateway、后台和child的Compact来源/候选不再套普通字符窗，完整材料统一进入原容量门；普通展示保持原规则。73项联合及416项相邻回归通过（含重叠，不累加），整项12.4及11/18不变。见[容量审计](../../tasks/DECISION_MODEL_CONTEXT_AUDIT.md)。

Gateway Compact的原visible范围规则现编译成逐行selector，公共message_selection沿固定完整尾界两遍验证/筛选；后台通过原Store延后正文，共用同次任务范围。writer/CAS与执行身份不变。12文件326项通过，4项主线独占后台fake Store签名待集成，整体gate未通过；12.4仍开放，详见[容量审计](../../tasks/DECISION_MODEL_CONTEXT_AUDIT.md)。

决策模型第12.4媒体整合本地1419项联合与严格gate通过：普通媒体沿原模型发送，未知模态不自动切模型或提交强制Compact；摘要覆盖只到完整文字前缀，原生媒体后缀保留。原媒体M3验收不替代集成版证据；11/18和旧全仓八项失败状态不变，详见[容量审计](../../tasks/DECISION_MODEL_CONTEXT_AUDIT.md)。

Gateway/child的无transcript活动归档已移除先粗估提交再重新准备的旁路，统一复用完整请求候选与同次发送。混合transcript+carried在公共恢复器同时替换原历史及已标记工具交接，单次CAS封印双来源；普通摘要失败、未知IR、超量及取消不发送恢复业务。本片32文件738项与严格gate通过，准确边界见TESTS；初次/手动与真实native工具IR组合仍未完成。

Gateway/child现通过原canonical loader绑定同一Compact scope/view，真实恢复参数在CAS后取得获胜checkpoint。后台也已接公共完整请求恢复及活动归档纯投影；定向验收见TESTS。初次/手动、其它宿主活动归档和混合超大来源仍待统一，12.4保持未完成，未部署。

后台Compact已本地接同一scope/view的摘要注入和精确覆盖，局部来源/提交不改全线程摘要和游标；18文件联合420项通过，最终验证见TESTS。此片不证明完整恢复payload，Gateway/child准备同view、初次/手动和真实缓存仍待验；唯一TODO的12.4保持未完成。

Compact检查点底座已写v3，区分提交前驱与摘要基础；局部CAS保留全线程摘要/游标，新工具恢复按完整执行身份处理。后台实际选择scope并将同一摘要view交给注入和隐藏的接线尚未完成，12.4仍不关闭。

后台上下文的 `prepare_background_context` 保留原事实读取与进度对账，`render_background_context` 只消费冻结值并调用原预算器；`BackgroundHistoryProjection` 保存同次任务范围与摘要投影，纯种子投影不重读任务。完整后台Compact接线仍待作用域检查点边界闭合，不能把全局新摘要给detached或窄审计事件。

Gateway恢复协调已抽到 `agent_core/compact_request_recovery.py` 与child共用，原payload/CAS/取消证据保持；Gateway模块只负责自己的历史投影和边界事件。

- 第 12.4 项 Gateway overflow 已本地接通完整恢复请求计量：只读保留原来源，真实请求准备后生成摘要候选，原 checkpoint/CAS 成功后直接发送获选材料。两协议、工具开关、取消/代次竞争/摘要错误及后续工具轮等 16 文件联合 337 项通过；HTTP 为内存替身，未部署。子代理、后台、初次加载及手动 Compact 仍待接入，完整进度见 `docs/tasks/DECISION_MODEL_CONTEXT_AUDIT.md`。

- 主会话自动模型选择的 Stage A 已建立原线程版本事实：`model_selection_revision/source/last_explicit_revision`
  随原线程一次原子更新，显式同值选择也前进版本并终结 pending 子代理建议；旧数据全缺才归一为未知，坏字段拒绝。
  本片只提供宿主并发/恢复事实，尚未启用主会话自动采用，也不增加逐片确认或永久固定模型。
- P5-D Stage C 在后续独立片已把 Gateway 请求级建议接到主会话首次真实发送前：原完整请求与候选 provider payload 验证、目录代次→准确车道 T→线程 CAS；发送前明确拒绝才回原模型一次，HTTP 后不跨模型重发。fake HTTP 本片34项、联合302项通过，真实供应商验收待做；工程容量估计不能称为精确 token 上界，详见 `docs/tasks/DECISION_MODEL_MAIN_MODEL_ADOPTION_HANDOFF.md`。
  详见 `docs/tasks/DECISION_MODEL_MAIN_MODEL_SELECTION_HANDOFF.md`；Gateway 的 lane/模型作用域重排仍待后续片。

- Jev 能力推荐的同一 Gateway 请求展示复用已核对的内存选择：原执行回调保存是否评估过和采用的 Skill/工具展示，transcript Compact 与超窗重试按当前身份、权限和连接重新核验。无效则清除本回合旧值，已评估回合不再次调用 Jev；新请求从基础面开始。122 项本地组合覆盖 DB attempt 轮换、动态名卡/schema、失效和单次建议；原溢出及更多回归仍在收口，尚非真实 TUI 验收。

TUI 观察超时不再标记业务失败：canonical terminal 优先检查，同请求/同游标退避续等，页面退出收口；plain 有限等待保留。官网 M2.7 原页迟到回复及暂停恢复对照通过，详见 TESTS。

独立资源线新增连接寿命和空闲 owner 回收：16 个 HTTP worker / 128 在途不变，socket 空闲 5 秒、排队 2 秒后明确拒绝；状态计数改为目录类型复用。请求持有 owner 精确实例租用，维护不续空闲期，60 秒空闲且无持久硬事实才退池；不改执行状态和原队列。100 身份/50 执行槽已在受限测试机用假模型验证，官方真实 TUI 单列；尚未合并默认环境，见 [资源合同](../../design/TUI_RESOURCE_LIFETIME.md)。
- 插件面板入口 `/client/plugin-panels`（第 9 步，本地开发）：可信来源检查先于读正文，owner 只由 Gateway 作用域解析，冷 owner 不加载实例；
  活动投影复用 `conversation_agent_activity` 只读结果，交给进程内唯一展示服务；服务随 HTTP server 停止关闭。合同测试见 test_gateway_plugin_panels。
  第 10 步：另附本 owner 会话列表的惰性读取函数（只在面板订阅 `sessions` 主题时调用，白名单字段，读取失败按空列表）。
- 插件宿主只读 API `/plugin-host/query`（第 10 步）：回环来源 + 按插件激活发放的令牌，只读主题白名单；服务启动时登记回环地址、停止时清空全部令牌。

插件命令流的取消原语现直接引用 `common/cancellation.py`，不再越层依赖 tooling。保持逐请求取消和原审批运输，发布前回归进行中。

- 独立插件命令的交互审批已有本地实现：原 HTTP 请求线程执行，消息流运输原审批和结果，心跳仅检测本连接离开。
  同机 TUI 使用原 GatewayPaths 及服务端规范 owner 派生审批地址，覆盖按用户隔离关闭时的 owner 映射。
  复用 StreamApproval 和原文件桥且禁用会话批准缓存；每次 Enter 的令牌不借主/子任务，断连不自动重发。
  临时 HTTP/MCP 与 TUI 控制器组件已验证，完整实际多 TUI 装卸仍待验收，未发布部署；详见 TESTS。

- 配置命令已有本地接线：HTTP/direct 共用原管理员、来源权限、宿主请求和 ToolExecutor；正文只含文件引用，值只写私有安装表。
  安装表 v2 同次保存配置与版本，旧 v1 显式迁移；目录 v2 带安装版本使旧配置请求过期。Gateway/客户端开发回归已覆盖原入口。
  查询仍只读原结果，UNKNOWN 不重跑；没有新增队列、Agent 初始化或后台进程。启用、撤销与真实 TUI 装卸尚未完成。

- 第 4 步环境准备已有内部源码与临时 venv/pip 组件验证，尚未接 Gateway 启用动作。
  原 owner 配额锁增加显式非阻塞准入，旧调用默认等待不变；环境竞争时返回配额不可用，不另建锁或后台队列。
  原安装状态不因候选目录存在而启用；激活、撤销和实际多 TUI 验收仍待完成，详见环境合同及 TESTS。

- 第 4 步管理适配已在本地接线、未发布部署：`/client/plugins` 与 ask/control 复用原管理员授权，安装进入独立原运行及唯一工具执行器。
  查询按原请求只读，不初始化冷 owner 或重跑操作；超时保留未知及查询编号，目录刷新失败不抹掉已知结果。
  模型配置和插件管理共用 `owner_conversation_store.py`；完整代理和冷入口共用 owner 路径权限裁决。独立环境、激活和撤销仍待完成。

- 宿主目录片已发布同版双机，TUI 151—153 所测框架入口通过：`/client/plugins` 和 ask/control 共用原 owner 解析，返回不可变声明及 revision。
  冷用户不创建 Agent/thread；无中间件本机与群聊 metadata 保留原规则，不重做 auth。
  旧版本或缺失业务版本明确拒绝，不自动重放，不进入原控制或队列；实际插件贡献仍为空，装卸尚未实现。

- 参数次片已发布同版双机，所测 TUI 入口已复验：`ask/control` 在原鉴权后消费公共插件静态帮助或结构化错误。
  不新增 ControlKind，不触发旧控制回执持久化、guidance、模型或普通队列；后续宿主片已接 owner 声明投影，实际插件执行身份留生命周期实现。
  483 项相关回归及严格 gate 通过；TUI 146 的 Tab→Enter、两端各 13 类命令检查通过，143 原失败及普通任务质量单列。
  TUI 150 的活动请求首秒已验证静态命令分流，原 attempt 自然完成；未进入原生正文、guidance 或 Shell。

- 插话网络重放已收紧到原 mailbox 的旧/新 turn 排序锁与准确回执：先修提交/确认批次，只有最新 pending 才预留后继。
  回应显示实际回执状态；候选 ID 与 DB current 成对 CAS，半写失败沿原 pending 重试，模型与 runner 启动留在锁外。
  文件模式准入也已实现并发布，累计源码全仓与严格 gate 通过；TUI 138—142 分项复验和未实测旁支见 TESTS。

- 当前停止源码在主 Goal/task 外层锁下短读 Gateway T，释放 T 后进入 creation→子 Goal；主/子资源在同一控制边界固定。
  异步清理只接收冻结批次，不持 agent、不重扫后来恢复的孩子；PTY 或子树准备错误仍保留其它已提交清单。
  终态孩子保留业务结果，独立 runner 沿原心跳转交原轮取消。已同版部署双机，实际主后台、孩子、PTY、孙代理与另一会话隔离已验。

- 主资源停止已发布：持久主任务按正式 task/run/attempt 关闭权限，再冻结 v2 后台清单。
  原热请求绑定过期时不向恢复轮发任务中断；停止准备与 Goal 显式恢复串行，旧后台片在绑定新 attempt 前检查中断。
  进程清理在锁外消费原清单，部分失败保留已提交回执；后台退出确认与 PTY 异步请求分开。
  该片 20 个相关文件 735 项开发回归通过；后续源码已补 direct/local 与无持久任务热请求的主链，完整子树后台资源现已在源码接通固定清单，TUI 137 原失败未关闭。
- 无持久链接的热请求在原 T 锁内读取正式运行绑定，释放 T 后关闭精确权限并冻结主资源；已晋升、会话/绑定不可读和过期代次返回未确认。
  不补建 task link 或按请求编号扫描历史 main；此旁支本轮仅有开发回归，不能借 Gateway Goal 验收声称真实命中。

- 公共命令首片已发布并同包部署：HTTP ask/control、普通文件提交和旧队列执行统一读取公共命名空间判据。
  `/plugins@` 的缺 ID、异常后缀与正文参数均明确拒绝；原请求、中断回调和旧 guidance 保持不变。
  不新增插件控制类型或执行器，187 项相关定向（含文档测试）通过；实际命名空间与普通工具链已验，TUI 137 暴露的后台资源停止缺口已修复并有新版独立复验，参数与宿主声明目录随后独立发布验收，第 3 步本轮框架范围收口；真实插件装卸与业务权限仍待后续实现。

- 同一前台请求和后台工作片跨 Compact 保留宿主的精确拒绝列表，修复重建运行参数后再次询问已拒绝调用的问题。
  与子代理 Goal/Compact 接续共用运行参数链，不新增持久表、不提升批准、不改变控制语义。
  529 项相关定向及本地严格 gate 通过；当前为本地候选，双机安装版复验尚未完成。

- 请求适配已独立上下文、绑定、历史和输入渲染，后台从会话领域共享完整历史行；原锁、持久路径和提交顺序不变。
  请求执行文件 3,630→1,182 行，110 个定义/常量逻辑一致、666 项定向通过；新版双 TUI 暂停、压缩、重连、
  70 秒原程序续采和双子代理插话路径通过。报告初次遗漏合计、错误心算和未完全修正的间隔范围保持失败记录。

- 请求编排已分离流式缓冲、事件投影及审批组件，恢复直接沿原 chunk 地址发布终态。
  前后台 Compact 携带共用纯计算，释放和提交时机保持；定向 510 passed、3 skipped、3 xfailed，
  严格尺寸 hard=0、基线不变。真实双 TUI 的子代理/插话、审批缓存、压缩重连已验；暂停后工具仍写入的
  失败已沿公共进程树终止修复并复验：暂停静止、压缩重连和真实程序续采通过，另一会话未中断。
  强制终止的 native 信封缺口保留为边界；请求适配后续拆分见上项，下一批进入存储组合。

- 后台单片执行、历史提交与交付已经分别独立；调度器保留准入、唤醒确认和退避。
  交付沿原顺序外发、canonical 提交及整封冻结，状态在原抑制位置实时读取；没有新队列或旧入口转发。
  四路真实 TUI 已覆盖返回、停止续做和 Goal 压缩重连；路径和时间戳产物错误按失败留证。
- 同任务新请求的归档先使用绑定后的 canonical run，避免 workspace 与收尾身份冲突而残留 RUNNING。
  request 保持当前消息编号；准备目录失败只结算本次新 attempt，既有 CAS、权限和未知副作用门不变。

- 后台工具策略已从 `runtime.py` 独立到纯计算模块，目录、owner/task 收紧及投递限制语义保持。
- 后台 Goal 状态处理与地址选择分别归 `background_goal.py`、`background_routing.py`；原事务、读取时机和租约顺序保持，删除混合职责 GoalMixin。353 项相关回归通过，新安装版实际 TUI 尚待验。
  持续 Goal 自动续跑新增结构化连续空片熔断：默认 3 片，配置 0 不限；到限沿既有 paused/`/goal resume` 路径恢复，reason code 与提示入原 host notice 队列。
  wake 基线与每片工具账只读，不解析回复正文；详见 `docs/design/THREAD_GOAL_LIFECYCLE.md`。定向测试通过，真实 MiniMax 与 TUI/IM 收件仍未验证。
  现有后台运行、观察、进程测试及独立导入边界共 `201 passed`；真实多 TUI 长任务矩阵已留证，边界见可维护性评估。
- 后续上下文与历史种子拆分保留同一 canonical 历史、任务范围和失败合同；不迁移执行权、锁及投递事务。
  当前候选真实双子代理返回与插话通过，Goal 暂停、压缩、重连后恢复到 8 条唯一记录，平方合计 204。
  同轮发现首次 `/goal` 丢 TUI 工作目录，已沿控制回执与共用校验修复；355 项定向通过。
  新 TUI 的实际 pwd、线程 cwd 和产物一致；启动后替换为空目录外部链接，在创建 Goal 前被拒绝，无外部写入。

## 当前事实源

单 Gateway 管理请求、会话控制、调度与交付；多个 TUI 是独立客户端。owner/thread/task/run/attempt 必须保持显式，展示与扫描索引不拥有执行权。

## 已落地约束

- 真实多 owner TUI 补验发现第二层标识遮蔽仍改写路径中的 owner/request；已让标识投影使用同一
  私有通道事实并保留路径，独立编号继续遮蔽。最终回复/流式/历史与外部通道分别验证。

- 本地队列前台消息按宿主 `cli_chat/cli_gateway` 来源选择私有展示通道；自定义 owner provider
  继续只负责身份，不再导致完整绝对路径被砍成文件名。流式、final、repair 和落账 channel 同源，
  历史回放不二次缩短路径；HTTP/IM 和未知来源保持原脱敏，rich 开关不扩大可见性。

- 停止结果不投递空回复，但保留已经发生的原生工具往返；模型/工具循环抛错也先通过精确会话回调
  提交历史，再返回原错误。空正文异常沿正常 final/repair 去重，结果未知不能假称成功或已压缩。
  前台正常/慢模型及子代理真实 TUI 已验证 5/7/10 组中断前工具往返进入下一轮投影。
  后台静默工作片补齐 native 写入；公开 final/投递重试按独立宿主回合去重，不补造旧版本缺失历史。

- 旧会话未配置模型仅冷却仍会反复报错；已改为 typed 配置依赖等待，当前会话选择可用模型后恢复。
  普通错误保持原 30 秒单调时钟冷却，健康会话不受阻。退避独立、有界、线程安全，原持久事件和 Goal 不变。
  后端构造与恢复检查复用同一缺配置判据；384 项联合定向通过，真实 Goal 菜单选模型后原任务自动完成。
  原有 Goal 错误收口不再消费配置依赖的 wake；其它错误与显式暂停仍保持原边界。

- 主会话后台命令完成通知进入原 wake 队列；owner 硬事实发现覆盖未发布记录，Gateway 重启可补发。
  活动回合消费同一事件，不另起主代理。自然收尾补报共用队列和 claim 准入校验，回执未落盘先等待。
  新版真实 TUI 首轮结束后收到约 91 秒采样退出通知，自动读取日志并公开汇报；配置可关闭。
- 长后台片已接收完子代理结果后，开始时冻结的 child phase 不再抑制 final 或要求无事件的额外轮次；
  当前子树、未读邮箱和 Goal 状态仍生效。定向竞态覆盖，新双子代理 TUI 有最终回复和 completed 记录。

- 客户端等待补修：系统时间前跳导致 TUI 误报等待超时、后台却继续执行。轮询入口将 deadline 转为单调时钟，
  活动续租也使用同一时钟；前跳、回拨、真实无活动超时及队列租约定向验证通过。
  正常模型真实 TUI 注入客户端一小时校时跳变后，七轮任务自然完成并收到唯一终态；未修改主机时钟。

- 新中断语义及后台插话已过真实 TUI：主代理 `/interrupt` 仅中断当前轮，active Goal
  保留原任务身份并使用现有去重 wake；`/stop` 才暂停目标并回收子树。普通聊天不暗中恢复暂停目标。
  新 attempt 与关联变更使用同一转换锁；旧取消结论不能覆盖新一轮，绑定冲突不伪称历史损坏。
  后台普通输入不再只认 processing 请求；精确 running claim 可沿原 guidance/输入回执消费，裸活动链接仍不授予插话权。
  暂停后合法恢复在 attempt 换代事务重开 TaskRun，历史关闭记录保留，避免最终完成仍挂旧 cancelled。
  后台模型输入编号与原 task 一致，回执真实消费后撤下等待提示；先后完成的历史目标不触发冲突迁移。
  六路增量验收发现子代理完成信封把该 Goal task 编号当普通 user request 查询；现先验证 Goal 归属，
  排除不对应用户消息的持久编号，混合普通请求保持严格历史校验。原现场和第二个新目标真实复验已过。
  追加任务的主代理追问又暴露新消息编号误作执行 run；现主入口回填真实 run/attempt，保留消息 ID。
  真实权限门、Compact 再入、旧代次拒绝定向已过；原会话恢复 14 项测试通过，另一次等待两名孩子时
  追问可执行真实命令且孩子继续运行，未放宽权限门。

- 前后台使用同一 canonical 历史，展示摘要的 recent limit 不裁掉模型历史。
- 后台答复先落权威会话记录；模型 provider 名不能冒充消息通道。
- 请求重复、控制 outbox、父级唤醒和交付回执使用稳定身份去重。
- 就绪检查、监听地址与鉴权分开；后台扫描不能阻塞客户端输入线程。
- 模型统计通过原有有序事件和会话活动快照投影；主/子独立保存最近数字，渲染和逐 token 到达都不扫描用量文件。
- 正常回合、持久目标与依赖等待使用不同结构化语义，不因临时沉默自动宣告完成。
- 持续 Goal 的安全续跑不依赖工具次数或 Todo，统一使用去重 wake；每个命名目标有精确任务身份。
  目标回合快照区分兄弟目标，前后台 Store 共用目标时钟。单目标真实完成，多目标最终表现继续复验。
- 未配置模型时 Gateway 仍可承载设置与历史；生成入口返回 `MODEL_NOT_CONFIGURED` 并提示 `/model`，不选择占位或离线模型。`gateway_status` 只投影当前调用方模型，不再向模型展示另一份启动默认模型。

## 未关闭

执行器无结果退出、恢复积压公平性、旧目标冲突与小时级慢模型组合仍需修复或验收，见 [全局状态](../../../STATUS.md)。不要将进程存活等同于每条 runner 存活。

## 修改入口与验证

结构见 [04-structure](04-structure.md)。改生命周期或恢复时，检查运行账本、队列、wake 回执和 TUI 可见终态。最终验收按 [TESTS](../../../TESTS.md) 走真实 TUI；生产用户会话、秘密配置及私有日志不纳入仓库。

首次自动Compact已本地接公共完整请求准备：原会话加载暂缓提交，PromptBuilder冻结后先压缩再自动选模。手动Compact在车道内按全线程来源判空，回执只报告历史估算。组合验收见TESTS，真实供应商与完整IR边界仍待验。

首次恢复宿主只在请求带有会话来源时安装（2026-09-23 修复）：未绑定 thread 的 ask 此前会在 `compact_source` 为空时抛 AttributeError，导致无会话请求全部失败，Gateway 场景测试因此失败。现在与 overflow 入口共用同一判定，没有来源就不安装宿主；入站附件无效的 `INPUT_MEDIA_INVALID` 也已登记到唯一错误合同。

外层typed overflow已接同宿主原生IR carry；真实循环释放未提交插话，Gateway按ID过滤后交下一次完整准备，原ToolCall身份和完整正文保留。恢复权限和模型前缀重新准备；无可压来源显式拒绝。此片隔离联验中，实际安装版与供应商证据仍待补。

<!-- 媒体来源片 3adb61904 的既有记录；不代表当前 Compact 集成已验。 -->
TUI 媒体请求已接通：input_media refs 与 ask 执行选项及幂等指纹同行，worker 在 owner 解析后验证路径/大小，再进入原 native user history。官网 M3 图片、视频与重连续问通过；官网 M2.7 100 请求/50 槽全部完成。详细资源口径见 TESTS。
- 客户端错误文案新增 `COMPACT_VISION_SUMMARY_FAILED`（随图摘要本次失败，下一次压缩自动改走归档引用，不必换模型），先于通用 `COMPACT_` 前缀匹配；见 [媒体压缩策略](../../design/COMPACT_MEDIA_POLICY.md)。
- 2026-09-24 深夜：`my-agent status` 与 `gateway status` 在 Gateway 启动写进 state.json 的 `unidentified_stale_attempts` 大于 0 时出一行提醒并指向 `runtime-stale-attempts`；只读投影，不查库、不结清。同批：预检与 `_automatic_noop` 的上下文估算按已知图块数 × `input_media_token_reserve` 加预留，多图上下文不再被低估（见[媒体压缩策略](../../design/COMPACT_MEDIA_POLICY.md)）。
- 2026-09-25：审批链新增 owner 长期授权——工具 runtime policy 用 `ApprovalPolicy.owner_grant_parameters` 声明"可长期允许的一类操作"，审批请求 binding 带 `grant_key`，面板多出 `approved_owner`；`StreamApproval` 先经宿主提供者核对 owner `operation_grants`（已授权直接 `permission_resolved`，不发面板），用户选长期允许时由 `request_execution` 注入的 `grant_recorder` 写 owner `tool_policy.json`。首个使用方是后台服务 `background_listen_scope=lan`。
- 2026-09-24 深夜：Gateway 停机收尾在模型调用结清之后只读列出 owner 后台会话权威目录里仍未终态的受管进程（`gateway_parts/background_sessions.py`），写事件 `gateway_background_sessions_surviving`（条数 + session_id/status/uptime/command/监听范围事实），收尾后把条数并进 state.json 的 `surviving_background_sessions`；`my-agent status` 在 Gateway 未运行时显示 `background_sessions_after_stop=N`。这些进程按设计跨 Gateway 存活，停止仍走显式控制，不在停机时杀进程；监听地址边界（是否只允许 loopback）待用户拍板，见 DESIGN_LEDGER。
- 2026-09-25：实验授权回执 `request_experiment._receipt` 的可选字段改为显式关键字参数（`authorization_id`、`code`，非空才写入），回执形状不变。原先的 `**fields` 违反架构守卫 `test_product_code_has_no_var_keyword_service_interfaces`，是全仓回归发现的。
- 2026-09-25：插件面板服务 `plugin_display_service` 按配置 `plugin_process_sandbox` 给面板连接的插件客户端带上同一沙箱开关（与业务连接、启用候选一致），默认关时行为不变；见[插件进程 OS 沙箱](../../design/PLUGIN_PROCESS_SANDBOX.md)。
- 2026-09-25：Gateway 状态文件 `gateway_state.json` 与 `/status` 新增结构化 `runtime_prefix`（进程 `sys.prefix`），供 TUI 判断自己是否与 Gateway 同一安装并在空闲时自动重启到同版客户端；见 [TUI 交互规范](../../design/TUI_DESIGN.md)。发布工具切完 Gateway 后会检测并重启同机 IM 适配器守护进程（仓库外 claude-tools）。

## 2026-09-25 能力包调度与长任务（本地组件阶段）

定时任务的 skill_refs 现在保留包类型、包 ID、摘要与激活代次；后台启动前必须全部匹配。
主会话首次读取能力包，在原 ThreadTaskLink.skill_snapshot_refs 固定版本；重读幂等，原锁内并发合并。
新轮验证已用版本并保持发现其他包，升级或重装不会静默替换旧任务；普通临时轮继续使用逐轮快照。
本地引用／调度／会话／能力授予七文件114项组合通过，真实原生 TUI 与发布尚未开始。
详见[能力包 Goal](../../tasks/CAPABILITY_INTERNALIZATION_GOAL.md)。

- 2026-09-26：owner 唤醒发现 `owner_wake_discovery._has_pending_memory_curator_work` 的失败退避改为与 Curator 自身同源的 `curator_failure_retry_seconds`。普通失败仍是 300 秒；`CURATOR_MODEL_NOT_CONFIGURED`（owner 没选模型）等一小时，发现层不再按维护周期反复种回登记表、重建 owner 实例（真机：两个未选模型的 owner 每约 7 分钟失败一次）。见 [memory 进度](../memory/02-progress.md)。
- 2026-09-27：`/settings` 与 `/settings all` 的总览新增“配置告警 N 条”：把 `AgentConfig.config_warnings` 与 `CapabilityConfig.config_warnings` 合并列出，每条注明来源（agent 主配置 / capability 配置），N 为 0 时不显示这一行。此前两个来源都没有展示点，参数减量忽略掉的已删/未知键用户看不到。取告警只读字段，不解析消息文字；memory doctor 的 `memory_config_warnings` 出口未动。
- 2026-09-27 后续两项同批：①`settings/services/_normalize.py` 新增 `describe_raw_value(key, value)`，告警回显配置值统一走它——凭据键不回显（写“已隐藏”），其他键截到 80 字符并标“已截断”，覆盖原 6 处 `got {value!r}`；②`_config_warning_lines` 改成先压平两个来源再过滤空项（原实现是 for→for→if 三层嵌套，违反“新代码不超过两层”的项目约定，code-size 报 `nesting:...:_config_warning_lines`）。
- 2026-09-28：凭据类字符串配置补类型校验（T3 真实 TUI 验收发现写错类型时没有任何告警：`embedding_api_key` 写成列表会原样进入运行配置，`feishu_app_secret` 写成列表会被静默变成空串）。
  - `settings/services/_normalize.py` 新增 `CredentialFieldsService`，排在归一服务最前面。
  - 字段名单由 `credential_string_fields(AgentConfig)` 从配置类声明推出：键名是凭据且声明为 `str` 的字段，新增凭据字段自动纳入。
  - 统一口径：
    - 字符串原样保留；
    - 整数沿用“纯数字没加引号也按字符串还原”；
    - `None` 与留空读成的 `[]` 按没填取默认值，不告警；
    - 其它类型告警 `<键>: expected a string, got 已隐藏（凭据不显示原值）; using default`，并回落默认值。
  - `/settings` 总览的“配置告警 N 条”因此会列出这些键，原值不出现。
- 2026-09-28：插件命令执行前被拒（rejected）时，回执在中文说明后另起一行“错误码：X”（如普通用户执行仅管理员子命令得到
  `PLUGIN_PERMISSION_DENIED`），Gateway 普通回执与交互命令流两条路径都按 WARNING 记 `PLUGIN_COMMAND_REJECTED error_code=… action=…
  request_id=…`。此前服务层已有码，但只转成中文说明、TUI 只打印说明、Gateway 不记日志，面板与日志都看不到码（R16 实测）。
  管理员执行行为与执行后的失败/成功文案不变；合同测试见 test_plugin_management、test_gateway_plugin_management、test_host_command_stream。
- 2026-10-02（C14 后续，ds1，分支 `worker/ds1-c14-followups`）：非 Python 插件 enable 的确认预览回执不再是“被拒”，
  `plugin_command_service._log_rejection` 对 `details.reason == "confirmation_required"` 不再追加“错误码：X”文本；
  回执带自己的状态 `state=confirmation_required`，error_taxonomy 登记 `PLUGIN_CONFIRMATION_REQUIRED`
  （category=state、retryable=True、RecoveryAction.REQUEST_USER_INPUT），不按文案或参数错误处理。
  TUI（plugin_http_response）与 IM（execute_plugin_control）同经 `_log_rejection`，两入口一致；
  普通被拒（如权限）仍按 2026-09-28 口径追加错误码。普通用户看到的管理动作文案也改为结构化区分：
  权限不足标“（仅管理员可用）”，真正未开放的动作仍标“（尚未开放）”，见 04-structure 的 C10 段。


## gateway stop 列出遗留后台进程，并可显式一并停止（2026-09-28，分支 `my-agent/self-dev-4`）

托管后台进程不随 Gateway 退出而停止（生产部署依赖这一点），但原先既看不到它们、也没有回收入口：
回合被 /interrupt 后后台进程继续运行，用户再 /stop 只会得到"当前没有运行中的内容"。
`gateway stop` 现在默认按结构化事实列出本 gateway 登记且仍在运行的后台进程（所属 root task/run、pid、启动时间、状态），
**默认不停止**；加 `--stop-background` 才走既有资源停止路径（`ProcessSessionStore.request_stop` 冻结停止意图，
原 host 的 `terminate_process_tree` 按进程组回收，孙进程随之结束——只给登记 pid 发信号会漏掉它们），
`--background-timeout` 控制等待确认的秒数。停止失败按非零退出码如实报告，不谎报已停。
重启（`gateway restart`）不隐式停止后台资源，只有用户显式要求才停。本地六项合同单测通过，真机未复验。

## 会话内 /stop 回收被中断任务的后台资源（2026-09-28，分支 `my-agent/self-dev-4`）

回合被 /interrupt 后托管后台进程按设计继续运行，但原先同会话再执行 /stop 只会得到"当前没有运行中的内容"，
用户没有入口回收。现在 `/stop` 在**没有运行中回合**时会再退一步：按本会话精确 thread_id 从受管登记表里
筛出仍在运行的资源并停止。选扩展 `/stop` 而不是新命令的理由是——用户第一反应就是 /stop，新命令要求用户
先知道"有遗留资源"；两条路径（`/stop` 与 `gateway stop --stop-background`）复用同一实现，不新增第二套停止逻辑。
没有登记仍如实回"没有运行中的内容"；登记表不可读或停止未确认时报 `TASK_RESOURCE_STOP_UNCONFIRMED`。
本地四文件通过，真机未复验。

## 派发线程不再被错误打印杀死，心跳与 /status 暴露派发存活（2026-09-28，分支 `claude/38-gateway-dispatcher-resilience`，基于 `c101d325a`）

生产 step15t 从 15:11 启动后一个前台请求都没处理：15:13 磁盘写满时，tick 里某段出错走到 `_print_gateway_loop_error`，
它直接 `print` 到 stderr 没有任何保护，打印本身抛 OSError 逃出 except 块；`_gateway_request_loop` 的 while 外没有 try，
派发线程静默退出，连死因都没能写进日志，之后 pending 一直涨，`/status` 只看得到 pending 数。
- `_print_gateway_loop_error` 现在绝不抛：打印失败只在进程内账本 `gateway_parts/loop_health.py` 记一笔（次数、上下文、错误类型），
  不做 IO。这个入口被所有后台循环共用，心跳、后台主循环的错误打印同样受益。
- 派发循环每拍走 `_guarded_dispatch_tick`：从 tick 逃逸的任何 Exception 记账本、打印，按"本轮没派发"继续；派发者构造/关闭失败与
  BaseException 逃逸经 `_record_request_loop_exit` 留下退出事实（账本 + 打印 + `gateway_request_loop_exited` 事件），
  Exception 按原语义吞掉返回，BaseException 原样上抛。
- 心跳载荷与 `/status` 响应并入账本快照：`dispatcher_alive`、`dispatcher_state`（not_started/running/vanished/exited）、
  `last_dispatch_tick_at`、`last_dispatch_tick_started_at`、`dispatch_tick_count`/`dispatch_tick_errors`、`dispatcher_exit_error`、
  `loop_error_print_failures` 等。`/status` 直接读内存，磁盘写满时也能看出"有 pending 但派发已死或卡住"。
- 扫描门 `GatewayInboxScanGate` 改在扫描**之前**取样 inbox mtime，并以它为"已见过"的基线；扫描期间目录再变就强制下一轮重扫。
  原来在扫描结束时取样：请求先写 .tmp 再 rename，rename 落在 glob 之后、record_scan 之前时被记成已见过，负载高、一轮超过
  2 秒粗粒度保护窗口时该文件被永久跳过。
- 合同测试 `test_gateway_dispatcher_resilience.py`：注入 ENOSPC 的 stderr、段内/段外异常、卡住后抛 SystemExit 的 tick、glob 之后的
  rename，全部确定性构造。真机未复验，部署后在生产心跳里核对这些字段。
- 同一事故的第二个受害者是飞书适配器：`cli/adapter.py` 每 5 秒写一次 `adapter_state.json`，15:13 写入撞 ENOSPC，异常没人接，
  进程整个退出，状态文件却还写着 running。现在周期写入走 `_write_adapter_state_guarded`：OSError 只记进程内账（次数、最近错误）并打
  WARNING，下一轮重试，恢复后把 `state_write_failures`/`last_state_write_error` 写进状态文件；状态文件改为原子写，失败不留半截 JSON。
  启动/等待阶段任何异常逃出都先 `_finish_adapter_process`（停适配器 → 删 pid 文件 → 状态写 failed 带 reason/error）再上抛；
  状态写不进去时 pid 文件已经没了（删文件不占空间），另记 `adapter_state_write_failed_at_exit` ERROR 日志。
- `/status` 新增适配器事实（`channel_health.adapter_process_facts`）：`adapter_alive` 只按 `adapter.pid` 记录对应的进程是否真活着
  判定（含启动指纹防 PID 复用），状态文件只给 `adapter_state`/`adapter_state_updated_at`/`adapter_state_stale`；读取失败单列
  `adapter_state_error`/`adapter_pid_error`，只读、不清理陈旧 pid 文件。合同测试 `test_adapter_state_write_resilience.py`。
- 9a 复审跟进（同分支第二个提交）：tick 持续出错时原来每 0.2 秒打一条 `[gateway-loop-error]`（stdout 追加进 paths.log，一天两百多 MB），
  正好能把刚腾出的磁盘再写满。派发循环与后台主循环共用 `cli/gateway_loop_backoff.LoopErrorBackoff`：连续出错等
  min(0.2·2^k, 30) 秒、成功一次清零；同种错误（context + 异常类型）只打第 1 次、之后每 10 次打 1 次，次数仍全部记进
  `dispatch_tick_errors`。其余：`dispatcher_alive` 改为保存线程对象用 `is_alive()`（ident 在 macOS 上会立即复用）；
  `dispatcher.shutdown()` 抛错记成 `gateway_request_pool.shutdown` 阶段；`/status` 的 `adapter_pid_error`/`adapter_state_error`
  改为结构化子集（category、context，不带路径）；账本与适配器状态里的错误消息先过 `redact_sensitive_text`。
  9a 建议的 hdiutil 小磁盘镜像写满真机复现留作后续验收。

## 后台循环退避覆盖到全部循环，包装异常按原因链归类（2026-09-29，分支 `claude/38-loop-backoff-everywhere`，基于 `64f7ee64e`）

ENOSPC 真机验收（releases/step16e-50651d81/enospc-acceptance/）里 scheduler_due 的 tick 在磁盘写满时打了一条 `SchedulerDueIndexError`
且被归为 programmer_bug；盘点发现 `LoopErrorBackoff` 只接了派发循环与后台主循环。本轮：
- **盘点**（见 04-structure 的表）：维护循环、调度器到期循环、孤儿恢复循环改走 `_run_loop_with_backoff`（成功等 interval 并清零退避，
  出错记账、限流打印、等 `max(interval, 退避)`——退避只能放慢，不能把 60 秒一次的维护变成 0.2 秒重试）；心跳循环记账、限流但**不退避**
  （节奏本身就是限流，退避只会把"磁盘腾出后重新被看见"推迟到 30 秒）；派发 tick 的四个段（派发/恢复/终态投影/输入回执调和）的段内错误
  也进同一份账本与限流，但只有派发段失败（没请求可派时）让循环退避；恢复/终态投影/输入回执调和三个后台修复段各自一份退避，失败只推迟
  自己的下次到期（`max(0.75, 该段退避)`、`_RecoverThrottle.defer`），派发轮询保持 0.2 秒——9a 复审指出一张坏回执不能让新消息等 30 秒才被认领。请求租约心跳、supervisor 进程、后台主循环内的 owner 车道不接（各有自己的
  停机/冷却/一次性语义）。
- **账本**：`loop_health.note_loop_error(loop, context, exc)` 按 loop id 计数，快照新增 `loop_error_counts`、`last_loop_errors`；
  `dispatch_tick_errors`/`last_dispatch_tick_error` 现在只投影派发循环（9a 之前指出的"后台错误混进派发计数"就此拆开）。
- **归因**：`runtime_error_report` 对不认识的包装异常只沿显式 `__cause__` 找环境类根因（`OSError`、`sqlite3.OperationalError`），
  **不改 category**（仍是 programmer_bug，因为 category 参与取消工具等控制流），另加 `cause_type`/`cause_category` 两个字段，账本记录
  （`loop_health._error_record`）同样带上；只看类型，不看消息文本，不特判 errno；不沿 `__context__`（except/finally 里顺带发生的
  KeyError/AttributeError 会误归环境）。`SchedulerDueIndexError` 本来就 `raise ... from exc`，没改 scheduler。顺手把
  `cancel._explicit_target_is_absent` 收紧到它注释里的契约：只认 `error_type == "FileNotFoundError"`（原来 `category == "io"` 会把
  PermissionError、被包装的 sqlite 锁定判成"run 不存在"）。
- 合同测试 `test_gateway_loop_backoff_coverage.py`（9 条，确定性构造，含"库文件路径是目录"的真实 sqlite 环境错误）。真机未复验。

## 插话幂等回执指纹兼容旧口径，坏账回执不再被静默重写（2026-09-29，分支 `claude/38-guidance-receipt-digest-compat`，基于 `bac2f176d`）

生产实锤（ae 核对 step16g 时发现）：input_receipts 里一条 09-27 发给已结束定时 run 的插话回执 state=terminal_unknown，
reconcile_error 是 DataCorruptionError「input digest mismatch」，每 15 秒被 reconcile_gateway_input_receipts 重写一次，不进任何计数。
根因：a646a4885 在 `_guidance_input_digest` 里加了 `canonical_metadata.pop("expected_turn_id")`，改了已落盘指纹的口径却没兼容旧回执；
插话的元数据一定带 expected_turn_id，所以之前写的幂等回执被 `_validate_guidance_once_receipt` 重算时全部对不上。
- **指纹分版本**：`GUIDANCE_INPUT_DIGEST_VERSION = 2`；`_guidance_input_digest(request, version=…)` 保留 v1（只去 dedupe_key）与 v2
  （再去 expected_turn_id）两种计算；回执新增 `input_digest_version`（新写的记 2）。校验统一走 `guidance_receipt_input_matches`：记了版本
  按版本严格重算；没记版本的旧回执（a646a4885 前后各写过一种口径）两种任一匹配即视为同一条。`append_once` 的同键重试也走它。
- **对账**：`_write_terminal_unknown` 在状态已是 terminal_unknown 且错误的结构化字段（error_type/category/context）没变时不重写；
  带对账错误的终态未知计入 summary 的 `terminal_unknown_errors` 并记 `last_terminal_unknown_error`，派发者的对账段经
  `raise_if_input_reconcile_unsettled` 抛 `GatewayInputReconcileUnsettledError`（category 取持久化错误的类别），进 loop_health 计数与限流打印，
  只推迟对账段自己的下次到期。
- **收敛**：修好部署后那条回执不用手工改：旧口径校验通过 → 目标任务已终态 → guidance 被拒绝 → 回执转排队并进 inbox（既有语义；
  生产上那条 09-27 的旧回执由集成者在部署前挪到备份目录，不让两天前的指令迟到送达，见 DESIGN_LEDGER 同日裁定）。`test_guidance_receipt_digest_compat.py` 用冻结的旧算法写真实形状回执证明这一点。
- **规矩**：持久化指纹改口径必须加版本号并保留旧版本的计算，不能原地改；固定样本的指纹十六进制钉在测试里。

## 会话互通取消：停止后台派活回合 + 消息唤醒不再空转（2026-09-28，分支 `my-agent/self-dev-3`）

`control_service.execute_gateway_conversation_control` 的 `stop` 分派新增一条后台回合停止路径：
前台窗口请求集合里找不到精确 `expected_turn_id` 时，改按**会话任务的绑定**去后台定位这一轮
（`task.conversation_request_id == expected_turn_id` **且** 目标会话后台认领仍在 `running`），
再打这一片自己注册的**专用可中断名** `session-task-turn:{turn_id}`（与前台 `conversation-request:` 不同空间）；
拿不到绑定、认领已不在跑，或有其它来源占着这个回合，都如实返回未确认（fail closed），不改任务状态、不伪造成功。

为什么要专用名：派活回合跑在后台片里，`task_id` 为空，原逻辑在 `run_claimed` 里退化成 `nullcontext()`
——**这一轮从来没注册过可中断名**，取消永远打不到东西。`task_id` 在 Skill 快照绑定/持久任务处有既定语义，
不得挪用（实测挪用会让整片因 `SKILL_TASK_BINDING_INVALID` 开不出来）。

同时补两处交付前的取消判定：`background_claim.run_with_heartbeat` 在 `run_once` 返回后再查一次本线程中断旗，把认领结算成 cancelled；
`runtime._run_agent` 在交付前按**持久的结构化事实**（该会话任务是否已 `cancelled`）丢弃答复——这一处**不能用本线程的 `is_interrupted()`**：
它是 per-thread 的，停止旗不在本线程时读不到。交付前的持久检查是**纵深防线**：常规停法有两道在它之前——
①停止旗立到本线程后，在途模型调用在等待关卡里看到旗就丢掉结果并抛中断
（`tool_model_generation._wait_for_generation_result`）；②`run_with_heartbeat` 的二次检查把认领结算成 cancelled。
（注：早先注释里的"嵌套注册退出会清旗"说法**不成立**，集成方用 60 段轨迹否掉了它。）
`run_with_heartbeat` 的二次检查只对**绑定了会话任务**的回合生效（`_host_delivery_bound_turn` 非空）：
普通后台运行能被普通 `/stop` 打到，对它套这道检查会丢掉已交付的答复、认领记成 cancelled。

消息唤醒：本片带上会话身份（回合号取唤醒自己的 `wake_signal_id`），消息在唤醒回合里被认领、确认，不会到下一轮再注入一遍；
目标忙时消息已在它自己的前台回合里被消费（回执为 `consumed`）的，领取后准入 `session_message_consumed` 不开回合，
并经 `retire_source` 把唤醒结案（2026-09-29 接手收尾时补上：原实现只结 claim，唤醒每拍被重新认领）；
`submitted`/`rejected`/`reserved` 都不算已消费，照常开回合把消息交给目标（ae 在真实链路里复现了被 /stop 后 `rejected` 的消息）。

回归：`test_session_task_real_chain.py` 的 `HOLD-FIRST` / `HOLD-AFTER-TOOL` 两个窗口，以及忙碌目标消费后断言唤醒已结案；
另加 `test_background_claim_interrupt_scope.py`（绑定回合 vs 未绑定普通后台的正向对照）、
`test_session_message_consumed_admission.py`（逐状态判据、读取抛异常放行、只在已消费时结案）。
2026-09-29 由 75 从 `my-agent/self-dev-3-cancel-final` 接手，压成干净提交落在分支 `claude/75-cancel-line-finish`。真机复验由集成方跟进。

## 环境级故障按车道暂停（2026-09-29，分支 `claude/9b-lane-env-pause`，基于 `89af6b07a`，唤醒毒丸第 3 步 C5）

- **一个权威**：`backends/errors.is_provider_environment_fault`：整数 HTTP 状态 401/402/403/404/407，或除 `ProviderRequestRejectedError`
  以外的 `ProviderConfigurationError`。状态码集合从 `wake_poison` 搬来，毒丸 `_is_uncounted` 改为引用它，判定逐字不变。
- **车道第三类**：`BackgroundLaneRetry` 增加 waiting_for_environment。分类顺序固定：先等模型配置（`ModelNotConfiguredError` 也命中环境判定，
  必须先走这条，配好模型立即恢复），再环境暂停，其余仍按 30 秒冷却（400/413 等请求本身的问题不变）。暂停到两件事之一：
  - `thread_model_fingerprint` 变了：暂停后第一次就绪检查记下基线，之后每次规划比较，变了立即放行并删掉暂停（之后再失败从 60 秒重新计）；
    失败到下一次规划之间发生的改动不算变化，只能等探测放行（最长 60 秒）。
  - 到了探测时刻：`LANE_ENVIRONMENT_PROBE_BASE_SECONDS = 60` 起，探测再失败翻倍，`LANE_ENVIRONMENT_PROBE_MAX_SECONDS = 900` 封顶（内部常量）；
    到点放行一次真实尝试，暂停记录留到探测有结果，成功由 `succeeded` 清除。
  指纹在锁外读，锁内只推进同一条记录（读指纹期间被成功清除或换成新失败，就不写回旧记录）。取指纹出错（OSError、DataCorruptionError、
  ModelProfileError 等任何 Exception）按未知处理，只按探测时刻放行，暂停和翻倍保持，不再经 Gateway 记成新失败把暂停冲掉
  （9a 复审建议 1，C5 补充三）。状态只在进程内，重启即清。
- **日志**：`[gateway-lane-retry]` 一行 JSON：`lane_environment_paused`（owner 标签、thread_id、`probe_in_seconds`、异常类名、状态码）与
  `lane_environment_resumed`（reason 为 `model_fingerprint_changed` 或 `probe_succeeded`）；不含异常正文或配置，打印失败只记 `loop_health`。
- **指纹**：`thread_model_fingerprint(agent, thread_id)` 直接 `threads.load`，不经会给空引用迁移写库的 `thread_model_profile_id`；由
  model_profile_id、model_selection_revision 和所选模型的连接字段（协议、模型名、接口地址、密钥、密钥环境变量名、请求头、会话头、登录引用）
  组成，用 `decision_policy.connection_revision` 的进程盐 HMAC 摘要，不落盘、不打印、不构造后端、不联网。空引用按 owner 默认推算；
  模型引用失效（删除、停用、撤销共享）记作不可用，指纹随之变化。改 owner 的新会话默认值不影响已选模型的旧会话。
- **额度耗尽核对（结论，没改代码）**：`ProviderQuotaExhaustedError` 不会被两套进程内机制重复处理。供应退避
  `_absorb_provider_supply_failure` 只吸收 `is_provider_transient_error`（含 `ProviderUsageLimitError`），额度耗尽原样抛出、不记账；
  唤醒路径由 `_run_wake_signal` 就地转成额度通知（Goal 转 usage_limited，未送达的只重投通知、不再调模型），tick 正常返回，车道记成功；
  观察路径抛到 `_safe_thread_tick`，车道按 30 秒普通冷却（不是环境暂停）；策略路径先在 `run_with_heartbeat` 记持久策略失败账（300 秒起、
  连续 3 次退休），再抛到车道 30 秒冷却——这是持久策略账与进程内车道两层，不是供应退避加车道冷却。
  跟 9a 改判相邻的影响：每周额度用完的 429 以前是 `ProviderUsageLimitError`，三条路径都走供应退避（30→900 秒）、策略不记失败；改判成额度耗尽后，
  唤醒路径改走额度通知（预期），观察路径变成车道每 30 秒固定重试一次注定失败的模型请求（直到额度重置），策略路径开始记失败账、3 次后退休。
  **3a 裁定（2026-09-29）并入车道暂停**：车道分类改为 `is_provider_environment_fault(exc) or is_provider_quota_exhausted_error(exc)`，
  额度只在车道这层显式加，共享判定 `is_provider_environment_fault` 不变（毒丸那边额度本来就按瞬时类不计数）。观察和策略路径遇到额度用完
  也按车道暂停（60→900 秒探测，换模型立即放行），不再每 30 秒空打一次；唤醒路径仍就地转额度通知，不受影响。
  **额度共用判定（2026-09-29，9a 复审 be 的压缩额度修复后补充，分支 `claude/be-quota-predicate`）**：大线程请求前先压缩，压缩调用撞额度时
  抛的是 `ConversationCompactError`（`COMPACT_PROVIDER_QUOTA_EXHAUSTED`），车道分类、策略失败账和毒丸原来都用 isinstance，认不出。
  现在四处（含唤醒额度分路）都只读 `conversation/compact_guard.is_provider_quota_failure`；后端层的 isinstance 判定不变。
- **策略失败账不记环境级故障（3a 裁定，C5 补充二）**：现状核实（草稿探针）——401/407/连接失败/额度用完都原样穿过真实后台回合，
  每次记进持久策略失败账（`failure_count` 加 1、退避约 300 秒），连续 3 次策略退休。改为 `background_claim._counts_as_policy_failure`：
  供应瞬时、配置暂缺、环境级故障与额度用完都不记，不因此退休；重试节奏交给车道暂停。普通程序错误 3 次退休不变。只改记账条件，
  不动持久账 schema。
- 测试与变异见 TESTS.md 同名节。

会话消息去重键按单条消息区分（分支 `claude/75-session-message-dedupe`）：键 = 会话对 + 这次发送的身份（模型工具的 `__operation_id`、
`/tell` 每次新生成），唤醒 metadata 的 `message_dedupe_key` 带上它，"已消费"判据按它查回执；同一对会话连发多条各自入队、各自送达，
工具结果返回回执真实状态。

会话消息在目标回合没消费就结束（/stop、报错、崩溃）时释放给下一回合（方案 A）：`reject_pending` 的唯一收尾规则
`settle_unconsumed_receipt` 对会话消息改为释放回 pending 并记 `released_turn_ids`，下一回合认领时改绑到自己名下；
释放满 5 次后转 rejected（`SESSION_MESSAGE_RELEASE_LIMIT_REACHED`），领取后准入按来源已处理完结案唤醒；submitted、插话、派活正文行为不变。

后台片没有正常结束时同样收尾（`runtime._settle_unconsumed_background_turn_input`）：定时 run、派活、会话消息唤醒这三种自带精确
回合号的片，模型调用失败、取消或中断时对本片回合号 `reject_pending(reject_reserved=True)`，Compact 公平让出除外；此前消息唤醒
回合认领后失败，消息卡在 reserved。释放改为按次计数（回执 `migration.release_count`），同一条唤醒重跑（同一回合号）反复失败也会
到上限。（更正：123f6f3b4 另写的「同一回合重新认领时补回回合索引」不需要，读回执时的投影修复会补回，下一提交已还原。）

派活正文在后台片非取消的失败后退回：后台收尾按结构化任务状态传 `release_task_body`，任务没取消时派活正文退回 pending、
按同一个 `release_count` 计次，不授权跨回合，只有同一 `session_task_id` 的重跑能认领；任务已取消照旧 rejected，前台终态不变。
取消路径同步撤回：先失败、后取消时正文已退回 pending，`_apply_cancel` 推进到 cancelled 后把它撤成 rejected，重试不再注入已取消任务的正文。
已取消派活任务的唤醒在开跑前结案（`_retire_cancelled_task_wake`），重试等待中被取消的任务不再重跑一片。
开跑前判定按唤醒自带的 `session_task_id` 直接读任务状态（R-a）：排队中就取消、从未绑定回合的任务也在开跑前结案，不再开一个
没有正文的空派活回合、向目标会话交付答复。
派活正文只许它自己的派活回合认领（R-b）：目标正忙时前台回合不再在安全点领走派活正文，任务留在队列，前台结束后由派活唤醒开
派活回合、收口并回报发送方；派活回报（带 `SESSION_TASK_STATUS_FIELD`）不受影响。

释放只计会让回合崩溃的失败（3a 裁定 (a)）：`reject_pending(failure=...)` 按唤醒毒丸的 `verdict_for_error` 判定，超时、429、连接、
环境故障、/stop 与取消只释放不计次；前台 `_handle_gateway_request` 的收尾与后台片收尾都把回合抛出的异常交进来。


唤醒毒丸第 3 步 C2/C3 接线（分支 `claude/75-wake-poison-wiring`，step16m）：`run_claimed` 支持领取观察者（`begin`/`settled`），
唤醒车道按尝试写尝试账：计数失败按 30/60/120/240 秒持久退避、同因 5 次按 `failed_permanently` 结案（之后不再领取、换进程也生效），
瞬时/环境类不计数只退避；批次里有带账成员时逐条执行；进程死亡的在途尝试在跳过阶段补记；尝试账读不出按 `attempt:ledger_corrupt`
结案。在途记录带这一片的回合号，供 C6 收尾死进程认领的补充消息。

唤醒毒丸第 3 步 C4（同分支）：结案后派活任务收成 failed（`SESSION_TASK_WAKE_QUARANTINED`）并回报发送方；会话消息回执不动，只留注明
仍待投递的宿主提示（2026-09-29 3a 以做法 2 取代原裁定 b，消息去留只由回执层上限决定）；派活正文已放弃时准入先收任务再结案唤醒；
宿主提示按原因码合并。

派活回合的取消判定统一按任务号读（窄窗口，step16m）：开跑前、交付前、后台收尾用同一个判据，开跑后、第一次认领正文之前到的
取消也会在交付前丢弃答复、结案唤醒（那一次没有正文的模型调用是已知代价）；不再全量扫描会话任务。

## 维护状态说清「执行了没有」：只加字段、不改旧口径（2026-09-29，分支 `claude/9b-maintenance-apply-outcome`，基于 step16l `5ec2db2e0`）

- **起因**：step16i 首跑积压时，local/main 其实执行了 11742 个动作、失败 0。但 `maintenance.json` 记的是 `policy_unavailable`、
  `last_success_at` 为空，Gateway 摘要也把它算成 `failed`；同一轮的审计事件却写 `ok=true`、`errors=[]`。
  - 前两者的原因：R4 之后路径级错误只隔离重叠动作，而 `_maintenance_status` 只要有错误就记 `policy_unavailable`。
  - 审计的原因：它在 `execute_retention_plan` 里只看到隔离后剩下的可执行部分。
- **修法**（3a 裁定，持久化字段只加不改）：
  - `MemoryRetentionReport.isolated_errors`（末尾、带默认值）：`apply()` 用 `replace(_without_errored_subtrees(plan), isolated_errors=plan.errors)`
    把扫描期路径级错误随可执行计划带进执行器，合并回执时原样带出；整份拒绝、法律保留时为空。
  - 审计事件 `owner_retention_applied` 新增 `isolated_error_count` 与 `isolated_error_codes`（按码计数，不含路径）。
  - `maintenance.json` 新增：
    - `apply_outcome`（`applied` / `refused` / `legal_hold`，由 `_apply_outcome` 只看 `report.applied` 与 `legal_hold` 推出）；
    - `isolated_error_count`；
    - `last_applied_at`（最近一次 `applied`，被拒时沿用上次，旧文件按 0）。
    - `status` / `last_success_at` 不变。
  - `OwnerMaintenanceResult` 新增 `apply_outcome` / `isolated_error_count`，`not_due` 时 `to_dict` 与旧版逐字相同。
  - Gateway 摘要：`failed` 改为只算整次被拒与执行期动作失败，「执行了、只有隔离错误」不算（3a 据 9a 对 355 条的诊断补充裁定；
    摘要只打印、没有持久化读取方）；另加 `refused` 与 `isolated`。`OwnerMaintenanceResult` 同步带出 `failed_action_count`。
- **不改**：/status、TUI 不读维护状态，展示维护状况属于新功能，记台账待定。
- **计数口径**：`isolated_error_count` 是错误条数。解析不了（坏 JSON）的 `state.json` 会被 completed_task 与 tool_output 两个扫描器
  各报一次（既有行为），这时不等于子树数，按 (错误码, 路径) 去重待定；生产 local/main 那 355 条是能解析、只缺 status 的旧格式，
  只由 completed_task 报一次、路径不重复，上线后预期 `isolated_error_count` 约为 355。
- **同轮处理的两个 v1 策略 owner**（3a 裁定）：`93b8c3ffffb8`（local/users，测试名）用产品 `_migrate_retention_policy` 一次性迁移，
  原文件备份进证据目录；`ebd40e6fc3ec`（feishu/users，像真实用户）不动、交用户决定，状态修复上线后它每天会记为 `refused`。
- 38 复审跟进（同分支补充提交，纯抽取、语义不变）：代码尺寸身份比对新增了 3 条（`execute_retention_plan` 越 soft 线，
  `run_owner_retention_if_due` 与维护 `tick` 进 high-risk），分别抽出：
  - `retention_apply._apply_candidate_phase`；
  - `owner_maintenance._outcome_fields(retention, previous, current)`，算 status / last_success_at / 动作计数 / 三个新键；
  - `gateway_loops._maintenance_summary(reports, scanned)`。

  抽取后对比基线 `5ec2db2e0` 的身份比对：新增 0、消失 0。
- 测试与变异见 TESTS.md 同名节。

- 2026-09-29 唤醒毒丸第 4 步运维面（分支 `claude/be-wake-ops`，待复审）：管理员 `/wakes`、`/wakes replay <ID> [confirm]`（TUI 与飞书共用 Gateway 控制入口），`/status` 与 `gateway_status` 显示已结案唤醒条数，账本整理把满 14 天的结案留档移进 `quarantine/archive/`（发布语义不变，重放拒绝 `WAKE_REPLAY_ARCHIVED`）。测试与变异见 TESTS.md 同名节。

## TUI 上下文数字忽高忽低：持久校准指纹跨进程稳定（2026-09-30，分支 `claude/38-context-usage-flicker`，基于 `c80c8b5c2`）

- **起因**：用户长期会话的状态条每次部署后第一次调用偏高 25–29%，下一次调用落回；数据与根因见设计台账同名节。
- **改动**：`context_pressure._stable_context_surface_fingerprint` 的连接部分改由 `_tokenizer_connection_identity` 给出（模型档案、地址、
  鉴权方式），不再用进程加盐的 `connection_revision`；密钥与请求头不进指纹。
- **测试**：`test_runtime_context_pressure.py` 新增重启存活、分词身份两个用例，原“换密钥回到原始估算”断言改为继续校准。

## /effort 回执与 Responses 实际发送同一换算（2026-09-30，分支 `claude/38-effort-receipt`，基于 main `bf4f740c3`）

- **起因**：智能程度真实审计里，ChatGPT 订阅模型 `/effort off` 实际不发字段（目录没有任何模型声明 none / minimal），回执却写“请求时关闭思考”；
  旧档案没有 `reasoning_levels` 时 `/effort max` 实际发 high，回执写“最高”。
- **改动**：`control_service._render_effort` 与参数中心 `_reasoning_effect` 都改用 `reasoning_control.describe_config_reasoning_effect`，
  Responses 协议下回执由 `responses_reasoning_field` 的换算结果生成。
- 测试与变异见 TESTS.md 同名节。

## 上下文数字第二个来源：owner 级校准比值缓存（2026-09-30，分支 `claude/38-context-calibration-carry`，基于 main `bf4f740c3`）

- **起因**：新开的会话第一次调用显示 44,852、实际 35,806（偏高 25%）；线程校准只在同线程、同指纹、同代次时可用。
- **改动**：`context_pressure._provider_context_observation` 在本轮/线程观测都对不上时回落 `context_calibration_carry` 的 owner 比值；
  成功观测顺手更新；`compact_calibration` 新增 `owner_ratio` 作用域，只按比例折算。新增规范路径 `owner_context_calibration_json`
  （`home_layout` / `home_layout_v2` / `owner_resolver` 同步）。
- **开关**（同分支追加提交）：`memory_context_calibration_carry_enabled`（默认开，YAML 中文注释、`AgentConfig`、前端配置目录只插入这一项）；关掉时缓存不读不写。
- 测试与变异见 TESTS.md 同名节。

## 分段摘要来源不收 Responses 思考密文（2026-09-30，分支 `claude/38-compact-segment-strip-ciphertext`，基于 step16t `10041de02`）

- **起因**：3a 修好 GPT 回合内压缩（`c07823671`）后，分段摘要仍把每个助手轮约 3.6K 字符的思考密文编码进摘要文字。
- **改动**：`compact_message_source.summary_source_message` + `CompactMessageSource.projected`；`compact_request_budget._summarize_segments`
  两种来源工厂都经这一投影。整请求原协议发送路径不变。
- 测试与变异见 TESTS.md 同名节。

## 没有会话任务的请求，代理树结束后 TaskRun 也关闭（2026-09-30，分支 `claude/38-taskrun-close-without-conversation-runtime`，基于 main `a8c71f0e0`）

- **起因**：ae 真实模型验收 D3，从未升格成会话任务的请求 done 后 TaskRun 永远 created。
- **改动**：`runtime_mixin._settle_terminal_conversation_task_run` 在关联文件确实不存在时，也走同一个树终态 CAS 关闭
  （`reason=no_conversation_task`）；读坏、无存储、空身份、未终态关联保持开放；unknown attempt 仍挡住关闭。
- 测试与变异见 TESTS.md 同名节。

## /recover 能看到并处置本会话子代理留下的未知执行轮（2026-09-30，分支 `claude/38-recover-child-unknown`，基于 step16v `199c1933e`）

- **起因**：ae 真实模型验收 O1，被 SIGKILL 的子代理留下 unknown 执行轮，TaskRun 不关，`/recover` 只看根主代理，用户没有入口。
- **改动**：新增 `runtime_db/child_recovery.py`；`/recover` 主链不阻塞时列出本线程子代理，恰好一条才处置，之后做接替收口与
  TaskRun 收口（会话层 `conversation/task_run_closeout.settle_terminal_task_run`）。主链行为不变，没有自动处置；目标参数待定。
- 测试与变异见 TESTS.md 同名节。

## /recover 子代理分支的分层边界修正（2026-09-30，分支 `claude/38-recover-child-import-boundary`，基于 step16v `d9abcb5ec`）

- **起因**：首版 `turn_recovery_control.py` 导入 `agent_core.runtime_mixin` 与 `subagents.models`，`check_import_boundaries.py` 报两处
  `LAYER_BOUNDARY_FORBIDDEN`，step16v 没有上线。
- **改动**：TaskRun 收口判定移到 `conversation/task_run_closeout.settle_terminal_task_run`（`runtime_mixin` 只委托，网关直接调用）；
  接替判定改为 `SubAgentManager.taken_over_successor`，网关经 `owner_agent.subagents` 调用。边界规则没改，行为不变。
- 测试与变异见 TESTS.md 同名节。

## Gateway 前台新消息清零 Goal 空片计数（D4）与 O2 裁定（2026-10-01，分支 `claude/38-goal-fuse-gateway-reset`，基于 main `b7058e33a`）

- **起因**：ae 复测 G05，Gateway 来的新消息之后 `idle_slices` 仍是 3；另有“熔断暂停后 0.1 s 又起一片”的观察 O2。
- **改动**：`request_execution._execute_gateway_conversation_turn` 用户消息写入成功后调用 `reset_goal_progress_fuse`。
- **O2**：不是竞态，是熔断用调度 tick 的 `now` 记 `updated_at`，那一片其实就是触发熔断的第 3 片；不改代码，见设计台账同名节。
- 测试与变异见 TESTS.md 同名节。

## 持续目标空片熔断时用户消息先处理（C5/O4，2026-10-02，分支 `claude/38-c5-user-msg-before-fuse`，基于 step16z `f9ca83242`）

- **起因**：第 3 个空片还在跑时用户发来消息，消息转成下一轮排队；第 3 片记账先熔断暂停，用户回合写入后只清计数，目标仍暂停（真实链路复现）。
- **改动**：网关前台车道（`request_binding.gateway_conversation_execution_lane`）标 `carries_user_input=True`，从排队到退出车道在
  `conversation/run_claim` 里登记“用户回合在场”；后台 Goal 记账时用户回合在场的空片不计入。清零仍按 D4 在用户消息写入后完成。
- 设计与边界见设计台账同名节，测试与变异见 TESTS.md 同名节。

## Gateway 会话内 /stop 收回被中断任务的后台进程（C12a，2026-10-01，分支 `claude/38-c12-stop-after-interrupt`，基于 main `34e4d874e`）

09-28 的"会话内 /stop 回收遗留资源"只接在本地 chat 入口，默认 TUI 和飞书走的 Gateway 入口没有。所以中断后几分钟、发现层自愈把
任务记成 cancelled 以后，Gateway `/stop` 仍只回"当前没有运行中的内容"（10-01 真实链路复现）。现在 `control_service` 在没有热请求、
也没有可控根任务时调用 `_stop_session_leftovers`。它只收本会话精确 thread_id 的登记记录，保护仍 active 的任务和执行状态里仍在跑的
任务，按每条记录的 (thread, root_task, run) 走 `freeze_process_stop`，锁外按进程组回收，回执列出 pid 与 task/run；读不出就报未确认、
不停。没有运行中回合时的 `/interrupt` 两个入口都不碰资源。合同测试 `test_gateway_stop_session_leftovers.py`。

## 发现层补关"根本没有会话任务"的执行总账（C12c，2026-10-01，分支 `claude/38-c12c-discovery-no-link`，基于 main `34e4d874e`）

D3 让运行时收口边在关联文件确实不存在时按代理树关 TaskRun，但发现层的崩溃重放只认可读的终态关联。所以收口边前崩溃、又没有请求恢复
重跑的执行（例如 CLI 一次性 run）会永远留着开放的总账，step16v 之前的同形历史行也一样（生产试算 338 条）。现在
`owner_wake_discovery._task_run_reconcile_reason` 补上同一规则：规范目录列全、任何目录里都没有 `<task_id>.json`（读坏的文件算"有"）、
根主执行轮已终态，才以 `no_conversation_task` 走树终态 CAS。Gateway 前台请求的崩溃由重启时的请求恢复重跑补上（实测），不靠这条。
合同测试 `test_owner_wake_discovery_task_run_no_link.py`。

## 宿主托管存储（插件安装库、包库）对模型的文件工具和 shell 不开放（H2，2026-10-01，分支 `claude/38-h2-host-store-read`，基于 `claude/3a-step16z` `efaedfab2`）

ae 的 C3 真实补测里，模型用 `run_command` 的 `unzip -p` 从 owner 插件库读出已停用、已换代的旧包。原因是插件库就在 owner home 里，
而路径策略与 shell 沙箱都整个放行 owner home。现在由 `path_access_policy.HOST_MANAGED_OWNER_STORE_PARTS` 唯一声明宿主托管存储：
- 文件工具经 `PathAccessPolicy.check` 最先拒绝（`PATH_HOST_MANAGED_STORE_BLOCKED`），遍历类工具不交出其中条目；
- shell 沙箱把它们藏起来（Linux 用只读空 tmpfs、macOS 用 Seatbelt 末尾拒读写）。
用户工作区里同名目录和自己的 zip 不受影响。合同测试 `test_host_managed_store_access.py`。

## Gateway 停机一并结清进程内 runner worker 与 owner 池 agent 的在途模型调用（J17，2026-10-02，分支 `claude/38-j17-stop-settles-runner-calls`，基于 step16z `51e52f04a`）

- **起因**：停机结清只结网关 agent 自己的账本；非 local/main owner 的进程内 runner worker 和 owner 池作用域 agent 各有账本，停机后在途调用一直是 started。
- **改动**：`call_runtime.track_shutdown_ledger` 弱引用登记（runner worker 构建、owner 池建 agent 两处），停机结清一并处理；事件与原因码不变。设计见台账 J17 节，测试与变异见 TESTS.md 同名节。

## Gateway 停机准入栅栏：结清之后不再接新的模型调用（J17 必须修，2026-10-02，分支 `claude/38-j17-shutdown-fence`，基于 step16z `7b21f38b9`）

- **起因**：sol2 审查发现停机结清只拿一次账本快照。排空没收住的 worker 在结清后还能登记新调用，快照后新建的账本也会漏掉（`still_open=["started-after-shutdown-snapshot"]`）。
- **改动**：
  - `contracts/model_call_ledger` 加进程级模型调用准入表（账本构造即登记）和 `close_model_call_admission`；
  - `started` 在关门后抛 `MODEL_CALL_ADMISSION_CLOSED`；
  - `settle_open_model_calls_for_shutdown()` 先关门再结清；
  - 删掉 `track_shutdown_ledger`。
  - 事件和原因码不变。设计见台账同名节，测试与变异见 TESTS.md 同名节。

## 停机准入拒绝的调用方收尾（sol2 复审 J17 栅栏，2026-10-02，分支 `claude/38-fence-callers`，基于 step16z `00bcf7d45`）

- **起因**：栅栏关门后，决策入口把准入拒绝说成 `enhancement_failed`，子代理说成可自动重跑的 `runner_error`，运行错误报告说成 `programmer_bug`，唤醒毒丸还把它计数。
- **改动**：四处共用 `find_model_call_admission_error`。
  - 决策返回 `stale/host_shutdown`，不进冷却；
  - 子代理记 `model_call_admission_closed`，不自动重跑；
  - 运行错误报告给 `host_stopping`，带结构化原因码；
  - 唤醒毒丸判不计数。
  - 设计见台账同名节，测试与变异见 TESTS.md 同名节。

## Esc／/interrupt 中断后过一会儿再发消息仍接着原任务（第 7 条，2026-10-02，分支 `claude/9b-interrupt-resume`，基于 step16z `5a56714dc`）

- **起因**：中断只结束本轮、关联保持 active，约 2–4 分钟后发现层账本自愈把它收成 cancelled，之后的新消息开新任务；用户习惯 Esc 后过一会儿发"继续"。
- **改动**：
  - `control_service._stop_active_task` 的纯中断分支在确认中断到一轮之后调 `_record_user_interrupt`，给主执行轮当前代次记 `agent_run.user_interrupted`（`runtime_db/user_interrupt.py`）；本地 chat 入口同一事实源。
  - `owner_wake_discovery._filter_by_runtime_authority` 在 24 小时续接窗口内跳过这类 cancelled 执行，不投影、不诊断、不驱动；窗口截止时刻进发现缓存期限。过期照原规则收口，原因 `user_interrupt_expired`。
  - `/stop` 语义不变：窗口内走正常任务停止并回收资源，过期后走 C12a 遗留资源回收。
  - 设计见台账同名节，测试与变异见 TESTS.md 同名节。

## Gateway 收尾给本进程在跑的子代理执行器打停机记号（step17c 预演观察 1，2026-10-02，分支 `claude/38-shutdown-label-v2`，基于 `5a56714dc`）

- **起因**：自然停机时网关进程里的子代理随进程消失，重启后被收尾成 `runner_error`，看不出原因是停机。
- **改动**：
  - Gateway 关门结清后，给本进程在跑的执行器在各自 attempt 上打 `executor.host_shutdown` 记号，个数写进收尾载荷 `host_shutdown_executors`；
  - 重启收尾看到记号，记 `host_shutdown_interrupted`（不自动重跑），有未确认工具效果时仍先核对。
  - 设计见台账同名节，测试与变异见 TESTS.md 同名节。

## /status 的子代理异常按界面标签细分（2026-10-02，分支 `claude/9b-shutdown-label`）

- `control_service._subagent_status` 返回 `_SubagentStatusCounts`（前四项位置不变，多 `other_labels`），异常一类按 `agent_activity.subagent_display_label` 细分；`ConversationTaskStatus.subagent_other_labels` 让 IM 与 TUI 的 `/status` 显示“异常 3：宿主停机中断 2，失败 1”，没有异常时原文不变。

## schedule 工具声明默认收起（工具瘦身 T1，2026-10-02，分支 `claude/75-tool-default-defer`，基于 `c6f28b150`）

- `scheduler/tool.py` 的 `schedule` 在 ToolModelHints 里声明 `default_deferred` 和用途句“创建、查看、暂停或删除定时任务与提醒”。开关 `tool_default_deferral_enabled` 打开时前台回合不再每轮发它的 Schema，目录索引列出它，模型说“提醒我…”时 tool_search 一步加载。工具行为不变。设计见台账同名节，测试见 TESTS.md 同名节。

## 停机关门后迟到的模型响应里的工具不执行（I3，第 8 条①，2026-10-02，分支 `claude/38-late-tool-fence`，基于 step17e `4dd56f627`）

- **起因**：停机结清只在账本里把在途模型调用记成 failed；物理响应稍后照常回到工具循环，响应里的工具调用（例如写文件）照常执行。
- **改动**：工具轮每个未启动调用前的顺序屏障先读 `model_call_admission_closure()`；关门后当前及后续调用不启动，记 `HOST_SHUTDOWN_TOOL_NOT_STARTED`（cancelled、未执行），关门原因码与账本同源；之后下一次模型调用照旧被准入拒绝，回合按宿主停机收尾。
  - 9b 复核小意见（随 I4 分支交）：审批前先读准入，关门了不再询问；档案和索引共用 `tooling.runtime_facts.project_host_shutdown_facts`（单行、不超过 128 字）。
  - 设计见台账同名节，测试与变异见 TESTS.md 同名节。

## 被宿主停机打断的回合重启后统一自动续跑（I4，第 8 条②，2026-10-02，分支 `claude/38-resume-rule`，基于 step17f `f6b63ab35`）

- **起因**：同样是停机打断，被准入拒绝的回合写成 failed、不续跑，随进程消失的回合却会续跑；IM 也看不到续跑提示。
- **改动**：`request_execution._host_shutdown_resume_marker` 认出宿主停机准入拒绝时，响应带 `restart_resume` 标记，不写终态、不收口插话、不记审计；`request_worker._finish_claimed_gateway_request` 见到标记就把请求留在 processing，交给重启恢复。用户停止优先。续跑回合的最终结果给 IM 补宿主提示，文案与 TUI 共用 `conversation/turn_resume_notice.py`。
  - 设计见台账同名节，测试与变异见 TESTS.md 同名节。

## 同一回合因非计划重启最多自动续跑 3 次（I4 续，2026-10-02，分支 `claude/38-resume-limit`，基于 step17g `72ddc2b5c`）

- **起因**：启动续跑没有次数上限，本身会把进程弄崩的回合会无限续跑（崩溃循环）。
- **改动**：
  - `recovery._settle_stale_processing` 统一过期请求的三选一：卡死超时、续跑上限、重排。
  - 非计划重启的续跑次数记在 `active_turn_recovery.unplanned_resume_count`。满 `MAX_UNPLANNED_RESUME_COUNT`（3）后再被打断，按 `TURN_RESUME_LIMIT_EXCEEDED` 收成 failed，和卡死超时共用 `_commit_stale_processing_failure`。
  - 安全重启接班、服务内租约过期不计。
  - 设计见台账同名节，测试与变异见 TESTS.md 同名节。

## 续跑上限收口时插话都有终态和提示（step17h，2026-10-02，分支 `claude/38-limit-steer-note`，基于 `afb15947b`）

- **起因**：step17g 冒烟里，被最后一代续跑回合取走、送进被杀调用的插话停在 submitted，用户看不到说明（3a 定：不能悄悄悬着）。
- **改动**：
  - `recovery._settle_turn_guidance`：续跑上限收口改走 `GuidanceRecovery.settle_dead_turn`，没写进历史的死提交拒收、起备用下一轮，已写进历史的记成已消费。
  - `_apply_limit_settlement`：按结算计数换提示句、写 `guidance_settlement`。terminalize 和已封存热记录的补交两处共用。
  - 设计见台账同名节“插话怎么办”，测试与变异见 TESTS.md 同名节。

## 没有入口回执的插话收口不丢内容（step17h，2026-10-03，分支 `worker/ds2-steer-noreceipt`，基于 `a602d6ad6`）

- **起因**：上面那条“拒收后由入口回执排成备用下一轮”只对有 `gateway_input_request_id` 的插话成立。`/steer` 控制命令且 scope 里没带入口请求号（IM 多是这种）的插话，收口时被拒收、也不起备用下一轮，内容就丢了（9b 复审发现的老问题，不是 38 那批引入的）；普通回合结束时同理。
- **改动**：
  - 会话层 `store_guidance_recovery`：没有入口请求号的插话被收口拒收时，在回执 `migration.closeout_replay` 打 `pending`；新增 `closeout_replay_receipts` / `mark_closeout_replay` 读待办、落终值（`replay_queued` / `replay_unavailable`），收口重跑不重复排队。
  - 入口层 `input_delivery_service.settle_gateway_inputs_for_turn`：入口对账后逐条分流。可重放的经 `steer_closeout_replay.queue_steer_replay`（同一个 `load_or_prepare_gateway_input_locked` + `queue_gateway_input_locked` 入口，请求号按插话身份哈希推出）排成备用下一轮；重放不了的给会话留宿主提示“你刚才补充的话没有被处理，请重新发送。”（`STEER_CLOSEOUT_UNAVAILABLE_NOTICE`）。新增计数 `steer_replay_queued` / `steer_replay_unavailable`，续跑上限收口一并写进 `guidance_settlement`。
  - 顺带修 `host_notices_from` 只认字典、不认 `HostNotice` 的渲染缺陷（取走的提示会整条消失）。
  - 设计见台账同名节“插话怎么办”，测试与变异见 TESTS.md 同名节。

## G4：模型命令沙箱按端口拒绝连本机 Gateway（Gateway 本机信任第 (1) 层，2026-10-03，分支 `claude/be-g4-port-deny`，基于 step17i `3a81e6c4b`）

- **起因**：Gateway 把回环来源一律当可信、无头即本机管理员，而模型命令沙箱默认联网不区分回环（见设计台账与 `docs/design/GATEWAY_LOCAL_TRUST.md`）。第 (1) 层纵深：让模型命令连不到本机 Gateway 端口。
- **改动**：
  - `http_service.start()` 登记实际绑定端口（`server_address[1]`，不是配置值）到进程内注册表 `attempt.sandbox.register_gateway_bound_port`；`stop()` 注销。
  - 模型命令沙箱（`tooling/shell._sandbox_exec`）构造 `AttemptSandboxSpec(deny_gateway_ports=gateway_bound_ports())`；macOS Seatbelt 规则 `(deny network-outbound (remote tcp "*:<port>"))`。用 `*:` 而不是 `localhost:`——否则沙箱用 IPv6 连 `::ffff:127.0.0.1` 能绕过、Gateway 认成 127.0.0.1 即管理员（ae 实测、be 复核）。
  - 端口拒绝只对模型命令沙箱置位，不进插件/Shell 共用的 `_network_rules`；插件沙箱网络由 M 线 B7 管。`full_access` 档也拒（这一档只剩第 (1) 层）。
  - Linux（bwrap）此项为 G5（Landlock 启动器）落地，本块不含。
- 设计见 `docs/design/GATEWAY_LOCAL_TRUST.md` 第 2.1、2.3、3 节；测试与变异见 TESTS.md 同名节。

### G4 补（ae 复审，2026-10-03）

- **启动顺序预登记**：`cli/gateway_process._cmd_gateway_run_threads` 在起请求/后台线程之前先按配置端口 `register_gateway_bound_port`（启动恢复会立即续跑、这两条线程在 HTTP 绑定前就能起模型命令）；绑定后 `http_server.start()` 再登记实际端口（同值幂等），绑定失败注销预登记。`conftest` 加 autouse 夹具每用例前后复原 `_LOCAL_GATEWAY_PORTS`。
- **结构化事实 `gateway_isolation`**：`AttemptExecutionSandbox.gateway_isolation_fact()`——macOS 登记端口即 `applied`；Linux 在 G5 落地前恒 `unavailable:landlock_not_implemented`（如实标注，命令照跑、靠第 (2) 层兜底）。供 /status 等机器读取。

### G4 再补（ae 复看，2026-10-03）

- **isolation 事实单一来源**：新增模块级 `attempt.sandbox.gateway_isolation_status(ports, system=None)`——`not_applicable`（没登记端口）/`applied`（macOS）/`unavailable:landlock_not_implemented`（Linux，G5 前）/`unavailable:unsupported_platform`。沙箱对象 `gateway_isolation_fact()` 和 `/status` 都调它，一个事实一处定义。`/status` 新增字段 `gateway_isolation`。G5 落地后由就绪探针改 Linux 的值。
- **绑定失败回滚补用例**：`_start_gateway_http` 绑定失败注销预登记端口，补 `test_start_gateway_http_unregisters_port_on_bind_failure`，变异“删掉注销”被抓。
- `CODE_SIZE_REPORT.md` 不进提交（跑完 code-size 后 `git checkout -- CODE_SIZE_REPORT.md`）。

## 插件事件中心 B3：观察投递（M 线第一期，m1b3，2026-10-03，分支 `worker/m1-b3-event-hub`，提交 `c9571b037`、返工 `11a56269a`、返工 2 `d8970996c`、拆平 `815151369`，基于 step17i `b6ede99e0`）

- **起因**：设计稿 [插件事件与收紧钩子](../../design/PLUGIN_EVENT_HOOKS.md) 第 7 节：把宿主事件合并投给「已启用 + 清单订阅 + 握手声明」的插件，投递走 B2 的共用通道；事件点接线在 B4，本块只提供 publish 入口与组装。
- **改动**：
  - 新 `plugin_events/protocol.py`：事件公共字段（`event_id`/`type`/`seq`/`occurred_at`/`dropped_before`/`channel`/`thread_ref`/`actor`）、`my-agent/events` 握手能力门、payload 组装与输入归一化；正文只在该插件声明 `content: "text"` 时保留。
  - 新 `plugin_events/hub.py`：`PluginEventHub` 按 owner 分区；每个插件按事件类型只留最新（`dropped_before` 只算槽建立之后被合并的条数，中途启用从当前最新一条开始收、第一条为 0）；一批最多 6 条、一次 `my-agent/events.observe`；每个（owner, 激活）同时只有一个发送任务（单在途，返工 2 起）；发送前 `acquire` 刷新使用时间、发送前后由通道复核代次；回收只摘「自己 acquire 过、且不在有效集合里」的激活（先取 `current_seq` 时间界再读表）；计数（`delivered`/`coalesced`/`failed`/`unavailable`/`last_error_code`/`last_delivered_at`）只在内存，不写盘。
  - `gateway_parts/plugin_panels_http.py`：`plugin_event_hub(server)` 懒建唯一 hub 挂 server（与面板服务共用同一个池，不建第二个池）；`publish_plugin_event(server, owner, event)` 是事件点统一入口（停机等拿不到 hub 时丢弃、永不抛）；`close_plugin_channel` 停机时一并关闭 hub。
- **边界**：publish 只加锁更新待发并调度后台线程池，永不阻塞、永不抛异常；退避沿用通道的分级（连接级故障退避整条连接、请求级错误只算这一次）；B4 未接、v7/v8 启用门未开（B7 前），本块用假插件与测试替身验证。
- **返工（3a 复审）**：`seq` 定为按（owner, 插件激活）各自计数、换代从 1 重新开始；新槽（中途启用）水位对齐到「当前最新一条之前」，`dropped_before` 只算槽建立之后被合并的条数；两条真线程池用例改门闩 + submit 计数同步。
- **返工 2（9b 复审后）**：调度粒度从「每 owner 一个投递循环」改成「每（owner, 激活）一个发送任务」（`_inflight` 标记、线程池 4 个、与面板服务同档）——一个插件挂住只占自己的线程，不再拖同 owner 或其它 owner 的插件；`publish_plugin_event` 补 `except Exception` 兜底（首次取用要新建 hub/池，任何异常都不许抛回主流程）；删掉锁内恒真的版本比较死代码；hub 每轮顺手对自管连接调 `close_idle`；`MAX_BATCH_EVENTS` 改为直接引用 `MAX_PLUGIN_EVENT_COUNT`；hub 的池调用改用独立 `pool_clock`（默认 monotonic、与池同基准）——原先 acquire 传墙钟，会让面板侧空闲关闭失效、hub 侧误关面板刚用过的连接。调度改动后类 span 超 near-soft 上限，把发送/收尾/记账与池维护拆成模块级函数（拆平 `815151369`，纯结构重构、行为不变）。
- **验证**：事件中心用例 32 项通过（合并与丢弃计数、批量、单在途、慢插件、停用与换代、跨 owner、握手门、订阅过滤、退避分级、计数接口、Gateway 组装；含 seq 按插件/按 owner 计数与换代重置、中途启用 dropped=0、兄弟/跨 owner 不被挂住插件拖累、回收不摘别人的连接、停用回收自己的连接、空闲关闭按池时钟）；15 个变异全部被杀死；命令与结果见 [TESTS](../../../TESTS.md) 顶部「B3 事件中心」小节。

## 修法 B 收口提示走结构化通道（rfs，2026-10-03，分支 `worker/retry-final-sink`，基于 step17i `9490cdf90`，待复审）

- **起因**：修法 B 到总时长上限的收口提示只走文本回调，富客户端（TUI 状态行、飞书卡片）看不到结构化的「已停止重试」，只能在正文里读到一段文字。
- **改动**：
  - `provider_transient_auto_resume._publish_typed_retry_notice`：收口事件先走 typed sink，额外携带收口参数包 `params={"final": True, "error_code": PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED}`；老 sink 未知参数抛 TypeError、或抛异常/返回 False 时照旧退回文本回调，文本逐字不变；普通重试一个字段都不加。
  - `stream_events.provider_retry_event`：收口事件在 `retry` 载荷带 `final/error_code`，`text` 复用 `request_errors.gateway_client_error_message` 已登记用户文案；`stream_writer.write_provider_retry` 原样透传。
  - `background_transcript`（`_retry_notice_text`）、`agent_activity`、`foreground_transcript`（`_retry_forward_params`）、`main_activity`（`_retry_activity`）按结构化字段显示收口信息，不再显示「N 秒后重连」。
- **边界**：判断只看结构化字段，不解析文案；文案单一来源（request_errors 已登记）；未跑真实 TUI/飞书渲染与真实 Gateway 请求。测试与变异见 [TESTS](../../../TESTS.md) 顶部「修法 B 收口提示结构化」小节。
- **初审补齐（rfsf，分支 `worker/rfs-followups`）**：状态行收口短句统一登记 `request_errors.PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED_STATUS_TEXT`（`agent_activity`/`main_activity` 引用，不再各自硬编码）；补 3 条用例（agent_activity 状态行、main_activity 状态行、foreground 转发）把初审 3 个存活变异全部转红；回退文本断言升级为完整字符串逐字 `==`；新增 ast 守卫用例（扫产品代码所有 `write_provider_retry` 实现方，必须显式声明 `params`、不得用 `**kwargs` 静默收下），协议约定写进发布方注释；命令与结果见 TESTS.md「修法 B 收口提示结构化」小节。

## 插件账本与展示 B6（M 线第一期，m1b6，2026-10-03，分支 `worker/m1-b6-ledger-display`，头 `d9f158e8d`、文档补丁 `e80db5918`、初审 M1 修复 `b6f`，已并入 step17j `24c3aec0f`）

- **起因**：设计稿 [插件事件与收紧钩子](../../design/PLUGIN_EVENT_HOOKS.md) 第 9 节与第 13 节 B6 行。B6 分两半：B5 写 `plugin_gate.decided` 账本，B6 做查询与 `/plugins info` 四段展示；本轮先做不依赖 B5 的查询与展示半。
- **改动**（Gateway 侧只做只读穿透，不改任何控制语义）：
  - `gateway_parts/plugin_command_service.py`：`_scope_management` 从 `scope.event_hub` 取只读事件中心并写进 `PluginManagementContext`；TUI 的 `/client/plugins` 入口（`plugin_http_response` / `_management`）取 `getattr(server, "plugin_event_hub", None)` 放进 scope，读不到就按“暂无记录”展示，不新建 hub。
  - `gateway_parts/control_service.py`、`gateway_parts/control_operation_service.py`、`gateway_parts/http_handlers.py`：`/plugins` 控制分派与幂等执行链把 hub 随 `GatewayControlScope.event_hub` 带下去（不改位置参数顺序、不给内部函数加必传关键字，见下方二次修复）。
- **边界**：hub 由 TUI 的 HTTP 插件入口或事件中心懒建在 Gateway server 上，全进程只有这一个来源；真进程里两条入口的计数共享未在沙箱内复核，只做了组件级逐字同文用例。
- **验证**：`tests/test_plugin_event_display.py` 12 项与 6 个变异见 [TESTS](../../../TESTS.md) 顶部「M1 B6 账本与展示」小节。

### B6 二次修复：确认门回归（b6f，2026-10-03）

- **真回归**：`test_plugins_chat_control.py::test_real_confirmation_gate_stays_closed_before_explicit_user_confirmation`（`[executable]` / `[interpreter]`）在 `d9f158e8d` 之后失败，返回 `PLUGIN_COMMAND_OUTCOME_UNKNOWN` 而不是要求 `--confirm` 的提示。3a 在沙箱外逐提交核对过：`b6ede99e0` / `0a3064078` / step17i 头都是 38 passed，`1a4860903` 起 2 failed。
- **根因（文件:行）**：`agent_py_agent/agent/gateway_parts/plugin_command_service.py:155`，
  `manager = _scope_management(base, scope, event_hub=...)`——**给一个会被测试打桩的内部函数加了必传关键字参数**。用例在 `test_plugins_chat_control.py:196` 打了 `monkeypatch.setattr(module, "_scope_management", lambda *_: service)`，这个替身**只收位置参数**，多传 `event_hub` 就抛 `TypeError`；`execute_plugin_control` 紧邻的 `except Exception` 把它吞成 `plugin_command_unknown(request_id)` → 命令根本没走到插件服务，用户看到“未能确认插件请求结果”。**注意这与 M1 是同一个改动面**：M1 之前（`1a4860903`）那行传的是 `event_hub=_hub_for_control(base)`，同样带关键字，所以两条用例在修复前就已经红了——不是我的 M1 修复引入的，但确实是 B6 引入的。
- **修法**：`_scope_management` **去掉 `event_hub` 形参**，hub 从 `scope.event_hub` 取（调用方把 hub 放进 scope）；`execute_plugin_control` 改成 `_scope_management(base, replace(scope, event_hub=hub))`——**调用点不再传任何关键字**，老替身/老调用方形态都能正常工作。`_management`（HTTP 目录入口）同样把 hub 放进 scope 后按位置参数调。
- **补的不依赖真宿主的用例**：`test_scope_management_stub_without_keyword_args_is_not_turned_into_outcome_unknown`——用**与真宿主用例完全相同的替身形态**（只收位置参数）跑一次真实控制链，断言命令走到了服务、错误码是 `PLUGIN_CONFIRMATION_REQUIRED` 而不是 `PLUGIN_COMMAND_OUTCOME_UNKNOWN`。变异“调用点退回传 `event_hub` 关键字” → **KILLED**（这条新用例 + 5 条既有用例一起红）。
- **顺带（3a 定）**：`GatewayControlScope.event_hub` 改成 `field(default=None, compare=False, hash=False, repr=False)`——展示依赖不该参与相等、哈希和 repr。补 `test_scope_equality_and_hash_ignore_display_only_event_hub`。**如实说明一处**：`GatewayControlScope` 的 `metadata` 是 dict，这个类整体本来就不可 `hash()`，所以该用例只断言相等与 repr（`hash=False` 声明本身仍是对的，保证 hub 不会进某个可哈希字段集合）。

### B6 初审 M1 修复（b6f，2026-10-03）

- **问题（初审 b6r 的必须改 1）**：hub 挂在 Gateway server 上（`plugin_panels_http.plugin_event_hub` 写 `server.plugin_event_hub`），TUI 入口从 server 取到；IM 链却从 `server.agent` 取——而 `http_service.GatewayHTTPServer` 的 `self.agent = server_params.agent` 说明 **server 与 server.agent 是两个不同对象**。IM 永远拿不到 hub，`/plugins info` 的“观察计数”恒显示“暂无记录”。
- **修法（单一来源）**：删掉 `_hub_for_control(base)`（避免第二个取用口）；`execute_plugin_control(base, command, scope, *, event_hub=None)`、`execute_gateway_conversation_control(..., *, event_hub=None)`、`execute_gateway_control_operation(..., *, event_hub=None)`、`_execute_gateway_control_operation_locked(..., event_hub=None)` 一律按关键字参数透传；唯一取 hub 的地方是 `http_handlers._handle_persistent_control_operation` 的 `event_hub=getattr(server, "plugin_event_hub", None)`（那里是唯一能拿到 server 的位置）。**不把 hub 再挂一份到 agent 上**——那样就有两个来源。
- **用例改成真实拓扑**：`test_tui_http_and_im_render_byte_identical_text` 里 TUI 走 `/client/plugins` HTTP 路由，IM 走真实 IM 链 `http_handlers._handle_persistent_control_operation`（不再用 `/client/plugins` 假装 IM 入口，那也是初审指出的“用例名不副实”）；只在 server 上挂 hub、`server.agent` 上什么都不挂；断言 IM 计数不是“暂无记录”、且与 TUI 逐字相同；另加反向断言：server 上没挂 hub 时同一条 IM 链降级成“暂无记录”，不报错、不新建 hub。
- **变异**：把 IM 链的 hub 退回从 `server.agent` 取（`http_handlers.py` 的 `event_hub=getattr(server.agent, "plugin_event_hub", None)`），**被 `test_tui_http_and_im_render_byte_identical_text` 抓到**（IM 变“暂无记录”、与 TUI 不再逐字相同）。
- **给 B5 的接缝（payload 形状）**：`plugin_gate.decided` 行的字段必须写在 `payload_json` 里（`plugin_id`/`version`/`activation_id`/`gate_id`/`tool`/`call_id`/`operation_id`/`args_hash`/`actor`/`outcome`/`verdict`/`reason_code`/`latency_ms`/`host_status`/`final_status`），查询用 `json_extract(payload_json, '$.plugin_id')` 过滤。**B5 必须照这个形状写，否则查询会静默返回空**。
- **已知边界（只增不减）**：“无法审批”计数不设窗口、只增不减（`plugin_gate_unavailable_count` 全表统计，不受最近 10 条窗口影响）。以后再定要不要改成“最近 N 天”或“本激活代次内”。

## 供应商临时故障的回合级自动续跑（tresume，2026-10-05，`worker/tresume`，待非作者初审）

- **背景**：长回合被供应商临时错误（响应流未完整结束、自动重试总时长用尽）打断后直接失败，只能等用户手动“继续”。3a 裁定允许回合级自动续跑（与进程崩溃恢复同族），每个请求最多 2 次、跨 Gateway 重启累计。
- **Gateway 侧改动**：失败收口新增 `request_execution._provider_transient_turn_resume_marker` 判定（白名单 + 开关 + 上限 + “有已完成工具往返”）；命中不写终态，worker 收尾经 `recovery.requeue_provider_transient_processing` 把请求重排回 inbox（固定退避 30/120 秒、active_turn_recovery 记 cause 与累计次数）；`_active_turn_recovery_marker` 重启重排时保留 `provider_resume_count`；提示文案进 `conversation/turn_resume_notice`。
- **边界**：403/请求拒绝类不续跑；零产出流中断照旧响应级重试；用户已停止不续跑；重排失败退回失败归档；不改发给供应商的请求内容（与手动“继续”同一组装路径）。
- **验证**：见 `TESTS.md` 同名节（7 新用例、3 变异全杀、58 相关文件、guards9）。
- **初审修正（tresume2，10-05，`worker/ds10-tresume-fix`）**：用满（`count >= max_count`）时失败答复附 `PROVIDER_RESUME_LIMIT_NOTICE`（“这一轮被模型接口故障反复打断，已停止自动续跑；发‘继续’可以接着做。”，TUI/IM 同源 user_error/error）；重排写盘失败退回正常归档前清掉 `provider_transient_resume` 标记；删 `recovery.py` 一段重复注释。验证见 TESTS.md 同名节（12 passed、m6/m7 变异全杀）。
- **重排失败退回的插话收口（tresume3，10-05，`worker/ds10-tresume3`）**：重排失败退回正常归档前显式收口本回合插话（`_settle_fallback_turn_guidance`，`reject_pending(request_id, reject_reserved=True)`），覆盖归档失败（读不到请求文件）时 terminalize 收口不跑的形态；重排成功路径不变。验证见 TESTS.md 同名节。

## 本轮工具提示随当轮回复发布（learnpack 第五轮，3a，2026-10-07，分支 `claude/3a-learnpack-prodfix`）

- **背景**：learnpack 生产复测里她不转告安装回执里的提醒；自动装开关开着时，用户可能不知道她陆续装了哪些包。宿主提示原来只在开轮发布待送达队列、收尾发布本轮结构化事实（实验晋升、能力包核验），工具在回合中排的提示要等到下一轮才显示。
- **改动**：`conversation/host_notices.queue_turn_host_notice(agent, source, code, text, details=)` 给工具用：会话编号只读本轮 task_attributes，请求编号只读本轮运行参数 request_id，记进 details.turn_request_id；`request_execution._turn_tool_notices` 把这些提示并进收尾批次（同一 host_notice 流事件、同一 final 提交，提交即已读）。别的来源（定时任务、后台检测）回合中途到的提示不带本请求编号，仍按原规则留给下一轮；后台续跑里工具排的提示也留给下一条前台回复。
- **使用方**：learnpack 她自己装包、开安装单时的宿主提示（`capability/learnpack_notices`）。
- **验证**：`test_host_notices.py` 新用例（真实工具调用里排提示：当轮在工具之后发布、进 channel_delivery、提交后不再待送达；同轮别的来源的提示留到下一轮）；变异见 TESTS.md learnpack 第五轮。
# 长任务组合真机复验补充

L/T 第二候选通过 1190 项组合回归和严格 gate，原测试 Goal 在更新 Gateway、原 session TUI 重连后继续执行。首次真实创建定时任务时模型未填 precheck，仍按失败保存；工具 schema 原生适配及创建/清除合同通过，现补清通用参数说明后另起新会话复验。详见长任务报告，不将模型声称成功当作结构化配置。

预检真机出现 PATH_NOT_FOUND 后，宿主只读片已改用原后台请求属性装配，保留原工具错误码；相关 91 项通过，新包真机待复验。活动 Goal 扩容及双插话结果、一次本地夹具隔离失误按事实记入长任务报告。

定时生命周期续接：`conversation/runtime.py` 复用原 scheduler repository 核实持久任务来源，与 Goal 共用 durable_task_id/objective；历史查找及宿主事件一致排除该持久编号，普通额外用户请求缺失仍报错。真实第四候选失败记录保留，新增八项红绿回归及十文件 436 项通过，真机重验中。

原生停止验证已确认真实进程退出与文件停止增长；Goal 暂停来源漏记由同事务补 user_control，前台及轮间停止回归覆盖。

2026-10-12 发布门补充：仅运输队列的 HTTPServer 明确没有 Agent 时，IM 受理不生成委派偏好，原鉴权/请求保存仍生效；已配 Agent 的默认链不变。EXECUTION_TARGET_CHANGED 已加入唯一错误分类，必须核对新目标，不能自动重放旧控制。待最终 focused/全仓与编译包门通过后统一推 main。
2026-10-13 追加修复：/schedule 支持可信 bot 后置寻址、默认空时区及稳定错误码/诊断编号；无正文日志不要求 IM 用户刷新。原账只读快照无写锁，启动/tick 死亡恢复将已开工 unknown 写历史，不误收活 runner；旧群创建人只读冻结来源，未知归属不授控制。/status 增加原请求匿名模型累计及计时覆盖，旧字段未知。联合验收与真实 Linux/发行边界见 [核查报告](../../design/IM_CLOUD_SCHEDULE_LATENCY_REVIEW.md)。

2026-10-13 B 等待刷新补修：实际模型 generate 与工具 handler 共用原 120 秒观察，写同一 chunk 和草稿。仅公开未返回状态和单调经过时间，模型思考不可见；返回、异常、取消及外层墙钟放弃收回观察。静默定时巡检不新建进度消息，本地 TUI 不新增此线程。相关真实/替身边界见耗时交接。
# 2026-10-14 群引用文字追加

CLI adapter 同源接入 `feishu_quoted_text_enabled`，默认 true，与原引用附件开关独立。原 durable prepare 单次查询准确父消息，文字只作为有界外部资料；当前发送者/owner 和 G1 身份头不从父消息继承。原完整媒体准备后才附文字，payload_ready 冷提交不再查取。文字/原附件/配置120项已过，严格门与同源新包另记；旧14.1不含此追加，真实飞书读取权限未现场验收。

各类引用追加：可见文字、媒体与同次已证转发成员仍沿原 prepared/payload_ready；当前 owner/actor 不从源 sender/chat 转换。卡片隐藏回调不作为正文，逐子资源用自己的准确ID下载；覆盖、省略和截断有结构事实，不新增历史查询、权限表或队列。见[引用消息合同](../../design/FEISHU_QUOTED_MEDIA.md)。

2026-10-14 必要输入根停止：`control_service._prepare_main_task_stop` 在原 task/claim/control 锁确认并提交停止后，调用 `cancel_task_inputs` 清本根待输入；未确认输入回收写入原 preparation_errors，不阻止后续原资源清理，也不宣称完整停止。真实 Gateway `/stop` 与子树取消合同见[持久输入交接](../../tasks/IM_PERSISTENT_INPUT_HANDOFF.md)。

2026-10-14 必要输入状态与容量：`/status` 保留排队/运行字段，accepted必要输入另列待输入并说明不占执行资源；BLOCKED子代理从运行分离成等待/受阻。投影只按原目标root、准确TaskLink refs及子树report读取，坏账显示不可用。每根最多32条必要输入沿原TaskStore锁检查和登记，重复不占新槽，终态释放；超限私凭据无新增卡片/密文记录，更新失败保留旧授权，不建立owner输入队列或poller。隔离回归见[持久输入交接](../../tasks/IM_PERSISTENT_INPUT_HANDOFF.md)。

### 2026-10-14 R07/R08 监控控制

新增确定性 `/schedule delete|cancel|execution|recover|takeover job01`，工具与命令共用原监控控制服务。删除与当前取消沿原 job/run CAS、RuntimeDB 权限、TaskLink、必要输入和冻结整树资源收口；重启重试持久取消，不删历史。管理员私人接管只影响未来通知，保留原 creator/source 与已预留执行，原群目标不改。详见[监控人类控制](../../design/SCHEDULER_HUMAN_CONTROL.md)，本地合同测试见 `test_scheduler_control_lifecycle.py`；真实 IM 与发行由主线统一验收。
2026-10-14 本期第一批卡片修复（集成验收中）：CLI 适配器传递配置 Gateway 端口与原宿主凭据，避免普通消息与控制回调访问不同端口；回调分认证/路由/连接/超时/格式/执行阶段。群凭据按原群与当前成员提交，模型/审批和个人卡保留原锁。输入替换沿原 TaskStore 容量临界区，终态/代次不被迟到回执覆盖。测试与发行状态见 [本期实施](../../tasks/IM_22_ITEM_IMPLEMENTATION.md)。

2026-10-14 当前空间监控：默认只读当前owner，群展示全部创建者，所有控制共用原HostActor与creator_access；仅完整实时成员事实证明创建者离开时允许本群成员停删。status累计用量沿原public_model_metrics，不新增模型调用。见SCHEDULE_OWNER_SCOPE_HANDOFF。


本期Skill维护统一原registry、当前owner与人工确认；模型只登记采用，宿主原验证账提交后才登记准确run/hash效果。显式投递/复刻复用原IM控制的双端真人确认，接收不继承源权限或秘密。参见 [维护交接](../../tasks/SKILL_MAINTENANCE_HANDOFF.md) 与 [投递交接](../../tasks/SKILL_TRANSFER_HANDOFF.md)。


UNKNOWN恢复二次审查：结算/重开统一核验原活跃attempt、TaskRun状态与epoch；终态重放核验持久owner/root/调用执行链。取消后不提交，跨root不重放。见 [恢复审查交接](../../tasks/S07_AUTHORITY_FENCE_HANDOFF.md)。


本期所有交互卡提供取消：凭据、模型、审批、密码首设/解锁/改密、OAuth与人设。签名/实际actor/群归属仍校验，只退休原卡/输入，不撤回已生效值；过期取消可免锁但不授权其它动作。原行CAS记录首个点击人、姓名与时间，迟到OAuth成功/模型子卡不能越过取消。见 [卡片取消交接](../../tasks/CARD_CANCELLATION_HANDOFF.md)。

## 2026-10-15 认证需要用户处理的后台通知

认证明确拒绝的首次宿主事实独立于普通结果 `local/none` 静默：precheck、NO和后台LLM共用原 owner/thread/task/HostActor，finalization 前把义务冻结原 Wake。已有公开LLM回执可复用，否则仅走原零工具模型表达；实际外发前再核原来源、当前代次/撤销、active任务与原job状态。未发缓存重投必须在原 BackgroundClaim 内，业务和认证不重跑；已发回执只补canonical，后续换代不会重复外发。既有wake重投期限耗尽沿原quarantine及queued claim/finish CAS收失败片，不能抢其它活跃claim、复活终态、停计划或删除凭据。通知开关默认开启，关闭后原义务退休而不回落业务。详见 [模块交接](../../tasks/CREDENTIAL_REJECTION_NOTICE_HANDOFF.md)。

2026-10-16 CI 基线：请求 owner 冻结读者与写者统一支持规范 local/user、local/group；仍拒绝未知 main、非规范路径和身份冲突。身份写入成功后不能在恢复时误报损坏；见 test_request_owner_roundtrip。

## 2026-10-16 F6 摘要生命周期补充（候选，未发布）

三宿主旧历史释放回归揭示冻结前缀仍在摘要栈持有完整投影。恢复解绑边界与自动 preflight 现先用原请求 token/输出预留/校准规则求可覆盖前缀的保守容量下界；确定必超原预算时不发布优化，原 tool_source 原样进入主线分段链。可容纳或未知仍交后续完整请求精确门，取消/身份/媒体/网络错误不转容量回退；无新配置、网络调用、持久状态或权限变化。原三宿主内存阈值与覆盖/首业务请求断言保持，最终证据随该修复交接，不能沿用旧 FINAL_02 全仓结果代替修改后验收。

同批覆盖“大正文加明确不支持的历史图片”：仅将既有 typed CompactMediaDecision 沿当前 provider surface 传入，解绑前释放不可用前缀；在探针前按候选自己的 canonical 媒体事实/类型复核，保留原 COMPACT_PREFIX_MEDIA_UNSUPPORTED、归档 refs 和单 checkpoint，不把全来源的 video 拒绝套到只含已支持 image 的较小候选，off 和未知声明保持原链。
## 2026-10-16 F3-a 纯合同子批（Count0，未启用多进程）

在六项功能提交 `b4f5fbac0` 上新增记录 TypedDict/版本字段及纯路由盖章、校验合同。路由只投影原 `host_request_owner.v1`，缺失、损坏、跨 owner、旧代与内容篡改均拒绝；未添加生产消费者、配置或启动入口。新 73 项纯合同与当前 Count0 相邻回归分开留证，不把分区样本中的正 count 当作实际 C/W 启动。

后续 B1 保留全部 codec、v1/v2、取消及终态校验，再按真实依赖逐批接 bootstrap、准入、执行登记与终态；当前不启动 Count2、模型或服务。原 IM/凭据/媒体、F4 确认、F5 可见面与 F6/F7 表面保持，网络安全仍只记录。

### B1 完整纯记录闭包（同日，仍为 Count0）

记录入口现保留全部 11 个版本分支、严格 JSON、固定 v1 golden、显式 v2、执行者状态迁移与规范终态释放；registry/heartbeat、namespace 执行域、会话摘要和取消格式只作纯校验。取消校验从来源运行模块完整移到唯一 `multiprocess_stop_schema`，未来 stop 运行消费者须复用同一函数；巨大时间整数溢出沿原 `invalid_stop_time/observed_at` 结构拒绝，不放宽数字或身份。

原来源中依赖 coordinator、ready、真实 ledger 和未来 `request_conversation_parts` 的混合节点仍待对应运行批，不用空模块或跳过验证器制造闭包。本片只用当前真实会话顺序键核纯摘要，并保留相同坏 heartbeat 字段的 codec 拒绝；这不算原 ready/ledger 或 Count2 验收通过。首轮红及准确纯闭包/Count0 结果分开留仓外证据，原六功能产品接线未改。

执行域的 creator 若传入另一种合法记录，现在先核原 process-identity 版本再读 pid，沿原结构错误拒绝，避免 KeyError 逃离合同。固定 v1 字节与原身份、分区、取消和终态反例不变；本片最终 426 项组合与错误码单节点复验通过，真实多进程仍未启动。

### B2 启动载体与拒绝门组件（候选，仍为 Count0）

完整接入原 `multiprocess_mode`、`multiprocess_bootstrap` 及其纯内存 `executor_registration`、`global_write_guard` 依赖；环境只和可信启动载体逐字段比较，冻结后再核同一分区。执行登记只调用已注入的真实 launcher，缺失、冲突、复制进程上下文或无效 call-id 不回落裸执行；全局写门只限制受限主体，不签发协调者或管理员权限。组件测试不启动 C/W，不证明父出生、共享资源、端口或 ready。

认证 prepare 的管理员版本须先和 owner 取自同一次原安全绑定读取，再进入完整 immutable 摘要；固定来源后补 metadata 并在比较时回填原值的旁路不移植。当前尚未接真实 C 作用域或正 count CLI，Count0 不增加绑定表读取；原 actor、媒体和完整 metadata 摘要门保持。

### B2 真实协调者来源与首次输入（实施中，未启正数入口）

原 C lease/controller 已在临时文件系统合同中实际建立；首次 owner 与版本复用绑定模块同一次 no-follow 安全读取，Count0 列表/查询仍沿原一次读口。原 prepared 回执先于任何 fresh 准备读取，已有 v2 重放完全沿原输入；route/admission 只投影既有冻结版本，不改完整 metadata、actor、媒体或原指纹。准备期间撤权的原红已保存，写前原来源末检与原 receipt writer 同门，不把 callback 存在当作执行许可。

HTTP 的可信 host 准备延后到 fresh 分支，重复 client digest 仍先核原 actor/metadata/media；旧随机 ID 路径继续原私有 writer。IO once 的可选最终提交只允许原 T/PID/thread 一次消费；guidance 保存原宿主 owner 后，steer 恢复不按当前管理员表重新分组。既有普通/群/子身份、学习人工确认、凭据和媒体门保持。

这些是实际输入子链和真实 C 对象的合同回归，不等于完成进程启动、P1/ports/native 或排空验收。114 个固定来源新模块仅作真实依赖输入，70 个既有前沿逐函数适配；IM 冷读取必须另保原 constructor root/config 优先级，未闭合全部消费者前不接正 count CLI。无日常 home、真实模型或外网；临时 loopback HTTP fixture 与 fake LLM 如被测试调用会在仓外命令记录中明确，不能误记为生产服务验收。

IM03 继续使用 IM02 的原 constructor root 与显式 capability override 接口；选源结果连同本次 `selected_user` 事实流转，读取失败后不再二次 `exists()` 改选默认。IM02 的独立选源竞争红由 IM03 修正；IM02 的 109 项与 IM03 作者 123 项、独立复核各按原时点记录，不沿用旧结果宣称新来源合同已验收。

telemetry03 在原八处 best-effort 捕获前先原样上抛同一 typed 短事务未知错误，包括辅助用量结算外层；原事件已追加后遇未知仍保留原事件，不误记普通失败或再次结算。原 ContextUsageBinding、采样前代次绑定与 CAS 不变。根独立 11 文件 220 项通过只覆盖该接缝，不证明完整 C/W、P3 保留或终态排空。

首次 C 准备遇已由原宿主冻结的 owner（如原 guidance 派生重放）仍保持原身份；新管理员版本只是本次受理观察，不给旧 owner 重签当前绑定权限。HTTP 仅按认证 context 建顶层 user/channel/owner，丢弃客户端顶层宿主字段，metadata 自报 owner 只作冲突断言。已有 v2 receipt 不重新观察或改属。原 IO writer 是宿主内部入口，其后台 typed source/ref 生产者仍须单独闭合，不由裸字典授信。

CLI 的 C 冷准备与 `make_agent` 已共用原 owner 权限模式、配置和工作区校验；业务 factory 捕获本次选中配置及实际 constructor roots，原认证部署门先于 C 凭据副作用。临时真实 lease 的构造合同及 Count0 相邻五文件 94 项通过；此时尚未接完整 C/W 资源、ready 与请求消费者，正数启动入口保持未开放。

原 `queue_service.claim_request` 现可消费准确 W/P5 或 C 准入快照；完整快照末检、原 rename 和执行 fence 仍在同一 T 内，缺 W 快照不能回落单进程领取。`GatewayActiveTurnTransition` 捕获原 execution/lifetime，短 `scope` 复用原实读与 C 生命周期末门；原停止后 ACK 可收尾、新 submit 拒绝，scope 退出后复制上下文也不能延寿。临时真实 C/W claim 与后台 admission 的 11 个直接合同通过，不含实际进程出生、模型或完整 P3 终态验收。

独立反例发现原 prepared 摘要未覆盖顶层 owner，队列单独改属仍可自洽。首次 C 现把同一 canonical owner 写入已有 metadata 宿主断言后再生成原完整摘要；物化与准入比较原 InputReceipt 的 typed owner、owner_id 和原摘要，route 只核已有断言与顶层一致，不从变化队列重签身份。原两红与新准入/损坏回执反例保留；八直接及八文件 135 项相邻合同通过。旧无 receipt/无 metadata 断言仍是明确旧合同，不被当作新 C 完整身份的证明；无新账、摘要版本、权限或重放业务。

CLI 冷组合另修已解析 home 在延后 factory 中被环境重选的问题：包括空配置和实际路径恰好等于历史默认别名的情形。C 唯一 producer 保存原解析 Path/同份配置关联的内部 typed 快照，原 home 读口消费它；普通 CLI 无快照仍沿原优先级。内部字段不接受用户 YAML/覆盖注入，dataclass replace 与真实 Echo Agent 仍使用原 home，改配置 home 却保旧快照会拒绝。两个阶段原红保留，11 文件 199 项配置/Count0 组合通过；没有放宽 WorkspaceOnly 或改全局 home 优先级。

原派发循环现能消费本代真实 P3 gate：C 请求按原准入结果冻结快照后领取，W 请求保留 pending 给原分区；不走 Count0 内存 slot。submit 失败保留原 claim/P3，等待信号锁内重算，并在原 T→controller→lease 末门确认；旧 C 关闭或归属改变不能刷新等待。GatewayRunContext 仅运输原 control/drain 引用，Count0 不构造 MP 来源，初始化错误仍沿 main 原规范失败出口。八文件 101 项直接/相邻合同通过；原两个绕过构造器的测试 helper 只补 Count0 的 None 初值，断言未改。CLI 正数入口、完整输入结算与 unknown/P3、真实 C/W/native 仍未完成，不能由本片外推。

输入恢复的实际短写现消费原 processing source：关联 actor、目标与 thread 回执仍由原来源门核，退出或换源不能重排输入。精确 typed unknown 原样上抛且不推进输入扫描游标；普通坏 by-turn 索引进入原 errors 计数，不伪报清账。dispatcher 终态投影携同一原 gate 重新核 owner/Runtime 政策，Count0 不新增来源查询。六文件 42 项直接合同和三类终态政策/相邻循环 28 项通过；97 项整合首轮四红原样保留，其中 gate 透传已关闭一红，三类外来输入的 post 报告计数仍由根裁决。实际 canonical 已 failed、pending 标记与 P3 occupied 均保留，外来回执未写，不能把报告计数当终态或排空证明。

请求执行已在原 invocation 安装同源短写端口，C/W 先核冻结路由与原 claim，再接原 owner/SQLite/审批资源；普通 Count0 行为保持。精确 common unknown 保留“短操作未进入”，有界线程退出未知则只从原 Call 的同次 Context、当前同对象 execution、完整 claim 与活生命周期核出处，`operation_entered` 为 null 未知。两者在 scope 关闭前沿原 T/CAS 写同一 `processing.execution_outcome`，原异常同对象上抛，不发普通失败、指导输入结算、turn_ended 或续跑标记。首次已核 unknown 不会因 finally 清理使来源失效而变成普通结束；外层只保原未结责任，不给已 reap/伪造旧 Call 补当前事件或释放 P3。该观察不是新执行或恢复权限；CLI 正数入口、原生进程与完整排空仍未验收。

输入恢复在根 report03 后的准确组合为九文件 109 项通过：严格 canonical 身份证明后只补终态计数，原 typed/state/manual_review 错误与 pending 欠账保留；外来输入、by-turn 索引与 P3 保护断言未删。新报告不等于重跑或排空授权，07 原三红和单函数断言跟随片分开留证。

W 构造已接原 SimpleAgent/owner 池：bootstrap 在 root/home 首写和宿主凭据冻结前核验；W 只消费 C 已有共享种子、索引及 owner 家目录，缺失拒绝而不补建。缓存与被动 peek 前后都核原分区和对象真实 home；Future/LRU/pin、main secret 来源、F4 学习/Skill 与原 scheduler 迁移/取消语义保持。原 18 个实际 Echo 构造节点及六个 Count0/home/F4 整文件合计 117 项通过；原 W8 factory/native-client 运输节点待其真实生产者合入，不计本片通过，无物理 W/native 或 Count2 结论。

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


## 2026-10-16 F3 无FIFO学习维护来源（14，候选未发行）

C发现学习工作改用main原`pending_requests()`首条FIFO；无FIFO且用户开启自主维护时，沿唯一`data/skill_learning/registry.json`发现原一天维护。原learning运输kind复用，registry完整SHA和同一个严格no-follow fd捕获的mtime_ns构成来源CAS代次，不造FIFO请求或新增维护账。FIFO、registry原schema解析与owner/原claim仍各自核验。

实际registry消费者只以内部门`maintenance_only=True`执行原维护段，返回前不消费后来FIFO、不请求模型、不确认候选。原pending候选/正式Skill用户确认边界、每日预算与Count0运行顺序保留。关闭原C后末写拒绝、保持processing/P3未结；失活门不能补造unknown观察或终态。测试与准确SHA交接见仓外LEARNING_DISCOVERY_FOLLOWUP_14，完整C/W/native/Count2仍待统一验收。


## 2026-10-16 F3 C-only循环接线（15，候选未发行）

冷C请求线程沿真实control/Root/lease等待，不构造业务dispatcher；该等待并非已接通请求准入泵，冷C metadata 准入仍待后续片。已有实际baseAgent的健康C继续原_RequestDispatcher，不属于这条冷等待。C后台线程只运行原CoordinatorBackgroundRequests metadata producer，不启动Count0会话supervisor与孤儿/维护/调度三旧业务车道。实际control、paths、runtime、count、PID/FD和代次必须同源，缺失/复制/关闭不会回落旧业务。Count0原supervisor全体实现与公平顺序未改。

原心跳载荷保留代际/队列/限流/loop_health字段，冷C允许agent为空，但写前在原lease短门核准确paths标记与control.paths同对象；丢标记、复制paths、替换或撤权均拒绝，不能按root跟随新C。Count0无C沿原writer。只完成合同与临时C组件验证，正式CLI/HTTP组合、native与Count2仍由root验收。


## 2026-10-16 F3 runner线程ACK与退出未知（16，候选未发行）

非作者实际Thread探针确证child11在心跳或timeout worker已经出生但start ACK抛异常时，会跳过原join，把仍活执行写成普通FAILED。独立16使两个start进入原收尾：正MP stop/interrupt和原Thread join在T外，未确认退出时保留同一原异常native锚点与捕获Context，不制造Bounded call_id或entered=False。原11冻结及两项原红保留。

原scope/完整claim匹配时只在唯一processing.execution_outcome记录TASK_RESOURCE_STOP_UNCONFIRMED、entered=null及原runner run/attempt/phase；关闭scope后只读既存诊断/保守未结，不普通失败、签新终态、重放或释放P3。Count0原心跳start、状态顺序和1秒join不变。原TIMEOUT早fence完整保留：逻辑超时只撤销迟到提交，并不证明物理Thread退出；独立运输仍等原join。完整native/Count2未验。
# 2026-10-16 F3 冷C历史只读跟随18（候选，未发行）

`/client/history`仅在原credential认证后进入冷C只读分支；其他client能力继续原waiting/503。原HTTP身份头、scope、默认会话和游标校验不变，C直接复用唯一owner解析与原canonical Store，禁止物化Agent、foreign pool或创建冷owner、线程、索引。

Count0 wrapper与冷C共用原分页、完整工作片、final问答配对和native/媒体显示投影。缺目录或绑定仍原空结果，坏索引、线程、消息或不可读明确load_errors，不回退到基础owner。读前后均核原runtime/control/paths/lease；关闭或替代来源不能返回本次已读正文。只涉及临时C和原Store合同，正式CLI/Count2/native与整链验收仍由root统一。

## 2026-10-16 F3 原共享索引压缩签名闭包（19，候选未发行）

原C后台tick已真实传入commit_transition，但main聚合压缩签名缺失，实际TypeError与W/受限host五共享写入口未拒的原红均保留。现按固定S职责适配两生产模块：原四索引global→if_due→file透传同一实际producer callback，canonical锁内inode/tail替换及原冷却内存/sidecar在同一原C末门内完成。长扫描不持该门，撤权/停producer后只清本次私有staging，不更新canonical或sidecar；原异常同对象上抛。

main两遍流式/LF原字节、key注册表、锁内身份与并发tail、sidecar/cooldown和Count0成功替换后取时钟的顺序保持。整体rebuild共享写在锁/tmp/cache前拒W/host；纯预览、读取及原受控owner register追加保留。GlobalWriteError与四类执行typed（含有界退出未知）及host拒写不被io_error吞掉，普通同码异常仍是原单文件隔离。只闭合这条共享压缩真实consumer，不代表HTTP/C admission泵、Count2/native或正式运行已接通。

## 2026-10-16 F3 正式入口与共享种子末门（候选，未发行）

正数模式由正式 CLI 持有原协调者租约，在同一 Root 下按序建立冷控制面、HTTP、业务主体和原设施线程；Count0 不导入该组合模块。部分启动失败沿原资源集合结算，来源失配不回落另一 Agent。C 状态写入先由原租约确定 canonical state Path，并只写该捕获值；可变传输 DTO 换路径不能改变目标。原 B4 多进程自动 restart/stop_for_update 尚不支持，明确拒绝并保持现有服务，不假报重启。该两片原 107 项、原独立反例七项和额外三项通过，但不构成物理 Count2 验收。

共享 Home 初始化、内置资源镜像和 Skill/declarative 派生索引共六入口在原副作用前拒绝 W/受限执行宿主；原 Count0 顺序、既有共享资源读取和受控 owner 追加保持。独立重建后 153 项普通通过，未借读取入口补建全局资源，也未对 owner 私有同名 helper 整体加拒门。冷 C 准入、卡片领域事务、真实 C/W 与物理退出仍须独立闭合。

## 2026-10-16 F3 健康C历史跟随20（候选未发行）

健康C即使已有实际baseAgent，历史接口仍必须走18的原只读Store叶子；不能因此再构造foreign Agent或登记新owner。control/runtime任一存在即核完整原来源，部分缺失、复制或读中closing拒绝，不回退Count0。原认证、群内actor隔离、媒体展示、完整工作片与字节游标保持。准确冻结前置下独立140项普通通过（含18原126项）；不外推其他卡片/记忆接口或实际Count2。

## 2026-10-17 F3 冷C准入/周期恢复与正式记忆只读（候选未发行）

冷C请求循环现接真实CoordinatorMetadataRequestPump，先原canonical终态释放，再原公平派发/P3盖章；健康C的原Dispatcher与Count0不改。实际ControlPlane不准领取C业务，允许的W请求仍pending；quota只从同源config/home_root投影。原独立204项通过。

冷C恢复读取不再依赖Agent.home_paths，复用typed控制面原home/config和同一Store路径；原P2/P3/RuntimePolicy/CAS及initialize=False保持，独立227项通过。后续consumer在同gate接原周期恢复与terminal投影，派发优先、各修复域独立退避；原408项及额外10个typed/同码普通边界通过，不推进独立input cursor。正式startup、private卡片及cold日志另片，不由这组组件测试宣称已完成。

C的/client/memory仅recent复用原JSONL scanner/materializer与公开字段，不构造Memory/Agent或索引；原all虚方法链与坏行容错保留，同群仍共享原群owner记忆。认证、owner和原C来源读前后核，失源拒绝；search/remember在C明确不可用，不能foreign fallback。独立123项通过；只读history、private callback和F4原封印不扩权。

## 2026-10-17 F3 正式C启动恢复（候选未发行）

正式C在原Root建立后、HTTP/W/循环出生前沿原P3门和startup=True处理旧processing，不以首个周期tick猜启动预算。活PID原门保留；准确旧身份退出时保原failure_count、unplanned_resume_count与10秒退避。B4有效计划标记按原资格判据只读预检后明确拒绝且保留，Count0默认消费/删除顺序不变；不假报requester continuation。新5项同字节原产品全红后转绿，18文件238项普通通过。临时fixture中活PID及错误字段期待的失败均保留并修正夹具，未放宽产品门。组件不证明Count2/native或独立input已完成。

## 2026-10-17 F3 冷C私卡真实事务（21，候选未发行）

原 `/client/private-interaction` 仅为凭据 submit/cancel 和本人 OAuth cancel 放行冷C；认证仍先于读取正文，原SDK actor、MAC、owner、消息/群、个人锁、代次、期限及任务绑定逐次核验。模型卡与审批保持 waiting，不物化 foreign Agent，也不把凭据、权限或卡片正文放入请求/命令账。

D0复用同一原资源：SessionLockStore 新只读模式不建库/迁移、锁忙零等待；原 RuntimeDB 新 existing_only 模式只开现存库、零等待、不初始化，且不借 F1 的普通30秒连接。原 Count0 初始化、密码库10秒、RuntimeDB30秒及 F1 缓存保持。原子代理载荷恢复、输入路径、refs、Wake和deadline均由原唯一实现提供，不建第二scanner、调度源或状态库。

D1在真实 HTTP/control/runtime/paths/lease/controller 同对象来源中，按目标owner逐次进入原 C 末门。原配额→卡锁/输入锁/refs/Wake/SQL顺序保持，各段已提交事实不会因后段失败回滚。文件锁及C专用SQL竞争立即失败；严格配额检查仍在原配额锁内真实扫描，不承诺磁盘I/O常数或硬实时。网络、模型和Delivery不进入此门。

同卡同决定重放只补原输入、原去重Wake、refs与deadline；取消保原静默退休语义，OAuth ready取消不撤销已处理授权。审计仍沿原脱敏文件先写，文件忙明确失败；既有 LocalStore 尽力旁路未改，不把该旁路成功当成卡片事务完成。实际typed未结对象保持，不签发新claim、终态或重放许可。

合成私有凭据行若把input_id改成同owner另一原卡，现以原 ref+generation 生成算法校对并拒绝；旧双方均无generation/input字段的明确缺省仍沿原ref回放。此为私有账损坏防护，未证明外部可修改该行，不据此宣称外部可利用。正文秘密仅经原加密库保存，不进入请求、Wake、审计或聊天。

本片只证明隔离临时C/fake运输及原Count0相邻合同；不代表正式服务、真实凭据/OAuth网络、W/native、Count2或完整F3已验收。

C凭据加密只读原MAC已核验的同一既存key，复用原interaction_key(create=False)，不等原key创建锁、也不在末核后缺钥时重建。Count0仍原create=True，Fernet派生公式不变；该内部资源选择只缩小创建行为，不签权限。

### 2026-10-17：F3 C queued/cursor 元数据闭包

冷C与healthy `_RequestDispatcher` 的输入段改用同一原C/Root/retained gate来源，仅修原queued队列投影与轮转cursor。queue/input T和cursor事务分别在controller→lease→Root末门内提交，原两个叶子以可选writer做原子写前复核；Count0 None仍沿原完整receipt/guidance链。queued不因owner quarantine被误当业务执行，不新占P3或要求旧W停止；原owner/actor/media与完整prepared摘要不重签。active/bound/terminal_unknown只examined+deferred并轮转，整页延期独立退避，不取foreign Agent/Store或改正文；原typed未知同对象保故障行cursor，普通坏行保原轮转。详见[冷请求泵](../../design/COORDINATOR_COLD_REQUEST_PUMP.md)。本片不外推active运输、startup组合、native/Count2或物理排空。

### 2026-10-17：C queued普通JSON资源忙退出

在完整冻结候选+原queued片上，C短门内receipt/candidate reader与queue/cursor末writer改为只尝试各自原JSON锁。默认True保持Count0；busy仍是原BlockingIOError、该行不推进，原segment独立退避，不当权限或业务unknown。真实受控普通持锁线程保留原等待对照，修后锁仍持有时Root可关闭；不涉及active/BG来源、native/Count2或日常服务。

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

### 2026-10-17：原正式 worker 入口与部分启动排空

CLI 在普通解析前消费原内部 worker dispatcher；Count0 普通入口保持。worker home 比较复用原 canonical resolver，拒真实异根而允许同根别名。正式隔离 Echo 的双 Worker 空载 ready/退出已验，业务/后台仍待。未完成 native 握手时原 collector 缺 session 明确报 unavailable，由原 runtime 保留排空阻塞，不吞原启动错误或假造空执行树。两条原失败先复现，fixture 的 blocker 原因仍按原异常类型。

### 2026-10-17：C HTTP原pool工作区间（薄组件）

原bounded HTTP的实际pool worker仅在`finish_request`同步区间安装原current-work；捕获同一server/runtime/control/controller/lease、原executor和已登记actual Thread，首绑同socket的handler，finally失效。查询不授业务权；receipt/模型等固定元数据源仍要在自己末门require原work。区间不持Root门跨handler，关闭立即拒晚写。Count0原分支不创建source/无新增IO，原HTTP异常/关闭策略保持；不涉及active文本或BG实现，物理Count2另验。


### 2026-10-17：BG 原会话 claim 运输定位补缝

沿 formal4124 完整冻结候选已有 BG caller，只修改原桥、后台 control 和 claim publisher。原 Gateway authority 发布→LocalRunControl 确认顺序不变；确切 BackgroundRuntimeBinding 再持原短 T，同原 claim CAS 完整写入 core authority 与 gateway_transport_reference。原 task guard 不移动，嵌套复用原当前 T 窗口；Count0 无新字段、查询或额外 claim 写。定位取原 C.claim/W.binding.claim 和当前 processing authority，不从 invocation 或最新 claim 猜 fence；Compact 仅换 core attempt。原四实际 typed 保同对象、claim/P3 未结责任不清。普通本地 fake/replay 收口后另独立复验，C 消费侧、两次 authority 中间态 unknown、真实 Count2/native 留主线分片。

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


### 2026-10-17：C receipt 固定CAS与前台文字安全点（候选组件，未发行）

实际HTTP pool work之后，冷/healthy C都按同一handler/server/runtime/control/controller/lease/Root保存输入。原input T先取得，末写在controller→lease→Root短窗；JSON读写仅尝试原锁，完整raw JSON与同次typed快照双核，避免类型归一或嵌套dict改写掩盖CAS。首次身份准备仍仅一次，重放不重读管理员绑定或重签。三个固定动作是首次冻结运输、确定无active目标/不等价时排完整prepared、由原v4证据修binding；不接任意writer/predicate/phase自授权，不另取P3 gate。owner quarantine仍可耐久queue。

v2无运输字段保持原编码；真实C首次冻结运输才v3，完整Gateway fence/原route/会话claim目标参与CAS。缺失、坏账、过期running、BG未接投影和半发布保持unknown；只有无原claim或稳定原canonical finished/failed/cancelled才可证idle。媒体/引用、prompt_files、inject、workspace、系统任务及非等价行为选项沿完整prepared queue，native权限仍原worker检查，不降为纯文字。

真实foreground C业务或W通过原OriginalRequestWriteSource(background=None)捕获opaque source，RunParams→RuntimeLoopParams→ToolLoopExecuteParams只传同一引用，不进attrs/模型/序列化/child任务。probe只读本turn原by_turn定位并回核全部canonical，不再读共享历史；新C在同target T内pre-ref→完整transport CAS，drain经原T/P3窗口追加原guidance，input T仅try，完整receipt末CAS后补原binding。guidance使用原control同一payload builder并保完整transport定位参与原digest，最终reserve→submit→ACK/Compact去重全留原链，追加不是消费确认。既有v3尚无guidance绝不按旧v2的miss逻辑擅自queue。

Count0无source维持原行为/默认writer与零新增输入IO；原owner/actor/媒体/学习源/取消/approval入口未重构。候选仅验合同、真实临时Agent/Store/C-W对象及原P3/claim、可控线程和测试localhost HTTP/fake provider，不是实际W进程、native/Count2或物理drain通过。BG locator消费、无transport旧pending显式恢复及完整发行门仍需单独组合；不以组件绿清理未知责任。详见[前台输入运输](../../design/COORDINATOR_ACTIVE_INPUT_TRANSPORT.md)。


### 冷C失败发布的可选业务索引

原失败归档后的 `recovery._publish_gateway_failure_response` 先写 response、history 和 request_aborted 流事件，再做 LocalStore 搜索索引。真实 `GatewayControlPlane` 不是业务Agent，没有 LocalStore；这里只显式跳过该原C对象的末段可选索引，不改整个恢复 context.agent、不创建Agent/Store，也不把请求正文转到控制日志。其它业务宿主仍按原同一对象进入原logger，索引失败仍保留原副作用诊断。

原canonical、claim/CAS、P2/P3、恢复预算及发布顺序不变；部分投影失败由原归档修复，跳过索引不代表终止执行或释放责任。仓外普通回归用原queue/claim/canonical producer、真实冷C单例/控制器及实际Echo Agent证明接缝：原版可复现 `gateway_request_processing_failed → log_gateway_payload → AttributeError(local_store)`；这不是对旧线上日志同因的判定。无新增配置、权限、队列或fallback；不改通用logging策略。


### 2026-10-17：前台输入普通锁忙与正常封口补齐（候选，待独立评审）

普通资源busy不再直接把已跑一次模型的请求终结failed。真实安全点/最终收口使用单次共用绝对deadline（最多5秒，原provider预算更短则取小），全部refs/retry共预算；每次退出原T/Root后才等待原interrupt，短锁释放后原地续同一输入，不重新发送首轮模型。实际typed失源/提交未知原样穿透；到期沿原source拒绝下一retry，实际finally出口仍保unknown、原processing与P3。Count0原无source、虚调用缝和零新增输入IO保留。

W/C业务只消费本turn原by_turn定位，逐条完整canonical/fence/owner/peer/route校验，超过64条自身refs也不截页；其它turn的合法锁与历史不进入观察。C首次发布在原input T→try target T→Root内先定位后canonical，未提交定位不授权；原C扫描仅补既有运输漏hint并保持deferred。

正常原来源仍活时，最终收口在同target T/P3置closing并只把严格从未追加/预留/提交/消费的完整prepared耐久queue；排队不执行、不释放旧P3。固定finish可重进同closing，probe/drain/append不放宽。实际临时claimed/fake-model链验证短锁后done/consumed且首轮未重发；收口短锁后完整queue、到期unknown无canonical都有直接因果回归。BG定位消费者、旧无transport pending、旧candidate-v3漏ref晚于封口的P2/post恢复和真实native验收仍是独立剩余，不能由本片普通组件绿代算。


### 2026-10-17：repair03 同次预算与guidance原锁链（待独立复核）

02已关闭的普通busy→failed与共享域扫描仍保，但独立复核又发现4个已过期末写与1个继承dedupe阻塞原红；准确4809重放5红均保留。03把同一个deadline显式贯穿每ref、正常读后、原锁后、序列化及canonical replace/append前；只有纯资源条件，不签新source/owner/claim。W原来源过期保typed unknown/P3，C原typed在真实HTTP最外边界固定503 waiting，不把部分提交称未执行。

GuidanceStore/ledger必要append链现在可选try-lock，原dedupe/receipt/delivered/index/queue JSONL锁身份不变；Count0默认True/None、精确JSON字节、F1 skip-write与展示still_current保留，reserve/submit/ACK未扩。显式bounded replace不门内sleep，None保原重试。普通合法锁与部分提交重放已直接验证；数字以最终仓外XML为准。单syscall不承诺硬抢占；BG/旧漏hint封口后P2-post/native继续独立。

2026-10-17 cold控制状态候选：实际原HTTP工作片与原ACL支持正count普通/control-status纯读，不创建Agent、不reconcile或写状态；Count0及ready的显式v5私审批证据对账保原入口。新普通8读用例旧红，连同原模型/控制/HTTP组合9文件129项通过；cold POST与原生整链不在该结果范围。

2026-10-17 control-status02：按独立评审保原公开GLOBAL_WRITE_REJECTED错误码；只回退两处generic work ValueError的展示码，不调用模型授权源。新增普通HTTP失效一红转绿，九文件130普通通过；D28组合与最终Git严格gate仍由根验收。


## 2026-10-17 BG active input B1/B2（仓外未发布候选）

只接实际主BG binder/原claim/core callback与原Gateway source；v2完整保存Gateway fence/route、task target及原claim_transport_reference，两组attempt严格分开。v1 request语义不变；业务by_turn是invocation，Gateway T/processing键只取gateway_claim.request_id。C按唯一reference定位，并对原TaskLink/claim/processing/thread全JSON末核，task锁只try；合法raw漂移保pending/deferred，不热选目标，锁忙才按同一预算门外重试。

实际BG安全点只追加等价纯文字，沿原guidance.append_once及reserve→submit→ACK；媒体、files、inject、workspace等不扩大active范围。原ClaimExecutionBinding词法scope覆盖heartbeat.stop之后的原finish；同claim输入接受关闭由原ClaimStore.finish updater内完整expected running CAS线性化，Gateway turn_phase保持open。已成功finish后的短忙只持本栈actual terminal快照续结，不再finish、不释放P3。最终只投影原consumed事实或将严格未append的完整prepared排原inbox，未知预留/提交不重排。

G0未批准、未实现：首拍unknown和旧无transport pending仍deferred，没有新的C扫描、None-as-absence或legacy迁移。late同key原control writer与queued receipt的互斥设计另审。此候选不证明整个BG/F3、物理停止、Count2/native或发布；测试与准确SHA由独立工件记录。


### BG G0 fresh-only 接合（仓外未发布）

本次actual HTTP亲自创建的fresh输入，在正常BG尚未发布core/reference时，沿同input T、原current claim/task/thread完整raw与dedupe M严格canonical缺席排完整prepared。原control在同ordinary-input完整合同及原角色域内持同input T跨queued检查至nonblocking append_once末提交，关闭queue后迟到同key追加。Count0/无ordinary ID零新增input IO；raw漂移、未知/旧pending继续deferred。准确普通测试/前后SHA见独立工件，不代表旧行恢复、native或整体F3闭环。


### 同key queue与pending恢复08（仓外候选，待独立复核）

正count/message_id显式steer也取原纯公式input T，原ordinary receipt冲突/queued/已绑定不append；Count0/缺message_id不变。所有C fresh queue和prepare后created=False未绑定pending固定恢复共用同canonical去向核验，已有Store原M、未物化Store不创建owner/M。原idle反向顺序窗口与普通pending欠账由新合同覆盖，准确普通事实见08工件；旧rolling writer退出仍需原物理/代次证据，不据候选测试放行F3发布。

### D30A 原等待方纯负向退休（候选，尚未完整验收）

D29 非作者在真实已受理 input 与另一线程合法持 operation 锁时，确认原 wait 普通返回 cancelled 却留下 pending permission、并关闭唯一批准 callback。D30A 将纯 cancelled/unavailable、denied＋APPROVAL_TIMEOUT 与批准路径分离：只取原 permission transition→JSON 的 try 锁，完整核对原 scope/request；不取 operation、Root 或业务写门，也不授执行权。四种结果明确区分 no_input（同锁内已完成精确删除）、prior_decided（保原决定）、committed（原负向已落盘）、unconfirmed（未确认）。真实取消仍返回 cancelled，不能因为历史 approved 而继续工具。

带 input 的负向决定原子增加可选 decision_origin=waiter_retirement，operation_id/input_digest 与旧行不改。原 poll 仅对账同一事实：executing 可以完成负向处理；terminal_unknown 加纯退休事实仍为 unknown，不把历史副作用解释为已确认。旧用户决定、v1-v4 金样与普通 Count0 hook 保留。

permission/JSON 锁忙立即抛局部 ApprovalRetirementUnconfirmedError，持不可变原负向结果、scope/path/request/input refs 及同原对象出处；不含批准 callback、writer、Call ID、新事件、全局表或队列。finally 只关闭批准能力。裸 wait 的准确未结出口尚不代表原请求 Future 已接收责任；D30B 的 runtime/父子/宿主命令传播与原 Future 完成点接收仍待实施，D29 的整链 request_changes 不因 A 的定向通过撤销。未宣称重启耐久恢复、物理 W/native/Count2 或真实平台验收。

### D30B 原请求观察与 Future 核收（候选，未发行）

纯审批退休未确认沿原插件、宿主命令、主 Agent.run、子代理外层及原请求 Future 同对象上抛，普通同码 RuntimeError 不升级。Agent.run 仍先完成原模型 usage 结算，不能把该清理义务写成普通 failed 后丢失。原 Gateway handler 在词法有效区间只捕获原 Agent、路径、完整 claim、请求指纹、PID/Thread 与当前指针，Params 恢复后不重挂旧运行对象；该载体只能观察原未结责任，不能批准、签发 writer 或补造执行来源。

同原 T 末写保持 gateway_execution_outcome.v1 的 unknown/operation_entered=null，附加 approval_retirement={permission_id,negative_digest} 白名单诊断。C/W 保原真实 source、P3/P5 与生命周期末门。原 Count0 executor 和 WorkerRequestPump 只在本实例保留真实 submit Future/claim，每轮对原负向退休尝试一次；准确原 canonical 已接收同 claim/指纹/负向摘要且退休真完成，才删除 Future。permission/JSON 仍忙不阻塞独立控制、不重投 input、工具或模型。原异常若同时持有真实 common/Bounded/心跳/runner 物理未知，优先保留原设施诊断和 Future；许可退休成功不能证明线程退出。

本片的真实 Agent.run 证据仍显示 attempt running、活 PID exec 资源锁保留；原请求 processing/unknown 及会话 claim/P3 也未被强行释放。Future 可回收不等于后续同 thread 已恢复，更不代表“群卡死已彻底解决”。原 recovery 的 stale fail/requeue 与未知观察兼容、原 run 安全 failed/cancelled 与资源释放仍待后续独立生命周期裁决；不得以 TTL、缺行、普通 cancelled、清锁或改断言替代。没有新增持久事件、队列、全局 registry、审批状态 schema 或模型调用；完整 Count2/native/平台验收仍未覆盖。

### D32 审批清理债务与实际业务生命周期（候选，未发布）

D31 非作者复核否决了 D30B“processing/unknown 已接收就能去 Future”的完成口径。D32 只在真实 ToolExecutor ask 消费点确认当前调用未进入 handler，原等待 callback 已关闭，才在本次真实 Agent 参数栈按原失败／取消入口结算；主 Agent 的负向取消沿 cancelled，child 维持原 FAILED 与运行账一致。原异常仍作为清理债务保留，模型／工具不重投。普通同码、未经过真实消费者的裸 wait、跨 run 错误以及实际物理未结都不能借此关闭业务。

原 request_worker 的词法观察覆盖实际 source 与原 finish 区间：handler 返回原失败／取消响应，原 finish 完成 canonical、会话 claim 后，严格读回完整 claim/FP、实际响应、准确 run/current attempt 终态、ended、任务运行归属与原 exec 锁释放，才记录内存核收槽。原公开响应不携异常对象，Future 不放行 P3。旧许可清理每轮只 try 一次；后来同 run 的更高代执行已合法开始时，必须保持旧 attempt 不可变且新锁准确属于新 current 代次，清旧债务不得触碰新锁。读取错误、旧锁残留或错代均不签收。

Count0 原 HTTP→Dispatcher→Agent.run 同 thread 后继和 C prepared→P3/P5→W 原 Future 均用临时数据、Echo／假模型环验证；W 的 P3 只经原 C 读取精确终态后释放，再处理同 thread 新请求。原 assistant 工具轮归档及后继 provider messages/IR 只读核验工具配对，不由开发者补结果。实际 common／Call／heartbeat／runner 未知优先；外层异常链只定位原 native 债务并保原 Future，不能借 wrapper 结算或释放。裸 wait 与手工 Params 的旧测试继续保未结，不再把清理成功写成业务完成。

本机实际 child／孙子仅结束自身准确运行，孙子的终态不得替仍在运行的父级结算。HostCommand 复用原资源退出后的 no-tool-operation CAS，合法审批／取消与原未启动回归保留；本片未伪造 Host 的 Agent/active scope，不把无真实 publisher 的跨 run native 运输测试算作 Host 正向审批闭环。原外层或物理未知及无核收源的清理仍可能需要后续正式恢复；本片未改 recovery、未做物理 W/native/Count2、真实 IM 或模型验收，没有新增状态库、队列、常驻线程、配置或权限。

### 2026-10-17 D33 原审批清理债务的收尾异常运输（独立候选，未集成／未部署）

原审批等待方已返回负向事实且关掉批准回调后，业务生命周期正常失败／取消与 permission 清理债务仍分别核收。真实 handler 接收的同一 native 债务保存在原请求词法观察中；finish 和严格 canonical 读回在该原异常的活 except 区间执行，收尾故障自然保留 Python context，实际 outer 对象、类型及已有 cause 均不改写。handler 的 finally／审计等接收后窗口也只沿仍活的原观察保同一债务，不能新签来源、执行或终态。

Dispatcher 和 unhandled terminalizer 对原 native 异常链只做保债防御，不能将 outer IO 故障吞成普通失败。原 Future 的清理仍只 try 原负向决定；即使 permission 已退休，缺准确 canonical／完整 claim／旧 attempt 终态核收或仍有实际物理未知，也不得删除 Future、释放 P3 或重放旧业务。已提交 canonical 但 projection 失败的责任继续由原 Future 保留，本片不新增 projection repair／recovery 接口。正常 Count0／W 的核收与后继消息、owner／actor／F4 确认和原 Count0 普通错误路径不变。

验证记录见本轮仓外 D33 HANDOFF：保留 D32 600 及 Astra39 四条同字节原红；新增实际 HTTP／W 收尾故障、cause 保留与 physical/common outer 对照。普通 focused 不能代替完整 F3／Count2／native／平台验收。

## 正Count原角色关闭范围候选（127，待复核）

沿原generation唯一历史路径显式v2保存完整原C/W关闭范围，先原producer完整collector/W waitstatus/native close，再历史raw CAS/读回，最后原C marker raw CAS。新C保原角色/旧责任完整绑定，非空P1仍fresh P2；旧v1/旧93不追补，Count0/B4拒绝不变。两份新增运行测试支持同包pyc，真实native/同源stop后再起仍由root串行后置。合同见[生命周期关闭](../../design/GATEWAY_ROLE_LIFECYCLE_CLOSURE.md)。


## 2026-10-18 首次远端控制owner物化（487仓外候选）

cold/ready正Count普通远端HTTP控制统一使用原固定HTTP producer；ready保存并末核同一Agent、home与控制面。首次raw CAS确认为缺失且可发表dispatch后，在原controller owner门/lease/Root内复用native规范owner初始化，再发表原回执，W只读资源合同不变。全部既存状态、GET、重放与拒目标不补建；Count0、本机、管理/model、私卡和legacy非HTTP入口保持。离线回归仅fake HTTP工作片/鉴权，无真实服务或模型；原486失败保留，待独审、根集成及同源真实验收，不能签发行。

## 2026-10-18 管理员 Full Access 普通 MCP 候选

原工具审批与owner权限读口接线保留单一owner事实；当次effective墙、access/path和主代理范围共同确认后，只免普通MCP逐次always。已做离线真实registry/代理回归，尚待非作者与根组合。旧pending、父能力申请与线上日志拒绝不在该完成范围，见[权限合同](../../design/OWNER_HOME_PERMISSION_REVIEW.md#2026-10-18-管理员-full-access-的普通-mcp-确认修复候选)。


### 委派主sender单发话489（本地候选）

真实host派工后主session仅model final受理；后台/child内部汇总由原SessionTask终态guidance+同key wake回主sender自身模型最终通知，主忙只沿同key原ACK/consumed判据，不抢claim。原claimed scope下终态欠账只补元数据，失败保原wake；原SendMessage目录和末门收紧origin，普通scheduler canonical run不因旧work标记被静默。未启动真实服务/模型，边界和配方见IM_TASK_EXECUTION_POLICY与489工件。

## 2026-10-18 会话审批缓存单点候选

同canonical child/currentattempt的approved_session不随展示sink重建丢失；复用原Agent级有界缓存并核完整权限scope，不加期限或新队列。旧attempt及强制插件门不复用；main无当前typed Params或无原后台control/writer绑定时不缓存，原claim JSON只能核对。独审旧缺参红保留，修正版待非作者与根组合。见[权限合同](../../design/OWNER_HOME_PERMISSION_REVIEW.md#2026-10-18-会话批准跨展示-sink-复用候选)。


## 2026-10-18 已采纳模型过程正文提交（515 P2，本地候选）

原 `BufferedChunkStreamWriter` 增加同次已验响应提交，修复 text+tool_use 已生成却仅私藏候选的问题，流式/非流式共用；调用来源、终态全文、逐 message phase 由原 response 运输，显示失败不重试工具或采样。公开过程和终答复用原事件/净化，terminal 更正同候选段；敏感上下文跨消息时保守整段净化并标记投影降级，原 native 不改。`request_history` 在原空公开回复错误前保存 canonical partial 与已提交过程，仍抛 `USER_REPLY_UNAVAILABLE`。原 final_only、IM 档位、取消、预算及主 sender 单发话合同保持。离线用例见新增 `test_committed_model_messages.py` 和 `test_assistant_message_phases.py`，真实组合验收待根执行。

输入失效上限补充：原上限分支保留原失效计数和待输入记录，清空旧公开text/工具调用并以既有failed/error收口，原blocks仍可审计但不能复活。空公开回复已确定抛原USER_REPLY_UNAVAILABLE时，partial carrier显式携host error使原空终态追加门可保存；provider completed/stop和native原文不改，不生成替代回复。新测试 `test_pending_input_public_boundary.py` 已在准确pre-P2源码红、候选绿；诊断旧测试改用真实GatewayAskRunContext/会话库，原精确诊断断言全保留并增加partial断言。


### 515 P2 REV02：前台第二窗口保活动候选

前台typed assistant_final与本地TUI同规，仅以原assistant_delta的active-only replace_text更新完整候选，等待原canonical final唯一freeze。真实writer→共享显示→observer→canonical合成反例先证提前stable红，修复不加stable更正例外，不改普通后台/child或IM发言策略。


### 554 REV03：正文只沿完整已采纳响应提交

完整前缀batch脱敏不构成prefix-safe承诺：JSON闭引号、URL userinfo的@、多行私钥END和known-key最短长度到达前可能暂未识别。Gateway writer保留write_model方法消费未提交raw，避免callback退回宿主write后泄露，但不缓存或发布raw。原raw delta/draft/工具边界flush链与缓存删除，审批、Compact、错误或取消close都不会把raw变成公开正文。

原sealed-call工具边界commit及时显示模型过程说明，原terminal commit/summary正常交付最终回复；IM首段/stream多段、final_only、call幂等、数字model_metrics、工具状态和原等待心跳保持。原私有native与chunk原档不改，公开/progress、IM渲染、CLI共用chunk分派和同会话前台投影都不再公开退休model_delta/model_draft。未知future kind沿原语义，不把kind当作已确认来源。

未添加词法regex、模型请求、线程或状态账。通用batch对终态仍未闭合凭据的识别是独立原合同问题，本片不声称seal可净化任意无效结构。新增test_committed_stream_public_boundary.py使用真实SimpleAgent+fake backend→真实writer→原/progress reader→IM render和rich事件，核每次调用及时提交、流/非流、各档位/短ack、失败/取消close与旧raw重放；不代表真实渠道已验收。


## 2026-10-19 新owner首次 /ask slash 复用C物化（585候选）

Feishu普通控制实际从`/ask`进入，原分支绕过`/control`已有的C先物化owner路径，导致W既有资源检查失败。合法正count普通远端slash现接回同一个原HTTP source、controller/lease/Root及receipt CAS，C先规范初始化该owner，再把原prepared交W。不在无source转发叶或W增加mkdir，不借管理员，不改变Claim/typed身份、业务工具权限和失败unknown责任。Count0/model/C管理/主owner和非法输入的专用边界保留；既存回执及目标拒绝不补物化。候选完整消费者及原红记录在585工件，实际新群/full/两OS新包另验。

根显式批准缺ID响应优先级统一：合法控制文本缺稳定message_id时，冷/ready /ask与/control均为400 CONTROL_OPERATION_ID_REQUIRED；G1拒绝仍优先，不创建owner或dispatch。只迁移原cold /ask case4的该预期并增强control_operations全部字节不变，原503差异失败留档。

## 2026-10-19 /ask 控制复用全部原C领域（588候选）

585普通远端首次owner链已接回，但model/agents/memory专用控制仍在/ask冷态waiting。588只抽取原handle_control合法解析后的分派，让/ask沿自己原goal/prompt进入相同C模型元数据、冷规则/记忆管理和普通远端运输；ready管理仍沿原活ingress。model_metadata_supported按真实/ask路径读原goal优先prompt，仅原view/select/set_default可用，client-only/vector不扩大。原G1、source/work/lease/Root、原owner和T/CAS不变，不重读正文或改handler，不增权限/配置/状态。

原6真实HTTP对照在585为3P3F（/ask全部503），新候选6P。585自增special冷503预期在588明确迁移；非法语法、Count0及原585普通远端/身份400仍保。新普通节点与完整受影响闭包、原失败和前后SHA由588工件冻结，真实飞书及最终发行仍待根同源验收。

## 2026-10-19 PID发现按原出生来源读取（候选）

`daemon_control.get_running_pid_report`复用原`daemon_metadata._process_start_observation(pid, recorded_start)`，先选同来源，再沿既有`heartbeat.start_time_relation`区分same/different/unverifiable；仅text/text的different追加双方canonical kernel或原PS格式可解析证明，number沿原唯一`_start_fingerprint`正规化，不另复制数值规则。Darwin正count的kernel冒号指纹不能和PS日期、heartbeat点号互换。仅确证同来源different或POSIX ESRCH可清旧PID；已确认活但缺/不可读birth保留原发现PID，Win原OpenProcess兼容保持，不把发现投影当同代stop/identity许可。

显式foreign host及POSIX权限/IO等未知保留原记录，report返回None及固定`GATEWAY_PID_IDENTITY_UNVERIFIABLE`；原`get_running_pid`只对该新增结构码拒绝启动，避免caller将未知当空槽。旧bad JSON/read_error返回与强stop/身份门不改。start继承原exist_ok目录准备，但三启动caller在此拒绝后不spawn、不write_pid、不产生业务效果；不声明start零mkdir。

本片只修共享PID消费者，不手补pid、不改readiness/UI/状态/配置/模型或控制协议。离线76新普通节点覆盖真实写者到readiness、原平台/未知/复用及启动边界，并验证text同格式证明和原number kind不同处理；实际服务、整源、双平台包与发行须根重绑新commit另验，662原失败不改绿。


### 凭据保存查询合同收紧（2026-10-19）

原凭据工具明确按ref查status、按真实URL查find；find携带ref由原schema及execute共同拒绝，不自动重写或猜URL。输入等待只补发卡/提交与不透明引用的通用表达指导，原ACK指导和状态/恢复/权限不变。隔离合同验证与真实源验收分开，真实卡提交后的查询表达须根用新源码复验；不预签租户或发行通过。详见[凭据合同](../../design/IM_CREDENTIAL_COLLECTION.md#2026-10-19-准确引用状态与站点发现分责源码修复真实复验另记)。


### 原DB输入期限接入MP（2026-10-19，源码候选）

C原backgroundThread显式只读发现canonical RuntimeDB到期行，经原P3/P5交owner W，不需预先存在文件Wake。W与Count0共用单行对账，整行claim保护实际效果和complete/release；重排claimed回pending、旧lease失权。输入静默取消只收已结束且精确绑定的执行账，原TaskLink、父兄弟及UNKNOWN保持。无新增模型/线程/队列，真实新源验收与最终发行另记。


### 2026-10-19 后台输入显式执行代次候选

后台main的scope沿原claim发布与真实Params/control保存准确attempt，cold审批仍可只读显式claim+DB；缓存按实际typed callback区分来源。输入退休用已冻结attempt反查真实run，审批任务编号保持原语义；最终原current/tree/UNKNOWN/锁/CAS与TaskLink边界不减。该片不修改curator来源、P1/P2、停止或迁移合同，不解释675 curator unknown。新旧原fake回归及源码真实复验分开，675第三卡失败保留。详见[输入合同](../../design/IM_CREDENTIAL_COLLECTION.md#2026-10-19-后台主片准确attempt与输入退休候选)。


### 异常退出W的严格P6收口候选

仅原角色生产门区分真实非零waitstatus与正常终止心跳，保heartbeat raw和所有原关闭/UNKNOWN门。1.4 s01原故障未自愈及drain失败保留，候选不称现场唯一首因；W健康与整代supervisor恢复另片。详见[角色生命周期](../../design/GATEWAY_ROLE_LIFECYCLE_CLOSURE.md#已确认异常退出w的p6角色结束候选真实整代恢复待验)。


### 2026-10-20 I01/I02：服务环境及监护角色健康（实现候选，待实机）

服务文件与监护拉起的Gateway显式运输原解析的绝对`MY_AGENT_CONFIG`和`MY_AGENT_HOME`；systemd的参数/环境/工作目录转义及launchd XML转义保原值。渲染不建home，坏配置不回落另一默认配置；安装渲染与cwd共用同一次解析。

`GatewayPaths.supervisor_pid/supervisor_state`是监护者独立位置；监护者不再覆盖`gateway.pid/gateway_state.json`。健康只读核原`my-agent-gateway`角色、PID/出生身份、同代state/heartbeat的pid与started_at、原ready及活dispatcher；Count0与MP C共用。新鲜心跳或监护者活着不足以ready。旧数字监护PID仍保守阻止重复启动，但展示身份未确认；本平台/旧记录无法核birth时也不伪签同代。状态读取不清PID，已有活/未知资料不视空槽。

重启保原次数/冷却预算；原Gateway停止失败不得spawn。共同targeted stop writer仅在显式expected_identity时持原PID锁核同record/role/真实birth，再写原停止协议；普通调用默认语义不变，TERM前再核原代次。原120秒启动预算超时不返回Popen.pid冒成功。监护者自身singleton锁/重试预算、whole-generation故障恢复、RSS限制与实机自愈不属于本片；无服务/真实业务通过声明。


### 2026-10-20 WorkingDirectory字段窄修

I01初稿在1.18原生systemd255被拒为非绝对路径：WorkingDirectory不对外加JSON引号执行unquote。该字段使用原绝对路径文本，仅将`%`编码为`%%`并拒绝CR/LF/NUL；内部空格、引号和反斜线直接保留。原ExecStart/Environment转义与所有其它unit行保持逐字节。假夹具原错误去引号与1条引号assert准确迁移，新增两路径/三注入普通回归；真实renderer的原生verify和属性roundtrip另留独立证据，不等于服务实际通过。

依据：[systemd.exec工作目录](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#WorkingDirectory=)、[systemd.syntax仅对允许字段应用quoting](https://www.freedesktop.org/software/systemd/man/latest/systemd.syntax.html)、[v255原生解析器](https://github.com/systemd/systemd/blob/v255/src/core/load-fragment.c)。原JSON编码器仍用于原允许去引号的参数/环境，不通过改坏ExecStart或Environment来绕过本缺陷。

## 2026-10-20 后台执行片停止（候选，待独审/真实验收）

Count0原bg-owner通过准确claim中断并有界等待原finally及wallworker物理退出；cleanup同时核future/claim/attempt/操作/锁和原模型drain，未结不再只凭循环退出签true。无新执行状态或任务取消，未来输入/TaskLink/独立collector保持。676原失败不回填。详见[后台片停机合同](../../design/GATEWAY_BACKGROUND_SLICE_SHUTDOWN.md)。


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


## 单进程来源读取尺寸整理（2026-10-20）

`standalone_sources._worker_sources`只将既有设施目录分支提取到`_require_empty_worker_directory`，降低嵌套以符合严格尺寸门；完整codec、generation文件名绑定、空目录允许和旧MP/未知责任拒绝语义不变，不添加迁移或执行权限。原`test_gateway_standalone_sources.py`定向回归通过；此处是结构整理，不替代真实迁移验收。


## 2026-10-20 正count终态保留原生命周期身份（600候选）

`_record_gateway_service_termination` 在 Count0 与正 N 两种拓扑都从本次原 `GatewayRunContext` 写入 `process_identity`、`started_at`，覆盖 details 中同名值；Count0 仍显式 `worker_count=0`，正 N 仍由原 lease publisher 写同代次和数量。无 context 的原调用不变，不从旧 state/P4 推断身份，不修改 schema、权限或关闭门。

1.4 source-s02 一次 W0 故障后，原完整 P6 已关闭且旧 S/C/W 全死，但监护冷启动因终态 state 缺 identity 拒绝，整代恢复仍为失败。组件准确复现 writer→P6→cold capture 的拒绝；本候选只修写者，不放宽完整 P4/P6、全责任来源或 UNKNOWN。真实恢复须根合入准确新源后在新 case 唯一故障验收，不能回填旧失败，也不宣称模型、图片或发行通过。


## 2026-10-20 W末心跳的关闭阶段与退出原因（600候选）

`run_worker` 只在原正常体首次 `pump.close()`、原 finally 再次 pump/control 关闭、native client 关闭和信号恢复全部成功后，发表 `loop_health=stopped` 并返回0；`reason` 保留原 `not_ready`/`drained`/`stopped` 等运行退出原因。原两次 close 不去重，不吞 finally 异常；启动早拒仍原 return2。末心跳是本 W 设施生命周期事实，不是完整 P6、native 整树、责任排空或物理死亡证明。

P6 仍要求原精确内核退出与完整全域证据，正常0不得把 not_ready/drained 当 stopped 别名；pump/native 任意关闭失败不得发布 stopped。C终态发布时间、http_port、超时、P4/P6 reader及 UNKNOWN 均不改。本片不混原 cleanup 失败诊断字段，C-only 内部首拒未保存仍是已知诊断缺口。

1.4 S03 唯一故障的旧代完整关闭、新代51.23秒ready是实证；最终新代正常stop的 closure=null/drain_incomplete 与全部物理消失并存，仍整体验收失败。末W0 not_ready与原零返回路径机制可复现，但内部首拒未保存，不把组件结果补签 S03 或称唯一现场原因已证。下一次先准确新源/新case单纯正常stop，全closure通过后才另作唯一故障。


## 2026-10-20 最终源码守卫的目录与错误合同补齐

最终源码守卫发现常数目录未随模块提取同步、已删除的 `_DAILY_FINALIZE_HOUR` 仍在待整改清单，以及后台关闭等待常数缺相邻中文说明。沿原生成器重建 `constants_catalog.json`，只删除已不存在的白名单项并补说明；数值、超时和扫描规则不变，不扩大白名单。

单进程生命周期、来源未确认、逆迁移不支持和迁移拒绝四个原固定错误码补入唯一 `ERROR_CONTRACTS`，按状态阻塞、不可自动重试呈现；恢复建议指向原锁、来源、结构化 reason/action/ref，不能据分类补身份、删锁或重放业务。原失败 XML 保留，修复后重跑原守卫与相关错误合同。执行、权限、P4/P6 和迁移准入不改。


## 2026-10-20 监护Agent装配分层修复（仓外候选，待主线整合）

原生产导入边界检查在 `gateway_parts/supervisor.py` 检出三处 runtime→CLI 反向依赖。现在只有 `cli/supervisor.py` 沿原 `make_agent` 解析实际 Agent；`GatewaySupervisor`/`run_supervisor` 必须显式接收同 Agent 和相符配置路径，延迟路径读取只投影这个对象。监护选项不再携带第二工作区解析字段；`is_supervisor_running`/`stop_supervisor` 只消费 CLI 同 Agent 的 `GatewayPaths`，不重建 Agent、不接 factory/callback。

原 Count0/正 N、当前 YAML/home 预核、角色身份、P4/P6、准确 Popen 回收、换代拒停、重启预算和停止门保持。缺失 Agent 或配置路径冲突拒绝；组件 metadata 夹具显式装配，产品唯一 CLI 仍使用真实 Agent。未新增边界豁免或导入 facade；原 S04 全仓的三项 findings 保留，候选定向绿不回填旧源，也不代表服务、全仓、双平台包或发行通过。


## 2026-10-20 必需通知热身份接线候选

S05 原通知义务在宿主工作轮退出后重建基础参数，原凭据 freshness 正确拒绝无活 attempt，导致未表达即 suppressed。现在首次 freeze、freshness、零工具表达与最终外送沿原 claim 开启一次通知轮并共享其活身份；未 sent 冻结重投仅新建通知阶段，已 sent 仅 canonical 收尾。普通工作/关闭配置不新增阶段，已有正文和缓存不新增模型或认证请求；scheduler 工作失败和 TaskLink abandoned 保留。

Count0 与 C/W 使用同一通知入口，MP 保留原 previous/T/fence，四 actual 责任原对象穿透，不用 finish 代替账/native 结清。旧 S05 红保留，本片只窄合同/fake 验证，实际功能由根新源码复验，随后最终统一验收与打包。


## 2026-10-20 监护公开首启缺目录修复候选

原S06 fresh native supervisor-start在gateway.log.open前缺规范父目录，FileNotFound真实失败保留。公开入口现在在make_agent/监护身份预核后、原spawn前沿原可信service路径的文件系统锚点复用私有no-follow目录准备，兼容原gateway_workspace及外置workspace；不手补实际fixture。新11纯fake公开CLI节点与原层次绑定回归不替代真实native重验，也不授P4/P6或发行通过。

本入口在原配置/身份预核之后、目录准备之前拒绝service路径的`..`组件，提示使用无上级跳转的规范绝对服务目录；不静默resolve或改common normalize。filesystem anchor仅为原可信配置路径的no-follow准备起点，不认证owner、不新增路径权限；普通绝对override保留，链接拒绝，不修改其它启动入口。

## 2026-10-20 已发表目录名称暂态冲突

generation 的 published-source reader 对准确 typed 名称集冲突最多整次三读；首目录链及已见设施身份跨轮固定，硬错、默认 P6 和旧完整 raw/expected 门不变。原 681 失败仍保留，具体 namespace/写者未知；本修复不清既有隔离，也不代表新源实际排空通过。详见角色生命周期合同。


## 2026-10-20 首次 native 明确拒绝终态（仓外候选）

原 pre-pin typed NACK 仅证明本 RPC；新增原 first/fullclaim/registry/P1/pin/P3/C/W 来源核验后，才沿原锁内 FAILED/P3 与 T 外固定展示写叶收口。原 gate locator 必须反查原 Root/tuple/lease，首引用不可覆盖；W 只核本词法 materialize 的同 client/seq/token/canonical，不改 `_reap` 或输入权限。无 Store 始终保原 settlement_pending，不把 prepared receipt 当欠账或签 P6。仅支持新 claim，不覆盖旧 681 epoch5、未准入 pending 或实际未知。详见[角色生命周期合同](../../design/GATEWAY_ROLE_LIFECYCLE_CLOSURE.md)。组件结果待独立复核，真实服务由根新源另验，旧失败不补签。


## 2026-10-20 首拒pin来源后继（待独立复核）

首拒的no-pin前提改为原lease完整对象集，而非当前W issuer子集。仅同原source引用、当前C/lease/launch/Popen及固定W scope证明的其它owner pin可保留；同owner、C-short/旧facade/未知来源一律拒，不按标签授信、不清pin或增加registry。原first/fullclaim、FAILED/P3/输入pending和W词法核收不改；原50义务保留再追加6新节点，后继必要8P不冒称99重跑或实际通过。旧独审1F和测试装配中断均保留，最终准确组合由根另验。


### 2026-10-20 已发表责任在首读前离名（候选）

仅generation显式快照将reader返回None记到末次完整names/chain/facilities核验；缺名确实离开才沿原同FD/固定链最多三轮整读。同名仍列、reader自身异常及其它硬错误保持拒绝，默认P6和旧expected完整raw门不变。原终态writer受控红例及10新/20旧节点另存仓外，683原现场未清隔离或补封，真实后继由根另验。见[角色生命周期](../../design/GATEWAY_ROLE_LIFECYCLE_CLOSURE.md)。

## 2026-10-20 MP后台命令完成Wake漏接候选

683实际暴露原ProcessSession已自然退出、completion_target已登记却notice空。候选在原C只读发现/P3/P5/owner消费者链补单会话来源，复用原完成Wake与notice去重；C不进业务，不新timer/queue，Count0/config默认不变。终态与目标/完整revision在短T之后原process事务中末核；本地发表/回执失败保原pending责任，actual未知不吞。先最小组件红绿与独审，再由根新源真实TUI验证自主回读；旧失败保留。

### MP完成通知receipt安装后继

原Store的CommitPending仅证明redo已发表，不能把其底层四actual/硬路径权限拒绝概括为普通pending。MP消费叶仅按原typed cause保原对象，原Store/Count0不动；普通本地I/O原pending运输和P3/Wake去重保持。原两独审红与原冻结保留，后继组件不代实际683通过。

## 2026-10-23 请求提示版本指纹去重与上下文计量来源透传

`gateway_parts/request_prompt.py` 对未变化的会话与任务修订注入输出单行引用；`gateway_parts/stream_events.py` 复用 `public_context_usage` 向 TUI 与网关流事件透传 `raw_estimated_tokens`、`calibrated_tokens`、`measurement_kind`、`counter_id`、`count_scope`。`gateway_parts/stream_writer.py` 与 `stream_events.py` 对 `thinking_delta` 实施跨块敏感前缀保留（`final=False`）与并发写序排队，`gateway_parts/request_worker.py` 在 `_PENDING_SCAN_CACHE` 命中时再次核对伴随 `.lock` 常规文件身份防并发替换。

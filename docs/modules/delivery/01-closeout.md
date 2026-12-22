## 后台结果交接的宿主身份边界（2026-10-20）

`agent.run`的任意业务结果不承担权限，也不能强制追加属性。后台执行器在原control关闭发布后读取真实绑定，经原返回RunParams与完成回调送到runtime局部身份副本，再显式交给具名结果收集器；未发布绑定不使用输入run/task/attempt。只有最后正常非溢出尝试交接，异常、取消和中间Compact不交接；详见[通道投递设计](../../design/CHANNEL_DELIVERY_DESIGN.md)。共同回复槽仍复读完整canonical操作与原owner/actor/source/attempt，缺身份不能认领。

# Task Completion and Goal Closeout

本文描述当前主代理任务完成边界。旧的 `delivery_closeout`、目录扫描验收器和
`submit_for_acceptance` 已退出生产主链。

## 普通任务

- 普通任务与 会话运行时 一样：模型读取当前对话、工具结果、测试结果和任务进度，自行判断是否已经完成，
  然后用自然语言给出最终回复并结束当前回合。
- runtime 不扫描 `output/` 推断完成，不要求产出文件，不生成机器完成 marker，也不在模型最终回复后
  再运行一套独立验收器。
- 没有文件产物的分析、问答和建议任务可以正常结束；需要修改文件的任务由模型根据用户要求和真实工具
  结果完成工作并报告验证事实。
- `task_progress` 是模型管理多步骤工作的辅助账本，不是完成硬门。未完成事项会继续提供给模型判断；
  runtime 不因清单状态重写或拒绝模型最终回复。
- 子代理结果、产物引用和工具错误是结构化运行事实，供主代理判断与汇总；它们不自动把普通任务判成
  完成或失败。
- 当前请求的操作核验保留实际成功、失败和未定结果；较早失败而后续成功可以仍记为 `partial`，
  不据此追加通用的最终回复重审。模型可在原工具循环中自行修复，历史失败不会被后续成功抹去。
- 原 `artifact_integrity` 回执中的明确 blocker 尚未解决时，无工具回复接缝最多提供一次有界续轮；
  同目标的后续有效产物事实可以清除该问题。它不读取普通 stdout 或最终正文来判定任务质量，
  也不把报告失真、故事语义、未完成 Todo 或任意失败操作升级为新的硬门。
- 所有外部通道只投递净化后的模型正文。内部工具协议、运行信号和宿主绝对路径不能进入用户回复；
  外部路径脱敏发生在通道出口，内部 transcript 仍保留后续工作所需的真实路径。

## 后台能力事件中的最终回复

能力申请或授权唤醒的是一个正常后台工作片。工作片开始于 `subagent_capability_request_open` 或
`subagent_capability_granted`，不代表结束时仍在处理权限：父级可能已吸收孩子结果并自行完成整合。
`conversation/runtime.py::_background_delivery_decision` 在模型返回后读取同一 `ConversationTaskLink`；
其当前状态为 `completed` 时，模型原回复沿既有交付链发送并进入公开历史。仍未完成的能力事件继续静默，
取消、停止和活跃 Goal 的原规则不变。空正文且无附件仍被交付层抑制；不生成替代文案、不补发历史片，
也不因原生历史已有 final 自动重跑任务。

孩子本轮结束后仍可保留 `BLOCKED` 等待权限或目标恢复；是否仍有执行器须读 exact attempt 与执行事实，
不能只凭该状态宣称孩子已完成或仍在运行。
父级自然完成、公开正文交付、AgentRun 终态和整棵 TaskRun 关闭分别读取各自原账本；本修复不修改
`runtime_db` 的整树关闭条件、不清除 UNKNOWN，也不扩大路径或工具权限。

参考边界：只窄读 Codex `578c1b22` 的 `codex-rs/core/src/tasks/mod.rs` 中结束事件携带
`last_agent_message` 的路径，以及 Hermes `0a62610f1` 的 `gateway/run.py` 最终响应取回与
`gateway/delivery_ledger.py` 的生成、尝试和送达分账。借鉴结束事实与交付事实分离；不移植它们的队列、
重投策略或状态存储，不声称完整审阅。验收覆盖当前状态矩阵、同片子状态变化、空载荷与重复提交；
真实同版 TUI 复验由发布主线执行，旧 TUI212 的准备失误与交付失败证据保留。

## 回合收口与运行账终态（2026-10-04，rco）

主代理尝试（agent_attempt）结束时非终态统一分族：不可续跑族（blocked / 协议违规 / 执行错误 /
超时 / UNKNOWN 等，共享 gate `should_continue_task` 判定 False）收口 `failed` 并写
`agent_run.completed`，run 终态后整棵 TaskRun 由原树终态 CAS 关闭（`settle_terminal_task_run`
的 run 闸自然放行）；可续跑族保留非终态等续跑——技术续跑族由 resume/Goal 驱动，等用户族
（`needs_user_input`/`approval_required`）由用户动作驱动，`runtime.db` 没有 waiting 类状态、
如实保持 `created`、不新造。子代理 runner 以失败族（BLOCKED/CHANNEL_ERROR/TIMEOUT）结束时
同口径收口 `failed`。终态收口不破坏续跑：`create_attempt` 对终态放行并重开已关闭 TaskRun。
历史悬挂记录（attempt 已终态、run 仍 `created`）的补收口列为后续项，本批不修数据。

## 后台通知快照与当前完成事实

调度 tick 选出的 wake 只是当时的队列快照。能力预扫可能同步续跑孩子，此时前台也可能已经接收并确认
旧信封。`conversation/runtime.py` 在预扫前后按原 `wakes.pending_one` 读回精确编号与 thread/task/reason；
缺失或已处理的信封不能再启动工作片。`background_claim.py` 取得原 claim 后再调用窄来源查询，封住领取
间隙的变化；仍先执行原停止、终态和恢复裁决。信封内容变化时释放本次 claim，由原队列重新选取，不能
把旧快照当成新的执行权；冻结交付仍只重投原模型回复，不再运行模型。

批次中任一成员已被消费时，不确认其余未采样成员；它们留在原队列等待重选。不新增通知状态副本、
定时器或文本去重，不因旧通知失效而确认另一个新 DONE 通知。已开始的能力工作片仍按上一节的当前
父任务状态交付，孩子保留 BLOCKED 不会吞掉父级已经完成的自然回复。

`subagent_runner_finished` 的 BLOCKED/FAILED 等状态属于原工作片历史。投递裁决读取同一 canonical 根
查询，并覆盖 `metadata.events` 中每个批次成员及 observation 后备的全部来源。当前仍有真实失败时允许
及时通知；源 run 已接续或完成时，旧失败不再绕过当前子树及未读生命周期邮箱的收口检查。当前状态
读取错误或来源缺失保持未知，不能回退用历史失败放行；仅已 completed 的父任务保留原读取错误下的
交付规则。控制命令、活跃 Goal、普通新消息和独立新事件的既有语义不变，历史结果不被改写。

参考仅窄读 Codex `578c1b22` 的 `tasks/mod.rs` 中按原 turn 身份释放后重查 pending 工作，以及 Hermes
`0a62610f1` 的 `gateway/run.py` 中结束后处理当前队列、核对原投递事实的局部。借鉴精确身份和当前事实，
不移植其队列或正文判据。验证使用真实隔离 wake store、claim 与 fake model：覆盖预扫内旧通知被确认、
当前 DONE 新通知保留、领取间隙变化、批次真实失败、未知状态、停止、冻结重投及能力片完成；真实 TUI
由发布主线复验，旧失败原账保留。

候选验证与交接：两个独立因果用例在旧代码上失败、修复后通过；后台 runtime、claim、conversation wake、
直属父生命周期、唤醒发布恢复和资源停止六文件组合304项通过。Ruff、文档同步、严格尺寸、diff、clean-package
均通过。资源停止夹具显式迁移新增来源查询，生产依赖不添加默认旁路。发布主线负责组合授权接续验证、
同包部署和新版原生TUI；与Compact／历史范围读取开发保持文件归属隔离，未完成真实验收前不关闭本步。

## `/goal` 持续目标

- `/goal` 是同一 conversation thread 上的持久目标 overlay，不是普通任务的前置条件。
- 旧未命名 `/goal <目标>` 同时只能有一个未结束目标；显式
  `/goal <时长> <名称> <任务>` 可在同一 thread 并存。每个命名目标有独立 `goal_id/task_id`
  和计时，状态为 `active`、`paused`、`blocked`、`usage_limited`、`budget_limited` 或 `complete`。
- 模型目标工具为 `get_goal`、`create_goal`、`update_goal`；当前普通会话还可用
  `stop_named_work` 精确停止命名 Audit/Goal。创建目标只能来自用户或系统的显式请求；
  token budget、name 和 duration 不能从普通任务文字中自动推断。
- `update_goal` 只允许模型写 `complete` 或 `blocked`。`blocked` 是模型在连续多轮确认同一阻塞且无法
  继续后作出的判断，不由关键词或目录扫描器推断。
- `active` 目标在当前回合至少执行过一次真实工具调用后，且没有排队用户消息时，才安排下一次去重续跑；
  零工具回合停止自动续跑，避免无效消耗。
- 每个续跑回合读取同一 thread history，并按精确 `task_id` 叠加紧凑 `task_progress`，沿结构化下一步继续；
  child 终态只更新与其精确 `run_id` 对应的进度项，不替模型判断根任务完成。
- 非缓存输入 token 与输出 token 计入目标预算；达到预算进入 `budget_limited`。提供方的结构化用量限制
  进入 `usage_limited`；回合错误进入 `blocked`。
- 目标完成后保留最终用量事实。旧单目标使用 `/goal clear`；命名目标使用
  `/goal <名称> clear`，只删除精确目标并停止其 task/子代理，不影响同 thread 的其他目标。
  `/goal edit` 仍只用于唯一的旧单目标。多个 Goal 并存时普通前台聊天不选择或注入任意一个，
  后台续跑通过精确 `thread_goal_id + task_id` 读取自己的目标。

## 仍然保留的安全边界

- 文件写入、压缩包、PDF、Office 文档等格式检查属于工具安全边界：坏候选不能覆盖已有好文件。
- artifact registry 记录路径、hash、owner、run/task 和可发送状态，供附件复用及权限检查；它不是普通
  任务完成判定器。
- 显式结构化 `delivery_contract` 只约束调用方明确提供的路径、格式和权限事实；默认 chat、CLI、Gateway
  不从用户自然语言自动生成合同，也不借合同恢复旧验收主链。
- 所有权限、取消、目标状态、owner、task 和 artifact 决策只读结构化字段；普通自然语言只交给模型理解。

## 2026-10-20 后台通知共用原回复槽（源码候选，待独审及实际复验）

解决问题：同一后台工作已用消息工具回原会话，普通或需用户处理的收尾仍可能再次发送。两个出口现共核原成功操作、执行信封、owner/home、执行及来源线程、发起人、渠道/目标与准确 request/run/task/attempt；失败、UNKNOWN、未执行、旧标志及其它目标不能占槽。原control关闭发布后固定末次工作身份，通知新轮不能覆盖它。审计事件继续要求原schema/资格与完整evidence_refs，正文不参与去重。

已发生外发沿原FrozenOwnerDelivery/external_sent只补canonical；追加前冻结原wake整封回执，补账异常保留原wake并释放原claim，异常及原有界退避/隔离记账保留。无新队列、权限账、模型参数或配置开关。此处仅源码候选；真实飞书复验、根集成、最终严格门及发行由根另验，不把切片focused写成整体通过。

## 监控通知的加急和通知机器人转告（2026-12-22）

工具里写在 `delivery` 中，保存时放在它旁边的 `delivery_extras`（job 和 run 各一份）。旧版本的 `delivery` 拒绝未知字段，会把
整个监控判坏；旁边的键它们忽略并原样保留，监控照常跑、照常通知原目标。没有这些设置的监控不带这个键。

| 字段 | 含义 |
|---|---|
| `urgent` | `["app","sms","phone"]` 的子集：本监控的结果通知加急。单聊打给收件人，群里只打给监控创建人 |
| `urgent_on_failure` | 默认 false。为 true 时，监控自己失败的首次提醒也按 `urgent` 加急；需要同时有 `urgent` |
| `notify.people` | 同一条通知另用通知机器人发给这些人。只保存 `union_id` 和称呼 |
| `notify.urgent` | 发给这些人的消息的加急方式 |

更新时没提到的设置不变，`[]`、`{"people":[]}` 表示取消。改成只留档时加急设置留着，改回通知后继续有效。

- **哪条响**：只有任务已完成的那条最终回复。静默轮次、过程回复、请用户处理的通知、失败排查这类宿主轮次、恢复、未确认、停滞裁决、
  修改、暂停人和“没通知到”的提醒从不响。`severity_routed` 跟随选中的目标。判断在第一次发送时做，随整封回复冻结。
- **转告**：发主通知之前先在 `attention.notices` 记一条 `people_notice`，主通知发完再由独立工位发送，不占本轮和下一轮。每人一个
  投递键（运行编号加人的摘要），失败按原提醒退避重试 9 次（约两小时）。每次发送前重新核对 `notify_access`。
- **账写不进去**：锁忙、配额、磁盘出错时主通知照发，欠的转告和加急结果随回复冻结在唤醒上（`monitor_owed`），由原有的冻结重投
  补写（退避 30 秒起、最长 15 分钟一次，24 小时为止），正文不再发、模型不再跑，换进程也继续。这期间本轮的投递记为 pending。
  还欠着转告的唤醒不会提前结掉：本轮按时限结清、原会话已不在、账本一时读不出，都先等转告入账。监控删掉后不再欠。脚本自己的消息没有重投，
  当场在消息末尾和脚本回执里写明谁没通知到。
- **积压**：一个监控最多排 16 条转告，再多就放弃最早的一条（正在发的除外）。同样的人因同样的原因连续没通知到时，第 1 轮马上告诉
  创建人，满 16、256 轮各说一次，恢复时说总数（`attention.people_missed`）。
- **结果**：`attention.notice_outcomes[run_id]` 保存最近 32 轮，收口时已有的部分随终态进历史，查询时以账上最新的为准。自己的加急
  没打出去，每轮在原提醒渠道告诉创建人一次；这类提醒从不加急。
- **脚本**：`script-output.v1` 的一条 `delivery_intents` 可以带 `urgent` 和 `notify`（`people` 写监控名单里的称呼，不写就是全部）。
  名单外的人不查、不联系，记为没有通知并告诉创建人。旧版本的脚本协议拒绝这两个字段，用了它们的脚本退回旧版本后会以
  `SCRIPT_INVALID_JSON` 失败。

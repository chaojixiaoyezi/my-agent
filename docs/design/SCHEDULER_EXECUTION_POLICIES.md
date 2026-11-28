# 定时任务执行、模型与预检合同

2026-10-13 实施切片：复合监控增加 monitor_schema=scheduler_monitor.v1 和原 job.rules；规则独立调度、冻结 rule_id/use_llm/tool/delivery，统计在原 mark_run_running 首次开工计数，confirmed JSON 结果供依赖条件使用，不解析模型正文。整体 none 覆盖规则 origin；local/none 仍有内部结果。NO 沿原执行器和交付 outbox。/schedule 只显示本人监控并沿原 CAS 修改；跨入口控制和重启实际验收尚未完成。

## 2026-10-13 通知策略修复（实施中）

原 create 写死 `delivery.mode=origin`、update 不接受通知字段的问题已在隔离原 Store/模型/运输链复现并接线：模型工具支持 create/update `delivery={mode:origin|local|none}`，纯巡检新 IM 默认 local，明确提醒/告警/报表须声明 origin。默认来自 `scheduler_im_default_delivery_mode`，旧 job 缺字段和底层已发布创建 API 保留 origin；更新只影响以后预留 run，正在跑的 run 固定原策略。来源 thread、原 owner 与冻结绑定不因静默变化，不通过改来源绕外发。

local/none 不逐轮发送 IM 回执，结果保留原内部运行线程和原 run 历史，合法内部非空总结可正常完成；空供应商响应仍判失败，静默不冒充成功。投递状态 `local_only` 与执行终态分开。后台主代理目录补上 schedule 候选，原 owner/task/权限快照继续收紧，不给子代理额外越权。31 项通知/原 IM 隔离/后台投递组合通过，真实模型与 IM 和本期多规则监控仍待实施验收。

状态：原 L/T/IM 整合能力已进入 `.20261012.8` 发布基线；本页后半的紧凑查询、多规则监控、跨入口管理和重启恢复增补均为待实施设计。已有证据见 [整合记录](../tasks/L_T_IM_INTEGRATION_HANDOFF.md)，来源真实 TUI 验收见 [长任务报告](LONG_TASK_RUNTIME_REVIEW.md)。本合同扩展原 owner scheduler，不另建调度器、任务树、交付队列或模型配置源。

## 单一事实源与入口

- `scheduler/repository.py` 保存原 job/run、版本、claim epoch、开始时间和终态；`run_preparation.py` 在同一事务里冻结来源和预检观察。
- `scheduler/service.py` 仍负责 reserve → wake → claim → TaskLink；`scheduler/execution.py` 接入原 `background_claim.run_claimed`。
- `conversation/runtime.py` 只接执行开始、模型作用域、交付来源三处边界；原停止、输入领取、Compact 与 outbox 仍由各自模块负责。
- job 修改只影响以后预留的 run。已预留 run 的 prompt、执行策略、预检定义和 Skill 引用保持原快照；固定档案保存 ID，不复制凭据。

## 用户可配置字段

新增能力按 job 显式启用，不增加全局后台任务或默认模型请求。默认值来自 schema 对应的规范函数，旧 job 缺字段沿用原行为。

| 字段 | 默认值 | 语义 |
| --- | --- | --- |
| `execution.mode` | `followup` | 沿计划的执行会话；新 IM 计划默认已绑定独立后台，TUI 默认沿原会话 |
| `execution.mode=isolated` | 显式启用 | 每个 run 一个无通道绑定的独立上下文 |
| `execution.model_policy` | `inherit` | 初始与后续安全点继承来源会话的显式模型选择 |
| `execution.model_policy=fixed` | 显式启用 | 必须给出具体 `profile_id`，不接受可变 `default` 别名 |
| `policy.misfire` | `skip` | 超出原宽限期的错过周期跳过；`coalesce` 只补一次 |
| `policy.queue_timeout_seconds` | `0` | 预留后尚未实际开始的最长等待；0 关闭 |
| `policy.failure_pause_after` | `0` | 连续 failed/unknown 达阈值暂停未来周期；0 关闭 |
| `policy.failure_backoff_seconds` | `0` | 未来新 run 的指数退避基数；0 关闭，最长七天 |
| `precheck` | `null` | 关闭；对象显式指定只读工具及观察字段 |

`execution`、`policy` 是完整配置对象；提供对象中的缺省字段按表补齐。更新未提供的整个对象不变。`precheck=null` 明确关闭预检。

示例字段：

```json
{
  "execution": {"mode": "isolated", "model_policy": "inherit"},
  "policy": {"misfire": "coalesce", "queue_timeout_seconds": 900},
  "precheck": {"tool_name": "example_read_tool", "arguments": {}, "json_pointer": "/revision"}
}
```

工具名仅示意，产品没有内置 `example_read_tool`；实际必须是当前 owner 可用、按本次参数被原 ToolRuntimePolicy 判为 `read_only` 的工具。不能凭工具名字、自然语言或模型保证跳过权限判断。

## 执行与交付分离

独立上下文的线程 ID 由原 run ID 确定，重复物化沿同一 ThreadStore 记录，保留已存在的 Compact、模型和消息状态。创建线程不会复制来源历史或通道绑定。

独立指会话上下文独立，**不意味着文件系统隔离**。执行沿原会话 cwd、授权根和 owner 上界；有同目录写入需求时仍使用原资源与权限合同。

新 IM 计划先固定原布置者；显式 isolated 的 run 从原计划引用冻结同一来源，其他来源在 run 入队时冻结通道绑定，独立线程仅保存结构化来源引用。结果通过原路由与 outbox 投回创建会话；每次真正投递前确认冻结绑定仍指向原会话。来源重置、删除或绑定变化不会转投后来出现的会话。

投递失败保留冻结内容、回执和原 run。重试只发送该内容，不再调用模型或预检工具，也不重做业务操作。业务终态与投递状态分别展示。

子代理完成后的 waiting run 不能只凭 TaskLink completed 收口。仍有同任务存活或未知执行 claim、待处理生命周期 wake（含冻结投递）时保持 waiting。最终交付已确认后，先将该片的 response/delivery_status/delivery_reason 写回原 run，再确认原 wake，最后结束 run 并提交 checkpoint。重启对账读取同一组字段，不能把“孩子正在处理”的第一片回执当作最终结果；ended_at 使用实际收口时刻。

## 领取与开始时间

领取 scheduler claim 表示持有调度运行资格，尚不代表取得后台会话执行权。

真实顺序是：预留原 run → 原 wake → scheduler claim → 核对 TaskLink → 后台 claim 准入及中断登记 → `mark_run_running` → 可选预检 → 原模型工作片。

`started_at` 只在取得后台车道后首次写入。车道繁忙、准入未通过或开始前退出仍不产生开始事实。领取后再次校验原 claim/epoch，旧领取者不能确认新领取者的 wake。

队列期限冻结于预留时刻。未开始的 run 到期记 skipped 和 `SCHEDULER_QUEUE_EXPIRED`；已经执行、等待子任务或欠投递结果不按队列期限终止。期限不是模型总运行时长上限。

领取但未执行的进程死亡沿原身份恢复；已开始后死亡继续使用原 unknown/恢复合同，不能用“只是定时任务”作为重放副作用的依据。

## 模型来源

`inherit` 的选择权威是原会话。实际执行线程与选模来源线程分别记入原模型调用账；下一次安全请求边界复用 M1 刷新，不新建一套切换循环。

`fixed` 在每片开始解析指定档案，原会话后来的选择不改变它。固定的是档案引用，档案本身后续被修改时按最新有效定义解析；并非把所有采样参数永久封存。创建和修改计划时校验引用，执行时再次校验撤销、删除和权限变化。

固定档案的约束也适用于递归派工。假设计划固定使用 B，来源会话曾手动选择 A，`followup` 的子代理只有在候选设置明确允许 A 时才可以另选 A。`isolated` 把固定档案 ID 随原任务的宿主选模引用保存。重新加载子任务后，其后代仍可继承 B，另选档案仍须满足 owner 与线程谱系共同授予的候选范围。

档案不存在不自动切回默认或第三个模型。已开始的响应与工具仍按原请求依赖收尾；新请求采用时配置、backend、prompt、工具视图、上下文容量、历史与用量来源一起变化。

M2 中 `bound` 只证明宿主当前依赖，`last_request` 来自实际模型调用账。供应方未报告缓存数据时显示未知，不能把选模等同于服务端收到或缓存失效。

## 结构化预检和检查点

预检配置只包含 `tool_name`、`arguments`、可选 `json_pointer`。省略指针时比较完整工具输出；含时间、延迟等易变字段的结果应显式选择稳定字段。提供指针时输出必须可解析为 JSON。

`create/update` 可直接填写这个对象，例如 `{"tool_name":"read_file","arguments":{"path":"source.txt"}}`。`prompt` 描述检查有变化后的工作。模型如果只在 prompt 中写“先检查”，而没有保存 precheck，运行时仍按关闭预检执行，不从自然语言补造配置。

预检使用同一 ToolRegistry snapshot、ToolExecutor、原 task/run、workspace 和 authority。`agent_core/tool_only_execution.py` 装配原工具循环参数，经 `execute_traced_tool_call` 与 `_record_tool_call` 写入原归档和 `tool_completed` 事件，actor 为 `host`，不伪造模型 tool_use。原归档后的只读观察回调交付完整正文，比较不使用模型预览、脱敏展示或截断部分；归档失败按失败处理。该工作片不构造 fake LLM；中断令牌传入执行器，因此取消后不会继续只读重试。

| 观察结果 | 后续行为 | 检查点 |
| --- | --- | --- |
| `changed` | 执行原模型工作 | 原 run 成功并完成交付后提交 |
| `no_change` | 本周期静默 skipped，不调用模型 | 保持原已确认点 |
| `failed` | failed，保存原因码，不调用模型 | 不推进 |

无变化仅说明所选观察值与上一次已确认观察一致，不能证明全部外部状态无变化。摘要包含预检配置；修改配置会触发新比较，不能继承不同检查的结论。

观察写入原 run 一次，恢复复用；job checkpoint 在同一 done 终态事务推进。动作失败、unknown、投递待重试或期间 job 的预检配置已修改，都不覆盖 job 的已确认点。第一次没有 checkpoint 时视为 changed。

预检原参数和工具完整回执仍归原工具账；schedule 元数据仅投影 enabled、状态、调用 ID、时间和错误码，不返回参数或正文。

## 错过周期与失败策略

`skip` 保留原宽限期语义；`coalesce` 把多个错过周期合成一个原 run，并记录 scheduled_for 与 lateness，下一自然周期仍按原时区计算。不产生每个错过周期各跑一次的积压。

同 job 不重叠规则保留。连续失败策略只控制后续周期，不自动重跑 failed/unknown 的旧 run。成功重置连续失败和退避；跳过不算业务成功；成功也不会悄悄解除手动暂停。

手动运行仍是显式的新 run；不复用失败 run 的副作用身份。暂停、恢复和夏令时计算沿原 schedule/repository 合同，须用可控时钟测试，不能从普通触发外推。

## 验证边界

定向测试入口：`test_scheduler_execution.py`、`test_scheduler_precheck.py`、`test_scheduler_policy.py`，与原 scheduler runtime/service/unknown/frozen delivery 组合测试一起运行。异常注入覆盖开始写入失败、旧 claim、停止、预检配置变更和服务恢复。

## 2026-10-15 委派创建来源规范（.7 本地实施，真实验收待发布）

`.6` 真实自动委派孩子已成功登记事件计划，事件也已预留原 srun，但在 wake 前持续排队。
当时 `job.source_thread_id` 保存了委派 work，而计划执行线程的原 `host_execution_origin.v1` 已指向准确原聊天；`_origin_bindings` 的严格比较正确拒绝了两种来源混写。
due-owner 索引租约持续推进，Gateway 队列准备栈停在这个比较处；不是 provider 姓名索引漏群、模型没工作或订阅没登记。
根随后通过正式 `/schedule pause` 暂停原 job，原 queued run 已按原产品取消；本次恢复不能复活这个 cancelled run。

新建计划先通过原 `execution_origin_thread` 与当前专有 HostActor 解析原聊天，再保存 `job.source_thread_id`。
creator 校验仍在当前真实工作线程完成，不能用原聊天替代当前根/子/孙的执行身份；`source_task_id`、`source_request_id` 保留原执行出处。
计划工作位置仍由原 `schedule_execution_thread` 和开关决定，owner、完整 topic、群人工授权、文件与网络权限没有扩大。
没有按名字、提示词或任务种类选择来源。

合法旧计划的历史 job/source_task 不重写。新 run 排队准备时，只在以下原结构化证明齐全时规范其 origin：

- 原 run/source 与 job.source 必须准确指向同一个旧工作线程；source_task、owner 和 creator 必须一致。
- 旧 work 与计划线程两份原 ExecutionOrigin 必须解到同一原线程；三者 owner/home 均须匹配原 repository 配额对象的可信 owner_root，不能只相互相等，并保留同一准确 topic、actor、通道绑定。
- 沿原 scheduler store 的 context 冻结事务重查 active job、queued run、claim_epoch=0、未 start；claim 后即使 release 清了当前 claim 字段也不迁移。已冻结异源 context、暂停/删除、取消或竞争改变来源一律拒绝且不写迁移。
- 原 run 同次保存规范 origin 与 `execution_context.origin_migration`，其中有 schema、old/new、owner、source_task、计划线程及两份原引用证明；没有第二个恢复账本。
- 重启、重复准备沿已冻结的同一记录，不再写新迁移或产生第二个 wake。原严格来源比较、原模型继承与原投递检查继续生效。

这属于原准备事务内的显式结构迁移，诊断过程没有代替生产执行或手改真实账。暂停的旧合法 job 只有在用户正式 resume 并收到新事件后才会有新的可准备 run；原取消历史仍保持终态。

新增直接测试 `test_scheduler_delegated_origin.py` 覆盖普通/群/local main、direct/委派主/子/孙、followup/isolated、新旧事件、重启领取、错误 owner/topic/actor、缺源、反向/循环、冻结 context、控制/claim 竞争和重复准备；模型与供应商为替身。
对照 OpenClaw `spawn-requester-origin.ts` 的同 agent 保留原入站账号与准确 origin、`cron/isolated-agent/run.ts` 的持久执行与交付分离；实现复用本仓库更严格的原 ExecutionOrigin，不移植其地址推断或另建调度器。
最终定向计数、SHA 和红绿证据由根本轮严格 gate 与仓外 frozen handoff 记录；离线通过不等于真实 `.7` 旧 job 恢复或新建事件订阅通过。

真实验收从测试机原生 TUI 提交普通需求，由被测 agent 创建计划、修改文件并产生回复。测试者只准备合成输入、执行明确控制操作和观察证据，不能补任务产物。

学习来源继续使用既有结构化合同；本基线的 Skill 自学习已经排除 `background_main_agent`，预检不进入 FinalizationService。报告所指新版 AGENTS 来源合同未在本基线集成；该组合单独列为依赖，不在 scheduler 添加第二张学习排除名单。

## 预检工作目录与失败原因

预检与后续模型工作共享原后台请求的 thread cwd、runtime workspace roots、Skill 与 task 属性装配。宿主工具入口不得自行拼接一套 cwd 合同；既有 owner 目录权限继续生效。原 ToolResult 失败码保存在观察的 `tool_error_code`，配合 call_id 可定位共享工具账，不在状态查询中复制参数或输出正文。

## 子代理完成后的续接来源

scheduler run 的 ID 是持久任务来源，不是聊天请求 ID。生命周期续接先核实原 repository 中同 run/thread 的记录，复用后台 durable_task 投影；目标仍来自原 run/TaskLink，普通额外用户请求仍需在 canonical 历史中存在。不会为续接补造聊天消息，也不重新预检或新建定时 run。

预检字段说明：json_pointer 允许 null，与省略同义，比较完整工具输出；空字符串仍是 RFC 6901 的 JSON 根指针，要求工具输出本身是 JSON。schema 与原规范化函数保持一致，不把错误指针默默改为全量比较。

<a id="im-schedule-visibility-review"></a>

## IM 定时任务概览与最近执行查询（2026-10-12，评估完成，待实施）

用户希望普通用户和 IM 用户能在 `/status` 看见定时任务的运行/停止情况，并有独立命令查询每项计划，重点看最近一次执行。本节只评估 `.20261012.8` 对应源码 `08fd572f6`，不修改调度、权限、线上任务或安装包。

本轮追加：用户布置的一个监控可能包含多项时间规则。下文界面中的“计划/任务”统一按用户的整体目的计数；内部规则展开查询，复合定义与当前缺口见 [整体任务与多规则](#composite-scheduled-task-review)。这是对最初按独立 job 列表展示的修订，当前代码尚未支持复合定义。

### 当前已经具备什么、还缺什么

| 入口/记录 | 已有事实 | 本次需要补齐 |
| --- | --- | --- |
| `scheduler/repository.py` | owner 内 job/run、在途执行、终态历史、调度时间、失败原因及投递状态 | 按可信查询范围过滤的一致只读投影，区分计划与执行 |
| `scheduler/tool.py::ScheduleTool` | 模型工具已有 list/get/history/status 以及 `metadata_only`，不是 IM 斜杠命令 | 共用底层事实，给显式控制接入查询，不能直接把默认 get 的 prompt/结果正文贴入群聊 |
| `gateway_parts/status_projection.py`、`conversation/im_task_status.py` | 上下文、角色、委派偏好、独立后台任务和孩子数 | 增加独立的 scheduler 区块，不把定时计划混入子代理或 SessionTask 数 |
| `command_catalog.py`、`conversation/control_commands.py` | 当前没有 `/schedule`；`/endtask` 为管理员处理卡住会话任务 | 新增普通用户可用的只读查询语法，接入同一角色化帮助和群提及规范化 |

现有 `runtime_snapshot.active_jobs` 表示启用计划，`active_runs` 合计 queued/claimed/running/waiting，并不等于正在请求模型的数量。`history()` 只返回终态记录，正在跑的一轮在当前 run 中；`job.last_run_at` 在 `_job_after_run` 按收口时刻写入，不是实际开始时间。

### 展示建议

`/status` 保持简短；以下是拟议显示样式，不是当前版本输出：

```text
定时计划（本人）：共 6 个｜启用 3｜暂停 2｜一次性已结束 1
当前执行：运行 1｜排队/待开始 1｜等待后续 1
查看每项计划和最近执行：/schedule
```

- 计划数和执行数是两个维度，不能相加。没有到点的启用计划正常显示待下次触发，不能叫停止；一次性已结束按终态继续注明成功/失败/跳过/未知。
- 当前源码在一次性计划结束后写 `status=paused, paused_reason=one_shot_finished`；错过一次性触发为 `misfire_grace_expired`。显示投影按这些结构化原因区分“已结束”与“暂停”，不改原状态协议，不凭任务名称或回复正文猜。
- 暂停现有计划会取消未开始的 queued/claimed，但保留 running/waiting；显示“计划已暂停，本轮仍在运行/等待”。一次失败也不必然暂停后续计划，须看原失败策略及当前 job 状态。
- `running` 按原执行状态展示，不宣称整个时段都在消耗模型；`waiting` 只在有明确子任务/审批/交付事实时细化原因，否则显示等待后续。无法读取显示未知或部分可读，不能用不可用快照中的 0 冒充没有任务。

建议同一个只读命令提供以下用法，正式实现前均不可当成已支持命令：

| 命令 | 用户得到什么 |
| --- | --- |
| `/schedule` | 平铺整体任务，每项一行：监控名、ID、短描述、running/stop、last；默认 10 项，超出再给翻页入口，不加平台层级 |
| `/schedule <任务ID>` | 首行监控名、ID、run 次数、整体 status；每项规则一行短语和 LLM/NO，时间可写进短语，仅有在途或异常时追加必要短提示 |
| `/schedule history <任务ID>` | 默认最近 3 条已结束执行记录，每行时间、规则、结果；耗时和投递异常择需简短展示，不自动贴结果正文 |

列表提供可复制的准确查询命令；列表序号和任务名称不作为任务身份。同名任务通过原 job ID 区分，分页 cursor 只定位已授权记录，不授予访问权。用户最新追加要求管理员可在 IM 管理从 TUI/IM 创建的本人监控，因此范围已从只读展示扩为 [跨入口查看与控制](#owner-schedule-recovery-control-review)；暂停、恢复、删除、立即执行仍复用原管理动作，不改变 `/endtask` 的专门用途。

<a id="schedule-compact-display"></a>

### 用户修订的紧凑展示（2026-10-12，待实施）

用户明确取消 A/B 平台分层，直接按监控平铺；详情只列整体次数/状态及规则短语，历史默认最近 3 次。以下均为模拟显示，替代此前长列表和逐规则多行展开方案；job01/rule1 示意稳定可查询的身份，不是随排序改变的行号。

输入 `/schedule`：

```text
日志监控（job01）：日志分析与存活探测  running  last:10-12 09:05
容量监控（job02）：磁盘与资源变化      stop     last:10-11 18:00
```

输入 `/schedule job01`：

```text
日志监控（job01） run:128  status:running
rule1：每 5 分钟探测存活（NO）
rule2：每 30 分钟分析新增日志（LLM）
rule3：每天 09:00、18:00 汇报（LLM）
提示：rule3 上次汇报已生成，投递失败。
```

输入 `/schedule history job01`：

```text
日志监控（job01）最近 3 次执行
time:10-12 09:05  rule1  成功  1s
time:10-12 09:00  rule2  成功  85s
time:10-12 09:00  rule3  执行成功，投递失败
```

显示口径：

- 整体 `running` 表示任务已启用、持续接受到期调度，包括等待下次触发；`stop` 表示整体停止后续调度，不声称在途已全部结束。实际有在途时详情补一行“当前：rule2 执行中”；局部暂停在对应规则后追加 stop。正常记录保持短格式；读取不可用显示 unknown，不错误归类为 stop。
- `run` 是该监控内部各规则已经实际开始的执行次数总和，按原 run ID 去重；包括成功、失败及尚在途者，未开始的排队/取消/跳过不计，同一次执行的续接或投递重试不重复计。`last` 取原 started_at 的最近值，不用结束或投递时间冒充开始；从未开始显示 `—`，旧记录不足则显示未知。
- 历史仍读原终态账本，默认最近 3 条收口记录，行内时间显示实际开始；未开始就跳过的行显示“计划时间 … 未开始/跳过”。三条记录按每次执行列，不把三个时间放在一行导致规则/状态对应不清；在途状态放详情，首次无记录明确提示暂无执行记录。
- `LLM`/`NO` 来自逐规则的实际执行配置；短语包含必要周期/条件，不把内部工具参数和长需求正文塞进一行。规则的最近结果事实仍保留在原查询投影，正常不全部铺开，异常短提示按各规则独立判断，不被其它规则的成功覆盖。
- 成功时通常只给状态和短耗时，失败时给短原因；执行成功但发送失败必须区分，不能把它显示为已送达。不增加每项固定的建议、解释段落或业务正文。

本轮只修改展示评估，没有实现命令、新计数或状态映射；固定显示文本只用于这些显式控制查询。

用户关注的“最近一次”由查询层保留以下事实；默认按上面的紧凑格式展示，不把全部字段常驻输出：

1. **最新这一轮**：run ID、触发方式、计划触发时间、排队/执行/等待/终态；存在在途 run 时优先展示，不把历史上一轮的 done 冒充这一轮完成。
2. **最近已结束一轮**：实际开始、结束、耗时、成功/失败/取消/跳过/未知及明确原因码。尚未实际开始就跳过时写“未开始”，不用创建时间补造开始时间。
3. **结果投递**：单独显示已送达、待投递/重试、失败、不适用或未知，按原回执取值；例如“执行成功，飞书发送失败”。`done` 只证明执行链结束，不证明业务目标全部达到。
4. **结果查看**：有授权时展示已经保存的最终结果短摘要或产物入口，不为查询重新调用 LLM；群内默认显示运行元数据和固定原因说明，详细结果沿原授权私聊/产物入口查询。旧记录没有对应结果或回执就明确缺失。

时间同时显示计划时区和明确时间，耗时为实际 started_at 到 ended_at 的墙钟时长；在途显示已持续多久，不混为 CPU/LLM 活跃时长。历史按原记录的时间/ID 排序，当前执行与最近终态两块分别标注；暂未跑过、最近跳过和上次成功不能混用。

### 查询范围与原权限接线

- 普通私聊查可信身份所对应 owner 中本人可见计划；群里默认查“本群由你创建”的计划，概览和详情使用同一范围。群 owner、原布置者和聊天范围不同，不直接把整个群 owner 的计数发给任意成员，也不把私聊任务列到群里。
- 原 IM 后台执行线程 `host_execution_origin.v1` 已冻结 source_thread_id 和 channel/conversation_id/actor_id；从原 job/执行线程读取受理事实，不能取后来活跃的群发送者充当创建者。owner、actor、源会话和目标群须共同核验；旧计划缺少可证明的来源时明确范围不可判定，不猜归属。
- 管理员 TUI 与已绑定的管理员 IM 私聊默认查询同一可信用户的监控总表，包含该 owner 下由任一会话创建的计划，不再按当前 thread 过滤；`/status`、列表、详情、历史和管理动作范围一致。本人总表不等于所有用户总表，具体身份映射、群来源与接管见 [跨入口管理](#owner-schedule-recovery-control-review)。
- 未设密码、未解锁的私聊仍走原个人锁；可以返回查询入口说明，但不开放任务明细、不派发模型工作、不借查询解锁。已有后台任务和告警投递照常按原出站合同运行，查询权限与告警发送分开。
- 每页、每个任务和每条历史都由执行端复核相同权限；未知或无权访问的 ID 不泄露名称/存在性。沿原入站规范化支持 `@机器人 /schedule`，只 @全员不触发；普通用户 `/help` 应列出这些已授权读操作。

### 实施落点与响应成本

- 原 `SchedulerRepository`、`store.json`、`history.jsonl` 继续是唯一调度事实源。会话领域提供共用只读查询投影，由 Gateway/IM 控制与工具调用；Gateway 不反向导入核心模型工具，不新增任务账本、调度器或后台轮询。
- 在 `ConversationTaskStatus` 和 `status_display_facts` 接线汇总字段；命令语法与角色可见性进入原 `command_catalog`，处理与渲染走 `conversation/control_commands.py` 的现有分层。无模型调用，不占用正在执行任务的 LLM 车道，也不触发 reserve/run_now/暂停/恢复。
- `/status` 只读必要 job/run 快照，**不逐条扫描历史**；同一次概览中的分项来自同一快照。列表利用 job 摘要及当前 run，不对每个任务重复调用 `history()`。
- 当前 `history(limit=...)` 先读完整 JSONL 再截取，返回 5 条不等于只读 5 条。实现详情/翻页时需补有界读取或可重建的查询投影，校验源文件版本与原 run ID；投影不能成为第二份权威状态。首次构建/大历史读取不阻塞 TUI 主循环或持有调度长锁。
- 分页带完整性事实与 cursor/版本校验，记录变更时清楚提示重查，不混合两份列表或静默漏项。损坏、截断、历史缺失与范围不可判定分别展示；自由文本错误和原始工具参数不直接进入群消息。
- 参考本地 OpenClaw `src/cli/cron-cli/register.cron-simple.ts` 的独立 get/runs 查询与 `list-jobs.ts` 的 Gateway 同源、版本化分页。只采用入口/事实分层方式，不搬入它的身份默认值或历史兼容分支。

### 本轮证据与后续验收

- 已运行 `test_scheduler_repository.py`、`test_scheduler_tool.py`、`test_scheduler_im_l_integration.py`，共 **32 项通过**。这是已有调度能力回归，不是新 `/schedule` 命令验收。
- 临时目录内用真实 SchedulerRepository 和测试时钟验证三组事实：暂停 job 与 running run 同时存在；一次性成功执行记 paused/one_shot_finished 且投递可失败，last_run_at 为结束时刻；第二轮 running 时 job.last_run_status/history 仍保留第一轮 done。只操作合成账本，未启动业务任务、调用模型或真实飞书。
- 实施后先用合同单测/fake 控制事件验证普通用户与管理员、群内双用户、跨群/私聊、旧来源缺失、伪造 ID、未设密码/锁定、在途暂停、一次性完成、首次未跑、失败退避、预检跳过、unknown 与投递重试。查询前后调度状态、wake、claim 与模型调用计数应保持不变。
- 再验证大历史、并发结束/翻页和坏账本；最后在单 Gateway Linux 测试环境以真实 IM/TUI 查询一个正在跑的计划及其后续终态。验收保留准确 run/owner/来源事实，不读取无关业务正文、不用“任务成功”自然语言替代运行回执。

建议下一步：把本节与群命令规范化、角色 `/help`、`/status` 一起实施；原 scheduler 查询性能可以独立准备，命令目录/状态投影由一个负责人集成。当前仅评估，等待用户实施指令；家目录权限一致性仍是优先修复项。

<a id="composite-scheduled-task-review"></a>

## 一个整体任务包含多项定时规则（2026-10-12，评估完成，待实施）

### 用户视角与当前差距

用户举例：“监控 A 日志平台，每 30 分钟分析，每天 9 点和 18 点汇报，每 5 分钟探测存活。”这是一个持续监控目的，内部有三种工作节奏；创建回执、任务列表和整体控制都应围绕同一个任务。以下只是评估例子，本轮没有创建实际监控。

```text
日志监控〔一个任务〕
  存活探测：每 5 分钟
  日志分析：每 30 分钟
  定时汇报：每天 09:00、18:00
容量监控〔另一个任务，可有自己的多项规则〕
其它独立监控〔另一个任务〕
```

A 平台有 3 个独立监控、B 平台有 3 个独立监控时，用户看到平铺的 **6 个整体任务**，不显示平台分层。如果每个都有 3 项规则，内部共有 18 项规则，但不显示成 18 个互不相干的监控。平台可出现在用户取的监控名称中，不新增必备平台/分组模型；同平台不同目的不自动合并，同名或同一条消息中创建的任务也不必属于同一整体。

当前源码事实：

- `SchedulerJobCreateRequest` 及 `scheduler_job.v1` 为一条 job 保存一个 `schedule`、`prompt`、执行 thread 和策略，没有 `rules` 或整体/规则身份。正常表达三种不同动作与周期通常需要三次 create；这不证明某个现场模型一定会拆成恰好三条。
- 09:00 和 18:00 同一种汇报动作可以使用一条 `0 9,18 * * *` cron，无须拆成早晚两项。已用原 cron 解析器验证两小时值，未调用调度执行。
- `source_task_id` 是创建来源，不等于长期组合任务身份；不同计划即使来自同一次聊天，也不能据此自动认定一起暂停、共享数据或归并计数。
- `_job_has_active_run` 目前按整个 job 防重复/重叠；新模型若直接把三项规则塞入同一个现有执行车道，耗时分析会挡住存活探测。只有列表缩进还不够，需补准确的规则执行身份。
- `precheck.py` 当前比较观察摘要是否变化，提供 changed/no_change/failed；还不等于连续失败阈值、跨规则数据依赖或任意条件工作流。现有 Goal 按 agent thread 管理持续目标，不能用一个常驻聊天 Goal 管多个监控、占住用户聊天。

### 已确认的产品边界：对话制定、一个监控包含 1～N 项规则

用户确认：通过与 my-agent 对话制定或调整监控，用户管理一个整体监控任务，内部包含 1～N 项执行规则，每项可明确是否使用 LLM。本节将此前建议收敛为待实施的产品边界：

- **对话负责制定，记录负责执行。** 用户可说“给 A 监控增加一项检查”“把这个监控的汇报改到十点”；模型解析后用准确的监控/规则 ID 创建或修改，返回实际登记结果。归属必须持久保存，重启和压缩后不依赖模型记忆，不要求用户手写配置、JSON 或 cron。
- **一个监控至少有一项规则。** 每项规则归属一个明确的监控任务；需要复用其它规则的结果时保存显式结果引用，不把同一执行项同时挂给多个监控、造成暂停和权限语义不明。N 仍受原用户资源额度及明确配置约束。
- **规则包含时间、动作、条件和执行方式。** 是否使用 LLM 是逐规则设置，建议以单一 `execution.kind=agent|tool` 作为事实，界面据此显示“使用 LLM/不使用 LLM”，不再维护互相矛盾的布尔开关。该字段是待实施设计，不是当前工具已接受的参数；原 `execution.mode` 继续只表示执行上下文方式。
- **不使用 LLM 指该规则到点执行时不请求模型。** 对话制定方案仍由 my-agent 完成；工具型规则沿原受控工具入口执行，不悄悄改成模型任务。若结果需要模型解释、汇总或撰写通知，安排明确使用 LLM 的规则，并保存结果依赖；模型型规则继续沿原模型选择与配额。
- **保留原时间能力。** 固定间隔 every 仍为 60 秒～1 年，当前代码上限为 366 天；每天 9/18 点这类用原 cron，一次性用原 at。该范围是触发间隔，不是监控存续期限，也不是一次执行允许持续一年的承诺；未指定结束条件的周期监控不会因此满一年自动停止。
- **显示一项监控任务，展开看规则。** 只含一项规则时同样按监控任务保存；多规则不抬高任务计数。每项规则保存时间、是否使用 LLM、条件、最近运行与结果，默认只显示规则短语和 LLM/NO，异常再补短提示；允许整体控制或只调整某项规则。

本轮只确认产品语义并同步评估，没有实施新 schema、工具执行模式或查询命令。

### 推荐结构：原调度任务内包含规则

推荐扩展现有 SchedulerRepository 的 job，而非再建“监控专用调度器”或另一张任务总表：

| 层次 | 职责与身份 |
| --- | --- |
| 整体定时任务（原 job） | 稳定 job ID、名称/短描述、owner、原布置者和投递绑定、整体启停及版本；用户日常管理这一层 |
| 任务内规则 | 稳定 rule ID、时间规则、动作定义、局部启停、条件、明确输入/结果引用及版本；按需展开 |
| 每次执行（原 run） | 原 run ID，增加准确 job/rule/规则版本及触发时点；保留原 claim、TaskLink、工具/模型账、终态与投递回执 |

整体字段只在 job 保存，run 保存本次所需冻结版本；索引只用于查找，不能反过来决定归属。整体创建须一次验证和提交，失败返回明确的未创建事实，避免“监控创建成功”实际只落了探测或汇报一部分。普通用户继续用自然语言布置，模型通过结构化参数创建；回复按真实创建结果说明包含哪几项规则、时区和通知方式。

保留一个 `schedule` 工具及既有调度链，扩展其参数/操作以表达规则。它是通用的“一个持续定时任务包含多个动作和周期”，同样可用于数据同步、对账、备份和资料汇总；产品代码不写 A/B 平台、日志或“监控”关键词分支。

### 各规则之间怎样配合

1. **独立到点，准确归属。** 每项规则按自身时间触发；默认同一规则不重叠，重叠/补跑沿明确策略。不同规则可按既有 owner 额度准入，慢分析不能因为共用聊天互斥而挡住探测。执行会话复用原独立后台机制，按规则或显式 isolated 模式隔离，实际进程和 LLM 并发仍受原限制。
2. **共享结果，不共享一锅聊天历史。** 分析产物和观察沿原工具账/产物引用保存，携带任务、规则、run、数据时间范围和 observed_at。汇报明确引用属于本任务的分析结果，不能依赖另一个线程“记得看过”，也不从任意同名文件猜最新结果。
3. **汇报的数据截止明确。** 默认汇总截至汇报时点已经完成且在有效期内的分析，注明截止时间与缺口；09:00/18:00 同时到点的分析尚未完成时，不把半成品当结果。若用户要求包含该轮，保存显式依赖与有界等待策略；到期仍未完成则报告缺口或按已确认规则延后，不能无限等。缺失或过期不当作正常，也不擅自再跑一遍完整分析。
4. **简单探测可不调用 LLM。** 建议增加通用的受控工具执行动作，复用现有 `execute_read_only_tool`、工具权限、状态账与调度身份；5 分钟只做客观存活检查，30 分钟分析/定点总结按需求使用 LLM。当前 precheck 还不能完整代替工具型计划，此项明确列为待实现，不把脚本旁路当作已支持。
5. **条件成为持久事实。** 如“连续三次失败才通知”“仅工作时间分析”“异常时追加检查”，由模型将要求转为明确条件、观察引用、窗口/阈值与动作；状态保存在同一原调度记录/检查点中，重启可恢复。语义分析可用 LLM，执行分支消费结构化决策，不搜索回复中的“异常/完成”等词，也不执行任意条件表达式字符串。
6. **告警有连续事件身份。** 同一故障的重复观察按显式通知策略去重/冷却；恢复通知沿同一事件。鉴权失败、探测工具失败、观察过期和被监控对象异常分开记录；通知失败重试原冻结内容，不重新触发整套分析。条件未满足标明跳过及原因，不当作任务失败。

不同规则的更新不能互相污染：用户修改汇报时间不重置存活检查的连续观察，不改变分析周期或收件人；在途 run 沿原冻结版本收口，后续执行使用新规则。涉及共享输入更新时以版本和明确引用判断，而非按任务名称关联。先支持上述有限依赖与条件，不为此引入完整通用 DAG/工作流框架。

### 展示和操作要保持整体感

- `/status` 主计数是整体任务数；另列正在执行/排队的运行数。启用任务可带“部分规则暂停/异常”提示，不把规则数、子代理数和任务数混在一起。
- `/schedule` 默认平铺、一行一个整体任务；详情每项规则一行短语和 LLM/NO，异常按规则另给短提示。各规则最近结果仍独立保留，最近一次 5 分钟探测不能盖住上次分析失败或上次汇报未送达。具体格式以 [紧凑展示](#schedule-compact-display) 为准。
- `/schedule history <任务ID>` 按原 run 展示并标记规则，可筛探测/分析/汇报的准确 rule ID；整体摘要不是只挑时间最近的一条 run。监控对象是否健康与调度是否启用是不同事实，不能用“已启用”显示为“A 平台正常”。
- 整体暂停阻止该任务所有规则的新触发，保留局部开关；整体恢复只恢复原本启用的规则。仅暂停“汇报”时探测/分析继续，详情清楚显示部分暂停。
- 暂停未来触发与停止当前执行是两种动作；停止整体要沿原准确任务/run 控制覆盖其在途执行，明确列出停止未确认者，不能影响其它任务或只关页面。只改某规则时不顺带中断其它规则。
- 普通用户能管理自己有权管理的整体和规则，主/子身份、群 actor、来源绑定与个人锁沿前节边界；改名称不会改变 owner 或授权。消息回执也要标明所属监控，避免多平台通知无法分辨来源。

### 资源、迁移与落点

整体任务不要求一个常驻 LLM/主代理。真正执行按原后台会话、模型、工具与子代理额度计量；6 个整体下的 18 项规则不能借整体归属绕过 owner 额度。若需要增加规则数量上限，统一进原能力配置与配额合同，不能只数顶层 job 导致无限内嵌规则。

旧版每条 job 显式迁移为一个整体任务中的单项规则，保留原 job/run/来源和历史，不根据名称、平台或创建时间偷偷合并。若以后要把旧三条合为一个监控，必须有准确 ID 的显式迁移与在途处理方案。迁移完成后只保留一套规范字段，不长期并存 `schedule` 和 `rules` 两套权威定义。

| 代码地点 | 待实施变化 |
| --- | --- |
| `scheduler/repository.py`、`run_preparation.py` | 原 job/rule/run schema、原子创建/修改、冻结规则版本、逐规则在途与最近结果、旧记录迁移 |
| `scheduler/schedule.py`、`due_index.py`、`service.py`、`policy.py` | 复用原时间计算、到期索引、准入与失败策略，准确选中规则，执行前复核整体及规则启停 |
| `scheduler/tool.py`、`execution_policy.py`、`execution.py`、`precheck.py` | 原工具表达整体/规则；明确输入结果引用、有限依赖与条件；受控工具动作和原后台执行装配 |
| `conversation/execution_threads.py`、`background_execution.py` | 沿原 owner/来源创建规则执行上下文，不借用用户聊天单飞车道，不另建任务/消息状态 |
| `command_catalog.py`、`conversation/control_commands.py`、`gateway_parts/status_projection.py` | 前节查询改为整体优先、规则展开；权限和帮助同源、历史按规则筛选 |

已读本地参考 `openclaw_contract_code_files.xlsx` 的 cron 合同索引及 OpenClaw `src/cron/types.ts`：参考它把时间规则、trigger 观察状态、执行身份与投递分开持久化的方式；复合规则结构是本轮面向本仓库的建议，不宣称参考实现与需求完全相同。

### 验收增补与实施顺序

先补单测/fake 时钟场景：一个监控三规则只显示一个任务；A/B 各三个监控正确显示六个；9/18 双时点；整体/局部暂停恢复；只改汇报不丢探测状态；分析超时仍允许合规探测；同时到点的数据截止与依赖；条件跳过/连续失败/恢复通知；重启去重；额度满后仍显示真实排队；普通用户/群 actor 不能串任务。再用 fake 工具/LLM、原调度 replay 验证每次准确执行与投递；最后按真实时间在单 Gateway Linux/IM 做验收。

本轮只做源码核对和纯解析验证，原 32 项回归是前一轮证据，未重复运行或冒充复合功能测试。产品代码、服务、任务和发行包均未修改；文档同步与 diff 检查作为本轮文档验证。

建议下一步：先落实“整体任务—内部规则—每次执行”的统一模型，再开发前节查询界面，避免先发布扁平列表后再改任务含义。家目录权限和安装更新可分开推进；scheduler schema/迁移/准入由一个负责人贯通，展示在模型稳定后集成。当前等待用户实施指令。

<a id="owner-schedule-recovery-control-review"></a>

## 用户级监控、Gateway 重启与 IM 接管（2026-10-12，需求确认，待实施）

### 用户要求与统一语义

监控属于可信用户，TUI 和 IM 是创建、查看与控制入口。管理员从任一入口布置的持久监控都应在 Gateway 重启后恢复调度，不要求停机期间仍然执行，也不要求重新打开原 TUI、恢复原聊天或再发一条消息才能启动。普通用户的持久计划复用同一恢复合同，管理权限仍按其身份判断。

`/schedule`、`/schedule <job_id>`、`/schedule history <job_id>` 与 `/status` 的监控统计以本人全部获准监控为范围；TUI/私聊会话的来源只作查询条件，不能成为管理员只能看到当前聊天任务的限制。前节已确认的紧凑格式不变，无须把内部 owner、thread、claim 等字段加到正常输出。

本节替代此前“管理员默认仍查当前会话范围、首批只读”的设计建议。已发布版本的 TUI/IM 执行线程选择仍是当前事实；本次没有把设计当作产品改动，也没有修改已有计划或进程。

### 当前可复用的实现与缺口

| 已核对代码 | 当前事实与实施含义 |
| --- | --- |
| `scheduler/repository.py`、`service.py` | job/run 持久保存于 owner 账本；原服务以 run ID 去重 wake，支持重新构建服务后继续派发。`list_jobs` 原本按 owner 读取，并未要求当前聊天。新查询应复用这个范围 |
| `cli/gateway_loops.py::_GatewaySchedulerDueController`、`scheduler/due_index.py` | Gateway 有独立的到期 owner 索引和后台调度入口；local/main 由基础调度器负责，其它到期 owner 由索引唤起。索引只是发现投影，原 owner 账本仍作准 |
| `scheduler/execution_policy.py`、`conversation/execution_threads.py` | 新 IM 计划已有独立执行线程和冻结来源；TUI/旧计划沿原线程。线程选择、模型继承和原来源可复用，但跨入口查看/恢复不能依赖 TUI 客户端存活 |
| `gateway_parts/request_worker.py::_resolve_request_owner_identity`、`admin_channel_identity_for_request` | 功能启用且私聊渠道/用户精确绑定时，管理员 IM 与本地基础 TUI 同为 local/main；群消息仍是群 owner，不能凭管理员昵称或群里一句话变成本机管理入口 |
| `gateway_parts/execution_control.py`、`turn_recovery_control.py` | 一般活动控制仍先从当前认证会话解析目标；`/recover` 主要处理当前 thread，owner 子入口只处置特定无 thread 的历史 unknown。不能把这些直接宣称为任意本人监控跨会话接管 |
| `gateway_parts/end_task_control.py` | 已有管理员按准确 task ID 处理本 owner 停滞的定时任务，可作为同 owner 控制的接线参考；它不是常规“继续执行”入口 |

运行恢复已有重要边界：claim 到期并且原 runner 确认死亡后，未实际开始的 claimed 可退回 queued；已 running 的轮次会记 unknown，不能自动重做可能已经生效的动作。单纯租约超时、TUI 无刷新、IM 收不到文字都不足以证明 runner 已死。上述行为已有测试，但不等于新“IM 接过来”入口已支持。

### 重启后的具体行为

1. **计划与状态保留。** 原 job/rule ID、名称、启停、周期/时区、模型和工具配置引用、连续观察状态、最近结果、历史与通知绑定保持。原来暂停的继续暂停；重启不重新创建计划、不重置次数、不复制凭据。
2. **后续调度自动恢复。** Gateway 启动后从持久事实重建到期发现、待执行队列和后续工作，覆盖暂时未驻留的 owner；不等待用户重新聊天。故障造成的未就绪/待恢复要可查询，不能以空列表冒充没有计划。
3. **停机错过的时点沿既定策略。** 宽限期及 `policy.misfire=skip|coalesce` 保持唯一依据：超期默认跳过，明确 coalesce 时至多补一次；不把停机两小时漏掉的所有五分钟探测瞬间补发。原有一次性计划也按该合同处理，并在历史中说明原因。
4. **在途执行先核对。** 若后台执行者仍活着就接回观察，不另起一份；未开跑且旧 claim 已可释放时重新领取。已开始后异常中断的按原运行账、工具 operation 和检查点对账；可证明可续作的恢复原任务，效果未知的明确指出待核对动作，不自动从头执行。
5. **交付单独恢复。** 已有完整冻结结果但尚未送达时，只恢复原投递与去重；不得为补发消息再运行分析、命令或外部写操作。新触发、执行恢复和投递恢复各用原身份，不把一次未知/重试算成多次正常执行。
6. **TUI 上下文不绑定 TUI 生命周期。** TUI 创建可保留用户选择的模型、来源上下文和权限，退出客户端不取消计划；多规则执行复用前节的后台归属。旧执行线程需要调整时做显式版本迁移，保留原来源和历史，在途 run 不静默换线程。

以上要求针对已经通过原 schedule 服务登记的持久计划；任意前台 shell 循环不会因提示词含“监控”就变成调度任务。创建与变更仍用结构化登记结果确认。

### IM 接管：控制原任务，按需改变结果送达位置

用户可以在已绑定的管理员私聊说“看看 job01 为什么没动”“暂停 job01”“把 job01 接到这里继续，之后结果发给我”。模型把意思转成准确 job/rule/run 的原控制动作；查询、暂停/恢复等显式命令走同一服务。无需先向 TUI 的模型转发一句话，等待那个已卡住的回合批准。

| 现场情况 | 应有行为 |
| --- | --- |
| TUI 卡住/SSH 断开，原任务正常 | IM 读取原任务状态并可继续管理；原执行、子代理和工作目录不动，不重复起任务 |
| 用户只要求在 IM 接着查看、下指令 | 关联当前 IM 控制入口与准确任务目标，原创建来源和执行归属保留；通知地址不因打开详情自动改变 |
| 用户明确要求“以后结果发到这里” | 验证当前私聊绑定后版本化更新未来通知目标；改变的是结果路由，不是任务 owner 或运行身份 |
| 原 runner 已死或执行明确停滞 | 读取原 attempt/工具效果/检查点，走原停止与恢复协议；需要替换执行者时先确认旧执行停止并取得新 claim，防止两边同时做 |
| 用户要求处理待审批或待恢复动作 | IM 展示准确目标和状态，用原权限/审批/恢复入口提交；TUI 的临时批准不扩大为所有未来工具权限 |
| Gateway 整体不可用 | 任务记录保留，服务恢复后继续；IM 业务控制依赖可用的服务，不能承诺通过同一个已停的 Gateway 自己启动自己 |

通知切换要明确生效点：默认作用于后续 run；已经冻结的本轮通知和失败重试继续原路由。若用户同时要求接收本轮结果，按准确 run/交付记录建立可审计的投递变更，旧新路线共用去重与回执，不悄悄丢掉在途回复，也不给两个地方无意重复发送。

“接管”不是复制聊天、新建同名监控或任意重绑外部会话；它由原控制请求记录指向准确目标，实际执行仍走原 claim/TaskLink。IM 与 TUI 同时操作时按 job/rule 版本和 run/attempt 代次核对，迟到的停止、恢复、批准不能打到后来新开始的一轮。普通对话说明由模型依据回执生成，斜杠控制结果可固定渲染。

跨入口控制应落成通用的本人 thread/task/run 能力，也适用于管理员在 TUI 中启动的普通长任务及其子代理；不为“监控”另写一套权限或恢复逻辑。`/schedule` 仍只列定时监控，普通任务沿原会话/任务查询入口定位；接管保留原工作目录、产物和任务状态，可用的上下文由原持久记录恢复，不要求用户复制整段 TUI 聊天。

### 本人总表与权限范围

- **管理员 TUI、管理员私聊：** 经现有绑定解析同一 local/main，默认列出该 owner 从全部会话创建的监控；`/status` 与 `/schedule` 同一快照、同一计数口径。进入另一会话、关闭旧 TUI、Gateway 重启均不缩小为当前 thread。
- **普通私聊：** 按自身可信 owner 聚合本人可见监控，不能靠传入管理员 job ID 或伪造 target_owner 获得访问；不把当前会话过滤误当成权限隔离。
- **群来源：** 群任务继续保存原群 owner、原发起 actor 和原通知授权。若在本人私聊聚合其群来源监控，必须用冻结 actor、已验证渠道身份和当前获准范围查询，仍回到原 owner 执行；不能搬到 local/main 后继承管理员权限。这个聚合需补原来源查询接线，不能用遍历所有 owner 代替身份证明。
- **输出位置：** 管理员个人总表默认在 TUI/绑定私聊显示；群里的查询仍限获准的本群范围，不把本地或其它群的监控名称、结果和凭据发进群。管理员私聊绑定不会自动授权群内其它成员发控制命令。
- **旧身份与访问撤销：** 管理员绑定前在普通 owner 创建的旧计划不自动挪账；需用准确原来源做显式关联/迁移。解除管理员绑定、失效凭据或个人会话锁按原入口规则生效，既有合法后台告警不靠入站解锁状态才能发出。

### 实施落点和验收

实现仍落在原模块：SchedulerRepository/Service 负责计划与恢复；ConversationStore 保持 thread/TaskLink；命令目录和会话控制共用本人查询与管理投影；`request_worker`/`control_scope` 解析可信身份；`execution_control`/原恢复入口支持明确目标；原 DeliveryService 与交付记录负责通知变更。控制请求必须持久保存发起身份、精确目标、预期版本、动作和回执，使用既有控制操作记录，不新建一套任务/接管账本。权限可由控制入口完整核验后授予特定操作，不能让模型参数覆盖调用方身份。

本轮在临时目录运行已有测试，共 **40 项通过**：`test_scheduler_service.py::test_service_reuses_deduped_wake_after_restart`、`test_scheduler_policy.py`、`test_scheduler_unknown_recovery.py`、`test_scheduler_due_index.py`、`test_admin_identity_gateway.py`。验证了已有唤醒去重、错过周期处理、死亡证明/旧 claim 失效、到期 owner 发现和管理员私聊绑定；其中时间、进程死亡与通道输入采用替身，不是新跨入口功能或真实 Gateway 重启的端到端证明。

待实施验收按以下次序进行：

1. **合同/fake/replay：** TUI 与管理员 IM 各建监控后，在任一管理员入口查询得到同一总数/ID/历史；普通用户、两个群 actor、解绑、锁定、旧来源缺失和伪造 ID 都保持正确范围。
2. **重启矩阵：** 正常重启、异常退出分别覆盖到期前、已排队、执行中、等待子代理/审批、结果已生成待发；多次恢复不重复登记、不重复执行、不把未确认动作改成成功。启用/暂停和条件检查点均保留，冷 owner 无需聊天即能被唤起。
3. **跨入口控制：** TUI 断开而后台正常时，IM 查询/暂停/改时间不新建执行；原 runner 停止后按准确记录恢复；两个入口并发控制及迟到确认只能作用于匹配版本。监控与普通 TUI 长任务各验一组，子代理、工作目录与产物保持原归属；只接管与同时改通知位置分别验证，本轮冻结结果和后续结果均有明确去向。
4. **真实 Linux/IM：** 在独立单 Gateway 测试实例中，从真实 TUI 与管理员 IM 布置合成监控，退出 TUI、重启 Gateway、不先发聊天，再核对下一触发和原 ID；随后从 IM 接管查看/控制并验证实际送达。只观察被测对象自己执行，不手补产物，不读取无关业务正文。

建议下一步：把此需求与整体监控模型、紧凑 `/schedule` 一起实施，先贯通本人范围与耐久状态，再接 IM 管理。恢复/控制/投递的身份衔接由一个负责人贯通；安装更新、只读查询展示和测试场景可独立准备。当前仅完善评估，未修改产品、真实任务或发布包，等待用户实施指令。


## IM 调度诊断与崩溃恢复收口（2026-10-13，已实现，待整合验收）

本节覆盖此前评估中的只读可用性、死亡恢复、坏运行健康和旧群创建人边界，主链继续使用原 owner 的 `store.json`、`history.jsonl`、ThreadStore 与 due index。

### 查询与写入

- `list/get/status/queued/waiting/active/corruption` 读取 `store_snapshot.py` 的完整只读快照，不创建锁文件、不申请写方配额，不因另一个线程持有写锁阻塞。
- 写方保留原 quota→JSON/flock 锁顺序、版本 CAS 与 claim epoch 栅栏，仍通过临时文件原子替换 JSON。锁文件持续存在属于 flock 锁锚点；不能按文件存在或 mtime 删除活跃锁。
- 读方拒绝符号链接、硬链接或非普通叶子。并发替换或违规原地写入导致签名变化时最多重读三次；不回放历史替代当前权威，不无限等待。读取权限/文件系统故障保留 errno，坏内容提供行列，schema 与 owner 不匹配分开报告。
- 稳定错误码为 `SCHEDULER_STORE_BUSY`、`SCHEDULER_STORE_UNREADABLE`、`SCHEDULER_STORE_INVALID_CONTENT`、`SCHEDULER_STORE_SCHEMA_MISMATCH`、`SCHEDULER_STORE_OWNER_MISMATCH`。命令文案和结构化日志复用这些事实；无需用户刷新客户端。
- 健康汇总包含 job 与 run 的解析错误。坏 run 可以被隔离，但不能被悄悄丢弃后显示 healthy。

### 启动、周期与终态

`SchedulerService` 初始化与后续调度 tick 均复用同一恢复函数；无候选时只读，不写锁或刷账。已过期且 PID/启动指纹证实死亡时：未开工的 claimed 清为 queued，保留原 run 身份和 epoch 后重新领取；已开工的 running 结算 unknown，进入原历史并移出活动账，不自动重做动作。

正常结束、waiting 收尾、领取时发现死亡和周期恢复共用 `_record_terminal_unlocked` 更新原 job 与活动 run，历史由原写入事务入口提交。history 已提交而 store 替换失败时，仅采纳同 owner/run/job/thread/epoch 的准确终态，不能把真实 done 覆盖成 unknown。旧版误留活动账的合法 unknown 只迁移到原历史，不重做任务。

租约到期不是死亡证明。活 PID/相同指纹、缺失身份、指纹不可读或不可比较均保留；删除/暂停 job 也不强行终止活跃 running/waiting。调度恢复不调用 `runtime-stale-attempts --settle`，后者属于 RuntimeDB 的另一张 attempt 账本。

### 旧群监控创建人

`creator_migration.py` 仅在原 group owner 冷启动，从计划线程的 `host_execution_origin.v1` 与准确 source/thread/owner/operation 引用恢复冻结 actor，不使用群的最新发言人，也不回落管理员。迁移写原 job 的显式版本记录，规则和在途 run 来源不变。

缺少不可变来源证据时记 `creator_migration.status=unmanaged` 与原因码，不赋予当前查询者控制权。管理员诊断只投影未归属数量/准确 job ID，不展示其它成员监控名称或正文。冷查询本身仍只读，不偷偷迁移；已有准确 creator 的监控维持原过滤和普通用户隔离。

### 验证边界

`test_scheduler_repair.py` 先复现旧只读锁故障、unknown 遗留、健康假正常与创建人缺口，再覆盖只读锁拒绝、写锁持有时十次查询、错误类别/errno、有界竞争、启动和 tick 恢复、已删除 job、history 提交后替换失败、旧 unknown 迁移、冻结 actor/跨 owner 拒绝。原死亡/PID 重用/CAS、扫描缓存、quota、服务与命令测试一起回归。

测试使用临时账本和进程状态替身，不是用户生产数据的证明。真实 Linux Gateway kill/restart、IM 命令及安装包验证由集成线执行；活跃运行、投递身份与未确认副作用边界必须一同复核。


## 群监控发起人统一与旧任务恢复（2026-10-13，已实现，待发布）

解决“创建成功后本人 list 为零、准确编号也被拒绝”的身份口径差异。前台 Gateway 将认证 scope 冻结成 RunParams 的专有 HostChannelActor；schedule 创建和管理共用 conversation/host_actor.py，模型 attributes 的同名键以及旧 channel/user 别名不提供权限。

主根身份只经 TaskStore.bind 的 typed keyword 保存到原 ThreadTaskLink，子孙身份保存到原 SubAgentTask 专有字段；已有主根不允许换人或改写原 entry_request_id。同一个人从新的认证消息继续准确原任务时，新入口编号可以变化，但孩子继承原根出处。full_access 不扩大身份或跨群成员控制权。

后台恢复先核对准确 task/root、owner 和线程，再读取该根专有身份或该根自己的不可变 execution_origin；不能拿模型属性指向另一成员的工作线程来借用身份。旧无证明的非身份类后台工作可以继续，敏感监控/审批/子代理身份派生明确拒绝，不自动认领成最新发言人。

首次 IM 委派唤醒还没有 ThreadTaskLink 时，只读取准确 SessionTask，并要求目标是原 delegated 工作线程、原策略 session_task_id 相同、发送线程等于不可变来源、owner 一致。后台装配使用 request.task_id 或原 session_task 引用，不把 claim 的空 task_id 偷换成消息身份。普通会话派活没有这套证明时 actor 为 None，仍能继续非身份工作。

定时 run 已复制 creator，execution_context 首次冻结 origin_bindings；关掉 IM 默认后台执行开关也使用原 creator，不把后来群成员当布置者。新 isolated IM 线程复用 host_execution_origin.v1，并在原 TaskLink 首次绑定时保存同源专有 actor。followup/isolated、开关开/关四组都经过实际领取、后台参数、监控工具、审批收件人和孩子创建验证，身份仍是 A；新成员 B 不能复用 A 的准确根。

升级时，已存在的旧 isolated queued 线程若尚无 execution_origin，在原 TaskLink transition 锁内继续持原 repository mutation scope（quota→store），从同一锁内账本重读准确 run，仍为 queued、started_at 为零且 owner/thread/creator/context 没变，才在原 ThreadStore 锁内复核旧三字段身份、owner/home 和无绑定后追加来源。写来源之前不能插入 claim/start，调度账本本身不重写。来源仍取该 run 的准确冻结事实，cwd、模型及其它元数据保持不变。已领取、已开工、身份不匹配或无冻结证明均不迁移，不能用最新群成员补旧身份。

本机无外部绑定的普通请求在 TaskLink 晋升前仍可用 actor=None 创建和管理本 owner 监控；这不是一个 IM 身份。群和外部来源缺证明仍明确拒绝，不能把本机合法未晋升任务误报成身份坏账，也不能为测试或运行凭空造一个 IM actor。

错误区分：SCHEDULER_NOT_FOUND 表示本 owner 没有该编号，SCHEDULER_NOT_AUTHORIZED 表示记录存在但属于另一发起人；CHANNEL_ACTOR_IDENTITY_REQUIRED/INVALID/CONFLICT/SCOPE_MISMATCH 分别表示缺证明、坏记录、身份冲突和归属不匹配。固定文案不包含原任务正文、路径或凭据。

验收沿真实 Repository/ConversationStore/TaskLink/子代理原序列化执行，覆盖主群前台、普通用户和管理员私聊、后台工作、孩子与孙级、旧伪造属性、同群不同人、两种审批冲突以及本人新入口续原根。生产飞书卡片运输仍由原签名、claim/attempt 和密码锁合同守门；本测试没有对真实用户外发。

## 2026-10-14 当前助手空间与离群代清理（S01–S05，本地实施）

此节覆盖此前“私人汇总本人跨群监控”和“同群只可查看本人监控”的展示口径。监控仓库仍只有原owner job/run；私人助手只查本人owner，群助手展示当前群所有创建者，不扫描其他群，不新增all聚合。列表、详情、历史、状态计数与模型工具同范围；已知跨owner编号仍不可查、不可改。旧creator缺证明可展示为待核验，但不能由当前成员认领。

姓名只从原宿主身份索引的display_name读取，一批相同creator只查一次；无名字显示“姓名未知”及准确provider/actor ID。本机local creator无映射时明确本机来源，不猜员工名字。姓名、备注、USER.md和模型属性不影响授权。

所有写操作走统一`authorize_job`，包括原先只依赖列表过滤的pause/resume/run/update/notify。创建者仍在群时B不可管理A；只有宿主当次完整官方群成员列表同时证明B仍在原群、A已不在原群，才允许B执行pause/cancel/delete。resume、试跑、修改规则/通知、恢复执行或接管不因此开放。原creator永久保留；代清理意图沿原owner AuditLogger记录实际actor、原creator、job/version/request，不把授权意图写为执行已完成。审计写失败保持原审计降级规则，不因记录失败扩大权限。

成员证明仅限Feishu官方members接口，每次重新读取，至多十页、成员查询总预算两秒；原adapter token认证仍按原有限超时。任何权限/网络/格式/分页不完整/循环/预算不足均是未知，不得当作离群或离职。重新入群即时重新裁决，不持久缓存离开授权。离职只要表现为官方完整群成员快照已无此人即可满足本群代清理；未暴露群离开的组织状态不会被猜测为已离职。未来接其他provider需提供同等可信实时事实，当前未知provider不开放代清理。

管理员绑定IM可沿原local/main管理明确local creator的本人TUI监控；不因管理员称号查询或控制其它群。slash仅在需要写控制且缺原入口线程时，按已解析owner与认证scope创建原ThreadStore绑定；不从任务名、模型参数或显示名补身份。

`/status`累计模型输入、输出和缓存命中率直接投影原线程`public_model_metrics`，与TUI同口径；估算输入标“约”，未知总数/缓存显示未知，不取平均百分比、不另建用量账或发模型请求。当前上下文占用继续单独显示。Gateway/local控制及HTTP状态恢复均保留同一指标。

隔离回归涵盖原Repository、真实HostChannelActor/ThreadStore、前台/后台、私有10/A群10/B群5与同群他人、当前/离群/未知/操作者离群、同名不同ID、重新入群、跨群和缺creator、完整/损坏/循环/超预算成员分页、管理员IM控制本人TUI以及同源模型指标。未调用真实飞书、不部署；运输/组织权限可用性仍待专用租户验收。具体测试与集成边界见[交接](../tasks/SCHEDULE_OWNER_SCOPE_HANDOFF.md)。

## 2026-11-19 M03：监控定义投影与安装回执恢复（Conveyor）

本节记录 Conveyor M03（Astra-R3 L10、L18；CI 行 1、2、11、14、15、20–22）建立的不变量与验收证据。基线 `d9caa95af`，父提交 `3c310fbb9`（M02）。不改存储格式，投影只在读取时计算，`~/.my-agent` 原账本无需迁移。

**不变量**

- 唯一投影：`agent/scheduler/monitor_state.py` 的 `monitor_definition_projection(definition)` 只返回用户可改定义与定义代次。
  - 顶层取 `name` 与 `_DEFINITION_FIELDS` 中实际存在的字段。
  - 复合监控逐条规则按 `_RUNTIME_FIELDS` 剔除运行字段（含 `failure_streak`）；`update_monitor` 的运行回退、`validate_monitor` 与 `rule_enable_patch` 用的也是这一张表。
  - 定义代次只经 `definition_generation()` 读取：旧记录缺字段适配为初始代 1，事件规则取原 `event_source_state` 代次。身份、版本、时间与统计不进入投影。
- 单一权威：资产安装回执辨认（`agent/assets/script_store_support.py` 的 `scheduler_job_fact` / `_scheduler_job_matches`）比较两侧投影，再加资产层自有的身份与启停意图键（`job_id`、`enabled`、`status`、`owner`、`source`、`metadata`、`thread_id`），静态子树逐字保留。原资产侧自维护的第二份运行字段名单已删除：2026-11-17（`e122315b7`）规则开始写入 `failure_streak` 后，该名单未同步，自然 tick 因此被误判为用户改定义。
- 自然 tick（原 reserve/claim/running/finish）只改运行字段，投影不变：安装已提交而回执未结算时，重试接收补发原安装回执；重试拒绝不写 rejected，同一守门把回执结算为 accepted 并返回 `DELIVERY_STATE_CONFLICT`。结算只发生一次，重复调用不改信封、两端回执、账本与历史的字节。单次 at 自然耗尽的原归一规则不变。
- 用户改 `schedule`、`enabled`、规则主体，或改后复原（定义字段相同但定义代次已前进），投影都不同：接收返回 `DELIVERY_INSTALLATION_STATE_CHANGED`，拒绝返回 `DELIVERY_STATE_CONFLICT`，均不写任何文件。
- L18 夹具从投影构造规则补丁（只去掉只读的定义代次），不再手抄运行字段名单。原有“旧运行不能回写新定义”的断言全部保留，并新增断言：自然开工计数沿定义更新保留，同代运行收口推进终态。

**验收证据**

- 红到绿：CI 行 1、2、14、15（`test_round5_installed_monitor_own_tick_recovers_receipt` 的 composite 变体）在父提交因安装目标“已变动”而失败，行 11、20–22（`monitor=True`）因 `ScheduleValidationError` 而失败，本模块后全部通过。
- 新增 `tests/test_conveyor_m03_monitor_projection.py`：(a) 自然 tick 后接收补发一次，(b) 自然 tick 后拒绝结算 accepted，两者在父提交失败；(c) 四种用户修改保持阻止，在父提交与本模块均通过。
- 目标与影响测试在 Python 3.12 与 3.14t（`-X gil=0`）通过，静态门（ruff、导入边界、`git diff --check`、clean package）通过。

**2026-11-20 M03-fix（Layer-2，Astra M03 P1-01～P1-03）**

- 代次单一写入器：资产覆盖接收（`new_delivery_monitor_job`）与资产启停（`_toggle_delivery_monitor`）改走调度器的 `sync_definition_generations`，与原 create/update/pause/resume 同一语义。覆盖时承接既有任务的代次并在定义或状态变化时前进、退休原事件身份；启停改变状态即前进代次。启停或覆盖前已开工的旧运行晚到收口只进历史，不能消费替换定义的未来单次计划，也不能按失败暂停策略停掉重新启用的监控。新安装的任务即时写出初始代 1，与 create_job 一致（原先第一次 tick 才写出，读取时同样适配为 1）。单任务与复合规则互转（例如接收方经 update_job 把单任务改成具名规则，之后又被发送方的单任务覆盖）时，单任务身份（空键）与规则一样退出并留下 tombstone，转回单任务时承接这个下界，不从 1 复用旧代次。收口另核对冻结的规则身份（单任务为空），代次只在同一身份内可比，所以具名规则下开工的旧运行不能按单任务收口。
- JSON 类型比较：定义代次判定与安装回执事实比较共用 `same_definition_value`。布尔与数字是不同 JSON 类型，规则输入 `1` 改成 `true` 推进定义代次、阻止旧回执，旧代运行结果只进历史；对象键序与展示名不算修改；JSON 只有一种数字，`1` 与 `1.0` 仍相等（`anchor_at` 读回为 float，按文本比较会把整数旧值误判为修改）。
- 自然暂停证据：安装已提交、回执未结算时，调度器自身写入的停止属于自然推进，接收或拒绝都只结算原安装回执一次，暂停的账本与历史逐字节保持。这类停止包括复合监控末条单次规则错过宽限后停用（监控层没有运行状态，以规则自身的停止证据为准），以及单任务或规则达到已配置 `failure_pause_after` 阈值后的暂停或停用（须同时满足阈值已配置、连续失败数自安装后增加并达到阈值、最后一次为 failed/unknown）。开工前就结束的运行（单次计划排队超过已配置期限 `SCHEDULER_QUEUE_EXPIRED`、派发前 Skill 快照不可用 `SCHEDULER_SKILL_SNAPSHOT_UNAVAILABLE` 等）同样适用：复合规则的开工计数与开工时间只在真实开工时推进，这一语义不变；单次规则已耗尽、且安装后新记下终态（状态或错误码与安装快照不同），就是它的停止证据。暂停原因文字本身不是证据；本人暂停、启停或改定义都推进定义代次，仍按用户修改阻止。上一节“自然 tick 只改运行字段”据此更正为：自然 tick 只改运行字段与上述停止状态。

## 2026-11-19 M39 调查只读与后验目录身份

- 调查 run 在预约时保存 `effect_policy="read_only"`，首次后台回合、S11 续跑和既有调查记录从同一运行事实接入工具裁决。裁决使用归一化参数和已登记的工具策略。合规的写操作提案进入原审批链，调查轮的审批重放保留 `INVESTIGATION_READ_ONLY_REJECTED` 与 `not_started`，由独立授权回合承担修复。
- 启用产物后验的 run 在首次启动事务保存 `execution_root_ref` 的规范路径、设备与 inode。后验在读取前后核对身份。启动时不能确认目录、后验无法读取身份或目录被换代时，报告 `unknown` 和 `POSTCHECK_ROOT_UNAVAILABLE`。旧运行只从显式 `execution.cwd` 读取根目录。
- 父提交的三个行为用例复现了首轮写入、S11 续跑写入和线程读错误后的目录误判。
- 3.12 与关闭 GIL 的 3.14t 各通过 7 项定向检查及 81 项调用方回归。调用方通过数与父提交一致。定向覆盖原审批回放、目录身份变更、旧显式目录和普通任务的写入。

## 2026-11-19 M49 调度历史定位与审计分页

- 调度历史先提交规范 JSONL，再在原投影事务中记录代次、字节偏移、行长度、状态与触发类型。状态、触发类型和时间条件在索引内筛选，按页复核命中的原账行。终态恢复会保留同一运行的多条定位记录，按原线程及领取代次选择最新的匹配回执。查找期间来源换代时，本轮结算停止。
- 旧调度索引由既有限额游标回填。回退到 M49 以前的版本前，先停止使用该调度历史投影的进程，再删除派生的 `<history>.index.sqlite3`。旧版下次打开时按六列格式重建，规范 JSONL 留作回放来源。
- 网关用原数据库内的 `history_publish` 记录发布序号，和九列历史行一起提交。续页固定首查范围、发布序号上界和排序键，普通追加只推进发布序号。来源换代或键修复撤销游标。旧版写入缺少序号时，由既有维护批次补齐。回填期间页面报告部分覆盖。网关索引含有待导出意图，回退时保留数据库。
- 定向回归覆盖稀疏筛选跨过 200 条较新记录、终态定位的实际读取字节、100 次追加后的续页、来源轮替、旧版九列写入及调度索引回退后六列写入。

## 2026-11-19 M60：跨进程让出与调度重试证据

S11 保留本进程的车道计数。其他进程通过同 owner、同会话的已准入网关请求发现排队用户。多进程准入侧只发布活跃请求定位，读方复核原预约与队列内容。停放记录保存原唤醒编号，恢复先按原任务和唤醒编号登记同一后继，再沿既有收口释放本片。重复恢复复用已发布后继。

单次调度重试带上原运行的幂等键、已确认回执、失败阶段和可重执行事实。后验失败复用原目标结果和冻结执行根。投递先按原操作键查回执，沿原准入和完成事务记账。未确认的操作结果禁止自动重试，旧记录沿原重试规则读取。

验收覆盖两个解释器上的跨进程准入、停放后重放、已送达回执按键复用，以及原目标结果的后验重试。

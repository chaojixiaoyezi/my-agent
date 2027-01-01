# 产品持久数据的保留策略（盘点与方案，部分落地）

## 2026-10-29 e905 sol-2 Round 2 修复状态

当前默认维护已消除 owner 类别的悬空绑定：配额对账和 Gateway 终态副本封存仍由原领域入口执行；其他由专门模块负责的类别执行显式、有界的 `preserve_only` 锚点元数据核验。核验不递归、不读取内容、不删除；回执 `complete=True` 只表示该次保留检查结束，同时明确 `content_verified=False`、`deleted_items=0`。host 级 `global_indexes` 仅标记 `coordinator_deferred`，不借 owner 身份越权处理。

调度片在适配器动作前、返回回执提交游标前复核规范 maintenance 状态的 `(schema_generation, maintenance_epoch)`，最终状态落盘再 CAS；状态保持未知字段，成功提交递增 epoch。与原维护锁配合，不代表所有业务领域写者已采用统一新事务。C/W、坏策略及 legal hold 原拒绝/延期规则不变。

配额后台缓存改为 16 owner 有界 LRU；未完成游标保存确定性相对路径、部分累计值、epoch、起始时间、根身份和修订。内存淘汰/重启可从有效游标恢复，完成才发布最终统计。默认入口可设置配额条目/毫秒预算，缺省 256 项/10 ms；时间仍为合作式预算，排序可能重新枚举目录，不能声称慢文件系统调用有硬截止。归档默认依旧保留 canonical 松散原件，不批准生产删除。

十二文件聚焦回归与严格门禁见 `TESTS.md` Round 2。下方 Round 1 的“单扫描栈/其余未绑定”是历史状态，本节替代该部分；大 owner verified-delta、全写者 fencing、全 reader 切换、跨机协调、生产端到端验收仍未完成或未验证。

## 2026-10-29 e905 sol-2 Round 1 局部状态补充

本段只描述当前候选工作树，不改变下文历史盘点或原领域删除权威。`home_retention.py` 已登记 31 类 `StorageKind` 元数据；`owner_maintenance.py` 的调度片接收显式 adapter，按 item/byte/deadline 分配剩余额度，已确认提交才推进来源游标，未知效果停止同拍，未绑定类别明确保留为 partial。普通默认维护周期现接入**两个真实 adapter**：原 owner 配额锁下的有界后台对账、原 Gateway 请求结算门下的旧终态副本封存。其余 29 类未接齐，C/W transition 没有逐写新协议时明确延期，不旁路原权限。

原 `maintenance.json` 保留未知扩展及 R1 检查；只有已接线 adapter 的待续责任触发下一拍，单纯未接线仍报告 partial、但不制造立即忙循环。legal hold 不封存，坏策略不执行这两个新写者。原保留策略、引用保护、请求权限及 transition/CAS 不由登记表替代。

Gateway 段/manifest/SQLite 定位与 JSON fallback 已有局部实现，但默认 `remove_loose=False`：**保留全部原件，不减少生产 canonical inode**，全 reader 尚未切换，不批准低层删除 API 用于生产。配额预留/实际结算和后台观察账已实现，但大 owner 的前台新鲜核对超预算仍拒绝增长，不能把后台旧账当任意外部写者闭合证明。时间/字节仍是合作式预算，原维护前置阶段、去重/磁盘慢调用、跨进程恢复和严格总预算尚未闭合，测试通过不证明全部增长目录已有有界清理。没有对生产 home 运行维护、迁移或升级 R2。

RD-01 的未接线 `common/rotating_log.py` 和专用测试已物理退役，历史表格里提到该模块仅为当时盘点证据，不是当前入口。详细验证、强杀/坏索引/并发链接替换等未验证范围见 `TESTS.md` 同日 Round 1 节。

状态：**部分落地**（2026-09-29 按 R4 上线后的代码与生产首跑核对，见第 8 节；第 1–7 节保留 09-28 的原始盘点，不逐段改写）。本文最初只做只读盘点和方案方向，不改产品代码。盘点基于 main `54880f8e9` 的源码，测量对象是本机生产 home
（`~/.my-agent`，2026-09-28 下午数据盘写满后）。

## 1. 范围与方法

- **代码侧**：从源码逐处找持久写入点，每处给出规范路径、写入方（`文件:行号`，相对 `agent_py_agent/agent/`）、增长驱动、现有清理。
- **测量侧**：只用 `du -sk`、`du -k -d 2` 和 `find -type f` 计数，每条命令都带超时；只读元数据，**不打开任何文件，不读会话或记忆正文**。
  目录名里的 owner 编号在本文一律写成模式。
- **路径简写**：
  - `O/` 表示 owner home，即 `owners/local/main/` 或 `owners/providers/<渠道>/{users,groups}/<id>/`（`user_space/owner_resolver.py:196`）；
  - `WS/` 表示 `O/workspace/runtime/workspaces/<cwd>-<sha12>/`，每个客户端工作目录一份（`user_space/runtime_paths.py:72`）；
  - `GW/` 表示 `owners/local/main/workspace/runtime/services/gateway/`，是全部 owner 共用的 Gateway 请求队列。
- **不在本文范围**：`releases/`（24.12 GB，发布备份，另行处理，源码里没有写入方）。测试方写入的证据目录只列出大小，
  不是产品数据：`testbox-backups/` 0.25 GB、`scale_evidence/` 0.13 GB、`test-evidence/` 0.10 GB、`decision-evidence/` 0.09 GB。

## 2. 总览：生产 home 里产品自己写的数据约 20 GB

| 位置 | 大小 | 文件数 | 说明 |
| --- | --- | --- | --- |
| `owners/local/main/`（管理员 home） | 约 17.1 GB | 约 145 万 | 大头都在这里，见第 4 节 |
| `owners/providers/*/users/*`（28 个 owner） | 0.44 GB | — | 多数是历史验收建在生产 home 里的测试 owner（`release-validation`、`tui-*` 等） |
| `global_index/` | 0.91 GB | 11 | `active_tasks/agents/runs.jsonl`、`owners.jsonl` 四个只追加索引 |
| 根目录 `memory_archive/snapshots/` | 0.87 GB | 11,738 | 旧布局遗留，只在 owner home 缺失时回退写入 |
| `system/backups/` | 0.08 GB | 31,356 | 记忆迁移备份 |
| 根目录 `workspace/tasks/` | 0.08 GB | 25,412 | 旧布局遗留 |

## 3. 现有保留机制

- **owner 保留服务**：`MemoryRetentionService`（`memory_store/retention_scan.py`、`retention_apply.py`），策略在 `O/retention.json`。
  - 触发方：只在 Gateway 运行时由维护线程触发（`cli/gateway_loops.py:1188`），每 `owner_maintenance_scan_interval_seconds`（默认 60，
    0 表示关闭）扫一轮，每个 owner 再按 `maintenance_interval_seconds`（默认 86400）节流（`user_space/owner_maintenance.py:33-97`）；
    也可以手动跑 `home-retention --apply` 或 `memory retention apply`。
  - 做法：按文件 mtime 或任务、线程的 `updated_at` 判断年龄，目录先移到 `O/trash/retention/`，再按 `trash_days` 删除。
  - 键与默认值（`memory_store/retention_models.py:32-48`，0 表示该类关闭）：

    | 键 | 默认 | 键 | 默认 |
    | --- | --- | --- | --- |
    | `conversation_days` | 365 | `completed_task_days` | 365 |
    | `audit_days` | 180 | `subagent_scratch_days` | 30 |
    | `daily_days` | 365 | `tool_output_days_after_terminal` | 30 |
    | `compact_days` | 365 | `rejected_candidate_days` | 30 |
    | `curator_run_days` | 90 | `cache_days` / `tmp_days` | 30 / 7 |
    | `trash_days` | 30 | `legal_hold` / `maintenance_enabled` | false / true |

  - **2026-10-25 候选范围更新**：`rejected_candidate_days` 默认 30 天，适用于
    `RETENTION_ELIGIBLE_CANDIDATE_STATUSES = CANDIDATE_STATUSES - {"promoted"}`，即所有未晋升状态，
    包括 `pending_review`、已 `approved` 但未晋升、`blocked_*`、`observed`、`rejected`、`expired`、`superseded`。
    按候选 `updated_at` 严格早于截止时间规划清理，执行前重核原版本及年龄；**版本绑定墓碑仍保留**，
    不清理已经 `promoted` 的候选，也不因此删除其正式记忆。该键属于 owner 的 `retention.json`，
    不是 `AgentConfig` 中新增的 `memory_retention_rejected_candidate_days` 参数；`0` 仍表示关闭该类清理。

- **进程会话出生身份的升级兼容（2026-10-25）**：新 POSIX `ps` 探针固定 C locale，但原记录中的
  本地化 `host:` 指纹不能因语言变化就被当作 PID 复用。`process_registry._birth_token_matches` 先精确比较；
  仅非 Windows、两端均为 `host:` 且旧值不能按 C 样式日期解析时，才关闭 stdin 并在继承原生 locale 的
  有界 `ps` 探针中复核同一 PID。C 样式识别采用固定英文星期/月及纯数字日期校验，不临时切换全局 locale；
  两端只在比较时同时归一空白，兼容旧 `strip()` 留下的单数字日期双空格。
  存活、终止、缓存句柄、树快照、子代理取消观察（`subagents/cancellation_hosts.cleanup_runner_stop`）
  与完成通知快路径（`conversation/process_events._managed_instance_still_live`）共用此门，
  **不盲目改写持久 token**；不同文本的缓存/存储指纹必须同时绑定新采集的规范出生观察，不能把缓存值当作
  当前内核事实而复用旧 Popen。原生复核成功的精确三元组 `(pid, expected_birth_token, current)` 记入
  进程内有界 FIFO 等价缓存（`_LEGACY_BIRTH_EQUIVALENTS`，上限 `_LEGACY_BIRTH_CACHE_MAX_COUNT = 256`），
  避免升级过渡期每拍重复派生 `ps`；失败与不匹配一律不入缓存，每拍仍先核验 PID 存活、非僵尸与当前出生观察。
  拒读、超时、非零退出或空观察保持未知，不能证明旧实例已终止，也不能授予发送信号资格；
  `proc:` 和 Windows ticks 保留精确比较。定向回归在 `test_process_completion_events.py`，
  原生 macOS、Linux、Windows 的实机结果与受控测试分开报告。
  **算法前提与未覆盖项**：原生输出比较仍假定继承的 locale 与旧捕获时一致。如果 locale 本身也改变，
  非空但不同的日期文本不一定代表 PID 复用；当前指定算法尚未覆盖这一情形，不能宣称任意 locale 迁移安全。
  是否将这种跨语言歧义统一保留为未知，需集成者另行裁定，不在本次盲目迁移旧存储或新增身份权威。

- **写入时自带上限**（与保留服务无关）：
  - `O/data/decision/outcomes.jsonl`：1000 行（`conversation/decision_outcome_log.py:25`）；
  - `O/data/decision/reach_counts.json`：按小时分桶，保留 7 天；
  - `O/data/context/calibration.json`：上下文校准比值缓存，最多 32 个分词身份，只有数字（2026-09-30）；
  - `O/memory/ops.jsonl`：4096 行；
  - 长期记忆：超过 2000 条时削到 1200 条；
  - `data/verification/evidence.sqlite3`：每个任务根 100 条、30 天、总共 1 万条；
  - skill 学习账本：2000 条，最多 5 个版本；
  - 设置变更记录：500 条；
  - 渠道投递记录：7 天；
  - 后台进程会话：保留最近 128 个。
- **其它**：`O/quota.json` 的 `max_disk_mb` 默认 0，即不设磁盘上限。
  （注：`log_analysis_config.yaml` 已于 2026-10-01 删除——死配置，其 `source_retention_days: 30` 无任何 Python 代码读取。）

## 4. 按大小排序（管理员 home 与全局，产品写入）

“只增不减”指代码里找不到任何删除、裁剪或轮转；“机制过松”指有保留机制，但在当前数据上基本回收不到东西。

| # | 规范路径 | 大小 | 写入方与增长驱动 | 现有清理 | 判定 |
| --- | --- | --- | --- | --- | --- |
| 1 | `O/tasks/<date>/<slug>/`（旧版任务工作区，含模型按提示创建的文件） | 8.30 GB，约 70 万文件，56 个日期目录 | `user_space/run_workspace.py:445` 与文件工具；每个任务 | `completed_task_days` 365，只认带已完成 `work/state.json` 的目录；子代理草稿 30 天；终态后工具输出 30 天 | 机制过松；最大的几个目录是用户任务里克隆或下载的项目（单个 3.0 GB、1.3 GB、1.1 GB），属于用户交付物 |
| 2 | `WS/local_store/`（`local.db` 1.12 GB、`events.jsonl` 0.71 GB、`files/` 0.08 GB） | 1.92 GB | `local_storage/records.py:268`、`events.py:99`、`gateway_parts/logging.py:65`；每个 Gateway 请求和事件 | 有 `reset()` 但没有调用方 | 只增不减 |
| 3 | `O/memory_archive/snapshots/context_bundles/<date>/<request>.{json,md}` | 1.90 GB | `user_space/context_bundle.py:205`；每轮一份（`auto_save_memory` 开启时） | 无 | 只增不减 |
| 4 | `O/agents/<run>/`（子代理目录） | 1.30 GB，约 49 万文件，13.3 万个条目（13.17 万个超过 90 天） | `subagents/services/persistence/service.py:589`；每次子代理保存 | 无 | 只增不减 |
| 5 | `global_index/{active_tasks,active_agents,active_runs,owners}.jsonl` | 0.93 GB（338/271/269/51 MB） | `user_space/home_indexes.py:200`；每次引用变化追加一行 | 只有手动 `home-index-rebuild --apply` 会压缩 | 只增不减 |
| 6 | 根目录 `memory_archive/snapshots/` | 0.87 GB | `user_space/context_bundle.py:232` 的回退路径；只在 owner home 缺失时写 | 启动时只删空的旧目录（`user_space/home_layout.py:245-272`） | 旧布局遗留，只增不减 |
| 7 | `O/data/workspaces/<cwd>-<hash>/`（2631 个，结构同 `WS/`；1252 个以测试函数名 `test_*` 命名，另有 `workspace`、`fixture_project` 等，是早期测试未隔离 home 时写进来的） | 0.80 GB | 当前源码没有写入方（运行时工作区已改到 `workspace/runtime/workspaces`） | 无 | 旧布局遗留 |
| 8 | `WS/conversations/messages/<thread>.jsonl` | 0.44 GB | `conversation/store_messages.py:253`；每个用户轮和助手输出片段 | `conversation_days` 365，整条线程不活跃才移走 | 机制过松 |
| 9 | `O/runs/<date>/<sha24>/`（新版运行与任务工作区） | 0.41 GB，44,452 文件 | `agent_core/run_task_workspace_writer.py:539`、`user_space/run_workspace.py:95`；每个晋升为任务的轮次 | 只删没动过的空脚手架（`run_workspace.py:104`）；保留扫描只看 `O/tasks/`（`retention_scan.py:280/342/405`） | 只增不减 |
| 10 | `WS/subagents/daily/<date>/events.jsonl` 等 | 0.26 GB | `memory_archive/daily_ledger.py:55`；每次子代理派发 | 无 | 只增不减 |
| 11 | `O/blobs/tool_outputs/{*.json,index.jsonl}`（`index.jsonl` 0.18 GB） | 0.23 GB | `memory_archive/tool_output_externalizer.py:237,314`；每次工具调用一行索引，大输出一个文件 | 无 | 只增不减 |
| 12 | `WS/conversations/display_archives/` | 0.18 GB | `conversation/display_archive.py:36`；每次展示归档 | 无；线程被移走时也不跟着走 | 只增不减 |
| 13 | `O/runtime.db` | 0.14 GB | `runtime_db/`；每个运行、每次工具调用写事件、操作和尝试 | 只删锁和唤醒队列两类行，不做 VACUUM | 只增不减 |
| 14 | `GW/requests/{done,failed,terminal}/`、`responses/`、`gateway_requests.jsonl`、`input_receipts/` 等 | 0.13 GB，11,331 文件 | `gateway_parts/recovery.py:938-1010`、`io.py:477,528,594`；每个请求 | 无；`gateway.log` 也不轮转（`common/rotating_log.py` 只有测试在用） | 只增不减 |
| 15 | `WS/conversations/agent_transcript_events/<run>.jsonl` | 0.12 GB | `conversation/agent_transcript.py:34`；每个子代理事件 | 运行结束时单个文件裁到最后 1024 行，文件本身不删 | 只增不减（文件数） |

另外还有一批量小、但同样只增不减的位置：

- **记忆与运行事实**：`O/memory_archive/{runtime_facts,tokens,task_progress,compact_applies}`、`O/memory/hooks/`（`storage.py:160` 的
  `enforce_retention` 没有调用方）。
- **审计与日志**：`O/logs/audit/audit.jsonl`、`O/audit_log.jsonl`（见缺口 7）。
- **审计类运行工作区**：`O/audits/<audit_id>/`，与 `O/runs/` 同为运行工作区根，不是日志（见缺口 1）。
- **个人与身份数据**：`O/media/input/`、`O/persona/{versions.jsonl,backups/}`、`identity/**`、`O/sessions/`。
- **调度、监听与协作**：`O/data/scheduler/history.jsonl`、`O/watch_state/` 的归档（按设计永不删除）、
  `O/{capability_requests,temporary_grants}/`（只标过期不删）、`WS/collaboration/**`。
- **其他清理留下的尾巴**：会话 `.ledger_archive/`、长期记忆的 `*.archive.jsonl`、插件更新后被替换的旧包。
- **旧布局遗留的空会话目录**：`O/conversations/`、`O/data/conversations/`，两处都是空目录，没有保留机制，随旧布局一次性迁移处理（第 6 节第 5 条）。
  - 当前源码没有产品写入方。会话存储只建在两个规范位置：`O/workspace/runtime/workspaces/<scope>/conversations`
    （`user_space/runtime_paths.py:128-133`）和 `O/compact/conversations`（`user_space/home_layout_v2.py:75`）。
  - `O/data/conversations/` 建于 06-01，与当时的默认会话目录吻合：`conversation_workspace` 默认值 `data/conversations` 由 `4685bf62e`
    在 05-26 加入，`ba3b1537e` 在 06-04 删除。
  - `O/conversations/` 建于 09-24 20:03，只有 16 个空子目录，形态与 `ConversationStore` 新建时一致（只建空子目录、不写文件）。当前源码里
    只有验收脚本 `agent_py_agent/scripts/b_acceptance/curator_failure_evidence.py:85,123` 会在所给 home 下这样建，按设计应传隔离 home。
  - 唤醒发现仍把这两处当作历史形态扫描（`owner_wake_discovery.py:63-68`），迁移时一并确认是否还需要。

## 5. 现有机制的缺口

1. **保留扫描只看旧布局**：`completed_task_days`、`tool_output_days_after_terminal`、`subagent_scratch_days` 只扫 `O/tasks/`，
   实际只清旧布局。新的运行工作区有两个根，走哪个由 `conversation/workspace_paths.py:16-18` 的 `durable_work_root` 按工作类型决定：
   - 审计类工作写 `O/audits/<audit_id>/`（同文件 `:21-25`），由 `conversation/audit_lifecycle.py:293` 激活，同样带 `work/state.json`；
   - 其余运行写 `O/runs/<date>/<sha24>/`（`agent_core/run_task_workspace_writer.py:551`，这里直接取 `owner_runs_dir`，与上面是同一个根）。

   同文件的 `validated_durable_work_path`（`:30-55`）已经列出全部持久工作根：`O/runs/`、旧的 `O/tasks/` 和 `O/audits/`。保留扫描的根列表
   应当从这个权威推导，不在扫描里另写目录。2026-09-28 裁定：`O/runs/` 与 `O/audits/` 都纳入 `completed_task_days`（365 天）；
   `tool_output_days_after_terminal` 两个根都暂不扩，实现另行提交。
2. **没有 Gateway 就不清理**：保留只在 Gateway 维护线程里跑，纯 CLI 使用或 Gateway 长期不开时不会自动执行。
3. **审计清理命令指错文件**：`audit-log --cleanup` 按裸配置组路径（`cli/audit_log_cmd.py:108-131`），解析成当前目录下相对的
   `data/audit/audit.jsonl`（`audit/paths.py:16`），而不是 `O/logs/audit/audit.jsonl`。
4. **`compact_days` 可能删掉仍在用的检查点链**：按 mtime 删除，一个仍活跃、但 365 天没压缩过的线程会丢掉检查点链，
   之后读取失败（`conversation/compact_checkpoint.py:226`）。
5. **移走线程会留下孤儿**：移走时跳过 `model_usage`、引导索引、`display_archives`、压缩检查点和锁文件。
6. **生产 home 里积累了测试数据**：28 个 provider owner 中多数来自历史验收；`O/data/workspaces/` 里 1252 个工作区以测试函数名命名，
   是早期测试没有隔离 home 时写进来的。owner 生命周期没有“移除测试 owner”的入口。
7. **审计保留扫的不是审计日志**：`audit_days`（默认 180）只扫 `O/audit/*.jsonl`（`memory_store/retention_scan.py:168`，
   `owner_audit_dir` 见 `user_space/home_layout_v2.py:264`）。这个目录放的是主代理每轮的记忆归档原始事件
   （`agent_core/_finalization_service.py:212-217` 调 `memory_archive/storage.py:48-50,112`），也是 Curator 的输入
   （`memory_store/curator_inputs.py:433`）。审计日志本身不在其中：
   - `AuditLogger` 写 `O/logs/audit/audit.jsonl`：`audit_log_path` 默认是空串（`agent_py_agent/config/agent_config.yaml:652`），
     启动时由 `user_space/runtime_paths.py:97-102` 注入 `owner_logs_dir/audit`，写入在 `audit/logger.py:70`；
     每条还复制一份到 LocalStore 事件（`audit/logger.py:122-128`），随第 4 节第 2 行的 `local_store` 一起只增不减；
   - owner 审计账本 `O/audit_log.jsonl`（`user_space/home_layout_v2.py:281`），保留服务自己的执行记录也写在这里
     （`memory_store/retention_apply.py:445`）。

   这几处都没有自动清理，`audit_days` 对它们不生效。唯一的入口是手动 `audit-log --cleanup`（`cli_audit_cleanup_days` 默认 90，
   `settings/config.py:529`），而它也指不到 `O/logs/audit/audit.jsonl`：见缺口 3；2026-09-28 的修复改成按 owner home 解析，
   但默认值仍落在 `O/data/audit/`。方向：审计类数据按写入端的规范路径登记进第 6 节第 1 条的登记表，扫描不再另写一份目录。

## 6. 通用保留方案方向（不写专项分支）

以下是方向，不是实现承诺；落地前各项另行评审。原则沿用开发铁律：一个概念一个权威位置，判断只看结构化事实（路径登记、
终态、引用、mtime），不按文件内容或自然语言判断；默认先移入回收站，再过期删除。

1. **一张存储登记表，一个保留权威**。
   - 每类持久数据在一处声明：根路径模式、年龄来源（mtime、终态时间或 `updated_at`）、终态判定、引用保护、动作（进回收站、
     删除、压缩或轮转）、对应的 `retention.json` 键。
   - `MemoryRetentionService` 按登记表通用执行，不再为每种目录写一段扫描代码。第 5 节缺口 1 的根因就是扫描写死了一个目录。
2. **只追加的日志与索引，按段轮转或整理压缩**。
   - 适用于 `global_index/*.jsonl`、`local_store/events.jsonl`、`gateway_requests.jsonl`、`blobs/tool_outputs/index.jsonl`、审计日志。
   - 做法：写满或过期就切段；索引类定期按“当前有效行”重写。`home-index-rebuild` 已有的压缩逻辑可以挪进维护线程，
     Gateway日志应沿现有logging与维护入口使用专用适配；`common/rotating_log.py`未接入生产，已在2026-10-29 e905 RD-01退役，不再建议接回。
3. **每请求、每运行的快照与记录，终态后按天数保留**。
   - 适用于上下文快照、`runtime_facts`、Gateway 的 `done/terminal/failed/responses`、`agents/`、`runs/`、子代理 `daily/`。
   - 规则：终态后过 N 天清理，N 走配置，并且只清没有被结构化引用的项（被任务、线程、pin 或 refs 引用的保留），
     避免拆断恢复链；缺口 4 也按“是否仍被引用”判断，不按 mtime。
4. **SQLite 库：行级保留加定期整理**。`runtime.db`、`local.db` 对终态行按天数删除，维护时做增量整理（VACUUM），
   避开正在持有的租约和锁。
5. **旧布局遗留一次性处理**。根目录 `memory_archive/`、`workspace/`、`O/data/workspaces/`、`system/backups/`，以及空的
   `O/conversations/`、`O/data/conversations/`：由迁移命令先确认不再被引用，再进回收站；不自动静默删除。
6. **用户交付物不自动删，改为可见和提示**。`O/tasks`、`O/runs` 里的项目文件属于用户数据：
   - 默认不按时间删；
   - 在设置页、TUI 和 IM 提供“存储占用”视图和一键移入回收站；
   - `max_disk_mb` 给出有意义的默认提醒值，只提醒、不拦截。
7. **不依赖 Gateway 运行**。维护入口同时挂到 CLI 启动或轻量调度上（有节流），缺口 2 随之消除。
8. **磁盘压力兜底**。可用空间低于阈值时，先触发一次维护，再在 TUI 和 IM 醒目提示；不因磁盘压力删除用户交付物。
9. **测试数据与生产 home 分开**。验收与测试一律使用隔离 home；为已经混入的测试 owner 提供带确认的移除命令。

## 7. 待决问题

- 各类数据的默认天数（快照、Gateway 记录、子代理目录）取多少，需要结合恢复与审计需求决定。
- 用户交付物的“存储占用”视图放在哪个入口（设置页、`/status`、IM 命令），以及回收站的恢复方式。
- 登记表放在 `settings` 还是 `user_space`，以及它与参数中心（`PARAMETER_CENTER.md`）如何分工。

## 已知设计残留（2026-09-29 记录，本次不改逻辑）

- **subagent_scratch 不看父任务是否已结束**：判定只看子代理自身的终态与时间。父任务仍在运行时，
  它下面早已结束（超过 `subagent_scratch_days`，默认 30 天）的子代理，其
  `inbox` / `outbox` / `compactions` / `artifacts/tool_outputs` 仍会被移入回收站
  （`final_report` 不动，回收站内 30 天内可恢复）。这是本次保留的既有行为，只在此写明。
- **所有恢复材料扫描都按规范根与规范深度**：`runs/<date>/<key>` 与 `tasks/<date>/<slug>` 第二层、
  `audits/<audit_id>` 第一层，由 `workspace_paths.canonical_task_root` 统一判定；非规范深度的
  「像任务」目录一律不算任务根（2026-09-29 起 tool_output 与 subagent_scratch 两处也套用）。

## 8. 落地状态（2026-09-29 核对：代码按 main `89af6b07a`，生产按 step16i 首跑）

核对只看源码和生产结构化字段（`O/data/maintenance.json`、`O/audit_log.jsonl` 里的 `owner_retention_applied`），不读正文。
「待定」表示没有排期、没有裁定，新想法只记在这里和台账，不开工。

**已落地**（R4 owner 保留重做，step16h/16i 上线；global_index 压缩与向量缓存回收同批）：

- 维护入口 `user_space/owner_maintenance.run_owner_retention_if_due`：Gateway 的 owner 维护线程每 60 秒扫一遍
  （`owner_maintenance_scan_interval_seconds`），每个 owner 到期（`maintenance_interval_seconds`，默认 86400）才跑。一次维护依次做：
  保留 apply、文本向量缓存回收（`text_vector_cache_reclaimed`）、global_index 压缩。结果写 `O/data/maintenance.json`
  （`owner-maintenance.v1`），每次 apply（包括拒绝）在 `O/audit_log.jsonl` 追加一条 `owner_retention_applied`。
- 缺口 1 的一半：`completed_task_days`（365 天）扫描 `O/runs`、`O/tasks`、`O/audits` 三个根，按
  `workspace_paths.canonical_task_root` 的规范深度认任务根（`retention_scan._recovery_roots` / `_iter_task_states`）。
  结构化终态加天数后整棵移入回收站。
- 2027-01-01 起 `O/tasks`、`O/runs` 由通道 `task_workspaces`（`user_space/old_work.py`）收，不再等全户引用扫描（大账号上永远扫不完，
  实际一个也没清过）。规则：
  - 天数取 `completed_task_days`：没改过（365）按 90 天，改过的照改过的，0 是一直留着。
  - 只有目录没有文件的直接去掉（本机主账号 1.1 万个宿主建的任务夹里九成多是这种）。
  - 有文件的先挪到同级 `unused-trash/<收走日期>/<原日期>/<名字>`，满 `trash_days` 后挪进 `O/trash/unused-trash` 分片删除；
    挪了哪些，在本人最近用的聊天里随下一次回复提示。代理能把它挪回原处，挪回后重新计时。
  - 证据：任何文件的改动时间、读取时间（只有 Linux 默认挂法会记；`noatime` 和 macOS 上有文件的任务夹不动），目录改动时间，
    任务夹自己的状态时间。有一个在天数以内就不动。
  - 也不动：定时任务、技能、固定脚本、说明、长期记忆里写着它的路径；有程序开着它（`/proc`）；它的运行记录没了结
    （被打断、等人回答；定时任务以调度账为准）；法律保留。
  - 每个日期夹满天数时看一次，留下的每 30 天再看一次；每拍 75 毫秒，大树记住位置下一拍接着看。
- 错误隔离：只有策略级错误（`POLICY_INVALID`、`POLICY_UNREADABLE`、`CANDIDATES_UNREADABLE`）或法律保留才整次拒绝执行；
  `TASK_STATE_INVALID` 这类路径级错误只剔除与出错子树重叠的动作（`retention._without_errored_subtrees`），其余照常执行。
- 缺口 3：`audit-log --cleanup` 按 owner home 解析到写入端同一个 `O/logs/audit/audit.jsonl`。
- 缺口 7 的一半：原来扫错目标的 `audit` 类别（`O/audit/*.jsonl` 是记忆归档原始事件，Curator 要读）已停用，`audit_days` 暂不生效，
  不再误删。
- 方向 2 的一部分：global_index 的 active_tasks / active_runs / active_agents / owners 四个只追加索引，在维护里按 key 重写压缩
  （`home_index_compact`）：文件不小于 64 MiB、且不小于上次压缩后大小的 2 倍、距上次压缩满 6 小时才动。
  2026-11-30（WB-P1）起压缩只有一个宿主级压缩者 `run_global_index_compaction_slice`（状态与选举锁在
  `global_index/compaction_lane.json`），由 Gateway 维护拍与 CLI 维护入口分页推进，四份文件都覆盖；各 owner 的 `global_indexes`
  通道只做本 owner 的引用对账。
  生产首次压缩（09-29 03:57，owner `5324eb9ef8b6` 的维护）：三份索引 355/282/284 MB → 41/56/55 MB，读取侧逐 key 核对 0 差异，派发未受影响
  （证据 `~/.my-agent/releases/step16i-df0114f2/first-maintenance/`）。
- 首跑积压的处理方式：`tmp`（7 天）、`cache`（30 天）、`curator_run`（90 天）、`daily`（365 天）、`compact`（365 天）按 mtime 直接删除；
  子代理 scratch（30 天）在父任务状态可读、未被保留、子代理自身结构化终态时移入回收站；回收站按 tombstone 的 `moved_at` 满 30 天清除。

**部分落地、剩余待定**：

- 缺口 1 的另一半：`tool_output_days_after_terminal` 与 `subagent_scratch_days` 仍只扫旧版 `O/tasks`（09-28 裁定「工具输出暂不扩」）。
- 缺口 7 的另一半：真正的审计日志 `O/logs/audit/audit.jsonl` 只能手动 `audit-log --cleanup`（`cli_audit_cleanup_days` 默认 90），
  `O/audit_log.jsonl` 与 LocalStore 里的审计事件副本没有任何清理。
- 方向 3：只有 `O/runs`、`O/audits` 经 `completed_task_days` 覆盖；上下文快照、`runtime_facts`、Gateway 的 done/terminal/failed/responses、
  `O/agents`、子代理 `daily/` 仍没有保留规则。另外 `completed_task_days` 是连用户交付物一起整棵移入回收站，与方向 6「交付物不自动删」
  不一致（09-28 的裁定如此，365 天后才触发），待定。

**未做（待定）**：缺口 2（维护仍只由 Gateway 触发；手动入口 `home-retention [--apply]`、`memory retention plan|apply` 只跑保留，
不做向量缓存回收、索引压缩，也不写 `maintenance.json`）、缺口 4（`compact` 仍按 mtime 删，没有引用保护，活跃线程的检查点链仍可能被拆断）、
缺口 5（移走线程的孤儿文件）、缺口 6（没有移除测试 owner 的入口）；方向 1（存储登记表）、方向 2 的其余文件（`local_store/events.jsonl`、
`blobs/tool_outputs/index.jsonl`、审计日志、`gateway.log` 轮转）、方向 4（SQLite 行级保留与 VACUUM）、方向 5（旧布局迁移）、方向 6（占用视图，
`max_disk_mb` 种子仍是 0）、方向 7（不依赖 Gateway）、方向 8（磁盘压力触发维护）、方向 9 的移除命令。

**已知残留（2026-09-29 核对时发现，待定，不改代码）**：

- （**已修，基于 step16l、待合并，分支 `claude/9b-maintenance-apply-outcome`**）`owner_maintenance._maintenance_status` 只要 `load_errors` 非空就记
  `policy_unavailable`，哪怕路径级错误已被隔离、其余动作都执行了，`last_success_at` 也因此不前进。修法按持久化字段只加不改：
  - `status` 与 `last_success_at` 含义不变；
  - `maintenance.json` 新增 `apply_outcome`（`applied` / `refused` / `legal_hold`，只看 `report.applied` 与 `legal_hold`）、
    `isolated_error_count` 和 `last_applied_at`；
  - `MemoryRetentionReport` 新增 `isolated_errors`，由 `apply()` 随可执行计划带进执行器；
  - 审计事件 `owner_retention_applied` 新增 `isolated_error_count` 与 `isolated_error_codes`（按码计数，不含路径）；
  - Gateway 摘要 `[gateway-owner-maintenance]` 的 `failed` 改为只算整次被拒与执行期动作失败，另加 `refused` 与 `isolated`
    （摘要只打印、不落盘；持久化的 `status` 不变）。
  - 仍待定：`partial_failure` 实际到不了（失败动作同时会记一条错误）；/status、TUI 展示维护状况。
- 解析不了（坏 JSON）的任务 `state.json` 会被 completed_task 与 tool_output 两个扫描器各报一次 `TASK_STATE_INVALID`，这时错误条数
  不等于被隔离的子树数；按 (错误码, 路径) 去重待定。生产 local/main 那 355 条是能解析、只缺 status 的旧格式，tool_output 扫描器
  读得出就直接跳过，只由 completed_task 报一次，路径不重复（9a 诊断），所以那里的 355 就是 355 个文件。
- `retention_scan._tool_output_actions` 的「函数用途」注释写「含旧 tasks 与新版 runs 两个根」，实际只扫 `O/tasks`；
  `_recovery_roots` 的注释写「两个规范根」，实际返回三个。
- `AuditLogQuery.cleanup_old_entries` 先读、写临时文件再替换，全程不持追加锁（`io.jsonl.append_line_locked` 用的锁），
  手动清理期间新追加的审计行可能丢失。
- 回收站清除注释里说的「散落文件按 mtime 清除」没有实现，只清 tombstone 容器。
- 候选清理路径（`rejected_candidate_days` / `candidate_delete`）没有任何产品测试。09-29 把 `execute_retention_plan` 的候选阶段抽成
  `_apply_candidate_phase` 时，「候选结果被丢」这个变异只能靠草稿探针杀掉；补测试待定。

**生产首跑积压（09-29 21:39:50，证据 `~/.my-agent/releases/step16i-df0114f2/first-maintenance/` 第二节）**：
- local/main 审计事件 `applied=true`、`ok=true`，共 11742 个动作，执行失败 0，与 my-agent-4 的 plan 逐类对上：
  - tmp 直接删除 3581（约 77 MB）；
  - subagent_scratch 进回收站 8090（约 73 MB）；
  - tool_output 进回收站 25，另有 46 条执行时目标已不在（missing）。
- 355 条 `TASK_STATE_INVALID` 的子树被隔离、没有动。9a 诊断（`~/.my-agent/decision-evidence/task-state-invalid-20260929/`）：
  它们是 05-31 到 06-05 的旧格式 `state.json`（有运行身份与预留字段，没有 status 键），不会再增长，数据保留原样；要不要迁移待定。
- `maintenance.json` 仍记 `policy_unavailable`，这正是上面「已知残留」第一条的实例（修复后看 `apply_outcome=applied` 与
  `isolated_error_count`）。
- 另一个 owner（`86462b8c9517`）执行 146 个动作。
- 两个 owner（`93b8c3ffffb8`、`ebd40e6fc3ec`）的保留策略本身无效（`POLICY_INVALID`），每天整次拒绝执行。09-29 只读诊断：
  - 两份都是产品 05-31 种子写出的 `retention.v1`，不是手写；
  - 08-05 起卡在 v2 版本门；
  - v1→v2 迁移只挂在 Curator 执行前与手动 `memory migrate --apply` 上，两个 owner 长期不活跃、Curator 从没到期，所以一直没升级。
  - 处理（3a 裁定）：`93b8c3ffffb8`（local/users，测试名）已于 09-29 22:01 用产品 `_migrate_retention_policy` 只迁移这一个文件，
    原 v1 备份在 `first-maintenance/v1-policy-migration/`；`ebd40e6fc3ec`（feishu/users，像真实用户）不动，交用户决定。
  - 待定：不活跃 owner 不会自愈迁移，因为迁移只挂在 Curator 上。

## 9. 旧版任务状态文件：355 棵 `TASK_STATE_INVALID`（2026-09-29 只读诊断，待定、未落地）

诊断只读结构化事实：
- state.json 的键集合；
- timeline 的 `event`、`task_id`、`ts`、`status` 四个键；
- runtime.db 的 task_id；
- global_index 的 `task_id`、`status`。

没有读 `task.yaml` 和任何正文字段。证据在 `~/.my-agent/decision-evidence/task-state-invalid-20260929/`，有 `diagnosis.md`、`facts.json`、`tsi_facts.py` 三个文件。

**事实**：

- 来源：上一节首跑积压里，local/main 的 `O/data/maintenance.json` 中 `load_errors` 共 355 条。
  - 错误码全是 `MEMORY_RETENTION_TASK_STATE_INVALID`，message 都是 `structured retention state is invalid`。
  - 路径没有重复。
- 位置：全在旧版 `O/tasks/<日期>/<任务>/work/state.json`，都在规范深度上。
  - 目录日期 05-31～06-06。state.json 的修改时间是 05-31 08:19～06-05 21:46（PDT）。
  - 共 352 个不同的 task_id：有一个 task_id 出现在 3 个目录里，另一个出现在 2 个目录里。
  - 355 棵合计约 17.6 MB。
- 不满足的不变式：`retention_scan._task_actions` 要求 `task_id` 和 `status` 都非空。这 355 个文件都能解析，都有 `task_id`，但全部没有 `status` 键。
- 键集合：当时的 `work/state.json` 是「运行身份 + 预留」记录，不是状态机。分四组：
  - 257 个：`owner_home`、`owner_id`、`request_id`、`reserved`、`run_id`、`source`、`task_id`、`task_name`、`updated_at`、`version`；
  - 67 个：在上一组基础上多 `prompt_fingerprint`、`task_title`；
  - 28 个：有 `prompt_fingerprint`、`task_title`，但没有 `reserved`；
  - 3 个：在第二组基础上多 `child_run_ids`。

  `version` 都是 1，和现行写入方同号，所以靠版本号区分不了新旧。`updated_at` 有 352 个是 ISO 字符串、3 个是浮点，而现行合同是浮点秒。
- 不会再增长：现行 `run_workspace._task_state_payload` 建文件时就写 `status: "RUNNING"`。这批文件的修改时间都停在 06-05。
- 没有权威终态：
  - runtime.db 的 `tasks`、`task_runs` 表里，352 个 task_id 一个都没有；
  - 任务自己的 `timeline.jsonl`：351 棵没有本任务的 `task_workspace_synced` 状态事件，只有 `run_workspace_saved` 身份事件；另外 4 棵有状态事件，最后状态是 DONE×3、BLOCKED×1；
  - `global_index/active_tasks.jsonl` 是投影，只能作旁证：几乎全是 ACTIVE。

**裁定**（2026-09-29，3a 同意 9a 的诊断建议）：

- 数据保留原样。
  - retention 本来就把状态未知的任务整棵保护起来；路径级错误只剔除和它重叠的动作，所以这 355 棵不会被移动。
  - 代价是每次维护都会带上这 355 条错误。维护状态因此被记成 `policy_unavailable`，这是第 8 节「已知残留」第一条，由 9b 单独修，和这批数据无关。
- 不自动迁移，原因有三：
  - 状态不隐式兼容：缺 status 不能自动当成任何协议状态，更不能当成终态；
  - global_index（投影）和 timeline 都不是任务状态的权威位置，不拿来推终态；
  - 编出来的终态会让 `completed_task_days` 把整棵连同交付物移入回收站，等于未经确认就处理了用户数据。
- 不在 retention 里为这批目录开特例，不按目录日期、文件名或键集合放行，那样就成了专项合同。
  - 可选的通用改进：把 `TASK_STATE_INVALID` 里「缺 status」这一类拆成单独的码，方便分诊；保护语义不变。
- 要清理，只能做一次性的显式迁移，由用户拍板，目前未排期。做法：
  - 管理员命令先 plan，只列出清单；再 apply，apply 时复核文件指纹没有变化；
  - 每棵写一条结构化迁移记录：原路径、task_id、原键集合、迁移原因码、迁移时间、处理结果。处理结果比如标成 `ABANDONED`，或直接移入回收站并写 tombstone；
  - 迁移完成后，才按正常的保留窗口处理。

## F3 原任务维护写入（候选，2026-10-16）

`run_owner_retention_if_due` 继续维护唯一 `owner-maintenance.v1` 状态。多进程后台回合运输原请求短端口，每次写入同时重核原 RuntimePolicy 和完整维护状态字节CAS；策略或状态改变后明确报 `MEMORY_RETENTION_POLICY_CHANGED`，不能用旧扫描覆盖新状态。长扫描在事务外，真正删除、归档、权限收紧、rcb补收口和末状态分别使用同一个原回调；已发生的部分效果保留，不宣称整体回滚或自动重做。Worker不清全局共享索引，Count0维持原调用和状态路径。独立182项仅证明此组件，正式来源发现、C/W与物理停止另验。

## 2026-11-19 M17 候选索引分片与回收

候选账本将新的不可变 JSON 索引节点写到 `candidates.jsonl.records/<哈希前两位>/`。清单继续引用 `<sha256>.json`。候选写入、Curator 和 Skill 转移在发布清单前同步新建分片的父目录项，后续写入复用已有分片。候选读取和保留扫描先读分片，缺失时读旧平铺位置。旧节点在两次探测间被移走时复查分片一次，摘要或长度不符仍按读取异常上报。

留存执行在原候选账本锁内按 `retention_scan_slice_entries` 和 `retention_scan_slice_ms` 推进。旧节点通过目录句柄同树改名，未处理位置保存到现有留存游标，重复扫描可安全续进。回收遍历当前清单及状态和锚点子树。准备事务存在时保留整棵节点目录，待原恢复流程结束后再推进。已确认不可达的节点仍须满足 24 小时宽限，重新采用同一摘要会刷新证明所用的文件时间。需要即时清理的旧候选正文继续走原清理义务。

定向验收覆盖正常写入、分片目录同步失败后重试、混合布局、改名读窗口、单条预算中断续扫、坏分片、未决事务恢复前像，以及写者采用旧摘要时的并发回收。

## 2026-11-19 M44：留存通道原生目录续扫

- 工具输出及孤儿锁、会话任务正文、消息索引、HAMT 和 compact 活线程发现共用 `directory_page` 的原生续点。每次访问计入通道预算，包括因后缀、状态、引用或重放被跳过的条目。中断保留最早未决项的续点，一次完整遍历后递增 `cycle_generation`。
- 旧字典序续点在第一次有效扫描时重启。消息索引继续使用原宽限时间与锁内重标，回执给发现与清扫续点保留字节空间。工具锁清理复用原单叶试锁和身份复核。原来提供便携路径的通道在无 dir_fd 平台继续使用已有 no-follow 便携分页。
- 父提交在 1,000 项和 100,000 项目录取 7 项时分别访问了全部 1,000 项与 100,000 项。两个解释器的父版影响套件各通过 112 项。
- 转换后两种目录的前两拍各访问 7 项。3.12.13 和 3.14.3t（GIL 关闭）各通过定向 6 项、指定影响 113 项和补充工具输出留存 24 项。新增的会话任务引用复核用例验证了投影暂未追平时保留原候选续点。3.14t 的 G1/G2 组合通过 151 项，两版最终 G2 各通过 6 项。

## 2026-11-19 M45：投影、事件库和资产目录续扫

子代理投影、终态转录、本地事件库发现、资产修订辅助目录及进程会话回收共用
`directory_page`。回执对实际访问的条目计量，包括被筛掉的名称和便携后端重放。
旧字典序续点在首次续扫时重启，同一目录完整遍历后递增 `cycle_generation`。

子代理定位清理从发现开始使用同一截止时间，pin 投影、wake 读取和写入前核对
都受该截止时间约束。保护证据不完整时保留原对象；删改仍走原写门和锁内核验。
回归用真实的 50,000 项代理目录和可控时钟检查预算，再跨片重载游标，
核对跳过项也被计费、同一轮内每个目录只分类一次。

## 2026-11-19 M18 派工日志与控制回执

新派工日志按启动 ID 对应的 UTC 日期分片。启动回执和退出证明沿用同一个绝对日志路径。留存分片先消费旧平铺日志，再按日期从旧到新扫描。仍需同时核对退出、输出句柄已释放和原业务尝试已结束。超过保留窗口的空分片随扫描退役。

控制回执继续使用平铺路径。`gateway_control_operation_retention_days` 默认七天，设为零可永久保留。清理只核验超龄终态，并沿原操作锁和文件锁复核内容与身份后删除数据文件。活跃协调器或尚未封存的当前代次保护整批回执，因为原停机快照可能捕获其中任意一条。已封存的代次按规范元数据的明确引用保留回执。无法在预算内取得完整来源的分片保留证据。伴生锁仍由原孤儿清扫处理，调度接线由 M19 完成。

定向回归验证平铺与分片混合退役、条数与时间预算、活跃协调器与旧代次引用、配置载入，以及槽位报告从 JSON 读口到会话终态判断的实际调用。

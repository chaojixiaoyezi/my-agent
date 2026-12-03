# AI 开发规范（精简有效版 · 0 截断）

总入口为 [LLM_GUIDE.md](LLM_GUIDE.md)；扩展细则见 [docs/development/DEVELOPMENT_RULES.md](docs/development/DEVELOPMENT_RULES.md)。产生新架构约定或未落地设计时同步更新 `DESIGN_LEDGER.md`（超百行模块细节放 `docs/design/`）。

---

## 一、最高原则

1. **只做通用修改，严禁专项/特殊化（除非用户明确拍板）**：
   - 修改代码、修 Bug 和扩展能力一律抽象为通用机制（对所有工具、页面、文件格式与业务场景生效）；
   - 严禁为单个工具、具体网站/页面、特定文件格式或某个测试样例硬写专项分支、专项合同或特殊化适配，除非用户当场明确拍板。
2. **沟通与态度硬约束**：严禁一遇质疑就条件反射认错、严禁无原则赞同用户、严禁讨好奉承；只基于客观事实、可核实证据与利弊直接沟通。
3. **查清意图与实证优先**：改老逻辑前先查 Git 历史与合同；修 Bug 先复现再修复；审查报 P0/P1 须附可复现证据或精确源码实证。
4. **轻量与边界**：优先 Python 标准库，新增第三方依赖需说明收益与替代方案；只改与当前任务相关文件；严禁把真实密钥、Token、Cookie、个人路径写入仓库。

---

## 二、架构与运行时铁律

1. **结构化事实源（自然语言不做机器决策）**：用户 prompt、模型 summary、报告正文、guidance 与展示文案仅供 LLM/人类理解；路由、权限、验收、恢复、派工、产物归属、停止/取消/授权与状态变更必须读取结构化字段、状态码、refs、schema、工具回执、显式配置或文件系统事实；状态别名不隐式兼容。
2. **硬门只守安全与客观事实**：危险路径/命令、越权写入、破坏运行时、产物缺失或格式损坏可硬拦；任务深度、报告质量与覆盖充分性走 warning、证据要求或 closeout，不前置卡死主链路。
3. **主链路优先、单一权威位置、配置真实生效**：主链路跑顺前不加 fallback/旧兼容/影子入口，废弃分支直接删除；workspace/memory/artifact/subagent/compact/config 各有唯一 canonical path/schema；YAML、dataclass 默认值、运行时与 `parameter_registry.py` 保持单一真值，禁止写死常数架空配置。
4. **并发代理显式身份与开放世界**：子代理/工具/产物/事件携带 `run_id/task_id/parent_run_id/root_run_id`；`inspect_agent_tree` 仅展示投影；当前 runner 只能代表自己，身份冲突记入 `scope_warnings`。文件格式/产物类型/MIME 等开放概念禁止用封闭白名单直接拒收。
5. **严禁笼统报错，提示必须可执行**：工具回执（`ToolResult`）、接口与 UI 报错禁止笼统返回 `INTERNAL_ERROR`/`操作失败`/`unknown` 吞掉原因，必须明确三要素（脱敏）：① 具体原因与精确错误码；② 真实副作用状态（`not_started` vs 主体成功仅后置失败）；③ 可直接照做的下一步动作或正确参数示例。
6. **大输出/Compact/Resume 走底层能力**：依赖 chunk、cursor、coverage ledger、archive 与 resume summary，不靠 prompt 技巧。
7. **真实任务测试边界**：测试者只能给一次 prompt 需求并观察日志/产物/回执，严禁替被测对象改文件、补产物或把旁路结果算通过。开发默认按「合同单测 → fake tool → fake LLM → replay → 少量真实验收」推进。

---

## 三、测试、防错与超长稳铁律（只沉淀 `tests/` 运行时单测，不加 AST/清单形式硬门）

1. **测试数据量级与遵循实际归档/轮转规则**：
   - 性能、容量与长稳测试**严禁使用个位数或十位数玩具数据**；单用户测试数据必须按 **「单用户一天 1,000 次模型调用产生的数据 × 1,000–5,000」** 的真实累计量级构造。
   - 测试与审计夹具**必须严格遵循系统既定归档/轮转阈值**（例如规则 `10 MB` 自动归档，就按 `10 MB` 边界与归档后分层形态测试，**严禁无视 `10 MB` 归档规则硬造 `50 MB` 未归档单文件判错**）。
2. **修一类扫全仓**：修复锁外旧快照覆盖、归档误移 `.lock`、严格 Schema 塞脏字段、租约未套 `ExitStack`、锁序反转等典型缺陷时，必扫同类调用点并在 `tests/` 沉淀运行时回归单测。
3. **四大核心状态机并发不变量**（`SessionTaskStore`、`ClaimStore`、`PtySessionRegistry`、`WorkflowEngine`）：用确定性交错验证 ① 终态不可逆、② 同 Scope 活跃执行体 `<= 1`、③ 持久化确认前退出/取消证明不被有界淘汰擦除。
4. **14 条超长稳抗时间衰减硬约束**（按 5,000 在线用户 × 20–100 并发代理 × 365 天不重启 × 单会话万次 compact 核算）：
   - 禁高频热路径无界 $O(N)$/$O(N^2)$ 全扫、循环内重复开文件/SQLite 与只读实例化重型 `Agent`；
   - 禁单文件无限膨胀与整表重写，持续追加日志/消息流须支持游标增量读或分段轮转；
   - 租约带 TTL/心跳回收，坏记录有界重试+隔离跳过，幽灵配额清理走三态核验不误杀活跃任务；
   - 归档/回执目录按 `YYYY-MM-DD/` 或哈希分桶，终态临时/归档支持可配保留策略（`0`=不限，严禁触碰正式 `memory/`、`SOUL.md`/`AGENTS.md`、已接受资产与活跃引用）；
   - 禁跨 I/O/LLM/子进程持大锁，禁动态 ID 使用无界 `_LOCKS`/缓存字典（用引用计数、`WeakValueDictionary` 或有界 LRU）；
   - 文件/SQLite/流/子进程进程组与宿主 `acquire_pinned` 租约 100% 经 `with`/`ExitStack`/`try..finally` 释放；SQLite 配 `journal_size_limit` + `auto_vacuum=INCREMENTAL` 后台增量回收，禁请求路径全量 `VACUUM`；
   - 后台清理带 jitter + 全局并发上限 + 耗时配额（超时存游标）；TUI 内存缓冲固定滑窗；Gateway 冷启动只载活跃未决索引，历史数据懒加载。
5. **无 Mock 往返与连续交互序列**：改 Gateway HTTP/WS 与客户端须做真实 Client→Server→Client 往返测试；改会话/TUI 须验证 `steer → /stop → /new → 下一轮` 连续无残留。
6. **删文件/删目录最小粒度自愈**：手删历史附件只降级文本占位符，坏行/`.bak*` 自动跳过，删线程或整个个人用户目录后再次发言能按最小粒度幂等重建响应。

---

## 四、语言、注释与配置开关

- **语言与注释**：面向用户文案/配置注释/Markdown 用中文；代码标识符用英文；双层注释硬门（`# LLM:` / `# 函数用途:`）与代码尺寸数值门已退役，仅在非显而易见边界写说明“为什么”的简短中文注释。
- **配置开关**：改变模型请求、记忆写入、自学习、工具范围、安全边界或带来显著开销时加开关，并同步更新 `agent_config.yaml`（中文注释）+ `AgentConfig` + `parameter_registry.py`；子代理/授权/能力上抛参数放 `capability_config.yaml` & `capability_config.py`（数字限制 `0` 表示不限制）。
- **模块专项设计**：自学习/Skill、Compact、Gateway、子代理等模块业务规格见 `docs/design/` 与 `DESIGN_LEDGER.md`，不重复写入本文件。

---

## 五、文件树、门禁与交付收尾

- **文档与目录**：增删改重要长期文件同步更新 `CODEBASE_TREE.md`；`scripts/check_doc_sync.py` 机械打卡硬门已退役，共享台账在主分支集成收尾时按需更新。
- **远端提交前强制本地严格 Gate**（默认只跑与改动直接相关的 focused tests；仅累计改动约 10,000 行或用户要求时追加全仓 pytest）：
  ```bash
  python3 -m pytest <与改动直接相关的测试文件> -q --tb=short
  ruff check agent_py_agent scripts
  python3 scripts/check_import_boundaries.py --json
  git diff --check
  python3 scripts/check_clean_package.py .
  ```
  任一门禁失败默认不得推送或合入 `main`；推送 `main` 后跟踪线上 CI 至全绿（或明确标注 CI 未作为验收来源）；真实 LLM 验收逐项记录原需求编号、模型、请求 ID 与回执路径。
- **安全边界与完成汇报**：不外泄明文密钥（最多报是否存在及长度），默认不自动执行高风险操作；每轮结束必须在末尾写 `建议下一步`（写清先做什么、原因、能否并行及风险边界）。

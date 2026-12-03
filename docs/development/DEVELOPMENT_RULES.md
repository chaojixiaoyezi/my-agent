# Development Rules / 开发规则（精简有效版）

> 与根目录 [AGENTS.md](../../AGENTS.md) 保持一致，不重复堆砌长篇废话；本文件保留编码规范、接口标准、写入/守卫/结构化合同边界与提交检查清单。

---

## Contract Hard Rules / 合同硬规则

- **纯通用修改原则**：改代码和修问题一律做通用抽象，严禁为单个工具、具体页面、文件格式或测试样例写专项合同或特化分支（除非用户当场明确拍板）。
- **测试数据量级与归档阈值对齐**：性能、容量与长稳测试严禁使用个位数/十位数玩具数据，单用户按「一天 1,000 次模型调用产生的数据 × 1,000–5,000」构造；测试与审计夹具必须严格遵循系统既定归档/轮转阈值（例如规则 `10 MB` 自动归档，就按 `10 MB` 边界与归档后分层形态测试，严禁无视归档规则硬造 `50 MB` 未归档单文件判错）。
- **结构化事实优先**：自然语言仅供 LLM/人类沟通；路由、权限、验收、恢复、派工、产物归属与状态迁移必须读取结构化字段、状态码、refs、schema、工具账本或文件系统事实。

---

## 0. Development Iron Rules / 开发铁律

### 0.0 Five AI-Native Engineering Guardrails / 五大 AI 原生防错与秒级门禁铁律（全局强制生效）

1. **同类缺陷全仓横扫与纯运行时单测沉淀**：修复锁外旧快照覆盖、归档误移 `.lock`、严格 Schema 塞额外字段、租约未套 `ExitStack`、跨锁序反转等模式时，必扫同类调用点并在 `agent_py_agent/tests/` 沉淀运行时回归单测（含 BFS 穷举与确定性仿真回放），不往 `scripts/` 新增 AST/清单硬门。
2. **四大核心状态机并发交错不变量**（`SessionTaskStore`、`ClaimStore`、`PtySessionRegistry`、`WorkflowEngine`）：确定性交错验证终态不可逆、同 Scope 活跃执行体 `<= 1`、以及持久化确认前退出/取消证明不被内存有界淘汰擦除。
3. **14 条超长稳抗时间衰减硬约束**（核算基线：5,000 在线用户 × 单用户 20–100 并发代理 × 365 天不重启 × 单会话万次 compact）：
   1. 热路径（轮询/状态栏/消息拉取/只读查询）禁无界 `rglob`/`os.walk`/扫 `terminal/` 与 `archived/`，只读活跃集或有界页；
   2. 禁“读全表—改一条—整文件重写”，持续追加日志/事件流/长消息流须支持偏移游标增量读或分段轮转；
   3. 运行态租约带 TTL/心跳回收，坏记录有界重试+隔离跳过，幽灵配额清理走三态核验（不明标 `unknown`，绝不误杀活跃长任务）；
   4. 禁循环内重复开文件/SQLite、重复反序列化或线性查表（预建哈希索引）；
   5. 禁在被动只读路径实例化重型执行 `Agent`；
   6. 终态运行期临时/归档产物支持可配保留策略（天数/条数，`0`=不限，走统一配置表），严禁触碰正式 `memory/`、`SOUL.md`/`AGENTS.md`、已接受资产与活跃引用；
   7. 禁跨网络 I/O、LLM 调用、子进程或长工作流持全局/owner 大锁（锁仅护毫秒级状态切换，长任务用冻结快照+细粒度单对象锁/CAS）；
   8. 禁动态 ID（`run_id/task_id/thread_id/session_id/workflow_id`）使用无界 `_LOCKS.setdefault` 或只增不删字典（须用引用计数归零释放、`WeakValueDictionary` 或有界 LRU）；
   9. 文件、`os.scandir`、SQLite 连接、SSE/HTTP 流、子进程管道及宿主 `acquire_pinned` 租约 100% 经 `with`/`ExitStack`/`try..finally` 释放，子进程按进程组清理并 `wait`；
   10. SQLite 配 `journal_size_limit` 与 `auto_vacuum = INCREMENTAL`，后台低频有界 `incremental_vacuum(N)` 与 `wal_checkpoint`，禁请求路径全量 `VACUUM`；
   11. 归档/回执/快照/日志目录按 `YYYY-MM-DD/` 或哈希前缀分桶，禁单目录平铺百万文件；
   12. 后台维护/清理必带随机抖动（jitter）+ 全局并发上限 + 单轮条数/耗时配额（超时存游标续扫）；
   13. TUI 渲染块、流式缓冲与日志队列设固定滑窗上限；
   14. Gateway 冷启动只加载活跃未决索引并立即监听端口，历史 owner 与归档懒加载 + 后台限速渐进恢复。
4. **跨模块与前后端无 Mock 往返契约测试**：改 Gateway HTTP/WS 与客户端须做真实 Client→Server→Client 标准 Envelope 往返测试。
5. **连续交互序列验证**：改会话/TUI 须验证 `steer → /stop → /new → 下一轮` 连续序列无残留 `task_ids`、无状态栏闪烁或死锁。
6. **真实生产量级与归档阈值对齐测试**：严禁个位/十位数样本验收性能或长稳路径（单用户按 1,000 次/天 × 1,000–5,000 构造），且测试夹具与探针必须严格遵循系统既定归档/轮转阈值（如 `10 MB` 归档边界，禁脱离归档规则造 `50 MB` 未归档单文件判错）。

### 0.1 Natural Language Boundary / 自然语言边界

- 自然语言只表达意图，不作机器事实源；禁止用“完成/失败/停止/测试/修复”等词表驱动状态机、权限、验收或路由。
- 当前用户消息优先于旧记忆、旧上下文与旧报告；停止、取消、暂停、恢复、接管、授权一律走结构化入口。

### 0.2 Code Elegance and Main Chain / 代码优雅和主链路

- 主链路优先，兜底最后；确定不用的旧字段、旧目录、旧兼容分支直接删除。
- 一个概念一个权威位置（canonical path / canonical schema）；配置单一来源（YAML、dataclass 默认值、运行时与 `parameter_registry.py` 不打架）。
- `--no-save` 不绕开 owner 权限；相对路径以真实 cwd 解析；`output_files`/`artifact_refs` 不推导额外写权限。

---

## 1. Python Version / Python 版本

- 宿主最低需要 Python 3.14，版本下限以 [打包元数据](../../pyproject.toml) 的 `requires-python` 为准。
- 定向验收覆盖标准 CPython 3.14 和自由线程 CPython 3.14t。CI 矩阵见 [标准构建](../../.github/workflows/test.yml) 和 [自由线程构建](../../.github/workflows/ft-314t.yml)。自由线程验收须确认 `sys._is_gil_enabled()` 为 `False`。
- 安装器升级可读取存量发行目录与旧数据布局，旧目录名可作为迁移测试输入。
- 避免 f-string 表达式内反斜杠（PEP 701）及复杂 `match` 边缘写法。

---

## 2. Import Discipline / 导入纪律

- **严禁 `import *`**（`test_architecture_guardrails.py` 零基线强校验）。
- 优先使用包根绝对导入（`from agent_py_agent.agent...`），保持第三方运行时依赖最小化（新增依赖须说明原因与替代方案）。

---

## 3. Naming Conventions / 命名规范

- **禁止无意义通用文件名**：新文件禁用 `utils.py`、`helpers.py`、`common.py`、`misc.py`、`temp.py`、`new.py`、`final.py`（须按单一职责命名，不扩大 `JUNK_NAME_BASELINE`）。
- 模块/函数/变量 `snake_case`，类 `PascalCase`，常量 `UPPER_SNAKE_CASE`（模块级常量带合规单位后缀如 `_SECONDS`/`_BYTES`/`_ROWS`/`_LIMIT`/`_COUNT` 并在上方附中文说明）。

---

## 4. Code Shape / 代码形态

- 代码尺寸数值门与双层注释格式硬门已退役；按真实职责、状态所有权、调用边界与排查成本决定拆分或合并。
- 持续执行 `scripts/check_import_boundaries.py`、`ruff check`、`scripts/check_clean_package.py`、`git diff --check`、UTF-8/AST/星号导入/命名与架构门禁。

## 4.1 Bundle Interface Standard / 统一 Bundle 接口规范

- 产品服务/领域/仓库/Gateway/子代理/记忆/工具/Skill 接口**严禁使用 `*args` 或 `**kwargs`** 作为业务入参（`test_architecture_guardrails.py` 强制校验）；相关参数使用领域专用 typed dataclass bundle（`Params`/`Options`/`Context`/`Request`/`Command`/`Query`）。
- CLI 层在入口归一化 `argparse.Namespace` 后再调用核心服务；底层透传工具（装饰器/重试包装器）外的任何例外必须登记在 `BUNDLE_VARARG_FUNCTION_EXEMPTIONS` / `BUNDLE_KWARG_FUNCTION_EXEMPTIONS` 并注明理由。

---

## 5. Entry Points Stay Thin / 入口保持精简

- CLI 入口（`__main__.py`、`cli/parser.py`、`cli/chat.py`）仅做参数解析与服务分发：`parse_args() -> resolve_service() -> service.execute()`，不混写业务逻辑。

---

## 6. State Changes Must Be Auditable / 状态变更必须可审计

- 持久化状态变更（任务、记忆、配置）须产出结构化审计线索（事件、日志或任务记录），不静默吞掉写错。

---

## 7. Write Boundary / 写入边界

- 所有业务文件写入必须经 repository、统一 JSON/文本写工具或 `agent.tooling._filesystem_write`，业务代码禁直调 `Path.write_text()`/`open(..., "w")`。
- `allowed_write_roots` 是执行硬边界（含符号链接解析与所有进程启动面：shell、后台 shell、PTY、LSP）；跨 owner/task 不复用持久化 PTY/LSP。
- 模型侧 shell 统一走 `run_command`（后台常驻走 `run_in_background=true` 受管会话，禁 `&`/`nohup` 游离进程）；权限由运行时 `access_mode` 与 `SandboxPolicy` 决定，不读模型自造授权字段；隐藏/内部工具在执行期同样硬拦。
- 灾难性命令（删 `/`、系统/家目录根、`dd` 写裸盘、格式化、关机重启）在任何 `access_mode` 下均硬拦；普通工作区内清理受边界放行；`run_command` 执行前快照并保护 registry 中已 `ready` 产物，执行后校验并登记坏包与 `backup_ref`。

## 7.1 Guard Boundary / 守卫边界

- 守卫只拦红线安全与客观事实（越权写、路径穿越、删系统目录、未授权 shell、破坏启动/卸载 my-agent）；正常协作偏好与流程策略归 Skill、角色模板与类型化状态，不在守卫里写死项目经理逻辑。
- 机器状态字段必须精确匹配协议值（主/子代理 run 状态大写如 `DONE`，`task_progress`/协作/工具/compact 小写如 `done`/`ok`，`capability_request.status` 仅限 `OPEN`/`GRANTED`/`GAP`/`CLOSED`），禁 `.upper()`/`.lower()` 模糊兼容或旧别名。
- Provider 用户/群空间经 `agent.user_space.provider_space` 解析，破坏性管理走作用域回收站并写审计，严禁越界写其他用户/群或 owner home。

## 7.2 Structured Contract Boundary / 结构化合同边界

- 只读路径不存在返回结构化 `path_not_found` + 工作区内 `candidate_paths`，不自动替读、不卡死任务。
- 交付物以统一 artifact registry（`artifact_id + path + hash + run/task/agent`）为唯一事实源，同产物更新同 `artifact_id`，逻辑多文件产物登记为同一 file group；不靠扫目录或第二套 manifest 判完成。
- 普通任务由模型基于工具/测试/子代理事实自然回复结束，不加隐藏完成 marker 或二次总结调用；`task_progress`、coverage ledger 与读游标是工作记忆/恢复事实而非完成硬门。
- 主 run 或 current attempt 为结构化 `unknown` 时保留 wake/observation/policy 并暂停模型/工具挂载，显式恢复须核对 current attempt 且不得阻塞同线程其他任务。
- `/goal` 仅经 `get_goal`/`create_goal`/`update_goal` 走结构化状态；`write_file` 写常见二进制交付物须先写临时文件做格式验证再原子替换；注册表须用 `TOOL_INVALID_ARGUMENTS` 拒绝未声明的未知顶层工具参数。

---

## 8. Comments and Docstrings / 注释和 docstring

- 不机械刷 `# LLM:` / `# 函数用途:` 等模板注释；仅在非显而易见的边界、权威来源、副作用与防坑意图处写简短清晰的中文注释或 docstring。
- 改动 `frontend/` 时须在 `frontend/` 下通过 `npm run check:config`、`npm run lint`、`npm run build`。

---

## 9. Guard Clauses Over Deep Nesting / 优先使用守卫子句

- 优先早返回（guard clauses）降低嵌套与认知负担；按职责与可读性提取 helper，不按固定层数机械拆分。

---

## 10. Feature Spec Required / 新功能需要功能规格

- 涉及用户可见行为变更须先有功能规格说明（见 `FEATURE_SPEC_RULES.md`）；纯重构、文档与测试护栏豁免。

---

## 11. Pre-Commit Checklist / 提交前检查清单

> **不做重复测试**：只跑本次改动直接覆盖与受影响的定向测试；各分片已验证且无代码变动的单测不重跑；本地不跑全仓 `pytest`（全仓留给 CI 或用户明确要求）。仅在最终集成或推远端前一次核对以下仓库静态检查：

- `ruff check agent_py_agent scripts`
- `python3 scripts/check_import_boundaries.py --json`
- `git diff --check`
- `python3 scripts/check_clean_package.py .`
- `python3 scripts/build_constants_catalog.py --check`（若有模块常数变动）

### 11.1 Subagent & Backend Config Ownership

- 子代理预算与调度追踪走结构化运行态配额与事件，不靠硬编码自然语言猜测。
- 后端配置遵循单一所有权与运行期自修复边界：启动与热重载读权威配置快照，坏配置返回精确错误码与修复指引，不静默回退到隐藏默认值。

---

## 12. Reversibility / 可逆性

- 架构和持久化格式变更须评估向前升级兼容与回滚影响，破坏性清理须先备份或可恢复。

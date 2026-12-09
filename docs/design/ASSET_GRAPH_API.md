# my-agent 资产接口文档（v1）

- 日期：2026-12-08
- 基线：`155d6e71a`；实现分支 `feat/asset-graph-20261208`（Wave 2 S4 起本文档与代码逐项一致）
- 状态：**已实现**。本文档与代码不一致时以代码为准，并修正本文档。实现位置：
  - 动作合同：`agent_py_agent/agent/plugin_host/action_specs_asset_graph.py`
  - 动作处理：`agent_py_agent/agent/plugin_host/asset_graph_v2_handlers.py`
  - 流程图：`agent_py_agent/agent/assets/asset_flow.py`
  - 描述回填（R3）与描述重写队列：`agent_py_agent/agent/assets/description_backfill_pass.py`、`description_backfill.py`
  - 自动固化候选与修复任务：`agent_py_agent/agent/assets/asset_candidates.py`（§7）
  - 监控影子运行：`agent_py_agent/agent/scheduler/monitor_shadow.py`、`shadow_policy.py`（§8）

本文档定义监控、工作流、固定脚本、skill 四类资产对外开放的接口和命令，供页面接入。规则摘要：

- **R1** 一次需求就是一个监控。在已有监控上加要求就改那个监控；用户明确说"再建一条"才新建；不按监控对象自动合并。
- **R2** 改逻辑必须同时改描述，四类资产都适用。描述由 agent 自动维护，不需要用户审批，每次改动都进描述历史。
- **R3** 存量资产由 agent 补写描述，直接生效，标记为 agent 生成（见 §6）。
- **R4** 资产之间的连线只认结构化 ID，不从描述文字里猜；描述提到但没引用的资产给出提示。
- **R5** `/skills` 保持原功能，另加 `/skill` 查看资产。

---

## 0. 接入方式

### 0.1 地址和请求头

- **地址：** `POST http://127.0.0.1:<http_port>/plugin-host/v2/call`
  - Gateway 默认只监听本机，端口取配置里的 `http_port`。页面需要部署在同一台机器上，或者通过本机反向代理访问。
- **请求头：**
  - `X-Plugin-Host-Token`：插件安装令牌，必填；
  - `X-Plugin-User-Session`：用户会话令牌，可选。带上它，就以这个用户的身份读写他自己的空间（飞书用户就是他的飞书 owner 空间）。会话无效返回 401 `USER_SESSION_INVALID`。
  - 连接必须来自本机回环地址，且 `X-Plugin-Host-Token` 恰好一个，否则返回 401 `PLUGIN_TOKEN_INVALID`。
  - 不能带 `Origin`、`Cookie`、`Authorization`、`X-User-Id`、`X-Channel`、`X-Owner-Id`、`Forwarded`，也不能带以 `X-My-Agent-`、`X-Forwarded-`、`X-Gateway-` 开头的头，否则返回 403 `CAPABILITY_DENIED`。

### 0.2 请求体

```json
{
  "schema": "plugin_host_call.v2",
  "action": "assets.get",
  "payload": {"kind": "monitor", "id": "job05"},
  "idempotency_key": "写操作必填；读操作不能带。格式为 16–128 位 [A-Za-z0-9_-]",
  "as_user": {"user_id": "可选。代某个本地用户访问时才带，见 §0.4"}
}
```

### 0.3 返回体

成功（HTTP 200）：
```json
{
  "schema": "plugin_host_result.v2",
  "ok": true,
  "data": {"...": "见各动作"},
  "meta": {"trace_id": "…", "action": "assets.get", "observed_at": "2026-12-08T10:00:00Z",
           "effective_owner": {"provider": "local", "owner_kind": "main", "owner_id": "main"},
           "provenance": "canonical", "warnings": []}
}
```

失败：
```json
{"schema": "plugin_host_result.v2", "ok": false,
 "error": {"code": "ASSET_NOT_FOUND", "message": "资产不存在，或不在当前 owner 下。", "retryable": false, "outcome": "not_started"},
 "meta": {"trace_id": "…", "action": "assets.get", "observed_at": "…", "effective_owner": {"...": "…"},
          "provenance": "canonical", "warnings": []}}
```

- `meta.effective_owner` 是这次调用实际读写的 owner（本机 main、本地用户或飞书用户）。鉴权没通过时，失败的 `meta` 只有 `trace_id`、`action`、`observed_at`。
- `meta.provenance`：`canonical` 表示直接读权威记录；`projection` 表示读派生视图（使用统计，可能滞后一个刷新间隔）。只有 `assets.usage` 返回 `projection`。
- `error.outcome`：`not_started` 表示没有写入。写动作遇到未知异常时返回 503 `OUTCOME_UNKNOWN`、`outcome` 为 `unknown`：写入可能已经生效，同一个 `idempotency_key` 之后会一直返回 `OUTCOME_UNKNOWN`，请先读当前状态，需要重做时换一个新的 key。
- 错误码见 §5。

### 0.4 通用约定

- **分页：** `assets.list` 和 `assets.candidates.list` 接受 `limit`（1–100，默认 50）和 `cursor`，返回 `next_cursor`，最后一页为 `null`。
  - 游标是不透明字符串（不超过 2048 字符），从第一页起 15 分钟内有效，续页不延长；只能在"同一插件安装、同一 owner、同一动作、同一组参数（包括 `limit`、`include`、`query` 等）"下使用。参数不同、过期或被篡改都返回 409 `CURSOR_EXPIRED`，从第一页重新查询。
  - `assets.list` 的续页使用第一页时的列表快照（留在 Gateway 进程内，最多 16 份）：翻页期间新增、改名或删除的资产，要从第一页重新查询才能看到。快照丢失时（例如 Gateway 重启），续页按上一页最后一行的排序位置重新计算，已有的行不重复、不遗漏。
  - 一页的 JSON 超过约 240 KB 时，会提前截页（`next_cursor` 照常给出）。
- **权限：**
  - 读类动作需要 `read` 和 `assets.read` 两项能力，写类动作需要 `write` 和 `assets.write`，和现有的 `assets.delivery.*` 一样。缺能力返回 403 `CAPABILITY_DENIED`。
  - 默认只访问调用者自己的空间。要代某个本地用户访问，在请求体顶层带 `as_user`，插件需要 `act_as_user` 能力，且该用户在授权的 `target_user_ids` 里，否则返回 403 `TARGET_DENIED`。
  - payload 的任何一层都不能出现 `owner_id`、`owner_home`、`target_owner_home`、`user_id`、`workspace_root`、`credential_ref`、`channel`、`admin`、`is_admin`、`access_mode`、`override_data_sources`、`host_request_owner`，也不能有以 `__` 开头的键，否则返回 400 `INVALID_SCHEMA`。payload 里出现动作没有定义的字段同样返回 `INVALID_SCHEMA`。
  - 源码可见性：插件有 `write`、`execute` 或 `assets.source` 任一能力时，`assets.get` 返回脚本代码和 skill 正文；否则这两项为空串并带 `source_redacted: true`（与旧 Broker 规则相同）。
- **写操作的幂等：** 写动作必须带 `idempotency_key`，读动作不能带（都返回 400 `INVALID_SCHEMA`）。同一个 key、同一份 payload 重放，返回第一次的结果；同一个 key 换了 payload 返回 409 `IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD`。被领域拒绝（4xx，`outcome` 为 `not_started`）的写不占用 key。
- **限流：** 每个插件安装、每个 owner 每秒最多 10 次读、2 次写，超出返回 429 `RATE_LIMITED`（`retryable: true`）。
- **大小：** 单次返回最多 256 KiB，超出返回 413 `PAYLOAD_TOO_LARGE`（常见于代码很大的脚本详情）。
- **脱敏：** 所有返回都经过宿主统一脱敏，不会返回凭据和密钥的值。
- **兼容：** 旧的 `/plugin-host/query` 下的 `assets_summary`、`topology` 两个主题和内部 Broker 的 `assets.list/get/topology` 保持不变。
- **命名空间：** 新动作放在 v2 的 `assets.*` 下，和现有的 `assets.delivery.*`、`assets.workspace.*` 并列。`host.capabilities.get` 会列出它们的 `payload_schema` 和 `available`。

---

## 1. 动作一览

| 动作 | 类型 | 需要的能力 | 用途 |
|---|---|---|---|
| `assets.list` | 读 | `read` + `assets.read` | 列出四类资产，可带描述和使用统计简表，分页 |
| `assets.get` | 读 | 同上 | 查看单个资产详情，可带描述历史和使用统计 |
| `assets.topology` | 读 | 同上 | 资产依赖图（节点精简版） |
| `assets.flow` | 读 | 同上 | 以一个监控或工作流为起点的完整流程图 |
| `assets.usage` | 读 | 同上 | 使用统计：运行次数、调用构成、skill 分项 |
| `assets.candidates.list` | 读 | 同上 | 自动发现的固化候选，分页 |
| `assets.candidates.approve` | 写 | `write` + `assets.write` | 用户主动要求时立即固化。默认情况下候选会自动固化，不需要调用 |
| `assets.candidates.reject` | 写 | 同上 | 不要固化这个候选，之后同一指纹不再提议 |
| `assets.save` | 写 | 同上 | 保存工作流（含草稿）、固定脚本，或只改工作流、脚本、skill 的描述 |

现有的 `assets.workspace.*`（工作区资产）、`assets.extract.from_turns.*`（从对话中提炼资产）和 `assets.delivery.*`（资产分发）保持不变。`assets.candidates.*` 是从监控运行中自动发现的候选，和 `assets.extract.from_turns.*` 互不影响。

**监控在本接口只读。** 修改监控仍然在对话里让 agent 改（页面上现有的"让 Agent 修改"按钮）；`assets.save` 对监控返回 403 `ASSET_READ_ONLY`。

**可见范围：** 四类资产的可见范围和旧 Broker 相同：当前 owner 的工作流、固定脚本（含全局层脚本与工作流）、owner 自己的 skill（`skills/`、`learned/`）、调度监控与监控绑定。

---

## 2. 公共数据结构

### 2.1 `AssetRef`：资产引用

```json
{"kind": "monitor|workflow|script|skill", "id": "…"}
```

流程图节点里的 `asset` 另带 `"version"`（字符串，取不到时为空串）。

### 2.2 描述字段（四类资产共用）

| 字段 | 类型 | 说明 |
|---|---|---|
| `description` | string | 给人看的完整逻辑，最多 4000 字。没有描述时为空串。`assets.list` 里只给前 200 字 |
| `description_truncated` | bool | 只在 `assets.list` 里出现：描述超过 200 字被截断时为 true |
| `description_revision` | int | 描述的版本号，每改一次加 1；没有描述时为 0 |
| `description_updated_at` | string | ISO 8601 时间，带本机时区偏移，例如 `2026-12-08T10:00:00+08:00`；没有描述时为空串 |
| `description_updated_by` | object \| null | `{"kind": "user\|agent", "display": "显示名"}`；没有描述时为 `null`。页面写入的显示名是"插件页面" |
| `description_source` | string | `user`：用户写的；`agent`：agent 自动生成或维护；`none`：还没有描述 |
| `description_history` | array | 只有 `assets.get` 且 `include` 含 `description_history` 时返回。最近 20 条，每条 `{"revision", "at", "by", "summary"}`，`summary` 最多 200 字 |
| `description_origin` | string | 只有 skill 有：`block`（单独写过描述）、`skill_md`（取 SKILL.md 头部 description）、`none` |

补充约定：
- **只改描述不算改逻辑。** 只改描述时 `description_revision` 加 1，资产自身的版本号（工作流和固定脚本的 `revision`、监控的 `logic_version`）不变。提交和当前完全相同的文字不算改动，版本号都不变。
- **skill 没有单独写描述时**，`description` 取 SKILL.md 头部的 description，`description_source` 为 `agent`、`description_revision` 为 0、`description_origin` 为 `skill_md`。
- **描述写入时脱敏**，不会出现密钥或凭据的值。
- **存储位置**（都在 owner 空间目录下，格式由 `agent/assets/asset_description.py` 定义）：监控 `data/scheduler/descriptions/<job_id>.json`；工作流、固定脚本 `data/asset_descriptions/<workflow|script>/<id>.json`；skill 是 skill 目录里 `skill_meta.json` 的 `asset_description` 字段。

### 2.3 列表项（`assets.list` 的 `items[]`）

```json
{"kind": "monitor", "id": "job_0123456789abcdef0123456789abcdef", "alias": "job05", "name": "20 分钟巡检",
 "version": "12", "status": "active", "summary": "每 20 分钟一轮……", "used_by_count": 0,
 "description": "每 20 分钟一轮：先读用户意见表……", "description_truncated": true, "description_revision": 3,
 "description_updated_at": "2026-12-08T10:00:00+08:00", "description_updated_by": {"kind": "agent", "display": "agent"},
 "description_source": "agent",
 "usage": {"window_days": 7, "rounds": 504, "failed_rounds": 3, "avg_seconds": 245}}
```

| 字段 | 说明 |
|---|---|
| `kind`、`id`、`name` | `name` 最多 120 字 |
| `alias` | 只有监控有，例如 `job05`；没有别名时为空串 |
| `version` | 字符串。监控是逻辑版本（见 §2.4）；工作流、固定脚本是最新发布版本号（没有发布记录时是定义里的版本，例如 `1.0.0`）；skill 是定义里的版本 |
| `status` | 监控：`active`、`paused`（已删除的监控不出现）；其余：`enabled`、`disabled` |
| `summary` | 一句话简介，最多 200 字 |
| `used_by_count` | 有多少个其他资产（工作流、脚本、skill、监控）通过结构化引用用到它 |
| 描述字段 | `include` 含 `description` 时才有，见 §2.2（不含历史） |
| `usage` | `include` 含 `usage` 时才有，近 7 天简表：监控 `{window_days, rounds, failed_rounds, avg_seconds}`；工作流、脚本 `{window_days, runs, failures, last_status}`；skill `{window_days, active_uses, distinct_tasks, carried_injections}`。统计读不到时这一项不出现 |

排序：先按种类（monitor、workflow、script、skill），再按名字（不区分大小写），再按 ID。

### 2.4 详情（`assets.get` 的 `asset`）

详情由旧 Broker 的资产详情（标准描述符字段 `id`、`kind`、`name`、`version`、`summary`、`refs`、`used_by`、`runtime_summary`、`metadata` 等，以及各类自己的字段）加上下面的字段组成。`metadata` 里不再重复描述块。

**所有种类：** §2.2 的描述字段；`used_by_count`；`include` 含 `usage` 时加 `usage`（§2.7 的完整统计，近 7 天）。

**监控**（调度监控）额外字段：

```json
{
  "kind": "monitor", "id": "job_0123456789abcdef0123456789abcdef", "alias": "job05", "name": "20 分钟巡检",
  "status": "active", "logic_version": 12, "version": "12", "creation_basis": null,
  "uses": [{"kind": "script", "id": "sum_bundle"}],
  "rules": [
    {"id": "rule1", "name": "巡检", "enabled": true, "use_llm": true,
     "schedule": {"kind": "every", "every_seconds": 1200, "timezone": "Asia/Shanghai"}, "schedule_text": "每 20 分钟",
     "execution_target": {"kind": "workflow", "id": "round_flow", "version": null},
     "uses": [{"kind": "skill", "id": "judge_rules"}], "delivery": {"mode": "origin"}}
  ],
  "refs": {"workflows": ["round_flow"], "scripts": ["sum_bundle"], "skills": ["judge_rules"]},
  "used_by_count": 0
}
```

- **`logic_version`：** 逻辑版本，只增不减。算法：各条规则当前的定义代数之和（单任务监控就是它自己的定义代数），再加上已删除规则的个数。
  - 会加 1 的改动：时间、提示词、是否用模型、执行目标、前后置检查等逻辑字段，以及暂停和恢复。
  - 不会变的改动：每次运行、改名、改通知方式、只改描述、只改 `uses`。
  - 监控内部还有一个记录版本号，每跑一轮就会上涨，不对外展示。
- **`creation_basis`：** 同一会话里刚建过监控、用户又明确要求"再建一条"时，记下用户的原话（1–500 字）；正常新建时为 `null`。
- **`rules`：** 单任务监控只有一条 `id` 为空串的规则。`schedule` 只含 `kind`（`at`、`every`、`cron`）、`every_seconds`、`expression`、`at`、`timezone` 中存在的项；`delivery.mode` 是调度的通知方式（`origin`、`local`、`bound`、`multi`、`primary_only`、`dual_deliver`、`fallback_on_failure`、`severity_routed`），不通知时为 `none`。`execution_target` 为 `{"kind", "id", "version"}`，没有执行目标时为 `null`。
- **`uses`：** 顶层是整个监控（主提示词）声明会用到的资产，`rules[].uses` 是某条规则声明的，每个列表最多 32 项，只认结构化 ID（R4）。
- **`refs`：** 监控引用到的所有资产，包括执行目标、`uses`、规则工具与前置检查用到的工具资产。
- 最近一次运行在 `metadata.last_run`（`{stage, status, duration_ms, result_summary, finished_at}`），累计情况在 `runtime_summary`。

**工作流**额外字段：`steps`（字段沿用 `WorkflowStepSpec`：`step_id`、`name`、`mode`、`script_id`、`skill_ids`、`skill_tags`、`condition`、`on_error`、`inputs_map`、`timeout_seconds`、`config`、`description`、`next_step_ids`、`depends_on`、`ui_position`、`foreach`、`retry_policy`、`tool_spec`、`subworkflow_ref`、`notification_spec`）、`edges`（画布连线 `{from_step_id, to_step_id, label}`）、`body_markdown`、`version`（最新发布版本号）、`draft`（有没有未发布的草稿，bool）。
- `mode` 的取值：`deterministic_script`、`llm_skill_analysis`、`hybrid`、`http_request`、`script_transform`、`condition`、`tool_call`、`llm_prompt`、`subworkflow`、`condition_branch`、`approval_wait`、`notification`、`script`、`agent_task`。

**固定脚本**额外字段：`code`（见 §0.4 源码可见性）、`entrypoint`、`interpreter`、`timeout_seconds`、`version`（最新发布版本号）、`script_name`、`device_name`、`log_source_name`、`source_bindings`、`source_check`。

**skill** 额外字段：`body_markdown`（见 §0.4）、`description_origin`、`lifecycle`：学习来的 skill 为 `{"state": "trial|active|cooled|archived|disabled", "quality": "trial|established|unreliable", "uses_to_establish": 2}`，其他 skill 为 `null`。`uses_to_establish` 表示还差几次有效使用才能转为 established（页面上的"还差 N 次转正"）；已经转正时为 0，不能转正时为 `null`。

### 2.5 使用统计 `Usage`

skill：
```json
{"kind": "skill", "id": "judge_rules", "window_days": 7,
 "carried_injections": 25, "active_uses": 5, "distinct_tasks": 1, "helped": 0, "hurt": 0,
 "lifecycle": {"state": "active", "quality": "trial", "uses_to_establish": 2},
 "last_active_use_at": "…", "by_version": [{"version": "3", "active_uses": 1}]}
```

| 字段 | 含义 |
|---|---|
| `carried_injections` | 会话方法携带自动注入的次数（事件 `host_injected`），不算使用 |
| `active_uses` | 模型主动读取或调用的次数（事件 `manual_get`、`manual_search`、`executed`） |
| `distinct_tasks` | 主动使用涉及的不同任务数。"高频"排行按这个排序 |
| `helped` / `hurt` | 定时任务的一轮结束时自动记录的效果：这一轮主动用过这个 skill，结果 `done` 记 helped，`failed` 记 hurt。每个 skill 在每一轮最多记一次，第一次的结论为准。只携带没主动用、被取消、交互式对话都不记。只是统计，不影响 skill 的转正和降级 |
| `lifecycle` | 同 §2.4，非学习来的 skill 为 `null` |
| `by_version[].version` | 内容和当前版本或上一个稳定版本一致时是版本号（字符串），否则是内容的 sha256，取不到时为空串 |

固定脚本和工作流：
```json
{"kind": "script", "id": "run_round", "window_days": 7,
 "runs": 96, "failures": 2, "last_status": "succeeded",
 "by_monitor": [{"monitor": {"kind": "monitor", "id": "job_0123456789…"}, "runs": 72}],
 "fingerprint_hits": 96}
```

- `fingerprint_hits` 是模型直接用 shell 跑、但路径和内容哈希与这个固定脚本一致的次数。
- `runs` = 通过脚本工具或工作流引擎正式运行的次数 + `fingerprint_hits`。
- `last_status` 是最近一次正式运行的状态；最近一次是指纹命中时为 `succeeded` 或 `failed`。
- `by_monitor` 只统计带监控 ID 的运行：指纹命中、监控直接以它为执行目标、监控运行中通过工具运行它。

监控：
```json
{"job_id": "job_0123456789…", "window_days": 7,
 "rounds": 72, "avg_seconds": 245, "avg_tool_calls": 26.0,
 "coverage": {"rounds_extracted": 70, "rounds_pending": 2, "rounds_without_calls": 0},
 "by_outcome": [{"key": "done", "rounds": 70, "avg_seconds": 250, "avg_tool_calls": 26.3},
                {"key": "exit_10", "rounds": 58, "avg_seconds": 278, "avg_tool_calls": 29.2},
                {"key": "exit_0", "rounds": 13, "avg_seconds": 97, "avg_tool_calls": 13.7}],
 "command_mix": {"fixed_script": 0.3125, "adhoc_inline": 0.2771, "template": 0.4104},
 "same_round_retries": 24}
```

- **时间窗：** 一轮的结束时间落在 [现在 − `window_days` 天, 现在] 内就算在窗口里。
- **`coverage`：** 运行记录分析完的轮数、还没分析的轮数、没有任何工具调用的轮数。
- **`rounds`、`avg_seconds`：** 包括还没分析的轮。`avg_seconds` = 结束时间 − 开始时间，没有开始时间时用领取时间。
- **`avg_tool_calls`、`command_mix`、`same_round_retries`：** 只统计已经分析的轮。
- **`by_outcome`：** 两组分类会重叠。
  - 每一轮按最终状态归入一个状态组：`done`、`failed`、`cancelled`、`unknown`；
  - 每一轮最多再归入一个退出码组 `exit_<code>`，`<code>` 是这一轮第一次用 shell 跑固定路径脚本时记录的退出码（管道取整条命令的退出码）。没有这样的调用、没记录退出码、或还没分析的轮不进退出码组；
  - 每项是 `{key, rounds, avg_seconds, avg_tool_calls}`，按 `rounds` 降序、再按 `key` 排序。
- **`command_mix`：** shell 命令类调用（`run_command`、`terminal_session`）里各类命令的占比，保留 4 位小数。每次调用按主记录归类：`fixed_script` 是跑某个路径上的脚本文件，`adhoc_inline` 是 heredoc 形式的临时内联代码，`template` 是其余命令，读文档也算 `template`。`adhoc_inline` 就是"临时代码占比"，作为监控的健康指标，越低越好。
- **`same_round_retries`：** 同一轮里同一个脚本（路径加内容哈希，不看参数）重复跑的次数之和，也就是每个脚本的（出现次数 − 1）求和。

**通用：**
- 所有时间都是本地时区的 ISO 8601。
- `window_days` 不合法时返回 `INVALID_SCHEMA`。
- **刷新频率：** 统计按 owner 定期刷新，最多滞后一个刷新间隔加一次刷新耗时。间隔是设置项 `asset_usage_refresh_seconds`，默认 900 秒（15 分钟）；设为 0 时只随每日维护刷新。升级后每个 owner 的第一次刷新要把已有记录分析一遍（实测几秒），之后每次只读新增部分。
- 明细（每次调用、指纹）保留 31 天；轮次汇总、资产使用和 skill 事件保留 92 天。
- `assets.list` 的 `usage` 简表从这里取：监控的 `failed_rounds` 是 `by_outcome` 里 `failed` 组的轮数。

### 2.6 流程图 `Flow`

```json
{
  "root": "monitor:job_0123456789abcdef0123456789abcdef",
  "root_group": "monitor:job_0123456789abcdef0123456789abcdef@12",
  "groups": [{"key": "workflow:round_flow@3", "kind": "workflow", "id": "round_flow", "name": "巡检流程", "version": "3",
              "description": "前 200 字", "description_truncated": false}],
  "nodes": [{"key": "trigger:job_0123…/rule1", "type": "trigger", "group": "monitor:job_0123…@12", "label": "巡检 · 每 20 分钟",
             "rule_id": "rule1", "use_llm": true},
            {"key": "step:round_flow/run", "type": "step", "mode": "deterministic_script", "group": "workflow:round_flow@3",
             "label": "跑一轮", "description": "…", "asset": {"kind": "script", "id": "run_round", "version": "2"},
             "ui_position": {"x": 120, "y": 80}},
            {"key": "script:run_round@2", "type": "asset", "group": "script:run_round@2", "label": "跑一轮",
             "asset": {"kind": "script", "id": "run_round", "version": "2"}}],
  "edges": [{"from": "trigger:job_0123…/rule1", "to": "step:round_flow/run", "kind": "next"},
            {"from": "cond:round_flow/exit", "to": "step:round_flow/judge", "kind": "branch", "label": "run.exit_code = 10"},
            {"from": "step:round_flow/run", "to": "script:run_round@2", "kind": "uses", "source": "declared"},
            {"from": "trigger:job_0123…/rule1", "to": "script:run_round@2", "kind": "uses", "source": "observed",
             "count": 69, "rounds": 69, "rule_id": "rule1"}],
  "warnings": [{"code": "DESCRIPTION_REF_MISSING", "group": "monitor:job_0123…@12", "kind": "script", "id": "ip_lookup",
                "detail": "描述提到 script:ip_lookup，但引用里没有"}],
  "truncated": false
}
```

**`groups`：** 每个出现在图里的一等公民资产一组，`key` 格式为 `kind:id@version`（监控的 version 是逻辑版本，工作流、脚本是发布版本号）。页面可以按组着色。

**`nodes[].key` 的格式：**

| key | 含义 |
|---|---|
| `trigger:<job_id>/<rule_id>`，单任务监控为 `trigger:<job_id>` | 监控规则（触发入口） |
| `step:<workflow_id>/<step_id>` | 工作流步骤 |
| `cond:<workflow_id>/<step_id>` | 条件分支步骤（mode 为 `condition` 或 `condition_branch`） |
| `notify:<workflow_id>/<step_id>` | 通知步骤（mode 为 `notification`） |
| `notify:<job_id>/<rule_id>`，单任务为 `notify:<job_id>` | 监控规则的通知（`delivery.mode` 不是 `none` 时） |
| `kind:id@version` | 被引用的固定脚本、skill、未展开的子工作流（与组键相同）；找不到的资产为 `kind:id@` 并带 `missing: true` |

**`nodes[]` 字段：** `key`、`type`（`trigger`、`step`、`condition`、`notification`、`asset`）、`label`（最多 80 字），以及按类型出现的 `group`、`mode`、`description`（前 200 字）、`asset`（AssetRef + version）、`ui_position`、`rule_id`、`use_llm`、`delivery_mode`、`missing`。

**`edges[]` 字段：** `from`、`to`、`kind`，以及可选的 `label`、`source`、`count`、`rounds`、`rule_id`。

| `kind` | 含义 |
|---|---|
| `next` | 顺序执行：触发 → 执行目标工作流的入口步骤（工作流找不到时连到它的资产节点）、步骤 → 步骤（带画布标签时有 `label`）、触发 → 通知 |
| `branch` | 从条件分支步骤出去的连线，`label` 是画布标签，没有时是目标步骤的条件（例如 `run.exit_code = 10`） |
| `uses` | 引用资产，带 `source`。规则的执行目标是固定脚本时，触发节点用 `uses`（`declared`）边连到这个脚本 |
| `subworkflow` | 进入子工作流（连到子工作流入口步骤；成环、超深、不展开或找不到时连到子工作流资产节点） |

步骤之间的连线取步骤的 `next_step_ids`、画布连线 `edges` 和 `depends_on` 的并集；三者都没有时按步骤顺序串起来（与引擎默认顺序一致）。没有入边的步骤是入口。监控的执行目标工作流总会展开（`expand_subworkflows` 只管子工作流）。

**`edges[].source`：** 只在 `uses` 边上出现。
- `declared`：来自监控和规则的 `uses`、执行目标、步骤的 `script_id`、`skill_ids` 等声明，页面建议画虚线；
- `observed`：来自近 `observed_window_days` 天实际调用（S3 `observed_refs`），带 `count`（调用次数）、`rounds`（涉及轮数）、`rule_id`，页面建议画实线。只画已登记的脚本、工作流、skill（还没固化的指纹不进图，见候选）；边从调用所属规则的触发节点出发，找不到规则时从第一条规则出发；已经展开的工作流（执行目标或子工作流）本身就是图里的步骤，不再另画观察边，只参与下面两类提示。

**`warnings[].code`：**
- `DESCRIPTION_REF_MISSING`：某组（监控或展开的工作流）的描述提到了某个资产，但这组的结构化引用里没有（R4）；
- `DECLARED_NOT_OBSERVED`：监控级声明（规则执行目标、规则与监控的 `uses`、其他结构化引用）近期一次都没有调用（步骤内部的引用不在这里核对，引擎内的调用不按步骤记录）；
- `OBSERVED_NOT_DECLARED`：近期实际调用了，但监控和展开的工作流里都没有声明，带 `count`、`rounds`；
- `ASSET_REF_NOT_FOUND`：引用的资产在当前 owner 下找不到（节点带 `missing: true`）；
- `SUBWORKFLOW_CYCLE`：子工作流成环，没有再展开；
- `SUBWORKFLOW_DEPTH_LIMIT`：子工作流超过 5 层（根工作流为第 0 层），没有再展开；
- `FLOW_TRUNCATED`：图超过上限被截断，带 `dropped_nodes`、`dropped_edges`。

**上限与顺序：** 最多 500 个节点、2000 条连线，整个结果按单次返回上限留余量（约 240 KB）裁剪；超出时按构建顺序保留前面的部分，`truncated` 为 true 并给出 `FLOW_TRUNCATED`。同一个工作流只展开一次。顺序只由资产定义决定，重复查询结果相同。

### 2.7 候选 `Candidate`

候选由自动固化服务（`agent/assets/asset_candidates.py`）提供，接口原样返回它的结构：

```json
{"candidate_id": "cand_…", "kind": "script|workflow|skill", "status": "pending|auto_promoted|promoted|rejected",
 "source_monitor": {"kind": "monitor", "id": "job_0123456789…"},
 "evidence": {"fingerprint": "sha256:…", "path": "tmp/sum_bundle.py", "rounds": 6, "occurrences": 6,
              "window_days": 3, "sample_run_ids": ["…"]},
 "proposal": {"name": "汇总 bundle", "asset_id": "sum_bundle", "description": "…"},
 "promoted_asset": {"kind": "script", "id": "sum_bundle", "version": "1"},
 "rewire": {"status": "not_started|shadowing|diverged|switched|stopped|rolled_back", "parity": 1.0, "rounds_compared": 72},
 "uses": {"status": "declared|already|pending|skipped", "reason": "…"},
 "blocked": {"code": "SOURCE_CHANGED", "message": "…", "at": "…", "attempts": 1, "retry_after": 1765160000.0},
 "rejection": {"reason": "…", "actor": "…", "at": "…"},
 "created_at": "…", "updated_at": "…"}
```

- `status`：`auto_promoted` 达到门槛后自动固化；`promoted` 用户主动要求固化。
- `source_monitor`：按路径直接固化、又找不到对应监控时为 `null`。
- `evidence`：工作流候选另带 `sequence[{fingerprint, path, content_sha256, asset_id}]`（反复按同样顺序跑的那串脚本）。
- `proposal.asset_id`：建议的资产 ID。
- `promoted_asset.version`：有发布历史时是历史版本号，没有时是 `r<revision>`；工作流候选固化成草稿时为 `draft`（ID 已发布过时为 `published`）。还没固化时为 `null`。
- `rewire`：来源监控改为引用这个新资产的进度（只有工作流候选会变化），切换前要先经过影子运行（§8）。`status`：`not_started` 还没开始影子运行；`shadowing` 影子运行中、最近一轮一致；`diverged` 最近一轮不一致或影子期间监控被改过（继续比对，不切换）；`switched` 已自动切换到这个工作流；`stopped` 影子运行已停止；`rolled_back` 切换后又回退了。`parity` 是累计一致轮数 / 累计比对轮数（还没比对时为 `null`），`rounds_compared` 是累计比对轮数。来源监控对这个工作流的影子运行每变一次状态、每比对完一轮，这里同步更新一次；只有影子运行的监控就是候选的来源监控、影子候选就是这个工作流时才会更新。
- `uses`：固化后在来源监控 `uses` 里声明这个资产的结果：`declared` 已声明、`already` 原本就有、`pending` 待声明、`skipped` 没声明（`reason` 例如 `MONITOR_NOT_FOUND`、`USES_FULL`、`DESCRIPTION_FULL`、`NO_SOURCE_MONITOR`）。没有时为 `null`。
- `blocked`：自动固化被挡住的原因（错误码、说明、时间、已尝试次数、下次重试的 Unix 时间）；没有时为 `null`。
- `rejection`：拒绝原因（已脱敏，最多 500 字）、操作者和时间；没拒绝时为 `null`。

---

## 3. 各动作详细说明

### 3.1 `assets.list`（读）

| payload 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `kind` | `monitor\|workflow\|script\|skill\|all` | `all` | 其他值返回 400 `ASSET_KIND_INVALID` |
| `include` | array，取值 `description`、`usage`，不重复 | `["description"]` | 给 `[]` 时只返回基本字段 |
| `query` | string，1–256 字 | | ID、名字、别名、简介或描述全文里包含这段文字（不区分大小写） |
| `status` | string，1–32 字 | | 只返回 `status` 完全相同的项，取值见 §2.3 |
| `limit` / `cursor` | | 50 | 分页，见 §0.4 |

返回：`{"items": [列表项], "next_cursor": "…" | null}`，列表项见 §2.3。

### 3.2 `assets.get`（读）

| payload 字段 | 类型 | 说明 |
|---|---|---|
| `kind` | string | 必填，四类之一 |
| `id` | string，1–128 字节 | 必填。监控也可以填别名，例如 `job05` |
| `include` | array，取值 `description_history`、`usage` | 可选，默认 `[]` |

返回：`{"asset": 详情}`，见 §2.4。找不到返回 404 `ASSET_NOT_FOUND`。

### 3.3 `assets.topology`（读）

- payload：`{"root": "kind:id"}`，`root` 可选（3–300 字），不填返回整张依赖图；监控可以用别名。
- 返回：`{"nodes": [{"key", "kind", "id", "name", "version", "enabled", "missing", "in_cycle", "used_by_count"}], "edges": [{"from", "to", "relation"}], "cycles": [[key, ...]], "has_cycles": bool}`。
  - 节点键是 `kind:id`，按键排序；`missing` 为 true 表示被引用但找不到。
  - `relation`：监控指向工作流为 `triggers`，其余为 `uses_<kind>`（例如 `uses_script`）。
  - `root` 给出时只含从它出发能到达的部分。
- 错误：`root` 的 kind 不合法返回 `ASSET_KIND_INVALID`；不存在返回 `ASSET_NOT_FOUND`。

### 3.4 `assets.flow`（读）

| payload 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `root` | `{"kind", "id"}` | 必填 | 起点，只能是 monitor（可以用别名）或 workflow |
| `observed_window_days` | int，1–30 | 3 | 统计实际调用的时间窗 |
| `expand_subworkflows` | bool | true | 是否展开子工作流 |
| `include_observed` | bool | true | 为 false 时不画 `observed` 边，也不给 `DECLARED_NOT_OBSERVED`、`OBSERVED_NOT_DECLARED` |

返回：`Flow`，见 §2.6。可能的错误：`ASSET_KIND_INVALID`、`FLOW_ROOT_UNSUPPORTED`（起点是 script 或 skill）、`ASSET_NOT_FOUND`。

### 3.5 `assets.usage`（读）

| payload 字段 | 类型 | 默认值 |
|---|---|---|
| `kind` | string | 必填 |
| `id` | string | 必填（监控可以用别名） |
| `window_days` | int，1–90 | 7 |

返回：`Usage`，按资产类型不同，结构见 §2.5；`meta.provenance` 为 `projection`。资产不存在返回 `ASSET_NOT_FOUND`，`window_days` 越界返回 `INVALID_SCHEMA`。

### 3.6 `assets.candidates.list`（读）

| payload 字段 | 类型 | 默认值 |
|---|---|---|
| `status` | `pending\|auto_promoted\|promoted\|rejected\|all` | `all` |
| `kind` | `script\|workflow\|skill` | 不过滤；其他值返回 `ASSET_KIND_INVALID` |
| `source_monitor` | `{"kind": "monitor", "id"}` | 不过滤；kind 不是 monitor 返回 `ASSET_KIND_INVALID`；id 可以是别名 |
| `limit` / `cursor` | | 50 |

返回：`{"items": [Candidate], "next_cursor": "…" | null}`。

### 3.7 `assets.candidates.approve`（写，必须带 `idempotency_key`）

默认情况下，候选达到门槛会自动固化，不需要调用这个动作。只有用户主动说"把 X 固定下来"时才用。

| payload 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `candidate_id` | string，1–128 字节 | 必填 | |
| `name` | string，1–120 字 | 用建议值 | 可以覆盖 |
| `description` | string | 用建议值 | 可以覆盖，不能只有空白（`ASSET_DESCRIPTION_INVALID`） |
| `rewire` | bool | false | 为 true 时表示希望来源监控改为引用这个资产；影子运行由 agent 启动，比对通过后才切换 |

返回：`{"candidate_id", "status": "promoted", "asset": {"kind", "id", "version"}, "rewire": {"status": "not_started"}, "uses", "next_action"}`。
- 操作者记为"用户（插件页面）"。`pending`、`rejected` 的候选都可以固化。
- `rewire: true` 时 `next_action` 给出下一步说明：工作流是"草稿已就绪，补全发布后由 agent 对来源监控启动影子运行，比对一致后才切换"；脚本和 skill 已经在来源监控的 `uses` 里声明，不需要影子运行。本动作不会直接切换监控。
- 错误：`CANDIDATE_NOT_FOUND`、`CANDIDATE_ALREADY_SETTLED`，以及 §5 列出的固化失败错误码。

### 3.8 `assets.candidates.reject`（写，必须带 `idempotency_key`）

- payload：`{"candidate_id": "…", "reason": "可选，最多 500 字"}`。
- 返回：`{"candidate_id": "…", "status": "rejected"}`。之后同一种类、同一指纹在任何监控下都不再提议。
- 只有 `pending` 的候选可以拒绝；已经拒绝的再拒绝一次原样返回；已经固化的返回 `CANDIDATE_ALREADY_SETTLED`。

### 3.9 `assets.save`（写，必须带 `idempotency_key`）

| payload 字段 | 类型 | 说明 |
|---|---|---|
| `kind` | `workflow\|script\|skill` | 必填。`monitor` 返回 403 `ASSET_READ_ONLY`，其他值返回 `ASSET_KIND_INVALID` |
| `id` | string，1–128 字节 | 必填 |
| `definition` | object | 资产定义，见下。skill 不接受（只能改描述） |
| `description` | string | 新建、或逻辑有改动时必填（R2），否则返回 `ASSET_DESCRIPTION_STALE`；不能为空白、不超过 4000 字（`ASSET_DESCRIPTION_INVALID`） |
| `draft` | bool，默认 false | 只对工作流有效。为 true 时存成草稿：不发布、不能被监控引用、调度读不到。页面画图生成工作流时用这个，之后由 agent 补全、预览并发布 |
| `expected_revision` | int ≥ 0 | 并发保护。和当前定义版本号不一致时返回 409 `ASSET_REVISION_CONFLICT`。资产正被其他资产引用（例如被监控使用）时，修改定义必须带它，否则返回 409 `ASSET_REVISION_REQUIRED` |

`definition` 和 `description` 至少给一个（都没有返回 `INVALID_SCHEMA`）：

- **只给 `description`**：只改描述（工作流、固定脚本、owner 自己的 skill），来源记 `user`、显示名"插件页面"；`expected_revision` 核对定义版本号。skill 的版本号是 `skill_meta.json` 的 `revision`，每写一次描述也加 1（skill 的 SKILL.md 和版本不变）。内置、共享、插件、工作区 skill 返回 `ASSET_READ_ONLY`。
- **工作流 `definition`**：`{"descriptor": {"name", "summary", ...}, "steps": [步骤], "edges": [画布连线], "body_markdown", "enabled", "schedule_ids", "datasource_ids"}`，顶层其他键忽略。
  - 描述符的 `id`、`kind` 可以不给，给了必须是本工作流和 `workflow`；没给的 `access_targets`、`data_sources`、`credential_refs` 补空数组、`io_contract` 补空对象，没给 `name` 时用 ID。
  - `metadata` 里的宿主管理键会被剥离，并在返回的 `stripped_metadata_keys` 里列出。
  - 每个步骤至少要有 `step_id`、`name` 和合法的 `mode`（见 §2.4）；其余字段走与 agent 工作流工具 `save` 相同的严格校验，不通过返回 `ASSET_DEFINITION_INVALID`。
  - 存草稿（`draft: true`）时忽略 `description`，正式描述不变；发布草稿时由 agent 按 R2 补描述。
- **固定脚本 `definition`**：只认 `descriptor`、`code`、`entrypoint`（默认 `main.py`）、`interpreter`（`python3`、`bash`、`sh`，默认 `python3`）、`timeout_seconds`（默认 120），有其他键返回 `ASSET_DEFINITION_INVALID`。
  - 新建时必须有 `descriptor` 和 `code`。更新时 `definition` 里没给的项（例如只改 `code`）沿用当前值；给了 `descriptor` 就整份替换，缺省补齐规则同工作流。
  - 与 agent 脚本工具 `register`/`update` 同一保存路径。
- `definition` 的任何一层都不能写凭据引用（`credential_ref` 会被宿主拒绝，见 §0.4）。需要凭据的脚本或步骤，由 agent 在补全草稿时绑定（流程：页面画图存草稿 → agent 补全 → 预览 → 发布）。

返回：

```json
{"asset": {"kind": "workflow", "id": "round_flow"}, "revision": 4, "description_revision": 3, "draft": false,
 "stripped_metadata_keys": []}
```

- `revision`：保存后的定义版本号；存草稿时为 `null`（正式定义没变）。
- `description_revision`：保存后的描述版本号（存草稿时是当前正式描述的版本号）。
- `stripped_metadata_keys`：只改描述时没有这个字段。

---

## 4. 命令（飞书和 TUI 输出一致）

| 命令 | 输出 |
|---|---|
| `/schedule` | 不变：列出监控名、别名、状态、创建者、最近运行 |
| `/schedule <ID或别名>` | 名字；描述（第几版、修改时间、修改人；没有时写"暂无描述"）；逻辑版本；创建依据（有时）；每条规则（时间、是否用模型、`uses`）；执行目标；前后置检查；通知方式；有影子运行时多一行影子状态（候选工作流和版本、状态、进度） |
| `/schedule shadow <ID或别名>` | 影子运行详情：状态、候选工作流和版本、进度（连续一致轮数/小时数、累计比较/一致/跳过轮数）、最近 10 轮的比对结果、最近一次不一致的差异摘要；没有影子运行时如实说明 |
| `/workflow` | 每行一个工作流：`名字（ID） v版本 启用/停用 被N个监控使用 最近运行 时间` |
| `/workflow <ID>` | 名字；描述（描述版本、修改时间、作者、来源）；版本、状态、层；步骤（按顺序列出步骤名）；引用了哪些脚本和 skill；被谁使用（含监控）；运行摘要和最近错误；未发布草稿（有时）；近 30 天使用统计 |
| `/script` | 每行一个固定脚本：`名字（ID） v版本 运行N次 最近状态 X 被N处引用` |
| `/script <ID>` | 名字；描述；版本、状态、层；引用；被谁使用；运行摘要（共几次、最近一次、连续失败次数）和最近错误；近 30 天运行统计（含指纹命中） |
| `/skill` | 每行一个 skill：`名字（ID） v版本 生命周期 主动使用 N 涉及任务 N` |
| `/skill <ID>` | 名字；描述（没有单独描述时取 SKILL.md）；版本、生命周期（含"还差 N 次转正"）、来源；适用场景；引用；被谁使用；近 30 天主动使用、涉及任务和效果 |
| `/skills` | 保持原有功能，负责学习、提案和维护 |

- 四个查看命令都只读，只显示当前会话所属 owner 的资产。
- 飞书上列表最多显示 50 行，超过时提示用 `/<kind> <ID>` 看单个详情；详情里的描述超过 1500 字时截断，并提示到 TUI 看全文。`/schedule <ID>` 的长描述不截断，由飞书出站按 8000 字分段发送。

---

## 5. 错误码

资产接口返回的领域错误码（`outcome` 都是 `not_started`，没有写入）：

| code | HTTP | 含义 | 调用方怎么处理 |
|---|---|---|---|
| `ASSET_NOT_FOUND` | 404 | 资产不存在，或不在当前 owner 下 | 检查 kind 和 id |
| `ASSET_KIND_INVALID` | 400 | `kind` 取值不合法（按动作要求） | 只能用该动作允许的资产类型 |
| `FLOW_ROOT_UNSUPPORTED` | 400 | `assets.flow` 的起点不是 monitor 或 workflow | 换一个起点 |
| `ASSET_DESCRIPTION_STALE` | 400 | 新建或改了逻辑，但没有同步提交描述（R2） | 带上新的 `description` 重新提交 |
| `ASSET_DESCRIPTION_INVALID` | 400 | 描述为空、只有空白，或超过 4000 字 | 修正描述后重新提交 |
| `ASSET_DEFINITION_INVALID` | 400 | 定义没通过校验，例如步骤 mode 非法、缺字段、skill 带了 definition、非工作流带 `draft: true` | 按 `message` 修正 |
| `ASSET_READ_ONLY` | 403 | 资产不能经本接口修改：监控、内置/共享/插件/工作区 skill | 不要修改这个资产；监控请在对话里让 agent 改 |
| `ASSET_REVISION_CONFLICT` | 409 | `expected_revision` 和当前版本不一致 | 重新读取后再提交 |
| `ASSET_REVISION_REQUIRED` | 409 | 资产正被其他资产引用，修改定义时没带 `expected_revision` | 读取当前 `revision` 后带上重新提交 |
| `CANDIDATE_NOT_FOUND` | 404 | 候选不存在 | |
| `CANDIDATE_ALREADY_SETTLED` | 409 | 候选已经固化或被拒绝 | 重新读取当前状态 |

候选服务的其他错误码原样透传（`outcome` 为 `not_started`），HTTP 为 400：`CANDIDATE_PATH_INVALID`、`SOURCE_UNAVAILABLE`、`SOURCE_CHANGED`（源文件内容已经和候选记录时不同）、`SOURCE_NOT_TEXT`、`SOURCE_SECRET_PATH`、`SCRIPT_INTERPRETER_UNSUPPORTED`、`SCRIPTS_NOT_PROMOTED`（工作流候选序列里的脚本还没固化）、`ASSET_ID_UNAVAILABLE`（没有可用的资产 ID）。候选列表参数不合法时返回 `INVALID_SCHEMA`。

宿主通用错误码（含义不变）：`INVALID_SCHEMA`（400，参数不合法、身份键、读带 key、写缺 key）、`CAPABILITY_DENIED`（403）、`TARGET_DENIED`（403，`as_user` 不被允许）、`USER_SESSION_INVALID`（401）、`CURSOR_EXPIRED`（409）、`IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD`（409）、`RATE_LIMITED`（429）、`PAYLOAD_TOO_LARGE`（413）、`HOST_NOT_READY`（503，例如候选服务未安装）、`STORE_UNAVAILABLE`（503，读失败）、`OUTCOME_UNKNOWN`（503，写结果未知）。

`SCHEDULER_RECENT_MONITOR_EXISTS` 只返回给 agent 的监控工具，不出现在本接口：新建监控时，同一会话最近已经建过一个监控（R1），agent 改为给已有监控加规则，或者在 `new_monitor_basis` 里引用用户"再建一条"的原话。"同一会话最近"的时间窗是设置项 `scheduler_recent_monitor_window_seconds`，默认 21600 秒（6 小时），范围 0–86400；设为 0 时只拦同一轮对话里的第二次新建。

影子运行（§8）的错误码也只返回给 agent 的监控工具，不出现在本接口：`SCHEDULER_SHADOW_INVALID`（参数不合法，修正后重试）、`SCHEDULER_SHADOW_CANDIDATE_UNSUPPORTED`（候选不是已发布的工作流版本）、`SCHEDULER_SHADOW_UNSUPPORTED`（两条及以上规则的监控暂不支持）、`SCHEDULER_SHADOW_SANDBOX_UNAVAILABLE`（没有执行沙箱，不能用 `run` 策略）、`SCHEDULER_SHADOW_EXISTS`（已有进行中的影子或仍在回退保留期的切换）、`SCHEDULER_SHADOW_NOT_FOUND`（没有影子记录）、`SCHEDULER_SHADOW_NOT_ACTIVE`（影子已不在进行中）、`SCHEDULER_SHADOW_ROLLBACK_UNAVAILABLE`（没有可回退的切换或归档已过期）、`SCHEDULER_SHADOW_ROLLBACK_REFUSED`（切换后监控又被改过，不能一步回退）。

流程图（`assets.flow`）的 `warnings` 里可能出现：`ASSET_REF_NOT_FOUND`、`DESCRIPTION_REF_MISSING`、`DECLARED_NOT_OBSERVED`（声明了但近期运行没观察到）、`OBSERVED_NOT_DECLARED`（运行里观察到了但没声明）、`SUBWORKFLOW_CYCLE`、`SUBWORKFLOW_DEPTH_LIMIT`、`FLOW_TRUNCATED`。这些只是提示，不影响返回结果。

查看命令（§4）失败时的错误码：`ASSET_VIEW_USAGE`（参数多于一个）、`ASSET_VIEW_UNAVAILABLE`（清单读取失败，未做任何修改）。

agent 的监控工具在新建或修改成功时，还可能带上不阻断的提示 `warnings`，同样不出现在本接口里：
- `ASSET_REF_NOT_FOUND`：`uses` 里的资产在当前 owner 下找不到；
- `DESCRIPTION_REF_MISSING`：描述里提到了某个资产，但 `uses` 里没有（R4）；
- `ASSET_INDEX_UNAVAILABLE`：资产清单暂时读不到，没做上面两项检查。

---

## 6. 存量描述回填（R3）与兼容性

### 6.1 回填怎么跑

- **范围：** 每个 owner（本机 main 和每个飞书 owner）里 `description_source` 为 `none` 的调度监控、owner 层工作流（不含隐藏的组合工作流）、owner 层固定脚本、owner 自建或学习来的 skill。内置、共享 skill 用 SKILL.md 自带描述，不补；有 SKILL.md 描述的 skill 也不补。
- **时机：** Gateway 的 owner 维护拍（本机 main 每拍，飞书 owner 轮到时）和独立 CLI 维护入口，紧跟使用统计刷新之后、同一启动保护期规则。进程启动后第一次见到某个 owner 只记下时间，15 分钟后才第一次检查（预热：每轮对话后都会走维护入口的短命 CLI 进程和启动高峰不会发起后台模型调用）；之后每个 owner 至多每 15 分钟检查一次；上次检查已经没有待补资产时，下一次全量检查在 6 小时后（重写请求仍每 15 分钟检查）。
- **每遍：** 最多补 `asset_description_backfill_max_assets` 个（默认 5），先处理重写请求（按登记先后），再按种类（监控、工作流、脚本、skill）和 ID 顺序补 `none` 资产。维护拍上只做选择；生成和写入在进程级模型调用池的后台线程里进行，全进程同时最多 2 个 owner 在回填，每个 owner 最多 1 个。
- **生成：** 本机 main（以及独立 CLI 自己的 owner）用 owner 自己的辅助模型写；飞书 owner 在 Gateway 里没有自己的 agent 可用，用按定义生成的模板写，不借用 main 的模型和用量账。模型失败或回复不合格时也用模板。改动摘要写明来源，例如"R3 回填：agent 按定义生成描述"或"R3 回填：模型不可用，按定义自动生成（模板）"。
- **安全：** 写入前重读资产，定义版本（监控为逻辑版本）或描述版本变了就跳过；写入在原存储锁内再核一次描述版本，所以用户写的描述（`source = user`）绝不会被覆盖。重复执行幂等：已有描述的资产不再选中。
- **设置项：** `asset_description_backfill_enabled`（默认 true，关掉后不再补写）、`asset_description_backfill_max_assets`（默认 5）。

### 6.2 描述重写请求

自动固化（候选服务）等后台流程可以登记"这个资产的描述要由模型重写一遍"：`agent/assets/description_backfill.py` 的 `request_description(owner_home, kind, asset_id, *, purpose='promotion', reason='')`。请求存在 `data/asset_description_requests/<哈希>.json`（每个资产一个文件，同一资产重复登记只保留一份），每个 owner 最多 64 个，满了丢弃新请求；每个请求最多尝试 3 次，第 3 次仍没写成就作废。处理时同样不覆盖用户写的描述，资产已删除或描述来源是 user 时请求直接作废。

### 6.3 兼容性

- **新字段都是可选的。** 存量资产的 `description` 为空串，`description_source` 为 `none`；R3 回填后会自动补上。
- **旧客户端不受影响。** 不认识的新字段直接忽略即可；旧的 `/plugin-host/query` 主题保持不变。
- **可以回退。** 回退到 `155d6e71a` 时，旧版本忽略新字段、描述文件和重写请求目录，不报错，已用线上数据副本验证（新 → 旧 → 新）：
  - 旧版本能正常列出和读取四类资产，读取含新设置项的配置文件不报错；
  - 旧版本不显示描述；它做的逻辑改动不检查 R2，也不更新描述；保存工作流时描述文件和重写请求原样保留；
  - 再升级回来后，描述照常显示，留下的重写请求照常处理；下一次逻辑改动会要求补描述。

---

## 7. 自动固化与修复任务

### 7.1 什么会被固化

- **来源：** 只看监控运行里结构化的调用记录（脚本路径 + 内容哈希、读过的文档），不调用模型、不改监控提示词和运行路径。一次性的 heredoc 和模板命令不算。
- **门槛：** 同一个监控在最近 `asset_promotion_window_days` 天（默认 3）里，至少 `asset_promotion_min_rounds` 轮（默认 3）用到同一内容，就生成候选并自动固化；用户直接说"把 X 固定下来"时立即固化，不看门槛。两个设置项都在 `capability_config.yaml`。
- **种类：**
  - 脚本（`.py/.sh/.bash`）：按内容原样登记成固定脚本，同内容的已有脚本直接复用；ID 取文件名，被占用时加内容哈希后缀；
  - skill（被反复读取的 `.md/.txt`）：登记成未启用的 skill（`enabled: false`），不进索引，不影响现有对话；
  - 工作流：同一监控至少 3 个已固化脚本、在门槛轮数里按同样顺序运行时，生成一个工作流**草稿**（不发布、不能被监控引用或运行）。切换监控到这个工作流要走影子运行（§8）。
    agent 的 `workflows` 工具 `list` 会在 `drafts[]` 里列出未发布的草稿（`workflow_id`、`name`、`summary`、`draft: true`、`base_version`、`updated_at`，自动生成的另带 `source_monitor`，即来源监控的 `job_id`），所以 agent 知道哪个监控已经有可用的工作流；没有草稿时不返回 `drafts`，带 `lifecycle`/`scope_mode`/`space_id` 过滤时也不列草稿（草稿没有这两项），`query` 与正式列表同样匹配。草稿超过 14 天未发布会被清理。
- **登记后：** 脚本和 skill 写入来源监控的 `uses`，并在监控描述里加一行"【自动固化的资产】…"（R2，改动进描述历史）；同时登记一次描述重写请求（§6.2），由回填用模型重写描述。
- **源文件从哪里读：** 调用记录里的相对路径以那次调用的工作目录（`working_dir`）为基准，每次调用都记下这个目录。固化时依次在这些目录、来源监控会话的 cwd、owner 工作区、owner 根里找内容哈希一致的文件。除本机管理员（local/main）外，其它 owner（包括飞书用户）只从自己的 owner 根内读源文件：经链接、硬链接或绝对路径指向根外的文件一律不读，候选按 `SOURCE_UNAVAILABLE` 退避。
- **失败：** 原因记在候选的 `blocked`，候选保持 `pending`，按 1 小时 × 尝试次数退避（最长 24 小时）后自动重试。被拒绝的（种类, 指纹）在任何监控下都不再提议。
- **时机：** 和使用统计刷新同一个维护拍、同一间隔（`asset_usage_refresh_seconds`，默认 900 秒），每拍最多 2 秒、最多固化 16 个。
- **对话里的用法：** agent 的 `scripts` 工具有 `promote`（按 `path` 或 `candidate_id` 立即固化）和 `reject_candidate`（带 `reason`）两个动作；页面用 §3.6–3.8 的 `assets.candidates.*`。

### 7.2 修复任务

- **来源：** 工作流运行失败（或暂停待恢复）时运行记录里标了 `needs_repair` 的步骤，以及执行目标是固定脚本的监控失败轮。回看 2 天，每拍最多 64 个运行。
- **去重：** 同一资产同一版本只开一个修复任务，再次失败只累加次数、刷新最近一次失败（运行 ID、步骤、错误码、脱敏后的错误）。
- **唤醒：** 开出任务后唤醒对应监控所在的会话（原因 `asset_repair_required`），由 agent 自己修，不需要用户确认。
- **关闭：** 只有发布了新版本、并通过不执行任何副作用的校验（工作流解码 + 预览，脚本静态检查）后才关闭；校验不过时任务保持打开并记下原因。维护拍会自动检查并关闭。
- **服务函数：** `list_repairs(owner_home, *, status='open', limit=50)`、`close_repair(owner_home, repair_id, *, actor='agent', now=None)`（错误码 `REPAIR_NOT_FOUND`、`REPAIR_FIX_NOT_PUBLISHED`）。本接口暂不开放修复任务的动作。
- **存储：** 候选、维护状态和修复任务都在 owner 已有的 `data/asset_run_summary.sqlite3` 里（表 `asset_candidates`、`asset_candidate_state`、`asset_repairs`）。回退到旧版本时旧版本忽略这些表。

---

## 8. 监控影子运行

### 8.1 是什么

把一个监控换成工作流之前，先让工作流"影子运行"：生产照常按原逻辑跑，每轮结束后用同样的输入在影子里跑一遍工作流，比较两边的结果。连续一致达到门槛后自动切换，并发通知；不一致就继续比对、不切换。全程不需要用户确认（R2），用户随时可以问状态、停止或回退。

### 8.2 怎么用（对话）

在 TUI 或飞书里直接对 agent 说，例如"把 job50 改成工作流，先影子运行"。该监控已有自动生成的工作流（§7.1）时，agent 只需传 `job_id` 调 `shadow_start`：宿主自己找到这个工作流，还只是草稿就按候选里登记的描述发布一次（与 `workflows publish` 同一路径：完整校验、描述、版本记录），再用发布出的版本开始；已经发布过的直接用最新版本，不再发布。没有自动生成的工作流时，agent 先把逻辑做成工作流并发布，再带 `candidate` 调用：

| 动作 | 参数 | 作用 |
|---|---|---|
| `shadow_start` | `job_id`、`candidate?{kind: "workflow", id, version, inputs?}`、`description_after_switch?`、`parity?`、`step_policies?`、`switch_policy?` | 开始影子运行；给出的候选必须是已发布的工作流版本，省略时用该监控自动生成的工作流（只有草稿时先自动发布；没有时返回 `SCHEDULER_SHADOW_INVALID`）；只登记、不改监控本身 |
| `shadow_status` | `job_id` | 只读，返回状态、进度、最近几轮和下一步 |
| `shadow_stop` | `job_id` | 停止进行中的影子运行，不改监控 |
| `shadow_rollback` | `job_id` | 把自动切换一步回退到切换前的执行目标和描述 |

- `parity` 声明怎么算"一致"：`effect_scripts[{label, script_id, production_paths, compare_args}]` 比较有副作用的脚本调用（生产里同样的调用、同样的参数），`facts[{name, production{script, field, regex, group, occurrence}, shadow{step_id, path}}]` 比较从生产输出和影子步骤里各取出的一个值。脚本按结构化资产 ID 对应，生产调用没有资产 ID 时按路径对应。
- **最小调用：** 只给 `job_id`（该监控没有自动生成的工作流时再加 `candidate`）就能开始，其余参数有缺省：`parity` 缺省把候选工作流里每个带 `script_id` 的脚本步骤都当效果脚本（同一脚本只列一次，`label` 用步骤 ID，比较调用次数和参数）；`step_policies` 缺省让所有脚本步骤 `replay`（找不到生产这一轮同一调用就 `block`，退出码只认 0）；`description_after_switch` 缺省按切换后的执行目标自动生成（`【执行】执行工作流 <id> v<版本>`）。生产脚本是包装过的、退出码另有含义或需要取事实时，再显式给出 `parity` 和 `step_policies`。
- `step_policies` 按 `step_id` 规定影子里每个脚本步骤怎么跑：`replay` 复用生产这一轮同一脚本的真实输出（不重复产生副作用；生产里找不到对应调用时按 `fallback` 处理，`block` 或 `run`）、`run` 在严格沙箱里真的执行（必须声明 `read_only: true`，写到沙箱外会被拒绝；Linux 需要 bubblewrap，macOS 用 sandbox-exec）、`block` 不执行。没写策略的脚本步骤按 `block` 处理；其它有副作用的节点（agent 任务、通知、审批、工具、HTTP、子工作流）只能 `block`。纯条件节点照常算，模型分析节点真实调用模型（不能调用工具）。
- 返回结果都带 `status`、`progress`、`rounds`、`next_action`；错误码见 §5。
- 支持单任务监控：旧单任务（没有 `rules`）和只有一条规则的监控。只有一条规则时，切换只改这条规则：`execution_target` 写成候选、`use_llm` 改为 `false`，规则编号、提示词、计划和下一次运行时间都不变；回退恢复这条规则原来的执行方式。两条及以上规则的监控返回 `SCHEDULER_SHADOW_UNSUPPORTED`（不要为此另建或拆分监控）；影子期间监控被加成多规则时，影子停止（`stopped`），不切换。

### 8.3 什么时候切换

- **门槛：** 连续一致至少 `scheduler_shadow_min_rounds` 轮（默认 72，范围 1–10000）**并且**连续一致至少 `scheduler_shadow_min_hours` 小时（默认 24，范围 0–720）。两个设置项在 `agent_config.yaml`，`shadow_start` 的 `switch_policy` 可以对单个监控覆盖。
- **不一致：** 任何一轮不一致，连续计数清零，状态变成 `diverged`，继续比对；之后再一致会回到 `shadowing`。不一致的通知（`monitor_shadow_diverged`）同一监控 24 小时内最多一次。
- **回放输出不合合同也算不一致：** `replay` 复用的生产输出过不了该脚本的输出合同（例如固定脚本要求单行 JSON，而生产里的原脚本打印的是普通文本）时，这一步按退路 `block` 给中性输出，但这一轮记为不一致，差异写明"回放的生产输出不符合脚本输出合同（例如不是 JSON），切换后这一步会失败"。这样直接拿工作区原脚本自动固化成的工作流不会因为中性输出碰巧一致而被切换。
- **跳过：** 生产这一轮没成功、使用统计还没覆盖到这一轮（最多等 2 小时）、影子执行忙或丢失、读不到生产输出时，这一轮记为跳过，不算一致也不算不一致。
- **影子期间监控被改：** 不切换，状态变成 `diverged`，按新逻辑从零重新计数。
- **切换：** 达标后把监控的执行目标改成固定版本的工作流（`execution_target: {kind: workflow, asset_id, pinned_version}`），描述换成 `description_after_switch`（进描述历史，R2），并在监控所在会话发通知（`monitor_shadow_switched`）。

### 8.4 回退

- 切换后 30 天内，只要监控没被再改过，`shadow_rollback` 一步恢复切换前的执行目标和描述（描述历史摘要"回退到切换前"）。
- 切换后监控又被改过时返回 `SCHEDULER_SHADOW_ROLLBACK_REFUSED`，需要用 `update` 显式修改；超过 30 天返回 `SCHEDULER_SHADOW_ROLLBACK_UNAVAILABLE`。

### 8.5 查看

- 命令：`/schedule <ID或别名>` 里的影子状态行、`/schedule shadow <ID或别名>`（§4），飞书和 TUI 输出一致。
- 页面：对应工作流候选的 `rewire`（§2.7）。

### 8.6 存储与兼容性

- 每个监控一个记录 `data/scheduler/shadows/<job_id>.json`（`scheduler_monitor_shadow.v1`），在原调度账本写锁内读改写，不新增锁；最多保留 200 轮比对日志，72 轮时约 33 KB。
- 切换只通过原有的监控修改入口写 `execution_target` 和描述，不改运行记录、运行历史和使用统计。
- 回退到 `155d6e71a`：旧版本忽略影子记录，照常读写和运行（含已切换的工作流执行目标）；再升级回来后影子记录照常读取，可以继续切换或回退。已用线上数据副本在本机 main 和飞书 owner 上验证（新 → 旧 → 新 → 旧 → 新）。

---

## 9. 工作流里的固定命令（`run_command` 步骤）

监控每轮跑的固定命令（例如 `cd <任务目录> && python3 -m <模块> --round …`）可以直接做成工作流步骤，在原目录、用和 agent 相同的权限运行（owner 沙箱：写入限于 owner 根，网络照常）。对话里运行工作流、监控按执行目标运行工作流走同一条路径，本机 main 和飞书 owner 一致。

- **写法：** `mode: "tool_call"`，`tool_spec: {"tool_name": "run_command", "arguments": {"command": "...", "working_dir": "<原目录>"}, "ok_exit_codes": [0, 10]}`。`arguments_map` 可以从 `$inputs` 或前面步骤的输出取参数，但只能整体取值：不能把输入嵌进命令串里，所以每次会变的值（例如每次不同的 IP、时间）目前不能代入 `run_command` 命令，这样的命令留在监控 prompt 里。
- **`ok_exit_codes`（可选）：** 按成功记录的退出码，1–16 个 0–255 的整数，0 总是成功；只用于 `run_command`，用在其它工具上或取值不对时保存直接被拒绝。监控用退出码当信号（例如 10 表示有变化）时要写上，否则非零退出码按失败处理（原行为，错误码 `COMMAND_FAILED`）。
- **输出：** 步骤输出是原工具回执，另加顶层 `return_code`（整数）、`stdout`、`stderr`（字符串，与回执同一份，已脱敏；超过 12,000 字时和模型看到的正文一样保留头尾、省略中段）。退出码在 `ok_exit_codes` 里时，输出的 `ok`、`status`、`error_code` 按成功记录（`true`、`succeeded`、空），回执的 `effect_outcome` 为 `succeeded`。工作流描述符的 `io_contract.outputs` 只能写最后一步真有的输出键（这里是 `return_code`、`stdout`、`stderr` 和回执原有的键），写了没有的键，每次运行都会在命令跑完后按 `WORKFLOW_OUTPUT_CONTRACT_VIOLATION` 失败。（E2E 实测：两个通道的 agent 都常声明 `stdout`；之前步骤输出没有这个键，整理好的工作流每轮都失败，监控退回手工执行。）
- **分支：** 后续步骤用条件判断退出码，例如 `{"op": "eq", "ref": {"step_id": "check", "key": "return_code"}, "value": 10}`；条件不满足的步骤记为 `skipped`。
- **兼容性：** 回退到不认识 `ok_exit_codes` 的旧版本时，旧版本照常读取这些工作流，只是非零退出码又按失败处理。已验证（新 → `155d6e71a` → 新）：线上数据副本和 10 倍副本上（本机 main 和飞书 owner），旧版本照常列出和读取全部工作流，不改存储的定义；旧版本运行时退出码 10 按 `COMMAND_FAILED` 失败，升级回来后照常成功并分支。

---

## 10. 监控自动整理成工作流（整理轮）

长期运行、每轮都由模型跑同样固定命令的监控，会被后台发现，并给这个监控安排一轮"整理轮"：agent 在这一轮里把这些命令整理成工作流，让监控每轮先跑这个工作流，再做需要模型判断的部分（工作流是主干）。全程不需要用户确认。用户自己要求做成工作流时不用等这一步（`schedule` 工具的说明里写了做法）。

- **哪些监控会整理（全部满足）：**
  - 在用（`active`）、有所在会话、没有整体执行目标，监控级 `uses` 里没有工作流；
  - 命令出现在模型跑的部分：单任务监控（`use_llm` 不为 false），或规则监控里 `use_llm: true`、没有执行目标、规则 `uses` 里也没有工作流的规则。纯工具规则（`use_llm: false`）本来就是固定执行，它跑的命令不算；
  - 同一条命令（固定脚本，或查看类小工具以外的命令模板；时间、编号、IP 等数字按同一模板算）在最近 `asset_promotion_window_days` 天（默认 3）里至少 `asset_promotion_min_rounds` 轮（默认 3），并且整个窗口都在跑：最早一次在窗口第一天内，最近一次在最后一天内。刚建或刚改流程的监控要攒满一个窗口才会整理。
- **整理轮：** 调度账本里这个监控自己的一轮，`trigger` 为 `workflow_adoption`，和失败调查轮（`failure_investigation`）同一种形状：会话（或规则原来的执行方式）、创建人身份和通知方式都沿用监控自己的；提示词换成整理说明；不跑预检、后检和执行目标。多规则监控用样例轮所在的那条模型规则。
  - 提示词逐条列出证据：最近一轮里的原命令（脱敏，每条最多 600 字，最多 8 条；这一轮里没有的命令给脚本路径或命令模板）、工作目录、窗口内的轮次数、退出码分布，然后写做法。
  - 工作目录按窗口内的统计给：同一目录占这条命令一半以上的调用才给（飞书 owner 的轮次都在 owner 根里跑）。TUI 经 Gateway 的轮次各在自己的临时目录（owner 根下 `runs/<日期>/<编号>`，过后会被清理）里跑，这时不给目录，写明"各轮不同"和不同目录数，要求步骤不写 `working_dir`、命令里用到的目录写成绝对路径。（E2E 实测：之前给的是样例那一轮的临时目录，agent 照着写进了步骤，这个目录被清理后步骤就会失败。）
  - 为什么是监控自己的一轮，而不是唤醒会话：内部唤醒回合不挂任务，既没有会话也没有发起人身份，`schedule update` 在两个通道都会被拒（`CHANNEL_ACTOR_IDENTITY_INVALID`，E2E 实测）。整理轮带着创建人身份：TUI 是本机创建者，飞书是原发起人。身份校验没有放宽，也没有新加锁，预约走调度账本原有的写事务和全局到期索引。
  - 不算业务轮：成功不清零、失败不累加监控的连续失败，不触发退避、失败调查或单次重试。`schedule history` 可以按 `trigger` 查到。
  - 这一轮的回复按监控原来的通知方式发出：说明改了什么，或者为什么没改。
- **agent 怎么做：** `schedule get` 看监控 → `workflows save` 建工作流并发布：每条命令一个 `run_command` 步骤，原命令，证据给了工作目录的写进 `working_dir`，按需写 `ok_exit_codes` 和按 `return_code` 的条件，`io_contract.outputs` 只写真有的输出键（§9）→ `schedule update`：prompt 改成每轮先 `workflows run` 再做需要模型判断的部分，`uses` 加上这个工作流，同时给出新的完整描述。命令里每轮会变的值目前不能代入 `run_command`，这样的命令留在 prompt 里；命令其实每轮不同或只是临时排查时不整理。这一轮不执行监控原来的巡检业务。
- **次数：**
  - 同一监控、同一批命令只安排一次，命令集合变了才会再安排。
  - 监控正在跑（有活动运行）或状态刚变时记 `busy`，不占次数，下一拍再试。正在影子试运行（§8）的监控先不整理。
  - 预约失败或一条原命令都没读到时，下一拍再试，最多 3 次；第 3 次仍没读到原命令，就只带统计照排。
  - 每拍最多 2 个，和 §7 同一个维护拍、同一 2 秒预算，不调用模型。
- **开销：** 原命令只从 owner 主索引和这一轮自己的运行归档索引里取，不枚举全部历史运行。线上数据副本上（本机 main 3,717 轮，10 倍放大 37,170 轮）：不需要整理时整拍 12.6 / 22.8 ms，飞书 owner 11.2 / 12.7 ms；预约整理轮的那一拍（含读证据、打开可写调度账本、写事务和到期索引）55.6 / 145.1 ms，下一拍不再预约 19.4 / 34.6 ms（这组是和回归测试同时跑的，机器负载偏高）。
- **存储：** 状态在 `data/asset_run_summary.sqlite3` 的 `asset_candidate_state` 表（键 `adoption`，条目里记 `run_id`），只保留在用监控的条目，没有变化时不写。整理轮本身是调度账本里的一条普通运行记录（`store.json` 的运行、`history.jsonl`）。旧版本不读这个键。
- **兼容性：** 回退到旧版本时，旧版本照常读取带 `trigger: workflow_adoption` 的运行和历史；还在排队的整理轮由旧版本当作普通一轮执行。旧版本不认识这个 trigger，这一轮如果失败，会给单任务监控计一次连续失败。已验证（新 → `155d6e71a` → 新）：线上数据副本和 10 倍副本上（本机 main 和飞书 owner），旧版本照常列出监控、读历史和活动运行，能领取并跑完排队中的整理轮；升级回来后历史完整，可以再次预约整理轮，监控的失败计数不受新版本整理轮影响。

---

## 11. 改了工作流，提醒核对用到它的监控

工作流和监控各存各的。工作流里改了做法（例如取日志 1-2 改成 1-3），监控的 prompt 或描述如果还写着旧做法，监控就会照旧说明办事。之前只有不带 `expected_revision` 的保存被拒时才会列出依赖方，带上以后保存成功就没有任何提示。

- **什么时候提醒：** `workflows save`（正式保存）、`publish`、`rollback` 改动已有工作流，并且有监控用到它时。用到的口径和 `impact` 相同：监控级或规则级 `uses`、执行目标、绑定、组合。新建工作流和存草稿不提醒。
- **结果里多两个字段：**
  - `monitors_to_review`：每个监控的 `monitor_id`、`alias`；有固定版本时带 `pinned_version` 和 `upgrade_policy`。
  - `monitor_review_note`：提醒 agent 逐个 `schedule get`，核对 prompt 和描述是否还和这一版工作流对得上，对不上就 `schedule update` 一起改。
- **哪些监控会跑新版：** 没有 `pinned_version` 的监控下一轮起就跑刚保存的这一版；有 `pinned_version` 的继续跑固定的那一版，`upgrade_policy` 为 `follow_compatible` 的在新版兼容时自动跟上。
- **失败语义：** 监控列表在写入前取；取不到（监控记录损坏）时不保存，不会出现“已经保存了却报错”。
- **开销：** 同一份监控列表也用在 `workflows get` 和 `impact` 上，现在改为轻量投影：同一盘点和 ID 校验、同一 refs 与绑定字段，不读最近运行（原来每个监控都要重读整份 `store.json` 并查历史索引）、描述旁路和版本索引。线上数据副本和 10 倍监控副本上（本机 main 和飞书 owner），新旧列表对全部工作流逐个比对一致。耗时（机器负载约 10 时测）：
  - 线上数据副本（本机 main 2 个监控，飞书 owner 30 个）：每次保存多约 5–20 / 25–90 ms。
  - 10 倍监控（20 / 300 个）：多约 20–50 / 230–400 ms；改成轻量投影前，300 个监控时约 2–2.6 秒。
- **兼容性：** 只多了结果字段，不改存储；旧版本没有这两个字段。

---

## 12. 保存被拒时说清原因，不替模型补值

`workflows save` 缺字段、类型不对时，宿主不补默认值，也不替模型改写：照样拒绝，但拒绝里要说清是哪个字段、收到的是什么形状、该怎么写，让模型自己改。原来只回"期望 array, 实际 string"或"工具参数不合法"，MiniMax 在 E2E 里常对同一个错连撞多次（4 轮共 94 种不同的被拒写法；`workflow_output_contract_version` 写成字符串 `"2"`，在一次整理轮里被同一个错拒了 13 次，最多连续 6 次）。草稿（`draft=true`）仍按原样宽松补空值，没变。

- **参数校验（进处理器之前，所有工具共用）：** 只按结构化事实生成说明，不回显参数值。
  - 必填的数组/对象漏填："必填缺失，期望 array；没有内容也要显式写 []"。只在空数组/空对象本身合规时这样提示；有 `minItems`、必填子字段或分支的字段改为列出"对象里至少要有 …"。
  - 写成空字符串、空对象当数组等："收到的是空字符串，没有内容就写 []（JSON 值本身，不加引号）"。
  - 整段写成字符串的 JSON："收到的是写成字符串的 JSON，要直接传 JSON 值本身，不要整体加引号"，解析不了时再加一句。
  - 数组外包了一层对象："要写成 JSON 数组 [...]，不要再用对象包一层"。
  - 枚举不对：列出可选值（schema 声明的常量），不再只回"enum 校验失败"。
  - 顶层必填参数漏填（例如只在 `definition.descriptor.id` 写了 ID、没写 `workflow_id`）："这是调用最外层的参数，不能只写在嵌套对象里"。
  - 结构化事实写在 `action_decision.evidence.issues[].details`：`empty_value`（`"[]"`/`"{}"`）、`required_fields`、`actual_empty`（`string`/`object`/`array`）、`actual_json_text`（`valid`/`invalid`；超过解析上限时为 `unchecked`，不断言能否解析）。都只描述形状，不含原值。
- **工作流处理器里的校验：**
  - `workflow_output_contract_version`：点明"收到的是带引号的字符串，要写成不带引号的数字 2 或 1"。
  - `io_contract.outputs` / `nullable_outputs` / `output_types`：说清是哪个字段、收到的形状和例子，例如"每项直接写字段名，不要写成对象"。
  - `evaluated_candidates[].decision`：列出 `active`、`ignored`、`pending`。
  - 说明放进 `definition` 或 `definition.descriptor`：提示改用调用顶层的 `description` 参数。
  - 定义层的未知字段或缺字段报 `definition.<字段>`，不再误报成 `descriptor.<字段>`。
  - 没有草稿就 `publish`：结果多一个 `error` 说明"不带 `draft=true` 的 save 已经直接生效，不需要再 publish"。
- **验证：** E2E 里全部 94 种被拒写法在新旧代码上原样重放（本机 main 和飞书 owner），错误码完全一致、没有一条被放行；带明确改法的说明从 8 条变成 94 条，两种身份的文字逐字相同。线上数据副本和 10 倍副本上，已存的工作流和脚本新旧代码读出一致，被拒调用不改动已存数据。
- **兼容性：** 错误码和放行规则都没变，只改了说明文字和 `details` 里新增的形状字段；`ASSET_DRAFT_NOT_FOUND` 的结果多了 `workflow_id` 和 `error`。

## 13. 填之前讲清怎么填，填错时说清该写到哪

发给模型的工具定义是压缩版：只有工具说明和顶层参数的类型，嵌套字段的说明（descriptor 必填项、"没有就写 []"、示例、`run_command` 写法）要用 `tool_search` 的 `schema_request` 一页约 3KB 地翻 27.6KB 的原始 JSON 才看得到。deepseek-v4.1-flash 的 E2E（96 个会话，本机与飞书各半）里，第一次存成功之前平均调用 18 次工具，其中约 11 次在翻 schema、约 2.5 次猜错字段路径；猜的正是 schema 里没写的东西：模型步骤的提示词写哪（`prompt`、`instruction`）、步骤输出写哪（`io_contract`、`output_schema`）、工作流的输入输出写哪（`definition.inputs`/`outputs`）、命令写哪（`command`）。工具自带的保存示例缺顶层 `description`，照抄新建会被拒。被拒的会话最后都存上了，但多数第二次被拒不是没看懂提示，而是第一次就埋着的另一处错（例如先报 descriptor 漏字段，修好后才报缺顶层 `description`），这只能靠填之前讲清楚。

- **工具说明里的"保存工作流怎么填"**（压缩展示也原样带着，追加在原说明之后，目录摘要不变）：顶层传 `action`、`workflow_id`、`description`（新建或改了逻辑时必填）、`definition`；descriptor 五项都显式写，没有内容写 `[]`/`{}`；`access_targets`（网络访问目标）、`data_sources`（要查询的数据源）、`credential_refs`（用到的凭据）只跑本机命令、读本机文件时都写 `[]`，要写时每项是对象并给出必填字段（只说"必须写、没有就写 []"时，模型会把工作目录当成字符串写进 `access_targets`）；不写 `schema_version`、`id`、`kind`、`description`；工作流的输入输出写在 `descriptor.io_contract`；步骤必有 `step_id`、`name`、`mode`，没有 `prompt`、`command`、`inputs`、`outputs`、`io_contract`；跑命令用 `tool_call` + `tool_spec`（`run_command`、`ok_exit_codes`）；模型步骤用 `llm_prompt`，要它做什么写在步骤 `description`（运行时整个步骤连同 `inputs_map` 取到的值一起交给模型）；`inputs_map` 引用上游输出和 `$inputs`；附一个完整的两步例子。`hints.examples` 的保存例子补上 `description` 和一个步骤。两个例子由测试保证照抄就能存上（本机与飞书 owner）。压缩定义从约 2.7K 字符变为约 4.2K 字符，只出现在加载了 `workflows` 的请求里。
- **字段说明**：`schema_version` 写明可以不写、写的话只能是 `"asset_descriptor.v1"`；步骤 `description` 写明模型步骤的要求写在这里；`io_contract.inputs`/`outputs` 带例子。
- **写错位置时说清该写到哪**：
  - 步骤根上写了提示词、输入输出或命令（`prompt`、`instruction`、`io_contract`、`inputs`、`outputs`、`output_schema`、`command`、`working_dir` 等）：参数校验在"当前层允许字段"后面直接说该写到哪。Schema 用 `x-misplaced-field-hints` 声明（只能挂在封闭对象上、只列未声明的字段名，注册时校验），结构化详情多一个 `moved_hint`。
  - definition 根上写了 `inputs`/`outputs`/`io_contract`、`name` 等描述符字段、`schema_version`、`id` 或 `workflow_id`：处理器回"不是这一层能写的字段；这一层能写 …；该写到哪"，不再是"期望 declared field，实际 unknown field"。descriptor 层的 `inputs`/`outputs` 同理。
  - `schema_version` 写错：说明只能是 `"asset_descriptor.v1"`、也可以不写、收到的是什么类型（不回显原值），不再只回"不支持的资产协议版本"。
  - 新建漏写 `description`：直接说新建必须在最外层 `description` 参数写完整描述，不再说"这次修改动了逻辑"；改已有工作流的逻辑而漏写时原文不变。错误码仍是 `ASSET_DESCRIPTION_STALE`。
- **`tool_search` 读 schema 时指针猜错**：说清能走到哪一层、这一层实际有哪些键（最多 24 个），不回显不存在的那一段；原来只回"不指向当前授权的公开 schema，从根重读"。
- **兼容性**：放行与拒绝规则、错误码都没变；只改说明文字、工具说明和 schema 的描述与指路表。E2E 里 205 条真实保存调用在新旧代码上原样重放（本机 main 和飞书 owner），放行与否和错误码逐条一致。
- **E2E（deepseek-v4.1-flash，每组 48 个会话，本机与飞书各半）**：三组最后都存上（48/48）。第一次就存上：说明加补充 44/48、只有说明 15/48、只有清晰报错 9/48；最多错 1 / 1 / 3 次；第一次存上前的工具调用 1.9 / 3.2 / 17.7 次，其中翻 schema 0.5 / 0.9 / 11.3 次。只有说明的那组里，模型把本机工作目录当成字符串写进 `access_targets`，所以说明里补上了这三项什么时候写 `[]`、每项写成什么样的对象。

## 14. 模型步骤返回哪些键：宿主算出来告诉执行模型，对不上时说清楚

模型步骤（`llm_prompt`、`llm_skill_analysis`、`hybrid` 的分析段）返回一个 JSON 对象，键名原来全由执行这一步的模型临场决定。下游 `inputs_map`/`condition` 引用的键、`io_contract.outputs` 声明的键要是和它起的名字对不上，运行就失败，而且时好时坏：同一个工作流一次返回 `message` 成功，下一次返回 `reminder` 就缺声明输出。deepseek E2E 里存上的工作流第一次运行约 1/4 失败，大多是这个原因；报错只有 `'text'` 或 "step X succeeded with WORKFLOW_FAILED"。

- **运行时转告必须返回的键**：引擎按定义为每个模型步骤算出 `required_output_keys`：下游 `inputs_map`（含 `fallback`）和 `condition` 引用这一步的键；最后一个模型步骤再加上声明输出里前面步骤还没产出的键。分析器把它写进指令（"返回的 JSON 对象必须包含 required_output_keys 列出的每个键"）和发给模型的材料。没有要求时，指令和材料与原来一样。宿主不改模型的返回，也不补值；还是对不上时按下面的报错处理。
- **保存说明**：模型步骤返回的键要写在它的 `description` 里（例如"返回键 conclusion：一句结论"）。说明里的完整例子也这样写。
- **报错说清楚**：
  - `inputs_map` 引用不到上游的键：报哪一步的哪个 `inputs_map`、引用了谁的什么键、上游这次实际输出了哪些键（最多 12 个，只报键名不报值），以及怎么改。错误码仍是 `STEP_EXECUTION_ERROR`，异常仍是 `KeyError`（子类）。
  - 各步都跑完、汇总输出缺声明的键：失败回执说缺哪些声明输出（为 null 的单列）、最后一步实际返回了哪些键、怎么修定义。下一步提示改为先用 save 修定义再 run；只想补本次结果时，用 `resume` 带上 `from_step_id` 和含缺少键的 `patched_step_output`。不带 `from_step_id` 会被拒（"没有可注入修复输出的目标步骤"）。顶层错误码仍是 `WORKFLOW_FAILED`，回执里的 `step_error_code` 如实写 `WORKFLOW_OUTPUT_CONTRACT_VIOLATION`。
- **步骤名叫 `run` 的工作流原来永远跑不起来**：运行记录写盘时把 `steps/run.json` 当成了 `run.json` 本身，`create_run` 抛 `AttributeError`，结果被判为未知并禁止重放。现在只认 `data/workflow_runs/<id>/run.json`。说明里的两个例子都用了步骤名 `run`，测试会把例子存下后真跑一次。
- **E2E（deepseek-v4.1-flash，每组 48 个会话，本机与飞书各半；"第一次运行"指智能体在会话里第一次 run 的结果）**：
  - 同一批已存工作流，新旧运行时逐个对比第一次运行：带说明那组从 36 升到 42（共 46 个，不含上一轮会话里被智能体改过定义的 2 个）；只有清晰报错那组从 37 升到 44（共 48 个）。"字段对不上"类失败（缺声明输出、下游取不到键）两组分别从 9、8 降到 0。被救回的还有 2 个步骤名叫 `run` 的工作流。
  - 新运行时上还剩的失败：模型接口网络中断 5 次；只有清晰报错那组里有 2 个步骤结构不对、没有执行器，保存时就埋下了；模型返回的 JSON 里有重复键 1 次（"JSON 字段重复"）。
  - 新代码从头保存再运行：48/48 存上，44 个第一次就存上，最多错 1 次；第一次运行 46/48 成功，另 2 个是模型接口网络中断。48 个工作流的声明输出都写进了模型步骤的 `description`，上一版是 25/48。

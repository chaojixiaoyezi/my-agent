# my-agent 资产接口文档（草案 v1）

- 日期：2026-12-08
- 基线：`155d6e71a`
- 状态：**开发中**。分支 `feat/asset-graph-20261208` 实现时同步更新本文档；本文档与代码不一致时以代码为准，并修正本文档

本文档定义监控、工作流、固定脚本、skill 四类资产对外开放的接口和命令，供页面接入。规则摘要：

- **R1** 一次需求就是一个监控。在已有监控上加要求就改那个监控；用户明确说"再建一条"才新建；不按监控对象自动合并。
- **R2** 改逻辑必须同时改描述，四类资产都适用。描述由 agent 自动维护，不需要用户审批，每次改动都进描述历史。
- **R3** 存量资产由 agent 补写描述，直接生效，标记为 agent 生成。
- **R4** 资产之间的连线只认结构化 ID，不从描述文字里猜；描述提到但没引用的资产给出提示。
- **R5** `/skills` 保持原功能，另加 `/skill` 查看资产。

---

## 0. 接入方式

### 0.1 地址和请求头

- **地址：** `POST http://127.0.0.1:<http_port>/plugin-host/v2/call`
  - Gateway 默认只监听本机，端口取配置里的 `http_port`。页面需要部署在同一台机器上，或者通过本机反向代理访问。
- **请求头：**
  - `X-Plugin-Host-Token`：插件安装令牌，必填；
  - `X-Plugin-User-Session`：用户会话令牌，可选。带上它，就以这个用户的身份读取他自己的空间。

### 0.2 请求体

```json
{
  "schema": "plugin_host_call.v2",
  "action": "assets.get",
  "payload": {"kind": "monitor", "id": "job_0123456789abcdef0123456789abcdef"},
  "idempotency_key": "写操作必填；读操作不要带。格式为 16–128 位 [A-Za-z0-9_-]",
  "as_user": {"user_id": "可选。代某个本地用户访问时才带，见 §0.4"}
}
```

### 0.3 返回体

成功：
```json
{
  "schema": "plugin_host_result.v2",
  "ok": true,
  "data": {"...": "见各动作"},
  "meta": {"trace_id": "…", "action": "assets.get", "observed_at": "2026-12-08T10:00:00Z",
           "effective_owner": {"...": "…"}, "provenance": "canonical", "warnings": []}
}
```

失败：
```json
{"schema": "plugin_host_result.v2", "ok": false, "error": {"code": "ASSET_NOT_FOUND", "...": "…"}, "meta": {"...": "…"}}
```

`meta.provenance` 取值为 `canonical`（直接读权威记录）或 `projection`（读派生视图，可能略有滞后）。

错误码见 §5。

### 0.4 通用约定

- **分页：** 列表类动作接受 `limit`（1–100，默认 50）和 `cursor`，返回 `next_cursor`，最后一页时为 `null`。游标是不透明字符串，15 分钟内有效，并且只能在"同一插件、同一 owner、同一动作、同一组过滤条件"下使用。过期后从第一页重新查询。
- **权限：**
  - 读类动作需要 `read` 和 `assets.read` 两项能力，写类动作需要 `write` 和 `assets.write`，和现有的 `assets.delivery.*` 一样。
  - 默认只访问调用者自己的空间。要代某个本地用户访问，在请求体顶层带 `as_user`，并且插件需要有 `act_as_user` 能力（沿用现有规则）。
  - payload 的任何一层都不能出现 `owner_id`、`user_id`、`owner_home`、`workspace_root`、`channel`、`credential_ref`、`admin` 等身份或权限字段，也不能有以 `__` 开头的键。宿主会直接拒绝，返回 `INVALID_SCHEMA`。
- **脱敏：** 所有返回都经过宿主统一脱敏，不会返回凭据和密钥的值。
- **兼容：** 旧的 `/plugin-host/query` 下的 `assets_summary`、`topology` 两个主题保持不变。
- **命名空间：** 新动作放在 v2 的 `assets.*` 下，和现有的 `assets.delivery.*` 并列。

---

## 1. 动作一览

| 动作 | 类型 | 状态 | 用途 |
|---|---|---|---|
| `assets.list` | 读 | 底层已有，新登记到 v2，并扩展字段 | 列出四类资产，可带描述和使用统计 |
| `assets.get` | 读 | 同上 | 查看单个资产详情 |
| `assets.topology` | 读 | 底层已有，新登记到 v2 | 资产依赖图 |
| `assets.flow` | 读 | **新增** | 以一个监控或工作流为起点的完整流程图 |
| `assets.usage` | 读 | **新增** | 使用统计：运行次数、调用构成、skill 分项 |
| `assets.candidates.list` | 读 | **新增** | 待固化或已固化的候选 |
| `assets.candidates.approve` | 写 | **新增** | 用户主动要求时立即固化。默认情况下候选会自动固化，不需要调用这个动作 |
| `assets.candidates.reject` | 写 | **新增** | 不要固化这个候选，之后同一指纹不再提议 |
| `assets.save` | 写 | 底层已有，新登记到 v2，并扩展 | 保存工作流、固定脚本、skill，包括工作流草稿 |

现有的 `assets.workspace.*`（工作区资产）、`assets.extract.from_turns.*`（从对话中提炼资产）和 `assets.delivery.*`（资产分发）保持不变。`assets.candidates.*` 是从监控运行中自动发现的候选，和 `assets.extract.from_turns.*` 互不影响。

关于监控的修改：本版接口里，监控本身只读。修改监控仍然在对话里让 agent 改，也就是页面上现有的"让 Agent 修改"按钮。

---

## 2. 公共数据结构

### 2.1 `AssetRef`：资产引用

```json
{"kind": "monitor|workflow|script|skill", "id": "…", "version": "可选；不填表示当前版本"}
```

### 2.2 描述字段（四类资产共用）

| 字段 | 类型 | 说明 |
|---|---|---|
| `description` | string，最多 4000 字 | 给人看的完整逻辑。存量资产没有描述时为空串 |
| `description_revision` | int | 描述的版本号，每改一次加 1 |
| `description_updated_at` | string | ISO 8601 时间，带时区，例如 `+08:00` |
| `description_updated_by` | object | `{"kind": "user\|agent", "display": "显示名"}` |
| `description_source` | string | `user`：用户写的；`agent`：agent 自动生成或维护；`none`：还没有描述 |
| `description_history` | array | 只有 `assets.get` 返回，保存最近 20 条，每条为 `{"revision", "at", "by", "summary"}` |

### 2.3 监控 `Monitor`

```json
{
  "kind": "monitor",
  "id": "job_0123456789abcdef0123456789abcdef",
  "alias": "job05",
  "name": "示例：20 分钟巡检",
  "status": "active|paused|completed|deleted",
  "description": "每 20 分钟一轮：先读用户意见表……", "description_revision": 3, "description_source": "agent",
  "logic_version": 12,
  "rules": [
    {"id": "rule1", "name": "巡检", "enabled": true, "use_llm": true,
     "schedule": {"kind": "every", "every_seconds": 1200, "timezone": "Asia/Shanghai"},
     "execution_target": {"kind": "workflow", "id": "round_flow"},
     "uses": [{"kind": "skill", "id": "judge_rules"}],
     "delivery": {"mode": "local"}}
  ],
  "uses": [],
  "refs": {"workflows": ["round_flow"], "scripts": [], "skills": ["judge_rules"]},
  "last_run": {"at": "…", "status": "succeeded", "duration_ms": 245000},
  "usage_summary": {"rounds_7d": 504, "failures_7d": 3}
}
```

字段说明：
- **`logic_version`：** 逻辑版本，只在逻辑改动时增加。监控内部还有一个记录版本号（运行很久的监控可能已经上千），它每跑一轮就会上涨，不对外展示。
- **`schedule.kind`：** 取值为 `at`、`every`、`cron`。
- **`uses`：** 规则级的 `rules[].uses` 是这条规则声明会用到的资产。没有规则时，用顶层的 `uses`，对应主提示词。
- **`refs`：** 汇总监控引用到的所有资产，包括执行目标、`uses` 和前置检查用到的工具资产。

### 2.4 工作流 `Workflow`

```json
{
  "kind": "workflow", "id": "round_flow", "name": "示例巡检流程", "version": "3", "draft": false,
  "summary": "一句话简介", "description": "…", "description_revision": 2,
  "steps": [
    {"step_id": "run", "name": "跑一轮", "mode": "deterministic_script", "script_id": "run_round",
     "next_step_ids": ["exit"], "ui_position": {"x": 120, "y": 80}, "description": "…",
     "on_error": "escalate_to_agent", "retry_policy": {"max_attempts": 3, "retryable_codes": ["…"]}},
    {"step_id": "exit", "name": "按退出码分支", "mode": "condition_branch",
     "condition": {"op": "…"}, "next_step_ids": ["judge", "log"], "ui_position": {"x": 120, "y": 200}}
  ],
  "refs": {"scripts": ["run_round", "judge"], "skills": ["judge_rules"], "workflows": []},
  "used_by": {"monitors": ["job_0123456789…"]}
}
```

- 步骤字段沿用现有的 `WorkflowStepSpec`：`step_id`、`name`、`mode`、`script_id`、`skill_ids`、`skill_tags`、`condition`、`on_error`、`inputs_map`、`timeout_seconds`、`config`、`description`、`next_step_ids`、`depends_on`、`ui_position`、`foreach`、`retry_policy`、`tool_spec`、`subworkflow_ref`、`notification_spec`。
- `mode` 的取值：`deterministic_script`、`llm_skill_analysis`、`hybrid`、`http_request`、`script_transform`、`condition`、`tool_call`、`llm_prompt`、`subworkflow`、`condition_branch`、`approval_wait`、`notification`、`script`、`agent_task`。

### 2.5 固定脚本 `Script`

```json
{"kind": "script", "id": "run_round", "name": "跑一轮", "version": "2", "summary": "…", "description": "…",
 "content_sha256": "02f4e4285d3d…", "data_sources": [], "credential_refs": [{"...": "只含引用，不含值"}],
 "used_by": {"workflows": ["round_flow"], "monitors": []},
 "runtime_summary": {"last_run_at": "…", "last_status": "succeeded", "run_count": 96, "consecutive_failures": 0}}
```

### 2.6 Skill `Skill`

```json
{"kind": "skill", "id": "judge_rules", "name": "示例判定口径", "version": "4", "summary": "…", "description": "…",
 "lifecycle": {"state": "trial|active|cooled|archived|disabled", "quality": "trial|established|unreliable",
               "uses_to_establish": 2},
 "used_by": {"workflows": ["round_flow"], "monitors": []}}
```

`uses_to_establish` 表示还差几次有效使用才能转为 established，也就是页面上的"还差 N 次转正"。

### 2.7 使用统计 `Usage`

skill：
```json
{"carried_injections": 25, "active_uses": 5, "distinct_tasks": 1, "helped": 0, "hurt": 0,
 "lifecycle": {"state": "active", "quality": "trial", "uses_to_establish": 2},
 "last_active_use_at": "…", "by_version": [{"version": "3", "active_uses": 1}]}
```

| 字段 | 含义 |
|---|---|
| `carried_injections` | 会话方法携带自动注入的次数，不算使用 |
| `active_uses` | 模型主动读取或调用的次数 |
| `distinct_tasks` | 主动使用涉及的不同任务数。"高频"排行按这个排序 |
| `helped` / `hurt` | 任务结束时按结果自动记录的效果 |

固定脚本和工作流：
```json
{"runs": 96, "failures": 2, "last_status": "succeeded",
 "by_monitor": [{"monitor": {"kind": "monitor", "id": "job_0123456789…"}, "runs": 72}],
 "fingerprint_hits": 96}
```

`fingerprint_hits` 是模型直接用 shell 跑、但指纹和这个固定脚本一致的次数，也计入运行次数。

监控：
```json
{"rounds": 72, "avg_seconds": 245, "avg_tool_calls": 26.0,
 "by_outcome": [{"key": "exit_10", "rounds": 58, "avg_seconds": 278, "avg_tool_calls": 29.2},
                {"key": "exit_0", "rounds": 13, "avg_seconds": 97, "avg_tool_calls": 13.7}],
 "command_mix": {"fixed_script": 0.31, "adhoc_inline": 0.28, "template": 0.42},
 "same_round_retries": 24}
```

`command_mix.adhoc_inline` 是"临时代码占比"，作为监控的健康指标，越低越好。

### 2.8 流程图 `Flow`

```json
{
  "root": "monitor:job_0123456789…",
  "groups": [{"key": "workflow:round_flow@3", "kind": "workflow", "name": "…", "description": "…"}],
  "nodes": [{"key": "step:round_flow/run", "type": "step", "mode": "deterministic_script",
             "group": "workflow:round_flow@3", "label": "跑一轮", "description": "…",
             "asset": {"kind": "script", "id": "run_round", "version": "2"}, "ui_position": {"x": 120, "y": 80}}],
  "edges": [{"from": "cond:round_flow/exit", "to": "step:round_flow/judge", "kind": "branch", "label": "退出码 = 10"},
            {"from": "step:round_flow/judge", "to": "script:judge@1", "kind": "uses", "source": "observed", "count": 69}],
  "warnings": [{"code": "DESCRIPTION_REF_MISSING", "detail": "描述提到 ip_lookup，但引用里没有"}]
}
```

**`groups`：** 每个一等公民资产各占一组，`key` 的格式是 `kind:id@version`。页面可以按组着色，标出某一部分属于哪个资产。

**`nodes[].type` 的取值：**

| 取值 | 含义 |
|---|---|
| `trigger` | 监控规则，也就是触发入口 |
| `step` | 工作流步骤 |
| `condition` | 条件分支 |
| `notification` | 通知 |
| `asset` | 被引用的固定脚本、skill 或子工作流 |

**`edges[].kind` 的取值：**

| 取值 | 含义 |
|---|---|
| `next` | 顺序执行 |
| `branch` | 条件分支，`label` 写条件 |
| `uses` | 引用资产 |
| `subworkflow` | 进入子工作流 |

**`edges[].source`：** 只在 `uses` 边上出现。
- `declared`：来自 `uses` 或 `script_id`、`skill_ids` 等声明，页面建议画虚线；
- `observed`：来自最近运行的实际调用，带 `count`，页面建议画实线。

**`warnings[].code`：**
- `DESCRIPTION_REF_MISSING`：描述里提到了某个资产，但引用里没有；
- `DECLARED_NOT_OBSERVED`：声明了引用，但近期一次都没有调用；
- `OBSERVED_NOT_DECLARED`：实际调用了，但没有声明。

### 2.9 候选 `Candidate`

```json
{"candidate_id": "cand_…", "kind": "script|workflow|skill", "status": "pending|auto_promoted|promoted|rejected",
 "source_monitor": {"kind": "monitor", "id": "job_0123456789…"},
 "evidence": {"fingerprint": "sha256:…", "path": "tmp/sum_bundle.py", "rounds": 6, "occurrences": 6,
              "window_days": 3, "sample_run_ids": ["…"]},
 "proposal": {"name": "汇总 bundle", "description": "…"},
 "promoted_asset": {"kind": "script", "id": "sum_bundle", "version": "1"},
 "rewire": {"status": "not_started|shadowing|switched|diverged", "parity": 1.0, "rounds_compared": 72},
 "created_at": "…"}
```

`status` 的含义：
- `auto_promoted`：达到门槛后自动固化；
- `promoted`：用户主动要求固化；
- `rewire`：表示来源监控改为引用这个新资产的进度，切换前需要先经过影子运行，`parity` 是比对一致率。

---

## 3. 各动作详细说明

### 3.1 `assets.list`

| payload 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `kind` | `monitor\|workflow\|script\|skill\|all` | `all` | 资产类型 |
| `include` | array | `["description"]` | 可以加 `usage`，返回使用统计的简表 |
| `query` | string | | 名字或描述中包含的文字 |
| `status` | string | | 按状态过滤 |
| `limit` / `cursor` | | | 分页，见 §0.4 |

返回：`{"items": [...], "next_cursor": "…"}`。

每一项包含：`kind`、`id`、`name`、`version`、`status`、`summary`、`used_by_count`；`include` 中有 `description` 时，加上 §2.2 的描述字段（不含 history）；`include` 中有 `usage` 时，加上 `usage` 简表。

### 3.2 `assets.get`

| payload 字段 | 类型 | 说明 |
|---|---|---|
| `kind` | string | 必填 |
| `id` | string | 必填，监控也可以填别名，比如 `job05` |
| `include` | array | 可选，取值 `description_history`、`usage` |

返回：`{"asset": Monitor|Workflow|Script|Skill}`，结构见 §2.3–§2.6。

### 3.3 `assets.topology`

- payload：`{"root": "kind:id"}`，`root` 可选，不填返回整张依赖图。
- 返回：依赖图的节点、边和环，沿用现有 `build_asset_topology` 的结果。

### 3.4 `assets.flow`

| payload 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `root` | AssetRef | 必填 | 起点，只能是 monitor 或 workflow |
| `observed_window_days` | int，1–30 | 3 | 统计实际调用的时间窗 |
| `expand_subworkflows` | bool | true | 是否展开子工作流 |
| `include_observed` | bool | true | 是否返回 `observed` 类型的边 |

返回：`Flow`，见 §2.8。

可能的错误：`ASSET_NOT_FOUND`、`FLOW_ROOT_UNSUPPORTED`。

### 3.5 `assets.usage`

| payload 字段 | 类型 | 默认值 |
|---|---|---|
| `kind` | string | 必填 |
| `id` | string | 必填 |
| `window_days` | int，1–90 | 7 |

返回：`Usage`，按资产类型不同，结构见 §2.7。

### 3.6 `assets.candidates.list`

| payload 字段 | 类型 | 默认值 |
|---|---|---|
| `status` | `pending\|auto_promoted\|promoted\|rejected\|all` | `all` |
| `kind` | string | |
| `source_monitor` | AssetRef | |
| `limit` / `cursor` | | |

返回：`{"items": [Candidate], "next_cursor": "…"}`。

### 3.7 `assets.candidates.approve`（写，必须带 `idempotency_key`）

默认情况下，候选达到门槛会自动固化，不需要调用这个动作。只有用户主动说"把 X 固定下来"时才用。

| payload 字段 | 类型 | 默认值 | 说明 |
|---|---|---|---|
| `candidate_id` | string | 必填 | |
| `name` | string | 用建议值 | 可以覆盖 |
| `description` | string | 用建议值 | 可以覆盖 |
| `rewire` | bool | false | 为 true 时，同时启动影子运行，比对通过后让来源监控改为引用这个资产 |

返回：`{"asset": AssetRef, "rewire": {"status": "not_started|shadowing"}}`。

### 3.8 `assets.candidates.reject`（写，必须带 `idempotency_key`）

- payload：`{"candidate_id": "…", "reason": "可选"}`。
- 返回：`{"candidate_id": "…", "status": "rejected"}`。之后同一指纹不再提议。

### 3.9 `assets.save`（写，必须带 `idempotency_key`）

| payload 字段 | 类型 | 说明 |
|---|---|---|
| `kind` | `workflow\|script\|skill` | 必填。监控不走这个动作，见 §1 |
| `id` | string | 必填 |
| `definition` | object | 资产定义。工作流的步骤字段见 §2.4 |
| `description` | string | 逻辑有改动时必填（R2），否则返回 `ASSET_DESCRIPTION_STALE` |
| `draft` | bool | 只对工作流有效。为 true 时存成草稿：不发布、不能被监控引用。页面画图生成工作流时用这个 |
| `expected_revision` | int | 并发保护。和当前版本号不一致时返回 `ASSET_REVISION_CONFLICT` |

`definition` 里不能直接写凭据引用，宿主会拒绝 `credential_ref`（见 §0.4）。需要凭据的脚本或步骤，由 agent 在补全草稿时绑定（流程：页面画图存草稿 → agent 补全 → 预览 → 发布）。

返回：`{"asset": AssetRef, "revision": 4, "description_revision": 3}`。

---

## 4. 命令（飞书和 TUI 输出一致）

| 命令 | 输出 |
|---|---|
| `/schedule` | 不变：列出监控名、别名、状态、创建者、最近运行 |
| `/schedule <ID或别名>` | 名字；描述（含描述版本、最近修改时间和修改人）；每条规则（时间、是否用模型、`uses`）；通知方式 |
| `/workflow` | 每行一个工作流：`名字（ID） v版本 状态 被N个监控使用 最近运行` |
| `/workflow <ID>` | 名字；描述；步骤摘要（顺序和分支）；引用了哪些脚本和 skill；被哪些监控引用；最近运行 |
| `/script` | 每行一个固定脚本：`名字（ID） v版本 运行次数 最近状态 被N处引用` |
| `/script <ID>` | 名字；描述；内容哈希；被谁引用；运行统计（含指纹命中）；最近失败 |
| `/skill` | 每行一个 skill：`名字（ID） v版本 生命周期 主动使用 涉及任务数` |
| `/skill <ID>` | 名字；描述；生命周期（含"还差 N 次转正"）；分项使用统计；被谁引用 |
| `/skills` | 保持原有功能，负责学习、提案和维护 |

---

## 5. 错误码（新增）

下表只列新增的错误码。现有的通用错误码（例如 `INVALID_SCHEMA`）含义不变。

| code | 含义 | 调用方怎么处理 |
|---|---|---|
| `ASSET_NOT_FOUND` | 资产不存在，或者不在当前 owner 下 | 检查 kind 和 id |
| `ASSET_KIND_INVALID` | `kind` 取值不合法 | 只能用四类资产之一 |
| `ASSET_DESCRIPTION_STALE` | 改了逻辑，但没有同步更新描述（R2） | 带上新的 `description` 重新提交 |
| `ASSET_REVISION_CONFLICT` | `expected_revision` 和当前版本不一致 | 重新读取后再提交 |
| `ASSET_DEFINITION_INVALID` | 定义没通过校验，例如步骤的 mode 非法、坐标不是有限数值 | 按错误里给出的字段修正 |
| `FLOW_ROOT_UNSUPPORTED` | `assets.flow` 的起点不是 monitor 或 workflow | 换一个起点 |
| `CANDIDATE_NOT_FOUND` | 候选不存在 | |
| `CANDIDATE_ALREADY_SETTLED` | 候选已经固化或被拒绝 | 重新读取当前状态 |
| `SCHEDULER_RECENT_MONITOR_EXISTS` | 新建监控时，同一会话最近已经建过一个监控（R1）。这个错误只返回给 agent 的工具，不会出现在页面接口里 | agent 改为给已有监控加规则，或者在 `new_monitor_basis` 里引用用户"再建一条"的原话 |

---

## 6. 兼容性

- **新字段都是可选的。** 存量资产的 `description` 为空串，`description_source` 为 `none`。R3 回填完成后，这两个字段会自动补上。
- **旧客户端不受影响。** 不认识的新字段直接忽略即可；旧的 `/plugin-host/query` 主题保持不变。
- **可以回退。** 回退到 `155d6e71a` 时，旧版本会忽略新字段、不报错。实现时需要用线上数据副本实测。


# LLM: 编排工具 Schema 必须与运行时必要字段一致；说明按职责分层，不重复整段系统规则或用描述扩大权限。
# 模块用途: 生成派工和计划的原生参数定义；稳定身份等必要条件在生成时就明确，部分更新仍允许省略状态。
from __future__ import annotations

from copy import deepcopy

from ...subagents import role_templates
from ...tooling.models import ToolModelHints, ToolModelSpec
from .tool_spec_data import (
    _CREATE_EXAMPLES,
    _CREATE_INPUT_MEDIA_DETAILS,
    _CREATE_KEYWORDS,
    _CREATE_PARAMETER_DETAILS,
    _CREATE_USE_CASES,
)
from .tool_spec_schemas import (
    _RESOLVE_CAPABILITY_PARAMETER_SCHEMA,
    create_parameter_schema,
)


def _input_schema(
    parameters: dict[str, str],
    shapes: dict[str, object],
    *,
    required: tuple[str, ...] = (),
) -> dict[str, object]:
    properties: dict[str, object] = {}
    for name, description in parameters.items():
        raw_shape = shapes.get(name, {"type": "string"})
        shape = deepcopy(raw_shape) if isinstance(raw_shape, dict) else {"type": "string"}
        shape["description"] = description
        properties[name] = shape
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _hints(
    *,
    use_cases: list[str] | tuple[str, ...] = (),
    avoid_when: list[str] | tuple[str, ...] = (),
    keywords: list[str] | tuple[str, ...] = (),
    examples: list[str] | tuple[str, ...] = (),
) -> ToolModelHints:
    return ToolModelHints(
        category="orchestration",
        use_cases=tuple(use_cases),
        avoid_when=tuple(avoid_when),
        keywords=tuple(keywords),
        examples=tuple(examples),
    )


# LLM: 唯一items字段集保留完整语义，角色索引只在item说明出现；媒体开关不增加顶层重复字段。
# 函数用途: 构造单项和多项共用的items模型schema。
def _create_subagents_input_schema(*, input_media: bool = False) -> dict[str, object]:
    schema = _input_schema(
        {"items": "一项也用数组。", "batch_summary": "整批简述，不向下级广播。"},
        create_parameter_schema(input_media=input_media),
        required=("items",),
    )
    details = _with_role_template_index(
        {**_CREATE_PARAMETER_DETAILS, **(_CREATE_INPUT_MEDIA_DETAILS if input_media else {})}
    )
    for name, shape in schema["properties"]["items"]["items"]["properties"].items():
        shape["description"] = details[name]
    return schema


# LLM: 工具级说明保留并发/分工语义，参数级说明负责 covers/output_files 细节；不宣称 owner 内业务目录互相隔离。
# 函数用途: 构造统一递归派工工具，减少重复文案但保持自动启动、事件回传与完整参数。
def build_create_subagents_model_spec(*, input_media: bool = False) -> ToolModelSpec:
    return ToolModelSpec(
        name="create_subagents",
        description=(
            "将独立工作派给直属子代理。items 每项必填 goal，写清共同目录、独占范围、交付物与验收。"
            "同批立即并发，文字顺序无效。相互依赖或可能写同一文件或模块时分批。"
            "遵守用户指定的分工，自己负责的工作勿转交，勿重复下级工作。"
            "沿用原工作区授权，output_files 不授予权限、不锁定写集。承接未完成项时在 covers 复制原 id。"
            "生命周期事件自动通知父级，无需轮询。核验后再整合交付。"
        ),
        input_schema=_create_subagents_input_schema(input_media=input_media),
        hints=_hints(
            use_cases=_CREATE_USE_CASES,
            avoid_when=(
                "只是解释思路、不需要真正创建任务时，不要调用；先直接回答即可",
                "单步机械活或一两次工具调用就能完成的简单任务,自己直接做、别拆",
                "别把整个目标原样转给单个子代理(无谓套娃,没真正切分就没价值)",
                "查看已派下级时不要再创建查询代理；宿主会把生命周期事件送回直接父级",
                "查看、发消息或打断已有下级时不要再创建一个新代理",
            ),
            keywords=_CREATE_KEYWORDS,
            examples=_CREATE_EXAMPLES,
        ),
    )


# LLM: task_progress只记录软自检，子代理摘要可补充生命周期事件，不强制父级复读正文或接管完成裁决。
# 函数用途: 构造当前代理记录/读取软进度清单的模型合同。
def build_task_progress_model_spec() -> ToolModelSpec:
    progress_item_schema = _task_progress_item_schema()
    coverage_target_schema = _task_progress_coverage_target_schema()
    parameters = {
        "action": "默认 read，新增或修改用 update。",
        "run_id": "默认当前。主代理补写同会话旧计划时沿用 read 返回的编号，子代理只能更新自己的计划。",
        "summary": "整体进展。",
        "next_action": "下一步。",
        "items": "逐项记事实和证据，新增须填 title。",
        "coverage": "按对象和维度自查覆盖范围。",
    }
    property_schemas = {
        # 首次建清单也用update，旧create只在显式v1输入边界归一。
        "action": {"type": "string", "enum": ["read", "update"]},
        "run_id": {"type": "string"},
        "summary": {"type": "string"},
        "next_action": {"type": "string"},
        "items": {"type": "array", "items": progress_item_schema},
        "coverage": {
            "type": "object",
            "properties": {
                "goal": {"type": "string", "description": "覆盖目标。"},
                "dimensions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "核查维度，对应 checks 的键。",
                },
                "targets": {
                    "type": "array",
                    "items": coverage_target_schema,
                    "description": "逐项记录状态和证据。",
                },
                "coverage_requirement": {
                    "type": "string",
                    "description": "达标口径。",
                },
                "enforcement": {
                    "type": "string",
                    "description": "自查提示级别。",
                },
            },
            "additionalProperties": False,
        },
    }
    return ToolModelSpec(
        name="task_progress",
        description=(
            "读写可选进度清单，不触发续跑或验收。沿用原 id，委派未完成项时复制到 covers。"
            "status 和 checks 值只用 pending/in_progress/done/skipped/blocked。有证据才标 done。"
            "返工传原 id、status=in_progress 和 correction=true。"
        ),
        input_schema=_input_schema(parameters, property_schemas),
        hints=_task_progress_model_hints(),
    )


# LLM: Keep lengthy usage examples outside the schema builder so the model
# contract remains easy to audit without changing any exposure semantics.
# 函数用途: 构造 task_progress 的使用场景、关键词和示例。
def _task_progress_model_hints() -> ToolModelHints:
    return _hints(
        use_cases=(
            "任务很长，需要记下哪些小块已完成、正在做、下一步是什么",
            "任务要求覆盖多个对象，例如每个项目、每篇论文、每周数据、每个 API 或每个文件",
            "大体量构建任务（功能齐全的应用/多模块系统）：开工先把功能清单立成 items，每项实现→跑通→标 done 附证据，供模型跨轮续接和自查",
            "compact 后要恢复当前代理自己的工作进度",
            "希望生命周期事件给直接父级带回简短进度摘要",
        ),
        avoid_when=("只做一句普通回复、不需要跨轮保存进度时可以不用",),
        keywords=("进度", "清单", "todo", "checkpoint", "继续做", "compact", "任务账本"),
        examples=(
            '{"tool":"task_progress","action":"update","summary":"已读完两个项目","next_action":"继续读第三个项目","items":[{"id":"project-a","title":"阅读项目A","status":"done","evidence":["project-a/README.md","project-a/src/core.py"]}]}',
            '{"tool":"task_progress","action":"update","coverage":{"goal":"每个项目都要读 README、分析模块、写进报告","dimensions":["读 README","分析模块","写进报告"],"targets":[{"id":"project-a","checks":{"读 README":"done","分析模块":"pending"},"evidence":["project-a/README.md"]}]}}',
            '{"tool":"task_progress","action":"update","items":[{"id":"project-a","status":"in_progress","correction":true,"notes":"原实现路径错误，按同一项返工"}]}',
            '{"tool":"task_progress","action":"read"}',
        ),
    )


_TASK_PROGRESS_SHARED_ENTRY_DESCRIPTIONS: dict[str, str] = {
    "title": "条目标题。",
    "status": "当前状态，说明写入 notes。",
    "evidence": "路径、行号、产物引用或测试摘要。",
    "notes": "事实简记。",
    "next": "下一步。",
    "owner": "负责人或代理编号。",
    "priority": "排序提示，文本或整数。",
    "updated_at": "更新时间，通常由宿主维护。",
}


def _with_shared_progress_descriptions(properties: dict[str, dict[str, object]]) -> dict[str, dict[str, object]]:
    for field_name, description in _TASK_PROGRESS_SHARED_ENTRY_DESCRIPTIONS.items():
        if field_name in properties and "description" not in properties[field_name]:
            properties[field_name]["description"] = description
    return properties


# LLM: 每项更新都须有精确 ID，与运行时身份门一致；仅新项必需 title、显式状态合法性继续由 handler 校验。
# 函数用途: 让模型生成阶段就知道 Todo 必须填写 ID，备注更新仍可省略标题和状态，不替模型猜已有项。
def _task_progress_item_schema() -> dict[str, object]:
    properties: dict[str, dict[str, object]] = {
        "id": {"type": "string", "description": "稳定条目编号。"},
        "title": {"type": "string"},
        "status": {"type": "string"},
        "evidence": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "string"},
        "next": {"type": "string"},
        "result": {"type": "string", "description": "产出摘要。"},
        "outcome": {"type": "string", "description": "执行结果。"},
        "conclusion": {"type": "string", "description": "核查结论。"},
        "decision": {"type": "string", "description": "关键决策。"},
        "summary": {"type": "string", "description": "本项进展。"},
        "owner": {"type": "string"},
        "priority": {},
        "updated_at": {},
        "correction": {
            "type": "boolean",
            "description": "返工重开。",
        },
        "overwrite": {
            "type": "boolean",
            "description": "覆盖同名字段，默认增量合并。",
        },
        "replace": {
            "type": "boolean",
            "description": "同 overwrite。",
        },
    }
    return {
        "type": "object",
        "required": ["id"],
        "properties": _with_shared_progress_descriptions(properties),
    }


# LLM: Coverage keys are open-world while values remain strings for handler
# validation; provider-side enums would hide exact bad values from feedback.
# 函数用途: 构造覆盖对象的模型 JSON 形状。
def _task_progress_coverage_target_schema() -> dict[str, object]:
    properties: dict[str, dict[str, object]] = {
        "id": {"type": "string", "description": "稳定对象编号。"},
        "title": {"type": "string"},
        "status": {"type": "string"},
        "checks": {
            "type": "object",
            "additionalProperties": {"type": "string"},
            "description": "维度名到状态的映射。",
        },
        "evidence": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": "string"},
        "next": {"type": "string"},
        "owner": {"type": "string"},
        "priority": {},
        "updated_at": {},
        "coverage_kind": {"type": "string", "description": "对象类别。"},
        "source_ref": {"type": "string", "description": "来源路径或引用。"},
    }
    return {
        "type": "object",
        "properties": _with_shared_progress_descriptions(properties),
    }


# LLM: list_agents is the sole model-visible read projection of the current
# agent tree. Keep its schema smaller than the host status payload and do not
# add dispatch, wait, retry, or cancellation parameters.
# 函数用途: 构造只读查看当前代理树的最小模型合同。
def build_list_agents_model_spec() -> ToolModelSpec:
    return ToolModelSpec(
        name="list_agents",
        description="只读代理树状态，按 read_order 读产物或报告。无引用不代表失败，事件自动通知，无需轮询。",
        input_schema=_input_schema(
            {
                "run_id": "指定子树，默认当前可见树。",
            },
            {"run_id": {"type": "string"}},
        ),
        hints=_hints(
            use_cases=(
                "用户询问哪些子代理仍在运行、已完成、失败或阻塞",
                "需要按结构化状态确认某个已知 run_id 的下级，而不是猜测或调用取消工具",
            ),
            avoid_when=(
                "正常等待直属子代理时不要循环查询；等待宿主生命周期事件",
                "要补充要求时用 send_guidance，要停止时用 cancel_subagents",
            ),
            keywords=("子代理状态", "谁在运行", "list agents", "agent tree", "进度"),
            examples=(
                '{"tool":"list_agents"}',
                '{"tool":"list_agents","run_id":"subagent-1"}',
            ),
        ),
    )


# LLM: 模型取消合同只允许按 run_id 点名直接下级；子树扫描、
# dry-run 查看与进程细节都属于宿主运维私有能力。
# 函数用途: 构造 cancel_subagents 的最小模型参数合同。
def build_cancel_subagents_model_spec() -> ToolModelSpec:
    parameters = {
        "run_id": "单个运行编号。",
        "run_ids": "多个运行编号。",
        "reason": "记入审计的原因。",
    }
    property_schemas = {
        "run_id": {"type": "string"},
        "run_ids": {"type": "array", "items": {"type": "string"}},
        "reason": {"type": "string"},
    }
    return ToolModelSpec(
        name="cancel_subagents",
        description="按 run_id 或 run_ids 取消直属子代理，核对回执中的失败、跳过和停止情况。",
        input_schema=_input_schema(parameters, property_schemas),
        hints=_hints(
            use_cases=(
                "用户要求停止当前代理的某些直接子代理",
                "主代理发现子代理卡死、跑偏或不应继续消耗预算，需要显式收回",
                "后台 runner/channel 已损坏，需要把 agent tree 标成可见的取消/废弃状态",
            ),
            avoid_when=(
                "只是补充说明时用 send_guidance；正常运行时等宿主生命周期事件",
                "只是想知道进度时不要调用；宿主会把生命周期事件送回直接父级",
            ),
            keywords=("取消", "停止", "kill", "cancel", "subagent", "runner", "ABANDONED", "CANCELLED"),
            examples=(
                '{"tool":"cancel_subagents","run_ids":["subagent-1","subagent-2"],"reason":"用户要求停止"}',
                '{"tool":"cancel_subagents","run_id":"subagent-1","reason":"用户要求停止"}',
            ),
        ),
    )


# LLM: 收件箱只读；递归代理控制属于主链默认直出（与 list_agents 等一致，不默认收起）。它只帮父级看清谁在等什么，裁决仍走 resolve_capability_requests，
#   查看不会唤醒、续跑或自动授权。工具审批不在这里，仍走原审批卡片。
# 函数用途: 构造只读列出直属下级未决能力申请的模型合同。
def build_list_pending_requests_model_spec() -> ToolModelSpec:
    parameters = {
        "cursor": "原样传回 next_cursor 续读。",
        "limit": "每页上限，默认按配置。",
        "include_resolved": "含已处理申请，默认仅待办。",
    }
    shapes = {
        "cursor": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        "include_resolved": {"type": "boolean"},
    }
    hints = _hints(
        use_cases=(
            "想一次看清直属子代理有哪些能力申请还在等父级处理",
            "定时续查时核对原父任务的子代理是否还有未决申请",
        ),
        avoid_when=("要批准或拒绝时直接用 resolve_capability_requests", "不要循环轮询；宿主会在申请出现时唤醒父级"),
        keywords=("待处理", "未决申请", "capability", "inbox", "pending", "授权申请"),
        examples=('{"tool":"list_pending_requests"}', '{"tool":"list_pending_requests","include_resolved":true,"limit":20}'),
    )
    return ToolModelSpec(
        name="list_pending_requests",
        description="只读直属下级的能力申请。partial 表示未读全，unknown 不能视为已处理。裁决用 resolve_capability_requests。",
        input_schema=_input_schema(parameters, shapes),
        hints=hints,
    )


# LLM: capability 裁决是直接父子之间的结构化授权控制，不承担推进、轮询或
# 质量验收；run_id 在 handler 还要经过直接下级授权门。
# 函数用途: 构造批准或拒绝直属子代理权限申请的模型合同。
def build_resolve_capability_requests_model_spec() -> ToolModelSpec:
    parameters = {
        "run_id": "必填。子代理 run_id。",
        "decision": "必填。grant=授权能力申请，deny=显式拒绝能力申请。deny 会把请求置为 CLOSED 并唤醒子代理按现有权限调整方案；不会终止子代理。",
        "reason": "必填。裁决原因，写入审计。",
        "request_id": "可选。grant/deny 时指定单个请求 id；缺省处理该 run 全部未决请求。",
        "write_roots": "可选。grant 文件系统请求时授权的目录列表；缺省用请求自带 path_scope。目录必须落在当前任务工作区或主代理 workspace 内；若请求的是兄弟/越界目录，不要重试 grant，改用 deny 唤醒 child 回现有写区。",
        "tools": (
            "可选。grant 时附加授权的精确模型工具名；缺省用请求自带 requested_tools。"
            "只能授予宿主 parent_tool_authority 标为 grantable 的工具；能力 grant 不等于用户批准"
            "随后某一次危险 ToolCall。"
        ),
    }
    return ToolModelSpec(
        name="resolve_capability_requests",
        description=(
            "主代理对子代理能力申请的裁决入口：grant 授权（可附目录写权限），deny 显式拒绝。"
            "两种处理都会唤醒子代理继续任务，并保留结构化审计记录。grant 不能扩出父级 workspace；"
            "也不能超出直属父级当前 ToolRuntimeSnapshot。越界请求应 deny，让 child 使用现有目录，"
            "不能反复 grant。这里不走用户审批；获批工具的具体危险调用仍单独进入用户审批。"
        ),
        input_schema=_input_schema(parameters, _RESOLVE_CAPABILITY_PARAMETER_SCHEMA, required=("run_id", "decision")),
        hints=_hints(
            use_cases=(
                "子代理报告 PENDING_CAPABILITY_REQUEST / capability_request 未决，需要父级解锁目录或授权工具",
                "网络类申请(capability_type=network,子代理撞 NETWORK_PRIVATE_HOST_BLOCKED):底座不提供内网白名单授权,授权侧只能说明访问缺口或换公网来源",
            ),
            avoid_when=("没有直接下级发来的未决请求时不要调用",),
            keywords=("capability", "授权", "解锁", "拒绝", "grant", "deny", "capreq", "权限"),
            examples=(
                '{"tool":"resolve_capability_requests","run_id":"subagent-1","decision":"grant","reason":"解锁产物目录"}',
                '{"tool":"resolve_capability_requests","run_id":"subagent-1","request_id":"capreq-2","decision":"deny","reason":"请求目录在父级 workspace 之外，请改写当前 workspace 内的 output 目录"}',
            ),
        ),
    )


# LLM: 角色模板索引每次构造只从磁盘读一次，且只在说明里确有占位符时读取；逐键重读会让每份工具快照多出十几次模板目录全量加载。
# 函数用途: 把当前角色模板索引填进含占位符的参数说明，其余说明原样保留。
def _with_role_template_index(details: dict[str, str]) -> dict[str, str]:
    marker = "{role_template_index}"
    if not any(marker in value for value in details.values()):
        return details.copy()
    # 与角色索引共用启用项、顺序和能力标签，避免把每个模板的使用说明塞进首请求。
    index = "\n".join(
        f"{item.id} {item.name_zh} {role_templates._capability_tags(item)}"
        for item in role_templates.load_role_template_store().all()[:12]
    )
    return {key: value.replace(marker, index) for key, value in details.items()}

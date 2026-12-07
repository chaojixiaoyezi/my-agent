# LLM: 管理员工具只供可信管理员主代理；已授权管理操作免逐次确认，执行时仍核 local/main 与主代理身份。
#   例外：set_user_persona 跨 owner 改写人格，归 dangerous 且每次须本人一键确认（auto/Full Access 不免除）。
#   账号沿原 LocalUserLifecycle/Store；控制与资源仍写目标原 tool_policy.json，密码只进原账号散列字段。
#   本地用户名和规范 owner 引用只用于定位目标，不从模型参数或自然语言取得管理员身份。
#   改动须同步 owner_admin_controls、audit_records 工具、错误码块与 test_decision_audit_controls。
# LLM: 受管用户十二治理动作委托统一领域服务；仍先核真实local/main主代理，模型参数不能改actor或宿主根。
# 模块用途: 管理员代理直接管理普通账号、控制和精确资源许可，只返回公开用户状态。
from __future__ import annotations

import json
import os

from ..gateway_parts.users_control_service import (
    FEISHU_LOGIN_USERNAME_OPERATIONS,
    FEISHU_LOGIN_USERNAME_READ_ACTION,
)
from ..runtime_context import current_subagent_run_id
from ..user_space.managed_user_governance import (
    GOVERNANCE_READ_ACTIONS,
    GOVERNANCE_TOOL_ACTIONS,
    dispatch_governance_tool,
    governance_tool_schema,
)
from ..user_space.owner_admin_controls import (
    CONTROL_DEFAULTS,
    OwnerAdminControlsError,
    list_owner_home_paths,
    owner_home_paths_by_id,
    read_owner_admin_controls,
    set_owner_admin_controls,
)
from .models import (
    ApprovalPolicy,
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    IdempotencyPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    SandboxPolicy,
    ToolAvailability,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)

TOOL_NAME = "admin_controls"
# list 最多列出的用户数
_MAX_OWNERS_COUNT = 200
_ACTION_ALIASES = {"list_owners": "list", "set_controls": "set", "grant_resource": "resource_grant",
                   "revoke_resource": "resource_revoke"}
_USER_ACTIONS = frozenset({"create_user", "list_users", "get_user", "set_user_password", "enable_user", "disable_user"})
_NETWORK_ACTIONS = frozenset({"get_network_policy", "update_network_policy"})
# 唯一须本人逐次确认的动作：跨 owner 改写人格正文/模式。
_HUMAN_CONFIRMED_ACTION = "set_user_persona"
# 拒绝原因码到错误码：身份/范围类是权限拒绝，策略文件坏了按持久化阻塞，其余按参数错误
_REASON_CODES = {"not_admin": "ADMIN_CONTROL_DENIED", "admin_self_only": "ADMIN_CONTROL_DENIED",
                 "policy_unreadable": "TOOL_PERSISTENCE_FAILED"}
_CONTROL_DESCRIPTIONS = {
    "decision_model_allowed": "是否允许该用户调用 Jev 决策模型。",
    "audit_allowed": "是否允许该用户使用审计记录工具。",
    "cross_owner_audit_allowed": "是否允许本机管理员主代理执行跨用户审计（仅 owner_id=local/main 可设）。",
}
_GOVERNANCE_FIELD_DESCRIPTIONS = {
    "target_owner_id": "受管治理目标标识（与 owner_id/user_id 三选一）：本地用户填 alice、local/alice 或 local/users/alice；"
                       "get_user_persona/set_user_persona 还可填飞书个人 providers/feishu/users/ou_xxx（或其飞书登录账号名）、"
                       "飞书群 providers/feishu/groups/oc_xxx 及其它已建档 providers/<平台>/<users|groups>/<id>；不可填 local/main。",
    "soul_md": "set_user_persona 时整份替换目标 SOUL.md 的完整新正文（先 get_user_persona 读取原文再改）；省略则不改。",
    "agents_md": "set_user_persona 时整份替换目标 AGENTS.md 的完整新正文（先 get_user_persona 读取原文再改）；省略则不改。",
    "user_md": "set_user_persona 时整份替换目标 USER.md 的完整新正文（先 get_user_persona 读取原文再改）；省略则不改。",
    "category": "记忆查询或写入时的记忆类别过滤或目标类别。",
    "status_filter": "列表查询时的状态筛选值（如 pending、approved、active）。",
    "entry_id": "mutate_user_memory 编辑或删除已有正式记忆时的条目 ID。",
    "candidate_id": "mutate_user_memory 批准或退回记忆候选时的候选 ID。",
    "content": "mutate_user_memory 新增或编辑记忆时的正文内容。",
    "asset_id": "toggle_user_asset 或资产治理时指定的目标资产 ID。",
    "conflict_strategy": "provision_user_assets 配发资产遇到同名冲突时的处理策略。",
    "note": "治理操作、记忆变更或资产配发的管理员备注说明。",
    "prompt": "dispatch_user_task 向目标普通用户派发任务时的指令正文。",
    "title": "dispatch_user_task 派发任务或治理项的可选标题。",
    "thread_id": "dispatch_user_task 或会话关联查询时可选的目标会话 ID。",
    "priority": "dispatch_user_task 派发任务的优先级标识。",
    "review_id": "decide_governance_review 批复治理审核单时的审核单 ID。",
    "feedback": "decide_governance_review 批复或退回审核单时的反馈说明。",
    "review_type_filter": "list_governance_reviews 按审核单类型筛选的过滤值。",
    "review_type": "治理审核单类型标识。",
    "idempotency_key": "写操作可选幂等键，防止重复创建或重复派发。",
    "include_candidates": "list_user_memories 时是否同时返回待审记忆候选。",
    "locked": "set_user_persona 等治理操作中是否锁定目标配置禁止用户自行修改。",
    "lock_memory": "mutate_user_memory 时是否将该条记忆设为管理员锁定。",
    "auto_enable": "provision_user_assets 配发资产后是否立即启用。",
    "enabled": "toggle_user_asset 等操作的目标启用状态（true 启用，false 停用）。",
    "policy_patch": "set_governance_policy 时提交的受管治理策略字段补丁对象。",
    "patch_override": "decide_governance_review 批准时可选的策略补丁覆盖对象。",
    "payload_override": "provision_user_assets 或批复审核时可选的资产请求参数覆盖对象。",
    "action_match": "治理规则或资源匹配条件对象（至少包含一个匹配键）。",
    "expected_revision": "并发更新受管用户状态、人格或审核单时的非负整数 CAS 修订号；set_user_persona 填 get_user_persona 返回的 revision。",
    "persona_mode": "set_user_persona 时的人格管控模式：user_autonomous 本人自治，admin_locked 锁定 SOUL/AGENTS 禁止目标自改，"
                    "admin_base_plus_user 把本次 SOUL/AGENTS 作为管理员底线前置于目标自有正文。",
    "operation": "mutate_user_memory 的具体记忆治理子操作枚举。",
    "asset_kind": "provision_user_assets 或 toggle_user_asset 的资产类型枚举。",
    "decision": "decide_governance_review 的批复结论（approve 或 reject_with_feedback）。",
}


# 函数用途: 构造带中文说明的受管治理参数字典副本，不修改共享领域 schema。
def _described_governance_schema() -> dict[str, dict]:
    raw = governance_tool_schema()
    return {
        name: {**shape, "description": _GOVERNANCE_FIELD_DESCRIPTIONS.get(name, f"受管治理字段 {name}。")}
        for name, shape in raw.items()
    }


# 函数用途: 构造带中文说明的管理员布尔控制开关字段字典。
def _control_switch_properties() -> dict[str, dict]:
    return {
        key: {"type": "boolean", "description": _CONTROL_DESCRIPTIONS.get(key, f"布尔控制开关 {key}。")}
        for key in CONTROL_DEFAULTS
    }


# LLM: 回执仅含 owner、控制及本地账号公开视图，不含路径、密码散列或其它策略；非管理员不展示跨用户审计项。
# 函数用途: 整理 owner 控制，本地已登记用户附加不含密码散列的公开状态。
def _owner_row(owner_id: str, home: object, *, snapshot=None, identity=None) -> dict:
    from ..user_space.managed_owner_identity import managed_owner_identity_view

    controls = read_owner_admin_controls(home)
    if identity is None:
        identity = managed_owner_identity_view(home.root, owner_id, snapshot=snapshot)
    row = {"owner_id": owner_id, "owner_kind": getattr(home, "owner_kind", ""), **controls, **identity}
    if owner_id != "local/main":
        row.pop("cross_owner_audit_allowed")
    if owner_id.startswith("local/") and owner_id != "local/main":
        from ..gateway_parts.users_control_service import local_user_view
        from ..user_space.local_user_store import LocalUserStore
        store = LocalUserStore(home.root)
        uid = owner_id.split("/")[-1]
        if store.get(uid) is not None:
            row["local_user"] = local_user_view(store, uid)
    return row


# LLM: 与 core 注册条件配套：只有本机管理员主代理拿得到本工具；执行时仍按 home 复核管理员身份（替身调用也拒绝）。
# 类用途: 管理员主代理直接管理账号、控制与资源许可，所有操作复核可信身份。
class AdminControlsTool(BaseTool):
    model_spec = ToolModelSpec(
        name=TOOL_NAME,
        description=(
            "管理员专用：查看或修改各用户的 Jev 决策模型使用权（decision_model_allowed）、审计工具使用权（audit_allowed），"
            "以及是否允许 my-agent 跨用户审计（cross_owner_audit_allowed，只能写在 owner_id=local/main 名下）。"
            "list_owners/get 查询；set_controls 修改 controls，旧 list/set/changes 仍可用。"
            "create_user/list_users/get_user/set_user_password/enable_user/disable_user 管理本地账号。"
            "get_feishu_login_username/set_feishu_login_username/clear_feishu_login_username 管理飞书登录账号名，"
            "绑定动作还须提供新的 login_username。"
            "get/set/list_owners、网络策略和飞书账号名管理的 owner_id 可填写规范 Owner ID、open_id、"
            "登录账号名（如 zhangsan，忽略大小写）或唯一显示名（如 张三）；显示名重名时按候选改用规范 Owner ID。"
            "user_overview/set_governance_policy/list_user_memories/mutate_user_memory、"
            "provision_user_assets/toggle_user_asset/dispatch_user_task/list_user_tasks/list_governance_reviews/decide_governance_review"
            "只管理已登记的普通本地用户，支持记忆审核、资产配发、任务派单和带CAS批复。"
            "get_user_persona/set_user_persona 管理非管理员目标的 AGENTS.md、SOUL.md、USER.md 与 persona_mode，"
            "目标可以是本地用户、飞书个人用户或飞书群（规范 Owner ID 或飞书登录账号名）。"
            "管理员要求修改他人或群的 AGENTS/SOUL/USER 时，先 get_user_persona 读取全文与 revision，"
            "再直接调用 set_user_persona（带 expected_revision 和完整新正文）；它每次都会弹出本人一键确认，"
            "确认框显示目标、动作、修订号与正文预览，批准后才写入，不要让管理员手动输入 /agents 等命令。"
            "只在管理员明确要求时调用 set_user_persona；群人格影响全体群成员，须按管理员原话谨慎修改。"
            "本地账号专用动作的 user_id 是准确用户名；输出不含密码或散列。"
            "resources 查看指定 owner 的云资源许可；resource_grant/resource_revoke 按 resource 精确登记/撤销。"
            "resource 含 provider、resource_type、resource_token、operations；飞书 sheet 操作为 sheet_meta/sheet_read/sheet_append/sheet_update/sheet_add/sheet_rename，"
            "docx 操作为 document_read/document_append，wiki 定位为 wiki_resolve；不填写密钥。"
            "list/resources 只读查询；set/resource_grant/resource_revoke 执行管理员已要求的修改，不要自行开启跨用户审计。"
            "get_network_policy 读取普通用户网络策略、其有效模式和权限摘要；update_network_policy 用此摘要并发保护写入。"
            "网络策略动作仅在本机管理员前台主会话或已绑定管理员的 IM 私聊中可用。"
        ),
        input_schema={
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["get", "list_owners", "set_controls", "grant_resource", "revoke_resource",
                    "create_user", "list_users", "get_user", "set_user_password", "enable_user", "disable_user",
                    "list", "set", "resources", "resource_grant", "resource_revoke", "get_network_policy", "update_network_policy",
                    *GOVERNANCE_TOOL_ACTIONS, *FEISHU_LOGIN_USERNAME_OPERATIONS.values()], "description": "管理账号、控制、受管治理、网络策略和准确资源许可，兼容旧动作。"},
                **_described_governance_schema(),
                "owner_id": {"type": "string", "description": "get/set、网络策略、飞书账号名管理的目标，可填规范 Owner ID、open_id、登录账号名或唯一显示名；list_owners 可选填以筛选单一目标。网络策略仅接受普通用户。"},
                "expected_sha256": {"type": "string", "description": "update_network_policy 必填，复制 get_network_policy 返回的 permissions_sha256（64 位摘要或 absent）。"},
                "expected_owner_id": {"type": "string", "description": "update_network_policy 用登录账号名或显示名指定目标时必填，复制 get_network_policy 返回的 policy.owner_id；该名字已改指他人时拒绝写入。"},
                "enabled": {"type": "boolean", "description": "更新网络策略、切换用户资产等动作的目标启用状态。网络总开关为 false 时阻止普通用户工具出站。"},
                "egress": {
                    "type": ["object", "null"],
                    "description": "update_network_policy 必填。对象为目标策略，null 恢复身份默认。若只改总开关，原样提交读取回执的 network.egress。",
                    "properties": {
                        "mode": {"type": "string", "enum": ["open", "public_only", "allowlist"],
                                 "description": "open 通网且保留永久拦截，public_only 通公网及 allow，allowlist 仅通 allow；省略 mode 的对象按 allowlist。"},
                        "allow": {"type": "array", "items": {"type": "string"}, "description": "允许的主机、地址或网段。"},
                        "deny": {"type": "array", "items": {"type": "string"}, "description": "禁止的主机、地址或网段。"},
                        "denied_ports": {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": 65535},
                                         "description": "禁止的目标端口。"},
                    },
                    "additionalProperties": False,
                },
                "user_id": {"type": "string", "description": "本地普通用户名，可由 owner_id 推导。"},
                "open_id": {"type": "string", "description": "飞书登录账号名管理可用准确的 ou_ 开头的 open_id，与 owner_id 二选一。"},
                "login_username": {"type": "string", "description": "set_feishu_login_username 必填，目标的新登录账号名。"},
                "password": {"type": "string", "description": "初始或新密码，至少8位且含大小写字母与数字，不回显。"},
                "display_name": {"type": "string", "description": "创建时的可选显示名称。"},
                "quotas": {"type": "object", "description": "创建时的原用户配额。"},
                "reason": {"type": "string", "description": "停用原因。"},
                "controls": {
                    "type": "object",
                    "description": "set_controls 或 create_user 时提交的用户控制布尔开关（与 changes 二选一）。",
                    "properties": _control_switch_properties(),
                    "additionalProperties": False,
                    "minProperties": 1,
                },
                "changes": {
                    "type": "object",
                    "properties": _control_switch_properties(),
                    "additionalProperties": False,
                    "minProperties": 1,
                    "description": "set 必填：要修改的开关，值为 true/false；cross_owner_audit_allowed 只能对 local/main 设置。",
                },
                "limit": {"type": "integer", "minimum": 1, "maximum": _MAX_OWNERS_COUNT, "description": "list 最多列出的用户数，默认 50。"},
                "resource": {
                    "type": "object",
                    "description": "grant_resource / revoke_resource（或 resource_grant / resource_revoke）必填的精确云资源许可对象，不含凭据。",
                    "properties": {
                        "provider": {"type": "string", "description": "云资源所属平台标识（如 feishu）。"},
                        "resource_type": {"type": "string", "description": "云资源类型（如 sheet、docx、wiki）。"},
                        "resource_token": {"type": "string", "description": "目标云资源的精确标识 token。"},
                        "operations": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "允许或撤销的资源操作名列表（如 sheet_read、document_read）。",
                        },
                    },
                    "required": ["provider", "resource_type", "resource_token", "operations"],
                    "additionalProperties": False,
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="system",
            use_cases=(
                "管理员要求创建本地用户或重置登录密码、停用和重新启用账号",
                "管理员要求关闭或开启某个用户的 Jev 决策模型",
                "管理员要求关闭或开启某个用户的审计工具",
                "管理员明确允许或收回 my-agent 跨用户审计",
                "管理员私聊要求查看或配置普通用户网络出站策略",
                "管理员要求查看或修改本地用户、飞书用户或飞书群的 AGENTS.md、SOUL.md、USER.md（先读后写，写入由本人一键确认）",
            ),
            avoid_when=("普通用户问自己的设置时（用 user_config 或 audit_records）",),
            examples=(
                '{"action":"list_owners","limit":50}',
                '{"action":"set_feishu_login_username","open_id":"ou_example_001","login_username":"alice"}',
                '{"action":"set_controls","owner_id":"local/alice","controls":{"decision_model_allowed":true,"audit_allowed":false}}',
                '{"action":"grant_resource","owner_id":"local/alice","resource":{"provider":"feishu","resource_type":"docx","resource_token":"doccnExampleToken","operations":["document_read"]}}',
                '{"action":"get_network_policy","owner_id":"local/alice"}',
                '{"action":"get_user_persona","target_owner_id":"providers/feishu/users/ou_example_001"}',
                '{"action":"set_user_persona","target_owner_id":"providers/feishu/groups/oc_example_001",'
                '"agents_md":"# 群协作规则\\n- 回答前先确认需求","expected_revision":3}',
            ),
            default_deferred=True,
            deferred_summary="管理员专用：创建和管理本地用户、决策/审计控制及精确资源授权",
        ),
    )
    # LLM: 仅 set_user_persona 归 dangerous 并要求本人一键确认（auto/Full Access 也不免除）；其余动作沿原 read_only/mutating 不弹窗。
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("mutating", by_parameter=(("action", (*((action, "read_only") for action in
            ("list", "resources", "get", "list_owners", "list_users", "get_user", "get_network_policy", FEISHU_LOGIN_USERNAME_READ_ACTION, *GOVERNANCE_READ_ACTIONS)),
            (_HUMAN_CONFIRMED_ACTION, "dangerous"))),)),
        approval_policy=ApprovalPolicy("always", always_effects=("dangerous",), require_human=True),
        sandbox_policy=SandboxPolicy("none"),
        concurrency_policy=ConcurrencyPolicy("serial"),
        idempotency_policy=IdempotencyPolicy("operation"),
        resource_scopes=ResourceScopePolicy(mode="declared", static_scopes=("admin_controls:owners",)),
        output_policy=OutputPolicy(trust="runtime"),
        promotes_task=False,
        mutates_workspace=False,
    )

    # LLM: 这里只绑定宿主实例，不能从模型 owner_id 替换当前管理员身份。
    # 函数用途: 保存宿主 agent，身份在执行时从它的 home_paths 读取。
    def __init__(self, agent: object) -> None:
        self._agent = agent

    # LLM: 注册之外再核可信 local/main 与当前 runner/registry 主代理身份，不认显示名或模型参数。
    # 函数用途: 非管理员或子代理查询本工具时明确报告不可用。
    def availability(self) -> ToolAvailability:
        from ..user_space.approval_mode import is_permission_admin

        if (not is_permission_admin(getattr(self._agent, "home_paths", None))
                or current_subagent_run_id(self._agent)
                or getattr(getattr(self._agent, "tools", None), "owner_type", "main_agent") != "main_agent"):
            return ToolAvailability.unavailable("admin controls are managed only by the main administrator agent")
        return ToolAvailability.ready()

    # LLM: 人格写入只认执行器注入的当次人工批准证明（绑定同一规范调用、owner 与有效期）；缺证明、过期或不匹配都在
    #   写入前拒绝，后台/定时/自主回合不能以模式或参数代替本人点击。其余动作原样委托 execute。
    # 函数用途: 在统一调用入口核验 set_user_persona 的本人确认，再进入原治理领域服务。
    def execute_scoped(self, params: dict, context) -> ToolHandlerOutcome:
        if params.get("action") != _HUMAN_CONFIRMED_ACTION:
            return self.execute(params)
        refusal = self._caller_refusal()
        if refusal is not None:
            return refusal
        proof = getattr(context, "human_approval_check", None)
        try:
            if not callable(proof):
                raise PermissionError("HUMAN_RESPONSE_REQUIRED")
            proof()
        except PermissionError:
            return _human_confirmation_required()
        return _managed_control(self._agent.home_paths, params, config_provider=lambda: self._agent.config)

    # LLM: 每次执行都重核真实 local/main 与主代理身份；不读模型参数或显示名。
    # 函数用途: 返回非管理员或子代理调用的统一拒绝，可执行时返回 None。
    def _caller_refusal(self) -> ToolHandlerOutcome | None:
        from ..user_space.approval_mode import is_permission_admin

        if not is_permission_admin(getattr(self._agent, "home_paths", None)):
            return _refuse("not_admin", "只有本机管理员能使用此工具。")
        if (current_subagent_run_id(self._agent)
                or getattr(getattr(self._agent, "tools", None), "owner_type", "main_agent") != "main_agent"):
            return _refuse("not_admin", "用户授权只能由管理员主会话管理。")
        return None

    # LLM: list/resources 只读；写入复用原受保护策略与锁，执行复核 local/main 和 runner/registry，不能借管理员对象冒充主代理。
    # 函数用途: 在主代理权限门后执行原控制与本地账号管理，返回不含凭据的回执。
    def execute(self, params: dict) -> ToolHandlerOutcome:
        from ..user_space.managed_owner_identity import (
            ManagedOwnerIdentityError,
            ManagedOwnerIdentitySnapshot,
            managed_owner_identity_view,
        )

        home = getattr(self._agent, "home_paths", None)
        action = params.get("action")
        refusal = self._caller_refusal()
        if refusal is not None:
            return refusal
        if action == _HUMAN_CONFIRMED_ACTION:
            # 直接调用不持执行器的人工批准证明，人格写入只能经原审批入口。
            return _human_confirmation_required()
        if action in FEISHU_LOGIN_USERNAME_OPERATIONS.values():
            return _feishu_login_username_control(home, params)
        if {"open_id", "login_username"} & params.keys():
            return _refuse("invalid_changes", "open_id 与 login_username 仅用于飞书登录账号名管理。")
        if action in _NETWORK_ACTIONS:
            return _network_control(self._agent, home, params)
        if action in _USER_ACTIONS:
            return _user_control(self._agent, params)
        if action in GOVERNANCE_TOOL_ACTIONS:
            return _managed_control(home, params, config_provider=lambda: self._agent.config)
        params = dict(params, action=_ACTION_ALIASES.get(action, action))
        action = params["action"]
        if "controls" in params:
            if "changes" in params:
                return _refuse("invalid_changes", "controls 与 changes 不可同时填写。")
            params["changes"] = params.pop("controls")
        if action == "get":
            if set(params) != {"action", "owner_id"}:
                return _refuse("invalid_changes", "get 只接受 action 与 owner_id。")
            try:
                target = _resolve_control_target(home, params["owner_id"])
                row = _owner_row(target.owner_id, target)
            except ManagedOwnerIdentityError as error:
                return _identity_error(error)
            return ToolHandlerOutcome(TOOL_NAME, True, json.dumps({"action": "get", "owner": row}, ensure_ascii=False))
        if action in {"resources", "resource_grant", "resource_revoke"}:
            return _resource_control(home, params)
        if action == "list":
            if set(params) - {"action", "limit", "owner_id"}:
                return _refuse("invalid_changes", "list_owners 只接受 action、可选 owner_id 和 limit。")
            limit = params.get("limit", 50)
            if type(limit) is not int or not 1 <= limit <= _MAX_OWNERS_COUNT:
                return _refuse("invalid_changes", f"limit 须为 1 到 {_MAX_OWNERS_COUNT} 的整数。")
            try:
                if "owner_id" in params:
                    target = _resolve_control_target(home, params["owner_id"])
                    owners, truncated = [(target.owner_id, target)], False
                else:
                    owners, truncated = list_owner_home_paths(home, limit=limit)
                snapshot = ManagedOwnerIdentitySnapshot(home.root)
                snapshot.prefetch(owner_id for owner_id, _ in owners)
                rows = [_owner_row(owner_id, owner_home, snapshot=snapshot) for owner_id, owner_home in owners]
            except ManagedOwnerIdentityError as error:
                return _identity_error(error)
            report = {"action": "list", "owners": rows, "truncated": truncated}
            return ToolHandlerOutcome(TOOL_NAME, True, json.dumps(report, ensure_ascii=False))
        if action != "set" or set(params) - {"action", "owner_id", "changes"}:
            return _refuse("invalid_changes", "action 须为 list 或 set；set 只接受 owner_id 与 changes。")
        try:
            target = _resolve_control_target(home, params.get("owner_id"))
            identity = managed_owner_identity_view(home.root, target.owner_id)
        except ManagedOwnerIdentityError as error:
            return _identity_error(error)
        try:
            set_owner_admin_controls(home, target, params.get("changes"), actor=str(home.owner_id or "local/main"))
        except OwnerAdminControlsError as exc:
            return _refuse(exc.reason, str(exc))
        except OSError:
            return ToolHandlerOutcome(TOOL_NAME, False, "用户策略文件写入失败，请重新 list 核对是否已保存。",
                                      error_code="TOOL_PERSISTENCE_FAILED", effect_outcome="unknown")
        report = {"action": "set", "owner": _owner_row(target.owner_id, target, identity=identity),
                  "effective": "下一次决策调用或审计调用即按新值生效，不需要重启。"}
        return ToolHandlerOutcome(TOOL_NAME, True, json.dumps(report, ensure_ascii=False))


def _feishu_login_username_control(home, params):
    from ..gateway_parts.users_control_service import manage_feishu_login_username
    from ..plugin_host.errors import HostAPIError

    try:
        report = manage_feishu_login_username(
            home, params["action"], {key: value for key, value in params.items() if key != "action"},
        )
    except HostAPIError as error:
        return _identity_error(error)
    return ToolHandlerOutcome(TOOL_NAME, True, json.dumps(report, ensure_ascii=False))


def _resolve_control_target(home, target):
    from ..common.nofollow_fs import open_directory_beneath
    from ..user_space.managed_owner_identity import (
        ManagedOwnerIdentityError,
        resolve_managed_owner_target,
    )

    owner_id = resolve_managed_owner_target(home.root, target)
    resolved = owner_home_paths_by_id(home, owner_id)
    if resolved is None:
        raise ManagedOwnerIdentityError("OWNER_IDENTITY_NOT_FOUND", 404,
                                        "找不到已建档的目标用户。", "通过 list_owners 核对规范 Owner ID。")
    try:
        os.close(open_directory_beneath(home.root, resolved.owner_home_dir.relative_to(home.root).parts,
                                        require_dir_fd=True))
    except OSError as exc:
        raise ManagedOwnerIdentityError("OWNER_IDENTITY_STORE_UNAVAILABLE", 503,
                                        f"无法核验目标用户目录（{type(exc).__name__}）。",
                                        "请核对该规范 Owner ID 对应的用户目录。") from None
    return resolved


def _identity_error(error):
    report = {"error_code": error.code, "effect_outcome": error.outcome, "message": error.message,
              **getattr(error, "details", {})}
    return ToolHandlerOutcome(
        TOOL_NAME, False, json.dumps(report, ensure_ascii=False), error_code=error.code,
        effect_outcome=error.outcome, result_envelope={TOOL_NAME: report},
        next_action=getattr(error, "next_action", error.message),
    )


# LLM: execute已核真实管理员主代理；领域服务再核登记目标/CAS，不能从参数传actor/root。
# 函数用途: 委托受管治理动作，保留结构化拒绝、待审ID及持久化不确定结果。
def _managed_control(home, params, *, config_provider):
    from ..plugin_host.errors import HostAPIError

    try:
        report = dispatch_governance_tool(home.root, params["action"], params, config_provider=config_provider)
    except HostAPIError as error:
        report = {"ok": False, "error_code": error.code, "message": error.message}
        if getattr(error, "review_id", ""):
            report["review_id"] = error.review_id
        return ToolHandlerOutcome(TOOL_NAME, False, json.dumps(report, ensure_ascii=False), error_code=error.code,
                                  effect_outcome="unknown" if error.status >= 500 else "not_started")
    except (ValueError, TypeError, KeyError) as error:
        return _refuse("invalid_changes", f"治理参数无效：{type(error).__name__}。")
    except OSError:
        return ToolHandlerOutcome(TOOL_NAME, False, "治理持久化未完成，请查询原目标当前状态。",
                                  error_code="TOOL_PERSISTENCE_FAILED", effect_outcome="unknown")
    return ToolHandlerOutcome(TOOL_NAME, report.get("ok", True), json.dumps(report, ensure_ascii=False))


# LLM: 目标沿原 owner_admin_controls resolver，不创建冷用户；资源写入仍是目标原 tool_policy 的单事务。
# 函数用途: 以规范 owner 或普通本地用户名查看和修改原云资源许可，不读凭据。
def _resource_control(home, params):
    from ..user_space.resource_grants import read_resource_grants, set_resource_grant
    action = params['action']
    allowed = {'action', 'owner_id'} | ({'resource'} if action != 'resources' else set())
    if set(params) - allowed:
        return _refuse('invalid_changes', '资源管理只接受 owner_id 与对应 resource。')
    target = _target_home(home, params.get('owner_id'))
    if target is None:
        return _refuse('owner_not_found', '找不到这个 owner_id；请先 action=list 取得规范编号。')
    try:
        rows = read_resource_grants(target) if action == 'resources' else set_resource_grant(
            home, target, params.get('resource'), revoke=action == 'resource_revoke')
    except (ValueError, PermissionError) as exc:
        return _refuse('invalid_changes', str(exc))
    except OSError:
        return ToolHandlerOutcome(TOOL_NAME, False, '资源授权保存失败，请重新 resources 核对。',
            error_code='TOOL_PERSISTENCE_FAILED', effect_outcome='unknown' if action != 'resources' else 'not_started')
    return ToolHandlerOutcome(TOOL_NAME, True, json.dumps({'action': action, 'owner_id': target.owner_id, 'resources': rows}, ensure_ascii=False))


# LLM: 裸用户名仅按严格本地 UID 规范化；路径和 provider 引用仍由原 resolver 验证，不创建冷目录。
# 函数用途: 为管理员控制和资源动作定位同一个普通用户空间。
def _target_home(home, owner_id):
    if type(owner_id) is str and "/" not in owner_id:
        owner_id = f"local/{owner_id}"
    return owner_home_paths_by_id(home, owner_id)


# LLM: 权限在 execute 先核；Gateway 根仅从可信配置读；部分创建沿原错误分类保留原报码和恢复详情，不标为未开始。
# 函数用途: 将账号动作及真实宿主队列交给共享服务，错误不回显秘密。
def _user_control(agent, params):
    from ..gateway_parts.users_control_service import (
        LocalUserInitializationIncomplete,
        manage_local_users,
    )
    from ..plugin_host.errors import HostAPIError
    home = agent.home_paths
    root = None
    if getattr(agent, "root", None) is not None and getattr(getattr(agent, "config", None), "gateway_workspace", None):
        from ..gateway_parts.paths import gateway_paths
        root = gateway_paths(agent).root
    allowed = {"action", "owner_id", "user_id"}
    extra = {"create_user": {"password", "display_name", "quotas", "controls"}, "set_user_password": {"password"}, "disable_user": {"reason"}}
    if set(params) - (allowed | extra.get(params["action"], set())):
        return _refuse("invalid_changes", "用户管理参数不合法。")
    try:
        report = manage_local_users(home, params["action"], params, gateway_root=root)
    except LocalUserInitializationIncomplete as exc:
        report = {"ok": False, "action": params["action"], "error_code": exc.code,
                  "message": exc.message, "details": exc.public_details}
        return ToolHandlerOutcome(TOOL_NAME, False, json.dumps(report, ensure_ascii=False),
            error_code="TOOL_PERSISTENCE_FAILED", reported_error_code=exc.code, effect_outcome="unknown")
    except OwnerAdminControlsError as exc:
        return _refuse(exc.reason, "用户控制无效，未完成操作。")
    except HostAPIError as exc:
        # 宿主4xx结构化拒绝（如USER_NOT_FOUND）发生在写入前，按其not_started如实回报；5xx（如建号物化失败
        #   已保存失败记录后再报STORE_UNAVAILABLE）或非not_started结局仍可能已写入，沿同文件治理动作保持unknown。
        outcome = "not_started" if exc.status < 500 and exc.outcome == "not_started" else "unknown"
        hint = "用 list_users 核对本地账号及当前状态，再决定是否改用正确的 user_id 重试。"
        report = {"ok": False, "action": params["action"], "error": exc.to_payload(), "next_action": hint}
        return ToolHandlerOutcome(TOOL_NAME, False, json.dumps(report, ensure_ascii=False), error_code=exc.code,
                                  effect_outcome=outcome, next_action=hint)
    except ValueError:
        return _refuse("invalid_changes", "用户名、密码、配额或其它参数无效。")
    except OSError:
        return ToolHandlerOutcome(TOOL_NAME, False, "用户管理保存失败，请查询当前状态。", error_code="TOOL_PERSISTENCE_FAILED", effect_outcome="unknown")
    return ToolHandlerOutcome(TOOL_NAME, True, json.dumps(report, ensure_ascii=False))


# LLM: 身份/范围类拒绝映射 ADMIN_CONTROL_DENIED，策略文件不可读映射 TOOL_PERSISTENCE_FAILED，参数与目标问题映射
#   TOOL_INVALID_ARGUMENTS；都在写入前发生（not_started），不留副作用。
# 函数用途: 生成统一的拒绝回执，带稳定原因码。
def _refuse(reason: str, message: str) -> ToolHandlerOutcome:
    code = _REASON_CODES.get(reason, "TOOL_INVALID_ARGUMENTS")
    return ToolHandlerOutcome(TOOL_NAME, False, json.dumps({"reason": reason, "message": message}, ensure_ascii=False),
                              error_code=code, effect_outcome="not_started", result_envelope={TOOL_NAME: {"reason": reason}})


# LLM: 写入前拒绝，不留副作用；提示模型等待原审批入口的本人确认，不让管理员改走手工命令。
# 函数用途: 生成人格写入缺少有效本人确认时的统一拒绝回执。
def _human_confirmation_required() -> ToolHandlerOutcome:
    report = {"reason": "human_confirmation_required",
              "message": "set_user_persona 需要管理员在确认框中本人一键批准这一次调用；本次未写入。"}
    return ToolHandlerOutcome(TOOL_NAME, False, json.dumps(report, ensure_ascii=False), error_code="HUMAN_RESPONSE_REQUIRED",
                              effect_outcome="not_started", result_envelope={TOOL_NAME: {"reason": report["reason"]}})


def _network_control(agent, home, params) -> ToolHandlerOutcome:
    from ..contracts.error_taxonomy import error_contract
    from ..gateway_parts.network_egress_admin import (
        NetworkEgressAdminError,
        get_owner_network,
        invalid_request,
        update_owner_network,
    )
    from ..user_space.owner_access import is_foreground_admin_interactive
    from .delegated_scope import is_delegated_read_only

    action = params["action"]
    run = getattr(agent, "_current_run_params", None)

    def authorize():
        if is_delegated_read_only(getattr(run, "delegated_read_only", False)):
            raise NetworkEgressAdminError(403, "DELEGATED_SCOPE_DENIED", "请由已认证的管理员从前台主会话单独发起。")
        actor = getattr(run, "host_channel_actor", None)
        if (getattr(agent, "_current_run_params", None) is not run
                or not is_foreground_admin_interactive(agent, params=run)
                or (actor is not None and (
                    actor.entry_request_id != run.request_id
                    or getattr(getattr(agent, "config", None), "admin_channel_identity_enabled", False) is not True
                ))):
            raise NetworkEgressAdminError(403, "ADMIN_CONTROL_DENIED", "请从已认证的本机管理员前台主会话或已绑定管理员的私聊重新发起。")

    try:
        authorize()
        if action == "get_network_policy":
            if set(params) != {"action", "owner_id"}:
                raise invalid_request("action", "get_network_policy 只接受 action 和 owner_id。")
            report = {"policy": get_owner_network(home.root, params["owner_id"], ordinary_user_only=True)}
            authorize()
        else:
            data = {key: value for key, value in params.items() if key != "action"}
            report = update_owner_network(home.root, data, actor_owner_id=home.owner_id, authorize=authorize,
                                          ordinary_user_only=True)
    except NetworkEgressAdminError as exc:
        error = {"error_code": exc.code, "effect_outcome": exc.effect, "next_action": exc.next_action, **exc.details}
        if exc.field:
            error["field"] = exc.field
        if exc.digest:
            error["permissions_sha256"] = exc.digest
        code = error_contract(exc.code).code
        if code == "UNKNOWN_ERROR":
            code = {404: "RESOURCE_NOT_FOUND", 409: "REVISION_CONFLICT", 422: "TOOL_INVALID_ARGUMENTS"}.get(
                exc.status, "TOOL_PERSISTENCE_FAILED",
            )
        committed = exc.effect == "committed"
        source_effect = {"source": "business_host", "action": action, "request_id": run.request_id,
                         "operation_id": None, "effect_outcome": "committed"} if committed else {}
        return ToolHandlerOutcome(
            TOOL_NAME, False, json.dumps({"action": action, **error}, ensure_ascii=False), error_code=code,
            reported_error_code=exc.code, effect_outcome="" if committed else exc.effect,
            result_envelope={TOOL_NAME: error}, source_effect=source_effect, next_action=exc.next_action,
        )
    return ToolHandlerOutcome(TOOL_NAME, True, json.dumps({"action": action, **report}, ensure_ascii=False))


__all__ = ["AdminControlsTool", "TOOL_NAME"]

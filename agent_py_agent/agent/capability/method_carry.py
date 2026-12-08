# LLM: 主会话方法沿用的唯一负责模块；账本仅在线程隐藏字段中，原子更新不改摘要、pins 或权限。
#   只记成功 get，正文或完整重读引用均沿原 IR 投递；关闭时不写账、不改提示。联测 conversation_method_carry。
#   已发现工具速查独立沿当前授权快照追加到尾部RuntimeFacts，不读正文、不改native工具前缀。
# 模块用途: 记下本会话读过的方法，并在压缩后沿原IR恢复方法参考和工具参数速查。
from __future__ import annotations

import json
import logging
import time
from concurrent.futures import CancelledError
from dataclasses import dataclass, field, replace
from uuid import uuid4

from .. import runtime_context
from ..common.cancellation import ToolCancelled
from ..conversation.authority import current_conversation_task_attributes
from ..memory_archive import estimate_tokens
from .self_install_switches import read_fresh_capability_switch
from .skill_usage_ledger import learning_usage_binding, record_skill_usage_event

# 单个主会话允许沿用的方法数（包与 skill 共用）。
CONVERSATION_METHOD_LIMIT_COUNT = 5
# 每个包保留的最近成功读取资料路径数，入口不占名额。
PACKAGE_METHOD_RESOURCE_LIMIT_COUNT = 8


# LLM: 扫描完整性与五项LRU保留策略分开；原tuple接口只投影methods，不因新增诊断改变生产扫描范围。
# 类用途: 返回有界结构化账本扫描的结果及实际覆盖数量，避免把窗口内结果当成全量。
@dataclass(frozen=True)
class MethodScanResult:
    methods: tuple[dict, ...]
    inspected_records: int
    total_records: int
    complete: bool
    truncated: bool


# LLM: 当前版本的权威输入是会话隐藏账本，并非工具正文历史；只检查末尾窗口，坏行仍计入扫描覆盖。
#   不设置默认新上限，以免改变原methods_from的去重/LRU语义；调用方显式封顶时必须保留此结果的标志。
# 函数用途: 扫描方法记录并暴露窗口是否完整；scan_limit=0表示本次不扫描，None保持原全量行为。
def scan_methods(value: object, *, scan_limit: int | None = None) -> MethodScanResult:
    rows = value if isinstance(value, (tuple, list)) else ()
    if scan_limit is not None and scan_limit < 0:
        raise ValueError("scan_limit must be non-negative or None")
    count = len(rows) if scan_limit is None else min(len(rows), scan_limit)
    window = rows[len(rows) - count:] if count else ()
    valid = (_method_from(row) for row in window if isinstance(row, dict))
    unique = {row["stable_id"]: row for row in valid if row is not None}
    methods = tuple(sorted(unique.values(), key=lambda row: row["last_used_at"])[-CONVERSATION_METHOD_LIMIT_COUNT:])
    truncated = count < len(rows)
    return MethodScanResult(methods, count, len(rows), not truncated, truncated)


# LLM: 持久化读写复用结构化扫描器但维持旧tuple接口；仅接受宿主身份，不从摘要补造方法或改变LRU。
# 函数用途: 按原全量扫描读取隐藏账本，旧线程缺字段时为空，最多保留最近五个方法。
def methods_from(value: object) -> tuple[dict, ...]:
    return scan_methods(value).methods


# LLM: 解析只保留身份、版本、代次与时间等宿主字段；坏值丢弃，不把正文或权限带入隐藏字段。
# 函数用途: 规范化一个方法条目，包才有版本和资料路径，skill 不复制正文。
def _method_from(row: dict) -> dict | None:
    kind, stable_id = row.get("kind"), row.get("stable_id")
    if kind not in {"capability_package", "skill"} or not isinstance(stable_id, str) or not stable_id:
        return None
    try:
        result = {"kind": kind, "stable_id": stable_id, "record_id": str(row.get("record_id") or ""),
                  "first_used_at": float(row.get("first_used_at") or 0), "last_used_at": float(row.get("last_used_at") or 0),
                  "read_generation": max(0, int(row.get("read_generation") or 0)),
                  "carried_generation": max(0, int(row.get("carried_generation") or 0))}
    except (TypeError, ValueError):
        return None
    carried = row.get("carried_without_read")
    if type(carried) is int and carried > 0:
        # 连续带回而未被主动读取的次数；只在大于 0 时出现，旧版本读到会丢弃它（计数归零，行为回到一直带回）。
        result["carried_without_read"] = carried
    if kind == "capability_package":
        result.update({key: str(row.get(key) or "") for key in ("package_id", "version", "content_sha256", "activation_id")})
        paths = row.get("resource_paths")
        result["resource_paths"] = list(dict.fromkeys(path for path in (paths if isinstance(paths, (list, tuple)) else ())
                                                     if isinstance(path, str) and path))[-PACKAGE_METHOD_RESOURCE_LIMIT_COUNT:]
    return result


# LLM: 主会话范围取当前工具执行参数；不能从自然语言或 task 名猜线程，也不把 parent 线程当成 child 的记录范围。
# 函数用途: 获取允许沿用的主会话线程编号；孩子、隔离、控制面和开关关闭时无范围。
def method_thread_id(agent: object, params: object = None) -> str:
    current = params if params is not None else getattr(agent, "_current_run_params", None)
    if runtime_context.current_subagent_run_id(agent) or getattr(current, "context_scope", "") in {"isolated", "control_plane"}:
        return ""
    if not read_fresh_capability_switch(agent, "conversation_method_carry_enabled"):
        return ""
    attributes = getattr(current, "task_attributes", None)
    if not isinstance(attributes, dict):
        attributes = current_conversation_task_attributes(agent)
    return str(attributes.get("conversation_thread_id") or "").strip()


# LLM: 读原线程权威，不读真实正文，不增加索引；失败仅留固定码，避免异常正文泄露或改变成功工具回执。
# 函数用途: 读取指定会话的在用账本，线程不存在时为空。
def conversation_methods(store: object, thread_id: str) -> tuple[dict, ...]:
    try:
        thread = store.threads.load(thread_id) if store is not None and thread_id else None
        return methods_from(getattr(thread, "conversation_methods", ()))
    except Exception:  # noqa: BLE001 - 附带方法提示不能拖垮主流程。
        logging.getLogger(__name__).warning("CONVERSATION_METHOD_READ_UNAVAILABLE")
        return ()


# LLM: 所有线程写入走同一锁内变换；异常只记结构码，不触碰主工具成功事实或其它线程状态。
# 函数用途: 原子更新一个线程的隐藏方法字段，写不进去时返回 False。
def _update(store: object, thread_id: str, update) -> bool:
    if store is None or not thread_id:
        return False
    try:
        store.threads.update_atomic(thread_id, update)
        return True
    except Exception:  # noqa: BLE001 - 不用附带记账故障翻转业务回执。
        logging.getLogger(__name__).warning("CONVERSATION_METHOD_WRITE_UNAVAILABLE")
        return False


# LLM: 原 skill_search 仅在有效正文返回前调用；同身份合并、入口不挤资料、LRU 淘汰，不改变原 pin 或读取权限。
# 函数用途: 为成功 get 记一笔，冻结首次使用时间供目录缓存，最近使用时间只用于淘汰和带回排序。
def record_method_read(agent: object, entry: object, resource_path: str = "") -> None:
    try:
        thread_id = method_thread_id(agent)
        if not thread_id:
            return
        now = time.time()

        # LLM: 在锁内合并，避免并行 skill_search 覆盖彼此条目；不更新摘要或线程 fingerprint。
        # 函数用途: 更新该方法的读取事实，再淘汰最近使用最早的一条。
        def update(thread):
            rows = list(methods_from(thread.conversation_methods))
            old = next((row for row in rows if row["stable_id"] == entry.stable_id), None)
            row = _read_record(entry, old, (now, thread.compact_generation), resource_path)
            kept = [item for item in rows if item["stable_id"] != entry.stable_id]
            return replace(thread, conversation_methods=methods_from([*kept, row]))

        _update(getattr(agent, "conversation_store", None), thread_id, update)
    except Exception:  # noqa: BLE001 - 成功 get 保持成功，记账失败只有固定码。
        logging.getLogger(__name__).warning("CONVERSATION_METHOD_RECORD_UNAVAILABLE")


# LLM: record_id 区分 remove 后同键重建；首次次序永不因重读刷新，carried_generation 只在带回成功后推进。
# 函数用途: 生成本次读取的条目；新方法以读时代次起步，不在尚未再压缩时重复注入。
def _read_record(entry, old: dict | None, observation: tuple, path: str) -> dict:
    now, generation = observation
    package_id = getattr(entry, "package_id", "")
    row = {**(old or {}), "kind": "capability_package" if package_id else "skill", "stable_id": entry.stable_id,
           "record_id": old["record_id"] if old else uuid4().hex,
           "first_used_at": old["first_used_at"] if old else now, "last_used_at": now,
           "read_generation": generation, "carried_generation": old["carried_generation"] if old else generation}
    row.pop("carried_without_read", None)
    if package_id:
        paths = list(row.get("resource_paths", ()))
        if path and path != entry.entry_document:
            paths = [item for item in paths if item != path] + [path]
        row.update(package_id=package_id, version=entry.version, content_sha256=entry.content_sha256,
                   activation_id=entry.activation_id, resource_paths=paths[-PACKAGE_METHOD_RESOURCE_LIMIT_COUNT:])
    return row


# LLM: 目录只消费逐 run 冻结的结构化名单；无名单返回空，不在构建提示时重读线程。
# 函数用途: 给提示接缝提供本 run 在用方法的稳定显示身份。
def prompt_method_ids(agent: object) -> tuple[str, ...]:
    if not method_thread_id(agent):
        return ()
    rows = getattr(getattr(agent, "_current_run_params", None), "conversation_methods", ()) or ()
    return tuple(row["stable_id"] for row in sorted(rows, key=lambda row: row["first_used_at"]))


# LLM: current_prompt_scope 在 Skill 快照就绪后调用一次；只为有资格的主会话参数冻结，空线程/控制面不写通用 scope 占位对象。
#   缓存属于本 run 参数，不挂全局线程或共享 Router；联测 method_directory 与 prompt_scope_failure 的嵌套/并发清理。
# 函数用途: 冻结本 run 的在用名单；中途读取仅改线程账本，无会话时保持原 prompt scope 状态。
def freeze_conversation_methods(agent: object) -> None:
    params = getattr(agent, "_current_run_params", None)
    if params is None or getattr(params, "conversation_methods", None) is not None:
        return
    thread_id = method_thread_id(agent)
    if not thread_id:
        return
    rows = conversation_methods(getattr(agent, "conversation_store", None), thread_id)
    params.conversation_methods = rows


# LLM: 仅给当前授权卡片添加展示元数据，身份匹配不到不补造；同类在用按冻结顺序，时间不出现在提示中。
# 函数用途: 把在用名卡排在前面并标注，required 的最小显示仍复用 Router 原逻辑。
def using_method_cards(cards: list, method_ids: tuple[str, ...]) -> list:
    if not method_ids:
        return cards
    order = {stable_id: index for index, stable_id in enumerate(method_ids)}
    marked = [replace(card, metadata={**card.metadata, "conversation_in_use": True})
              if card.metadata.get("stable_id") in order else card for card in cards]
    return sorted(marked, key=lambda card: order.get(card.metadata.get("stable_id"), len(order)))


# LLM: 名称来自宿主账本的 package_id 或 Skill stable_id 的名称段，不扫描目录、不拼读取路径。
# 函数用途: 为命令显示和精确移除取得方法名称，停用后也能按原身份移除。
def _method_name(row: dict) -> str:
    return row["package_id"] if row["kind"] == "capability_package" else row["stable_id"].partition(":")[2] or row["stable_id"]


# LLM: Gateway 已裁决 owner 与线程；只投影隐藏登记，不加载正文或修改方法安装状态。
# 函数用途: 列出当前会话的包和 Skill，包附已读资料数。
def render_conversation_methods(store: object, thread_id: str) -> str:
    rows = sorted(conversation_methods(store, thread_id), key=lambda row: row["first_used_at"])
    if not rows:
        return "本会话没有在用的方法。"
    lines = ["本会话在用的方法："]
    for row in rows:
        label = f"能力包，资料 {len(row['resource_paths'])} 份" if row["kind"] == "capability_package" else "Skill"
        lines.append(f"- {_method_name(row)}（{label}；{row['stable_id']}）")
    return "\n".join(lines)


# LLM: 在原线程锁内精确匹配名称或 stable_id；重名拒绝，避免移除多个登记；不动 pins、授权和包启用。
# 函数用途: 去掉本会话一个方法登记，返回是否成功；以后成功 get 可重新登记。
def remove_conversation_method(store: object, thread_id: str, name: str) -> bool:
    removed = []

    # LLM: 读取与删除同一锁内完成，不把命令前快照覆盖并发成功 get。
    # 函数用途: 只删除唯一命中的登记，其它线程字段和在用项保持不变。
    def update(thread):
        rows = methods_from(thread.conversation_methods)
        matched = [row for row in rows if name in {_method_name(row), row["stable_id"]}]
        if len(matched) != 1:
            return thread
        removed.append(matched[0]["stable_id"])
        return replace(thread, conversation_methods=tuple(row for row in rows if row["stable_id"] != removed[0]))

    return _update(store, thread_id, update) and bool(removed)


# LLM: 业务首请求与中途压缩提交后的恢复接缝；正文仍是参考，不执行资源、不增加调用或扩权。
#   budget_cap 只由中途压缩挂点传入（距再次触发压缩的余量），只能收紧配置预算；为 0 时本次不带、不消费代次。
#   速查无需Skill登记，先占同一headroom；普通速查故障独立诊断，不跳过原方法，取消仍原样传播。
# 函数用途: 压缩后把参数速查和方法参考追加到尾部IR，中途压缩的总余量不被两项重复使用。
def prepare_conversation_method_carry(agent: object, params: object, *, budget_cap: int | None = None) -> None:
    spent = 0
    try:
        spent = _prepare_discovered_tool_carry(agent, params, budget_cap)
    except (InterruptedError, ToolCancelled, CancelledError):
        raise
    except Exception:  # noqa: BLE001 - 附带参数速查不能阻断原方法恢复。
        logging.getLogger(__name__).warning("DISCOVERED_TOOL_MICRO_SCHEMA_CARRY_UNAVAILABLE")
    try:
        remaining = None if budget_cap is None else max(0, budget_cap - spent)
        _prepare_method_carry(agent, params, remaining)
    except (InterruptedError, ToolCancelled, CancelledError):
        raise
    except Exception:  # noqa: BLE001 - 增强失败只有固定码，不泄漏路径或异常正文。
        logging.getLogger(__name__).warning("CONVERSATION_METHOD_CARRY_UNAVAILABLE")


# LLM: 线程名经method_thread_id校验conversation_method_carry_enabled与非subagent上下文，schema只取当前授权snapshot；
#   原IR按source去重，不新增第二持久标记；默认折叠固定开启，仅Compact后追加；更窄allowed_tools、取消/headroom保持。
# 函数用途: 将最近已发现工具的参数速查放到压缩后的上下文尾部，返回真正新增的预算占用。
def _prepare_discovered_tool_carry(agent: object, params: object, budget_cap: int | None) -> int:
    from ..agent_core.tool_ir_history import record_runtime_facts_turn_ir
    from ..conversation.tool_discovery import build_discovered_tool_micro_schemas
    from ..tooling.tool_search_state import ordered_tool_names

    snapshot = getattr(params, "tool_runtime_snapshot", None)
    if (snapshot is None
            or getattr(params, "context_scope", "") in {"isolated", "control_plane"}
            or getattr(agent, "_current_run_params", params) is not params):
        return 0
    thread_id = method_thread_id(agent, params)
    store = getattr(agent, "conversation_store", None)
    thread = store.threads.load(thread_id) if store is not None and thread_id else None
    if thread is None or thread.compact_generation <= 0:
        return 0
    metadata = getattr(thread, "metadata", {}) or {}
    names = ordered_tool_names([*ordered_tool_names(metadata.get("discovered_tool_history", ())),
                                *ordered_tool_names(getattr(thread, "loaded_tool_names", ()))])
    allowed = getattr(params, "allowed_tools", None)
    names = tuple(name for name in names if allowed is None or name in allowed)
    schemas = build_discovered_tool_micro_schemas(snapshot, list(reversed(names)))
    allowance = 1600 if budget_cap is None else min(1600, max(0, budget_cap))
    selected, text, cost = [], "", 0
    for schema in schemas:
        candidate = _discovered_tool_reference_text(thread.compact_generation, [schema, *selected])
        size = estimate_tokens("\n\n" + candidate)
        if size <= allowance:
            selected, text, cost = [schema, *selected], candidate, size
    if not selected:
        return 0
    token = getattr(params, "cancellation_token", None)
    if token is not None:
        token.raise_if_cancelled()
    return cost if record_runtime_facts_turn_ir(params, text, source="discovered_tool_micro_schemas") else 0


# LLM: 仅序列化宿主选出的微schema及Compact代次，不解析正文或改变原生定义；完整行用于预算和IR去重。
# 函数用途: 生成稳定的工具参数速查块，供预算装箱和实际尾部投递共用。
def _discovered_tool_reference_text(generation: int, schemas: list) -> str:
    return "[本会话已解锁工具参数速查]\n仅作参数摘要，以完整原生Schema为准，不改变权限。\n" + json.dumps(
        {"compact_generation": generation, "tools": schemas}, ensure_ascii=False, separators=(",", ":"))


# LLM: 引用原取消、运行 scope 与 ManagedOperationStore；不创建任务，不把会话号冒充执行号。
# 类用途: 为压缩带回的读前、读后和投递前提供轻量当前执行权检查。
@dataclass(frozen=True)
class MethodCarryAuthority:
    agent: object
    params: object
    thread_id: str
    execution: object = field(init=False)

    # LLM: 冻结原执行范围而不是持久会话工作区；后续 params 变更不能冒充旧 attempt。
    # 函数用途: 保存准备开始时的运行身份，不新增任何持久状态。
    def __post_init__(self) -> None:
        from ..agent_core.tool_loop.recovery import runtime_run_scope
        object.__setattr__(self, "execution", runtime_run_scope(self.agent, self.params))

    # LLM: 取消传播；当前参数、原执行链与线程都要匹配，缺真实 operation authority 不能自动读取。
    # 函数用途: 在读取和发布边界拒绝已停止、换轮或串会话的旧准备结果。
    def check(self) -> None:
        from ..agent_core.tool_loop.recovery import runtime_run_scope
        from ..runtime_db.managed_operation_store import (
            AuthorityContextMissing,
            ToolOperationAuthorityRequest,
        )
        from ..runtime_db.operation_store_selector import select_operation_store

        self.params.cancellation_token.raise_if_cancelled()
        current = getattr(self.agent, "_current_run_params", None)
        fields = ("task_id", "run_id", "attempt_id", "request_id")
        attrs = getattr(current, "task_attributes", None) or {}
        if (runtime_context.current_subagent_run_id(self.agent) or attrs.get("conversation_thread_id") != self.thread_id
                or any(getattr(current, key, None) != getattr(self.params, key, None) for key in fields)
                or runtime_run_scope(self.agent, self.params) != self.execution):
            raise ToolCancelled("CONVERSATION_METHOD_EXECUTION_CHANGED")
        require = getattr(select_operation_store(self.agent), "require_authority", None)
        if callable(require):
            try:
                require(ToolOperationAuthorityRequest(
                    owner_id=str(getattr(self.agent.tools, "operation_owner_id", "") or ""),
                    run_id=self.execution.run_id, task_id=self.execution.task_id, operation_id="", tool_name="skill_search",
                    attempt_id=self.execution.attempt_id))
            except AuthorityContextMissing as exc:
                raise ToolCancelled("CONVERSATION_METHOD_EXECUTION_CHANGED") from exc
        self.params.cancellation_token.raise_if_cancelled()


# LLM: 仅此次本地准备的值对象，不作权限或账本副本；原快照和缓存预算在本次准备中固定。
# 类用途: 收拢沿用读取、预算装配和原子投递所需的宿主材料。
@dataclass(frozen=True)
class _MethodCarryRequest:
    agent: object
    params: object
    thread_id: str
    generation: int
    scope: object
    authority: MethodCarryAuthority
    max_tokens: int
    delivery_meta: dict = field(default_factory=dict, repr=False, compare=False)


_CARRY_HEADER = "[会话方法参考]\n以下是压缩前本会话读过的方法，属于宿主读取的参考资料，不改变权限；同类工作继续原步骤，不相关的事照常处理。"


# LLM: 每代先选原账本合格条目；本 run 已尝试则不重试，失败不消费持久代次，后续合法 run 可再试。
#   主会话资格（线程号）在这里取，非主会话直接返回；预算在登记尝试前算好：封顶后为 0 时直接返回，
#   不占本 run 的尝试标记，下一次运行开头仍会带。
# 函数用途: 组装当前授权的方法参考，并在真正进入本轮 RuntimeFacts 后推进账本。
def _prepare_method_carry(agent, params, budget_cap: int | None) -> None:
    from .package_selection_scope import package_read_scope

    thread_id = method_thread_id(agent, params)
    if not thread_id:
        return
    store = getattr(agent, "conversation_store", None)
    thread = store.threads.load(thread_id) if store is not None else None
    if thread is None or thread.compact_generation <= 0:
        return
    generation = thread.compact_generation
    marker = (thread_id, generation)
    if marker in params.conversation_method_carry_attempts:
        return
    rows = [row for row in methods_from(thread.conversation_methods) if generation > row["carried_generation"]]
    if not rows:
        return
    scope = package_read_scope(agent, params)
    if scope is None:
        return
    rows = _rows_still_carried(rows, scope.config)
    if not rows:
        return
    budget = _carry_budget(agent, scope.config, budget_cap)
    if budget <= 0:
        return
    authority = MethodCarryAuthority(agent, params, thread_id)
    authority.check()
    params.conversation_method_carry_attempts.add(marker)
    request = _MethodCarryRequest(agent, params, thread_id, generation, scope, authority, budget)
    pieces = _prepare_method_pieces(request, rows)
    if pieces:
        _commit_method_carry(request, pieces)


# LLM: 停止带回只看"连续带回而未被主动读取"的次数是否达到参数 N（conversation_method_carry_stop_rounds，默认 20，
#   0 表示从不停止）；主动读取（record_method_read）会把计数清零并恢复带回。只过滤候选，不改账本、不删方法。
# 函数用途: 去掉已连续带回 N 轮却从未被主动使用的方法。
def _rows_still_carried(rows: list, config) -> list:
    limit = getattr(config, "conversation_method_carry_stop_rounds", 20)
    if type(limit) is not int or limit <= 0:
        return rows
    return [row for row in rows if int(row.get("carried_without_read") or 0) < limit]


# LLM: 数字零按能力路由约定不设独立配额，但仍受真实模型窗口限制；不刷新 agent 的预算缓存。
#   cap 来自中途压缩挂点，只能把结果变小（配置为 0 时尤其重要：不能拿整个窗口去填刚压缩完的上下文）。
# 函数用途: 取得同包入口预算的缓存上限，为零时复用原上下文窗口边界，再按调用方给的余量封顶。
def _carry_budget(agent, config, cap: int | None = None) -> int:
    from ..agent_core.model.context_window import resolve_model_context_window_tokens
    budget = max(0, int(config.capability_bundle_max_tokens)) or resolve_model_context_window_tokens(agent)
    return budget if cap is None else min(budget, max(0, cap))


# LLM: 先按原次序给当前可见方法留完整引用底线，再把多余预算依次给正文；分项向上取整保守覆盖头和分隔。
# 函数用途: 防止首个长正文挤掉后续方法；至少引用也放不下的条目不消费代次。
def _prepare_method_pieces(request: _MethodCarryRequest, rows: list) -> list:
    references = _minimum_method_references(request, rows)
    spare = max(0, request.max_tokens - estimate_tokens(_CARRY_HEADER)
                - sum(estimate_tokens("\n\n" + text) for _row, text in references))
    pieces = []
    for row, reference in references:
        remaining = estimate_tokens("\n\n" + reference) + spare - estimate_tokens("\n\n")
        text = _prepare_method_piece(request, (row, reference), remaining)
        spare = max(0, spare + estimate_tokens("\n\n" + reference) - estimate_tokens("\n\n" + text))
        pieces.append((row, text))
    return pieces


# LLM: 不读取正文或消费代次；只保留当前授权快照可生成参数且预算够底线的方法，跳过项不挤掉后续较短引用。
# 函数用途: 先包后 skill、同类最近优先，算出至少能带回的完整引用清单。
def _minimum_method_references(request: _MethodCarryRequest, rows: list) -> list:
    ordered = sorted(rows, key=lambda row: (row["kind"] != "capability_package", -row["last_used_at"]))
    remaining = max(0, request.max_tokens - estimate_tokens(_CARRY_HEADER))
    references = []
    for row in ordered:
        text = _method_reference_line(request, row)
        cost = estimate_tokens("\n\n" + text)
        if text and cost <= remaining:
            references.append((row, text))
            remaining -= cost
    return references


# LLM: method 为同一条目与其最小引用的只读输入对；remaining 不含分隔，后续引用已预留，读中断原样传播。
# 函数用途: 将当前方法的余量交给正文，正文失败或超预算时保留完整引用及放得下的资料清单。
def _prepare_method_piece(request: _MethodCarryRequest, method: tuple[dict, str], remaining: int) -> str:
    row, reference = method
    meta = getattr(request, "delivery_meta", None)
    key = (str(row.get("kind") or ""), str(row.get("stable_id") or ""))
    if remaining <= estimate_tokens(reference):
        if isinstance(meta, dict):
            meta[key] = {"body_chars": 0}
        return reference
    loader = _prepare_package_method if row["kind"] == "capability_package" else _prepare_skill_method
    text = loader(request, row, remaining)
    if text and estimate_tokens(text) <= remaining:
        return text
    if isinstance(meta, dict):
        meta[key] = {"body_chars": 0}
    return _prepare_method_reference(request, row, remaining) or reference


# LLM: 引用只能来自当前受限快照；不读正文、不改 pin、不恢复已停用身份，完整参数复用原包协议。
# 函数用途: 为已登记方法取得可直接交给 skill_search 的重读参数，当前不可见时为空。
def _method_read_parameters(request: _MethodCarryRequest, row: dict) -> dict:
    from .package_snapshot import package_read_parameters

    if row["kind"] == "capability_package":
        package = request.scope.skills.resolve_package(row["package_id"])
        return package_read_parameters(package.to_ref()) if package is not None else {}
    entry = request.scope.skills.resolve(row["stable_id"])
    return {"action": "get", "skill_id": entry.stable_id} if entry is not None else {}


# LLM: 仅当前授权快照生成完整 get 参数；本行无正文也无资料清单，作为所有方法共用的预算底线。
# 函数用途: 正文缺席时说明本会话曾用过这个方法，以及如何重新读取。
def _method_reference_line(request: _MethodCarryRequest, row: dict) -> str:
    arguments = _method_read_parameters(request, row)
    if not arguments:
        return ""
    return "本会话用过的方法，正文这次没带回；需要时用 skill_search 重读：" + json.dumps(
        arguments, ensure_ascii=False, separators=(",", ":"))


# LLM: 引用沿同一总预算和 RuntimeFacts 提交门，不代表读成功或授权；包资料仅在整份完整清单放得下时追加。
# 函数用途: 正文这次没带回时留一行中文和完整重读参数，预算更宽时保留当前版本的资料清单。
def _prepare_method_reference(request: _MethodCarryRequest, row: dict, remaining: int) -> str:
    text = _method_reference_line(request, row)
    if not text:
        return ""
    if estimate_tokens(text) > remaining:
        return ""
    if row["kind"] == "capability_package":
        package = request.scope.skills.resolve_package(row["package_id"])
        resources = _package_method_resources(package, row)
        if resources and estimate_tokens(text + "\n\n" + resources) <= remaining:
            text += "\n\n" + resources
    return text


# LLM: 资料清单（她读到哪里）只能靠这里带回，入口正文可分页重读；所以清单只占不超过一半余量时先预留，
#   长入口截短后按分页续读；清单更大或预算很紧时入口优先，不让短入口被挤掉。reader/policy/pins 保持。
#   这里只准备包入口，禁用入口阶段计数，最终由 IR 提交门记录，避免提交失败和同一带回重复计数。
# 函数用途: 带回包入口和压缩前读过的资料清单，不加载资料正文或执行脚本。
def _prepare_package_method(request: _MethodCarryRequest, row: dict, remaining: int) -> str:
    from .package_selection_context import prepare_package_entry_context

    package = request.scope.skills.resolve_package(row["package_id"])
    if package is None:
        return ""
    resources = _package_method_resources(package, row)
    reserve = estimate_tokens("\n\n" + resources) if resources else 0
    entry = prepare_package_entry_context(
        request.agent, request.params, request.scope, [package.to_ref()], authority=request.authority,
        claim_id=f"carry:{request.thread_id}:{request.generation}",
        max_tokens=remaining - reserve if reserve <= remaining - reserve else remaining, track_usage=False)
    if not entry.text:
        logging.getLogger(__name__).warning("CONVERSATION_METHOD_ENTRY_UNAVAILABLE")
        return ""
    delivered_chars = sum(int(item.get("delivered_chars") or 0) for item in entry.entry_status)
    meta = getattr(request, "delivery_meta", None)
    if isinstance(meta, dict):
        meta[("capability_package", str(row.get("stable_id") or ""))] = {"body_chars": delivered_chars}
    if resources and estimate_tokens(entry.text + "\n\n" + resources) <= remaining:
        return entry.text + "\n\n" + resources
    return entry.text


# LLM: 仅当前清单中存在的路径提供完整重读参数，入口不算资料；空清单不占预算，不去掉 expected pin。
# 函数用途: 把压缩前读过的包内资料投影成路径与 next_read 清单，没有有效路径时为空。
def _package_method_resources(package, row: dict) -> str:
    from .package_snapshot import package_read_parameters
    paths = [path for path in row.get("resource_paths", ()) if path != package.entry_document and package.resolve(path) is not None]
    references = [{"resource_path": path, "next_read": {**package_read_parameters(package.to_ref()), "resource_path": path}}
                  for path in paths]
    return "压缩前读过的包内资料：\n" + json.dumps(references, ensure_ascii=False, separators=(",", ":")) if references else ""


# LLM: 普通 skill 仍经原工具 ActionPolicy，只读当前快照并截正文；取消原样传播，普通失败仅固定码，不泄漏异常正文。
# 函数用途: 带回普通 skill 正文开头并保留完整身份，读中断不降为引用、不消费代次。
def _prepare_skill_method(request: _MethodCarryRequest, row: dict, remaining: int) -> str:
    from .package_selection_authority import package_entry_policy

    entry = request.scope.skills.resolve(row["stable_id"])
    if entry is None or remaining <= 0:
        return ""
    request.authority.check()
    decision = package_entry_policy(request.agent, request.params, request.scope.tools,
                                    {"action": "get", "skill_id": entry.stable_id},
                                    claim_id=f"carry:{request.thread_id}:{request.generation}")
    if not decision.allowed or decision.resolved_effect != "read_only":
        return ""
    try:
        body = request.scope.skills.read_body(entry.stable_id)
    except (InterruptedError, ToolCancelled, CancelledError):
        raise
    except Exception:  # noqa: BLE001 - 普通读失败降为引用；中断不能被当成读取失败吞掉。
        logging.getLogger(__name__).warning("CONVERSATION_METHOD_SKILL_UNAVAILABLE")
        return ""
    request.authority.check()
    prefix = f"Skill 参考（skill_id: {entry.stable_id}）\n"
    # 截断状态属于宿主包装，不混入Skill正文；两种布尔长度不同，切换状态后重新按同一余量裁剪。
    status = {"complete": True, "truncated": False, "next_read": {"action": "get", "skill_id": entry.stable_id}}
    result = fit_skill_prefix_result(prefix + json.dumps(status, ensure_ascii=False, separators=(",", ":")) + "\n", body, remaining)
    if result.truncated:
        status.update(complete=False, truncated=True)
        result = fit_skill_prefix_result(prefix + json.dumps(status, ensure_ascii=False, separators=(",", ":")) + "\n", body, remaining)
    if result.included_chars <= 0 or not result.text:
        return ""
    meta = getattr(request, "delivery_meta", None)
    if isinstance(meta, dict):
        meta[(str(row.get("kind") or "skill"), str(row.get("stable_id") or ""))] = {
            "body_chars": int(result.included_chars),
        }
    return result.text


# LLM: 此值仅描述实际正文前缀，不把有身份或重读参数误当完整正文；旧字符串接口继续投影text。
# 类用途: 暴露正文是否完整及准确字符覆盖，空输入和零余量也有明确边界。
@dataclass(frozen=True)
class SkillPrefixResult:
    text: str
    included_chars: int
    total_chars: int
    complete: bool
    truncated: bool


# LLM: 估算包含调用方完整包装；二分只截Unicode正文，不能截身份、状态或next_read参数。
# 函数用途: 在剩余预算内生成正文前缀及结构化complete/truncated，不更改原估算口径。
def fit_skill_prefix_result(prefix: str, body: str, allowance: int) -> SkillPrefixResult:
    low, high, result, included = 1, len(body), "", 0
    while low <= high:
        size = (low + high) // 2
        text = prefix + body[:size]
        if estimate_tokens(text) <= allowance:
            result, included, low = text, size, size + 1
        else:
            high = size - 1
    complete = included == len(body)
    return SkillPrefixResult(result, included, len(body), complete, not complete)


# LLM: 文本只来自宿主准备的片段；排序已在读取前确定，不显示时间或解析正文决定状态。
# 函数用途: 为预算和 RuntimeFacts 共用同一完整方法参考文本。
def _carry_text(pieces: list) -> str:
    return _CARRY_HEADER + "".join("\n\n" + text for _row, text in pieces)


# LLM: 线程锁内复核同代、同登记实例，再投递 IR 和推进代次；并发 remove 不复活、晚到提交不降代。
#   多个准备可读到相同候选，但同方法同代的实际 IR 投递在原线程锁内去重，不另建持久领取表。
#   使用计数只在IR明确返回True且线程更新返回后记录，线程JSON锁内不嵌套owner使用台账锁。
# 函数用途: 只为真正进入本轮 RuntimeFacts 的条目更新已带回代次，投递失败不消费资格。
def _commit_method_carry(request: _MethodCarryRequest, pieces: list) -> None:
    from ..agent_core.tool_ir_history import record_runtime_facts_turn_ir

    delivered_for_usage = []

    # LLM: 仅本地内存投递和待记账条目收集在锁内；不在此锁内读取包/pin或写使用台账。
    # 函数用途: 排除已经带回或删除重建的条目后，提交参考资料和对应代次。
    def update(thread):
        request.authority.check()
        if thread.compact_generation != request.generation:
            return thread
        latest = methods_from(thread.conversation_methods)
        eligible = {(row["stable_id"], row["record_id"]) for row in latest if request.generation > row["carried_generation"]}
        selected = [(row, text) for row, text in pieces if (row["stable_id"], row["record_id"]) in eligible]
        if not selected or record_runtime_facts_turn_ir(request.params, _carry_text(selected), source="conversation_method_carry") is not True:
            return thread
        delivered_for_usage.extend(selected)
        delivered = {row["stable_id"] for row, _text in selected}
        rows = tuple(dict(row, carried_generation=max(row["carried_generation"], request.generation),
                          carried_without_read=int(row.get("carried_without_read") or 0) + 1)
                     if row["stable_id"] in delivered else row for row in latest)
        return replace(thread, conversation_methods=rows)

    request.agent.conversation_store.threads.update_atomic(request.thread_id, update)
    if delivered_for_usage:
        _record_carried_usage(request, delivered_for_usage)


# LLM: 仅在IR明确提交成功后记账；沿用行的stable_id/kind保持原身份，不把包沿用身份改成另一种编号。
# 函数用途: 为已进入本轮上下文的每个方法记录一笔并关联原请求和线程。
def _record_carried_usage(request: _MethodCarryRequest, selected: list) -> None:
    delivery_meta = getattr(request, "delivery_meta", None) or {}
    for row, text in selected:
        key = (str(row.get("kind") or ""), str(row.get("stable_id") or ""))
        meta = delivery_meta.get(key)
        if isinstance(meta, dict):
            body_chars = int(meta.get("body_chars") or 0)
        elif str(text).startswith("本会话用过的方法"):
            body_chars = 0
        else:
            body_chars = len(text)
        # 仅当正文实际注入时才记录真实使用，纯引用兜底不记真实使用或精确回执。
        if body_chars <= 0:
            continue
        extra: dict[str, object] = {}
        if row["kind"] != "capability_package":
            entry = request.scope.skills.resolve(row["stable_id"])
            if entry is not None:
                extra = learning_usage_binding(request.agent, entry)
        record_skill_usage_event(
            request.agent,
            event="host_injected",
            kind=row["kind"],
            skill_id=row["stable_id"],
            source="conversation_method_carry",
            chars=len(text),
            body_chars=body_chars,
            thread_id=request.thread_id,
            request_id=getattr(request.params, "request_id", ""),
            task_id=getattr(request.params, "task_id", ""),
            **extra,
        )

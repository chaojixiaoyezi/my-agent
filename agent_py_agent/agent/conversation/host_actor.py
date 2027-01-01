# LLM: 通道身份只来自宿主专有参数、canonical子代理祖先或不可变execution_origin；本机None须同owner/准确谱系证明，模型attrs不授身份。
# 模块用途: 为监控、审批和子孙继承统一解析原发起人，不新增执行权、外发或身份账本。
from __future__ import annotations

from dataclasses import asdict, dataclass

from ..runtime_errors import DataCorruptionError
from .channels import supports_transcript_delivery
from .execution_threads import EXECUTION_ORIGIN_KEY, IM_TASK_EXECUTION_KEY, execution_origin_thread

_FIELDS = frozenset({"owner_id", "source_thread_id", "entry_request_id", "channel", "conversation_id", "actor_id"})
_MESSAGES = {
    "SCHEDULER_MEMBERSHIP_UNAVAILABLE": "创建者成员状态待核验：群成员权限、网络或完整分页不可用，未授权代为清理。",
    "SCHEDULER_CURRENT_MEMBER_REQUIRED": "当前操作者不在原群，已拒绝代为清理。",
    "SCHEDULER_CREATOR_STILL_MEMBER": "创建者仍在原群，只有原创建者可管理该监控。",
    "CHANNEL_ACTOR_IDENTITY_REQUIRED": "当前执行缺少可信发起人身份，请从原会话重新发起。",
    "CHANNEL_ACTOR_IDENTITY_INVALID": "原发起人身份记录不可读或已损坏，已拒绝猜测身份。",
    "CHANNEL_ACTOR_IDENTITY_CONFLICT": "当前发起人与原任务冻结身份冲突，已拒绝操作。",
    "CHANNEL_ACTOR_SCOPE_MISMATCH": "发起人身份与当前用户或会话归属不一致，已拒绝操作。",
}


# LLM: 异常正文固定，不能携带账本路径、任务正文或凭据；调用方按准确 error_code 返回失败，不继续副作用。
# 类用途: 区分身份缺失、坏记录、冲突与越界，便于用户和无正文审计定位。
class HostActorError(ValueError):
    # LLM: code 由宿主有限合同提供，异常不保存输入载荷。
    # 函数用途: 构造稳定身份拒绝码与安全说明。
    def __init__(self, code: str):
        self.error_code = code
        super().__init__(_MESSAGES[code])


# LLM: 对象只由入口 scope 或原记录构造；owner/thread/request 是出处，不含模型可写属性，传递不授予工具权限。
# 类用途: 保存一次宿主受理的不可变通道发起人及准确来源。
@dataclass(frozen=True)
class HostChannelActor:
    owner_id: str
    source_thread_id: str
    entry_request_id: str
    channel: str
    conversation_id: str
    actor_id: str

    # LLM: 即使宿主直接构造也必须满足准确字段合同，空值不能被当作本地或管理员。
    # 函数用途: 校验冻结对象，拒绝类型错误和缺失出处。
    def __post_init__(self) -> None:
        value = asdict(self)
        if (any(not isinstance(item, str) or item != item.strip() for item in value.values())
                or any(not value[key] for key in _FIELDS - {"conversation_id"})):
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")

    # LLM: 仅用于原子代理记录的专有字段；不放入 attributes 或模型工具参数。
    # 函数用途: 将宿主身份保存为原账本可恢复的结构。
    def to_record(self) -> dict[str, str]:
        return asdict(self)

    # LLM: 持久记录必须准确六字段；未知形状不从 legacy attrs 或最新绑定修补。
    # 函数用途: 校验并恢复原记录里的宿主身份。
    @classmethod
    def from_record(cls, value: object) -> HostChannelActor:
        if (not isinstance(value, dict) or set(value) != _FIELDS
                or any(not isinstance(item, str) or item != item.strip() for item in value.values())
                or any(not value[key] for key in _FIELDS - {"conversation_id"})):
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
        return cls(**value)

    # LLM: execution_origin 仍使用原三字段协议，此投影只丢出处、不改变身份或写状态。
    # 函数用途: 为原调度执行线程提供冻结通道绑定。
    def binding(self) -> dict[str, str]:
        return {key: getattr(self, key) for key in ("channel", "conversation_id", "actor_id")}


# LLM: 只认宿主为本次运行冻结的发起人，不读模型参数、不核对会话；子代理和定时运行带的是原请求人。
# 函数用途: 取得这次请求是谁提出的；本机终端和没有发起人的运行为 None。
def requesting_actor(agent) -> HostChannelActor | None:
    run = getattr(agent, "_current_run_params", None)  # absent: nothing is running on this thread, so nobody is asking
    return run.host_channel_actor if run is not None else None


# LLM: scope 是 Gateway 已验证的入口对象，不消费请求额外字段；本地通道不创建 IM 身份。
# 函数用途: 在进入模型前冻结准确 owner/thread/request 与发起人。
def actor_from_scope(agent, scope, thread_id: str, request_id: str) -> HostChannelActor | None:
    if scope is None or supports_transcript_delivery(scope.channel):
        return None
    value = HostChannelActor.from_record({"owner_id": agent.home_paths.owner_id,
        "source_thread_id": thread_id, "entry_request_id": request_id,
        "channel": scope.channel, "conversation_id": scope.channel_conversation_id,
        "actor_id": scope.channel_user_id})
    return _validate_scope(agent, thread_id, value)


def validate_space_recall_actor(agent, snapshot, actor, request_id):
    """前台读取已选空间时重新核验原通道绑定，空间选择继续沿用受理时的版本。"""
    if actor is None:
        # 本地入口的会话与 owner 已在 Gateway 受理时核实，不从旧回合猜一个通道身份。
        return
    if not isinstance(actor, HostChannelActor):
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    if (actor.owner_id != snapshot.get("owner_id") or actor.actor_id != snapshot.get("actor_id")
            or actor.source_thread_id != snapshot.get("thread_id") or actor.entry_request_id != request_id):
        raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
    _validate_scope(agent, actor.source_thread_id, actor)


def checked_foreground_memory_scope(agent, params):
    """每次自动或显式项目记忆检索前核一次原绑定，不在逐条记录过滤时读线程。"""
    scope = getattr(params, "memory_recall_scope", None)
    snapshot = getattr(params, "host_session_space", None)
    if scope is not None and snapshot is not None:
        validate_space_recall_actor(agent, snapshot, params.host_channel_actor, params.request_id)
    return scope


def model_long_term_scope(agent, memory, *, frozen_only=False, purpose="explicit_recall"):
    """模型读取正式记忆前复核原发送者。未选空间时，管理列表仍可列出本人的旧记录。"""
    from ..memory_store.recall import runtime_long_term_scope
    from .business_contracts import BusinessExecutionContext

    current = getattr(agent, "_current_run_params", None)
    foreground = checked_foreground_memory_scope(agent, current)
    business = getattr(current, "business_context", None)
    if frozen_only and foreground is None and not isinstance(business, BusinessExecutionContext):
        return None
    attrs = getattr(current, "task_attributes", None)
    return runtime_long_term_scope(memory, task_id=str(getattr(current, "task_id", "") or ""),
                                   task_attributes=attrs if isinstance(attrs, dict) else {},
                                   business_context=business, memory_recall_scope=foreground, purpose=purpose)


# LLM: 原 ThreadStore 的 owner 和不可变来源是验证锚；读取错误统一拒绝，不打印原错误正文。
# 函数用途: 读取本次线程及其原聊天，避免跨用户引用或坏来源被当成本地身份。
def _origin(agent, thread_id: str):
    try:
        thread, error = agent.conversation_store.threads.load_report(thread_id)
        if error or thread is None:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
        owner = str(getattr(getattr(agent, "home_paths", None), "owner_id", "") or "")
        if owner and thread.owner_id and thread.owner_id != owner:
            raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
        source = execution_origin_thread(agent.conversation_store.threads.require, thread)
        return thread, source
    except HostActorError:
        raise
    except (DataCorruptionError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID") from exc


# LLM: 当前入口与原工作来源必须一致；immutable 来源已经固定 actor，只复核会话地址，不用最新绑定替换原人。
# 函数用途: 检查专有身份的 owner、线程、通道及冻结来源冲突。
def _validate_scope(agent, thread_id: str, actor: HostChannelActor) -> HostChannelActor:
    thread, source = _origin(agent, thread_id)
    if source.owner_id != actor.owner_id or source.thread_id != actor.source_thread_id:
        raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
    reference = thread.metadata.get(EXECUTION_ORIGIN_KEY)
    if reference is not None and reference["binding"] != actor.binding():
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
    group = getattr(getattr(agent, "home_paths", None), "owner_kind", "") == "group"
    if not any(row.channel == actor.channel and (group or reference is not None or row.channel_user_id == actor.actor_id) and (
            row.channel_conversation_id == actor.conversation_id if actor.conversation_id
            else row.channel_user_id == actor.actor_id) for row in source.channel_bindings):
        raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
    return actor


# LLM: 普通 RunParams 只认冻结对象；缺对象的外部来源先核对准确主根，本机无通道请求在晋升前保持 None，不从 attrs 造人。
# 函数用途: 为当前前台、后台和子代理返回同一准确发起人，本地无 IM 身份返回 None。
def resolve_host_actor(agent, thread_id: str) -> HostChannelActor | None:
    current = getattr(agent, "_current_run_params", None)
    actor = getattr(current, "host_channel_actor", None)
    if actor is not None:
        if not isinstance(actor, HostChannelActor):
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
        return _validate_current_actor_root(agent, current, thread_id, _validate_scope(agent, thread_id, actor))
    _thread, source = _origin(agent, thread_id)
    external = (getattr(getattr(agent, "home_paths", None), "owner_kind", "") == "group"
                or any(not supports_transcript_delivery(row.channel) for row in source.channel_bindings))
    if not external:
        return None
    root_id = str(getattr(current, "task_id", "") or "")
    if root_id:
        actor = background_host_actor(agent, thread_id, root_id)
        if actor is not None:
            return actor
    raise HostActorError("CHANNEL_ACTOR_IDENTITY_REQUIRED")


# LLM: 已存在的准确 TaskLink 是当前逻辑根，不是可由新群成员改写的聊天投影；同本人新入口只换 request，不换原根身份。
# 函数用途: 在所有敏感入口统一拒绝当前 actor 与原根冲突，新请求尚无根时保留宿主已认证身份。
def _validate_current_actor_root(agent, current, thread_id, actor):
    root_id = str(getattr(current, "task_id", "") or "")
    if not root_id:
        return actor
    link, error = agent.conversation_store.tasks.load_report(root_id)
    if error:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    if link is None:
        return actor
    original = background_host_actor(agent, thread_id, root_id)
    if original is None:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_REQUIRED")
    if (original.owner_id != actor.owner_id or original.source_thread_id != actor.source_thread_id
            or original.binding() != actor.binding()):
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
    return actor


# LLM: attributes 是模型可写数据，不得携带认证别名；只删除身份键，其它业务属性原样保留。
# 函数用途: 清除子孙工具参数里的伪造发起人，不把旧同名字段升级成权限事实。
def clear_actor_attributes(attributes: dict) -> None:
    for key in ("host_channel_actor", "channel", "channel_user_id", "user_id"):
        attributes.pop(key, None)


# LLM: 创建流程只读取父当前准确线程，子参数不能替换它；本地父 None 不产生外部 actor。
# 函数用途: 给新建子任务的专有字段准备宿主身份，旧不明来源明确拒绝。
def current_actor_for_child(agent) -> HostChannelActor | None:
    if agent is None:
        return None
    current = getattr(agent, "_current_run_params", None)
    attrs = getattr(current, "task_attributes", None) or {}
    thread_id = str(attrs.get("conversation_thread_id") or "")
    if not thread_id:
        if getattr(current, "host_channel_actor", None) is not None:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_REQUIRED")
        return None
    actor = resolve_host_actor(agent, thread_id)
    root_id = str(getattr(current, "task_id", "") or attrs.get("conversation_task_id") or "")
    if actor is not None and root_id:
        link, error = agent.conversation_store.tasks.load_report(root_id)
        if error:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
        if link is not None:
            original = background_host_actor(agent, link.thread_id, root_id)
            if original is None or original.owner_id != actor.owner_id or original.binding() != actor.binding():
                raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
            return _validate_scope(agent, thread_id, original)
    return actor


# LLM: 专有字段属于canonical task；SubAgentTask原根沿原parent链核owner/root，主根仍读TaskLink/SessionTask，旧attrs不恢复身份。
# 函数用途: 恢复子孙原发起人；结构化本机谱系允许无IM身份，不创建第二份TaskLink或放宽外部身份。
def task_host_actor(agent, task) -> HostChannelActor | None:
    if _load_actor_task(agent, task.root_id or task.id) is not None:
        return _canonical_subagent_actor(agent, task)
    record = getattr(task, "host_channel_actor", None)
    thread_id = str((task.attributes or {}).get("conversation_thread_id") or "")
    if record is None:
        # 先核对准确原根，不能用模型 attributes 指向另一人的工作线程来升级身份。
        if not task.root_id or task.root_id == task.id:
            return _missing_task_actor(agent, thread_id)
        actor = background_host_actor(agent, "", task.root_id)
        if actor is None:
            return _missing_task_actor(agent, thread_id)
        if task.owner != actor.owner_id:
            raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
        for identifier in {task.parent_id, task.root_id} - {"", task.id}:
            validate_actor_ancestor(agent, identifier, actor)
        return _validate_scope(agent, thread_id, actor)
    actor = HostChannelActor.from_record(record)
    if task.owner != actor.owner_id:
        raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
    for identifier in {task.parent_id, task.root_id} - {"", task.id}:
        validate_actor_ancestor(agent, identifier, actor)
    if task.parent_id:
        try:
            parent = agent.subagents.load(task.parent_id)
        except FileNotFoundError:
            parent = None
        if parent is not None and (parent.root_id or parent.id) != task.root_id:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
    return _validate_scope(agent, thread_id, actor)


# LLM: 仅精确ID读取原SubAgentTask，缺失才允许调用方判为主会话根；坏记录/伪类型不得静默改走别的账。
# 函数用途: 读取原子代理祖先，不创建文件，不从属性、目录或名称猜测身份。
def _load_actor_task(agent, identifier):
    from ..subagents.models import SubAgentTask

    try:
        task = agent.subagents.load(identifier)
    except FileNotFoundError:
        return None
    except (DataCorruptionError, OSError, ValueError, KeyError, TypeError) as exc:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID") from exc
    if not isinstance(task, SubAgentTask) or task.id != identifier:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    return task


# LLM: 原parent链可在本机子树重新以父run作root，但每个root必须确在同owner祖先链；循环/缺边/跨owner均拒绝，不另写谱系。
# 函数用途: 只读核完整子代理出处；原主根仍经现有恢复口，本机空身份必须有真实owner、agent线程和本地来源证明。
def _canonical_subagent_actor(agent, task):
    home = agent.home_paths
    owner = str(getattr(home, "owner_id", "") or "")
    chain, seen, roots = [], set(), set()
    current = task
    while current is not None:
        if not current.id or current.id in seen:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
        if not owner or current.owner != owner:
            raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
        seen.add(current.id)
        roots.add(current.root_id or current.id)
        chain.append(current)
        if not current.parent_id:
            actor = HostChannelActor.from_record(current.host_channel_actor) if current.host_channel_actor is not None else None
            break
        if current.parent_id in seen:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
        parent = _load_actor_task(agent, current.parent_id)
        if parent is None:
            seen.add(current.parent_id)
            actor = background_host_actor(agent, "", current.parent_id)
            if actor is None:
                _local_actor_boundary(agent, current.parent_id)
            break
        current = parent
    if roots - seen:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
    if actor is None and (home.owner_provider != "local" or home.owner_kind != "main"):
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_REQUIRED")
    for ancestor in chain:
        thread, _source = _origin(agent, ancestor.agent_thread_id)
        if thread.metadata.get("agent_run_id") != ancestor.id:
            raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
        record = ancestor.host_channel_actor
        if record is not None and HostChannelActor.from_record(record) != actor:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
        thread_id = str((ancestor.attributes or {}).get("conversation_thread_id") or "")
        if actor is None:
            _missing_task_actor(agent, thread_id)
        else:
            if ancestor is not task and record is None:
                raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
            _validate_scope(agent, thread_id, actor)
    return actor


# LLM: None只能由原主根实际来源证明本机；子代理attrs即使指向chat也不能掩盖外部TaskLink或委派发送线程。
# 函数用途: 复核已恢复为空身份的原会话根，不写TaskLink、SessionTask或线程。
def _local_actor_boundary(agent, identifier):
    try:
        link = agent.conversation_store.tasks.load(identifier)
        if link is not None:
            threads = (link.thread_id,)
        else:
            task = agent.conversation_store.session_tasks.load(identifier)
            threads = (task.sender_thread_id, task.target_thread_id) if task is not None else ()
    except (DataCorruptionError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID") from exc
    if not threads or not all(threads):
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    for thread_id in threads:
        _missing_task_actor(agent, thread_id)


# LLM: 主根可能是原 ConversationTaskLink 而非子代理；只有准确记录及原线程归属证明才能通过，不跳过缺失根。
# 函数用途: 在子代理原 parent/root 或主代理原任务关联上校验同一冻结发起人。
def validate_actor_ancestor(agent, identifier: str, actor: HostChannelActor) -> None:
    manager = getattr(agent, "subagents", agent)
    try:
        ancestor = manager.load(identifier)
    except FileNotFoundError:
        ancestor = None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID") from exc
    if ancestor is not None:
        if (ancestor.owner != actor.owner_id or not ancestor.host_channel_actor
                or HostChannelActor.from_record(ancestor.host_channel_actor) != actor):
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")
        return
    store = agent.conversation_store
    link, error = store.tasks.load_report(identifier)
    if error or link is None or link.task_id != identifier:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    root_actor = background_host_actor(agent, link.thread_id, identifier)
    if root_actor is None:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_REQUIRED")
    if root_actor != actor:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_CONFLICT")


# LLM: task_id 必须来自原后台 claim；读取准确 TaskLink，首片委派读取原 SessionTask 与冻结策略，不按 raw 线程挑人。
# 函数用途: 恢复准确主根身份；旧无证据返回 None 不授予身份，敏感操作及孩子恢复自行拒绝。
def background_host_actor(agent, thread_id: str, task_id: str) -> HostChannelActor | None:
    link, error = agent.conversation_store.tasks.load_report(task_id)
    if error and error.get("error_type") != "FileNotFoundError":
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    if link is None:
        return _delegated_host_actor(agent, thread_id, task_id)
    if link.task_id != task_id:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
    if thread_id and link.thread_id != thread_id:
        raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
    record = link.host_channel_actor
    if record is not None:
        return _validate_scope(agent, link.thread_id, HostChannelActor.from_record(record))
    thread, source = _origin(agent, link.thread_id)
    reference = thread.metadata.get(EXECUTION_ORIGIN_KEY)
    # 终端里布置的任务换到自己的会话里跑，发起人还是本机用户，和在聊天里跑一样没有外部身份。
    if reference is None or supports_transcript_delivery(reference["binding"]["channel"]):
        return None
    return _validate_scope(agent, link.thread_id, HostChannelActor.from_record({"owner_id": thread.owner_id,
        "source_thread_id": source.thread_id, "entry_request_id": reference["operation_key"], **reference["binding"]}))


# LLM: 首个委派唤醒尚未晋升 TaskLink，只按精确 SessionTask 及目标冻结策略恢复；普通派活不能借目标工作线程的发起人。
# 函数用途: 校验原委派发送方、目标及策略同源，再恢复原入口身份，不写账或猜当前群成员。
def _delegated_host_actor(agent, thread_id, task_id):
    try:
        task = agent.conversation_store.session_tasks.load(task_id)
        if task is None or task.task_id != task_id:
            raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID")
        if thread_id and task.target_thread_id != thread_id:
            raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
        thread, source = _origin(agent, task.target_thread_id)
        reference = thread.metadata.get(EXECUTION_ORIGIN_KEY)
        policy = thread.metadata.get(IM_TASK_EXECUTION_KEY)
        if reference is None and policy is None:
            return None
        if (reference is None or reference["kind"] != "delegated" or not isinstance(policy, dict)
                or policy.get("mode") != "delegated" or policy.get("session_task_id") != task_id
                or task.sender_thread_id != source.thread_id):
            raise HostActorError("CHANNEL_ACTOR_SCOPE_MISMATCH")
        return _validate_scope(agent, thread.thread_id, HostChannelActor.from_record({"owner_id": thread.owner_id,
            "source_thread_id": source.thread_id, "entry_request_id": reference["operation_key"], **reference["binding"]}))
    except HostActorError:
        raise
    except (DataCorruptionError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_INVALID") from exc


# LLM: 旧 child 没有原根证明时不得用 raw thread 恢复外部 actor，本地任务仍保持无 IM 身份。
# 函数用途: 拒绝无出处的外部子任务，保留本机旧任务的原行为。
def _missing_task_actor(agent, thread_id):
    _thread, source = _origin(agent, thread_id) if thread_id else (None, None)
    if (getattr(getattr(agent, "home_paths", None), "owner_kind", "") == "group"
            or source is not None and any(not supports_transcript_delivery(row.channel) for row in source.channel_bindings)):
        raise HostActorError("CHANNEL_ACTOR_IDENTITY_REQUIRED")
    return None


# LLM: 仅canonical线程的同owner安装元数据和原plugin ChannelBinding共同证明业务插件来源；任一正向事实损坏均拒绝，不按ID前缀/正文猜，也不查询现行安装恢复旧执行权。
# 函数用途: 为旧任务和插话共用只读插件来源分类，撤销安装后仍能识别原来源。
def is_plugin_business_source_thread(store, thread_id: str, *, owner_id: str) -> bool:
    row, error = store.threads.load_report(thread_id)
    if error:
        raise HostActorError('CHANNEL_ACTOR_IDENTITY_INVALID')
    if row is None:
        return False
    metadata = row.metadata
    bindings = [binding for binding in row.channel_bindings if binding.channel == 'plugin']
    if 'plugin_host_v2' not in metadata and not bindings:
        return False
    if not owner_id or row.owner_id != owner_id or row.thread_id != thread_id:
        raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
    provenance = metadata.get('plugin_host_v2')
    installation = provenance.get('installation_ref') if isinstance(provenance, dict) else None
    if (not isinstance(installation, str) or not installation or installation != installation.strip()
            or not bindings or any(binding.channel_conversation_id != installation
                or binding.channel_user_id != owner_id or binding.canonical_user_id != owner_id
                or binding.thread_id != thread_id for binding in bindings)):
        raise HostActorError('CHANNEL_ACTOR_IDENTITY_INVALID')
    return True


# LLM: entry必须来自原队列/准确回执；源线程取sender/origin且两者不得冲突，当前owner下显式线程出处缺失/跨owner不得回落native。仅准确canonical终态任务原结果键可保宿主回报。
# 函数用途: 判断一条原插话是否是暂不支持的插件指令，保留宿主生成的真实结果事件。
def is_plugin_business_instruction(store, entry, *, owner_id: str) -> bool:
    from .session_messaging import SESSION_TASK_ORIGIN_KIND, SESSION_TASK_STATUS_FIELD
    from .session_task_report import result_report_key
    from .session_tasks import SESSION_TASK_TERMINAL_STATUSES

    metadata = entry.metadata if isinstance(entry.metadata, dict) else {}
    sender = str(entry.sender or '')
    origin = str(metadata.get('origin_thread_id') or '')
    if origin and sender and origin != sender:
        raise HostActorError('CHANNEL_ACTOR_IDENTITY_CONFLICT')
    source_id = origin or sender
    if not source_id:
        return False
    row, error = store.threads.load_report(source_id)
    if error:
        raise HostActorError('CHANNEL_ACTOR_IDENTITY_INVALID')
    # 内部无owner队列读者及未声明origin的host/run sender不推断线程身份；实际owner执行的显式出处必须可核。
    if row is None:
        if origin and owner_id:
            raise HostActorError('CHANNEL_ACTOR_IDENTITY_INVALID')
        return False
    if origin and owner_id and row.owner_id != owner_id:
        raise HostActorError('CHANNEL_ACTOR_SCOPE_MISMATCH')
    plugin = is_plugin_business_source_thread(store, source_id, owner_id=owner_id)
    if (plugin and metadata.get('origin_kind') == SESSION_TASK_ORIGIN_KIND
            and metadata.get(SESSION_TASK_STATUS_FIELD) in SESSION_TASK_TERMINAL_STATUSES):
        task = store.session_tasks.load(str(metadata.get('session_task_id') or ''))
        if (task is not None and task.status == metadata[SESSION_TASK_STATUS_FIELD]
                and task.target_thread_id == source_id and task.sender_thread_id == entry.target_id
                and entry.target_type == 'thread' and metadata.get('dedupe_key') == result_report_key(task)
                and store.threads.require(task.sender_thread_id).owner_id == owner_id):
            return False
    return plugin

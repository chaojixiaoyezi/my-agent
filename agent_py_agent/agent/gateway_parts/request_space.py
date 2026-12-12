"""旧版受理空间快照的只读合同。"""
from __future__ import annotations

REQUEST_SPACE_KEY = "host_session_space.v1"
_FIELDS = frozenset({"owner_id", "actor_id", "thread_id", "space_id", "revision", "source"})


def read_legacy_request_space(request, *, owner_id, thread_id, actor_id):
    """校验原快照，不给本版本签发执行或记忆范围。"""
    snapshot = request.get(REQUEST_SPACE_KEY)
    if snapshot is None:
        return None
    if (not isinstance(snapshot, dict) or set(snapshot) != _FIELDS
            or snapshot.get("owner_id") != owner_id or snapshot.get("thread_id") != thread_id
            or snapshot.get("actor_id") != actor_id
            or not isinstance(snapshot.get("space_id"), str) or not snapshot["space_id"]
            or type(snapshot.get("revision")) is not int or snapshot["revision"] < 1
            or snapshot.get("source") != "thread"):
        raise ValueError("受理空间快照与当前用户或会话不一致")
    return dict(snapshot)


class RetiredRequestSpaceError(ValueError):
    error_code = "REQUEST_SPACE_RETIRED"

    # 拒绝发生在任何模型步骤之前：排队中从未开始的请求如实报未执行；
    #   只有重启前已开始、现续跑的回合（结构化恢复标记）原效果仍未确认。
    def __init__(self, *, started: bool = False):
        self.effect_outcome = "unknown" if started else "not_started"
        super().__init__(
            "旧请求绑定了已移除的业务空间，原效果未确认，本次未重新执行。请在原会话查看已有结果，确认后再发送新请求。"
            if started else "这条请求绑定了已移除的业务空间，没有执行。请在当前会话重新发送一次。"
        )

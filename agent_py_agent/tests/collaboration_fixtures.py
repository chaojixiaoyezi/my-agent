"""为仍可读取、处理历史请求的入口写入旧版请求快照。"""

from agent_py_agent.agent.collaboration.models import CollaborationRequest
from agent_py_agent.agent.collaboration.store_common import now
from agent_py_agent.agent.conversation.models import new_id


def seed_request(store, data):
    case = store.load_case(data["case_id"])
    stamp = now(data.get("now"))
    request = CollaborationRequest.from_dict({
        "priority": case.priority, "entities": case.entities, **data,
        "request_id": new_id("creq"), "created_at": stamp, "updated_at": stamp,
    })
    with store._case_update_lock(case.case_id):
        store._append_request_locked(case.case_id, request)
        for agent_id in request.target_agent_ids:
            store.add_participant({
                "case_id": case.case_id, "agent_id": agent_id, "role": "responder", "status": "requested",
                "requested_capabilities": request.required_capabilities, "now": stamp,
            })
    return request

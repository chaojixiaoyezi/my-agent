"""仅在测试目录还原旧监控文件，读取走真实适配器。"""
import json


def legacy_monitor(home, identifier, *, name="", workflow_ids=(), script_ids=(), skill_ids=(),
                   alias="", schedule_spec=None, **metadata):
    from agent_py_agent.agent.assets.monitor_adapter import get_monitor_descriptor

    path = home / "data" / "monitors" / f"{identifier}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": "asset_descriptor.v1", "kind": "monitor", "id": identifier,
        "revision": 1, "name": name or identifier, "schedule_spec": schedule_spec or {},
        "refs": {"workflows": list(workflow_ids), "scripts": list(script_ids), "skills": list(skill_ids)},
        "metadata": {"alias": alias, **metadata},
    }))
    return get_monitor_descriptor(home, identifier)

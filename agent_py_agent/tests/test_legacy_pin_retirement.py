"""旧版本的固定引用不参与当前执行，保留原记录供回退读取。"""
import json

import pytest

from agent_py_agent.agent.scheduler.execution_policy import normalize_execution_target


@pytest.fixture(params=["local/main", "providers/feishu/users/ou_synthetic"])
def home(tmp_path, request):
    return tmp_path / "owners" / request.param


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    return path.read_bytes()


def test_legacy_scheduler_target(home):
    from agent_py_agent.agent.assets.monitor_adapter import list_monitor_descriptors

    store = home / "data/scheduler/store.json"
    target = {"kind": "script", "asset_id": "collect", "pinned_version": 1}
    before = _save(store, {"jobs": {"job": {"job_id": "job", "status": "paused", "execution_target": target}}})
    assert list_monitor_descriptors(home)[0]["refs"] == [{"kind": "script", "id": "collect"}]
    loaded = normalize_execution_target(json.loads(store.read_bytes())["jobs"]["job"]["execution_target"])
    assert loaded["asset_id"] == "collect" and "pinned_version" not in loaded
    assert store.read_bytes() == before


def test_monitor_binding_read_only(home):
    from agent_py_agent.agent.assets.monitor_adapter import get_monitor_descriptor
    from agent_py_agent.agent.gateway_parts.plugin_broker_api import dispatch_plugin_broker_request

    path = home / "data/monitors/watch.json"
    before = _save(path, {"id": "watch", "kind": "monitor", "refs": {"scripts": ["collect"]},
                          "metadata": {"pinned_version": 3, "upgrade_policy": "pinned", "appended_steps": [],
                                       "base_target": {"kind": "script", "asset_id": "collect"},
                                       "execution_target": {"kind": "script", "asset_id": "old"}}})
    assert get_monitor_descriptor(home, "watch")["refs"] == [{"kind": "script", "id": "collect"}]
    for action in ("assets.bind", "assets.save"):
        result = dispatch_plugin_broker_request(home, owner_id=home.as_posix().split("/owners/")[1],
            action=action, payload={"kind": "monitor", "id": "watch"})
        assert result["error_code"] == "MONITOR_BINDING_RETIRED" and result["effect_outcome"] == "not_started"
        assert "pre_script" in result["error_message"]
    assert path.read_bytes() == before

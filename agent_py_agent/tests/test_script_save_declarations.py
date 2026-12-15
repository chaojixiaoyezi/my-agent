"""只存取不运行：工具写入须声明副作用，宿主登记不替旧资产猜声明。"""

import json

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.monitor_adapter import get_monitor_descriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool


@pytest.mark.parametrize("effects", ["read_only", "external"])
def test_save_requires_explicit_effects_even_on_overwrite(tmp_path, effects):
    home = tmp_path / "owner"
    tool = ScriptsTool(home)
    save = {"action": "save", "script_id": "report", "description": "生成报表", "code": "print(1)"}
    missing = tool.execute(save)
    assert not missing.ok and missing.error_code == "SCRIPT_EFFECTS_REQUIRED"
    assert missing.effect_outcome == "not_started" and not home.exists()

    created = tool.execute({**save, "effects": effects})
    assert created.ok and json.loads(created.output)["effects"] == effects
    stored = ScriptStore(home).get_script("report")
    assert stored["metadata"]["effects"] == effects and stored["code"] == save["code"]

    update = {**save, "code": "print(2)", "description": "新报表"}
    refused = tool.execute(update)
    assert not refused.ok and refused.error_code == "SCRIPT_EFFECTS_REQUIRED"
    assert refused.effect_outcome == "not_started"
    assert ScriptStore(home).get_script("report") == stored
    found = ScriptsTool(home).execute({"action": "find", "query": "report", "exact": True})
    assert found.ok and json.loads(found.output)["scripts"] == [
        {"script_id": "report", "description": save["description"]},
    ]

    changed = tool.execute({**update, "effects": effects})
    assert changed.ok and json.loads(changed.output)["effects"] == effects
    viewed = ScriptsTool(home).execute({"action": "view", "script_id": "report"})
    assert viewed.ok
    result = json.loads(viewed.output)
    for key in ("code", "description"):
        assert result[key] == update[key]
    assert result["effects"] == effects


def test_host_registration_leaves_version_history_absent(tmp_path):
    home = tmp_path / "owner"
    home.mkdir()
    store = ScriptStore(home)
    store.save_script(AssetDescriptor("report", "script", "报表"), "print(1)")
    assert store.get_script("report")["metadata"]["effects"] == "undeclared"
    assert sorted(p.name for p in home.iterdir()) == [".asset-batch.lock", "scripts"]

    # 没有调度任务时，后来导入的旧绑定不应复活监控或重建版本目录。
    path = home / "data" / "monitors" / "watch.json"
    path.parent.mkdir(parents=True)
    original = json.dumps({"id": "watch", "refs": {"scripts": ["report"]}, "metadata": {"pinned_version": 1}})
    path.write_text(original, encoding="utf-8")
    row = get_monitor_descriptor(home, "watch")
    assert row["enabled"] is False and row["refs"] == [{"kind": "script", "id": "report"}]
    assert not {"pinned_version", "version_projection"}.intersection(row["metadata"])
    assert path.read_text(encoding="utf-8") == original
    assert not (home / "data" / "asset_evolution").exists()

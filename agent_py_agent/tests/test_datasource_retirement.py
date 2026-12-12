"""旧数据源只保留在磁盘，脚本、抽屉和监控无需连接即可运行。"""
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.tests.test_space_shared_credential_pool import _space, _tool


@pytest.mark.parametrize("kind", ["main", "user"])
def test_legacy_records_are_inert(tmp_path, kind):
    space = _space(tmp_path, kind)
    home = Path(space.agent.home_paths.owner_home_dir)
    root = home / "data" / "datasources"
    root.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / "sample.sqlite")) as db, db:
        db.execute("CREATE TABLE events (n INTEGER)")
        db.execute("INSERT INTO events VALUES (1)")
    for name in ("empty", "unused"):
        (root / f"{name}.sqlite").touch()
    manifest = home / "data" / "source_manifests" / "events.json"
    manifest.parent.mkdir(exist_ok=True)
    manifest.write_text(json.dumps({
        "schema_version": "datasource_manifest.v1", "source_system": "events", "revision": 3,
        "sources": [{"source_id": key, "core": True, "endpoint_ref": key} for key in ("a", "b")],
    }))
    store = ScriptStore(home)
    code = ("import os\nprint([k for k in os.environ if k.startswith('MY_AGENT_DATASOURCE_') "
            "or k == 'MY_AGENT_DATA_SOURCES_JSON'])")
    store.save_script(AssetDescriptor("report", "script", "报告"), code)
    script = home / "scripts" / "report" / "script.json"
    record = json.loads(script.read_text())
    record["data_sources"] = [{"source_id": "absent", "system": "events", "query_scope": {"access": "read"},
                               "evaluated_candidates": []}]
    script.write_text(json.dumps(record))
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (*root.iterdir(), manifest, script)}
    assert any(row["id"] == "report" for row in store.list_scripts())
    result = _tool(space, "scripts", {"action": "run", "script_id": "report"})
    assert result.ok, result.error_code
    assert json.loads(result.output)["stdout"].strip() == "[]"
    assert set(root.iterdir()) == {p for p in before if p.parent == root}
    assert set(manifest.parent.iterdir()) == {manifest}
    assert before == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in before}
    saved = _tool(space, "scripts", {"action": "save", "effects": "read_only", "script_id": "report",
                                      "description": "更新报告", "code": code})
    assert saved.ok, saved.error_code
    assert json.loads(script.read_text())["data_sources"] == []


@pytest.mark.parametrize(("name", "args"), [
    ("datasources", {"action": "list"}),
    ("scripts", {"action": "update_sources", "script_id": "old"}),
    ("scripts", {"action": "run", "script_id": "old", "override_data_sources": []}),
    ("admin_controls", {"action": "provision_user_assets", "asset_kind": "datasource"}),
])
def test_retired_requests_guide_without_execution(tmp_path, name, args):
    space = _space(tmp_path, "main")
    receipt = _tool(space, name, args)
    assert not receipt.ok
    assert "固定脚本" in receipt.metadata.get("next_action", "") and "scripts" in receipt.metadata.get("next_action", "")
    assert receipt.effect_outcome == "not_started"

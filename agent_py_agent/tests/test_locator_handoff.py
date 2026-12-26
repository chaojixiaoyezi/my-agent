"""停服交接后，1208 可以直接解析遗留的定位提示。"""
import json

import pytest

from agent_py_agent.agent.artifacts import registry
from agent_py_agent.agent.artifacts import registry_locator as locator
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_artifact_locator_flush import _request

KEPT_VIEW = False


@pytest.mark.parametrize("owner", [wiring.LOCAL, wiring.USER])
@pytest.mark.parametrize("cut", [b"", b"{", b"{}"])
def test_stopped_export_settles_only_empty_pointers(tmp_path, monkeypatch, capsys, owner, cut):
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    home = ctx.home / "owners" / owner
    request = _request(home, owner, "late")
    record = registry.register_artifact(request)
    retire_parked_runtime_connections(home.joinpath(*locator._PARTS))
    root = request.workspace_root
    locator.prepare_record(root, record)
    pointer = home.joinpath(*locator._pending_parts(record.artifact_id, root))
    other = _request(home, owner, "other")
    saved = registry.register_artifact(other)
    retire_parked_runtime_connections(home.joinpath(*locator._PARTS))
    locator.prepare_record(other.workspace_root, saved)
    untouched = home.joinpath(*locator._pending_parts(saved.artifact_id, other.workspace_root))
    valid = untouched.read_bytes()
    pointer.write_bytes(cut)

    rc = wiring.main(["storage", "export-back", "--all", "--json"])
    steps = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert untouched.read_bytes() == valid
    if cut:
        assert rc == 1, steps
        assert "ARTIFACT_LOCATOR_PENDING" in steps[-1]["message"]
        assert pointer.read_bytes() == cut
    else:
        assert rc == 0, steps
        assert not pointer.exists()
        assert locator.lookup(home, record.artifact_id)[1] == "late"
        assert registry.resolve_artifact_record(root, record.artifact_id) == record
        retire_parked_runtime_connections(home.joinpath(*locator._PARTS))

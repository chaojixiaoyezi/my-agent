"""一户一步只核一遍迁移见证。写前、换户或换步仍按当时的原库核对。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state, owner_state
from agent_py_agent.tests.test_hist_people import _history
from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

KEPT_VIEW = False


@pytest.mark.parametrize("relative", ("local/main", "providers/feishu/users/quiet"))
@pytest.mark.parametrize("history", (45_000, 450_000))
def test_route_witness_once_and_activation(tmp_path, relative, history, monkeypatch, capsys):
    root = tmp_path / "owners" / relative
    root.mkdir(mode=0o700, parents=True)
    _history(root, history)
    calls = []
    for module, name in ((owner_state, "_read_ticket"), (readonly_sqlite, "_chain_level_stat")):
        original = getattr(module, name)

        def observe(*args, _fn=original, **kwargs):
            calls.append(_fn.__name__)
            return _fn(*args, **kwargs)

        monkeypatch.setattr(module, name, observe)

    def read():
        return [owner_state.domain_moved(root, domain) for domain in core_state.DOMAINS]

    with step_looks.one_step():
        result, counts = _file_operations(monkeypatch, read)
        assert result == [False, False, False]
        with capsys.disabled():
            print("route", relative, history, "tickets", calls.count("_read_ticket"), "chain",
                  calls.count("_chain_level_stat"), "file", sum(counts.values()), flush=True)
        assert calls.count("_read_ticket") == 1
        # 尚未建状态库时，运行库在同一步内丢掉私有写权限也必须识别为拒绝。
        runtime = root / "runtime.db"
        mode = runtime.stat().st_mode
        runtime.chmod(0o666)
        try:
            refused = owner_state.domain_moved(root, core_state.CURSOR)
            assert isinstance(refused, owner_state.Refusal)
            assert refused.code == "OWNER_STATE_PERMISSION_DENIED"
        finally:
            runtime.chmod(mode)
        assert raise_storage_generation(root / "runtime.db")
        source = root / "data/maintenance.json"
        source.parent.mkdir(mode=0o700, exist_ok=True)
        source.write_text('{"maintenance_epoch":5}')
        # 内步激活须同时撤销外步的“未迁移”。写者不许使用内外任一步的读结论。
        with step_looks.one_step():
            assert owner_state.activate(root, core_state.MAINTENANCE, ready=True).state == "imported"
        calls.clear()
        assert read() == [True, False, False]
        assert calls.count("_read_ticket") == 1
        assert owner_state.domain_moved_exact(root, core_state.MAINTENANCE)
        assert calls.count("_read_ticket") == 2
        source.chmod(0o666)
        assert not owner_state.domain_moved(root, core_state.CURSOR)
    with step_looks.one_step():
        calls.clear()
        assert read() == [True, False, False]
        assert calls.count("_read_ticket") == 1
        other = root / "data/retention_scan_cursor.json"
        other.write_text("{}")
        other.chmod(0o666)
        refusal = owner_state.domain_moved(root, core_state.CURSOR)
        assert isinstance(refusal, owner_state.Refusal)

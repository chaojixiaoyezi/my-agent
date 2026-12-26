"""读路由只复用已迁移的域。未迁移、未见过的域和写者逐次核实。"""
from __future__ import annotations

import sqlite3
import subprocess
import sys
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import step_looks
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.memory_store.retention_scan_budget import load_scan_cursor
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import core_state, owner_state
from agent_py_agent.tests.test_hist_people import _history
from agent_py_agent.tests.test_quiet_owner_probe import _file_operations

KEPT_VIEW = False


@pytest.mark.parametrize("relative", ("local/main", "providers/feishu/users/quiet"))
@pytest.mark.parametrize("history", (45_000, 450_000))
def test_route_only_reuses_positive_and_activation(tmp_path, relative, history, monkeypatch, capsys):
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
        assert calls.count("_read_ticket") == len(core_state.DOMAINS)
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
        # 外步须看到内步激活。仅已确认迁移的域可复用，持锁写者仍须现查。
        with step_looks.one_step():
            assert owner_state.activate(root, core_state.MAINTENANCE, ready=True).state == "imported"
        calls.clear()
        assert read() == [True, False, False]
        assert calls.count("_read_ticket") == 3
        calls.clear()
        assert owner_state.domain_moved(root, core_state.MAINTENANCE)
        assert "_read_ticket" not in calls
        assert owner_state.domain_moved_exact(root, core_state.MAINTENANCE)
        assert calls.count("_read_ticket") == 1
        source.chmod(0o666)
        assert not owner_state.domain_moved(root, core_state.CURSOR)
    with step_looks.one_step():
        calls.clear()
        assert read() == [True, False, False]
        assert calls.count("_read_ticket") == 2
        other = root / "data/retention_scan_cursor.json"
        other.write_text("{}")
        other.chmod(0o666)
        refusal = owner_state.domain_moved(root, core_state.CURSOR)
        assert isinstance(refusal, owner_state.Refusal)


@pytest.mark.parametrize("relative", ("local/main", "providers/feishu/users/quiet"))
@pytest.mark.parametrize("history", (45_000, 450_000))
def test_cursor_moved_in_another_process_before_checkpoint(tmp_path, relative, history):
    root = tmp_path / "owners" / relative
    data = root / "data"
    data.mkdir(mode=0o700, parents=True)
    _history(root, history)
    assert raise_storage_generation(root / "runtime.db")
    (data / "maintenance.json").write_text('{"maintenance_epoch":5}')
    (data / "retention_scan_cursor.json").write_text('{"page":41}')
    assert owner_state.activate(root, core_state.MAINTENANCE, ready=True).state == "imported"
    # 保持读事务，阻止另一进程提交的新域在本次读之前检查点落回主文件。
    with closing(sqlite3.connect(root / "owner_state.sqlite3")) as pin, step_looks.one_step():
        pin.execute("BEGIN")
        assert pin.execute("SELECT domain FROM meta").fetchall() == [(core_state.MAINTENANCE.name,)]
        key = owner_state._observe_moved(root)
        assert key is not None and owner_state.domain_moved(root, core_state.DECISION) is False
        subprocess.run([sys.executable, "-c", """
from pathlib import Path
from types import SimpleNamespace
import sys
from agent_py_agent.agent.user_space import core_state, owner_state
from agent_py_agent.agent.memory_store.retention_scan_budget import save_scan_cursor

root = Path(sys.argv[1])
result = owner_state.activate(root, core_state.CURSOR, ready=True)
assert result.state == "imported", result
save_scan_cursor(SimpleNamespace(owner_data_dir=root / "data"), {"page": 42})
""", str(root)], check=True)
        assert (root / "owner_state.sqlite3-wal").stat().st_size > 0
        assert owner_state._observe_moved(root) == key
        assert owner_state.domain_moved_exact(root, core_state.CURSOR)
        assert load_scan_cursor(SimpleNamespace(owner_data_dir=data)) == {"page": 42}

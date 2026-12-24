"""Ordinary gateway maintenance after the move to kept files."""
from types import SimpleNamespace
from unittest.mock import Mock

from agent_py_agent.agent.gateway_parts import compact_operations
from agent_py_agent.agent.user_space import kept_files


def test_idle_compact_reads_one_kept_name_and_releases_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(compact_operations, "time", SimpleNamespace(monotonic=lambda: 10))
    threads = Mock()
    threads.load_report.return_value = (None, "missing")
    store = SimpleNamespace(storage=SimpleNamespace(root=tmp_path, threads_dir=tmp_path / "threads"), threads=threads)
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path), conversation_store=store,
                            config=SimpleNamespace(memory_compact_idle_max_per_tick=1))
    page = Mock(side_effect=[(("thread-a.json",), "thread-a.json", False), (("thread-b.json",), "", True)])
    monkeypatch.setattr(kept_files, "active_dir", lambda _: True)
    monkeypatch.setattr(kept_files, "listing_page", page)
    cursor = {}
    for _ in range(2):
        compact_operations._compact_snapshot(agent, None, [], cursor, None)
    assert [c.kwargs for c in page.call_args_list] == [
        {"after": "", "limit": 1}, {"after": "thread-a.json", "limit": 1},
    ]
    assert [c.args[0] for c in threads.load_report.call_args_list] == ["thread-a", "thread-b"]
    assert compact_operations._compact_snapshot(SimpleNamespace(), None, [], cursor, None)["checked"] == 0

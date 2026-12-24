"""998: 正常状态展示与维护观测的每轮调用数、下一轮变化。"""

from types import SimpleNamespace
from unittest.mock import patch

from agent_py_agent.agent.gateway_parts import http_handlers


def _count_view(tmp_path):
    paths = SimpleNamespace(root=tmp_path, inbox=tmp_path / "pending", processing=tmp_path / "processing")
    paths.inbox.mkdir()
    paths.processing.mkdir()
    return http_handlers._StatusRequestCounts(paths)


def _build_counts(view):
    entry = view._scope(str(view.paths.root), view.build, view.stamp)
    return view._build_and_publish(entry, raise_errors=True, export=False)


def test_status_page_reads_one_stamp_before_and_one_after(tmp_path):
    view = _count_view(tmp_path)
    (view.paths.inbox / "first.json").write_text("{}")
    with patch.object(view, "stamp", wraps=view.stamp) as observed:
        frame = _build_counts(view)
        assert observed.call_count == 2
        assert frame.coverage == "complete"
        assert frame.data == {"pending": 1, "processing": 0}


def test_status_page_sees_new_generation_on_next_build(tmp_path, monkeypatch):
    view = _count_view(tmp_path)
    generation = [0]
    monkeypatch.setattr(view, "stamp", lambda: (("sample", generation[0]), ("sample", 0)))
    assert _build_counts(view).data["pending"] == 0
    (view.paths.inbox / "next.json").write_text("{}")
    generation[0] += 1
    frame = _build_counts(view)
    assert frame.coverage == "complete"
    assert frame.data["pending"] == 1


def test_status_page_preserves_independent_post_read_stamp(tmp_path, monkeypatch):
    view = _count_view(tmp_path)
    generation = [0]
    monkeypatch.setattr(view, "stamp", lambda: (("sample", generation[0]), ("sample", 0)))
    original = http_handlers.gateway_request_counts

    def count_and_publish(paths, *, require_readable, count_directory):
        counts = original(paths, require_readable=require_readable, count_directory=count_directory)
        (paths.inbox / "arrived.json").write_text("{}")
        generation[0] += 1
        return counts

    monkeypatch.setattr(http_handlers, "gateway_request_counts", count_and_publish)
    assert _build_counts(view).coverage == "partial"

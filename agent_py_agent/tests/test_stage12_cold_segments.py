from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from agent_py_agent.agent.user_space.cold_segments import ColdCursor, ColdRecord, ColdSegmentStore
from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget

_DAY = 86_400


def _store(root, *, family="history", period="day", size=8):
    return ColdSegmentStore(root.resolve(), family, period=period, max_segment_bytes=size)


def _copy(store, cursor, rows, *, budget=None, source=lambda: True):
    return store.copy_page(
        cursor, rows, budget=budget or StorageLaneBudget(32, 128, None), source_is_current=source,
    )


@pytest.mark.parametrize("period, boundary", [("day", _DAY), ("week", 4 * _DAY)])
def test_period_byte_limits_and_resumed_legacy_bytes(tmp_path, period, boundary):
    store = _store(tmp_path, period=period)
    expected = ColdCursor("source-inode", "sealed-watermark")
    records = (
        ColdRecord("001", boundary - 1, b"\xfffirst"),
        ColdRecord("002", boundary - 1, b"\x00two"),
        ColdRecord("003", boundary, b"\xfethird"),
    )
    assert store.read(expected.generation, "001").status == "missing"
    assert not (tmp_path / "data").exists()
    first = _copy(store, expected, records)
    assert first.bytes == 6
    assert first.cursor.last_key == "001"

    reopened = _store(tmp_path, period=period)
    assert reopened.cursor(expected.generation) == first.cursor
    second = _copy(reopened, first.cursor, records[1:])
    third = _copy(reopened, second.cursor, records[2:])
    assert third.cursor.last_key == "003"
    segments = list(tmp_path.glob("data/cold_segments/history/segments/*/*/*.bin"))
    assert len(segments) == 3
    assert len({segment.parent.parent for segment in segments}) == 2
    for record in records:
        result = reopened.read(expected.generation, record.order_key)
        assert result.status == "present"
        assert result.payload == record.payload
    assert reopened.read(expected.generation, "004").status == "missing"


def test_registered_loss_and_corruption_are_partial(tmp_path):
    store = _store(tmp_path)
    _copy(store, ColdCursor("sealed", "5"), [ColdRecord("a", 0, b"abc")])
    segment = next(tmp_path.glob("data/cold_segments/history/segments/*/*/*.bin"))
    segment.write_bytes(b"xyz")
    assert store.read("sealed", "a").code == "COLD_SEGMENT_COPY_MISMATCH"
    segment.unlink()
    assert store.read("sealed", "a").status == "partial"
    index = tmp_path / "data/cold_segments/history/index.sqlite3"
    index.unlink()
    assert store.read("sealed", "a").status == "partial"
    assert store.read("sealed", "b").status == "partial"


def test_stale_source_does_not_publish_cursor_or_locator(tmp_path):
    store = _store(tmp_path)
    expected = ColdCursor("g", "old")
    checks = iter((True, True, True, False))
    result = _copy(store, expected, [ColdRecord("a", 0, b"bad")], source=lambda: next(checks))
    assert result.status == "source_changed"
    assert store.cursor("g") is None
    assert store.read("g", "a").status == "missing"
    result = _copy(store, ColdCursor("g", "new"), [ColdRecord("a", 0, b"new")])
    assert result.status == "committed"
    assert store.read("g", "a").payload == b"new"


def test_stale_writer_cannot_replace_winner(tmp_path):
    first = _store(tmp_path)
    rival = _store(tmp_path)
    expected = ColdCursor("g", "w")
    entered, finished = Event(), Event()

    def blocked_records():
        entered.set()
        assert finished.wait(10)
        yield ColdRecord("a", 0, b"loser")

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_copy, first, expected, blocked_records())
        try:
            assert entered.wait(10)
            won = _copy(rival, expected, [ColdRecord("a", 0, b"winner")])
        finally:
            finished.set()
        result = pending.result(timeout=10)

    assert won.status == "committed"
    assert result.status == "conflict"
    assert result.cursor == won.cursor
    assert first.read("g", "a").payload == b"winner"


def test_budget_and_order_prevent_uncommitted_progress(tmp_path):
    store = _store(tmp_path)
    expected = ColdCursor("g", "w")
    record = ColdRecord("a", 0, b"123456789")
    assert _copy(store, expected, [record]).status == "record_too_large"
    assert _copy(store, expected, [record], budget=StorageLaneBudget(5, 6, None)).status == "record_too_large"
    assert store.cursor("g") is None
    with pytest.raises(ValueError, match="COLD_PAGE_UNORDERED"):
        _copy(store, expected, [ColdRecord("b", 0, b"x"), ColdRecord("a", 0, b"y")])
    assert store.cursor("g") is None


def test_symlink_beneath_owner_does_not_redirect_publication(tmp_path):
    owner = tmp_path / "owner"
    outside = tmp_path / "outside"
    owner.mkdir()
    outside.mkdir()
    (owner / "data").symlink_to(outside, target_is_directory=True)
    store = _store(owner)
    with pytest.raises(OSError):
        _copy(store, ColdCursor("g", "w"), [ColdRecord("a", 0, b"original")])
    assert list(outside.iterdir()) == []
    assert store.read("g", "a").status == "partial"

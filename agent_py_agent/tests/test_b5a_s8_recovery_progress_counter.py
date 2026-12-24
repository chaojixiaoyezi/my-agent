"""B5A-S8：恢复投影的审计、并发登记与终态车道退避。"""
from __future__ import annotations

from contextlib import contextmanager

import pytest

from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    RecoveryPendingIndex,
    projection_file_stamp,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_s4_5f_projection_stall_idle import _dispatcher, _install_repair


@pytest.fixture(autouse=True)
def _legacy_file_mode():
    with kept_files.writable_process_scope(False):
        yield

# 满页而毫无进展的终态待核行数（多于一页 16 条）。
_STALLED_ROWS_COUNT = 19
# 车道模拟时长（秒）与这段时间内允许的步数上限（同 S4-5f 用例：空载退避后整段步数有界）。
_LANE_SECONDS = 120.0
_LANE_STEPS_MAX_COUNT = 12


# LLM: 名字只是投影键，不对应真实文件。
# 函数用途: 生成第 number 个终态请求键。
def _name(number):
    return f"gwreq-msg-{number:032x}"


# 未经写前登记的文件改写由审计重新排入待核。
def test_audit_requeues_a_rewritten_file(tmp_path):
    index = RecoveryPendingIndex(tmp_path)
    terminal = tmp_path / "requests" / "terminal"
    terminal.mkdir(parents=True)
    path = terminal / f"{_name(0)}.json"
    path.write_text("{}", encoding="utf-8")
    index.begin("terminal", _name(0))
    index.refresh("terminal", terminal)
    ((key, version),) = index.page("terminal", limit=16)
    assert index.acknowledge("terminal", key, version, projection_file_stamp(path))
    index.refresh("terminal", terminal)
    assert not index.page("terminal", limit=16)
    path.write_text('{"rewritten": true}', encoding="utf-8")
    index.refresh("terminal", terminal)
    assert index.page("terminal", limit=16), "改写后的文件回到待核"


# LLM: 同一批永远确认不了的终态待核行占满页，而回执每步都有新登记：原全局序号让签名每步都变、车道一直 0.75 秒空转；
#   现在终态签名不变，车道照常空载退避，整段步数有界。
# 函数用途: 锁定回执登记不打断终态投影车道的空载退避。
def test_receipt_registrations_do_not_keep_a_stalled_terminal_page_busy(tmp_path, monkeypatch):
    dispatcher, _terminal = _dispatcher(tmp_path)
    index = RecoveryPendingIndex(tmp_path)
    for number in range(_STALLED_ROWS_COUNT):
        index.begin("terminal", _name(number))
    _install_repair(monkeypatch, index, acknowledge=False)
    elapsed, steps = 0.0, 0
    while elapsed < _LANE_SECONDS:
        index.begin("receipt", f"receipt-{steps}")
        elapsed += float(dispatcher._projection_lane_step())
        steps += 1
    assert steps <= _LANE_STEPS_MAX_COUNT, f"回执登记让满页无进展的终态车道按 0.75 秒空转：{steps} 步"


def test_caught_up_empty_refresh_needs_one_projection_admission(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import recovery_pending_index as projection

    directory = tmp_path / "input_receipts"
    directory.mkdir()
    index = RecoveryPendingIndex(tmp_path)
    for _ in range(2):
        index.refresh("receipt", directory)
    assert index.settled("receipt", directory)
    admissions = []
    original = projection.private_projection_connection

    @contextmanager
    def observe(path, **options):
        with original(path, **options) as db:
            admissions.append(path)
            yield db

    monkeypatch.setattr(projection, "private_projection_connection", observe)
    assert index.refresh("receipt", directory) == ()
    assert admissions == [index.path]


def test_unchanged_audit_finishes_while_another_sqlite_writer_is_active(tmp_path):
    import sqlite3
    from contextlib import closing

    directory = tmp_path / "input_receipts"
    directory.mkdir()
    (directory / "one.json").write_text("{}")
    index = RecoveryPendingIndex(tmp_path, blocking=False)
    # 首圈发现文件，第二圈推进 audit 游标并发表完整目录指纹。
    index.refresh("receipt", directory)
    audited = index.refresh("receipt", directory)
    assert len(audited) == 1 and audited[0][0] == "one"
    with closing(sqlite3.connect(index.path, timeout=0)) as other, other:
        other.execute("BEGIN IMMEDIATE")
        other.execute("INSERT INTO meta VALUES ('independent', 'writer')")
        assert index.refresh("receipt", directory) == audited
        assert other.in_transaction
    with index.connect() as db:
        assert db.execute("SELECT value FROM meta WHERE key='independent'").fetchone() == ("writer",)


def test_refresh_does_not_replace_registration_made_during_file_audit(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from agent_py_agent.agent.gateway_parts import recovery_pending_index as projection

    directory = tmp_path / "input_receipts"
    directory.mkdir()
    path = directory / "one.json"
    path.write_text("{}")
    index = RecoveryPendingIndex(tmp_path)
    index.refresh("receipt", directory)
    starts, resume = Event(), Event()
    stamp = projection.projection_file_stamp

    def hold(observed):
        result = stamp(observed)
        starts.set()
        assert resume.wait(5)
        return result

    monkeypatch.setattr(projection, "projection_file_stamp", hold)
    with ThreadPoolExecutor(1) as pool:
        refresh = pool.submit(index.refresh, "receipt", directory)
        try:
            assert starts.wait(5)
            latest = index.begin("receipt", "one")
        finally:
            resume.set()
        assert refresh.result(timeout=5) == ()
    assert index.page("receipt") == (("one", latest),)

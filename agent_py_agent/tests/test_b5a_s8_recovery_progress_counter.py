"""B5A-S8：恢复投影的进展签名改为 O(1) 的本类进展计数。

- T5A-05：原签名按 pending!=0 扫本类全部行（部分索引只覆盖 pending=1，pending=0 的历史行可留 365 天）并对全部积压做
  摘要，终态投影车道每个满页步都读一次；全局变更序号还让回执登记打断终态车道的空载退避。现在只读 meta 的
  progress_<kind> 一行加库文件身份：重复确认、重复唤醒、删除已结行不算进展，另一类的登记不改变本类签名，
  库重建后计数从 0 重来也不会撞上重建前的签名。
"""
from __future__ import annotations

import os
from contextlib import contextmanager

from agent_py_agent.agent.gateway_parts.recovery_pending_index import (
    RecoveryPendingIndex,
    projection_file_stamp,
)
from agent_py_agent.tests.test_s4_5f_projection_stall_idle import _dispatcher, _install_repair

# 历史行数：远多于一页，原实现的签名要逐行扫过它们。
_HISTORY_ROWS_COUNT = 200
# 满页而毫无进展的终态待核行数（多于一页 16 条）。
_STALLED_ROWS_COUNT = 19
# 车道模拟时长（秒）与这段时间内允许的步数上限（同 S4-5f 用例：空载退避后整段步数有界）。
_LANE_SECONDS = 120.0
_LANE_STEPS_MAX_COUNT = 12


# LLM: 名字只是投影键，不对应真实文件。
# 函数用途: 生成第 number 个终态请求键。
def _name(number):
    return f"gwreq-msg-{number:032x}"


# LLM: 包住只读连接，记下进展签名执行的全部 SQL；退出时摘掉回调。
# 函数用途: 让只读连接把执行的 SQL 交给 statements。
def _trace_reads(monkeypatch, statements):
    original = RecoveryPendingIndex._read_connection

    # LLM: 原样委托只读连接，只挂 SQL 跟踪回调。
    # 函数用途: 打开带 SQL 跟踪的只读连接。
    @contextmanager
    def traced(self):
        with original(self) as db:
            db.set_trace_callback(statements.append)
            try:
                yield db
            finally:
                db.set_trace_callback(None)

    monkeypatch.setattr(RecoveryPendingIndex, "_read_connection", traced)


# LLM: 大量已结历史行加少量待核行：签名只读 meta，不碰 entries 表。
# 函数用途: 锁定进展签名与历史规模无关。
def test_signature_reads_no_entries_rows_whatever_the_history(tmp_path, monkeypatch):
    index = RecoveryPendingIndex(tmp_path)
    for number in range(_HISTORY_ROWS_COUNT):
        version = index.begin("terminal", _name(number))
        if number % 4:
            assert index.acknowledge("terminal", _name(number), version, "settled")
    statements = []
    _trace_reads(monkeypatch, statements)
    index.progress_signature("terminal")
    assert statements, "跟踪回调没有生效"
    assert not any("entries" in sql for sql in statements), statements


# LLM: 回执登记只推进回执计数；终态签名保持不变，反之亦然。
# 函数用途: 锁定另一类的登记不改变本类签名。
def test_registrations_of_the_other_kind_leave_the_signature_alone(tmp_path):
    index = RecoveryPendingIndex(tmp_path)
    index.begin("terminal", _name(0))
    terminal = index.progress_signature("terminal")
    for number in range(3):
        index.begin("receipt", f"receipt-{number}")
    assert index.progress_signature("terminal") == terminal
    receipt = index.progress_signature("receipt")
    index.begin("terminal", _name(1))
    assert index.progress_signature("receipt") == receipt


# LLM: 只有待核状态真的变了才算进展：重复确认、重复唤醒、删除已结行都不改变签名；删除待核行改变。
# 函数用途: 锁定无状态变化的操作不算进展。
def test_repeated_acknowledge_wake_and_settled_forget_are_not_progress(tmp_path):
    index = RecoveryPendingIndex(tmp_path)
    version = index.begin("terminal", _name(0))
    assert index.acknowledge("terminal", _name(0), version, "s1")
    settled = index.progress_signature("terminal")
    assert index.acknowledge("terminal", _name(0), version, "s2")
    assert index.progress_signature("terminal") == settled, "重复确认不是进展"
    index.wake("terminal", _name(0), version)
    woken = index.progress_signature("terminal")
    assert woken != settled, "唤醒已结行是进展"
    index.wake("terminal", _name(0), version)
    assert index.progress_signature("terminal") == woken, "唤醒已待核的行不是进展"
    other = index.begin("terminal", _name(1))
    assert index.acknowledge("terminal", _name(1), other, "s3")
    before = index.progress_signature("terminal")
    index.forget("terminal", _name(1), other)
    assert index.progress_signature("terminal") == before, "删除已结行不是进展"
    index.forget("terminal", _name(0), version)
    assert index.progress_signature("terminal") != before, "删除待核行是进展"


# LLM: 已结行的文件被改写（指纹变化）时，审计把它重新排入待核：这是进展；文件未变的审计轮转不是。
# 函数用途: 锁定审计发现新指纹算进展。
def test_audit_finding_a_rewritten_file_is_progress(tmp_path):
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
    settled = index.progress_signature("terminal")
    path.write_text('{"rewritten": true}', encoding="utf-8")
    index.refresh("terminal", terminal)
    assert index.progress_signature("terminal") != settled
    assert index.page("terminal", limit=16), "改写后的文件回到待核"


# LLM: 用硬链接钉住旧库 inode（否则 Linux 上新库可能复用同一 inode），删掉旧库及其辅助文件后重建并做同样多的登记：
#   计数相同，库文件身份不同，签名不同。
# 函数用途: 锁定库重建后的签名不会恰好等于重建前的签名。
def test_rebuilt_database_never_repeats_the_signature(tmp_path):
    index = RecoveryPendingIndex(tmp_path)
    for number in range(2):
        index.begin("terminal", _name(number))
    before = index.progress_signature("terminal")
    os.link(index.path, tmp_path / "pinned.sqlite3")
    for suffix in ("", "-wal", "-shm"):
        index.path.with_name(index.path.name + suffix).unlink(missing_ok=True)
    for number in range(2):
        index.begin("terminal", _name(number))
    after = index.progress_signature("terminal")
    assert after[1] == before[1], "两边计数相同，差别只能来自库文件身份"
    assert after != before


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

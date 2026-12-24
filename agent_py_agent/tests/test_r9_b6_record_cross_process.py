"""R9-B6 回归测试：跨进程同 record_id upsert 串行化、异 ID 并发、EX 删除/TTL 互斥及失败边界诚实落账。"""
from __future__ import annotations

import hashlib
import os
import select
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage import LocalRecordInput, LocalStore, records
from agent_py_agent.agent.local_storage.models import PREVIEW_CHARS

_REPO_ROOT = str(Path(__file__).resolve().parents[2])


def _spawn_python(script: str, *args: str) -> subprocess.Popen[str]:
    """以与当前解释器一致的 ABI（含 3.14t 无 GIL 标志）启动子进程。"""
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{_REPO_ROOT}{os.pathsep}{existing_pp}" if existing_pp else _REPO_ROOT
    gil_flags = [] if sys._is_gil_enabled() else ["-X", "gil=0"]
    return subprocess.Popen(
        [sys.executable, *gil_flags, "-c", script, *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=_REPO_ROOT,
        env=env,
    )


def _readline_with_timeout(proc: subprocess.Popen[str], timeout_s: float = 15.0) -> str:
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    ready, _, _ = select.select([fd], [], [], timeout_s)
    if not ready:
        raise TimeoutError(f"timed out waiting for child stdout; poll={proc.poll()}")
    line = proc.stdout.readline()
    if not line:
        stderr = proc.stderr.read() if proc.stderr is not None else ""
        raise EOFError(f"child stdout closed unexpectedly; poll={proc.poll()} stderr={stderr!r}")
    return line.strip()


def _finish_proc(proc: subprocess.Popen[str], *, timeout_s: float = 15.0) -> str:
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    assert proc.returncode == 0, f"child exited with {proc.returncode}: stdout={stdout!r} stderr={stderr!r}"
    return stdout


@pytest.mark.skipif(os.name == "nt", reason="验证 POSIX 跨进程 flock 正文锁边界")
@pytest.mark.parametrize(("first_tag", "second_tag"), [("A", "B"), ("B", "A")])
def test_cross_process_same_record_id_serializes_body_and_sql_both_orders(
    tmp_path: Path, first_tag: str, second_tag: str
) -> None:
    db_path = tmp_path / "local.db"
    LocalStore(db_path, enable_fts=True)

    # 第一名写者写完正文并在 _upsert_record_row 前暂停，等待父进程放行。
    paused_worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.local_storage import LocalStore\n"
        "from agent_py_agent.agent.local_storage.models import PREVIEW_CHARS\n"
        "db, tag, token = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "store = LocalStore(Path(db), enable_fts=True)\n"
        "orig = store._upsert_record_row\n"
        "def pause_after_sql(conn, row):\n"
        "    result = orig(conn, row)\n"
        "    print('PAUSED', flush=True)\n"
        "    sys.stdin.readline()\n"
        "    return result\n"
        "store._upsert_record_row = pause_after_sql\n"
        "store.upsert_record(\n"
        "    source_type='note',\n"
        "    source_id='shared',\n"
        "    record_id='rec-shared',\n"
        "    title=f'{tag}_{token}',\n"
        "    content=(f'{tag}_{token}_' + (tag * (PREVIEW_CHARS + 1024))),\n"
        ")\n"
        "print('DONE', flush=True)\n"
    )
    direct_worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.local_storage import LocalStore\n"
        "from agent_py_agent.agent.local_storage.models import PREVIEW_CHARS\n"
        "db, tag, token = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "store = LocalStore(Path(db), enable_fts=True)\n"
        "print('STARTED', flush=True)\n"
        "store.upsert_record(\n"
        "    source_type='note',\n"
        "    source_id='shared',\n"
        "    record_id='rec-shared',\n"
        "    title=f'{tag}_{token}',\n"
        "    content=(f'{tag}_{token}_' + (tag * (PREVIEW_CHARS + 1024))),\n"
        ")\n"
        "print('DONE', flush=True)\n"
    )

    first_token = f"tok_{first_tag.lower()}_unique"
    second_token = f"tok_{second_tag.lower()}_unique"
    proc_first = _spawn_python(paused_worker, str(db_path), first_tag, first_token)
    proc_second: subprocess.Popen[str] | None = None
    try:
        assert _readline_with_timeout(proc_first) == "PAUSED"
        proc_second = _spawn_python(direct_worker, str(db_path), second_tag, second_token)
        assert _readline_with_timeout(proc_second) == "STARTED"

        # 第一名持同 record_id 正文路径锁期间，第二名跨进程写者必须阻塞而非覆盖正文或 SQL。
        assert proc_second.stdout is not None
        ready, _, _ = select.select([proc_second.stdout.fileno()], [], [], 0.3)
        assert not ready, "second process bypassed per-record body lock while first was paused"
        assert proc_second.poll() is None

        assert proc_first.stdin is not None
        proc_first.stdin.write("go\n")
        proc_first.stdin.flush()

        assert "DONE" in _finish_proc(proc_first)
        assert "DONE" in _finish_proc(proc_second)
    finally:
        for proc in (proc_first, proc_second):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()

    expected_title = f"{second_tag}_{second_token}"
    expected_body = f"{second_tag}_{second_token}_" + (second_tag * (PREVIEW_CHARS + 1024))
    expected_sha = hashlib.sha256(expected_body.encode("utf-8")).hexdigest()

    with closing(sqlite3.connect(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT title, content_hash, content_path FROM records WHERE id = ?",
            ("rec-shared",),
        ).fetchone()
        events = conn.execute(
            "SELECT event_type, payload_json FROM events WHERE record_id = ? AND event_type = 'record_upserted' ORDER BY seq",
            ("rec-shared",),
        ).fetchall()

    assert row is not None
    assert row["title"] == expected_title
    assert row["content_hash"] == expected_sha
    physical_bytes = (db_path.parent / row["content_path"]).read_bytes()
    assert physical_bytes.decode("utf-8") == expected_body
    assert hashlib.sha256(physical_bytes).hexdigest() == row["content_hash"]

    reader = LocalStore(db_path, enable_fts=True)
    reopened = reader.get_record("rec-shared")
    assert reopened is not None
    assert reopened.title == expected_title
    assert reopened.content == expected_body
    assert len(reopened.content) > PREVIEW_CHARS
    assert reader.record_matches(
        LocalRecordInput(
            source_type="note",
            source_id="shared",
            title=expected_title,
            content=expected_body,
            record_id="rec-shared",
        )
    )
    assert [item.id for item in reader.search(second_token)] == ["rec-shared"]
    assert reader.search(first_token) == []

    assert len(events) == 2
    assert expected_sha in events[-1]["payload_json"]
    assert expected_title in events[-1]["payload_json"]


@pytest.mark.skipif(os.name == "nt", reason="验证 POSIX 跨进程共享锁下的异 record_id 并行性")
def test_cross_process_and_cross_thread_distinct_record_ids_run_concurrently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "local.db"
    LocalStore(db_path, enable_fts=True)

    paused_worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.local_storage import LocalStore\n"
        "store = LocalStore(Path(sys.argv[1]), enable_fts=True)\n"
        "orig = store._upsert_record_row\n"
        "def pause_row(conn, row):\n"
        "    print('PAUSED', flush=True)\n"
        "    sys.stdin.readline()\n"
        "    return orig(conn, row)\n"
        "store._upsert_record_row = pause_row\n"
        "store.upsert_record(source_type='note', source_id='alpha', record_id='rec-proc-a', title='alpha', content='alpha-body')\n"
        "print('DONE', flush=True)\n"
    )
    fast_worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.local_storage import LocalStore\n"
        "store = LocalStore(Path(sys.argv[1]), enable_fts=True)\n"
        "store.upsert_record(source_type='note', source_id='beta', record_id='rec-proc-b', title='beta', content='beta-body')\n"
        "print('DONE', flush=True)\n"
    )

    proc_a = _spawn_python(paused_worker, str(db_path))
    proc_b: subprocess.Popen[str] | None = None
    try:
        assert _readline_with_timeout(proc_a) == "PAUSED"
        proc_b = _spawn_python(fast_worker, str(db_path))
        assert _readline_with_timeout(proc_b, timeout_s=10.0) == "DONE"
        _finish_proc(proc_b)

        assert proc_a.stdin is not None
        proc_a.stdin.write("go\n")
        proc_a.stdin.flush()
        assert "DONE" in _finish_proc(proc_a)
    finally:
        for proc in (proc_a, proc_b):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()

    # 进程内多线程不同 record_id 也必须在 SH 模式下真正并行完成。
    store_a = LocalStore(db_path, enable_fts=True)
    store_b = LocalStore(db_path, enable_fts=True)
    entered_a = threading.Event()
    release_a = threading.Event()
    finished_b = threading.Event()
    errors: list[BaseException] = []
    orig_row_a = store_a._upsert_record_row

    def paused_row_a(conn, row):
        entered_a.set()
        assert release_a.wait(10)
        return orig_row_a(conn, row)

    monkeypatch.setattr(store_a, "_upsert_record_row", paused_row_a)

    t_a = threading.Thread(
        target=lambda: store_a.upsert_record(
            source_type="note", source_id="ta", record_id="rec-thr-a", title="ta", content="ta-body"
        )
    )

    def run_b() -> None:
        try:
            store_b.upsert_record(
                source_type="note", source_id="tb", record_id="rec-thr-b", title="tb", content="tb-body"
            )
        except BaseException as exc:
            errors.append(exc)
        finally:
            finished_b.set()

    t_b = threading.Thread(target=run_b)
    t_a.start()
    try:
        assert entered_a.wait(10)
        t_b.start()
        assert finished_b.wait(5), "distinct record_id thread blocked while another record_id paused"
    finally:
        release_a.set()
        t_a.join(10)
        t_b.join(10)

    assert not errors, errors
    reader = LocalStore(db_path, enable_fts=True)
    for rid, expected in (
        ("rec-proc-a", "alpha-body"),
        ("rec-proc-b", "beta-body"),
        ("rec-thr-a", "ta-body"),
        ("rec-thr-b", "tb-body"),
    ):
        rec = reader.get_record(rid)
        assert rec is not None and rec.content == expected


@pytest.mark.skipif(os.name == "nt", reason="验证 POSIX 跨进程 EX 锁互斥")
def test_cross_process_delete_and_ttl_exclude_same_record_id_upsert(tmp_path: Path) -> None:
    # 场景 1：delete_record 持有 EX 派生锁期间，跨进程同 record_id upsert 必须等待删除完全收尾。
    db_del = tmp_path / "del.db"
    seed = LocalStore(db_del, enable_fts=True)
    seed.upsert_record(
        source_type="note",
        source_id="target",
        record_id="rec-del",
        title="old_secret",
        content="old-secret-body-" + ("S" * (PREVIEW_CHARS + 128)),
    )

    delete_worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.local_storage import LocalStore\n"
        "store = LocalStore(Path(sys.argv[1]), enable_fts=True)\n"
        "orig_unlink = store._unlink_body\n"
        "def pause_unlink(path):\n"
        "    print('PAUSED_DELETE', flush=True)\n"
        "    sys.stdin.readline()\n"
        "    return orig_unlink(path)\n"
        "store._unlink_body = pause_unlink\n"
        "assert store.delete_record('rec-del') is True\n"
        "print('DELETE_DONE', flush=True)\n"
    )
    upsert_worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.local_storage import LocalStore\n"
        "store = LocalStore(Path(sys.argv[1]), enable_fts=True)\n"
        "print('UPSERT_STARTED', flush=True)\n"
        "store.upsert_record(source_type='note', source_id='target', record_id='rec-del', title='fresh_del', content='fresh-after-delete')\n"
        "print('UPSERT_DONE', flush=True)\n"
    )

    p_del = _spawn_python(delete_worker, str(db_del))
    p_ups: subprocess.Popen[str] | None = None
    try:
        assert _readline_with_timeout(p_del) == "PAUSED_DELETE"
        p_ups = _spawn_python(upsert_worker, str(db_del))
        assert _readline_with_timeout(p_ups) == "UPSERT_STARTED"
        assert p_ups.stdout is not None
        ready, _, _ = select.select([p_ups.stdout.fileno()], [], [], 0.3)
        assert not ready, "upsert bypassed exclusive delete_record lock"

        assert p_del.stdin is not None
        p_del.stdin.write("go\n")
        p_del.stdin.flush()
        assert "DELETE_DONE" in _finish_proc(p_del)
        assert "UPSERT_DONE" in _finish_proc(p_ups)
    finally:
        for proc in (p_del, p_ups):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()

    reopened_del = LocalStore(db_del, enable_fts=True)
    rec_del = reopened_del.get_record("rec-del")
    assert rec_del is not None and rec_del.content == "fresh-after-delete"
    assert [item.id for item in reopened_del.search("fresh_del")] == ["rec-del"]

    # 场景 2：prune_derived_records 持有 EX 派生锁期间，跨进程同 record_id upsert 必须等待 TTL 清理完全收尾。
    db_ttl = tmp_path / "ttl.db"
    ttl_store = LocalStore(db_ttl, enable_fts=True)
    ttl_store.upsert_record(
        source_type="subagent_run",
        source_id="run-ttl-1",
        record_id="rec-ttl",
        title="expired_run",
        content="expired-body-content-" + ("E" * (PREVIEW_CHARS + 128)),
        metadata={"status": "done", "completed_at": 1_000_000.0},
    )
    with closing(sqlite3.connect(db_ttl)) as conn, conn:
        conn.execute("UPDATE records SET created_at = 1000000.0, updated_at = 1000000.0")

    ttl_worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.local_storage import LocalStore, records\n"
        "store = LocalStore(Path(sys.argv[1]), enable_fts=True)\n"
        "orig_unlink = records._unlink_derived_file\n"
        "def pause_ttl_unlink(s, root, parts):\n"
        "    print('PAUSED_TTL', flush=True)\n"
        "    sys.stdin.readline()\n"
        "    return orig_unlink(s, root, parts)\n"
        "records._unlink_derived_file = pause_ttl_unlink\n"
        "res = store.prune_derived_records(before=2_000_000.0, protected_refs=())\n"
        "assert 'rec-ttl' in res['deleted_ids']\n"
        "print('TTL_DONE', flush=True)\n"
    )
    fresh_ttl_body = "fresh-after-ttl-" + ("F" * (PREVIEW_CHARS + 128))
    ttl_upsert_worker = (
        "import sys\n"
        "from pathlib import Path\n"
        "from agent_py_agent.agent.local_storage import LocalStore\n"
        "from agent_py_agent.agent.local_storage.models import PREVIEW_CHARS\n"
        "store = LocalStore(Path(sys.argv[1]), enable_fts=True)\n"
        "print('UPSERT_STARTED', flush=True)\n"
        "store.upsert_record(\n"
        "    source_type='subagent_run',\n"
        "    source_id='run-ttl-1',\n"
        "    record_id='rec-ttl',\n"
        "    title='fresh_ttl',\n"
        "    content='fresh-after-ttl-' + ('F' * (PREVIEW_CHARS + 128)),\n"
        "    metadata={'status': 'running'},\n"
        ")\n"
        "print('UPSERT_DONE', flush=True)\n"
    )

    p_ttl = _spawn_python(ttl_worker, str(db_ttl))
    p_ttl_ups: subprocess.Popen[str] | None = None
    try:
        assert _readline_with_timeout(p_ttl) == "PAUSED_TTL"
        p_ttl_ups = _spawn_python(ttl_upsert_worker, str(db_ttl))
        assert _readline_with_timeout(p_ttl_ups) == "UPSERT_STARTED"
        assert p_ttl_ups.stdout is not None
        ready, _, _ = select.select([p_ttl_ups.stdout.fileno()], [], [], 0.3)
        assert not ready, "upsert bypassed exclusive TTL prune lock"

        assert p_ttl.stdin is not None
        p_ttl.stdin.write("go\n")
        p_ttl.stdin.flush()
        assert "TTL_DONE" in _finish_proc(p_ttl)
        assert "UPSERT_DONE" in _finish_proc(p_ttl_ups)
    finally:
        for proc in (p_ttl, p_ttl_ups):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()

    reopened_ttl = LocalStore(db_ttl, enable_fts=True)
    rec_ttl = reopened_ttl.get_record("rec-ttl")
    assert rec_ttl is not None and rec_ttl.content == fresh_ttl_body
    with closing(sqlite3.connect(db_ttl)) as conn:
        row = conn.execute("SELECT content_hash, content_path FROM records WHERE id = ?", ("rec-ttl",)).fetchone()
    assert row is not None
    assert (db_ttl.parent / row[1]).read_text(encoding="utf-8") == fresh_ttl_body
    assert row[0] == hashlib.sha256(fresh_ttl_body.encode("utf-8")).hexdigest()


def test_upsert_failure_after_body_write_preserves_mismatch_and_releases_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "local.db"
    store = LocalStore(db_path, enable_fts=True)
    v1_content = "v1-payload-" + ("X" * (PREVIEW_CHARS + 128))
    v2_content = "v2-payload-" + ("Y" * (PREVIEW_CHARS + 128))
    v3_content = "v3-payload-" + ("Z" * (PREVIEW_CHARS + 128))
    v1_sha = hashlib.sha256(v1_content.encode("utf-8")).hexdigest()
    v2_sha = hashlib.sha256(v2_content.encode("utf-8")).hexdigest()

    v1_input = LocalRecordInput(
        source_type="note",
        source_id="fail-boundary",
        record_id="rec-fail",
        title="v1",
        content=v1_content,
    )
    store.upsert_record(v1_input)

    def fail_sql_row(conn, prepared):
        raise sqlite3.OperationalError("simulated sql failure after body write")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_upsert_record_row", fail_sql_row)
        with pytest.raises(sqlite3.OperationalError, match="simulated sql failure after body write"):
            store.upsert_record(
                source_type="note",
                source_id="fail-boundary",
                record_id="rec-fail",
                title="v2",
                content=v2_content,
            )

    # 内容寻址摘要布局下，SQL 失败时 V1 的 SQL 与正文文件保持完整一致，V2 落在独立摘要文件。
    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute(
            "SELECT title, content_hash, content_path FROM records WHERE id = ?",
            ("rec-fail",),
        ).fetchone()
    assert row is not None
    assert row[0] == "v1"
    assert row[1] == v1_sha
    assert (db_path.parent / row[2]).read_text(encoding="utf-8") == v1_content
    assert store._digest_content_file(v2_sha).read_text(encoding="utf-8") == v2_content
    assert store.record_matches(v1_input)
    assert not store.record_matches(
        LocalRecordInput(
            source_type="note",
            source_id="fail-boundary",
            record_id="rec-fail",
            title="v2",
            content=v2_content,
        )
    )
    assert records._held_record_body_lock_path.get() is None

    # 异常退出后全部锁已归还，后续同 ID 更新可以正常提交并恢复一致。
    recovered = store.upsert_record(
        source_type="note",
        source_id="fail-boundary",
        record_id="rec-fail",
        title="v3",
        content=v3_content,
    )
    assert recovered.title == "v3"
    assert recovered.content == v3_content
    assert store.record_matches(
        LocalRecordInput(
            source_type="note",
            source_id="fail-boundary",
            record_id="rec-fail",
            title="v3",
            content=v3_content,
        )
    )

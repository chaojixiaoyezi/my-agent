"""大记录压缩后存进库：每个读口拿到的都是原文，大小按原文报，退回旧版写出来的也是原文。"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from agent_py_agent.agent.common.json_io import read_json_object_report
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES

KEPT_VIEW = False

_PACKED = sorted(name for name, family in FAMILIES.items() if family.packed)
_SOURCE = Path(kept_files.__file__).resolve().parents[2]


def _place(tmp_path, name):
    family = FAMILIES[name]
    root = tmp_path / "gw" if family.scope == "gateway" else tmp_path / "owners" / "local" / "main"
    root.mkdir(parents=True, exist_ok=True)
    if family.scope == "gateway":
        kept_files.enable_gateway_on_startup(root)
    parts = ["2026-12-24" if part == "*" else part for part in family.relative_dir]
    leaf = f"one{family.filename_suffix}" if family.filename_suffix.startswith(".") else family.filename_suffix
    return root, root.joinpath(*parts, leaf)


def _large(note="一段正文"):
    return json.dumps({"id": "one", "note": note, "rows": [{"n": n, "text": f"第 {n} 行 {note}"} for n in range(400)]},
                      ensure_ascii=False, indent=2).encode()


def _row(root, family):
    with kept_files.read_connection(root, scope=family.scope) as conn:
        return bytes(conn.execute("SELECT body FROM kept_files WHERE family=?", (family.name,)).fetchone()[0])


@pytest.mark.parametrize("name", _PACKED)
def test_every_reader_gets_the_plain_text_and_its_size(tmp_path, name):
    root, path = _place(tmp_path, name)
    family, body = FAMILIES[name], _large()
    kept_files.write(path, body)

    assert len(_row(root, family)) * 3 < len(body)
    assert kept_files.read(path) == body
    whole, info = kept_files.read_with_stat(path)
    assert (whole, info.st_size) == (body, len(body))
    tail, info = kept_files.read_with_stat(path, tail_bytes=100)
    assert (tail, info.st_size) == (body[-100:], len(body))
    assert kept_files.read_with_stat(path, tail_bytes=len(body) * 2)[0] == body
    assert kept_files.read_slice(path, 50, 200) == (body[50:250], 50)
    assert kept_files.read_slice(path, len(body), 200) == (b"", len(body))
    assert kept_files.read_slice(path, len(body) + 1, 200) == (body[:200], 0)
    assert kept_files.stat_file(path).st_size == len(body)
    assert [(leaf, text) for leaf, _mtime, _rev, text in kept_files.list_entries(path.parent, include_body=True)] == [
        (path.name, body)]
    assert [text for *_rest, text in kept_files.list_entries(path.parent)] == [b""]
    assert [size for *_rest, size in kept_files.list_stats(path.parent)] == [len(body)]

    changed = _large("改过的正文")
    assert kept_files.update(path, lambda current: changed if current == body else b"") == changed
    assert kept_files.read(path) == changed


@pytest.mark.parametrize("body", [b"{}", b"", bytes(range(1, 256)), b"\x00kz1 looks packed but is not"])
def test_a_body_that_does_not_shrink_or_looks_packed_comes_back_unchanged(tmp_path, body):
    root, path = _place(tmp_path, "gateway_response")
    kept_files.write(path, body)
    assert kept_files.read(path) == body
    assert kept_files.stat_file(path).st_size == len(body)


def test_a_finished_request_moves_and_is_read_in_batches_as_plain_text(tmp_path):
    root, done = _place(tmp_path, "gateway_request_done")
    failed, body = root / "requests" / "failed" / done.name, _large()
    kept_files.write(done, body)
    kept_files.move(done, failed)
    key = ("gateway_request_failed", failed.name)
    assert kept_files.read(failed) == body
    assert kept_files.read_batch(root, [key])[key][0] == body

    terminal = root / "requests" / "terminal" / done.name
    kept_files.write(terminal, body)
    assert [text for *_rest, text in kept_files.pending_page(root, "gateway_request_terminal")] == [body]


@pytest.mark.parametrize("name", ["gateway_request_done", "user_ws_conv_thread"])
def test_going_back_writes_the_original_bytes(tmp_path, name):
    root, path = _place(tmp_path, name)
    body = _large()
    kept_files.write(path, body, mtime_ns=1_700_000_000_000_000_000)
    kept_files.export_all(root, scope=FAMILIES[name].scope)
    assert path.read_bytes() == body
    assert os.stat(path).st_mtime_ns == 1_700_000_000_000_000_000


def test_a_damaged_packed_record_reads_like_a_damaged_file(tmp_path):
    root, path = _place(tmp_path, "user_ws_conv_thread")
    kept_files.write(path, _large())
    with kept_files.transaction(root, scope="user") as conn:
        conn.execute("UPDATE kept_files SET body=substr(body, 1, 200) WHERE family='user_ws_conv_thread'")
    report = read_json_object_report(path)
    assert report.payload == {}
    assert report.load_error is not None


def test_rows_written_before_packing_are_still_read(tmp_path):
    root, path = _place(tmp_path, "user_runtime_fact_task")
    body = _large()
    kept_files.write(path, b"{}")
    with kept_files.transaction(root, scope="user") as conn:
        conn.execute("UPDATE kept_files SET body=? WHERE family='user_runtime_fact_task'", (body,))
    assert kept_files.read(path) == body
    assert kept_files.stat_file(path).st_size == len(body)


def test_the_size_of_a_large_record_is_known_without_reading_it(tmp_path):
    """工具清单一份近一兆，每句话都要核对它在不在、长度对不对：只看开头写着的长度，正文一页也不读。"""
    _root, path = _place(tmp_path, "user_tool_manifest")
    body = os.urandom(300_000)
    kept_files.write(path, body)
    ref = kept_files.active_ref(path)
    asked = []
    with kept_files.transaction(ref.root, scope="user") as conn:
        conn.set_trace_callback(asked.append)
        assert kept_files.body_size(conn, ref) == len(body)
        conn.set_trace_callback(None)
        with pytest.raises(ValueError, match="blobopen"):
            conn.blobopen("kept_files", "body", 1)
    assert not [sql for sql in asked if "substr" in sql], "substr 会把整条正文读进来"
    kept_files.remove(path)
    with kept_files.read_connection(ref.root, scope="user") as conn:
        assert kept_files.body_size(conn, ref) is None


def test_only_known_places_read_stored_bodies_directly():
    """库里那一栏可能是压过的：新的直接查询要么走 kept_files 的读口，要么自己还原，并登记在这里。"""
    plain_only = {  # 只查从不压缩的类
        "agent/adapter/delivery.py", "agent/adapter/host_delivery_settlement.py", "agent/adapter/ingress_index.py",
        "agent/adapter/lifecycle_records.py", "agent/conversation/guidance_pending_index.py",
        "agent/gateway_parts/request_ready_index.py", "agent/user_space/fr_export_fc_d.py",
        "agent/user_space/fr_export_fc_e.py",
    }
    unpacks = {
        "agent/conversation/store_ledger_retention.py", "agent/conversation/store_threads.py",
        "agent/gateway_parts/recovery.py",
        "agent/memory_store/retention_scan.py", "agent/observability/message_stage_timeline.py",
        "agent/user_space/context_bundle.py", "agent/user_space/kept_files.py",
    }
    # 查的是自己的等候表，放进去和取出来都在那个文件里
    own_table = {"agent/local_storage/waiting_rows.py", "agent/observability/waiting_rounds.py"}
    # 从坏掉的网关库里原样取出来，交给 kept_files.put_back_rows 还原、核对以后再放回去
    hands_over = {"agent/user_space/gateway_db_rescue.py"}
    # 只问还原以后有多大：size_sql 看开头写着的长度，正文不取出来
    asks_size = {"agent/user_space/storage_handoff.py"}
    query = re.compile(r"SELECT\b[^;]{0,400}?\bbody\b[^;]{0,400}?\bkept_files\b", re.S)
    found = {
        path.relative_to(_SOURCE).as_posix()
        for folder in ("agent", "cli") for path in (_SOURCE / folder).rglob("*.py")
        if query.search(path.read_text(encoding="utf-8"))
    }
    assert found == plain_only | asks_size | unpacks | own_table | hands_over
    assert all(".plain(" in (_SOURCE / name).read_text(encoding="utf-8") for name in unpacks)
    assert all("unpack(" in (_SOURCE / name).read_text(encoding="utf-8") for name in own_table)


def test_no_product_code_switches_writing_off_for_the_whole_process():
    """能不能写库是整个进程共用的开关；某一次只读查看只用 readonly_probe_scope，管自己这个人、这个线程。"""
    users = {
        path.relative_to(_SOURCE).as_posix()
        for folder in ("agent", "cli") for path in (_SOURCE / folder).rglob("*.py")
        if "writable_process_scope(False)" in path.read_text(encoding="utf-8")
    }
    assert users == set()

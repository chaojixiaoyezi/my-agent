"""网关库里满七天的请求整组归档进按天的段文件：读口照旧、中断不丢、改动不漏、导得回 1208。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, nullcontext
from pathlib import Path

import pytest

from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts import (
    kept_archive,
    permission_bridge,
    runtime_file_retention,
)
from agent_py_agent.agent.gateway_parts import owner_retention as archive
from agent_py_agent.agent.gateway_parts.io import read_json_file, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery import (
    _commit_gateway_terminal_request,
    _terminal_gateway_request_payload,
    gateway_terminal_projection_folder,
    mark_gateway_terminal_projection_complete,
)
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskExecutionOptions
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import kept_export

DAY = 86400


def _consumed_receipt(paths, key, consumed_at):
    prepared = {"id": key, "kind": "ask", "goal": f"hello-{key}", "metadata": {"client_input_digest": f"digest-{key}"}}
    receipt = delivery.GatewayInputReceipt(
        key, f"digest-{key}", f"msg-{key}", "consumed", prepared, delivery._prepared_payload_digest(prepared),
        f"guide-{key}", updated_at=consumed_at,
    ).to_dict()
    write_json_file_atomic(delivery.gateway_input_receipt_path(paths, key), receipt)
    return receipt


def _seed_settled_request(
    paths,
    key: str,
    *,
    ended_at: float,
    settlement_pending: bool = False,
    with_input_receipt: bool = True,
    with_chunk: bool = True,
    sealed_chunk_replay: bool = True,
):
    response = {
        "id": key,
        "ok": True,
        "status": "done",
        "ended_at": ended_at,
        "output": f"answer-{key}",
    }
    submitted = {"id": key, "user_id": "u-g141", "prompt": f"hello-{key}"}
    if sealed_chunk_replay:
        submitted.update(GatewayAskExecutionOptions(sealed_chunk_replay=True).to_payload())
    folder = gateway_terminal_projection_folder(paths, response)
    _commit_gateway_terminal_request(paths, paths.processing / f"{key}.json", folder, key,
                                     _terminal_gateway_request_payload(key, submitted, response))
    payload = read_json_file(paths.terminal / f"{key}.json")
    write_json_file_atomic(paths.responses / f"{key}.json", response)
    mark_gateway_terminal_projection_complete(paths, key, response, settlement_pending=settlement_pending)
    chunk_bytes = b'{"event":"delta","text":"chunk-line"}\n'
    if with_chunk:
        kept_files.write(folder / f"{key}.chunks.jsonl", chunk_bytes, mtime_ns=int(ended_at * 1_000_000_000))
    input_receipt = _consumed_receipt(paths, key, ended_at) if with_input_receipt else None
    return payload, response, input_receipt, chunk_bytes


def _paths(tmp_path, owner_rel="owners/local/main"):
    root = tmp_path / owner_rel / "workspace/runtime/services/gateway"
    root.mkdir(parents=True, mode=0o700)
    return gateway_paths_from_root(root)


def _slice(paths, now, **options):
    report = runtime_file_retention.compact_legacy_gateway_terminal_slice(
        paths, now=now, max_ms=20_000, unlink_grace_seconds=0, **options,
    )
    assert report["errors"] == []
    return report


def _restart(paths):
    """网关重启：内存里记的都没了，盘上的照旧。"""
    kept_files.close_connections(paths.root)
    kept_archive._ROUNDS.clear()


def _member_paths(paths, key):
    return (paths.terminal / f"{key}.json", paths.done / f"{key}.json", paths.responses / f"{key}.json",
            paths.root / "projection_state/terminal_complete" / f"{key}.json",
            paths.done / f"{key}.chunks.jsonl", paths.root / "input_receipts" / f"{key}.json")


def _segments(paths):
    return sorted((paths.root / "archive" / "segments").glob("*.jsonl"))


def _assert_readable(paths, key, seeded):
    payload, response, receipt, chunk_bytes = seeded
    assert archive.gateway_terminal_exists(paths, f"{key}.json") is True
    assert read_json_file(paths.terminal / f"{key}.json") == payload
    assert read_json_file(paths.done / f"{key}.json") == payload
    assert read_json_file(paths.responses / f"{key}.json") == response
    assert archive.lookup_sealed_receipt(paths, f"requests/done/{key}.chunks.jsonl") == chunk_bytes
    if receipt is not None:
        stored = runtime_file_retention.lookup_runtime_file(paths, "input_receipts", f"{key}.json")
        assert json.loads(stored.read_bytes()) == receipt


@pytest.mark.parametrize("owner_rel", ["owners/local/main", "owners/providers/feishu/users/u-feishu"])
def test_an_aged_request_moves_to_the_day_segment_and_stays_readable(tmp_path, owner_rel):
    now = time.time()
    paths = _paths(tmp_path, owner_rel)
    seeded = _seed_settled_request(paths, "req-aged", ended_at=now - 8 * DAY)
    report = _slice(paths, now)
    assert report["complete"] and report["packed"] == 6 and report["unlinked"] == 6
    assert not any(kept_files.exists(path) for path in _member_paths(paths, "req-aged"))
    assert len(_segments(paths)) == 1
    # 归档只多出一个段文件，不另开数据库
    assert not list((paths.root / "archive").glob("*.sqlite3"))
    _assert_readable(paths, "req-aged", seeded)
    _restart(paths)
    _assert_readable(paths, "req-aged", seeded)


def test_death_between_segment_and_commit_loses_nothing(tmp_path, monkeypatch):
    now = time.time()
    paths = _paths(tmp_path)
    seeded = _seed_settled_request(paths, "req-crash", ended_at=now - 8 * DAY)

    class Killed(BaseException):
        pass

    def killed(*_args):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(kept_files, "revisions", killed)
        with pytest.raises(Killed):
            _slice(paths, now)
    assert len(_segments(paths)) == 1
    assert all(kept_files.exists(path) for path in _member_paths(paths, "req-crash"))
    _restart(paths)
    assert archive.lookup_sealed_receipt(paths, "requests/terminal/req-crash.json") is None
    assert _slice(paths, now)["unlinked"] == 6
    _assert_readable(paths, "req-crash", seeded)
    # 登记表连库一起丢了：照段文件重新登记，没提交过的那几帧不算
    with kept_files.transaction(paths.root) as conn:
        conn.execute("DELETE FROM gw_seg_files")
        conn.execute("DELETE FROM gw_seg_scan")
    _restart(paths)
    _assert_readable(paths, "req-crash", seeded)
    with kept_files.read_connection(paths.root) as conn:
        assert conn.execute("SELECT COUNT(*) FROM gw_seg_files").fetchone()[0] == 6


def test_a_request_changed_while_packing_stays_whole(tmp_path, monkeypatch):
    now = time.time()
    paths = _paths(tmp_path)
    _seed_settled_request(paths, "req-busy", ended_at=now - 8 * DAY)
    quiet = _seed_settled_request(paths, "req-quiet", ended_at=now - 8 * DAY)
    changed = {"id": "req-busy", "ok": True, "status": "done", "ended_at": now - 8 * DAY, "output": "changed"}
    append = kept_archive._append

    def append_then_change(*args):
        place = append(*args)
        write_json_file_atomic(paths.responses / "req-busy.json", changed)
        return place

    monkeypatch.setattr(kept_archive, "_append", append_then_change)
    report = _slice(paths, now)
    assert report["unlinked"] == 6 and report["skipped"] == 1
    assert all(kept_files.exists(path) for path in _member_paths(paths, "req-busy"))
    assert read_json_file(paths.responses / "req-busy.json") == changed
    _assert_readable(paths, "req-quiet", quiet)


def test_young_unsettled_and_running_requests_are_untouched(tmp_path):
    now = time.time()
    aged = now - 8 * DAY
    paths = _paths(tmp_path)
    _seed_settled_request(paths, "req-young", ended_at=now - DAY)
    _seed_settled_request(paths, "req-unsettled", ended_at=aged, settlement_pending=True, with_input_receipt=False)
    _seed_settled_request(paths, "req-inflight", ended_at=aged)
    write_json_file_atomic(paths.processing / "req-inflight.json",
                           {"id": "req-inflight", "status": "processing", "user_id": "u", "prompt": "busy"})
    write_json_file_atomic(paths.inbox / "req-pending.json",
                           {"id": "req-pending", "status": "pending", "user_id": "u", "prompt": "wait"})
    report = _slice(paths, now)
    assert report["complete"] and not report["packed"] and not report["unlinked"]
    for key in ("req-young", "req-unsettled", "req-inflight"):
        assert kept_files.exists(paths.terminal / f"{key}.json")
        assert kept_files.exists(paths.responses / f"{key}.json")
    assert kept_files.exists(paths.processing / "req-inflight.json")
    assert kept_files.exists(paths.inbox / "req-pending.json")
    assert not (paths.root / "archive").exists()


def test_records_whose_final_record_was_archived_earlier_follow_it(tmp_path):
    """旧版在请求结束时就把终态和答复归了档，展示、确认、进度流和回执留到满期：换新版后跟着归档。"""
    now = time.time()
    paths = _paths(tmp_path)
    seeded = _seed_settled_request(paths, "req-old", ended_at=now - 8 * DAY)
    early = [paths.terminal / "req-old.json", paths.responses / "req-old.json"]
    found = {path: kept_files.read_with_stat(path) for path in early}
    runtime_file_retention._publish(
        paths, [(path.parent.relative_to(paths.root).as_posix(), path.name, raw, info.st_mtime_ns)
                for path, (raw, info) in found.items()],
        legacy=False, now=now - 8 * DAY, period="day", max_bytes=1 << 26,
    )
    for path in early:
        kept_files.remove(path)
    for path in _member_paths(paths, "req-old"):
        if path not in early:
            kept_files.write(path, kept_files.read(path), mtime_ns=int((now - 8 * DAY) * 1e9))
    # 没有终态、归档里也找不到的答复，留给原请求的恢复
    kept_files.write(paths.responses / "req-orphan.json", b"{}", mtime_ns=int((now - 8 * DAY) * 1e9))
    assert _slice(paths, now)["unlinked"] == 4
    assert not any(kept_files.exists(path) for path in _member_paths(paths, "req-old"))
    _assert_readable(paths, "req-old", seeded)
    assert kept_files.exists(paths.responses / "req-orphan.json")


def test_an_unreadable_receipt_stays_and_the_rest_of_its_request_is_archived(tmp_path):
    now = time.time()
    paths = _paths(tmp_path)
    payload, response, _, chunk_bytes = _seed_settled_request(paths, "req-odd", ended_at=now - 8 * DAY)
    receipt = paths.root / "input_receipts" / "req-odd.json"
    kept_files.write(receipt, b'{"schema": "a later version"}', mtime_ns=int((now - 8 * DAY) * 1e9))
    assert _slice(paths, now)["unlinked"] == 5
    assert kept_files.read(receipt) == b'{"schema": "a later version"}'
    _assert_readable(paths, "req-odd", (payload, response, None, chunk_bytes))


def test_nothing_moves_without_the_permission_to_clean_up(tmp_path):
    now = time.time()
    paths = _paths(tmp_path)
    _seed_settled_request(paths, "req-hold", ended_at=now - 8 * DAY)
    assert _slice(paths, now, allow_unlink=False)["packed"] == 0
    _restart(paths)
    assert _slice(paths, now, unlink_guard=lambda _remaining: nullcontext(False))["packed"] == 0
    assert all(kept_files.exists(path) for path in _member_paths(paths, "req-hold"))
    assert not _segments(paths)


def test_a_finished_round_rests_for_an_hour_and_then_continues(tmp_path):
    now = time.time()
    paths = _paths(tmp_path)
    _seed_settled_request(paths, "req-first", ended_at=now - 8 * DAY)
    assert _slice(paths, now)["unlinked"] == 6
    _seed_settled_request(paths, "req-second", ended_at=now - 8 * DAY)
    assert _slice(paths, now + 60)["scanned_entries"] == 0
    assert _slice(paths, now + 3601)["unlinked"] == 6
    assert len(_segments(paths)) == 1


def test_the_work_of_a_round_does_not_grow_with_the_records_of_the_week(tmp_path):
    now = time.time()
    statements = {}
    for label, young in (("small", 50), ("large", 10_000)):
        paths = _paths(tmp_path / label)
        for number in range(4):
            _seed_settled_request(paths, f"aged-{number}", ended_at=now - 8 * DAY)
        with kept_files.transaction(paths.root, durable=False) as conn:
            conn.executemany(
                "INSERT INTO kept_files(family,key,body,mtime_ns,revision,pending) VALUES(?,?,?,?,1,0)",
                [("gateway_request_terminal", f"young-{number:05d}.json", b"{}", int((now - DAY) * 1e9) + number)
                 for number in range(young)],
            )
        _restart(paths)
        seen = []
        with kept_files.read_connection(paths.root) as conn:
            pooled = conn
        pooled.set_trace_callback(seen.append)
        assert _slice(paths, now)["unlinked"] == 24
        pooled.set_trace_callback(None)
        statements[label] = len(seen)
        with closing(sqlite3.connect(kept_files.db_path_for_root(paths.root))) as conn:
            plan = conn.execute(
                "EXPLAIN QUERY PLAN SELECT mtime_ns, key FROM kept_files INDEXED BY idx_kept_files_terminal_time "
                "WHERE family = 'gateway_request_terminal' AND pending = 0 AND mtime_ns < 9 AND (mtime_ns, key) > (0, '') "
                "ORDER BY mtime_ns, key LIMIT 32").fetchall()
        assert "SCAN" not in str(plan) and "TEMP B-TREE" not in str(plan), plan
    assert 0 < statements["large"] <= statements["small"] + 5, statements


def test_export_to_1208_keeps_archived_and_live_requests(tmp_path):
    now = time.time()
    paths = _paths(tmp_path)
    seeded = _seed_settled_request(paths, "req-aged", ended_at=now - 8 * DAY)
    young, young_response, _, _ = _seed_settled_request(paths, "req-young", ended_at=now - DAY)
    assert _slice(paths, now)["unlinked"] == 6
    assert kept_export.export_gateway(paths.root)
    assert json.loads((paths.terminal / "req-young.json").read_text()) == young
    assert json.loads((paths.responses / "req-young.json").read_text()) == young_response
    assert not (paths.terminal / "req-aged.json").exists()
    with closing(sqlite3.connect(paths.root / "archive" / "terminal-segments.sqlite3")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM files WHERE name LIKE 'req-aged.%'").fetchone()[0] == 6
    _assert_readable(paths, "req-aged", seeded)


@pytest.mark.parametrize("mark", [1, 2])
def test_a_request_marked_as_unfinished_while_packing_stays_whole(tmp_path, monkeypatch, mark):
    now = time.time()
    paths = _paths(tmp_path)
    seeded = _seed_settled_request(paths, "req-marked", ended_at=now - 8 * DAY)
    append = kept_archive._append

    def marked_meanwhile(*args):
        with kept_files.transaction(paths.root) as conn:  # 恢复线程只改标记，记录的版本不变
            conn.execute("UPDATE kept_files SET pending = ? WHERE family = 'gateway_request_terminal'", (mark,))
        return append(*args)

    with monkeypatch.context() as patch:
        patch.setattr(kept_archive, "_append", marked_meanwhile)
        report = _slice(paths, now)
    assert report["unlinked"] == 0 and report["skipped"] == 1
    assert all(kept_files.exists(path) for path in _member_paths(paths, "req-marked"))
    with kept_files.transaction(paths.root) as conn:
        assert conn.execute("SELECT pending FROM kept_files WHERE family = 'gateway_request_terminal'").fetchone()[0] == mark
        conn.execute("UPDATE kept_files SET pending = 0 WHERE family = 'gateway_request_terminal'")
    _restart(paths)
    assert _slice(paths, now)["unlinked"] == 6
    _assert_readable(paths, "req-marked", seeded)


def test_a_stream_an_old_approval_still_reads_stays_until_it_is_settled(tmp_path):
    now = time.time()
    paths = _paths(tmp_path)
    seeded = _seed_settled_request(paths, "req-asked", ended_at=now - 8 * DAY)
    stream = paths.done / "req-asked.chunks.jsonl"
    bucket = permission_bridge._approval_bucket(paths.done, "req-asked")
    bucket.mkdir(parents=True, mode=0o700)
    approval = bucket / f"{'a' * 24}.json"
    write_json_file_atomic(approval, {"request_id": "req-asked", "state": "requested"})
    assert _slice(paths, now)["unlinked"] == 5
    assert kept_files.read(stream) == seeded[3]
    _restart(paths)
    assert _slice(paths, now)["unlinked"] == 0
    write_json_file_atomic(approval, {"request_id": "req-asked", "state": "consumed", "expires_at": now - DAY})
    _restart(paths)
    assert _slice(paths, now)["unlinked"] == 1
    _assert_readable(paths, "req-asked", seeded)


@pytest.mark.parametrize("raw", [b"[]", b"3", b'{"state": 1, "prepared_request": []}'])
def test_a_receipt_of_another_shape_does_not_stop_the_page(tmp_path, raw):
    now = time.time()
    paths = _paths(tmp_path)
    _seed_settled_request(paths, "req-a", ended_at=now - 9 * DAY)
    _seed_settled_request(paths, "req-b", ended_at=now - 8 * DAY)
    kept_files.write(paths.root / "input_receipts/req-a.json", raw)
    report = _slice(paths, now)
    assert report["complete"] and report["unlinked"] == 11
    assert kept_files.read(paths.root / "input_receipts/req-a.json") == raw


def test_an_interrupted_way_back_can_be_finished(tmp_path, monkeypatch):
    now = time.time()
    paths = _paths(tmp_path)
    _seed_settled_request(paths, "req-aged", ended_at=now - 8 * DAY)
    _seed_settled_request(paths, "req-young", ended_at=now - DAY)
    assert _slice(paths, now)["unlinked"] == 6
    index = paths.root / "archive" / "terminal-segments.sqlite3"

    def archived():
        with closing(sqlite3.connect(index)) as conn:
            return conn.execute("SELECT COUNT(*) FROM files WHERE name LIKE 'req-aged.%'").fetchone()[0]

    with monkeypatch.context() as patch:
        patch.setattr(kept_files, "export_all", lambda *_args, **_options: (_ for _ in ()).throw(OSError("killed")))
        with pytest.raises(OSError, match="killed"):
            kept_export.export_gateway(paths.root)
    assert archived() == 6
    assert kept_export.export_gateway(paths.root)
    assert archived() == 6 and (paths.terminal / "req-young.json").is_file()


def test_the_offline_tool_hands_over_the_index_of_the_archive(tmp_path):
    now = time.time()
    paths = _paths(tmp_path)
    _seed_settled_request(paths, "req-aged", ended_at=now - 8 * DAY)
    assert _slice(paths, now)["unlinked"] == 6
    kept_files.write(tmp_path / "owners/local/main/data/context/calibration.json", b"{}")
    kept_files.close_connections()
    result = subprocess.run(
        [sys.executable, "-m", "agent_py_agent.cli.prepare_runtime_db_rollback", "--owner-home",
         str(tmp_path / "owners/local/main"), "--gateway-root", str(paths.root), "--apply"],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, check=False, timeout=60,
    )
    assert result.stdout, result.stderr
    receipt = json.loads(result.stdout)
    assert receipt["state"] == "ready", json.dumps(receipt, ensure_ascii=False)
    with closing(sqlite3.connect(paths.root / "archive" / "terminal-segments.sqlite3")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM files WHERE name LIKE 'req-aged.%'").fetchone()[0] == 6
    assert kept_export.count_gateway(paths.root) == (0, 0)

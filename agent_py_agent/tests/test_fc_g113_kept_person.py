"""g113: 每个人的小文件由他自己的 runtime.db 保管，并补齐切换、并发版本、回退与抢救。"""
from __future__ import annotations

import builtins
import errno
import json
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.model import context_calibration_carry as cal_carry
from agent_py_agent.agent.common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
    write_private_json_file_atomic,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.memory_archive import compact as archive_compact
from agent_py_agent.agent.memory_archive import tokens as archive_tokens
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.salvage import recover_runtime_database
from agent_py_agent.agent.runtime_db.schema import runtime_db_identity
from agent_py_agent.agent.user_space import kept_files, owner_maintenance
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.kept_file_families import (
    FAMILIES,
    KeptFileFamily,
    resolve_kept_dir,
    resolve_kept_path,
)
from agent_py_agent.cli import prepare_runtime_db_rollback


def _owner_root(tmp_path: Path, rel: str = "owners/local/alice") -> Path:
    root = tmp_path / "home" / Path(rel)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _wildcard_families() -> Mapping[str, KeptFileFamily]:
    return MappingProxyType({
        **FAMILIES,
        "user_ws_threads": KeptFileFamily(
            name="user_ws_threads",
            scope="user",
            relative_dir=("workspace", "runtime", "workspaces", "*", "conversations", "samples"),
            filename_suffix=".json",
        ),
    })


def test_owner_path_recognition_wildcard_and_paginated_listing(tmp_path, monkeypatch):
    fams = _wildcard_families()
    local_p = tmp_path / "home" / "owners" / "local" / "alice"
    feishu_u = tmp_path / "home" / "owners" / "providers" / "feishu" / "users" / "ou_123"
    feishu_g = tmp_path / "home" / "owners" / "providers" / "feishu" / "groups" / "oc_456"

    def forbid_fs(*_a, **_kw):
        raise AssertionError("path recognition must not make filesystem syscalls")

    with monkeypatch.context() as mp:
        for fn in ("stat", "lstat", "open", "scandir", "listdir"):
            mp.setattr(os, fn, forbid_fs)
        r1 = resolve_kept_path(local_p / "data" / "context" / "calibration.json", families=fams)
        assert r1 is not None and r1.root == local_p and r1.family.name == "user_context_calibration"
        assert r1.key == "calibration.json"
        assert resolve_kept_path(local_p / "data" / "context" / "other.json", families=fams) is None

        r2 = resolve_kept_path(feishu_u / "memory_archive" / "tokens" / "myagent.json", families=fams)
        assert r2 is not None and r2.root == feishu_u and r2.family.name == "user_token_ledger"
        assert r2.key == "myagent.json"

        r3 = resolve_kept_path(
            feishu_g / "workspace" / "runtime" / "workspaces" / "ws1" / "conversations" / "samples" / "t9.json",
            families=fams,
        )
        assert r3 is not None and r3.root == feishu_g and r3.key == "ws1/t9.json"

        # 子代理 task_local 目录不在个人根相对路径上，绝不能误判成新的根
        subagent_tok = local_p / "runs" / "2026-12-23" / "r1" / "work" / "memory_archive" / "tokens" / "myagent.json"
        assert resolve_kept_path(subagent_tok, families=fams) is None
        assert resolve_kept_dir(feishu_g / "workspace" / "runtime" / "workspaces" / "ws1" / "conversations" / "samples", families=fams) == (
            feishu_g,
            fams["user_ws_threads"],
        )

    feishu_g.mkdir(parents=True)
    ws1_dir = feishu_g / "workspace" / "runtime" / "workspaces" / "ws1" / "conversations" / "samples"
    ws2_dir = feishu_g / "workspace" / "runtime" / "workspaces" / "ws2" / "conversations" / "samples"
    try:
        with kept_files.writable_process_scope():
            for idx in range(7):
                kept_files.write(ws1_dir / f"t{idx:02d}.json", f'{{"i":{idx}}}'.encode(), families=fams)
            kept_files.write(ws2_dir / "other.json", b'{"ws":2}', families=fams)
            assert kept_files.listing(ws1_dir, "*.json", page_size=3, families=fams) == tuple(
                f"t{idx:02d}.json" for idx in range(7)
            )
            assert kept_files.listing(ws2_dir, "*.json", page_size=2, families=fams) == ("other.json",)
            with monkeypatch.context() as mp:
                mp.setattr(kept_files, "FAMILIES", fams)
                from agent_py_agent.agent.user_space import kept_file_families as kff_mod

                mp.setattr(kff_mod, "FAMILIES", fams)
                t0 = kept_files.change_token(ws1_dir, families=fams)
                assert isinstance(t0, int) and t0 >= 8
                kept_files.write(ws1_dir / "t00.json", b'{"i":99}', families=fams)
                t1 = kept_files.change_token(ws1_dir, families=fams)
                assert t1 == t0 + 1
    finally:
        kept_files.close_connections(feishu_g, scope="user")


@pytest.mark.parametrize("kill_stage", ["after_import", "after_marker", "before_unlink"])
def test_crash_mid_switch_no_loss_no_duplicates(tmp_path, kill_stage):
    owner = _owner_root(tmp_path)
    tok_dir = owner / "memory_archive" / "tokens"
    tok_dir.mkdir(parents=True)
    expected: dict[Path, tuple[bytes, int]] = {}
    for idx in range(3):
        p = tok_dir / f"s{idx}.json"
        raw = json.dumps({"session_id": f"s{idx}", "turn_count": idx + 1}).encode("utf-8")
        p.write_bytes(raw)
        (tok_dir / f"s{idx}.json.lock").write_bytes(b"")
        mtime = 1_710_000_000_000_000_000 + idx * 1000
        os.utime(p, ns=(mtime, mtime))
        expected[p] = (raw, p.stat().st_mtime_ns)

    script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES

owner = Path(sys.argv[1])
stage = sys.argv[2]
fam = FAMILIES["user_token_ledger"]
with kept_files.writable_process_scope():
    if stage == "after_import":
        kept_files.switch_family(owner, fam, _crash_hook=lambda step: os._exit(99) if step == "after_import" else None)
    elif stage == "after_marker":
        kept_files.switch_family(owner, fam, _crash_hook=lambda step: os._exit(99) if step == "after_marker" else None)
    elif stage == "before_unlink":
        kept_files.switch_family(owner, fam, _crash_hook=lambda step: os._exit(99) if step == "before_unlink" else None)
"""
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run([sys.executable, "-c", script, str(owner), kill_stage], cwd=repo_root, check=False)
    assert proc.returncode == 99

    try:
        with kept_files.writable_process_scope():
            for path, (raw, mtime_ns) in expected.items():
                assert kept_files.active_ref(path) is not None
                assert kept_files.read(path) == raw
                assert kept_files.stat(path).st_mtime_ns == mtime_ns
                assert not path.exists()
                assert not path.with_name(path.name + ".lock").exists()
        repo = RuntimeRepository(owner / "runtime.db")
        with repo._runtime_connection() as conn:
            cnt = conn.execute("SELECT COUNT(*) FROM kept_files WHERE family='user_token_ledger'").fetchone()[0]
            assert cnt == 3
            fam_row = conn.execute("SELECT enabled FROM kept_families WHERE family='user_token_ledger'").fetchone()
            assert fam_row is not None and int(fam_row[0]) == 1
    finally:
        kept_files.close_connections(owner, scope="user")


def test_concurrent_write_during_first_touch_switch_no_loss(tmp_path):
    owner = _owner_root(tmp_path)
    tok_dir = owner / "memory_archive" / "tokens"
    tok_dir.mkdir(parents=True)
    for idx in range(8):
        (tok_dir / f"old-{idx}.json").write_bytes(json.dumps({"v": idx}).encode("utf-8"))

    start_barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def reader_switcher() -> None:
        try:
            with kept_files.writable_process_scope():
                start_barrier.wait(timeout=5)
                assert kept_files.active_ref(tok_dir / "old-0.json") is not None
                assert json.loads(kept_files.read(tok_dir / "old-0.json")) == {"v": 0}
        except BaseException as exc:
            errors.append(exc)

    def concurrent_writer() -> None:
        try:
            with kept_files.writable_process_scope():
                start_barrier.wait(timeout=5)
                write_private_json_file_atomic(tok_dir / "live-new.json", {"v": 999})
                write_private_json_file_atomic(tok_dir / "old-1.json", {"v": 101})
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=reader_switcher)
    t2 = threading.Thread(target=concurrent_writer)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    try:
        assert errors == []
        with kept_files.writable_process_scope():
            assert json.loads(kept_files.read(tok_dir / "live-new.json")) == {"v": 999}
            assert json.loads(kept_files.read(tok_dir / "old-1.json")) == {"v": 101}
            for idx in (0, 2, 3, 4, 5, 6, 7):
                assert json.loads(kept_files.read(tok_dir / f"old-{idx}.json")) == {"v": idx}
                assert not (tok_dir / f"old-{idx}.json").exists()
    finally:
        kept_files.close_connections(owner, scope="user")


def test_two_processes_concurrent_modify_second_gets_blocking_io_error(tmp_path):
    owner = _owner_root(tmp_path)
    cal_path = owner / "data" / "context" / "calibration.json"
    tok_path = owner / "memory_archive" / "tokens" / "other.json"
    repo_root = Path(__file__).resolve().parents[2]
    try:
        with kept_files.writable_process_scope():
            write_private_json_file_atomic(cal_path, {"v": 1})
            with locked_json_path(cal_path):
                first = read_json_object_report(cal_path).payload
                assert first == {"v": 1}

                # 证明 _locked_json_path 并未整段占着 runtime.db 写事务：另一线程/另一进程此刻都能写 runtime.db
                other_err: list[BaseException] = []

                def write_other_family() -> None:
                    try:
                        with kept_files.writable_process_scope():
                            kept_files.write(tok_path, b'{"ok":true}')
                    except BaseException as exc:
                        other_err.append(exc)

                helper = threading.Thread(target=write_other_family)
                helper.start()
                helper.join(timeout=5)
                assert other_err == []

                sub_code = """
import sys
from pathlib import Path
from agent_py_agent.agent.common.json_io import locked_json_path, read_json_object_report, write_json_file_atomic_unlocked
from agent_py_agent.agent.user_space import kept_files

cal = Path(sys.argv[1])
with kept_files.writable_process_scope():
    with locked_json_path(cal):
        cur = read_json_object_report(cal).payload
        cur["v"] = 2
        write_json_file_atomic_unlocked(cal, cur)
kept_files.close_connections(cal.parents[2], scope="user")
"""
                proc = subprocess.run([sys.executable, "-c", sub_code, str(cal_path)], cwd=repo_root, check=False)
                assert proc.returncode == 0

                with pytest.raises(BlockingIOError):
                    write_json_file_atomic_unlocked(cal_path, {"v": 3})

            assert read_json_object_report(cal_path).payload == {"v": 2}
            kept_files.update(
                cal_path,
                lambda raw: json.dumps({"v": json.loads(raw)["v"] + 10}).encode("utf-8"),
            )
            assert json.loads(kept_files.read(cal_path)) == {"v": 12}
    finally:
        kept_files.close_connections(owner, scope="user")


def test_corrupt_runtime_db_salvage_preserves_kept_rows(tmp_path):
    owner = _owner_root(tmp_path)
    cal_path = owner / "data" / "context" / "calibration.json"
    tok_path = owner / "memory_archive" / "tokens" / "myagent.json"
    db_path = owner / "runtime.db"
    try:
        with kept_files.writable_process_scope():
            kept_files.write(cal_path, b'{"schema":"cal","v":7}', mtime_ns=123456789)
            kept_files.write(tok_path, b'{"session_id":"myagent","turn_count":3}', mtime_ns=987654321)
        kept_files.close_connections(owner, scope="user")

        # 制造非 kept 表索引页损坏并切回主文件，触发 recover_runtime_database 逐表按 rowid 抢救
        raw_conn = sqlite3.connect(db_path)
        try:
            raw_conn.execute("INSERT INTO tasks(task_id, owner_id, created_at, updated_at) VALUES ('t1','local/alice',1.0,1.0)")
            raw_conn.commit()
            raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            idx_page = raw_conn.execute(
                "SELECT rootpage FROM sqlite_master WHERE type='index' AND name='idx_tasks_owner' OR type='index' LIMIT 1"
            ).fetchone()[0]
            page_size = raw_conn.execute("PRAGMA page_size").fetchone()[0]
        finally:
            raw_conn.close()

        data = bytearray(db_path.read_bytes())
        offset = (int(idx_page) - 1) * int(page_size)
        data[offset:offset + 64] = b"\xff" * 64
        db_path.write_bytes(bytes(data))

        report = recover_runtime_database(db_path, expected_identity=runtime_db_identity(db_path))
        assert report["status"] in {"recovered", "healthy"}

        assert kept_files.read(cal_path) == b'{"schema":"cal","v":7}'
        assert kept_files.stat(cal_path).st_mtime_ns == 123456789
        assert kept_files.read(tok_path) == b'{"session_id":"myagent","turn_count":3}'
        assert kept_files.change_token(tok_path.parent) >= 1
    finally:
        kept_files.close_connections(owner, scope="user")


def test_rollback_export_1208_readable_and_reupgrade_mtime_resolution(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    gw = tmp_path / "gw"
    gw.mkdir()
    cal_path = owner / "data" / "context" / "calibration.json"
    tok_path = owner / "memory_archive" / "tokens" / "myagent.json"
    gw_resp = gw / "responses" / "req-1.json"

    try:
        kept_files.enable_gateway_on_startup(gw)
        with kept_files.writable_process_scope():
            kept_files.write(gw_resp, b'{"id":"req-1","ok":true}', mtime_ns=1_700_000_000_000_000_000)
            kept_files.write(cal_path, b'{"schema":"owner_context_calibration.v1","entries":{"k":{"raw_estimated_tokens":5000,"provider_input_tokens":4000,"observed_at":1.0}}}', mtime_ns=1_700_000_001_000_000_000)
            kept_files.write(tok_path, b'{"session_id":"myagent","turn_count":1,"cumulative_tokens":10,"turns":[{"turn_id":"t1","turn_total":10}]}', mtime_ns=1_700_000_002_000_000_000)
        assert not cal_path.exists() and not tok_path.exists() and not gw_resp.exists()
        kept_files.close_connections()

        rc = prepare_runtime_db_rollback.main(["--owner-home", str(owner), "--gateway-root", str(gw), "--apply"])
        assert rc == 0
        assert cal_path.is_file() and cal_path.stat().st_mtime_ns == 1_700_000_001_000_000_000
        assert tok_path.is_file() and tok_path.stat().st_mtime_ns == 1_700_000_002_000_000_000
        assert gw_resp.is_file() and gw_resp.stat().st_mtime_ns == 1_700_000_000_000_000_000

        # 同一步已删掉行与标记
        repo = RuntimeRepository(owner / "runtime.db")
        with repo._runtime_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM kept_files").fetchone()[0] == 0
            assert conn.execute("SELECT COUNT(*) FROM kept_families").fetchone()[0] == 0

        # 模拟 1208 期间直接读文件，并改写 myagent.json（mtime 更新）
        fake_agent = SimpleNamespace(home_paths=home)
        assert cal_carry.read_owner_ratio(fake_agent, "k")["provider_input_tokens"] == 4000
        newer_tok = b'{"session_id":"myagent","turn_count":2,"cumulative_tokens":30,"turns":[{"turn_id":"t1","turn_total":10},{"turn_id":"t2","turn_total":20}]}'
        tok_path.write_bytes(newer_tok)
        newer_mtime = 1_700_000_999_000_000_000
        os.utime(tok_path, ns=(newer_mtime, newer_mtime))

        # 再升级：重新导入，1208 改过的最新内容生效；并且测试“标记已有但旧目录又出现新/旧文件”
        with kept_files.writable_process_scope():
            assert kept_files.read(tok_path) == newer_tok
            assert not tok_path.exists()

        # 模拟新进程启动：标记已有，但旧目录同时出现一个比行更新的文件与一个比行更旧的文件
        kept_files.close_connections(owner, scope="user")
        stale_cal = b'{"schema":"owner_context_calibration.v1","entries":{}}'
        cal_path.parent.mkdir(parents=True, exist_ok=True)
        cal_path.write_bytes(stale_cal)
        os.utime(cal_path, ns=(1_600_000_000_000_000_000, 1_600_000_000_000_000_000))

        even_newer_tok = b'{"session_id":"myagent","turn_count":3,"cumulative_tokens":60,"turns":[]}'
        tok_path.parent.mkdir(parents=True, exist_ok=True)
        tok_path.write_bytes(even_newer_tok)
        os.utime(tok_path, ns=(1_800_000_000_000_000_000, 1_800_000_000_000_000_000))

        with kept_files.writable_process_scope():
            # 旧 mtime 的文件被直接删掉，不覆盖库里较新的行
            assert cal_carry.read_owner_ratio(fake_agent, "k")["provider_input_tokens"] == 4000
            assert not cal_path.exists()
            # 新 mtime 的文件以文件为准导入库，并删掉磁盘旧文件
            assert kept_files.read(tok_path) == even_newer_tok
            assert not tok_path.exists()
    finally:
        kept_files.close_connections()


def test_readonly_command_does_not_switch_unmarked_family(tmp_path):
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    cal_path = home.owner_context_calibration_json
    cal_path.parent.mkdir(parents=True, exist_ok=True)
    cal_path.write_text(
        json.dumps({
            "schema": "owner_context_calibration.v1",
            "entries": {"m1": {"raw_estimated_tokens": 8000, "provider_input_tokens": 6000, "observed_at": 2.0}},
        }),
        encoding="utf-8",
    )
    tok_path = owner / "memory_archive" / "tokens" / "myagent.json"
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    tok_path.write_text(
        json.dumps({"session_id": "myagent", "turn_count": 2, "cumulative_tokens": 250, "turns": []}),
        encoding="utf-8",
    )

    with kept_files.writable_process_scope(False):
        fake_agent = SimpleNamespace(home_paths=home)
        assert cal_carry.read_owner_ratio(fake_agent, "m1")["provider_input_tokens"] == 6000
        plan = archive_compact.build_memory_compact_plan(
            owner, archive_compact.MemoryCompactPlanOptions(source_mode="historical")
        )
        assert plan["tokens"]["ledger_count"] == 1
        assert plan["tokens"]["cumulative_tokens"] == 250
        assert cal_path.is_file() and tok_path.is_file()
        assert not (owner / "runtime.db").exists()


def test_disk_full_during_switch_gives_clear_reason_and_never_falls_back_to_file(tmp_path, monkeypatch):
    owner = _owner_root(tmp_path)
    cal_path = owner / "data" / "context" / "calibration.json"
    cal_path.parent.mkdir(parents=True, exist_ok=True)
    cal_path.write_bytes(b'{"schema":"owner_context_calibration.v1","entries":{}}')

    def raise_disk_full(*_a, **_kw):
        err = sqlite3.OperationalError("database or disk is full")
        err.sqlite_errorcode = sqlite3.SQLITE_FULL
        err.sqlite_errorname = "SQLITE_FULL"
        raise err

    try:
        with kept_files.writable_process_scope():
            monkeypatch.setattr(kept_files, "_insert_switched_family_rows", raise_disk_full)
            with pytest.raises(sqlite3.OperationalError, match="full|磁盘|空间"):
                write_private_json_file_atomic(cal_path, {"new": 1})
        # 原旧文件未被删除，也绝没有退回去写新内容或残留 .tmp/.lock
        assert cal_path.read_bytes() == b'{"schema":"owner_context_calibration.v1","entries":{}}'
        leftovers = [p.name for p in cal_path.parent.iterdir() if p.name != "calibration.json"]
        assert leftovers == []
    finally:
        kept_files.close_connections(owner, scope="user")


def test_file_call_budget_durability_and_samples_zero_sidecars(tmp_path, monkeypatch):
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    gw = tmp_path / "gw"
    gw.mkdir()
    fake_agent = SimpleNamespace(home_paths=home)

    try:
        kept_files.enable_gateway_on_startup(gw)
        with kept_files.writable_process_scope():
            # B 组与 A 组走通：不产生 .json、.lock、.tmp
            assert cal_carry.record_owner_ratio(fake_agent, "tok-key", 10_000, 7_500) is True
            assert cal_carry.read_owner_ratio(fake_agent, "tok-key")["provider_input_tokens"] == 7_500
            assert not home.owner_context_calibration_json.exists()
            assert not (owner / "data" / "context").exists()
            assert (owner / "data" / "context") not in owner_maintenance.owner_lock_sidecar_dirs(home)

            receipt = archive_tokens.append_session_token_usage(
                owner,
                usage=archive_tokens.TurnTokenUsage("myagent", "t1", 100, 50, 25, "2026-12-23T00:00:00Z"),
            )
            assert receipt["cumulative_tokens"] == 175
            tok_dir = owner / "memory_archive" / "tokens"
            assert not (tok_dir / "myagent.json").exists()
            assert not (tok_dir / "myagent.json.lock").exists()
            assert list(tok_dir.glob("*.tmp")) == []
            plan = archive_compact.build_memory_compact_plan(
                owner, archive_compact.MemoryCompactPlanOptions(source_mode="historical")
            )
            assert plan["tokens"]["cumulative_tokens"] == 175

            # 验证落盘强度：durable=True -> FULL(2)，durable=False -> NORMAL(1)
            seen_user_sync: list[int] = []
            seen_gw_sync: list[int] = []
            cal_path = home.owner_context_calibration_json
            gw_path = gw / "responses" / "r-sync.json"
            with kept_files.transaction(owner, scope="user", durable=True) as uconn:
                seen_user_sync.append(int(uconn.execute("PRAGMA synchronous").fetchone()[0]))
            with kept_files.transaction(owner, scope="user", durable=False) as uconn:
                seen_user_sync.append(int(uconn.execute("PRAGMA synchronous").fetchone()[0]))
            with kept_files.transaction(gw, scope="gateway", durable=True) as gconn:
                seen_gw_sync.append(int(gconn.execute("PRAGMA synchronous").fetchone()[0]))
            with kept_files.transaction(gw, scope="gateway", durable=False) as gconn:
                seen_gw_sync.append(int(gconn.execute("PRAGMA synchronous").fetchone()[0]))
            assert seen_user_sync == [2, 1]
            assert seen_gw_sync == [2, 1]

            # Python 层文件调用计数：同一句话内首次读 <=2，重复读 0 次路径核对，每次写 <=2
            with sqlite_connection_scope(True):
                # 先预热本回合的 runtime.db 连接（回合本来已持有着 runtime.db 连接）
                _ = cal_carry.read_owner_ratio(fake_agent, "tok-key")
                kept_files.write(cal_path, kept_files.read(cal_path), durable=False)  # 本回合写事务用的连接也已打开

                calls: list[str] = []
                real_open = builtins.open
                real_os_open = os.open
                real_stat = os.stat
                real_lstat = os.lstat
                real_scandir = os.scandir

                def wrap(name, fn):
                    def wrapped(*a, **kw):
                        calls.append(name)
                        return fn(*a, **kw)
                    return wrapped

                with monkeypatch.context() as mp:
                    mp.setattr(builtins, "open", wrap("open", real_open))
                    mp.setattr(os, "open", wrap("os.open", real_os_open))
                    mp.setattr(os, "stat", wrap("stat", real_stat))
                    mp.setattr(os, "lstat", wrap("lstat", real_lstat))
                    mp.setattr(os, "scandir", wrap("scandir", real_scandir))

                    # 同一句话内重复读：0 次路径核对 / 文件调用
                    assert cal_carry.read_owner_ratio(fake_agent, "tok-key")["raw_estimated_tokens"] == 10_000
                    repeat_read_calls = list(calls)
                    assert len(repeat_read_calls) == 0, repeat_read_calls

                    # 同一回合里第二次写：库文件这一回合已经看过，不再看
                    calls.clear()
                    kept_files.write(cal_path, json.dumps({
                        "schema": "owner_context_calibration.v1",
                        "entries": {"tok-key": {"raw_estimated_tokens": 12_000, "provider_input_tokens": 9_000, "observed_at": 3.0}},
                    }).encode("utf-8"), durable=False)
                    write_calls = list(calls)
                    # 旧 SQLite 说不出已提交到哪一帧，每笔提交多看一眼日志大小；安装包带的版本不用看。
                    look = [] if sqlite3.sqlite_version_info >= (3, 53, 1) else ["stat"]
                    assert write_calls == look, " ".join(write_calls)

                    # 走 json_io 完整锁与原子写入口的同回合后续写同样不再看
                    calls.clear()
                    write_private_json_file_atomic(cal_path, {
                        "schema": "owner_context_calibration.v1",
                        "entries": {"tok-key": {"raw_estimated_tokens": 14_000, "provider_input_tokens": 10_500, "observed_at": 4.0}},
                    }, durable=False)
                    json_io_write_calls = list(calls)
                    assert json_io_write_calls == look, " ".join(json_io_write_calls)

            # 新一轮（新 sqlite_connection_scope，回合本来已持有着 runtime.db 连接）：首次读 <= 2 次，第二次读 0 次
            turn_repo = RuntimeRepository(owner / "runtime.db")
            with sqlite_connection_scope(True):
                with turn_repo._runtime_connection():
                    pass
                calls = []
                with monkeypatch.context() as mp:
                    mp.setattr(builtins, "open", wrap("open", real_open))
                    mp.setattr(os, "open", wrap("os.open", real_os_open))
                    mp.setattr(os, "stat", wrap("stat", real_stat))
                    mp.setattr(os, "lstat", wrap("lstat", real_lstat))
                    mp.setattr(os, "scandir", wrap("scandir", real_scandir))

                    assert cal_carry.read_owner_ratio(fake_agent, "tok-key")["raw_estimated_tokens"] == 14_000
                    first_read_calls = list(calls)
                    assert len(first_read_calls) <= 2, first_read_calls

                    calls.clear()
                    assert cal_carry.read_owner_ratio(fake_agent, "tok-key")["provider_input_tokens"] == 10_500
                    second_read_calls = list(calls)
                    assert len(second_read_calls) == 0, second_read_calls
    finally:
        kept_files.close_connections()


def test_first_switch_thousands_of_files_synthetic_timing(tmp_path):
    import time

    fams = _wildcard_families()
    fam = fams["user_ws_threads"]
    results: list[dict[str, object]] = []

    for total_files, ws_count, lock_stride in ((1000, 4, 4), (4000, 8, 4)):
        owner = _owner_root(tmp_path, f"owners/local/synth_{total_files}")
        # 先建好该用户的 runtime.db（模拟已有用户的运行库首次切换到 kept_files）
        repo = RuntimeRepository(owner / "runtime.db")
        with repo._runtime_connection():
            pass

        per_ws = total_files // ws_count
        ws_dirs = [
            owner / "workspace" / "runtime" / "workspaces" / f"ws{w}" / "conversations" / "samples"
            for w in range(ws_count)
        ]
        for d in ws_dirs:
            d.mkdir(parents=True, exist_ok=True)

        padding = "x" * 760
        lock_count = 0
        for idx in range(total_files):
            d = ws_dirs[idx % ws_count]
            p = d / f"thread-{idx:05d}.json"
            p.write_bytes(
                f'{{"thread_id":"thread-{idx:05d}","workspace":"ws{idx % ws_count}","title":"synthetic-{idx}","pad":"{padding}"}}\n'.encode()
            )
            if idx % lock_stride == 0:
                (d / f"thread-{idx:05d}.json.lock").write_bytes(b"")
                lock_count += 1

        try:
            with kept_files.writable_process_scope():
                t_start = time.perf_counter()
                t_commit_done = 0.0

                def mark_commit(stage: str) -> None:
                    nonlocal t_commit_done
                    if stage == "before_unlink":
                        t_commit_done = time.perf_counter()

                summary = kept_files.switch_family(owner, fam, _crash_hook=mark_commit)
                t_end = time.perf_counter()

                at_once = total_files <= kept_files._OLDER_REMOVED_AT_ONCE_COUNT  # 更多的由后台线程去删，不让人等
                assert summary == {"imported": total_files, "removed": total_files if at_once else 0}
                until = time.monotonic() + 20
                while any(any(d.iterdir()) for d in ws_dirs) and time.monotonic() < until:
                    time.sleep(0.01)
                assert kept_files.change_token(ws_dirs[0], families=fams) == total_files
                assert len(kept_files.listing(ws_dirs[0], "*.json", families=fams)) == per_ws
                for d in ws_dirs:
                    assert list(d.iterdir()) == []

                import_tx_ms = round((t_commit_done - t_start) * 1000.0, 2)
                unlink_ms = round((t_end - t_commit_done) * 1000.0, 2)
                total_ms = round((t_end - t_start) * 1000.0, 2)
                per_1k_ms = round(total_ms * 1000.0 / total_files, 2)
                results.append({
                    "files": total_files,
                    "locks": lock_count,
                    "workspaces": ws_count,
                    "import_tx_ms": import_tx_ms,
                    "unlink_ms": unlink_ms,
                    "total_ms": total_ms,
                    "per_1k_ms": per_1k_ms,
                })
        finally:
            kept_files.close_connections(owner, scope="user")

    assert [item["files"] for item in results] == [1000, 4000]




@pytest.mark.parametrize("scope", ["user", "gateway"])
def test_a_write_that_must_not_wait_says_so_at_once(tmp_path, scope):
    """别人正在写时，声明了不等的写当场报忙，不占着公用线程；没声明的写照常等到。"""
    root = ensure_my_agent_home(tmp_path / "home").owner_home_dir if scope == "user" else tmp_path / "gateway"
    root.mkdir(parents=True, exist_ok=True)
    holding, release, seen = threading.Event(), threading.Event(), []

    def hold() -> None:
        with kept_files.transaction(root, scope=scope):
            holding.set()
            release.wait(10)

    other = threading.Thread(target=hold)
    with kept_files.writable_process_scope():
        with kept_files.transaction(root, scope=scope):
            pass
        other.start()
        assert holding.wait(10)
        with pytest.raises(BlockingIOError), kept_files.transaction(root, scope=scope, wait_ms=0):
            seen.append("entered")
        release.set()
        with kept_files.transaction(root, scope=scope) as conn:
            seen.append(conn.execute("PRAGMA busy_timeout").fetchone()[0] > 0)
        other.join()
    assert seen == [True]
    kept_files.close_connections(root, scope=scope)


@pytest.mark.parametrize("scope", ["gateway", "user"])
def test_stage_b_1_nested_transaction_rollback_preserves_legacy_and_cache(tmp_path, scope):
    """审查项 1：外层事务回滚时，内层切库/写库不得提前删掉旧文件或缓存已启用。"""
    if scope == "user":
        root = _owner_root(tmp_path, "owners/local/nest_user")
        legacy = root / "data" / "context" / "calibration.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_bytes(b'{"v":1}')
        fam = FAMILIES["user_context_calibration"]
        try:
            with kept_files.writable_process_scope():
                with pytest.raises(RuntimeError, match="abort-outer"):
                    with kept_files.transaction(root, scope="user"):
                        kept_files.switch_family(root, fam)
                        raise RuntimeError("abort-outer")
                assert legacy.is_file()
                assert legacy.read_bytes() == b'{"v":1}'
                assert f"{scope}:{root.absolute()}:{fam.name}" not in kept_files._ENABLED_FAMILIES
                kept_files.switch_family(root, fam)
                assert not legacy.exists()
                assert kept_files.read(legacy) == b'{"v":1}'
        finally:
            kept_files.close_connections(root, scope="user")
    else:
        root = tmp_path / "gw_nest"
        root.mkdir(parents=True, exist_ok=True)
        legacy = root / "responses" / "r1.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        legacy.write_bytes(b'{"ok":true}')
        fam = FAMILIES["gateway_response"]
        try:
            with kept_files.writable_process_scope():
                with pytest.raises(RuntimeError, match="abort-outer"):
                    with kept_files.transaction(root, scope="gateway"):
                        kept_files.switch_family(root, fam)
                        raise RuntimeError("abort-outer")
                assert legacy.is_file()
                assert legacy.read_bytes() == b'{"ok":true}'
                assert f"{scope}:{root.absolute()}:{fam.name}" not in kept_files._ENABLED_FAMILIES
                kept_files.switch_family(root, fam)
                assert not legacy.exists()
                assert kept_files.read(legacy) == b'{"ok":true}'
        finally:
            kept_files.close_connections(root, scope="gateway")


def test_stage_b_2_failed_commit_and_schema_init_do_not_poison_pool(tmp_path, monkeypatch):
    """审查项 2：COMMIT 失败或建表失败时，绝不把坏连接/未结束事务的连接放回连接池。"""
    gw = tmp_path / "gw_pool"
    gw.mkdir(parents=True, exist_ok=True)
    resp = gw / "responses" / "r-pool.json"
    try:
        db_key = str(kept_files.db_path_for_root(gw, "gateway"))
        real_ensure = kept_files._ensure_gateway_schema
        boom = {"raised": False}

        def fail_once(conn, key):
            if not boom["raised"]:
                boom["raised"] = True
                raise RuntimeError("schema-init-boom")
            return real_ensure(conn, key)

        with monkeypatch.context() as mp:
            mp.setattr(kept_files, "_ensure_gateway_schema", fail_once)
            with pytest.raises(RuntimeError, match="schema-init-boom"):
                kept_files.enable_gateway_on_startup(gw)
        assert list(kept_files._IDLE_POOLS.get(db_key, ())) == []

        kept_files.enable_gateway_on_startup(gw)
        with kept_files.writable_process_scope():
            real_checkout = kept_files._checkout_gateway_connection

            class _FailingCommitConn:
                def __init__(self, inner):
                    self._inner = inner
                    self.closed = False

                @property
                def in_transaction(self):
                    return self._inner.in_transaction

                def execute(self, sql, *args, **kwargs):
                    if isinstance(sql, str) and sql.strip().upper() == "COMMIT":
                        raise sqlite3.OperationalError("database or disk is full")
                    return self._inner.execute(sql, *args, **kwargs)

                def close(self):
                    self.closed = True
                    return self._inner.close()

                def __getattr__(self, name):
                    return getattr(self._inner, name)

            wrapped_holder: list[_FailingCommitConn] = []

            def checkout_failing(db_path, *, initialize=False):
                inner, owned = real_checkout(db_path, initialize=initialize)
                w = _FailingCommitConn(inner)
                wrapped_holder.append(w)
                return w, owned

            with monkeypatch.context() as mp:
                mp.setattr(kept_files, "_checkout_gateway_connection", checkout_failing)
                with pytest.raises(sqlite3.OperationalError, match="full"):
                    kept_files.write(resp, b'{"fail":1}')
            assert wrapped_holder and wrapped_holder[0].closed is True
            for pooled in kept_files._IDLE_POOLS.get(db_key, ()):
                assert not pooled.in_transaction

            kept_files.write(resp, b'{"ok":2}')
            assert kept_files.read(resp) == b'{"ok":2}'
    finally:
        kept_files.close_connections(gw, scope="gateway")


@pytest.mark.parametrize("scope", ["gateway", "user"])
def test_stage_b_3_delete_and_recreate_monotonic_revision(tmp_path, scope):
    """审查项 3：删除并重建同名键后 revision 严格单调递增，不回绕到 1 撞旧版本号。"""
    if scope == "user":
        root = _owner_root(tmp_path, "owners/local/mono_user")
        target = root / "data" / "context" / "calibration.json"
    else:
        root = tmp_path / "gw_mono"
        root.mkdir(parents=True, exist_ok=True)
        kept_files.enable_gateway_on_startup(root)
        target = root / "responses" / "req-mono.json"
    try:
        with kept_files.writable_process_scope():
            kept_files.write(target, b'{"v":1}')
            rev1 = kept_files.stat_file(target).revision
            kept_files.write(target, b'{"v":2}')
            rev2 = kept_files.stat_file(target).revision
            assert rev2 > rev1
            kept_files.remove(target)
            kept_files.write(target, b'{"v":3}')
            rev3 = kept_files.stat_file(target).revision
            assert rev3 > rev2 > rev1
    finally:
        kept_files.close_connections(root, scope=scope)


def test_stage_b_4_stale_legacy_file_does_not_resurrect_deleted_row(tmp_path, monkeypatch):
    """切换以后没再动过、库里又没有的旧件，分不清是没接成还是接过后删了：不回灌，也不删；动过的照常导入。"""
    owner = _owner_root(tmp_path, "owners/local/resurrect_guard")
    cal_path = owner / "data" / "context" / "calibration.json"
    try:
        with kept_files.writable_process_scope():
            kept_files.write(cal_path, b'{"v":1}')
            kept_files.remove(cal_path)
            repo = RuntimeRepository(owner / "runtime.db")
            with repo._runtime_connection() as conn:
                switched_ns = int(
                    conn.execute(
                        "SELECT switched_ns FROM kept_families WHERE family='user_context_calibration'"
                    ).fetchone()[0]
                )
            assert switched_ns > 0
        kept_files.close_connections(owner, scope="user")

        cal_path.parent.mkdir(parents=True, exist_ok=True)
        cal_path.write_bytes(b'{"v":"ghost"}')
        stale_ns = switched_ns - 10_000_000_000
        os.utime(cal_path, ns=(stale_ns, stale_ns))

        with monkeypatch.context() as patch, kept_files.writable_process_scope():
            patch.setattr(kept_files, "_untouched_since", lambda path, moment: moment == switched_ns)  # 测试改不了 ctime
            assert not kept_files.exists(cal_path)
        assert cal_path.read_bytes() == b'{"v":"ghost"}'

        kept_files.close_connections(owner, scope="user")
        cal_path.write_bytes(b'{"v":"fresh"}')
        fresh_ns = switched_ns + 10_000_000_000
        os.utime(cal_path, ns=(fresh_ns, fresh_ns))

        with kept_files.writable_process_scope():
            assert kept_files.read(cal_path) == b'{"v":"fresh"}'
            assert not cal_path.exists()
    finally:
        kept_files.close_connections(owner, scope="user")


def test_stage_b_5_checked_legacy_families_not_cached_on_failure(tmp_path, monkeypatch):
    """审查项 5：旧目录对账失败时不得提前写入 _CHECKED_LEGACY_FAMILIES，下次必须重试。"""
    owner = _owner_root(tmp_path, "owners/local/reconcile_retry")
    tok_path = owner / "memory_archive" / "tokens" / "s1.json"
    try:
        with kept_files.writable_process_scope():
            kept_files.write(tok_path, b'{"v":1}')
            repo = RuntimeRepository(owner / "runtime.db")
            with repo._runtime_connection() as conn:
                switched_ns = int(
                    conn.execute(
                        "SELECT switched_ns FROM kept_families WHERE family='user_token_ledger'"
                    ).fetchone()[0]
                )
        kept_files.close_connections(owner, scope="user")

        tok_path.parent.mkdir(parents=True, exist_ok=True)
        tok_path.write_bytes(b'{"v":2}')
        fresh_ns = switched_ns + 10_000_000_000
        os.utime(tok_path, ns=(fresh_ns, fresh_ns))

        real_note = kept_files._note_row_change_in_tx
        state = {"failed": False}

        def fail_once(*args, **kwargs):
            if not state["failed"]:
                state["failed"] = True
                raise sqlite3.OperationalError("transient-reconcile-error")
            return real_note(*args, **kwargs)

        with kept_files.writable_process_scope():
            with monkeypatch.context() as mp:
                mp.setattr(kept_files, "_note_row_change_in_tx", fail_once)
                with pytest.raises(sqlite3.OperationalError, match="transient-reconcile-error"):
                    kept_files.read(tok_path)
            fam_key = f"user:{owner.absolute()}:user_token_ledger"
            assert fam_key not in kept_files._CHECKED_LEGACY_FAMILIES
            assert tok_path.is_file()

            assert kept_files.read(tok_path) == b'{"v":2}'
            assert not tok_path.exists()
            assert fam_key in kept_files._CHECKED_LEGACY_FAMILIES
    finally:
        kept_files.close_connections(owner, scope="user")


def test_stage_b_6_check_update_storage_detects_gateway_kept_state(tmp_path):
    """审查项 6：offline_generation_adoption.check_update_storage 同时检查 gateway_state.sqlite3。"""
    from agent_py_agent.agent.runtime_db.offline_generation_adoption import check_update_storage

    clean_root = tmp_path / "clean"
    clean_root.mkdir()
    assert check_update_storage([clean_root]) == "ready"

    gw_direct = tmp_path / "gw_direct"
    gw_direct.mkdir()
    gw_nested_root = tmp_path / "home_nested"
    gw_nested = gw_nested_root / "gateway"
    gw_nested.mkdir(parents=True)
    try:
        kept_files.enable_gateway_on_startup(gw_direct)
        kept_files.enable_gateway_on_startup(gw_nested)
        assert check_update_storage([gw_direct]) == "storage_export_required"
        assert check_update_storage([gw_nested_root]) == "storage_export_required"
    finally:
        kept_files.close_connections(gw_direct, scope="gateway")
        kept_files.close_connections(gw_nested, scope="gateway")


def test_stage_b_7_scoped_guarded_connection_retires_on_rollback_failure(tmp_path):
    """审查项 7：scoped_guarded_connection 传入 verified_identity 时，回滚失败必须退役连接不放回作用域缓存。"""
    from agent_py_agent.agent.io.sqlite_scope import scoped_guarded_connection

    owner = _owner_root(tmp_path, "owners/local/scope_retire")
    db_path = owner / "runtime.db"
    repo = RuntimeRepository(db_path)
    with repo._runtime_connection():
        pass
    st = db_path.stat()
    identity = (st.st_dev, st.st_ino)
    opened: list[object] = []

    class _BadRollbackConn:
        def __init__(self, inner):
            self._inner = inner
            self.closed = False

        @property
        def in_transaction(self):
            return True

        def rollback(self):
            raise sqlite3.OperationalError("rollback-failed")

        def close(self):
            self.closed = True
            return self._inner.close()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    def opener():
        conn = sqlite3.connect(str(db_path))
        if not opened:
            wrapped = _BadRollbackConn(conn)
            opened.append(wrapped)
            return wrapped
        opened.append(conn)
        return conn

    with sqlite_connection_scope(True):
        with pytest.raises(RuntimeError, match="boom"):
            with scoped_guarded_connection(db_path, False, opener, verified_identity=identity):
                raise RuntimeError("boom")
        assert opened[0].closed is True
        with scoped_guarded_connection(db_path, False, opener, verified_identity=identity) as fresh:
            assert fresh._target is opened[1]
            assert fresh.execute("SELECT 1").fetchone() == (1,)


def test_stage_b_8_local_user_delete_closes_kept_connections(tmp_path):
    """审查项 8：删除本地用户时释放该用户的 kept_files 缓存与连接。"""
    from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
    from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    home_root = tmp_path / "home"
    home_root.mkdir(parents=True, exist_ok=True)
    store = LocalUserStore(home_root)
    lifecycle = LocalUserLifecycle(store, revalidate=lambda: None)
    created = lifecycle.create("bob", idempotency_key="delete-test-idem-0001")
    owner_home = home_root / "owners" / "local" / "bob"
    cal_path = owner_home / "data" / "context" / "calibration.json"
    with kept_files.writable_process_scope():
        kept_files.write(cal_path, b'{"v":1}')
    repo_key = str(kept_files.db_path_for_root(owner_home, "user"))
    fam_key = f"user:{owner_home.absolute()}:user_context_calibration"
    assert repo_key in kept_files._USER_REPOS
    assert fam_key in kept_files._ENABLED_FAMILIES

    res = lifecycle.delete(
        "bob",
        actor_owner=OwnerIdentity.local_main(),
        expected_revision=created.user.revision,
        running_work=lambda _u: False,
    )
    assert res["status"] == "deleted"
    assert repo_key not in kept_files._USER_REPOS
    assert fam_key not in kept_files._ENABLED_FAMILIES


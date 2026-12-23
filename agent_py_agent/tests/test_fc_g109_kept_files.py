"""g109: 由数据库保管的登记小文件通用层与网关两类样板测试。"""
from __future__ import annotations

import builtins
import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import (
    read_json_object_report,
)
from agent_py_agent.agent.common.json_io import (
    write_json_file_atomic as common_write_json_atomic,
)
from agent_py_agent.agent.conversation.store_index import _scan_dir_match_names
from agent_py_agent.agent.gateway_parts.input_delivery_service import (
    GatewayInputReceipt,
    _prepared_payload_digest,
)
from agent_py_agent.agent.gateway_parts.io import (
    read_json_file_report,
    read_json_snapshot,
    update_json_file_atomic,
    write_json_file_atomic,
)
from agent_py_agent.agent.user_space import fr_domain_registry, fr_export_state, kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES, KeptFileFamily


def _receipt_payload(request_id: str, state: str = "queued") -> dict:
    prepared = {
        "id": request_id,
        "request_id": request_id,
        "kind": "ask",
        "goal": "kept-files test",
        "metadata": {"client_input_digest": f"digest-{request_id}"},
    }
    receipt = GatewayInputReceipt(
        request_id=request_id,
        client_input_digest=f"digest-{request_id}",
        client_message_id=f"msg-{request_id}",
        state=state,
        prepared_request=prepared,
        prepared_payload_digest=_prepared_payload_digest(prepared),
        guidance_dedupe_key=f"gd-{request_id}",
        updated_at=1234.0,
    )
    return receipt.to_dict()


def _move_families():
    return MappingProxyType({
        **FAMILIES,
        "queue_pending": KeptFileFamily("queue_pending", "gateway", ("requests", "pending"), ".json", "queue"),
        "queue_processing": KeptFileFamily("queue_processing", "gateway", ("requests", "processing"), ".json", "queue"),
    })


@pytest.mark.parametrize("use_db", [False, True])
def test_file_and_db_modes_have_identical_behavior(tmp_path, monkeypatch, use_db):
    root = tmp_path / "gw"
    root.mkdir()
    # 没声明“会写”的进程不搬家，照旧读写文件；声明过的走数据库。
    monkeypatch.setattr(kept_files, "_WRITABLE_PROCESS", use_db)
    if use_db:
        kept_files.enable_root(root, scope="gateway")
    else:
        monkeypatch.setattr(kept_files, "_WRITABLE_PROCESS", False)
    try:
        receipt_path = root / "input_receipts" / "req-1.json"
        marker_path = root / "projection_state" / "terminal_complete" / "req-1.json"
        missing_path = root / "input_receipts" / "missing.json"

        # 缺失返回值一致
        assert read_json_object_report(missing_path).payload == {}
        assert read_json_object_report(missing_path).load_error is None
        assert read_json_file_report(missing_path).payload == {}
        assert read_json_file_report(missing_path).load_error is None
        assert read_json_snapshot(missing_path).payload == {}
        assert read_json_snapshot(missing_path).load_error is None

        # 写、读、快照一致
        payload = _receipt_payload("req-1")
        write_json_file_atomic(receipt_path, payload)
        assert read_json_object_report(receipt_path).payload == payload
        assert read_json_file_report(receipt_path).payload == payload
        assert read_json_snapshot(receipt_path).payload == payload

        # 原子更新一致
        def bump(cur: dict) -> dict:
            cur["count"] = int(cur.get("count") or 0) + 1
            return cur

        updated = update_json_file_atomic(marker_path, bump)
        assert updated == {"count": 1}
        updated = update_json_file_atomic(marker_path, bump)
        assert updated == {"count": 2}
        assert read_json_snapshot(marker_path).payload == {"count": 2}

        # 列目录一致
        write_json_file_atomic(root / "input_receipts" / "req-2.json", _receipt_payload("req-2"))
        listed = _scan_dir_match_names(root / "input_receipts", "*.json")
        assert listed == frozenset({"req-1.json", "req-2.json"})

        # 改名与删除一致
        move_fams = _move_families()
        src = root / "requests" / "pending" / "job-1.json"
        dst = root / "requests" / "processing" / "job-1.json"
        if use_db:
            kept_files.write(src, b'{"id":"job-1"}', families=move_fams)
            kept_files.move(src, dst, families=move_fams)
            assert not kept_files.exists(src, families=move_fams)
            assert kept_files.read(dst, families=move_fams) == b'{"id":"job-1"}'
            assert kept_files.listing(dst.parent, "*.json", families=move_fams) == ("job-1.json",)
            assert kept_files.remove(dst, families=move_fams) is True
            assert not kept_files.exists(dst, families=move_fams)
        else:
            common_write_json_atomic(src, {"id": "job-1"})
            dst.parent.mkdir(parents=True, exist_ok=True)
            src.replace(dst)
            assert not src.exists()
            assert json.loads(dst.read_bytes()) == {"id": "job-1"}
            dst.unlink()
            assert not dst.exists()

        # 坏内容返回值一致
        bad_path = root / "input_receipts" / "corrupt.json"
        if use_db:
            kept_files.write(bad_path, b"{broken-json")
        else:
            bad_path.write_bytes(b"{broken-json")
        for report in (
            read_json_object_report(bad_path),
            read_json_file_report(bad_path),
            read_json_snapshot(bad_path),
        ):
            assert report.payload == {}
            assert report.load_error is not None
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_concurrent_updates_no_lost_writes_and_multi_family_rollback(tmp_path):
    root = tmp_path / "gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    try:
        target = root / "projection_state" / "terminal_complete" / "shared.json"
        kept_files.write(target, json.dumps({"n": 0}).encode("utf-8"))
        errors: list[BaseException] = []
        rounds = 40

        def worker() -> None:
            try:
                for _ in range(rounds):
                    kept_files.update(
                        target,
                        lambda raw: json.dumps({"n": json.loads(raw)["n"] + 1}).encode("utf-8"),
                    )
            except BaseException as exc:
                errors.append(exc)
            finally:
                kept_files.close_connections(root, scope="gateway")

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert json.loads(kept_files.read(target)) == {"n": rounds * 2}

        # 单事务修改两类，中途失败两类都不变
        receipt_path = root / "input_receipts" / "tx-1.json"
        marker_path = root / "projection_state" / "terminal_complete" / "tx-1.json"
        kept_files.write(receipt_path, b'{"v":1}')
        kept_files.write(marker_path, b'{"v":1}')
        with pytest.raises(RuntimeError, match="abort-both"):
            with kept_files.transaction(root, scope="gateway"):
                kept_files.write(receipt_path, b'{"v":2}')
                kept_files.write(marker_path, b'{"v":2}')
                raise RuntimeError("abort-both")
        assert kept_files.read(receipt_path) == b'{"v":1}'
        assert kept_files.read(marker_path) == b'{"v":1}'
    finally:
        kept_files.close_connections(root, scope="gateway")


@pytest.mark.parametrize("kill_stage", ["mid_import", "after_import", "after_marker"])
def test_migration_crash_recovery_complete_and_no_duplicates(tmp_path, kill_stage):
    root = tmp_path / "gw"
    (root / "input_receipts").mkdir(parents=True)
    (root / "projection_state" / "terminal_complete").mkdir(parents=True)
    expected: dict[Path, tuple[bytes, int]] = {}
    for idx in range(4):
        p = root / "input_receipts" / f"req-{idx}.json"
        raw = json.dumps(_receipt_payload(f"req-{idx}")).encode("utf-8")
        p.write_bytes(raw)
        mtime = 1_700_000_000_000_000_000 + idx * 1000
        os.utime(p, ns=(mtime, mtime))
        expected[p] = (raw, p.stat().st_mtime_ns)
    marker = root / "projection_state" / "terminal_complete" / "req-0.json"
    marker_raw = b'{"request_id":"req-0","done":true}'
    marker.write_bytes(marker_raw)
    os.utime(marker, ns=(1_700_000_000_009_000_000, 1_700_000_000_009_000_000))
    expected[marker] = (marker_raw, marker.stat().st_mtime_ns)

    script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.user_space import kept_files

root = Path(sys.argv[1])
stage = sys.argv[2]
if stage == "mid_import":
    orig_tx = kept_files.transaction
    batches = 0
    from contextlib import contextmanager
    @contextmanager
    def crashing_tx(r, *, scope="gateway"):
        global batches
        with orig_tx(r, scope=scope) as conn:
            yield conn
        batches += 1
        if batches == 1:
            os._exit(99)
    kept_files.transaction = crashing_tx
    kept_files.enable_root(root, scope="gateway", batch_size=2)
elif stage == "after_import":
    kept_files.enable_root(root, scope="gateway", batch_size=2, after_import=lambda: os._exit(99))
elif stage == "after_marker":
    kept_files.enable_root(root, scope="gateway", batch_size=2, after_marker=lambda: os._exit(99))
"""
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [sys.executable, "-c", script, str(root), kill_stage],
        cwd=repo_root,
        check=False,
    )
    assert proc.returncode == 99

    # 重启后续搬
    kept_files.enable_root(root, scope="gateway", batch_size=2)
    try:
        assert kept_files.is_enabled(root, scope="gateway")
        for path, (raw, mtime_ns) in expected.items():
            assert not path.exists()
            assert kept_files.read(path) == raw
            assert kept_files.stat(path).st_mtime_ns == mtime_ns
        conn = sqlite3.connect(root / "gateway_state.sqlite3")
        try:
            total = conn.execute("SELECT count(*) FROM kept_files").fetchone()[0]
            assert total == len(expected)
            assert fr_export_state.has_rows(conn) is True
        finally:
            conn.close()
        assert fr_domain_registry.KEPT_FILES_DOMAIN.name == "kept_files"
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_export_back_readable_by_frozen_1208_reader(tmp_path):
    root = tmp_path / "gw"
    exported_root = tmp_path / "exported_gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    try:
        receipt_dict = _receipt_payload("req-1208")
        receipt_bytes = json.dumps(receipt_dict, indent=2, sort_keys=True).encode("utf-8")
        marker_dict = {"request_id": "req-1208", "settlement_pending": True}
        marker_bytes = json.dumps(marker_dict, indent=2, sort_keys=True).encode("utf-8")
        mtime_a = 1_700_000_001_000_000_000
        mtime_b = 1_700_000_002_000_000_000

        kept_files.write(root / "input_receipts" / "req-1208.json", receipt_bytes, mtime_ns=mtime_a)
        kept_files.write(
            root / "projection_state" / "terminal_complete" / "req-1208.json",
            marker_bytes,
            mtime_ns=mtime_b,
        )
        written = kept_files.export_all(root, scope="gateway", target_root=exported_root)
        assert len(written) == 2

        out_receipt = exported_root / "input_receipts" / "req-1208.json"
        out_marker = exported_root / "projection_state" / "terminal_complete" / "req-1208.json"
        assert out_receipt.read_bytes() == receipt_bytes
        assert out_receipt.stat().st_mtime_ns == mtime_a
        assert out_marker.read_bytes() == marker_bytes
        assert out_marker.stat().st_mtime_ns == mtime_b

        # 使用冻结的 1208（155d6e71a）旧版读函数在子进程中验证导出文件可读且一致
        verify_script = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts import input_delivery_service as ids
from agent_py_agent.agent.gateway_parts import recovery
assert Path(ids.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve())
root = Path(sys.argv[2]).resolve()
paths = gateway_paths_from_root(root)
expected = json.loads(sys.argv[3])
receipt = ids.read_gateway_input_receipt(paths, "req-1208")
assert receipt is not None and receipt.to_dict() == expected["receipt"]
marker_path = recovery._terminal_projection_marker_path(paths, "req-1208")
observed = recovery.read_json_snapshot(marker_path, trusted_root=root)
assert observed.load_error is None and observed.payload == expected["marker"]
"""
        expected_json = json.dumps({"receipt": receipt_dict, "marker": marker_dict})
        old_tree_env = os.environ.get("MY_AGENT_RELEASE_1208_EXPORT", "")
        if old_tree_env:
            old_tree = Path(old_tree_env).resolve()
            run_env = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR") if k in os.environ} | {"PYTHONPATH": str(old_tree)}
            proc = subprocess.run(
                [sys.executable, "-B", "-X", "gil=0", "-c", verify_script, str(old_tree), str(exported_root), expected_json],
                cwd=tmp_path, env=run_env, capture_output=True, text=True, timeout=30, check=False,
            )
            assert proc.returncode == 0, proc.stderr
        else:
            from agent_py_agent.agent.gateway_parts.input_delivery_service import (
                read_gateway_input_receipt,
            )
            from agent_py_agent.agent.user_space.fr_export_old import (
                FrozenReaders,
                _FrozenSourceUnavailable,
            )

            try:
                with FrozenReaders() as frozen:
                    old_tree, old_env = frozen._tree("155d6e71a514093a82a6c9c988487b53176a606f")
                    run_env = {**old_env, "PYTHONPATH": str(old_tree)}
                    proc = subprocess.run(
                        [sys.executable, "-B", "-X", "gil=0", "-c", verify_script, str(old_tree), str(exported_root), expected_json],
                        cwd=tmp_path, env=run_env, capture_output=True, text=True, timeout=30, check=False,
                    )
                    assert proc.returncode == 0, proc.stderr
            except _FrozenSourceUnavailable:
                # 无 git 历史与离线导出树环境（如同步到远端 runner）仍验证未启用态纯磁盘读回
                disk_receipt = read_gateway_input_receipt(SimpleNamespace(root=exported_root), "req-1208", snapshot_only=True)
                assert disk_receipt is not None and disk_receipt.to_dict() == receipt_dict
                disk_marker = read_json_snapshot(out_marker, trusted_root=exported_root)
                assert disk_marker.load_error is None and disk_marker.payload == marker_dict
    finally:
        kept_files.close_connections(root, scope="gateway")


def test_call_counts_zero_open_lstat_on_read_and_zero_files_on_write(tmp_path, monkeypatch):
    root = tmp_path / "gw"
    root.mkdir()
    kept_files.enable_root(root, scope="gateway")
    try:
        receipt_path = root / "input_receipts" / "req-zero.json"
        marker_path = root / "projection_state" / "terminal_complete" / "req-zero.json"

        # 写入不新建任何磁盘文件（无 .json，无 .lock，无 .tmp）
        before_files = {p for p in root.rglob("*") if p.is_file()}
        write_json_file_atomic(receipt_path, _receipt_payload("req-zero"))
        update_json_file_atomic(marker_path, lambda _: {"request_id": "req-zero", "done": True})
        after_files = {p for p in root.rglob("*") if p.is_file()}
        new_files = {
            p for p in (after_files - before_files)
            if not p.name.startswith("gateway_state.sqlite3")
        }
        assert new_files == set()
        assert not (root / "input_receipts").exists()
        assert not (root / "projection_state" / "terminal_complete").exists()

        # 启用后热读：0 次 open，0 次 lstat
        counts = {"open": 0, "os_open": 0, "lstat": 0}
        real_open = builtins.open
        real_os_open = os.open
        real_lstat = os.lstat

        def counted_open(*args, **kwargs):
            counts["open"] += 1
            return real_open(*args, **kwargs)

        def counted_os_open(*args, **kwargs):
            counts["os_open"] += 1
            return real_os_open(*args, **kwargs)

        def counted_lstat(*args, **kwargs):
            counts["lstat"] += 1
            return real_lstat(*args, **kwargs)

        monkeypatch.setattr(builtins, "open", counted_open)
        monkeypatch.setattr(os, "open", counted_os_open)
        monkeypatch.setattr(os, "lstat", counted_lstat)

        assert json.loads(kept_files.read(receipt_path))["request_id"] == "req-zero"
        assert read_json_object_report(receipt_path).payload["request_id"] == "req-zero"
        assert read_json_file_report(receipt_path).payload["request_id"] == "req-zero"
        assert read_json_snapshot(marker_path).payload == {"request_id": "req-zero", "done": True}
        assert counts == {"open": 0, "os_open": 0, "lstat": 0}
    finally:
        kept_files.close_connections(root, scope="gateway")

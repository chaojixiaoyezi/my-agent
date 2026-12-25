"""验证离线回退命令与 1203 封存读口之间的双渠道合同。"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.store_io import compact_legacy_compact_evidence_slice
from agent_py_agent.agent.gateway_parts import recovery, runtime_file_retention
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_ready_schema import ready_index_database
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli import prepare_runtime_db_rollback as rollback_cli
from agent_py_agent.tests.kept_helpers import kept_bytes

_REPO = Path(__file__).resolve().parents[2]
_1203 = "ab49748e153dcd5cbbd1cb1086f8eb0d6393ae2e"
_THREAD = "wave-r-thread"
_NOW = 1_770_000_000
_GRACE = 7 * 86400
_LOCAL = OwnerIdentity.local_main()
_FEISHU = OwnerIdentity.provider_user("feishu", "ou_wave_r")
_NO_GIL = getattr(sys, "_is_gil_enabled", lambda: True)() is False
_LEGACY_PROGRAM = """
import json
import sys
from pathlib import Path

source, action, compact, gateway, request_id, serialized, expect_no_gil = sys.argv[1:]
if expect_no_gil == "1":
    assert not sys._is_gil_enabled()
sys.path.insert(0, source)
from agent_py_agent.agent.conversation import compact_checkpoint, store_io
from agent_py_agent.agent.gateway_parts import paths, response_renderer

for module in (compact_checkpoint, store_io, paths, response_renderer):
    assert Path(module.__file__).resolve().is_relative_to(Path(source).resolve())
if expect_no_gil == "1":
    assert not sys._is_gil_enabled()

root = Path(compact)
thread = "wave-r-thread"
# 旧载荷写者会建立 indexes 的 SQLite 库。timeline 使用真实散件写口，避免迁移为节点补存该库。
node_parts = ("evidence", thread, "timeline")
index = store_io.ImmutableJsonIndex(root, node_parts, durable_nodes=False)
if action == "write":
    payload = {"messages": [{"role": "user", "content": request_id}]}
    payload_ref = compact_checkpoint._write_cold_payload(root, thread, payload)
    node_ref = index.put(None, request_id, {"generation": 7, "request": request_id})
    assert root.joinpath(*node_parts, node_ref["ref"]["ref"]).is_file()
    assert not root.joinpath(*node_parts, ".nodes.sqlite3").exists()
    print(json.dumps({"payload": payload_ref, "node": node_ref}))
else:
    refs = json.loads(serialized)
    result = {}
    try:
        result["payload"] = compact_checkpoint._read_cold_payload(root, thread, refs["payload"])
    except FileNotFoundError:
        result["payload"] = None
    try:
        result["node"] = index.get(refs["node"], request_id)
    except store_io.ImmutableIndexNodeMissing:
        result["node"] = None
    terminal = paths.gateway_paths_from_root(Path(gateway)).terminal / (request_id + ".json")
    result["terminal"] = response_renderer.read_gateway_terminal_response_file(terminal)
    print(json.dumps(result))
"""


@pytest.fixture(scope="module")
def legacy_source(tmp_path_factory):
    configured = os.environ.get("MY_AGENT_ROLLBACK_SRC")
    if configured:
        candidate = Path(configured).resolve()
        if (candidate / ".git").exists():
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=candidate, text=True)
            status = subprocess.check_output(
                ["git", "status", "--porcelain", "--", "agent_py_agent"], cwd=candidate, text=True,
            )
            if head.strip() == _1203 and not status:
                return candidate

    destination = tmp_path_factory.mktemp("source-1203")
    archive = destination / "source.tar"
    subprocess.run(
        ["git", "archive", "--format=tar", "-o", str(archive), _1203,
         "agent_py_agent/__init__.py", "agent_py_agent/agent", "agent_py_agent/config"],
        cwd=_REPO, check=True, timeout=90,
    )
    with tarfile.open(archive) as source:
        source.extractall(destination, filter="data")
    archive.unlink()
    return destination


def _legacy(source, action, compact, gateway, request_id, refs=None):
    completed = subprocess.run(
        [sys.executable, "-I", "-B", *(("-X", "gil=0") if _NO_GIL else ()), "-c", _LEGACY_PROGRAM, str(source), action,
         str(compact), str(gateway), request_id, json.dumps(refs), "1" if _NO_GIL else "0"],
        cwd=compact.parent, check=True, capture_output=True, text=True, timeout=40,
    )
    return json.loads(completed.stdout)


def _owner(tmp_path, identity):
    owner = resolve_owner_home(tmp_path, identity)
    owner.home_dir.mkdir(parents=True)
    runtime_db = owner.home_dir / "runtime.db"
    RuntimeRepository(runtime_db)
    retire_parked_runtime_connections(runtime_db)
    return owner


def _run_cli(capsys, owner, *arguments):
    code = rollback_cli.main(["--owner-home", str(owner.home_dir), *arguments])
    return code, json.loads(capsys.readouterr().out)


def _compact_archive(compact):
    for stamp in (_NOW, _NOW + _GRACE):
        for _ in range(32):
            receipt = compact_legacy_compact_evidence_slice(
                compact, now=stamp, max_ms=500, unlink_grace_seconds=_GRACE,
            )
            assert not receipt["errors"], receipt
            if receipt["complete"]:
                break
        else:
            pytest.fail(f"Compact 封段游标未完成：{receipt}")


def _gateway_archive(gateway, request_id, identity):
    from agent_py_agent.agent.user_space import kept_files

    paths = gateway_paths_from_root(gateway)
    submitted = {
        "id": request_id, "kind": "ask", "user_id": identity.owner_id,
        "prompt": "终态回读", "metadata": {"channel": identity.provider},
    }
    response = {"id": request_id, "ok": True, "status": "done", "ended_at": _NOW, "output": request_id}
    terminal = recovery._terminal_gateway_request_payload(request_id, submitted, response)
    filename = request_id + ".json"
    canonical = paths.terminal / filename
    projected = recovery.gateway_terminal_projection_folder(paths, response) / filename
    response_path = paths.responses / filename
    with kept_files.writable_process_scope(False):
        write_json_file_atomic(canonical, terminal)
        write_json_file_atomic(projected, terminal)
        write_json_file_atomic(response_path, response)
        recovery.mark_gateway_terminal_projection_complete(paths, request_id, response)
        originals = {path: kept_bytes(path) for path in (canonical, response_path)}
        for stamp in (_NOW, _NOW + _GRACE):
            for _ in range(32):
                receipt = runtime_file_retention.compact_legacy_gateway_terminal_slice(
                    paths, now=stamp, max_ms=500, unlink_grace_seconds=_GRACE,
                )
                assert not receipt["errors"], receipt
                if receipt["complete"]:
                    break
            else:
                pytest.fail(f"Gateway 封段游标未完成：{receipt}")
    assert all(not path.exists() for path in originals)
    discard_budgeted_writer(ready_index_database(paths.inbox))
    discard_budgeted_writer(RecoveryPendingIndex(paths.root).path)
    return originals


@pytest.mark.parametrize("identity", [_LOCAL, _FEISHU], ids=["tui", "feishu"])
def test_cold_segments_restore_through_1203_readers(tmp_path, capsys, legacy_source, identity):
    owner = _owner(tmp_path, identity)
    local = resolve_owner_home(tmp_path, _LOCAL)
    gateway = local.workspace_dir / "runtime/services/gateway"
    gateway.mkdir(parents=True, mode=0o700)
    request_id = f"wave-r-{identity.provider}-request"
    compact = owner.compact_dir
    refs = _legacy(legacy_source, "write", compact, gateway, request_id)
    compact_originals = {
        compact / "evidence" / _THREAD / refs["payload"]["ref"],
        compact / "evidence" / _THREAD / "timeline" / refs["node"]["ref"]["ref"],
    }
    original_bytes = {path: path.read_bytes() for path in compact_originals}
    _compact_archive(compact)
    assert all(not path.exists() for path in compact_originals)
    gateway_originals = _gateway_archive(gateway, request_id, identity)
    original_bytes.update(gateway_originals)
    before = _legacy(legacy_source, "read", compact, gateway, request_id, refs)
    assert before == {"payload": None, "node": None, "terminal": {}}

    gateway_args = ()
    if identity == _FEISHU:
        code, missing = _run_cli(capsys, owner)
        assert code == 2 and missing["state"] == "refused", missing
        assert missing["error_code"] == "GATEWAY_ROLLBACK_ROOT_REQUIRED"
        assert missing["gateway_projections"]["state"] == "refused"
        code, skipped = _run_cli(capsys, owner, "--skip-gateway")
        assert code == 0, skipped
        assert skipped["gateway_projections"]["state"] == "skipped"
        assert skipped["gateway_projections"]["checked"] == []
        gateway_args = ("--gateway-root", str(gateway))

    code, preview = _run_cli(capsys, owner, *gateway_args)
    assert code == 0 and preview["state"] == "preview", preview
    assert preview["gateway_projections"]["root"] == str(gateway.resolve())
    assert isinstance(preview["gateway_projections"]["checked"], list)
    for lane in ("compact_evidence_pack", "gateway_terminal_pack"):
        assert preview[lane]["state"] == "preview"
        assert preview[lane]["indexed"] >= 2
    assert all(not path.exists() for path in original_bytes)

    if identity == _FEISHU:
        code, owner_only = _run_cli(capsys, owner, "--skip-gateway", "--apply")
        assert code == 0 and owner_only["state"] == "ready", owner_only
        assert owner_only["gateway_projections"] == {"root": None, "checked": [], "state": "skipped"}
        assert owner_only["compact_evidence_pack"]["restored"] == len(compact_originals)
        assert all(path.read_bytes() == original_bytes[path] for path in compact_originals)
        assert all(not path.exists() for path in gateway_originals)

    code, applied = _run_cli(capsys, owner, *gateway_args, "--apply")
    assert code == 0 and applied["state"] == "ready", applied
    assert applied["gateway_projections"]["state"] == "ready"
    for lane in ("compact_evidence_pack", "gateway_terminal_pack"):
        observed = applied[lane]
        assert observed["invalid"] == observed["conflicts"] == 0
        assert observed["restored"] + observed["unchanged"] == preview[lane]["indexed"]
    assert all(path.read_bytes() == expected for path, expected in original_bytes.items())
    restored = _legacy(legacy_source, "read", compact, gateway, request_id, refs)
    assert restored["payload"] == {"messages": [{"role": "user", "content": request_id}]}
    assert restored["node"] == {"generation": 7, "request": request_id}
    assert restored["terminal"]["output"] == request_id

    code, repeated = _run_cli(capsys, owner, *gateway_args, "--apply")
    assert code == 0 and repeated["state"] == "ready", repeated
    # 再做一遍也是同样的结果；网关那一份会重新核一遍再写回，所以只看总数和文件本身。
    for lane in ("compact_evidence_pack", "gateway_terminal_pack"):
        assert repeated[lane]["restored"] + repeated[lane]["unchanged"] == applied[lane]["indexed"]
    assert all(path.read_bytes() == expected for path, expected in original_bytes.items())


@pytest.mark.parametrize("missing", ["index", "volume"])
def test_incomplete_compact_archive_cannot_report_ready(tmp_path, capsys, legacy_source, missing):
    owner = _owner(tmp_path, _FEISHU)
    _legacy(legacy_source, "write", owner.compact_dir, owner.workspace_dir, "rollback-incomplete")
    _compact_archive(owner.compact_dir)
    segments = owner.compact_dir / "segments"
    volume, = segments.glob("*.cepack")
    missing_path = segments / "index.sqlite3" if missing == "index" else volume
    missing_path.rename(tmp_path / missing_path.name)
    for flags in ((), ("--apply",)):
        code, report = _run_cli(capsys, owner, "--skip-gateway", *flags)
        assert report["state"] != "ready"
        if flags or missing == "index":
            assert code == 2
            assert report["state"] == "refused"
            assert report["compact_evidence_pack"]["state"] == "refused"


def test_gateway_rollback_refuses_incorrect_indexed_digest(tmp_path, capsys):
    owner = _owner(tmp_path, _LOCAL)
    gateway = owner.workspace_dir / "runtime/services/gateway"
    gateway.mkdir(parents=True, mode=0o700)
    request_id = "rollback-corrupt-gateway-index"
    originals = _gateway_archive(gateway, request_id, _LOCAL)
    paths = gateway_paths_from_root(gateway)
    with runtime_file_retention._segment_index(paths, write=True) as index, index:
        changed = index.execute(
            "UPDATE gw_seg_files SET sha256 = ? WHERE directory = ? AND name = ?",
            ("0" * 64, "requests/terminal", f"{request_id}.json"),
        )
        assert changed.rowcount == 1

    code, report = _run_cli(capsys, owner, "--apply")
    assert code == 2 and report["state"] == "refused", report
    pack = report["gateway_terminal_pack"]
    assert pack["restored"] + pack["unchanged"] == pack["indexed"]
    assert pack["invalid"] == pack["conflicts"] == 0
    assert pack["reason"] == "gateway_terminal_loose_digest_mismatch"
    assert all(path.read_bytes() == raw for path, raw in originals.items())


def test_every_cold_segment_slice_is_registered_for_1203_rollback():
    producers = {}
    pattern = re.compile(r"compact_legacy_\w+_slice")
    for directory in ("agent", "cli"):
        for path in (_REPO / "agent_py_agent" / directory).rglob("*.py"):
            source = path.read_text(encoding="utf-8")
            if "compact_legacy_" not in source:
                continue
            for node in ast.parse(source, filename=str(path)).body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and pattern.fullmatch(node.name):
                    assert node.name not in producers, (node.name, path, producers.get(node.name))
                    producers[node.name] = f"{path.relative_to(_REPO)}:{node.lineno}"
    handlers = rollback_cli._ROLLBACK_SEGMENT_HANDLERS
    assert producers
    assert not (missing := producers.keys() - handlers.keys()), {name: producers[name] for name in missing}
    assert not (stale := handlers.keys() - producers.keys()), stale
    assert all(callable(handler) for handler in handlers.values())

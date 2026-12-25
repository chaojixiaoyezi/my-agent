"""渠道投影 WAL 策略与离线回退的双 owner 合同。"""

import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.adapter.delivery import PendingGatewayReply, _record_key, _reply_due_at
from agent_py_agent.agent.adapter.ingress import build_gateway_ingress_record
from agent_py_agent.agent.adapter.ingress_index import IngressIndex
from agent_py_agent.agent.gateway_parts.recovery_pending_index import private_projection_connection
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.runtime_db.recovery_guard import retire_parked_runtime_connections
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.prepare_runtime_db_rollback import main as rollback_main

_REPO = Path(__file__).resolve().parents[2]
_1203 = "ab49748e153dcd5cbbd1cb1086f8eb0d6393ae2e"
_READER_SOURCE = "agent_py_agent/agent/io/readonly_sqlite.py"
_INGRESS = "channel-delivery/ingress/index.sqlite3"
_PENDING = "channel-delivery/pending.sqlite3"
_OWNER_PENDING = "data/" + _PENDING
_NO_GIL = getattr(sys, "_is_gil_enabled", lambda: True)() is False
_PYTHON = [sys.executable, "-I", "-B", *(("-X", "gil=0") if _NO_GIL else ())]
_OLD_READER = """
import json
import sys
from pathlib import Path

source, path, query, expect_no_gil = sys.argv[1:]
sys.path.insert(0, source)
from agent_py_agent.agent.io import readonly_sqlite

if expect_no_gil == "1":
    assert not sys._is_gil_enabled()
assert Path(readonly_sqlite.__file__).resolve().is_relative_to(Path(source).resolve())
with readonly_sqlite.readonly_sqlite_connection(Path(path)) as db:
    assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
    print(json.dumps(db.execute(query).fetchall()))
"""
_LOCKED_ADAPTER = """
import json
import subprocess
import sys
from pathlib import Path

repo, kind, spool, expect_no_gil, *cli_args = sys.argv[1:]
sys.path.insert(0, repo)
from agent_py_agent.agent.adapter.delivery import _maintain_delivery_projection
from agent_py_agent.agent.gateway_parts import recovery_pending_index
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.io.sqlite_probe import _require_no_local_database_handles

if expect_no_gil == "1":
    assert not sys._is_gil_enabled()
receipts = []

def probe():
    code = ("import sys; sys.path.insert(0, sys.argv.pop(1)); "
            "from agent_py_agent.cli.prepare_runtime_db_rollback import main; sys.exit(main())")
    gil_flags = ("-X", "gil=0") if expect_no_gil == "1" else ()
    result = subprocess.run(
        [sys.executable, "-I", "-B", *gil_flags, "-c", code, repo, *cli_args],
        capture_output=True, text=True, timeout=30,
    )
    receipts.append([result.returncode, json.loads(result.stdout)])

def probe_with_transaction(db):
    # 暂停在真实维护连接内，子 CLI 必须跨进程看到 SQLite 锁。
    db.execute("BEGIN IMMEDIATE")
    try:
        probe()
    finally:
        db.rollback()

target = Path(spool) / ("ingress/index.sqlite3" if kind in {"ingress", "ingress-fence"} else "pending.sqlite3")
if kind == "ingress-fence":
    checkout = recovery_pending_index.checkout_budgeted_writer

    def probe_before_checkout(path, *args, **kwargs):
        if not receipts:
            # 写者已持有路径锁，此时 SQLite 主库仍无本地句柄。
            assert path == target
            _require_no_local_database_handles(path)
            probe()
        return checkout(path, *args, **kwargs)

    recovery_pending_index.checkout_budgeted_writer = probe_before_checkout
else:
    recovery_pending_index.maintain_private_projection = probe_with_transaction
try:
    _maintain_delivery_projection(target)
finally:
    discard_budgeted_writer(target)
assert len(receipts) == 1
print(json.dumps(receipts[0]))
"""


@pytest.fixture(scope="module")
def legacy_source(tmp_path_factory):
    configured = os.environ.get("MY_AGENT_ROLLBACK_SRC")
    if configured:
        candidate = Path(configured).resolve()
        if (candidate / ".git").exists():
            head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=candidate, text=True, timeout=10)
            status = subprocess.check_output(
                ["git", "status", "--porcelain", "--", "agent_py_agent"], cwd=candidate, text=True, timeout=10,
            )
            if head.strip() == _1203 and not status:
                return candidate
        elif (candidate / _READER_SOURCE).is_file():
            return candidate

    destination = tmp_path_factory.mktemp("channel-reader-1203")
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


def _seed_legacy_pending_projection(path: Path, record: PendingGatewayReply) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with private_projection_connection(path) as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS pending (
                key TEXT PRIMARY KEY, stable_id TEXT NOT NULL, created_at REAL NOT NULL,
                due_at REAL NOT NULL, watch_kind TEXT NOT NULL, request_id TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS intents (key TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS migration (legacy INTEGER NOT NULL, cookie TEXT NOT NULL);
        """)
        db.execute("INSERT INTO migration SELECT 0, '' WHERE NOT EXISTS (SELECT 1 FROM migration)")
        db.execute(
            "INSERT OR REPLACE INTO pending VALUES (?, ?, ?, ?, ?, ?)",
            (_record_key(record.stable_id), record.stable_id, record.created_at,
             _reply_due_at(record), record.watch_kind, record.request_id),
        )


@pytest.fixture(params=[
    pytest.param(OwnerIdentity.local_main(), id="local-main"),
    pytest.param(OwnerIdentity.provider_user("feishu", "ou_rollback"), id="scoped-feishu"),
])
def channel_projections(tmp_path, request):
    owner = resolve_owner_home(tmp_path, request.param)
    owner.home_dir.mkdir(parents=True)
    runtime = owner.home_dir / "runtime.db"
    RuntimeRepository(runtime)
    retire_parked_runtime_connections(runtime)

    # 自定义 Gateway 根也使用同一角色规则，独立于 owner 的目录名。
    gateway = tmp_path / "shared" / "data"
    spool = gateway / "channel-delivery"
    row = build_gateway_ingress_record(channel="feishu", user_id="ou_rollback", conversation_id="oc_rollback",
                                       provider_message_id="om_rollback", content="入站", metadata={}, timestamp=1)
    shared = PendingGatewayReply("shared-reply", "feishu", "ou_rollback", "om_rollback", created_at=1)
    host = PendingGatewayReply("owner-host", request.param.provider, "owner-target", "owner-message", created_at=2)
    files = (
        (gateway / _INGRESS, "SELECT ingress_id FROM ingress", row.ingress_id),
        (gateway / _PENDING, "SELECT stable_id FROM pending", shared.stable_id),
        (owner.home_dir / _OWNER_PENDING, "SELECT stable_id FROM pending", host.stable_id),
    )
    try:
        IngressIndex(spool / "ingress", legacy=False).settle(row.ingress_id, row)
        _seed_legacy_pending_projection(gateway / _PENDING, shared)
        _seed_legacy_pending_projection(owner.home_dir / _OWNER_PENDING, host)
        for path, query, value in files:
            with private_projection_connection(path) as db:
                assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
                assert db.execute("PRAGMA synchronous").fetchone() == (1,)
                assert db.execute(query).fetchall() == [(value,)]
    finally:
        for path, _, _ in files:
            discard_budgeted_writer(path)
    return owner.home_dir, gateway, files


def _header(path):
    with path.open("rb") as source:
        source.seek(18)
        return source.read(2)


def _identity(path):
    info = path.stat()
    return info.st_dev, info.st_ino


def _without_journal_sidecars(path):
    return not any(path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal"))


def test_channel_projection_rollback_opens_with_1203(channel_projections, legacy_source, capsys):
    owner, gateway, files = channel_projections
    args = ["--owner-home", str(owner), "--gateway-root", str(gateway)]
    identities = {path: _identity(path) for path, _, _ in files}

    assert rollback_main(args) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "preview"
    assert {_header(path) for path, _, _ in files} == {b"\x02\x02"}

    assert rollback_main([*args, "--apply"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["state"] == "ready"
    for section, root, expected in (
        ("gateway_projections", gateway, {_INGRESS, _PENDING}),
        ("owner_projections", owner, {_OWNER_PENDING}),
    ):
        assert Path(receipt[section]["root"]) == root.resolve()
        assert {entry["path"] for entry in receipt[section]["checked"] if entry["checkpointed"]} == expected

    for path, query, expected in files:
        assert _header(path) == b"\x01\x01"
        assert _identity(path) == identities[path]
        assert _without_journal_sidecars(path)
        result = subprocess.run(
            [*_PYTHON, "-c", _OLD_READER, str(legacy_source), str(path), query, "1" if _NO_GIL else "0"],
            cwd=owner, check=True, capture_output=True, text=True, timeout=30,
        )
        assert json.loads(result.stdout) == [[expected]]
        assert _without_journal_sidecars(path)


@pytest.mark.parametrize("kind", ["ingress", "ingress-fence", "reply", "owner"])
def test_channel_projection_active_adapter_refuses_before_checkpoint(channel_projections, kind, capsys):
    owner, gateway, files = channel_projections
    scope = owner / "data" if kind == "owner" else gateway
    gateway_args = ["--skip-gateway"] if kind == "owner" else ["--gateway-root", str(gateway)]
    owner_args = ["--owner-home", str(owner), *gateway_args]
    runtime = owner / "runtime.db"
    # 模拟 1204 已发布的换代标记，使无锁回退必须写入 runtime.db。
    with closing(sqlite3.connect(runtime)) as db:
        db.executemany("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)", (
            ("tool_result_blob_prior_schema_generation", "0"),
            ("tool_result_blob_generation_owner", "tool_result_blob.v1"),
            ("schema_generation", "2"),
        ))
        db.commit()
    result = subprocess.run(
        [*_PYTHON, "-c", _LOCKED_ADAPTER, str(_REPO), kind, str(scope / "channel-delivery"),
         "1" if _NO_GIL else "0", *owner_args, "--apply"],
        cwd=owner, check=True, capture_output=True, text=True, timeout=60,
    )
    code, receipt = json.loads(result.stdout)
    assert code == 2
    assert (receipt["state"], receipt["effect_outcome"]) == ("refused", "not_started")
    prefix = "OWNER" if kind == "owner" else "GATEWAY"
    assert receipt["error_code"] == prefix + "_PROJECTION_ROLLBACK_BLOCKED"
    assert {_header(path) for path, _, _ in files} == {b"\x02\x02"}
    query = "SELECT value FROM metadata WHERE key='schema_generation'"
    with closing(sqlite3.connect(runtime)) as db:
        assert db.execute(query).fetchone() == ("2",)
    assert rollback_main([*owner_args, "--apply"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"
    with closing(sqlite3.connect(runtime)) as db:
        assert db.execute(query).fetchone() == ("0",)


def test_skip_gateway_still_restores_owner_projection(channel_projections, capsys):
    owner, _, files = channel_projections
    assert rollback_main(["--owner-home", str(owner), "--skip-gateway", "--apply"]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["state"] == "ready"
    assert receipt["gateway_projections"]["state"] == "skipped"
    assert {entry["path"] for entry in receipt["owner_projections"]["checked"] if entry["checkpointed"]} == {
        _OWNER_PENDING,
    }
    assert [_header(path) for path, _, _ in files] == [b"\x02\x02", b"\x02\x02", b"\x01\x01"]


@pytest.mark.parametrize("relative_path", ["other/index.sqlite3", "other/ingress/index.sqlite3", "other/pending.sqlite3"])
def test_unrelated_projection_names_stay_delete(tmp_path, relative_path):
    path = tmp_path / relative_path
    with private_projection_connection(path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert db.execute("PRAGMA synchronous").fetchone() == (2,)
    discard_budgeted_writer(path)

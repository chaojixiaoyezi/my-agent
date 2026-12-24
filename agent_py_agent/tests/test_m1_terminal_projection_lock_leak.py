"""终态投影确认缺席的松散键时不再逐名留下空 .json.lock；在写者和更新版本保持原锁。

从 265（80930c272）拆出的锁泄漏部分：真实副本上主线 30 分钟在 requests/terminal 留下约 1.1 万把空锁，
本修复同期为 0 新增。两种 owner 同一路径。
"""
from __future__ import annotations

import time
from dataclasses import asdict

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.gateway_parts import io, owner_retention, recovery
from agent_py_agent.agent.gateway_parts import runtime_file_retention as segments
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import owner_identity_from_owner_id

_OWNERS = ("local/main", "providers/feishu/users/sample")


@pytest.fixture(params=_OWNERS)
def paths(tmp_path, request):
    with kept_files.writable_process_scope(False):
        paths = gateway_paths_from_root(tmp_path / "owners" / request.param / "workspace/runtime/services/gateway")
        ensure_gateway_folders(paths)
        yield paths


def _settled(paths, key):
    """走原提交、答复与投影完成路径，得到一条松散主件已封存移走的已结算请求。"""
    owner = paths.root.parents[3]
    owner_id = owner.relative_to(next(path for path in owner.parents if path.name == "owners")).as_posix()
    identity = owner_identity_from_owner_id(owner_id)
    submission = {"id": key, "kind": "ask", "prompt": "请确认收到", "user_id": identity.owner_id,
                  "metadata": {"channel": identity.provider}, "owner_id": owner_id, REQUEST_OWNER_KEY: asdict(identity)}
    response = {"id": key, "ok": True, "status": "done", "ended_at": time.time(), "output": "收到"}
    name = key + ".json"
    segments.start_gateway_terminal_packing(paths, deadline=time.monotonic() + 5)
    row = recovery._terminal_gateway_request_payload(key, submission, response)
    recovery._commit_gateway_terminal_request(paths, paths.processing / name, paths.done, key, row)
    io.write_json_file_atomic(paths.responses / name, response)
    recovery.mark_gateway_terminal_projection_complete(paths, key, response, settlement_pending=False)
    assert not (paths.terminal / name).exists()


def test_projector_forgets_only_absent_loose_versions_without_creating_lock(paths):
    _settled(paths, "cold")
    index = RecoveryPendingIndex(paths.root)
    index.begin("terminal", "absent")
    assert len(index.versions("terminal", ("cold", "absent"))) == 2
    assert not list(paths.terminal.glob("*.lock"))
    assert recovery.repair_gateway_terminal_projections(paths, agent=None, full_scan=True) == (0, [])
    assert not index.versions("terminal", ("cold", "absent"))
    assert not list(paths.terminal.glob("*.lock"))
    assert owner_retention.gateway_terminal_exists(paths, "cold.json")


def test_projector_keeps_in_progress_writer_and_newer_version(paths):
    index = RecoveryPendingIndex(paths.root, blocking=False)
    path = paths.terminal / "writing.json"
    old = index.begin("terminal", path.stem)
    with locked_json_path(path):
        version = index.begin("terminal", path.stem)
        assert not recovery._ack_terminal_projection(paths, path, index, version)
        assert index.versions("terminal", (path.stem,)) == ((path.stem, version, 1),)
    assert recovery._ack_terminal_projection(paths, path, index, old)
    assert index.versions("terminal", (path.stem,)) == ((path.stem, version, 1),)
    assert path.with_name(path.name + ".lock").exists()


def test_ack_of_absent_terminal_name_leaves_no_lock_file(paths):
    """真实副本上主线投影器逐名确认已封存移走的终态，每个名字留下一把空锁（30 分钟约 1.1 万把）。"""
    _settled(paths, "packed")
    index = RecoveryPendingIndex(paths.root, blocking=False)
    canonical = paths.terminal / "packed.json"
    version = index.begin("terminal", canonical.stem)
    assert recovery._ack_terminal_projection(paths, canonical, index, version)
    assert not index.versions("terminal", (canonical.stem,))
    assert not canonical.with_name(canonical.name + ".lock").exists()
    assert not list(paths.terminal.glob("*.lock"))

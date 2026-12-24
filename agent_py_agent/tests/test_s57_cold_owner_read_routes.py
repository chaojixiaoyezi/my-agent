"""S5-7：只读查询不为冷 owner 构造 Agent。

真实 GatewayHTTPServer（单进程、按用户 owner 隔离、echo 模型、私有 HOME），计数唯一构造入口
owner_scoped_pool.build_owner_scoped_agent：冷 owner 的会话历史、原文分页与控制回执线程解析零构造、不写 owner
目录，且与同 owner 驻留后的回执逐字段一致；驻留 owner 仍读其实例原 Store；受管账号拒绝与跨 owner 隔离不变。
"""
from __future__ import annotations

import http.client
import json
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_scoped_pool
from agent_py_agent.agent.conversation.display_archive import archive_display_rows
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.control_operation_service import (
    read_gateway_control_operation,
)
from agent_py_agent.agent.gateway_parts.http_service import (
    GatewayHTTPServer,
    GatewayHTTPServerParams,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.request_worker import _owner_pool
from agent_py_agent.agent.io import sqlite_pool
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_gateway_client_history_healthy20 import seed, snapshot

_HISTORY = {"conversation_id": "shared-name", "limit": 2}


@dataclass
class _Case:
    server: GatewayHTTPServer
    root: Path
    stores: dict
    threads: dict
    builds: list
    lock: threading.Lock

    def built(self) -> list:
        with self.lock:
            return list(self.builds)


# LLM: 计数包住唯一构造入口；池在首个需要它的请求时才绑定该入口，因此须在启动 Gateway 前替换。
# 函数用途: 启动带两名已有会话 owner 的真实单进程 Gateway，并记录每次 owner Agent 构造。
@pytest.fixture
def case(tmp_path, monkeypatch):
    root = (tmp_path / "home").resolve()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MY_AGENT_HOME", str(root))
    assert root != (Path.home() / ".my-agent").resolve()
    builds, lock = [], threading.Lock()
    real = owner_scoped_pool.build_owner_scoped_agent

    def counting(base_config, agent_root, owner, *args, **kwargs):
        with lock:
            builds.append(owner.owner_id)
        return real(base_config, agent_root, owner, *args, **kwargs)

    monkeypatch.setattr(owner_scoped_pool, "build_owner_scoped_agent", counting)
    config = AgentConfig(my_agent_home=str(root), gateway_per_user_owner_scoping=True,
                         conversation_workspace=str(tmp_path / "main-conversations"), model_backend="echo",
                         enable_plugins=False, enable_subagents=False, prompt_files=[])
    stores, threads = {}, {}
    for actor in ("alice", "bob"):
        stores[actor], threads[actor] = seed(config, home_paths(root), OwnerIdentity.provider_user("local", actor),
                                             actor, "shared-name")
    agent = SimpleAgent(config, tmp_path / "workspace")
    server = GatewayHTTPServer(0, gateway_paths_from_root(tmp_path / "gateway"), params=GatewayHTTPServerParams(agent=agent))
    server.start()
    kept_files.close_connections()
    sqlite_pool.retire_idle_connections(now=float("inf"))
    try:
        yield _Case(server, root, stores, threads, builds, lock)
    finally:
        server.stop()


def _post(case, path, body, actor):
    connection = http.client.HTTPConnection("127.0.0.1", case.server.server.server_address[1], timeout=30)
    try:
        connection.request("POST", path, json.dumps(body), headers={
            "Content-Type": "application/json", "X-Gateway-Token": case.server._local_client_credential,
            "X-User-Id": actor, "X-Channel": "local"})
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _warm(case, actor):
    return _owner_pool(case.server.agent).get(OwnerIdentity.provider_user("local", actor))


def _help(case, actor):
    status, body = _post(case, "/control", {"command": "/help", "conversation_id": "shared-name",
                                            "metadata": {"message_id": "msg-" + uuid.uuid4().hex}}, actor)
    assert status == 200, body
    return body, read_gateway_control_operation(case.server.paths, body["operation_id"])


def test_cold_history_reads_canonical_store_and_matches_warm_payload(case):
    before = snapshot(case.root)
    status, cold = _post(case, "/client/history", _HISTORY, "alice")
    assert status == 200 and cold["ok"] is True, cold
    assert cold["thread_id"] == case.threads["alice"].thread_id
    assert [turn["assistant_message"] for turn in cold["turns"]] == ["alice回答6", "alice回答7"]
    # 冷读不构造、不登记、不写 owner 目录（含数据库与运行时目录）。
    assert case.built() == [] and snapshot(case.root) == before
    _warm(case, "alice")
    status, warm = _post(case, "/client/history", _HISTORY, "alice")
    assert status == 200 and warm == cold
    assert case.built() == ["alice"]


def test_resident_owner_history_still_reads_its_live_store(case):
    resident = _warm(case, "bob")
    threads = resident.conversation_store.threads
    real, calls = threads.resolve_report, []

    def spy(**kwargs):
        calls.append(kwargs["channel_user_id"])
        return real(**kwargs)

    threads.resolve_report = spy
    status, body = _post(case, "/client/history", _HISTORY, "bob")
    assert status == 200 and body["thread_id"] == case.threads["bob"].thread_id
    assert calls == ["bob"] and case.built() == ["bob"]


def test_cold_history_never_crosses_owner_and_unknown_owner_creates_nothing(case):
    status, bob = _post(case, "/client/history", _HISTORY, "bob")
    assert status == 200 and bob["thread_id"] == case.threads["bob"].thread_id
    assert "alice" not in json.dumps(bob, ensure_ascii=False)
    home = resolve_owner_home(case.root, OwnerIdentity.provider_user("local", "carol")).home_dir
    status, cold = _post(case, "/client/history", _HISTORY, "carol")
    assert status == 200 and cold["ok"] is True and not cold.get("turns"), cold
    assert case.built() == [] and not home.exists()
    _warm(case, "carol")
    assert _post(case, "/client/history", _HISTORY, "carol") == (200, cold)


def test_managed_account_history_keeps_original_refusal_without_building(case):
    LocalUserLifecycle(LocalUserStore(case.root)).create("dana", idempotency_key="managed_dana_0001")
    refused = {"ok": False, "load_errors": [{"error_code": "CLIENT_HISTORY_LOAD_FAILED",
                                             "error_type": "OwnerScopeUnavailableError"}]}
    status, first = _post(case, "/client/history", _HISTORY, "dana")
    assert status == 200 and {key: first.get(key) for key in refused} == refused, first
    _warm(case, "alice")
    status, second = _post(case, "/client/history", _HISTORY, "dana")
    assert status == 200 and second == first
    assert case.built() == ["alice"]


def test_cold_display_page_reads_archive_without_building_and_denies_other_owner(case):
    ref = archive_display_rows(SimpleNamespace(conversation_store=case.stores["alice"]),
                               thread_id=case.threads["alice"].thread_id, rows=[{"text": "完整原文"}])
    page = {"conversation_id": "shared-name", "reference": ref, "page_index": 0}
    status, cold = _post(case, "/client/display-page", page, "alice")
    assert status == 200 and cold["ok"] is True and "完整原文" in json.dumps(cold, ensure_ascii=False), cold
    status, denied = _post(case, "/client/display-page", page, "bob")
    assert status == 403 and denied["error_code"] == "DISPLAY_SCOPE_DENIED", denied
    assert case.built() == []
    _warm(case, "alice")
    assert _post(case, "/client/display-page", page, "alice") == (200, cold)
    assert case.built() == ["alice"]


def test_control_receipt_binds_thread_for_cold_owner_without_building(case):
    cold, receipt = _help(case, "alice")
    assert receipt.conversation_thread_id == case.threads["alice"].thread_id
    assert receipt.state == "completed" and case.built() == []
    _warm(case, "alice")
    warm, warm_receipt = _help(case, "alice")
    assert warm_receipt.conversation_thread_id == receipt.conversation_thread_id
    assert warm_receipt.result == receipt.result
    volatile = {"operation_id", "receipt_id", "created_at", "updated_at"}
    assert {k: v for k, v in warm.items() if k not in volatile} == {k: v for k, v in cold.items() if k not in volatile}
    assert case.built() == ["alice"]

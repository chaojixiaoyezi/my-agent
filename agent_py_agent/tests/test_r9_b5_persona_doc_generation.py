"""R9-B5 回归：Persona 文档代次缓存一致性、工厂 AGENTS 账本失效与受管治理锁解耦。"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path

import pytest

from agent_py_agent.agent.capability import persona_repository as persona_repo_mod
from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
from agent_py_agent.agent.capability.agents_write_contract import (
    AgentsWriteAuthorization,
    AgentsWriteContext,
    write_intent_digest,
)
from agent_py_agent.agent.capability.persona_repository import PersonaRepository
from agent_py_agent.agent.common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from agent_py_agent.agent.common.json_io import append_private_jsonl_records
from agent_py_agent.agent.path_access_policy import PathAccessPolicy
from agent_py_agent.agent.user_space import managed_user_governance as governance_mod
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.tests.test_ctxopt_prompt_persona import LEGACY_AGENTS


def _repo(owner_home: Path) -> PersonaRepository:
    owner_home.mkdir(parents=True, exist_ok=True)
    for name in ("SOUL.md", "USER.md", "AGENTS.md"):
        path = owner_home / name
        if not path.exists():
            path.write_text(f"# {name[:-3]}\n", encoding="utf-8")
    return PersonaRepository(
        owner_home=owner_home,
        soul_path=owner_home / "SOUL.md",
        user_path=owner_home / "USER.md",
        agents_path=owner_home / "AGENTS.md",
    )


def _select_local_source(source: AgentsSourceRepository, target_path: Path) -> None:
    snap = source.configuration()
    content_sha = source.load().snapshot.content_sha256
    now = 1000.0
    value = {"kind": "local_path", "locator": str(target_path)}
    auth = AgentsWriteAuthorization(
        1,
        "host-auth",
        source.owner,
        source.owner,
        "thread",
        "turn",
        "request",
        "set_source",
        snap.configuration_cas,
        content_sha,
        now - 1,
        now + 100,
        "host-request",
        "",
        write_intent_digest("set_source", value),
    )
    ctx = AgentsWriteContext(
        1,
        source.owner,
        source.owner,
        "thread",
        "turn",
        "request",
        "set_source",
        snap.configuration_cas,
        content_sha,
        now,
        "user_dialogue",
        auth,
        (),
        False,
        False,
        "",
        auth.intent_sha256,
    )
    result = source.set_source(value["kind"], value["locator"], authorization=auth, context=ctx)
    assert result.kind == "local_path"


def test_atomic_replace_during_read_crossing_trust_window_never_caches_stale_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "owner-cross"
    repo = _repo(home)
    path = home / "SOUL.md"
    before = "# SOUL\nUse the original project name.\n"
    after = "# SOUL\nUse the approved project name.\n"
    path.write_text(before, encoding="utf-8")

    original_sanitize = persona_repo_mod._sanitize_persona_text
    reader_ready = threading.Event()
    release = threading.Event()
    captured: dict[str, str] = {}

    def gated_sanitize(raw: str) -> tuple[str, int]:
        if threading.current_thread().name == "first-reader" and not reader_ready.is_set():
            reader_ready.set()
            assert release.wait(timeout=15.0)
        return original_sanitize(raw)

    monkeypatch.setattr(persona_repo_mod, "_sanitize_persona_text", gated_sanitize)
    old_inode = path.lstat().st_ino
    worker = threading.Thread(
        name="first-reader",
        target=lambda: captured.update(first=repo.load("soul").content),
    )
    worker.start()
    try:
        assert reader_ready.wait(timeout=10.0)
        staged = home / "editor-save"
        staged.write_text(after, encoding="utf-8")
        os.replace(staged, path)
        time.sleep(CACHE_TRUST_AGE_SECONDS + 0.16)
        new_inode = path.lstat().st_ino
    finally:
        release.set()
        worker.join(timeout=10.0)
        monkeypatch.undo()

    assert not worker.is_alive()
    assert old_inode != new_inode
    assert captured["first"] == before
    assert path.read_text(encoding="utf-8") == after

    expected_sha = hashlib.sha256(after.encode("utf-8")).hexdigest()
    post_reads = [repo.load("soul") for _ in range(4)]
    assert [snap.content for snap in post_reads] == [after] * 4
    assert [snap.diagnostic.sha256 for snap in post_reads] == [expected_sha] * 4


@pytest.mark.parametrize("trust_window_bypassed", [False, True])
def test_atomic_replace_during_read_inside_window_never_caches_stale_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trust_window_bypassed: bool
) -> None:
    home = tmp_path / f"owner-inside-{int(trust_window_bypassed)}"
    repo = _repo(home)
    path = home / "USER.md"
    before = "".join(f"- rule {idx:05d}: keep strict validation.\n" for idx in range(45000))
    after = "# USER\nUse the updated preferences.\n"
    path.write_text(before, encoding="utf-8")

    original_sanitize = persona_repo_mod._sanitize_persona_text
    scan_started = threading.Event()
    release_scan = threading.Event()
    observed: list[str] = []

    def gated_sanitize(raw: str) -> tuple[str, int]:
        if threading.current_thread().name == "inside-reader" and not scan_started.is_set():
            scan_started.set()
            if trust_window_bypassed:
                assert release_scan.wait(timeout=10.0)
        return original_sanitize(raw)

    monkeypatch.setattr(persona_repo_mod, "_sanitize_persona_text", gated_sanitize)
    if trust_window_bypassed:
        monkeypatch.setattr(persona_repo_mod, "cache_entry_trustworthy", lambda _ns: True)

    worker = threading.Thread(
        name="inside-reader",
        target=lambda: observed.append(repo.load("user").content),
    )
    worker.start()
    try:
        assert scan_started.wait(timeout=15.0)
        staged = home / "editor.new"
        staged.write_text(after, encoding="utf-8")
        os.replace(staged, path)
    finally:
        release_scan.set()
        worker.join(timeout=30.0)
        monkeypatch.undo()

    assert not worker.is_alive()
    assert observed == [before]
    assert path.read_text(encoding="utf-8") == after

    expected_sha = hashlib.sha256(after.encode("utf-8")).hexdigest()
    later_reads = [repo.load("user") for _ in range(3)]
    assert [snap.content for snap in later_reads] == [after] * 3
    assert [snap.diagnostic.sha256 for snap in later_reads] == [expected_sha] * 3


def test_factory_agents_projection_revoked_immediately_on_source_or_ledger_change(
    tmp_path: Path,
) -> None:
    repo_source = _repo(tmp_path / "ownerA" / "owners" / "local" / "main")
    repo_ledger = _repo(tmp_path / "ownerB" / "owners" / "local" / "main")
    repo_user_then_agents = _repo(tmp_path / "ownerC" / "owners" / "local" / "main")

    for repo in (repo_source, repo_ledger, repo_user_then_agents):
        repo.paths["agents"].write_bytes(LEGACY_AGENTS.encode("utf-8"))

    # ownerC 已有非 AGENTS 的 user 版本账本，验证其缓存后再追加 agents 记录仍会立即失效。
    repo_user_then_agents.versions_path.parent.mkdir(parents=True, exist_ok=True)
    append_private_jsonl_records(
        repo_user_then_agents.versions_path,
        [{"target": "user", "version": 1, "sha256": hashlib.sha256(b"# USER\n").hexdigest()}],
    )

    time.sleep(CACHE_TRUST_AGE_SECONDS + 0.16)

    for repo in (repo_source, repo_ledger, repo_user_then_agents):
        warmed = repo.load("agents")
        assert warmed.content != LEGACY_AGENTS
        assert "factory_seed" in warmed.diagnostic.detail

    mtimes = {
        "source": repo_source.paths["agents"].stat().st_mtime_ns,
        "ledger": repo_ledger.paths["agents"].stat().st_mtime_ns,
        "mixed": repo_user_then_agents.paths["agents"].stat().st_mtime_ns,
    }

    # 1. 写入 agents_source.json（未改动 AGENTS.md mtime）必须取消工厂投影。
    repo_source.versions_path.parent.mkdir(parents=True, exist_ok=True)
    src = AgentsSourceRepository(
        owner="local/main",
        owner_home=repo_source.owner_home,
        path_policy=PathAccessPolicy.from_values(
            mode="full_access",
            agent_home_root=repo_source.owner_home.parents[2],
        ),
    )
    alternate = repo_source.owner_home / "alternate.md"
    alternate.write_text("independent source", encoding="utf-8")
    _select_local_source(src, alternate)
    assert src.config_path.exists()
    assert repo_source.paths["agents"].stat().st_mtime_ns == mtimes["source"]
    assert [repo_source.load("agents").content == LEGACY_AGENTS for _ in range(3)] == [True, True, True]

    # 2. 追加 AGENTS 版本账本记录（未改动 AGENTS.md mtime）必须取消工厂投影。
    agents_sha = hashlib.sha256(LEGACY_AGENTS.encode("utf-8")).hexdigest()
    for key, repo in (("ledger", repo_ledger), ("mixed", repo_user_then_agents)):
        repo.versions_path.parent.mkdir(parents=True, exist_ok=True)
        append_private_jsonl_records(
            repo.versions_path,
            [{"target": "agents", "version": 1, "sha256": agents_sha}],
        )
        assert repo.paths["agents"].stat().st_mtime_ns == mtimes[key]
        vals = [repo.load("agents") for _ in range(3)]
        assert [snap.content == LEGACY_AGENTS for snap in vals] == [True, True, True]
        assert all("factory_seed" not in snap.diagnostic.detail for snap in vals)


def test_managed_user_admin_base_read_never_stalls_peer_owners_cache_hits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    users = LocalUserStore(tmp_path / "host")
    LocalUserLifecycle(users).create("alice", idempotency_key="r9-b5-alice-account-01")
    governance_mod.ManagedUserGovernanceService(users.root).set_persona(
        "alice",
        soul_md="ADMIN SOUL",
        agents_md="ADMIN RULES",
        user_md="profile",
        persona_mode="admin_base_plus_user",
        expected_revision=0,
        idempotency_key="r9-b5-alice-persona-01",
    )
    managed = PersonaRepository.from_owner_result(users.owner_home("alice"))

    peers: list[PersonaRepository] = []
    for idx in range(80):
        home = tmp_path / f"observer-{idx}"
        home.mkdir(parents=True, exist_ok=True)
        for name in ("SOUL.md", "USER.md", "AGENTS.md"):
            (home / name).write_text("# Peer\n", encoding="utf-8")
        peers.append(
            PersonaRepository(
                owner_home=home,
                soul_path=home / "SOUL.md",
                user_path=home / "USER.md",
                agents_path=home / "AGENTS.md",
            )
        )

    time.sleep(CACHE_TRUST_AGE_SECONDS + 0.16)
    assert "ADMIN SOUL" in managed.load("soul").content
    assert all(peer.load("user").content == "# Peer\n" for peer in peers)

    orig_read_bytes_beneath = governance_mod.read_bytes_beneath
    blocked = threading.Event()
    finish = threading.Event()
    started = threading.Barrier(81)
    managed_results: list[str] = []

    def pausing_read_bytes_beneath(root: Path, parts: tuple[str, ...], **kwargs):
        if parts[-1] == "SOUL_ADMIN_BASE.md" and threading.current_thread().name == "managed-reader":
            blocked.set()
            assert finish.wait(timeout=12.0)
        return orig_read_bytes_beneath(root, parts, **kwargs)

    def peer_read(peer: PersonaRepository) -> bool:
        started.wait(timeout=8.0)
        return peer.load("user").content == "# Peer\n"

    monkeypatch.setattr(governance_mod, "read_bytes_beneath", pausing_read_bytes_beneath)
    managed_thread = threading.Thread(
        name="managed-reader",
        target=lambda: managed_results.append(managed.load("soul").content),
    )

    with ThreadPoolExecutor(max_workers=80) as pool:
        managed_thread.start()
        try:
            assert blocked.wait(timeout=8.0)
            peer_futures = [pool.submit(peer_read, peer) for peer in peers]
            started.wait(timeout=8.0)
            done, _ = wait(peer_futures, timeout=0.8)
            completed_while_paused = len(done)
        finally:
            finish.set()
            managed_thread.join(timeout=8.0)
            monkeypatch.undo()

    assert completed_while_paused == 80
    assert not managed_thread.is_alive()
    assert len(managed_results) == 1 and "ADMIN SOUL" in managed_results[0]
    assert all(future.result(timeout=5.0) for future in peer_futures)

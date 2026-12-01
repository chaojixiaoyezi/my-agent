"""R9-B5 回归测试：全局失效屏障消除 Phase 1/expire 交错窗口泄漏，并覆盖中断清理恢复与稳态并发。"""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
from agent_py_agent.agent.capability.persona_repository import PersonaRepository
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.path_access_policy import PathAccessPolicy
from agent_py_agent.agent.prompting_parts import thread_persona as tp
from agent_py_agent.agent.prompting_parts.builder import _render_persona_sections
from agent_py_agent.agent.prompting_parts.thread_persona import (
    RenderedPersonaSections,
    ThreadPersonaScope,
    _read_persona_epoch,
    _snapshot_path,
    _thread_prefix_lock_path,
    expire_thread_personas_containing,
    expire_thread_user_persona_prefixes,
    freeze_thread_persona,
)
from agent_py_agent.tests.test_agents_source_repository import choose


def _make_repo(home: Path, *, agents: str, soul: str = "# SOUL\n- 保持严谨\n", user: str = "# USER\n- 简洁输出\n") -> PersonaRepository:
    home.mkdir(parents=True, exist_ok=True)
    agents_path = home / "AGENTS.md"
    soul_path = home / "SOUL.md"
    user_path = home / "USER.md"
    agents_path.write_text(agents, encoding="utf-8")
    soul_path.write_text(soul, encoding="utf-8")
    user_path.write_text(user, encoding="utf-8")
    return PersonaRepository(
        owner_home=home,
        agents_path=agents_path,
        soul_path=soul_path,
        user_path=user_path,
    )


def _render(repo: PersonaRepository) -> RenderedPersonaSections:
    return _render_persona_sections(repo.snapshot(), _read_persona_epoch(repo.owner_home))


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def test_freeze_invalidation_cut_window_blocks_until_expire_completes_without_leak(tmp_path: Path) -> None:
    home = tmp_path / "owner"
    retired = "retired-release-rule"
    current = "current-release-rule"
    repo = _make_repo(home, agents=f"# AGENTS\n- {retired}\n")

    scope_a = ThreadPersonaScope("thread-a", 0, "p", ("responses", "native"))
    scope_b = ThreadPersonaScope("thread-b", 0, "p", ("responses", "native"))
    old_render = _render(repo)
    for scope in (scope_a, scope_b):
        sections, updates = freeze_thread_persona(home, scope, old_render)
        assert any(retired in chunk for chunk in sections)
        assert updates == ""

    _atomic_write_text(home / "AGENTS.md", f"# AGENTS\n- {current}\n")
    epoch_before = _read_persona_epoch(home)
    outcomes: dict[str, object] = {}
    reads_done = threading.Event()

    def _run_expire() -> None:
        outcomes["expired"] = expire_thread_personas_containing(home, [retired])

    def _run_two_reads() -> None:
        stale_out = freeze_thread_persona(home, scope_b, old_render)
        outcomes["stale_rejected"] = stale_out == ([], "")

        fresh_render = _render(repo)
        assert fresh_render.persona_epoch is not None and fresh_render.persona_epoch > epoch_before
        assert current in fresh_render.sections["agents"]
        assert retired not in fresh_render.sections["agents"]

        sections, updates = freeze_thread_persona(home, scope_b, fresh_render)
        outcomes["fresh_sections"] = sections
        outcomes["fresh_updates"] = updates
        reads_done.set()

    # 持有 A 快照锁迫使全量失效在推进 epoch 后、清理 B 之前暂停。
    with locked_json_path(_snapshot_path(home, scope_a.thread_id)):
        expire_thread = threading.Thread(target=_run_expire, daemon=True)
        expire_thread.start()

        deadline = time.monotonic() + 5.0
        while _read_persona_epoch(home) == epoch_before and time.monotonic() < deadline:
            time.sleep(0.005)
        assert _read_persona_epoch(home) > epoch_before
        assert expire_thread.is_alive()

        reader_thread = threading.Thread(target=_run_two_reads, daemon=True)
        reader_thread.start()
        completed_early = reads_done.wait(timeout=0.35)
        assert completed_early is False
        assert outcomes.get("stale_rejected") is True

    expire_thread.join(timeout=10.0)
    reader_thread.join(timeout=10.0)
    assert not expire_thread.is_alive()
    assert not reader_thread.is_alive()
    assert reads_done.is_set()
    assert outcomes["expired"] == 2

    fresh_sections = outcomes["fresh_sections"]
    assert isinstance(fresh_sections, list)
    assert not any(retired in chunk for chunk in fresh_sections)
    assert any(current in chunk for chunk in fresh_sections)
    assert retired not in str(outcomes["fresh_updates"])

    final_sections, final_updates = freeze_thread_persona(home, scope_b, _render(repo))
    assert not any(retired in chunk for chunk in final_sections)
    assert any(current in chunk for chunk in final_sections)
    assert final_updates == ""


def test_user_only_invalidation_cut_window_keeps_agents_and_soul_frozen(tmp_path: Path) -> None:
    home = tmp_path / "owner-user-cut"
    repo = _make_repo(
        home,
        agents="# AGENTS\n- FROZEN_AGENTS_RULE\n",
        soul="# SOUL\n- FROZEN_SOUL_RULE\n",
        user="# USER\n- PRE_DREAM_USER_PREF\n",
    )
    scope_a = ThreadPersonaScope("thread-ua", 0, "p", ("responses", "native"))
    scope_b = ThreadPersonaScope("thread-ub", 0, "p", ("responses", "native"))
    old_render = _render(repo)
    for scope in (scope_a, scope_b):
        sections, _ = freeze_thread_persona(home, scope, old_render)
        assert any("PRE_DREAM_USER_PREF" in chunk for chunk in sections)

    _atomic_write_text(home / "AGENTS.md", "# AGENTS\n- FROZEN_AGENTS_RULE\n- NEW_DISK_AGENTS\n")
    _atomic_write_text(home / "SOUL.md", "# SOUL\n- FROZEN_SOUL_RULE\n- NEW_DISK_SOUL\n")
    _atomic_write_text(home / "USER.md", "# USER\n- POST_DREAM_USER_PREF\n")

    epoch_before = _read_persona_epoch(home)
    outcomes: dict[str, object] = {}
    reads_done = threading.Event()

    def _run_user_expire() -> None:
        outcomes["expired"] = expire_thread_user_persona_prefixes(home)

    def _run_reader() -> None:
        outcomes["stale_rejected"] = freeze_thread_persona(home, scope_b, old_render) == ([], "")
        fresh = _render(repo)
        sections, updates = freeze_thread_persona(home, scope_b, fresh)
        outcomes["sections"] = sections
        outcomes["updates"] = updates
        reads_done.set()

    with locked_json_path(_snapshot_path(home, scope_a.thread_id)):
        worker = threading.Thread(target=_run_user_expire, daemon=True)
        worker.start()
        deadline = time.monotonic() + 5.0
        while _read_persona_epoch(home) == epoch_before and time.monotonic() < deadline:
            time.sleep(0.005)
        assert _read_persona_epoch(home) > epoch_before

        reader = threading.Thread(target=_run_reader, daemon=True)
        reader.start()
        assert reads_done.wait(timeout=0.35) is False
        assert outcomes.get("stale_rejected") is True

    worker.join(timeout=10.0)
    reader.join(timeout=10.0)
    assert reads_done.is_set()
    assert outcomes["expired"] == 2

    joined = "\n".join(outcomes["sections"])  # type: ignore[arg-type]
    assert "POST_DREAM_USER_PREF" in joined
    assert "PRE_DREAM_USER_PREF" not in joined
    assert "FROZEN_AGENTS_RULE" in joined
    assert "FROZEN_SOUL_RULE" in joined
    assert "NEW_DISK_AGENTS" not in joined
    assert "NEW_DISK_SOUL" not in joined
    assert "NEW_DISK_AGENTS" in str(outcomes["updates"])
    assert "NEW_DISK_SOUL" in str(outcomes["updates"])
    assert "## user" not in str(outcomes["updates"])


@pytest.mark.parametrize("marker_mode", ["full_marker", "legacy_flag_only"])
def test_interrupted_full_invalidation_recovery_never_serves_stale_snapshot(
    tmp_path: Path, marker_mode: str
) -> None:
    home = tmp_path / f"owner-crash-{marker_mode}"
    retired = "retired-after-crash"
    current = "clean-after-crash"
    repo = _make_repo(home, agents=f"# AGENTS\n- {retired}\n")
    scope_a = ThreadPersonaScope("thread-ca", 0, "p", ("responses", "native"))
    scope_b = ThreadPersonaScope("thread-cb", 0, "p", ("responses", "native"))
    initial = _render(repo)
    freeze_thread_persona(home, scope_a, initial)
    freeze_thread_persona(home, scope_b, initial)

    # 模拟清理进程在删掉 A、未及清理 B 时崩溃，磁盘留下未完成的失效屏障。
    _snapshot_path(home, scope_a.thread_id).unlink()
    epoch_payload = (
        {"epoch": 1, "completed_epoch": 0, "invalidation_in_progress": True, "full_epoch": 1}
        if marker_mode == "full_marker"
        else {"epoch": 1, "invalidation_in_progress": True}
    )
    tp._persona_epoch_path(home).write_text(json.dumps(epoch_payload), encoding="utf-8")
    _atomic_write_text(home / "AGENTS.md", f"# AGENTS\n- {current}\n")

    fresh = _render(repo)
    assert fresh.persona_epoch == 1
    sections, updates = freeze_thread_persona(home, scope_b, fresh)
    assert not any(retired in chunk for chunk in sections)
    assert any(current in chunk for chunk in sections)
    assert retired not in updates

    rebuilt = json.loads(_snapshot_path(home, scope_b.thread_id).read_text(encoding="utf-8"))
    assert rebuilt["owner_epoch"] == 1

    # 恢复到当期 owner_epoch 后，即使旧屏障标记仍存在，稳态读也不再被全局锁阻塞。
    with locked_json_path(_thread_prefix_lock_path(home)):
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=4) as pool:
            res = [pool.submit(freeze_thread_persona, home, scope_b, fresh).result(timeout=2.0) for _ in range(4)]
        assert time.monotonic() - started < 1.0
    for sec, upd in res:
        assert any(current in chunk for chunk in sec)
        assert not any(retired in chunk for chunk in sec)
        assert upd == ""


def test_interrupted_user_invalidation_recovery_preserves_agents_soul_and_unavailable_pending(
    tmp_path: Path,
) -> None:
    home = tmp_path / "owner-user-crash"
    repo = _make_repo(
        home,
        agents="# AGENTS\n- FROZEN_AGENTS\n",
        soul="# SOUL\n- FROZEN_SOUL\n",
        user="# USER\n- OLD_USER_PREF\n",
    )
    scope = ThreadPersonaScope("thread-ucrash", 0, "p", ("responses", "native"))
    freeze_thread_persona(home, scope, _render(repo))

    # 模拟仅 user 做梦清理在到达该线程前中断。
    tp._persona_epoch_path(home).write_text(
        json.dumps({"epoch": 1, "completed_epoch": 0, "invalidation_in_progress": True, "full_epoch": 0}),
        encoding="utf-8",
    )
    _atomic_write_text(home / "AGENTS.md", "# AGENTS\n- FROZEN_AGENTS\n- UNFREEZE_FORBIDDEN\n")
    _atomic_write_text(home / "USER.md", "# USER\n- NEW_USER_PREF\n")

    # 第 1 轮假设 user 临时不可读：必须落盘清空旧 user 并保留 pending，不得泄漏 OLD_USER_PREF。
    unavailable = RenderedPersonaSections(
        sections={
            "agents": "# Home Entry: LONG-TERM WORKING AGREEMENT\n# AGENTS\n- FROZEN_AGENTS\n- UNFREEZE_FORBIDDEN",
            "soul": "# Home Entry: ASSISTANT PERSONA\n# SOUL\n- FROZEN_SOUL",
            "user": "",
            "diagnostics": "",
        },
        truncated_targets=frozenset(),
        persona_epoch=1,
        unavailable_targets=frozenset({"user"}),
    )
    sec1, upd1 = freeze_thread_persona(home, scope, unavailable)
    assert "OLD_USER_PREF" not in "\n".join(sec1)
    assert "FROZEN_AGENTS" in "\n".join(sec1)
    assert "UNFREEZE_FORBIDDEN" not in "\n".join(sec1)
    assert "UNFREEZE_FORBIDDEN" in upd1
    snap_pending = json.loads(_snapshot_path(home, scope.thread_id).read_text(encoding="utf-8"))
    assert snap_pending["user_refresh_pending"] is True
    assert snap_pending["owner_epoch"] == 1

    # 第 2 轮 user 恢复可读：只刷新 user，保持 agents/soul 冻结。
    healthy = _render(repo)
    sec2, upd2 = freeze_thread_persona(home, scope, healthy)
    assert "NEW_USER_PREF" in "\n".join(sec2)
    assert "FROZEN_AGENTS" in "\n".join(sec2)
    assert "UNFREEZE_FORBIDDEN" not in "\n".join(sec2)
    assert "UNFREEZE_FORBIDDEN" in upd2
    assert "## user" not in upd2
    snap_done = json.loads(_snapshot_path(home, scope.thread_id).read_text(encoding="utf-8"))
    assert "user_refresh_pending" not in snap_done


def test_source_revocation_compact_generation_and_non_matching_threads(tmp_path: Path) -> None:
    home = tmp_path / "owners" / "local" / "main"
    retired = "retired-source-rule"
    repo = _make_repo(home, agents=f"# AGENTS\n- {retired}\n")
    policy = PathAccessPolicy.from_values(mode="full_access", agent_home_root=tmp_path)
    source = AgentsSourceRepository(owner="local/main", owner_home=home, path_policy=policy)
    repo.agents_source = source

    ext = home / "ext-rules.md"
    ext.write_text(f"# AGENTS\n- {retired}\n", encoding="utf-8")
    choose(source, ext)

    scope_revoked = ThreadPersonaScope("thread-revoked", 0, "p", ("responses", "native"))
    scope_keep = ThreadPersonaScope("thread-keep", 0, "p", ("responses", "native"))

    r0 = _render(repo)
    sec_r, _ = freeze_thread_persona(home, scope_revoked, r0, source_repository=source)
    assert any(retired in chunk for chunk in sec_r)

    # 非命中线程冻结不包含 retired 的内容。
    keep_render = RenderedPersonaSections(
        sections={"agents": "# AGENTS\n- SAFE_KEEP_RULE", "soul": "# SOUL\n- S", "user": "# USER\n- U", "diagnostics": ""},
        truncated_targets=frozenset(),
        persona_epoch=_read_persona_epoch(home),
    )
    freeze_thread_persona(home, scope_keep, keep_render)

    # 先模拟全量清理中断，再撤权：crash 恢复时不得返回含 retired 的旧快照，且撤权清空 agents。
    tp._persona_epoch_path(home).write_text(
        json.dumps({"epoch": 1, "completed_epoch": 0, "invalidation_in_progress": True, "full_epoch": 1}),
        encoding="utf-8",
    )
    ext.write_text("# AGENTS\n- CLEAN_EXT_RULE\n", encoding="utf-8")
    r1 = _render(repo)
    source._enabled = lambda: False
    revoked_secs, revoked_upd = freeze_thread_persona(home, scope_revoked, r1, source_repository=source)
    assert not any(retired in chunk for chunk in revoked_secs)
    assert not any("CLEAN_EXT_RULE" in chunk for chunk in revoked_secs)
    assert revoked_upd == ""

    # 正常完成一次不含 thread-keep 的全量清理后，thread-keep 在稳态读中保持冻结且可 16 并发。
    tp._persona_epoch_path(home).unlink(missing_ok=True)
    source._enabled = lambda: True
    assert expire_thread_personas_containing(home, ["NON_EXISTENT_NEEDLE"]) == 0
    keep_path = _snapshot_path(home, scope_keep.thread_id)
    assert keep_path.exists()
    steady_keep = RenderedPersonaSections(
        sections=keep_render.sections,
        truncated_targets=frozenset(),
        persona_epoch=_read_persona_epoch(home),
    )
    with locked_json_path(_thread_prefix_lock_path(home)):
        sec_k, upd_k = freeze_thread_persona(home, scope_keep, steady_keep)
    assert any("SAFE_KEEP_RULE" in chunk for chunk in sec_k)
    assert upd_k == ""

    # compact_generation 递增后触发换代刷新。
    next_gen = ThreadPersonaScope("thread-keep", 1, "p", ("responses", "native"))
    next_render = RenderedPersonaSections(
        sections={"agents": "# AGENTS\n- COMPACT_REFRESHED", "soul": "# SOUL\n- S", "user": "# USER\n- U", "diagnostics": ""},
        truncated_targets=frozenset(),
        persona_epoch=_read_persona_epoch(home),
    )
    sec_next, upd_next = freeze_thread_persona(home, next_gen, next_render)
    assert any("COMPACT_REFRESHED" in chunk for chunk in sec_next)
    assert upd_next == ""


def test_16_way_steady_concurrency_after_completed_expire(tmp_path: Path) -> None:
    home = tmp_path / "owner-16"
    repo = _make_repo(home, agents="# AGENTS\n- STEADY_RULE\n")
    scopes = [ThreadPersonaScope(f"thread-{i:02d}", 0, "p", ("responses", "native")) for i in range(16)]
    r0 = _render(repo)
    for scope in scopes:
        freeze_thread_persona(home, scope, r0)

    # 先跑一次未命中任何线程的清理，推进 epoch 并正常落盘关闭屏障。
    assert expire_thread_personas_containing(home, ["ABSENT_RULE"]) == 0
    r1 = _render(repo)
    assert r1.persona_epoch == 1

    with locked_json_path(_thread_prefix_lock_path(home)):
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=16) as pool:
            results = [future.result(timeout=2.0) for future in [pool.submit(freeze_thread_persona, home, s, r1) for s in scopes]]
        elapsed = time.monotonic() - started

    assert elapsed < 1.0
    for sections, updates in results:
        assert any("STEADY_RULE" in chunk for chunk in sections)
        assert updates == ""


def test_phase1_post_check_detects_concurrent_epoch_start_and_prevents_stale_return(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "owner-toctou"
    retired = "retired-toctou-rule"
    repo = _make_repo(home, agents=f"# AGENTS\n- {retired}\n")
    scope = ThreadPersonaScope("thread-toctou", 0, "p", ("responses", "native"))
    old_render = _render(repo)
    freeze_thread_persona(home, scope, old_render)

    _atomic_write_text(home / "AGENTS.md", "# AGENTS\n- fresh-toctou-rule\n")
    read_calls = 0
    orig_read_state = tp._read_persona_epoch_state

    def _inject_epoch_bump_on_post_check(target_home: Path):
        nonlocal read_calls
        state = orig_read_state(target_home)
        if target_home == home:
            read_calls += 1
            # 第 1 次是 Phase 1 入口读，第 2 次是 Phase 1 退出锁前的二次复核。
            if read_calls == 2:
                tp._bump_persona_epoch(home, start_invalidation=True, full_invalidation=True)
                return orig_read_state(target_home)
        return state

    monkeypatch.setattr(tp, "_read_persona_epoch_state", _inject_epoch_bump_on_post_check)
    sections, updates = freeze_thread_persona(home, scope, old_render)
    assert sections == []
    assert updates == ""
    assert read_calls == 3

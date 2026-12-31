"""B5 并发与缓存回归：线程人格双阶段锁、PersonaRepository 缓存、事件交错线性化与热路径零逐行导入。"""

from __future__ import annotations

import builtins
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agent_py_agent.agent.capability import persona_repository as persona_repository_mod
from agent_py_agent.agent.capability.persona_repository import (
    PersonaMutationRequest,
    PersonaRepository,
    _sanitize_persona_text,
)
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.prompting_parts import thread_persona as thread_persona_mod
from agent_py_agent.agent.prompting_parts.builder import _strip_injection_comments
from agent_py_agent.agent.prompting_parts.thread_persona import (
    RenderedPersonaSections,
    ThreadPersonaScope,
    _read_persona_epoch,
    _thread_prefix_lock_path,
    expire_thread_personas_containing,
    expire_thread_user_persona_prefixes,
    freeze_thread_persona,
)


def _make_repo(owner_home: Path) -> PersonaRepository:
    owner_home.mkdir(parents=True, exist_ok=True)
    (owner_home / "AGENTS.md").write_text("# AGENTS\n- 规则一：先核验后修改\n", encoding="utf-8")
    (owner_home / "SOUL.md").write_text("# SOUL\n- 语气直接清晰\n", encoding="utf-8")
    (owner_home / "USER.md").write_text("# USER\n- 回答偏好: 先给结论\n", encoding="utf-8")
    return PersonaRepository(
        owner_home=owner_home,
        soul_path=owner_home / "SOUL.md",
        user_path=owner_home / "USER.md",
        agents_path=owner_home / "AGENTS.md",
    )


def _rendered(
    *,
    agents: str = "# AGENTS\n- 规则一：先核验后修改",
    soul: str = "# SOUL\n- 语气直接清晰",
    user: str = "# USER\n- 回答偏好: 先给结论",
    persona_epoch: int | None = None,
) -> RenderedPersonaSections:
    return RenderedPersonaSections(
        sections={"agents": agents, "soul": soul, "user": user, "diagnostics": ""},
        truncated_targets=frozenset(),
        persona_epoch=persona_epoch,
    )


def test_global_thread_prefix_lock_does_not_block_16_concurrent_steady_freezes(tmp_path: Path) -> None:
    home = tmp_path / "owner"
    home.mkdir(parents=True, exist_ok=True)
    scopes = [
        ThreadPersonaScope(f"thread-{idx}", 0, "m1", ("responses", "native"))
        for idx in range(16)
    ]
    base_epoch = _read_persona_epoch(home)
    current = _rendered(persona_epoch=base_epoch)
    for scope in scopes:
        sections, updates = freeze_thread_persona(home, scope, current)
        assert len(sections) == 3
        assert updates == ""

    # 持有全局 thread_prefix.lock 时，16 个已冻结线程的稳态读路径仍必须无阻塞并发完成。
    with locked_json_path(_thread_prefix_lock_path(home)):
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=16) as pool:
            futures = [
                pool.submit(freeze_thread_persona, home, scope, current)
                for scope in scopes
            ]
            results = [future.result(timeout=2.0) for future in futures]
        elapsed = time.monotonic() - started

    assert elapsed < 1.0
    for sections, updates in results:
        assert len(sections) == 3
        assert updates == ""


def test_snapshot_cache_hits_and_returns_isolated_copies(
    tmp_path: Path, monkeypatch
) -> None:
    home = tmp_path / "owner"
    home.mkdir(parents=True, exist_ok=True)
    scope = ThreadPersonaScope("thread-cache", 0, "m1", ("responses", "native"))
    current = _rendered(persona_epoch=_read_persona_epoch(home))
    freeze_thread_persona(home, scope, current)

    snap_path = home / "persona" / "thread_prefix" / "thread-cache.json"
    read_calls = 0
    orig_read = thread_persona_mod._read_snapshot

    def counting_read(path: Path, *, log_invalid: bool = True, observed=None):
        nonlocal read_calls
        read_calls += 1
        return orig_read(path, log_invalid=log_invalid, observed=observed)

    monkeypatch.setattr(thread_persona_mod, "_read_snapshot", counting_read)
    monkeypatch.setattr(thread_persona_mod, "cache_entry_trustworthy", lambda _ns: True)

    # 首次走 _read_snapshot 写入缓存，之后连续命中缓存不重复解析 JSON。
    first = thread_persona_mod._read_snapshot_cached(snap_path)
    second = thread_persona_mod._read_snapshot_cached(snap_path)
    assert first is not None and second is not None
    assert read_calls == 1

    # 修改返回字典不得污染缓存副本。
    first["sections"]["user"] = "MUTATED_BY_CALLER"
    first["epoch"]["compact_generation"] = 999
    third = thread_persona_mod._read_snapshot_cached(snap_path)
    assert third is not None
    assert third["sections"]["user"] != "MUTATED_BY_CALLER"
    assert third["epoch"]["compact_generation"] == 0
    assert read_calls == 1


def test_persona_doc_cache_bypasses_target_lock_and_invalidates_on_edit_and_mutate(
    tmp_path: Path, monkeypatch
) -> None:
    owner_home = tmp_path / "owner"
    repo = _make_repo(owner_home)
    user_path = repo.path_for("user")
    resolved_user = str(user_path.resolve(strict=False))

    # 刚写入 (<2s) 的 USER.md 不得提前信任或入缓存，遵守 2 秒粗粒度保护窗口。
    fresh = repo.load("user")
    assert fresh.diagnostic.state == "ok"
    assert "先给结论" in fresh.content
    assert not any(key[0] == resolved_user for key in persona_repository_mod._PERSONA_DOC_CACHE)

    monkeypatch.setattr(persona_repository_mod, "cache_entry_trustworthy", lambda _ns: True)
    warmed = repo.load("user")
    assert warmed.diagnostic.state == "ok"
    assert "先给结论" in warmed.content

    # 持目标文件锁期间，未变更文件的并发 load('user') 命中缓存并快速返回，不被锁阻塞。
    with locked_json_path(user_path):
        started = time.monotonic()
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(repo.load, "user") for _ in range(8)]
            loaded = [future.result(timeout=2.0) for future in futures]
        elapsed = time.monotonic() - started

    assert elapsed < 0.5
    assert all(snap.content == warmed.content and snap.diagnostic.sha256 == warmed.diagnostic.sha256 for snap in loaded)

    # 外部直接修改 USER.md 后，stat 指纹变化必须立即使缓存失效。
    user_path.write_text("# USER\n- 回答偏好: 详细步骤\n", encoding="utf-8")
    edited = repo.load("user")
    assert "详细步骤" in edited.content
    assert "先给结论" not in edited.content

    # 通过 PersonaRepository.mutate 修改后，缓存也必须立即失效。
    repo.mutate(
        PersonaMutationRequest(
            target="user",
            action="add",
            content="输出格式: 要点列表",
            confirmed=True,
        )
    )
    mutated = repo.load("user")
    assert "要点列表" in mutated.content


def test_interleaved_expire_prevents_stale_render_from_writing_back_across_phases(
    tmp_path: Path, monkeypatch
) -> None:
    # 场景 A：expire_thread_personas_containing 与 Phase 1 -> Phase 2 交错，旧渲染绝不能写回。
    home_a = tmp_path / "owner_a"
    home_a.mkdir(parents=True, exist_ok=True)
    scope_a = ThreadPersonaScope("thread-interleave-a", 0, "m1", ("responses", "native"))
    initial_epoch = _read_persona_epoch(home_a)
    old_rule = "- 旧约定：需要清理"
    freeze_thread_persona(home_a, scope_a, _rendered(agents=f"# AGENTS\n{old_rule}", persona_epoch=initial_epoch))
    # 用未清理前的代次渲染一个新的 epoch（如 compact_generation=1），模拟在途渲染在 Phase 1 未命中后进 Phase 2。
    in_flight_scope = ThreadPersonaScope("thread-interleave-a", 1, "m1", ("responses", "native"))
    in_flight_render = _rendered(agents=f"# AGENTS\n{old_rule}", persona_epoch=initial_epoch)

    entered_phase2_boundary = threading.Event()
    expire_finished = threading.Event()
    orig_locked_json_path = thread_persona_mod.locked_json_path

    def pausing_locked_json_path(target_path: Path, *args, **kwargs):
        if (
            target_path == _thread_prefix_lock_path(home_a)
            and not entered_phase2_boundary.is_set()
        ):
            entered_phase2_boundary.set()
            assert expire_finished.wait(timeout=5.0)
        return orig_locked_json_path(target_path, *args, **kwargs)

    with monkeypatch.context() as patch_ctx:
        patch_ctx.setattr(thread_persona_mod, "locked_json_path", pausing_locked_json_path)
        with ThreadPoolExecutor(max_workers=2) as pool:
            freeze_future = pool.submit(freeze_thread_persona, home_a, in_flight_scope, in_flight_render)
            assert entered_phase2_boundary.wait(timeout=5.0)
            expired_count = expire_thread_personas_containing(home_a, [old_rule])
            expire_finished.set()
            sections_out, updates_out = freeze_future.result(timeout=5.0)

    assert expired_count == 1
    assert sections_out == []
    assert updates_out == ""
    snap_a = home_a / "persona" / "thread_prefix" / "thread-interleave-a.json"
    assert not snap_a.exists()

    # 场景 B：expire_thread_user_persona_prefixes 与 Phase 1 -> Phase 2 交错，旧 user 渲染绝不能写回。
    home_b = tmp_path / "owner_b"
    home_b.mkdir(parents=True, exist_ok=True)
    scope_b = ThreadPersonaScope("thread-interleave-b", 0, "m1", ("responses", "native"))
    epoch_b = _read_persona_epoch(home_b)
    freeze_thread_persona(home_b, scope_b, _rendered(user="# USER\n- 旧偏好：将失效", persona_epoch=epoch_b))
    in_flight_b_scope = ThreadPersonaScope("thread-interleave-b", 1, "m1", ("responses", "native"))
    in_flight_b_render = _rendered(user="# USER\n- 旧偏好：将失效", persona_epoch=epoch_b)

    entered_b = threading.Event()
    expire_b_finished = threading.Event()

    def pausing_locked_b(target_path: Path, *args, **kwargs):
        if (
            target_path == _thread_prefix_lock_path(home_b)
            and not entered_b.is_set()
        ):
            entered_b.set()
            assert expire_b_finished.wait(timeout=5.0)
        return orig_locked_json_path(target_path, *args, **kwargs)

    with monkeypatch.context() as patch_ctx:
        patch_ctx.setattr(thread_persona_mod, "locked_json_path", pausing_locked_b)
        with ThreadPoolExecutor(max_workers=2) as pool:
            freeze_future_b = pool.submit(freeze_thread_persona, home_b, in_flight_b_scope, in_flight_b_render)
            assert entered_b.wait(timeout=5.0)
            expired_b = expire_thread_user_persona_prefixes(home_b)
            expire_b_finished.set()
            sections_b, updates_b = freeze_future_b.result(timeout=5.0)

    assert expired_b == 1
    assert sections_b == []
    assert updates_b == ""
    snap_b = json.loads((home_b / "persona" / "thread_prefix" / "thread-interleave-b.json").read_text(encoding="utf-8"))
    assert snap_b["user_refresh_pending"] is True
    assert snap_b["sections"]["user"] == ""


def test_sanitize_persona_text_performs_zero_per_line_imports(monkeypatch) -> None:
    # 先预热一次以确保全局绑定完成，再拦截 __import__ 验证逐行扫描 0 导入。
    _sanitize_persona_text("- warmup line\n")

    import_calls: list[str] = []
    real_import = builtins.__import__

    def tracking_import(name, globals=None, locals=None, fromlist=(), level=0):
        import_calls.append(name)
        return real_import(name, globals, locals, fromlist, level)

    payload = "\n".join(f"- rule line {idx}: stay concise" for idx in range(250)) + "\n"
    monkeypatch.setattr(builtins, "__import__", tracking_import)
    sanitized, blocked = _sanitize_persona_text(payload)
    assert blocked == 0
    assert "rule line 249" in sanitized
    assert import_calls == []


def test_strip_injection_comments_uses_precompiled_regex_cleanly() -> None:
    raw = "# Header\n<!-- hidden guide -->\n\n\n- keep this\n<!-- second -->\n"
    assert _strip_injection_comments(raw) == "# Header\n\n- keep this"

"""Perf3 R2-01/R2-02：线程固定前缀失效在进程中断与目录读错后都不能签发虚假的完成代次。"""

from __future__ import annotations

import errno
import json
import os
import traceback
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_store.agents_migration import (
    AgentsCleanupRequest,
    apply_agents_cleanup,
)
from agent_py_agent.agent.prompting_parts import thread_persona as tp
from agent_py_agent.agent.prompting_parts.thread_persona import (
    RenderedPersonaSections,
    ThreadPersonaScope,
    expire_thread_personas_containing,
    expire_thread_user_persona_prefixes,
    freeze_thread_persona,
)
from agent_py_agent.tests.test_agents_cleanup_migration import (
    _agents_text,
    _apply,
    _env,
    _promotion_add,
)
from agent_py_agent.tests.test_r9_b5_freeze_invalidation_cut import (
    _atomic_write_text,
    _make_repo,
    _render,
)


def _scope(thread_id: str) -> ThreadPersonaScope:
    return ThreadPersonaScope(thread_id, 0, "p", ("responses", "native"))


def _joined(sections: list[str]) -> str:
    return "\n".join(sections)


def _drop_snapshot_cache() -> None:
    # 等价于重开进程：只丢内存缓存，磁盘快照与代次文件不动。
    with tp._SNAPSHOT_CACHE_LOCK:
        tp._SNAPSHOT_CACHE.clear()


class _EioAfterFirstEntry:
    """包住真实目录迭代：交出第一个条目后抛 EIO，模拟读目录中途出错。"""

    def __init__(self, inner):
        self._inner = inner
        self._served = False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self._inner.close()
        return False

    def __iter__(self):
        return self

    def __next__(self):
        if self._served:
            raise OSError(errno.EIO, "injected EIO while reading thread prefix directory")
        self._served = True
        return next(self._inner)

    def close(self):
        self._inner.close()


# stage="open" 在打开目录时失败；stage="iterate" 在读出第一个条目后失败。只注入一次。
def _fail_snapshot_dir_once(monkeypatch, directory: Path, stage: str) -> list[int]:
    real_scandir = os.scandir
    target = directory.stat()
    hits: list[int] = []

    def scandir(path="."):
        if not hits and (os.path.samestat(os.fstat(path), target) if isinstance(path, int) else Path(path) == directory):
            hits.append(1)
            if stage == "open":
                raise OSError(errno.EIO, "injected EIO on thread prefix directory")
            return _EioAfterFirstEntry(real_scandir(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    return hits


def _raised_by_snapshot_enumerator(error: BaseException) -> bool:
    return any(frame.name == "_snapshot_json_paths" for frame in traceback.extract_tb(error.__traceback__))


def test_user_refresh_after_interrupted_full_invalidation_never_certifies_stale_agents(tmp_path, monkeypatch):
    home = tmp_path / "owner"
    retired, current = "retired-before-exit-77", "current-after-exit-77"
    repo = _make_repo(home, agents=f"# AGENTS\n- {retired}\n", user="# USER\n- OLD_USER_PREF\n")
    initial = _render(repo)
    for thread_id in ("thread-ra", "thread-rb"):
        freeze_thread_persona(home, _scope(thread_id), initial)
    _atomic_write_text(home / "AGENTS.md", f"# AGENTS\n- {current}\n")

    # 真实全量失效删完 A 后进程退出（exit 77），B 尚未遍历。
    original = tp._expire_snapshot_locked

    def exit_before_b(path, needles, admission, **options):
        if path.name == "thread-rb.json":
            raise SystemExit(77)
        return original(path, needles, admission, **options)

    monkeypatch.setattr(tp, "_expire_snapshot_locked", exit_before_b)
    with pytest.raises(SystemExit):
        expire_thread_personas_containing(home, [retired])
    monkeypatch.setattr(tp, "_expire_snapshot_locked", original)
    state = tp._read_persona_epoch_state(home)
    assert state.barrier_active and state.full_epoch > state.completed_epoch

    # 中断后新建的线程 C 已按当前 AGENTS 冻结，属于已覆盖的快照。
    freeze_thread_persona(home, _scope("thread-rc"), _render(repo))

    # 随后正常的 USER 做梦刷新。
    _atomic_write_text(home / "USER.md", "# USER\n- NEW_USER_PREF\n")
    expire_thread_user_persona_prefixes(home)

    for attempt in range(3):
        if attempt == 2:
            _drop_snapshot_cache()
        fresh = _render(repo)
        for thread_id in ("thread-rb", "thread-rc"):
            sections, _updates = freeze_thread_persona(home, _scope(thread_id), fresh)
            text = _joined(sections)
            assert retired not in text, (thread_id, attempt)
            assert current in text, (thread_id, attempt)
            assert "NEW_USER_PREF" in text and "OLD_USER_PREF" not in text, (thread_id, attempt)


@pytest.mark.parametrize("stage", ["open", "iterate"])
def test_snapshot_dir_read_error_keeps_cleanup_retryable_until_snapshots_expire(tmp_path, monkeypatch, stage):
    home, repo, candidates = _env(tmp_path)
    rule = "目录读错时不能放行的旧约定。"
    _promotion_add(repo, rule, "perf3-eio-candidate-1")
    frozen = RenderedPersonaSections(
        sections={"agents": _agents_text(repo), "soul": "# SOUL.md\n", "user": "# USER.md\n", "diagnostics": ""},
        truncated_targets=frozenset(),
    )
    owner = home.owner_home_dir
    for thread_id in ("thread-e1", "thread-e2"):
        freeze_thread_persona(owner, ThreadPersonaScope(thread_id, 1, "model-a", ("backend", "protocol")), frozen)
    snapshots = owner / "persona" / "thread_prefix"
    assert sorted(path.name for path in snapshots.glob("*.json")) == ["thread-e1.json", "thread-e2.json"]

    hits = _fail_snapshot_dir_once(monkeypatch, snapshots, stage)
    with pytest.raises(OSError) as raised:
        _apply(home, repo, candidates, migration_id="m-eio")
    assert raised.value.errno == errno.EIO and hits == [1]
    assert _raised_by_snapshot_enumerator(raised.value)
    record = json.loads((owner / "persona" / "migrations" / "agents-migration-m-eio" / "record.json")
                        .read_text(encoding="utf-8"))
    assert record["status"] != "completed"
    assert tp._read_persona_epoch_state(owner).barrier_active

    # 同一迁移 ID 重放：故障已撤除，剩余快照被处理后才记完成。
    report = apply_agents_cleanup(
        home_paths=home, persona=repo, candidate_service=candidates,
        request=AgentsCleanupRequest(migration_id="m-eio"),
    )
    assert report["status"] == "completed"
    assert report["expired_thread_snapshots"] == 2
    assert not list(snapshots.glob("*.json"))


@pytest.mark.parametrize("stage", ["open", "iterate"])
def test_user_refresh_dir_read_error_keeps_barrier_so_old_user_is_not_served(tmp_path, monkeypatch, stage):
    home = tmp_path / "owner"
    repo = _make_repo(home, agents="# AGENTS\n- KEEP_AGENTS\n", user="# USER\n- OLD_USER_PREF\n")
    scope = _scope("thread-ue")
    freeze_thread_persona(home, scope, _render(repo))
    _atomic_write_text(home / "USER.md", "# USER\n- NEW_USER_PREF\n")

    hits = _fail_snapshot_dir_once(monkeypatch, home / "persona" / "thread_prefix", stage)
    with pytest.raises(OSError) as raised:
        expire_thread_user_persona_prefixes(home)
    assert raised.value.errno == errno.EIO and hits == [1]
    assert _raised_by_snapshot_enumerator(raised.value)
    assert tp._read_persona_epoch_state(home).barrier_active

    for attempt in range(2):
        if attempt:
            _drop_snapshot_cache()
        sections, _updates = freeze_thread_persona(home, scope, _render(repo))
        text = _joined(sections)
        assert "NEW_USER_PREF" in text and "OLD_USER_PREF" not in text
        assert "KEEP_AGENTS" in text


def test_missing_snapshot_dir_still_counts_as_no_snapshots(tmp_path):
    home = tmp_path / "owner"
    _make_repo(home, agents="# AGENTS\n- rule\n")
    assert not (home / "persona" / "thread_prefix").exists()
    assert expire_thread_personas_containing(home, ["rule"]) == 0
    assert expire_thread_user_persona_prefixes(home) == 0
    assert not tp._read_persona_epoch_state(home).barrier_active

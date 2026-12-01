"""Perf3 F-A/F-B：中断失效留下的屏障能被后续完整遍历收口；代次文件读错不能回退代次或放行旧快照。"""

from __future__ import annotations

import errno
import json
from pathlib import Path

import pytest

from agent_py_agent.agent.prompting_parts import thread_persona as tp
from agent_py_agent.agent.prompting_parts.thread_persona import (
    expire_thread_personas_containing,
    expire_thread_user_persona_prefixes,
    freeze_thread_persona,
)
from agent_py_agent.tests.test_perf3_persona_invalidation_r2 import (
    _drop_snapshot_cache,
    _joined,
    _scope,
)
from agent_py_agent.tests.test_r9_b5_freeze_invalidation_cut import (
    _atomic_write_text,
    _make_repo,
    _render,
)


def _snapshot(home: Path, thread_id: str) -> Path:
    return home / "persona" / "thread_prefix" / f"{thread_id}.json"


# 函数用途: 让一次全量失效在遍历到指定线程快照时进程退出，留下中断屏障。
def _interrupt_full_invalidation_at(monkeypatch, home: Path, needle: str, thread_id: str) -> None:
    original = tp._expire_snapshot_locked

    def exit_at(path, needles, admission, **options):
        if path.name == f"{thread_id}.json":
            raise SystemExit(77)
        return original(path, needles, admission, **options)

    monkeypatch.setattr(tp, "_expire_snapshot_locked", exit_at)
    with pytest.raises(SystemExit):
        expire_thread_personas_containing(home, [needle])
    monkeypatch.setattr(tp, "_expire_snapshot_locked", original)


# 函数用途: 让一次 USER 刷新在改写指定线程快照时进程退出，留下只欠 user 段的中断屏障。
def _interrupt_user_refresh_at(monkeypatch, home: Path, thread_id: str) -> None:
    original = tp.write_private_text_file_atomic_unlocked

    def exit_at(path, text, *args, **kwargs):
        if Path(path).name == f"{thread_id}.json":
            raise SystemExit(78)
        return original(path, text, *args, **kwargs)

    monkeypatch.setattr(tp, "write_private_text_file_atomic_unlocked", exit_at)
    with pytest.raises(SystemExit):
        expire_thread_user_persona_prefixes(home)
    monkeypatch.setattr(tp, "write_private_text_file_atomic_unlocked", original)


# 函数用途: 只对人格代次文件注入一次性或持续的读错误（EIO），其它文件照常读。
def _fail_epoch_reads(monkeypatch, home: Path) -> list[int]:
    epoch_path = tp._persona_epoch_path(home)
    real_read_text = Path.read_text
    hits: list[int] = []

    def read_text(self, *args, **kwargs):
        if self == epoch_path:
            hits.append(1)
            raise OSError(errno.EIO, "injected EIO on persona epoch file")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    return hits


def test_later_full_invalidation_settles_interrupted_full_barrier(tmp_path, monkeypatch):
    home = tmp_path / "owner"
    retired, current = "retired-fa-rule", "current-fa-rule"
    repo = _make_repo(home, agents=f"# AGENTS\n- {retired}\n- keep-fa-rule\n")
    for thread_id in ("thread-fa", "thread-fb"):
        freeze_thread_persona(home, _scope(thread_id), _render(repo))
    _atomic_write_text(home / "AGENTS.md", f"# AGENTS\n- {current}\n- keep-fa-rule\n")
    _interrupt_full_invalidation_at(monkeypatch, home, retired, "thread-fb")
    assert tp._read_persona_epoch_state(home).barrier_active
    assert _snapshot(home, "thread-fb").exists()

    # 中断后新建的线程按当前 AGENTS 冻结：不欠任何失效，后续遍历不得动它。
    freeze_thread_persona(home, _scope("thread-fc"), _render(repo))
    fc_before = _snapshot(home, "thread-fc").read_bytes()

    # 一次无关条目的正常全量失效完整走完：中断欠账一并偿还，屏障关闭。
    expire_thread_personas_containing(home, ["unrelated-rule-not-in-any-snapshot"])
    state = tp._read_persona_epoch_state(home)
    assert not state.barrier_active
    assert state.completed_epoch == state.epoch
    assert not _snapshot(home, "thread-fb").exists()
    assert _snapshot(home, "thread-fc").read_bytes() == fc_before

    for attempt in range(2):
        if attempt:
            _drop_snapshot_cache()
        sections, _updates = freeze_thread_persona(home, _scope("thread-fb"), _render(repo))
        text = _joined(sections)
        assert retired not in text and current in text, attempt

    # 屏障关闭后，未命中的线程走稳态快照：再次冻结不重建、不改写。
    sections, _updates = freeze_thread_persona(home, _scope("thread-fc"), _render(repo))
    assert current in _joined(sections)
    assert _snapshot(home, "thread-fc").read_bytes() == fc_before


def test_full_invalidation_settles_interrupted_user_refresh_without_rebuilding_agents(tmp_path, monkeypatch):
    home = tmp_path / "owner"
    repo = _make_repo(home, agents="# AGENTS\n- frozen-agents-rule\n", user="# USER\n- OLD_USER_PREF\n")
    for thread_id in ("thread-ua", "thread-ub"):
        freeze_thread_persona(home, _scope(thread_id), _render(repo))
    # 冻结段在快照里保留：之后 AGENTS 新增的条目只以增量呈现，不改写已冻结的 agents 段。
    _atomic_write_text(home / "AGENTS.md", "# AGENTS\n- frozen-agents-rule\n- added-later-rule\n")
    _atomic_write_text(home / "USER.md", "# USER\n- NEW_USER_PREF\n")
    _interrupt_user_refresh_at(monkeypatch, home, "thread-ub")
    state = tp._read_persona_epoch_state(home)
    assert state.barrier_active and state.full_epoch <= state.completed_epoch
    agents_before = json.loads(_snapshot(home, "thread-ub").read_text(encoding="utf-8"))["sections"]["agents"]

    expire_thread_personas_containing(home, ["unrelated-rule-not-in-any-snapshot"])
    assert not tp._read_persona_epoch_state(home).barrier_active
    saved = json.loads(_snapshot(home, "thread-ub").read_text(encoding="utf-8"))
    assert saved["sections"]["agents"] == agents_before
    assert "added-later-rule" not in saved["sections"]["agents"]
    assert saved["sections"]["user"] == "" and saved["user_refresh_pending"] is True

    for attempt in range(2):
        if attempt:
            _drop_snapshot_cache()
        sections, _updates = freeze_thread_persona(home, _scope("thread-ub"), _render(repo))
        text = _joined(sections)
        assert "NEW_USER_PREF" in text and "OLD_USER_PREF" not in text, attempt
        assert "frozen-agents-rule" in text, attempt


def test_epoch_read_error_never_regresses_or_drops_a_pending_invalidation(tmp_path, monkeypatch):
    home = tmp_path / "owner"
    retired = "retired-fb-rule"
    repo = _make_repo(home, agents=f"# AGENTS\n- {retired}\n")
    for thread_id in ("thread-ea", "thread-eb"):
        freeze_thread_persona(home, _scope(thread_id), _render(repo))
    _atomic_write_text(home / "AGENTS.md", "# AGENTS\n- current-fb-rule\n")
    _interrupt_full_invalidation_at(monkeypatch, home, retired, "thread-eb")
    epoch_path = tp._persona_epoch_path(home)
    before = epoch_path.read_bytes()
    assert tp._read_persona_epoch_state(home).full_epoch > tp._read_persona_epoch_state(home).completed_epoch

    hits = _fail_epoch_reads(monkeypatch, home)
    for writer in (lambda: expire_thread_personas_containing(home, ["another-rule"]),
                   lambda: expire_thread_user_persona_prefixes(home)):
        with pytest.raises(OSError) as raised:
            writer()
        assert raised.value.errno == errno.EIO
    assert hits
    monkeypatch.undo()
    assert epoch_path.read_bytes() == before


def test_unreadable_epoch_state_never_serves_a_snapshot_owing_invalidation(tmp_path, monkeypatch):
    home = tmp_path / "owner"
    retired = "retired-hot-rule"
    repo = _make_repo(home, agents=f"# AGENTS\n- {retired}\n")
    for thread_id in ("thread-ha", "thread-hb"):
        freeze_thread_persona(home, _scope(thread_id), _render(repo))
    _atomic_write_text(home / "AGENTS.md", "# AGENTS\n- current-hot-rule\n")
    _interrupt_full_invalidation_at(monkeypatch, home, retired, "thread-hb")

    # 渲染前的代次读取与 freeze 内的读取都遇到 EIO（同一故障持续），旧快照仍欠全量失效。
    hits = _fail_epoch_reads(monkeypatch, home)
    for attempt in range(2):
        if attempt:
            _drop_snapshot_cache()
        sections, updates = freeze_thread_persona(home, _scope("thread-hb"), _render(repo))
        assert retired not in _joined(sections) and retired not in updates, attempt
    assert hits
    assert _snapshot(home, "thread-hb").exists()

    monkeypatch.undo()
    sections, _updates = freeze_thread_persona(home, _scope("thread-hb"), _render(repo))
    text = _joined(sections)
    assert retired not in text and "current-hot-rule" in text

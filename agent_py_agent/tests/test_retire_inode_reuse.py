"""旧版重新发布：复用历史 inode 不等于两域共用源。只使用临时合成户。"""
from __future__ import annotations

import os
import time

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.tests.test_core_state import C, M, _activate, _doc, _path, _physical, _proof
from agent_py_agent.tests.test_core_state import root as root


@pytest.fixture
def renewed(root):
    _activate(root)
    json_io.write_private_json_file_atomic(_path(root, C), {"again": {"after": "new"}})
    assert state.activate(root, C, ready=True).retained == 1
    return _proof(root, C)


def _other(proof, phase, *, source=None, identity=None):
    # 只把另一个域的清单调到指定的历史身份，不依赖文件系统分配顺序。
    with state._owner(proof.root) as owner, state._state(owner, state._admit(owner), write=True) as (db, _):
        values = (*(identity or proof.stamp[:2]), phase, M.name)
        if source is None:
            assert db.execute("UPDATE domain_sources SET dev=?, ino=?, phase=? WHERE domain=?", values).rowcount == 1
        else:
            # 原名仍被退源意图引用；另加清单行，不改它的主键。
            assert db.execute(
                """INSERT INTO domain_sources
                   SELECT domain, ?, ?, ?, size, mtime_ns, sha256, row_count, digest, ?
                   FROM domain_sources WHERE domain=?""",
                (source, *values),
            ).rowcount == 1


def _retire(proof):
    return state.retire_source(proof.root, C, proof=proof, ready=True, deadline_s=time.monotonic() + 30)


@pytest.mark.parametrize("case", ["retired", "missing", "missing_parent", "replaced"])
def test_reappeared_file_reuses_old_inode(renewed, case):
    home = renewed.root
    other = _path(home, M)
    if case == "replaced":
        json_io.write_private_json_file_atomic(other, {"new": True})
        before = _physical(other)
        assert before[:2] != renewed.stamp[:2]
    _other(renewed, "retired" if case == "retired" else "retained",
           source="data/previous/state.json" if case == "missing_parent" else None)
    assert _retire(renewed) == state.RetireResult("retired", 2)
    assert not _path(home, C).exists() and not (home / (renewed.source + ".lock")).exists()
    assert _doc(home, C)["again"] == {"after": "new"}
    if case == "replaced":
        assert _physical(other) == before


def test_two_live_names_for_one_file_still_refused(renewed):
    home = renewed.root
    os.link(_path(home, C), _path(home, M))
    _other(renewed, "retained")
    # 公开入口更早就拒绝多链接；另外验证清单自身也仍然拒绝。
    assert _retire(renewed) == state.RetireResult("OWNER_STATE_SOURCE_UNVERIFIED")
    with state._owner(home) as owner:
        ticket = state._admit(owner)
        with state._state(owner, ticket) as (db, _), pytest.raises(state.OwnerStateError, match="^RETIRE_SHARED_SOURCE$"):
            state._retire_record(db, C, ticket, renewed)
    assert _path(home, C).samefile(_path(home, M)) and _proof(home, C) == renewed


@pytest.mark.parametrize("phase", ["retired", "retained"])
def test_name_match_is_independent_of_inode_and_phase(renewed, phase):
    _other(renewed, phase, source=renewed.source.upper(), identity=_physical(renewed.root)[:2])
    assert _retire(renewed) == state.RetireResult("RETIRE_SHARED_SOURCE")
    assert _proof(renewed.root, C) == renewed

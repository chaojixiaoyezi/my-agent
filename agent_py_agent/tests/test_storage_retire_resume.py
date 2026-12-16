"""只在合成四户内停止退源步骤。复用发行版注册和 CLI 的停服、盘点、安装记录替身。"""
from __future__ import annotations

import json
import time
from collections import OrderedDict

import pytest

from agent_py_agent.agent.io.sqlite_scope import sqlite_owner_lane
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.tests import test_storage_second_rollback as cycle

_STOPS = ("intent", "renamed", "verified", "aside_removed", "lock_removed")
_PROGRESS = "OWNER_STATE_EXPORT_RETIRE_IN_PROGRESS"


def _source(root, domain):
    with state._owner(root) as owner:
        ticket = state._read_ticket(owner)
        with state._state(owner, ticket) as (db, _):
            (phase,) = db.execute("SELECT phase FROM domain_sources WHERE domain=?", (domain.name,)).fetchone()
    path = cycle._file(root, domain)
    aside = path.with_name(f"{path.name}.retiring-{ticket.epoch}")
    return phase, path.exists(), aside.exists(), path.with_name(path.name + ".lock").exists()


def _pause(patch, selected, point):
    prepare, transition, unlink = state._prepare_retire, state._retire_step, state._unlink_aside

    def stop(proof, boundary):
        if boundary == point and proof.root in selected and proof.domain == selected[proof.root].name:
            raise InterruptedError

    def prepared(owner, domain, ticket, proof, data):
        prepare(owner, domain, ticket, proof, data)
        stop(proof, "intent")

    def step(owner, domain, ticket, proof, previous, phase):
        if phase == "verified":
            stop(proof, "renamed")
        if phase == "retired":
            stop(proof, "lock_removed")
        transition(owner, domain, ticket, proof, previous, phase)
        if phase == "verified":
            stop(proof, "verified")

    def removed(fd, leaf, aside, proof):
        unlink(fd, leaf, aside, proof)
        stop(proof, "aside_removed")

    patch.setattr(state, "_prepare_retire", prepared)
    patch.setattr(state, "_retire_step", step)
    patch.setattr(state, "_unlink_aside", removed)


def _pending(tmp_path, monkeypatch, point):
    monkeypatch.setattr(cycle, "OWNERS", (*cycle.OWNERS, "providers/feishu/users/ou_synth_0003"))
    ctx = cycle._home(tmp_path, monkeypatch)
    ctx.selected = dict(zip(ctx.roots[1:], cycle.core.DOMAINS, strict=True))
    with monkeypatch.context() as pause:
        _pause(pause, ctx.selected, point)
        for root in ctx.roots:
            with sqlite_owner_lane(root):
                details = {}
                cycle.activation._activate(root, {}, time.monotonic() + 30,
                                           cycle.activation.current_layout(), details, OrderedDict())
            assert cycle.activation._raised(root)
            if root in ctx.selected:
                assert details[ctx.selected[root].name] == "RETIRE_RECHECK_REQUIRED", details
    ctx.latest = {}
    for root in ctx.roots:
        for domain in cycle.core.DOMAINS:
            ctx.latest[cycle._file(root, domain)] = {"example": 1}
    for index, (root, domain) in enumerate(ctx.selected.items(), start=1):
        phase = "retiring" if point in ("intent", "renamed") else "verified"
        assert _source(root, domain) == (phase, point == "intent", point in ("renamed", "verified"),
                                         point != "lock_removed")
        latest = {"example": 1 + index, "current": domain.name}
        cycle._foreground(root, domain, latest, moved=True)
        ctx.latest[cycle._file(root, domain)] = latest
    return ctx


def _run(ctx, monkeypatch):
    original = cycle.export.export_back
    grants, errors = [], []

    def observe(specs, **kwargs):
        grants.extend(g for spec in specs for g in spec.grants)
        try:
            return original(specs, **kwargs)
        except state.OwnerStateError as exc:
            errors.append((exc.code, str(exc)))
            raise

    with monkeypatch.context() as step:
        step.setattr(cycle.export, "export_back", observe)
        rc = cycle.wiring.main(["storage", "export-back", "--all"])
    assert grants and not any(grant.retire_proofs for grant in grants)
    assert cycle.control.pending(ctx.home) == (rc != 0)
    return rc, errors


def _exported(ctx):
    with cycle.control.snapshot(ctx.home) as db:
        receipt = cycle.control.read(db, "handoff")
        assert receipt["owners"] == 4
    stamps = []
    for path, latest in ctx.latest.items():
        assert json.loads(path.read_bytes()) == latest
        assert not path.with_name(path.name + ".lock").exists()
        assert not list(path.parent.glob(path.name + ".retiring-*"))
        info = path.stat()
        stamps.append((info.st_ino, info.st_mtime_ns))
    return receipt, stamps


@pytest.mark.parametrize("point", _STOPS)
def test_resume_each_committed_core_retirement_at_the_sealed_cli(tmp_path, monkeypatch, point):
    ctx = _pending(tmp_path, monkeypatch, point)
    result = _run(ctx, monkeypatch)
    if result[0]:
        assert _run(ctx, monkeypatch) == result
    assert result == (0, [])
    first = _exported(ctx)
    # 第二次不重写，不重新签收；重新升级后还读到退源中断后前台提交的最新行。
    cycle._export(ctx)
    assert _exported(ctx) == first
    cycle._finish(cycle.activation.Activation(ctx.home))
    for root in ctx.roots:
        for domain in cycle.core.DOMAINS:
            path = cycle._file(root, domain)
            assert cycle.core.route(path, domain).snapshot().payload(domain) == ctx.latest[path]


@pytest.mark.parametrize("mismatch", ["epoch", "stamp", "text"])
def test_unmatched_intent_cannot_resume_or_issue_a_fresh_proof(tmp_path, monkeypatch, mismatch):
    ctx = _pending(tmp_path, monkeypatch, "intent")
    root = ctx.roots[1]
    domain = ctx.selected[root]
    restore = cycle.core._restore_intent

    def disagree(owner, entry, epoch, source, stamp, raw):
        # 只在内存中改变本次对照项，落盘的意图和清单原封不动。
        if owner == root:
            if mismatch == "epoch":
                epoch += "0"
            elif mismatch == "stamp":
                stamp = (*stamp[:-1], "0" * 64)
            else:
                raw += " "
        return restore(owner, entry, epoch, source, stamp, raw)

    with monkeypatch.context() as step:
        step.setattr(cycle.core, "_restore_intent", disagree)
        rc, errors = _run(ctx, monkeypatch)
    assert rc != 0 and len(errors) == 1
    code, message = errors[0]
    assert code == _PROGRESS and "RETIRE_PROOF_CHANGED" in message
    assert "storage export-back --all" in message and "授权" not in message
    assert _source(root, domain) == ("retiring", True, False, True)
    assert _run(ctx, monkeypatch) == (0, [])
    _exported(ctx)


def test_withdrawn_intent_replans_and_still_checks_the_retained_source(tmp_path, monkeypatch):
    ctx = _pending(tmp_path, monkeypatch, "intent")
    root = ctx.roots[1]
    domain = ctx.selected[root]
    path = cycle._file(root, domain)
    replacement = {"example": 12}
    cycle.json_io.write_private_json_file_atomic(path, replacement)
    rc, errors = _run(ctx, monkeypatch)
    # 复查发现旧名另有发布，撤回退源；不能因此绕过随后完整的来源复核。
    assert rc != 0 and errors[0][0] == "OWNER_STATE_EXPORT_SOURCE_CHANGED", errors
    assert _source(root, domain) == ("retained", True, False, True)
    assert json.loads(path.read_bytes()) == replacement



def test_pending_aside_with_a_different_publication_is_kept_for_maintainers(tmp_path, monkeypatch):
    ctx = _pending(tmp_path, monkeypatch, "renamed")
    root = ctx.roots[1]
    domain = ctx.selected[root]
    source = cycle._file(root, domain)
    aside, = source.parent.glob(source.name + ".retiring-*")
    # 合成目录中另一份独立发布；数据库里没有这次写入，不能按原清单删除它。
    cycle.json_io.write_private_json_file_atomic(aside, {"example": 42})
    before = aside.stat().st_ino, aside.read_bytes()
    rc, errors = _run(ctx, monkeypatch)
    assert rc != 0 and len(errors) == 1
    code, message = errors[0]
    assert code == _PROGRESS and "RETIRE_ASIDE_FOREIGN" in message
    assert aside.name in message and "不要删除或移动" in message and "维护人员" in message
    assert "storage export-back --all" not in message and "授权" not in message
    assert _source(root, domain) == ("retiring", False, True, True)
    assert (aside.stat().st_ino, aside.read_bytes()) == before

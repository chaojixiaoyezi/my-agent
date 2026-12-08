"""rel/20261208 F1：调度拍内历史索引滞后时，准入按"已覆盖前缀 + 有界尾段"证明。

现网 history.jsonl 是"大前缀 + 延后投影留下的小尾段"：索引游标落后几 KB～几百 KB 时，拍内准入不能再
整拍报 SCHEDULER_HISTORY_INDEX_PENDING。TUI local/main 与飞书群 owner 走同一套断言。
"""

import json
import os
import time
from contextlib import contextmanager

import pytest

from agent_py_agent.agent.common.json_io import append_private_jsonl_records_unlocked
from agent_py_agent.agent.scheduler import repository as repository_module
from agent_py_agent.agent.scheduler.dispatch import SchedulerTickPage, _dispatch_queued_runs
from agent_py_agent.agent.scheduler.repository import (
    SchedulerHistoryIndexPending,
    SchedulerRepository,
    SchedulerRunFinish,
    scheduler_tick_deadline,
)
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.tests.test_scheduler_service import _create, _setup

# 已覆盖前缀 12000 条真实 schema 终态行（约 17 MB），尾段只是延后投影留下的几百 KB。
_PREFIX_ROWS = 12_000
_TAIL_ROWS = 300
_OWNERS = {
    "tui_local_main": OwnerIdentity.local_main(),
    "feishu_group": OwnerIdentity("feishu", "group", "oc_rel20261208_group"),
}
_OWNER_PARAMS = pytest.mark.parametrize("owner", sorted(_OWNERS))


def _canonical(record):
    return (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


class _Lab:
    def __init__(self, tmp_path, identity):
        self.store, self.thread, _ = _setup(tmp_path)
        home = home_paths(tmp_path / "home")
        home = home_paths_with_owner(home, resolve_owner_home(home.root, identity))
        self.repo = SchedulerRepository(
            home.owner_scheduler_dir, owner_provider=home.owner_provider,
            owner_kind=home.owner_kind, owner_id=home.owner_id,
        )
        assert self.repo.owner["provider"] == identity.provider
        self.service = SchedulerService(self.repo, conversation_store=self.store)
        # 一条真实收口的终态行做模板：本 owner、真实 schema、规范序列化。
        old_job = _create(self.repo, self.thread.thread_id, name="old run")
        old_run = self.repo.reserve_manual_run(old_job["job_id"], now=900)
        claim = self.repo.claim_run(old_run["run_id"], lease_seconds=30, now=905)
        self.repo.finish_run(old_run["run_id"], claim["claim_id"], SchedulerRunFinish(
            status="done", response="x" * 512, now=906,
        ))
        self.repo.delete_job(old_job["job_id"], expected_version=None, now=920)
        self.template = json.loads(self.repo.history_path.read_bytes().splitlines()[-1])
        self.job = _create(self.repo, self.thread.thread_id, name="due run")

    def write_prefix(self, rows=_PREFIX_ROWS, extra=()):
        with self.repo.history_path.open("ab") as sink:
            for sequence in range(rows):
                sink.write(_canonical({**self.template, "run_id": f"srun_{sequence:032x}"}))
            for record in extra:
                sink.write(_canonical(record))

    def complete_index(self):
        while not self.repo._history_index.backfill(max_rows=1 << 20, max_bytes=1 << 30)["complete"]:
            pass
        checkpoint = self.repo._history_index.checkpoint()
        assert checkpoint.complete and checkpoint.cursor == checkpoint.size == self.repo.history_path.stat().st_size

    def reserve(self):
        [queued] = self.repo.reserve_due_runs(now=1000, limit=8)
        assert queued["job_id"] == self.job["job_id"] and queued["status"] == "queued"
        return queued

    def tail_rows(self, count=_TAIL_ROWS, *, tag="tail"):
        return [{**self.template, "run_id": f"srun_{tag}{sequence:028x}"} for sequence in range(count)]

    def lag(self, records):
        # 与延后投影同形：规范 JSONL 已追加，派生投影没有补写，索引游标停在原长度。
        append_private_jsonl_records_unlocked(self.repo.history_path, records)
        checkpoint = self.repo._history_index.checkpoint()
        assert not checkpoint.complete and 0 < checkpoint.cursor < checkpoint.size
        return checkpoint

    def terminal_for(self, run, *, status="done", now=1001.0):
        return repository_module._terminal_run_payload(
            run, SchedulerRunFinish(status=status, response=f"{status} elsewhere", delivery_status="sent", now=now),
            now=now,
        )


def _lab(tmp_path, owner, *, prefix_extra=()):
    lab = _Lab(tmp_path, _OWNERS[owner])
    lab.write_prefix(extra=prefix_extra)
    lab.complete_index()
    return lab


@contextmanager
def _tick(seconds=5.0):
    deadline = time.monotonic() + seconds
    with scheduler_tick_deadline(deadline):
        yield deadline


def _tick_dispatch(lab, *, now=1001):
    with _tick() as deadline:
        return _dispatch_queued_runs(lab.service, now=now, limit=8, page=SchedulerTickPage(deadline, limit=8))


def _spy_scans(monkeypatch):
    scans = []
    original = repository_module._history_membership_fallback

    def spy(path, requested, **kwargs):
        scans.append((frozenset(requested), dict(kwargs)))
        return original(path, requested, **kwargs)

    monkeypatch.setattr(repository_module, "_history_membership_fallback", spy)
    return scans


def _assert_bounded_tail_scans(scans, *, start_at_least):
    assert scans, "拍内应只顺扫未覆盖尾段"
    for _requested, kwargs in scans:
        assert kwargs.get("max_bytes") == repository_module._TICK_HISTORY_TAIL_MAX_BYTES
        assert kwargs.get("deadline") is not None and kwargs.get("start", 0) >= start_at_least > 0


# (a) 终态不在滞后尾段：整条派发链拍内放行并发出唤醒，只有界顺扫尾段，不整读 history.jsonl。
@_OWNER_PARAMS
def test_tick_dispatch_admits_over_indexed_prefix_plus_bounded_tail(tmp_path, monkeypatch, owner):
    lab = _lab(tmp_path, owner)
    queued = lab.reserve()
    checkpoint = lab.lag(lab.tail_rows())
    scans = _spy_scans(monkeypatch)

    wake_ids = _tick_dispatch(lab)

    assert len(wake_ids) == 1 and lab.store.wakes.pending()
    assert lab.repo.get_active_run(queued["run_id"])["wake_signal_id"] == wake_ids[0]
    _assert_bounded_tail_scans(scans, start_at_least=checkpoint.cursor)


# (a) 拍内 claim_run(expected_queued=...)（开工前失败收口的领取路径）同样放行。
@_OWNER_PARAMS
def test_tick_claim_claims_over_indexed_prefix_plus_bounded_tail(tmp_path, monkeypatch, owner):
    lab = _lab(tmp_path, owner)
    queued = lab.reserve()
    checkpoint = lab.lag(lab.tail_rows())
    scans = _spy_scans(monkeypatch)

    with _tick():
        claimed = lab.repo.claim_run(queued["run_id"], lease_seconds=30, now=1001, expected_queued=queued)

    assert claimed is not None and claimed["status"] == "claimed" and claimed["run_id"] == queued["run_id"]
    _assert_bounded_tail_scans(scans, start_at_least=checkpoint.cursor)


# (b) 终态就在滞后尾段：拍内按尾段终态结算，不派发、不发唤醒。
@_OWNER_PARAMS
def test_tick_dispatch_reconciles_run_whose_terminal_is_in_lagging_tail(tmp_path, owner):
    lab = _lab(tmp_path, owner)
    queued = lab.reserve()
    lab.lag([*lab.tail_rows(), lab.terminal_for(queued), *lab.tail_rows(20, tag="late")])

    assert _tick_dispatch(lab) == []

    assert not lab.store.wakes.pending()
    assert lab.repo.get_active_run(queued["run_id"]) is None


# 尾段终态比已覆盖前缀里的终态更晚，按"最新匹配终态"覆盖；拍内结果与拍外整段结果一致。
@_OWNER_PARAMS
def test_tick_tail_terminal_overrides_prefix_terminal_like_out_of_tick(tmp_path, owner):
    lab = _Lab(tmp_path, _OWNERS[owner])
    queued = lab.reserve()
    lab.write_prefix(extra=[lab.terminal_for(queued, status="failed", now=1000.5)])
    lab.complete_index()
    lab.lag([*lab.tail_rows(), lab.terminal_for(queued, status="done", now=1002.0)])
    request = {"runs": {queued["run_id"]: queued}}

    outside = lab.repo._history_terminal_runs(request, run_id=queued["run_id"])
    with _tick():
        inside = lab.repo._history_terminal_runs(request, run_id=queued["run_id"])
        members = lab.repo._history_membership_unlocked(frozenset({queued["run_id"], "srun_missing"}))

    assert outside[queued["run_id"]]["status"] == "done"
    assert inside == outside
    assert members == {queued["run_id"]}


# (c) 尾段超过 1 MiB 上限：仍报 PENDING，不发唤醒，也不做无界整读。
@_OWNER_PARAMS
def test_tick_tail_over_cap_stays_pending(tmp_path, monkeypatch, owner):
    lab = _lab(tmp_path, owner)
    lab.reserve()
    tail = lab.tail_rows(1)
    rows = (repository_module.__dict__.get("_TICK_HISTORY_TAIL_MAX_BYTES", 1 << 20) // len(_canonical(tail[0]))) + 64
    lab.lag(lab.tail_rows(rows))
    scans = _spy_scans(monkeypatch)

    with pytest.raises(SchedulerHistoryIndexPending):
        _tick_dispatch(lab)

    assert not lab.store.wakes.pending()
    assert all(kwargs.get("max_bytes") is not None for _requested, kwargs in scans)


# (d) 改写、替换、截断后的历史不能沿用旧前缀证明：仍报 PENDING，与修复前一致。
@_OWNER_PARAMS
@pytest.mark.parametrize("change", ["replaced", "truncated", "rewritten"])
def test_tick_changed_history_stays_pending(tmp_path, owner, change):
    lab = _lab(tmp_path, owner)
    lab.reserve()
    lab.lag(lab.tail_rows())
    history = lab.repo.history_path
    data = history.read_bytes()
    if change == "replaced":
        staged = history.with_name("history.jsonl.replacement")
        staged.write_bytes(data)
        os.chmod(staged, 0o600)
        os.replace(staged, history)
    elif change == "truncated":
        os.truncate(history, len(data) // 2)
    else:
        first = data.index(b"\n") + 1
        row = json.loads(data[:first])
        rewritten = _canonical({**row, "run_id": "srun_" + "f" * (len(row["run_id"]) - 5)})
        assert len(rewritten) == first
        with history.open("r+b") as stream:
            stream.write(rewritten)

    with pytest.raises(SchedulerHistoryIndexPending):
        _tick_dispatch(lab)

    assert not lab.store.wakes.pending()


@contextmanager
def _after_proof(monkeypatch, mutate):
    original = SchedulerRepository._dispatch_history_proof
    fired = []

    def proof_then_mutate(self, run_id, expected_queued):
        proof = original(self, run_id, expected_queued)
        if proof is not None and not fired:
            fired.append(run_id)
            mutate(self)
        return proof

    with monkeypatch.context() as patch:
        patch.setattr(SchedulerRepository, "_dispatch_history_proof", proof_then_mutate)
        yield fired


# (e) 证明之后、事务之前只是纯追加：事务内只复核增量区间，照常放行。
@_OWNER_PARAMS
def test_tick_append_between_proof_and_transaction_reproves_only_the_delta(tmp_path, monkeypatch, owner):
    lab = _lab(tmp_path, owner)
    queued = lab.reserve()
    rows = lab.tail_rows(40, tag="race")
    scans = _spy_scans(monkeypatch)

    with _after_proof(monkeypatch, lambda repo: append_private_jsonl_records_unlocked(repo.history_path, rows)) as fired:
        wake_ids = _tick_dispatch(lab)

    assert fired == [queued["run_id"]]
    assert len(wake_ids) == 1 and lab.repo.get_active_run(queued["run_id"])["wake_signal_id"] == wake_ids[0]
    size = lab.repo.history_path.stat().st_size
    delta = [kwargs for _requested, kwargs in scans if kwargs.get("start") == size - sum(map(len, map(_canonical, rows)))]
    assert delta and all(kwargs.get("max_bytes") == repository_module._TICK_HISTORY_TAIL_MAX_BYTES for kwargs in delta)


# (e) 增量里正是本运行的终态：本事务按"无终态"证明打开，交下一拍按含终态的新证明结算，不派发。
@_OWNER_PARAMS
def test_tick_own_terminal_appended_after_proof_is_settled_not_dispatched(tmp_path, monkeypatch, owner):
    lab = _lab(tmp_path, owner)
    queued = lab.reserve()
    terminal = lab.terminal_for(queued)

    with _after_proof(monkeypatch, lambda repo: append_private_jsonl_records_unlocked(repo.history_path, [terminal])):
        with pytest.raises(SchedulerHistoryIndexPending):
            _tick_dispatch(lab)
    assert not lab.store.wakes.pending()
    assert lab.repo.get_active_run(queued["run_id"])["status"] == "queued"

    assert _tick_dispatch(lab, now=1002) == []
    assert not lab.store.wakes.pending()
    assert lab.repo.get_active_run(queued["run_id"]) is None


# (d)/(e) 证明之后来源被替换（不是纯追加）：增量复核拒绝，仍报 PENDING。
@_OWNER_PARAMS
def test_tick_replacement_between_proof_and_transaction_stays_pending(tmp_path, monkeypatch, owner):
    lab = _lab(tmp_path, owner)
    queued = lab.reserve()

    def replace_history(repo):
        data = repo.history_path.read_bytes()
        staged = repo.history_path.with_name("history.jsonl.replacement")
        staged.write_bytes(data + _canonical(lab.tail_rows(1, tag="swap")[0]))
        os.chmod(staged, 0o600)
        os.replace(staged, repo.history_path)

    with _after_proof(monkeypatch, replace_history):
        with pytest.raises(SchedulerHistoryIndexPending):
            _tick_dispatch(lab)

    assert not lab.store.wakes.pending()
    assert lab.repo.get_active_run(queued["run_id"])["status"] == "queued"


# (f) 尾段顺扫中途到达拍截止：报 PENDING 不放行；下一拍预算正常时放行。
@_OWNER_PARAMS
def test_tick_tail_scan_honours_the_tick_deadline(tmp_path, monkeypatch, owner):
    lab = _lab(tmp_path, owner)
    queued = lab.reserve()
    lab.lag(lab.tail_rows())
    consulted = []

    def expiring(deadline):
        if deadline is not None:
            consulted.append(deadline)
            if len(consulted) >= 2:
                raise BlockingIOError("local IO resource budget expired")

    with monkeypatch.context() as patch:
        patch.setattr(repository_module, "check_io_deadline", expiring, raising=False)
        with pytest.raises(SchedulerHistoryIndexPending):
            _tick_dispatch(lab)
    assert not lab.store.wakes.pending()
    assert not lab.repo.get_active_run(queued["run_id"]).get("wake_signal_id")
    with scheduler_tick_deadline(time.monotonic() - 1.0), pytest.raises(SchedulerHistoryIndexPending):
        lab.repo._history_membership_unlocked(frozenset({queued["run_id"]}))

    wake_ids = _tick_dispatch(lab, now=1002)

    assert len(wake_ids) == 1
    assert len(consulted) >= 2


# 拍外结果不变：滞后索引下的成员与终态查询仍与整段规范扫描逐项一致。
@_OWNER_PARAMS
def test_out_of_tick_results_unchanged_with_lagging_index(tmp_path, owner):
    lab = _lab(tmp_path, owner)
    queued = lab.reserve()
    terminal = lab.terminal_for(queued)
    lab.lag([*lab.tail_rows(), terminal])
    requested = frozenset({queued["run_id"], "srun_" + "0" * 32, f"srun_tail{7:028x}", "srun_missing"})

    found = lab.repo._history_membership_unlocked(requested)
    terminals = lab.repo._history_terminal_runs({"runs": {queued["run_id"]: queued}}, run_id=queued["run_id"])

    assert found == repository_module._history_membership_fallback(lab.repo.history_path, requested, allow_missing=False)
    assert found == requested - {"srun_missing"}
    assert terminals[queued["run_id"]]["status"] == "done"
    assert terminals[queued["run_id"]]["run_id"] == queued["run_id"]

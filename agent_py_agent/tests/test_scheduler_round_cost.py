"""在一倍、十倍历史上核对调度每轮实际读取的位置和外部写入。"""
from dataclasses import replace

import pytest

from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.models import ConversationThread

OWNERS = ("local/main", "providers/feishu/users/ou_monitor")


@pytest.mark.parametrize("owner", OWNERS)
def test_recent_window_reads_only_changed_member(tmp_path, monkeypatch, owner):
    reads = []
    original = task_history._read

    def read(root, parts, *, once_per_step=False):
        reads.append(parts[0])
        return original(root, parts, once_per_step=once_per_step)

    counts = []
    for n in (1000, 10000):
        ids = tuple(f"old-{i}" for i in range(n))
        path = tmp_path / owner / "conversations/threads" / f"chat-{n}.json"
        thread = ConversationThread(path.stem, owner, task_ids=ids)
        task_history.initialize(path, thread)
        current = replace(thread, task_history_version=1, task_ids=ids[-128:])
        reads.clear()
        with monkeypatch.context() as patch:
            patch.setattr(task_history, "_read", read)
            for _ in range(2):
                recent, version = task_history.add_and_recent(path, current, "now", None)
                assert version == 1 and recent == (*ids[-127:], "now")
                current = replace(current, task_ids=recent)
        counts.append((reads.count("members"), len(reads)))
        # 清理在同一线程锁内摘掉展示编号。另一个写者在索引发表后、窗口更新前中断。
        task_history.remove(path, current, ids[-2])
        current = replace(current, task_ids=tuple(key for key in recent if key != ids[-2]))
        task_history.add(path, current, "interrupted")
        recent, _ = task_history.add_and_recent(path, current, "last", None)
        assert recent == task_history.recent(path, current)
        assert ids[-2] not in recent and recent[-3:] == ("now", "interrupted", "last")
        assert task_history.selected_members(path, current, (ids[-2], "last")) == ("last",)
    assert counts == [(2, 8), (2, 8)]


def _history_case(root, kind, count):
    from agent_py_agent.tests.test_hist_index import _append_history
    from agent_py_agent.tests.test_m1_post_storm_quiet import _owner
    from agent_py_agent.tests.test_scheduler_service import _create

    agent, repo, service, tid = _owner(root, kind)
    job = _create(repo, tid, name="巡检")
    _append_history(repo, job, count)
    for _ in range(64):
        if repo.maintain_history_index()["complete"]:
            break
    else:
        pytest.fail("未完成历史回填")
    return agent, repo, service, job


def _other_writer(repo):
    from agent_py_agent.agent.scheduler.repository import SchedulerRepository

    return SchedulerRepository(repo.root, owner_provider=repo.owner["provider"],
                               owner_kind=repo.owner["kind"], owner_id=repo.owner["id"])


@pytest.mark.parametrize("kind", ("main", "user"))
def test_current_ledger_and_execution_identity(tmp_path, kind, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.common.step_looks import one_step
    from agent_py_agent.agent.scheduler.execution import execution_run
    from agent_py_agent.tests.test_hist_index import _calls

    counts = []
    for n in (300, 3000):
        root = tmp_path / str(n)
        agent, repo, _, job = _history_case(root, kind, n)
        other = _other_writer(repo)
        run = repo.reserve_manual_run(job["job_id"], now=940)
        rid = run["run_id"]
        claim = repo.claim_run(rid, now=run["dispatch_after"], lease_seconds=120)
        cid = claim["claim_id"]
        repo.mark_run_running(rid, cid, now=990)
        request = SimpleNamespace(thread_id=job["thread_id"], task_id=rid)
        clock_reads = []
        lookup = repo._claim_clock.apply_renewals

        def observe(rows):
            clock_reads.append(1)
            return lookup(rows)

        with monkeypatch.context() as patch, one_step():
            patch.setattr(repo._claim_clock, "apply_renewals", observe)
            with _calls(root) as files:
                assert execution_run(agent, request)["claim_id"] == cid
                assert repo.get_job(job["job_id"])["name"] == job["name"]
            counts.append((len(clock_reads), sum(files.values())))
            assert other.heartbeat_run(rid, cid, lease_seconds=180, now=995)
            assert repo.get_active_run(rid)["claim_expires_at"] == 1175
            other.cancel_job_runs(job["job_id"], expected_version=other.get_job(job["job_id"])["version"])
            assert execution_run(agent, request)["cancel_requested_at"]
        assert repo._claim_store_generation() == other._claim_store_generation()
        moved = repo.store_path.with_suffix(".saved")
        repo.store_path.rename(moved)
        repo.store_path.symlink_to(moved)
        assert repo._claim_store_generation() is None
    assert counts[0] == counts[1] and counts[0][0] == 0 and counts[0][1] <= 35, counts


def _due_group(root, kind, count):
    from agent_py_agent.tests.test_scheduler_service import _create

    agent, repo, service, first = _history_case(root, kind, count)
    for i in range(4):
        _create(repo, first["thread_id"], name=f"检查-{i}")
    assert len(service.enqueue_ready_runs(now=1010)) == 5
    signals = agent.conversation_store.wakes.pending()
    assert len(signals) == 5
    return repo, service, signals


@pytest.mark.parametrize("kind", ("main", "user"))
def test_one_lookup_per_recovery_page(tmp_path, kind, monkeypatch):
    import time
    from contextlib import contextmanager

    counts = []
    for n in (300, 3000):
        repo, service, signals = _due_group(tmp_path / str(n), kind, n)
        clock = repo._claim_clock
        opening = clock._connection
        sql = []

        @contextmanager
        def trace(**options):
            with opening(**options) as conn:
                conn.set_trace_callback(sql.append)
                try:
                    yield conn
                finally:
                    conn.set_trace_callback(None)

        with monkeypatch.context() as patch:
            patch.setattr(clock, "_connection", trace)
            claims = [service.claim_wake(signal, now=1011, lease_seconds=60).claim for signal in signals]
            original = {claim.run_id: claim.run for claim in claims}
            ids = {claim.run_id: claim.claim_id for claim in claims}
            writes = sum("SELECT source FROM claim_clock_state" in q for q in sql)
            other = _other_writer(repo)
            for key, cid in ids.items():
                assert other.heartbeat_run(key, cid, lease_seconds=180, now=1012)
            sql.clear()
            rows = clock.apply_selected_renewals(original, ids, deadline=time.monotonic() + 1)
            assert {row["claim_expires_at"] for row in rows.values()} == {1192}
            counts.append((writes, sum("renewed" in q for q in sql)))
            first, second = claims[:2]
            adjusted = {**original, first.run_id: {**first.run, "claim_id": second.claim_id}}
            rows = clock.apply_selected_renewals(adjusted, {**ids, first.run_id: second.claim_id},
                                                 deadline=time.monotonic() + 1)
            assert rows[first.run_id]["claim_expires_at"] == 1071
            assert rows[second.run_id]["claim_expires_at"] == 1192
    assert counts == [(5, 1), (5, 1)], counts

"""读取会话的瞬时 I/O 故障保留原提醒的投递配额。"""
import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import BackgroundMainAgentScheduler, store_threads
from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.scheduler.dispatch import _AttentionWake
from agent_py_agent.agent.scheduler.monitor_attention import NOTICE_ATTEMPTS_MAX_COUNT
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_scheduler_str3_review import _attention_wakes, _commit_settlement
from agent_py_agent.tests.test_scheduler_stuck_round_self_heal import OWNERS, _notices, _stuck_round


@pytest.mark.parametrize("owner", OWNERS)
@pytest.mark.parametrize("entry", ("publisher", "delivery"))
def test_thread_io_failure_retains_attention_delivery_attempts(tmp_path, owner, entry, monkeypatch):
    agent, repo, job, run, _child = _stuck_round(tmp_path, owner)
    _clock, current = _commit_settlement(agent, repo, job, run, monkeypatch)
    store = agent.conversation_store
    original = Path.read_text
    original_kept_read = kept_files.read
    original_kept_stat = kept_files.stat
    original_kept_read_with_stat = kept_files.read_with_stat
    source = store.storage.thread_path(job["thread_id"])
    store_threads._drop_cached_thread(source)

    def read_text(path, *args, **kwargs):
        if path == source:
            raise OSError(errno.EIO, "synthetic temporary thread read")
        return original(path, *args, **kwargs)

    def read_kept(path, *args, **kwargs):
        if Path(path) == source:
            raise OSError(errno.EIO, "synthetic temporary thread read")
        return original_kept_read(path, *args, **kwargs)

    def stat_kept(path, *args, **kwargs):
        if Path(path) == source:
            raise OSError(errno.EIO, "synthetic temporary thread read")
        return original_kept_stat(path, *args, **kwargs)

    def read_with_stat_kept(path, *args, **kwargs):
        if Path(path) == source:
            raise OSError(errno.EIO, "synthetic temporary thread read")
        return original_kept_read_with_stat(path, *args, **kwargs)

    publisher = _AttentionWake(job["job_id"])
    with monkeypatch.context() as fault:
        fault.setattr(Path, "read_text", read_text)
        fault.setattr(kept_files, "read", read_kept)
        fault.setattr(kept_files, "stat", stat_kept)
        fault.setattr(kept_files, "read_with_stat", read_with_stat_kept)
        thread, error = store.threads.load_report(job["thread_id"])
        assert thread is None and error["category"] == "io"
        for _ in range(NOTICE_ATTEMPTS_MAX_COUNT):
            if entry == "publisher":
                publisher.publish(agent.scheduler_service)
            else:
                flush_attention(agent, job["job_id"])
        notice, = repo.get_job(job["job_id"])["attention"]["notices"]
        assert (notice["attempts"], notice["status"]) == (0, "pending")
        assert not _attention_wakes(store)

    publisher.publish(agent.scheduler_service)
    signal, = _attention_wakes(store)
    worker = BackgroundMainAgentScheduler({"runtime": SimpleNamespace(agent=agent), "store": store})
    assert worker.tick_thread(signal.thread_id, now=current) == []
    assert len(_notices(agent, job)) == 1
    assert repo.get_job(job["job_id"])["attention"]["notices"] == []

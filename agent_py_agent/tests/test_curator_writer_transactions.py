"""已启动的策展租约心跳必须完成停止和回收。"""
import threading

import pytest

from agent_py_agent.agent.memory_store import curator as curator_module
from agent_py_agent.agent.memory_store import curator_lease
from agent_py_agent.tests.test_agents_cleanup_review33 import _setup
from agent_py_agent.tests.test_agents_phase0_guard import _curator


@pytest.mark.parametrize('join_unknown', [False, True])
def test_started_heartbeat_ack_error_still_owns_original_stop_join(tmp_path, monkeypatch, join_unknown):
    env = _setup(tmp_path)
    service = _curator(tmp_path, env.conversations, env.service.candidates)
    real_constructor = curator_lease._LeaseHeartbeat
    real_start, real_join, real_renew = threading.Thread.start, threading.Thread.join, curator_lease.renew_curator_lease
    entered, release = threading.Event(), threading.Event()
    born, body, joins = [], [], []
    original, join_error = RuntimeError('synthetic_start_ack_error'), RuntimeError('synthetic_join_unknown')

    def constructor(*args):
        heartbeat = real_constructor(*args)
        born.append(heartbeat)
        return heartbeat

    def hold_renew(*args):
        if born and threading.current_thread() is born[0].thread:
            entered.set()
            assert release.wait(5)
        return real_renew(*args)

    def start_then_error(thread):
        real_start(thread)
        assert entered.wait(3)
        raise original

    def observe_join(thread, *args, **kwargs):
        if born and thread is born[0].thread:
            joins.append(thread)
            if join_unknown:
                raise join_error
            release.set()
        return real_join(thread, *args, **kwargs)

    monkeypatch.setattr(curator_module, '_lease_seconds', lambda _config: 0)
    monkeypatch.setattr(curator_lease, '_LeaseHeartbeat', constructor)
    monkeypatch.setattr(curator_lease, 'renew_curator_lease', hold_renew)
    monkeypatch.setattr(threading.Thread, 'start', start_then_error)
    monkeypatch.setattr(threading.Thread, 'join', observe_join)
    monkeypatch.setattr(service, '_execute', lambda _context: body.append(True))
    try:
        if join_unknown:
            with pytest.raises(RuntimeError) as caught:
                service.run(reason='admin')
            assert caught.value is original
            assert curator_lease.lease_exception_metadata(original)['lease_heartbeat_stop_error_class'] == 'RuntimeError'
            assert born[0].thread.is_alive()
            assert service.state_store.load().active_lease['phase'] == 'executing'
            assert service.run_log.list() == []
        else:
            assert service.run(reason='admin').status == 'failed'
            assert not born[0].thread.is_alive()
            assert not service.state_store.load().active_lease
        assert joins == [born[0].thread] and born[0].stop.is_set()
        assert not body
    finally:
        release.set()
        for heartbeat in born:
            heartbeat.stop.set()
            real_join(heartbeat.thread, 3)
            assert not heartbeat.thread.is_alive()

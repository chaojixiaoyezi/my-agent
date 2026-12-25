"""独立会话的原回复在本机飞书替身上并发；同一会话仍只向原消息发送一次。"""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from agent_py_agent.agent.adapter.delivery import (
    GatewayClaimLeaseConfig,
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    PendingGatewayReply,
)
from agent_py_agent.agent.adapter.feishu import FeishuAdapter
from agent_py_agent.agent.adapter.manager import ChannelManager
from agent_py_agent.tests._fake_feishu import fake_feishu


def make_worker(root):
    manager = ChannelManager(gateway_port=0, delivery_state_dir=root)
    manager.register_adapter(FeishuAdapter({
        'feishu_app_id': 'cli_agent', 'feishu_app_secret': 'agent-secret', 'my_agent_home': str(root.parent),
    }))
    # 只有就绪的模型结果是夹具；真实飞书编码、HTTP、分片回执、请求键和磁盘领取全部照旧。
    return GatewayReplyDeliveryWorker(GatewayReplyDeliveryStore(root), poll_response=lambda r: r.request_id,
        deliver_response=manager._deliver_gateway_reply, poll_interval=0.05,
        lease=GatewayClaimLeaseConfig(ttl_seconds=1))


def item(name, session):
    return PendingGatewayReply(name, 'feishu', 'ou_' + session, 'om_' + name, session, created_at=time.time(),
                               reply_policy='reference')


def wait_until(check, seconds):
    deadline = time.monotonic() + seconds
    while not check() and time.monotonic() < deadline:
        time.sleep(0.01)
    return check()


def test_later_arrivals_in_twenty_other_chats_do_not_wait_for_one_slow_reply(tmp_path, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    healthy = ['ok-' + str(i) for i in range(20)]
    with fake_feishu(monkeypatch) as service:
        worker = make_worker(tmp_path / 'outbox')

        def held(call):
            entered.set()
            assert release.wait(8), '合成慢回复没有释放'
            return 'usual'

        service.script['reply'] = [held]
        worker.enqueue(item('a', 'same'))
        worker.start()
        try:
            assert entered.wait(3)
            worker.enqueue(item('b', 'same'))
            worker.enqueue(item('c', 'same'))
            start = time.monotonic()
            for name in healthy:
                worker.enqueue(item(name, name))
            assert wait_until(lambda: all(worker.store.was_sent(n) for n in healthy), 2)
            assert time.monotonic() - start < 2, '20 个健康会话应在慢调用未结束时各自收齐终态回执'
            called = [call.path.split('/')[-2] for call in service.of('reply')]
            assert 'om_b' not in called and 'om_c' not in called
        finally:
            release.set()
            complete = wait_until(lambda: all(worker.store.was_sent(n) for n in ('a', 'b', 'c')), 5)
            worker.stop()
        called = [call.path.split('/')[-2] for call in service.of('reply')]
        assert complete and [n for n in called if n in ('om_a', 'om_b', 'om_c')] == ['om_a', 'om_b', 'om_c']
        assert len(called) == len(service.messages) == 23


def test_stop_completes_before_the_provider_returns_and_restart_keeps_the_lane(tmp_path, monkeypatch):
    entered, release, stopped = threading.Event(), threading.Event(), threading.Event()
    with fake_feishu(monkeypatch) as service:
        worker = make_worker(tmp_path / 'outbox')

        def held(call):
            entered.set()
            assert release.wait(10)
            return 'usual'

        service.script['reply'] = [held]
        worker.enqueue(item('a', 'same'))
        worker.start()
        def stop():
            worker.stop()
            stopped.set()

        stopping = threading.Thread(target=stop)
        try:
            assert entered.wait(3)
            stopping.start()
            assert stopped.wait(4.9), '默认停机没有在 5 秒内结束'
            worker.enqueue(item('b', 'same'))
            worker.enqueue(item('ok', 'other'))
            worker.start()
            assert wait_until(lambda: worker.store.was_sent('ok'), 2)
            assert 'om_b' not in [call.path.split('/')[-2] for call in service.of('reply')]
        finally:
            release.set()
            if stopping.ident is not None:
                stopping.join(7)
            complete = wait_until(lambda: worker.store.was_sent('b'), 3) if stopped.is_set() and worker.store.was_sent('ok') else False
            worker.stop()
        assert complete and len(service.messages) == 3


def test_known_dead_sender_and_pending_sibling_survive_an_actual_process_restart(tmp_path, monkeypatch):
    accepted, release = threading.Event(), threading.Event()
    root = tmp_path / 'outbox'
    with fake_feishu(monkeypatch) as service:
        def accepted_but_not_returned(call):
            answer = service._usual(call)
            accepted.set()
            assert release.wait(10)
            return answer

        service.script['reply'] = [accepted_but_not_returned]
        code = """
import sys, threading
from pathlib import Path
from agent_py_agent.agent.adapter import feishu
from agent_py_agent.tests.test_adapter_delivery_lanes import item, make_worker
feishu._FEIHSU_API_BASE = sys.argv[1]
worker = make_worker(Path(sys.argv[2]))
worker.enqueue(item('old-a', 'same'))
worker.enqueue(item('old-b', 'same'))
worker.start()
threading.Event().wait(15)
"""
        child = subprocess.Popen([sys.executable, '-c', code, service.base, str(root)],
            cwd=Path(__file__).resolve().parents[2], env=os.environ.copy())
        try:
            assert accepted.wait(5), '子进程没有到达本机飞书替身'
            child.kill()
            child.wait(timeout=3)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=3)
            release.set()
        worker = make_worker(root)
        worker.start()
        try:
            assert wait_until(lambda: all(worker.store.was_sent(n) for n in ('old-a', 'old-b')), 5)
        finally:
            worker.stop()
        sent = service.of('reply')
        by_target = {name: {call.body['uuid'] for call in sent if call.path.split('/')[-2] == name}
                     for name in ('om_old-a', 'om_old-b')}
        assert all(len(keys) == 1 for keys in by_target.values()) and len(service.messages) == 2


def test_sender_interrupt_reaches_the_background_loop_without_writing_a_sent_receipt(tmp_path, monkeypatch):
    worker = GatewayReplyDeliveryWorker(GatewayReplyDeliveryStore(tmp_path), poll_response=lambda _: 'ready',
                                        deliver_response=lambda *_: True)
    observed = []
    ended = threading.Event()

    def interrupted(record, *, owner, now, ttl, then):
        raise InterruptedError('local sender stopped')

    def note_signal(args):
        observed.append((args.thread, args.exc_value))
        ended.set()

    monkeypatch.setattr(worker.store, 'claim', interrupted)
    monkeypatch.setattr(threading, 'excepthook', note_signal)
    worker.enqueue(item('signal', 'local'))
    worker.start()
    try:
        assert ended.wait(2)
    finally:
        worker.stop()
    assert len(observed) == 1 and observed[0][0] is worker._thread
    assert type(observed[0][1]) is InterruptedError and str(observed[0][1]) == 'local sender stopped'
    assert not worker.store.was_sent('signal')

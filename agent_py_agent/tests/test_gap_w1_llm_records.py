"""W1 调用记录的状态、锁、owner、持久化与有界读取行为回归。"""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from itertools import combinations
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallAdmissionClosure,
    ModelCallFailureParams,
    ModelCallFinishParams,
    ModelCallLedger,
    ModelCallLedgerOptions,
    ModelCallProviderAttemptParams,
    ModelCallRecord,
    ModelCallStartedParams,
    ModelCallTimeoutParams,
    close_model_call_admission,
)
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.runtime_db.schema import runtime_db_path


def _host(tmp_path, owner='alice', *, enabled=True, max_rows=50000):
    return SimpleNamespace(
        home_paths=SimpleNamespace(owner_id=owner, owner_home_dir=tmp_path / owner),
        config=SimpleNamespace(business_spaces_enabled=True, llm_call_records_enabled=enabled,
                               llm_call_records_max_rows=max_rows),
        _current_task_attributes={'task_id': 'task-live', 'role': 'worker', 'thread_id': 'thread-live'},
    )




def _record(call_id='call-1', **kwargs):
    values = dict(call_id=call_id, backend='fake', model='model-a', input_tokens=12,
                  accounted_input_tokens=10, output_tokens=5, cached_input_tokens=3,
                  status='finished', started_at=100., finished_at=102., total_latency_seconds=2.,
                  metadata={'purpose': 'openai_compat', 'profile_id': 'profile-a'})
    values.update(kwargs)
    return ModelCallRecord(**values)


def _seed(conn, owner, size, *, task='task-a', start=0):
    conn.executemany(
        'INSERT INTO llm_call_records (record_id,call_id,owner_id,task_id,model,status,'
        'input_tokens,output_tokens,cached_tokens,latency_ms,started_at,finished_at,created_at) '
        'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
        ((f'{owner}-{i:07}', f'call-{owner}-{i:07}', owner, task, 'model-a', 'completed',
          10, 5, 3, 2000, float(i), float(i + 2), float(i // 10))
         for i in range(start, start + size)),
    )


@pytest.mark.parametrize('terminal', ['finished', 'failed', 'timed_out'])
def test_sink_once_per_first_terminal_and_late_provider_event(terminal):
    seen = []
    ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=seen.append))
    ledger.started(ModelCallStartedParams('one', 'fake', 'm', 4))
    if terminal == 'finished':
        ledger.finished(ModelCallFinishParams('one', output_tokens=2))
    elif terminal == 'failed':
        ledger.failed(ModelCallFailureParams('one', 'ToolCancelled'))
    else:
        ledger.timeout(ModelCallTimeoutParams('one', 2, 'wall_clock'))
    ledger.finished(ModelCallFinishParams('one', output_tokens=100))
    ledger.failed(ModelCallFailureParams('one', 'late'))
    ledger.timeout(ModelCallTimeoutParams('one', 3, 'wall_clock'))
    ledger.provider_attempt(ModelCallProviderAttemptParams('one', 'late-http', 'finished'))
    assert [r.status for r in seen] == [terminal]
    assert ledger.records()[0].status == terminal


def test_sink_error_is_logged_without_secret_and_does_not_fail_call(caplog):
    def broken(_record):
        raise RuntimeError('secret-body-must-not-be-logged')

    ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=broken))
    ledger.started(ModelCallStartedParams('one', 'fake', 'm', 4))
    assert ledger.finished(ModelCallFinishParams('one', output_tokens=2)).status == 'finished'
    assert 'record sink failed (RuntimeError)' in caplog.text
    assert 'secret-body-must-not-be-logged' not in caplog.text


@pytest.mark.parametrize('shutdown', [False, True])
def test_sink_is_outside_all_ledger_locks_and_can_reenter(shutdown):
    observed = threading.Event()
    threads = []
    calls = []

    def sink(record):
        # 另一个线程能读账本才真正证明锁已释放，RLock 同线程重入不足以证明。
        worker = threading.Thread(target=lambda: (ledger.records(), observed.set()), daemon=True)
        threads.append(worker)
        worker.start()
        calls.append((record.call_id, observed.wait(2)))
        ledger.failed(ModelCallFailureParams(record.call_id, 'reentrant-late'))

    ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=sink))
    ledger.started(ModelCallStartedParams('one', 'fake', 'm', 4))
    if shutdown:
        close_model_call_admission(ModelCallAdmissionClosure('Stopped', 'HOST_STOPPED'))
    else:
        ledger.finished(ModelCallFinishParams('one'))
    for worker in threads:
        worker.join(2)
        assert not worker.is_alive()
    assert calls == [('one', True)]


def test_terminal_race_delivers_once():
    barrier = threading.Barrier(3)
    seen = []
    ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=seen.append))
    ledger.started(ModelCallStartedParams('one', 'fake', 'm', 4))

    def finish():
        barrier.wait()
        ledger.finished(ModelCallFinishParams('one'))

    def fail():
        barrier.wait()
        ledger.failed(ModelCallFailureParams('one', 'failure'))

    workers = [threading.Thread(target=finish), threading.Thread(target=fail)]
    for worker in workers:
        worker.start()
    barrier.wait()
    for worker in workers:
        worker.join(2)
        assert not worker.is_alive()
    assert len(seen) == 1
    assert seen[0].status == ledger.records()[0].status

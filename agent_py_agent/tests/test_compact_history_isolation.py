"""Ordinary local history through the actual run pack, Compact and old artifact reader."""
from __future__ import annotations

import errno
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import tool_output_paths
from agent_py_agent.agent.local_storage.segment_store import SegmentStore
from agent_py_agent.agent.memory_archive.artifact import reader
from agent_py_agent.agent.memory_archive.compact import (
    MemoryCompactPlanOptions,
    build_memory_compact_plan,
)
from agent_py_agent.agent.memory_archive.compact_apply import (
    IncompleteCompactSources,
    _apply_paths,
    compact_apply_plan_id,
    restore_refs_payload,
)
from agent_py_agent.agent.user_space import run_dir_pack
from agent_py_agent.cli import memory_compact_commands
from agent_py_agent.tests.test_fr_export_resumed_run import _write_output
from agent_py_agent.tests.test_fr_monitor_run_pack import _maintain, _run, _toy_env


@pytest.fixture
def two_archives(tmp_path, monkeypatch):
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, 'local')
    wiring.finish(ctx)
    return env, _publish(env, 2)


def _publish(env, size):
    samples = []
    for number in range(size):
        task, root = _run(env, 731 + number)
        # Use the real sidecar size boundary, keeping the ordinary pack below its own budget.
        body = f'ordinary synthetic historical body {number}\n' + 'x' * (512 * 1024)
        record = _write_output(root, task, task, 'report', body)
        path = Path(record['output_path'])
        assert path.is_file() and path.with_suffix('.blob').is_file()
        samples.append(SimpleNamespace(task=task, root=root, ref=record['scoped_call_id'], path=path, body=body))
    assert _maintain(env)['packed_runs'] == size
    assert all(not item.root.exists() for item in samples)
    return sorted(samples, key=lambda item: item.root)


def _compact(owner, sample):
    plan = build_memory_compact_plan(owner, MemoryCompactPlanOptions(run_id=sample.task, task_id=sample.task,
                                                                     request_id=sample.task))
    apply_id = 'ordinary-compact-review'
    paths = _apply_paths(owner, apply_id, plan)
    payload = {'apply_id': apply_id, 'plan_id': compact_apply_plan_id(plan)}
    return restore_refs_payload(payload, plan, paths, '2026-12-21T00:00:00Z')


def test_historical_compact_ignores_only_an_independently_resolved_peer_stat_fault(two_archives, monkeypatch, caplog):
    env, (peer, subject) = two_archives
    original = os.lstat
    cause = OSError(errno.EIO, 'ordinary one-time directory metadata read', str(peer.root))
    faults = []

    def one_eio(path, *args, **kwargs):
        if (path == peer.root or path == str(peer.root)) and not faults:
            faults.append(path)
            raise cause
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'lstat', one_eio)
        restored = _compact(env.root, subject)
    assert len(faults) == 1
    assert [row['scoped_call_id'] for row in restored['source_refs']['tool_outputs']] == [subject.ref]
    assert any('RUN_PACK_METADATA_READ_RECOVERED' in rec.getMessage() and 'errno=5' in rec.getMessage()
               for rec in caplog.records)


def test_historical_compact_reports_unverified_member_with_original_cause(two_archives, monkeypatch):
    env, (peer, subject) = two_archives
    key = subject.root.relative_to(env.root).as_posix() + '/' + run_dir_pack._TOOL_INDEX_MEMBER
    path = env.root / key
    cause = OSError(errno.EIO, 'ordinary archive member read', str(path))
    original = SegmentStore.read
    faults = []

    def read(store, member, revision):
        if member == key:
            faults.append(member)
            raise cause
        return original(store, member, revision)

    with monkeypatch.context() as patch:
        patch.setattr(SegmentStore, 'read', read)
        with pytest.raises(IncompleteCompactSources) as reported:
            _compact(env.root, subject)
    assert faults == [key]
    info = reported.value.source_error
    assert info['error_code'] == 'COMPACT_TOOL_INDEX_INCOMPLETE'
    assert info['path'] == key and info['errno'] == cause.errno
    assert info['reason'] == cause.strerror and info['effect_outcome'] == 'not_started'
    assert reported.value.__cause__.__cause__ is cause
    assert [row['scoped_call_id'] for row in _compact(env.root, peer)['source_refs']['tool_outputs']] == [peer.ref]


@pytest.mark.parametrize('extension', ['.json', '.blob'])
def test_registered_legacy_path_progresses_through_three_existing_windows(tmp_path, monkeypatch, extension):
    ctx, env, wiring = _toy_env(tmp_path, monkeypatch, 'local')
    wiring.finish(ctx)
    samples = _publish(env, 6)
    subject = samples[-1]
    root_index_code = run_dir_pack._Snapshot.tool_output_indexes.__code__
    root_paths = {entry.root for entry in samples}
    original = os.lstat
    virtual = 0.0
    inspected = []

    def _called_from_root_index() -> bool:
        frame = sys._getframe(1)
        for _ in range(5):
            if frame is None:
                return False
            if frame.f_code is root_index_code:
                return True
            frame = frame.f_back
        return False

    def metered(path, *args, **kwargs):
        nonlocal virtual
        # Same original scan metadata access, deterministic duration without changing the budget.
        candidate = Path(path) if isinstance(path, (str, os.PathLike)) else None
        if candidate in root_paths and _called_from_root_index():
            virtual += 0.170
            inspected.append(candidate)
        return original(path, *args, **kwargs)

    request = reader.ReadToolOutputArtifactRequest(env.root, str(subject.path.with_suffix(extension)),
                                                    run_id=subject.task, request_id=subject.task,
                                                    task_id=subject.task, scope_mode='current_run', max_chars=0)
    with monkeypatch.context() as patch:
        clock = SimpleNamespace(monotonic=lambda: virtual)
        patch.setattr(tool_output_paths, 'time', clock)
        patch.setattr(reader, 'time', clock)
        patch.setattr(os, 'lstat', metered)
        windows = []
        slices = []
        for _ in range(3):
            inspected.clear()
            slices.append(reader.read_tool_output_artifact(request))
            windows.append(tuple(inspected))
    assert all(item.get('index_state') == 'lookup_incomplete' and item['retry_after_ms'] is not None
               for item in slices[:2]), slices
    assert [part[0] for part in windows] == [samples[i].root for i in (0, 2, 4)], windows
    assert {path for window in windows for path in window} == root_paths
    assert slices[-1]['ok'] and slices[-1]['content'] == subject.body and slices[-1]['content_hash_verified']


def test_manual_compact_returns_incomplete_json_without_publishing_partial_refs(two_archives, monkeypatch, capsys):
    env, (_, subject) = two_archives
    key = subject.root.relative_to(env.root).as_posix() + '/' + run_dir_pack._TOOL_INDEX_MEMBER
    cause = OSError(errno.EIO, 'ordinary manual archive member read', str(env.root / key))
    original = SegmentStore.read

    def read(store, member, revision):
        if member == key:
            raise cause
        return original(store, member, revision)

    agent = SimpleNamespace(root=env.root, home_paths=env.home)
    monkeypatch.setattr(memory_compact_commands, 'make_agent', lambda args: agent)
    options = SimpleNamespace(apply=True, json=True, layer='all', date='', since='', until='', session_id='',
                              request_id=subject.task, run_id=subject.task, task_id=subject.task,
                              level=None, limit=0, main_context_bundle_ref='')
    capsys.readouterr()
    with monkeypatch.context() as patch:
        patch.setattr(SegmentStore, 'read', read)
        code = memory_compact_commands.cmd_memory_compact(options)
    result = json.loads(capsys.readouterr().out)
    assert code == 2 and result['ok'] is False and result['compact_status'] == 'blocked_incomplete_sources'
    assert result['content_preserved'] is True
    issue, = result['source_load_errors']
    assert issue['errno'] == cause.errno and issue['path'] == key and issue['reason'] == cause.strerror
    plan = build_memory_compact_plan(env.root, MemoryCompactPlanOptions(run_id=subject.task))
    paths = _apply_paths(env.root, 'ordinary-compact-review', plan)
    assert not tuple(paths['directory'].glob('*.restore_refs.json'))

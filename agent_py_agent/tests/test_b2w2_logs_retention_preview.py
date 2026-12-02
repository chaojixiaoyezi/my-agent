"""B2W2 logs：home retention 预览（apply=False）以内存续点走完有界扫描，报告完整计数且不写任何文件。"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.memory_store import retention_scan
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionReport
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.cli import home_runtime_commands

_OLD = 1_704_067_200.0  # 2024-01-01T00:00:00Z
_NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
_TMP_FILES = 4


# 类用途: 固定 CLI 取到的当前时刻，使预览与参照计划用同一 cutoff。
class _FixedNow(datetime):
    @classmethod
    def now(cls, tz=None):
        return _NOW


# 函数用途: 建一个会话保留 365 天的 owner：几份过期缓存临时文件 + 一个整理游标之后仍有消息的旧会话。
def _owner(tmp_path):
    home = ensure_my_agent_home(tmp_path / 'home')
    policy = json.loads(home.owner_retention_json.read_text(encoding='utf-8'))
    policy.update(conversation_days=365, trash_days=30)
    home.owner_retention_json.write_text(json.dumps(policy, sort_keys=True), encoding='utf-8')
    for index in range(_TMP_FILES):
        path = Path(home.owner_cache_dir) / f'expired-{index}.tmp'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{}\n', encoding='utf-8')
        os.utime(path, (1, 1))
    store = ConversationStore(Path(home.owner_home_dir) / 'conversations')
    thread = store.threads.get_or_create({
        'canonical_user_id': 'retention-user', 'channel': 'internal', 'channel_conversation_id': 'retention-chat',
        'channel_user_id': 'retention-user', 'now': _OLD})
    rows = [store.messages.append({'thread_id': thread.thread_id, 'role': role, 'content': content,
                                   'now': _OLD + number, 'metadata': {}})
            for number, (role, content) in enumerate((('user', '旧会话里提过的偏好'), ('assistant', '好的')))]
    for name in ('channel_bindings.json', 'user_latest_threads.json'):
        index = store.storage.root / name
        bound = json.loads(index.read_text(encoding='utf-8'))
        index.write_text(json.dumps({key: value for key, value in bound.items() if value != thread.thread_id}),
                         encoding='utf-8')
    state = Path(home.owner_memory_curator_state_json)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({'per_thread_cursors': {thread.thread_id: rows[0].message_id}}), encoding='utf-8')
    return home


# 函数用途: 记录 home 下每个文件的字节与修改时间，用于证明预览不写。
def _snapshot(root):
    return {str(path.relative_to(root)): (path.read_bytes(), path.stat().st_mtime_ns)
            for path in sorted(Path(root).rglob('*')) if path.is_file() and not path.is_symlink()}


# 函数用途: 以真实服务按同一预算、同一 now 逐片续扫，得到完整计划的参照动作身份与计数。
def _full_plan(home, config):
    service = MemoryRetentionService(home_paths=home, candidates=CandidateService(home.owner_memory_candidates_jsonl),
                                     config=config)
    cursor, actions, uncurated = None, set(), 0
    while True:
        report = service.plan(now=_NOW, scan_cursor=cursor)
        actions.update(action.action_id for action in report.actions)
        uncurated += report.uncurated_threads
        if not report.scan_partial:
            return actions, uncurated
        cursor = report.scan_cursor


def test_preview_finishes_the_bounded_scan_with_a_one_entry_slice_and_writes_nothing(tmp_path, monkeypatch, capsys):
    home = _owner(tmp_path)
    # 确定性的一条一片预算（按条数而非时间切片）。
    config = SimpleNamespace(memory_curator_enabled=True, memory_curator_model_profile='aux-profile',
                             retention_scan_slice_entries=1, retention_scan_slice_ms=600_000)
    monkeypatch.setattr(home_runtime_commands, 'make_agent', lambda _args: SimpleNamespace(home_paths=home, config=config))
    monkeypatch.setattr(home_runtime_commands, 'datetime', _FixedNow)
    before = _snapshot(home.root)

    assert home_runtime_commands.cmd_home_retention(SimpleNamespace(apply=False, json=True)) == 0

    retention = json.loads(capsys.readouterr().out)['retention']
    assert _snapshot(home.root) == before
    expected_actions, expected_uncurated = _full_plan(home, config)
    assert len(expected_actions) >= _TMP_FILES and expected_uncurated == 1
    # 旧代码：预览只跑首片（一条），其余动作与未整理会话数都缺，uncurated_threads 键被省略。
    assert retention['scan_partial'] is False
    assert {row['action_id'] for row in retention['actions']} == expected_actions
    assert retention['uncurated_threads'] == expected_uncurated
    assert not retention['applied'] and retention['errors'] == []


def test_preview_stops_honestly_partial_when_a_continuation_makes_no_progress(tmp_path, monkeypatch, capsys):
    home = _owner(tmp_path)
    config = SimpleNamespace(memory_curator_enabled=True, memory_curator_model_profile='aux-profile',
                             retention_scan_slice_entries=128, retention_scan_slice_ms=1)
    monkeypatch.setattr(home_runtime_commands, 'make_agent', lambda _args: SimpleNamespace(home_paths=home, config=config))
    real_admit, real_plan, calls = retention_scan._admit_pin_projection, MemoryRetentionService.plan, []

    # 函数用途: 引用钉投影准入本身就耗尽 1 ms 分片：每片都不记条、游标不动（复现无进展续扫）。
    def slow_admission(*args, **kwargs):
        time.sleep(0.01)
        return real_admit(*args, **kwargs)

    # 函数用途: 记录每次计划分片；第三片即说明预览在重跑无进展的分片。
    def counted(self, *args, **kwargs):
        calls.append(kwargs.get('scan_cursor'))
        if len(calls) > 2:
            raise AssertionError('preview re-ran a continuation that made no progress')
        return real_plan(self, *args, **kwargs)

    monkeypatch.setattr(retention_scan, '_admit_pin_projection', slow_admission)
    monkeypatch.setattr(MemoryRetentionService, 'plan', counted)
    before = _snapshot(home.root)

    # 68538fe：同游标、零记条的续扫被当作时间空转无限重试，预览永不返回。
    assert home_runtime_commands.cmd_home_retention(SimpleNamespace(apply=False, json=True)) == 0

    retention = json.loads(capsys.readouterr().out)['retention']
    assert len(calls) == 2 and calls[1] is not None
    assert retention['scan_partial'] is True and retention['errors'] == []
    assert _snapshot(home.root) == before


def test_text_report_says_partial_for_an_honestly_partial_preview(capsys):
    payload = {'home': 'owner-home', 'retention': MemoryRetentionReport(
        applied=False, actions=(), scan_partial=True, scan_cursor={'phase': 'conversations'}).to_dict()}
    home_runtime_commands._print_home_retention(payload)
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == 'MY-AGENT HOME RETENTION'
    # 零计数在报告 JSON 中省略；文本报告按 0 显示并如实标 partial，不抛 KeyError。
    assert lines[2] == 'scan=partial uncurated_threads=0'

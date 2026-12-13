"""空闲owner的FTS冷发现：整轮无事后长退避，新库靠热提示即时带回，旧库由稀疏冷发现兜底。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore, fts_upgrade, maintenance
from agent_py_agent.agent.local_storage.search import FTS_ROWID_ALIGNED_KEY
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_maintenance import (
    owner_maintenance_due,
    run_owner_retention_if_due,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)

_T0 = 1_000_000.0


def _workspace_store(owner_home, name):
    return owner_home / 'workspace' / 'runtime' / 'workspaces' / name / 'local_store' / 'local.db'


def _owners(root, size):
    """local/main加Feishu用户，均走正式布局；每人一个已对齐的工作区LocalStore。

    留存维护按原策略关闭，只量FTS投影这条每owner到期路径（同r8夹具）；FTS升级不受该开关影响。
    """
    base = ensure_my_agent_home(root)
    homes = [base]
    for number in range(1, size):
        owner = resolve_owner_home(root, OwnerIdentity.provider_user('feishu', f'idle-{number:03}'))
        homes.append(home_paths_with_owner(base, owner))
    policy = json.loads(base.owner_retention_json.read_text())
    policy['maintenance_enabled'] = False
    for home in homes:
        path = _workspace_store(home.owner_home_dir, 'scope')
        path.parent.mkdir(parents=True)
        home.owner_retention_json.write_text(json.dumps(policy))
        LocalStore(path).upsert_record(source_type='memory', source_id='1', title='t', content='synthetic')
    return homes


def _drain_hints(home):
    while fts_upgrade._take_active_store(home.owner_home_dir, ()) is not None:
        pass


class _WriteCounter:
    """只计原子改名、fsync和可写SQLite打开；不遍历线程或帧。"""

    def __init__(self, monkeypatch):
        self.counts = {'rename': 0, 'fsync': 0, 'sqlite_write_open': 0}
        replace, rename, fsync, connect = os.replace, os.rename, os.fsync, sqlite3.connect

        def counted(name, original):
            def call(*args, **kwargs):
                self.counts[name] += 1
                return original(*args, **kwargs)
            return call

        def connect_counted(database, *args, **kwargs):
            if 'mode=ro' not in os.fspath(database):
                self.counts['sqlite_write_open'] += 1
            return connect(database, *args, **kwargs)

        monkeypatch.setattr(os, 'replace', counted('rename', replace))
        monkeypatch.setattr(os, 'rename', counted('rename', rename))
        monkeypatch.setattr(os, 'fsync', counted('fsync', fsync))
        monkeypatch.setattr(sqlite3, 'connect', connect_counted)


def _idle_minutes_writes(root, size, *, minutes=3):
    homes = _owners(root, size)
    for home in homes:
        _drain_hints(home)
    # 预热：首轮冷发现可因25ms发现期限跨拍；有界几拍内全部收口后才算空闲。
    warmup = 0
    while warmup < 5 and (warmup == 0 or any(
            owner_maintenance_due(home.owner_home_dir, now=_T0 + 61 * warmup) for home in homes)):
        for home in homes:
            run_owner_retention_if_due(home, now=_T0 + 61 * warmup)
        warmup += 1
    with pytest.MonkeyPatch.context() as patch:
        counter = _WriteCounter(patch)
        for minute in range(warmup, warmup + minutes):
            for home in homes:
                run_owner_retention_if_due(home, now=_T0 + 61 * minute)
        return {'warmup_minutes': warmup, **counter.counts}


def test_idle_owner_maintenance_writes_do_not_scale_with_owner_count(tmp_path):
    small = _idle_minutes_writes(tmp_path / 'small', 20)
    large = _idle_minutes_writes(tmp_path / 'large', 200)
    print(f'idle writes over 3 minutes: 20 owners {small} -> 200 owners {large}')
    for key in ('rename', 'fsync', 'sqlite_write_open'):
        # 固定余量吸收与人数无关的少量写；按人数增长即失败。
        assert large[key] <= small[key] + 8, (key, small, large)


@pytest.fixture
def fts_slice_clock(monkeypatch):
    """同r8夹具：片内单调钟冻结，只控资格/内容片，不改SQLite、行/字节/step预算。"""
    clock = SimpleNamespace(now=time.monotonic())
    proxy = SimpleNamespace(**vars(time))
    proxy.monotonic = lambda: clock.now
    monkeypatch.setattr(fts_upgrade, 'time', proxy)
    monkeypatch.setattr(maintenance, 'time', proxy)
    return clock


@pytest.mark.usefixtures('fts_slice_clock')
def test_new_store_needing_upgrade_is_picked_up_promptly_by_hot_hint(tmp_path):
    (home,) = _owners(tmp_path, 1)
    _drain_hints(home)
    run_owner_retention_if_due(home, now=_T0)
    assert not owner_maintenance_due(home.owner_home_dir, now=_T0 + 61)
    path = _legacy_store(home, 'fresh')
    _drain_hints(home)
    # 业务打开一个待升级库即留下进程内热提示；空闲退避不能推迟它。
    LocalStore(path)
    assert owner_maintenance_due(home.owner_home_dir, now=_T0 + 61)
    for minute in range(1, 6):
        run_owner_retention_if_due(home, now=_T0 + 61 * minute)
        if _aligned(path):
            break
    assert _aligned(path)


@pytest.mark.usefixtures('fts_slice_clock')
def test_legacy_store_without_hint_is_upgraded_by_rare_cold_pass(tmp_path):
    (home,) = _owners(tmp_path, 1)
    _drain_hints(home)
    run_owner_retention_if_due(home, now=_T0)
    path = _legacy_store(home, 'legacy')
    _drain_hints(home)
    idle_until = _T0 + fts_upgrade.FTS_UPGRADE_IDLE_DISCOVERY_SECONDS
    assert not owner_maintenance_due(home.owner_home_dir, now=_T0 + 61)
    assert not owner_maintenance_due(home.owner_home_dir, now=idle_until - 1)
    assert owner_maintenance_due(home.owner_home_dir, now=idle_until)
    for minute in range(10):
        run_owner_retention_if_due(home, now=idle_until + 61 * minute)
        if _aligned(path):
            break
    assert _aligned(path)


def _legacy_store(home, name):
    path = _workspace_store(home.owner_home_dir, name)
    path.parent.mkdir(parents=True)
    store = LocalStore(path)
    for number in range(4):
        store.upsert_record(source_type='memory', source_id=str(number), title=str(number),
                            content=f'legacy searchable needle{number}')
    with store._connection() as conn:
        conn.execute('UPDATE records SET rowid=rowid+100')
        conn.execute('DELETE FROM metadata WHERE key IN (?, ?)',
                     (FTS_ROWID_ALIGNED_KEY, 'records_fts_rebuild_pending'))
        conn.commit()
    return path


def _aligned(path):
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        row = conn.execute('SELECT value FROM metadata WHERE key=?', (FTS_ROWID_ALIGNED_KEY,)).fetchone()
    finally:
        conn.close()
    return row is not None and row[0] == 'true'


def _settled(tmp_path):
    (home,) = _owners(tmp_path, 1)
    _drain_hints(home)
    run_owner_retention_if_due(home, now=_T0)
    assert not owner_maintenance_due(home.owner_home_dir, now=_T0 + 61)
    return home


@pytest.mark.usefixtures('fts_slice_clock')
def test_noop_hints_in_backoff_rewrite_nothing_and_keep_minute_throttle(tmp_path):
    home = _settled(tmp_path)
    state = home.owner_data_dir / 'maintenance.json'
    before = state.read_bytes()
    # 退避中新建空库（无对齐标记、无索引行）：无需升级，状态文件逐字节不变。
    fresh = _workspace_store(home.owner_home_dir, 'fresh')
    fresh.parent.mkdir(parents=True)
    LocalStore(fresh)
    run_owner_retention_if_due(home, now=_T0 + 90)
    assert state.read_bytes() == before
    # 过期提示（库已对齐）：唤醒一次无事可做，续点与退避原样保留，不重写；冷却一个常规间隔才再被提示唤醒。
    aligned = _workspace_store(home.owner_home_dir, 'scope')
    fts_upgrade.note_active_store(aligned)
    assert owner_maintenance_due(home.owner_home_dir, now=_T0 + 120)
    run_owner_retention_if_due(home, now=_T0 + 120)
    assert state.read_bytes() == before
    fts_upgrade.note_active_store(aligned)
    assert not owner_maintenance_due(home.owner_home_dir, now=_T0 + 150)
    assert owner_maintenance_due(home.owner_home_dir, now=_T0 + 181)


def test_fresh_empty_store_leaves_no_upgrade_hint(tmp_path):
    (home,) = _owners(tmp_path, 1)
    _drain_hints(home)
    path = _workspace_store(home.owner_home_dir, 'fresh')
    path.parent.mkdir(parents=True)
    LocalStore(path)
    assert fts_upgrade._take_active_store(home.owner_home_dir, ()) is None


@pytest.mark.usefixtures('fts_slice_clock')
def test_unchanged_projection_still_drops_lagging_storage_snapshot(tmp_path):
    from agent_py_agent.agent.user_space.owner_maintenance import _write_local_fts_projection

    home = _settled(tmp_path)
    path = home.owner_data_dir / 'maintenance.json'
    previous = json.loads(path.read_text())
    previous['storage_maintenance'] = {'schema_generation': previous['schema_generation'],
                                       'maintenance_epoch': previous['maintenance_epoch'] - 1}
    path.write_text(json.dumps(previous))
    _write_local_fts_projection(path, previous, previous['local_store_fts_upgrade'])
    assert 'storage_maintenance' not in json.loads(path.read_text())


def test_vacuum_conversion_hints_fts_upgrade(tmp_path):
    (home,) = _owners(tmp_path, 1)
    path = _workspace_store(home.owner_home_dir, 'vacuumed')
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE ballast(body BLOB)')
    store = LocalStore(path)
    store.upsert_record(source_type='memory', source_id='one', title='one', content='one body')
    with store._connection() as conn:
        conn.executemany('INSERT INTO ballast VALUES(?)', [(b'x' * 4000,)] * 100)
        conn.execute('DELETE FROM ballast')
        conn.commit()
    _drain_hints(home)
    assert store.incremental_vacuum_step(max_pages=1, allow_convert=True)['mode'] == 'converted'
    assert fts_upgrade._take_active_store(home.owner_home_dir, ()) == path.relative_to(home.owner_home_dir).as_posix()


@pytest.mark.usefixtures('fts_slice_clock')
def test_restart_and_clock_rollback_reanchor_idle_backoff(tmp_path, monkeypatch):
    home = _settled(tmp_path)
    # 墙钟回拨到退避开始之前：不能等到回拨前算出的期限。
    assert owner_maintenance_due(home.owner_home_dir, now=_T0 - 2 * fts_upgrade.FTS_UPGRADE_IDLE_DISCOVERY_SECONDS)
    # 进程重启（提示代次换新）：重启前的提示已丢，退避中的owner补一轮冷发现，收口后再退避。
    monkeypatch.setattr(fts_upgrade, '_HINTS_TOKEN', 'restarted', raising=False)
    assert owner_maintenance_due(home.owner_home_dir, now=_T0 + 61)
    for minute in range(1, 6):
        run_owner_retention_if_due(home, now=_T0 + 61 * minute)
        if not owner_maintenance_due(home.owner_home_dir, now=_T0 + 61 * minute + 61):
            break
    assert not owner_maintenance_due(home.owner_home_dir, now=_T0 + 61 * minute + 61)


@pytest.mark.usefixtures('fts_slice_clock')
def test_evicted_hint_reanchors_idle_backoff(tmp_path, monkeypatch):
    from collections import OrderedDict
    from threading import Lock

    home = _settled(tmp_path)
    monkeypatch.setattr(fts_upgrade, '_HOT_HINTS', (os.getpid(), Lock(), OrderedDict()))
    # 超过64个owner的待升级提示挤掉了最早的一个：退避中的owner不能干等6小时。
    for number in range(fts_upgrade._FTS_HINT_OWNER_MAX_COUNT + 1):
        fts_upgrade.note_active_store(tmp_path / 'other' / str(number) / 'data' / 'local_store' / 'local.db')
    assert owner_maintenance_due(home.owner_home_dir, now=_T0 + 61)


def test_c5_mid_cycle_cursor_does_not_back_off_after_partial_cycle(tmp_path):
    (home,) = _owners(tmp_path, 1)
    _drain_hints(home)

    def last_page(*args, **kwargs):
        return [], {}, True
    # c5写的半轮续点没有cycle_found：前半轮可能已见到忙碌/延后的库，收口不能直接退避6小时。
    legacy = {'local_store_fts_upgrade': {'next_at': _T0, 'cursor': {
        'fixed': len(fts_upgrade._FIXED), 'directory': {'after': 'w'}, 'discover_next': True}}}
    report = fts_upgrade.advance_upgrade(home.owner_home_dir, legacy, _T0, directory_page=last_page)
    assert report['next_at'] <= _T0 + fts_upgrade.FTS_UPGRADE_INTERVAL_SECONDS, report


def test_drained_hints_leave_no_empty_owner_entry(tmp_path):
    (home,) = _owners(tmp_path, 1)
    _drain_hints(home)
    path = _workspace_store(home.owner_home_dir, 'scope')
    fts_upgrade.note_active_store(path)
    assert fts_upgrade._take_active_store(home.owner_home_dir, ()) == path.relative_to(home.owner_home_dir).as_posix()
    assert os.path.realpath(home.owner_home_dir) not in fts_upgrade._HOT_HINTS[2]


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'home-unused'))

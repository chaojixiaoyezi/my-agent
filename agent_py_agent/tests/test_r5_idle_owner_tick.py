"""空闲owner维护拍：首轮发现后只看索引头部、进程提示和每拍一页兜底；读写不随owner数增长，到期与提示仍按时。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage import LocalStore, fts_upgrade
from agent_py_agent.agent.local_storage.search import FTS_ROWID_ALIGNED_KEY
from agent_py_agent.agent.scheduler import history_index, timer_service
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.cli import gateway_loops

START = 1_800_000_000.0
CONFIG = SimpleNamespace(
    owner_maintenance_scan_interval_seconds=60,
    storage_migration_cpu_budget_percent=0,
    owner_agent_pool_max_agents=512,
)
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _store(owner_home, name):
    return owner_home / 'workspace' / 'runtime' / 'workspaces' / name / 'local_store' / 'local.db'


def _owners(root, size):
    """local/main加Feishu用户；正式布局，各带工作区LocalStore；留存按原策略关闭，只量维护拍本身（同r8夹具）。"""
    base = ensure_my_agent_home(root)
    homes = [base]
    for number in range(1, size):
        identity = OwnerIdentity.provider_user('feishu', f'tick-{number:03}')
        homes.append(home_paths_with_owner(base, ensure_owner_home(base.root, identity)))
    policy = json.loads(base.owner_retention_json.read_text())
    policy['maintenance_enabled'] = False
    for home in homes:
        path = _store(home.owner_home_dir, 'scope')
        path.parent.mkdir(parents=True)
        home.owner_retention_json.write_text(json.dumps(policy))
        LocalStore(path).upsert_record(source_type='memory', source_id='1', title='t', content='synthetic')
        while fts_upgrade._take_active_store(home.owner_home_dir, ()) is not None:
            pass
    getattr(history_index, 'take_history_changes', list)()  # 旧版无此提示时同一夹具也能跑红线对照。
    return base, homes


class _Counter:
    """只在调用线程内计数；不遍历其它线程。能力集合同步登记包装，产品的dir_fd探测不变。"""

    def __init__(self, patch):
        self.counts = dict.fromkeys(('read', 'write', 'sqlite_rw', 'sqlite_ro'), 0)
        wrapped = {}

        def wrap(name, category):
            original = getattr(os, name)

            def call(*args, **kwargs):
                self.counts[category] += 1
                return original(*args, **kwargs)
            wrapped[original] = call
            patch.setattr(os, name, call)

        for name in ('stat', 'lstat', 'scandir', 'listdir'):
            wrap(name, 'read')
        for name in ('replace', 'rename', 'fsync', 'unlink'):
            wrap(name, 'write')
        original_open = os.open

        def open_counted(path, flags, *args, **kwargs):
            self.counts['write' if flags & _WRITE_FLAGS else 'read'] += 1
            return original_open(path, flags, *args, **kwargs)
        wrapped[original_open] = open_counted
        patch.setattr(os, 'open', open_counted)
        connect = sqlite3.connect

        def connect_counted(database, *args, **kwargs):
            self.counts['sqlite_ro' if 'mode=ro' in os.fspath(database) else 'sqlite_rw'] += 1
            return connect(database, *args, **kwargs)
        patch.setattr(sqlite3, 'connect', connect_counted)
        for capability in ('supports_dir_fd', 'supports_fd', 'supports_follow_symlinks', 'supports_effective_ids'):
            current = getattr(os, capability)
            patch.setattr(os, capability, current | {call for original, call in wrapped.items() if original in current})

    def take(self):
        taken = dict(self.counts)
        for key in self.counts:
            self.counts[key] = 0
        return taken


class _Gateway:
    """真实维护控制器加真实活动索引提示；等待层由测试驱动，墙钟可控。"""

    def __init__(self, base, patch):
        # 只控墙钟；单调钟保持真实，拍内FTS共享预算与片期限才和fts_upgrade同一时基。
        self.wall = START
        clock = SimpleNamespace(**vars(time))
        clock.time = lambda: self.wall
        patch.setattr(gateway_loops, 'time', clock)
        patch.setattr(timer_service, 'time', clock)
        context = SimpleNamespace(agent=SimpleNamespace(config=CONFIG, home_paths=base))
        self.controller = gateway_loops._GatewayOwnerMaintenanceController(context)
        self.controller._startup_started_at = time.monotonic() - gateway_loops.STARTUP_GRACE_WINDOW_SECONDS - 1
        self.hints = gateway_loops._OwnerWakeHints(context)
        self.hints.bind_controller('maintenance', self.controller)
        self.patch = patch
        self.wall += gateway_loops.STARTUP_GRACE_WINDOW_SECONDS + 1

    def tick(self):
        summaries = []
        with self.patch.context() as drive:
            drive.setattr(gateway_loops, '_run_loop_with_backoff', lambda _stop, tick, _site: summaries.append(tick()))
            self.controller.run(threading.Event())
        summary, = summaries
        assert summary['failed'] == 0
        return summary

    def close(self):
        self.hints.close()


def _idle_tick_costs(root, size, *, measured=3):
    base, homes = _owners(root, size)
    with pytest.MonkeyPatch.context() as patch:
        gateway = _Gateway(base, patch)
        try:
            gateway.tick()
            warmup = 1
            # 首轮完整发现与各owner的首轮FTS冷发现可跨拍；有界几拍内收口后才算空闲。
            with pytest.MonkeyPatch.context() as counting:
                counter = _Counter(counting)
                while warmup < 8:
                    gateway.wall += 61
                    gateway.tick()
                    warmup += 1
                    if counter.take()['write'] == 0:
                        break
                ticks = []
                for _ in range(measured):
                    gateway.wall += 61
                    gateway.tick()
                    ticks.append(counter.take())
        finally:
            gateway.close()
    return {'warmup_ticks': warmup, **{key: max(tick[key] for tick in ticks) for key in ticks[0]}}


def test_idle_owner_tick_reads_and_writes_do_not_scale_with_owner_count(tmp_path):
    small = _idle_tick_costs(tmp_path / 'small', 20)
    large = _idle_tick_costs(tmp_path / 'large', 200)
    print(f'idle per-tick (1 tick = 61 s) max over 3 ticks: 20 owners {small} -> 200 owners {large}')
    # 每拍至多一页兜底发现（4个owner），与owner数无关；固定余量吸收页内owner差异，按人数增长即失败。
    for key, slack in (('read', 64), ('write', 4), ('sqlite_rw', 4), ('sqlite_ro', 8)):
        assert large[key] <= small[key] + slack, (key, small, large)


def _legacy_store(owner_home, name):
    path = _store(owner_home, name)
    path.parent.mkdir(parents=True)
    store = LocalStore(path)
    for number in range(4):
        store.upsert_record(source_type='memory', source_id=str(number), title=str(number),
                            content=f'legacy tick needle{number}')
    with store._connection() as conn:
        conn.execute('UPDATE records SET rowid=rowid+100')
        conn.execute('DELETE FROM metadata WHERE key IN (?, ?)', (FTS_ROWID_ALIGNED_KEY, 'records_fts_rebuild_pending'))
        conn.commit()
    return path


def _aligned(path):
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        row = conn.execute('SELECT value FROM metadata WHERE key=?', (FTS_ROWID_ALIGNED_KEY,)).fetchone()
    finally:
        conn.close()
    return row is not None and row[0] == 'true'


def _epoch(home):
    return json.loads((home.owner_data_dir / 'maintenance.json').read_text())['maintenance_epoch']


@pytest.fixture
def idle_gateway(tmp_path):
    base, homes = _owners(tmp_path / 'home', 20)
    with pytest.MonkeyPatch.context() as patch:
        gateway = _Gateway(base, patch)
        try:
            for _ in range(4):
                gateway.tick()
                gateway.wall += 61
            yield gateway, homes
        finally:
            gateway.close()


def test_due_owners_from_index_head_are_maintained_on_time_without_full_scan(idle_gateway, monkeypatch):
    gateway, homes = idle_gateway
    scoped = homes[1:]
    before = {home.owner_id: _epoch(home) for home in scoped}
    pages = []
    original = gateway_loops.discover_owner_home_page

    def counted(*args, **kwargs):
        page = original(*args, **kwargs)
        pages.append(len(page.targets))
        return page
    monkeypatch.setattr(gateway_loops, 'discover_owner_home_page', counted)
    # 空闲冷发现退避到期：19个owner同时到期，一拍内经索引头部全部维护，磁盘发现只翻一页兜底。
    gateway.wall = START + fts_upgrade.FTS_UPGRADE_IDLE_DISCOVERY_SECONDS + gateway_loops.STARTUP_GRACE_WINDOW_SECONDS + 600
    gateway.tick()
    assert len(pages) <= 1
    assert all(_epoch(home) > before[home.owner_id] for home in scoped)


def test_hot_hint_owner_is_maintained_at_next_tick(idle_gateway, monkeypatch):
    from agent_py_agent.agent.local_storage import maintenance

    # 同r8夹具：冻结片内单调钟，主机负载不能让每个25ms片都到期。
    frozen = SimpleNamespace(**vars(time))
    frozen_at = time.monotonic()
    frozen.monotonic = lambda: frozen_at
    monkeypatch.setattr(fts_upgrade, 'time', frozen)
    monkeypatch.setattr(maintenance, 'time', frozen)
    gateway, homes = idle_gateway
    target = homes[7]
    path = _legacy_store(target.owner_home_dir, 'fresh')
    LocalStore(path)
    for _ in range(4):
        gateway.wall += 61
        gateway.tick()
        if _aligned(path):
            break
    assert _aligned(path)


def test_history_change_hint_registers_owner_for_next_tick(idle_gateway):
    gateway, homes = idle_gateway
    target = homes[5]
    identity = OwnerIdentity.provider_user('feishu', 'tick-005')
    history_index.note_history_change(target.owner_scheduler_history_jsonl)
    gateway.controller._note_due_owners(gateway.hints, gateway.wall)
    assert (identity.provider, identity.owner_kind, identity.owner_id) in gateway.controller._priority
    assert history_index.take_history_changes() == []


def test_asset_refresh_skips_unchanged_history_and_runs_after_new_history(tmp_path):
    from agent_py_agent.agent.assets.usage_store import _stored_state, refresh_owner_usage_if_due
    from agent_py_agent.tests.test_asset_usage_store import BASE, EXIT0, _job, _repository, _round
    from agent_py_agent.tests.test_asset_usage_store import _owners as _usage_owners

    home = _usage_owners(tmp_path)['feishu']
    repo = _repository(home)
    job_id = _job(repo)
    _round(repo, home, job_id, BASE, EXIT0)
    assert refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 600)['executed'] is True
    assert _stored_state(home.owner_home_dir, 'refresh')['source']
    # 间隔过了但调度历史没变：只读戳与历史文件元数据，零写入。
    with pytest.MonkeyPatch.context() as patch:
        counter = _Counter(patch)
        assert refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 2400) == {
            'executed': False, 'reason': 'unchanged'}
        assert counter.take()['sqlite_rw'] == 0
    _round(repo, home, job_id, BASE + 1200, EXIT0)
    # 间隔内有新历史：报changed，网关据此下拍再来；间隔一到照常刷新。
    assert refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 700) == {
        'executed': False, 'reason': 'not_due', 'changed': True}
    assert refresh_owner_usage_if_due(home, interval_seconds=900, now=BASE + 2400)['executed'] is True

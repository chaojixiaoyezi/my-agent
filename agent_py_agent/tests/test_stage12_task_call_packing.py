"""新旧两代任务和轮次在普通 TUI 与飞书隔离 owner 中走实际读写入口。"""

import base64
import fcntl
import hashlib
import json
import os
import sqlite3
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.observability import task_call_retention as pack
from agent_py_agent.agent.observability import task_rounds
from agent_py_agent.agent.observability.task_call_inspector import (
    TaskCallInspector,
    TaskCallRecord,
    compact_legacy_task_calls_slice,
    unpack_segments_to_legacy,
)
from agent_py_agent.agent.observability.telemetry_ledger import _encode

N = 512
START = 1_800_000_000.0
WEEK = 7 * 86400
OWNERS = ('local/main', 'providers/feishu/users/ou_packing')


def sweep(home, *, now, unlink_grace_seconds=WEEK, max_entries=128, max_ms=75):
    counts = dict(packed=0, unlinked=0, skipped=0)
    for _ in range(20000):
        receipt = compact_legacy_task_calls_slice(
            home, now=now, unlink_grace_seconds=unlink_grace_seconds, max_entries=max_entries, max_ms=max_ms
        )
        assert receipt['scanned'] <= max_entries
        for field in counts:
            counts[field] += receipt[field]
        if receipt['complete']:
            return counts
    pytest.fail('有界迁移未走完一遍目录和冷静期队列')


def old_task(directory, owner, task_id, index):
    generation = hashlib.sha256(task_id.encode()).hexdigest()
    body = dict(round_id=f'call-{index}', prompt_tokens=index + 1)
    raw_rounds = (
        _encode(task_rounds._frame(generation, 0, None)) + _encode(task_rounds._frame(generation, 1, body))
    ).encode()
    path = directory / (task_id + '.rounds.jsonl')
    path.write_bytes(raw_rounds)
    info = path.stat()
    row = TaskCallRecord(
        task_id,
        owner_id=owner,
        started_at=index,
        status='succeeded',
        status_source='explicit_record',
        token_usage=dict(prompt_tokens=index + 1, completion_tokens=0, cached_tokens=0, total_tokens=index + 1),
    ).to_dict()
    row['_rounds'] = dict(
        count=1,
        generation=generation,
        stamp=[info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns],
    )
    raw = json.dumps(row, ensure_ascii=False, indent=2).encode() + b'\n'
    (directory / (task_id + '.json')).write_bytes(raw)
    return raw, raw_rounds, body


def without_physical_stamp(raw):
    row = json.loads(raw)
    ref = row.get('_rounds')
    if ref:
        for item in [ref, *ref.get('segments', [])]:
            item['stamp'] = item['stamp'][2]  # 字节数仍须相等。
    return row


@pytest.mark.parametrize('owner_id', OWNERS)
def test_dual_owner_scale_and_reversible_grace(tmp_path, owner_id):
    home = tmp_path / 'owners' / owner_id
    home.mkdir(parents=True)
    inspector = TaskCallInspector(home, owner_id=owner_id)
    for i in range(N):
        inspector.upsert_task_call(dict(task_id=f'new-{i}', started_at=i, title=f'公开-{i}'))
        inspector.append_round(
            f'new-{i}', dict(round_id=f'new-call-{i}', prompt_tokens=i + 1), include_rounds=False
        )
    telemetry = home / 'data/telemetry'
    directory = telemetry / 'task_calls'
    assert not list(directory.glob('*'))
    files = [p for p in telemetry.rglob('*') if p.is_file()]
    assert len(files) <= 4
    new_sources = {}
    for segment in (telemetry / 'task_calls_segments').glob('*.jsonl'):
        for line in segment.read_bytes().splitlines():
            frame = json.loads(line)
            raw = base64.b64decode(frame['raw'], validate=True)
            assert hashlib.sha256(raw).hexdigest() == frame['sha256']
            assert frame['original_relpath'].startswith('data/telemetry/task_calls/')
            name = frame['original_relpath'].split('/')[-1]
            new_sources[name] = raw
    assert len(new_sources) == 2 * N
    assert not (telemetry / 'task_calls.sqlite3').exists()
    with closing(sqlite3.connect(home / 'runtime.db')) as db:
        assert db.execute('PRAGMA auto_vacuum').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM telemetry_task_calls').fetchone()[0] == N
        assert db.execute('SELECT count(*) FROM telemetry_rounds').fetchone()[0] == N

    directory.mkdir(exist_ok=True)
    source = {f'old-{i}': old_task(directory, owner_id, f'old-{i}', i) for i in range(N)}
    damaged = directory / 'broken.json'
    damaged.write_bytes(b'{broken')
    first = sweep(home, now=START)
    assert first['packed'] == 2 * N and first['unlinked'] == 0 and first['skipped'] == 1
    for key, (raw, rounds, _) in source.items():
        assert (directory / (key + '.json')).read_bytes() == raw
        assert (directory / (key + '.rounds.jsonl')).read_bytes() == rounds
    assert sweep(home, now=START + WEEK - 1)['unlinked'] == 0
    with (directory / 'old-0.rounds.jsonl').open('rb') as locked:
        fcntl.flock(locked, fcntl.LOCK_EX | fcntl.LOCK_NB)
        second = sweep(home, now=START + WEEK)
        assert (directory / 'old-0.rounds.jsonl').is_file()
        assert second['unlinked'] == 2 * N - 1 and second['skipped'] >= 2
    assert sweep(home, now=START + WEEK, unlink_grace_seconds=0)['unlinked'] == 1
    assert list(directory.iterdir()) == [damaged]
    assert damaged.read_bytes() == b'{broken'
    for i in range(N):
        for prefix, round_id in [('old', f'call-{i}'), ('new', f'new-call-{i}')]:
            detail = inspector.get_task_call(f'{prefix}-{i}')
            assert detail['rounds'] == [dict(round_id=round_id, prompt_tokens=i + 1)]
            assert detail['token_usage']['total_tokens'] == i + 1
            assert detail['rounds_coverage']['status'] == 'complete'
    report = inspector.list_task_calls_report(status='succeeded', since=1, until=3, limit=2, cursor=1)
    assert [r['task_id'] for r in report['rows']] == ['old-2', 'old-3']
    assert report['coverage']['skipped_tasks'] == 1

    result = unpack_segments_to_legacy(home)
    assert result['complete'] and result['restored'] == 4 * N, result
    for key, (raw, rounds, _) in source.items():
        assert without_physical_stamp((directory / (key + '.json')).read_bytes()) == without_physical_stamp(raw)
        assert (directory / (key + '.rounds.jsonl')).read_bytes() == rounds
        assert (
            json.loads((directory / (key + '.json')).read_bytes())['_rounds']['stamp']
            == task_rounds._snapshot(home, key)[1]
        )
    for i in range(N):
        key = f'new-{i}'
        current = json.loads(new_sources[key + '.json'])
        current['_rounds']['stamp'] = task_rounds._snapshot(home, key)[1]
        assert (directory / (key + '.json')).read_bytes() == _encode(current).encode()
        assert (directory / (key + '.rounds.jsonl')).read_bytes() == new_sources[key + '.rounds.jsonl']
    again = unpack_segments_to_legacy(home)
    assert again['complete'] and again['restored'] == 0 and again['unchanged'] == 4 * N, again
    print(
        f'{owner_id}: new={N} files={len(files)} loose_new=0 legacy={2 * N} grace_kept={2 * N} '
        f'eligible_left=0 damaged_kept=1 roundtripped={2 * N} restored={4 * N} second_writes=0'
    )


@pytest.mark.parametrize('owner_id', OWNERS)
def test_replay_without_index_and_changed_legacy(tmp_path, owner_id):
    home = tmp_path / 'owners' / owner_id
    loose = home / 'data/telemetry/task_calls'
    loose.mkdir(parents=True)
    raw, rounds, body = old_task(loose, owner_id, 'first', 3)
    assert sweep(home, now=START)['packed'] == 2
    meta = loose / 'first.json'
    newer = json.loads(raw)
    newer['title'] = '并发旧版写入'
    meta.write_text(json.dumps(newer))
    actual = TaskCallInspector(home, owner_id=owner_id)
    assert actual.get_task_call('first')['title'] == newer['title']
    assert sweep(home, now=START + WEEK)['packed'] == 1
    assert meta.is_file()  # 新版本重新计算冷静期。
    assert sweep(home, now=START + WEEK, unlink_grace_seconds=0)['unlinked'] == 1
    actual.append_round('first', dict(round_id='subsequent'), include_rounds=False)
    assert [r['round_id'] for r in actual.get_task_call('first')['rounds']] == [body['round_id'], 'subsequent']

    import shutil

    saved = tmp_path / 'rollback'
    shutil.copytree(home / 'data/telemetry/task_calls_segments', saved / 'data/telemetry/task_calls_segments')
    result = unpack_segments_to_legacy(saved, since_ts=0)
    assert result['complete'] and result['restored'] == 2
    assert not (saved / 'data/telemetry/task_calls.sqlite3').exists()
    assert json.loads((saved / 'data/telemetry/task_calls/first.json').read_bytes())['title'] == newer['title']
    assert len((saved / 'data/telemetry/task_calls/first.rounds.jsonl').read_bytes().splitlines()) == 3
    replayed = TaskCallInspector(saved, owner_id=owner_id).get_task_call('first')
    assert replayed['title'] == newer['title']
    assert [row['round_id'] for row in replayed['rounds']] == [body['round_id'], 'subsequent']
    assert unpack_segments_to_legacy(saved, since_ts=START + 1e8)['restored'] == 0


def test_week_byte_rotation_and_concurrent_rounds(tmp_path):
    task = TaskCallInspector(
        tmp_path, owner_id='local/main', cold_segment_period='week', cold_segment_max_bytes=4096
    )
    task.upsert_task_call(dict(task_id='shared'))
    with ThreadPoolExecutor(4) as workers:
        list(
            workers.map(
                lambda i: task.append_round('shared', dict(round_id=str(i)), include_rounds=False), range(40)
            )
        )
    segments = list((tmp_path / 'data/telemetry/task_calls_segments').glob('*.jsonl'))
    assert len(segments) > 1
    assert all(p.name.startswith('week-') and p.stat().st_size <= 4096 for p in segments)
    assert {r['round_id'] for r in task.get_task_call('shared')['rounds']} == set(map(str, range(40)))
    rounds = []
    cursor = ''
    while True:
        page = task.get_task_call_page('shared', limit=7, cursor=cursor)
        rounds.extend(page['rows'])
        cursor = page['next_cursor']
        if not cursor:
            break
    assert rounds == task.get_task_call('shared')['rounds']


@pytest.mark.parametrize("owner_id", OWNERS)
def test_large_rounds_resume_and_corrupt_packed_chunk_preserves_original(tmp_path, owner_id):
    home = tmp_path / "owners" / owner_id
    legacy = home / "data/telemetry/task_calls"
    legacy.mkdir(parents=True)
    old_task(legacy, owner_id, "paged", 1)
    meta = legacy / "paged.json"
    row = json.loads(meta.read_bytes())
    gen = row["_rounds"]["generation"]
    path = legacy / "paged.rounds.jsonl"
    items = [dict(round_id=str(i), note="上下文" * 40) for i in range(768)]
    raw = b"".join(_encode(task_rounds._frame(gen, i, item)).encode() for i, item in enumerate([None, *items]))
    path.write_bytes(raw)
    row["_rounds"].update(count=len(items), stamp=task_rounds._snapshot(home, "paged")[1])
    meta.write_text(json.dumps(row, ensure_ascii=False, indent=3))
    partial = 0
    for _ in range(100):
        result = compact_legacy_task_calls_slice(home, max_entries=1, max_ms=75, now=START)
        assert result["scanned"] <= 1
        partial += result["partial"]
        if result["complete"]:
            break
    assert result["complete"] and partial > 1
    with pack._pack_db(home) as db:
        receipt = db.execute("SELECT sha256 FROM legacy WHERE name=?", (path.name,)).fetchone()
        assert receipt[0] == hashlib.sha256(raw).hexdigest()
        chunk = dict(
            db.execute("SELECT * FROM pieces WHERE name=? AND pos>0 ORDER BY pos LIMIT 1", (path.name,)).fetchone()
        )
    segment = legacy.parent / "task_calls_segments" / chunk["segment"]
    with segment.open("r+b") as f:
        f.seek(chunk["offset"])
        original = f.read(chunk["length"])
        f.seek(chunk["offset"])
        f.write(original.replace(chunk["sha256"].encode(), b"x" * 64, 1))
    result = sweep(home, now=START + WEEK, unlink_grace_seconds=0)
    assert result["skipped"] and path.read_bytes() == raw
    inspector = TaskCallInspector(home, owner_id=owner_id)
    assert inspector.get_task_call("paged")["rounds"] == items
    with segment.open("r+b") as f:
        f.seek(chunk["offset"])
        f.write(original)
    assert sweep(home, now=START + WEEK, unlink_grace_seconds=0)["unlinked"] == 1
    assert not path.exists()
    assert unpack_segments_to_legacy(home)["complete"]
    assert path.read_bytes() == raw
    restored = json.loads(meta.read_bytes())
    row["_rounds"]["stamp"] = restored["_rounds"]["stamp"]
    assert meta.read_bytes() == json.dumps(row, ensure_ascii=False, indent=3).encode()


@pytest.mark.parametrize("owner_id", OWNERS)
def test_indexed_page_failure_retry_and_safe_legacy_fallback(tmp_path, owner_id, monkeypatch):
    home = tmp_path / "owners" / owner_id
    home.mkdir(parents=True)
    ins = TaskCallInspector(home, owner_id=owner_id)
    for i in range(70):
        ins.upsert_task_call(dict(task_id=f"t{i}", started_at=i, status="succeeded", trigger_kind="monitor"))
    with monkeypatch.context() as patch:
        patch.setattr(ins, "_records", lambda *, diagnostics=None: pytest.fail("indexed page replayed every task"))
        page = ins.list_task_calls_report(
            status="succeeded", trigger_kind="monitor", since=10, until=60, cursor=40, limit=3
        )
        assert [r["task_id"] for r in page["rows"]] == ["t50", "t51", "t52"]
        assert page["coverage"]["status"] == "complete"
    ins.append_round("t0", dict(round_id="first"))
    with monkeypatch.context() as patch:

        def interrupted(*args):
            raise OSError("injected before SQLite commit")

        patch.setattr(pack, "_index_metadata", interrupted)
        with pytest.raises(OSError):
            ins.append_round("t0", dict(round_id="retry"), include_rounds=False)
    assert [r["round_id"] for r in ins.get_task_call("t0")["rounds"]] == ["first"]
    assert unpack_segments_to_legacy(home)["complete"]
    ins.append_round("t0", dict(round_id="retry"), include_rounds=False)
    assert [r["round_id"] for r in ins.get_task_call("t0")["rounds"]] == ["first", "retry"]
    loose = home / "data/telemetry/task_calls"
    (loose / "t0.json").write_bytes(b"{incomplete")
    assert ins.get_task_call("t0")["rounds"][-1]["round_id"] == "retry"
    (loose / "t4.json").write_bytes(b"{invalid")
    segment = next((loose.parent / "task_calls_segments").glob("*.jsonl"))
    parked = tmp_path / "saved-segment"
    segment.rename(parked)
    assert ins.get_task_call("t2")["task_id"] == "t2"
    assert ins.list_task_calls_report(limit=3)["coverage"]["status"] == "partial"
    parked.rename(segment)
    pack._clear_runtime_telemetry_tables(home)
    assert ins.get_task_call("t2")["task_id"] == "t2"
    assert ins.list_task_calls_report(limit=3)["coverage"]["status"] == "partial"


@pytest.mark.parametrize("owner_id", OWNERS)
def test_legacy_writer_in_grace_and_new_append_preserve_both_versions(tmp_path, owner_id):
    home = tmp_path / "owners" / owner_id
    legacy = home / "data/telemetry/task_calls"
    legacy.mkdir(parents=True)
    raw, _, _ = old_task(legacy, owner_id, "during", 1)
    assert sweep(home, now=START)["packed"] == 2
    row = json.loads(raw)
    gen = row["_rounds"]["generation"]
    body = legacy / "during.rounds.jsonl"
    second = dict(round_id="legacy-write", prompt_tokens=3)
    with body.open("ab") as f:
        f.write(_encode(task_rounds._frame(gen, 2, second)).encode())
    row["_rounds"].update(stamp=task_rounds._snapshot(home, "during")[1], count=2)
    row["token_usage"].update(prompt_tokens=5, total_tokens=5)
    (legacy / "during.json").write_text(json.dumps(row))
    ins = TaskCallInspector(home, owner_id=owner_id)
    assert ins.get_task_call_page("during")["rows"][-1] == second
    ins.append_round("during", dict(round_id="packed-write", prompt_tokens=5), include_rounds=False)
    detail = ins.get_task_call("during")
    assert [r["round_id"] for r in detail["rounds"]] == ["call-1", "legacy-write", "packed-write"]
    assert detail["token_usage"]["total_tokens"] == 10
    assert sweep(home, now=START + WEEK, unlink_grace_seconds=0)["unlinked"] == 2
    assert unpack_segments_to_legacy(home)["complete"]
    assert len(body.read_bytes().splitlines()) == 4


def test_expired_segment_requires_canonical_terminal_and_no_references(tmp_path, monkeypatch):
    from dataclasses import replace

    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

    ins = TaskCallInspector(tmp_path, owner_id="local/main")
    for name, day in (("completed", 0), ("inflight", 1)):
        with monkeypatch.context() as patch:
            patch.setattr(pack.time, "time", lambda epoch=START + 86400 * day: epoch)
            ins.upsert_task_call(dict(task_id=name, started_at=1, root_run_id=name))
            ins.append_round(name, dict(round_id=name), include_rounds=False)
            ins.complete_task_call(name, "succeeded", ended_at=2)
    with pack._pack_db(tmp_path) as db:
        segments = dict(db.execute("SELECT task_id,segment FROM task_calls"))
    folder = tmp_path / "data/telemetry/task_calls_segments"
    assert len(set(segments.values())) == 2
    monkeypatch.setattr(pack, "_canonical_terminal", lambda home, row: row["task_id"] == "completed")
    home = replace(home_paths(tmp_path), owner_home_dir=tmp_path, owner_retention_json=tmp_path / "retention.json")
    now = START + 86400 * 400
    cursor = {}
    for _ in range(100):
        request = StorageLaneRequest(
            "task_call_telemetry",
            home,
            now,
            cursor,
            StorageLaneBudget(10, 1024 * 1024, None),
            False,
            False,
            None,
            None,
        )
        result = pack.maintain_task_call_telemetry_lane(request)
        if result["complete"]:
            break
        cursor = result["cursor"]
    assert result["complete"]
    assert not (folder / segments["completed"]).exists()
    assert (folder / segments["inflight"]).exists()
    assert ins.get_task_call("completed")["rounds_coverage"]["reason"] == "task_rounds_retired"
    assert ins.get_task_call("inflight")["rounds"] == [dict(round_id="inflight")]


@pytest.fixture(params=OWNERS)
def segment_retirement_owner(tmp_path, monkeypatch, request):
    from dataclasses import replace

    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

    owner_id = request.param
    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    with monkeypatch.context() as patch:
        patch.setattr(pack.time, 'time', lambda: START)
        inspector.upsert_task_call(dict(task_id='updated', title='旧正文'))
    with pack._pack_db(owner) as db:
        old_name = db.execute('SELECT segment FROM task_calls').fetchone()[0]
    with monkeypatch.context() as patch:
        patch.setattr(pack.time, 'time', lambda: START + 86400)
        inspector.upsert_task_call(dict(task_id='updated', title='新正文'))
        inspector.upsert_task_call(dict(task_id='independent', title='独立任务'))
        inspector.append_round('independent', dict(round_id='kept'), include_rounds=False)
    with pack._pack_db(owner) as db:
        active_names = {name for (name,) in db.execute('SELECT segment FROM task_calls')}
        assert len(active_names) == 1 and old_name not in active_names
        for table in ('task_calls', 'rounds', 'legacy', 'pieces'):
            assert db.execute(f'SELECT count(*) FROM {table} WHERE segment=?', (old_name,)).fetchone()[0] == 0
    folder = owner.joinpath(*pack._SEGMENTS)
    old_path = folder / old_name
    assert old_path.is_file()
    home = replace(home_paths(tmp_path), owner_home_dir=owner, owner_retention_json=owner / 'retention.json')
    lane_request = StorageLaneRequest(
        'task_call_telemetry', home, START + 400 * 86400, {'phase': 'segments'},
        StorageLaneBudget(10, 1024 * 1024, None), False, False, None, None,
    )
    return owner, inspector, lane_request, old_path, folder / active_names.pop()


@pytest.mark.parametrize('owner_id', OWNERS)
@pytest.mark.parametrize('capacity_key', ['_ROLLBACK_CATALOG', '_PACK_INDEX'])
def test_offline_unpack_retries_without_reading_segment_eof(tmp_path, monkeypatch, owner_id, capacity_key):
    from agent_py_agent.agent.io import sqlite_pool

    owner = tmp_path / 'owners' / owner_id
    owner.mkdir(parents=True)
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    inspector.upsert_task_call(dict(task_id='committed', title='已提交'))
    with pack._pack_db(owner) as live:
        segment = live.execute('SELECT name FROM segments').fetchone()[0]
    source = owner.joinpath(*pack._SEGMENTS, segment)
    committed = source.read_bytes()
    legacy = owner.joinpath(*pack._LEGACY, 'committed.json')

    def unexpected_decode(*_args):
        pytest.fail('cannot scan physical segment bytes without committed bounds')

    from agent_py_agent.agent.runtime_db.recovery_guard import retire_local_idle_runtime_connections
    from agent_py_agent.agent.user_space import kept_files

    assert kept_files.is_family_marked(owner, pack._TELEMETRY_MARKER_FAMILY)
    retire_local_idle_runtime_connections(owner / 'runtime.db')
    monkeypatch.setattr(sqlite_pool, '_CAPACITY', sqlite_pool._CapacityLedger())
    monkeypatch.setattr(sqlite_pool, '_APPLIED_LIMITS', sqlite_pool._AppliedSqliteLimits())
    monkeypatch.setattr(sqlite_pool, 'SQLITE_CONNECTIONS_PER_DB_COUNT', 1)
    monkeypatch.setattr(sqlite_pool, '_fd_soft_limit', lambda: 100_000)
    target_db = owner / 'runtime.db' if capacity_key == '_PACK_INDEX' else owner.joinpath(*getattr(pack, capacity_key))
    with monkeypatch.context() as context:
        context.setattr(pack, '_decode_frame', unexpected_decode)
        reservation = sqlite_pool.reserve_sqlite_connection(target_db)
        try:
            refused = unpack_segments_to_legacy(owner)
        finally:
            reservation.release()
    assert not refused['complete'] and refused['restored'] == 0 and refused['status'] == 'retry'
    assert refused['effect_outcome'] == 'not_started' and refused['error_code'] == 'RUNTIME_DB_RECOVERY_DEFERRED'
    assert refused['deferred_reason'] == 'sqlite_connection_capacity_database'
    assert not legacy.exists() and source.read_bytes() == committed

    resumed = unpack_segments_to_legacy(owner)
    assert resumed['complete'] and resumed['restored'] == 1, resumed
    assert json.loads(legacy.read_bytes())['title'] == '已提交'
    assert source.read_bytes() == committed
    assert not owner.joinpath(*pack._ROLLBACK_CATALOG).exists()


def test_offline_unpack_after_retirement_interruption(segment_retirement_owner, monkeypatch):
    owner, inspector, request, old_path, active_path = segment_retirement_owner

    class InterruptedRetirement(BaseException):
        pass

    saved = old_path.with_suffix('.saved')
    old_path.rename(saved)
    receipt = unpack_segments_to_legacy(owner)
    assert not receipt['complete'] and receipt['restored'] == 0
    assert receipt['errors'][0]['reason'] == 'TASK_PACK_ROLLBACK_SEGMENT_MISSING'
    saved.rename(old_path)

    real_unlink = os.unlink

    def interrupt_after_unlink(path, *args, **kwargs):
        real_unlink(path, *args, **kwargs)
        if Path(path).name == old_path.name:
            raise InterruptedRetirement

    with monkeypatch.context() as patch:
        patch.setattr(os, 'unlink', interrupt_after_unlink)
        with pytest.raises(InterruptedRetirement):
            pack.maintain_task_call_telemetry_lane(request)
    assert not old_path.exists()
    page = inspector.list_task_calls_report()
    assert {row['task_id'] for row in page['rows']} == {'updated', 'independent'}
    assert page['coverage']['status'] == 'complete'

    receipt = unpack_segments_to_legacy(owner)
    assert receipt['complete'] and receipt['restored'] == 3, receipt
    legacy = owner.joinpath(*pack._LEGACY)
    assert json.loads((legacy / 'updated.json').read_bytes())['title'] == '新正文'
    assert json.loads((legacy / 'independent.json').read_bytes())['title'] == '独立任务'
    assert inspector.get_task_call('independent')['rounds'] == [dict(round_id='kept')]

    # 当前定位仍有引用时，即便出现一条退役意图也必须报告该缺失段。
    with pack._pack_db(owner, write=True) as db:
        db.execute('INSERT INTO progress VALUES (?,?)', (pack._RETIRING + active_path.name, 'null'))
    active_path.unlink()
    receipt = unpack_segments_to_legacy(owner)
    assert not receipt['complete'] and receipt['restored'] == 0
    assert receipt['errors'] == [dict(name=active_path.name, reason='TASK_PACK_ROLLBACK_SEGMENT_MISSING')]


def test_retirement_retry_preserves_recreated_segment(segment_retirement_owner, monkeypatch):
    owner, inspector, request, old_path, _ = segment_retirement_owner

    class InterruptedRetirement(BaseException):
        pass

    real_unlink = os.unlink

    def interrupt_before_unlink(path, *args, **kwargs):
        if Path(path).name == old_path.name:
            raise InterruptedRetirement
        return real_unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, 'unlink', interrupt_before_unlink)
        with pytest.raises(InterruptedRetirement):
            pack.maintain_task_call_telemetry_lane(request)
    assert old_path.is_file()
    original_bytes = old_path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(pack.time, 'time', lambda: START)
        inspector.upsert_task_call(dict(task_id='same-bucket', title='同日新任务'))
    with pack._pack_db(owner) as db:
        pointer = db.execute('SELECT segment FROM task_calls WHERE task_id=?', ('same-bucket',)).fetchone()
        assert pointer[0] != old_path.name
    assert old_path.read_bytes() == original_bytes

    replacement = old_path.with_suffix('.replacement')
    replacement.write_bytes(original_bytes)
    replacement.replace(old_path)
    replacement_inode = old_path.stat().st_ino
    receipt = pack.maintain_task_call_telemetry_lane(request)
    assert receipt['deleted_items'] == 0 and receipt['protected'] == 1, receipt
    assert receipt['deferred_reason'] == 'task_telemetry_retiring_segment_changed'
    assert old_path.stat().st_ino == replacement_inode and old_path.read_bytes() == original_bytes

    old_path.unlink()
    receipt = pack.maintain_task_call_telemetry_lane(request)
    assert receipt['deleted_items'] == 1, receipt
    with pack._pack_db(owner) as db:
        assert db.execute('SELECT 1 FROM segments WHERE name=?', (old_path.name,)).fetchone() is None
        assert pack._retirement_intent(db, old_path.name) is None
    assert inspector.get_task_call('same-bucket')['title'] == '同日新任务'


def test_legacy_non_round_metadata_retains_original_bytes(tmp_path):
    home = tmp_path
    legacy = home / "data/telemetry/task_calls"
    legacy.mkdir(parents=True)
    raw = (
        json.dumps(
            TaskCallRecord("nosidecar", owner_id="local/main", title="原格式").to_dict(),
            ensure_ascii=True,
            indent=3,
        ).encode()
        + b"\r\n"
    )
    (legacy / "nosidecar.json").write_bytes(raw)
    assert sweep(home, now=START, unlink_grace_seconds=0)["unlinked"] == 1
    result = unpack_segments_to_legacy(home)
    assert result["complete"] and result["rebound"] == 0
    assert (legacy / "nosidecar.json").read_bytes() == raw
    assert unpack_segments_to_legacy(home)["restored"] == 0


def test_slow_commit_returns_pending_then_reports_exactly_once(tmp_path, monkeypatch):
    import threading
    import time

    legacy = tmp_path / "data/telemetry/task_calls"
    legacy.mkdir(parents=True)
    old_task(legacy, "local/main", "blocked", 2)
    entered = threading.Event()
    release = threading.Event()
    flush = pack._SegmentWrite.flush

    def delayed_flush(writer):
        if writer.fd is not None:
            entered.set()
            assert release.wait(15)
        return flush(writer)

    monkeypatch.setattr(pack._SegmentWrite, "flush", delayed_flush)
    with ThreadPoolExecutor(1) as caller:
        first = caller.submit(compact_legacy_task_calls_slice, tmp_path, max_entries=1, max_ms=5000, now=START)
        try:
            assert entered.wait(3)
            start = time.monotonic()
            got = compact_legacy_task_calls_slice(tmp_path, max_entries=1, max_ms=40, now=START)
            assert time.monotonic() - start < 0.075
            assert got["pending"] and not got["complete"] and got["packed"] == 0
            assert len(tuple(legacy.iterdir())) == 2
        finally:
            release.set()
        assert first.result(timeout=5)["packed"] == 1
    assert sweep(tmp_path, now=START)["packed"] == 1


@pytest.mark.parametrize('owner_id', OWNERS)
@pytest.mark.parametrize('change', [None, 'source', 'period', 'size', 'grace', 'unlink', 'hold'])
def test_completed_pack_worker_receipt_across_ticks(tmp_path, monkeypatch, owner_id, change):
    home = tmp_path / 'owners' / owner_id
    home.mkdir(parents=True)
    workers = pack._SliceWorkers()
    monkeypatch.setattr(pack, '_slice_workers', workers)

    class DeferredFuture(Future):
        def result(self, timeout=None):
            if not self.done():
                raise TimeoutError
            return super().result(timeout)

    submitted = []

    def submit(operation):
        future = DeferredFuture()
        submitted.append((operation, future))
        return future

    monkeypatch.setattr(workers.pool, 'submit', submit)
    first = compact_legacy_task_calls_slice(home, now=START, allow_unlink=False, max_ms=5000)
    assert first['pending'] and not first['complete']
    operation, future = submitted[0]
    future.set_result(operation())
    assert future.result()['complete'] and future.result()['scanned'] == 0

    if change == 'source':
        home.joinpath(*pack._LEGACY).mkdir(parents=True)
    next_options = dict(allow_unlink=False, max_ms=5000)
    next_options.update({
        'period': {'period': 'week'},
        'size': {'max_bytes': 4096},
        'grace': {'unlink_grace_seconds': 0},
        'unlink': {'allow_unlink': True},
        'hold': {'legal_hold_task_ids': ('held',)},
    }.get(change, {}))
    receipt = compact_legacy_task_calls_slice(home, now=START + 1, **next_options)
    assert receipt['complete'] is (change is None)
    assert receipt['scanned'] == receipt['unlinked'] == 0
    assert not receipt['pending']
    assert len(submitted) == 1


@pytest.mark.parametrize("owner_id", OWNERS)
def test_filtered_page_merges_live_legacy_versions_and_reports_corruption(tmp_path, owner_id, monkeypatch):
    home = tmp_path / "owners" / owner_id
    home.mkdir(parents=True)
    ins = TaskCallInspector(home, owner_id=owner_id)
    for i in range(12):
        ins.upsert_task_call(dict(task_id=f"key{i}", started_at=i, status="succeeded"))
    legacy = home / "data/telemetry/task_calls"
    legacy.mkdir()
    changed = ins._read("key8")
    changed.update(started_at=2.5, status="failed", title="更新后的旧版记录")
    (legacy / "key8.json").write_text(json.dumps(changed))
    old_task(legacy, owner_id, "new-to-index", 4)
    (legacy / "bad.json").write_bytes(b"broken")
    monkeypatch.setattr(
        ins, "_records", lambda *, diagnostics=None: pytest.fail("mixed page replayed packed history")
    )
    page = ins.list_task_calls_report(since=2, until=4, limit=4, cursor=1)
    assert [r["task_id"] for r in page["rows"]] == ["key8", "key3", "key4", "new-to-index"]
    assert page["rows"][0]["title"] == "更新后的旧版记录"
    assert [r["task_id"] for r in ins.list_task_calls(status="failed")] == ["key8"]
    assert page["coverage"]["skipped_tasks"] == 1 and page["diagnostics"][0]["task_id"] == "bad"


@pytest.mark.parametrize("owner_id", OWNERS)
def test_preupgrade_cursor_resumes_after_unlink_with_old_watermark(tmp_path, owner_id):
    from agent_py_agent.agent.local_storage.owner_read_index import OwnerReadIndex

    home = tmp_path / "owners" / owner_id
    directory = home / "data/telemetry/task_calls"
    directory.mkdir(parents=True)
    raw, _, _ = old_task(directory, owner_id, "cursor", 1)
    meta = json.loads(raw)
    gen = meta["_rounds"]["generation"]
    with (directory / "cursor.rounds.jsonl").open("ab") as f:
        for seq in (2, 3):
            f.write(_encode(task_rounds._frame(gen, seq, dict(round_id=str(seq)))).encode())
    meta["_rounds"].update(count=3, stamp=task_rounds._snapshot(home, "cursor")[1])
    (directory / "cursor.json").write_text(json.dumps(meta))
    idx = OwnerReadIndex(home)
    parts = task_rounds._parts("cursor")
    idx.advance("task_rounds", parts, validator=task_rounds._validate_frame)
    page = idx.query_readonly_page(
        "task_rounds", parts, validator=task_rounds._validate_frame, filters={"since": 1}, limit=1
    )
    outer = dict(
        source=0, inner=page["next_cursor"], task="cursor", home=hashlib.sha256(str(home).encode()).hexdigest()
    )
    old_cursor = base64.urlsafe_b64encode(_encode(outer).encode()).decode()
    assert sweep(home, now=START, unlink_grace_seconds=0)["unlinked"] == 2
    ins = TaskCallInspector(home, owner_id=owner_id)
    ins.append_round("cursor", dict(round_id="late"), include_rounds=False)
    resumed = ins.get_task_call_page("cursor", limit=1, cursor=old_cursor)
    assert resumed["rows"] == [dict(round_id="2")] and resumed["scan_cursor"]
    last = ins.get_task_call_page("cursor", limit=10, cursor=resumed["next_cursor"])
    assert last["rows"] == [dict(round_id="3")] and last["next_cursor"] is None


@pytest.mark.parametrize("owner_id", OWNERS)
@pytest.mark.parametrize("restriction", ["pack_only", "thirty_days", "task_hold", "new_tick"])
def test_new_policy_revokes_inflight_delete_before_unlink(tmp_path, monkeypatch, owner_id, restriction):
    import threading

    home = tmp_path / "owners" / owner_id
    legacy = home / "data/telemetry/task_calls"
    legacy.mkdir(parents=True)
    for task in ("a-protected", "b-free"):
        old_task(legacy, owner_id, task, 1)
    original = {p.name: p.read_bytes() for p in legacy.iterdir()}
    now = START + WEEK

    def finish(*, grace=WEEK, allowed=True, held=(), clock=now):
        removed = packed = 0
        for _ in range(500):
            receipt = compact_legacy_task_calls_slice(
                home, now=clock, unlink_grace_seconds=grace, allow_unlink=allowed, legal_hold_task_ids=held
            )
            removed += receipt['unlinked']
            packed += receipt['packed']
            if receipt['complete']:
                return packed, removed
        pytest.fail('迁移没有走完')

    assert finish(clock=START, grace=0, allowed=False) == (4, 0)
    assert all((legacy / name).read_bytes() == raw for name, raw in original.items())

    # 使旧 7 天调用停在已选中可删原件、真正 unlink 之前，新策略在另一条调用内生效。
    entered = threading.Event()
    release = threading.Event()
    prior = pack._remove_covered

    def pause(owner, db, receipt, at, unlink):
        if receipt['name'] == 'a-protected.json' and not entered.is_set():
            assert threading.current_thread().name.startswith('managed-delete')
            entered.set()
            assert release.wait(10)
        return prior(owner, db, receipt, at, unlink)

    monkeypatch.setattr(pack, '_remove_covered', pause)
    grace = 30 * 86400 if restriction == 'thirty_days' else WEEK
    allowed = restriction != 'pack_only'
    held = ('a-protected',) if restriction == 'task_hold' else ()
    with ThreadPoolExecutor(1, thread_name_prefix='managed-delete') as calls:
        old = calls.submit(compact_legacy_task_calls_slice, home, max_ms=5000, now=now)
        try:
            assert entered.wait(5)
            compact_legacy_task_calls_slice(
                home,
                max_entries=0,
                now=now + (restriction == 'new_tick'),
                unlink_grace_seconds=grace,
                allow_unlink=allowed,
                legal_hold_task_ids=held,
            )
        finally:
            release.set()
        assert old.result(timeout=5)['unlinked'] == 0
    assert all((legacy / name).read_bytes() == raw for name, raw in original.items())
    expected = {'task_hold': 2, 'new_tick': 4}.get(restriction, 0)
    assert finish(grace=grace, allowed=allowed, held=held) == (0, expected)
    remaining = {p.name for p in legacy.iterdir()}
    assert remaining == {
        'task_hold': {k for k in original if k.startswith('a-protected.')},
        'new_tick': set(),
    }.get(restriction, set(original))
    assert finish(grace=0) == (0, len(remaining))


@pytest.mark.parametrize('owner_id', OWNERS)
def test_owner_maintenance_migration_uses_live_grace_and_holds(tmp_path, owner_id):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.storage_lanes import (
        StorageLaneBudget,
        StorageLaneRequest,
        resolve_storage_lane,
        validate_lane_receipt,
    )

    owner = tmp_path / 'owners' / owner_id
    legacy = owner / 'data/telemetry/task_calls'
    legacy.mkdir(parents=True)
    for key in ('held', 'free'):
        old_task(legacy, owner_id, key, 1)
    original = {path.name: path.read_bytes() for path in legacy.iterdir()}
    policy_file = owner / 'owner_retention.json'
    home = SimpleNamespace(owner_home_dir=owner, owner_retention_json=policy_file)
    lane = resolve_storage_lane('task_call_telemetry')

    def active_policy(**fields):
        policy_file.write_text(json.dumps(MemoryRetentionPolicy(**fields).to_dict()))

    def maintain(now, grace_days, *, commit=None, owner_hold=False):
        request = StorageLaneRequest(
            'task_call_telemetry', home, now, {'phase': 'legacy_pack'},
            StorageLaneBudget(20, 1024 * 1024, None), owner_hold, False, None, commit,
            config=AgentConfig(cold_segment_period='week', cold_segment_max_bytes=0,
                               legacy_segment_unlink_grace_days=grace_days),
        )
        deleted = 0
        for _ in range(100):
            receipt = validate_lane_receipt(lane(request))
            deleted += receipt['deleted_items']
            if receipt['complete']:
                return deleted
            request = replace(request, cursor=receipt['cursor'])
        pytest.fail('旧遥测维护通道没有完成一轮')

    assert maintain(START, 30) == 0
    segments = list((legacy.parent / 'task_calls_segments').iterdir())
    assert segments and all(path.name.startswith('week-') for path in segments)
    assert maintain(START + WEEK, 30) == 0
    assert maintain(START + WEEK - 1, 7) == 0
    assert {path.name: path.read_bytes() for path in legacy.iterdir()} == original
    assert maintain(START + WEEK, 0, owner_hold=True) == 0

    def activate_hold_before_write(op):
        active_policy(legal_hold=True)
        return op()

    assert maintain(START + WEEK, 0, commit=activate_hold_before_write) == 0
    assert {path.name: path.read_bytes() for path in legacy.iterdir()} == original

    active_policy(legal_hold_task_ids=('held',))
    assert maintain(START + WEEK, 0) == 2
    assert {path.name: path.read_bytes() for path in legacy.iterdir()} == {
        name: raw for name, raw in original.items() if name.startswith('held.')
    }
    inspector = TaskCallInspector(owner, owner_id=owner_id)
    assert inspector.get_task_call('free')['rounds'] == [dict(round_id='call-1', prompt_tokens=2)]
    active_policy()
    assert maintain(START + WEEK, 7) == 2
    assert not list(legacy.iterdir())


def test_projection_only_owner_automatically_packs_at_zero_grace(tmp_path):
    from types import SimpleNamespace

    from agent_py_agent.agent.common.json_io import locked_json_path
    from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
    from agent_py_agent.agent.settings.config import AgentConfig
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
    from agent_py_agent.agent.user_space.owner_maintenance import (
        run_owner_storage_maintenance_slice,
    )

    home = ensure_my_agent_home(tmp_path / 'home')
    legacy = home.owner_home_dir / 'data/telemetry/task_calls'
    legacy.mkdir(parents=True)
    for i in range(N):
        old_task(legacy, 'local/main', f'old-{i}', i)
    original = {path.name: path.read_bytes() for path in legacy.iterdir()}
    config = AgentConfig(cold_segment_period='week', cold_segment_max_bytes=32 * 1024,
                         legacy_segment_unlink_grace_days=0, retention_scan_slice_ms=100)
    retention = SimpleNamespace(applied=False, legal_hold=False, load_errors=[], scan_partial=True)

    def tick(previous=None):
        with locked_json_path(home.owner_data_dir / 'maintenance.json'):
            return run_owner_storage_maintenance_slice(
                home, {'storage_maintenance': previous} if previous else {}, retention,
                now=START, state_locked=True, config=config,
            )

    segments = legacy.parent / 'task_calls_segments'
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(legal_hold=True).to_dict()))
    state = None
    for _ in range(32):
        state = tick(state)
        if state['projection_source_revisions'].get('task_call_telemetry', {}).get('supported') is True:
            break
    else:
        pytest.fail('前一版工具投影没有保存已完成的来源代次')
    assert not segments.exists()
    assert 'legacy_pack_verified' not in state['cursors']['task_call_telemetry']
    home.owner_retention_json.write_text(json.dumps(MemoryRetentionPolicy(legal_hold_task_ids=('old-0',)).to_dict()))
    # 已部署旧版时，本拍只因另一条通道待续而检查任务遥测来源，工具目录代次相同。
    state.update(continuation_pending=True, pending_kinds=['thread_index'])
    state = tick(state)
    assert 'task_call_telemetry' in state['preservation_lanes']['ran']
    for _ in range(1024):
        state = tick(state)
        assert state['deletion_enabled'] is False
        assert all(error['kind'] == 'task_call_telemetry'
                   and 'TELEMETRY_PROJECTION_SOURCE_CHANGED' in error['error_message'] for error in state['errors'])
        if ('task_call_telemetry' in state['preservation_lanes']['ran']
                and 'task_call_telemetry' not in state['pending_kinds']):
            break
    else:
        pytest.fail('保留模式遥测通道没有完成旧文件封段')

    assert not state['errors']
    assert state['cursors']['task_call_telemetry']['legacy_pack_verified'] is True
    volumes = list(segments.glob('week-*.jsonl'))
    assert len(volumes) > 1
    assert {path.name: path.read_bytes() for path in legacy.iterdir()} == original
    assert not (legacy.parent / 'task_calls.sqlite3').exists()
    with closing(sqlite3.connect(Path(home.owner_home_dir) / 'runtime.db')) as db:
        assert db.execute('SELECT count(*) FROM telemetry_legacy').fetchone()[0] == 2 * N

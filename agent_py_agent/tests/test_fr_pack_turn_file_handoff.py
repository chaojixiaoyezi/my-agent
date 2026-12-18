"""真实分片组件和固定发行版的合成兼容测试，不制造安装凭证，不启动服务或删除任何源文件。"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage.segment_store import SegmentStore
from agent_py_agent.agent.local_storage.stream_frames import SegmentRecord
from agent_py_agent.agent.user_space import fr_export_state, owner_state, storage_handoff
from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)

CHANNELS = ('local', 'feishu')
FAMILIES = (('context_bundle', 'd_bundle'), ('runtime_fact', 'f_fact'), ('compact', 'compact_archive'))
# 主人 12-17 22:2x：每轮上下文包与运行事实只打包新回合、回退不导回，不再阻止交接；compact 仍待导回器。
REFUSED = (('compact', 'compact_archive'),)
ACCEPTED = (('context_bundle', 'd_bundle'), ('runtime_fact', 'f_fact'))
R1208 = '155d6e71a514093a82a6c9c988487b53176a606f'
R1217 = '1c0e8c325dd6332915bf5089c6e300bef8e35d44'


def _home(directory, channel):
    home = Path(directory).resolve()
    ident = OwnerIdentity.local_main() if channel == 'local' else OwnerIdentity.provider_user('feishu', 'ou_fixture')
    owner = resolve_owner_home(home, ident)
    owner.home_dir.mkdir(parents=True, mode=0o700)
    return home_paths_with_owner(home_paths(home), owner)


def _schema(db):
    db.execute('BEGIN')
    assert owner_state._install_file_row_step(db)
    # 旧 step 1 的普通运行路径不建表、不改戳。只有独立组件的显式写事务在下一行安装。
    assert not fr_export_state.has_rows(db)
    assert db.execute('SELECT step FROM fr_schema').fetchall() == [(1,)]
    assert owner_state._install_segment_step(db)
    db.commit()


def _put(root, db, stream, index=0):
    # 目录是正常 SegmentStore 组件的临时目录，db 是独立的测试目录索引，不冒充已确认的 K0。
    dest = root if stream == 'compact' else root / 'archive'
    dest.mkdir(mode=0o700, exist_ok=True)
    scope = 'synthetic-component'
    store = SegmentStore(dest, db, scope=scope, stream=stream)
    record = SegmentRecord(f'stock-{index}', 'v1', 1700000000 + index, f'fixture-{index}'.encode())
    part = store.append(record)
    assert store.read(record.key, record.revision) == record
    return part


@pytest.mark.parametrize('channel', CHANNELS)
@pytest.mark.parametrize(('stream', 'domain'), REFUSED)
def test_preflight_refuses_physical_pack_before_counting_it_as_no_output(tmp_path, channel, stream, domain):
    paths = _home(tmp_path / 'data', channel)
    root = paths.owner_home_dir
    empty = storage_handoff.export_capacity_plan((paths.root,), pending=False)
    with closing(sqlite3.connect(':memory:')) as db:
        _schema(db)
        _put(root, db, stream)
        dest = root if stream == 'compact' else root / 'archive'
        part, = dest.glob(f'segments/{stream}/*.jsonl')
        reader = SegmentStore(dest, db, scope='synthetic-component', stream=stream)
        record = reader.read('stock-0', 'v1')

        def stock():
            stamp = part.stat()
            locators = db.execute('SELECT * FROM segment_lookup ORDER BY scope,kind,id,revision').fetchall()
            catalog = db.execute('SELECT * FROM segment_catalog ORDER BY segment').fetchall()
            return (stamp.st_dev, stamp.st_ino, stamp.st_mode, stamp.st_mtime_ns,
                    part.read_bytes(), locators, catalog)

        before = stock()
        for check in (lambda: storage_handoff.export_capacity_plan((paths.root,), pending=False),
                      lambda: storage_handoff.stopped_capacity_plan((paths.root,), empty, pending=False),
                      lambda: storage_handoff.restore_compact_packs((paths.root,), lambda: None)):
            with pytest.raises(fr_export_state.Refusal) as refusal:
                check()
            assert (refusal.value.code, refusal.value.domain) == ('EXPORT_DOMAIN_UNREGISTERED', domain)
            assert stock() == before
            assert reader.read(record.key, record.revision) == record
        assert db.execute('SELECT COUNT(*) FROM segment_lookup').fetchone() == (1,)
    assert not (root / 'owner_state.sqlite3').exists()


@pytest.mark.parametrize(('stream', 'domain'), REFUSED)
def test_catalog_refuses_authoritative_rows_without_an_fr_namespace(tmp_path, stream, domain):
    with closing(sqlite3.connect(':memory:')) as db:
        _schema(db)
        assert not fr_export_state.has_rows(db)
        _put(tmp_path, db, stream)
        with pytest.raises(fr_export_state.Refusal) as refusal:
            fr_export_state.has_rows(db)
        assert (refusal.value.code, refusal.value.domain) == ('EXPORT_DOMAIN_UNREGISTERED', domain)
        assert db.execute("SELECT count(*) FROM segment_catalog WHERE state='open'").fetchone() == (1,)


@pytest.mark.parametrize('channel', CHANNELS)
@pytest.mark.parametrize(('stream', 'domain'), ACCEPTED)
def test_turn_file_packs_do_not_block_the_handoff(tmp_path, channel, stream, domain):
    # 新回合的 D/F 分片留在原处、不导回；交接与容量盘点照常，分片字节不动。
    paths = _home(tmp_path / 'data', channel)
    root = paths.owner_home_dir
    with closing(sqlite3.connect(':memory:')) as db:
        _schema(db)
        _put(root, db, stream)
        part, = (root / 'archive').glob(f'segments/{stream}/*.jsonl')
        before = (part.stat().st_ino, part.stat().st_mtime_ns, part.read_bytes())
        assert not fr_export_state.has_rows(db)
        empty = storage_handoff.export_capacity_plan((paths.root,), pending=False)
        storage_handoff.stopped_capacity_plan((paths.root,), empty, pending=False)
        assert before == (part.stat().st_ino, part.stat().st_mtime_ns, part.read_bytes())
        assert db.execute('SELECT COUNT(*) FROM segment_lookup').fetchone() == (1,)


@pytest.mark.parametrize('channel', CHANNELS)
def test_two_schema_steps_and_one_published_tail_per_family(tmp_path, channel):
    root = _home(tmp_path / 'data', channel).owner_home_dir
    with closing(sqlite3.connect(':memory:')) as db:
        _schema(db)
        assert db.execute('SELECT step FROM fr_schema ORDER BY step').fetchall() == [(1,), (2,)]
        db.execute('BEGIN')
        assert owner_state._install_file_row_step(db) is False
        assert owner_state._install_segment_step(db) is False
        db.commit()
        for stream, _ in FAMILIES:
            assert len({_put(root, db, stream, n) for n in range(30)}) == 1
        assert db.execute('SELECT COUNT(*) FROM segment_lookup').fetchone() == (90,)


@pytest.fixture(scope='module')
def archived():
    if not (Path(__file__).resolve().parents[2] / '.git').exists():
        pytest.skip('精确历史源码需从本地 Git 对象库归档；没有源码不算已验证。')
    with FrozenReaders() as readers:
        yield {release: readers._tree(release) for release in (R1208, R1217)}


_OLD = """
import hashlib, json, sys
from pathlib import Path
import agent_py_agent
from agent_py_agent.agent.conversation.compact_checkpoint import _cold_checkpoint, _save_checkpoint_copy, scoped_compact_checkpoint_id
from agent_py_agent.agent.memory_archive.compact_context_bundle import load_main_context_bundle_ref
from agent_py_agent.agent.memory_archive.runtime_fact_source import RuntimeFactSourceRequest, write_runtime_fact_source
from agent_py_agent.agent.run_intent import _runtime_fact_payload
from agent_py_agent.agent.user_space.context_bundle import MainContextBundleRequest, build_main_context_bundle
from agent_py_agent.agent.user_space.context_bundle_artifacts import _read_bundle_report
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
assert Path(agent_py_agent.__file__).resolve() == Path.cwd() / 'agent_py_agent' / '__init__.py'
buf = json.load(sys.stdin)
home = Path(buf['home'])
ident = OwnerIdentity.local_main() if buf['channel'] == 'local' else OwnerIdentity.provider_user('feishu', 'ou_fixture')
paths = home_paths_with_owner(home_paths(home), resolve_owner_home(home, ident))
root = paths.owner_home_dir
assert root == Path(buf['physical_root'])
if buf['action'] == 'write':
    rid = buf['rid']
    result = build_main_context_bundle(MainContextBundleRequest(root=paths.owner_workspace_dir, home_paths=paths,
        request_id=rid, run_id=rid, task_id=rid, user_prompt='storage fixture'))
    f = Path(write_runtime_fact_source(RuntimeFactSourceRequest(root=root, request_id=rid,
        run_id=rid, task_id=rid, user_prompt='storage fixture', response_text='stored', status='ok', phase='final')))
    row = dict(schema='conversation_compact_checkpoint.v3', thread_id='fixture-thread', generation=1,
               previous_checkpoint_id='', summary_sha256=hashlib.sha256(rid.encode()).hexdigest())
    cid = row['checkpoint_id'] = scoped_compact_checkpoint_id(row)
    _save_checkpoint_copy(root / 'compact', row)
    c = root / 'compact' / 'archive' / 'fixture-thread' / (hashlib.sha256(cid.encode()).hexdigest() + '.checkpoint.json')
    leaves = map(Path, [result.json_path, result.markdown_path, f / 'task.json', c])
    print(json.dumps({'keys': [str(leaf.relative_to(root)) for leaf in leaves], 'cid': cid}))
elif buf['action'] == 'maintenance':
    from agent_py_agent.agent.user_space.home_retention import plan_owner_retention
    from agent_py_agent.agent.user_space.owner_maintenance import owner_maintenance_due
    due = owner_maintenance_due(root)
    plan = plan_owner_retention(paths)
    segments = (root / 'segments', root / 'archive/segments')
    touched = [p for a in plan.actions for p in (a.path, a.destination, *a.related_paths) if p is not None
               and any(p == seg or p in seg.parents or seg in p.parents for seg in segments)]
    print(json.dumps(dict(due_read=type(due) is bool, applied=plan.applied, errors=len(plan.errors),
                          pack_actions=len(touched), partial=plan.scan_partial)))
else:
    b, md, f, _ = (root / value for value in buf['keys'])
    fact, error = _runtime_fact_payload(f)
    bundle = _read_bundle_report(b)
    memory = load_main_context_bundle_ref(paths.owner_workspace_dir, str(b))
    cold = _cold_checkpoint(root / 'compact', 'fixture-thread', buf['cid'], fallback_hot=False)
    print(json.dumps({'raw_bundle': bool(bundle.payload), 'bundle_error': bool(bundle.load_error),
                      'fact': bool(fact), 'fact_error': bool(error), 'markdown': md.is_file(),
                      'memory_error': memory.get('error') or '', 'cold_missing': cold is None}))
"""


def _archive_call(archive, paths, channel, action, **data):
    tree, env = archive
    proc = subprocess.run([sys.executable, '-B', '-X', 'gil=0', '-c', _OLD], cwd=tree, env=env,
                          input=json.dumps(dict(home=str(paths.root), channel=channel,
                                                physical_root=str(paths.owner_home_dir), action=action, **data)),
                          capture_output=True, text=True, timeout=90, check=True)
    return json.loads(proc.stdout)


def _stage_components(db, paths, donor, specimen, when):
    """从原版写者的真实原字节制作同布局的独立分片，不建 owner_state，不冒充 K0 或停服授权。"""
    from agent_py_agent.agent.conversation import compact_pack
    from agent_py_agent.agent.conversation.store_io import compact_pack_scope
    from agent_py_agent.agent.user_space import turn_file_pack

    root = paths.owner_home_dir
    parts = []
    for i, (key, stream) in enumerate(zip(specimen['keys'],
                                           ('context_bundle', 'context_bundle', 'runtime_fact', 'compact'), strict=True)):
        leaf = donor.owner_home_dir / key
        src, info = leaf.read_bytes(), leaf.stat()
        if stream == 'compact':
            scope = compact_pack_scope(root, 'fixture-thread')
            rev = compact_pack._revision(src, stat.S_IMODE(info.st_mode), info.st_mtime_ns)
            dest, relative = root, key.removeprefix('compact/')
        else:
            with owner_state._owner(root) as physical:
                scope = physical.key  # 仅作帧的 scope，不构造见证或授予 owner_state 写权。
            rev = turn_file_pack._revision(info, src)
            dest, relative = root / 'archive', key
        dest.mkdir(exist_ok=True, mode=0o700)
        (root / key).parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        store = SegmentStore(dest, db, scope=scope, stream=stream)
        rec = SegmentRecord(relative, rev, when + i, src)
        store.append(rec, source_stamp=rev if stream != 'compact' else '')
        parts.append((store, rec))
    return parts


@pytest.mark.parametrize('channel', CHANNELS)
def test_exact_old_readers_distinguish_missing_and_keep_sibling_segments(tmp_path, channel, archived):
    paths = _home(tmp_path / 'data', channel)
    donor = _home(tmp_path / 'source', channel)
    root = paths.owner_home_dir
    first = _archive_call(archived[R1208], donor, channel, 'write', rid='first-fixture')
    with closing(sqlite3.connect(':memory:')) as db:
        _schema(db)
        parts = _stage_components(db, paths, donor, first, 1700000000)

        def digests():
            return {str(file.relative_to(root)): hashlib.sha256(file.read_bytes()).hexdigest()
                    for directory in (root / 'archive/segments', root / 'segments')
                    for file in directory.glob('*/*.jsonl')}

        prior = digests()
        assert len(prior) == 3
        # 只放产品默认留存策略；不制造 K0 授权/升代或安装记录。仅规划，绝不运行清理动作。
        from agent_py_agent.agent.user_space.owner_policy_seed_payloads import (
            default_retention_payload,
        )
        paths.owner_retention_json.write_text(json.dumps(default_retention_payload()), encoding='utf-8')
        for archive in archived.values():
            dry = _archive_call(archive, paths, channel, 'maintenance')
            assert dry['due_read'] and not dry['applied'] and dry['pack_actions'] == 0 and dry['errors'] == 0
            assert digests() == prior
            assert _archive_call(archive, paths, channel, 'read', **first) == {
                'raw_bundle': False, 'bundle_error': False, 'fact': False, 'fact_error': True, 'markdown': False,
                'memory_error': 'missing_context_bundle', 'cold_missing': True}
        old = _archive_call(archived[R1208], paths, channel, 'write', rid='second-fixture')
        assert Path(old['keys'][0]).parent == Path(first['keys'][0]).parent
        assert set(old['keys']).isdisjoint(first['keys'])
        assert digests() == prior
        from agent_py_agent.agent.conversation.compact_checkpoint import _cold_checkpoint
        from agent_py_agent.agent.run_intent import _runtime_fact_payload
        from agent_py_agent.agent.user_space.context_bundle_artifacts import _read_bundle_report

        assert _read_bundle_report(root / old['keys'][0]).payload
        fact, error = _runtime_fact_payload(root / old['keys'][2])
        assert fact and error is None
        assert _cold_checkpoint(root / 'compact', 'fixture-thread', old['cid'], fallback_hot=False)
        for archive in archived.values():
            assert _archive_call(archive, paths, channel, 'read', **old) == {
                'raw_bundle': True, 'bundle_error': False, 'fact': True, 'fact_error': False, 'markdown': True,
                'memory_error': '', 'cold_missing': False}
        parts.extend(_stage_components(db, paths, paths, old, 1700000010))
        assert len(parts) == 8 and len(digests()) == 3
        assert all(store.read(record.key, record.revision) == record for store, record in parts)
        assert all((root / key).is_file() for key in old['keys'])
        assert not (root / 'owner_state.sqlite3').exists()


@pytest.mark.parametrize('channel', CHANNELS)
def test_pending_release_keeps_every_new_canonical_leaf_and_no_pack(tmp_path, channel, archived):
    from agent_py_agent.agent.conversation.compact_pack import pass_wanted
    from agent_py_agent.agent.user_space.turn_file_pack import pack_turn_files_slice

    paths = _home(tmp_path / 'data', channel)
    production_files = _archive_call(archived[R1208], paths, channel, 'write', rid='ordinary-turn')
    leaves = [paths.owner_home_dir / key for key in production_files['keys']]
    leaves.extend(path.with_name(path.name + '.lock') for path in leaves[:3])
    before = {p: (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in leaves}
    # 不合成安装标记/主管授权：没有已确认的启用时刻就不打包，1208 写的旧件原样保留。
    step = pack_turn_files_slice(paths, {}, now=max(p.stat().st_mtime for p in leaves) + 2 * 86400)
    assert step['reason'] in ('not_activated', 'legal_hold_or_policy') and not step['pending']
    assert not pass_wanted(paths)
    # 兼容入口只做预检：没库存时原件应留在原路，两个固定旧版仍按原路读；不是交易式导回。
    storage_handoff.restore_compact_packs((paths.root,), lambda: None)
    for archive in archived.values():
        assert _archive_call(archive, paths, channel, 'read', **production_files) == {
            'raw_bundle': True, 'bundle_error': False, 'fact': True, 'fact_error': False, 'markdown': True,
            'memory_error': '', 'cold_missing': False}
    assert {p: (p.read_bytes(), p.stat().st_mode, p.stat().st_mtime_ns) for p in leaves} == before
    assert not (paths.owner_home_dir / 'archive/segments').exists()
    assert not (paths.owner_home_dir / 'segments/compact').exists()

"""只从已发表的运行清单和晋升任务对导回旧路径。容量盘点与导回共用同一份月段选择规则。"""
from __future__ import annotations

import hashlib
from pathlib import Path

from ..common.strict_json import load_strict_json
from ..local_storage.segment_store import SegmentStore
from ..local_storage.stream_frames import SegmentError
from . import fr_export_state as journal
from . import run_dir_pack as runs
from . import task_record_pack as tasks
from .fr_domain_registry import DOMAINS
from .fr_export_old import OldReader, Probe
from .fr_export_state import need
from .turn_file_pack import _LATEST, _SEGMENT_ROOT as ARCHIVE
from .turn_file_pack import parse_revision

RUN_DOMAINS = ('run_tool_output', 'run_workspace')
TASK_DOMAINS = ('run_task', 'run_history')
DOMAINS_FROM_SEGMENTS = RUN_DOMAINS + TASK_DOMAINS


def has_segments(db):
    return db.execute("SELECT 1 FROM segment_catalog WHERE stream IN (?,?) AND state!='retired' LIMIT 1",
                      (runs.RUN_DIR_STREAM, tasks.TASK_RECORD_STREAM)).fetchone() is not None


def _latest(store, key):
    row = store.db.execute(_LATEST, (store.scope, store.stream, key)).fetchone()
    need(row, 'SOURCE_UNKNOWN', store.stream)
    return row[0]


def _read(store, key, revision):
    meta = parse_revision(revision)
    payload = store.read(key, revision).payload
    need(meta and hashlib.sha256(payload).hexdigest() == meta[2], 'SOURCE_UNKNOWN', store.stream)
    return payload, meta[0], meta[2]


def _keys(store, after, prefix=''):
    # 主键直接从上页末项定位。运行只枚举清单，未发表清单的零散成员不参与导回。
    for key, in store.db.execute(
            'SELECT DISTINCT id FROM segment_lookup WHERE scope=? AND kind=? AND id>? ORDER BY id',
            (store.scope, store.stream, after or prefix)):
        if not key.startswith(prefix):
            break
        yield key


def _units(db, root, owner, after):
    store = SegmentStore(root / ARCHIVE, db, scope=owner, stream=runs.RUN_DIR_STREAM)
    for key in _keys(store, after, runs._UNIT_PREFIX + 'runs/'):
        relative = key.removeprefix(runs._UNIT_PREFIX)
        revision = _latest(store, key)
        unit = runs._manifest(_read(store, key, revision)[0], relative)
        files = unit['files']
        if not any(runs._tool_output_leaf(name) == 'file' for name in files):
            continue
        need(runs._locate(root / relative) == (root, relative, '')
             and all(runs._packable_file(name) for name in files)
             and {'', 'work', 'work/blobs', runs._TOOL_OUTPUT_DIR} <= unit['dirs'].keys() <= runs._DIRS | {''}
             and {'work/run_workspace.json', 'work/state.json'} <= files.keys(),
             'TARGET_UNSUPPORTED', runs.RUN_DIR_STREAM)
        identity = load_strict_json(_read(store, relative + '/work/run_workspace.json',
                                          files['work/run_workspace.json'])[0])
        need(identity[runs.RUN_PACK_ORIGIN_KEY] == runs.RUN_PACK_ORIGIN
             and identity['task_root'] == str(root / relative) and identity['owner_home'] == str(root),
             'SOURCE_UNKNOWN', runs.RUN_DIR_STREAM)
        yield key, revision, unit, store


def _pairs(db, root, owner, after):
    from ..conversation import task_history
    from ..conversation.models import TASK_LINK_PACK_ORIGIN

    records, members = (SegmentStore(root / ARCHIVE, db, scope=owner, stream=kind)
                        for kind in (tasks.TASK_RECORD_STREAM, tasks.TASK_MEMBER_STREAM))
    for key in _keys(records, after):
        revision = _latest(records, key)
        link = load_strict_json(_read(records, key, revision)[0])
        # 调度建链也带同一打包标记，但没有前台晋升绑定的任务路径。
        if link.get('pack_origin') != TASK_LINK_PACK_ORIGIN or not link.get('task_path'):
            continue
        task, thread = link['task_id'], link['thread_id']
        path = root / key
        need(tasks._locate(path) == (records.stream, root, key) and path.stem == task
             and thread and Path(thread).name == thread and thread not in ('.', '..'),
             'TARGET_UNSUPPORTED', 'run_task')
        history = task_history.history_root(path.parents[1] / 'threads' / (thread + '.json'))
        member = history.joinpath(*task_history._member_parts(task)).relative_to(root).as_posix()
        member_rev = _latest(members, member)
        entry = load_strict_json(_read(members, member, member_rev)[0])
        need(entry['task_id'] == task, 'SOURCE_UNKNOWN', 'run_history')
        yield (key, revision, records), (member, member_rev, members)


def namespaces(db):
    """盘点不能写库。按正式冻结顺序推演编号，冻结时再用 FR 原生分配结果核对。"""
    if not db.execute("SELECT 1 FROM meta WHERE state!='exported' LIMIT 1").fetchone():
        return
    # 从已打开的 K0 主库取物理户根，不接受清单、任务正文里的绝对路径作读取根。
    (database, epoch), = db.execute("SELECT file,epoch FROM pragma_database_list CROSS JOIN owner_header "
                                   "WHERE name='main' AND id=1")
    root, owner = Path(database).parent, epoch.partition(':')[0]
    pending = {}
    for domains, units in ((RUN_DOMAINS, _units), (TASK_DOMAINS, _pairs)):
        digest = hashlib.sha256()
        found = False
        try:
            for row in units(db, root, owner, ''):
                if domains == RUN_DOMAINS:
                    journal.feed(digest, row[:2])
                else:
                    journal.feed(digest, (row[0][:2], row[1][:2]))
                found = True
        except (OSError, ValueError, TypeError, KeyError, SegmentError) as exc:
            raise journal.Refusal('SOURCE_UNKNOWN', domains[0]) from exc
        if not found:
            continue
        for name in domains:
            existing = db.execute('SELECT incarnation FROM fr_namespace WHERE physical_owner=? AND workspace=? '
                                  'AND domain=? AND epoch=?', (owner, ARCHIVE, name, epoch)).fetchone()
            if existing:
                need(existing[0] == digest.hexdigest(), 'WATERMARK_CHANGED', name)
                continue
            pending[name] = digest.hexdigest()
    last, = db.execute('SELECT coalesce(max(id),0) FROM fr_namespace').fetchone()
    for identifier, name in enumerate(sorted(pending), last + 1):
        yield identifier, owner, ARCHIVE, pending[name], name, epoch, 0


def _run_stage(member):
    if runs._tool_output_leaf(member):
        return 'run_tool_output', int(member == runs._TOOL_INDEX_MEMBER)
    if member == 'work/state.json':
        return 'run_workspace', 2
    return 'run_workspace', int(member == 'work/run_workspace.json')


def _output(store, key, revision):
    from .fr_export import Output

    payload, mtime, digest = _read(store, key, revision)
    return Output(key, len(payload), digest, mtime)


def page(source, stage, cursor):
    from .fr_export import Page

    mark = source.watermark
    name = mark.domain
    step = DOMAINS[name].export_order.index(stage)
    after = '' if cursor == 0 else cursor
    with journal.session(source) as db:
        if name in RUN_DOMAINS:
            for key, _, unit, store in _units(db, source.root, mark.owner, after):
                outputs = tuple(_output(store, unit['root'] + '/' + member, rev)
                                for member, rev in unit['files'].items() if _run_stage(member) == (name, step))
                if outputs:
                    return Page(outputs, key, tuple(unit['dirs']))
        elif (name, step) in (('run_task', 1), ('run_history', 0)):
            for record, member in _pairs(db, source.root, mark.owner, after):
                key, revision, store = record if name == 'run_task' else member
                return Page((_output(store, key, revision),), record[0])
    return Page((), None)


def body(source, output):
    path = source.root / output.relative
    if source.watermark.domain in RUN_DOMAINS:
        return runs.read_packed_run_file(path)
    return tasks.read_packed_task_files((path,))[path].data


def _arguments(source, release):
    # 从同一份已发表清单取旧读口的入口，绝不把日志里的任意路径交给子进程。
    mark = source.watermark
    with journal.session(source) as db:
        if mark.domain == 'run_tool_output':
            return [(str(source.root / unit['root'] / 'work'), runs._TOOL_INDEX_MEMBER in unit['files'])
                    for _, _, unit, _ in _units(db, source.root, mark.owner, '')]
        if mark.domain == 'run_workspace':
            return [str(source.root / unit['root'] / 'work')
                    for _, _, unit, _ in _units(db, source.root, mark.owner, '')]
        index = TASK_DOMAINS.index(mark.domain)
        return [str(source.root / pair[index][0]) for pair in _pairs(db, source.root, mark.owner, '')]


_RUN = Probe('agent/user_space/home_runtime_query.py', """
def verify(old, paths):
    for work in map(Path, paths):
        row = old._task_workspace_payload(work / 'state.json')
        if row['state_load_error'] or row['workspace_load_error'] or row['workspace']['task_root'] != str(work.parent):
            return False
    return True
""")
_TOOL = Probe('agent/memory_archive/compact_tool_output_refs.py', """
def verify(old, paths):
    import hashlib
    from agent_py_agent.agent.memory_archive.artifact import reader
    for folder, indexed in paths:
        work = Path(folder)
        path = old.tool_output_root(work) / 'index.jsonl'
        if path != work / 'blobs/tool_outputs/index.jsonl':
            return False
        if not indexed:
            continue
        actual = old._scoped_tool_index_rows(work, {}, index_paths=(path,))
        with path.open('rb') as handle:
            for row, line in zip(actual, (raw for raw in handle if raw.strip()), strict=True):
                if row != json.loads(line):
                    return False
                if row.get('kind') == 'tool_output':
                    result = reader.read_tool_output_artifact(reader.ReadToolOutputArtifactRequest(
                        root=work, artifact_ref=row['scoped_call_id'], max_chars=0, task_id=row['task_id'],
                        run_id=row['run_id'], request_id=row['request_id']))
                    if not result['ok'] or hashlib.sha256(result['content'].encode()).hexdigest() != row['sha256']:
                        return False
    return True
""")
_TASK = Probe('agent/conversation/store_tasks.py', """
def verify(old, paths):
    for path in map(Path, paths):
        row, error = old._read_task_link(path, path.stem)
        if error or row is None or row.thread_id != json.loads(path.read_bytes())['thread_id']:
            return False
    return True
""")
_HISTORY = Probe('agent/conversation/task_history.py', """
def verify(old, paths):
    for path in map(Path, paths):
        root = path.parents[2]
        row = json.loads(path.read_bytes())
        if not old._contains_member(root, old._read(root, ('index.json',)), row['task_id'], position=row['position']):
            return False
    return True
""")


def exporters(exporter):
    for name, probe in (('run_tool_output', _TOOL), ('run_workspace', _RUN),
                        ('run_task', _TASK), ('run_history', _HISTORY)):
        yield name, exporter('turn-segments-v1', page, body, OldReader(probe, probe, _arguments))

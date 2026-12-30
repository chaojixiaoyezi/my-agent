"""Offline FR export journal in the existing K0 DB. No DDL or business authority."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from dataclasses import asdict, dataclass, field
from functools import cached_property
from heapq import merge
from pathlib import Path

from ..common import step_looks
from ..common.nofollow_fs import open_directory_beneath, open_readonly_file_beneath
from ..common.packed_body import unpack
from ..common.strict_json import load_strict_json
from ..contracts.pack_handoff import PENDING_PACK_HANDOFF
from ..io.sqlite_scope import sqlite_owner_lane
from ..local_storage.cold_segment_engine import file_stamp
from ..local_storage.segment_store import SegmentStore
from ..local_storage.stream_frames import SegmentError, SegmentRecord, decode_frame, part_parts
from ..path_access_policy import SQLITE_SIDECAR_SUFFIXES
from . import kept_files as kept_store
from . import owner_state as state
from . import run_dir_pack as runs
from . import task_record_pack as tasks
from .owner_state_row_schema import EXPORT_WATERMARK_KEY
from .turn_file_pack import _LATEST, parse_revision
from .turn_file_pack import _SEGMENT_ROOT as ARCHIVE

_LOGGER = logging.getLogger(__name__)
# 旧版用量索引里只记账本位置和合计的表，都能从账本重建；不在这里的是退役记录和库自己的说明。
_USAGE_POSITION_TABLES = ('thread_meta', 'events', 'archives', 'totals', 'active_totals', 'carried_totals',
                          'diagnostics', 'active_diagnostics', 'carried_diagnostics')
# Public FileRows forbids NUL in canonical keys. Never treat a business outbox row as our journal.
_KEY = EXPORT_WATERMARK_KEY
_RELEASES = ('155d6e71a514093a82a6c9c988487b53176a606f', '1c0e8c325dd6332915bf5089c6e300bef8e35d44')

_RELEASE_NAMES = dict(zip(_RELEASES, ('20261208.1', '20261217.1'), strict=True))

# 20261222 及以前把子代理创建锁的代次抄了一份在库里，从来不当依据；锁文件一直在原处，旧版自己会读。现在不再抄，留下的旧抄本不导也不核对。
_COPIED_GUARDS = 'w_root_lock'


class Refusal(state.OwnerStateError):
    def __init__(self, code, domain, *, missing_release=None, relative=None):
        self.domain = domain if isinstance(domain, str) and re.fullmatch('[a-z][a-z0-9_]{0,63}', domain) else 'unknown'
        self.release = None
        self.relative = relative
        if code == 'READBACK_SOURCE_MISSING':
            # Never render repository paths, error output, or release text supplied by a row.
            self.release = _RELEASE_NAMES[missing_release]
            super().__init__('EXPORT_READBACK_SOURCE_MISSING', detail=f'{self.domain}: {self.release}')
        else:
            super().__init__('EXPORT_DOMAIN_' + code, detail=f'{self.domain}: {relative}' if relative else self.domain)


def need(ok, code, domain):
    if not ok:
        raise Refusal(code, domain)


def encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def digest(obj):
    return hashlib.sha256(encode(obj)).hexdigest()


def feed(h, row):
    for val in row:
        raw = val if isinstance(val, bytes) else encode(val)
        h.update((b'b' if isinstance(val, bytes) else b'j') + len(raw).to_bytes(8, 'big'))
        h.update(raw)


@dataclass(frozen=True)
class Output:
    """Owner-relative regular file. Nonexistent or unverifiable parent is not a grant to create it."""
    relative: str
    size: int
    sha256: str
    mtime_ns: int | None = None


@dataclass(frozen=True)
class Page:
    files: tuple[Output, ...]
    next_cursor: int | str | None
    directories: tuple[str, ...] = ()
    already_present: bool = False


@dataclass(frozen=True)
class Watermark:
    ns: int
    owner: str
    workspace: str
    incarnation: str
    domain: str
    epoch: str
    last_birth: int
    revision: int
    entities: str
    delete_revision: int
    deletes: str
    visible_prefix: tuple
    segments: str
    outbox_count: int
    outbox: str
    contract: str

    @cached_property
    def token(self):
        return digest(asdict(self))


@dataclass(frozen=True)
class Source:
    root: Path
    watermark: Watermark
    plan: str = ''
    db: sqlite3.Connection | None = None
    locations: dict = field(default_factory=dict, compare=False, repr=False)
    folders: ExitStack | None = None
    parts: dict = field(default_factory=dict, compare=False, repr=False)
    count_run: Callable | None = None
    placeholders: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def capacity_plan(self):
        # 零字节占位只约束本轮停服前后的盘点，发布完成或中断后仍使用相同的持久导回计划。
        return self.plan, {key: file_stamp(info) for key, info in self.placeholders.items()}


def require_supported_pack_files(root):
    """导回预检只探固定物理目录。孤立片不能因状态库或 locator 不存在就被算作零输出。"""
    for domain, parts in PENDING_PACK_HANDOFF.values():
        try:
            directory = open_directory_beneath(root, parts, require_dir_fd=True)
        # absent: 这个域的固定目录不存在：没有待导回的片
        except FileNotFoundError:
            continue
        try:
            with os.scandir(directory) as entries:
                if next(entries, None) is not None:
                    raise Refusal('UNREGISTERED', domain)
        finally:
            os.close(directory)


def require_supported_pack_catalog(db):
    """FileRows 标记并非分片的唯一存在证据；尤其旧 compact 打包器从来没有建过标记。"""
    try:
        current = state._segment_schema_current(db)
    except state.OwnerStateError as exc:
        raise Refusal('SOURCE_UNKNOWN', 'packed_segments') from exc
    if not current:
        # 无 step 1 的旧户不可有孤立的月段结构；可确认的空旧户不建表。
        need(not db.execute("SELECT 1 FROM sqlite_master WHERE name IN "
                            "('segment_catalog','segment_lookup','segment_by_part') LIMIT 1").fetchone(),
             'SOURCE_UNKNOWN', 'packed_segments')
        return False
    for stream, (domain, _) in PENDING_PACK_HANDOFF.items():
        row = db.execute("SELECT 1 FROM segment_catalog WHERE stream=? AND state!='retired' LIMIT 1",
                         (stream,)).fetchone()
        if row or db.execute("SELECT 1 FROM segment_lookup WHERE kind=? LIMIT 1", (stream,)).fetchone():
            raise Refusal('UNREGISTERED', domain)
    return True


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


def held(stack, slot, key, acquire, pinned=None):
    """每个流或目录层只留最近的句柄，等批次发布的目录要持有到批末。"""
    if (opened := step_looks.known_record(slot, key)) is None:
        holders = pinned or step_looks.once(slot, lambda: stack.enter_context(ExitStack()))
        if pinned is None:
            holders.close()
        fd = acquire()
        holders.callback(os.close, fd)
        opened = fd, os.fstat(fd)
        step_looks.remember_record(slot, key, opened)
    return opened


def read_segment(store, key, revision, *, plan=None):
    meta = parse_revision(revision)
    row = store._lookup(key, revision)
    need(row, 'SOURCE_UNKNOWN', store.stream)
    offset, length = store._bounds(row)
    with step_looks.managed_once(ExitStack) as stack:
        path = store.root, part_parts(row)
        fd, info = held(stack, (read_segment, store.stream), path, lambda: open_readonly_file_beneath(*path))
        if plan and plan.parts.setdefault(path, file_stamp(info)) == tuple(json.loads(row['stamp'])):
            # 旧修订号只带时间、权限和摘要。按 JSONL 帧头和末尾的 Base64 填充算原始字节数。
            header = SegmentRecord(key, revision, -sys.float_info.max, b'').encode(store.scope, store.stream)
            prefix, marker, _ = os.pread(fd, min(length, len(header)), offset).partition(b',"payload":"')
            tail = os.pread(fd, 5, offset + length - 5)
            size = length - len(prefix) - len(marker) - 3
            need(meta and marker and tail.endswith(b'"}\n') and size >= 0 and not size % 4, 'SOURCE_UNKNOWN', store.stream)
            return size // 4 * 3 - tail[:2].count(b'='), meta[0], meta[2]
        payload = decode_frame(os.pread(fd, length, offset), row, key, revision).payload
    need(meta and hashlib.sha256(payload).hexdigest() == meta[2], 'SOURCE_UNKNOWN', store.stream)
    return len(payload) if plan else payload, meta[0], meta[2]


def _keys(store, after, prefix=''):
    # 主键直接从上页末项定位。运行只枚举清单，未发表清单的零散成员不参与导回。
    for key, in store.db.execute(
            'SELECT DISTINCT id FROM segment_lookup WHERE scope=? AND kind=? AND id>? ORDER BY id',
            (store.scope, store.stream, after or prefix)):
        if not key.startswith(prefix):
            break
        yield key


def _same_installation(root, recorded):
    """已核实的户根之上允许安装目录搬迁，户名和以下路径必须按原拼写相同。"""
    if recorded == str(root):
        return True
    prior = Path(recorded)
    depth = 3 if root.parts[-3:-1] == ('owners', 'local') else 5
    return (prior.is_absolute() and '..' not in prior.parts and prior.parts[-depth:] == root.parts[-depth:]
            and prior.parents[depth - 1].samefile(root.parents[depth - 1]))


def run_units(db, root, owner, after, *, tools_only=False, count_run=None):
    store = SegmentStore(root / ARCHIVE, db, scope=owner, stream=runs.RUN_DIR_STREAM)
    for key in _keys(store, after, runs._UNIT_PREFIX + 'runs/'):
        relative = key.removeprefix(runs._UNIT_PREFIX)
        revision = step_looks.once((db, key), lambda: _latest(store, key))
        unit = step_looks.once((db, key, revision), lambda: runs._manifest(read_segment(store, key, revision)[0], relative))
        files = unit['files']
        has_tools = any(runs._tool_output_leaf(name) == 'file' for name in files)
        if tools_only and not has_tools:
            continue
        required_dirs = {'', 'work', 'work/blobs', runs._TOOL_OUTPUT_DIR} if has_tools else {'', 'work'}
        need(runs._locate(root / relative) == (root, relative, '')
             and all(runs._packable_file(name) for name in files)
             and required_dirs <= unit['dirs'].keys() <= runs._DIRS | {''}
             and {'work/run_workspace.json', 'work/state.json'} <= files.keys(),
             'TARGET_UNSUPPORTED', runs.RUN_DIR_STREAM)
        identity = step_looks.once((db, relative), lambda: load_strict_json(
            read_segment(store, relative + '/work/run_workspace.json', files['work/run_workspace.json'])[0]))
        need(identity[runs.RUN_PACK_ORIGIN_KEY] == runs.RUN_PACK_ORIGIN
             and identity['task_root'] == str(Path(identity['owner_home']) / relative)
             and _same_installation(root, identity['owner_home']),
             'SOURCE_UNKNOWN', runs.RUN_DIR_STREAM)
        if count_run is not None:
            count_run(root, relative, files, identity)
        yield key, revision, dict(unit, recorded_root=identity['task_root']), store, has_tools


def task_pairs(db, root, owner, after):
    from ..conversation.models import TASK_LINK_PACK_ORIGIN

    records, members = (SegmentStore(root / ARCHIVE, db, scope=owner, stream=kind)
                        for kind in (tasks.TASK_RECORD_STREAM, tasks.TASK_MEMBER_STREAM))
    for key in _keys(records, after):
        revision = _latest(records, key)
        link = load_strict_json(read_segment(records, key, revision)[0])
        if 'pack_origin' in link and link['pack_origin'] != TASK_LINK_PACK_ORIGIN:
            continue
        task, thread = link['task_id'], link['thread_id']
        path = root / key
        need(tasks._locate(path) == (records.stream, root, key) and path.stem == task
             and thread and Path(thread).name == thread and thread not in ('.', '..'),
             'TARGET_UNSUPPORTED', 'run_task')
        # 纯调度任务留在包里。迟到写已放回原件的，核实散件时也要补上历史成员。
        if 'pack_origin' in link and not link.get('task_path') and not tasks.task_record_written(path):
            continue
        member, loose = tasks.loose_task_member(root, path, link)
        member_rev = _latest(members, member)
        entry = load_strict_json(read_segment(members, member, member_rev)[0])
        need(entry['task_id'] == task, 'SOURCE_UNKNOWN', 'run_history')
        if loose is not None and loose != entry:
            if tasks.removed_member(loose, entry) and not tasks.task_record_written(path):
                continue
            raise Refusal('CONFLICT', 'run_history', relative=member)
        yield (key, revision, records, link), (member, member_rev, members)


def _segment_namespaces(db):
    """盘点不能写库。按正式冻结顺序推演编号，冻结时再用 FR 原生分配结果核对。"""
    if not db.execute("SELECT 1 FROM meta WHERE state!='exported' LIMIT 1").fetchone():
        return
    # 从已打开的 K0 主库取物理户根，不接受清单、任务正文里的绝对路径作读取根。
    (database, epoch), = db.execute("SELECT file,epoch FROM pragma_database_list CROSS JOIN owner_header "
                                   "WHERE name='main' AND id=1")
    root, owner = Path(database).parent, epoch.partition(':')[0]
    digests = {}

    def record(name, row):
        if name not in digests:
            digests[name] = hashlib.sha256()
        feed(digests[name], row)

    try:
        for key, revision, _, _, has_tools in run_units(db, root, owner, ''):
            # 709 合成回滚实测：无工具包的状态也在月段，不能从工作区域的冻结清单漏掉。
            record('run_workspace', (key, revision))
            if has_tools:
                record('run_tool_output', (key, revision))
    except (OSError, ValueError, TypeError, KeyError, SegmentError) as exc:
        raise Refusal('SOURCE_UNKNOWN', 'run_workspace') from exc
    try:
        for link, member in task_pairs(db, root, owner, ''):
            record('run_task', (link[:2], member[:2]))
    except (OSError, ValueError, TypeError, KeyError, SegmentError) as exc:
        raise Refusal('SOURCE_UNKNOWN', TASK_DOMAINS[0]) from exc
    if 'run_task' in digests:
        digests['run_history'] = digests['run_task']

    pending = {}
    for name, digest in digests.items():
        stamp = digest.hexdigest()
        existing = db.execute('SELECT incarnation FROM fr_namespace WHERE physical_owner=? AND workspace=? '
                              'AND domain=? AND epoch=?', (owner, ARCHIVE, name, epoch)).fetchone()
        if existing:
            need(existing[0] == stamp, 'WATERMARK_CHANGED', name)
            continue
        pending[name] = stamp
    last, = db.execute('SELECT coalesce(max(id),0) FROM fr_namespace').fetchone()
    for identifier, name in enumerate(sorted(pending), last + 1):
        yield identifier, owner, ARCHIVE, pending[name], name, epoch, 0


def _sources(db):
    if require_supported_pack_catalog(db):
        # 月段是 FileRows 的第二步。已核过第二步的库也已核过第一步。
        return True, has_segments(db)
    try:
        current = state._file_row_schema_current(db)
    except state.OwnerStateError as exc:
        raise Refusal('SOURCE_UNKNOWN', 'unknown') from exc
    if not current:
        # An unstamped partial or later schema is not an empty legacy home.
        need(not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name GLOB 'fr_*' LIMIT 1").fetchone(),
             'SOURCE_UNKNOWN', 'unknown')
    return current, False


def has_model_usage_rows(db) -> bool:
    for table in ('model_usage_events', 'model_usage_legacy_retirements'):
        present = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
            (table,),
        ).fetchone()
        if present is not None and db.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() is not None:
            return True
    return False


def has_rows(db):
    if kept_store.has_kept_rows(db) or has_model_usage_rows(db):
        return True
    rows, segments = _sources(db)
    return rows and (segments or db.execute('SELECT 1 FROM fr_namespace LIMIT 1').fetchone() is not None)


def namespaces(db):
    current, segments = _sources(db)
    if not current:
        return
    rows = db.execute("""SELECT id,physical_owner,workspace,incarnation,domain,epoch,last_birth FROM fr_namespace n
        WHERE domain!=? AND (EXISTS(SELECT 1 FROM fr_entity WHERE ns=n.id) OR EXISTS(SELECT 1 FROM fr_staging WHERE ns=n.id)
        OR EXISTS(SELECT 1 FROM fr_segment WHERE ns=n.id) OR EXISTS(SELECT 1 FROM fr_intent WHERE ns=n.id)
        OR EXISTS(SELECT 1 FROM fr_watermark WHERE ns=n.id)) ORDER BY domain,workspace,incarnation,id""", (_COPIED_GUARDS,))
    packed = _segment_namespaces(db) if segments else ()
    yield from merge(rows, packed, key=lambda row: (row[4], row[2], row[3], row[0]))


def capture(db, row, contract):
    ns, _, _, _, name, _, _ = row
    # Staging is neither visible data nor evidence of absence. Do not cancel it to permit a handoff.
    need(not db.execute('SELECT 1 FROM fr_staging WHERE ns=? LIMIT 1', (ns,)).fetchone(), 'SOURCE_PENDING', name)
    # Refuse oversize/incompatible records before sqlite materializes a BLOB into Python.
    limit = state._OWNER_STATE_MAX_BYTES
    need(not db.execute('SELECT 1 FROM fr_entity WHERE ns=? AND ('
                        'length(CAST(canonical_key AS BLOB))+coalesce(length(value),0)+'
                        'coalesce(length(source_signature),0)>?) LIMIT 1', (ns, limit)).fetchone(),
         'SOURCE_UNKNOWN', name)
    need(not db.execute('SELECT 1 FROM fr_intent WHERE ns=? AND canonical_key!=? '
                        'AND length(payload)+length(source_signature)>? LIMIT 1', (ns, _KEY, limit)).fetchone(),
         'SOURCE_UNKNOWN', name)
    entities, deletes, segments, pending = (hashlib.sha256() for _ in range(4))
    revision = tombstone = outbox_count = 0
    for key, rev, birth, deleted, signature, value, token in db.execute(
            'SELECT canonical_key,revision,birth,deleted,source_signature,value,committed_token '
            'FROM fr_entity WHERE ns=? ORDER BY canonical_key', (ns,)):
        revision += rev  # Per-key revisions increase even on an in-place update; last_birth alone does not.
        feed(entities, (key, rev, birth, deleted, signature, value, token))
        if deleted:
            tombstone += rev
            feed(deletes, (key, rev, birth, signature))
    need(revision < 2**63, 'SOURCE_UNKNOWN', name)
    for r in db.execute("SELECT canonical_key,revision,witness FROM fr_watermark WHERE ns=? AND kind='reclaim'", (ns,)):
        feed(deletes, r)
    # Only K0's published locators define visible extents. Never infer a committed head from physical EOF.
    prefixes = {}
    for volume, offset, length, sha, key, rev, ordinal, visible in db.execute("""
            SELECT s.volume_key,s.byte_offset,s.byte_length,s.sha256,s.canonical_key,s.revision,s.ordinal,
                   e.revision=s.revision AND e.deleted=0
            FROM fr_segment s LEFT JOIN fr_entity e ON e.ns=s.ns AND e.canonical_key=s.canonical_key
            WHERE s.ns=? ORDER BY s.volume_key,s.byte_offset""", (ns,)):
        need(visible == 1 and bool(re.fullmatch('[0-9a-f]{64}', sha)), 'SOURCE_UNKNOWN', name)
        prefixes[volume] = max(prefixes.get(volume, 0), offset + length)
        feed(segments, (volume, offset, length, sha, key, rev, ordinal))
    for intent in db.execute("""SELECT canonical_key,revision,kind,intent_key,phase,source_signature,payload
            FROM fr_intent WHERE ns=? AND canonical_key!=?
            ORDER BY canonical_key,revision,kind,intent_key""", (ns, _KEY)):
        outbox_count += int(intent[4] != 'done')
        feed(pending, intent)  # Include the exact acknowledged/disposition set as well as outstanding debt.
    return Watermark(*row, revision, entities.hexdigest(), tombstone, deletes.hexdigest(),
                     tuple(sorted(prefixes.items())), segments.hexdigest(), outbox_count, pending.hexdigest(), contract)


def read_mark(db, mark):
    row = db.execute("SELECT canonical_key,revision,witness FROM fr_watermark WHERE ns=? AND kind='export'",
                     (mark.ns,)).fetchone()
    if not row:
        return None
    need(row[0] == _KEY and row[1] == mark.revision, 'WATERMARK_CHANGED', mark.domain)
    blob = load_strict_json(row[2])
    need(type(blob) is dict and set(blob) == {'source', 'plan'} and encode(blob['source']) == encode(asdict(mark))
         and type(blob['plan']) is str and re.fullmatch('[0-9a-f]{64}', blob['plan']),
         'WATERMARK_CHANGED', mark.domain)
    return blob['plan']


def read_intent(db, mark, key):
    row = db.execute("""SELECT source_signature,phase,payload FROM fr_intent
        WHERE ns=? AND canonical_key=? AND revision=1 AND kind='reproject' AND intent_key=?""",
                     (mark.ns, _KEY, key)).fetchone()
    if row is None:
        return None
    need(row[0] == mark.token.encode(), 'WATERMARK_CHANGED', mark.domain)
    return row[1], load_strict_json(row[2])


def leaf_seal(db, mark, plan, visit=None):
    """Bind the set of verified destinations, not just the existence of a past readback."""
    count, h = 0, hashlib.sha256()
    for key, phase, signature, payload in db.execute("""
            SELECT intent_key,phase,source_signature,payload FROM fr_intent
            WHERE ns=? AND canonical_key=? AND revision=1 AND kind='reproject'
                  AND intent_key GLOB 'file/*' ORDER BY intent_key""", (mark.ns, _KEY)):
        data = load_strict_json(payload)
        need(type(data) is dict and signature == mark.token.encode(), 'WATERMARK_CHANGED', mark.domain)
        need(phase == 'done', 'CONFLICT' if data.get('conflict') else 'INCOMPLETE', mark.domain)
        destination = data.get('destination')
        need(type(destination) is list and len(destination) == 2, 'INCOMPLETE', mark.domain)
        item, chain = destination
        need(type(item) is dict and type(item.get('relative')) is str
             and key == 'file/' + digest(item['relative']) and type(chain) is list and chain
             and all(type(pair) is list and len(pair) == 2 and all(type(x) is int and x >= 0 for x in pair)
                     for pair in chain)
             and data.get('binding') == digest([item, chain, plan]), 'WATERMARK_CHANGED', mark.domain)
        feed(h, (key, data['binding']))
        if visit is not None:
            visit(item, chain)
        count += 1
    return {'count': count, 'sha256': h.hexdigest()}


def verification_record(plan, leaves):
    return 'done', {'plan': plan, 'releases': list(_RELEASES), 'leaves': leaves}


def verified(db, mark, visit=None):
    plan = read_mark(db, mark)
    if plan is None:
        return False
    row = read_intent(db, mark, 'verified')
    return row is not None and row == verification_record(plan, leaf_seal(db, mark, plan, visit))


@contextmanager
def session(source, *, write=False):
    if source.db is not None:
        yield source.db
        return
    mark = source.watermark
    ticket = state._Ticket(mark.epoch, True)
    with step_looks.one_step(), state._owner(source.root) as owner:
        need(owner.key == mark.owner, 'WATERMARK_CHANGED', mark.domain)
        if write:
            with sqlite_owner_lane(source.root), state._state(owner, ticket, write=True) as (db, _):
                yield db
        else:
            with state._file_row_snapshot(owner, ticket) as db:
                yield db


def put_intent(source, key, before, after):
    mark = source.watermark
    with session(source, write=True) as db:
        need(read_intent(db, mark, key) == before, 'WATERMARK_CHANGED', mark.domain)
        phase, payload = after
        if before is None:
            db.execute("INSERT INTO fr_intent VALUES(?,?,1,'reproject',?,?,?,?)",
                       (mark.ns, _KEY, key, phase, mark.token.encode(), encode(payload)))
        else:
            db.execute("""UPDATE fr_intent SET phase=?,payload=? WHERE ns=? AND canonical_key=?
                       AND revision=1 AND kind='reproject' AND intent_key=?""",
                       (phase, encode(payload), mark.ns, _KEY, key))
        if phase == 'prepared' and payload.get('conflict'):
            db.commit()


def get_intent(source, key):
    return read_intent(source.db, source.watermark, key)


def freeze(source, check):
    from .owner_state_rows import Namespace, _ns

    mark = source.watermark
    with session(source, write=True) as db:
        if mark.domain in DOMAINS_FROM_SEGMENTS:
            namespace = Namespace(mark.owner, mark.workspace, mark.incarnation, mark.domain, mark.epoch)
            need(_ns(db, namespace, create=True) == (mark.ns, 0), 'WATERMARK_CHANGED', mark.domain)
        row = db.execute('SELECT id,physical_owner,workspace,incarnation,domain,epoch,last_birth FROM fr_namespace '
                         'WHERE id=?', (mark.ns,)).fetchone()
        need(row and capture(db, row, mark.contract) == mark, 'WATERMARK_CHANGED', mark.domain)
        old = read_mark(db, mark)
        if old is None:
            check()
            db.execute("INSERT INTO fr_watermark VALUES(?,'export',?,?,?)", (
                mark.ns, _KEY, mark.revision, encode({'source': asdict(mark), 'plan': source.plan})))
        else:
            need(old == source.plan, 'WATERMARK_CHANGED', mark.domain)


def require_exported(specs, read_header):
    """Low-level lowering never accepts just a nonempty grant or an adapter's return value."""
    from ..io.readonly_sqlite import readonly_sqlite_connection

    for spec in specs:
        witnessed = []
        with step_looks.one_step(), state._owner(spec.root) as owner:
            if owner.state_file() is None:
                need(not spec.file_domains, 'INCOMPLETE', 'unknown')
                continue
            with readonly_sqlite_connection(owner.path, stable_wal_snapshot=True, readonly_shm=True,
                                            require_private_directory=False) as db:
                db.execute("BEGIN")
                epoch = None
                for row in namespaces(db):
                    if epoch is None:
                        (epoch,), = db.execute("SELECT epoch FROM owner_header WHERE id=1")
                        owner.state_file(state._Ticket(epoch, True))
                    ns, physical, _, _, name, original, _ = row
                    need(physical == owner.key, 'WATERMARK_CHANGED', name)
                    saved = db.execute("SELECT witness FROM fr_watermark WHERE ns=? AND kind='export' "
                                       "AND canonical_key=?", (ns, _KEY)).fetchone()
                    need(saved, 'INCOMPLETE', name)
                    payload = load_strict_json(saved[0])
                    contract = payload.get('source', {}).get('contract') if type(payload) is dict else None
                    need(type(contract) is str and re.fullmatch('[0-9a-f]{64}', contract), 'WATERMARK_CHANGED', name)
                    mark = capture(db, row, contract)
                    need(verified(db, mark), 'INCOMPLETE', name)
                    g = (ns, name, mark.token)
                    if original == epoch or g in spec.file_domains:
                        witnessed.append(g)
                need(tuple(witnessed) == spec.file_domains, 'INCOMPLETE', 'unknown')
                owner.check()
            if witnessed:
                ticket, _, raised, _ = read_header(owner, spec)
                need(ticket.epoch == epoch and (raised or ticket.epoch != spec.epoch),
                     'WATERMARK_CHANGED', witnessed[0][1])


def count_model_usage_state(root: Path) -> tuple[int, int]:
    """只读统计 (model_usage_events + legacy_retirements 行数, 已启用 user_model_usage 空间标记数)。"""
    owner_root = Path(root)
    db_path = kept_store.db_path_for_root(owner_root, 'user')
    if not os.path.exists(db_path):
        return 0, 0
    with kept_store._borrow_read_connection(owner_root, 'user', writable_hint=False) as conn:
        rows = 0
        for table in ('model_usage_events', 'model_usage_legacy_retirements'):
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (table,),
            ).fetchone() is not None:
                rows += int(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
        fams = 0
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
        ).fetchone() is not None:
            fams = int(
                conn.execute(
                    "SELECT COUNT(*) FROM kept_families "
                    "WHERE enabled=1 AND (family LIKE 'user_model_usage:%' OR family='user_model_usage')"
                ).fetchone()[0]
            )
    return rows, fams


def _build_legacy_owner_usage_sqlite(
    dest_tmp: Path,
    retirement_rows: list[tuple[str, str, int, float, str]],
) -> None:
    import uuid as _uuid

    from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES

    with closing(sqlite3.connect(dest_tmp)) as conn:
        conn.execute('PRAGMA journal_mode=DELETE')
        conn.execute('PRAGMA auto_vacuum=INCREMENTAL')
        conn.execute(f'PRAGMA journal_size_limit={SQLITE_JOURNAL_SIZE_LIMIT_BYTES}')
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL)')
        conn.execute(
            'CREATE TABLE IF NOT EXISTS thread_meta(thread_id TEXT NOT NULL,key TEXT NOT NULL,'
            'value TEXT NOT NULL,PRIMARY KEY(thread_id,key))'
        )
        conn.execute(
            'CREATE TABLE IF NOT EXISTS events(thread_id TEXT NOT NULL,id TEXT NOT NULL,offset INTEGER,'
            "length INTEGER,digest TEXT,file TEXT NOT NULL DEFAULT '',created_at REAL,PRIMARY KEY(thread_id,id))"
        )
        conn.execute('CREATE INDEX IF NOT EXISTS events_thread_source ON events(thread_id,file)')
        conn.execute('CREATE INDEX IF NOT EXISTS events_thread_time ON events(thread_id,created_at,id)')
        conn.execute(
            'CREATE INDEX IF NOT EXISTS events_thread_time_missing ON events(thread_id,id) WHERE created_at IS NULL'
        )
        for table in ('totals', 'active_totals', 'carried_totals'):
            conn.execute(
                f'CREATE TABLE IF NOT EXISTS {table}(thread_id TEXT NOT NULL,scope TEXT NOT NULL,'
                'calls TEXT,count INTEGER,known INTEGER,PRIMARY KEY(thread_id,scope))'
            )
        for table in ('diagnostics', 'active_diagnostics', 'carried_diagnostics'):
            conn.execute(
                f'CREATE TABLE IF NOT EXISTS {table}(thread_id TEXT NOT NULL,key TEXT NOT NULL,'
                'count INTEGER,PRIMARY KEY(thread_id,key))'
            )
        conn.execute(
            'CREATE TABLE IF NOT EXISTS archives(thread_id TEXT NOT NULL,file TEXT NOT NULL,'
            'offset INTEGER,size INTEGER,complete INTEGER,sha256 TEXT,PRIMARY KEY(thread_id,file))'
        )
        conn.execute('CREATE INDEX IF NOT EXISTS archives_thread_work ON archives(thread_id,complete,file)')
        conn.execute(
            'CREATE TABLE IF NOT EXISTS legacy_retirements(thread_id TEXT PRIMARY KEY,legacy_name TEXT NOT NULL,'
            'status TEXT NOT NULL,event_count INTEGER NOT NULL,verified_at REAL NOT NULL,files TEXT NOT NULL)'
        )
        conn.execute("INSERT OR IGNORE INTO meta VALUES ('schema_version','owner_usage.v1')")
        conn.execute("INSERT OR IGNORE INTO meta VALUES ('owner_db_id',?)", (_uuid.uuid4().hex,))
        for thread_id, legacy_name, status, event_count, verified_at, files_json in retirement_rows:
            conn.execute(
                'INSERT INTO legacy_retirements VALUES (?, ?, ?, ?, ?, ?)',
                (thread_id, legacy_name, status, event_count, verified_at, files_json),
            )
        conn.commit()


def _verify_existing_retirement_sqlite(
    db_path: Path,
    expected_rows: list[tuple[str, str, int, float, str]],
) -> bool:
    try:
        info = db_path.lstat()
    except FileNotFoundError:  # absent: destination sqlite file does not exist
        return False
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    try:
        with closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='legacy_retirements' LIMIT 1"
            ).fetchone()
            if has_tbl is None:
                return False
            actual = [
                (str(r[0]), str(r[1]), str(r[2]), int(r[3]), float(r[4]), str(r[5]))
                for r in conn.execute(
                    'SELECT thread_id, legacy_name, status, event_count, verified_at, files '
                    'FROM legacy_retirements ORDER BY thread_id'
                ).fetchall()
            ]
    except sqlite3.Error:  # keep: 读不懂的原件当作内容不同，改名留在旁边
        return False
    return actual == expected_rows


# LLM: 升级后不久就退回时，原件可能还没收完：旧账本和它的封存段都还在原处，库里又多了新的几行。
#   清单里的封存段就是库里这份账开头的那一截，留着不动，热文件只写它后面的，旧版读到的不多也不少。
#   清单先被收走、段还没收完的，旧版会照着剩下的段重建清单、把它们再算一遍；库里都有，所以把剩下的也收走。
#   写到一半被打断，再来一次结果还是一样。原件里有库里没有的内容，就改名放到旁边，不丢，也不挡着所有人退回。
# 函数用途: 这个会话的账，写回热文件的是哪些字节，原处已经是它了就交回空；原件整个都在库里的收走，对不上的让到旁边。
def _hot_usage_beside_originals(dest: Path, payload: bytes) -> bytes | None:
    archive = dest.parent / 'archive' / dest.stem
    manifest = archive / 'manifest.json'
    try:
        listed = [entry['file'] for entry in json.loads(manifest.read_bytes())['segments']] if manifest.exists() else []
        sealed = b''.join((archive / name).read_bytes() for name in listed)
        hot, there = payload[len(sealed):], dest.read_bytes() if dest.is_file() else None
        done = [path for path in archive.glob('seg-*.jsonl') if path.name not in listed]
        fits = payload.startswith(sealed) and all(path.read_bytes() in payload for path in done)
    except (OSError, ValueError, KeyError, TypeError):  # keep: 读不懂的原件和对不上的一样，改名留在旁边
        fits = False
    if not fits:
        if archive.exists():
            kept_store.set_aside(archive, folder=dest.parent)
        return payload
    if there is not None and there != hot and there in payload:
        done.append(dest)
    for path in done:
        path.unlink()
    if not listed and archive.is_dir() and all(path.suffix == '.lock' for path in archive.iterdir()):
        shutil.rmtree(archive)  # 段都不在了，只剩空架子：留着它，再升级时会被当成一份丢了清单的封存账
    return None if there == hot else hot


# LLM: 旧版自己的用量索引除了退役记录都能从账本重建，可它记着每份账本有几段封存；段已经收走、索引还在，旧版就认定账不全、不再给数。
#   在它自己的一笔事务里清空，断在半路也还是原来的样子。
# 函数用途: 原来的用量索引还在原处时，让它忘掉账本的位置，旧版用到时自己重建；读不懂的改名留在旁边。
def _forget_ledger_positions(index: Path) -> None:
    if not index.is_file():
        return
    try:
        with closing(sqlite3.connect(index)) as conn, conn:
            present = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for table in sorted(present.intersection(_USAGE_POSITION_TABLES)):
                conn.execute(f'DELETE FROM {table}')
    except sqlite3.DatabaseError as exc:  # keep: 索引坏了旧版会从账本重建，不能挡着退回
        _LOGGER.warning('OLDER_SOURCE_UNREADABLE source=%s reason=%s', index, type(exc).__name__)
        kept_store.set_aside(index, beside=SQLITE_SIDECAR_SUFFIXES)


def export_model_usage(
    root: Path,
    *,
    target_root: Path | None = None,
) -> list[Path]:
    """退回 1208 导回：按空间与会话逐字节、原顺序写回 model_usage/<thread>.jsonl，并还原 legacy_retirements。"""
    import uuid as _uuid

    from ..common.nofollow_fs import ensure_private_dir
    from ..conversation.store_io import safe_file_stem
    from ..conversation.usage_index import valid_usage_space

    owner_root = Path(root)
    dest_root = owner_root if target_root is None else Path(target_root)
    in_place = target_root is None or dest_root.resolve(strict=False) == owner_root.resolve(strict=False)
    db_path = kept_store.db_path_for_root(owner_root, 'user')
    if not os.path.exists(db_path):
        return []

    written: list[Path] = []
    retire_plans: dict[str, list[tuple[str, str, str, int, float, str]]] = {}

    with kept_store._borrow_read_connection(owner_root, 'user', writable_hint=False) as conn:
        has_events_tbl = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_usage_events' LIMIT 1"
            ).fetchone()
            is not None
        )
        has_retire_tbl = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_usage_legacy_retirements' LIMIT 1"
            ).fetchone()
            is not None
        )
        has_fam_tbl = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
            ).fetchone()
            is not None
        )
        has_markers = bool(
            has_fam_tbl
            and conn.execute(
                "SELECT 1 FROM kept_families "
                "WHERE enabled=1 AND (family LIKE 'user_model_usage:%' OR family='user_model_usage') LIMIT 1"
            ).fetchone()
        )

        threads = (
            conn.execute(
                'SELECT DISTINCT space, thread_id FROM model_usage_events ORDER BY space, thread_id'
            ).fetchall()
            if has_events_tbl
            else []
        )
        retire_rows = (
            conn.execute(
                'SELECT space, thread_id, legacy_name, status, event_count, verified_at, files '
                'FROM model_usage_legacy_retirements ORDER BY space, thread_id'
            ).fetchall()
            if has_retire_tbl
            else []
        )

        if not threads and not retire_rows and not (in_place and has_markers):
            return []

        seen_targets: set[Path] = set()

        # 用得久的人有几个 GB 的账，读一份、对一份、写一份，不都攒在内存里。
        def ledgers():
            for space_val, tid_val in threads:
                space = str(space_val)
                thread_id = str(tid_val)
                if not valid_usage_space(space):
                    raise ValueError(f'MODEL_USAGE_EXPORT_INVALID_SPACE: {space}')
                stem = safe_file_stem(thread_id)
                if not stem or stem in ('.', '..') or '/' in stem or '\\' in stem:
                    raise ValueError(f'MODEL_USAGE_EXPORT_INVALID_THREAD: {thread_id}')
                dest = dest_root.joinpath(*space.split('/'), f'{stem}.jsonl')
                if dest in seen_targets:
                    raise ValueError(f'MODEL_USAGE_EXPORT_STEM_COLLISION: {dest}')
                seen_targets.add(dest)

                chunks: list[bytes] = []
                expected_offset = 0
                prev_chunk: bytes | None = None
                max_ts: float | None = None
                for offset_val, created_val, kind_val, raw_blob in conn.execute(
                    'SELECT byte_offset, created_at, row_kind, raw_line FROM model_usage_events '
                    'WHERE space=? AND thread_id=? ORDER BY byte_offset',
                    (space, thread_id),
                ).fetchall():
                    offset = int(offset_val)
                    raw = unpack(raw_blob)
                    if offset != expected_offset:
                        raise ValueError(
                            f'MODEL_USAGE_EXPORT_NON_CONTIGUOUS: space={space} thread={thread_id} '
                            f'expected={expected_offset} actual={offset}'
                        )
                    if prev_chunk is not None and not prev_chunk.endswith(b'\n'):
                        raise ValueError(
                            f'MODEL_USAGE_EXPORT_MISSING_NEWLINE: space={space} thread={thread_id} offset={offset}'
                        )
                    chunks.append(raw)
                    expected_offset += len(raw)
                    prev_chunk = raw
                    if int(kind_val) == 0:
                        ts = float(created_val)
                        if max_ts is None or ts > max_ts:
                            max_ts = ts

                hot = _hot_usage_beside_originals(dest, b''.join(chunks))
                if hot is None:
                    written.append(dest)
                    continue
                yield dest, hot, int(max_ts * 1_000_000_000) if max_ts is not None and max_ts > 0 else time.time_ns()

        for r in retire_rows:
            space = str(r[0])
            if not valid_usage_space(space):
                raise ValueError(f'MODEL_USAGE_EXPORT_INVALID_SPACE: {space}')
            retire_plans.setdefault(space, []).append(
                (str(r[1]), str(r[2]), str(r[3]), int(r[4]), float(r[5]), str(r[6]))
            )

        for space, rows_for_space in retire_plans.items():
            db_dest = dest_root.joinpath(*space.split('/'), '.owner-usage-index.sqlite3')
            if os.path.lexists(db_dest) and not _verify_existing_retirement_sqlite(db_dest, rows_for_space):
                kept_store.set_aside(db_dest, beside=SQLITE_SIDECAR_SUFFIXES)

        for space in {str(space_val) for space_val, _ in threads}:
            _forget_ledger_positions(dest_root.joinpath(*space.split('/'), '.owner-usage-index.sqlite3'))
        written += kept_store.write_back(ledgers())

    synced_dirs: set[Path] = set()
    for space, rows_for_space in sorted(retire_plans.items()):
        db_dest = dest_root.joinpath(*space.split('/'), '.owner-usage-index.sqlite3')
        if os.path.lexists(db_dest):
            written.append(db_dest)
            continue
        ensure_private_dir(db_dest.parent)
        tmp = db_dest.parent / f'.{db_dest.name}.{_uuid.uuid4().hex}.tmp'
        replaced = False
        try:
            _build_legacy_owner_usage_sqlite(tmp, rows_for_space)
            if os.name == 'posix':
                os.chmod(tmp, 0o600)
            fd = os.open(tmp, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            tmp.replace(db_dest)
            replaced = True
            synced_dirs.add(db_dest.parent)
            written.append(db_dest)
        finally:
            if not replaced:
                for suffix in ('', '-wal', '-shm', '-journal'):
                    try:
                        Path(f'{tmp}{suffix}').unlink()
                    except FileNotFoundError:  # absent: temp sqlite sidecar was never created
                        pass

    for directory in synced_dirs:
        kept_store._sync_parent_dir(directory)

    if in_place:
        with kept_store.transaction(owner_root, scope='user', durable=True) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_usage_events' LIMIT 1"
            ).fetchone() is not None:
                conn.execute('DELETE FROM model_usage_events')
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='model_usage_legacy_retirements' LIMIT 1"
            ).fetchone() is not None:
                conn.execute('DELETE FROM model_usage_legacy_retirements')
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kept_families' LIMIT 1"
            ).fetchone() is not None:
                conn.execute(
                    "DELETE FROM kept_families "
                    "WHERE family LIKE 'user_model_usage:%' OR family='user_model_usage'"
                )
        kept_store.close_connections(owner_root, scope='user')

    return written

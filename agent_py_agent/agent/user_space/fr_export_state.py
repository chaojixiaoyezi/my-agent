"""Offline FR export journal in the existing K0 DB. No DDL or business authority."""
from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import cached_property
from heapq import merge
from pathlib import Path

from ..common.nofollow_fs import open_directory_beneath
from ..common.strict_json import load_strict_json
from ..contracts.pack_handoff import PENDING_PACK_HANDOFF
from ..io.sqlite_scope import sqlite_owner_lane
from ..local_storage.segment_store import SegmentStore
from ..local_storage.stream_frames import SegmentError
from . import kept_files as kept_store
from . import owner_state as state
from . import run_dir_pack as runs
from . import task_record_pack as tasks
from .fr_domain_registry import ROOT_LOCK_DOMAIN
from .owner_state_row_schema import EXPORT_WATERMARK_KEY
from .turn_file_pack import _LATEST, parse_revision
from .turn_file_pack import _SEGMENT_ROOT as ARCHIVE

# Public FileRows forbids NUL in canonical keys. Never treat a business outbox row as our journal.
_KEY = EXPORT_WATERMARK_KEY
_RELEASES = ('155d6e71a514093a82a6c9c988487b53176a606f', '1c0e8c325dd6332915bf5089c6e300bef8e35d44')

_RELEASE_NAMES = dict(zip(_RELEASES, ('20261208.1', '20261217.1'), strict=True))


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


def read_segment(store, key, revision):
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


def run_units(db, root, owner, after, *, tools_only=False):
    store = SegmentStore(root / ARCHIVE, db, scope=owner, stream=runs.RUN_DIR_STREAM)
    for key in _keys(store, after, runs._UNIT_PREFIX + 'runs/'):
        relative = key.removeprefix(runs._UNIT_PREFIX)
        revision = _latest(store, key)
        unit = runs._manifest(read_segment(store, key, revision)[0], relative)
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
        identity = load_strict_json(read_segment(store, relative + '/work/run_workspace.json',
                                                 files['work/run_workspace.json'])[0])
        need(identity[runs.RUN_PACK_ORIGIN_KEY] == runs.RUN_PACK_ORIGIN
             and identity['task_root'] == str(root / relative) and identity['owner_home'] == str(root),
             'SOURCE_UNKNOWN', runs.RUN_DIR_STREAM)
        yield key, revision, unit, store, has_tools


def task_pairs(db, root, owner, after):
    from ..conversation import task_history
    from ..conversation.models import TASK_LINK_PACK_ORIGIN

    records, members = (SegmentStore(root / ARCHIVE, db, scope=owner, stream=kind)
                        for kind in (tasks.TASK_RECORD_STREAM, tasks.TASK_MEMBER_STREAM))
    for key in _keys(records, after):
        revision = _latest(records, key)
        link = load_strict_json(read_segment(records, key, revision)[0])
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
        entry = load_strict_json(read_segment(members, member, member_rev)[0])
        need(entry['task_id'] == task, 'SOURCE_UNKNOWN', 'run_history')
        yield (key, revision, records), (member, member_rev, members)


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
        WHERE EXISTS(SELECT 1 FROM fr_entity WHERE ns=n.id) OR EXISTS(SELECT 1 FROM fr_staging WHERE ns=n.id)
        OR EXISTS(SELECT 1 FROM fr_segment WHERE ns=n.id) OR EXISTS(SELECT 1 FROM fr_intent WHERE ns=n.id)
        OR EXISTS(SELECT 1 FROM fr_watermark WHERE ns=n.id) ORDER BY domain,workspace,incarnation,id""")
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


def _release_proof(plan, leaves):
    return 'done', {'plan': plan, 'releases': list(_RELEASES), 'leaves': leaves}


def verification_record(mark, plan, leaves):
    if mark.domain == ROOT_LOCK_DOMAIN:
        # The only registered observer cannot plan/publish even one old-layout leaf.
        need(leaves['count'] == 0, 'INCOMPLETE', mark.domain)
        return 'done', {'plan': plan, 'unchanged_files': ROOT_LOCK_DOMAIN, 'leaves': leaves}
    return _release_proof(plan, leaves)


def matches_verification(saved, mark, plan, leaves):
    current = verification_record(mark, plan, leaves)
    # A frozen 485 batch may already have the stronger, actual dual-release K7 receipt.
    # Preserve it unchanged. In both cases original files are checked again by the coordinator/lowerer.
    return saved == current or (mark.domain == ROOT_LOCK_DOMAIN and saved == _release_proof(plan, leaves))


def verified(db, mark):
    plan = read_mark(db, mark)
    if plan is None:
        return False
    row = read_intent(db, mark, 'verified')
    return row is not None and matches_verification(row, mark, plan, leaf_seal(db, mark, plan))


@contextmanager
def session(source, *, write=False):
    mark = source.watermark
    ticket = state._Ticket(mark.epoch, True)
    with state._owner(source.root) as owner:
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
        need(read_mark(db, mark) == source.plan and read_intent(db, mark, key) == before,
             'WATERMARK_CHANGED', mark.domain)
        phase, payload = after
        if before is None:
            db.execute("INSERT INTO fr_intent VALUES(?,?,1,'reproject',?,?,?,?)",
                       (mark.ns, _KEY, key, phase, mark.token.encode(), encode(payload)))
        else:
            db.execute("""UPDATE fr_intent SET phase=?,payload=? WHERE ns=? AND canonical_key=?
                       AND revision=1 AND kind='reproject' AND intent_key=?""",
                       (phase, encode(payload), mark.ns, _KEY, key))


def get_intent(source, key):
    with session(source) as db:
        need(read_mark(db, source.watermark) == source.plan, 'WATERMARK_CHANGED', source.watermark.domain)
        return read_intent(db, source.watermark, key)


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


def require_exported(specs, read_header, *, check_authoritative_files):
    """Low-level lowering never accepts just a nonempty grant or an adapter's return value."""
    from ..io.readonly_sqlite import readonly_sqlite_connection

    for spec in specs:
        witnessed = []
        with state._owner(spec.root) as owner:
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
                        check_authoritative_files(db, Source(spec.root, mark))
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
    import sqlite3 as _sqlite3
    import uuid as _uuid
    from contextlib import closing as _closing

    from ..io.sqlite_connection import SQLITE_JOURNAL_SIZE_LIMIT_BYTES

    with _closing(_sqlite3.connect(dest_tmp)) as conn:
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
    import sqlite3 as _sqlite3
    import stat as _stat
    from contextlib import closing as _closing

    try:
        info = db_path.lstat()
    except FileNotFoundError:  # absent: destination sqlite file does not exist
        return False
    if not _stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        return False
    if any(os.path.lexists(f'{db_path}{ext}') for ext in ('-wal', '-shm', '-journal')):
        return False
    try:
        with _closing(_sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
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
    except _sqlite3.Error:  # keep: unreadable target SQLite treated as export conflict, original file preserved
        return False
    return actual == expected_rows


def export_model_usage(
    root: Path,
    *,
    target_root: Path | None = None,
) -> list[Path]:
    """退回 1208 导回：按空间与会话逐字节、原顺序写回 model_usage/<thread>.jsonl，并还原 legacy_retirements。"""
    import stat as _stat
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

    jsonl_plans: list[tuple[Path, bytes, int | None]] = []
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
                raw = bytes(raw_blob)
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

            payload = b''.join(chunks)
            mtime_ns = int(max_ts * 1_000_000_000) if max_ts is not None and max_ts > 0 else None
            if os.path.lexists(dest):
                info = dest.lstat()
                if not _stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or dest.read_bytes() != payload:
                    raise ValueError(f'MODEL_USAGE_EXPORT_CONFLICT: {dest}')
            jsonl_plans.append((dest, payload, mtime_ns))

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
            raise ValueError(f'MODEL_USAGE_EXPORT_CONFLICT: {db_dest}')

    written: list[Path] = []
    synced_dirs: set[Path] = set()

    for dest, payload, mtime_ns in jsonl_plans:
        if os.path.lexists(dest):
            written.append(dest)
            continue
        ensure_private_dir(dest.parent)
        tmp = dest.parent / f'.{dest.name}.{_uuid.uuid4().hex}.tmp'
        replaced = False
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if mtime_ns is not None:
                os.utime(tmp, ns=(mtime_ns, mtime_ns))
            tmp.replace(dest)
            replaced = True
            synced_dirs.add(dest.parent)
            written.append(dest)
        finally:
            if not replaced:
                try:
                    tmp.unlink()
                except FileNotFoundError:  # absent: export temp file was not created or already cleaned up
                    pass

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

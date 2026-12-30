"""Stopped-only file-reduction export extension; catalog membership alone installs no exporter.

Only trusted code can contribute an adapter. A publishing adapter reconstructs exact old destinations
from the frozen physical owner/workspace/incarnation and estimates every old file, without writing.
It must positively resolve domain ownership and reconstruct all still-visible data and obligations;
a storage key alone is never a physical path. An unsupported output shape must refuse. No adapter
may publish workspace lock files. Old readers and physical outputs are checked before lowering.
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from fnmatch import fnmatchcase
from itertools import batched
from pathlib import Path
from types import MappingProxyType

from ..common import nofollow_fs, step_looks
from . import fr_domain_registry as catalog
from . import fr_export_state as journal
from . import fr_export_turns as turns
from . import owner_state as state
from .fr_export_files import directory, install_output, matches, run_destinations
from .fr_export_old import FrozenReaders, OldReader, Probe
from .fr_export_state import Output, Page, Refusal, Source, need
from .fr_export_state import Watermark as Watermark
from .fr_export_state import (
    count_model_usage_state as count_model_usage_state,
)
from .fr_export_state import (
    export_model_usage as export_model_usage,
)
from .fr_export_state import (
    has_model_usage_rows as has_model_usage_rows,
)


@dataclass(frozen=True)
class Exporter:
    version: str
    page: Callable[[Source, str, int | str], Page]
    body: Callable[[Source, Output], bytes]
    # Run the original reader in a child of this exact release; return evidence only on semantic match.
    # No script, executable, release path or opt-out is accepted from the DB or CLI.
    old_reader: OldReader


def registry(entries):
    result = {}
    for name, adapter in entries:
        need(name in catalog.DOMAINS and name not in result and type(adapter) is Exporter
             and all(callable(f) for f in (adapter.page, adapter.body)) and type(adapter.version) is str
             and bool(adapter.version) and type(adapter.old_reader) is OldReader and callable(adapter.old_reader.arguments)
             and all(type(p) is Probe and type(p.check) is str and p.check and type(p.module) is str
                     for p in (adapter.old_reader.intranet, adapter.old_reader.previous)), 'REGISTRY', name)
        result[name] = adapter
    return MappingProxyType(result)


EXPORTERS = registry(turns.exporters(Exporter))


def order():
    # Topologically traverse the whole catalog before filtering: inactive intermediate dependencies count.
    emitted = set()
    while len(emitted) != len(catalog.DOMAINS):
        candidates = [d for d in catalog.DOMAINS.values() if d.name not in emitted
                      and emitted.issuperset(d.export_after)]
        need(candidates, 'REGISTRY', 'unknown')
        for d in candidates:
            yield d
            emitted.add(d.name)


def collect(db, owner_key, current_epoch):
    """Read exact authoritative scopes. A rotated namespace is historic only with its own verified H."""
    found = []
    for row in journal.namespaces(db):
        name = row[4]
        entry, adapter = catalog.DOMAINS.get(name), EXPORTERS.get(name)
        if entry is None or adapter is None:
            raise Refusal('UNREGISTERED', name)
        # A generic owner leaf is not a shared gateway destination, a DB projection, or a
        # workspace chosen from free text. Those require their own provable address contract.
        need(any(p.startswith('owner/') for p in entry.sources), 'TARGET_UNSUPPORTED', name)
        need(row[1] == owner_key and re.fullmatch(re.escape(owner_key) + r':[0-9a-f]{32}:[0-9]+:[0-9]+', row[5]),
             'WATERMARK_CHANGED', name)
        contract = journal.digest([adapter.version, entry.export_target, entry.sources,
                                   entry.export_order, entry.export_after, journal._RELEASES,
                                   [asdict(adapter.old_reader.probe(r)) for r in journal._RELEASES]])
        mark = journal.capture(db, row, contract)
        if name in journal.DOMAINS_FROM_SEGMENTS:
            need(mark.workspace == journal.ARCHIVE and not mark.last_birth and not mark.revision
                 and not mark.visible_prefix and not mark.outbox_count, 'SOURCE_UNKNOWN', name)
        active = mark.epoch == current_epoch
        if not active:
            need(journal.verified(db, mark), 'WATERMARK_CHANGED', name)
        found.append((mark, active))
    return found


def grant(mark):
    return mark.ns, mark.domain, mark.token


@step_looks.one_step()
def grants_for(db, owner_key, current_epoch):
    return tuple(grant(mark) for mark, active in collect(db, owner_key, current_epoch) if active)


def _legacy_target(relative):
    # Generic FR publication cannot claim K1a's exact old records or K2a's registered body subtree.
    # Candidate locations from an adapter are positive domain evidence, not an override of these owners.
    from . import storage_control as control

    folded = unicodedata.normalize('NFD', relative).casefold()
    for domain in control.domains():
        if domain is state.LOCAL_STORE_SHORT_BODY:
            if (folded.startswith(('data/files/', 'data/local_store/files/', 'local_store/files/'))
                    or re.match(r'^workspace/runtime/workspaces/[^/]+/local_store/files/', folded)):
                return True
        elif any(fnmatchcase(folded, unicodedata.normalize('NFD', s.pattern).casefold()) for s in domain.sources):
            return True
    return False


def _declared_owner_leaf(name, relative):
    for pattern in catalog.DOMAINS[name].sources:
        if not pattern.startswith('owner/'):
            continue
        # Only single-component substitutions from the code catalog. Unimplemented template
        # shapes do not confer broader scope and a namespace key is not a physical directory.
        parts = re.split(r'(<[a-z0-9_]+>)', pattern.removeprefix('owner/'))
        allowed = ''.join(r'[^/]+' if i % 2 else re.escape(s) for i, s in enumerate(parts))
        if re.fullmatch(allowed, relative):
            return True
    return False


def _checked_relative(item, name):
    need(type(item) is Output and type(item.relative) is str and type(item.size) is int
         and item.size >= 0 and type(item.sha256) is str
         and re.fullmatch('[0-9a-f]{64}', item.sha256)
         and (item.mtime_ns is None or type(item.mtime_ns) is int and 0 <= item.mtime_ns < 2**63),
         'PLAN_INVALID', name)
    relative = item.relative
    parts = relative.split('/')
    need(all(part and part not in ('.', '..') and '\0' not in part and '\\' not in part
             and not part.casefold().startswith('.export-') for part in parts)
         and not parts[0].casefold().startswith(('owner_state.sqlite3', 'runtime.db'))
         and not parts[-1].casefold().endswith(('.db', '.sqlite3', '.sqlite', '.lock', '-wal', '-shm', '-journal')),
         'TARGET_UNSUPPORTED', name)
    need(not _legacy_target(relative), 'OVERLAP', name)
    need(_declared_owner_leaf(name, relative), 'TARGET_UNSUPPORTED', name)
    return relative


def _page(source, stage, cursor):
    name = source.watermark.domain
    try:
        page = EXPORTERS[name].page(source, stage, cursor)
    except Refusal:
        raise
    except Exception as exc:
        raise Refusal('SOURCE_UNKNOWN', name) from exc
    need(type(page) is Page and type(page.files) is tuple and len(page.files) <= state._OWNER_STATE_MAX_ENTRIES,
         'PLAN_INVALID', name)
    following = page.next_cursor
    if following is not None:
        advances = (type(following) is str and following > (cursor or '') if name in journal.DOMAINS_FROM_SEGMENTS
                    else type(following) is int and cursor < following < 2**63)
        need(advances and page.files, 'PLAN_INVALID', name)
    sized, items, h = 0, [], hashlib.sha256()
    if page.already_present:
        need(name in (*journal.RUN_DOMAINS, 'run_task') and not page.directories and page.files, 'PLAN_INVALID', name)
        journal.feed(h, ('current-loose',))
    if page.directories:
        need(name in journal.RUN_DOMAINS and page.files, 'PLAN_INVALID', name)
        journal.feed(h, page.directories)
    for item in page.files:
        relative = _checked_relative(item, name)
        # 实测同一页两件 5,033,164 B 的已存在正文造成误拒；仅给实际写出页计原 8MiB 额度。
        if not page.already_present:
            sized += item.size
            need(sized <= state._OWNER_STATE_MAX_BYTES, 'PLAN_INVALID', name)
        try:
            # 整目录退役后只剩运行日目录。计划固定这一层，放回时再核每个新建父目录的身份。
            target = '/'.join(relative.split('/')[:3]) if page.directories else relative
            with directory(source, target) as (_, chain, _check):
                items.append((item, chain))
                journal.feed(h, (asdict(item), chain))
        except (OSError, ValueError) as exc:
            raise Refusal('TARGET_UNSUPPORTED', name) from exc
    journal.feed(h, (stage, cursor, page.next_cursor))
    return items, page.next_cursor, h.hexdigest(), page.directories, page.already_present


def inventory(source, seen, *, disk_for=None):
    name = source.watermark.domain
    schedule = []
    for stage in catalog.DOMAINS[name].export_order:
        cursor, pages = 0, []
        while cursor is not None:
            items, following, digest, directories, already_present = _page(source, stage, cursor)
            for index, (item, chain) in enumerate(items):
                # Physical parent + normalized leaf, not arbitrary path text, identifies the destination.
                parts = Path(item.relative).parts
                suffix = '/'.join(parts[len(chain) - 1:])
                key = (*chain[-1], unicodedata.normalize('NFD', suffix).casefold())
                need(key not in seen, 'OVERLAP', name)
                seen.add(key)
                if disk_for is not None and not already_present:
                    disk = step_looks.once((disk_for, chain), lambda: disk_for(source.root.joinpath(*parts[:len(chain) - 1])))
                    disk.add_file(item.size)
                    if index == 0 and directories:
                        # 每页是一棵运行目录，跨导出阶段和域也只计一次。
                        for subdir in directories:
                            folder = (*chain[-1], parts[2], subdir)
                            if folder not in seen:
                                seen.add(folder)
                                disk.add_file(1)
            pages.append((cursor, following, digest, items, directories, already_present))
            cursor = following
        schedule.append((stage, pages))
    plan = journal.digest([(stage, [p[:3] for p in pages]) for stage, pages in schedule])
    return replace(source, plan=plan, db=None), schedule


@step_looks.one_step()
def count_capacity(db, owner, ticket, plan, *, raised):
    seen = set()
    for mark, active in collect(db, owner.key, ticket.epoch):
        if active:
            need(raised, 'GENERATION', mark.domain)
            source = Source(owner.path.parent, mark, db=db, count_run=plan.count_run)
            checked, _ = inventory(source, seen, disk_for=plan.disk_for)
            plan.fr_plans[checked.root, grant(checked.watermark)] = checked.capacity_plan


def _context(specs, work=None):
    from . import storage_control as control
    from .storage_export import _header

    contexts, seen = [], set()
    for spec in specs:
        with step_looks.one_step(), state._owner(spec.root) as owner:
            with control.runtime_snapshot(owner.path, readonly_shm=True) as db:
                scopes = ()
                if journal.has_rows(db):
                    (epoch,), = db.execute('SELECT epoch FROM owner_header WHERE id=1')
                    owner.state_file(state._Ticket(epoch, True))
                    scopes = collect(db, owner.key, epoch)
                    if work is not None:
                        work.extend(inventory(Source(spec.root, mark, db=db), seen) for mark, live in scopes if live)
            requested = spec.file_domains
            current = tuple(grant(mark) for mark, live in scopes if live or grant(mark) in requested)
            need(current == requested, 'WATERMARK_CHANGED',
                 next((m.domain for m, _ in scopes if grant(m) not in requested), 'unknown'))
            if not requested:
                continue
            # Includes K0's exact installed-candidate path after an interrupted rebind.
            ticket, _, raised, _ = _header(owner, spec)
            need(ticket.epoch == epoch, 'WATERMARK_CHANGED', requested[0][1])
            for mark, live in scopes:
                if live:
                    need(raised and mark.epoch == spec.epoch, 'GENERATION', mark.domain)
                if live or grant(mark) in requested:
                    contexts.append((Source(spec.root, mark), live))
    return contexts


def _page_receipt(source, index, cursor, following, page_hash):
    return f'page/{index}/{cursor}', ('done', {'next': following, 'hash': page_hash})


def _read_page(source, items, directories, already_present, *, publish=False):
    if directories:
        items = run_destinations(source, items, directories, publish=publish)
    body = None if already_present else EXPORTERS[source.watermark.domain].body
    return items, body


def _prepare_batch(source, index, pages, fence):
    receipts = []
    for cursor, following, page_hash, *plan in pages:
        key, receipt = _page_receipt(source, index, cursor, following, page_hash)
        saved = journal.get_intent(source, key)
        if saved is not None:
            need(saved == receipt, 'WATERMARK_CHANGED', source.watermark.domain)
            continue
        items, content = _read_page(source, *plan, publish=fence.check)
        for item, identity in items:
            install_output(source, item, identity, content=content, check=fence.check)
        receipts.append((key, receipt))
    return receipts


def _export_stage(source, index, stage, pages, fence):
    db, mark = source.db, source.watermark
    for group in batched(pages, 16):
        fence.check()
        need(journal.read_mark(db, mark) == source.plan, 'WATERMARK_CHANGED', mark.domain)
        with ExitStack() as folders:
            try:
                receipts = _prepare_batch(replace(source, folders=folders), index, group, fence)
            finally:
                # 中断也保全已经登记的暂名。只有正常退出才发布，全部落稳才交页面回执。
                db.commit()
            db.execute('BEGIN IMMEDIATE')
            need(journal.read_mark(db, mark) == source.plan, 'WATERMARK_CHANGED', mark.domain)
        for key, receipt in receipts:
            journal.put_intent(source, key, None, receipt)
        db.commit()
        db.execute('BEGIN IMMEDIATE')


def _verify_files(source, schedule, fence):
    name = source.watermark.domain
    try:
        for path, stamp in source.parts.items():
            need(journal.file_stamp(nofollow_fs.stat_regular_file_beneath(*path)) == stamp, 'SOURCE_UNKNOWN', name)
    except (OSError, ValueError) as exc:
        raise Refusal('SOURCE_UNKNOWN', name) from exc
    kept = nfiles = 0
    for i, (stage, pages) in enumerate(schedule):
        fence.check()
        for cursor, following, h, *plan in pages:
            key, receipt = _page_receipt(source, i, cursor, following, h)
            need(journal.get_intent(source, key) == receipt, 'INCOMPLETE', name)
            items, content = _read_page(source, *plan)
            for item, chain in items:
                with directory(source, item.relative, expected=chain) as (fd, _, _check):
                    output_key = 'file/' + journal.digest(item.relative)
                    before = journal.get_intent(source, output_key)
                    need(before is not None and type(before[1].get('attempt')) is int, 'INCOMPLETE', name)
                    if before[0] != 'done' and before[1].get('conflict'):
                        install_output(source, item, chain, content=content, check=fence.check)
                        before = journal.get_intent(source, output_key)
                    need(before[0] == 'done', 'INCOMPLETE', name)
                    kept += before[1]['attempt']
                    nfiles += 1
                    if not (observed := matches(fd, item)):
                        debt = {**before[1], 'conflict': True, 'reconciled': False}
                        journal.put_intent(source, output_key, before, ('prepared', debt))
                        raise Refusal('CONFLICT', name, relative=item.relative)
                    fence.verified_files[source.watermark.token, item] = observed
    return kept, nfiles


def _verify(source, schedule, fence, readers):
    name = source.watermark.domain
    with journal.session(source, write=True) as db:
        need(journal.read_mark(db, source.watermark) == source.plan, 'WATERMARK_CHANGED', name)
        kept, nfiles = _verify_files(replace(source, db=db), schedule, fence)
    fence.check()
    readers.check(source, catalog.DOMAINS[name], EXPORTERS[name].old_reader)
    fence.check()
    with journal.session(source, write=True) as db:
        need(journal.read_mark(db, source.watermark) == source.plan, 'WATERMARK_CHANGED', name)
        leaves = journal.leaf_seal(db, source.watermark, source.plan)
        need(leaves['count'] == nfiles, 'INCOMPLETE', name)
        saved = journal.read_intent(db, source.watermark, 'verified')
        proof = journal.verification_record(source.plan, leaves)
        need(saved is None or saved == proof, 'WATERMARK_CHANGED', name)
        if saved is None:
            journal.put_intent(replace(source, db=db), 'verified', None, proof)
    return kept


def export_domains(specs, fence, summary=None, *, capacity=None, before_readback):
    work = []
    contexts = _context(specs, work)
    # A previous invocation may have rotated an owner before the whole batch was handed off.
    # Reuse its authenticated readback only if the old reader would still see the same outputs.
    for source, active in contexts:
        if not active:
            _witness_on_disk(source, fence)
    sources = [source for source, active in contexts if active]
    if not sources:
        return
    # Complete global discovery, target collision checks and every independent H before any output.
    need(capacity is not None and capacity == {(s.root, grant(s.watermark)): s.capacity_plan for s, _ in work},
         'CAPACITY_CHANGED', sources[0].watermark.domain)
    for source, schedule in work:
        fence.check()
        journal.freeze(source, fence.check)
    for domain in order():
        group = [(source, schedule) for source, schedule in work if source.watermark.domain == domain.name]
        for i, stage in enumerate(domain.export_order):
            for source, schedule in group:
                with journal.session(source, write=True) as db:
                    _export_stage(replace(source, db=db), i, stage, schedule[i][1], fence)
    before_readback()  # All old K1a/K2a outputs must also exist before any old reader is invoked.
    with FrozenReaders() as readers:
        for source, schedule in work:
            kept = _verify(source, schedule, fence, readers)
            if summary is not None:
                summary.kept_temps += kept
    require_verified(specs, fence)


@step_looks.one_step()
def _witness_on_disk(source, fence):
    from . import storage_control as control

    mark = source.watermark

    def matches_old(item, chain):
        try:
            output = Output(**item)
        except (TypeError, ValueError) as exc:
            raise Refusal('WATERMARK_CHANGED', mark.domain) from exc
        relative = _checked_relative(output, mark.domain)
        try:
            with directory(source, relative, expected=tuple(map(tuple, chain))) as (fd, _, _):
                need(matches(fd, output, fence.verified_files.get((mark.token, output))), 'CONFLICT', mark.domain)
        except Refusal:
            raise
        except (OSError, ValueError, state.OwnerStateError) as exc:
            raise Refusal('CONFLICT', mark.domain) from exc

    fence.check()
    with state._owner(source.root) as owner, control.runtime_snapshot(owner.path, readonly_shm=True) as db:
        need(owner.key == mark.owner, 'WATERMARK_CHANGED', mark.domain)
        (epoch,), = db.execute('SELECT epoch FROM owner_header WHERE id=1')
        owner.state_file(state._Ticket(epoch, True))
        # 全部回执核完才能按持久化的名字读盘。相邻文件共用父目录。
        files = []
        need(journal.verified(db, mark, lambda item, chain: files.append((item, chain))), 'INCOMPLETE', mark.domain)
        for item, chain in sorted(files, key=lambda pair: pair[0]['relative']):
            matches_old(item, chain)
        owner.check()
    fence.check()


def require_verified(specs, fence):
    for source, _ in _context(specs):
        _witness_on_disk(source, fence)

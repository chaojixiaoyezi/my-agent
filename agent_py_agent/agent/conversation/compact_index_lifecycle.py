"""Compact 节点仓的提交 pin、可续迁移与有界回收；不以时间猜测提交链。"""
from __future__ import annotations

import hashlib
import json
from contextlib import ExitStack, contextmanager
from pathlib import Path

from .store_io import CompactEvidenceIndex, _SegmentGraph, evidence_node_store, read_evidence

_INDEX_FIELDS = ('messages', 'tools', 'scope_heads', 'readable_bases', 'checkpoint_lineage')
# 常规写入与维护只接触固定数量 checkpoint/节点，迁移继续位置保存在事务仓。
_MIGRATION_BATCH_COUNT = 128


def _stores(root, tid):
    return tuple(evidence_node_store(Path(root), ('evidence', tid, name)) for name in ('indexes', 'timeline'))


@contextmanager
def index_transaction(root, tid):
    """同一检查点在两棵索引上的连续登记，每个仓只提交一次。旧节点仓先取锁、段库后取锁，与回收同序。"""
    with ExitStack() as stack:
        for store in sorted(_stores(root, tid), key=lambda store: isinstance(store, _SegmentGraph)):
            stack.enter_context(store.batch())
        yield


def pin_checkpoint_indexes(root, row, *, committed=False):
    meta = row.get('carried_view', {})
    stores = _stores(root, row['thread_id'])
    payloads = [('payload', row[name]['ref']) for name in ('operation_evidence_ref', 'provider_compaction_ref') if row.get(name)]
    payloads.append(('copy', hashlib.sha256(row['checkpoint_id'].encode()).hexdigest() + '.checkpoint.json'))
    def validate_object(namespace, name):
        from .hamt_reachability import _Directory, _regular

        if namespace == 'payload':
            ref = next(row[field] for field in ('operation_evidence_ref', 'provider_compaction_ref')
                       if row.get(field, {}).get('ref') == name)
            data = read_evidence(root, ('evidence', row['thread_id'], name), max_bytes=ref['byte_length'])
            if data is None or hashlib.sha256(data).hexdigest() != ref['sha256']:
                raise OSError('compact payload disappeared before checkpoint publication')
            return
        directory = Path(root) / ('archive' if namespace == 'copy' else 'evidence') / row['thread_id']
        try:
            with _Directory(directory) as opened:
                if not _regular(opened.stamp(name)):
                    raise OSError('compact object disappeared before checkpoint publication')
        except FileNotFoundError:
            # 已结算副本可只在 owner 月段；读取合同核对摘要后才算仍在。
            from .store_io import read_packed_compact

            if namespace != 'copy' or read_packed_compact(Path(root), ('archive', row['thread_id'], name)) is None:
                raise OSError('compact object disappeared before checkpoint publication') from None

    stores[0].pin(row['checkpoint_id'], row['generation'], [meta.get(name) for name in _INDEX_FIELDS],
                  committed=committed, objects=payloads, object_validator=validate_object)
    stores[1].pin(row['checkpoint_id'], row['generation'], [meta.get('thread_timeline')], committed=committed)


def commit_index_checkpoint(root, thread):
    """CAS 后只登记确切获胜行；异常由调用者记为维护待恢复，不撤销原提交。"""
    from .compact_checkpoint import _cold_checkpoint

    stores = _stores(root, thread.thread_id)
    if not any(store.exists() for store in stores):
        return
    row = _cold_checkpoint(Path(root), thread.thread_id, thread.compact_checkpoint_id)
    if row is None or row['generation'] != thread.compact_generation:
        raise OSError('committed compact index checkpoint is unavailable')
    with index_transaction(root, thread.thread_id):
        pin_checkpoint_indexes(root, row, committed=True)
        for store in stores:
            if store.state('sealed_head') == row.get('previous_checkpoint_id', ''):
                store.set_state('sealed_head', row['checkpoint_id'])


def _recover_chain(work, root, thread, stores):
    from .compact_checkpoint import _cold_checkpoint

    for store in stores:
        if not store.exists():
            if not work.request.run_write(lambda: (store.set_state('sealed_head', ''), True)[1]):
                return False
    sealed = stores[0].state('sealed_head')
    # 两个命名空间必须同时覆盖同一个提交前缀；部分登记不能放行回收。
    if any(store.state('sealed_head') != sealed for store in stores):
        sealed = ''
    if sealed == thread.compact_checkpoint_id:
        return True
    saved = stores[0].state('chain_progress')
    progress = json.loads(saved) if saved else {
        'target': thread.compact_checkpoint_id, 'next': thread.compact_checkpoint_id,
        'generation': thread.compact_generation, 'sealed': sealed,
    }
    if progress['sealed'] != sealed:
        progress = {'target': thread.compact_checkpoint_id, 'next': thread.compact_checkpoint_id,
                    'generation': thread.compact_generation, 'sealed': sealed}
    count = 0
    while progress['next'] != sealed:
        if work.exhausted() or count >= _MIGRATION_BATCH_COUNT:
            return False
        current = progress['next']
        if not current:
            raise OSError('compact index migration chain is incomplete')
        row = _cold_checkpoint(root, thread.thread_id, current)
        if row is None or row['generation'] != progress['generation']:
            raise OSError('compact index migration chain is incomplete')
        # 原冷读取器核验身份、摘要及完整 source；持久地址始终只是读投影。
        work.read(len(json.dumps(row, ensure_ascii=False).encode()))
        carried = row.get('carried_view', {})
        work.read(sum(ref['ref']['byte_length'] for name in (*_INDEX_FIELDS, 'thread_timeline')
                      if (ref := carried.get(name)) is not None))
        next_progress = {**progress, 'next': row.get('previous_checkpoint_id', ''),
                         'generation': progress['generation'] - 1}

        def publish():
            with index_transaction(root, thread.thread_id):
                pin_checkpoint_indexes(root, row, committed=True)
                stores[0].set_state('chain_progress', json.dumps(next_progress))
            return True

        if not work.request.run_write(publish):
            return False
        progress = next_progress
        count += 1
        work.items += 1
    for store in stores:
        if not work.request.run_write(lambda: (store.set_state('sealed_head', progress['target']), True)[1]):
            return False
    if not work.request.run_write(lambda: (stores[0].set_state('chain_progress', ''), True)[1]):
        return False
    return progress['target'] == thread.compact_checkpoint_id


def _sweep_objects(work, root, tid, store):
    from .hamt_reachability import HAMT_SWEEP_GRACE_SECONDS, _Directory, _quarantine_one, _regular

    cutoff = work.request.now - HAMT_SWEEP_GRACE_SECONDS
    candidates = store.garbage_files(cutoff, _MIGRATION_BATCH_COUNT)
    for namespace, name in candidates:
        if work.exhausted():
            return False

        def erase_copy():
            try:
                with _Directory(root / 'archive' / tid) as directory:
                    info = directory.stamp(name)
                    if not _regular(info):
                        raise OSError('untrusted compact checkpoint copy')
                    return _quarantine_one(directory, name, info, cutoff) if info.st_mtime < cutoff else (0, 0, 0)
            except FileNotFoundError:
                return 1, 0, 0

        result = work.request.run_write(lambda: store.erase_object(namespace, name, erase_copy))
        if result is False:
            return False
        work.deleted += result[0]
        work.freed += result[1]
        work.items += 1
    return len(candidates) < _MIGRATION_BATCH_COUNT


def maintain_index_store(work, root, thread):
    """账本锁内执行；历史链只迁移一次，常规回收使用有索引的零入边队列。"""
    from .hamt_reachability import HAMT_SWEEP_GRACE_SECONDS

    stores = _stores(root, thread.thread_id)
    if not _recover_chain(work, root, thread, stores):
        return False
    for store in stores:
        if work.exhausted():
            return False
        limit = min(_MIGRATION_BATCH_COUNT, max(0, work._active_budget().max_items - work.items))
        result = work.request.run_write(lambda: store.collect(generation=thread.compact_generation,
                                                              cutoff=work.request.now - HAMT_SWEEP_GRACE_SECONDS, limit=limit))
        if result is False:
            return False
        items, deleted, freed = result
        work.items += items
        work.deleted += deleted
        work.freed += freed
    return _sweep_objects(work, root, thread.thread_id, stores[0])


def index_store_due(work, root, thread, stores):
    """只读预筛：未发现迁移或到期对象时不出生维护锁、不写游标。"""
    from types import SimpleNamespace

    from .compact_checkpoint import (
        _validate_hot_checkpoint_row,
        load_latest_committed_compact_checkpoint,
    )
    from .hamt_reachability import HAMT_SWEEP_GRACE_SECONDS, _bounded_read

    raw = _bounded_read(work, root, ('conversations', thread.thread_id + '.jsonl'))
    for line in raw.split(b'\n'):
        if line.strip():
            row = json.loads(line)
            if type(row) is not dict or row.get('thread_id') != thread.thread_id:
                raise OSError('invalid compact ledger row')
            _validate_hot_checkpoint_row(row)
    current = load_latest_committed_compact_checkpoint(SimpleNamespace(home_paths=work.request.home), thread)
    if current is None:
        raise OSError('compact checkpoint is unavailable')
    meta = current.get('carried_view', {})
    for store, fields in zip(stores, (_INDEX_FIELDS, ('thread_timeline',))):
        if not store.exists() or store.state('sealed_head') != thread.compact_checkpoint_id:
            return True
        index = CompactEvidenceIndex(root, store.parts)
        for name in fields:
            if meta.get(name) is not None:
                work.read(meta[name]['ref']['byte_length'])
                index._load(meta[name])
        if store.has_due(thread.compact_generation, work.request.now - HAMT_SWEEP_GRACE_SECONDS):
            return True
    return False

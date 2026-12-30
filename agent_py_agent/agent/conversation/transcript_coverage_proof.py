# LLM: 证明只是可丢弃的派生加速：按 checkpoint、覆盖根、热文件 dev/ino 及逐行 SHA-256 链绑定，并以覆盖全部字段
#   （含未覆盖分类与边界）的封印防单字节损坏；任一不符即整份忽略，加载回到完整选择与覆盖判定。旧版本不认识此点文件，回滚后照常全量计算，不改变任何规范文件。
# 模块用途: 在提交时冻结热转录已提交边界前各行的覆盖结论，使加载只对未覆盖行与新尾运行选择器和覆盖判定。
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
from bisect import bisect_left
from collections import OrderedDict
from itertools import chain
from pathlib import Path

from ..runtime_errors import DataCorruptionError
from .compact_evidence_segments import (
    DEFAULT_MAX_BYTES,
    PROOF_KEYS,
    seal_coverage_proof,
)
from .compact_evidence_segments import (
    PROOF_NAME as PROOF_NAME,
)
from .compact_evidence_segments import (
    PROOF_SCHEMA as PROOF_SCHEMA,
)
from .transcript_generation import follow, resident_transcripts

logger = logging.getLogger(__name__)

# 已完整校验过的证明：键(证明根, 线程) -> (证明原字节, 当时位置索引的可信代次锚点, 校验结果)；只在原字节逐字相同且
#   当前索引代次经本进程已登记纯追加接上该锚点（证明边界前各行未变）时复用，否则重新完整校验。
_VERIFIED = OrderedDict()
_VERIFIED_LOCK = threading.Lock()


def _is_legacy_proof_successor(root, thread_id, older_raw, newer_raw, legacy_index):
    """验证 1203 散件的提交事实、封印覆盖根与继承链。"""
    from .compact_checkpoint import _cold_checkpoint
    from .store_io import CompactEvidenceIndex

    older, newer = json.loads(older_raw), json.loads(newer_raw)
    previous, current = older['checkpoint_id'], newer['checkpoint_id']
    if type(previous) is not str or type(current) is not str or previous == current or not legacy_index.exists():
        return False
    old_row = _cold_checkpoint(root, thread_id, previous, fallback_hot=False)
    new_row = _cold_checkpoint(root, thread_id, current, fallback_hot=False)
    if not all(row and row.get('schema') == 'conversation_compact_checkpoint.v3' for row in (old_row, new_row)):
        return False
    old_generation, new_generation = old_row['generation'], new_row['generation']
    if type(old_generation) is not int or type(new_generation) is not int or not 0 < old_generation < new_generation:
        return False
    old_meta, new_meta = old_row['carried_view'], new_row['carried_view']
    if older['messages_root'] != old_meta['messages'] or newer['messages_root'] != new_meta['messages']:
        return False
    # 冷副本在 CAS 前写入；只有 1203 在 CAS 成功后标为 committed 的副本 pin 才能证明发表。
    name = hashlib.sha256(current.encode()).hexdigest() + '.checkpoint.json'
    with legacy_index.connection() as db:
        committed = db.execute(
            "SELECT generation FROM objects WHERE checkpoint=? AND namespace='copy' AND name=? AND committed=1",
            (current, name),
        ).fetchone()
    if committed != (new_generation,):
        return False
    if new_row['summary_base_checkpoint_id'] == previous:
        return True
    index = CompactEvidenceIndex(root, ('evidence', thread_id, 'indexes'))
    return index.get(new_meta.get('checkpoint_lineage'), previous) is True


# 函数用途: 计算一段位置条目的逐行摘要链，证明与当前热文件在该范围逐字一致。
def _row_chain(entries):
    digest = hashlib.sha256()
    for entry in entries:
        digest.update(entry.address.digest)
    return digest.hexdigest()


# LLM: 只在获胜CAS后的冷转同一消息锁内调用；覆盖结论来自本次已提交head的封印覆盖根。上一份证明经与读取相同的完整
#   校验（封印、身份、行链、未覆盖偏移）且其checkpoint被本head继承（covers_checkpoint，与冷前缀共用的继承不变式：
#   继承链上覆盖只增不减）时，其已证覆盖行仍被覆盖，只批量复核其未覆盖行与其边界后的新行；否则对边界前全部非display
#   行一次批量求交。写失败只记日志：证明缺失时加载走原完整路径，不得把派生文件故障报告成冷转或提交失败。
# 函数用途: 为热文件已提交边界前（冷转后按新热文件坐标）的行发布覆盖证明，稳态提交只为新行与未覆盖行查询覆盖。
def publish_coverage_proof(compact_root, thread, positions, end, shift, identity, coverage):
    from ..io.sqlite_scope import sqlite_connection_reuse
    from .compact_guard import ConversationCompactError
    from .store_io import write_evidence

    try:
        entries = [entry for entry in positions.entries if shift <= entry.address.offset < end]
        pending = [entry for entry in entries if not entry.is_display]
        previous = _verified_proof(Path(compact_root), thread.thread_id, positions)
        with sqlite_connection_reuse():
            if (previous is not None and previous[0]['through'] <= end
                    and coverage.covers_checkpoint(previous[0]['checkpoint_id'])):
                through, uncovered = previous[0]['through'], previous[2]
                pending = [entry for entry in pending
                           if entry.address.offset >= through or entry.address.offset in uncovered]
            covered = coverage & frozenset(entry.message_id for entry in pending)
        proof = {
            'schema': PROOF_SCHEMA, 'thread_id': thread.thread_id, 'checkpoint_id': thread.compact_checkpoint_id,
            'messages_root': coverage.reference, 'hot_identity': list(identity), 'through': end - shift,
            'rows': len(entries), 'chain_sha256': _row_chain(entries),
            'uncovered': [entry.address.offset - shift for entry in pending if entry.message_id not in covered],
        }
        proof['seal'] = seal_coverage_proof(proof)
        index = getattr(coverage, 'index', None)
        raw = (json.dumps(proof, sort_keys=True, separators=(',', ':')) + '\n').encode()
        write_evidence(Path(compact_root), ('evidence', thread.thread_id, PROOF_NAME), raw,
                       period=getattr(index, 'period', 'day'), max_bytes=getattr(index, 'max_bytes', DEFAULT_MAX_BYTES))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, DataCorruptionError, ConversationCompactError) as exc:
        logger.warning('TRANSCRIPT_COVERAGE_PROOF_SKIPPED thread=%s error_type=%s', thread.thread_id, type(exc).__name__)


# LLM: 读方与写方续接共用同一完整校验：键集/模式/线程/热文件身份/边界/行数/行链一致，封印覆盖全部字段，未覆盖偏移须为
#   边界内非display行起点且严格递增；任一不符返回None（读方回到完整选择，写方回到完整复核），绝不据坏证明省略消息。
# 函数用途: 读取并校验证明，返回证明、未覆盖条目、偏移集合与覆盖见证。
def _verified_proof(root, thread_id, index, *, timeout=5.0):
    from .message_scan import TRANSCRIPT_MAX_SEGMENT_BYTES
    from .store_io import read_evidence

    try:
        raw = read_evidence(root, ('evidence', thread_id, PROOF_NAME), max_bytes=TRANSCRIPT_MAX_SEGMENT_BYTES,
                            timeout=timeout)
    except (OSError, ValueError, sqlite3.Error):
        return None
    key = (str(root), thread_id)
    with _VERIFIED_LOCK:
        hit = _VERIFIED.get(key)
    generation = getattr(index, 'generation', None)
    if (hit is not None and raw is not None and hit[0] == raw and generation is not None
            and hit[2][0]['through'] <= index.through and follow(hit[1], generation.signature) is not None):
        return hit[2]
    result = _verify_proof_bytes(raw, thread_id, index)
    if result is not None and generation is not None:
        limit = resident_transcripts()
        with _VERIFIED_LOCK:
            _VERIFIED.pop(key, None)
            _VERIFIED[key] = (raw, generation, result)
            while len(_VERIFIED) > limit:
                _VERIFIED.popitem(last=False)
    return result


# LLM: 与原读取校验逐项相同：键集/模式/线程/热文件身份/边界/行数/行链/封印/未覆盖偏移；任一不符返回None。
# 函数用途: 对一份证明原字节做完整校验，返回(证明, 边界内条目, 未覆盖偏移集合)。
def _verify_proof_bytes(raw, thread_id, index):
    try:
        proof = json.loads(raw) if raw is not None else None
    except ValueError:
        return None
    if (type(proof) is not dict or set(proof) != PROOF_KEYS or proof['schema'] != PROOF_SCHEMA
            or proof['thread_id'] != thread_id or proof['hot_identity'] != list(index.identity)
            or type(proof['through']) is not int or not 0 <= proof['through'] <= index.through
            or type(proof['uncovered']) is not list or any(type(item) is not int for item in proof['uncovered'])
            or proof['seal'] != seal_coverage_proof({key: value for key, value in proof.items() if key != 'seal'})):
        return None
    end = bisect_left(index.entries, proof['through'], key=lambda entry: entry.address.offset)
    entries = index.entries[:end]
    boundary = entries[-1].address.offset + entries[-1].address.length if entries else 0
    if (boundary != proof['through'] or len(entries) != proof['rows']
            or _row_chain(entries) != proof['chain_sha256']):
        return None
    uncovered = frozenset(proof['uncovered'])
    pending = []
    witness = None
    for entry in entries:
        if entry.is_display:
            continue
        if entry.address.offset in uncovered:
            pending.append(entry)
        else:
            witness = entry.message_id
    if proof['uncovered'] != sorted(uncovered) or len(pending) != len(uncovered):
        return None
    return proof, tuple(pending), uncovered, witness


# LLM: 只有校验通过且根与检查点相同的证明可以跳过覆盖前缀；用其最后一个已覆盖 ID 继续核查索引。
# 函数用途: 按原顺序返回证明内未覆盖条目和证明后的追加行，证明不成立时保留原完整选择路径。
def pending_coverage_entries(coverage, thread_id, index, manifest):
    root = getattr(getattr(coverage, 'index', None), 'root', None)
    checkpoint_id = getattr(coverage, 'checkpoint_id', None)
    if root is None or not checkpoint_id:
        return index.entries
    # 同一检查点刚切走的前缀已不在热段。封印窗口含全部覆盖时，直接从热行排除已覆盖的边界。
    if manifest and manifest.get('checkpoint_id') == checkpoint_id and coverage.complete:
        return (entry for entry in index.entries if entry.message_id not in coverage.recent_set)
    # 覆盖全在内存窗口里时，没有证明也不用查段库；它只省工作，不为它排队等别的会话提交。
    verified = _verified_proof(root, thread_id, index, timeout=0 if coverage.complete else 5.0)
    if (verified is None or verified[0]['checkpoint_id'] != checkpoint_id
            or verified[0]['messages_root'] != getattr(coverage, 'reference', None)):
        return index.entries
    proof, pending, _uncovered, witness = verified
    if witness is not None and witness not in coverage:
        return index.entries
    return chain(pending, index.entries[proof['rows']:])

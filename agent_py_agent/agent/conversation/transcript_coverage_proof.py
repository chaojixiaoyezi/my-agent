# LLM: 证明只是可丢弃的派生加速：按 checkpoint、覆盖根、热文件 dev/ino 及逐行 SHA-256 链绑定，并以覆盖全部字段
#   （含未覆盖分类与边界）的封印防单字节损坏；任一不符即整份忽略，加载回到完整选择与覆盖判定。旧版本不认识此点文件，回滚后照常全量计算，不改变任何规范文件。
# 模块用途: 在提交时冻结热转录已提交边界前各行的覆盖结论，使加载只对未覆盖行与新尾运行选择器和覆盖判定。
from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from pathlib import Path

from ..runtime_errors import DataCorruptionError

logger = logging.getLogger(__name__)

PROOF_NAME = '.transcript-coverage.v1.json'
PROOF_SCHEMA = 'conversation_transcript_coverage_proof.v1'
_PROOF_KEYS = frozenset({'schema', 'thread_id', 'checkpoint_id', 'messages_root', 'hot_identity', 'through',
                         'rows', 'chain_sha256', 'uncovered', 'seal'})


# 函数用途: 计算一段位置条目的逐行摘要链，证明与当前热文件在该范围逐字一致。
def _row_chain(entries):
    digest = hashlib.sha256()
    for entry in entries:
        digest.update(entry.address.digest)
    return digest.hexdigest()


# 函数用途: 计算证明正文（封印以外全部字段）的规范SHA-256封印，使未覆盖分类、边界、行数与行链同受完整性校验。
def _seal(body):
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


# LLM: 只在获胜CAS后的冷转同一消息锁内调用；覆盖结论来自本次已提交head的封印覆盖根，对边界前全部非display行一次
#   批量求交。写失败只记日志：证明缺失时加载走原完整路径，不得把派生文件故障报告成冷转或提交失败。
# 函数用途: 为热文件已提交边界前（冷转后按新热文件坐标）的行发布覆盖证明。
def publish_coverage_proof(compact_root, thread, positions, end, shift, identity, coverage):
    from ..common.nofollow_fs import write_text_atomic_beneath
    from ..io.sqlite_scope import sqlite_connection_reuse
    from .compact_guard import ConversationCompactError

    try:
        entries = [entry for entry in positions.entries if shift <= entry.address.offset < end]
        ids = frozenset(entry.message_id for entry in entries if not entry.is_display)
        with sqlite_connection_reuse():
            covered = coverage & ids
        proof = {
            'schema': PROOF_SCHEMA, 'thread_id': thread.thread_id, 'checkpoint_id': thread.compact_checkpoint_id,
            'messages_root': coverage.reference, 'hot_identity': list(identity), 'through': end - shift,
            'rows': len(entries), 'chain_sha256': _row_chain(entries),
            'uncovered': [entry.address.offset - shift for entry in entries
                          if not entry.is_display and entry.message_id not in covered],
        }
        proof['seal'] = _seal(proof)
        write_text_atomic_beneath(Path(compact_root), ('evidence', thread.thread_id, PROOF_NAME),
                                  json.dumps(proof, sort_keys=True, separators=(',', ':')) + '\n')
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, DataCorruptionError, ConversationCompactError) as exc:
        logger.warning('TRANSCRIPT_COVERAGE_PROOF_SKIPPED thread=%s error_type=%s', thread.thread_id, type(exc).__name__)


# LLM: 封印相符、且与本次视图的 checkpoint/覆盖根、热文件身份及当前索引逐行摘要链全部一致才采用；未覆盖偏移必须是
#   边界内非display行起点且严格递增，再以一个已证覆盖ID经原`in`协议复核覆盖对象（索引读错照常抛出）。
#   读不到/坏证明一律返回空集，调用方按原路径完整选择，绝不据损坏证明省略原始消息。
# 函数用途: 返回本次选择可直接视为已覆盖（无需选择器与覆盖判定）的热文件行偏移集合。
def proven_covered_offsets(coverage, thread_id, index):
    from ..common.nofollow_fs import read_bytes_beneath
    from .message_scan import TRANSCRIPT_MAX_SEGMENT_BYTES

    root = getattr(getattr(coverage, 'index', None), 'root', None)
    checkpoint_id = getattr(coverage, 'checkpoint_id', None)
    if root is None or not checkpoint_id:
        return frozenset()
    try:
        raw = read_bytes_beneath(root, ('evidence', thread_id, PROOF_NAME), max_bytes=TRANSCRIPT_MAX_SEGMENT_BYTES)
        proof = json.loads(raw) if raw is not None else None
    except (OSError, ValueError):
        return frozenset()
    if (type(proof) is not dict or set(proof) != _PROOF_KEYS or proof['schema'] != PROOF_SCHEMA
            or proof['thread_id'] != thread_id or proof['checkpoint_id'] != checkpoint_id
            or proof['messages_root'] != getattr(coverage, 'reference', None)
            or proof['hot_identity'] != list(index.identity)
            or type(proof['through']) is not int or not 0 <= proof['through'] <= index.through
            or type(proof['uncovered']) is not list or any(type(item) is not int for item in proof['uncovered'])
            or proof['seal'] != _seal({key: value for key, value in proof.items() if key != 'seal'})):
        return frozenset()
    entries = [entry for entry in index.entries if entry.address.offset < proof['through']]
    boundary = entries[-1].address.offset + entries[-1].address.length if entries else 0
    if (boundary != proof['through'] or len(entries) != proof['rows']
            or _row_chain(entries) != proof['chain_sha256']):
        return frozenset()
    uncovered = frozenset(proof['uncovered'])
    rows = frozenset(entry.address.offset for entry in entries if not entry.is_display)
    if proof['uncovered'] != sorted(uncovered) or not uncovered <= rows:
        return frozenset()
    proven = [entry for entry in entries if not entry.is_display and entry.address.offset not in uncovered]
    if proven and proven[-1].message_id not in coverage:
        return frozenset()
    return frozenset(entry.address.offset for entry in proven)

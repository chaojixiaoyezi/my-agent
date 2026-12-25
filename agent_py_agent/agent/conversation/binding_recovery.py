"""绑定表整行丢失或读坏时，只从同一工作区已发表的会话补回。"""
from __future__ import annotations

import json
import logging
import math
from contextlib import closing

from ..common.opaque_id import is_opaque_id
from ..runtime_errors import DataCorruptionError
from ..user_space import kept_files
from ..user_space.kept_file_families import resolve_kept_dir_ref
from .models import ConversationThread
from .store_io import read_json_object_report
from .store_threads import _binding_key, _evict_binding_cache_for_path, _thread_predecessor

logger = logging.getLogger(__name__)


# 函数用途: 核对行名、本人目录和发表状态，拒绝靠缺字段或类型转换拼出地址。
def _bindings(threads, owner_id, home, name, raw):
    data = json.loads(raw.decode('utf-8'))
    if not isinstance(data, dict):
        raise ValueError('会话不是对象')
    if not data.get('channel_bindings'):
        return
    tid = data.get('thread_id')
    if (not is_opaque_id(tid, kind='thread_id') or name != tid + '.json'
            or data.get('owner_id') != owner_id or data.get('owner_home') != home):
        raise ValueError('会话编号或归属不符')
    thread = ConversationThread.from_dict(data)
    if _thread_predecessor(thread) is not None:
        published, error = threads.load_report_uncached(tid)
        if error or published != thread:
            raise ValueError('新会话未发表')
    for row in data['channel_bindings']:
        if not isinstance(row, dict) or row.get('thread_id') != tid:
            continue
        parts = row.get('channel'), row.get('channel_conversation_id'), row.get('channel_user_id')
        stamp = row.get('last_active_at')
        if (all(isinstance(part, str) and '\x1f' not in part for part in parts)
                and parts[0] and any(parts[1:]) and type(stamp) in (int, float) and math.isfinite(stamp)):
            yield _binding_key(*parts), stamp, tid


# 函数用途: 一条有范围的查询逐行读压缩正文，按绑定的活跃时间取最新，同一时刻指向不同会话就不猜。
def _scan(threads, ref, owner_id):
    prefix = ref.key_prefix
    sql = ('SELECT key, body, (SELECT changes FROM kept_families WHERE family=?) '
           'FROM kept_files WHERE family=?')
    params = (ref.family.name, ref.family.name)
    if prefix:
        sql += ' AND key>=? AND key<?'
        params += (prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1))
    winners, changes = {}, None
    with kept_files.read_connection(ref.root, scope='user') as conn, closing(conn.execute(sql, params)) as rows:
        for key, body, changes in rows:
            try:
                if not isinstance(body, bytes):
                    raise ValueError('会话正文不是字节串')
                name = key[len(prefix):]
                for entry, stamp, tid in _bindings(threads, owner_id, str(ref.root), name, ref.family.plain(body)):
                    prior = winners.get(entry)
                    if prior is None or stamp > prior[0]:
                        winners[entry] = stamp, tid
                    elif stamp == prior[0] and tid != prior[1]:
                        winners[entry] = stamp, None
            # keep: BINDING_REBUILD_SKIPPED 记录坏行的路径和原因，保留原行并继续核对其余会话。
            except (DataCorruptionError, ValueError, TypeError, KeyError, OverflowError, RecursionError) as exc:
                logger.warning('BINDING_REBUILD_SKIPPED home=%s key=%s error=%s', ref.root, key, exc)
    return {key: tid for key, (_, tid) in winners.items() if tid}, changes


# 函数用途: 扫描不持写锁，提交前在原事务里复核会话代次和索引，绝不覆盖同时建好的绑定。
def rebuild_bindings(threads, error):
    path = threads.storage.bindings_path
    directory = threads.storage.threads_dir
    ref = resolve_kept_dir_ref(directory)
    if (ref is None or not kept_files.is_writable_process() or kept_files.current_readonly_probe_connection(ref.root)[0]
            or error and error['error_type'] not in ('JSONDecodeError', 'UnicodeDecodeError', 'DataCorruptionError')):
        return {}, error
    owner_id = ref.root.relative_to(next(parent for parent in ref.root.parents if parent.name == 'owners')).as_posix()
    mapping, changes = _scan(threads, ref, owner_id)
    if changes is None:
        return {}, error
    with kept_files.transaction(ref.root, scope='user'):
        if kept_files.exists(path):
            current, issue = read_json_object_report(path, context='conversation.bindings.read')
            if not issue or not error or issue['error_type'] != error['error_type']:
                return current, issue
        if kept_files.change_token(directory) != changes:
            raise BlockingIOError(f'重建绑定时会话有变动，未写入，请重新读取 {path}')
        kept_files.write(path, json.dumps(mapping, ensure_ascii=False, sort_keys=True).encode('utf-8'))
        kept_files.after_commit(ref.root, lambda: _evict_binding_cache_for_path(str(path)), scope='user')
    logger.warning('CHANNEL_BINDINGS_REBUILT path=%s entries=%d reason=%s',
                   path, len(mapping), error['error_type'] if error else 'missing')
    return mapping, None

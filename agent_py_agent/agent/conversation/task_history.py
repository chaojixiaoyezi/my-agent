"""单页内的库内会话可以沿用完整任务列表；一旦分页，线程 JSON 仅保存有界展示窗口。

写操作必须处于线程 JSON 锁内。每页至多128项，成员定位用散列分片；
迁移先耐久保存完整旧历史，再发表线程窗口，因此中断不会丢失旧身份。
已结算监控运行的成员可能已打包进本户月段（user_space.task_record_pack）：成员原件缺失才读打包件，
打包件读不了抛 OSError（不当缺失）；改写成员（remove）照常写新散件，新散件为准。
"""
from __future__ import annotations

import hashlib
import json
from itertools import islice
from pathlib import Path

from ..common import step_looks
from ..common.json_io import write_private_json_file_atomic_unlocked
from ..common.nofollow_fs import read_bytes_beneath

# 每页任务身份上限，同时约束线程元数据展示窗口，不能随历史累计增长。
PAGE_SIZE = 128


def history_root(thread_path: Path) -> Path:
    return thread_path.parent / 'task_history' / thread_path.stem


def _read(root: Path, parts: tuple[str, ...], *, once_per_step: bool = False, unpaged: bool = False):
    # once_per_step 只给展示用；线程锁内读了要改回去的必须直接读。
    def read():
        if unpaged:
            try:
                root.lstat()
            except FileNotFoundError:  # absent: 未分页的会话尚无目录，发表首张清单时会使这个结果失效
                return None
        return read_bytes_beneath(root, parts)

    raw = step_looks.once(str(root.joinpath(*parts)), read) if once_per_step else read()
    if raw is None:
        return None
    value = json.loads(raw)
    # 所有读写入口共用manifest拒绝边界；未知版本/坏计数不能当v1继续复制或覆盖。
    if parts == ('index.json',) and (
        type(value) is not dict or type(value.get('version')) is not int or value['version'] != 1
        or type(value.get('count')) is not int or value['count'] < 0
        or ('incomplete' in value and type(value['incomplete']) is not bool)
        or ('generation' in value and (type(value['generation']) is not int or value['generation'] < 0))
        or ('copy_epoch' in value and (type(value.get('incomplete')) is not bool
            or type(value['copy_epoch']) is not str or len(value['copy_epoch']) != 32
            or any(char not in '0123456789abcdef' for char in value['copy_epoch'])))
    ):
        raise ValueError('invalid task history index schema')
    return value


# LLM: 线程记录说已经有索引，这一步里记住的却是“没有”或“还没建完”：多半是别的线程刚建好。现在再看一眼仍然这样，才照着下结论。
# 函数用途: 这个会话的历史索引清单；没建过索引的会话是 None。
def read_manifest(root: Path, thread, *, once_per_step: bool = False):
    manifest = _read(root, ('index.json',), once_per_step=once_per_step,
                     unpaged=once_per_step and thread.task_history_version == 0)
    if once_per_step and (thread.task_history_version == 1 if manifest is None else manifest.get('incomplete')):
        step_looks.forget_file(root / 'index.json')
        manifest = _read(root, ('index.json',), once_per_step=True)
    return manifest


def _member_parts(task_id: str) -> tuple[str, ...]:
    digest = hashlib.sha256(task_id.encode('utf-8')).hexdigest()
    return ('members', digest[:2], digest[2:] + '.json')


def _packed_members(root: Path, task_ids) -> dict:
    """成员原件缺失的那些，一次读本户打包件；返回 {task_id: 成员记录}。没有打包过成员的户只多一次 stat。"""
    paths = {root.joinpath(*_member_parts(task_id)): task_id for task_id in dict.fromkeys(task_ids)}
    if not paths:
        return {}
    from ..user_space import read_packed_task_files

    return {paths[path]: json.loads(found.data) for path, found in read_packed_task_files(tuple(paths)).items()}


def _read_member(root: Path, task_id: str):
    record = _read(root, _member_parts(task_id))
    return record if record is not None else _packed_members(root, (task_id,)).get(task_id)


def contains(thread_path: Path, thread, task_id: str) -> bool:
    root = history_root(thread_path)
    manifest = _read(root, ('index.json',))
    if manifest is None:
        return task_id in thread.task_ids
    return _contains_member(root, manifest, task_id)


# 函数用途: 只核对指定成员和它指向的页槽，缺页、未复制完和已移除的成员均不授予执行权。
def selected_members(thread_path: Path, thread, task_ids):
    root = history_root(thread_path)
    manifest = read_manifest(root, thread)
    if manifest is None:
        if thread.task_history_version == 1:
            raise FileNotFoundError(f"线程历史索引缺失 {root}")
        return tuple(key for key in thread.task_ids if key in task_ids)
    if manifest.get("incomplete"):
        raise ValueError(f"线程历史索引未完成 {root}")
    pages = {}
    selected = []
    for key in task_ids:
        record = _read_member(root, key)
        if not _member_visible(record, manifest, key):
            continue
        slot = record["position"]
        if type(slot) is not int or slot < 0:
            raise ValueError(f"线程任务位置无效 {root} {key}")
        number, offset = divmod(slot, PAGE_SIZE)
        if number not in pages:
            pages[number] = _read(root, ("pages", f"{number}.json"))
        rows = pages[number]
        if not isinstance(rows, list) or offset >= len(rows) or rows[offset] != key:
            raise ValueError(f"线程任务分页与成员不符 {root} {key}")
        selected.append(key)
    return tuple(selected)


def _contains_member(root, manifest, task_id, *, position=None):
    return _member_visible(_read_member(root, task_id), manifest, task_id, position=position)


def _member_visible(record, manifest, task_id, *, position=None):
    return bool(record and record['task_id'] == task_id and record['position'] < manifest['count']
                and record.get('copy_epoch') == manifest.get('copy_epoch')
                and not record.get('removed') and (position is None or record['position'] == position))


def initialize(thread_path: Path, thread) -> None:
    root = history_root(thread_path)
    if _read(root, ('index.json',)) is not None:
        return
    # 旧线程唯一一次全量迁移；空索引也须显式发表，读路径不创建文件。
    ids = tuple(dict.fromkeys((*thread.task_ids, *thread.active_task_ids)))
    for start in range(0, len(ids), PAGE_SIZE):
        write_private_json_file_atomic_unlocked(root / 'pages' / f'{start // PAGE_SIZE}.json', list(ids[start:start + PAGE_SIZE]))
        for offset, identifier in enumerate(ids[start:start + PAGE_SIZE], start):
            write_private_json_file_atomic_unlocked(root.joinpath(*_member_parts(identifier)),
                                                   {'task_id': identifier, 'position': offset})
    write_private_json_file_atomic_unlocked(root / 'index.json', {'version': 1, 'count': len(ids), 'generation': 0,
        'incomplete': getattr(thread, 'task_history_version', 0) == 1})


def add(thread_path: Path, thread, task_id: str) -> None:
    _ensure_member(thread_path, thread, task_id)


# 函数用途: 在线程锁内返回已核实或刚发表的成员，供同次更新计算近期窗口。
def _ensure_member(thread_path, thread, task_id):
    root = history_root(thread_path)
    manifest = _read(root, ('index.json',))
    if manifest is None:
        if not thread.task_ids and not thread.active_task_ids and thread.task_history_version == 0:
            # 首项直接发表非空清单。旧线程和丢过索引的线程仍沿原迁移路径核对。
            manifest = {'version': 1, 'count': 0, 'generation': 0, 'incomplete': False}
        else:
            initialize(thread_path, thread)
            manifest = _read(root, ('index.json',))
    member = _read_member(root, task_id)
    if _member_visible(member, manifest, task_id):
        return manifest, member, None
    position = manifest['count']
    page_path = root / 'pages' / f'{position // PAGE_SIZE}.json'
    page = _read(root, ('pages', page_path.name)) or []
    # 未发表尾页允许覆盖；manifest 是唯一已提交边界。
    page = page[:position % PAGE_SIZE] + [task_id]
    write_private_json_file_atomic_unlocked(page_path, page)
    member = {'task_id': task_id, 'position': position}
    if manifest.get('copy_epoch'):
        member['copy_epoch'] = manifest['copy_epoch']
    write_private_json_file_atomic_unlocked(root.joinpath(*_member_parts(task_id)), member)
    manifest = {**manifest, 'count': position + 1, 'generation': manifest.get('generation', 0) + 1}
    write_private_json_file_atomic_unlocked(root / 'index.json', manifest)
    return manifest, member, page


# 函数用途: 绑定和状态更新在同一线程锁内复用这一次的清单和成员，不跨调用保留。
def add_and_recent(thread_path, thread, task_id, link):
    from ..user_space import kept_files

    # 原版也能读写版本 0 的完整列表。只在持有这条会话的库内写事务时合并发布，
    # 随当前消息晋升的任务已在同一行登记请求，维护分页时再产生可打包成员。
    # 独立派发的待打包链接仍立即建成员。已有清单时绝不从展示窗口倒推成员。
    if (thread.task_history_version == 0 and link is not None
            and (not link.pack_origin or (thread.last_user_message_id and thread.last_user_request_id == task_id))
            and len(thread.task_ids) <= PAGE_SIZE and len(thread.active_task_ids) <= PAGE_SIZE
            and kept_files.owns_write(thread_path)):
        ids = tuple(dict.fromkeys((*thread.task_ids, *thread.active_task_ids, task_id)))
        if len(ids) <= PAGE_SIZE:
            root = history_root(thread_path)
            try:
                root.lstat()
            except FileNotFoundError:  # absent: 线程写锁内尚无分页目录，完整的第零版列表仍在会话行中
                return ids, 0
            if _read(root, ('index.json',)) is None:
                return ids, 0
    manifest, member, tail = _ensure_member(thread_path, thread, task_id)
    start = max(0, manifest["count"] - PAGE_SIZE)
    # 清理可能写完删除标记就中断，旧窗口仍记着这个编号。新任务首次入窗必须核对最近一页，
    # 只有同一任务后续改状态才沿用已展示的成员。查询和执行始终核对原件。
    displayed = frozenset()
    if tail is None and task_id in thread.task_ids and thread.task_history_version == 1 and not manifest.get("incomplete"):
        displayed = frozenset(thread.task_ids) - {task_id}
    rows, _ = _page_rows(history_root(thread_path), manifest, start, PAGE_SIZE, False, False,
                         {task_id: member}, displayed=displayed, tail=tail)
    return rows, 1


def remove(thread_path: Path, thread, task_id: str) -> None:
    initialize(thread_path, thread)
    root = history_root(thread_path)
    parts = _member_parts(task_id)
    record = _read_member(root, task_id)
    if record and record['task_id'] == task_id:
        if record.get('removed'):
            return
        write_private_json_file_atomic_unlocked(root.joinpath(*parts), {**record, 'removed': True})
        manifest = _read(root, ('index.json',))
        write_private_json_file_atomic_unlocked(root / 'index.json',
            {**manifest, 'generation': manifest.get('generation', 0) + 1})


def page(thread_path: Path, thread, *, cursor: int = 0, limit: int = PAGE_SIZE, allow_incomplete: bool = False,
         with_positions: bool = False, once_per_step: bool = False, include=None):
    """返回 (ids, next_cursor)，游标是稳定物理位置；None表示已到末尾。"""
    if type(cursor) is not int or cursor < 0 or type(limit) is not int or not 0 < limit <= PAGE_SIZE:
        raise ValueError('任务历史分页需要非负游标及1至128的页大小')
    root = history_root(thread_path)
    manifest = read_manifest(root, thread, once_per_step=once_per_step)
    if not allow_incomplete and ((manifest is None and getattr(thread, 'task_history_version', 0) == 1)
                                 or (manifest is not None and manifest.get('incomplete'))):
        raise FileNotFoundError('线程历史索引被删除，已知窗口仍可继续新任务但完整历史不可证明')
    if manifest is None:
        ids = thread.task_ids[cursor:cursor + limit]
        end = cursor + len(ids)
        if include is not None:
            ids = tuple((slot, key) if with_positions else key for slot, key in enumerate(ids, cursor) if include(key))
        elif with_positions:
            ids = tuple(enumerate(ids, cursor))
        return ids, end if end < len(thread.task_ids) else None
    return _page_rows(root, manifest, cursor, limit, with_positions, once_per_step, {}, include=include)


# 函数用途: 从同一份清单取页，已读成员仍按位置、代次和删除标记核对。
def _page_rows(root, manifest, cursor, limit, with_positions, once_per_step, known, *, displayed=(), tail=None, include=None):
    count = manifest['count']
    stop = min(count, cursor + limit)
    result = []
    position = cursor
    while position < stop:
        number = position // PAGE_SIZE
        rows = (tail if tail is not None and number == (count - 1) // PAGE_SIZE
                else _read(root, ('pages', f'{number}.json'), once_per_step=once_per_step))
        if rows is None:
            raise ValueError('任务历史分页缺失')
        end = min(stop, (number + 1) * PAGE_SIZE)
        chunk = tuple(enumerate(rows[position % PAGE_SIZE:position % PAGE_SIZE + end - position], position))
        # 先按原页号和位置裁窗，只查询调用方会使用的成员。保留原位置核对代次和删除标记。
        if include is not None:
            chunk = tuple(pair for pair in chunk if include(pair[1]))
        records = {key: known[key] if key in known else _read(root, _member_parts(key), once_per_step=once_per_step)
                   for _, key in chunk if key not in displayed}
        missing = [identifier for identifier, record in records.items() if record is None]
        if missing:
            records.update(_packed_members(root, missing))
        for slot, identifier in chunk:
            if identifier in displayed or _member_visible(records.get(identifier), manifest, identifier, position=slot):
                result.append((slot, identifier) if with_positions else identifier)
        position = end
    return tuple(result), stop if stop < count else None


def iter_all(thread_path: Path, thread):
    """仅显式历史导出/维护使用；常规查询调用page或contains。"""
    cursor = 0
    while cursor is not None:
        rows, cursor = page(thread_path, thread, cursor=cursor)
        yield from rows


def window(thread, task_id: str, *, active: bool):
    active_ids = tuple(dict.fromkeys((*thread.active_task_ids, task_id))) if active else tuple(
        value for value in thread.active_task_ids if value != task_id)
    recent = tuple(dict.fromkeys((*thread.task_ids, task_id)))[-PAGE_SIZE:]
    return tuple(dict.fromkeys((*recent, *active_ids))), active_ids


def recent(thread_path: Path, thread):
    manifest = _read(history_root(thread_path), ('index.json',))
    if manifest is None:
        return thread.task_ids[-PAGE_SIZE:]
    count = manifest['count']
    rows, _ = page(thread_path, thread, cursor=max(0, count - PAGE_SIZE), allow_incomplete=True)
    return rows


def member_paths(thread_path: Path):
    """显式会话归档收集分页家族，不移动锁文件。"""
    root = history_root(thread_path)
    manifest = _read(root, ('index.json',))
    if manifest is None:
        return
    yield root / 'index.json'
    for number in range((manifest['count'] + PAGE_SIZE - 1) // PAGE_SIZE):
        yield root / 'pages' / f'{number}.json'
        rows = _read(root, ('pages', f'{number}.json'))
        if rows is None:
            raise ValueError('任务历史分页缺失')
        for identifier in rows:
            yield root.joinpath(*_member_parts(identifier))


def append_copy_window(thread_path: Path, identifiers, *, should_stop):
    """目标线程锁内追加一页范围；成员先写，页和manifest随后发表，返回已消费前缀长度。"""
    root = history_root(thread_path)
    manifest = _read(root, ('index.json',))
    if not manifest or not manifest.get('incomplete') or not manifest.get('copy_epoch'):
        raise ValueError('task history copy is not prepared')
    identifiers = tuple(islice(identifiers, PAGE_SIZE + 1))
    position = manifest['count']
    if len(identifiers) > PAGE_SIZE - position % PAGE_SIZE:
        raise ValueError('task history copy window crosses page boundary')
    page_path = root / 'pages' / f'{position // PAGE_SIZE}.json'
    rows = (_read(root, ('pages', page_path.name)) or [])[:position % PAGE_SIZE]
    consumed, added = 0, 0
    for identifier in identifiers:
        if should_stop():
            break
        # 上片页已发表但handoff续点尚未写时，准确成员位置允许幂等重放。
        if not _contains_member(root, manifest, identifier):
            write_private_json_file_atomic_unlocked(root.joinpath(*_member_parts(identifier)),
                {'task_id': identifier, 'position': position + added, 'copy_epoch': manifest['copy_epoch']})
            rows.append(identifier)
            added += 1
        consumed += 1
    if added:
        write_private_json_file_atomic_unlocked(page_path, rows)
        write_private_json_file_atomic_unlocked(root / 'index.json',
            {**manifest, 'count': position + added, 'generation': manifest.get('generation', 0) + 1})
    return consumed

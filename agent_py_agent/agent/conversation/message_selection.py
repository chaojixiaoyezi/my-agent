# LLM: 进程内位置索引只是原canonical文件的可丢弃投影；旧前缀逐字节校验，selector不能授予覆盖或修改缓存。
# 模块用途: 按推导容量与字节预算缓存位置索引，惰性复制选择字段，并共用首地址和逐行错误。
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import threading
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from itertools import chain
from pathlib import Path
from types import MappingProxyType

from ..common.cache_freshness import cache_stat_signature
from ..runtime_errors import DataCorruptionError
from .compact_guard import ConversationCompactError, raise_if_compact_interrupted
from .display_checkpoint import is_display_checkpoint
from .message_replay import (
    MessageRowAddress,
    MessageSnapshotRows,
    replay_source_changed,
    replay_through_current_layout,
    transcript_layout_advanced,
)
from .message_scan import (
    TRANSCRIPT_ROTATE_BYTES,
    TranscriptColdSegmentMissing,
    TranscriptReader,
    _dedupe_tail_anchor,
    _message_from_line,
    _validate_boundary,
    locked_transcript_path,
    manifest_absent_in_settled_dir,
    message_source_changed,
    transcript_manifest,
)
from .models import MessageLogEntry
from .store_io import ImmutableIndexNodeMissing, json_row, jsonl_error
from .transcript_generation import ctime_settled, follow, observe
from .transcript_position_index import load_positions, persist_positions

try:
    from ..common import cache_capacity
except ImportError:
    cache_capacity = None

logger = logging.getLogger(__name__)

MessageSelectorFactory = Callable[[Mapping[str, int]], Callable[[MessageLogEntry], bool]]

_POSITION_CACHE = OrderedDict()
_POSITION_CACHE_LOCK = threading.Lock()
# 消息物理位置缓存最多保留的行索引条数。
_POSITION_CACHE_MAX_ENTRIES = 131072
# 消息物理位置缓存可保留的累计估算字节上限。
_POSITION_CACHE_MAX_BYTES = 16 * 1024 * 1024
# 单个消息位置索引可累计保留的轻量字段字节上限，正文仍按需读取。
_LIGHT_FIELDS_MAX_BYTES = 128 * 1024
# 消息物理位置缓存最多保留的底层会话文件个数上限。
_POSITION_CACHE_MAX_FILES = 512
_UNSET = object()


# LLM: 只存原行身份/字节证据及有界非正文投影；大元数据和正文由代理按需读取，不截断字段。
# 类用途: 保存同一行的物理行号、消息身份、地址及可选轻量字段。
@dataclass(frozen=True, slots=True)
class _Position:
    line_number: int
    message_id: str
    thread_id: str
    address: MessageRowAddress
    row: MessageLogEntry | None
    is_display: bool
    has_content: bool = False


# LLM: prefix_digest覆盖全部空白/坏行原字节，errors含物理行号；by_id只报告目标之前错误，selection拒绝全部错误。
#   hasher是through处的SHA-256状态（只copy续用、不原地更新）；generation是可信代次锚点，None表示下次仍须完整重哈希；
#   persisted只记派生位置索引点文件的续写进度(字节数, 覆盖边界, 行数)，不是规范状态。
# 类用途: 保存已验证前缀及尾锚，不保留正文。
@dataclass(frozen=True, slots=True)
class _PositionIndex:
    identity: tuple[int, int]
    through: int
    digest: bytes
    anchor: tuple[int, bytes]
    entries: tuple[_Position, ...]
    by_id: dict[str, _Position]
    errors: tuple[tuple[int, dict, bool], ...]
    lines: int
    size_bytes: int
    light_bytes: int
    hasher: object = None
    generation: object = None
    persisted: tuple | None = None
    validated: dict[str, Mapping[str, int]] = field(default_factory=dict, compare=False)


# LLM: 必须在调用方冻结的范围内分块核对；不解析JSON，不信任仅尾锚，短读视为中途改写。
# 函数用途: 计算完整前缀SHA256，可复用hasher状态继续增量扫描。
def _prefix_hasher(handle, through: int):
    digest = hashlib.sha256()
    handle.seek(0)
    remaining = through
    while remaining:
        raw = handle.read(min(65536, remaining))
        if not raw:
            raise _selection_source_changed("")
        digest.update(raw)
        remaining -= len(raw)
    return digest


# LLM: 只在索引持可信代次锚点、当前代次经本进程已登记纯追加接上它、且其边界前64KiB尾锚一致时放行；不读前缀正文。
#   任一不符返回None，调用方必须回到完整前缀重哈希（原合同），不得据此跳过校验。
# 函数用途: 判断索引已验证前缀在当前代次下是否可直接沿用，返回当前代次锚点。
def _settled_generation(handle, index, signature):
    if index.hasher is None:
        return None
    generation = follow(index.generation, signature)
    if generation is None or _dedupe_tail_anchor(handle, index.through) != index.anchor:
        return None
    return generation


# LLM: 与_prefix_hasher同为[0, through)的SHA-256；可信代次接得上时由索引状态续哈希[index.through, through)新字节，
#   否则完整重哈希。短读视为选择期间来源改写。
# 函数用途: 以O(新字节)代价求选择期间复核所需的前缀摘要。
def _source_digest(handle, through, index):
    stat = os.fstat(handle.fileno())
    if (index is None or index.through > through or (stat.st_dev, stat.st_ino) != index.identity
            or _settled_generation(handle, index, cache_stat_signature(stat)) is None):
        return _prefix_hasher(handle, through).digest()
    digest = index.hasher.copy()
    handle.seek(index.through)
    remaining = through - index.through
    while remaining:
        raw = handle.read(min(65536, remaining))
        if not raw:
            raise _selection_source_changed("")
        digest.update(raw)
        remaining -= len(raw)
    return digest.digest()


# LLM: 选择器收到MessageLogEntry子类，所有字段保持原值；正文及超大metadata按原行hash读回，不以空串代替正文。
# 类用途: 延迟物化大字段，让完整身份表就绪后筛选无需再次解析整份历史。
class _SelectionRow(MessageLogEntry):
    # LLM: 仅绑定地址与描述符；首个字段访问才复制轻量行，predicate不读字段时零deepcopy。
    # 函数用途: 建立与原消息兼容的惰性代理，不提前复制缓存的嵌套metadata。
    def __init__(self, handle, position: _Position):
        object.__setattr__(self, "_handle", handle)
        object.__setattr__(self, "_position", position)
        object.__setattr__(self, "_loaded", None)
        object.__setattr__(self, "_light", _UNSET)

    # LLM: 首次访问复制轻量投影以隔离嵌套修改；正文仍核原行hash，缓存仅限本次predicate。
    # 函数用途: 按需提供完整字段，并保证选择器修改不会污染进程索引。
    def __getattribute__(self, name):
        if name not in MessageLogEntry.__dataclass_fields__:
            return object.__getattribute__(self, name)
        position = object.__getattribute__(self, "_position")
        if name == "content" and position.has_content and position.row is not None:
            return position.row.content
        row = object.__getattribute__(self, "_light")
        if row is _UNSET:
            row = copy.deepcopy(position.row) if position.row is not None else None
            object.__setattr__(self, "_light", row)
        if row is not None and (name != "content" or position.has_content):
            return getattr(row, name)
        loaded = object.__getattribute__(self, "_loaded")
        if loaded is None:
            handle = object.__getattribute__(self, "_handle")
            handle.seek(position.address.offset)
            raw = handle.read(position.address.length)
            if hashlib.sha256(raw).digest() != position.address.digest:
                raise _selection_source_changed(position.thread_id)
            loaded = MessageLogEntry.from_dict(json.loads(raw))
            object.__setattr__(self, "_loaded", loaded)
        return getattr(loaded, name)

    # LLM: 延迟代理与普通MessageLogEntry按原字段值比较；比较触及正文时仍走原行hash读取，不比较代理内部状态。
    # 函数用途: 保持选择器用消息值相等判断时的原有语义。
    def __eq__(self, other):
        if not isinstance(other, MessageLogEntry):
            return NotImplemented
        return all(getattr(self, name) == getattr(other, name) for name in MessageLogEntry.__dataclass_fields__)


# LLM: 一条原行只解析一次；JSON错误与model错误分开，by_id不因别的行model错误改变旧读取合同。
# 函数用途: 把原行转为轻量位置记录，坏行记账供各入口按原语义解释。
def _position_line(path, raw, number, offset, errors, light_remaining):
    address = MessageRowAddress(offset, len(raw), hashlib.sha256(raw).digest())
    try:
        text = raw.decode("utf-8")
        if not text.strip():
            return None, 0
        value, error = json_row(text, context="conversation.messages.by_id", path=path, line_number=number)
        if error is not None:
            errors.append((number, error, False))
            return None, 0
        message_id = str(value.get("message_id") or "")
        try:
            row = MessageLogEntry.from_dict(value)
        except Exception as exc:
            errors.append((number, jsonl_error(exc, "conversation.messages.by_id", path=path, line_number=number), True))
            return _Position(number, message_id, str(value.get("thread_id") or ""), address, None, False), 128
        base_size = 256 + len(message_id.encode("utf-8", "surrogatepass")) + len(row.thread_id)
        light_limit = min(4096, light_remaining - base_size)
        light, light_size, has_content = None, 0, False
        # 轻量字段加速选择器与同句投影；4 KiB 以内的普通短行在 128 KiB 预算内直接保留完整不可变对象，避免同句重读磁盘。
        if 256 + len(message_id) <= light_limit and len(raw) - len(row.content) <= 4096:
            estimate = len(repr(row.metadata).encode("utf-8", "surrogatepass")) + 256 + len(message_id)
            content_bytes = len(row.content.encode("utf-8", "surrogatepass"))
            if len(raw) <= 4096 and estimate + content_bytes <= light_limit:
                light, light_size, has_content = row, estimate + content_bytes, True
            elif estimate <= light_limit:
                light, light_size = replace(row, content=""), estimate
        position = _Position(
            number, message_id, row.thread_id, address, light, is_display_checkpoint(row), has_content,
        )
        return position, base_size + light_size
    except UnicodeError as exc:
        errors.append((number, jsonl_error(exc, "conversation.messages.by_id", path=path, line_number=number), False))
        return None, 0


# LLM: dev/ino绑定且完整旧前缀改变即重建；LRU锁内无I/O，文件数与行数按常驻容量推导，仍受16MiB预算约束。
#   缓存代次可信且经本进程已登记纯追加接到当前代次（尾锚一致）时不重哈希旧前缀，只解析/续哈希新尾；否则完整重哈希旧前缀。
# 函数用途: 单遍解析新增字节，保留轻量地址和物理行号，供选择和精确ID定位共用。
def message_position_index(
    path: Path,
    through: int,
    interrupt_check=None,
    *,
    message_locked=False,
    publish_positions=True,
    hot_handle=None,
) -> _PositionIndex:
    scope = nullcontext(hot_handle) if hot_handle is not None else path.open("rb")
    with scope as handle:
        stat = os.fstat(handle.fileno())
        identity = stat.st_dev, stat.st_ino
        if hot_handle is not None and _file_identity(path) != identity:
            raise _selection_source_changed("", "canonical message source changed during selection")
        signature = cache_stat_signature(stat)
        settled = ctime_settled(signature)
        _validate_boundary(handle, through, stat.st_size)
        with _POSITION_CACHE_LOCK:
            cached = _POSITION_CACHE.get(identity)
        digest, start, generation, by_id = hashlib.sha256(), 0, None, {}
        entries, errors, number, size, light_bytes = [], [], 0, 0, 0
        if cached is not None and cached.through <= through:
            generation = _settled_generation(handle, cached, signature)
            if generation is not None:
                needs_publish = (publish_positions and through >= TRANSCRIPT_ROTATE_BYTES
                                 and not cached.errors and cached.lines == len(cached.entries)
                                 and (cached.persisted is None or cached.persisted[1] < through))
                if cached.through == through and not needs_publish:
                    with _POSITION_CACHE_LOCK:
                        if _POSITION_CACHE.get(identity) is cached:
                            _POSITION_CACHE.move_to_end(identity)
                    return cached
                digest = cached.hasher.copy()
            else:
                digest = _prefix_hasher(handle, cached.through)
            if generation is not None or (digest.digest() == cached.digest
                                          and _dedupe_tail_anchor(handle, cached.through) == cached.anchor):
                start, entries, errors = cached.through, list(cached.entries), list(cached.errors)
                number, size = cached.lines, cached.size_bytes
                light_bytes, by_id, persisted = cached.light_bytes, dict(cached.by_id), cached.persisted
            else:
                digest = hashlib.sha256()
        reused = len(entries)
        if not start:
            persisted = None
            if through >= TRANSCRIPT_ROTATE_BYTES:
                digest, start, number, size, persisted = _load_persisted_positions(path, handle, identity, through,
                                                                                   entries)
        handle.seek(start)
        while handle.tell() < through:
            raise_if_compact_interrupted(interrupt_check)
            offset = handle.tell()
            raw = handle.readline(through - offset)
            if not raw.endswith(b"\n"):
                raise _selection_source_changed("", "canonical transcript truncated during source scan")
            digest.update(raw)
            number += 1
            position, row_size = _position_line(path, raw, number, offset, errors,
                                                _LIGHT_FIELDS_MAX_BYTES - light_bytes)
            if position is not None:
                if position.row is not None:
                    light_bytes += row_size
                entries.append(position)
                size += row_size
        for item in entries[reused:]:
            by_id.setdefault(item.message_id, item)
        if generation is None:
            generation = observe(signature, settled)
        if publish_positions and through >= TRANSCRIPT_ROTATE_BYTES and not errors and number == len(entries):
            persisted = _persist_positions(path, identity, entries, through, digest, persisted, signature,
                                           message_locked=message_locked)
        result = _PositionIndex(identity, through, digest.digest(), _dedupe_tail_anchor(handle, through),
                                tuple(entries), by_id, tuple(errors), number, size, light_bytes, digest, generation,
                                persisted)
    with _POSITION_CACHE_LOCK:
        _POSITION_CACHE.pop(identity, None)
        max_files = (cache_capacity.resident_owners(_POSITION_CACHE_MAX_FILES)
                     if cache_capacity is not None else _POSITION_CACHE_MAX_FILES)
        max_entries = _POSITION_CACHE_MAX_ENTRIES * max_files // _POSITION_CACHE_MAX_FILES
        if len(entries) <= max_entries and len(errors) <= 128 and size <= _POSITION_CACHE_MAX_BYTES:
            _POSITION_CACHE[identity] = result
            while (len(_POSITION_CACHE) > max_files or sum(item.size_bytes for item in _POSITION_CACHE.values())
                   > _POSITION_CACHE_MAX_BYTES):
                _POSITION_CACHE.popitem(last=False)
    return result


def note_appended_position_row(before_source, after_source, raw: bytes, row_digest: bytes, entry: MessageLogEntry) -> None:
    """本进程单次追加成功后增量续接内存位置缓存，避免下一句或同句后续步骤重读整份热转写本。"""
    if before_source is None or after_source is None:
        return
    identity = (before_source[0], before_source[1])
    with _POSITION_CACHE_LOCK:
        cached = _POSITION_CACHE.get(identity)
    if (
        cached is None
        or cached.hasher is None
        or cached.through != before_source[2]
        or cached.errors
        or after_source[:2] != identity
        or after_source[2] != before_source[2] + len(raw)
    ):
        return
    after_sig = after_source[:5]
    generation = follow(cached.generation, after_sig)
    if generation is None:
        return
    if len(raw) >= 65536:
        anchor = (after_source[2] - 65536, hashlib.blake2b(raw[-65536:], digest_size=16).digest())
    elif before_source[2] == 0:
        anchor = (0, hashlib.blake2b(raw, digest_size=16).digest())
    else:
        return
    hasher = cached.hasher.copy()
    hasher.update(raw)
    number = cached.lines + 1
    address = MessageRowAddress(before_source[2], len(raw), row_digest)
    message_id = entry.message_id
    base_size = 256 + len(message_id.encode("utf-8", "surrogatepass")) + len(entry.thread_id)
    light_remaining = _LIGHT_FIELDS_MAX_BYTES - cached.light_bytes
    light_limit = min(4096, light_remaining - base_size)
    light, light_size, has_content = None, 0, False
    if 256 + len(message_id) <= light_limit and len(raw) - len(entry.content) <= 4096:
        estimate = len(repr(entry.metadata).encode("utf-8", "surrogatepass")) + 256 + len(message_id)
        content_bytes = len(entry.content.encode("utf-8", "surrogatepass"))
        if len(raw) <= 4096 and estimate + content_bytes <= light_limit:
            light, light_size, has_content = entry, estimate + content_bytes, True
        elif estimate <= light_limit:
            light, light_size = replace(entry, content=""), estimate
    pos = _Position(number, message_id, entry.thread_id, address, light, is_display_checkpoint(entry), has_content)
    row_size = base_size + light_size
    new_entries = (*cached.entries, pos)
    new_by_id = dict(cached.by_id)
    new_by_id.setdefault(message_id, pos)
    new_size = cached.size_bytes + row_size
    new_light = cached.light_bytes + (row_size if light is not None else 0)
    updated = _PositionIndex(
        identity,
        after_source[2],
        hasher.digest(),
        anchor,
        new_entries,
        new_by_id,
        cached.errors,
        number,
        new_size,
        new_light,
        hasher,
        generation,
        cached.persisted,
    )
    with _POSITION_CACHE_LOCK:
        if _POSITION_CACHE.get(identity) is cached and new_size <= _POSITION_CACHE_MAX_BYTES:
            _POSITION_CACHE[identity] = updated
            _POSITION_CACHE.move_to_end(identity)


def cached_recent_projection(path: Path, limit: int, project, *, manifest_known_absent: bool = False):
    """若同句/本进程刚核验过完整热转写本且末端行内容已在轻量预算内，直接投影而不再重开文件。"""
    if not manifest_known_absent and not manifest_absent_in_settled_dir(path):
        if transcript_manifest(path) is not None:
            return None
    try:
        info = os.stat(path)
    except FileNotFoundError:  # absent: transcript file not created yet
        return [], []
    identity = (info.st_dev, info.st_ino)
    with _POSITION_CACHE_LOCK:
        cached = _POSITION_CACHE.get(identity)
    if (
        cached is None
        or cached.errors
        or cached.through != info.st_size
        or follow(cached.generation, cache_stat_signature(info)) is None
    ):
        return None
    selected: list[MessageLogEntry] = []
    for item in reversed(cached.entries):
        if item.is_display:
            continue
        if not item.has_content or item.row is None:
            return None
        row = replace(item.row, metadata=copy.deepcopy(item.row.metadata)) if item.row.metadata else item.row
        selected.append(row)
        if len(selected) >= limit:
            break
    return [project(row) for row in selected], []


# LLM: 持久位置索引只在一次完整前缀SHA-256与其末记录摘要相同时采用（内容级验证，不解析JSON）；行不带轻量字段，
#   选择器访问字段时按原行hash懒读，结果与逐行解析相同。不符/缺失返回空状态，调用方按原冷路径逐行解析。
# 函数用途: 冷进程从持久位置索引恢复已验证前缀，返回(hasher, 起点, 行数, 估算字节, 持久状态)。
def _load_persisted_positions(path, handle, identity, through, entries):
    loaded = load_positions(path, identity, through)
    if loaded is None:
        return hashlib.sha256(), 0, 0, 0, None
    digest = _prefix_hasher(handle, loaded.through)
    if digest.digest() != loaded.digest:
        return hashlib.sha256(), 0, 0, 0, None
    size = 0
    for number, (offset, length, row_digest, message_id, display) in enumerate(loaded.rows, 1):
        entries.append(_Position(number, message_id, loaded.thread_id,
                                 MessageRowAddress(offset, length, row_digest), None, display))
        size += 256 + len(message_id.encode("utf-8", "surrogatepass")) + len(loaded.thread_id)
    persisted = (loaded.size if loaded.clean else None, loaded.through, len(loaded.rows))
    return digest, loaded.through, loaded.lines, size, persisted


# LLM: 只持久化首尾相接、无空行/坏行、单一线程身份的前缀；已有干净持久状态时只校验并追加新行（O(新行)），
#   否则整份重写一次。派生写失败不影响本次结果。
# 函数用途: 把本次位置索引写入/续写持久位置索引，返回新的持久状态。
def _persist_positions(path, identity, entries, through, digest, persisted, signature, *, message_locked):
    if not entries or (persisted is not None and persisted[1] == through):
        return persisted
    thread_id = entries[0].thread_id
    done = persisted[2] if persisted is not None and persisted[0] is not None else 0
    if done > len(entries) or (done and entries[done - 1].address.offset + entries[done - 1].address.length
                               != persisted[1]):
        persisted, done = None, 0
    end = entries[done - 1].address.offset + entries[done - 1].address.length if done else 0
    for item in entries[done:]:
        if item.address.offset != end or item.thread_id != thread_id or not item.message_id:
            return persisted
        end += item.address.length
    if end != through:
        return persisted
    rows = [(item.address.offset, item.address.length, item.address.digest, item.message_id, item.is_display)
            for item in entries[done:]]
    return persist_positions(path, identity, thread_id, rows, through, len(entries), digest.hexdigest(),
                             persisted if done else None, signature, message_locked=message_locked)


# LLM: 边界三元组（热inode/完整尾界/清单）读不一致或尾界读失败时，在冷转写方持有的同一把消息写锁下重读一致边界；
#   选择期间失败则同锁复核布局：hot_base未前进即原代次真实变化/损坏，原错误（带结构化字段）照常上抛；已被合法冷转
#   推进时按锁内新边界对同一视图重选一次（覆盖视图走新热尾，未覆盖视图走冷热完整回退，均为原视图的一致快照）。
#   重选期间布局再次前进则以既有COMPACT_SOURCE_CHANGED有界结束；全程只读本地字节，不重放模型或工具工作。
# 函数用途: 用增量索引筛选非display地址，保留损坏、范围和取消合同，并把合法冷转与来源损坏区分开。
def select_message_snapshot(
    messages, thread_id: str, *, selector_factory: MessageSelectorFactory | None = None,
    exclude_message_ids: frozenset[str] = frozenset(),
    exclude_through_message_ids: tuple[str, ...] = (), retain_limit: int = 0, interrupt_check=None,
    publish_positions: bool = True,
) -> MessageSnapshotRows:
    from . import message_scan as scan_mod
    from .store_messages import MessageStore

    path = messages.storage.message_path(thread_id)
    fast_boundary = isinstance(messages, MessageStore) and "complete_offset_report" not in messages.__dict__
    reader = None
    if fast_boundary:
        identity = _file_identity(path)
        manifest = scan_mod.transcript_manifest(path)
        if identity != _file_identity(path):
            boundary = _locked_snapshot_boundary(messages, thread_id, path)
        elif identity is None:
            if manifest is not None:
                err = jsonl_error(FileNotFoundError(path), "conversation.messages.snapshot", path=path)
                boundary = (None, 0, [err], manifest)
            else:
                boundary = (None, 0, [], None)
        else:
            try:
                reader = TranscriptReader(path, manifest=manifest, expected_hot_identity=identity)
            except (OSError, ValueError, TypeError, DataCorruptionError):
                boundary = _locked_snapshot_boundary(messages, thread_id, path)
            else:
                if reader.opened_source[:2] != identity or reader.manifest != manifest:
                    reader.__exit__(None, None, None)
                    reader = None
                    boundary = _locked_snapshot_boundary(messages, thread_id, path)
                else:
                    boundary = (reader.opened_source[:2], reader.end, [], reader.manifest)
    else:
        identity = _file_identity(path)
        through, errors = messages.complete_offset_report(thread_id)
        manifest = scan_mod.transcript_manifest(path)
        boundary = (identity, through, errors, manifest)
        if errors or identity != _file_identity(path):
            boundary = _locked_snapshot_boundary(messages, thread_id, path)
    try:
        try:
            return _select_at_boundary(
                path, thread_id, boundary, selector_factory, exclude_message_ids, exclude_through_message_ids,
                retain_limit, interrupt_check, publish_positions=publish_positions,
                hot_handle=reader.hot if reader is not None and boundary[3] is None else None,
            )
        finally:
            if reader is not None:
                reader.__exit__(None, None, None)
                reader = None
    except DataCorruptionError:
        advanced = _advanced_snapshot_boundary(messages, thread_id, path, boundary)
        if advanced is None:
            raise
        logger.warning("TRANSCRIPT_SELECTION_LAYOUT_ADVANCED thread=%s op=reselect", thread_id)
    try:
        return _select_at_boundary(
            path, thread_id, advanced, selector_factory, exclude_message_ids, exclude_through_message_ids,
            retain_limit, interrupt_check, publish_positions=publish_positions,
        )
    except DataCorruptionError as exc:
        if _advanced_snapshot_boundary(messages, thread_id, path, advanced) is None:
            raise
        logger.warning("TRANSCRIPT_SELECTION_LAYOUT_ADVANCED thread=%s op=source_changed", thread_id)
        raise ConversationCompactError("Compact source changed", code="COMPACT_SOURCE_CHANGED") from exc


# LLM: 与冷转写方同锁读取，锁内无冷转/追加进行，三元组属于同一布局；调用方均不持有该锁（锁不可重入）。
# 函数用途: 在消息写锁下重读热inode、完整尾界与清单，得到一致的选择边界。
def _locked_snapshot_boundary(messages, thread_id, path):
    with locked_transcript_path(path):
        identity = _file_identity(path)
        through, errors = messages.complete_offset_report(thread_id)
        manifest = transcript_manifest(path)
    return identity, through, errors, manifest


# LLM: 与重放/种子物化共用transcript_layout_advanced：只有锁内hot_base相对冻结边界前进才算合法冷转。
# 函数用途: 选择失败后在写锁下复核布局，已前进时返回新的一致边界，否则返回None。
def _advanced_snapshot_boundary(messages, thread_id, path, boundary):
    frozen = boundary[3]
    current = _locked_snapshot_boundary(messages, thread_id, path)
    latest = current[3]
    if transcript_layout_advanced(frozen['hot_base'] if frozen else 0, latest['hot_base'] if latest else 0):
        return current
    return None


# LLM: 原选择主体：边界已一致，热inode后续变化由各处复核以带字段的来源变化报告，交上层同锁判定。
# 函数用途: 在给定一致边界上按视图选择热尾或冷热完整回退快照。
def _select_at_boundary(path, thread_id, boundary, selector_factory, exclude_message_ids,
                        exclude_through_message_ids, retain_limit, interrupt_check, *, publish_positions,
                        hot_handle=None):
    identity, through, errors, manifest = boundary
    covers_checkpoint = getattr(exclude_message_ids, 'covers_checkpoint', None)
    if manifest is not None and not (callable(covers_checkpoint) and covers_checkpoint(manifest.get('checkpoint_id', ''))):
        return _select_segmented_snapshot(
            path, thread_id, selector_factory=selector_factory, exclude_message_ids=exclude_message_ids,
            exclude_through_message_ids=exclude_through_message_ids, retain_limit=retain_limit,
            interrupt_check=interrupt_check,
        )
    hot_base = manifest['hot_base'] if manifest else 0
    through -= hot_base
    if errors:
        raise OSError("conversation transcript snapshot could not be read reliably")
    if hot_handle is None and identity != _file_identity(path):
        raise _selection_source_changed(thread_id, "canonical message source changed during snapshot boundary read")
    if identity is None:
        return _empty_message_snapshot(path, thread_id, selector_factory, exclude_through_message_ids, interrupt_check)
    before_callbacks = None
    if interrupt_check is not None:
        with _POSITION_CACHE_LOCK:
            cached = _POSITION_CACHE.get(identity)
        with (nullcontext(hot_handle) if hot_handle is not None else path.open("rb")) as handle:
            before_callbacks = _source_digest(handle, through, cached)
    try:
        # 请求前台可复用已有派生索引；同步写盘留给有发布权限的调用方。
        index = message_position_index(
            path, through, interrupt_check, publish_positions=publish_positions, hot_handle=hot_handle,
        )
    except DataCorruptionError:
        if before_callbacks is not None:
            _verify_selection_source(path, identity, through, before_callbacks, thread_id=thread_id)
        raise
    if before_callbacks is not None and before_callbacks != index.digest:
        raise _selection_source_changed(thread_id)
    if interrupt_check is not None:
        _verify_selection_source(path, identity, through, index.digest, index, thread_id=thread_id)
    positions = _validated_positions(index, thread_id)
    if any(end not in positions for end in exclude_through_message_ids):
        raise OSError("legacy compact source boundary is missing from canonical history")
    covered_end = max((positions[end] for end in exclude_through_message_ids), default=-1)
    predicate = selector_factory(positions) if selector_factory is not None else None
    if selector_factory is not None:
        _verify_selection_source(path, identity, through, index.digest, index, thread_id=thread_id, hot_handle=hot_handle)
    if predicate is not None and not callable(predicate):
        raise TypeError("canonical message selector must be callable")
    selected: deque[MessageRowAddress] = deque(maxlen=retain_limit if retain_limit > 0 else None)
    from .transcript_coverage_proof import pending_coverage_entries

    entries = pending_coverage_entries(exclude_message_ids, thread_id, index, manifest)
    with (nullcontext(hot_handle) if hot_handle is not None else path.open("rb", buffering=0)) as handle:
        candidates = []
        for item in entries:
            raise_if_compact_interrupted(interrupt_check)
            if item.is_display:
                continue
            allowed = predicate(_SelectionRow(handle, item)) if predicate is not None else True
            if type(allowed) is not bool:
                raise TypeError("canonical message selector must return bool")
            if allowed and positions[item.message_id] > covered_end:
                candidates.append(item)
        raise_if_compact_interrupted(interrupt_check)
        # 覆盖判定对全部候选只做一次精确交集：索引覆盖按共享前缀批量查询，不对每个热行重走根到叶。
        covered = _covered_ids(exclude_message_ids, frozenset(item.message_id for item in candidates), interrupt_check)
        for item in candidates:
            if item.message_id not in covered:
                selected.append(item.address)
        if (identity != _file_identity(path) or index.identity != identity
                or _source_digest(handle, through, index) != index.digest):
            raise _selection_source_changed(thread_id)
    return MessageSnapshotRows(
        path, thread_id, through, identity, tuple(selected), interrupt_check, hot_base=hot_base,
    )


# 选择期间来源稳定性的不变量名：同一冻结边界内原字节须保持不变。
_STABLE_SELECTION_INVARIANT = "stable_source_during_selection"


# 函数用途: 构造带结构化字段的选择期来源变化错误，消息文本保持原合同。
def _selection_source_changed(thread_id: str, message: str = "canonical message source changed during selection"):
    return message_source_changed(thread_id, message, invariant=_STABLE_SELECTION_INVARIANT)


# LLM: 索引覆盖的批量下降逐节点回调取消检查；普通集合覆盖仍走C层交集，结果与逐个成员判定相同。
# 函数用途: 求候选ID中已被覆盖的子集，长批量查询期间及时响应用户中断。
def _covered_ids(coverage, candidates, interrupt_check):
    covered_subset = getattr(coverage, 'covered_subset', None)
    if interrupt_check is not None and callable(covered_subset):
        return covered_subset(candidates, check_cancelled=lambda: raise_if_compact_interrupted(interrupt_check))
    return coverage & candidates


# LLM: 已丢失的canonical不再要求旧锚点存在；仍执行factory/取消，回调创建来源不能重绑定空快照。
# 函数用途: 选择空历史时保留回调与拒绝语义，不创建文件或缓存。
def _empty_message_snapshot(path, thread_id, selector_factory, exclude_ends, interrupt_check):
    raise_if_compact_interrupted(interrupt_check)
    if exclude_ends:
        logger.warning("TRANSCRIPT_ABSENT_LEGACY_BOUNDARY_IGNORED thread=%s", thread_id)
    predicate = selector_factory(MappingProxyType({})) if selector_factory is not None else None
    if _file_identity(path) is not None:
        raise _selection_source_changed(thread_id)
    if predicate is not None and not callable(predicate):
        raise TypeError("canonical message selector must be callable")
    return MessageSnapshotRows(path, thread_id, 0, None, (), interrupt_check)


# LLM: 回调可能截断/替换/删除原路径，失败统一报告选择期间来源变化；合法尾追加只复核冻结前缀。
#   index可信代次经已登记纯追加接到当前代次时以元数据+尾锚代替全量重哈希，否则仍完整重哈希。
# 函数用途: 在扫描提前失败时仍按原identity/hash识别回调造成的损坏。
def _verify_selection_source(path, identity, through, digest, index=None, *, thread_id="", hot_handle=None):
    try:
        with (nullcontext(hot_handle) if hot_handle is not None else path.open("rb")) as handle:
            changed = identity != _file_identity(path) or _source_digest(handle, through, index) != digest
    except OSError as exc:
        raise _selection_source_changed(thread_id) from exc
    if changed:
        raise _selection_source_changed(thread_id)


# LLM: 仅无对象身份的JSON/UTF8坏行可跳过；model错误、跨thread、空ID及重复身份仍拒绝。
# 函数用途: 构造完整非展示身份表，供范围锚点及legacy覆盖选择。
def _validated_positions(index: _PositionIndex, thread_id: str) -> Mapping[str, int]:
    with _POSITION_CACHE_LOCK:
        cached = index.validated.get(thread_id)
    if cached is not None:
        return cached
    if any(model_only for _, _, model_only in index.errors):
        raise DataCorruptionError("invalid canonical message row", record_family="conversation.messages",
                                  invariant="decodable_message_row", record_key=f"thread:{thread_id}")
    if index.errors:
        logger.warning("JSONL_ROW_SKIPPED context=conversation.messages.select thread=%s lines=%s",
                       thread_id, ','.join(str(number) for number, _, _ in index.errors))
    positions = {}
    for item in index.entries:
        if item.thread_id != thread_id:
            raise DataCorruptionError("invalid canonical message row", record_family="conversation.messages",
                                      invariant="row_thread_identity", record_key=f"thread:{thread_id}")
        if item.is_display:
            continue
        if not item.message_id or item.message_id in positions:
            raise DataCorruptionError("canonical message identities are missing or repeated",
                                      record_family="conversation.messages", invariant="unique_message_identity",
                                      record_key=f"thread:{thread_id}")
        positions[item.message_id] = len(positions)
    result = MappingProxyType(positions)
    if not index.errors and index.entries:
        with _POSITION_CACHE_LOCK:
            result = index.validated.setdefault(thread_id, result)
    return result


# LLM: 只观察文件身份，不拥有偏移/数据解析；读取EOF前后比较它，阻止新文件借用旧边界。
# 函数用途: 保存canonical文件当前设备及inode，缺文件明确表示为空来源。
def _file_identity(path):
    try:
        stat = path.stat()
        return stat.st_dev, stat.st_ino
    except FileNotFoundError:
        return None


# LLM: 只保存原行逻辑地址、布局摘要和热inode，切片/过滤继承原冻结绑定；每次重放都验证实际原字节。
# 类用途: 在后端或scope回退时透明恢复未覆盖冷消息，不把物理热文件误当完整来源。
@dataclass(frozen=True, eq=False)
class _SegmentedMessageSnapshotRows(MessageSnapshotRows):
    layout_digest: bytes = b''

    def opened(self):
        """冷热坐标属于完整会话；每遍由下方的 TranscriptReader 核对，不绑定单个热文件。"""
        return nullcontext(self)

    # LLM: 允许同布局尾追加，不允许换布局、截短或改写；冷段核完整SHA，所选行再核自己的hash。
    #   布局被合法冷转推进（hot_base前进）时与热路径快照共用replay_through_current_layout按原虚拟坐标逐行核hash重放。
    # 函数用途: 按逻辑地址重放冷热行，正文不驻留在快照对象中。
    def __iter__(self):
        raise_if_compact_interrupted(self.interrupt_check)
        if not self.addresses:
            return
        with TranscriptReader(self.path) as reader:
            stamp = os.fstat(reader.hot.fileno())
            moved = (self.identity != (stamp.st_dev, stamp.st_ino)
                     or self.layout_digest != _layout_digest(reader.manifest))
            if not moved:
                if self.through > reader.end:
                    raise replay_source_changed(self.thread_id)
                _validate_boundary(reader, self.through, reader.end)
                for address in self.addresses:
                    raise_if_compact_interrupted(self.interrupt_check)
                    reader.seek(address.offset)
                    raw = reader.read(address.length)
                    if hashlib.sha256(raw).digest() != address.digest:
                        raise replay_source_changed(self.thread_id)
                    yield _message_from_line(raw, self.thread_id)
        if moved:
            yield from replay_through_current_layout(self, self.hot_base, 0)


# LLM: 布局只作为冻结证明，不授予覆盖；prepared读取器已经归一化为实际inode对应的旧/新布局。
# 函数用途: 将有界清单压成可复制的布局指纹。
def _layout_digest(manifest):
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode('utf-8')).digest()


# LLM: 未覆盖来源仅跳过已确认丢失的冷区间与非对象坏行；身份/内容错误仍拒绝，幸存原字节复核不省略。
# 函数用途: 为provider/scope切换恢复真实未覆盖历史，返回可反复校验的逻辑地址快照。
def _select_segmented_snapshot(path, thread_id, *, selector_factory, exclude_message_ids,
                               exclude_through_message_ids, retain_limit, interrupt_check):
    with TranscriptReader(path) as reader:
        stamp = os.fstat(reader.hot.fileno())
        identity = (stamp.st_dev, stamp.st_ino)
        layout = _layout_digest(reader.manifest)
        entries, positions, digest = [], {}, hashlib.sha256()
        gaps = []
        while reader.tell() < reader.end:
            raise_if_compact_interrupted(interrupt_check)
            offset = reader.tell()
            try:
                raw = reader.readline()
            except (TranscriptColdSegmentMissing, ImmutableIndexNodeMissing) as exc:
                end = exc.end if isinstance(exc, TranscriptColdSegmentMissing) else reader.base
                reader.seek(end)
                gaps.append((offset, end))
                logger.warning("TRANSCRIPT_COLD_LAYER_MISSING thread=%s op=select skipped_to=%s", thread_id, end)
                continue
            digest.update(raw)
            try:
                row = _message_from_line(raw, thread_id, skip_blank=True)
            except DataCorruptionError:
                try:
                    is_object = isinstance(json.loads(raw), dict)
                except (ValueError, UnicodeError):
                    is_object = False
                if is_object:
                    raise
                logger.warning("JSONL_ROW_SKIPPED context=conversation.messages.select thread=%s offset=%s",
                               thread_id, offset)
                continue
            if row is None or is_display_checkpoint(row):
                continue
            if not row.message_id or row.message_id in positions:
                raise DataCorruptionError('canonical message identities are missing or repeated',
                                          record_family="conversation.messages", invariant="unique_message_identity",
                                          record_key=f"thread:{thread_id}")
            positions[row.message_id] = len(positions)
            entries.append(MessageRowAddress(offset, len(raw), hashlib.sha256(raw).digest()))
        if gaps:
            exclude_through_message_ids = tuple(end for end in exclude_through_message_ids if end in positions)
        if any(end not in positions for end in exclude_through_message_ids):
            raise OSError('legacy compact source boundary is missing from canonical history')
        covered_end = max((positions[end] for end in exclude_through_message_ids), default=-1)
        predicate = selector_factory(MappingProxyType(positions)) if selector_factory is not None else None
        if predicate is not None and not callable(predicate):
            raise TypeError('canonical message selector must be callable')
        selected = deque(maxlen=retain_limit if retain_limit > 0 else None)
        candidates = []
        for address in entries:
            raise_if_compact_interrupted(interrupt_check)
            reader.seek(address.offset)
            raw = reader.read(address.length)
            if hashlib.sha256(raw).digest() != address.digest:
                raise _selection_source_changed(thread_id)
            row = _message_from_line(raw, thread_id)
            allowed = predicate(row) if predicate is not None else True
            if type(allowed) is not bool:
                raise TypeError('canonical message selector must return bool')
            if allowed and positions[row.message_id] > covered_end:
                candidates.append((row.message_id, address))
        covered = _covered_ids(exclude_message_ids, frozenset(message_id for message_id, _ in candidates),
                               interrupt_check)
        selected.extend(address for message_id, address in candidates if message_id not in covered)
        reader.cached = None
        if (_file_identity(path) != identity or _layout_digest(transcript_manifest(path)) != layout
                or _surviving_source_digest(reader, gaps, interrupt_check) != digest.digest()):
            raise _selection_source_changed(thread_id)
        return _SegmentedMessageSnapshotRows(path, thread_id, reader.end, identity, tuple(selected),
                                             interrupt_check, hot_base=reader.base, layout_digest=layout)


# LLM: 只跳首次扫描已确认的缺口；其它范围仍逐字节复核，复核时新增丢失或损坏不得被吞掉。
# 函数用途: 对幸存冷段和热尾做有界分块hash，保留回调后的完整来源一致性检查。
def _surviving_source_digest(reader, gaps, interrupt_check):
    if not gaps:
        return _prefix_hasher(reader, reader.end).digest()
    reader.seek(0)
    digest = hashlib.sha256()
    for start, end in chain(gaps, ((reader.end, reader.end),)):
        while reader.tell() < start:
            raise_if_compact_interrupted(interrupt_check)
            digest.update(reader.read(min(65536, start - reader.tell())))
        reader.seek(end)
    return digest.digest()


def cached_message_address(path, message_id):
    """只取原位置缓存线索，不建索引；调用者须重读同原行并核hash/身份，缓存不授予读取权。"""
    info = path.stat()
    with _POSITION_CACHE_LOCK:
        index = _POSITION_CACHE.get((info.st_dev, info.st_ino))
        position = index.by_id.get(message_id) if index is not None else None
        if position is None or any(line <= position.line_number and not model for line, _, model in index.errors):
            return None
        return position.address

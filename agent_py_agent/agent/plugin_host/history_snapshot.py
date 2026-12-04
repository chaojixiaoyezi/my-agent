"""给规范转录读口复用只读的热前缀和冷段校验证据。"""
from __future__ import annotations

import hashlib
import io
import os
from dataclasses import dataclass, field

from ..common.bounded_byte_cache import ShardedByteBudgetCache
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.nofollow_fs import (
    inspect_file_snapshot_beneath,
    open_readonly_file_beneath,
    read_bytes_snapshot_beneath,
)
from ..conversation import transcript_generation
from ..conversation.message_cursor_slice import source_stamp_is_trustworthy
from ..conversation.message_scan import (
    TRANSCRIPT_MAX_SEGMENT_BYTES,
    TranscriptReader,
    _descriptor_generation,
    _generation_anchor,
    _source_generation,
)
from ..io.cursor_cache import file_stamp
from ..runtime_errors import DataCorruptionError
from .errors import HostAPIError
from .schemas import canonical_json

# 缓存只留 SHA 上下文与文件身份。每个读取句柄最多留一个冷段 FD。
_HOT = ShardedByteBudgetCache("plugin_history_hot_proofs", max_entries=4096, max_bytes=4 * 1024 * 1024,
                             register_health=False)
_COLD = ShardedByteBudgetCache("plugin_history_cold_proofs", max_entries=16384, max_bytes=16 * 1024 * 1024,
                              register_health=False)
_LAYOUTS = ShardedByteBudgetCache("plugin_history_cold_layouts", max_entries=4096, max_bytes=4 * 1024 * 1024,
                                 register_health=False)


@dataclass
class _HotSelection:
    start: int
    size: int = 0
    digest: object = field(default_factory=hashlib.sha256)


class HistorySnapshot(TranscriptReader):
    def __init__(self, path, *, root, decode_entry, record_limit, hash_chunk, cold_buffer):
        super().__init__(path, root=root, complete_only=False)
        self.decode_entry = decode_entry
        self.record_limit = record_limit
        self.hash_chunk = hash_chunk
        self.cold_buffer = cold_buffer
        self.layout = hashlib.sha256(canonical_json(self.manifest).encode()).hexdigest()
        self.layout_key = canonical_json([os.fspath(self.path), self.layout])
        self.cold = None
        self.cold_range = (0, 0)
        self.cold_source = None
        self.selection = None
        self.continuing = False

    def __exit__(self, *exc):
        try:
            self._close_cold(verify=False)
        finally:
            super().__exit__(*exc)

    def _close_cold(self, *, verify=True):
        if self.cold is not None:
            cold, self.cold = self.cold, None
            try:
                if verify and self.cold_source is not None and _descriptor_generation(cold) != self.cold_source:
                    raise HostAPIError("CURSOR_EXPIRED", 409)
            finally:
                cold.close()

    def _key(self, sequence):
        return f"{self.layout_key}:{sequence}"

    def _parts_for(self, sequence):
        return (*self._parts, "archive", self.manifest["thread_id"], f"seg-{sequence:020d}.jsonl")

    def _inspect_cold(self, parts):
        observed = inspect_file_snapshot_beneath(self._base, parts, require_dir_fd=True)
        if observed is None:
            raise DataCorruptionError("canonical history segment is missing")
        return observed

    def _descriptor(self, sequence, *, use_cache=True):
        cached = _COLD.get(self._key(sequence)) if use_cache else None
        if cached is not None:
            return cached[0]
        try:
            descriptor = self.index.get(self.manifest.get("index"), f"segment:{sequence}")
        except FileNotFoundError as exc:
            raise DataCorruptionError("canonical history cold index is missing") from exc
        if (not isinstance(descriptor, dict) or type(descriptor.get("start")) is not int
                or type(descriptor.get("end")) is not int or not isinstance(descriptor.get("sha256"), str)
                or not 0 < descriptor["end"] - descriptor["start"] <= TRANSCRIPT_MAX_SEGMENT_BYTES
                or not 0 <= descriptor["start"] < descriptor["end"] <= self.base):
            raise DataCorruptionError("canonical history segment descriptor is invalid")
        return descriptor

    def _cold_evidence(self, sequence, descriptor, *, include_body=False):
        parts = self._parts_for(sequence)
        size = descriptor["end"] - descriptor["start"]
        key = self._key(sequence)
        observed = self._inspect_cold(parts)
        if observed.stat.st_size != size:
            raise DataCorruptionError("canonical history segment changed length")
        source = _source_generation(observed.stat, observed.changed_ns)
        stamp = source, observed.parents
        reusable = source_stamp_is_trustworthy(file_stamp(observed.stat), observed.changed_ns)
        if reusable and _COLD.get(key) == (descriptor, stamp):
            return parts, stamp, None, True
        checked = read_bytes_snapshot_beneath(self._base, parts, max_bytes=size, require_dir_fd=True)
        if (checked is None or len(checked.content) != size
                or hashlib.sha256(checked.content).hexdigest() != descriptor["sha256"]):
            raise DataCorruptionError("canonical history segment digest or length mismatches")
        with io.BytesIO(checked.content) as segment:
            while raw := segment.readline(self.record_limit + 1):
                self.decode_entry(raw, self.path.stem)
        checked_stamp = _source_generation(checked.stat, checked.changed_ns), checked.parents
        reusable = reusable and checked_stamp == stamp
        _COLD.put(key, (descriptor, checked_stamp if reusable else None), 768 + len(key))
        return parts, checked_stamp, checked.content if include_body else None, reusable

    def _cold_stamp(self, count):
        identity = hashlib.sha256()
        for sequence in range(1, count + 1):
            item = self._inspect_cold(self._parts_for(sequence))
            if not source_stamp_is_trustworthy(file_stamp(item.stat), item.changed_ns):
                return None
            stamp = _source_generation(item.stat, item.changed_ns), item.parents
            identity.update(canonical_json(stamp).encode())
        return identity.hexdigest()

    def verify_cold(self, prior):
        if self.manifest is None:
            return None
        count = self.manifest["segment_count"]
        previous = prior or _LAYOUTS.get(self.layout_key)
        if previous is not None and self._cold_stamp(count) == previous:
            return previous
        # 游标保存整组叶身份摘要。缓存淘汰不影响未变段的页间验证；
        # 身份变化时，规范索引只补读被逐出的描述符，已有证据只重算受影响段。
        identity = hashlib.sha256()
        covered, settled = 0, True
        for sequence in range(1, count + 1):
            descriptor = self._descriptor(sequence)
            if descriptor["start"] != covered:
                raise DataCorruptionError("canonical history cold coverage is not continuous")
            _, stamp, _, reusable = self._cold_evidence(sequence, descriptor)
            settled = settled and reusable
            identity.update(canonical_json(stamp).encode())
            covered = descriptor["end"]
        if covered != self.base:
            raise DataCorruptionError("canonical history cold coverage does not reach the hot boundary")
        if not settled:
            return None
        result = identity.hexdigest()
        _LAYOUTS.put(self.layout_key, result, 256 + len(self.layout_key))
        return result

    def _open_cold_at_position(self):
        self._close_cold()
        low, high = 1, self.manifest["segment_count"]
        while low <= high:
            sequence = (low + high) // 2
            descriptor = self._descriptor(sequence)
            start, end = descriptor["start"], descriptor["end"]
            if self.position < start:
                high = sequence - 1
            elif self.position >= end:
                low = sequence + 1
            else:
                # 选中的冷段沿规范索引核对实际节点。空闲校验仅检查冷段文件身份。
                current = self._descriptor(sequence, use_cache=False)
                if current != descriptor:
                    raise DataCorruptionError("canonical history cold descriptor changed")
                parts, (source, parents), body, _ = self._cold_evidence(sequence, current, include_body=True)
                if body is not None:
                    self.cold, self.cold_source = io.BytesIO(body), None
                else:
                    actual_parents = []
                    try:
                        fd = open_readonly_file_beneath(self._base, parts, directory_observations=actual_parents)
                    except FileNotFoundError as exc:
                        raise DataCorruptionError("canonical history cold segment disappeared") from exc
                    try:
                        self.cold = os.fdopen(fd, "rb", buffering=self.cold_buffer)
                    except BaseException:
                        os.close(fd)
                        raise
                    self.cold_source = source
                    if tuple(actual_parents) != parents or _descriptor_generation(self.cold) != source:
                        raise HostAPIError("CURSOR_EXPIRED", 409)
                self.cold_range = start, end
                return
        raise DataCorruptionError("canonical history cursor is outside cold segments")

    def readline(self, size=-1):
        if self.position >= self.base:
            raw = super().readline(size)
            if self.selection is not None:
                self.selection.digest.update(raw)
                self.selection.size += len(raw)
            return raw
        start, end = self.cold_range
        if self.cold is None or not start <= self.position < end:
            try:
                self._open_cold_at_position()
            except HostAPIError:
                raise
            except (OSError, DataCorruptionError):
                if self.continuing:
                    raise HostAPIError("CURSOR_EXPIRED", 409) from None
                raise
            start, end = self.cold_range
        self.cold.seek(self.position - start)
        maximum = end - self.position
        raw = self.cold.readline(maximum if size < 0 else min(size, maximum))
        if not raw:
            raise DataCorruptionError("canonical history cold segment truncated during read")
        self.position += len(raw)
        return raw

    def begin_selection(self, position):
        self.selection = _HotSelection(max(position, self.base) - self.base)

    def verify_selection(self, anchor):
        self._close_cold()
        opened = self.proof
        current = _descriptor_generation(self.hot)
        if _reusable(current, opened.source, opened.generation):
            return
        # 热文件代次不可靠时在同一次完整哈希中对照实际解码的选区。
        # 这样即使旧前缀最终被恢复，也不能发出期间读到的异版正文。
        through = anchor["byte_size"] - self.base
        prefix = _hash_prefix(self, through, selection=self.selection)
        if prefix.digest.hexdigest() != anchor["hot_sha256"]:
            raise HostAPIError("CURSOR_EXPIRED", 409)


@dataclass(frozen=True)
class _HotPrefix:
    source: tuple
    generation: object
    digest: object


def _reusable(source, previous, generation):
    return (source[5:7] == previous[5:7] and source[2] >= previous[2]
            and source[-1] is not None
            and (source[-1] % 1_000_000_000 != 0 or cache_entry_trustworthy(source[-1]))
            and (source == previous or source[2] > previous[2] and source[-1] != previous[-1])
            and transcript_generation.follow(generation, source[:5]) is not None)


def _hash_prefix(reader, through, *, start=0, prefix=None, validate=False, selection=None):
    source = _descriptor_generation(reader.hot)
    generation = _generation_anchor(source)
    if prefix is not None and not _reusable(source, prefix.source, prefix.generation):
        selection, start, prefix = _HotSelection(0, start, prefix.digest), 0, None
    digest = prefix.digest.copy() if prefix is not None else hashlib.sha256()
    selected = hashlib.sha256()
    reader.hot.seek(start)
    while (at := reader.hot.tell()) < through:
        if validate:
            block = reader.hot.readline(min(through - at, reader.record_limit + 1))
            reader.decode_entry(block, reader.path.stem)
        else:
            block = reader.hot.read(min(through - at, reader.hash_chunk))
        if not block:
            raise HostAPIError("CURSOR_EXPIRED", 409)
        digest.update(block)
        if selection is not None:
            lower = max(0, selection.start - at)
            upper = min(len(block), selection.start + selection.size - at)
            if lower < upper:
                selected.update(block[lower:upper])
    current = _descriptor_generation(reader.hot)
    if current != source and not _reusable(current, source, generation):
        raise HostAPIError("CURSOR_EXPIRED", 409)
    if selection is not None and selected.digest() != selection.digest.digest():
        raise HostAPIError("CURSOR_EXPIRED", 409)
    return _HotPrefix(source, generation, digest)


def _hot_prefix(reader, through, *, previous=None, validated=None):
    key = canonical_json([os.fspath(reader.path), reader.layout, through])
    saved = _HOT.get(key)
    current = _descriptor_generation(reader.hot)
    if saved is not None and _reusable(current, saved.source, saved.generation):
        if validated is None or saved.digest.hexdigest() == validated:
            return saved
    start, prefix = previous or (0, None)
    result = _hash_prefix(reader, through, start=start, prefix=prefix, validate=validated is None)
    if validated is not None and result.digest.hexdigest() != validated:
        raise HostAPIError("CURSOR_EXPIRED", 409)
    _HOT.put(key, result, 512 + len(key))
    return result


def prove_snapshot(reader, through, *, prior=None, cold_preverified=False):
    source = _descriptor_generation(reader.hot)
    identity = list(source[:2])
    if type(through) is not int or not reader.base <= through <= reader.end:
        raise HostAPIError("CURSOR_EXPIRED", 409)
    if prior is not None:
        old_end = prior.get("byte_size")
        if (type(old_end) is not int or not reader.base <= old_end <= through or prior.get("identity") != identity
                or prior.get("layout") != reader.layout or not isinstance(prior.get("hot_sha256"), str)):
            raise HostAPIError("CURSOR_EXPIRED", 409)
    cold_stamp = prior.get("cold_stamp") if prior is not None else None
    if prior is None or not cold_preverified:
        try:
            cold_stamp = reader.verify_cold(cold_stamp)
        except (OSError, DataCorruptionError, ValueError, TypeError, OverflowError, RecursionError):
            if prior is not None:
                raise HostAPIError("CURSOR_EXPIRED", 409) from None
            raise
    old = (_hot_prefix(reader, old_end - reader.base, validated=prior["hot_sha256"])
           if prior is not None else None)
    prefix = (old if old is not None and old_end == through else
              _hot_prefix(reader, through - reader.base,
                          previous=(old_end - reader.base, old) if old is not None else None))
    reader.proof = prefix
    reader.continuing = prior is not None
    return {"identity": identity, "layout": reader.layout, "byte_size": through, "cold_stamp": cold_stamp,
            "hot_sha256": prefix.digest.hexdigest()}

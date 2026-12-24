"""宿主调用的临时凭据投影与回合级脱敏快照；值不进入回执、持久账或环境变量。"""
from __future__ import annotations

import codecs
import hashlib
import itertools
import re
import secrets
import stat
import threading
import weakref
from collections import OrderedDict, deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, is_dataclass, replace
from pathlib import Path
from typing import Any

from ..common import step_looks
from ..common.log_redaction import (
    _CREDENTIAL_REDACTED,
    _PROTOCOL_CONTROL_KEYS,
    bind_active_credential_log_values,
    configured_secret_redaction,
    credential_echo_variants,
    redact_sensitive_output_text,
    redact_sensitive_text,
    register_active_turn_log_values,
    unregister_active_turn_log_values,
)
from ..common.mapping_types import is_structured_mapping
from ..settings.config_field_metadata import DEFAULT_TOOL_READ_MAX_CHARS
from ..settings.secret_ref import (
    HostCredentialSnapshot,
    configured_credential_snapshot,
    is_secret_ref,
    resolve_secret_ref,
)

# 宿主脱敏会处理的结果字段；封记摘要只覆盖这些字段，任何一个变化都会重新脱敏。
_REDACTED_OUTCOME_FIELDS = (
    'output', 'result_envelope', 'recommended_action', 'recovery_hint', 'host_error',
    'source_effect', 'next_action', 'component_receipts')
# 已脱敏结果上的封记属性名：保存 (快照令牌, force_default, 字段内容摘要)，不含任何凭据或其摘要。
_REDACTION_SEAL_ATTR = '_host_redaction_seal'
# 凭据快照 -> 本进程随机令牌；快照对象释放即失效，序列化后的封记在别处永远匹配不上。
_SNAPSHOT_TOKENS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_SNAPSHOT_TOKENS_LOCK = threading.Lock()
_DEFAULT_CREDENTIAL_SNAPSHOT = configured_credential_snapshot
_CREDENTIAL_REDACTED_BYTES = _CREDENTIAL_REDACTED.encode('utf-8')
_TURN_REDACTION_ATTR = '_turn_credential_redaction'
# 单回合脱敏器最多登记的原始敏感值数量上限。
_MAX_TURN_RAW_VALUES_COUNT = 256
# 单回合脱敏器累计接收的原始敏感值字节上限。
_MAX_TURN_RAW_BYTES = 512 * 1024
# 单个会话作用域内同时保留的活动回合脱敏桶上限。
_MAX_ACTIVE_TURNS_PER_SCOPE_COUNT = 64
# 进程内同时保留的活动会话脱敏作用域上限。
_MAX_ACTIVE_SCOPES_COUNT = 1024


class _CredentialSecretTuple(tuple):
    """兼容既有 tuple 接口，同时向流/结果/日志净化层标记携卡凭据变体集合。"""

    def __new__(cls, values: Iterable[str], *, credential_values: tuple[str, ...] = ()):
        instance = super().__new__(cls, values)
        instance.credential_values = tuple(v for v in dict.fromkeys(credential_values) if v)
        return instance

    def __repr__(self) -> str:
        return '_CredentialSecretTuple()'

    def __reduce__(self):
        raise TypeError('credential secret snapshot is non-serializable')


def _material_raw_values(material: object, *, secrets_only: bool = False) -> tuple[str, ...]:
    """独立原值按租约角色筛选，HTTP Basic 组合、回合脱敏和无角色材料均使用完整字段。"""
    raw_map = getattr(material, 'values', None)
    if not isinstance(raw_map, Mapping):
        return ()
    secret_fields = getattr(material, 'secret_fields', None) if secrets_only else None
    collected: list[str] = []
    users: list[str] = []
    secrets_list: list[str] = []
    for key, val in raw_map.items():
        if not isinstance(val, str) or not val:
            continue
        if secret_fields is None or key in secret_fields:
            collected.append(val)
        lowered = str(key or '').strip().lower()
        if lowered in {'username', 'user', 'account', 'login', 'email'}:
            users.append(val)
        elif lowered in {'secret', 'password', 'passwd', 'pass', 'token', 'api_key', 'access_token'}:
            secrets_list.append(val)
    for user in users:
        for sec in secrets_list:
            collected.append(f'{user}:{sec}')
    return tuple(dict.fromkeys(collected))


@dataclass(frozen=True, kw_only=True)
class HostOutputRedaction:
    snapshot: HostCredentialSnapshot = field(default_factory=HostCredentialSnapshot, repr=False)
    force_default: bool = False
    _credential_use: object | None = field(default=None, repr=False, compare=False)

    def redact(self, text: object) -> str:
        return redact_host_text(text, secret_values=self.snapshot.secret_values)

    def with_credential_values(self, values: Iterable[str]) -> HostOutputRedaction:
        return self.with_credential_variants(credential_echo_variants(values))

    def with_credential_variants(self, cred_variants: Iterable[str]) -> HostOutputRedaction:
        """合并本次已展开的凭据，避免对密文变体再次编码。"""
        existing_cred = getattr(self.snapshot.secret_values, 'credential_values', ())
        merged_cred = tuple(sorted(set(existing_cred) | set(cred_variants), key=len, reverse=True))
        if not merged_cred or merged_cred == tuple(existing_cred):
            return self
        merged_all = tuple(dict.fromkeys((*merged_cred, *self.snapshot.secret_values)))
        wrapped = _CredentialSecretTuple(merged_all, credential_values=merged_cred)
        return replace(self, snapshot=replace(self.snapshot, secret_values=wrapped))


def redact_host_text(text: object, *, secret_values: tuple[str, ...] = (), code_file: bool = False) -> str:
    value = str(text)
    cred_values = tuple(getattr(secret_values, 'credential_values', ()) or ())
    cred_set = frozenset(cred_values)
    for secret in sorted(cred_set, key=len, reverse=True):
        if secret:
            value = value.replace(secret, _CREDENTIAL_REDACTED)
    for secret in sorted(set(secret_values) - cred_set, key=len, reverse=True):
        if secret:
            value = value.replace(secret, '<redacted>')
    marker = _CREDENTIAL_REDACTED if cred_set else '<redacted>'
    with configured_secret_redaction(secret_values):
        return redact_sensitive_output_text(value, code_file=code_file, redacted_marker=marker)


@dataclass(frozen=True)
class _CompiledStreamTable:
    credential_mode: bool
    cred_set: frozenset[bytes]
    cred_secret_tuple: _CredentialSecretTuple | None
    edges: tuple[dict[int, int], ...]
    failure: tuple[int, ...]
    depth: tuple[int, ...]
    matches: tuple[int, ...]
    terminal_kind: tuple[int, ...]
    max_pattern_len: int
    pattern_re: re.Pattern[bytes] | None
    prefix_start_re: re.Pattern[bytes] | None


_COMPILED_STREAM_TABLES: OrderedDict[tuple[tuple[str, ...], tuple[str, ...]], _CompiledStreamTable] = OrderedDict()


def _compile_stream_table(distinct_values: tuple[str, ...], cred_values: tuple[str, ...]) -> _CompiledStreamTable:
    key = (distinct_values, cred_values)
    with _SNAPSHOT_TOKENS_LOCK:
        cached = _COMPILED_STREAM_TABLES.get(key)
        if cached is not None:
            _COMPILED_STREAM_TABLES.move_to_end(key)
            return cached
    credential_mode = bool(cred_values)
    cred_set = frozenset(v.encode('utf-8') for v in cred_values)
    cred_secret_tuple = (
        _CredentialSecretTuple(cred_values, credential_values=cred_values)
        if cred_values
        else None
    )
    edges: list[dict[int, int]] = [{}]
    failure = [0]
    depth = [0]
    matches = [0]
    terminal_kind: list[int] = [0]
    max_pattern_len = 0
    patterns: list[bytes] = []
    for value in distinct_values:
        encoded = value.encode('utf-8')
        patterns.append(encoded)
        max_pattern_len = max(max_pattern_len, len(encoded))
        node = 0
        for byte in encoded:
            if byte not in edges[node]:
                edges[node][byte] = len(edges)
                edges.append({})
                failure.append(0)
                depth.append(depth[node] + 1)
                matches.append(0)
                terminal_kind.append(0)
            node = edges[node][byte]
        matches[node] = max(matches[node], len(encoded))
        kind = 2 if encoded in cred_set else 1
        terminal_kind[node] = max(terminal_kind[node], kind)
    pattern_re = None
    prefix_start_re = None
    if not credential_mode and patterns:
        alternatives = b'|'.join(re.escape(value) for value in sorted(patterns, key=len, reverse=True))
        pattern_re = re.compile(b'(?=(' + alternatives + b'))')
        starts = b'|'.join(re.escape(bytes((byte,))) for byte in edges[0])
        prefix_start_re = re.compile(starts)
    if not credential_mode:
        queue = deque(edges[0].values())
        while queue:
            node = queue.popleft()
            for byte, child in edges[node].items():
                fallback = failure[node]
                while fallback and byte not in edges[fallback]:
                    fallback = failure[fallback]
                failure[child] = edges[fallback].get(byte, 0)
                matches[child] = max(matches[child], matches[failure[child]])
                queue.append(child)
    table = _CompiledStreamTable(
        credential_mode=credential_mode,
        cred_set=cred_set,
        cred_secret_tuple=cred_secret_tuple,
        edges=tuple(edges),
        failure=tuple(failure),
        depth=tuple(depth),
        matches=tuple(matches),
        terminal_kind=tuple(terminal_kind),
        max_pattern_len=max_pattern_len,
        pattern_re=pattern_re,
        prefix_start_re=prefix_start_re,
    )
    with _SNAPSHOT_TOKENS_LOCK:
        _COMPILED_STREAM_TABLES[key] = table
        _COMPILED_STREAM_TABLES.move_to_end(key)
        while len(_COMPILED_STREAM_TABLES) > _MAX_ACTIVE_SCOPES_COUNT:
            _COMPILED_STREAM_TABLES.popitem(last=False)
    return table


class HostOutputStreamRedactor:
    """仅保留最大凭据长度的尾部；输出前遮住跨块匹配，独立用于每条流。"""

    def __init__(self, *, secret_values: tuple[str, ...] = ()):
        cred_values = tuple(v for v in getattr(secret_values, 'credential_values', ()) if v)
        distinct_values = tuple(v for v in dict.fromkeys(secret_values) if v)
        table = _compile_stream_table(distinct_values, cred_values)
        self._table = table
        self._credential_mode = table.credential_mode
        self._cred_set = table.cred_set
        self._cred_secret_tuple = table.cred_secret_tuple
        self._edges = table.edges
        self._failure = table.failure
        self._depth = table.depth
        self._matches = table.matches
        self._terminal_kind = table.terminal_kind
        self._max_pattern_len = table.max_pattern_len
        self._pattern_re = table.pattern_re
        self._prefix_start_re = table.prefix_start_re
        self._state = 0
        self._pending: deque[int] = deque()
        self._regex_pending = bytearray() if self._pattern_re is not None else None
        self._regex_masked = bytearray() if self._pattern_re is not None else None
        self._aho_mode = False
        self._cred_buf = bytearray()
        self._masked_suffix = 0
        self._line = bytearray()
        self._line_limit = 65536
        self._suppress_line = False
        self._line_emitted = b''
        self._private_key = False

    def __repr__(self) -> str:
        return 'HostOutputStreamRedactor()'

    def reset_discard(self) -> None:
        """丢弃尚未公开的跨块前缀与行缓冲，绝不在 reset/重连/关闭时提前释放疑似秘密前缀。"""
        self._state = 0
        self._pending.clear()
        if self._regex_pending is not None:
            self._regex_pending.clear()
        if self._regex_masked is not None:
            self._regex_masked.clear()
        self._aho_mode = False
        self._cred_buf.clear()
        self._masked_suffix = 0
        self._line.clear()
        self._line_emitted = b''
        self._suppress_line = False
        self._private_key = False

    def _generic_feed(self, data: bytes, *, final: bool = False) -> bytes:
        # 未闭合词先保留，防止 sk-/Bearer/赋值凭据在下一块才完整成形；
        # 已确认的普通空白分隔前缀可立即展示，交互提示不必等待换行。
        output = bytearray()
        for part in data.splitlines(keepends=True):
            ended = part.endswith((b'\n', b'\r'))
            if not self._suppress_line:
                if len(part) > self._line_limit - len(self._line):
                    self._line.clear()
                    self._suppress_line = True
                    output.extend(b'<redacted-overlong-output-line>')
                else:
                    self._line.extend(part)
                    output.extend(self._project_line(complete=ended))
            if ended:
                if self._suppress_line:
                    output.extend(b'\n')
                self._line.clear()
                self._line_emitted = b''
                self._suppress_line = False
        if final and self._line:
            output.extend(self._project_line(complete=True))
            self._line.clear()
            self._line_emitted = b''
        return bytes(output)

    def _project_line(self, *, complete: bool) -> bytes:
        text = codecs.getincrementaldecoder('utf-8')(errors='replace').decode(bytes(self._line), final=complete)
        private_start = '-----BEGIN ' in text and 'PRIVATE KEY-----' in text
        marker = _CREDENTIAL_REDACTED if self._credential_mode else '<redacted>'
        if self._private_key or private_start:
            self._private_key = not ('-----END ' in text and 'PRIVATE KEY-----' in text)
            safe = '<redacted-private-key>' + ('\n' if text.endswith(('\n', '\r')) else '')
        else:
            safe = redact_sensitive_output_text(text, redacted_marker=marker)
        if not complete and safe == text:
            boundary = max((index + 1 for index, char in enumerate(text) if char.isspace()), default=0)
            # 常见无尾空格交互提示的标点不是凭据正文，保留即可交互。
            if text.endswith((':', '>', '$')):
                boundary = len(text)
            safe = safe[:boundary]
        encoded = safe.encode('utf-8')
        if not encoded.startswith(self._line_emitted):
            # 后续字符改变先前模式边界时不公开无法证明安全的续段。
            return b'\n' if complete and text.endswith(('\n', '\r')) else b''
        output = encoded[len(self._line_emitted):]
        self._line_emitted = encoded
        return output

    def _probe_trie_at(self, buf: bytearray, start: int, *, final: bool) -> tuple[int, int, bool]:
        """从 start 沿前缀树扫描，返回 (最远匹配结束下标, 匹配种类, 是否仍有未决前缀需等待更多字节)。"""
        node = 0
        best_end = -1
        best_kind = 0
        n = len(buf)
        for idx in range(start, n):
            nxt = self._edges[node].get(buf[idx])
            if nxt is None:
                return best_end, best_kind, False
            node = nxt
            t_kind = self._terminal_kind[node]
            if t_kind:
                best_end = idx + 1
                best_kind = max(best_kind, t_kind)
        still_extendable = bool(self._edges[node]) and not final
        if node != 0 and not final:
            return best_end, best_kind, (still_extendable or best_end < 0)
        return best_end, best_kind, False

    def _drain_credential_buf(self, *, final: bool) -> bytes:
        buf = self._cred_buf
        if not buf:
            return b''
        out = bytearray()
        pos = 0
        n = len(buf)
        max_span = max(65536, self._max_pattern_len * 4)
        while pos < n:
            end, kind, need_more = self._probe_trie_at(buf, pos, final=final)
            if need_more:
                break
            if end < 0:
                if final:
                    # 检查 pos 是否是某个已知秘密的未完成前缀（仅在真实前缀命中时遮蔽尾段）
                    node = 0
                    prefix_alive = True
                    for idx in range(pos, n):
                        nxt = self._edges[node].get(buf[idx])
                        if nxt is None:
                            prefix_alive = False
                            break
                        node = nxt
                    if prefix_alive and node != 0:
                        out.extend(_CREDENTIAL_REDACTED_BYTES)
                        pos = n
                        break
                out.append(buf[pos])
                pos += 1
                continue
            # 合并区间内重叠的后续秘密命中（例如 username 与 username_secret 或交叠变体）
            scan = pos + 1
            paused = False
            while scan < end and (end - pos) < max_span:
                sub_end, sub_kind, sub_more = self._probe_trie_at(buf, scan, final=final)
                if sub_more:
                    paused = True
                    break
                if sub_end > end:
                    end = sub_end
                    kind = max(kind, sub_kind)
                scan += 1
            if paused:
                break
            if kind == 2:
                out.extend(_CREDENTIAL_REDACTED_BYTES)
            else:
                out.extend(bytes(42 if b not in (10, 13) else b for b in buf[pos:end]))
            pos = end
        if pos > 0:
            del buf[:pos]
        return bytes(out)

    def _feed_pattern_redactor(self, chunk: bytes) -> bytes:
        assert self._regex_pending is not None and self._regex_masked is not None
        raw = self._regex_pending + chunk
        masked = self._regex_masked + bytearray(len(chunk))
        if self._pattern_re is not None:
            covered_until = 0
            for match in self._pattern_re.finditer(raw):
                start, end = match.span(1)
                if start < covered_until < end:
                    # 密集重叠命中交给自动机线性收敛，避免 lookahead 逐起点重复扫描长密钥。
                    return self._feed_aho_buffer(raw, masked)
                start = max(start, covered_until)
                if end > start:
                    masked[start:end] = b'\x01' * (end - start)
                    covered_until = end
        hold_count = self._suffix_prefix_length(raw)
        if hold_count > len(chunk):
            # 超长未决前缀改由自动机增量推进，避免每块重扫整段保留区。
            return self._feed_aho_buffer(raw, masked)
        safe_count = len(raw) - hold_count
        output = bytearray(raw[:safe_count])
        for index, is_masked in enumerate(masked[:safe_count]):
            if is_masked and output[index] not in (10, 13):
                output[index] = 42
        self._regex_pending = raw[safe_count:]
        self._regex_masked = masked[safe_count:]
        return self._generic_feed(bytes(output))

    def _feed_aho_buffer(self, data: bytearray, previously_masked: bytearray | None = None) -> bytes:
        self._aho_mode = True
        if self._regex_pending is not None:
            self._regex_pending.clear()
        if self._regex_masked is not None:
            self._regex_masked.clear()
        output = bytearray()
        for index, byte in enumerate(data):
            while self._state and byte not in self._edges[self._state]:
                self._state = self._failure[self._state]
            self._state = self._edges[self._state].get(byte, 0)
            self._pending.append(byte)
            if previously_masked is not None and previously_masked[index] and byte not in (10, 13):
                self._pending[-1] = 42
            matched = self._matches[self._state]
            if matched:
                start = (len(self._pending) - 1 if self._masked_suffix >= matched - 1
                         else max(0, len(self._pending) - matched))
                for pending_index in range(start, len(self._pending)):
                    if self._pending[pending_index] not in (10, 13):
                        self._pending[pending_index] = 42
                self._masked_suffix = max(matched, self._masked_suffix + 1)
            else:
                self._masked_suffix = 0
            count = len(self._pending) - self._depth[self._state]
            if count:
                output.extend(self._pending.popleft() for _ in range(count))
                self._masked_suffix = min(self._masked_suffix, len(self._pending))
        return self._generic_feed(bytes(output))

    def _suffix_prefix_length(self, raw: bytearray) -> int:
        if not raw or self._prefix_start_re is None:
            return 0
        # C 正则只枚举可作为密钥起点的位置，再用 trie 校验实际未决尾缀。
        for candidate in self._prefix_start_re.finditer(raw):
            node = 0
            start = candidate.start()
            for index in range(start, len(raw)):
                next_node = self._edges[node].get(raw[index])
                if next_node is None:
                    break
                node = next_node
            else:
                return len(raw) - start
        return 0

    def _finish_pattern_redactor(self) -> bytes:
        assert self._regex_pending is not None and self._regex_masked is not None
        raw = self._regex_pending
        masked = self._regex_masked
        tail_prefix_len = self._suffix_prefix_length(raw)
        if tail_prefix_len:
            masked[-tail_prefix_len:] = b'\x01' * tail_prefix_len
        tail = bytearray(raw)
        for index, is_masked in enumerate(masked):
            if is_masked and tail[index] not in (10, 13):
                tail[index] = 42
        self._regex_pending.clear()
        self._regex_masked.clear()
        return self._generic_feed(bytes(tail), final=True)

    def feed(self, chunk: bytes) -> bytes:
        if self._credential_mode:
            if chunk:
                self._cred_buf.extend(chunk)
            settled = self._drain_credential_buf(final=False)
            if self._cred_secret_tuple is not None:
                with configured_secret_redaction(self._cred_secret_tuple):
                    return self._generic_feed(settled, final=False)
            return self._generic_feed(settled, final=False)
        if not self._max_pattern_len:
            return self._generic_feed(chunk)
        if self._aho_mode:
            return self._feed_aho_buffer(bytearray(chunk))
        return self._feed_pattern_redactor(chunk)

    def finish(self) -> bytes:
        if self._credential_mode:
            settled = self._drain_credential_buf(final=True)
            self._cred_buf.clear()
            if self._cred_secret_tuple is not None:
                with configured_secret_redaction(self._cred_secret_tuple):
                    return self._generic_feed(settled, final=True)
            return self._generic_feed(settled, final=True)
        if not self._max_pattern_len:
            return self._generic_feed(b'', final=True)
        if self._aho_mode:
            tail = bytes(byte if byte in (10, 13) else 42 for byte in self._pending)
            self._pending.clear()
            self._state = 0
            return self._generic_feed(tail, final=True)
        return self._finish_pattern_redactor()


def redact_window_with_context(
    body: str,
    *,
    prefix: str = '',
    suffix: str = '',
    secret_values: tuple[str, ...] = (),
) -> str:
    if not body or not secret_values:
        return body
    text = prefix + body + suffix
    safe: list[str] | None = None
    for secret in dict.fromkeys(secret_values):
        if not secret:
            continue
        position = text.find(secret)
        while position >= 0:
            if safe is None:
                safe = list(text)
            for index in range(position, position + len(secret)):
                if safe[index] not in '\r\n':
                    safe[index] = '*'
            position = text.find(secret, position + 1)
    if safe is None:
        return body
    start = len(prefix)
    return ''.join(safe[start:start + len(body)])


def redact_source_window(read_window: Callable[[int, int], str], *, offset: int,
        limit: int, total_chars: int, secret_values: tuple[str, ...] = ()) -> str:
    context = max((len(v) for v in secret_values if v), default=1) - 1
    start = max(0, offset - context)
    text = read_window(start, min(total_chars, offset + limit + context) - start)
    lead = offset - start
    return redact_window_with_context(
        text[lead:lead + limit],
        prefix=text[:lead],
        suffix=text[lead + limit:],
        secret_values=secret_values,
    )


def credential_projection_receipt(snapshot: HostCredentialSnapshot, *, withheld: bool = False) -> dict:
    result = {'coverage': snapshot.coverage, 'unavailable_sources': [
        {'field': status.field_name, 'reason_code': status.reason_code}
        for status in snapshot.unavailable_sources], 'content_status': 'withheld' if withheld else 'redacted'}
    if snapshot.snapshot_error_code:
        result['snapshot_error_code'] = snapshot.snapshot_error_code
    if withheld:
        result.update(reason_code='CREDENTIAL_SOURCE_PROJECTION_UNAVAILABLE',
            next_step='修复已声明的凭据来源后重新读取；其它宿主诊断可继续执行。')
    return result


# LLM: 同一凭据快照、同一 force_default 下，内容与上次脱敏输出逐字段一致（摘要相同）的结果直接返回，不再重复整轮
#   正则；结果被替换字段或原位改写任何受脱敏字段后摘要失配，照旧完整脱敏。保留所有调用点，任何一层都不靠外部证明。
# 函数用途: 对一次工具结果做宿主凭据脱敏，并为输出打上内容封记。
def redact_host_tool_outcome(outcome, *, snapshot: HostCredentialSnapshot | None = None,
        force_default: bool = False):
    if snapshot is None:
        return outcome
    token = _snapshot_token(snapshot)
    seal = getattr(outcome, _REDACTION_SEAL_ATTR, None)
    if (token and isinstance(seal, tuple) and seal[:2] == (token, bool(force_default))
            and seal[2:] == (_outcome_digest(outcome),)):
        return outcome
    result = _redact_host_tool_outcome(outcome, snapshot=snapshot, force_default=force_default)
    digest = _outcome_digest(result)
    if token and digest:
        try:
            object.__setattr__(result, _REDACTION_SEAL_ATTR, (token, bool(force_default), digest))
        except (AttributeError, TypeError):
            pass
    return result


# LLM: 令牌只是本进程随机串，与凭据值无关；不可弱引用的快照返回空串（永不封记，照旧每次脱敏）。
# 函数用途: 取得某个凭据快照在本进程内的封记令牌。
def _snapshot_token(snapshot: HostCredentialSnapshot) -> str:
    try:
        with _SNAPSHOT_TOKENS_LOCK:
            token = _SNAPSHOT_TOKENS.get(snapshot)
            if token is None:
                token = secrets.token_hex(16)
                _SNAPSHOT_TOKENS[snapshot] = token
            return token
    except TypeError:
        return ''


# LLM: 摘要基于受脱敏字段的 repr；repr 失败（自定义对象异常、过深嵌套）返回空串，调用方不封记也不跳过。
# 函数用途: 计算结果受脱敏字段的内容摘要。
def _outcome_digest(outcome) -> str:
    try:
        values = tuple(getattr(outcome, name) for name in _REDACTED_OUTCOME_FIELDS)
        return hashlib.sha256(repr(values).encode('utf-8', 'surrogatepass')).hexdigest()
    except Exception:  # noqa: BLE001 - 摘要失败只放弃跳过，不能改变脱敏结果
        return ''


# LLM: 原逐字段脱敏实现；字符串走宿主凭据替换与通用模式，容器递归，协议控制键保留键名，动态键照常脱敏。
# 函数用途: 生成一份脱敏后的工具结果副本。
def _redact_host_tool_outcome(outcome, *, snapshot: HostCredentialSnapshot, force_default: bool):
    is_code = (
        not force_default
        and outcome.result_envelope.get('tool_output_policy', {}).get('redaction') == 'source_code'
    )

    def clean_key(key):
        if isinstance(key, str) and key not in _PROTOCOL_CONTROL_KEYS:
            return redact_host_text(key, secret_values=snapshot.secret_values, code_file=is_code)
        return key

    def clean(value):
        if isinstance(value, str):
            return redact_host_text(value, secret_values=snapshot.secret_values, code_file=is_code)
        if isinstance(value, dict):
            return {clean_key(k): clean(v) for k, v in value.items()}
        if isinstance(value, (tuple, list)):
            return type(value)(clean(v) for v in value)
        return value

    updates = {name: clean(getattr(outcome, name)) for name in _REDACTED_OUTCOME_FIELDS}
    envelope = updates['result_envelope']
    existing_receipt = envelope.get('credential_redaction')
    if not (isinstance(existing_receipt, Mapping) and existing_receipt.get('content_status') == 'withheld'):
        envelope['credential_redaction'] = credential_projection_receipt(snapshot)
    if force_default:
        envelope['tool_output_policy'] = {**envelope.get('tool_output_policy', {}), 'redaction': 'default'}
    return replace(outcome, **updates)


class TurnCredentialStreamFilter:
    """为单条模型输出流或思考流提供跨块凭据回显净化，reset/关闭时绝不提前吐出未决前缀。"""

    def __init__(self, turn_redaction: TurnCredentialRedaction) -> None:
        self._turn = turn_redaction
        self._version = -1
        self._redactor: HostOutputStreamRedactor | None = None
        self._decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        self._pending_tail = b''

    def _sync(self, version: int, snapshot: HostCredentialSnapshot) -> HostOutputStreamRedactor:
        if self._redactor is None or self._version != version:
            # 升级快照时不能泄漏旧状态机里尚未结算的字节，将其转入新状态机重喂。
            carry = b''
            if self._redactor is not None:
                carry = bytes(self._redactor._cred_buf) + bytes(self._redactor._line)
                self._redactor.reset_discard()
            self._redactor = HostOutputStreamRedactor(secret_values=snapshot.secret_values)
            self._version = version
            if carry:
                out = self._redactor.feed(carry)
                if out:
                    self._pending_tail += out
        return self._redactor

    def feed_text(self, text: str, *, final: bool = False) -> str:
        version, snapshot, closed, withheld, active = self._turn._stream_state()
        if closed:
            self.discard()
            return ''
        if withheld:
            return '[内容因凭据脱敏额度超限已扣留]' if final or text else ''
        if not active:
            return text
        redactor = self._sync(version, snapshot)
        raw = (text or '').encode('utf-8')
        out = self._pending_tail
        self._pending_tail = b''
        if raw:
            out += redactor.feed(raw)
        if final:
            out += redactor.finish()
        decoded = self._decoder.decode(out, final=final)
        if final:
            self._decoder.reset()
        return decoded

    feed = feed_text

    def discard(self) -> None:
        self._pending_tail = b''
        self._decoder.reset()
        if self._redactor is not None:
            self._redactor.reset_discard()


# 按 (scope_root, thread_id) 隔离的活动回合表；两级有界 OrderedDict + 引用计数宿主租约释放。
_ACTIVE_TURN_SCOPES_LOCK = threading.RLock()
_ACTIVE_TURN_SCOPES: OrderedDict[tuple[str, str], OrderedDict[str, TurnCredentialRedaction]] = OrderedDict()
# 持有宿主租约且未关闭的活动回合索引：不受上面 LRU 淘汰影响，只在 close()/末个租约释放时同步移除。
_LEASED_ACTIVE_TURNS: dict[tuple[str, str], dict[str, TurnCredentialRedaction]] = {}
_PARAMS_TURN_REDACTIONS: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_NORMALIZED_SCOPE_PATHS: OrderedDict[str, tuple[str, str]] = OrderedDict()
_CREDENTIAL_CONFIG_LAYOUTS: dict[type, tuple[tuple[str, ...], bool, bool, bool]] = {}
_BASE_REDACTION_CACHE: OrderedDict[tuple, HostOutputRedaction] = OrderedDict()
_turn_holder_box_attr = '_turn_credential_holder_box'
_instance_seq = itertools.count(1)
_lease_seq = itertools.count(1)
_local_op_state = threading.local()
_deferred_finalizer_closes: deque[TurnCredentialRedaction] = deque()
_active_turn_holding: ContextVar[TurnHoldingHandle | None] = ContextVar('turn_holding_handle', default=None)


@contextmanager
def _redaction_op_guard():
    depth = getattr(_local_op_state, 'depth', 0)
    _local_op_state.depth = depth + 1
    try:
        yield
    finally:
        new_depth = getattr(_local_op_state, 'depth', 1) - 1
        _local_op_state.depth = new_depth
        if new_depth <= 0:
            while _deferred_finalizer_closes:
                try:
                    pending = _deferred_finalizer_closes.popleft()
                except IndexError:
                    break
                pending.close()


class _TurnHolderBox:
    """挂接在不可哈希运行参数或宿主生命周期对象上的可弱引用租约盒。"""

    __slots__ = ('holder_id', 'turn_leases', '__weakref__')

    def __init__(self, holder_id: int) -> None:
        self.holder_id = holder_id
        self.turn_leases: dict[int, int] = {}


def _scope_path_tag(raw: str) -> str:
    try:
        info = step_looks.entry(raw)
    except OSError:
        return 'missing'
    return 'missing' if info is None else f'{info.st_dev}:{info.st_ino}:{info.st_mode}'


def _normalize_scope_path(value: object) -> str:
    text = str(value or '').strip()
    if not text:
        return ''
    tag = _scope_path_tag(text)
    if tag != 'missing':
        with _ACTIVE_TURN_SCOPES_LOCK:
            cached = _NORMALIZED_SCOPE_PATHS.get(text)
            if cached is not None and cached[0] == tag:
                _NORMALIZED_SCOPE_PATHS.move_to_end(text)
                return cached[1]
    try:
        resolved = str(Path(text).expanduser().resolve(strict=False))
    except (OSError, RuntimeError):
        return text
    if tag != 'missing':
        with _ACTIVE_TURN_SCOPES_LOCK:
            _NORMALIZED_SCOPE_PATHS[text] = (tag, resolved)
            _NORMALIZED_SCOPE_PATHS.move_to_end(text)
            while len(_NORMALIZED_SCOPE_PATHS) > _MAX_ACTIVE_SCOPES_COUNT:
                _NORMALIZED_SCOPE_PATHS.popitem(last=False)
    return resolved


def _scope_buckets_unlocked(scope_keys: Iterable[tuple[str, str]]) -> list[dict[str, TurnCredentialRedaction]]:
    """按作用域顺序列出 LRU 缓存桶与租约索引桶（同一作用域先 LRU 后租约）；调用方须持有作用域锁。"""
    buckets: list[dict[str, TurnCredentialRedaction]] = []
    for scope_key in scope_keys:
        for index in (_ACTIVE_TURN_SCOPES, _LEASED_ACTIVE_TURNS):
            bucket = index.get(scope_key)
            if bucket:
                buckets.append(bucket)
    return buckets


def _is_indexed_in_any_scope_unlocked(item: TurnCredentialRedaction) -> bool:
    return any(bucket.get(item.turn_key) is item for bucket in _scope_buckets_unlocked(item._scope_keys()))


def _register_active_scope(keys: Iterable[tuple[str, str]], turn_key: str, item: TurnCredentialRedaction,
        *, leased: bool = False) -> None:
    orphan_log_keys: list[str] = []
    with _redaction_op_guard():
        with _ACTIVE_TURN_SCOPES_LOCK:
            evicted_candidates: list[TurnCredentialRedaction] = []
            for scope_key in keys:
                if not scope_key[0]:
                    continue
                if leased:
                    _LEASED_ACTIVE_TURNS.setdefault(scope_key, {})[turn_key] = item
                bucket = _ACTIVE_TURN_SCOPES.get(scope_key)
                if bucket is None:
                    bucket = OrderedDict()
                    _ACTIVE_TURN_SCOPES[scope_key] = bucket
                    while len(_ACTIVE_TURN_SCOPES) > _MAX_ACTIVE_SCOPES_COUNT:
                        _, dropped_bucket = _ACTIVE_TURN_SCOPES.popitem(last=False)
                        evicted_candidates.extend(dropped_bucket.values())
                else:
                    _ACTIVE_TURN_SCOPES.move_to_end(scope_key)
                prev = bucket.get(turn_key)
                if prev is not None and prev is not item:
                    evicted_candidates.append(prev)
                bucket[turn_key] = item
                bucket.move_to_end(turn_key)
                while len(bucket) > _MAX_ACTIVE_TURNS_PER_SCOPE_COUNT:
                    _, evicted = bucket.popitem(last=False)
                    evicted_candidates.append(evicted)
            seen_evicted: set[int] = set()
            for candidate in evicted_candidates:
                if candidate is item or id(candidate) in seen_evicted:
                    continue
                seen_evicted.add(id(candidate))
                if (candidate.owner_key, candidate.turn_key) == (item.owner_key, item.turn_key):
                    continue
                # 仍持租约的回合只是被 LRU 挤出缓存，日志变体必须保留到 close()。
                if not _is_indexed_in_any_scope_unlocked(candidate) and not candidate._has_live_holders():
                    orphan_log_keys.append(f"{candidate.owner_key}::{candidate.turn_key}")
            # 持作用域锁卸载：并发晋升/重发布须先重新登记作用域，其日志登记只会落在这次卸载之后。
            for log_key in orphan_log_keys:
                unregister_active_turn_log_values(log_key)


def _unregister_active_scope(keys: Iterable[tuple[str, str]], turn_key: str, item: TurnCredentialRedaction) -> None:
    with _redaction_op_guard():
        with _ACTIVE_TURN_SCOPES_LOCK:
            for scope_key in keys:
                for index in (_ACTIVE_TURN_SCOPES, _LEASED_ACTIVE_TURNS):
                    bucket = index.get(scope_key)
                    if bucket is None:
                        continue
                    if bucket.get(turn_key) is item:
                        bucket.pop(turn_key, None)
                    if not bucket:
                        index.pop(scope_key, None)


class TurnCredentialRedaction:
    """按 (owner, thread, run/request) 隔离的回合级凭据脱敏对象，跨线程显式传递并在回合收尾立即释放。"""

    def __init__(
        self,
        *,
        owner_key: str,
        conversation_root: str = '',
        thread_id: str = '',
        turn_key: str = '',
        base_redaction: HostOutputRedaction | None = None,
        _normalized_conv_root: bool = False,
    ) -> None:
        self._instance_id = next(_instance_seq)
        self.owner_key = str(owner_key or 'anonymous')
        self.conversation_root = (
            str(conversation_root or '')
            if _normalized_conv_root
            else _normalize_scope_path(conversation_root)
        )
        self.thread_id = str(thread_id or '')
        self.turn_key = str(turn_key or secrets.token_hex(8))
        self._turn_aliases: set[str] = {self.turn_key} if self.turn_key else set()
        self._lineage_ids: set[int] = set()
        self._lock = threading.RLock()
        # 串行化作用域/日志发布；只在 self._lock 之外获取，且总在操作守卫内（终结器触发的 close 会延后）。
        self._publish_lock = threading.Lock()
        self._base = base_redaction or HostOutputRedaction()
        self._current = self._base
        self._raw_values: list[str] = []
        self._raw_bytes = 0
        self._variants: tuple[str, ...] = ()
        self._withheld = False
        self._closed = False
        self._version = 0
        self._live_holders: set[int] = set()
        self._holder_finalizers: dict[int, weakref.finalize] = {}
        self._direct_holder_tokens: dict[int, int] = {}

    def __repr__(self) -> str:
        return 'TurnCredentialRedaction()'

    def __reduce__(self):
        raise TypeError('TurnCredentialRedaction is non-serializable')

    def __enter__(self) -> TurnCredentialRedaction:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _scope_keys(self) -> tuple[tuple[str, str], ...]:
        keys: list[tuple[str, str]] = [(f'owner:{self.owner_key}', self.thread_id)]
        if self.conversation_root:
            keys.append((f'conv:{self.conversation_root}', self.thread_id))
            if self.thread_id:
                keys.append((f'conv:{self.conversation_root}', ''))
        if self.thread_id:
            keys.append((f'owner:{self.owner_key}', ''))
        return tuple(dict.fromkeys(keys))

    def _attach_lifetime_holder(self, holder: object) -> Callable[[], None] | None:
        with self._lock:
            promote = not self._live_holders and self.active
        fin = self._attach_lease(holder)
        if promote and fin is not None:
            # 首个租约挂到已活动回合：晋升进租约索引，并按最新快照重新发布日志变体。
            self._publish_active_state()
        return fin

    def _attach_lease(self, holder: object) -> Callable[[], None] | None:
        if holder is None:
            return None
        with self._lock:
            if self._closed:
                return None
            holder_id = id(holder)
            box = getattr(holder, _turn_holder_box_attr, None)
            if isinstance(box, _TurnHolderBox) and box.holder_id == holder_id:
                existing_token = box.turn_leases.get(self._instance_id)
                if existing_token is not None and existing_token in self._live_holders:
                    return self._holder_finalizers.get(existing_token)
            else:
                candidate_box = _TurnHolderBox(holder_id)
                try:
                    object.__setattr__(holder, _turn_holder_box_attr, candidate_box)
                    box = candidate_box
                except (AttributeError, TypeError):
                    box = None
            if box is None:
                existing_token = self._direct_holder_tokens.get(holder_id)
                if existing_token is not None and existing_token in self._live_holders:
                    return self._holder_finalizers.get(existing_token)
                lease_token = next(_lease_seq)
                try:
                    fin = weakref.finalize(holder, self._release_lifetime_holder, lease_token)
                except TypeError:
                    return None
                self._live_holders.add(lease_token)
                self._holder_finalizers[lease_token] = fin
                self._direct_holder_tokens[holder_id] = lease_token
                return fin
            lease_token = next(_lease_seq)
            fin = weakref.finalize(box, self._release_lifetime_holder, lease_token)
            box.turn_leases[self._instance_id] = lease_token
            self._live_holders.add(lease_token)
            self._holder_finalizers[lease_token] = fin
            lineage_obj = (
                getattr(holder, 'runtime_rejected_actions', None)
                if getattr(holder, 'runtime_rejected_actions', None) is not None
                else getattr(holder, '_capability_refresh_lock', None)
            )
            if lineage_obj is not None:
                self._lineage_ids.add(id(lineage_obj))
            return fin

    def _attach_holder_if_managed(self, holder: object) -> Callable[[], None] | None:
        # 守卫让持锁期间触发的终结器 close 延后执行，close 不会在 self._lock 内抢发布锁。
        with _redaction_op_guard(), self._lock:
            if not self._live_holders or self._closed:
                return None
            return self._attach_lease(holder)

    def _has_live_holders(self) -> bool:
        with self._lock:
            return bool(self._live_holders) and not self._closed

    def _publish_active_state(self) -> None:
        """串行发布最新快照的作用域索引与进程日志变体；关闭后才到达的迟滞发布者不会复活已清理的登记。"""
        with _redaction_op_guard(), self._publish_lock:
            with self._lock:
                if self._closed or not (self._variants or self._withheld):
                    return
                leased = self._has_live_holders()
                variants = self._variants
            _register_active_scope(self._scope_keys(), self.turn_key, self, leased=leased)
            if variants:
                register_active_turn_log_values(f"{self.owner_key}::{self.turn_key}", variants)

    def _release_lifetime_holder(self, lease_token: int) -> None:
        should_close = False
        with self._lock:
            if lease_token not in self._live_holders:
                return
            self._live_holders.discard(lease_token)
            self._holder_finalizers.pop(lease_token, None)
            if self._direct_holder_tokens:
                for h_id, tok in list(self._direct_holder_tokens.items()):
                    if tok == lease_token:
                        self._direct_holder_tokens.pop(h_id, None)
            if not self._live_holders and not self._closed:
                should_close = True
        if should_close:
            if getattr(_local_op_state, 'depth', 0) > 0:
                _deferred_finalizer_closes.append(self)
            else:
                self.close(if_unheld=True)

    @property
    def active(self) -> bool:
        with self._lock:
            return not self._closed and (bool(self._variants) or self._withheld)

    @property
    def withheld(self) -> bool:
        with self._lock:
            return self._withheld

    @property
    def redaction(self) -> HostOutputRedaction:
        with self._lock:
            return self._current

    def _stream_state(self) -> tuple[int, HostCredentialSnapshot, bool, bool, bool]:
        with self._lock:
            return self._version, self._current.snapshot, self._closed, self._withheld, bool(self._variants)

    def new_stream_filter(self) -> TurnCredentialStreamFilter:
        return TurnCredentialStreamFilter(self)

    def _collect_new_values_unlocked(self, values: Iterable[str]) -> tuple[list[str], int]:
        new_items: list[str] = []
        new_bytes = 0
        seen = set(self._raw_values)
        for raw in values:
            if not isinstance(raw, str) or not raw or not raw.strip() or raw in seen:
                continue
            seen.add(raw)
            new_items.append(raw)
            new_bytes += len(raw.encode('utf-8'))
        return new_items, new_bytes

    def register(self, material: object) -> HostOutputRedaction:
        return self.register_values(_material_raw_values(material))

    def try_register(self, material: object) -> HostOutputRedaction | None:
        return self.try_register_values(_material_raw_values(material))

    def try_register_values(self, values: Iterable[str]) -> HostOutputRedaction | None:
        with _redaction_op_guard():
            with self._lock:
                if self._closed or self._withheld:
                    return None
                new_items, new_bytes = self._collect_new_values_unlocked(values)
                if (
                    len(self._raw_values) + len(new_items) > _MAX_TURN_RAW_VALUES_COUNT
                    or self._raw_bytes + new_bytes > _MAX_TURN_RAW_BYTES
                ):
                    return None
                if new_items:
                    self._raw_values.extend(new_items)
                    self._raw_bytes += new_bytes
                if new_items or (not self._variants and self._raw_values):
                    self._variants = credential_echo_variants(self._raw_values)
                    self._current = self._base.with_credential_values(self._variants)
                    self._version += 1
                variants = self._variants
                current = self._current
            if variants:
                bind_active_credential_log_values(variants)
                self._publish_active_state()
            return current

    def register_values(self, values: Iterable[str]) -> HostOutputRedaction:
        with _redaction_op_guard():
            with self._lock:
                if self._closed:
                    raise ValueError('当前回合凭据脱敏作用域已关闭，拒绝注册新凭据')
                new_items, new_bytes = self._collect_new_values_unlocked(values)
                if (
                    self._withheld
                    or len(self._raw_values) + len(new_items) > _MAX_TURN_RAW_VALUES_COUNT
                    or self._raw_bytes + new_bytes > _MAX_TURN_RAW_BYTES
                ):
                    self._withheld = True
                    self._version += 1
                else:
                    if new_items:
                        self._raw_values.extend(new_items)
                        self._raw_bytes += new_bytes
                    if new_items or (not self._variants and self._raw_values):
                        self._variants = credential_echo_variants(self._raw_values)
                        self._current = self._base.with_credential_values(self._variants)
                        self._version += 1
                variants = self._variants
                withheld = self._withheld
                current = self._current
            if variants:
                bind_active_credential_log_values(variants)
            if variants or withheld:
                self._publish_active_state()
            return current

    def public_text(self, text: str) -> str:
        with self._lock:
            withheld = self._withheld
            variants = self._variants
            snapshot = self._current.snapshot
        if withheld:
            return '[内容因凭据脱敏额度超限已扣留]'
        if not variants:
            return redact_sensitive_text(str(text))
        return redact_host_text(str(text), secret_values=snapshot.secret_values, code_file=False)

    def redact_value(self, value: Any) -> Any:
        with self._lock:
            withheld = self._withheld
            variants = self._variants
            snapshot = self._current.snapshot
        if withheld:
            return '[内容因凭据脱敏额度超限已扣留]'
        if not variants:
            return value
        return _clean_public_structure(value, snapshot.secret_values)

    def contains_credential_echo(self, text: str) -> bool:
        with self._lock:
            if self._withheld:
                return True
            variants = self._variants
        if not variants or not text:
            return False
        return any(secret in text for secret in variants)

    def _clear_secrets_unlocked(self) -> None:
        self._raw_values.clear()
        self._raw_bytes = 0
        self._variants = ()
        self._current = self._base
        self._closed = True
        self._version += 1

    def close(self, *, if_unheld: bool = False) -> None:
        with _redaction_op_guard(), self._publish_lock:
            keys = self._scope_keys()
            log_key = f"{self.owner_key}::{self.turn_key}"
            with self._lock:
                if self._closed or (if_unheld and self._live_holders):
                    return
                self._clear_secrets_unlocked()
                self._live_holders.clear()
                finalizers = tuple(self._holder_finalizers.values())
                self._holder_finalizers.clear()
                self._direct_holder_tokens.clear()
                self._lineage_ids.clear()
            for fin in finalizers:
                fin.detach()
            _unregister_active_scope(keys, self.turn_key, self)
            unregister_active_turn_log_values(log_key)


class TurnHoldingHandle:
    """回合入口持有一份引用，写入器借用各自的引用并在收口时释放。"""

    def __init__(self, owner_id: str, thread_id: str, turn_id: str, *,
                 redaction: TurnCredentialRedaction | None = None) -> None:
        self.owner_id = owner_id
        self.thread_id = thread_id
        self.turn_id = turn_id
        self.redaction = redaction if redaction is not None else TurnCredentialRedaction(
            owner_key=owner_id, thread_id=thread_id, turn_key=turn_id)
        self._entry_release = self.acquire(self)

    def acquire(self, writer: object) -> Callable[[], None] | None:
        return self.redaction._attach_lifetime_holder(writer)

    def release(self, lease: Callable[[], None] | None = None) -> None:
        release = self._entry_release if lease is None else lease
        if release is not None:
            release()


def _clean_public_structure(value: Any, secret_values: tuple[str, ...], *, depth: int = 0) -> Any:
    if depth >= 64:
        return _CREDENTIAL_REDACTED
    if isinstance(value, str):
        return redact_host_text(value, secret_values=secret_values, code_file=False)
    if isinstance(value, BaseException):
        return redact_host_text(str(value), secret_values=secret_values, code_file=False)
    if is_structured_mapping(value):
        out = {}
        for k, v in value.items():
            safe_k = (
                redact_host_text(k, secret_values=secret_values, code_file=False)
                if isinstance(k, str) and k not in _PROTOCOL_CONTROL_KEYS
                else k
            )
            out[safe_k] = _clean_public_structure(v, secret_values, depth=depth + 1)
        return out
    if isinstance(value, tuple):
        return tuple(_clean_public_structure(v, secret_values, depth=depth + 1) for v in value)
    if isinstance(value, list):
        return [_clean_public_structure(v, secret_values, depth=depth + 1) for v in value]
    return value


def _candidate_writers(params: object) -> tuple[object, ...]:
    if params is None:
        return ()
    found: list[object] = []
    seen_ids: set[int] = set()
    for attr in ('effective_on_chunk', 'on_chunk'):
        raw = getattr(params, attr, None)
        if raw is None:
            continue
        for candidate in (raw, getattr(raw, '__self__', None)):
            if candidate is None or id(candidate) in seen_ids:
                continue
            seen_ids.add(id(candidate))
            found.append(candidate)
    return tuple(found)


def _extract_turn_aliases(params: object) -> tuple[str, ...]:
    if params is None:
        return ()
    return tuple(
        dict.fromkeys(
            val
            for val in (
                str(getattr(params, 'request_id', '') or '').strip(),
                str(getattr(params, 'run_id', '') or '').strip(),
                str(getattr(params, 'task_id', '') or '').strip(),
                str(getattr(params, 'conversation_turn_id', '') or '').strip(),
            )
            if val
        )
    )


def _extract_turn_identity(agent: object, params: object) -> tuple[str, str, str, str]:
    home = getattr(agent, 'home_paths', None)
    owner_dir = _normalize_scope_path(getattr(home, 'owner_home_dir', None))
    owner_id = str(getattr(home, 'owner_id', '') or '')
    owner_key = owner_dir or owner_id or f'agent:{id(agent)}'
    store = getattr(agent, 'conversation_store', None)
    conv_root = _normalize_scope_path(getattr(getattr(store, 'storage', None), 'root', None))
    attrs = getattr(params, 'task_attributes', None)
    attrs = attrs if isinstance(attrs, Mapping) else {}
    writer_thread_id = ''
    for writer in _candidate_writers(params):
        cand_tid = str(getattr(writer, 'conversation_thread_id', '') or '').strip()
        if cand_tid:
            writer_thread_id = cand_tid
            break
    thread_id = str(
        attrs.get('conversation_thread_id')
        or getattr(params, 'thread_id', '')
        or writer_thread_id
        or ''
    ).strip()
    aliases = _extract_turn_aliases(params)
    turn_key = aliases[0] if aliases else ''
    return owner_key, conv_root, thread_id, turn_key


def _file_secret_stat_tag(raw_ref: str) -> str:
    raw_path = raw_ref[5:].strip()
    if not raw_path:
        return 'empty'
    try:
        expanded = Path(raw_path).expanduser()
        link = expanded.lstat()
        target = expanded.stat() if stat.S_ISLNK(link.st_mode) else link
    except FileNotFoundError:
        return 'missing'
    except OSError as exc:
        return f'err:{type(exc).__name__}:{exc.errno}'
    return (
        f'{target.st_dev}:{target.st_ino}:{target.st_size}:'
        f'{target.st_mtime_ns}:{target.st_ctime_ns}:{link.st_ino}:{link.st_ctime_ns}'
    )


def _credential_config_layout(cls: type) -> tuple[tuple[str, ...], bool, bool, bool]:
    with _SNAPSHOT_TOKENS_LOCK:
        layout = _CREDENTIAL_CONFIG_LAYOUTS.get(cls)
        if layout is not None:
            return layout
        field_map = cls.__dataclass_fields__
        cred_names = tuple(
            item.name
            for item in fields(cls)
            if item.metadata.get('secret_ref') or item.metadata.get('credential_environment_source')
        )
        layout = (
            cred_names,
            'tool_read_max_chars' in field_map,
            'config_sources' in field_map,
            'api_key_env' in field_map,
        )
        if len(_CREDENTIAL_CONFIG_LAYOUTS) >= _MAX_ACTIVE_SCOPES_COUNT:
            _CREDENTIAL_CONFIG_LAYOUTS.clear()
        _CREDENTIAL_CONFIG_LAYOUTS[cls] = layout
        return layout


def _config_credential_fingerprint(config: object) -> tuple | None:
    if not is_dataclass(config) or isinstance(config, type):
        return None
    cred_names, has_limit, has_sources, has_api_key_env = _credential_config_layout(type(config))
    raw_limit = config.tool_read_max_chars if has_limit else DEFAULT_TOOL_READ_MAX_CHARS
    try:
        limit = max(1, int(raw_limit))
    # absent: 配置值不是数就算不出指纹，调用方每次重建遮盖表，不会漏遮
    except (TypeError, ValueError):
        return None
    sources = (config.config_sources if has_sources else None) or {}
    api_key_env = config.api_key_env if has_api_key_env else ''
    entries: list[tuple[str, str, object]] = []
    for field_name in cred_names:
        raw = getattr(config, field_name)
        source = sources.get(field_name, {}) if isinstance(sources, Mapping) else {}
        reference = source.get('source', '') if isinstance(source, Mapping) else ''
        candidates = [raw]
        if is_secret_ref(reference) and reference != raw:
            candidates.append(reference)
        if field_name == 'api_key' and api_key_env:
            candidates.append('env:' + str(api_key_env))
        for value in candidates:
            if not value:
                continue
            if not isinstance(value, str):
                entries.append((field_name, 'invalid', type(value).__name__))
                continue
            stripped = value.strip()
            if stripped.startswith('file:'):
                entries.append((field_name, stripped, _file_secret_stat_tag(stripped)))
            elif is_secret_ref(stripped):
                entries.append((field_name, stripped, resolve_secret_ref(value, max_chars=limit)))
            else:
                entries.append((field_name, 'inline', value))
    return (limit, tuple(entries))


def _base_redaction_for_agent(agent: object) -> HostOutputRedaction:
    config = getattr(agent, 'config', None)
    fingerprint = (
        _config_credential_fingerprint(config)
        if configured_credential_snapshot is _DEFAULT_CREDENTIAL_SNAPSHOT
        else None
    )
    if fingerprint is not None:
        with _SNAPSHOT_TOKENS_LOCK:
            cached = _BASE_REDACTION_CACHE.get(fingerprint)
            if cached is not None:
                _BASE_REDACTION_CACHE.move_to_end(fingerprint)
                return cached
    try:
        snapshot = configured_credential_snapshot(config)
    except Exception:  # noqa: BLE001
        snapshot = HostCredentialSnapshot(snapshot_error_code='CREDENTIAL_SNAPSHOT_UNAVAILABLE')
    redaction = HostOutputRedaction(snapshot=snapshot, force_default=False)
    if fingerprint is not None:
        with _SNAPSHOT_TOKENS_LOCK:
            _BASE_REDACTION_CACHE[fingerprint] = redaction
            _BASE_REDACTION_CACHE.move_to_end(fingerprint)
            while len(_BASE_REDACTION_CACHE) > _MAX_ACTIVE_SCOPES_COUNT:
                _BASE_REDACTION_CACHE.popitem(last=False)
    return redaction


def _lookup_holder_redaction(holder: object) -> TurnCredentialRedaction | None:
    if holder is None:
        return None
    cand = getattr(holder, _TURN_REDACTION_ATTR, None)
    if isinstance(cand, TurnCredentialRedaction):
        return cand
    try:
        with _ACTIVE_TURN_SCOPES_LOCK:
            cand = _PARAMS_TURN_REDACTIONS.get(holder)
    except TypeError:
        cand = None
    return cand if isinstance(cand, TurnCredentialRedaction) else None


def _attach_holder_and_attr(holder: object, turn_redaction: TurnCredentialRedaction, *, lease: bool = True) -> None:
    if holder is None:
        return
    if lease:
        turn_redaction._attach_lifetime_holder(holder)
    try:
        object.__setattr__(holder, _TURN_REDACTION_ATTR, turn_redaction)
    except (AttributeError, TypeError):
        try:
            with _ACTIVE_TURN_SCOPES_LOCK:
                _PARAMS_TURN_REDACTIONS[holder] = turn_redaction
        except TypeError:
            pass


def _matches_turn(redaction, owner_key, thread_id, turn_key):
    with redaction._lock:
        return (
            not redaction._closed and redaction.owner_key == owner_key
            and (not thread_id or not redaction.thread_id or redaction.thread_id == thread_id)
            and (not turn_key or turn_key in redaction._turn_aliases)
        )


@contextmanager
def hold_turn_output(agent: object, params: object):
    """在运行片入口建立持有关系，沿同一回合的输出端口续用脱敏器。"""
    owner_key, conv_root, thread_id, turn_key = _extract_turn_identity(agent, params)
    existing = _lookup_holder_redaction(params)
    if existing is None or not _matches_turn(existing, owner_key, thread_id, turn_key):
        existing = None
        if turn_key:
            for writer in _candidate_writers(params):
                holder = getattr(writer, '_turn_lifetime_owner', None)
                candidate = _lookup_holder_redaction(writer) or _lookup_holder_redaction(holder)
                if candidate is not None and _matches_turn(candidate, owner_key, thread_id, turn_key):
                    existing = candidate
                    break
    if existing is None:
        existing = TurnCredentialRedaction(
            owner_key=owner_key, conversation_root=conv_root, thread_id=thread_id,
            turn_key=turn_key, base_redaction=_base_redaction_for_agent(agent),
            _normalized_conv_root=True,
        )
    handle = TurnHoldingHandle(owner_key, thread_id, existing.turn_key, redaction=existing)
    token = _active_turn_holding.set(handle)
    try:
        with existing._lock:
            existing._turn_aliases.update(_extract_turn_aliases(params))
        _attach_holder_and_attr(params, existing, lease=False)
        _bind_writer_if_present(params, existing, holding_handle=handle)
        yield handle
    finally:
        _active_turn_holding.reset(token)
        handle.release()


def turn_credential_redaction(agent: object, params: object = None) -> TurnCredentialRedaction:
    """获取或建立与当前 (owner, thread, run/request) 绑定的回合脱敏对象，并显式挂接到流写入器。"""
    with _redaction_op_guard():
        current_run_params = getattr(agent, '_current_run_params', None)
        resolved_params = params if params is not None else current_run_params
        handle = _active_turn_holding.get()
        if (
            handle is not None
            and resolved_params is not None
            and _lookup_holder_redaction(resolved_params) is handle.redaction
            and not handle.redaction._closed
        ):
            _bind_writer_if_present(resolved_params, handle.redaction, holding_handle=handle)
            return handle.redaction
        owner_key, conv_root, thread_id, turn_key = _extract_turn_identity(agent, resolved_params)
        aliases = _extract_turn_aliases(resolved_params)
        existing = handle.redaction if handle is not None and _matches_turn(
            handle.redaction, owner_key, thread_id, turn_key) else None

        cand = _lookup_holder_redaction(resolved_params)
        if existing is None and cand is not None and not cand._closed and cand.owner_key == owner_key:
            existing = cand

        if existing is None:
            for writer in _candidate_writers(resolved_params):
                lifetime_owner = getattr(writer, '_turn_lifetime_owner', None)
                owner_cand = _lookup_holder_redaction(lifetime_owner)
                if owner_cand is not None and not owner_cand._closed and owner_cand.owner_key == owner_key:
                    existing = owner_cand
                    break

        if existing is None and current_run_params is not None and current_run_params is not resolved_params:
            c_owner, _, _, c_turn = _extract_turn_identity(agent, current_run_params)
            if c_owner == owner_key and turn_key and c_turn == turn_key:
                run_cand = _lookup_holder_redaction(current_run_params)
                if run_cand is not None and not run_cand._closed and run_cand.owner_key == owner_key:
                    existing = run_cand

        if existing is None and turn_key:
            for writer in _candidate_writers(resolved_params):
                writer_cand = _lookup_holder_redaction(writer)
                if (
                    writer_cand is not None
                    and not writer_cand._closed
                    and writer_cand.owner_key == owner_key
                    and (writer_cand.turn_key == turn_key or turn_key in writer_cand._turn_aliases)
                ):
                    existing = writer_cand
                    break

        if existing is None:
            lineage_obj = (
                getattr(resolved_params, 'runtime_rejected_actions', None)
                if getattr(resolved_params, 'runtime_rejected_actions', None) is not None
                else getattr(resolved_params, '_capability_refresh_lock', None)
            )
            lineage_id = id(lineage_obj) if lineage_obj is not None else None
            with _ACTIVE_TURN_SCOPES_LOCK:
                owner_scopes = [(f'owner:{owner_key}', tid) for tid in ((thread_id, '') if thread_id else ('',))]
                for bucket in _scope_buckets_unlocked(owner_scopes):
                    if turn_key:
                        found = bucket.get(turn_key)
                        if found is not None and not found._closed:
                            existing = found
                            break
                    elif lineage_id is not None:
                        for item in reversed(bucket.values()):
                            if not item._closed and lineage_id in item._lineage_ids:
                                existing = item
                                break
                        if existing is not None:
                            break

        if existing is None:
            existing = TurnCredentialRedaction(
                owner_key=owner_key,
                conversation_root=conv_root,
                thread_id=thread_id,
                turn_key=turn_key or f'turn-{secrets.token_hex(8)}',
                base_redaction=_base_redaction_for_agent(agent),
                _normalized_conv_root=True,
            )

        scope_upgraded = False
        with existing._lock:
            if aliases:
                existing._turn_aliases.update(aliases)
            if thread_id and not existing.thread_id:
                existing.thread_id = thread_id
                scope_upgraded = True
            if conv_root and not existing.conversation_root:
                existing.conversation_root = conv_root
                scope_upgraded = True

        if handle is not None and handle.redaction is not existing:
            handle = None
        if resolved_params is not None:
            _attach_holder_and_attr(resolved_params, existing, lease=handle is None)
        if current_run_params is not None and current_run_params is not resolved_params:
            c_owner, _, _, c_turn = _extract_turn_identity(agent, current_run_params)
            if c_owner == owner_key and turn_key and c_turn == turn_key:
                _attach_holder_and_attr(current_run_params, existing, lease=handle is None)
        _bind_writer_if_present(resolved_params, existing, holding_handle=handle)
        if scope_upgraded:
            existing._publish_active_state()
        return existing


def _bind_writer_if_present(params: object, turn_redaction: TurnCredentialRedaction, *,
                            holding_handle: TurnHoldingHandle | None = None) -> None:
    for writer in _candidate_writers(params):
        lifetime_owner = getattr(writer, '_turn_lifetime_owner', None)
        bind_handle = getattr(writer, 'bind_turn_holding_handle', None)
        if holding_handle is not None and callable(bind_handle) and bind_handle(holding_handle) is not False:
            _attach_holder_and_attr(lifetime_owner, turn_redaction, lease=False)
            continue
        if lifetime_owner is not None:
            _attach_holder_and_attr(lifetime_owner, turn_redaction)
        binder = getattr(writer, 'bind_credential_redaction', None)
        if callable(binder):
            try:
                binder(turn_redaction)
            except Exception:  # noqa: BLE001
                pass


def active_turn_redactions_for_scope(
    *,
    owner_key: str = '',
    conversation_root: str | Path | None = None,
    thread_id: str = '',
    turn_keys: Iterable[str] = (),
    exact_only: bool = False,
) -> tuple[TurnCredentialRedaction, ...]:
    """按严格 owner/存储根和线程检索活动中的凭据脱敏绑定（O(1) 内存查找，零磁盘扫描，跨 owner 绝对隔离）。

    同时查询租约索引与 LRU 缓存；exact_only=True 只返回精确命中 turn_keys 的回合，绝不回退到同线程邻近回合。
    """
    with _redaction_op_guard():
        with _ACTIVE_TURN_SCOPES_LOCK:
            has_active_scopes = bool(_ACTIVE_TURN_SCOPES or _LEASED_ACTIVE_TURNS)
        if not has_active_scopes:
            return ()
        conv = _normalize_scope_path(conversation_root)
        candidate_scopes: list[tuple[str, str]] = []
        if owner_key:
            if thread_id:
                candidate_scopes.append((f'owner:{owner_key}', thread_id))
            candidate_scopes.append((f'owner:{owner_key}', ''))
        if conv:
            if thread_id:
                candidate_scopes.append((f'conv:{conv}', thread_id))
            candidate_scopes.append((f'conv:{conv}', ''))
        wanted_turns = {str(k).strip() for k in turn_keys if str(k or '').strip()}
        matched: list[TurnCredentialRedaction] = []
        exact_turn_matched: list[TurnCredentialRedaction] = []
        with _ACTIVE_TURN_SCOPES_LOCK:
            for bucket in _scope_buckets_unlocked(candidate_scopes):
                for t_key, item in list(bucket.items()):
                    if not item.active:
                        continue
                    if thread_id and item.thread_id and item.thread_id != thread_id:
                        continue
                    if item not in matched:
                        matched.append(item)
                    if (
                        wanted_turns
                        and (t_key in wanted_turns or bool(wanted_turns.intersection(item._turn_aliases)))
                        and item not in exact_turn_matched
                    ):
                        exact_turn_matched.append(item)
        if exact_only:
            return tuple(exact_turn_matched)
        return tuple(exact_turn_matched or matched)


__all__ = [
    'HostOutputRedaction',
    'HostOutputStreamRedactor',
    'TurnCredentialRedaction',
    'TurnCredentialStreamFilter',
    'active_turn_redactions_for_scope',
    'credential_echo_variants',
    'credential_projection_receipt',
    'redact_host_text',
    'redact_host_tool_outcome',
    'redact_source_window',
    'redact_window_with_context',
    'turn_credential_redaction',
]

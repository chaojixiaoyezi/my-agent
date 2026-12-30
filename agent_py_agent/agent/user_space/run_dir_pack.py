"""本版新建的后台运行目录（runs/<日>/<键>/）结算一小时后整目录打包进本户月段，读回核对后整目录退役。

主人 12-18 01:1x：监控要在这一版做好；旧件只保证能读，从更新开始精简（12-17）。
- 只认本版新建运行时写进 work/run_workspace.json 的归属标记（RUN_PACK_ORIGIN_KEY，建立后不变）；旧版建的、
  或标记读不清的运行永远留散件，只按 run_workspace_locks 退役六把空锁。
- 打包骨架和 work/blobs/tool_outputs 下的工具输出。带子代理、交付物或其它文件的运行留散件。
- 次序固定：只读收集 → 逐份追加正文并读回逐字节核对 → 追加整目录清单（覆盖水位）并读回 → 借全部原写锁、
  复核目录与每份正文身份 → 整目录一次 rename 进本户回收站暂存 → 删暂存。任一步中断只留完整原目录，或已发表
  的包加回收站里的残件（下一页清掉）；原处从不出现缺 state.json 的 work/。
- 读者：原件在读原件；原件不在才读本运行最新发表的整目录清单所列修订（逐份摘要核对）。
- 回退：纯骨架仍不导回（主人 12-17 允许）。有工具输出的运行由 export-back 按发表的清单导回。
"""
from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import sqlite3
import stat
import sys
import time
from contextlib import ExitStack, contextmanager
from datetime import date
from functools import partial
from pathlib import Path

from ..common import step_looks
from ..common.bounded_read import read_at_most
from ..common.nofollow_fs import open_directory_beneath, open_private_regular, publish_exclusive
from ..common.tool_output_paths import RunPackReadError, check_tool_output_index_deadline

# 运行工作区在热路径上导入本模块（run_workspace）：owner_state、月段与 SQLite 模块只在真要读写包时才导入。

_logger = logging.getLogger(__name__)

RUN_DIR_STREAM = "run_workspace"
# 本版新建运行时写进 run_workspace.json 的归属标记；之后本版重写沿用，旧版不写也不认。
RUN_PACK_ORIGIN_KEY = "run_pack_origin"
RUN_PACK_ORIGIN = "new_run.v1"
_MARK_TOKEN = f'"{RUN_PACK_ORIGIN_KEY}"'.encode()
_SEGMENT_ROOT = "archive"
_UNIT_PREFIX = "units/"
_UNIT_SCHEMA = "run_dir_unit.v1"
# 整目录退役先 rename 进这里，再删；崩溃残件只在回收站里，不在 runs/ 下。
_STAGING = ("trash", "run_pack")
# 纯骨架运行的八份正文（run_workspace._run_workspace_paths_for_root）及其锁、骨架目录；其它任何东西都不打包。
_FILES = ("work/state.json", "work/task.yaml", "work/run_workspace.json", "work/timeline.jsonl",
          "work/refs/artifacts/manifest.json", "work/collab/messages.jsonl", "work/collab/findings.jsonl",
          "work/collab/blackboard.md")
_LOCKS = frozenset(name + ".lock" for name in _FILES)
# 已结算运行的 work/blobs/tool_outputs（索引与外置包装/侧文件）随整目录一起进本户月段，各工具输出读口按散件优先回退月段。
_DIRS = frozenset(("output", "work", "work/runtime", "work/agents", "work/logs", "work/collab",
                   "work/collab/evidence_packets", "work/refs", "work/refs/artifacts", "work/summaries",
                   "work/blobs", "work/blobs/tool_outputs"))
_TOOL_OUTPUT_DIR = "work/blobs/tool_outputs"
_TOOL_OUTPUT_WITNESS = ".index.append-witness.json"
_TOOL_INDEX_MEMBER = "work/blobs/tool_outputs/index.jsonl"
# 一个运行目录最多检查的目录项；骨架只有 30 项左右，超过即不是纯骨架。
_UNIT_MAX_ENTRIES = 64
# measured: 12-18 07:2x, sweeping 8 skeleton leftovers took 61-206 ms (median 116) at load 50 on 18 cores
# 一页最多清理的回收站暂存目录数（页预算，待并入共享的维护页预算）。
_STAGING_SWEEP_MAX_DIRS = 8
# 放回时先在回收站里搭整棵树（名字带这个前缀），再一次 rename 回原处。
_RESTORE_PREFIX = "restore."
_LATEST = ("SELECT revision FROM segment_lookup WHERE scope=? AND kind=? AND id=? "
           "ORDER BY packed_at DESC, revision DESC LIMIT 1")
_HAS = "SELECT 1 FROM segment_lookup WHERE scope=? AND kind=? AND id=? AND revision=?"
_UNITS = "SELECT DISTINCT id FROM segment_lookup WHERE scope=? AND kind=? AND id GLOB ?"
_PACKED_TOOL_INDEXES = (
    "SELECT DISTINCT m.id FROM segment_lookup AS m "
    "WHERE m.scope=? AND m.kind=? AND m.id GLOB ? AND m.id > ? "
    "AND EXISTS (SELECT 1 FROM segment_lookup AS u WHERE u.scope=m.scope AND u.kind=m.kind "
    "AND u.id=? || substr(m.id, 1, length(m.id) - ?)) ORDER BY m.id"
)


def _tool_output_leaf(rel: str) -> str:
    parent, sep, leaf = rel.rpartition("/")
    if not sep or parent != _TOOL_OUTPUT_DIR or not leaf or leaf in (".", ".."):
        return ""
    if leaf.endswith(".lock"):
        base = leaf[:-5]
        if base in ("index.jsonl", _TOOL_OUTPUT_WITNESS) or (
            not base.startswith(".") and base.endswith((".json", ".blob"))
        ):
            return "lock"
        return ""
    if leaf in ("index.jsonl", _TOOL_OUTPUT_WITNESS) or (
        not leaf.startswith(".") and leaf.endswith((".json", ".blob"))
    ):
        return "file"
    return ""


def _packable_file(rel: str) -> bool:
    return rel in _FILES or _tool_output_leaf(rel) == "file"


def _packable_lock(rel: str) -> bool:
    return rel in _LOCKS or _tool_output_leaf(rel) == "lock"


def _k0():
    from . import owner_state

    return owner_state


def file_stamp(info):
    from ..local_storage.cold_segment_engine import file_stamp as stamp

    return stamp(info)


def _read_errors():
    from ..local_storage.stream_frames import SegmentError

    return OSError, ValueError, KeyError, sqlite3.Error, _k0().OwnerStateError, SegmentError


class RunPackKeep(Exception):
    """运行未结算、写者在忙或打包期间有变化：整目录原样留着，下一页再看。"""


def _day(name):
    try:
        return date.fromisoformat(name).isoformat() == name
    except ValueError:  # absent: a name that is not an ISO date is not a run day folder
        return False


def _key(name):
    return bool(name) and name not in (".", "..") and not name.startswith(".") and "/" not in name and "\x00" not in name


def _locate(path):
    """<owner>/runs/<日>/<键>[/<成员>] → (owner, "runs/<日>/<键>", 成员相对路径)；不是规范运行路径返回 None。"""
    parts = Path(path).absolute().parts
    for index in range(len(parts) - 3, max(len(parts) - 10, 0), -1):
        if parts[index] == "runs" and _day(parts[index + 1]) and _key(parts[index + 2]):
            return Path(*parts[:index]), "/".join(parts[index:index + 3]), "/".join(parts[index + 3:])
    return None


def _stream_present(owner):
    path = Path(owner) / _SEGMENT_ROOT / "segments" / RUN_DIR_STREAM
    try:
        info = path.stat()
    except FileNotFoundError:  # absent: this owner has never written a run-dir stream, so nothing is packed yet
        return False
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(path))
    return True


def run_pack_origin_due(root: Path, owner_home: str | Path, *, existing: bool, current: dict) -> bool:
    """activate_run_workspace 写 run_workspace.json 时是否带归属标记：新建的规范运行根带；已有的只沿用原有的。"""
    if existing:
        return current.get(RUN_PACK_ORIGIN_KEY) == RUN_PACK_ORIGIN
    located = _locate(Path(root))
    return (located is not None and not located[2]
            and step_looks.step_real_directory(Path(owner_home).expanduser()) == located[0])


def _revision(info, data):
    return f"v1-{info.st_mtime_ns}-{stat.S_IMODE(info.st_mode):04o}-{hashlib.sha256(data).hexdigest()}"


def _parse_revision(revision):
    head, _, digest = revision.rpartition("-")
    _, _, rest = head.partition("v1-")
    mtime, _, mode = rest.rpartition("-")
    try:
        return int(mtime), int(mode, 8), digest
    except ValueError as exc:
        raise ValueError("segment_payload_mismatch: revision") from exc


def _manifest(payload, relative):
    try:
        unit = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("run_unit_manifest_invalid") from exc
    if (not isinstance(unit, dict) or unit.get("schema") != _UNIT_SCHEMA or unit.get("root") != relative
            or not isinstance(unit.get("files"), dict) or not isinstance(unit.get("dirs"), dict)):
        raise ValueError("run_unit_manifest_invalid")
    return unit


def _published_unit(source, relative):
    key = _UNIT_PREFIX + relative
    row = source.db.execute(_LATEST, (source.scope, RUN_DIR_STREAM, key)).fetchone()
    return None if row is None else _manifest(source.store.read(key, row[0]).payload, relative)


class _Snapshot:
    """一户一个只读快照：同一次调用里的清单与正文都从这里读。读者不等（读不了就按来源不可读报）；
    激活时的放回要等（blocking），不让一次瞬时忙把新运行的启动变成失败。"""

    def __init__(self, owner, stack, *, blocking=False):
        from ..local_storage.segment_store import SegmentStore

        k0 = _k0()
        self.owner_root = owner
        state = stack.enter_context(k0._owner(owner))
        ticket = k0._confirmed_file_row_ticket(state)
        self.db = stack.enter_context(k0._file_row_snapshot(state, ticket, blocking=blocking))
        if not k0._segment_schema_current(self.db):
            raise k0.OwnerStateError("OWNER_STATE_FR_SCHEMA_REQUIRED")
        self.scope = state.key
        self.store = SegmentStore(owner / _SEGMENT_ROOT, self.db, scope=state.key, stream=RUN_DIR_STREAM)
        self.units = {}

    def unit(self, relative):
        if relative not in self.units:
            self.units[relative] = _published_unit(self, relative)
        return self.units[relative]

    def member(self, relative, member):
        unit = self.unit(relative)
        revision = unit["files"].get(member) if unit is not None else None
        if revision is None:
            return None
        meta = _parse_revision(revision)
        payload = self.store.read(f"{relative}/{member}", revision).payload
        if hashlib.sha256(payload).hexdigest() != meta[2]:
            raise ValueError("segment_payload_mismatch: digest")
        return payload, meta[0], meta[1]

    def read_payload(self, path, relative, member):
        try:
            result = self.member(relative, member)
        except _read_errors() as exc:
            return _unreadable(exc, path)
        return result[0] if result is not None else None

    def get(self, path):
        located = _locate(path)
        if located is None or located[0] != self.owner_root or not located[2]:
            return None
        return self.read_payload(path, located[1], located[2])

    def tool_output_indexes(self, after):
        suffix = "/" + _TOOL_INDEX_MEMBER
        try:
            for (key,) in self.db.execute(
                _PACKED_TOOL_INDEXES,
                (self.scope, RUN_DIR_STREAM, f"runs/*/*/{_TOOL_INDEX_MEMBER}", after, _UNIT_PREFIX, len(suffix)),
            ):
                check_tool_output_index_deadline()
                parts = key[:-len(suffix)].split("/")
                if len(parts) != 3 or parts[0] != "runs" or not _day(parts[1]) or not _key(parts[2]):
                    yield key, None, None
                    continue
                run_root = self.owner_root.joinpath(*parts)
                path = run_root / _TOOL_INDEX_MEMBER
                try:
                    run_root.lstat()
                except FileNotFoundError:
                    yield key, path, None
                except OSError as exc:
                    yield key, path, _unreadable(exc, path)
                else:
                    yield key, None, None
        except sqlite3.Error as exc:
            raise _unreadable(exc, self.owner_root / "runs") from exc


def _unreadable(exc, path):
    error = RunPackReadError(errno.EIO, f"RUN_DIR_PACKED_UNREADABLE: {type(exc).__name__}: {exc}", str(path))
    error.__cause__ = exc
    return error


@contextmanager
def _packed_run_snapshot(owner: Path):
    """读取一页时共享一个快照；只有成功退出才确认这页。"""
    with ExitStack() as stack:
        try:
            snapshot = _Snapshot(owner, stack) if _stream_present(owner) else None
        except _read_errors() as exc:
            raise _unreadable(exc, owner / "runs") from exc
        yield snapshot
        try:
            stack.close()
        except _read_errors() as exc:
            raise _unreadable(exc, owner / "runs") from exc


def read_packed_run_files(paths) -> dict[Path, bytes]:
    """只返回找到的成员；严格读者仍在首个归档错误处失败。"""
    groups: dict[Path, list[tuple[Path, str, str]]] = {}
    for path in map(Path, paths):
        located = _locate(path)
        if located is not None and located[2]:
            groups.setdefault(located[0], []).append((path, located[1], located[2]))
    found: dict[Path, bytes] = {}
    for owner, items in groups.items():
        with _packed_run_snapshot(owner) as snapshot:
            if snapshot is None:
                continue
            for path, relative, member in items:
                result = snapshot.read_payload(path, relative, member)
                if isinstance(result, OSError):
                    raise result
                if result is not None:
                    found[path] = result
    return found


def read_packed_run_file(path: str | Path) -> bytes | None:
    return read_packed_run_files((path,)).get(Path(path))


# 函数用途: 同一只读快照内先核清单和预算，再按原修订验正文；第二项表示本轮需要延期。
def read_packed_tool_index(path: Path, *, floor, max_bytes, expired) -> tuple[bytes | None, bool]:
    located = _locate(path)
    if located is None or located[2] != _TOOL_INDEX_MEMBER:
        return None, False
    owner, relative, member = located
    with _packed_run_snapshot(owner) as snapshot:
        if snapshot is None:
            return None, False
        try:
            if expired():
                return None, True
            unit = snapshot.unit(relative)
            revision = unit["files"].get(member) if unit is not None else None
            if revision is None:
                return None, False
            if not isinstance(revision, str):
                raise ValueError("segment_payload_mismatch: expected a file revision")
            if _parse_revision(revision)[0] / 1_000_000_000 < floor:
                return None, False
            if expired() or (max_bytes is not None and not snapshot.store.jsonl_payload_below(
                    f"{relative}/{member}", revision, max_bytes)):
                return None, True
            if expired():
                return None, True
            payload = snapshot.member(relative, member)[0]
            return (None, True) if expired() else (payload, False)
        except _read_errors() as exc:
            raise _unreadable(exc, path) from exc


def project_packed_tool_indexes(owner, paths, *, project, outside_scope):
    """只投影本户规范索引；引用核对与不可读索引的证据都来自读取该索引的同一个包代次。"""
    entries = [(path, located[1]) for path in paths if (located := _locate(path)) is not None
               and (located[0], located[2]) == (owner, _TOOL_INDEX_MEMBER)]
    if not entries:
        return {}
    found = {}
    with _packed_run_snapshot(owner) as snapshot:
        if snapshot is None:
            return found
        for path, relative in entries:
            result = snapshot.read_payload(path, relative, _TOOL_INDEX_MEMBER)
            if isinstance(result, RunPackReadError):
                cause = result.source_cause
                if (not isinstance(cause, OSError) or cause.errno != errno.EIO
                        or not _tool_index_proves_outside_scope(snapshot, path, relative, outside_scope)):
                    raise result
                _logger.warning("RUN_PACK_INDEX_OUTSIDE_SCOPE path=%s errno=%s", path.relative_to(owner), cause.errno)
                found[path] = []
            elif result is not None:
                read_member = partial(_read_packed_tool_member, snapshot, path, relative)
                found[path] = project(result, read_member)
    return found


def _read_packed_tool_member(snapshot, index, relative, path):
    if path.parent != index.parent or path.name.startswith(".") or path.suffix not in (".json", ".blob"):
        return None
    result = snapshot.read_payload(path, relative, f"{_TOOL_OUTPUT_DIR}/{path.name}")
    if isinstance(result, OSError):
        raise result
    return result


def _tool_index_proves_outside_scope(snapshot, path, relative, outside_scope):
    # 仅索引正文 I/O 失败才用已读到的清单作证；清单未核验就保留原异常。
    unit = snapshot.units.get(relative)
    if unit is None:
        return False
    files = unit["files"]
    digest = _parse_revision(files[_TOOL_INDEX_MEMBER])[2]
    wrappers = []
    for member in files:
        parent, _, leaf = member.rpartition("/")
        if parent != _TOOL_OUTPUT_DIR or not leaf.endswith(".json") or leaf.startswith("."):
            continue
        wrapper = path.parent / leaf
        result = snapshot.read_payload(wrapper, relative, member)
        if isinstance(result, OSError):
            return False  # 不能用不完整证据丢弃索引原异常。
        wrappers.append((wrapper, result))
    return outside_scope(digest, wrappers)


class RunFileSource:
    """原件在按原读者同一 read_bytes 读原件；原件缺失才读整目录包（可先批量预取），都没有仍抛 FileNotFoundError。"""

    __slots__ = ("path", "_packed", "read_found")

    def __init__(self, path: str | Path, packed: dict | None = None):
        self.path = Path(path)
        self._packed = packed
        self.read_found = False

    def read_bytes(self, *, owner_root: Path | None = None) -> bytes:
        self.read_found = False
        try:
            if owner_root is None:
                with os.fdopen(open_private_regular(self.path), "rb") as source:
                    data = source.read()
            else:
                from ..common.nofollow_fs import read_bytes_snapshot_beneath
                from ..contracts.storage_lane_budget import STORAGE_LANE_SLICE_BYTES

                snapshot = read_bytes_snapshot_beneath(owner_root, self.path.relative_to(owner_root).parts,
                                                        max_bytes=STORAGE_LANE_SLICE_BYTES)
                if snapshot is None:
                    raise FileNotFoundError(self.path)
                data = snapshot.content
        except FileNotFoundError:  # absent: 只有散件已退役时才查原位置的月段
            if owner_root is not None:
                located = _locate(self.path)
                if located is None or located[0] != owner_root:
                    raise
            data = self._packed.get(self.path) if self._packed is not None else None
            if data is None:
                # 预取时还是散件、读时恰好已归档：只补查这个成员一次；失败仍是原来的缺失或读取错误。
                data = read_packed_run_file(self.path)
            if data is None:
                raise
        self.read_found = True
        return data

    def exists(self) -> bool:
        if self.path.exists() or (self._packed is not None and self.path in self._packed):
            return True
        try:
            return read_packed_run_file(self.path) is not None
        except OSError:  # keep: not treated as missing; the reader reads it next and reports the counted error
            return True

    def __str__(self) -> str:
        return str(self.path)


def _unit_rows(owner, day, *, before=None, limit=None):
    pattern = f"{_UNIT_PREFIX}runs/{day}/*" if day is not None else f"{_UNIT_PREFIX}runs/*"
    try:
        with ExitStack() as stack:
            snapshot = _Snapshot(owner, stack)
            query, args = _UNITS, [snapshot.scope, RUN_DIR_STREAM, pattern]
            if before is not None:
                query += " AND id < ?"
                args.append(before)
            if limit is None:
                query += " ORDER BY id"
            else:
                query += " ORDER BY id DESC LIMIT ?"
                args.append(limit)
            return snapshot.db.execute(query, args).fetchall()  # 离开快照后才准把这页交给读者。
    except _read_errors() as exc:
        raise _unreadable(exc, owner / "runs") from exc


def _roots_from_rows(owner, rows):
    for (unit,) in rows:
        parts = unit[len(_UNIT_PREFIX):].split("/")
        if len(parts) == 3 and parts[0] == "runs" and _day(parts[1]) and _key(parts[2]):
            yield owner.joinpath(*parts)


def packed_run_roots(owner_home: str | Path, day: str | None = None) -> list[Path]:
    """索引重建始终用同一个完整只读快照；没有读全不能当作已枚举。"""
    owner = Path(owner_home).absolute()
    if (day is not None and not _day(day)) or not _stream_present(owner):
        return []
    return list(_roots_from_rows(owner, _unit_rows(owner, day)))


def _collect_tool_output_indexes(snapshot):
    if snapshot is None:
        return ()
    paths = []
    for _, path, error in snapshot.tool_output_indexes(""):
        if error is not None:
            relative = path.relative_to(snapshot.owner_root)
            # 722 已证实单条 lstat EIO 会阻断历史引用；只在原散目录独立证实缺席时采信已发表的包。
            try:
                os.close(open_directory_beneath(snapshot.owner_root, relative.parts[:3], require_dir_fd=True))
            except FileNotFoundError:
                source = error.__cause__
                _logger.warning("RUN_PACK_METADATA_READ_RECOVERED path=%s errno=%s source=%s",
                                relative.as_posix(), source.errno, source.strerror)
                paths.append(path)
                continue
            except OSError as proof_error:
                error.add_note(f"RUN_PACK_DIRECTORY_PROOF_UNAVAILABLE: {type(proof_error).__name__} errno={proof_error.errno}")
                raise error from error.__cause__
            # 原散目录仍在：当前覆盖未知，不拿旧包替代。
            raise error
        if path is not None:
            paths.append(path)
    return tuple(paths)


def packed_run_tool_output_index_paths(owner_home: str | Path, *, read_page=_collect_tool_output_indexes):
    """在同一户的快照内读已发表工具索引，默认返回全部规范路径；前台读者只消费当前页。"""
    owner = Path(owner_home).expanduser().resolve(strict=False)
    with _packed_run_snapshot(owner) as snapshot:
        return read_page(snapshot)


def packed_run_state_paths(owner_home: str | Path, day: str | None, loose: set[Path] | None, *,
                           limit: int | None = None, before: Path | None = None) -> list[Path]:
    """默认在完整快照中按升序取缺失散件；列表用逆序键页和上页末项续读。
    loose=None 时保留所有已发表的键，交给有序合并去重，正文仍以真实散件为先。"""
    def selected(roots):
        for root in roots:
            path = root / "work" / "state.json"
            if loose is None or (path not in loose and not path.exists()):
                yield path

    owner = Path(owner_home).absolute()
    if limit is None:
        return list(selected(packed_run_roots(owner, day)))
    if limit <= 0 or (day is not None and not _day(day)) or not _stream_present(owner):
        return []
    cursor = _UNIT_PREFIX + before.parents[1].relative_to(owner).as_posix() if before is not None else None
    paths = []
    while len(paths) < limit:
        remaining = limit - len(paths)
        keys = _unit_rows(owner, day, before=cursor, limit=remaining)
        paths.extend(selected(_roots_from_rows(owner, keys)))
        if len(keys) < remaining:
            break
        # 即使本页末尾有无效键，或同名散件仍在，也按原始清单键前进。
        cursor = keys[-1][0]
    return paths


# ---- 打包 ----


class RunPackSession:
    """一页一个 owner_state 写会话：首个可打包的运行才开；门没开（升代、导回、K0 见证）就整页不打包。"""

    def __init__(self, owner_root: Path, now: float):
        self.root, self.now = Path(owner_root).absolute(), float(now)
        self._stack = ExitStack()
        self.store = self.db = self.scope = None
        self.reason, self._gate = "", None
        self.staging_cursor = {}

    def __enter__(self):
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback):
        self._stack.close()
        return False

    def gate(self) -> bool:
        """只读预筛（同 turn_file_pack._activated_ns 的门）：本页第一个候选才查一次，之后同页只看结果。"""
        if self._gate is None:
            from .local_store_short_body import _catchup_grant
            from .turn_file_pack import _main_granted

            k0 = _k0()
            try:
                if _main_granted(self.root):
                    with k0._owner(self.root) as owner:
                        ticket = _catchup_grant(self.root, owner, require_ticket=True)
                    self._gate = bool(ticket and ticket.published)
                else:
                    self._gate = False
            # keep: pack_fence is reported in the page result; every run of the page stays whole
            except (OSError, ValueError, sqlite3.Error, k0.OwnerStateError) as exc:
                self._gate, self.reason = False, f"storage_fence:{type(exc).__name__}"
            if not self._gate:
                self.reason = self.reason or "storage_fence"
        return self._gate and not self.reason

    def ready(self) -> bool:
        if self.store is not None or self.reason:
            return self.store is not None
        if not self.gate():
            return False
        from ..io.sqlite_scope import sqlite_owner_lane
        from ..local_storage.segment_store import SegmentStore
        from ..local_storage.stream_frames import SegmentError
        from .local_store_short_body import _catchup_grant
        from .turn_file_pack import _main_granted

        k0 = _k0()
        try:
            owner = self._stack.enter_context(k0._owner(self.root))
            ticket = _main_granted(self.root) and _catchup_grant(self.root, owner, require_ticket=True)
            if not ticket or not ticket.published:
                self.reason = "storage_fence"
                return False
            self._stack.enter_context(sqlite_owner_lane(self.root))
            db, _ = self._stack.enter_context(k0._state(owner, ticket, write=True, nonblocking=True))
            if k0._export_pending(db, ticket):
                self.reason = "export_pending"
                return False
            k0._install_file_row_step(db)
            k0._install_segment_step(db)
            # 月段追加各用自己的短事务。停服导回从整目录清单取已发表修订。
            db.commit()
            os.close(open_directory_beneath(self.root, (_SEGMENT_ROOT,), create=True, require_dir_fd=True))
            self.store = SegmentStore(self.root / _SEGMENT_ROOT, db, scope=owner.key, stream=RUN_DIR_STREAM)
            self.db, self.scope = db, owner.key
        except (OSError, ValueError, sqlite3.Error, k0.OwnerStateError, SegmentError) as exc:
            self.reason = exc.code if isinstance(exc, k0.OwnerStateError) else type(exc).__name__
            return False
        return True

    def put(self, key, revision, data):
        """追加一条（已有同修订即幂等），再从月段读回逐字节核对。"""
        from ..local_storage.stream_frames import SegmentError, SegmentRecord

        if self.db.execute(_HAS, (self.scope, RUN_DIR_STREAM, key, revision)).fetchone() is None:
            self.store.append(SegmentRecord(key, revision, self.now, data), source_stamp=revision)
        if self.store.read(key, revision).payload != data:
            raise SegmentError("segment_readback_failed: keep the original")


def _walk(base, stack):
    """纯骨架才返回 (目录, 正文, 锁)；任何别的文件、符号链接、多链接或超出项数都返回 None。"""
    dirs = {"": (base, os.fstat(base))}
    files, locks, pending, entries = {}, {}, [""], 0
    while pending:
        rel = pending.pop()
        fd = dirs[rel][0]
        # 独立目录偏移从开头读，绝不借用调用者 FD 上可能已推进的枚举游标。
        with ExitStack() as scan:
            scan_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            scan.callback(os.close, scan_fd)
            for entry in scan.enter_context(os.scandir(scan_fd)):
                name = entry.name
                entries += 1
                child = f"{rel}/{name}" if rel else name
                if entries > _UNIT_MAX_ENTRIES or (
                    child not in _DIRS and not _packable_file(child) and not _packable_lock(child)
                ):
                    return None
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode) and child in _DIRS:
                    sub = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    stack.callback(os.close, sub)
                    opened = os.fstat(sub)
                    if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                        return None
                    dirs[child] = (sub, opened)
                    pending.append(child)
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _packable_file(child):
                    files[child] = info
                elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and _packable_lock(child) and info.st_size == 0:
                    locks[child] = info
                else:
                    return None
    return dirs, files, locks


def _split(rel):
    parent, _, name = rel.rpartition("/")
    return parent, name


def _read_member(fd, name, info):
    limit = _k0()._OWNER_STATE_MAX_BYTES
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        data = read_at_most(handle, limit + 1)
        after = os.fstat(handle.fileno())
    if file_stamp(before) != file_stamp(info) or file_stamp(after) != file_stamp(info) or len(data) != info.st_size:
        raise RunPackKeep("recent_or_changed")
    return data


def _json_object(data, unreadable):
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RunPackKeep(unreadable) from exc
    if not isinstance(value, dict):
        raise RunPackKeep(unreadable)
    return value


def _peek(fd, name, limit):
    """预筛用的小读（标记、状态）：单链接普通文件且不超过上限才读，否则 (None, b"")。不核修订：打包时整份重读并核身份。"""
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                             dir_fd=fd)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return None, b""
        raise
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            return None, b""
        return info, read_at_most(handle, limit + 1)


class PackBudgetSpent(Exception):
    """本页打包额度已用完：这一运行留到下一页再打包（不改做退锁）。"""


def pack_run_directory(root: Path, parts: tuple[str, ...], base: int, chain: list, work: int | None, *, cutoff: int,
                       finished, scheduled, settle, borrow, session: RunPackSession, budget_left) -> int | None:
    """把一个本版新建、已结算的纯骨架运行整目录打包并退役；返回删掉的散件数。

    base/chain/work：调用方（run_workspace_locks._Run）已钉住的运行目录、其路径链身份与 work/，由调用方关闭。
    返回 None：不归本函数（没标记、有子代理、不是纯骨架、过大或门没开），调用方照旧只退役锁。
    抛 RunPackKeep（或 settle 抛出的保留原因）：未结算、写者在忙或期间有变化，整目录原样留着。
    抛 PackBudgetSpent：本页额度已尽，位置不动，下一页再来。"""
    owner_parts, (day, name) = parts[:-3], parts[-2:]
    owner = Path(root).joinpath(*owner_parts)
    relative = f"runs/{day}/{name}"
    limit = _k0()._OWNER_STATE_MAX_BYTES
    if work is None:
        return None
    with ExitStack() as stack:
        # 先看归属标记：旧版建的运行只花一次小读（没有标记键就不解析），交回锁退役。
        _, raw = _peek(work, "run_workspace.json", limit)
        if _MARK_TOKEN not in raw:
            return None
        identity = _json_object(raw, "identity_unreadable")
        if identity.get(RUN_PACK_ORIGIN_KEY) != RUN_PACK_ORIGIN:
            return None
        # 门没开（升代、K0 见证、导回）就同页每个运行只花上面一次小读，不读状态、不走目录、不查库。
        if not session.gate():
            return None
        state_info, raw = _peek(work, "state.json", limit)
        if state_info is None or state_info.st_mtime_ns > cutoff:
            raise RunPackKeep("recent_or_changed")
        state = _json_object(raw, "state_unreadable")
        status = str(state.get("status") or "").strip().upper()
        if status not in finished:
            raise RunPackKeep("run_open")
        # 还写着 RUNNING 的只有调度建的运行可能已结算（凭任务链接）；网关建的运行这里就留着，不走目录、不找链接。
        if status == "RUNNING" and identity.get("source") not in scheduled:
            raise RunPackKeep("not_scheduled_run")
        if state.get("child_run_ids"):
            return None  # 子代理与父轮共写这棵树（审查 537 P1）；本版不打包，照旧只退役六把锁。
        tree = _walk(base, stack)
        if tree is None:
            return None
        dirs, files, locks = tree
        if ("work/state.json" not in files or "work/run_workspace.json" not in files
                or sum(info.st_size for info in files.values()) > limit):
            return None
        if any(info.st_mtime_ns > cutoff for info in (*files.values(), *locks.values())) or any(
                info.st_mtime_ns > cutoff for _, info in dirs.values()):
            raise RunPackKeep("recent_or_changed")
        if not budget_left():
            raise PackBudgetSpent
        # 结算证明（查库，最贵，只给马上要打包的运行）：任务链接已关且静止、调度不再持有、没有待处理的指导与唤醒。
        # 链接只在身份里记的那个会话库里找（上面读过的同一份 run_workspace.json）。
        settle(state, identity)
        if not session.ready():
            return None
        data = {rel: _read_member(dirs[_split(rel)[0]][0], _split(rel)[1], info) for rel, info in files.items()}
        revisions = {rel: _revision(files[rel], data[rel]) for rel in sorted(files)}
        unit = json.dumps({"schema": _UNIT_SCHEMA, "root": relative, "files": revisions,
                           "dirs": {rel: f"{stat.S_IMODE(info.st_mode):04o}" for rel, (_, info) in dirs.items()},
                           "locks": sorted(locks)}, sort_keys=True, separators=(",", ":")).encode()
        newest = max(info.st_mtime_ns for info in files.values())
        try:
            for rel, revision in revisions.items():
                session.put(f"{relative}/{rel}", revision, data[rel])
            session.put(_UNIT_PREFIX + relative, f"v1-{newest}-0700-{hashlib.sha256(unit).hexdigest()}", unit)
        except _read_errors() as exc:
            # 追加或读回没核上：原目录一个文件都没动，下一页按同一修订幂等重来。
            raise OSError(errno.EIO, f"RUN_DIR_PACK_UNVERIFIED: {type(exc).__name__}", relative) from exc
        # 包已发表并读回。借全部原写锁，复核目录链、每层目录和每份正文/锁的身份都没动，再整目录一次 rename。
        for rel in sorted(locks):
            parent, _ = _split(rel[:-5])
            if not stack.enter_context(borrow(dirs[parent][0], owner.joinpath(*relative.split("/"), rel[:-5]))):
                raise RunPackKeep("writer_busy")
        os.close(open_directory_beneath(root, parts, require_dir_fd=True, expected_identities=tuple(chain)))
        for rel, (fd, info) in dirs.items():
            if file_stamp(os.fstat(fd)) != file_stamp(info):
                raise RunPackKeep("recent_or_changed")
        for rel, info in (*files.items(), *locks.items()):
            parent, leaf = _split(rel)
            try:
                current = os.stat(leaf, dir_fd=dirs[parent][0], follow_symlinks=False)
            except FileNotFoundError:
                raise RunPackKeep("recent_or_changed") from None
            if file_stamp(current) != file_stamp(info):
                raise RunPackKeep("recent_or_changed")
        day_fd = open_directory_beneath(root, parts[:-1], require_dir_fd=True)
        stack.callback(os.close, day_fd)
        staging = open_directory_beneath(owner, _STAGING, create=True, require_dir_fd=True)
        stack.callback(os.close, staging)
        staged = f"{day}.{name}.{time.time_ns()}"
        os.rename(name, staged, src_dir_fd=day_fd, dst_dir_fd=staging)
        for fd in (day_fd, staging):
            os.fsync(fd)
        from ..memory_store.retention_scan import record_moved_run_directory

        record_moved_run_directory(owner, owner / "runs" / day / name, (name, dirs[""][1].st_ino))
        return _remove_tree(staging, staged, dirs, {**files, **locks})


def _remove_tree(staging, staged, dirs, leaves):
    """删除刚 rename 进回收站的这棵树；用原目录 FD，只删核过身份的叶子与空目录。中断留残件，下一页清。"""
    removed = 0
    if sys.platform == "darwin":
        import ctypes

        unlinkat = ctypes.CDLL(None, use_errno=True).unlinkat
    for rel, info in leaves.items():
        parent, leaf = _split(rel)
        current = os.stat(leaf, dir_fd=dirs[parent][0], follow_symlinks=False)
        if file_stamp(current) != file_stamp(info):
            return removed
        fd = dirs[parent][0]
        if sys.platform == "darwin" and not _packable_lock(rel):
            # Darwin 的 AT_NODELETEBUSY 让内核和删除原子核验打开句柄。空锁由本次退役自己持有。
            if unlinkat(fd, os.fsencode(leaf), 0x4000):
                code = ctypes.get_errno()
                if code == errno.EBUSY:
                    raise RunPackKeep("writer_busy")
                raise OSError(code, os.strerror(code), rel)
        else:
            os.unlink(leaf, dir_fd=fd)
        removed += 1
    for rel in sorted((rel for rel in dirs if rel), key=lambda value: value.count("/"), reverse=True):
        parent, leaf = _split(rel)
        os.rmdir(leaf, dir_fd=dirs[parent][0])
    os.rmdir(staged, dir_fd=staging)
    return removed


def _run_in_place(owner_root, day, key):
    try:
        return stat.S_ISDIR(os.lstat(Path(owner_root, "runs", day, key)).st_mode)
    except FileNotFoundError:  # absent: the run is not back in place, so its restore may still be building
        return False


def sweep_run_pack_staging(owner_root: Path, session: RunPackSession) -> tuple[int, int]:
    """清掉回收站里上次中断留下的暂存树（其整目录清单已发表）；返回 (删掉的文件数, 删不了而留着的暂存树数)。门没开就不动。"""
    from .directory_paging import directory_page

    base = Path(owner_root).joinpath(*_STAGING)
    names, following, end = directory_page(Path(owner_root), _STAGING, session.staging_cursor, _STAGING_SWEEP_MAX_DIRS)
    session.staging_cursor = {} if end else following
    if not names or not session.ready():
        return 0, 0
    removed = unremovable = 0
    for name in names:
        restoring = name.startswith(_RESTORE_PREFIX)
        day, _, rest = name.removeprefix(_RESTORE_PREFIX).partition(".")
        key, _, stamp = rest.rpartition(".")
        if not (_day(day) and _key(key) and stamp.isdigit()):
            continue
        # 放回用的暂存在它的运行回到原处之前可能还在搭，不碰；回到原处以后剩下的只能是死掉的那次放回。
        if restoring and not _run_in_place(owner_root, day, key):
            continue
        try:
            unit = _published_unit(session, f"runs/{day}/{key}")
            if unit is None:
                continue
            with ExitStack() as stack:
                staging = open_directory_beneath(Path(owner_root), _STAGING, require_dir_fd=True)
                stack.callback(os.close, staging)
                removed += _remove_leftover(staging, name, stack, unit, restoring)
        except (*_read_errors(), RunPackKeep) as exc:  # keep: 只留下本棵暂存，计入本页 staging_unverified。
            _logger.warning("RUN_PACK_STAGING_KEPT path=%s reason=%s", base / name, exc)
            unremovable += 1
    return removed, unremovable


def _remove_leftover(parent, name, stack, unit, restoring):
    """移入暂存的原件可能在最后一次复核后又被写过。先核完整棵，再按核过的身份删除。"""
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    tree = _walk(fd, stack)
    if tree is None:
        raise RunPackKeep("unexpected_leftover")
    dirs, files, locks = tree
    if not restoring:  # 放回时中断留下的是未发布的副本，允许有半份正文。
        for rel, info in files.items():
            folder, leaf = _split(rel)
            data = _read_member(dirs[folder][0], leaf, info)
            if _revision(info, data) != unit["files"].get(rel):
                raise RunPackKeep(f"staging_changed: {rel}")
    return _remove_tree(parent, name, dirs, {**files, **locks})


# ---- 续作恢复 ----


def _write_member(parent, name, member):
    """按原字节、权限、mtime 独占新建一个正文并刷盘。"""
    payload, mtime_ns, mode = member
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=parent)
    with os.fdopen(fd, "wb") as handle:
        handle.write(payload)
        handle.flush()
        os.utime(fd, ns=(mtime_ns, mtime_ns))
        os.fsync(fd)
        return os.fstat(fd)


def _fill_member(parent, name, member):
    """原处已有目录时只补缺。先在旁边写完整，再不覆盖地改成本名；同名并发写入者保留。"""
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:  # absent: 当前目录还没有这个成员，才可发布包内副本。
        pass
    else:
        return
    temporary = f".restore-{os.getpid()}-{time.time_ns()}"  # 不带本名，长名字的正文也放得回去
    original = _write_member(parent, temporary, member)
    try:
        publish_exclusive(temporary, name, directory=parent)
    except FileExistsError:  # keep: 另一激活者已写好，不替换它的内容。
        pass
    finally:
        try:
            left = os.stat(temporary, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:  # absent: 已经改成本名，没有要收的暂存。
            left = None
        if left is not None and os.path.samestat(original, left):
            os.unlink(temporary, dir_fd=parent)


def _write_tree(owner, parts, unit, members, put):
    """按原清单建目录、恢复正文。只从原户根向下打开，不接受路径中的链接。put 是一个正文的写法：独占的暂存树里直接写本名，原处只补缺。"""
    for rel in sorted(unit["dirs"], key=lambda value: (value.count("/") + 1 if value else 0, value)):
        target = (*parts, *rel.split("/")) if rel else parts
        os.close(open_directory_beneath(owner, target, create=True, mode=int(unit["dirs"][rel], 8),
                                        require_dir_fd=True))
    for rel in sorted(members, key=lambda value: (value != "work/state.json", value)):
        if members[rel] is None:
            continue
        *folders, name = rel.split("/")
        if name in {"", ".", ".."}:
            raise ValueError(f"打包运行成员缺少文件名 {rel}")
        parent = open_directory_beneath(owner, (*parts, *folders), require_dir_fd=True)
        try:
            put(parent, name, members[rel])
        finally:
            os.close(parent)


def restore_packed_run(root: str | Path) -> bool:
    """续作要重新激活一个已打包的运行：把整目录清单所列正文按原字节、权限、mtime 放回原处。原处没有目录时整棵
    一次 rename 回来；原处已有目录（别人同时建的）只补缺的正文（state.json 最先），已在的文件不动。
    八份正文都在就只多八次 lstat。没有包返回 False；包坏抛 OSError，调用方不得在空目录上重开一轮。"""
    if all(os.path.lexists(Path(root).joinpath(*rel.split("/"))) for rel in _FILES):
        return False
    located = _locate(Path(root))
    if located is None or located[2] or not _stream_present(located[0]):
        return False
    owner, relative, _ = located
    try:
        with ExitStack() as stack:
            snapshot = _Snapshot(owner, stack, blocking=True)
            unit = snapshot.unit(relative)
            if unit is None:
                return False
            # 新运行只写用过的文件。清单里的目录和正文都在时没有任何东西要放回。
            if (all(os.path.lexists(Path(root) / rel) for rel in unit["files"])
                    and all((Path(root) / rel).is_dir() for rel in unit["dirs"])):
                return False
            members = {rel: snapshot.member(relative, rel) for rel in unit["files"]}
    except _read_errors() as exc:
        raise _unreadable(exc, root) from exc
    base = owner.joinpath(*relative.split("/"))
    if not os.path.lexists(base):
        # 原处什么都没有：整棵树先在回收站里按原样搭好，再一次 rename 回原处。死在半路时原处仍是空的，
        # 下次激活重新放回，暂存由运行页清扫；原处从不出现缺正文的 work/。
        _, day, key = relative.split("/")
        with ExitStack() as stack:
            staging = open_directory_beneath(owner, _STAGING, create=True, require_dir_fd=True)
            stack.callback(os.close, staging)
            name = f"{_RESTORE_PREFIX}{day}.{key}.{time.time_ns()}"
            os.mkdir(name, int(unit["dirs"][""], 8), dir_fd=staging)
            original = os.stat(name, dir_fd=staging, follow_symlinks=False)
            _write_tree(owner, (*_STAGING, name), unit, members, _write_member)
            destination = open_directory_beneath(owner, ("runs", day), create=True, require_dir_fd=True)
            stack.callback(os.close, destination)
            if not os.path.samestat(original, os.stat(name, dir_fd=staging, follow_symlinks=False)):
                raise OSError(f"恢复运行时暂存目录已变化 {name}")
            try:
                os.rename(name, key, src_dir_fd=staging, dst_dir_fd=destination)
            except OSError:
                if not os.path.lexists(base):
                    raise
                # 同时有别人在原处建了目录，暂存留给清扫，下面只补缺的正文。
            else:
                return True
    _write_tree(owner, tuple(relative.split("/")), unit, members, _fill_member)
    return True


__all__ = [
    "RUN_DIR_STREAM",
    "RUN_PACK_ORIGIN",
    "RUN_PACK_ORIGIN_KEY",
    "RunFileSource",
    "RunPackKeep",
    "PackBudgetSpent",
    "RunPackSession",
    "pack_run_directory",
    "packed_run_roots",
    "packed_run_state_paths",
    "packed_run_tool_output_index_paths",
    "project_packed_tool_indexes",
    "read_packed_run_file",
    "read_packed_run_files",
    "restore_packed_run",
    "run_pack_origin_due",
    "sweep_run_pack_staging",
]

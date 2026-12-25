
# LLM: 派生记录共用原写入/审计权威，索引比较只取必要列及流式正文，不另建记录或持久状态。
# LLM: C仅增加原scope本地IO分支，默认body→SQL/FTS/event顺序和身份不变；联验LocalStore/源撤权及partial测试。
# 模块用途: 管理原派生记录与正文，C末写消费同一次活来源；不再转导子代理私有TTL判据。
from __future__ import annotations

"""owns LocalStore record upsert, lookup, content-file paths, and row hydration.

这个文件只管'记录本身'。
新增/更新一条记录、按 ID 读取、把数据库行变成搜索结果、正文文件放在哪，都归这里。
"""

import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import threading
import time
import uuid
import weakref
from collections import Counter, OrderedDict
from collections.abc import Collection, Sequence
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from functools import partial
from itertools import batched
from pathlib import Path
from typing import Any

from ..common.derived_record_facts import (
    derived_metadata_scopes,
    derived_record_terminal,
    derived_run_keys,
    derived_terminal_expired,
    derived_timestamp,
)
from ..common.json_io import (
    locked_json_path,
    shared_json_file_lock,
    write_private_text_file_atomic_unlocked,
)
from ..common.nofollow_fs import (
    NoFollowPathError,
    ensure_private_dir,
    open_directory_beneath,
    open_readonly_file_beneath,
    unlink_file_beneath,
    write_text_atomic_beneath,
)
from ..common.sharded_dir_routing import confirm_and_mark_legacy_flat_empty
from ..common.sharded_dir_routing import ensure_routing_manifest as ensure_routing_manifest
from ..settings.defaults import DEFAULT_RETENTION_SCAN_SLICE_ENTRIES
from .body_chunks import (
    SelectedBodyRow,
    body_folder_private,
    delete_stored_body_in,
    empty_body_tables_in,
    has_body_evidence,
    read_stored_body,
    write_stored_body_in,
)
from .diagnostics import local_store_stage
from .events import EVENTS_DB_IDENTITY_KEY
from .models import PREVIEW_CHARS, LocalSearchResult
from .schema import LOCAL_DB_EPOCH_KEY, _ordinary_store, _wait_for_local_shadow_fence
from .search import fts_rowid_aligned
from .short_body_schema import projection_layout
from .short_body_ticket import (
    CLOSED_KEY,
    EXPORT_KEY,
    SHORT_BODY_CURSOR,
    ForegroundReadTicket,
)
from .short_body_ticket import (
    complete_preview as complete_preview,
)
from .short_body_ticket import (
    managed_body as managed_body,
)

_OPEN_BY_DIR_FD = os.open in os.supports_dir_fd
_UNOBSERVED_BODY_TICKET = object()
_DIGEST_CONTENT_NAME_RE = re.compile(r"^[0-9a-f]{64}\.txt$")

DERIVED_PRUNABLE_SOURCE_TYPES: frozenset[str] = frozenset({
    "subagent_dispatch", "subagent_work_log", "subagent_channel_probe",
    "subagent_runner_result", "subagent_run", "subagent_execution_context",
    "subagent_capability_route", "gateway_event", "gateway_request",
})
# 已结束派生记录可保留的秒数，不凭年龄删除未结责任或权威记录。
DERIVED_RECORD_TTL_SECONDS: float = 30.0 * 86400.0
_DERIVED_PENDING_FILES_KEY = "derived_prune_pending_files"
# 可重建维护投影版本，升级必须同时替换旧触发器，不能只沿用同名定义。
_DERIVED_STEP_REVISION = "2"
# 每次派生文件清理最多检查的文件数量。
_DERIVED_FILE_CLEANUP_MAX_FILES = 1000
# 每批派生文件清理的字节预算，首个大文件仍按原策略处理以免永久饥饿。
_DERIVED_FILE_CLEANUP_MAX_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True)
class LocalRecordInput:
    source_type: str
    source_id: str
    title: str
    content: str
    metadata: dict[str, Any] | None = None
    visibility: str = "private"
    record_id: object | None = None
    # 先排队、晚一点才写的行带着当时的时间；不给就是现在写。
    written_at: float | None = None


@dataclass(frozen=True)
class LocalRecordLogInput:
    source_type: str
    source_id: str
    title: str
    content: str
    metadata: dict[str, Any] | None = None
    visibility: str = "private"
    record_id: object | None = None
    event_type: str = "local_record_logged"
    # S2-7：调用方给出的精简事件载荷；None 时沿用 source_type/source_id/title 加全部 metadata。
    event_payload: dict[str, Any] | None = None
    written_at: float | None = None


@dataclass(frozen=True)
class _RecordCpuPrep:
    """在锁与 SQLite 写事务外完成纯 CPU 规范化与哈希计算。"""

    record_id: Any
    source_type: str
    source_id: str
    title: str
    metadata: dict[str, Any]
    metadata_json: str
    visibility: str
    content_hash: str


@dataclass(frozen=True)
class _PreparedRecord:
    record_id: str
    source_type: str
    source_id: str
    title: str
    content: str
    metadata: dict[str, Any]
    metadata_json: str
    visibility: str
    content_hash: str
    stored_path: str
    legacy_path: Path | None
    created_at: float
    now: float
    is_short: bool = False
    old_stored_path: str = ""
    stale_body_path: Path | None = None


# LLM: 文件流只读一块字符并精确比实际内容；保留errors=replace及尾部长度判断，不靠数据库hash替代内容验证。
# 函数用途: 不水合整份正文地检查索引文件内容是否一致。
def _content_stream_matches(handle, content):
    position = 0
    while chunk := handle.read(65536):
        if chunk != content[position:position + len(chunk)]:
            return False
        position += len(chunk)
    return position == len(content)


# LLM: 比较与水合共用原路径及UTF8/preview语义，读取模式不同不能让坏正文被误认一致。
# 类用途: 提供记录的路径解析、精确比较及完整读取辅助。
class _LocalStoreRecordHelpers:
    def _short_body_ticket_in(self, conn):
        # absent: _short_body_write_ticket 只在本库启用短正文后设置（local_store_short_body.py:185）；没有就是未启用
        writer = getattr(self, "_short_body_write_ticket", None)
        # absent: _foreground_short_body_reads 只在前台库设置（owner_resources.py:76）；没有就是非前台库
        if writer is not None or not getattr(self, "_foreground_short_body_reads", False):
            return writer
        # 只观察同一工作区已经发表的标记，绝不在前台启动激活、枚举进程或等待维护。
        if (self.root != self.db_path.parent or self.files_dir != self.root / "files"
                or self.events_path != self.root / "events.jsonl"):
            return None
        if not conn.in_transaction:
            conn.execute("BEGIN")
        # 不活跃的库只按主键找游标；不在此视图中读取 runtime.db 或创建维护状态。
        row = conn.execute("""SELECT value, (SELECT value FROM metadata WHERE key=?),
            (SELECT value FROM metadata WHERE key=?) FROM metadata WHERE key=?
            AND NOT EXISTS (SELECT 1 FROM metadata WHERE key IN (?,?))""",
            (EVENTS_DB_IDENTITY_KEY, LOCAL_DB_EPOCH_KEY, SHORT_BODY_CURSOR, EXPORT_KEY, CLOSED_KEY)).fetchone()
        return ForegroundReadTicket.from_metadata(self, row)

    @property
    def _short_body_ticket(self):
        # absent: _short_body_write_ticket 只在本库启用短正文后设置（local_store_short_body.py:185）；没有就是未启用
        writer = getattr(self, "_short_body_write_ticket", None)
        # absent: _foreground_short_body_reads 只在前台库设置（owner_resources.py:76）；没有就是非前台库
        if writer is not None or not getattr(self, "_foreground_short_body_reads", False):
            return writer
        with self._passive_connection() as conn:
            return self._short_body_ticket_in(conn)

    def _record_reader(self, conn):
        # Keep the row, the no-body proof and file hydration inside one read transaction.
        if not conn.in_transaction:
            conn.execute("BEGIN")
        ticket = self._short_body_ticket_in(conn)
        # absent: _foreground_short_body_reads 只在前台库设置（owner_resources.py:76）；没有就是非前台库
        read = (self._row_to_result if ticket is None and not getattr(self, "_foreground_short_body_reads", False)
                else partial(self._row_to_result, ticket=ticket))
        return lambda row, **kwargs: read(SelectedBodyRow(row, conn), **kwargs)

    # LLM: 只取比较需要的列；hash仅作快速否定，正文仍按原UTF8替换解码逐块精确比较，缺文件仍用原preview。
    # 函数用途: 判断派生索引的正文和元数据是否已一致，不水合整条记录或保留第二份正文。
    def record_matches(self, record: LocalRecordInput) -> bool:
        with self._connection() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            ticket = self._short_body_ticket_in(conn)
            columns = ("*" if ticket else
                       "id, content_hash, metadata_json, content_path, content_preview, created_at, updated_at")
            row = conn.execute(f"SELECT {columns} FROM records WHERE id = ?", (record.record_id,)).fetchone()
            if row is None:
                return False
            if row['content_hash'] != hashlib.sha256(record.content.encode('utf-8')).hexdigest():
                return False
            return (json.loads(row['metadata_json'] or '{}') == (record.metadata or {})
                    and self._content_matches(SelectedBodyRow(row, conn), record.content) and self._current_body_row(row, ticket))

    def _current_body_row(self, row, ticket):
        # 工作区换代、回导或原行改变时，不把旧行当作当前可见的结果。
        if not ticket:
            return True
        with self._passive_connection() as conn:
            if not ticket.check_local(self, conn):
                return False
            fresh = conn.execute("SELECT * FROM records WHERE id=?", (row["id"],)).fetchone()
            return fresh is not None and all(row[k] == fresh[k] for k in fresh.keys() if k in row.keys())

    def _no_table_body(self, row):
        private = body_folder_private(self.db_path.parent)
        return private is False or (private is True and isinstance(row, SelectedBodyRow) and empty_body_tables_in(
            # absent: _body_table_locations 只在建库那一步设置（schema.py:290）；没走那一步的库就没有正文表位置提示
            row.connection, getattr(self, "_body_table_locations", None)))

    def _db_body(self, row, compare_to=None):
        private = body_folder_private(self.db_path.parent)
        if private is False:
            return None
        if isinstance(row, SelectedBodyRow):
            if private is True and empty_body_tables_in(
                # absent: _body_table_locations 只在建库那一步设置（schema.py:290）；没走那一步的库就没有正文表位置提示
                row.connection, getattr(self, "_body_table_locations", None),
            ):
                return None
            if private is True and row.connection is not None:
                return read_stored_body(row.connection, row, text=compare_to is None, compare_to=compare_to)
        # Presence, a stale layout hint or an unknown folder is not permission to read body bytes
        # through a normal connection. Keep the existing validated passive path and revision checks.
        with self._passive_connection() as conn:
            return read_stored_body(conn, row, text=compare_to is None, compare_to=compare_to)

    def _fallback_content(self, row, compare_to=None):
        body = self._db_body(row, compare_to)
        if compare_to is None:
            return row["content_preview"] if body is None else body.text
        return row["content_preview"] == compare_to if body is None else body.matches

    def _vanished_short_body(self, row, exc):
        if not exc.unlinked_during_open or managed_body(self, row) is None:
            return False
        if complete_preview(row) is None:
            if self._no_table_body(row):
                return False
            with self._passive_connection() as conn:
                if not has_body_evidence(conn, row["id"]):
                    return False
        # 只把确认消失的托管完整正文按缺件读；持票前台还须在返回前复核票和原行。
        try:
            with self._open_content(row["content_path"]):
                return False
        except FileNotFoundError:
            return True

    # LLM: 读取顺序先库后老 txt；库内命中直接比对，无库正文时再回退读磁盘，陈旧 txt 绝不遮挡库内新正文。
    # 函数用途: 验证派生正文与canonical投影完全一致，内存只多一块，不生成完整返回正文。
    def _content_matches(self, row, content: str) -> bool:
        if (body := self._db_body(row, content)) is not None:
            return body.matches
        try:
            with self._open_content(row['content_path']) as handle:
                return _content_stream_matches(handle, content)
        except FileNotFoundError:
            return row["content_preview"] == content
        except NoFollowPathError as exc:
            if not self._vanished_short_body(row, exc):
                raise
            return row["content_preview"] == content

    def _open_content(self, stored_path: str):
        path = self._resolve_content_path(stored_path)
        try:
            parts = path.relative_to(self.files_dir).parts
        except ValueError:
            # 保留旧库明确记录的外部正文路径。
            return path.open("r", encoding="utf-8", errors="replace")
        descriptor = open_readonly_file_beneath(self.files_dir, parts)
        try:
            return os.fdopen(descriptor, "r", encoding="utf-8", errors="replace")
        except BaseException:
            os.close(descriptor)
            raise

    def _row_to_result(self, row: sqlite3.Row, *, score: float = 0.0,
                       ticket=_UNOBSERVED_BODY_TICKET) -> LocalSearchResult | None:
        # 直接水合旧行的调用没有选行票，仍沿原合同核当前行；明确观察到的 None 则保持原选行视图。
        if ticket is _UNOBSERVED_BODY_TICKET:
            ticket = self._short_body_ticket
        metadata = json.loads(row["metadata_json"] or "{}")
        content, path = self._read_content_and_path(row)
        if not self._current_body_row(row, ticket):
            return None
        return LocalSearchResult(
            id=row["id"],
            source_type=row["source_type"],
            source_id=row["source_id"],
            title=row["title"],
            content=content,
            metadata=metadata,
            visibility=row["visibility"],
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            score=score,
            content_path=path,
        )

    def _read_content(self, row: sqlite3.Row) -> str:
        ticket = self._short_body_ticket
        content = self._read_content_and_path(row)[0]
        if not self._current_body_row(row, ticket):
            raise BlockingIOError("local_store_rebuild_content_changed")
        return content

    def _read_content_and_path(self, row):
        """先查库内短正文，无库正文时回退读老磁盘 txt；库内命中返回空 content_path。"""
        if (body := self._db_body(row)) is not None:
            return body.text, ""
        try:
            with self._open_content(row["content_path"]) as handle:
                return handle.read(), row["content_path"]
        except FileNotFoundError:
            return row["content_preview"], ""
        except NoFollowPathError as exc:
            if not self._vanished_short_body(row, exc):
                raise
            return row["content_preview"], ""

    def _content_file(self, record_id: str) -> Path:
        ident = str(record_id)
        if not ident or ident in {".", ".."} or any(char in ident for char in ("/", "\\", "\x00")):
            raise ValueError("local store record ID must be a single path component")
        bucket = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:2]
        return self.files_dir / bucket / f"{ident}.txt"

    def _legacy_content_file(self, record_id: str) -> Path:
        return self.files_dir / f"{record_id}.txt"

    def _digest_content_file(self, content_hash: str) -> Path:
        if not isinstance(content_hash, str) or len(content_hash) != 64:
            raise ValueError("local store digest must be a 64-char hex sha256")
        return self.files_dir / content_hash[:2] / f"{content_hash}.txt"

    def _is_digest_content_path(self, path: Path) -> bool:
        try:
            rel = Path(os.path.abspath(path)).relative_to(Path(os.path.abspath(self.files_dir)))
        except ValueError:  # absent: 不在 files/ 下的路径不是摘要正文
            return False
        if len(rel.parts) != 2:
            return False
        bucket, filename = rel.parts
        return (
            len(bucket) == 2
            and _DIGEST_CONTENT_NAME_RE.fullmatch(filename) is not None
            and filename.startswith(bucket)
        )


    def _stored_path(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return str(path)

    def _resolve_content_path(self, stored_path: str) -> Path:
        path = Path(stored_path)
        if path.is_absolute():
            return path
        return self.root / path


def _is_record_id_component(record_id: str) -> bool:
    return record_id not in {".", ".."} and not any(char in record_id for char in ("/", "\\", "\x00"))


def _delete_record_fts_row(store, conn, record_id):
    found = conn.execute("SELECT rowid FROM records WHERE id = ?", (record_id,)).fetchone()
    store._delete_fts_row(conn, record_id, found[0] if found else None)


# LLM: 派生正文与SQLite记录共享原schema/连接工厂；删除只清精确canonical正文，错误必须向恢复层传播。

# 类用途: 写入或擦除原派生记录，保留正文先写的真实partial。
class _LocalStoreRecordWriter(_LocalStoreRecordHelpers):
    # LLM: 正文先写的upsert与TTL提交后unlink共持数据库级派生文件锁，避免删掉尚未提交的新正文；锁等待不进入C末门。
    # 函数用途: 新增或更新同一原记录，C每个末写须当前原scope。
    def upsert_record(
        self,
        params: LocalRecordInput | None = None,
        *,
        source_type: str | None = None,
        source_id: str | None = None,
        title: str | None = None,
        content: str | None = None,
        metadata: dict[str, Any] | None = None,
        visibility: str = "private",
        record_id: object | None = None,
    ) -> LocalSearchResult:

        params = params or LocalRecordInput(
            source_type=str(source_type),
            source_id=str(source_id),
            title=str(title),
            content=str(content),
            metadata=metadata,
            visibility=visibility,
            record_id=record_id,
        )
        return _upsert_record_serialized(self, params)

    def upsert_records(self, records: Sequence[LocalRecordInput | LocalRecordLogInput]) -> list[LocalSearchResult]:
        """在单次锁与单笔 SQLite 事务内批量写入多条记录；带附加事件的记录，那条事件也在同一笔里。"""
        return _upsert_records_batch(self, records)

    def _write_body_unlocked(self, path: Path, body: str) -> None:
        try:
            parts = path.relative_to(self.files_dir).parts
        except ValueError:
            write_private_text_file_atomic_unlocked(path, body)
            return
        # 正文和目录都经受信根逐段打开，分桶替换不能写到外部目录。
        ensure_private_dir(self.files_dir)
        write_text_atomic_beneath(self.files_dir, parts, body.replace("\n", os.linesep))

    def _write_body_locked(self, path: Path, body: str) -> None:
        if _held_record_body_lock_path.get() == os.path.abspath(path):
            self._write_body_unlocked(path, body)
            return
        _ensure_body_parent_dir(self, path)
        with locked_json_path(path):
            self._write_body_unlocked(path, body)

    def _write_digest_body_if_absent(self, path: Path, body: str) -> None:
        """内容寻址长正文一次写入不可变：同摘要文件已存在且内容匹配时直接复用，不新建锁文件。"""
        try:
            info = path.lstat()
        except FileNotFoundError:  # absent: 这份内容的摘要文件还没有人写过，下面接着写
            info = None
        if info is not None and stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            with self._open_content(self._stored_path(path)) as handle:
                if _content_stream_matches(handle, body):
                    return
        self._write_body_unlocked(path, body)

    # LLM: 正文的原子保存已同步桶内文件；迁移还须在 SQL 提交前同步桶在根中的目录项。
    # 函数用途: 将新桶目录项持久化后再允许提交权威路径。
    def _sync_migrated_bucket(self) -> None:
        if not _OPEN_BY_DIR_FD:
            return
        descriptor = open_directory_beneath(self.files_dir, (), require_dir_fd=True)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _unlink_body(self, path: Path) -> None:
        try:
            parts = path.relative_to(self.files_dir).parts
        except ValueError:
            path.unlink(missing_ok=True)
        else:
            unlink_file_beneath(self.files_dir, parts)

    def _prepare_record_cpu(self, params: LocalRecordInput) -> _RecordCpuPrep:
        """在进入派生锁和 SQLite 事务前完成纯 CPU 字段规范化与哈希计算。"""
        clean_source_type = params.source_type.strip() or "unknown"
        clean_source_id = params.source_id.strip() or str(uuid.uuid4())
        clean_title = params.title.strip() or clean_source_id
        clean_record_id = params.record_id or self.make_record_id(clean_source_type, clean_source_id)
        metadata = params.metadata or {}
        return _RecordCpuPrep(
            record_id=clean_record_id,
            source_type=clean_source_type,
            source_id=clean_source_id,
            title=clean_title,
            metadata=metadata,
            metadata_json=json.dumps(metadata, ensure_ascii=False, sort_keys=True),
            visibility=str(params.visibility),
            content_hash=hashlib.sha256(params.content.encode("utf-8")).hexdigest(),
        )

    # LLM: 短正文(<=PREVIEW_CHARS)直入 local.db 不写磁盘文件；长正文写内容寻址摘要文件，无 .lock 旁车。
    # 函数用途: 准备记录参数；长正文按摘要路径原子落盘（已存在则复用），短正文零磁盘写入。
    def _prepare_record(
        self,
        params: LocalRecordInput,
        conn: sqlite3.Connection,
        *,
        write_content: bool = True,
        _cpu_prep: _RecordCpuPrep | None = None,
    ) -> _PreparedRecord:
        cpu = _cpu_prep if _cpu_prep is not None else self._prepare_record_cpu(params)
        is_short = len(params.content) <= PREVIEW_CHARS
        sharded_path = self._content_file(cpu.record_id)
        content_path = sharded_path if is_short else self._digest_content_file(cpu.content_hash)
        legacy_path = self._legacy_content_file(cpu.record_id)
        old = conn.execute(
            "SELECT created_at, content_path FROM records WHERE id=?", (cpu.record_id,),
        ).fetchone()
        old_stored_path = str(old["content_path"] or "") if old is not None else ""
        old_resolved = self._resolve_content_path(old_stored_path) if old_stored_path else None
        migrate_legacy = old_resolved == legacy_path
        stale_body_path = None
        if old_resolved == sharded_path:
            has_db_body = conn.execute(
                "SELECT 1 FROM ls_body_revision WHERE record_id = ? LIMIT 1",
                (cpu.record_id,),
            ).fetchone() is not None
            if not has_db_body and os.path.lexists(sharded_path):
                stale_body_path = sharded_path
        if write_content and not is_short:
            self._write_digest_body_if_absent(content_path, params.content)
            if migrate_legacy:
                self._sync_migrated_bucket()
        now = params.written_at or time.time()
        return _PreparedRecord(
            record_id=cpu.record_id,
            source_type=cpu.source_type,
            source_id=cpu.source_id,
            title=cpu.title,
            content=params.content,
            metadata=cpu.metadata,
            metadata_json=cpu.metadata_json,
            visibility=cpu.visibility,
            content_hash=cpu.content_hash,
            stored_path=self._stored_path(content_path),
            legacy_path=legacy_path if migrate_legacy else None,
            created_at=float(old["created_at"]) if old else now,
            now=now,
            is_short=is_short,
            old_stored_path=old_stored_path,
            stale_body_path=stale_body_path,
        )

    def _upsert_record_row(self, conn: sqlite3.Connection, record: _PreparedRecord) -> None:
        conn.execute(
            """
            INSERT INTO records (
                id, source_type, source_id, title, content_path, content_hash,
                content_preview, metadata_json, visibility, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                source_type=excluded.source_type,
                source_id=excluded.source_id,
                title=excluded.title,
                content_path=excluded.content_path,
                content_hash=excluded.content_hash,
                content_preview=excluded.content_preview,
                metadata_json=excluded.metadata_json,
                visibility=excluded.visibility,
                updated_at=excluded.updated_at
            """,
            (
                record.record_id,
                record.source_type,
                record.source_id,
                record.title,
                record.stored_path,
                record.content_hash,
                record.content[:PREVIEW_CHARS],
                record.metadata_json,
                record.visibility,
                record.created_at,
                record.now,
            ),
        )

    # LLM: 原事件构造/载荷只在_record_event一处；C仅透传同events_path已持锁append叶，默认不加keyword。
    # 函数用途: 登记原upsert事件，不重建第二事件算法。
    def _record_upsert_event(self, conn: sqlite3.Connection, record: _PreparedRecord, *, append_records=None) -> None:
        self._record_event(
            conn,
            "record_upserted",
            record.record_id,
            {
                "source_type": record.source_type,
                "source_id": record.source_id,
                "title": record.title,
                "visibility": record.visibility,
                "content_hash": record.content_hash,
            },
            **({} if append_records is None else {"append_records": append_records}),
        )

    # LLM: 删除派生记录全程持同一派生记录锁；内容寻址长正文按引用计数在提交后无引用时擦删，库内短正文同事务删除。
    # 函数用途: 串行移除同一派生记录，保护共享摘要正文不被误删并清干净库内正文与旧外置副本。
    def delete_record(self, record_id: str) -> bool:
        """Delete one derived record and scrub its externalized content file."""

        clean_id = str(record_id or "").strip()
        if not clean_id:
            return False
        # absent: _short_body_write_ticket 只在本库启用短正文后设置（local_store_short_body.py:185）；没有就是未启用
        active = getattr(self, "_short_body_write_ticket", None)
        with _derived_mutation_lock(self):
            with self._connection() as conn:
                # 先拒绝回导前的旧句柄，不能擦了已导回的明文才发现票已撤销。
                if active:
                    active.check_local(self, conn)
                row = conn.execute(
                    "SELECT content_path, content_hash, source_type, source_id FROM records WHERE id = ?",
                    (clean_id,),
                ).fetchone()
            if row is None:
                return self._delete_orphan_content(clean_id)

            stored_path = str(row["content_path"] or "")
            content_path = self._resolve_content_path(stored_path)
            is_digest = self._is_digest_content_path(content_path)
            # 内容寻址摘要文件可能被多条记录共享，提交前绝不擦写；普通老文件保留先擦后删契约。
            bodies = []
            for path in self._record_bodies(clean_id, content_path):
                if is_digest and os.path.abspath(path) == os.path.abspath(content_path):
                    continue
                try:
                    path.lstat()
                except FileNotFoundError:
                    continue
                bodies.append(path)
            self._wipe_record_bodies(bodies)
            still_referenced = False
            with self._connection() as conn:
                conn.execute("PRAGMA secure_delete=ON")
                if active:
                    conn.execute("BEGIN IMMEDIATE")
                    active.check_local(self, conn)
                if self.fts_available or (active and _records_fts_table_exists(conn)):
                    _delete_record_fts_row(self, conn, clean_id)
                delete_stored_body_in(conn, clean_id)
                conn.execute("DELETE FROM records WHERE id = ?", (clean_id,))
                if is_digest:
                    still_referenced = conn.execute(
                        "SELECT 1 FROM records WHERE content_path = ? LIMIT 1",
                        (stored_path,),
                    ).fetchone() is not None
                self._record_event(
                    conn,
                    "record_deleted",
                    clean_id,
                    {
                        "source_type": str(row["source_type"] or ""),
                        "source_id": str(row["source_id"] or ""),
                        "content_hash": str(row["content_hash"] or ""),
                    },
                )
                conn.commit()
            self._unlink_wiped_record_bodies(bodies)
            if is_digest and not still_referenced:
                self._scrub_and_unlink_digest_body(content_path)
        checkpoint = getattr(self, "_truncate_redacted_wal", None)
        if callable(checkpoint):
            checkpoint()
        return True

    def _scrub_and_unlink_digest_body(self, path: Path) -> None:
        """无引用摘要正文在提交后擦空并脱链，不创建 .lock 旁车文件。"""
        try:
            path.lstat()
        except FileNotFoundError:  # absent: 摘要文件已由别的清理删掉，没有要擦的内容
            return
        try:
            self._write_body_unlocked(path, "")
            self._unlink_body(path)
        except OSError:  # keep: 记录已经提交；没人引用的正文由保留期清理再删，不改报这次写入失败
            pass

    # LLM: 调用方已持派生记录锁；无SQL行时只检查规范单组件ID对应的分桶与旧平铺正文，不相信外部路径；擦除失败向上传递以便恢复重试。
    # 函数用途: 在已持派生锁内擦除原canonical孤立正文，失败保原异常与恢复事实。
    def _delete_orphan_content(self, record_id: str) -> bool:
        if not _is_record_id_component(record_id):
            return False
        bodies = []
        for candidate in (self._content_file(record_id), self._legacy_content_file(record_id)):
            if candidate not in bodies and (candidate.exists() or candidate.is_symlink()):
                bodies.append(candidate)
        if not bodies:
            return False
        self._wipe_record_bodies(bodies)
        self._unlink_wiped_record_bodies(bodies)
        return True

    def _wipe_record_bodies(self, bodies: Collection[Path]) -> None:
        # 先擦除明文；后续 unlink 失败也只会留下空文件。
        for path in bodies:
            self._write_body_locked(path, "")

    def _unlink_wiped_record_bodies(self, bodies: Collection[Path]) -> None:
        for path in bodies:
            try:
                self._unlink_body(path)
            except OSError:
                pass

    # LLM: 迁移提交后旧平铺正文的 unlink 失败或进程中断时，旧明文只剩这份孤儿副本；路径由单组件记录 ID 推出，
    #   删除记录时与当前正文一起先擦后删。新写者只写分桶路径，擦平铺路径碰不到尚未提交的新正文（T8-04）。
    # 函数用途: 列出删除记录要擦除的正文：当前正文，加上仍在磁盘上、不是当前正文的旧版平铺副本。
    def _record_bodies(self, record_id: str, content_path: Path) -> tuple[Path, ...]:
        if not _is_record_id_component(record_id):
            return (content_path,)
        legacy = self._legacy_content_file(record_id)
        if (os.path.abspath(legacy) == os.path.abspath(content_path)
                or not (legacy.exists() or legacy.is_symlink())):
            return (content_path,)
        return (content_path, legacy)

    # LLM: 直接从已提交的 prepared 构造返回对象，避免每写一条再开连接重读一次 DB。
    # 函数用途: 在 SQL 提交后返回同一记录，短正文 content_path 为空串。
    def _prepared_record_result(self, prepared: _PreparedRecord) -> LocalSearchResult:
        return LocalSearchResult(
            id=prepared.record_id,
            source_type=prepared.source_type,
            source_id=prepared.source_id,
            title=prepared.title,
            content=prepared.content,
            metadata=prepared.metadata,
            visibility=prepared.visibility,
            created_at=prepared.created_at,
            updated_at=prepared.now,
            content_path="" if prepared.is_short else prepared.stored_path,
        )


class _LocalStoreRecordLogger:
    def log_record(
        self,
        params: LocalRecordLogInput | None = None,
        *,
        source_type: str | None = None,
        source_id: str | None = None,
        title: str | None = None,
        content: str | None = None,
        metadata: dict[str, Any] | None = None,
        visibility: str = "private",
        record_id: object | None = None,
        event_type: str = "local_record_logged",
        event_payload: dict[str, Any] | None = None,
    ) -> LocalSearchResult:

        params = params or LocalRecordLogInput(
            source_type=str(source_type),
            source_id=str(source_id),
            title=str(title),
            content=str(content),
            metadata=metadata,
            visibility=visibility,
            record_id=record_id,
            event_type=event_type,
            event_payload=event_payload,
        )
        metadata = params.metadata or {}
        from ..io.sqlite_scope import sqlite_connection_reuse

        values = LocalRecordInput(
            source_type=params.source_type,
            source_id=params.source_id,
            title=params.title,
            content=params.content,
            metadata=metadata,
            visibility=params.visibility,
            record_id=params.record_id,
        )
        event = _logged_event(params)
        with sqlite_connection_reuse():
            try:
                json.dumps(event[1], ensure_ascii=False, sort_keys=True)
            except (TypeError, ValueError):
                self.upsert_record(values)  # 附加审计写不出来：主记录照旧留下，再把原来的错报上去。
                raise
            # 同一步合事务：records + ls_body + records_fts + 两条 events 一次提交、一次 JSONL 追加。
            return _upsert_record_serialized(self, values, extra_event=event)

    def get_record(self, record_id: str) -> LocalSearchResult | None:
        """按 ID 读取一条记录。"""

        self.take_waiting_rows()
        with self._connection() as conn:
            read = self._record_reader(conn)
            row = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
            return read(row) if row else None

    # 函数用途: 一条要写的记录在库里的编号，和写入时算的一样。
    def record_id_of(self, params: LocalRecordInput | LocalRecordLogInput) -> str:
        return str(params.record_id or self.make_record_id(params.source_type.strip() or "unknown", params.source_id.strip()))

    # 函数用途: 这些记录最后一次写入的时间；没有的不在结果里。
    def record_times(self, record_ids: Sequence[str]) -> dict[str, float]:
        with self._connection() as conn:
            return dict(conn.execute("SELECT id, updated_at FROM records WHERE id IN (SELECT value FROM json_each(?))",
                                     (json.dumps(list(record_ids)),)).fetchall())

    @staticmethod
    def make_record_id(source_type: str, source_id: str) -> str:
        """按来源生成稳定记录 ID。"""

        digest = hashlib.sha256(f"{source_type}\0{source_id}".encode()).hexdigest()
        return f"rec-{digest[:24]}"


class LocalStoreRecordMixin(_LocalStoreRecordWriter, _LocalStoreRecordLogger):
    """LocalStore record write, lookup, and log APIs."""

    # LLM: 仅白名单无引用可信终态可删；旧关键词保持兼容，新保留上下文只接受now/protected_refs，未知键仍拒绝。
    # 函数用途: 分批移除30天外的派生归档；dry_run纯查询，正文只在提交后安全清理。
    def prune_derived_records(
        self, *, before: float | None = None, ttl_seconds: float = DERIVED_RECORD_TTL_SECONDS,
        source_types: Collection[str] | None = None, protected_record_ids: Collection[str] = (),
        protected_source_ids: Collection[str] = (), max_delete: int = 1000, dry_run: bool = False,
        now: datetime | float | None = None, protected_refs: Collection[str] | None = None,
        options: dict[str, Any] | None = None,
        max_scan: int | None = None,
        _watch_projection: bool = False,
    ) -> dict[str, Any]:
        """支持显式now(datetime/float)与protected_refs；后者缺省时只读收集当前owner的pins。"""
        if options:
            for key in options:
                if key not in {"now", "protected_refs"}:
                    raise TypeError(f"prune_derived_records() got an unexpected keyword argument {key!r}")
            now = options.get("now", now)
            protected_refs = options.get("protected_refs", protected_refs)
        sources = DERIVED_PRUNABLE_SOURCE_TYPES if source_types is None else frozenset(source_types)
        if not sources <= DERIVED_PRUNABLE_SOURCE_TYPES:
            raise ValueError("derived pruning accepts only explicit derived source types")
        if not isinstance(max_delete, int) or isinstance(max_delete, bool) or max_delete < 0:
            raise ValueError("max_delete must be a nonnegative integer")
        ttl = float(ttl_seconds)
        current = now.timestamp() if isinstance(now, datetime) else time.time() if now is None else float(now)
        cutoff = float(before) if before is not None else current - ttl
        if not math.isfinite(ttl) or ttl < 0 or not math.isfinite(cutoff) or not math.isfinite(current):
            raise ValueError("derived TTL and cutoff must be finite")
        refs = _derived_owner_ref_ids(self, current) if protected_refs is None else set(protected_refs)
        plan = _DerivedPrunePlan(cutoff, sources, frozenset(protected_record_ids) | refs,
                                 frozenset(protected_source_ids) | refs, max_delete).for_store(self)
        if max_scan is not None:
            if type(max_scan) is not int or max_scan <= 0:
                raise ValueError("max_scan must be a positive integer")
            return _prune_derived_step(self, plan, dry_run, max_scan, watch_projection=_watch_projection)
        return _prune_derived_records(self, plan, dry_run)


# LLM: 覆盖data、local_store及workspace/runtime/workspaces/*/local_store四种规范owner库布局；非规范路径返回None。
# 函数用途: 从已知LocalStore数据库路径反解所属owner根目录。
def _resolve_local_store_owner(db_path: Path) -> Path | None:
    parent = db_path.parent
    if parent.name == "data":
        return parent.parent.resolve()
    if parent.name != "local_store":
        return None
    if parent.parent.name == "data":
        return parent.parent.parent.resolve()
    if (
        len(db_path.parents) >= 6
        and db_path.parents[2].name == "workspaces"
        and db_path.parents[3].name == "runtime"
        and db_path.parents[4].name == "workspace"
    ):
        return db_path.parents[5].resolve()
    return parent.parent.resolve()


# 函数用途: 从当前数据库所属 owner 读取引用证明，非规范库没有 owner 上下文。
def _derived_owner_ref_ids(store, current):
    owner = _resolve_local_store_owner(store.db_path)
    if owner is None:
        return set()
    from ..memory_store.retention_scan import owner_protected_ref_ids

    return owner_protected_ref_ids(owner, current)


def _body_key(path: Path) -> str:
    """只作比较键，不能代替原始路径的归属、逐级 no-follow 或实际文件核验。"""
    # 正文可能尚未物化或已退役。其余解析错误不能降级成“不共享”。
    return os.path.realpath(path, strict=os.path.ALLOW_MISSING)


def _body_prefixes(store):
    """只做正向引用等价比较；不据此前缀授予文件访问权。"""
    root = store.files_dir
    return (_body_key(root) + os.sep, str(root) + os.sep, store._stored_path(root) + "/")


def _body_pin_keys(store, sources):
    """只点查本库的增量路径；根以下不能跟随引用去解析任意目标。"""
    if not sources:
        return
    prefixes = _body_prefixes(store)
    canonical = Path(prefixes[0])
    for key in sources:
        if not key.startswith(prefixes):
            continue
        tail = Path(next(key[len(p):] for p in prefixes if key.startswith(p)))
        if tail.anchor or not tail.parts or ".." in tail.parts:
            raise ValueError("LOCAL_STORE_BODY_REFERENCE_UNVERIFIED")
        current = canonical
        for part in tail.parts:
            current /= part
            try:
                if stat.S_ISLNK(current.lstat().st_mode):
                    raise ValueError("LOCAL_STORE_BODY_REFERENCE_UNVERIFIED")
            except FileNotFoundError:
                break
        yield str(canonical / tail)


# LLM: 只携带本批不可变条件，不保存正文、连接或当前提交门的来源。
# 类用途: 打包TTL批次的白名单、引用保护和资源上限。
@dataclass(frozen=True)
class _DerivedPrunePlan:
    cutoff: float
    sources: frozenset[str]
    protected_records: frozenset[str]
    protected_sources: frozenset[str]
    limit: int
    body_prefixes: tuple[str, ...] = ()

    def for_store(self, store):
        # 不遍历全户引用，不改 ID、旧签名或跨库差分。
        return replace(self, body_prefixes=_body_prefixes(store)) if self.protected_sources else self

    def protects_body(self, path):
        if path in self.protected_sources:
            return True
        for prefix in self.body_prefixes:
            if path.startswith(prefix):
                suffix = path[len(prefix):]
                return any(p + suffix in self.protected_sources for p in self.body_prefixes if p != prefix)
        return False


# LLM: 只活在一次持锁清理内；预算限制本批文件数和hash读取字节，不决定业务状态或丢弃欠账。
# 类用途: 合并本批路径引用、活跃组和剩余文件IO预算。
@dataclass
class _DerivedFileCleanupState:
    live_paths: set[Path]
    parents: dict[str, str]
    blocked: set[str]
    remaining_bytes: int


# 由 _upsert_record_serialized 在进入派生锁前设为 True；其余删除与清理默认走排他锁，不改单参签名。
_derived_mutation_shared: ContextVar[bool] = ContextVar("_derived_mutation_shared", default=False)
# 仅在 _upsert_record_serialized 已持有规范正文路径跨进程锁时设为该路径，避免 _write_body_locked 重入死锁。
_held_record_body_lock_path: ContextVar[str | None] = ContextVar("_held_record_body_lock_path", default=None)


def _ensure_body_parent_dir(store, path: Path) -> None:
    """在获取跨进程正文锁前补齐受管分桶目录，避免锁文件因父目录缺失失败。"""
    if path.is_relative_to(store.files_dir):
        ensure_private_dir(store.files_dir)
        ensure_private_dir(path.parent, canonical_root=store.files_dir)


class _DerivedMutationRWLock:
    """写者优先的进程内读写锁，避免并发 upsert 互相阻塞同时防止删除/清理饥饿。"""

    __slots__ = ("_cond", "_readers", "_writers_waiting", "_writer_active", "__weakref__")

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writers_waiting = 0
        self._writer_active = False

    @contextmanager
    def shared(self):
        with self._cond:
            while self._writer_active or self._writers_waiting > 0:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                if self._readers == 0:
                    self._cond.notify_all()

    @contextmanager
    def exclusive(self, *, blocking=True):
        acquired = False
        with self._cond:
            if not blocking and (self._writer_active or self._readers or self._writers_waiting):
                raise BlockingIOError("derived mutation lane busy")
            self._writers_waiting += 1
            try:
                while self._writer_active or self._readers > 0:
                    self._cond.wait()
                self._writer_active = True
                acquired = True
            finally:
                self._writers_waiting -= 1
                if not acquired and self._writers_waiting == 0 and not self._writer_active:
                    self._cond.notify_all()
        try:
            yield
        finally:
            with self._cond:
                self._writer_active = False
                self._cond.notify_all()


class _RecordIdLock:
    """支持弱引用回收的单记录互斥锁包装，串行化同 record_id 的正文写与 SQL 提交。"""

    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


_DERIVED_RW_LOCKS_GUARD = threading.Lock()
_DERIVED_RW_LOCKS: weakref.WeakValueDictionary[Path, _DerivedMutationRWLock] = weakref.WeakValueDictionary()
_RECORD_ID_LOCKS_GUARD = threading.Lock()
_RECORD_ID_LOCKS: weakref.WeakValueDictionary[tuple[Path, str], _RecordIdLock] = weakref.WeakValueDictionary()


def _weak_lock_for(guard: threading.Lock, table: weakref.WeakValueDictionary, key: Any, factory):
    """在守护锁内获取或创建弱引用锁对象，调用方须在临界区持有返回值强引用。"""
    with guard:
        holder = table.get(key)
        if holder is None:
            holder = factory()
            table[key] = holder
        return holder


def _derived_lock_path(store):
    return store.db_path.with_name(store.db_path.name + ".derived-records")


# 函数用途: 串行化同库派生记录正文写入、删除与TTL清理；upsert 走共享锁（不新建 .lock 文件），删除与清理走排他锁。
@contextmanager
def _derived_mutation_lock(store, *, blocking=True, create_file=True):
    lock_path = _derived_lock_path(store)
    rw_lock = _weak_lock_for(_DERIVED_RW_LOCKS_GUARD, _DERIVED_RW_LOCKS, Path(os.path.abspath(lock_path)), _DerivedMutationRWLock)
    if _derived_mutation_shared.get():
        with rw_lock.shared():
            lock_file = lock_path.with_name(lock_path.name + ".lock")
            if not create_file and not os.path.lexists(lock_file):
                yield
            else:
                with shared_json_file_lock(lock_path):
                    yield
    else:
        with rw_lock.exclusive(blocking=blocking):
            with (locked_json_path(lock_path) if blocking else locked_json_path(lock_path, blocking=False)):
                yield


def _short_body_inventory_active(conn: sqlite3.Connection) -> bool:
    """判断当前库是否存在活跃的短正文回导清单（供前台无票写入同步登记，确保 1208 回滚完整导回）。"""
    row = conn.execute(
        "SELECT 1 FROM metadata WHERE key = ? AND NOT EXISTS (SELECT 1 FROM metadata WHERE key IN (?, ?)) LIMIT 1",
        (SHORT_BODY_CURSOR, EXPORT_KEY, CLOSED_KEY),
    ).fetchone()
    if row is None:
        return False
    return conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'maintenance_short_bodies' LIMIT 1",
    ).fetchone() is not None


def _write_record_in_tx(store, conn, prepared: _PreparedRecord, *, ticket=None, witness=None) -> Path | None:
    """在同一 SQLite 事务内写入 records、ls_body/删除旧库正文、回导清单与 FTS，并返回待提交后清理的无引用旧摘要路径。"""
    from . import short_body_inventory
    from .maintenance import _fts_managed_write_finish

    with local_store_stage("local_store_record_sql_ms"):
        store._upsert_record_row(conn, prepared)
        if prepared.is_short:
            write_stored_body_in(
                conn,
                {
                    "id": prepared.record_id,
                    "content_path": prepared.stored_path,
                    "content_hash": prepared.content_hash,
                    "created_at": prepared.created_at,
                    "updated_at": prepared.now,
                },
                prepared.content,
            )
        else:
            delete_stored_body_in(conn, prepared.record_id)
        if ticket is not None:
            ticket.track_write(conn, prepared.record_id, prepared.is_short)
        elif _short_body_inventory_active(conn):
            short_body_inventory.track_write(conn, prepared.record_id, prepared.is_short)
    with local_store_stage("local_store_fts_ms"):
        if store.fts_available:
            rowid = conn.execute("SELECT rowid FROM records WHERE id = ?", (prepared.record_id,)).fetchone()[0]
            if fts_rowid_aligned(conn):
                fts_rid = store._replace_fts_row_at(conn, rowid, prepared.record_id, prepared.title, prepared.content)
            else:
                fts_rid = store._replace_fts_row(conn, prepared.record_id, prepared.title, prepared.content)
            if witness is not None:
                _fts_managed_write_finish(conn, witness, prepared.record_id, fts_rid)
    old_path_str = prepared.old_stored_path
    if old_path_str and old_path_str != prepared.stored_path:
        old_resolved = store._resolve_content_path(old_path_str)
        if store._is_digest_content_path(old_resolved):
            still_ref = conn.execute(
                "SELECT 1 FROM records WHERE content_path = ? LIMIT 1",
                (old_path_str,),
            ).fetchone() is not None
            if not still_ref:
                return old_resolved
    return None


# S2-7：精简载荷仍补上身份键，时间线在记录被 TTL 删掉后靠它们回退显示来源。
# 函数用途: 一条带事件的写入，除“记录已更新”之外还要记的那条事件；普通写入没有。
def _logged_event(params: LocalRecordInput | LocalRecordLogInput) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(params, LocalRecordLogInput):
        return None
    identity = {"source_type": params.source_type, "source_id": params.source_id}
    if params.event_payload is not None:
        return str(params.event_type), {**identity, **params.event_payload}
    return str(params.event_type), {**identity, "title": params.title, **(params.metadata or {})}


# LLM: 短正文零磁盘落盘（同事务入 ls_body），长正文写内容寻址摘要文件（无 .lock），log_record 附带事件并入同一事务与单次 JSONL 追加。
# 函数用途: 在共享派生锁与同 record_id 锁下写入一条记录及其事件，保持提交原子性。
def _upsert_record_serialized(store, params, *, extra_event: tuple[str, dict[str, Any]] | None = None):
    cpu = store._prepare_record_cpu(params)
    is_short = len(params.content) <= PREVIEW_CHARS
    from .maintenance import _fts_body_parent_version, _fts_managed_write_begin

    with ExitStack() as locks:
        # absent: _short_body_write_ticket 只在本库启用短正文后设置（local_store_short_body.py:185）；没有就是未启用
        ticket = getattr(store, "_short_body_write_ticket", None)
        token = _derived_mutation_shared.set(True)
        try:
            with local_store_stage("local_store_derived_lock_acquire_ms"):
                locks.enter_context(_derived_mutation_lock(store, create_file=False))
        finally:
            _derived_mutation_shared.reset(token)
        record_lock = _weak_lock_for(
            _RECORD_ID_LOCKS_GUARD,
            _RECORD_ID_LOCKS,
            (Path(os.path.abspath(store.db_path)), str(cpu.record_id)),
            _RecordIdLock,
        )
        locks.enter_context(record_lock.lock)
        _wait_for_local_shadow_fence(store.db_path)
        digest_path = None if is_short else store._digest_content_file(cpu.content_hash)
        before = _fts_body_parent_version(digest_path.parent) if (store.fts_available and digest_path is not None) else None
        stale_digest: Path | None = None
        with store._connection() as conn:
            if ticket:
                ticket.check_local(store, conn)
            with local_store_stage("local_store_body_write_ms"):
                # absent: 绑定方法都有 __func__；没有的是调用方自己换上的实现，按它的旧参数调用
                if getattr(store._prepare_record, "__func__", None) is _LocalStoreRecordWriter._prepare_record:
                    prepared = store._prepare_record(params, conn, _cpu_prep=cpu)
                else:
                    normalized = LocalRecordInput(
                        source_type=cpu.source_type,
                        source_id=cpu.source_id,
                        title=cpu.title,
                        content=params.content,
                        metadata=cpu.metadata,
                        visibility=params.visibility,
                        record_id=cpu.record_id,
                    )
                    prepared = store._prepare_record(normalized, conn)
            witness = None
            if store.fts_available:
                if digest_path is None:
                    witness = _fts_managed_write_begin(conn, None, None, None)
                elif before is not None:
                    witness = _fts_managed_write_begin(
                        conn, digest_path.parent.name, before,
                        _fts_body_parent_version(digest_path.parent),
                    )
            stale_digest = _write_record_in_tx(store, conn, prepared, ticket=ticket, witness=witness)
            if extra_event is None:
                store._record_upsert_event(conn, prepared)
            else:
                store._record_events(
                    conn,
                    (
                        (
                            "record_upserted",
                            prepared.record_id,
                            {
                                "source_type": prepared.source_type,
                                "source_id": prepared.source_id,
                                "title": prepared.title,
                                "visibility": prepared.visibility,
                                "content_hash": prepared.content_hash,
                            },
                        ),
                        (extra_event[0], prepared.record_id, extra_event[1]),
                    ),
                )
            with local_store_stage("local_store_commit_ms"):
                conn.commit()
        for cleanup_path in (prepared.legacy_path, prepared.stale_body_path):
            if cleanup_path is not None:
                try:
                    store._unlink_body(cleanup_path)
                except OSError:  # keep: 记录已经提交；留下的旧副本在删除记录时按 ID 一并擦除（T8-04）
                    pass
        if stale_digest is not None:
            store._scrub_and_unlink_digest_body(stale_digest)
        return store._prepared_record_result(prepared)


def _upsert_records_batch(store, records: Sequence[LocalRecordInput | LocalRecordLogInput]) -> list[LocalSearchResult]:
    """单锁单事务批量写入多条记录，仅执行一次 SQLite commit 与一次 events.jsonl 追加；同一条记录在一批里出现几次，只写最后一次的内容，事件都记。"""
    items = list(records)
    if not items:
        return []
    queued = any(item.written_at is not None for item in items)
    if len(items) == 1 and not queued:
        return [_upsert_record_serialized(store, items[0], extra_event=_logged_event(items[0]))]
    preps = [store._prepare_record_cpu(item) for item in items]
    from .maintenance import _fts_body_parent_version, _fts_managed_write_begin

    with ExitStack() as locks:
        # absent: _short_body_write_ticket 只在本库启用短正文后设置（local_store_short_body.py:185）；没有就是未启用
        ticket = getattr(store, "_short_body_write_ticket", None)
        token = _derived_mutation_shared.set(True)
        try:
            with local_store_stage("local_store_derived_lock_acquire_ms"):
                locks.enter_context(_derived_mutation_lock(store, create_file=False))
        finally:
            _derived_mutation_shared.reset(token)
        db_resolved = Path(os.path.abspath(store.db_path))
        for rid in sorted({str(cpu.record_id) for cpu in preps}):
            record_lock = _weak_lock_for(
                _RECORD_ID_LOCKS_GUARD,
                _RECORD_ID_LOCKS,
                (db_resolved, rid),
                _RecordIdLock,
            )
            locks.enter_context(record_lock.lock)
        _wait_for_local_shadow_fence(store.db_path)
        prepared_list: list[_PreparedRecord] = []
        stale_digests: dict[Path, str] = {}
        with store._connection() as conn:
            if queued:
                if not conn.in_transaction:
                    conn.execute("BEGIN IMMEDIATE")
                stored = dict(conn.execute("SELECT id, updated_at FROM records WHERE id IN (SELECT value FROM json_each(?))",
                                           (json.dumps([str(cpu.record_id) for cpu in preps]),)).fetchall())
                kept = [(item, cpu) for item, cpu in zip(items, preps, strict=True)
                        if item.written_at is None or str(cpu.record_id) not in stored or item.written_at >= stored[str(cpu.record_id)]]
                if not kept:
                    return []
                items, preps = map(list, zip(*kept))
            if ticket:
                ticket.check_local(store, conn)
            event_entries: list[tuple[str, str, dict[str, Any], float | None]] = []
            newest = {cpu.record_id: position for position, cpu in enumerate(preps)}
            for position, (item, cpu) in enumerate(zip(items, preps, strict=True)):
                if newest[cpu.record_id] == position:
                    is_short = len(item.content) <= PREVIEW_CHARS
                    digest_path = None if is_short else store._digest_content_file(cpu.content_hash)
                    before = _fts_body_parent_version(digest_path.parent) if (store.fts_available and digest_path is not None) else None
                    with local_store_stage("local_store_body_write_ms"):
                        prepared = store._prepare_record(item, conn, _cpu_prep=cpu)
                    witness = None
                    if store.fts_available and digest_path is None:
                        witness = _fts_managed_write_begin(conn, None, None, None)
                    elif before is not None:
                        witness = _fts_managed_write_begin(
                            conn, digest_path.parent.name, before,
                            _fts_body_parent_version(digest_path.parent),
                        )
                    stale = _write_record_in_tx(store, conn, prepared, ticket=ticket, witness=witness)
                    if stale is not None:
                        stale_digests[stale] = prepared.record_id
                    prepared_list.append(prepared)
                event_entries.append((
                    "record_upserted",
                    cpu.record_id,
                    {
                        "source_type": cpu.source_type,
                        "source_id": cpu.source_id,
                        "title": cpu.title,
                        "visibility": cpu.visibility,
                        "content_hash": cpu.content_hash,
                    },
                    item.written_at,
                ))
                if (logged := _logged_event(item)) is not None:
                    event_entries.append((logged[0], cpu.record_id, logged[1], item.written_at))
            # 批末仍被引用的不入账。其他候选留给已有的独占维护按最终引用和字节处理，
            # 共享写阶段不擦文件：另一位写者可能已选用同一份长正文，还没提交记录。
            unreferenced = [
                {"id": rid, "content_path": store._stored_path(path), "content_hash": path.stem}
                for path, rid in stale_digests.items()
                if conn.execute("SELECT 1 FROM records WHERE content_path=? LIMIT 1",
                                (store._stored_path(path),)).fetchone() is None
            ]
            if unreferenced:
                _derived_write_pending(conn, _derived_pending_files(conn) + unreferenced)
            store._record_events(conn, tuple(event_entries))
            with local_store_stage("local_store_commit_ms"):
                conn.commit()
        for prepared in prepared_list:
            for cleanup_path in (prepared.legacy_path, prepared.stale_body_path):
                if cleanup_path is not None:
                    try:
                        store._unlink_body(cleanup_path)
                    except OSError:  # keep: 记录已经提交；留下的旧副本在删除记录时按 ID 一并擦除（T8-04）
                        pass
        written = {prepared.record_id: store._prepared_record_result(prepared) for prepared in prepared_list}
        return [written[cpu.record_id] for cpu in preps]


# 函数用途: 由显式维护确认本地记录根已无旧版平铺正文。
def confirm_local_store_files_legacy_empty(files_dir: Path) -> bool:
    return confirm_and_mark_legacy_flat_empty(
        files_dir, strategy="hash_prefix_2",
        is_legacy_entry=lambda entry: entry.name.endswith(".txt") and entry.is_file(follow_symlinks=False),
    )


# LLM: 坏JSON、非对象和超递归数据均不具备清理资格，不把解析失败洗成空终态。
# 函数用途: 安全解析派生元数据，失败返回None以保留该记录。
def _derived_metadata(row):
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except (ValueError, TypeError, RecursionError):
        return None
    return metadata if isinstance(metadata, dict) else None


# LLM: 显式记录和源引用永远优先，使用与活跃组相同的结构化ID全集；不搜索正文。
# 函数用途: 判断Compact、恢复或记忆候选是否保护这条派生记录。
def _derived_referenced(row, metadata, plan):
    return (row["id"] in plan.protected_records or plan.protects_body(row["content_path"])
            or bool(derived_run_keys(metadata, source_id=row["source_id"]) & plan.protected_sources))


# LLM: 九类来源一律要求明确终态，包括gateway_event；缺状态与挂起事实都保留。
# 函数用途: 判断记录状态是否可信，不在这里应用年龄条件。
def _derived_state_safe(row, metadata):
    return metadata is not None and derived_record_terminal(metadata, source_type=row["source_type"])


# LLM: 路径压缩合并结构化运行/根/父/任务/请求关联；近期非终态也保护整组，不水合正文。
# 函数用途: 取得运行关联图中的最终组键。
def _derived_group_root(parents, key):
    parents.setdefault(key, key)
    while parents[key] != key:
        parents[key] = parents[parents[key]]
        key = parents[key]
    return key


# LLM: 始终扫描完整白名单而非仅本批source_types；另一类或30天内的活跃关联记录也能阻止本批删除。
# 函数用途: 用轻量关联键建立活跃/被引用运行保护伞，不读取正文。
def _derived_protected_groups(conn, plan):
    parents, unsafe = {}, set()
    sources = sorted(DERIVED_PRUNABLE_SOURCE_TYPES)
    sql = "SELECT id,source_id,source_type,metadata_json,content_path FROM records WHERE source_type IN (" + ",".join("?" for _ in sources) + ")"
    for row in conn.execute(sql, sources):
        metadata = _derived_metadata(row)
        keys = derived_run_keys(metadata, source_id=row["source_id"])
        if not keys:
            continue
        root = _derived_group_root(parents, next(iter(keys)))
        for key in keys:
            parents[_derived_group_root(parents, key)] = root
        if not _derived_state_safe(row, metadata) or _derived_referenced(row, metadata, plan):
            unsafe.update(keys)
    blocked = {_derived_group_root(parents, key) for key in unsafe}
    return parents, blocked


# LLM: 行updated_at提供数据库更新时间兜底；created_at只限制行本身年龄，不能代替终态时间或状态。
# 函数用途: 检查数据库记录和事件本身均已老于截止时间。
def _derived_row_expired(row, metadata, cutoff):
    row_times = [derived_timestamp(row[key]) for key in ("created_at", "updated_at")]
    if any(stamp is None or stamp >= cutoff for stamp in row_times):
        return False
    return derived_terminal_expired(metadata, cutoff, row["updated_at"], source_type=row["source_type"])


# LLM: 按(updated_at,id)递增，只有合格候选占max_delete配额；全部过滤用正式字段，不依赖正文。
# 函数用途: 选择有界的可删快照，支持dry-run与提交前重选。
def _derived_candidates(conn, plan):
    if not plan.sources or not plan.limit:
        return []
    parents, blocked = _derived_protected_groups(conn, plan)
    sources = sorted(plan.sources)
    sql = ("SELECT * FROM records WHERE source_type IN (" + ",".join("?" for _ in sources)
           + ") AND updated_at < ? ORDER BY updated_at ASC,id ASC")
    selected = []
    for row in conn.execute(sql, [*sources, plan.cutoff]):
        metadata = _derived_metadata(row)
        keys = derived_run_keys(metadata, source_id=row["source_id"])
        if any(_derived_group_root(parents, key) in blocked for key in keys):
            continue
        if not _derived_state_safe(row, metadata) or _derived_referenced(row, metadata, plan):
            continue
        if _derived_row_expired(row, metadata, plan.cutoff):
            selected.append(dict(row))
        if len(selected) >= plan.limit:
            break
    return selected


# LLM: C必须使用原固定事务入口；默认BEGIN IMMEDIATE同连接提交，异常由原连接出口回滚，不含文件IO。
# 函数用途: 执行TTL数据库短事务，不绕过现有提交门。
def _derived_transaction(store, operation):
    with store._connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        result = operation(conn)
        conn.commit()
        return result


# LLM: 待删文件与records/FTS删除同事务落账；坏账本不能静默覆盖导致失去中断恢复事实。
# 函数用途: 读取尚未完成的正文文件清理清单。
def _derived_pending_files(conn):
    row = conn.execute("SELECT value FROM metadata WHERE key=?", (_DERIVED_PENDING_FILES_KEY,)).fetchone()
    entries = json.loads(row[0]) if row else []
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise ValueError("invalid derived prune pending files")
    return entries


# LLM: 清单只含路径/hash/结构化引用，不复制正文；必须由调用方持事务并提交。
# 函数用途: 原子更新或清空待删文件账本。
def _derived_write_pending(conn, entries):
    if entries:
        conn.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (_DERIVED_PENDING_FILES_KEY, json.dumps(entries, ensure_ascii=False, sort_keys=True)))
    else:
        conn.execute("DELETE FROM metadata WHERE key=?", (_DERIVED_PENDING_FILES_KEY,))


# LLM: 检索开关不决定物理表存在；同一连接检查table/view，不通过异常猜测FTS能力。
# 函数用途: 检测已存在但本实例禁用检索的FTS表。
def _records_fts_table_exists(conn: sqlite3.Connection) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name='records_fts' LIMIT 1").fetchone() is not None


# LLM: 物理FTS与records同SAVEPOINT删除；任一SQL失败保留两边，不因检索开关关闭而留下全文孤儿。
# 函数用途: 复核精确版本并在一笔事务删除记录和全文索引。
def _derived_delete_row(store, conn, row, has_fts_table):
    current = conn.execute("SELECT * FROM records WHERE id=?", (row["id"],)).fetchone()
    if current is None or any(current[key] != row[key] for key in row):
        return False
    conn.execute("SAVEPOINT derived_prune_record")
    try:
        if has_fts_table:
            _delete_record_fts_row(store, conn, row["id"])
        delete_stored_body_in(conn, row["id"])
        conn.execute("DELETE FROM records WHERE id=? AND updated_at=? AND content_hash=? AND content_path=?",
                     (row["id"], row["updated_at"], row["content_hash"], row["content_path"]))
        removed = conn.execute("SELECT 1 FROM records WHERE id=?", (row["id"],)).fetchone() is None
    except sqlite3.Error:
        removed = False
    if not removed:
        conn.execute("ROLLBACK TO derived_prune_record")
    conn.execute("RELEASE derived_prune_record")
    return removed


# LLM: 与直接删除共用 _record_bodies，保留当前正文哈希校验语义，同时把仍在盘上的旧平铺副本一并入账。
# 函数用途: 为一条已提交删除的派生记录生成全部同 ID 待擦删正文条目。
def _derived_pending_entries_for_row(store, row, source_ids):
    record_id = row["id"]
    content_path = str(row["content_path"] or "")
    entries = [{
        "id": record_id,
        "content_path": content_path,
        "content_hash": row["content_hash"],
        "source_ids": source_ids,
    }]
    resolved = store._resolve_content_path(content_path)
    for body_path in store._record_bodies(record_id, resolved)[1:]:
        entries.append({
            "id": record_id,
            "content_path": store._stored_path(body_path),
            "content_hash": None,
            "legacy_copy": True,
            "source_ids": source_ids,
        })
    return entries


# LLM: 仅在已确认归属与非链接普通文件后调用；C 走当前末门，普通直接原子覆盖空串，防止 unlink 失败残留明文。
# 函数用途: 在受管 files 根内将待删正文原子擦空。
def _scrub_derived_file(store, root, parts):
    write_text_atomic_beneath(root, parts, "")


# LLM: 仅在正文已擦空且确认归属后脱链；C 走当前末门，普通直接 no-follow 脱链。
# 函数用途: 在受管 files 根内删除已擦空正文。
def _unlink_derived_file(store, root, parts):
    unlink_file_beneath(root, parts)


# LLM: 旧平铺副本按单组件 ID 精确派生位置确认，仍遵守 live_paths、保护组与 no-follow；先擦空再脱链，已缺失即结算。
# 函数用途: 擦除并删除同 ID 的旧版平铺正文副本，不因迁移后内容哈希不同而跳过。
def _cleanup_legacy_derived_copy(store, entry, root, parts):
    record_id = entry["id"]
    if (not isinstance(record_id, str) or not record_id or not _is_record_id_component(record_id)
            or parts != (f"{record_id}.txt",)):
        return False
    descriptor = open_readonly_file_beneath(root, parts)
    try:
        size = os.fstat(descriptor).st_size
    finally:
        os.close(descriptor)
    if size > 0:
        _scrub_derived_file(store, root, parts)
        entry["scrubbed"] = True
    _unlink_derived_file(store, root, parts)
    return True


# LLM: 重新查询候选状态后仍只删原候选且版本未变；新活跃/引用关联出现时整组保护，不扩大本批配额。
# 函数用途: 在事务内重新核验并持久登记本批真正删除的全部同 ID 正文位置。
def _derived_delete_batch(store, conn, plan, snapshots):
    has_fts_table = store.fts_available or _records_fts_table_exists(conn)
    current_ids = {row["id"] for row in _derived_candidates(conn, plan)}
    pending, deleted = _derived_pending_files(conn), []
    for row in snapshots:
        if row["id"] not in current_ids or not _derived_delete_row(store, conn, row, has_fts_table):
            continue
        metadata = _derived_metadata(row) or {}
        pending.extend(_derived_pending_entries_for_row(store, row, sorted(derived_run_keys(metadata, source_id=row["source_id"]))))
        deleted.append(row["id"])
    _derived_write_pending(conn, pending)
    return deleted


# LLM: 先验证解析后的边界，但保留原叶名由nofollow原语拒绝符号链接；不能把链接的目标当待删正文。
# 函数用途: 将旧正文路径约束到本Store的files目录内。
def _derived_file_parts(store, entry):
    path = store._resolve_content_path(entry["content_path"])
    root = store.files_dir.resolve()
    path.resolve().relative_to(root)
    return (path.parent.resolve() / path.name).relative_to(root).parts


# LLM: 正文流式hash，8MiB为软预算；首个超大文件仍可前进，后续读前预算不足返回None区分未读延期与真正失败。
# 函数用途: 确认待删文件仍是已删记录的旧内容，变更后的文件保留。
def _derived_file_hash(root, parts, state):
    digest = hashlib.sha256()
    descriptor = open_readonly_file_beneath(root, parts)
    with os.fdopen(descriptor, "rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        if size > state.remaining_bytes and state.remaining_bytes != _DERIVED_FILE_CLEANUP_MAX_BYTES:
            return None
        read_bytes = 0
        while chunk := handle.read(min(65536, size - read_bytes + 1)):
            state.remaining_bytes -= len(chunk)
            read_bytes += len(chunk)
            digest.update(chunk)
            if read_bytes > size:
                raise ValueError("derived cleanup file grew during read")
        if os.fstat(handle.fileno()).st_size != read_bytes:
            raise ValueError("derived cleanup file changed during bounded read")
    return digest.hexdigest()


# LLM: 引用比较规范化实际路径，兼容绝对/相对别名；解析失败不得推导为无引用。
# 函数用途: 在提交之后核实所有仍被数据库引用的正文路径。
def _derived_live_paths(store, conn):
    return {Path(_body_key(store._resolve_content_path(row[0])))
            for row in conn.execute("SELECT DISTINCT content_path FROM records")}


# LLM: 只有无引用受管普通文件才删：当前正文须 hash 未变，同 ID 旧平铺副本按精确派生位置先擦后删；
#   True已结算、False尝试后仍保留、None读前预算延期，均不丢恢复账。
# 函数用途: 安全处理一个已提交删除的正文，并区分延期与失败以便公平轮转。
def _derived_cleanup_file(store, entry, state, plan):
    try:
        sources = entry.get("source_ids", [])
        keys = [value for value in sources if isinstance(value, str)]
        if (entry["id"] in plan.protected_records or plan.protects_body(entry["content_path"])
                or any(value in plan.protected_sources for value in keys)):
            return False
        if any(_derived_group_root(state.parents, key) in state.blocked for key in keys):
            return False
        parts = _derived_file_parts(store, entry)
        root = store.files_dir.resolve()
        if Path(_body_key(root.joinpath(*parts))) in state.live_paths:
            return False
        if entry.get("legacy_copy") is True:
            return _cleanup_legacy_derived_copy(store, entry, root, parts)
        content_hash = _derived_file_hash(root, parts, state)
        if content_hash is None:
            return None
        if content_hash != entry["content_hash"]:
            return False
        _unlink_derived_file(store, root, parts)
        return True
    except FileNotFoundError:
        return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _settle_derived_file_batch(store, plan, state, pending, batch):
    deferred, retained = [], []
    for entry in batch:
        settled = _derived_cleanup_file(store, entry, state, plan)
        if settled is None:
            deferred.append(entry)
        elif not settled:
            retained.append(entry)
    return [*deferred, *pending[len(batch):], *retained]


# LLM: SQL提交后共持upsert锁；1000文件及8MiB软预算不变；预算延期和未选中项排在尝试后失败项之前，不丢hash冲突欠账。
# 函数用途: 幂等清理待删正文并将失败项轮到队尾，避免反复耗尽预算饿死后项。
def _derived_cleanup_files(store, plan):
    with store._connection() as conn:
        pending = _derived_pending_files(conn)
        live_paths = _derived_live_paths(store, conn) if pending else set()
        parents, blocked = _derived_protected_groups(conn, plan) if pending else ({}, set())
    state = _DerivedFileCleanupState(live_paths, parents, blocked, _DERIVED_FILE_CLEANUP_MAX_BYTES)
    batch = pending[:_DERIVED_FILE_CLEANUP_MAX_FILES]
    remaining = _settle_derived_file_batch(store, plan, state, pending, batch)
    _derived_transaction(store, lambda conn: _derived_write_pending(conn, remaining))
    return len(remaining)


# LLM: dry-run不取出生锁、不改账、不删文件；真实批次只删除原候选快照且文件始终在SQL提交后处理。
# 函数用途: 编排有界TTL批次与中断恢复，返回真实已删ID和剩余文件欠账。
def _prune_derived_records(store, plan, dry_run):
    with store._connection() as conn:
        snapshots = _derived_candidates(conn, plan)
    result = {"cutoff": plan.cutoff, "dry_run": dry_run,
              "candidate_ids": [row["id"] for row in snapshots], "deleted_ids": [], "pending_files": 0,
              "skipped_protected_or_active": 0}
    if dry_run:
        return result
    with _derived_mutation_lock(store):
        result["deleted_ids"] = _derived_transaction(store, lambda conn: _derived_delete_batch(store, conn, plan, snapshots))
        result["skipped_protected_or_active"] = len(snapshots) - len(result["deleted_ids"])
        result["pending_files"] = _derived_cleanup_files(store, plan)
    return result


def _derived_publication_sql(action):
    versions = ("NEW",) if action == "INSERT" else ("OLD",) if action == "DELETE" else ("OLD", "NEW")
    publish = " ".join("INSERT INTO maintenance_derived_dirty(record_id) VALUES(" + version + ".id) "
        "ON CONFLICT(record_id) DO NOTHING;" for version in versions)
    return (f"CREATE TRIGGER maintenance_derived_{action.lower()} AFTER {action} ON records BEGIN "
        + publish + " UPDATE metadata SET value=CAST(value AS INTEGER)+1 WHERE key='derived_scan_epoch'; END")


# LLM: 调用方持原短写事务；升级原地替换三个旧触发器，只盖投影版本，不清records、dirty工作或待删文件账。
# 函数用途: 初始化同库可重建投影，并事务性发布去重的记录变更。
def _derived_step_schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS maintenance_derived_groups (key TEXT PRIMARY KEY,parent TEXT NOT NULL,unsafe INTEGER NOT NULL,weight INTEGER NOT NULL)")
    conn.execute("CREATE TABLE IF NOT EXISTS maintenance_derived_paths (record_id TEXT PRIMARY KEY,path TEXT NOT NULL)")
    conn.execute("CREATE INDEX IF NOT EXISTS maintenance_derived_paths_path ON maintenance_derived_paths(path)")
    conn.execute("CREATE TABLE IF NOT EXISTS maintenance_derived_dirty (record_id TEXT PRIMARY KEY)")
    initialized = conn.execute("INSERT OR IGNORE INTO metadata(key,value) VALUES('derived_scan_epoch','0')").rowcount
    revision = conn.execute("SELECT value FROM metadata WHERE key='derived_projection_revision'").fetchone()
    if not initialized and revision and revision[0] == _DERIVED_STEP_REVISION:
        return False
    for action in ("INSERT", "UPDATE", "DELETE"):
        conn.execute(f"DROP TRIGGER IF EXISTS maintenance_derived_{action.lower()}")
        conn.execute(_derived_publication_sql(action))
    conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('derived_projection_revision',?)", (_DERIVED_STEP_REVISION,))
    return True


# LLM: union按weight合并保证路径有界，坏环不得当作安全组；只在原维护写事务内使用。
# 函数用途: 查询一项关联键的保护组。
def _derived_step_root(conn, key, *, create=True, strict=False):
    for depth in range(64):
        row = conn.execute("SELECT * FROM maintenance_derived_groups WHERE key=?", (key,)).fetchone()
        if row is None:
            if strict and depth:
                raise ValueError("derived protection parent missing")
            if create:
                conn.execute("INSERT INTO maintenance_derived_groups VALUES(?,?,0,1)", (key, key))
            return key, not create, 1
        if strict and (not isinstance(row["parent"], str) or not row["parent"]
                       or row["unsafe"] not in (0, 1) or type(row["weight"]) is not int or row["weight"] < 1):
            raise ValueError("invalid derived protection group")
        if row["parent"] == key:
            return key, bool(row["unsafe"]), int(row["weight"])
        key = row["parent"]
    raise ValueError("derived protection index cycle")


# LLM: scan及dirty消费共用本叶；所有来源刷新路径，派生组只增合并/不安全标志，解除保护最迟等下一有限轮重建。
# 函数用途: 用当前记录替换路径，并保守合并新增或变化的运行关联。
def _derived_step_index_row(store, conn, row, plan, *, catchup=False, force_unsafe=False, prepared_path=None):
    path = prepared_path if prepared_path is not None else _body_key(store._resolve_content_path(row["content_path"]))
    conn.execute("INSERT OR REPLACE INTO maintenance_derived_paths VALUES(?,?)", (row["id"], path))
    if row["source_type"] not in DERIVED_PRUNABLE_SOURCE_TYPES:
        return
    metadata = _derived_metadata(row)
    keys = sorted(derived_run_keys(metadata, source_id=row["source_id"]))
    if not keys:
        return
    root, unsafe, weight = _derived_step_root(conn, keys[0], strict=catchup)
    # A subsequent full pin replay covers record IDs, run keys and point-lookups
    # of canonical files paths (including their stored/absolute spellings).
    # Opaque old path spellings cannot be proved this way: hold their whole group.
    if prepared_path is not None:
        first, *others = plan.body_prefixes
        tail = path.removeprefix(first)
        force_unsafe |= (not path.startswith(first) or row["content_path"] not in
                         (path, *(prefix + tail for prefix in others)))
    unsafe = (unsafe or force_unsafe or not _derived_state_safe(row, metadata)
              or plan.protects_body(path) or _derived_referenced(row, metadata, plan))
    for key in keys[1:]:
        other, other_unsafe, other_weight = _derived_step_root(conn, key, strict=catchup)
        if root == other:
            continue
        if weight < other_weight:
            root, other, weight, other_weight = other, root, other_weight, weight
        unsafe = unsafe or other_unsafe
        conn.execute("UPDATE maintenance_derived_groups SET parent=? WHERE key=?", (root, other))
        weight += other_weight
    conn.execute("UPDATE maintenance_derived_groups SET unsafe=?,weight=? WHERE key=?", (int(unsafe), weight, root))


# LLM: 调用方持原mutation锁、无写事务且已对账并核代；只查相关路径/组，完整投影中不存在的组不阻止孤立正文结算。
# 函数用途: 按文件数预算收回已删记录的正文欠账。
def _derived_step_files(store, conn, plan, limit):
    pending = _derived_pending_files(conn)
    batch = pending[:limit]
    live, parents, blocked = set(), {}, set()
    for entry in batch:
        try:
            path = _body_key(store._resolve_content_path(entry["content_path"]))
            keys = [key for key in entry.get("source_ids", ()) if isinstance(key, str)]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if conn.execute("SELECT 1 FROM maintenance_derived_paths WHERE path=? LIMIT 1", (path,)).fetchone():
            live.add(Path(path))
        for key in keys:
            if not conn.execute("SELECT 1 FROM maintenance_derived_groups WHERE key=?", (key,)).fetchone():
                continue
            root, unsafe, _ = _derived_step_root(conn, key, create=False)
            parents[key] = root
            parents[root] = root
            if unsafe:
                blocked.add(root)
    state = _DerivedFileCleanupState(live, parents, blocked, _DERIVED_FILE_CLEANUP_MAX_BYTES)
    remaining = _settle_derived_file_batch(store, plan, state, pending, batch)
    return len(batch), remaining


def _reconcile_dirty_row(store, conn, plan, ident, row, *, catchup=False, force_unsafe=False):
    if row is None:
        conn.execute("DELETE FROM maintenance_derived_paths WHERE record_id=?", (ident,))
    else:
        _derived_step_index_row(store, conn, row, plan, catchup=catchup, force_unsafe=force_unsafe)
    removed = conn.execute("DELETE FROM maintenance_derived_dirty WHERE record_id=?", (ident,))
    if catchup and removed.rowcount != 1:
        raise ValueError("derived dirty queue changed")


# LLM: 原短事务中按FIFO消费去重ID，每项只取当前canonical行；删除或改ID移除旧路径，不能把历史载荷当现态。
# 函数用途: 把记录变化计入本拍扫描预算，预算耗尽时原地保留余项。
def _derived_step_reconcile(store, conn, plan, limit):
    changed = conn.execute("SELECT record_id FROM maintenance_derived_dirty ORDER BY rowid LIMIT ?", (limit,)).fetchall()
    for entry in changed:
        row = conn.execute("SELECT * FROM records WHERE id=?", (entry[0],)).fetchone()
        _reconcile_dirty_row(store, conn, plan, entry[0], row)
    return len(changed)


# LLM: 只删可重建投影，每行计费；不清dirty或pending账，正常写入不会重新进入reset。
# 函数用途: 为版本、保护计划变化或新一轮执行有界重建。
def _derived_step_reset(conn, limit):
    scanned = 0
    tables = ("maintenance_derived_groups", "maintenance_derived_paths")
    for table in tables:
        scanned += conn.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} LIMIT ?)",
            (limit - scanned,)).rowcount
        if scanned == limit:
            break
    remaining = any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in tables)
    return scanned, remaining


# Fixed pair, in the same SQLite database. Swapping *empty* b-trees does not free
# a census-sized b-tree while owning the foreground writer lock. Old readers
# still use the original names and a real path index regardless of which slot
# it belongs to. No canonical table, trigger, dirty row or body enters the swap.
_DERIVED_SPARES = (("maintenance_derived_groups", "maintenance_derived_spare_groups"),
                   ("maintenance_derived_paths", "maintenance_derived_spare_paths"))


def _plain_derived_schema(conn, page):
    # A cold proof is never a reason to run a custom trigger or rewrite a view.
    # Only the ordinary product table/index declarations are eligible for our
    # b-tree swap. Other schemas may still use the old, authorized prune path.
    tables = {name for pair in _DERIVED_SPARES for name in pair}
    columns = {
        "groups": "(keytextprimarykey,parenttextnotnull,unsafeintegernotnull,weightintegernotnull)",
        "paths": "(record_idtextprimarykey,pathtextnotnull)",
    }
    # Product schemas are small. A large or unfamiliar custom schema must not
    # monopolize a foreground writer to establish eligibility for an optimization.
    for i, (kind, name, table, sql) in enumerate(conn.execute("SELECT type,name,tbl_name,substr(sql,1,32769) FROM sqlite_schema LIMIT 257")):
        if i >= 256 or not page.can_work() or sql is not None and len(sql) > 32768:
            return False
        if table in tables:
            if kind == "table":
                expected = columns["groups" if name.endswith("_groups") else "paths"]
                ddl = "".join(str(sql).lower().replace('"', '').split())
                if ddl != "createtable" + name + expected:
                    return False
            elif kind == "index":
                if sql is None and name.startswith("sqlite_autoindex_"):
                    continue
                expected = "createindex" + name + "on" + table + "(path)"
                if (not table.endswith("_paths")
                        or name not in {"maintenance_derived_paths_path", "maintenance_derived_spare_path"}
                        or "".join(str(sql).lower().replace('"', '').split()) != expected):
                    return False
            else:
                return False
        elif (kind == "trigger" and table in {"metadata", "maintenance_derived_dirty"}
                or any(key in str(sql).lower() for key in tables)):
            return False
    return True


def _has_derived_spares(conn):
    return conn.execute("SELECT value FROM metadata WHERE key='derived_reset_spares'").fetchone()


def _drain_derived_spares(conn, limit):
    # At most one old generation can exist. Never touch these names without our
    # atomically-installed marker. A rollback can ignore the spare generation.
    if not (marker := _has_derived_spares(conn)) or marker[0] != "1":
        return False
    for _, table in _DERIVED_SPARES:
        if conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
            conn.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} LIMIT ?)", (limit,))
            return True
    return False


def _switch_derived_index(conn):
    # Use ordinary explicit CREATE rather than adopting an unrecognised object
    # on collision. SQLite rolls the entire switch and cursor back together.
    if not any(conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table, _ in _DERIVED_SPARES):
        return True
    marker = _has_derived_spares(conn)
    if marker is None:
        conn.execute("CREATE TABLE maintenance_derived_spare_groups "
                     "(key TEXT PRIMARY KEY,parent TEXT NOT NULL,unsafe INTEGER NOT NULL,weight INTEGER NOT NULL)")
        conn.execute("CREATE TABLE maintenance_derived_spare_paths (record_id TEXT PRIMARY KEY,path TEXT NOT NULL)")
        conn.execute("CREATE INDEX maintenance_derived_spare_path ON maintenance_derived_spare_paths(path)")
        conn.execute("INSERT INTO metadata(key,value) VALUES('derived_reset_spares','1')")
    elif marker[0] != "1" or any(conn.execute(f"SELECT 1 FROM {old} LIMIT 1").fetchone()
                                 for _, old in _DERIVED_SPARES):
        return False
    # RENAME preserves indexes and their contents. The three existing record
    # triggers publish only to maintenance_derived_dirty, whose name never changes.
    for live, spare in _DERIVED_SPARES:
        conn.execute(f"ALTER TABLE {live} RENAME TO maintenance_derived_in_transit")
        conn.execute(f"ALTER TABLE {spare} RENAME TO {live}")
        conn.execute(f"ALTER TABLE maintenance_derived_in_transit RENAME TO {spare}")
    return True


# LLM: 原事务在每次阶段后保存边界/位置/当前代次；epoch作同拍文件准入栅栏，不让普通写入废弃有限扫描。
# 函数用途: 持久化游标并返回真实扫描量及未清文件责任。
def _derived_step_save(conn, job, result):
    job["epoch"] = int(conn.execute("SELECT value FROM metadata WHERE key='derived_scan_epoch'").fetchone()[0])
    conn.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('derived_scan_cursor',?)", (json.dumps(job),))
    pending = len(_derived_pending_files(conn))
    result.update(cursor={"phase": job["phase"], "position": job["position"]},
        partial=job["phase"] != "complete" or bool(pending), pending_files=pending)


def _derived_scan_page(conn, job, limit):
    columns = "id,source_id,source_type,metadata_json,content_path" if job["phase"] == "scan" else "*"
    return conn.execute(
        f"SELECT rowid AS scan_id,{columns} FROM records WHERE rowid>? AND rowid<=? ORDER BY rowid LIMIT ?",
        (job["position"], job["upper_rowid"], limit),
    ).fetchall()


def _derived_plan_signature(plan):
    """核对派生投影对应的来源及保护集；签名算法必须和旧维护游标一致。"""
    return hashlib.sha256(json.dumps([sorted(plan.sources), sorted(plan.protected_records),
        sorted(plan.protected_sources)], sort_keys=True).encode()).hexdigest()


# 只记本执行上下文上一份不可变保护集。签名未命中（重开、切库等）时点查全部保护键。
# 不缓存数据库查得的结果；每次仍从当前事务解析根和路径。
_last_derived_plan = ContextVar("last_derived_plan", default=None)


def _derived_pin_roots(store, conn, plan, previous_signature):
    """Point lookups only. The union graph is independent of the pin generation."""
    sources, records = plan.protected_sources, plan.protected_records
    previous = _last_derived_plan.get()
    if previous and previous[0] == previous_signature:
        sources = sources - previous[1].protected_sources
        records = records - previous[1].protected_records
    keys = set()
    for chunk in batched(sources, 256):
        markers = ",".join("?" for _ in chunk)
        keys.update(row[0] for row in conn.execute(
            f"SELECT key FROM maintenance_derived_groups WHERE key IN ({markers})", chunk))
    # 只点查本库规范正文名，不追随来自引用的任意路径。
    body_paths = _body_pin_keys(store, sources)
    by_path = set()
    for chunk in batched(body_paths, 256):
        markers = ",".join("?" for _ in chunk)
        by_path.update(row[0] for row in conn.execute(
            f"SELECT record_id FROM maintenance_derived_paths WHERE path IN ({markers})", chunk))
    for chunk in batched(records | by_path, 256):
        markers = ",".join("?" for _ in chunk)
        for row in conn.execute(
                f"SELECT source_type,source_id,metadata_json FROM records WHERE id IN ({markers})", chunk):
            if row["source_type"] in DERIVED_PRUNABLE_SOURCE_TYPES:
                keys.update(derived_run_keys(_derived_metadata(row), source_id=row["source_id"]))
    return {_derived_step_root(conn, key, create=False)[0] for key in keys}


def _refresh_derived_pins(store, conn, plan, job, signature):
    # Pins may arrive after the first member of a group was scanned. Positive
    # changes propagate immediately; obsolete blocks expire at the next finite
    # rebuild, just like late terminal transitions. Older readers reset on a
    # nonmatching signature, including the in-progress blank sentinel.
    if job.get("signature") != signature:
        if job["phase"] in {"reset", "scan"}:
            job["signature"] = ""
        else:
            roots = _derived_pin_roots(store, conn, plan, job.get("signature"))
            conn.executemany("UPDATE maintenance_derived_groups SET unsafe=1 WHERE key=? AND unsafe=0",
                             ((root,) for root in roots))
            job["signature"] = signature


# 只见证本线程从清空到闭合的连续工作，不持有连接、行、引用或删除许可。
# 进程/线程切换、LRU 淘汰、丢失提交续点都回原有的有限重建。
_derived_windows = threading.local()


@dataclass
class _DerivedWindow:
    identity: tuple
    schema: int
    k2a: frozenset[str] | None
    cursor: dict
    expires: float = 0.0

    def start(self, job, cutoff):
        # 按库身份错开；单片清空和多片清空都从本次截止算起，不能再累加上轮绝对日期。
        span = DERIVED_RECORD_TTL_SECONDS
        stagger = int.from_bytes(hashlib.sha256(self.identity[-1].encode()).digest()[:4], "big") % (span / 2)
        self.cursor = job
        self.expires = cutoff + (span - stagger)

    def published(self, conn):
        # 只有正常事务发表的变化可用 FIFO 证明；不能仅凭旧 revision 推断三个触发器齐备。
        actual = conn.execute("SELECT sql FROM sqlite_schema WHERE type='trigger' AND name IN "
            "('maintenance_derived_insert','maintenance_derived_update','maintenance_derived_delete')")
        return {row[0] for row in actual} == {_derived_publication_sql(op) for op in ("INSERT", "UPDATE", "DELETE")}

    def continues(self, previous, job, conn):
        if not previous or not self.identity or previous.identity != self.identity or previous.cursor != job:
            return False
        # 仅抵扣由 K2a 的已知布局实际新增的对象；缺件、回导删除及任何额外 DDL 均不续用。
        if (self.k2a is None or previous.k2a is None or not previous.k2a <= self.k2a
                or self.schema - previous.schema != len(self.k2a) - len(previous.k2a)):
            return False
        epoch = int(conn.execute("SELECT value FROM metadata WHERE key='derived_scan_epoch'").fetchone()[0])
        return epoch == job["epoch"] or (epoch > job["epoch"] and
            conn.execute("SELECT 1 FROM maintenance_derived_dirty LIMIT 1").fetchone() is not None)


def _derived_window(store, conn, job):
    from .events import read_events_db_identity

    info = store.db_path.stat()
    born = getattr(info, "st_birthtime_ns", None) or getattr(info, "st_birthtime", None)
    db = read_events_db_identity(conn)
    valid = len(db) == 32 and all(char in "0123456789abcdef" for char in db)
    identity = ()
    if valid and born and 0 < born < math.inf:
        identity = (os.getpid(), info.st_dev, info.st_ino, born, db)
    elif valid and born is None and getattr(info, "st_birthtime_ns", None) is None:
        # 新库自带随机事件身份；保留事件的影库重建还会推进库代号。缺任一证据都不续用。
        from .schema import LOCAL_DB_EPOCH_KEY, _read_local_state

        epoch = _read_local_state(conn, LOCAL_DB_EPOCH_KEY)
        if isinstance(epoch, str) and epoch.isascii() and epoch.isdecimal() and not epoch.startswith("0"):
            identity = (os.getpid(), info.st_dev, info.st_ino, (LOCAL_DB_EPOCH_KEY, epoch), db)
    schema = conn.execute("PRAGMA schema_version").fetchone()[0]
    return _DerivedWindow(identity, schema, projection_layout(conn), job)


# LLM: 冻结上界保证有限pass；原mutation锁→短事务内先消费dirty再用余量推进，组图不完整/dirty未清不得删。
# 函数用途: 在正常写入及重开期间有界扫描、核验删除和结算正文，不等待空闲窗口。
def _prune_derived_step(store, plan, dry_run, limit, *, watch_projection=False, prepare=None):
    result = {"cutoff": plan.cutoff, "dry_run": dry_run, "candidate_ids": [], "deleted_ids": [],
              "pending_files": 0, "skipped_protected_or_active": 0, "scanned": 0, "cursor": {}, "partial": True}
    if dry_run:
        result["reason_code"] = "bounded_preview_requires_complete_projection"
        return result
    signature = "" if prepare is not None else _derived_plan_signature(plan)
    files = {}
    windows = getattr(_derived_windows, "by_db", None)
    if windows is None:
        windows = _derived_windows.by_db = OrderedDict()
    witness = None

    # LLM: 旧投影和更早cutoff重建；变更引用只点查关联组，普通写入走dirty。
    # 函数用途: 对账当前保护后，推进有限扫描或删除批次。
    def operation(conn):
        nonlocal witness
        # 与正文准入共用有界三态；只看本片原事务的前后像，不把建表或首批扫描当作开门。
        before = _projection_state(conn) if watch_projection else None
        saved = conn.execute("SELECT value FROM metadata WHERE key='derived_scan_cursor'").fetchone()
        job = json.loads(saved[0]) if saved else {}
        if prepare is not None:
            # This call has NO authority to delete or publish. Re-read inside
            # BEGIN IMMEDIATE: the scheduling probe can be out of date.
            phase = job.get("phase", "reset")
            result["_index_more"] = phase == "reset" or phase == "scan" and job["position"] < job["upper_rowid"]
            prepare.slice_end = time.monotonic() + 0.008
            if not prepare.first:
                prepare.slice_end = min(prepare.deadline - 0.002, prepare.slice_end)
            if (not prepare.can_work() or phase not in {"reset", "scan"}
                    or prepare.resume_only and (job.get("revision") != _DERIVED_STEP_REVISION
                                                or plan.cutoff < job["cutoff"])):
                result.update(reason_code="LOCAL_STORE_PROJECTION_WAIT", cursor={
                    "phase": job.get("phase", "reset"), "position": job.get("position", 0)})
                return False
            if job.get("phase") == "scan" and job["position"] >= job["upper_rowid"]:
                result.update(reason_code="LOCAL_STORE_PROJECTION_WAIT", cursor={
                    "phase": "scan", "position": job["position"]})
                return False
            if not _plain_derived_schema(conn, prepare):
                result["reason_code"] = ("LOCAL_STORE_PROJECTION_REQUIRES_PINS" if prepare.can_work()
                                         else "LOCAL_STORE_PROJECTION_WAIT")
                return False
        upgraded = _derived_step_schema(conn)
        previous = windows.pop(store.db_path, None)
        current = _derived_window(store, conn, job)
        if current.continues(previous, job, conn):
            witness = current
            witness.expires = previous.expires
        restart = (upgraded or job.get("revision") != _DERIVED_STEP_REVISION
                   or plan.cutoff < job.get("cutoff", plan.cutoff))
        if restart or job.get("phase") == "complete":
            upper = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM records").fetchone()[0]
            # 显式冻结截止点时，按龄释放永远不会触发，仍按旧约逐轮重建。
            if not restart and witness and job["cutoff"] < plan.cutoff < witness.expires:
                # 保留旧签名，必须先消费 dirty 和传播新增保护，绝不把新签名直接盖到旧图上。
                job.update(phase="delete", position=0, upper_rowid=upper, cutoff=plan.cutoff)
            else:
                witness = None
                job = {"revision": _DERIVED_STEP_REVISION, "signature": signature, "phase": "reset",
                    "position": 0, "upper_rowid": upper, "cutoff": plan.cutoff}
        if job["phase"] == "reset":
            if prepare is None:
                result["scanned"], remaining = _derived_step_reset(conn, limit)
            else:
                remaining = not _switch_derived_index(conn)
                advanced = not remaining or _drain_derived_spares(conn, prepare.fetch if prepare.in_budget() else 1)
                # Make the switch a short self-contained transaction. Published
                # windows must observe the schema AFTER its two b-tree swaps.
                current = _derived_window(store, conn, job)
            if not remaining:
                # reset 可跨进程、跨多拍。空图和本轮上界须在同一个原写事务内见证。
                upper = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM records").fetchone()[0]
                job.update(phase="scan", position=0, upper_rowid=upper)
                if current.identity and current.published(conn):
                    witness = current
                    witness.start(job, plan.cutoff)
            if prepare is not None:
                job["signature"] = ""
                _derived_step_save(conn, job, result)
                result.update(reset_step=advanced, _index_more=remaining or job["position"] < job["upper_rowid"])
                return False
        # The frozen scan itself consumes its dirty IDs under BEGIN IMMEDIATE.
        # A later publication behind the cursor still enters the FIFO. Do not
        # charge/index an entire old backlog twice before reaching the boundary.
        if job["phase"] not in {"reset", "scan"}:
            result["scanned"] += _derived_step_reconcile(store, conn, plan, limit - result["scanned"])
        remaining = limit - result["scanned"]
        dirty = conn.execute("SELECT 1 FROM maintenance_derived_dirty LIMIT 1").fetchone()
        phase = job["phase"]
        if prepare is None:
            _refresh_derived_pins(store, conn, plan, job, signature)
        else:
            # Empty sentinel was already a supported in-progress value; even
            # the previous runtime must replay ALL pins before closing this scan.
            job["signature"] = ""
        if remaining and phase == "scan":
            if prepare is not None and not prepare.in_budget():
                remaining = 1
            elif prepare is not None and prepare.idle():
                _drain_derived_spares(conn, min(32, prepare.fetch))
            rows = _derived_scan_page(conn, job, remaining)
            taken = []
            for row in rows:
                if prepare is not None:
                    if not prepare.can_work():
                        break
                    # Do not resolve an arbitrary old row path to learn whether
                    # it was eligible. The existing component-wise check only
                    # observes this store. Stop BEFORE consuming an opaque row.
                    stored = row["content_path"]
                    if not _indexable_path(store, stored):
                        result["reason_code"] = "LOCAL_STORE_PROJECTION_REQUIRES_PINS"
                        break
                    tail = store._resolve_content_path(stored).relative_to(store.files_dir)
                    _derived_step_index_row(store, conn, row, plan, prepared_path=plan.body_prefixes[0] + str(tail))
                    prepare.first = False
                else:
                    _derived_step_index_row(store, conn, row, plan)
                job["position"] = row["scan_id"]
                taken.append(row["id"])
            if dirty:
                conn.executemany("DELETE FROM maintenance_derived_dirty WHERE record_id=?", ((key,) for key in taken))
            result["scanned"] += len(taken)
            if len(taken) == len(rows) and (len(rows) < remaining or job["position"] >= job["upper_rowid"]):
                if prepare is None:
                    job.update(phase="delete", position=0)
                    _refresh_derived_pins(store, conn, plan, job, signature)
                else:
                    # Deleted rowid tail is covered by the frozen query too. Stay
                    # in scan with NO signature until a genuine pin view arrives.
                    job["position"] = job["upper_rowid"]
        elif remaining and phase == "delete" and not dirty:
            count = min(remaining, plan.limit or remaining)
            rows = _derived_scan_page(conn, job, count)
            has_fts = store.fts_available or _records_fts_table_exists(conn)
            pending = _derived_pending_files(conn)
            for row in rows:
                # 删除触发器若额外发表关联写入，下一候选必须先等下一拍对账。
                if conn.execute("SELECT 1 FROM maintenance_derived_dirty LIMIT 1").fetchone():
                    break
                job["position"] = row["scan_id"]
                result["scanned"] += 1
                if not plan.limit or row["source_type"] not in plan.sources:
                    continue
                metadata = _derived_metadata(row)
                keys = derived_run_keys(metadata, source_id=row["source_id"])
                if (not _derived_state_safe(row, metadata)
                        or _derived_referenced(row, metadata, plan) or not _derived_row_expired(row, metadata, job["cutoff"])
                        or any(_derived_step_root(conn, key, create=False)[1] for key in keys)):
                    continue
                snapshot = {key: row[key] for key in row.keys() if key != "scan_id"}
                result["candidate_ids"].append(row["id"])
                if _derived_delete_row(store, conn, snapshot, has_fts):
                    result["deleted_ids"].append(row["id"])
                    pending.extend(_derived_pending_entries_for_row(store, row, sorted(keys)))
                    conn.execute("DELETE FROM maintenance_derived_paths WHERE record_id=?", (row["id"],))
                    # 已同步的自删除事件不再次收费；其他触发器发表的新ID仍留在队列。
                    conn.execute("DELETE FROM maintenance_derived_dirty WHERE record_id=?", (row["id"],))
            _derived_write_pending(conn, pending)
            finished = (not rows or job["position"] == rows[-1]["scan_id"] and
                (len(rows) < count or job["position"] >= job["upper_rowid"]))
            job["after_files"] = "complete" if finished else "delete"
            job["phase"] = "files" if pending else job["after_files"]
        elif remaining and phase == "files" and not dirty:
            files.update(job=job, limit=remaining)
        elif dirty and phase in {"files", "delete"}:
            result.update(reason_code="LOCAL_STORE_PROJECTION_PENDING",
                          next_action="保留记录和正文；下拍继续按顺序核对新增及变更记录。")
        _derived_step_save(conn, job, result)
        if prepare is not None:
            result["_index_more"] = job["phase"] == "scan" and job["position"] < job["upper_rowid"]
        if before is None:
            return False
        after = _projection_state(conn)
        return ((before is _ProjectionState.UNBUILT and after is _ProjectionState.OVER_LIMIT)
                or (before in (_ProjectionState.UNBUILT, _ProjectionState.OVER_LIMIT)
                    and after is _ProjectionState.VERIFIABLE))

    def remember_commit():
        if witness is not None:
            windows[store.db_path] = witness
            if len(windows) > 512:
                windows.popitem(last=False)
        return result

    lock = _derived_mutation_lock(store) if prepare is None else _derived_mutation_lock(store, blocking=False)
    with lock:
        if _derived_transaction(store, operation):
            # 提交成功才交出信号；只由日留存接收，不进游标、不执行回调。
            result["_projection_opened"] = True
        if prepare is None:
            _last_derived_plan.set((signature, plan))
        if not files:
            return remember_commit()
        job = files["job"]
        with store._connection() as conn:
            # SQL对账和文件准入之间若有不遵守mutation锁的发表，也必须重新消费其事件。
            epoch = int(conn.execute("SELECT value FROM metadata WHERE key='derived_scan_epoch'").fetchone()[0])
            if epoch != job["epoch"] or conn.execute("SELECT 1 FROM maintenance_derived_dirty LIMIT 1").fetchone():
                return result
            scanned, remaining = _derived_step_files(store, conn, plan, files["limit"])
        result["scanned"] += scanned
        # 本轮文件扫后继续删除；末尾仍有欠账则下一拍开新有限pass，才能释放旧unsafe保护。
        job["phase"] = job.get("after_files", "delete")

        # LLM: 保持原mutation锁；hash/unlink已在短门外完成，此叶只确认剩余欠账和游标。
        # 函数用途: 提交本拍文件结算，失败时保留上次持久账以便重开重试。
        def finish_files(conn):
            _derived_write_pending(conn, remaining)
            _derived_step_save(conn, job, result)
        _derived_transaction(store, finish_files)
        return remember_commit()


class _ProjectionStore(_LocalStoreRecordHelpers):
    """仅供维护当前派生投影的现存库。不能调用 LocalStore 构造器：它可建库、补表或迁移。"""

    def __init__(self, path):
        self.db_path = path
        self.root = path.parent
        self.files_dir = self.root / "files"

    @contextmanager
    def _passive_connection(self):
        from ..io.readonly_sqlite import readonly_sqlite_connection

        with readonly_sqlite_connection(self.db_path, blocking=False, stable_wal_snapshot=True) as conn:
            conn.execute("BEGIN")
            yield conn

    @contextmanager
    def _connection(self):
        from ..io.readonly_sqlite import _projection_directory, _verify_sidefiles
        from ..io.sqlite_probe import require_plain_sqlite_files
        from ..io.sqlite_scope import connect_projection_sqlite, scoped_guarded_connection
        from ..runtime_db.recovery_guard import guarded_runtime_connect, suppress_close_checkpoint
        from .schema import _retire_local_connection

        # 保留原写代次门、准入和作用域；遇恢复意图或切换日志直接让位，绝不在补账时修复。
        path = self.db_path
        with _projection_directory(path, read_only=True) as (_, verify):
            def connect():
                verify()
                require_plain_sqlite_files(path, beneath=self.root)
                _verify_sidefiles(path)
                if not _ordinary_store(path):
                    raise BlockingIOError("LOCAL_STORE_WORKSPACE_CHANGED")
                db = connect_projection_sqlite(path, read_only=False, timeout=0)
                try:
                    suppress_close_checkpoint(db)
                    db.row_factory = sqlite3.Row
                    db.execute("PRAGMA foreign_keys=ON")
                    db.execute("PRAGMA trusted_schema=OFF")
                except BaseException as exc:
                    _retire_local_connection(db, exc)
                    raise
                return db

            def guarded():
                return guarded_runtime_connect(path, connect, admission_wait_seconds=0)

            if not _ordinary_store(path):
                raise BlockingIOError("LOCAL_STORE_WORKSPACE_CHANGED")
            with scoped_guarded_connection(path, False, guarded, admission_wait_seconds=0) as conn:
                verify()
                if not _ordinary_store(path):
                    raise BlockingIOError("LOCAL_STORE_WORKSPACE_CHANGED")
                if not conn.execute("PRAGMA foreign_keys").fetchone()[0]:
                    raise ValueError("LOCAL_STORE_WORKSPACE_CHANGED")
                yield conn


@dataclass
class _DerivedPrepPage:
    deadline: float
    idle: object
    slice_end: float = 0.0
    fetch: int = 96
    resume_only: bool = False
    first: bool = True

    def in_budget(self):
        return time.monotonic() < self.slice_end

    def can_work(self):
        return self.idle() and (self.first or self.in_budget())


def prepare_derived_index(store, now, *, deadline, idle, resume_only=False):
    """Non-publishing owner maintenance. Each transaction yields the original mutation lock."""
    page = _DerivedPrepPage(deadline, idle, resume_only=resume_only)
    # Resolve only the managed database parent. The row walk checks files/ and
    # each existing child without following links; its key is then plain text.
    if store.files_dir != store.root / "files" or not store.root.is_absolute():
        return {"scanned": 0, "deleted_ids": [], "partial": True, "reason_code": "LOCAL_STORE_PROJECTION_REQUIRES_PINS"}
    prefixes = (str(Path(_body_key(store.root)) / "files") + os.sep,
                str(store.files_dir) + os.sep, store._stored_path(store.files_dir) + "/")
    plan = _DerivedPrunePlan(now.timestamp() - DERIVED_RECORD_TTL_SECONDS, DERIVED_PRUNABLE_SOURCE_TYPES,
                             frozenset(), frozenset(), 0, prefixes)
    total = 0
    result = {"scanned": 0, "deleted_ids": [], "partial": True, "reason_code": "LOCAL_STORE_PROJECTION_WAIT"}
    # 812 的 35ms 片在开库花 40ms 时零推进；首个可提交单位不因超时丢失，前台抵达仍立即让位。
    while (page.first or time.monotonic() + 0.002 < deadline) and idle():
        try:
            result = _prune_derived_step(store, plan, False, page.fetch, prepare=page)
        except BlockingIOError:
            break
        except sqlite3.OperationalError as exc:
            from ..runtime_db.recovery_guard import is_transient_sqlite_busy_error
            if not is_transient_sqlite_busy_error(exc):
                raise
            break
        total += result["scanned"]
        if not result["scanned"] or not result.get("_index_more") or result.get("reason_code"):
            break
    more = (bool(total or result.get("reset_step")) and result.get("_index_more") is True
            and result.get("reason_code") != "LOCAL_STORE_PROJECTION_REQUIRES_PINS")
    return {**result, "scanned": total, "partial": True, "_index_more": more}


# 只读核对旧短正文。样本不是删除许可；旧读者打开文件时没有参与写端的互斥。
# complete_preview 与 managed_body 已迁至 short_body_ticket.py 以消除循环导入，此处仅保留兼容重导出。


def _old_and_closed(row, metadata, plan, cutoff):
    if metadata is None or _derived_referenced(row, metadata, plan):
        return False
    if row["source_type"] in plan.sources:
        # work_pending 的前台结束不代表后台结束。
        if metadata.get("status") == "work_pending" or not _derived_row_expired(row, metadata, cutoff):
            return False
    elif (row["source_type"] == "memory" and not metadata) or (
        row["source_type"] == "conversation_message" and metadata.get("role") in {"user", "assistant"}
        and metadata.get("thread_id") and metadata.get("message_id") and metadata.get("authoritative_transcript")
        and not metadata.keys() - {"thread_id", "message_id", "role", "channel", "channel_message_id",
                                   "created_at", "authoritative_transcript"}
    ):
        if any(not (0 < (derived_timestamp(row[key]) or 0) < cutoff) for key in ("created_at", "updated_at")):
            return False
    else:
        return False
    return not any(scope.get(key) in plan.protected_sources for scope in derived_metadata_scopes(metadata)
                   for key in ("thread_id", "message_id", "session_id", "record_id"))


def _unreferenced(conn, row, path, plan, cutoff, proof):
    """小库限量建图，大库只信已闭合的投影及同事务的新变更排除集。"""
    metadata = _derived_metadata(row)
    if not _old_and_closed(row, metadata, plan, cutoff):
        return False
    keys = derived_run_keys(metadata, source_id=row["source_id"])
    if not keys:
        return False
    path_key = _body_key(path)
    if isinstance(proof, _ProjectionExclusions):
        if (row["id"] in proof.dirty or path_key.casefold() in proof.paths
                or keys.intersection(proof.blocked)):
            return False
    elif proof is not None:
        paths, parents, blocked = proof
        return paths[path_key.casefold()] == 1 and not any(
            _derived_group_root(parents, key) in blocked for key in keys)
    holders = conn.execute("SELECT record_id FROM maintenance_derived_paths WHERE path=? LIMIT 2",
                           (path_key,)).fetchall()
    if len(holders) != 1 or holders[0][0] != row["id"]:
        return False
    for key in keys:
        if row["source_type"] not in plan.sources and not conn.execute(
            "SELECT 1 FROM maintenance_derived_groups WHERE key=?", (key,)
        ).fetchone():
            continue
        root, unsafe, _ = _derived_step_root(conn, key, create=False)
        if unsafe or isinstance(proof, _ProjectionExclusions) and root in proof.blocked:
            return False
    return True


def _regular(info):
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink, info.st_mode


def _matching_bytes(store, conn, row, plan, proof, pins, budget):
    path = managed_body(store, row)
    if (path is None or row["id"] != store.make_record_id(row["source_type"], row["source_id"])
            or plan.protects_body(row["content_path"])
            or not _unreferenced(conn, row, path, plan, plan.cutoff, proof)):
        return None
    raw = complete_preview(row)
    # 原文件读取会折叠 CR。即使字节相同，也不能把这种正文计入等价样本。
    if raw is None or b"\r" in raw or b"\0" in raw or pins.protects(path, []):
        return None
    if len(raw) + 1 > budget.max_bytes - budget.size:
        raise BlockingIOError("short body sample budget exhausted")
    parts = path.relative_to(pins.home).parts
    with os.fdopen(open_readonly_file_beneath(pins.home, parts), "rb") as handle:
        info = os.fstat(handle.fileno())
        sidecar = path.with_name(path.name + ".lock").lstat()
        if (not _regular(info) or info.st_size != len(raw) or not 0 < info.st_mtime < plan.cutoff
                or not _regular(sidecar) or sidecar.st_size):
            return None
        budget.charge(size=len(raw) + 1)
        if handle.read(len(raw) + 1) == raw and _version(info) == _version(path.lstat()):
            return len(raw)
    return None


# Only a finite delta may be proved synchronously under the caller's existing
# snapshot. Larger backlogs must wait for the ordinary maintenance FIFO.
_PROJECTION_DELTA_LIMIT = DEFAULT_RETENTION_SCAN_SLICE_ENTRIES


@dataclass(frozen=True, slots=True)
class _ProjectionExclusions:
    dirty: set
    paths: set
    blocked: set


class _ProjectionState(Enum):
    UNBUILT = "unbuilt"
    OVER_LIMIT = "over_limit"
    VERIFIABLE = "verifiable"


def _projection_state(conn):
    """The entire base graph is closed before delete/files, not just after purge."""
    from .schema import _read_local_state

    job = json.loads(_read_local_state(conn, "derived_scan_cursor") or "{}")
    if (not isinstance(job, dict) or job.get("revision") != _DERIVED_STEP_REVISION
            or job.get("phase") not in {"delete", "files", "complete"}
            or _read_local_state(conn, "derived_projection_revision") != _DERIVED_STEP_REVISION
            or not job.get("signature") or type(job.get("epoch")) is not int):
        return _ProjectionState.UNBUILT
    epoch = _read_local_state(conn, "derived_scan_epoch")
    if epoch is None or int(epoch) < job["epoch"]:
        return _ProjectionState.UNBUILT
    dirty = conn.execute("SELECT 1 FROM maintenance_derived_dirty LIMIT ?", (_PROJECTION_DELTA_LIMIT + 1,)).fetchall()
    if not dirty and str(job["epoch"]) != epoch:
        return _ProjectionState.UNBUILT
    if len(dirty) > _PROJECTION_DELTA_LIMIT:
        return _ProjectionState.OVER_LIMIT
    return _ProjectionState.VERIFIABLE


def _projection_ready(conn, plan):
    # 旧调用方只接收布尔值；超限始终不构成退件许可。
    return _projection_state(conn) is _ProjectionState.VERIFIABLE


def _indexable_path(store, stored):
    """只推进可逐级核实的本库正文路径。持有人可以不是该路径所对应的 ID。"""
    path = store._resolve_content_path(stored)
    if not path.is_relative_to(store.files_dir):
        return False
    tail = path.relative_to(store.files_dir)
    if (len(tail.parts) not in (1, 2) or tail.suffix != ".txt" or ".." in tail.parts
            or not str(tail).isascii() or str(tail).lower() != str(tail) or "\\" in str(tail)):
        return False
    current = store.root
    for part in path.relative_to(store.root).parts:
        current /= part
        try:
            info = current.lstat()
        # absent: 路径中这一段已不在：后面的段不用再看
        except FileNotFoundError:
            break
        if current == path:
            return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
        if not stat.S_ISDIR(info.st_mode):
            return False
    return True


def _catch_up_projection(store, conn, plan, budget, idle):
    """调用方持原排他门和 BEGIN IMMEDIATE；只更新闭图，不改扫描游标、正文或文件账。"""
    from .schema import _read_local_state

    if (not conn.in_transaction or not conn.execute("SELECT 1 FROM records LIMIT 1 OFFSET 256").fetchone()
            or _projection_state(conn) is not _ProjectionState.OVER_LIMIT):
        return 0
    job = json.loads(_read_local_state(conn, "derived_scan_cursor"))
    # 不发布新签名。让旧保护集再次出现时也不能放行这一批接入的组。
    force_unsafe = job["signature"] != _derived_plan_signature(plan)
    taken = 0
    while taken < _PROJECTION_DELTA_LIMIT and not budget.exhausted() and idle():
        # 一次只看队首，按实际字节预检。删除/改名的旧 ID 也计费；不水合预览、正文等字段。
        head = conn.execute("""
            SELECT d.rowid, r.rowid, length(CAST(d.record_id AS BLOB)),
                   length(CAST(r.source_id AS BLOB)), length(CAST(r.source_type AS BLOB)),
                   length(CAST(r.metadata_json AS BLOB)), length(CAST(r.content_path AS BLOB))
            FROM maintenance_derived_dirty d LEFT JOIN records r ON r.id=d.record_id
            ORDER BY d.rowid LIMIT 1""").fetchone()
        # 已见损坏或本身超过整片的项，不能靠提交它之前的前缀把队列送回正文门。
        if head is None or not head[2]:
            raise BlockingIOError("LOCAL_STORE_PROJECTION_PENDING")
        size = head[2] if head[1] is None else sum(head[2:])
        if size > budget.max_bytes:
            raise BlockingIOError("LOCAL_STORE_PROJECTION_PENDING")
        if size > budget.max_bytes - budget.size or budget.exhausted() or not idle():
            break
        row = None
        if head[1] is None:
            ident = conn.execute("SELECT record_id FROM maintenance_derived_dirty WHERE rowid=?",
                                 (head[0],)).fetchone()[0]
        else:
            row = conn.execute("SELECT id,source_id,source_type,metadata_json,content_path FROM records "
                               "WHERE rowid=?", (head[1],)).fetchone()
            if (row is None or not all(isinstance(value, str) for value in row)
                    or not _indexable_path(store, row["content_path"])):
                raise BlockingIOError("LOCAL_STORE_PROJECTION_PENDING")
            ident = row["id"]
            if row["source_type"] in DERIVED_PRUNABLE_SOURCE_TYPES:
                metadata = _derived_metadata(row)
                if metadata is None or not derived_run_keys(metadata, source_id=row["source_id"]):
                    raise BlockingIOError("LOCAL_STORE_PROJECTION_PENDING")
        if not isinstance(ident, str) or not ident:
            raise BlockingIOError("LOCAL_STORE_PROJECTION_PENDING")
        if budget.exhausted() or not idle():
            break
        budget.charge(entries=1, size=size)
        _reconcile_dirty_row(store, conn, plan, ident, row, catchup=True, force_unsafe=force_unsafe)
        taken += 1
    # 初始至少 129 项，最多处理 128 项；留一条，不能把旧 epoch 伪装成新鲜的空队。
    if taken and not conn.execute("SELECT 1 FROM maintenance_derived_dirty LIMIT 1").fetchone():
        raise ValueError("derived projection witness missing")
    return taken


def _projection_exclusions(store, conn, plan):
    """Deny every dirty row, new shared path, and every end of any new bridge.

    Old group edges and old paths remain conservative until reconciliation.
    A new edge can affect only components containing one of its endpoints.
    Never use this as deletion authority outside the same database snapshot.
    """
    from .schema import _read_local_state

    job = json.loads(_read_local_state(conn, "derived_scan_cursor"))
    blocked = set() if job["signature"] == _derived_plan_signature(plan) else _derived_pin_roots(store, conn, plan, job["signature"])
    dirty, paths = set(), set()
    rows = conn.execute(
        "SELECT d.record_id,r.source_id,r.source_type,r.metadata_json,r.content_path FROM maintenance_derived_dirty d "
        "LEFT JOIN records r ON r.id=d.record_id LIMIT ?", (_PROJECTION_DELTA_LIMIT + 1,))
    for row in rows:
        dirty.add(row["record_id"])
        if len(dirty) > _PROJECTION_DELTA_LIMIT:
            raise BlockingIOError("LOCAL_STORE_PROJECTION_PENDING")
        if row["content_path"] is not None:
            paths.add(_body_key(store._resolve_content_path(row["content_path"])).casefold())
        if row["source_type"] in DERIVED_PRUNABLE_SOURCE_TYPES:
            for key in derived_run_keys(_derived_metadata(row), source_id=row["source_id"]):
                blocked.add(key)
                blocked.add(_derived_step_root(conn, key, create=False)[0])
    return _ProjectionExclusions(dirty, paths, blocked)


def _small_body_proof(store, conn, plan):
    paths = Counter(_body_key(store._resolve_content_path(row[0])).casefold()
                    for row in conn.execute("SELECT content_path FROM records"))
    return paths, *_derived_protected_groups(conn, plan)


def sample_short_bodies(store, now, pins, protected, idle, budget, cursor):
    """只核对一页，不申请任何正文锁。锁是否空闲、读取端是否排空不属于这个计数。"""
    from .maintenance import _fts_job

    if budget.exhausted() or not idle():
        return {"state": "yielded", "cursor": cursor}
    refs = frozenset(protected)
    plan = _DerivedPrunePlan(now - 7 * 86400, DERIVED_PRUNABLE_SOURCE_TYPES, refs, refs, 0).for_store(store)
    totals = {"checked": 0, "matched": 0, "matched_bytes": 0}
    # 已打开的 Store 只借原被动只读连接，不经写端初始化或影子恢复。
    with store._open_passive_connection() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        job = _fts_job(conn)
        if job is not None and job["phase"] != "complete":
            return {"state": "rebuilding", "cursor": cursor}
        upper = conn.execute("SELECT coalesce(max(rowid),0) FROM records").fetchone()[0]
        start = cursor["after"] if cursor is not None else 0
        if cursor is not None and (type(start) is not int or not 0 <= start <= upper or cursor["through"] != upper):
            return {"state": "restart", "cursor": None}
        proof = None
        # 先确认小库上限；不对大库存量逐页扫全表。
        if conn.execute("SELECT 1 FROM records LIMIT 1 OFFSET 256").fetchone():
            if not _projection_ready(conn, plan):
                return {"state": "projection_pending", "cursor": cursor}
            proof = _projection_exclusions(store, conn, plan)
        else:
            proof = _small_body_proof(store, conn, plan)
        position = start
        rows = conn.execute("SELECT rowid AS scan_id,* FROM records WHERE rowid>? AND rowid<=? ORDER BY rowid LIMIT ?",
                            (start, upper, budget.max_entries))
        for row in rows:
            if budget.exhausted() or not idle():
                break
            try:
                size = _matching_bytes(store, conn, row, plan, proof, pins, budget)
            except FileNotFoundError:
                size = None
            except BlockingIOError:
                break
            budget.charge(entries=1)
            position = row["scan_id"]
            totals["checked"] += 1
            if size is not None:
                totals["matched"] += 1
                totals["matched_bytes"] += size
        if position == upper:
            return {"state": "complete", "cursor": None, **totals}
        return {"state": "more" if position > start else "yielded",
                "cursor": {"after": position, "through": upper}, **totals}

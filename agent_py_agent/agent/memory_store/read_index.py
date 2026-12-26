# LLM: 本库是可删除重建的owner内投影，只返回ID/version/hash/位置；调用方必须回读同代正文并重核墓碑/scope。
# 模块用途: 为长期记忆冷热分片提供带耐久游标和coverage的SQLite读索引。
from __future__ import annotations

import hashlib
import heapq
import json
import math
import os
import sqlite3
import stat
import time
from contextlib import ExitStack, closing
from itertools import islice

from ..common import step_looks
from ..common.nofollow_fs import NoFollowPathError, unlink_file_beneath
from ..common.text_norm import fold_key
from ..io.sqlite_connection import TrackedSQLiteConnection
from ..io.sqlite_scope import step_budgeted_read
from .generation_manifest import MemoryGenerationStore
from .scope_contract import canonical_scope_key

# 水位版本 6 以不可变分片路径保留已覆盖的行。
_READ_INDEX_FORMAT_VERSION = 6

# measured: 5 万行中只有 160 行在范围外时，先探至多一个最大查询窗口，避免列出其余 49,840 个行号。
_MAX_QUERY_WINDOW_ROWS = 1000


def _unmigrated_coverage():
    return {"status": "unmigrated", "indexed_records": 0, "total_records": None}


# LLM: 只给查询开头用：清单换代由 Conflict 和调用方末尾的重核发现；改清单的拿正式锁，进出锁时忘掉这一眼。
# 函数用途: 清单的字节，同一步里只看一次、没变过就不打开；没有清单是 None。
def _manifest_bytes(path):
    return None if step_looks.entry(path) is None else step_looks.private_file(path.parent, (path.name,))


def _segment_key(segment):
    return segment.get("index_key", segment["path"])


# LLM: 只表达派生坐标/水位已换代，不吞真正分片完整性错误或native拒绝。
# 类用途: 让调用方将代次冲突显式降级到当前正式库。
class MemoryReadIndexGenerationConflict(ValueError):
    pass


# LLM: 不保存来源callback或连接；只读查询不创建DB，显式step每次至多1000条，C写事务固定一次末门。
# 类用途: 管理单个正式逻辑库的派生搜索水位与分片定位。
class MemoryReadIndex:
    # LLM: 不触发DDL或扫描；不同basename的通用库不能共用同一个索引。
    # 函数用途: 绑定当前owner与确定的SQLite派生路径。
    def __init__(self, memory_path):
        self.store = MemoryGenerationStore(memory_path)
        name = "memory_read_index.sqlite3" if self.store.path.name == "memory.jsonl" else self.store.path.name + ".read_index.sqlite3"
        self.path = self.store.path.with_name(name)

    # LLM: 创建前拒绝符号链接和多链接，初始种子0600；只读mode=ro不能意外创建缺失库。
    # 函数用途: 打开本次短连接，拒绝异常索引路径。
    def _connect(self, *, write=False):
        from ..io.sqlite_pool import close_sqlite_on_error, open_budgeted_sqlite
        from ..io.sqlite_scope import ensure_private_sqlite_birth
        if write:
            step_looks.forget(("memory-index-window", self.path.absolute()))
        if write and not os.path.lexists(self.path):
            ensure_private_sqlite_birth(self.path)
        metadata = self.path.lstat()
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
            raise NoFollowPathError("invalid memory read index")
        uri = self.path.absolute().as_uri() + ("?mode=rw" if write else "?mode=ro")
        with close_sqlite_on_error(open_budgeted_sqlite(
            self.path, uri, uri=True, timeout=0, factory=sqlite3.Connection if write else TrackedSQLiteConnection,
            isolation_level="" if write else None,
        )) as connection:
            connection.row_factory = sqlite3.Row
            return connection

    # LLM: 语义签名含坐标/ID/version/索引正文，touch不重置；仍以当前根绑定候选，旧格式索引需重建。
    # 函数用途: 查询派生水位，缺库时返回可观察的missing而非零条完整结果。
    def coverage(self, root=None, *, connection=None, details=False):
        root = root or self.store.manifest()
        if root is None:
            return _unmigrated_coverage()
        try:
            if connection is None:
                with closing(self._connect()) as conn:
                    row = conn.execute("SELECT value FROM metadata WHERE key='watermark'").fetchone()
            else:
                row = connection.execute("SELECT value FROM metadata WHERE key='watermark'").fetchone()
            state = json.loads(row[0]) if row else {}
            if not isinstance(state, dict):
                raise ValueError("MEMORY_INDEX_WATERMARK_INVALID")
        except FileNotFoundError:
            state = {}
        except (sqlite3.Error, ValueError, TypeError):
            return {"status": "unavailable", "indexed_records": None, "total_records": root["total_records"]}
        return self._coverage_from_state(root, state, details=details)

    def _coverage_from_state(self, root, state, *, details=False):
        compatible = (state.get("format_version") == _READ_INDEX_FORMAT_VERSION
                      and state.get("owner") == self.store.tombstones.owner)
        completed = set(state.get("completed_paths", ())) if compatible else set()
        partial_path = state.get("partial_path") if compatible else None
        paths = [_segment_key(item) for item in root["segments"]]
        completed.intersection_update(paths)
        segment_no = next((number for number, path in enumerate(paths) if path not in completed), len(paths))
        row_no = state["cursor"][1] if segment_no < len(paths) and paths[segment_no] == partial_path else 0
        revisions = state.get("delta_revisions", {}) if compatible else {}
        # 原地替换可能修订已经扫过的部分前缀，同样需要按旧坐标补做。
        pending = [(number, delta) for number, segment in enumerate(root["segments"])
                   if (delta := segment.get("index_delta"))
                   and ((key := _segment_key(segment)) in completed
                        or (number == segment_no and delta["offset"] < row_no))
                   and revisions.get(key) != delta["operation_id"]]
        indexed_records = sum(item["count"] for item in root["segments"] if _segment_key(item) in completed) + row_no - len(pending)
        coverage = {"status": ("complete" if segment_no == len(paths) and not pending else "partial") if compatible else "missing",
                    "operation_id": root["operation_id"], "generation": root["generation"],
                    "indexed_records": indexed_records, "total_records": root["total_records"],
                    "cursor": [segment_no, row_no]}
        if details:
            coverage.update(completed_paths=completed, watermark=state, pending_deltas=pending)
        return coverage

    # LLM: 调用方持formal锁及原quota准入；先准备不超过batch_size的记录，SQLite只在固定短事务中发表水位。
    # 函数用途: 有界追平本代索引，重启按分片号/行号续作，不重扫所有旧行。
    def rebuild_step(self, *, batch_size=1000, admission=None):
        if type(batch_size) is not int or not 1 <= batch_size <= 1000:
            raise ValueError("MEMORY_INDEX_BATCH_INVALID")
        root = self.store.manifest()
        if root is None:
            return self.coverage(root)
        before = self.coverage(root, details=True)
        if before["status"] == "complete":
            return self.coverage(root)
        if before["status"] == "unavailable":
            raise ValueError("MEMORY_READ_INDEX_UNREADABLE")
        segment_no, row_no = before["cursor"]
        prepared = []
        completed = before["completed_paths"]
        partial_path = _segment_key(root["segments"][segment_no]) if row_no else None
        revisions = {key: operation for key, operation in before["watermark"].get("delta_revisions", {}).items()
                     if key in completed or key == partial_path}
        for number, delta in before["pending_deltas"][:batch_size]:
            segment = root["segments"][number]
            offset = delta["offset"]
            row = _project_index_row(self.store.segment_rows(segment)[offset], number, offset, segment)
            if row[0] != delta["entry_id"]:
                raise ValueError("MEMORY_READ_INDEX_DELTA_CONFLICT")
            prepared.append(row)
            revisions[_segment_key(segment)] = delta["operation_id"]
        while segment_no < len(root["segments"]) and len(prepared) < batch_size:
            segment = root["segments"][segment_no]
            key = _segment_key(segment)
            if key in completed:
                segment_no, row_no = segment_no + 1, 0
                continue
            rows = self.store.segment_rows(segment)
            delta = segment.get("index_delta")
            while row_no < len(rows) and len(prepared) < batch_size:
                row = _project_index_row(rows[row_no], segment_no, row_no, segment)
                if delta is not None and row_no == delta["offset"]:
                    if row[0] != delta["entry_id"]:
                        raise ValueError("MEMORY_READ_INDEX_DELTA_CONFLICT")
                    revisions[key] = delta["operation_id"]
                prepared.append(row)
                row_no += 1
            if row_no == len(rows):
                completed.add(key)
                segment_no, row_no = segment_no + 1, 0
        state = {"owner": self.store.tombstones.owner, "operation_id": root["operation_id"],
                 "index_signature": root.get("index_signature", root["operation_id"]),
                 "format_version": _READ_INDEX_FORMAT_VERSION,
                 "generation": root["generation"], "indexed_records": before["indexed_records"] + len(prepared),
                  "cursor": [segment_no, row_no], "completed_paths": sorted(completed), "delta_revisions": revisions,
                 "partial_path": _segment_key(root["segments"][segment_no]) if row_no else None}
        payload_bytes = sum(len(value.encode()) for row in prepared for value in row[7:])
        # 空库的每张表和每条索引各占一页，共十七页，按二十页留。
        # 词面投影还会展开 trigram、倒排及身份 B-tree 页；SQLite 用同一边界硬限制文件增长。
        growth = 81920 + payload_bytes * 12 + len(prepared) * 2048
        db_limit = self._admit_sqlite(admission, growth)

        # LLM: 本叶只有已准备的有界SQL和连接生命周期，不读取正文或等待领域锁；忙库零等待失败保原水位。
        # 函数用途: 在同一SQLite事务内写候选与耐久游标。
        def publish():
            with closing(self._connect(write=True)) as conn, conn:
                self._write_pragmas(conn, db_limit)
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS entries(id TEXT PRIMARY KEY,version INTEGER,content_hash TEXT,segment INTEGER,row_no INTEGER,expires_at REAL,search_text TEXT)")
                columns = {row[1] for row in conn.execute("PRAGMA table_info(entries)")}
                for name, kind in (("expires_at", "REAL"), ("scope_type", "TEXT"),
                                   ("scope_key", "TEXT"), ("subject_key", "TEXT"), ("segment_path", "TEXT"),
                                   ("identity_digest", "TEXT"), ("subject_digest", "TEXT")):
                    if name not in columns:
                        conn.execute(f"ALTER TABLE entries ADD COLUMN {name} {kind}")
                conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS entries_fts USING fts5(id UNINDEXED,search_text,tokenize='trigram')")
                if sqlite3.sqlite_version_info >= (3, 42, 0):
                    conn.execute("INSERT INTO entries_fts(entries_fts,rank) VALUES ('secure-delete',1)")
                row = conn.execute("SELECT value FROM metadata WHERE key='watermark'").fetchone()
                actual = json.loads(row[0]) if row else {}
                if actual.get("owner") not in (None, state["owner"]):
                    raise ValueError("MEMORY_INDEX_OWNER_MISMATCH")
                if actual.get("format_version") != _READ_INDEX_FORMAT_VERSION:
                    conn.execute("DELETE FROM entries")
                    conn.execute("DELETE FROM entries_fts")
                    # 新建和重新投影从空表开始，旧库增量则始终只发表本批。
                    _create_scope_index(conn)
                elif actual != before["watermark"]:
                    raise ValueError("MEMORY_INDEX_CURSOR_CONFLICT")
                conn.execute("CREATE INDEX IF NOT EXISTS entries_scope_subject ON entries(scope_type,scope_key,subject_key)")
                conn.execute("CREATE INDEX IF NOT EXISTS entries_content_hash ON entries(content_hash)")
                conn.execute("CREATE INDEX IF NOT EXISTS entries_segment ON entries(segment_path)")
                conn.execute("CREATE INDEX IF NOT EXISTS entries_identity_digest ON entries(identity_digest)")
                conn.execute("CREATE INDEX IF NOT EXISTS entries_subject_digest ON entries(subject_digest)")
                for record in prepared:
                    entry_id = record[0]
                    conn.execute("DELETE FROM entries_fts WHERE rowid=(SELECT rowid FROM entries WHERE id=?)", (entry_id,))
                    conn.execute(
                        "INSERT OR REPLACE INTO entries(id,version,content_hash,segment,row_no,segment_path,expires_at,"
                        "scope_type,scope_key,subject_key,identity_digest,subject_digest,search_text)"
                        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", record)
                    conn.execute("INSERT INTO entries_fts(rowid,id,search_text) SELECT rowid,id,search_text FROM entries WHERE id=?",
                                 (entry_id,))
                conn.execute("INSERT OR REPLACE INTO metadata VALUES ('watermark',?)", (json.dumps(state),))
        publish()
        return self.coverage(root)

    # 函数用途: 只有独立的已追平维护步才给旧库补索引，事务中断后仍能使用原主题索引。
    def maintain_scope_index(self, admission):
        with closing(self._connect()) as conn:
            if conn.execute("SELECT count(*) FROM sqlite_schema WHERE type='index' "
                            "AND name IN ('entries_scope_recent','entries_scope_coordinates')").fetchone()[0] == 2:
                return
            # 仅有限配额需要估算。两个索引的键、行号、记录头和分裂余量，不读取正文。
            key_bytes = 0
            if admission is not None and admission.enabled:
                key_bytes = conn.execute(
                    "SELECT total(2*(length(CAST(scope_type AS BLOB))+length(CAST(scope_key AS BLOB)))"
                    "+length(CAST(id AS BLOB))+length(CAST(content_hash AS BLOB))"
                    "+length(CAST(segment_path AS BLOB))+96) FROM entries"
                ).fetchone()[0]
        db_limit = self._admit_sqlite(admission, 65536 + 2 * int(key_bytes))
        with closing(self._connect(write=True)) as conn, conn:
            self._write_pragmas(conn, db_limit)
            conn.execute("BEGIN IMMEDIATE")
            _create_scope_index(conn)

    def _admit_sqlite(self, admission, growth):
        from ..user_space.owner_quota import OwnerQuotaChange

        if not getattr(admission, "enabled", False):
            return None
        try:
            size = self.path.stat().st_size
        except FileNotFoundError:
            size = 0
        journal = self.path.with_name(self.path.name + "-journal")
        journal_peak = size * 2 + 65536
        admission.check([OwnerQuotaChange(self.path, size + growth), OwnerQuotaChange(journal, None)],
                        staging_bytes=growth + journal_peak, reclaimable=True)
        return size + growth

    @staticmethod
    def _write_pragmas(conn, db_limit):
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("PRAGMA temp_store=MEMORY")
        if db_limit is not None:
            if conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise ValueError("MEMORY_READ_INDEX_ROLLBACK_MODE_UNAVAILABLE")
            conn.execute("PRAGMA cache_spill=OFF")
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
            conn.execute(f"PRAGMA max_page_count={db_limit // page_size}")

    def purge_entries(self, ids, hashes, *, admission=None):
        """仅对已启用安全 FTS 擦除的投影点删；旧库沿原整库擦除。"""
        from ..user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaUnavailable

        try:
            with closing(self._connect()) as conn:
                if sqlite3.sqlite_version_info < (3, 42, 0):
                    return False
                setting = conn.execute("SELECT v FROM entries_fts_config WHERE k='secure-delete'").fetchone()
                if setting is None or setting[0] != 1:
                    return False
            db_limit = self._admit_sqlite(admission, 65536)
        except FileNotFoundError:
            return True
        except (sqlite3.Error, OwnerQuotaExceeded, OwnerQuotaUnavailable):
            return False

        def publish():
            with closing(self._connect(write=True)) as conn, conn:
                self._write_pragmas(conn, db_limit)
                conn.execute("BEGIN IMMEDIATE")
                for column, values in (("id", ids), ("content_hash", hashes)):
                    for value in values:
                        conn.execute(
                            f"DELETE FROM entries_fts WHERE rowid IN (SELECT rowid FROM entries WHERE {column}=?)",
                            (value,))
                        conn.execute(f"DELETE FROM entries WHERE {column}=?", (value,))

        try:
            publish()
        except sqlite3.Error:
            return False
        return True

    # 函数用途: 整个范围能放进候选窗口时只取坐标，关闭读事务后再核验正文，交给调用方重排。
    def scoped_page(self, query, scopes, limit, include_semantic):
        folded = fold_key(query)[:512]
        terms = _query_terms(folded)
        if not terms:
            return None
        root = self.store.manifest(_read=_manifest_bytes)
        if root is None:
            return None
        with ExitStack() as reads:
            try:
                conn = reads.enter_context(step_budgeted_read(self.path, self._connect))
            except FileNotFoundError:  # absent: 旧库尚未建立索引，仍由原查询返回实际水位
                return None
            conn.execute("BEGIN")
            coverage = self.coverage(root, connection=conn, details=True)
            if coverage["status"] != "complete":
                return None
            watermark = coverage.pop("watermark")
            coverage.pop("completed_paths")
            coverage.pop("pending_deltas")
            scope_sql, args = _scope_filter(scopes)
            windows = step_looks.once(("memory-index-window", self.path.absolute()), dict)
            request = (root["operation_id"], watermark, args)
            if "scope" not in windows or windows["scope"][0] != request:
                # 先截行数再核有效期，避免为过期或脱代历史无界翻页。旧库可用主题索引。
                rows = conn.execute(
                    "SELECT e.rowid,e.id,e.version,e.content_hash,e.segment,e.row_no,e.segment_path,e.expires_at"
                    " FROM entries e WHERE e.id IS NOT NULL" + scope_sql + " LIMIT ?",
                    (*args, limit + 1)).fetchall()
                if len(rows) > limit:
                    return None
                paths = {key for segment in root["segments"]
                         for key in (_segment_key(segment), *segment.get("index_previous_keys", ()))}
                rows = sorted((row for row in rows if row["segment_path"] in paths), key=lambda row: row[0])
                windows["scope"] = request, rows
            else:
                rows = windows["scope"][1]
                if len(rows) > limit:
                    return None
        now = time.time()
        candidates = [dict(row, operation_id=root["operation_id"]) for row in rows
                      if not row["expires_at"] or row["expires_at"] > now]
        records = self.resolve(candidates, operation_id=root["operation_id"])
        # 只复用同批核验过的身份次序，绝不缓存正文。过期、墓碑或缺行使次序失效。
        key = (request, tuple(record.entry_id for record in records))
        if "order" in windows and windows["order"][0] == key:
            _, lengths, hits, order = windows["order"]
        else:
            lengths, hits, order = [], {}, []
        if tuple(hits) != terms:
            # 上一轮预览与本轮常有部分词重合，只补新词，不累积过往查询。
            if hits.keys() >= set(terms):
                hits = {term: hits[term] for term in terms}
            else:
                lengths, hits = _scope_frequencies(records, terms, hits)
            order = _scoped_word_order(lengths, hits)
            windows["order"] = key, lengths, hits, order
        selected = [records[i] for i in order]
        coverage["result_truncated"] = False
        if include_semantic:
            coverage["semantic_window_truncated"] = False
            matched = set(order)
            selected.extend(records[i] for i in reversed(range(len(records))) if i not in matched)
        return selected, coverage

    # LLM: 同一只读事务取水位及OR候选；短词/bigram编码成trigram可检索token，不丢英文关键词。
    # 函数用途: 从冷热读索引选取有界候选并附实际coverage。
    def query(self, query, *, limit=64, scopes=None, include_semantic=False):
        root = self.store.manifest(_read=_manifest_bytes)
        if root is None:
            return [], _unmigrated_coverage()
        if not 1 <= limit <= _MAX_QUERY_WINDOW_ROWS:
            return [], self.coverage(root)
        folded = fold_key(query)[:512]
        terms = _query_terms(folded)
        with ExitStack() as reads:
            try:
                conn = reads.enter_context(step_budgeted_read(self.path, self._connect))
            except FileNotFoundError:  # absent: 没拿到候选，不能用后来才出现的索引水位作答。
                return [], self._coverage_from_state(root, {})
            conn.execute("BEGIN")
            coverage = self.coverage(root, connection=conn, details=True)
            pending = coverage.pop("pending_deltas", ())
            watermark = coverage.pop("watermark", None)
            coverage.pop("completed_paths", None)
            if coverage["status"] not in ("complete", "partial"):
                return [], coverage
            if scopes is not None:
                # SQL 的 IN 忽略重复范围。语义分路也只取一次，且不能二次消费生成器。
                scopes = tuple(dict.fromkeys(map(tuple, scopes)))
            scope_sql, scope_args = _scope_filter(scopes)
            now = time.time()
            # 每库每步各留一份词面、语义候选。正文、墓碑和增量仍在本次调用重核。
            windows = step_looks.once(("memory-index-window", self.path.absolute()), dict)

            # 函数用途: 只有同代同范围且取够了本次窗口才复用。语义窗口按最新行选取，不依赖查询词。
            def select_window(text):
                semantic = text is None
                # 不同原文可能生成完全相同的 MATCH。保留词序，无词元的 instr 仍按原文区分。
                lookup = terms if not semantic and terms else text
                request = (root["operation_id"], watermark, scope_args, lookup)
                if semantic in windows:
                    observed, at, expires, size, rows = windows[semantic]
                    if (observed == request and now >= at and (expires is None or now < expires)
                            and (limit <= size or len(rows) <= size)):
                        return rows[:limit + 1]
                # 分片仅作过滤，不能让分片索引抢走按行号、主键或相关性读取的顺序。
                expiry = (" AND (e.expires_at IS NULL OR e.expires_at=0 OR e.expires_at>?)"
                          " AND +e.segment_path IN (SELECT value FROM json_each(?))")
                coordinates = "e.id,e.version,e.content_hash,e.segment,e.row_no,e.segment_path,e.expires_at"
                paths = json.dumps(list({
                    key for segment in root["segments"]
                    for key in (_segment_key(segment), *segment.get("index_previous_keys", ()))
                }))
                if semantic:
                    rows = _recent_window(conn, coordinates, expiry, now, paths, scopes, limit + 1)
                elif terms:
                    expression = " OR ".join('"' + term.replace('"', '""') + '"' for term in terms)
                    rows = _word_window(conn, coordinates, expression, expiry, now, paths, scopes,
                                        scope_sql, scope_args, limit + 1)
                else:
                    rows = conn.execute(
                        f"SELECT {coordinates} FROM entries e WHERE instr(e.search_text,?) > 0"
                        + expiry + scope_sql + " ORDER BY e.id LIMIT ?",
                        (text, now, paths, *scope_args, limit + 1)).fetchall()
                nearest = None
                for row in rows:
                    expires = row["expires_at"]
                    if isinstance(expires, (float, int)) and expires and (nearest is None or expires < nearest):
                        nearest = expires
                windows[semantic] = request, now, nearest, limit, rows
                return rows

            rows = select_window(folded)
            semantic_rows = select_window(None) if include_semantic else []
        coverage = {**coverage, "result_truncated": len(rows) > limit}
        candidates = {row["id"]: row for row in rows[:limit]}
        if include_semantic:
            coverage["semantic_window_truncated"] = len(semantic_rows) > limit
            for row in semantic_rows[:limit]:
                candidates.setdefault(row["id"], row)
        for number, delta in pending[:limit]:
            segment = root["segments"][number]
            offset = delta["offset"]
            row = _project_index_row(self.store.segment_rows(segment)[offset], number, offset, segment)
            entry_id, version, digest = row[:3]
            expires, scope_type, scope_key = row[6:9]
            text = row[-1]
            if entry_id != delta["entry_id"]:
                raise MemoryReadIndexGenerationConflict("MEMORY_READ_INDEX_DELTA_CONFLICT")
            if (expires and expires <= now) or (scopes is not None and (scope_type, scope_key) not in scopes):
                candidates.pop(entry_id, None)
                continue
            if include_semantic or not folded or any(term in text for term in terms or [folded]):
                candidates[entry_id] = {"id": entry_id, "version": version, "content_hash": digest,
                                        "segment": number, "row_no": offset, "segment_path": _segment_key(segment)}
        result = []
        for row in candidates.values():
            item = dict(row)
            item.pop("expires_at", None)
            item["operation_id"] = root["operation_id"]
            result.append(item)
        return result, coverage

    # LLM: 最终注入只点查已入选身份；缺/旧索引返回None交有界权威降级，不能全账或全live枚举。
    # 函数用途: 用本代索引定位最终确认的一小批正式事实。
    def resolve_ids(self, ids, *, allow_partial=False):
        root = self.store.manifest()
        if root is None:
            return None
        try:
            with step_budgeted_read(self.path, self._connect) as conn:
                conn.execute("BEGIN")
                status = self.coverage(root, connection=conn)["status"]
                if status != "complete" and (not allow_partial or status != "partial"):
                    return None
                paths = {_segment_key(segment) for segment in root["segments"]}
                candidates = []
                for entry_id in dict.fromkeys(ids):
                    row = conn.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
                    if row and row["segment_path"] in paths:
                        candidates.append({**dict(row), "operation_id": root["operation_id"]})
                    elif status == "partial":
                        return None
        except (FileNotFoundError, sqlite3.Error):
            return None
        return self.resolve(candidates, operation_id=root["operation_id"])

    def _mutation_view(self, root, connection):
        coverage = self.coverage(root, connection=connection, details=True)
        if coverage["status"] not in ("complete", "partial"):
            return None
        keys = coverage["completed_paths"]
        keys.difference_update(_segment_key(root["segments"][number]) for number, _ in coverage["pending_deltas"])
        unfinished = [segment for segment in root["segments"] if _segment_key(segment) not in keys]
        if len(unfinished) > 8:
            return None
        used = 0
        for segment in unfinished:
            size = (self.store.path.parent / segment["path"]).stat(follow_symlinks=False).st_size
            used += size
            if used > 4 * 1024 * 1024:
                return None
        return keys, unfinished

    def mutation_candidates(self, root, *, entry_id, incoming=None, check_identity=False):
        """用当前已覆盖键和有界未覆盖分片缩小正式写入的前像读取。"""
        from .jsonl import memory_content_hash

        identity, subject = _mutation_digests(incoming) if incoming is not None else ("", "")
        predicates, args = ["id=?"], [entry_id]
        if check_identity:
            predicates.append("identity_digest=?")
            args.append(identity)
        if subject:
            predicates.append("subject_digest=?")
            args.append(subject)
        try:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN")
                view = self._mutation_view(root, conn)
                if view is None:
                    return None
                keys, unfinished = view
                rows = conn.execute("SELECT * FROM entries WHERE (" + " OR ".join(predicates) + ") "
                                    "AND segment_path IN (SELECT value FROM json_each(?))",
                                    [*args, json.dumps(list(keys))]).fetchall()
        except (FileNotFoundError, sqlite3.Error):
            return None
        operation = root["operation_id"]
        candidates = [{**dict(row), "operation_id": operation} for row in rows]
        pending_paths = {segment["path"] for segment in unfinished}
        for number, segment in enumerate(root["segments"]):
            if segment["path"] not in pending_paths:
                continue
            for offset, payload in enumerate(self.store.segment_rows(segment)):
                record = _read_index_record(payload)
                if record is None:
                    raise MemoryReadIndexGenerationConflict("MEMORY_READ_INDEX_DELTA_CONFLICT")
                row_identity, row_subject = _mutation_digests(record)
                if (record.entry_id == entry_id or (check_identity and row_identity == identity)
                        or (subject and row_subject == subject)):
                    candidates.append({"id": record.entry_id, "version": record.version,
                        "content_hash": memory_content_hash(record.content), "segment": number, "row_no": offset,
                        "segment_path": _segment_key(segment), "operation_id": operation})
        return self.resolve(candidates, operation_id=operation, for_write=True, include_expired=True)

    def access_locations(self, ids, root):
        """从当前权威分片找精确行号，未覆盖量必须在增量预算内。"""
        from .jsonl import memory_content_hash

        try:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN")
                view = self._mutation_view(root, conn)
                if view is None:
                    return None
                keys, unfinished = view
                paths = {_segment_key(segment): segment for segment in root["segments"]}
                wanted = set(ids)
                locations = {}
                for entry_id in wanted:
                    row = conn.execute("SELECT segment_path,row_no,version,content_hash FROM entries WHERE id=?",
                                       (entry_id,)).fetchone()
                    if row and row[0] in keys:
                        locations[entry_id] = (paths[row[0]], row[1], row[2], row[3])
        except (FileNotFoundError, sqlite3.Error):
            return None
        wanted.difference_update(locations)
        for segment in unfinished:
            if not wanted:
                break
            for offset, payload in enumerate(self.store.segment_rows(segment)):
                entry_id = payload.get("entry_id")
                if entry_id in wanted:
                    locations[entry_id] = (segment, offset, payload["version"], memory_content_hash(payload["content"]))
                    wanted.remove(entry_id)
        return locations

    def locate_for_write(self, *, entry_id="", subject_key="", scope=None, content_hash=""):
        """调用方持正式库锁，以同代坐标回读原始记录。"""
        root = self.store.manifest()
        if root is None:
            return None
        conditions, args = [], []
        if scope is not None:
            scope_type, scope_key = scope
            try:
                scope_key = canonical_scope_key(scope_type, scope_key)
            except ValueError:
                return None
            conditions.append("(scope_type=? AND scope_key=? AND subject_key=?)")
            args.extend((scope_type, scope_key, subject_key))
        if entry_id:
            conditions.append("id=?")
            args.append(entry_id)
        if content_hash:
            conditions.append("content_hash=?")
            args.append(content_hash)
        if not conditions:
            return []
        try:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN")
                if self.coverage(root, connection=conn)["status"] != "complete":
                    return None
                rows = conn.execute(
                    "SELECT id,version,content_hash,segment,row_no,segment_path FROM entries WHERE "
                    + " OR ".join(conditions), args).fetchall()
        except (OSError, sqlite3.Error):
            return None
        operation_id = root["operation_id"]
        records = self.resolve(
            [{**dict(row), "operation_id": operation_id} for row in rows], operation_id=operation_id, for_write=True)
        return sorted(records, key=lambda record: (record.created_at, record.entry_id))

    # LLM: 只在完整水位下按 id 升序取 after_id 之后的有界坐标（不取检索文本或正文）；缺库、未完整或读库失败返回 None，
    #   交调用方走有界权威降级，不能当作空列表。返回 (坐标, 是否还有更多, 绑定的 operation_id)。
    # 函数用途: 为正式长期记忆列表分页提供同代坐标。
    def page_after(self, after_id, *, limit, scopes=None):
        root = self.store.manifest()
        if root is None or not 1 <= limit <= 1000:
            return None
        try:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN")
                if self.coverage(root, connection=conn)["status"] != "complete":
                    return None
                scope_sql, scope_args = _scope_filter(scopes)
                rows = conn.execute(
                    "SELECT id, version, content_hash, segment, row_no, segment_path FROM entries e WHERE id > ? "
                    "AND (expires_at IS NULL OR expires_at=0 OR expires_at>?)" + scope_sql + " ORDER BY id LIMIT ?",
                    (str(after_id or ""), time.time(), *scope_args, limit + 1)).fetchall()
        except (FileNotFoundError, sqlite3.Error):
            return None
        candidates = [{**dict(row), "operation_id": root["operation_id"]} for row in rows[:limit]]
        return candidates, len(rows) > limit, root["operation_id"]

    # LLM: 坐标只解释于绑定根；换代显式冲突而非完整空命中，读取后再次核根及当前墓碑。
    # 函数用途: 将候选恢复为当前真正可见的正式事实。
    def resolve(self, candidates, *, operation_id=None, for_write=False, include_expired=False):
        from .jsonl import memory_content_hash
        from .recall import normalize_dream_relocation

        root = self.store.manifest()
        bound = {item.get("operation_id") for item in candidates}
        if operation_id is not None:
            bound.add(operation_id)
        if root is None or bound != {root["operation_id"]}:
            raise MemoryReadIndexGenerationConflict("MEMORY_READ_INDEX_GENERATION_CONFLICT")
        loaded, records = {}, []
        segments = {_segment_key(segment): number for number, segment in enumerate(root["segments"])}
        aliases = {}
        for number, segment in enumerate(root["segments"]):
            for key in segment.get("index_previous_keys", ()):
                aliases.setdefault(key, []).append(number)
        now = time.time()

        def segment_row(number, item, direct):
            if number not in loaded:
                rows = self.store.segment_rows(root["segments"][number])
                loaded[number] = rows, {row.get("entry_id"): row for row in rows}
            rows, by_id = loaded[number]
            if direct:
                offset = item["row_no"]
                return rows[offset] if type(offset) is int and 0 <= offset < len(rows) else None
            return by_id.get(item["id"])

        for item in candidates:
            key = item.get("segment_path")
            index = segments.get(key) if key is not None else item["segment"]
            numbers = ([index] if type(index) is int and 0 <= index < len(root["segments"]) else [])
            if key is not None:
                numbers.extend(number for number in aliases.get(key, ())[:16] if number != index)
            record = None
            for number in numbers:
                row = segment_row(number, item, number == index)
                if row is None:
                    continue
                candidate = _read_index_record(row, normalize_dream=False)
                if (candidate is not None and candidate.entry_id == item["id"] and candidate.version == item["version"]
                        and memory_content_hash(candidate.content) == item["content_hash"]):
                    record = candidate
                    break
            if record is None:
                if for_write:
                    raise MemoryReadIndexGenerationConflict("MEMORY_READ_INDEX_GENERATION_CONFLICT")
            elif include_expired or not record.expires_at or record.expires_at > now:
                records.append(record)
        current = self.store.manifest()
        if current is None or current["operation_id"] != root["operation_id"]:
            raise MemoryReadIndexGenerationConflict("MEMORY_READ_INDEX_GENERATION_CONFLICT")
        blocked = self.store.tombstones.blocked((r.entry_id, memory_content_hash(r.content)) for r in records)
        current = self.store.manifest()
        if current is None or current["operation_id"] != root["operation_id"]:
            raise MemoryReadIndexGenerationConflict("MEMORY_READ_INDEX_GENERATION_CONFLICT")
        now = time.time()
        return [normalize_dream_relocation(record) for record in records
                if record.entry_id not in blocked and (include_expired or not record.expires_at or record.expires_at > now)]

    # LLM: 删除后整份派生库可丢弃，精确移除DB及journal/WAL/SHM并刷父目录；调用方持formal锁，写连接不会并存。
    # 函数用途: 让已遗忘正文不留在SQLite空闲页或FTS历史段中。
    def invalidate(self, *, admission=None):
        from ..user_space.owner_quota import OwnerQuotaChange

        suffixes = ("", "-journal", "-wal", "-shm")
        if getattr(admission, "enabled", False):
            admission.check([OwnerQuotaChange(self.path.with_name(self.path.name + suffix), None)
                             for suffix in suffixes])
        # LLM: 固定四个本库路径的擦除进入当前C末门，符号链接/多链接拒绝，不扩大到其它owner。检索不取 formal 锁，可能正读着
        #   这个库：不为它开描述符（关闭会释放那条连接的全部记录锁），也不截短（它会读到半个库），只移除名字。
        # 函数用途: 安全擦除本次删除的派生索引文件。
        def erase():
            for suffix in suffixes:
                path = self.path.with_name(self.path.name + suffix)
                try:
                    metadata = path.lstat()
                # absent: 平时只有主库；没有的旁车不用删
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1:
                    raise NoFollowPathError("invalid memory read index")
                unlink_file_beneath(path.parent, (path.name,))
        step_looks.forget(("memory-index-window", self.path.absolute()))
        erase()


def _mutation_digests(record):
    from .jsonl import _memory_identity_key, _memory_subject_identity

    def digest(value):
        return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()

    subject = _memory_subject_identity(record)
    return digest(_memory_identity_key(record)), digest(subject) if subject[0] else ""


def _project_index_row(payload, segment_no, offset, segment):
    from .jsonl import memory_content_hash

    record = _read_index_record(payload)
    if record is None:
        raise ValueError("MEMORY_AUTHORITY_UNREADABLE")
    scope_type, scope_key = record_index_scope(record) or ("", "")
    attrs = record.attributes if isinstance(record.attributes, dict) else {}
    subject_key = str(attrs.get("subject_key") or "")
    identity, subject = _mutation_digests(record)
    return (record.entry_id, record.version, memory_content_hash(record.content), segment_no,
            offset, _segment_key(segment), record.expires_at, scope_type, scope_key,
            subject_key, identity, subject, _lexical_projection(record))


# LLM: 原词法分词与index_text为唯一语义；额外hex token只用于FTS候选，不作为正式正文。
# 函数用途: 将完整可检索属性及中文短词投影进现有trigram索引。
def _read_index_record(payload, *, normalize_dream=True):
    from .jsonl import _memory_record_from_obj
    from .recall import normalize_dream_relocation

    record = _memory_record_from_obj(payload)
    return normalize_dream_relocation(record) if normalize_dream and record is not None else record


def record_index_scope(record):
    from .recall import dream_relocation_attributes

    attrs = dream_relocation_attributes(record)
    kind = str(attrs.get("scope_type") or "").strip().lower()
    try:
        return kind, canonical_scope_key(kind, attrs.get("scope_key"))
    except ValueError:
        return None


# 函数用途: 从范围索引两端及相邻范围的间隙看最多一页，范围外很少时直接用倒排表排序。
def _few_outside_rows(conn, scopes):
    groups = {}
    for kind, key in sorted(scopes):
        groups.setdefault(kind, []).append(key)
    budget = _MAX_QUERY_WINDOW_ROWS
    # 行值不等式在有大量相同前缀时仍会逐一跳过。先按类型，再按同一类型下的键分别定位。
    for kind, keys in [(None, groups), *groups.items()]:
        column = "scope_type" if kind is None else "scope_key"
        for lower, upper in zip([None, *keys], [*keys, None]):
            parts, args = ([], []) if kind is None else (["scope_type=?"], [kind])
            if lower is not None:
                parts.append(column + ">?")
                args.append(lower)
            if upper is not None:
                parts.append(column + "<?")
                args.append(upper)
            row = conn.execute("SELECT count(*) FROM (SELECT 1 FROM entries WHERE "
                               + " AND ".join(parts) + " LIMIT ?)", (*args, budget + 1)).fetchone()
            budget -= row[0]
            if budget < 0:
                return False
    return True


# 函数用途: 按各范围现有覆盖索引取行号，合并相邻区间；跨过其它项目的大段空隙时另起一段。
def _scope_ranges(conn, scopes, size):
    streams = [conn.execute(
        "SELECT rowid FROM entries WHERE scope_type=? AND scope_key=? ORDER BY rowid", scope,
    ) for scope in scopes]
    low = high = None
    for (rowid,) in heapq.merge(*streams, key=lambda row: row[0]):
        if low is None:
            low = rowid
        elif rowid - high > size:
            yield low, high
            low = rowid
        high = rowid
    if low is not None:
        yield low, high


# 函数用途: 先给倒排表限定行号，再按原全库相关性合并各段。同分时沿用原始行号顺序。
def _word_window(conn, coordinates, expression, expiry, now, paths, scopes, scope_sql, scope_args, size):
    source = " FROM entries_fts f CROSS JOIN entries e ON e.rowid=f.rowid WHERE entries_fts MATCH ?"
    tail = expiry + scope_sql + " ORDER BY rank LIMIT ?"
    filters = (now, paths, *scope_args, size)
    if scopes is None:
        return conn.execute("SELECT " + coordinates + source + tail, (expression, *filters)).fetchall()
    if not scopes:
        return []
    # 小范围直接给倒排表行号边界，不为一页以内的项目先做第二次全文探测。
    sample = conn.execute("SELECT e.rowid FROM entries e WHERE 1=1" + scope_sql + " LIMIT ?",
                          (*scope_args, size)).fetchall()
    if not sample:
        return []
    # 多取一行已证明整个范围只有一个候选。直接按行号匹配，避免 FTS5 为排序再读全库词频。
    if len(sample) == 1 and size > 1:
        return conn.execute("SELECT " + coordinates + source + " AND f.rowid=?" + expiry + scope_sql,
                            (expression, sample[0][0], now, paths, *scope_args)).fetchall()
    if len(sample) == size:
        # 全库只命中一页时直接过滤这一页，避免为稀有词遍历当前项目的所有行号。
        probe = conn.execute("SELECT f.rowid" + source + " LIMIT ?", (expression, size)).fetchall()
        if not probe:
            return []
        if len(probe) < size or _few_outside_rows(conn, scopes):
            return conn.execute("SELECT " + coordinates + source + tail, (expression, *filters)).fetchall()
    sql = "SELECT f.rank,f.rowid," + coordinates + source + " AND f.rowid BETWEEN ? AND ?" + tail
    best = []
    for low, high in _scope_ranges(conn, scopes, size):
        rows = conn.execute(sql, (expression, low, high, *filters)).fetchall()
        best = list(islice(heapq.merge(best, rows, key=lambda row: (row[0], row[1])), size))
    return [{key: row[key] for key in row.keys()[2:]} for row in best]


# 函数用途: 固定范围后可用索引隐含的行号从最新记录开始读。
def _create_scope_index(conn):
    conn.execute("CREATE INDEX IF NOT EXISTS entries_scope_recent ON entries(scope_type,scope_key)")
    # 只给需要可核验身份的整页查询使用，不抢按行号倒读的语义查询。
    conn.execute("CREATE INDEX IF NOT EXISTS entries_scope_coordinates ON entries("
                 "scope_type,scope_key,id,version,content_hash,segment,row_no,segment_path,expires_at) "
                 "WHERE id IS NOT NULL")


# 函数用途: 每个范围只取最新一页再按原行号合并，过滤到期和旧分片后才截断。
def _recent_window(conn, coordinates, expiry, now, paths, scopes, size):
    tail = expiry + " ORDER BY e.rowid DESC LIMIT ?"
    if scopes is None:
        return conn.execute("SELECT " + coordinates + " FROM entries e WHERE 1=1" + tail,
                            (now, paths, size)).fetchall()
    merged = []
    for kind, key in scopes:
        # 旧库按已有主题索引先收窄范围，只有本范围的行参加排序。
        rows = conn.execute(
            "SELECT e.rowid," + coordinates + " FROM entries e WHERE e.scope_type=? AND e.scope_key=?" + tail,
            (kind, key, now, paths, size)).fetchall()
        merged = list(heapq.merge(merged, rows, key=lambda row: row[0], reverse=True))[:size]
    return [{key: row[key] for key in row.keys()[1:]} for row in merged]


def _scope_filter(scopes):
    if scopes is None:
        return "", ()
    # 单个参数保留范围集合的类型边界，不受 SQLite 绑定参数数量上限影响。
    return (" AND (e.scope_type,e.scope_key) IN ("
            "SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?))",
            (json.dumps(sorted(scopes)),))


# 函数用途: 倒排查询和完整范围的词面匹配使用相同的短词编码和短语上限。
def _query_terms(folded):
    from ..retrieval.lexical import tokenize

    return tuple(dict.fromkeys([*("z" + token.encode().hex() for token in tokenize(folded)),
        *(term for term in [folded, *folded.split()] if len(term) >= 3)]))[:64]


# 函数用途: 每个词只保留当前页上的命中位置和次数。trigram 允许重叠短语。
def _scope_frequencies(records, terms, previous):
    hits = {term: previous.get(term, {}) for term in terms}
    missing = [term for term in terms if term not in previous]
    lengths = []
    for index, record in enumerate(records):
        text = _lexical_projection(record)
        lengths.append(max(0, len(text) - 2))
        for term in missing:
            pos = text.find(term)
            if pos < 0:
                continue
            count = 0
            while pos >= 0:
                count += 1
                pos = text.find(term, pos + 1)
            hits[term][index] = count
    return lengths, hits


# 函数用途: 在完整可见范围内按 trigram 短语频率和文长排序，同分保持原行号先后。
def _scoped_word_order(lengths, hits):
    from ..retrieval.lexical import K1, B

    if not any(hits.values()):
        return []
    average = sum(lengths) / len(lengths)
    scores = {}
    for counts in hits.values():
        documents = len(counts)
        weight = math.log((len(lengths) - documents + 0.5) / (documents + 0.5))
        # SQLite FTS5 对超过半数文档的词仍保留微小的正权重。
        if weight <= 0:
            weight = 1e-6
        for index, n in counts.items():
            norm = K1 * (1 - B + B * lengths[index] / average)
            scores[index] = scores.get(index, 0.0) + weight * (n * (K1 + 1) / (n + norm))
    return sorted(scores, key=lambda index: (-scores[index], index))


def _lexical_projection(record):
    from ..retrieval.lexical import tokenize
    from ..retrieval.text_vector_cache import index_text

    text = index_text(record.content, record.attributes)
    return fold_key(text) + " " + " ".join("z" + token.encode().hex() for token in dict.fromkeys(tokenize(text)))

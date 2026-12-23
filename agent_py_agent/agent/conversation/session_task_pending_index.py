"""完成学习责任的可重建定位投影；任务 JSON 仍是唯一状态权威。"""
from __future__ import annotations

import hashlib
import sqlite3

from .session_list_index import (
    SessionListIndex,
    _is_readonly_fallback_sqlite_error,
    _source_exists,
    _stamp,
)


class LearningDebtShapeError(ValueError):
    """学习债务字段损坏不能被解释为没有债务。"""

    def __init__(self, field, value):
        self.field, self.actual_type = field, type(value).__name__
        super().__init__(f"SESSION_TASK_LEARNING_METADATA_INVALID: {field} requires object; "
                         f"actual_type={self.actual_type}")


# LLM: 只选未发布 wake 或需要修旧读取器的完成任务，不把所有终态放入维护热集合。
# 函数用途: 判断 canonical 任务是否仍欠一次学习交接修复。
def learning_repair_owed(payload):
    metadata = payload.get("metadata", {})
    if not isinstance(metadata, dict):
        raise LearningDebtShapeError("metadata", metadata)
    enqueue = metadata.get("task_learning_enqueue", {})
    if not isinstance(enqueue, dict):
        raise LearningDebtShapeError("metadata.task_learning_enqueue", enqueue)
    return payload.get("status") == "done" and (
        enqueue.get("status") == "pending" and not metadata.get("task_learning_wake_id")
        or enqueue.get("status") == "ineligible" and enqueue.get("reason") == "canonical_completion_reader_unbound")


# LLM: 复用原私有 SQLite、锁忙/损坏及有界重建协议；候选只保留 owed，另存全量定位 stamp，不存执行许可。
# 类用途: 为每次维护定位至多一页学习待办，不遍历已经结清的终态历史。
class SessionTaskPendingIndex(SessionListIndex):
    # LLM: 与公开任务列表分库，不能污染其过滤键、游标或排序合同。
    # 函数用途: 绑定同一 canonical 目录的独立待办索引。
    def __init__(self, root, *, reader):
        def read_learning(path):
            payload, error = reader(path)
            if error is not None:
                return payload, error
            try:
                learning_repair_owed(payload)
            except LearningDebtShapeError as exc:
                return {}, {"code": "SESSION_TASK_LEARNING_METADATA_INVALID", "path": str(path),
                            "field": exc.field, "expected_type": "object", "actual_type": exc.actual_type,
                            "effect_outcome": "not_started",
                            "next_action": "修复该任务规范 JSON 中的字段类型后重试；保留待办引用，不按无债务删除"}
            return payload, None

        super().__init__(root, kind="session_task", reader=read_learning)
        self.path = self.root.parent / f".{self.root.name}-learning-pending.sqlite3"
        self.scope = hashlib.sha256(str(self._resolved_root.parent / self.path.name).encode()).hexdigest()[:24]

    def _runtime_index_kind(self) -> str | None:
        return "learningpending"

    # LLM: 旧库没有非 owed 定位；同一原索引锁与建表写事务内幂等升级，重开有界回填而非宣称完整。
    # 函数用途: 建立只含路径、文件身份和代次的引用表，兼容既有待办数据库。
    def _migrate_references_schema(self, conn) -> None:
        # v2沿原有界回填重验学习字段，找回旧版曾将False/None等坏标量当作无债务的记录。
        if self._meta(conn, "references_schema") != "2":
            self._put_meta(conn, "references_schema", 2)
            self._put_meta(conn, "directory", "")
            self._put_meta(conn, "complete", 0)
            self._put_meta(conn, "offset", 0)
            self._put_meta(conn, "reference_probe_after", "")

    def _install_subclass_schema(self, conn) -> None:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='task_references'").fetchone() is None:
            conn.execute("CREATE TABLE task_references (path TEXT PRIMARY KEY, stamp TEXT, generation INTEGER)")
            # 空表可以建索引。存量引用沿原路径主键分片，避免首次打开同步扫旧表。
            conn.execute("CREATE INDEX task_references_generation ON task_references(generation,path)")
        self._migrate_references_schema(conn)

    def _ensure_projection_state(self, conn) -> None:
        if self._meta(conn, "references_schema") != "2":
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            self._migrate_references_schema(conn)
            conn.commit()

    def _readonly_subclass_ready(self, conn) -> bool:
        return self._meta(conn, "references_schema") == "2"

    def _open_projection(self, *, timeout=5.0, projection_page=False):
        return super()._open_projection(timeout=timeout, projection_page=projection_page)

    def refresh_page(self, *, budget) -> dict:
        """无定位行的已发布空页没有需要轮转的文件，目录、脏标记或代次变化即回原有界修复。"""
        if self._rt_active():
            return super().refresh_page(budget=budget)
        with self._task_page_snapshot(blocking=False) as conn:
            if conn is not None:
                try:
                    if (self._meta(conn, "page_epoch")
                            and not conn.execute("SELECT 1 FROM task_references LIMIT 1").fetchone()
                            and not conn.execute("SELECT 1 FROM entries LIMIT 1").fetchone()
                            and self._readonly_index_ready(conn)[0]):
                        return {"coverage": "complete", "generation": self._page_generation(conn),
                                "publication_position": int(self._meta(conn, "task_change_position", "0"))}
                except sqlite3.DatabaseError as exc:
                    if not _is_readonly_fallback_sqlite_error(exc):
                        raise
        return super().refresh_page(budget=budget)

    # LLM: 仍用原目录 stamp 和分批枚举；仅在一轮完整回填结束时清理失效定位，不给热页加全表扫描。
    # 函数用途: 随原回填代次清理全量引用表中已经删除的任务。
    def _refresh(self, conn, *, budget=None, ensure_progress=False):
        complete = super()._refresh(conn, budget=budget, ensure_progress=ensure_progress)
        if complete and (budget is None or not budget.exhausted()):
            generation = int(self._meta(conn, "generation", "0"))
            limit = 16 if budget is None else max(1, min(16, budget.max_entries - budget.entries))
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' "
                            "AND name='task_references_generation'").fetchone() is not None:
                conn.execute(
                    "DELETE FROM task_references WHERE path IN (SELECT path FROM task_references "
                    "WHERE generation<? ORDER BY generation,path LIMIT ?)", (generation, limit),
                )
            else:
                self._cleanup_legacy_references(conn, generation, limit=limit, budget=budget)
        return complete

    def _cleanup_legacy_references(self, conn, generation, *, limit, budget):
        """旧库按现有路径主键检查一页，清理位置随同一事务持久化。"""
        if self._meta(conn, "reference_cleanup_complete") == str(generation):
            return
        after = ""
        if self._meta(conn, "reference_cleanup_generation") == str(generation):
            after = self._meta(conn, "reference_cleanup_after")
        rows = conn.execute("SELECT path,generation FROM task_references WHERE path>? ORDER BY path LIMIT ?",
                            (after, limit)).fetchall()
        for row in rows:
            if budget is not None and budget.exhausted():
                break
            if row["generation"] is not None and row["generation"] < generation:
                conn.execute("DELETE FROM task_references WHERE path=?", (row["path"],))
            after = row["path"]
            if budget is not None:
                budget.charge(entries=1)
        else:
            if len(rows) < limit:
                self._put_meta(conn, "reference_cleanup_complete", generation)
        self._put_meta(conn, "reference_cleanup_generation", generation)
        self._put_meta(conn, "reference_cleanup_after", after)

    # LLM: 非 owed 文件也可能被旧写者原位改成 owed；每页只探测两个定位，变化才读 canonical。
    # 函数用途: 用持久化 keyset 游标跨实例轮询全量引用，保留原候选分页与 revision 语义。
    def _probe_file_identities(self, conn, *, budget=None, ensure_progress=False):
        after = self._meta(conn, "reference_probe_after")
        rows = conn.execute("SELECT path,stamp FROM task_references WHERE path>? ORDER BY path LIMIT 2",
                            (after,)).fetchall()
        if not rows:
            rows = conn.execute("SELECT path,stamp FROM task_references ORDER BY path LIMIT 2").fetchall()
        changed = False
        last = "" if not rows else after
        for row in rows:
            if budget is not None and budget.exhausted():
                break
            path = self.root / row["path"]
            if _stamp(path) != row["stamp"]:
                self._record(conn, path, int(self._meta(conn, "generation", "0")))
                changed = True
            if budget is not None:
                budget.charge(entries=1)
            last = row["path"]
        if after != last:
            self._put_meta(conn, "reference_probe_after", last)
        if changed:
            self._put_meta(conn, "revision", int(self._meta(conn, "revision", "0")) + 1)
        return changed

    # LLM: 只从最新任务重算成员；同一索引锁内替换或移除，旧快照不能重新加入已结清任务。
    # 函数用途: 在提交和回填时同步一条学习责任引用。
    def _record(self, conn, path, generation):
        relative = str(path.relative_to(self.root))
        if not _source_exists(path):
            conn.execute("DELETE FROM entries WHERE path=?", (relative,))
            conn.execute("DELETE FROM task_references WHERE path=?", (relative,))
            return
        version = _stamp(path)
        payload, error = self.reader(path)
        conn.execute("INSERT OR REPLACE INTO task_references VALUES (?,?,?)",
                     (relative, version, generation))
        if error:
            # 坏候选仍须报告，不能作为“已结清”的证明。
            conn.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?)",
                         (relative, 0.0, "", version, generation))
        elif learning_repair_owed(payload):
            conn.execute("INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?)",
                         (relative, float(payload.get("created_at") or 0), "", version, generation))
        else:
            conn.execute("DELETE FROM entries WHERE path=?", (relative,))

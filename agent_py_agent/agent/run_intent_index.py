"""有界运行意图locator：只记录本事实根内的目录名及原运行身份。"""
from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

from .common import step_looks
from .common.bounded_read import read_at_most
from .common.json_io import locked_json_path, write_private_text_file_atomic_unlocked
from .common.nofollow_fs import open_readonly_file_beneath
from .common.safe_id import safe_id
from .runtime_errors import runtime_error_report
from .user_space import kept_files
from .user_space.kept_file_families import KeptFileFamily, extract_user_owner_root

_LOCATOR_MARKER_FAMILY = KeptFileFamily(
    name="user_runtime_fact_locator",
    scope="user",
    relative_dir=("memory_archive",),
    filename_suffix="runtime_facts_locator.json",
)


# LLM: locator不能提供任意路径；写者与读者都只接受单目录名。
# 函数用途: 验证候选仍位于同一owner或task-local事实根之下。
def _directory(value):
    return isinstance(value, str) and bool(value) and value not in {".", ".."} and "/" not in value and "\\" not in value


# LLM: 查询元数据与事实根并列放在同一owner/task-local的memory_archive内，不污染原有事实目录布局。
# 函数用途: 为同一事实根取得稳定的私有定位页路径，锁文件也留在事实根之外。
def _locator_path(facts_dir: Path) -> Path:
    return facts_dir.parent / f".{facts_dir.name}.latest-run-intent.json"


def _kept_owner_root(facts_dir: Path, *, switch: bool = False) -> Path | None:
    from .user_space.kept_file_families import resolve_kept_path

    split = extract_user_owner_root(facts_dir.parts)
    if split is None or split[1] != ("memory_archive", "runtime_facts"):
        return None
    probe = facts_dir / "run" / "task.json"
    if switch:
        if kept_files.active_ref(probe) is None:
            return None
        return split[0]
    ref = resolve_kept_path(probe)
    if ref is None or not kept_files.is_family_marked(ref.root, ref.family):
        return None
    return split[0]


def _disk_locator_rows(path: Path, limit: int):
    descriptor = open_readonly_file_beneath(path.parent, (path.name,))
    with os.fdopen(descriptor, "rb") as handle:
        data = read_at_most(handle, 262145)
    if len(data) > 262144:
        raise ValueError("run intent locator exceeds byte budget")
    payload = json.loads(data)
    if (not isinstance(payload, dict) or payload.get("schema_version") != "run_intent_locator.v1"
            or not isinstance(payload.get("entries"), list) or len(payload["entries"]) > limit
            or any(not isinstance(row, dict) or not _directory(row.get("directory")) for row in payload["entries"])):
        raise ValueError("invalid run intent locator")
    return payload["entries"]


def _locator_read_error(path: Path, exc):
    error = runtime_error_report(exc, context="run_intent.runtime_fact.read")
    error.update(path=str(path), source_status="unknown",
                 error_code="RUN_INTENT_LOCATOR_MISSING" if isinstance(exc, FileNotFoundError) else "RUN_INTENT_LOCATOR_INVALID")
    return [], [error]


def _read_disk_locator(facts_dir: Path, *, limit: int):
    path = _locator_path(facts_dir)
    try:
        return _disk_locator_rows(path, limit), []
    except (OSError, UnicodeError, ValueError) as exc:
        return _locator_read_error(path, exc)


def _adopt_locator(owner_root: Path, path: Path, limit: int, *, for_write: bool) -> bool:
    name = _LOCATOR_MARKER_FAMILY.name
    found = step_looks.kind(path) is not None
    if found:
        kept_files.look_again(owner_root, name)

    def install(conn, _first, older):
        if not found:
            return
        # 普通 OlderFiles.read 会把整页读入且不保留原 no-follow 读法；登记原身份，仍从原有界文件句柄读取。
        older.note(path)
        try:
            rows = _disk_locator_rows(path, limit)
        except FileNotFoundError:  # absent: 旧页在登记前后被正常收走
            return
        for position, row in enumerate(rows):
            key = row["directory"]
            fields = (str(row.get("request_id") or ""), str(row.get("run_id") or ""), int(row.get("updated_at_ns") or 0))
            added = conn.execute(
                "INSERT OR IGNORE INTO runtime_fact_locators(directory,request_id,run_id,updated_at_ns,publish_order) VALUES (?,?,?,?,?)", (key, *fields, -position),
            )
            if not added.rowcount:
                current = conn.execute("SELECT request_id, run_id, updated_at_ns FROM runtime_fact_locators WHERE directory=?",
                                       (key,)).fetchone()
                if tuple(current) != fields:
                    raise FileExistsError(f"run intent adoption retained 1 conflicting legacy page: {path}")

    return kept_files.adopt_tables(owner_root, name, found=lambda: found, install=install, for_write=for_write)


def _import_legacy_locator_if_present(owner_root: Path, facts_dir: Path, *, limit: int):
    path = _locator_path(facts_dir)
    try:
        _adopt_locator(owner_root, path, limit, for_write=False)
    except (OSError, UnicodeError, ValueError, sqlite3.Error) as exc:
        return _locator_read_error(path, exc)
    if kept_files.is_name_marked(owner_root, _LOCATOR_MARKER_FAMILY.name):
        return _read_db_locator(owner_root, facts_dir, limit=limit)
    return None


def _read_db_locator(owner_root: Path, facts_dir: Path, *, limit: int):
    path = _locator_path(facts_dir)
    try:
        with kept_files._borrow_read_connection(owner_root, "user") as conn:
            ordered = conn.execute("SELECT 1 FROM pragma_table_info('runtime_fact_locators') WHERE name='publish_order'").fetchone()
            raw_rows = conn.execute(
                """SELECT directory, request_id, run_id, updated_at_ns
                     FROM runtime_fact_locators
                 ORDER BY updated_at_ns DESC, """ + ("publish_order DESC, " if ordered else "") + "directory DESC LIMIT ?",
                (limit,),
            ).fetchall()
        entries = []
        for directory, request_id, run_id, updated_at_ns in raw_rows:
            if not _directory(directory):
                raise ValueError("invalid run intent locator")
            entries.append({
                "directory": str(directory),
                "request_id": str(request_id or ""),
                "run_id": str(run_id or ""),
                "updated_at_ns": int(updated_at_ns),
            })
        return entries, []
    except (OSError, sqlite3.Error, ValueError) as exc:
        error = runtime_error_report(exc, context="run_intent.runtime_fact.read")
        error.update(path=str(path), source_status="unknown", error_code="RUN_INTENT_LOCATOR_INVALID")
        return [], [error]


# LLM: 不枚举目录；读取固定私有文件或 runtime.db 有界定位表且有字节预算，缺失、损坏均返回结构化unknown。
# 函数用途: 读取已发布的最近候选页。
def read_locator(facts_dir: Path, *, limit: int):
    owner_root = _kept_owner_root(facts_dir)
    if owner_root is None:
        return _read_disk_locator(facts_dir, limit=limit)
    imported = _import_legacy_locator_if_present(owner_root, facts_dir, limit=limit)
    if imported is not None:
        return imported
    return _read_disk_locator(facts_dir, limit=limit)


# LLM: 原事实已先写入；固定小页在同一事务或locator锁下更新，失败不伪造事实未写入。
# 函数用途: 发布最近运行身份，后续反馈只读取少数精确记录。
def update_locator(
    facts_dir: Path,
    directory: str,
    payload: dict,
    *,
    limit: int,
    durable: bool = True,
    updated_at_ns: int | None = None,
):
    if not _directory(directory):
        raise ValueError("invalid runtime fact directory")
    owner_root = _kept_owner_root(facts_dir, switch=True)
    if owner_root is not None:
        stamp = (
            int(updated_at_ns)
            if updated_at_ns is not None
            else kept_files.stat(facts_dir / directory / "task.json").st_mtime_ns
        )
        wanted = (directory, str(payload.get("request_id") or ""), str(payload.get("run_id") or ""))
        with kept_files.transaction(owner_root, scope="user", durable=durable) as conn:
            _adopt_locator(owner_root, _locator_path(facts_dir), limit, for_write=True)
            newest = conn.execute(
                "SELECT directory, request_id, run_id, updated_at_ns FROM runtime_fact_locators "
                "ORDER BY updated_at_ns DESC, publish_order DESC, directory DESC LIMIT 1"
            ).fetchone()
            if newest is not None and tuple(newest)[:3] == wanted and int(newest[3]) <= stamp:
                return  # 它本来就排在最前面，名单的先后不变；行里记的时间旧一点不影响谁先谁后
            conn.execute(
                """INSERT INTO runtime_fact_locators(directory,request_id,run_id,updated_at_ns,publish_order)
                   VALUES (?,?,?,?,(SELECT COALESCE(MAX(publish_order), 0) + 1 FROM runtime_fact_locators))
                   ON CONFLICT(directory) DO UPDATE SET
                       request_id = excluded.request_id,
                       run_id = excluded.run_id,
                       updated_at_ns = excluded.updated_at_ns, publish_order = excluded.publish_order""",
                (*wanted, stamp),
            )
            conn.execute(
                """DELETE FROM runtime_fact_locators
                    WHERE directory NOT IN (
                        SELECT directory FROM runtime_fact_locators
                        ORDER BY updated_at_ns DESC, publish_order DESC, directory DESC
                        LIMIT ?
                    )""",
                (limit,),
            )
        return

    path = _locator_path(facts_dir)
    with locked_json_path(path):
        rows = _disk_locator_rows(path, limit) if os.path.lexists(path) else []
        stamp = (
            int(updated_at_ns)
            if updated_at_ns is not None
            else (facts_dir / directory / "task.json").stat().st_mtime_ns
        )
        row = {"directory": directory, "request_id": str(payload.get("request_id") or ""),
               "run_id": str(payload.get("run_id") or ""),
               "updated_at_ns": stamp}
        rows = [row, *(old for old in rows if old["directory"] != directory)]
        rows.sort(key=lambda item: item.get("updated_at_ns", 0), reverse=True)
        # durable=False 只跟随非耐久的进度事实（同一可重建投影）；默认耐久不变。
        write_private_text_file_atomic_unlocked(
            path,
            json.dumps({"schema_version": "run_intent_locator.v1", "entries": rows[:limit]}, ensure_ascii=False),
            durable=durable,
        )


# LLM: 只在工具冷装配时迁移可证明完整的微型旧事实集；最多观察B+1目录项，大目录不建不完整locator。
# 函数用途: 接住旧版本少量事实而不把历史枚举放回write_file热miss。
def bootstrap_locator(facts_dir: Path, *, limit: int):
    owner_root = _kept_owner_root(facts_dir, switch=True)
    if owner_root is not None:
        if kept_files.is_family_marked(owner_root, _LOCATOR_MARKER_FAMILY):
            return
        if _import_legacy_locator_if_present(owner_root, facts_dir, limit=limit) is not None:
            return
        if not kept_files.is_writable_process():
            return
        with kept_files._borrow_read_connection(owner_root, "user") as conn:
            kept_rows = conn.execute(
                "SELECT key, mtime_ns FROM kept_files WHERE family='user_runtime_fact_task' LIMIT ?",
                (limit + 1,),
            ).fetchall()
        if not kept_rows or len(kept_rows) > limit:
            return
        parsed_rows = []
        for raw_key, mtime_ns in kept_rows:
            dir_name = str(raw_key).partition("/")[0]
            if _directory(dir_name):
                parsed_rows.append((dir_name, int(mtime_ns)))
        parsed_rows.sort(key=lambda item: item[1], reverse=True)
        def install(conn, first, _older):
            if first:
                conn.executemany(
                    "INSERT OR IGNORE INTO runtime_fact_locators(directory, request_id, run_id, updated_at_ns) "
                    "VALUES (?, '', '', ?)", parsed_rows,
                )

        kept_files.adopt_tables(owner_root, _LOCATOR_MARKER_FAMILY.name, found=lambda: False, install=install)
        return

    if not facts_dir.is_dir() or _locator_path(facts_dir).exists():
        return
    path = _locator_path(facts_dir)
    with locked_json_path(path):
        if path.exists():
            return
        directories = []
        with os.scandir(facts_dir) as iterator:
            for _ in range(limit + 1):
                entry = next(iterator, None)
                if entry is None:
                    break
                directories.append(entry)
        if len(directories) > limit:
            return
        rows = []
        for entry in directories:
            if entry.is_dir(follow_symlinks=False) and _directory(entry.name):
                task = facts_dir / entry.name / "task.json"
                try:
                    stamp = task.stat(follow_symlinks=False)
                except FileNotFoundError:  # absent: legacy task.json removed concurrently before stat
                    continue
                rows.append({"directory": entry.name, "updated_at_ns": stamp.st_mtime_ns})
        rows.sort(key=lambda row: row["updated_at_ns"], reverse=True)
        write_private_text_file_atomic_unlocked(
            path,
            json.dumps({"schema_version": "run_intent_locator.v1", "entries": rows}, ensure_ascii=False),
        )


def _kept_facts_exist(owner_root: Path, facts_dir: Path) -> bool:
    if kept_files.is_family_marked(owner_root, _LOCATOR_MARKER_FAMILY):
        return True
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        has_fact = conn.execute(
            "SELECT 1 FROM kept_files WHERE family='user_runtime_fact_task' LIMIT 1"
        ).fetchone()
    if has_fact is not None:
        return True
    return os.path.lexists(_locator_path(facts_dir)) or facts_dir.exists()


# LLM: 宿主身份仅用于准确定位，不授予额外路径；有身份时绝不退回其他运行的最近意图。
# 函数用途: 返回直接请求目录及可由原run_id匹配的有界候选。
def intent_candidates(facts_dir: Path, *, limit: int, request_id: str = "", run_id: str = ""):
    owner_root = _kept_owner_root(facts_dir)
    if owner_root is not None:
        if not _kept_facts_exist(owner_root, facts_dir):
            return [], []
    elif not facts_dir.exists():
        return [], []
    rows, errors = read_locator(facts_dir, limit=limit)
    names = []
    if request_id:
        names.append(safe_id(request_id, default="run"))
    for row in rows:
        if (
            not request_id and not run_id
            or request_id and row.get("request_id") == request_id
            or run_id and row.get("run_id") == run_id
        ):
            if row["directory"] not in names:
                names.append(row["directory"])
    return [facts_dir / name / "task.json" for name in names[:limit]], errors


def export_runtime_fact_locators(owner_home: Path) -> list[Path]:
    """退回旧版前，把 runtime_fact_locators 表写回 1208 认得的 .runtime_facts.latest-run-intent.json。"""
    owner_root = Path(owner_home).absolute()
    if not kept_files.db_path_for_root(owner_root, "user").exists():
        return []
    with kept_files._borrow_read_connection(owner_root, "user") as conn:
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime_fact_locators' LIMIT 1"
        ).fetchone()
        if has_tbl is None:
            return []
        present = conn.execute(
            "SELECT 1 FROM runtime_fact_locators UNION ALL "
            "SELECT 1 FROM kept_families WHERE family=? AND enabled=1 LIMIT 1",
            (_LOCATOR_MARKER_FAMILY.name,),
        ).fetchone()
    if present is None:
        return []

    facts_dir = owner_root / "memory_archive" / "runtime_facts"
    path = _locator_path(facts_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_json_path(path), kept_files.transaction(owner_root, scope="user", durable=True) as conn:
        rows = conn.execute(
            "SELECT directory, request_id, run_id, updated_at_ns FROM runtime_fact_locators "
            "ORDER BY updated_at_ns DESC, publish_order DESC, directory DESC"
        ).fetchall()
        if not rows and conn.execute(
            "SELECT 1 FROM kept_families WHERE family=? AND enabled=1", (_LOCATOR_MARKER_FAMILY.name,),
        ).fetchone() is None:
            return []
        entries = []
        for directory, request_id, run_id, updated_at_ns in rows:
            if not _directory(directory):
                raise ValueError(f"run intent export retained {len(rows)} rows: invalid directory")
            entries.append({"directory": directory, "request_id": request_id, "run_id": run_id,
                            "updated_at_ns": updated_at_ns})
        if os.path.lexists(path):
            existing, errors = _read_disk_locator(facts_dir, limit=len(entries))
            if errors or existing != entries:
                raise FileExistsError(f"run intent export retained 1 differing locator: {path}")
        else:
            write_private_text_file_atomic_unlocked(
                path, json.dumps({"schema_version": "run_intent_locator.v1", "entries": entries}, ensure_ascii=False),
                durable=True,
            )
        conn.execute("DELETE FROM runtime_fact_locators")
        conn.execute("DELETE FROM kept_families WHERE family=?", (_LOCATOR_MARKER_FAMILY.name,))
        key = kept_files._family_cache_key(owner_root, _LOCATOR_MARKER_FAMILY)
        kept_files.after_commit(owner_root, lambda: kept_files._ENABLED_FAMILIES.discard(key), scope="user")
        kept_files.after_commit(owner_root, lambda: kept_files._CHECKED_LEGACY_FAMILIES.discard(key), scope="user")
    return [path]

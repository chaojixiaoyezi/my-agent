"""调度脚本在隔离副本上持续校验 SQLite 与历史文件。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import ExitStack, closing
from pathlib import Path


def inspect_db(db: sqlite3.Connection, table: str, after: int, stop_at: float, digest) -> tuple[int, int, int]:
    rows = total = 0
    sql = f'SELECT rowid, * FROM "{table}" WHERE rowid > ? ORDER BY rowid'
    with closing(db.execute(sql, (after,))) as cursor:
        while time.monotonic() < stop_at:
            batch = cursor.fetchmany(128)
            if not batch:
                after = 0
                break
            data = repr(batch).encode()
            digest.update(data)
            rows += len(batch)
            total += len(data)
            after = batch[-1][0]
    return rows, total, after


def file_chunks(root: Path):
    while True:
        had_data = False
        for parent, _, files in os.walk(root, followlinks=False):
            for name in files:
                path = Path(parent) / name
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    with path.open('rb') as stream:
                        while chunk := stream.read(1024 * 1024):
                            had_data = True
                            yield chunk
                except FileNotFoundError:
                    continue
        if not had_data:
            return


def inspect_files(stream, stop_at: float, digest) -> int:
    processed = 0
    while time.monotonic() < stop_at:
        chunk = next(stream, None)
        if chunk is None:
            break
        digest.update(chunk)
        processed += len(chunk)
    return processed


def run(root: Path, owner: Path, name: str, seconds: int) -> None:
    started = time.time()
    start_cpu = time.process_time()
    stop_at = time.monotonic() + seconds
    digest = hashlib.sha256()
    rows = sql_bytes = disk_bytes = cycles = 0
    inputs = ((root / 'operations.sqlite', 'tool_operations'), (root / 'records.sqlite', 'records'))
    offsets = dict.fromkeys((table for _, table in inputs), 0)
    inspected_rows = dict.fromkeys(offsets, 0)
    file_inputs = {path: owner / path for path in ('conversations', 'tasks', 'runs')}
    file_inputs['scheduler_history'] = root / 'data/scheduler'
    inspected_files = dict.fromkeys(file_inputs, 0)
    with ExitStack() as stack:
        streams = {label: stack.enter_context(closing(file_chunks(path))) for label, path in file_inputs.items()}
        while time.monotonic() < stop_at:
            for path, table in inputs:
                # 保留表内进度，每片关闭读事务，让宿主并发写入和执行检查点。
                scan_until = min(stop_at, time.monotonic() + 2)
                with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)) as db:
                    count, size, offsets[table] = inspect_db(db, table, offsets[table], scan_until, digest)
                rows += count
                inspected_rows[table] += count
                sql_bytes += size
            for name_key, stream in streams.items():
                count = inspect_files(stream, min(stop_at, time.monotonic() + 1), digest)
                disk_bytes += count
                inspected_files[name_key] += count
            cycles += 1
    receipt = {
        'name': name, 'started_at': started, 'finished_at': time.time(),
        'cpu_seconds': time.process_time() - start_cpu,
        'duration_seconds': seconds, 'rows': rows, 'sql_bytes': sql_bytes,
        'file_bytes': disk_bytes, 'cycles': cycles, 'sha256': digest.hexdigest(),
        'db_rows_by_family': inspected_rows, 'file_bytes_by_family': inspected_files,
    }
    if not rows or not disk_bytes:
        raise RuntimeError('作业未完成真实 SQLite 或历史文件读取')
    # 原脚本执行器将结构化 stdout 持久化为本次 scheduler run 的终态回执。
    print(json.dumps(receipt))


if __name__ == '__main__':
    inputs = json.loads(os.environ['MY_AGENT_SCRIPT_INPUT_JSON'])
    run(Path(inputs['data_root']), Path(inputs['owner_root']), inputs['name'], int(inputs['seconds']))

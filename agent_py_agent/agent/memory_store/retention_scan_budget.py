# LLM: 仅提供可选扫描预算及续点存取合同；是否启用、持有何锁和何时提交由原留存服务决定。
# 模块用途: 为后续留存扫描提供条目、字节、时间计量与私有游标持久化。
from __future__ import annotations

import math
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from ..settings.defaults import (
    DEFAULT_RETENTION_SCAN_SLICE_BYTES,
    DEFAULT_RETENTION_SCAN_SLICE_ENTRIES,
    DEFAULT_RETENTION_SCAN_SLICE_MS,
)

# 留存扫描单片最多解析的候选条数。
RETENTION_SCAN_SLICE_ENTRIES = DEFAULT_RETENTION_SCAN_SLICE_ENTRIES
# 留存扫描单片最多读取的字节数。
RETENTION_SCAN_SLICE_BYTES = DEFAULT_RETENTION_SCAN_SLICE_BYTES
# 留存扫描单片墙钟预算毫秒数，目录枚举计入。
RETENTION_SCAN_SLICE_MS = DEFAULT_RETENTION_SCAN_SLICE_MS


# LLM: 可变计量只属于本次扫描；不在构造时读取文件或启用维护。
# 类用途: 累计本片扫描消耗并检查三个预算上界。
@dataclass
class RetentionScanBudget:
    max_entries: int
    max_bytes: int
    deadline: float
    entries: int = 0
    size: int = 0

    # LLM: 消耗只能单调增加，负数或布尔输入不能恢复已用预算。
    # 函数用途: 累加本次读取的条目数与字节数。
    def charge(self, *, entries: int = 0, size: int = 0) -> None:
        if type(entries) is not int or entries < 0 or type(size) is not int or size < 0:
            raise ValueError("invalid_retention_scan_charge")
        self.entries += entries
        self.size += size

    # LLM: 任一维度到达上限即停止，时间使用单调时钟而非策略墙钟。
    # 函数用途: 判断本片扫描是否应当暂停。
    def exhausted(self) -> bool:
        return (
            self.entries >= self.max_entries
            or self.size >= self.max_bytes
            or time.monotonic() >= self.deadline
        )

    # LLM: 每次调用读取可选已解析config并创建独立计量；拒绝非法或无界预算，不读写游标、不启用维护。
    # 函数用途: 使用当前配置或原默认值构造一片扫描预算。
    @classmethod
    def default(cls, config: object = None) -> RetentionScanBudget:
        entries = getattr(config, "retention_scan_slice_entries", RETENTION_SCAN_SLICE_ENTRIES)
        size = getattr(config, "retention_scan_slice_bytes", RETENTION_SCAN_SLICE_BYTES)
        milliseconds = getattr(config, "retention_scan_slice_ms", RETENTION_SCAN_SLICE_MS)
        if (type(entries) is not int or entries <= 0 or type(size) is not int or size <= 0
                or type(milliseconds) not in (int, float)):
            raise ValueError("invalid_retention_scan_budget")
        try:
            duration = float(milliseconds)
        except OverflowError as exc:
            raise ValueError("invalid_retention_scan_budget") from exc
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("invalid_retention_scan_budget")
        return cls(
            entries,
            size,
            time.monotonic() + duration / 1000,
        )


# LLM: 缺失、非法、过深JSON或不可读游标均从空续点重扫，不把坏字段伪造为已完成。
# 函数用途: 只读加载所有者的留存扫描续点。
class _LoadedCursor(dict):
    """独立调用 load → 修改 → save 时也保留读到的前像，不影响 JSON 形状。"""

    def __init__(self, root, snapshot, payload):
        super().__init__(payload)
        self.owner_root = root
        self.snapshot = snapshot


# 只在原游标提交门内落本片完成的页。计划预览和执行复查都不写个人库。
pin_pages = ContextVar("pin_pages", default=None)


@contextmanager
def cursor_pass(home):
    from ..user_space import CoreStateIO

    path = Path(home.owner_data_dir) / "retention_scan_cursor.json"
    pending = SimpleNamespace(root=Path(home.owner_home_dir), rows=[], retire=False)
    with CoreStateIO.cursor.scope(path) as scope, pin_pages.set(pending):
        yield scope


def load_scan_cursor(home) -> dict:
    from ..common.json_io import read_json_object_report
    from ..user_space import CoreStateIO

    path = Path(home.owner_data_dir) / "retention_scan_cursor.json"
    current = CoreStateIO.cursor.route(path)
    if current.require_route():
        snapshot = current.snapshot()
        payload = snapshot.payload(current.domain)
        if current.scoped:
            return payload
        return _LoadedCursor(current.root, snapshot, payload)
    try:
        report = read_json_object_report(path, context="retention_scan_budget.cursor")
    except (OSError, ValueError, RecursionError):
        return {}
    return report.payload if report.load_error is None else {}


# LLM: 沿用私有原子 JSON 写者；调用者负责在原留存锁或协调器提交门内调用。
# 函数用途: 原子保存本片执行后生成的扫描续点。
def save_scan_cursor(home, cursor: dict) -> None:
    from ..common.json_io import write_private_json_file_atomic_unlocked
    from ..user_space import CoreStateIO

    if not isinstance(cursor, dict):
        raise ValueError("invalid_retention_scan_cursor")
    path = Path(home.owner_data_dir) / "retention_scan_cursor.json"
    pending = pin_pages.get()
    if pending is not None and pending.root == Path(home.owner_home_dir) and (pending.rows or pending.retire):
        from ..user_space import kept_files

        # 续点只占一套页号。掉电时多写的页仍须匹配同一轮、同一来源和紧邻的前缀。
        with kept_files.transaction(Path(home.owner_home_dir), scope="user", durable=False) as db:
            db.execute("CREATE TABLE IF NOT EXISTS retention_pin_steps("
                       "slot INTEGER PRIMARY KEY, source BLOB, digest BLOB, page BLOB)")
            db.executemany("INSERT OR REPLACE INTO retention_pin_steps VALUES (?,?,?,?)", pending.rows)
            if pending.retire:
                db.execute("DELETE FROM retention_pin_steps WHERE slot IN (SELECT slot FROM retention_pin_steps ORDER BY slot DESC LIMIT ?)", (RETENTION_SCAN_SLICE_ENTRIES,))
        pending.rows.clear()
        pending.retire = False
    with CoreStateIO.cursor.writer(path) as current:
        if not current.moved:
            write_private_json_file_atomic_unlocked(path, cursor)
        else:
            if isinstance(cursor, _LoadedCursor):
                if current.root != cursor.owner_root:
                    raise ValueError("RETENTION_CURSOR_OWNER_CHANGED")
                current.first = cursor.snapshot
            if current.first is None:
                # 没有提交前像的独立写入仅补交指定项，不能据缺席清除其他键。
                cursor = {**current.snapshot().payload(current.domain), **cursor}
            current.publish(cursor)

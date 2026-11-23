"""修正后的 B5 容量拒绝探针（只供测试与压测；S0-6 / N14）。

B5 原探针把账本的 cached 计数当作闲置，可条目在借出期间就已登记为 cached；等待队列也只按库路径计。这里改用
与 /status health 段相同的口径：idle = 已缓存且未借出、未关闭；in_use 含池外受管连接；等待队列按 (path, lane) 计。

拒绝方可能正持有池注册表锁，探针不在它的线程里取任何锁：拒绝时只把 (原因, 票据) 放进队列，由后台分类线程随即
读取连接状态，把被占的额度拆成 in_use / idle / closing / bare（只有容量预约、尚无物理连接），按占比最大的一类
计数（并列记 equal）。库级拒绝看该库，进程级与 FD 拒绝看全进程。结果写成 JSON。
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter, deque
from pathlib import Path

# 结果文件的最短重写间隔（秒）。
_WRITE_INTERVAL_SECONDS = 0.5
# 结果里保留的最近拒绝条数。
_RECENT_COUNT = 20
_SHARES = ("in_use", "idle", "closing", "bare")


class CapacityRefusalProbe:
    """包住进程级容量账本的 reserve；调用方负责在测试结束时恢复原方法。"""

    def __init__(self, out_path):
        from agent_py_agent.agent.io import sqlite_pool

        self._pool = sqlite_pool
        self._out = Path(out_path)
        self._pending: deque = deque()
        self._wake, self._stop = threading.Event(), threading.Event()
        self._original = sqlite_pool._CAPACITY.reserve
        self.totals = {"refusals": 0, "by_reason": Counter(), "by_dominant": Counter(), "by_db_lane": Counter()}
        self.recent: deque = deque(maxlen=_RECENT_COUNT)
        sqlite_pool._CAPACITY.reserve = self._reserve
        self._thread = threading.Thread(target=self._loop, name="capacity-refusal-probe", daemon=True)
        self._thread.start()

    def _reserve(self, ticket, db_limit, process_limit, source_limit):
        refusal = self._original(ticket, db_limit, process_limit, source_limit)
        if refusal:
            self._pending.append((refusal, ticket.backend, ticket.database, ticket.lane))
            self._wake.set()
        return refusal

    def _occupancy(self, rows, reason, backend, database):
        if backend == "sqlite" and reason.endswith("_capacity_database"):
            scope = [rows[str(database)]] if str(database) in rows else []
        else:
            scope = list(rows.values())
        share = {name: sum(row[name] for row in scope) for name in ("in_use", "idle", "closing")}
        share["bare"] = max(0, sum(row["reserved"] for row in scope) - sum(share.values()))
        return share

    def _classify(self, batch):
        rows = self._pool.sqlite_health_snapshot()["by_db"]
        ledger = self._pool._CAPACITY
        for reason, backend, database, lane in batch:
            share = self._occupancy(rows, reason, backend, database)
            top = max(share.values())
            leaders = [name for name in _SHARES if share[name] == top]
            dominant = "none" if not top else leaders[0] if len(leaders) == 1 else "equal"
            with ledger.lock:
                queued = len(ledger.waiters.get((database, lane), ()))
            label = f"{os.path.basename(str(database))}:{lane}"
            self.totals["refusals"] += 1
            self.totals["by_reason"][reason] += 1
            self.totals["by_dominant"][dominant] += 1
            self.totals["by_db_lane"][label] += 1
            self.recent.append({"reason": reason, "db_lane": label, "dominant": dominant, "occupancy": share,
                                "queued_same_lane": queued})

    def _write(self):
        payload = {key: dict(value) if isinstance(value, Counter) else value for key, value in self.totals.items()}
        payload["recent"] = list(self.recent)
        temporary = self._out.with_name(self._out.name + ".tmp")
        temporary.write_text(json.dumps(payload, sort_keys=True))
        os.replace(temporary, self._out)

    def _drain(self) -> bool:
        batch = []
        while self._pending:
            batch.append(self._pending.popleft())
        if batch:
            self._classify(batch)
        return bool(batch)

    def _loop(self):
        dirty, written_at = False, 0.0
        while not self._stop.is_set():
            self._wake.wait(_WRITE_INTERVAL_SECONDS)
            self._wake.clear()
            dirty |= self._drain()
            if dirty and time.monotonic() - written_at >= _WRITE_INTERVAL_SECONDS:
                self._write()
                dirty, written_at = False, time.monotonic()
        self._drain()
        self._write()

    # 函数用途: 停止分类线程并写出最终结果（不恢复 reserve，由调用方恢复）。
    def close(self):
        self._stop.set()
        self._wake.set()
        self._thread.join(10)

from __future__ import annotations

# LLM: 常开的轻量健康观测（S0-5）：写方只改本线程自己的计数格，不取共享锁；读方合并各线程格子（读时合并）。
#   free-threaded 下共享计数器会让多核争同一缓存行，所以每线程一格。线程退出后它的格子不再变化，
#   读方（或新格子登记时）把死线程的格子并入“已退役”累计后丢弃，线程反复新建时格子数不会无限增长。
#   直方图按 2 的幂分桶（微秒），p50/p99 取所在桶的上界，宁高勿低。
#   只计量，不改变任何业务判定；ID 不进入标签。标签是固定的小集合（车道、来源、库文件名），
#   直方图另设标签数上限，超出部分并入 other。
#   与 observability.metrics（每指标一把锁的 Prometheus 文本暴露）不同，这里专供热路径，写方无锁。
#   实测（3.14.10t，GIL 关闭）：单线程 add 约 70–90 ns；但多线程同时打同一指标时，指标对象与 threading.local
#   的引用计数仍在核间来回（8 线程约 1.2 µs/次），所以只在每次借连接、每次唤醒这类低频点计量，不按行、不按字节。
#   时钟在导入时绑定原函数：被测代码常把 time.monotonic / time.time 换成有限序列替身，计量不能消费它。
# 模块用途: 进程内的分片计数器、延迟直方图与维护域进展账，供 /status 的 health 段读取。
import os
import threading
import weakref
from collections import deque
from collections.abc import Callable
from time import monotonic as _monotonic
from time import thread_time_ns as _thread_time_ns
from time import time as _wall_time

# 直方图桶数：2 的幂微秒桶覆盖 1 µs 到约 1.1 小时，再往上计入最后一桶。
_HISTOGRAM_BUCKET_COUNT = 32
# 单个直方图允许的不同标签数上限，超出的标签并入 other。
_HISTOGRAM_LABEL_MAX_COUNT = 32
# 登记新线程格子时，已登记格子数超过这个值就先清退死线程的格子。
_SHARD_FOLD_THRESHOLD_COUNT = 64
# 每个维护域保留的不同推迟原因数上限，超出的原因并入 other。
_MAINTENANCE_REASON_MAX_COUNT = 16
# 维护域 oldest_due 取这段时间内报告过的最大值（秒），过期后由新报告覆盖。
MAINTENANCE_DUE_WINDOW_SECONDS = 900.0
# 超出标签上限的标签统一并入的名字。
OVERFLOW_LABEL = "other"
# 线程出生速率的尾随窗口（秒）：速率取不晚于这段时间之前的最近样本到当前读数的平均。
_BIRTH_RATE_WINDOW_SECONDS = 60.0
# 线程出生速率的取样间隔（秒）：同一间隔内的多次读取共用一个样本，样本数因此有上界。
_BIRTH_RATE_SAMPLE_INTERVAL_SECONDS = 1.0

_REGISTRY_LOCK = threading.Lock()


def _thread_dead(reference) -> bool:
    thread = reference()
    return thread is None or not thread.is_alive()


# 类用途: 分片指标的公共部分：每线程格子登记、死线程格子并入已退役累计、读时合并。
class _ShardedMetric:
    def __init__(self, name: str):
        self.name = name
        self._local = threading.local()
        self._shards: list[tuple[weakref.ref, dict]] = []
        self._retired: dict = {}

    def _cells(self) -> dict:
        cells = getattr(self._local, "cells", None)
        if cells is None:
            cells = self._local.cells = {}
            with _REGISTRY_LOCK:
                if len(self._shards) >= _SHARD_FOLD_THRESHOLD_COUNT:
                    self._fold_dead_locked()
                self._shards.append((weakref.ref(threading.current_thread()), cells))
        return cells

    # LLM: 调用方持 _REGISTRY_LOCK；线程已退出时它的格子不会再写，复制一次即是终值。
    def _fold_dead_locked(self) -> None:
        live = []
        for reference, cells in self._shards:
            if _thread_dead(reference):
                self._merge(self._retired, cells.copy())
            else:
                live.append((reference, cells))
        self._shards = live

    def _merge(self, totals: dict, cells: dict) -> None:
        raise NotImplementedError

    def _merged(self) -> dict:
        with _REGISTRY_LOCK:
            self._fold_dead_locked()
            shards = [cells for _reference, cells in self._shards]
            totals: dict = {}
            self._merge(totals, self._retired)
        for cells in shards:
            # dict.copy 在 free-threaded 下持对象临界区，得到一致的副本；直接迭代可能撞上本线程新增标签。
            self._merge(totals, cells.copy())
        return totals


# 类用途: 按标签分组的单调计数器；add 只写本线程的格子。
class ShardedCounter(_ShardedMetric):
    def add(self, label: str = "", amount: int = 1) -> None:
        cells = self._cells()
        cells[label] = cells.get(label, 0) + amount

    def _merge(self, totals: dict, cells: dict) -> None:
        for label, value in cells.items():
            totals[label] = totals.get(label, 0) + value

    # 函数用途: 合并各线程格子，返回 {标签: 总数}。
    def snapshot(self) -> dict[str, int]:
        return dict(sorted(self._merged().items()))


def _bucket(seconds: float) -> int:
    micros = int(seconds * 1_000_000)
    return min(_HISTOGRAM_BUCKET_COUNT - 1, max(0, micros.bit_length()))


# 类用途: 按标签分组的延迟直方图（2 的幂微秒桶），observe 只写本线程的格子；标签数有上限。
class ShardedHistogram(_ShardedMetric):
    def __init__(self, name: str, *, max_labels: int = _HISTOGRAM_LABEL_MAX_COUNT):
        super().__init__(name)
        self._max_labels = max_labels
        self._labels: set[str] = set()

    def observe(self, seconds: float, label: str = "") -> None:
        cells = self._cells()
        row = cells.get(label)
        if row is None:
            row = self._new_row(cells, label)
        seconds = max(0.0, seconds)
        row[_bucket(seconds)] += 1
        micros = int(seconds * 1_000_000)
        if micros > row[_HISTOGRAM_BUCKET_COUNT]:
            row[_HISTOGRAM_BUCKET_COUNT] = micros

    # LLM: 只在本线程第一次见到某标签时取锁；超出上限的标签每次都走这里并入 other（只发生在慢路径）。
    def _new_row(self, cells: dict, label: str) -> list[int]:
        with _REGISTRY_LOCK:
            if label not in self._labels:
                if len(self._labels) < self._max_labels:
                    self._labels.add(label)
                else:
                    label = OVERFLOW_LABEL
        row = cells.get(label)
        if row is None:
            row = cells[label] = [0] * (_HISTOGRAM_BUCKET_COUNT + 1)
        return row

    def _merge(self, totals: dict, cells: dict) -> None:
        for label, row in cells.items():
            row = list(row)
            total = totals.get(label)
            if total is None:
                totals[label] = row
                continue
            for index in range(_HISTOGRAM_BUCKET_COUNT):
                total[index] += row[index]
            total[_HISTOGRAM_BUCKET_COUNT] = max(total[_HISTOGRAM_BUCKET_COUNT], row[_HISTOGRAM_BUCKET_COUNT])

    # 函数用途: 合并各线程格子，返回 {标签: {count, p50_ms, p99_ms, max_ms}}。
    def snapshot(self) -> dict[str, dict]:
        return {label: _summary(row) for label, row in sorted(self._merged().items())}


def _quantile_ms(row: list[int], count: int, fraction: float) -> float:
    target, running = max(1, int(count * fraction + 0.999999)), 0
    for index in range(_HISTOGRAM_BUCKET_COUNT):
        running += row[index]
        if running >= target:
            return round((1 << index) / 1000.0, 3)
    return round((1 << (_HISTOGRAM_BUCKET_COUNT - 1)) / 1000.0, 3)


def _summary(row: list[int]) -> dict:
    count = sum(row[:_HISTOGRAM_BUCKET_COUNT])
    if not count:
        return {"count": 0, "p50_ms": None, "p99_ms": None, "max_ms": None}
    return {"count": count, "p50_ms": _quantile_ms(row, count, 0.50), "p99_ms": _quantile_ms(row, count, 0.99),
            "max_ms": round(row[_HISTOGRAM_BUCKET_COUNT] / 1000.0, 3)}


# 最近窗口直方图默认的时间槽数：窗口按槽轮转，读方只合并仍在窗口内的槽（实际覆盖 (槽数-1)/槽数 到 1 个窗口长）。
WINDOWED_HISTOGRAM_SLOT_COUNT = 6
_EMPTY_WINDOW_SLOT = (0,) * (_HISTOGRAM_BUCKET_COUNT + 1)


# 类用途: 最近窗口直方图里一个标签的行：固定个数的时间槽（每槽 2 的幂微秒桶加最大值）、各槽所属时段号与累计次数。
class _WindowRow:
    __slots__ = ("lock", "epochs", "slots", "total")

    # LLM: 所有槽一次建好，之后只就地清零复用，写路径不再分配对象。
    # 函数用途: 建一行空的时间槽。
    def __init__(self, slot_count: int):
        self.lock = threading.Lock()
        self.epochs = [-1] * slot_count
        self.slots = [list(_EMPTY_WINDOW_SLOT) for _ in range(slot_count)]
        self.total = 0


# LLM: S5-5：每标签一把短锁（不同车道或不同库互不争锁），锁内只改当前槽的一个桶、最大值与累计数；
#   槽号 = 单调秒 // 槽宽，写到旧时段的槽时就地清零复用，内存只随标签数增长，标签数有上限。
#   读方先在各行锁内复制仍在窗口内的槽，合并与分位数在锁外算：成本 O(标签 × 槽 × 桶)，与线程数无关。
#   表满时新标签替换一个窗口内已无样本的行（其累计数随之丢弃），没有空闲行才并入 other。
#   与 ShardedHistogram（每线程格子、自启动累计）互补：这里给“最近窗口”的 p50/p95，读成本不随线程数增长。
# 类用途: 按标签分组、按时间槽轮转的最近窗口延迟直方图（分位数取桶上界并以最大值封顶）与累计次数。
class WindowedHistogram:
    # 函数用途: 设定名称、窗口秒数、槽数与标签上限。
    def __init__(self, name: str, *, window_seconds: float, slot_count: int = WINDOWED_HISTOGRAM_SLOT_COUNT,
                 max_labels: int = _HISTOGRAM_LABEL_MAX_COUNT):
        self.name = name
        self.window_seconds = float(window_seconds)
        self._slot_count = slot_count
        self._slot_seconds = self.window_seconds / slot_count
        self._max_labels = max_labels
        self._lock = threading.Lock()
        self._rows: dict[str, _WindowRow] = {}
        # B5B：表满且扫不到空闲行时记下的时段号；同一时段内各行时段号只增不减，不会出现新的空闲行，新标签直接并入 other。
        self._full_epoch: int | None = None

    # LLM: 热路径：一次字典读、一次取时钟、一把本标签短锁；now 只给测试注入。比当前槽更新的时段已占用该槽时
    #   （跨槽边界的迟到样本），样本只计入累计数，不覆盖新时段。
    # 函数用途: 把一次延迟样本记入该标签的当前时间槽。
    def observe(self, seconds: float, label: str = "", *, now: float | None = None) -> None:
        epoch = int((_monotonic() if now is None else now) // self._slot_seconds)
        row = self._rows.get(label)
        if row is None:
            row = self._new_row(label, epoch)
        index = epoch % self._slot_count
        micros = int(seconds * 1_000_000) if seconds > 0 else 0
        bucket = min(_HISTOGRAM_BUCKET_COUNT - 1, micros.bit_length())
        with row.lock:
            row.total += 1
            stored = row.epochs[index]
            if stored > epoch:
                return
            slot = row.slots[index]
            if stored != epoch:
                slot[:] = _EMPTY_WINDOW_SLOT
                row.epochs[index] = epoch
            slot[bucket] += 1
            if micros > slot[_HISTOGRAM_BUCKET_COUNT]:
                slot[_HISTOGRAM_BUCKET_COUNT] = micros

    # LLM: 只在第一次见到标签时取登记锁（慢路径）；表满时扫一遍找窗口内已无样本的行替换，读其时段号不取行锁
    #   （最坏只丢一个恰好同时写入的样本）。B5B：本时段已确认表满且无空闲行时，新标签不取锁、不扫表，直接并入 other；
    #   新行建好就把当前槽记为本时段，并发的另一个新标签不会在它第一次写入前把它当空闲行换掉。
    # 函数用途: 为新标签建行；表满时替换空闲行，否则并入 other。
    def _new_row(self, label: str, epoch: int) -> _WindowRow:
        if self._full_epoch == epoch:
            row = self._rows.get(OVERFLOW_LABEL)
            if row is not None:
                return row
        with self._lock:
            row = self._rows.get(label)
            if row is not None:
                return row
            if len(self._rows) >= self._max_labels:
                oldest = epoch - self._slot_count + 1
                idle = next((name for name, candidate in self._rows.items()
                             if name != OVERFLOW_LABEL and max(candidate.epochs) < oldest), None)
                if idle is not None:
                    del self._rows[idle]
                else:
                    self._full_epoch = epoch
                    label = OVERFLOW_LABEL
                    row = self._rows.get(label)
                    if row is not None:
                        return row
            row = self._rows[label] = _WindowRow(self._slot_count)
            row.epochs[epoch % self._slot_count] = epoch
            return row

    # LLM: labels 里未出现过的标签给空行，方便固定集合（车道）总是成套展示；now 只给测试注入。
    # 函数用途: 返回 {标签: {total, count, p50_ms, p95_ms, max_ms}}；count 与分位数只含最近窗口内的样本，total 为累计。
    def snapshot(self, *, labels=(), now: float | None = None) -> dict[str, dict]:
        current = int((_monotonic() if now is None else now) // self._slot_seconds)
        oldest = current - self._slot_count + 1
        with self._lock:
            rows = sorted(self._rows.items())
        result = {label: {"total": 0, **_window_summary(list(_EMPTY_WINDOW_SLOT))} for label in labels}
        for label, row in rows:
            with row.lock:
                total = row.total
                live = [slot[:] for epoch, slot in zip(row.epochs, row.slots, strict=True) if oldest <= epoch <= current]
            merged = list(_EMPTY_WINDOW_SLOT)
            for slot in live:
                for index in range(_HISTOGRAM_BUCKET_COUNT):
                    merged[index] += slot[index]
                merged[_HISTOGRAM_BUCKET_COUNT] = max(merged[_HISTOGRAM_BUCKET_COUNT], slot[_HISTOGRAM_BUCKET_COUNT])
            result[label] = {"total": total, **_window_summary(merged)}
        return result


# 函数用途: 把一行合并后的窗口桶换成 {count, p50_ms, p95_ms, max_ms}；分位数取桶上界，但不超过窗口内最大值。
def _window_summary(row: list[int]) -> dict:
    count = sum(row[:_HISTOGRAM_BUCKET_COUNT])
    if not count:
        return {"count": 0, "p50_ms": None, "p95_ms": None, "max_ms": None}
    top = round(row[_HISTOGRAM_BUCKET_COUNT] / 1000.0, 3)
    return {"count": count, "p50_ms": min(_quantile_ms(row, count, 0.50), top),
            "p95_ms": min(_quantile_ms(row, count, 0.95), top), "max_ms": top}


# 函数用途: 返回库的种类标签（文件名，不含目录），供直方图按库分组；同名库（各 owner 的 local.db）合为一类。
def db_kind(path: object) -> str:
    return os.path.basename(str(path)) or "unknown"


# SQLite 连接准入排队等待（fifo_turn 从入队到离队，含被拒），标签为“车道:库文件名”。
SQLITE_WAIT = ShardedHistogram("sqlite_wait")
# SQLite 写事务开启等待（进程内写锁 + 借连接 + BEGIN IMMEDIATE，含失败），标签为库文件名。
SQLITE_WRITE_WAIT = ShardedHistogram("sqlite_write_wait")
# 每库写等待最近窗口的秒数（S5-10）：/status 按物理库给出这段时间内的写等待与写持有分布。
SQLITE_DB_WRITE_WINDOW_SECONDS = 60.0
# 每库写窗口最多同时跟踪的物理库数；表满时替换整个窗口内没有写入的库，没有才并入 other。
SQLITE_DB_WRITE_WINDOW_DB_MAX_COUNT = 64
# SQLite 写等待（S5-10）：每个物理库（键为绝对路径；/status 只给文件名加摘要）从请求写权到拿到写权的时长，最近窗口。
#   运行库为 BEGIN IMMEDIATE（含失败）；私有投影库为跨进程投影锁加打开（BEGIN 在锁内）；入站账本为准入的 BEGIN IMMEDIATE。
SQLITE_DB_WRITE_WAIT = WindowedHistogram("sqlite_db_write_wait", window_seconds=SQLITE_DB_WRITE_WINDOW_SECONDS,
                                         max_labels=SQLITE_DB_WRITE_WINDOW_DB_MAX_COUNT)
# SQLite 写持有（S5-10）：同一物理库从拿到写权到提交结束的时长，最近窗口；只在提交点能廉价界定的写路径上记（私有投影库）。
SQLITE_DB_WRITE_HOLD = WindowedHistogram("sqlite_db_write_hold", window_seconds=SQLITE_DB_WRITE_WINDOW_SECONDS,
                                         max_labels=SQLITE_DB_WRITE_WINDOW_DB_MAX_COUNT)
# 专门测每库进程内写锁，沿用原窗口和库标签上限。未获锁的尝试不产生持有样本。
SQLITE_WRITER_GUARD_WAIT = WindowedHistogram("sqlite_writer_guard_wait", window_seconds=SQLITE_DB_WRITE_WINDOW_SECONDS,
                                            max_labels=SQLITE_DB_WRITE_WINDOW_DB_MAX_COUNT)
SQLITE_WRITER_GUARD_HOLD = WindowedHistogram("sqlite_writer_guard_hold", window_seconds=SQLITE_DB_WRITE_WINDOW_SECONDS,
                                            max_labels=SQLITE_DB_WRITE_WINDOW_DB_MAX_COUNT)
SQLITE_WRITER_GUARD_REFUSED = WindowedHistogram("sqlite_writer_guard_refused", window_seconds=SQLITE_DB_WRITE_WINDOW_SECONDS,
                                               max_labels=SQLITE_DB_WRITE_WINDOW_DB_MAX_COUNT)
# SQLite 连接准入（S3-4）：attempt_refused:<原因> 按次计；排队后 waited_admitted / waited_refused；
#   事务内跳过等待 skipped_in_transaction；事务内仍进入等待 wait_in_transaction（断言，应恒为 0）。
SQLITE_ADMISSION = ShardedCounter("sqlite_admission")
# SQLite 容量账本锁的持有时长（S3-5），按操作分组：reserve（一次判定与记账）、release（归还与定向唤醒）。
SQLITE_LEDGER_HOLD = ShardedHistogram("sqlite_ledger_hold")
# 同一持锁窗口里本线程的 CPU 时长（S3-11e），标签同上，按 1/N 次持锁采样：墙钟远大于它说明持锁时被抢占或被
#   别的线程的 STW 回收停住，两者相近说明是锁内工作本身。
SQLITE_LEDGER_HOLD_CPU = ShardedHistogram("sqlite_ledger_hold_cpu")
# HTTP 车道排队等待的最近窗口秒数（S5-5）：/status 的 p50/p95/max 只看这段时间内出队的请求。
HTTP_LANE_WAIT_WINDOW_SECONDS = 60.0
# HTTP 车道排队等待（S5-5）：从进入车道执行器队列到出队（开工或排队过期），按车道分组，最近窗口。
HTTP_LANE_WAIT = WindowedHistogram("http_lane_wait", window_seconds=HTTP_LANE_WAIT_WINDOW_SECONDS)
# HTTP 车道事件（S5-5）：<车道>:expired 排队超过期限回 503；<车道>:rejected 车道席位已满、未入队即回 503。
HTTP_LANE_EVENTS = ShardedCounter("http_lane_events")
# 停泊长轮询每次被唤醒的来源：change / timeout / disconnect / data（停泊期间客户端又发来字节，提前恢复）/ idle（一批补查里没有任何连接就绪）。
PARKED_WAKES = ShardedCounter("http_parked_wakes")
# 提示批次按正本线程范围或 owner 范围计数，独立于唤醒结果。
PARKED_NOTICE_HINTS = ShardedCounter("http_parked_notice_hints")
# 经 threading.Thread.start 出生的线程数（只在 Gateway 进程安装计数）。
THREAD_STARTS = ShardedCounter("thread_starts")
# owner 级存储维护整体推迟的原因（例如保留策略不安全、协调者协议未就绪），按原因计数。
MAINTENANCE_OWNER_DEFERRED = ShardedCounter("maintenance_owner_deferred")
# 终态收尾的结果（S1-3）：期限内结清、登记 due 的各种结果、定向收尾的结清/重试/转毒，按结果计数。
TERMINAL_CLOSEOUT = ShardedCounter("terminal_closeout")
# 停止操作的收敛结果（S1-4）：首次执行、重试与后台车道各自收成的回执状态，以及重跑与义务登记，按结果计数。
STOP_CONVERGENCE = ShardedCounter("stop_convergence")
# 子进程准入结果计数（S7-3）：标签为固定小集合 <kind>:<outcome>（不含 owner 身份）。
SUBPROCESS_ADMISSION = ShardedCounter("subprocess_admission")
# 子进程准入排队等待最近窗口的秒数（S7-3）：/status 仅统计这段窗口内的排队分布。
SUBPROCESS_ADMISSION_WAIT_WINDOW_SECONDS = 60.0
# 子进程准入排队等待时长（S7-3）：按子进程类别记录最近窗口内的排队等待分布。
SUBPROCESS_ADMISSION_WAIT = WindowedHistogram(
    "subprocess_admission_wait",
    window_seconds=SUBPROCESS_ADMISSION_WAIT_WINDOW_SECONDS,
)

_THREAD_COUNTER_STATE = {"installed": False}


# 函数用途: 计量用的单调时钟（导入时绑定的原函数）。
def monotonic() -> float:
    return _monotonic()


# LLM: S3-11e：macOS 上是一次 mach 调用（约 0.2–0.7 µs，比 monotonic 贵一个数量级），热路径只在采样点调用。
# 函数用途: 计量用的本线程 CPU 时钟（纳秒，导入时绑定的原函数）。
def thread_time_ns() -> int:
    return _thread_time_ns()


# LLM: 只包一层计数后调用原 start，不改线程语义；幂等，只在 Gateway 进程启动时安装。
# 函数用途: 统计进程内经 threading.Thread.start 出生的线程数，供线程出生率观察。
def install_thread_start_counter() -> None:
    with _REGISTRY_LOCK:
        if _THREAD_COUNTER_STATE["installed"]:
            return
        _THREAD_COUNTER_STATE["installed"] = True
        original = threading.Thread.start

        def start(self, *args, **kwargs):
            THREAD_STARTS.add()
            return original(self, *args, **kwargs)

        start.__wrapped__ = original
        threading.Thread.start = start


# LLM: 出生速率只在读方取样（/status 的 health 段），写路径（Thread.start）不计时、不加锁。旧实现每次读都把“上次读数”
#   换成本次，多个读方（多个 TUI 同时看 /status）交替读时，后一个读方拿到的是两次读之间几毫秒的速率或 None，
#   同一时刻不同读方看到的数不一致。现在保留一个尾随样本窗口：同一秒内只记一个样本，样本数有上界（约窗口秒数）；
#   速率取“不晚于窗口起点的最近样本（没有就取最早样本）”到本次读数的平均，所以同一时刻的多次读取结果相同。
#   读得稀疏时窗口自然变长，等价于旧的“距上次读取”语义。改动同步 test_wb_p5_births_rate。
# 函数用途: 按尾随窗口计算每分钟的线程出生数，多读方幂等。
class _RateWindow:
    """尾随窗口内的出生速率：读方取样，同一秒内只记一个样本，速率按窗口起点样本计算。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._samples: deque[tuple[float, int]] = deque()

    def rate_per_minute(self, total: int) -> float | None:
        now = _monotonic()
        with self._lock:
            samples = self._samples
            if not samples or now - samples[-1][0] >= _BIRTH_RATE_SAMPLE_INTERVAL_SECONDS:
                samples.append((now, total))
            horizon = now - _BIRTH_RATE_WINDOW_SECONDS
            while len(samples) >= 2 and samples[1][0] <= horizon:
                samples.popleft()
            base_at, base_total = samples[0]
        elapsed = now - base_at
        if elapsed < _BIRTH_RATE_SAMPLE_INTERVAL_SECONDS:
            return None
        return round((total - base_total) * 60.0 / elapsed, 2)


THREAD_BIRTH_RATE = _RateWindow()


# 函数用途: 返回线程存活数、累计出生数与尾随窗口内的出生速率。
def thread_snapshot() -> dict:
    started = sum(THREAD_STARTS.snapshot().values())
    return {"live": threading.active_count(), "started_total": started,
            "counter_installed": _THREAD_COUNTER_STATE["installed"],
            "births_per_minute": THREAD_BIRTH_RATE.rate_per_minute(started)}


# LLM: 维护按 owner、按拍运行，频率低，用一把锁即可；键是固定的存储域名（storage_kind_registry），不含 owner。
#   进程级聚合：advances / completes 说明游标在动，runs_since_progress 持续增长说明本进程里该域只跑不进；
#   单个 owner 的游标仍以各自的维护状态文件为准。
# 类用途: 记录每个存储维护域的运行、游标推进、完成、失败与推迟原因。
class _MaintenanceHealth:
    def __init__(self):
        self._lock = threading.Lock()
        self._kinds: dict[str, dict] = {}

    def _row(self, kind: str) -> dict:
        row = self._kinds.get(kind)
        if row is None:
            row = self._kinds[kind] = {
                "runs": 0, "advances": 0, "completes": 0, "errors": 0, "item_errors": 0, "runs_since_progress": 0,
                "last_run_at": None, "last_advance_at": None, "last_complete_at": None,
                "last_error_code": None, "last_error_at": None, "deferred_reasons": {}, "due": None}
        return row

    # 函数用途: 记录一次域调用的结果（游标是否前进、是否完成一轮）。
    def record_run(self, kind: str, *, advanced: bool, complete: bool) -> None:
        now = _wall_time()
        with self._lock:
            row = self._row(kind)
            row["runs"] += 1
            row["last_run_at"] = now
            if advanced:
                row["advances"] += 1
                row["last_advance_at"] = now
            if complete:
                row["completes"] += 1
                row["last_complete_at"] = now
            row["runs_since_progress"] = 0 if advanced or complete else row["runs_since_progress"] + 1

    # 函数用途: 记录一次域调用抛出的失败（错误码，不含消息文本）。
    def record_error(self, kind: str, code: str) -> None:
        now = _wall_time()
        with self._lock:
            row = self._row(kind)
            row["runs"] += 1
            row["errors"] += 1
            row["runs_since_progress"] += 1
            row["last_run_at"] = row["last_error_at"] = now
            row["last_error_code"] = code or "unknown"

    # 函数用途: 记录域回执里的积压年龄、推迟原因与逐项错误数。
    def record_receipt(self, kind: str, *, oldest_due_age_seconds=None, deferred_reason=None,
                       item_errors: int = 0) -> None:
        now = _monotonic()
        with self._lock:
            row = self._row(kind)
            row["item_errors"] += item_errors
            if oldest_due_age_seconds is not None:
                due = row["due"]
                if due is None or oldest_due_age_seconds >= due[0] or now - due[1] > MAINTENANCE_DUE_WINDOW_SECONDS:
                    row["due"] = (float(oldest_due_age_seconds), now)
            if deferred_reason:
                reasons = row["deferred_reasons"]
                if deferred_reason not in reasons and len(reasons) >= _MAINTENANCE_REASON_MAX_COUNT:
                    deferred_reason = OVERFLOW_LABEL
                reasons[deferred_reason] = reasons.get(deferred_reason, 0) + 1

    # 函数用途: 返回各域进展的副本；oldest_due 给出窗口内最大值及其观测距今秒数。
    def snapshot(self) -> dict[str, dict]:
        now = _monotonic()
        with self._lock:
            rows = {kind: dict(row, deferred_reasons=dict(row["deferred_reasons"]))
                    for kind, row in self._kinds.items()}
        for row in rows.values():
            due = row.pop("due")
            row["oldest_due_age_seconds"] = None if due is None else round(due[0], 3)
            row["oldest_due_observed_seconds_ago"] = None if due is None else round(now - due[1], 3)
        return dict(sorted(rows.items()))


MAINTENANCE = _MaintenanceHealth()

# 健康快照提供者注册表短锁：只保护注册表读写，绝不在持锁期间调用提供者。
_health_providers_lock = threading.Lock()
# 按分段保存各模块登记的轻量健康快照提供者（section -> name -> callable），保持本模块仅依赖标准库。
_health_providers: dict[str, dict[str, Callable[[], dict]]] = {}


# LLM: 注册表留在仅依赖标准库的叶子模块，避免 common / conversation 注册时反向拉入 gateway_parts；
#   提供者必须为 O(分片) 内存读、无 I/O、不等待外部锁。相同 (section, name) 直接覆盖旧提供者。
# 函数用途: 向指定健康分段注册一个快照提供函数。
def register_health_provider(section: str, name: str, provider: Callable[[], dict]) -> None:
    if not callable(provider):
        raise TypeError("health provider must be callable")
    with _health_providers_lock:
        bucket = _health_providers.setdefault(str(section), {})
        bucket[str(name)] = provider


# 函数用途: 注销指定健康分段与名称的快照提供函数（供单例重置或测试清理使用）。
def unregister_health_provider(section: str, name: str) -> None:
    with _health_providers_lock:
        bucket = _health_providers.get(str(section))
        if bucket is None:
            return
        bucket.pop(str(name), None)
        if not bucket:
            _health_providers.pop(str(section), None)


# LLM: 短锁内复制提供者清单，锁外逐个采集，单个提供者抛错折成 {"error": 异常类型名} 而不影响其余提供者。
# 函数用途: 采集指定健康分段下所有已注册提供者的快照字典。
def health_provider_snapshot(section: str) -> dict[str, dict]:
    with _health_providers_lock:
        providers = sorted((_health_providers.get(str(section)) or {}).items())
    result: dict[str, dict] = {}
    for name, provider in providers:
        try:
            payload = provider()
            result[name] = dict(payload) if isinstance(payload, dict) else {"value": payload}
        except Exception as exc:  # noqa: BLE001 - 单个观测提供者出错不能影响同分段或 /status 整体返回
            result[name] = {"error": type(exc).__name__}
    return result

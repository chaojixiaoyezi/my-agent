"""S5-5 / S5-10：最近窗口直方图（按标签短锁、时间槽就地轮转、标签表有界）的窗口、分位数与并发语义。"""
from __future__ import annotations

import threading

from agent_py_agent.agent.observability import health_metrics
from agent_py_agent.agent.observability.health_metrics import WindowedHistogram


def test_window_forgets_old_samples_and_reuses_its_slots_in_place():
    hist = WindowedHistogram('t', window_seconds=60.0)
    hist.observe(0.004, 'a', now=1000.0)
    assert hist.snapshot(now=1000.0)['a'] == {'total': 1, 'count': 1, 'p50_ms': 4.0, 'p95_ms': 4.0, 'max_ms': 4.0}
    assert hist.snapshot(now=1059.0)['a']['count'] == 1
    assert hist.snapshot(now=1060.0)['a'] == {'total': 1, 'count': 0, 'p50_ms': None, 'p95_ms': None, 'max_ms': None}
    row = hist._rows['a']
    slots = [id(slot) for slot in row.slots]
    hist.observe(0.002, 'a', now=1060.0)
    assert hist.snapshot(now=1060.0)['a'] == {'total': 2, 'count': 1, 'p50_ms': 2.0, 'p95_ms': 2.0, 'max_ms': 2.0}
    assert [id(slot) for slot in row.slots] == slots and len(row.slots) == health_metrics.WINDOWED_HISTOGRAM_SLOT_COUNT
    # 迟到样本（时段比槽里现存的旧）只进累计数，不覆盖新时段。
    hist.observe(0.008, 'a', now=1000.0)
    assert hist.snapshot(now=1060.0)['a'] == {'total': 3, 'count': 1, 'p50_ms': 2.0, 'p95_ms': 2.0, 'max_ms': 2.0}


def test_window_quantiles_use_bucket_upper_bounds_capped_by_the_window_max():
    hist = WindowedHistogram('t', window_seconds=60.0)
    for _ in range(90):
        hist.observe(0.0005, 'lane', now=1000.0)
    for _ in range(10):
        hist.observe(0.1, 'lane', now=1005.0)
    summary = hist.snapshot(now=1005.0, labels=('lane', 'idle'))
    assert summary['lane'] == {'total': 100, 'count': 100, 'p50_ms': 0.512, 'p95_ms': 100.0, 'max_ms': 100.0}
    assert summary['idle'] == {'total': 0, 'count': 0, 'p50_ms': None, 'p95_ms': None, 'max_ms': None}


def test_label_table_is_bounded_and_recycles_rows_idle_for_a_whole_window():
    hist = WindowedHistogram('t', window_seconds=60.0, max_labels=3)
    for name in 'abc':
        hist.observe(0.001, name, now=1000.0)
    hist.observe(0.001, 'd', now=1000.0)
    assert set(hist._rows) == {'a', 'b', 'c', health_metrics.OVERFLOW_LABEL}
    hist.observe(0.001, 'e', now=1100.0)
    assert set(hist._rows) == {'b', 'c', 'e', health_metrics.OVERFLOW_LABEL}
    assert hist.snapshot(now=1100.0)['e']['count'] == 1
    for index in range(200):
        hist.observe(0.001, f'x{index}', now=1100.0)
    assert len(hist._rows) == 4


def test_concurrent_observers_and_readers_lose_no_samples():
    hist = WindowedHistogram('t', window_seconds=60.0)
    threads, per_thread = 8, 4000
    barrier = threading.Barrier(threads + 1)
    stop = threading.Event()
    seen = []

    def observe(index):
        barrier.wait()
        label = 'even' if index % 2 == 0 else 'odd'
        for _ in range(per_thread):
            hist.observe(0.001, label, now=1000.0)

    def read():
        barrier.wait()
        while not stop.is_set():
            seen.append(sum(row['count'] for row in hist.snapshot(now=1000.0).values()))

    workers = [threading.Thread(target=observe, args=(index,)) for index in range(threads)]
    reader = threading.Thread(target=read)
    for thread in [*workers, reader]:
        thread.start()
    for thread in workers:
        thread.join()
    stop.set()
    reader.join()
    summary = hist.snapshot(now=1000.0)
    expected = threads // 2 * per_thread
    assert {label: (row['total'], row['count']) for label, row in summary.items()} == {
        'even': (expected, expected), 'odd': (expected, expected)}
    assert seen == sorted(seen)

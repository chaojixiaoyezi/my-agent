"""P8 并发一致性加固:jsonl append 并发安全(不撕行)。"""

import json
import threading

from agent.common.json_io import append_private_jsonl_records


def test_append_jsonl_concurrent_no_corruption(tmp_path):
    """8 线程并发 append 同一 jsonl:一条不丢不重,且每行都是完整 JSON(不撕裂/不交错)。"""
    path = tmp_path / "audit.jsonl"

    def worker(wid):
        for i in range(40):
            append_private_jsonl_records(path, [{"w": wid, "i": i, "pad": "x" * 80}])

    threads = [threading.Thread(target=worker, args=(w,)) for w in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 8 * 40  # 320 行,无丢无重
    for line in lines:
        json.loads(line)  # 每行完整可解析(并发未撕行)


def test_append_jsonl_batch_written_in_order(tmp_path):
    path = tmp_path / "a.jsonl"
    append_private_jsonl_records(path, [{"a": 1}, {"b": 2}, {"c": 3}])
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0]) == {"a": 1}
    assert json.loads(lines[2]) == {"c": 3}

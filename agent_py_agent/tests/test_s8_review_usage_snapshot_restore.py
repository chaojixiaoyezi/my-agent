"""T8-15：用量原账恢复到较旧快照后，冷播种撤下清单里已没有或同名换代的封存段及其事件定位，不再宣告完整却指向旧代。"""
from __future__ import annotations

import os
import shutil

from agent_py_agent.agent.conversation import thread_ledger_segments as segments
from agent_py_agent.tests.test_cat3_thread_ledger_segments import (  # noqa: F401
    _inject_limit,
    _request,
    ledger_store,
)


# 函数用途: 把封存目录整体换成某个快照（逐个文件替换，多余的段删掉），模拟从备份恢复。
def _restore(directory, snapshot):
    for path in directory.iterdir():
        if not (snapshot / path.name).exists():
            path.unlink()
    for path in snapshot.iterdir():
        staged = directory / f".{path.name}.restore"
        shutil.copyfile(path, staged)
        os.replace(staged, directory / path.name)


# 函数用途: 复制当前封存目录作为快照。
def _snapshot(directory, target):
    shutil.copytree(directory, target)
    return target


# 函数用途: 恢复到只有第一段的旧快照：退出清单的第二段与其事件不再留在投影里；重追加丢掉的事件按新段计入。
def test_restored_snapshot_drops_segments_missing_from_the_manifest(ledger_store, monkeypatch, tmp_path):  # noqa: F811
    store, thread = ledger_store
    _inject_limit(monkeypatch, store, 1)
    usage = store.model_usage
    first = usage.append_once(_request(thread, 0))
    directory = segments.archive_dir_for(usage._path(thread))
    older = _snapshot(directory, tmp_path / "older")
    usage.append_once(_request(thread, 1))
    assert usage.summary(thread)["event_count"] == 2
    _restore(directory, older)
    assert usage.summary(thread)["event_count"] == 1
    rows, errors = usage.events_report(thread)
    assert rows == [first] and not errors
    assert usage.append_once(_request(thread, 1)).event_id == "usage-1"
    assert usage.summary(thread)["event_count"] == 2


# 函数用途: 恢复的快照里第二段同名但内容与长度不同（另一段历史）：旧代事件撤下，按快照里的段从头重放；
#   重发快照里已有的事件按重复处理（不重复计费），快照里没有的事件照常新增。
def test_restored_snapshot_replays_a_same_named_segment_of_another_size(ledger_store, monkeypatch, tmp_path):  # noqa: F811
    store, thread = ledger_store
    _inject_limit(monkeypatch, store, 1)
    usage = store.model_usage
    usage.append_once(_request(thread, 0))
    directory = segments.archive_dir_for(usage._path(thread))
    older = _snapshot(directory, tmp_path / "older")
    usage.append_once(_request(thread, 1))
    original = _snapshot(directory, tmp_path / "original")
    _restore(directory, older)
    assert usage.summary(thread)["event_count"] == 1
    usage.append_once(_request(thread, 9, amount=123456))
    assert (directory / "seg-000002.jsonl").stat().st_size != (original / "seg-000002.jsonl").stat().st_size
    _restore(directory, original)
    rows, errors = usage.events_report(thread)
    assert [row.event_id for row in rows] == ["usage-0", "usage-1"] and not errors
    summary = usage.summary(thread)
    assert summary["event_count"] == 2
    assert summary["provider"]["input_tokens"] == 2 * 7
    assert usage.append_once(_request(thread, 1)).event_id == "usage-1"
    assert usage.summary(thread)["event_count"] == 2
    usage.append_once(_request(thread, 9, amount=123456))
    assert usage.summary(thread)["event_count"] == 3

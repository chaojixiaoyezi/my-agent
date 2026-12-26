"""按同一轮的两次正式检索统计冷连接读页，并逐项比较原有顺序。"""
from __future__ import annotations

import random
from contextlib import closing
from unittest.mock import patch

import pytest

from agent_py_agent.agent.memory_store import read_index
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory, MemoryRecord
from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex
from agent_py_agent.agent.memory_store.recall import MemoryRecallScope

_QUESTION = "六加七等于几？只回答数字。"
_SCOPE = MemoryRecallScope.from_runtime(task_attributes={"project_id": "2", "session_id": "1", "task_class": "1"})


# 函数用途: 将六类范围打散到同一库中，额外九份历史只增加本次不可见的范围。
def _groups(batch):
    groups = [("global", "global")] * 63 + [("personal", "personal")] * 299
    if batch:
        groups = [("project", f"project:old-{batch}")] * len(groups)
    for kind, count, keys in (("project", 802, 231), ("session", 1130, 451),
                              ("task_class", 175, 70), ("temporary", 197, 100)):
        for i in range(count):
            key = i % keys
            if kind == "project":
                key = 0 if i < 500 else 1 + (i - 500) % (keys - 1)
            groups.append((kind, f"{kind}:{key + batch * keys}"))
    return groups


# 函数用途: 用正式分片和分批建索引路径造库，保留词频差异、过期行和分散的单字、双字命中。
def _history(path, copies):
    path.parent.mkdir(parents=True, exist_ok=True)
    rng = random.Random(1225)
    alphabet = "这是关于项目计划中的文档版本发布记录工作内容需要检查所有新旧资料以及时间地点偏好安排进展状态每日清单"
    with path.open("w", encoding="utf-8") as stream:
        for batch in range(copies):
            groups = _groups(batch)
            rng.shuffle(groups)
            for i, (kind, key) in enumerate(groups):
                n = batch * len(groups) + i
                words = [word for word, hits in (("只回", 1052), ("数字", 364), ("数", 433),
                         ("回答", 217), ("加七", 153), ("等于", 10), ("六加", 7), ("于几", 3))
                         if (i * 137 + hits * 71) % len(groups) < hits]
                words.extend(["apple" if i % 3 else "橙子", " ".join(["星河"] * (i % 4)),
                              "".join(rng.choices(alphabet, k=119)), str(n)])
                record = MemoryRecord("user", " ".join(words), kind="fact", entry_id=f"m-{n}", created_at=1600000000 + n,
                                      attributes={"scope_type": kind, "scope_key": key},
                                      expires_at=1 if n % 29 == 0 else 0)
                stream.write(record.to_json() + "\n")
    memory = JsonlMemory(path)
    memory.migrate_tiers()
    for _ in range(n // 1000 + 1):
        if memory.rebuild_read_index()["status"] == "complete":
            break
    index = MemoryReadIndex(path)
    assert index.coverage()["indexed_records"] == copies * 2666
    with closing(index._connect()) as db:
        assert not db.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_stat1'").fetchone()
        print("index", copies, db.execute("PRAGMA page_count").fetchone()[0],
              db.execute("SELECT count(*) FROM entries_fts_data").fetchone()[0])
    return index


# 函数用途: 使用两个公开入口和真实范围判定，第二次保留相同词元但变更原文标点。
def _pair(path, first, second):
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.memory_store.recall import runtime_recall_predicate

    memory = JsonlMemory(path)
    with step_looks.one_step():
        current = memory.search_scoped_candidates(first, 5, runtime_recall_predicate(_SCOPE, first), latency_safe=True)
        previous = memory.search_scoped_lexical_candidates(second, 5, runtime_recall_predicate(_SCOPE, second))
    return [r.entry_id for r in current], [r.entry_id for r in previous]


# 函数用途: 两档历史共用同一可见范围，后续用例只读同一份已发布的库。
@pytest.fixture(scope="module", params=["local", "feishu"])
def histories(tmp_path_factory, request):
    from agent_py_agent.tests.test_hist_usage import _home

    root = tmp_path_factory.mktemp(request.param)
    indexes = []
    for copies in (1, 10):
        home = _home(root / str(copies), request.param)
        indexes.append(_history(home.owner_home_dir / "memory/long_term/memory.jsonl", copies))
    return indexes


# 函数用途: 两个短问形成同一个 MATCH 表达式，同步共享窗口，新一步重新检索。
def test_equivalent_words(histories):
    for index in histories:
        with patch.object(read_index, "_word_window", wraps=read_index._word_window) as search:
            first, second = _pair(index.store.path, "数", "数！")
            assert first and first == second
            assert search.call_count == 1
            assert _pair(index.store.path, "数！", "数") == (second, first)
            assert search.call_count == 2

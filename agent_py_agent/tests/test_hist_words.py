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


# 函数用途: 两档历史共用同一可见范围，变更检验单独使用不参与四十问的项目。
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
    from agent_py_agent.agent.common import step_looks

    for index in histories:
        with patch.object(read_index, "_word_window", wraps=read_index._word_window) as search, step_looks.one_step():
            first, _ = index.query("数", scopes=_SCOPE.keys)
            second, _ = index.query("数！", scopes=_SCOPE.keys)
            assert first and first == second and search.call_count == 1
        with patch.object(read_index, "_scoped_word_order", wraps=read_index._scoped_word_order) as search:
            first, second = _pair(index.store.path, "数", "数！")
            assert first and first == second
            assert search.call_count == 1
            assert _pair(index.store.path, "数！", "数") == (second, first)
            assert search.call_count == 2


# 函数用途: 上轮预览只查本轮部分词时复用词频，新增词不丢失；换范围后相同词必须重新匹配。
def test_overlapping_words(histories):
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.memory_store.recall import runtime_recall_predicate

    for index in histories:
        memory = JsonlMemory(index.store.path)
        query = "数字"
        predicate = runtime_recall_predicate(_SCOPE, query)
        expected = memory.search_scoped_lexical_candidates(query, 10, predicate)
        other = runtime_recall_predicate(MemoryRecallScope((("project", "project:0"),)), query)
        with patch.object(read_index, "_scope_frequencies", wraps=read_index._scope_frequencies) as match:
            with step_looks.one_step():
                memory.search_scoped_candidates(_QUESTION, 10, runtime_recall_predicate(_SCOPE, _QUESTION))
                assert memory.search_scoped_lexical_candidates(query, 10, predicate) == expected
                assert match.call_count == 1
                assert memory.search_scoped_lexical_candidates(query, 10, other) != expected
                assert match.call_count == 2


# 函数用途: 计数冷启动的两次正式查询，连同连接打开、水位和墓碑复核，不把导入模块的读操作算进去。
def _reads(index, folder, library):
    import os
    import subprocess
    import sys

    from scripts.history_gate.counter import CounterFile

    with CounterFile(folder, library) as counter:
        with counter.phase("plain.1"):
            subprocess.run([sys.executable, "-m", "agent_py_agent.tests.test_hist_words", str(index.store.path)],
                           env={**os.environ, **counter.env}, check=True)
        counter.rows()
        counts = [calls for _, _, _, op, path, _, calls in counter.detail
                  if op in ("pread", "pread64") and ".sqlite3" in path]
        assert counts
        return sum(counts)


# 函数用途: 冷连接两个入口总读页不随范围外记录放大，仅给水位和索引树高度留少量页。
def test_scoped_words(histories, tmp_path):
    from scripts.history_gate.counter import compile_counter

    library = compile_counter(tmp_path)
    reads = [_reads(index, tmp_path, library) for index in histories]
    print("pages", reads, flush=True)
    assert max(reads) <= 300 and reads[1] <= reads[0] + 24


# 函数用途: 保留原倒排排序作对照，核对两个入口最终返回的编号顺序、截断和有效候选数。
@pytest.mark.parametrize("offset", [0, 10, 20, 30])
def test_same_answers(histories, offset):
    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.memory_store.recall import runtime_recall_predicate

    questions = [
        _QUESTION, "数字", "只回", "数", "回答", "加七", "于几", "等于", "六加", "星河",
        "apple", "橙子", "星河 apple", "APPLE 数字", "项目", "时间", "zzunfound", "55555", "只回 加七", "?",
        "！", "a", "apple 橙子", "交付 星河", "数字 回答", "回答 星河", "六加 等于", "只回 回答", "不存在的词汇", "记录",
        "计", "APPLE！", "星河 数字", "回答 橙子", "星河 加七", "星河 星河", "APP", "几", "橙子 数", "状态",
    ]
    assert len(set(questions)) == 40
    for index in histories:
        memory = JsonlMemory(index.store.path)

        # 函数用途: 起点的完整水位读取流程，按全库 rank 选完再核验。
        def original(query, top_k, *, scopes, include_semantic=False):
            rows, facts = index.query(query, limit=top_k, scopes=scopes, include_semantic=include_semantic)
            return index.resolve(rows, operation_id=facts["operation_id"]), facts

        for i in range(offset, offset + 10):
            question = questions[i]
            scope = _SCOPE
            if i % 4 == 1:
                scope = MemoryRecallScope((("project", "project:0"),))
            if i in (11, 16, 30):
                scope = MemoryRecallScope((("project", "project:170"),))
            predicate = runtime_recall_predicate(scope, question)
            with patch.object(memory, "_search_tier_index", original), step_looks.one_step():
                expected, before = memory.search_scoped_candidates_report(question, 10, predicate, latency_safe=True)
            with step_looks.one_step():
                rows, after = memory.search_scoped_candidates_report(question, 10, predicate, latency_safe=True)
                previous = memory.search_scoped_lexical_candidates(question, 10, predicate)
            assert after["coverage"] == before["coverage"] and after["scoped_entries"] == before["scoped_entries"]
            assert [r.entry_id for r in rows] == [r.entry_id for r in expected] == [r.entry_id for r in previous], question
            assert not any(r.expires_at == 1 for r in rows)


# 函数用途: 旧库按原主题索引读，维护后自行补齐；单行坐标损坏不影响其它命中，外部写入后新对象能查到。
def test_reopen_and_repair(histories):
    import subprocess
    import sys

    from agent_py_agent.agent.common import step_looks
    from agent_py_agent.agent.memory_store.recall import runtime_recall_predicate

    for index in histories:
        scope = MemoryRecallScope((("project", "project:0"),))
        predicate = runtime_recall_predicate(scope, "星河")
        path = index.store.path
        memory = JsonlMemory(path)
        before = memory.search_scoped_lexical_candidates("星河", 4, predicate)
        assert len(before) == 4
        damaged = before[0].entry_id
        with closing(index._connect(write=True)) as db, db:
            db.execute("DROP INDEX entries_scope_coordinates")
            offset = db.execute("SELECT row_no FROM entries WHERE id=?", (damaged,)).fetchone()[0]
            db.execute("UPDATE entries SET row_no=-1 WHERE id=?", (damaged,))
        try:
            surviving = memory.search_scoped_lexical_candidates("星河", 10, predicate)
            ids = {row.entry_id for row in surviving}
            assert damaged not in ids and before[1].entry_id in ids
        finally:
            with closing(index._connect(write=True)) as db, db:
                db.execute("UPDATE entries SET row_no=? WHERE id=?", (offset, damaged))
        assert memory.rebuild_read_index()["status"] == "complete"
        with closing(index._connect()) as db:
            assert db.execute("SELECT 1 FROM sqlite_schema WHERE name='entries_scope_coordinates'").fetchone()
            target = db.execute("SELECT id FROM entries WHERE scope_type='project' AND scope_key='project:151'"
                                " AND expires_at=0").fetchone()[0]
        query = "nebula_revision"
        scoped = runtime_recall_predicate(MemoryRecallScope((("project", "project:151"),)), query)
        with step_looks.one_step():
            assert not memory.search_scoped_candidates(query, 5, scoped)
            subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
memory = JsonlMemory(Path(sys.argv[1]))
memory.apply_batch([{"action":"replace","entry_id":sys.argv[2],"expected_version":1,"content":sys.argv[3]}])
""", str(path), target, query], check=True)
        with step_looks.one_step():
            result = JsonlMemory(path).search_scoped_candidates(query, 5, scoped)
        assert [(row.entry_id, row.version) for row in result] == [(target, 2)]


if __name__ == "__main__":
    import sys
    from pathlib import Path

    ids, again = _pair(Path(sys.argv[1]), _QUESTION, _QUESTION)
    assert ids and ids == again
    print("hits", ids, flush=True)

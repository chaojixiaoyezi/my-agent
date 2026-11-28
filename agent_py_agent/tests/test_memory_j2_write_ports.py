"""向量、缓存与经验库真实写入的失败及恢复语义。"""
import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.memory_store import lessons as lesson_module
from agent_py_agent.agent.memory_store import promotion
from agent_py_agent.agent.memory_store.lessons import (
    HOT_MAX_INJECT_CHARS,
    HotRuleRepository,
    LessonRepository,
    LessonRoutingPendingError,
    _render_hot,
)
from agent_py_agent.agent.retrieval import text_vector_cache as cache_module
from agent_py_agent.agent.retrieval import vector_store as vector_module
from agent_py_agent.agent.retrieval.text_vector_cache import TextVectorCache
from agent_py_agent.agent.retrieval.vector_store import VectorIdentityError, VectorStore
from agent_py_agent.tests.test_hot_budget import _hot_candidate, _hot_pile, _lesson
from agent_py_agent.tests.test_memory_j1_write_ports import promotion_resources

IDENTITY = {"profile": "original-test-space"}

def lesson_candidate():
    return replace(_hot_candidate(content="先验证准确失败，再核对正式写入。"),
        candidate_id="candidate-lesson-j2", candidate_type="lesson", promotion_target="lesson")


def _file_version(path):
    stat = path.stat()
    return stat.st_ino, stat.st_mtime_ns, path.read_bytes()


def vector_resources(tmp_path):
    store = VectorStore(tmp_path / "memory-vectors.json", IDENTITY)
    store.upsert("old", [1.0, 0.0], text="旧事实")
    return store


def test_vector_original_identity_dimensions_reload_and_no_change_writes(tmp_path):
    store = vector_resources(tmp_path)
    other = VectorStore(store._path, IDENTITY)
    other.upsert("other", [0.0, 1.0])
    before = _file_version(store._path)
    assert store.remove("missing") is False
    assert _file_version(store._path) == before  # 原锁出生；没有raw writer。
    assert store.ids() == ["old", "other"]
    store.upsert_many([])
    assert _file_version(store._path) == before
    with pytest.raises(VectorIdentityError, match="VECTOR_DIMENSION_MISMATCH"):
        store.upsert("bad", [1.0])
    assert store.ids() == ["old", "other"]
    assert VectorStore(store._path, {"profile": "different"}).identity_status() == (False, "VECTOR_IDENTITY_MISMATCH")


def cache_resources(tmp_path):
    cache = TextVectorCache(tmp_path / "text-cache.json")
    cache.put({"old": [1.0, 0.0]})
    return cache


def test_cache_cross_instance_delta_delete_no_resurrection_no_unchanged_write(tmp_path):
    first = cache_resources(tmp_path)
    second = TextVectorCache(first._path)
    second.put({"second": [0.0, 1.0]})
    first.remove(["second"])
    second.put({"third": [1.0, 1.0]})
    assert json.loads(first._path.read_bytes()) == {"old": [1.0, 0.0], "third": [1.0, 1.0]}
    for action in [lambda: first.put({"old": [1.0, 0.0]}), lambda: first.remove(["missing"]),
                   lambda: first.retain_matching(lambda key: True)]:
        before = _file_version(first._path)
        action()
        assert _file_version(first._path) == before
    before = _file_version(first._path)
    assert first.get(["third"]) == {"third": [1.0, 1.0]}
    assert _file_version(first._path) == before


@pytest.mark.parametrize("operation", ["put", "retain"])
def test_cache_ordinary_oserror_keeps_old_false_diagnostic(tmp_path, monkeypatch, operation):
    cache = cache_resources(tmp_path)
    before = cache._path.read_bytes()
    def fail(*args, **kwargs):
        raise PermissionError("ordinary local write failure")
    monkeypatch.setattr(json_io, "write_private_text_file_atomic_unlocked", fail)
    if operation == "put":
        assert cache.put({"new": [0.0, 1.0]}) is None
    else:
        assert cache.retain_matching(lambda key: False) == 0
    assert isinstance(cache.last_write_error, OSError)
    assert cache._path.read_bytes() == before


def lesson_resources(tmp_path):
    repo = LessonRepository(tmp_path / "memory/lessons", tmp_path / "memory/routing/INDEX.md")
    return repo


def test_lesson_ordinary_routing_failure_still_original_pending(tmp_path, monkeypatch):
    repo = lesson_resources(tmp_path)
    write = lesson_module.write_private_text_file_atomic_unlocked
    failure = OSError("ordinary routing disk failure")
    def fail_routing(path, *args, **kwargs):
        if path == repo.routing_index_path:
            raise failure
        return write(path, *args, **kwargs)
    monkeypatch.setattr(lesson_module, "write_private_text_file_atomic_unlocked", fail_routing)
    with pytest.raises(LessonRoutingPendingError) as caught:
        repo.promote_with_receipt(lesson_candidate())
    assert caught.value.__cause__ is failure and caught.value.formal_memory_changed is True
    assert repo.list() and not repo.routing_index_path.exists()


def test_default_valueerror_handler_retains_original_threshold_result(tmp_path):
    service, _quota = promotion_resources(tmp_path)
    candidate = replace(lesson_candidate(), occurrence_count=0)
    with pytest.raises(promotion._PromotionBlocked) as caught:
        promotion._commit_target_blocked(service, candidate, promotion._PromotionWriteContext("test", False, None))
    assert caught.value.reason_code == "PROMOTION_THRESHOLD_NOT_MET"


def test_hot_demotion_write_failure_keeps_published_rule_and_can_recover(tmp_path, monkeypatch):
    repo = HotRuleRepository(tmp_path / "hot.md")
    repo.path.write_text(_render_hot(_hot_pile()), encoding="utf-8")
    candidate = _hot_candidate(content="新规则须保留到治理完成。")
    write = lesson_module.write_private_text_file_atomic_unlocked
    writes = []
    failure = PermissionError("demotion write denied")

    def reject_second(path, text, **opts):
        writes.append(path)
        if len(writes) == 2:
            raise failure
        return write(path, text, **opts)

    with monkeypatch.context() as patch:
        patch.setattr(lesson_module, "write_private_text_file_atomic_unlocked", reject_second)
        with pytest.raises(PermissionError) as caught:
            repo.promote_with_receipt(candidate, lesson=_lesson())
    assert caught.value is failure and writes == [repo.path, repo.path]
    assert any(row.candidate_id == candidate.candidate_id for row in repo.list())
    assert sum(len(row.rule) for row in repo.list()) > HOT_MAX_INJECT_CHARS
    assert repo.demote_cold_rules()
    assert sum(len(row.rule) for row in repo.list()) <= HOT_MAX_INJECT_CHARS


@pytest.mark.parametrize("operation", ["upsert", "replace", "remove"])
def test_vector_physical_writer_failure_does_not_publish_memory_or_disk(tmp_path, monkeypatch, operation):
    store = vector_resources(tmp_path)
    before = _file_version(store._path)
    header, items, stamp = store._header, store._items, store._stamp
    error = PermissionError("vector write denied")
    writes = []
    def fail(path, payload):
        writes.append(path)
        raise error

    monkeypatch.setattr(vector_module, "_write_private_snapshot_unlocked", fail)
    with pytest.raises(PermissionError) as caught:
        if operation == "upsert":
            store.upsert("new", [0.0, 1.0])
        elif operation == "replace":
            store.replace_all([("new", [0.0, 1.0], "新事实", {})])
        else:
            store.remove("old")
    assert caught.value is error and writes == [store._path]
    assert _file_version(store._path) == before
    assert store._header is header and store._items is items and store._stamp == stamp


def test_cache_ordinary_error_code_text_is_not_upgraded_to_native(tmp_path, monkeypatch):
    cache = cache_resources(tmp_path)
    before = _file_version(cache._path)
    error = RuntimeError("ordinary writer: GLOBAL_WRITE_REJECTED")

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(json_io, "write_private_text_file_atomic_unlocked", fail)
    assert cache.put({"new": [0.0, 1.0]}) is None
    assert cache.last_write_error is error and _file_version(cache._path) == before


def test_cache_rechecks_valid_keys_under_the_file_lock(tmp_path, monkeypatch):
    cache = cache_resources(tmp_path)
    lock = json_io.locked_json_path
    in_file_lock = False
    observed = []
    @contextmanager
    def track_lock(*args, **kwargs):
        nonlocal in_file_lock
        with lock(*args, **kwargs):
            in_file_lock = True
            try:
                yield
            finally:
                in_file_lock = False

    def keep():
        observed.append(in_file_lock)
        return {"new"} if in_file_lock else {"new", "removed"}

    monkeypatch.setattr(json_io, "locked_json_path", track_lock)
    cache.put({"new": [0.0, 1.0], "removed": [1.0, 1.0]}, keep=keep)
    assert observed == [False, True]
    assert set(json.loads(cache._path.read_bytes())) == {"old", "new"}

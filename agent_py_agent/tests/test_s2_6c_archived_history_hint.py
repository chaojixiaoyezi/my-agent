"""S2-6c（D6）：运行时行已随整棵任务树归档时，读方给出"可能已归档"的类型化提示。

锁定：
- 水位只读 runtime.db metadata 的一行（S2-6b 删树时写下的 history_archived_before:task_trees）；行不存在、
  值读不成有限正数、这一行读不出都按没有水位处理。
- 三个读方（原登记产物、执行详情的生命周期、操作回执）未命中运行时行、且条目自己的参考时刻早于水位时，抛
  RUNTIME_HISTORY_ARCHIVED，details 带 archived_before（水位的 UTC 时间）与原未命中原因；对外 404、不可重试。
- 参考时刻不早于水位、没有水位、或行还在时，原错误与原结果逐项不变（标"守卫"的用例在改动前后都应通过）。
- 产物：提示仍是拒绝——宽松授权也拿不到内容、不进入逐记录授权；下载 404 且不读内容；列表页不为提示多读登记簿。
- 夹具都是真实 runtime.db：树由真实 S2-6b 删树步骤删掉，回执墓碑由真实 S2-6 退役步骤写下。
"""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import registered_artifact_observation as observed
from agent_py_agent.agent.conversation.business_access import BusinessActor, BusinessError
from agent_py_agent.agent.conversation.business_execution_observation import execution_lifecycle
from agent_py_agent.agent.conversation.business_observability import (
    BusinessObservationService,
    ObservationSourceError,
    _timestamp,
    observation_request,
)
from agent_py_agent.agent.conversation.registered_artifact_observation import registered_artifact
from agent_py_agent.agent.gateway_parts import business_artifacts_http as media
from agent_py_agent.agent.gateway_parts.business_api import _error_code, _error_details
from agent_py_agent.agent.gateway_parts.business_api_v13_readers import (
    _OwnerReaders,
    business_operation_receipt,
    default_observation_readers,
)
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.runtime_db import history_retention as retention
from agent_py_agent.agent.runtime_db import task_tree_retention as trees
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.tests.test_s2_6b_task_tree_retirement import (
    CUTOFF,
    DAY,
    NOW,
    OLD,
    _drain,
    _set_mode,
    _tree,
)
from agent_py_agent.tests.test_unassigned_session_registered_artifacts import prepared


def _watermark(db_path, value):
    """直接改写已归档水位这一行；value 为 None 时删掉这一行。"""
    with closing(sqlite3.connect(db_path)) as db:
        if value is None:
            db.execute("DELETE FROM metadata WHERE key=?", (trees.TASK_TREES_ARCHIVED_BEFORE_KEY,))
        else:
            db.execute("INSERT INTO metadata(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (trees.TASK_TREES_ARCHIVED_BEFORE_KEY, value))
        db.commit()


# ---- 水位与提示的共用部分 ----

@pytest.mark.parametrize("stored, expected", [
    (None, None), ("garbage", None), ("nan", None), ("inf", None), ("-5.0", None), ("0", None),
    (repr(1234.5), 1234.5)])
def test_watermark_is_one_metadata_row_and_only_a_finite_positive_value_counts(tmp_path, stored, expected):
    path = RuntimeRepository(tmp_path / "runtime.db").db_path
    _watermark(path, stored)
    with RuntimeRepository(path, read_only=True)._runtime_connection() as conn:
        assert trees.task_trees_archived_before(conn) == expected


def test_unreadable_watermark_counts_as_absent():
    # 没有 metadata 表：读这一行抛 sqlite3.Error；提示读不到不能把读方原错误换成库错误。
    with closing(sqlite3.connect(":memory:")) as conn:
        assert trees.task_trees_archived_before(conn) is None


def test_hint_shape_and_strict_boundary():
    from agent_py_agent.agent.conversation.business_observability import runtime_history_archived

    error = runtime_history_archived("ORIGINAL_REASON", 5.0, 20.0, "下一步")
    assert isinstance(error, ObservationSourceError) and error.code == "RUNTIME_HISTORY_ARCHIVED"
    assert error.effect_outcome == "not_started"
    assert error.details == {"reason": "ORIGINAL_REASON", "archived_before": _timestamp(20.0),
                             "side_effect_state": "none", "next_action": "下一步"}
    # 参考时刻不早于水位、任一值缺失或不是有限正数、水位换不成 UTC 时间：都不给提示，读方照旧抛原错误。
    for ts, archived_before in ((20.0, 20.0), (30.0, 20.0), (None, 20.0), (5.0, None), (float("nan"), 20.0),
                                (5.0, float("inf")), (True, 20.0), (0, 20.0), (5.0, 1e20)):
        assert runtime_history_archived("ORIGINAL_REASON", ts, archived_before, "下一步") is None, (ts, archived_before)


# ---- 读方一：原登记产物（详情、下载、列表页） ----

def _archive_artifact_tree(w):
    """把 prepared() 的整棵树（主 run、子 run、委派）收尾成可删，再用真实 S2-6b 步骤删掉；返回写下的水位。"""
    cutoff = time.time() + 60
    with closing(sqlite3.connect(w.source.repo.db_path)) as db:
        db.execute("UPDATE task_runs SET status='done', closed_at=?", (cutoff - 30,))
        db.execute("UPDATE agent_runs SET status='done'")
        db.execute("UPDATE agent_attempts SET status='done', ended_at=?", (cutoff - 30,))
        db.execute("DELETE FROM runtime_events")
        _tree(db, "tail", child=True)  # 占住各表表尾，被归档的树不是表尾树
        db.commit()
        _set_mode(db, trees._TREE_KEYS, "enforce")
        receipt = _drain(trees.retire_terminal_task_trees_step, db, cutoff=cutoff, max_rows=60, now=cutoff + 60,
                         owner_home=w.source.home)
        assert receipt["retired_task_trees"] == 1
        assert db.execute("SELECT 1 FROM agent_runs WHERE run_id='child-registered'").fetchone() is None
    return cutoff


def _download_services(w):
    host = SimpleNamespace(conversation_store=w.store,
                           config=SimpleNamespace(workspace_task_path_template=w.source.workspace_task_path_template))
    return SimpleNamespace(owner_home=w.source.home, owner_id=w.source.owner, host=host,
                           observation=SimpleNamespace(runtime=w.source.repo),
                           observation_actor=lambda _context: w.authority[1])


def test_archived_artifact_run_gives_the_hint_and_access_stays_refused(tmp_path, monkeypatch):
    w = prepared(tmp_path)
    cutoff = _archive_artifact_tree(w)
    checks = []
    monkeypatch.setattr(observed, "check_artifact_access", lambda *args, **kwargs: checks.append(args) or True)
    with pytest.raises(ObservationSourceError) as raised:
        registered_artifact(w.source, w.record.artifact_id, w.record.sha256, authority=w.authority)
    assert raised.value.code == "RUNTIME_HISTORY_ARCHIVED" and raised.value.effect_outcome == "not_started"
    assert raised.value.details["archived_before"] == _timestamp(cutoff)
    assert raised.value.details["reason"] == "ARTIFACT_RUN_BINDING_UNAVAILABLE"
    # 宽松授权（actor 全部放行）也没有进入逐记录授权、没有返回内容：提示只换错误，不授予访问。
    assert checks == []


def test_archived_artifact_download_is_404_not_retryable_and_reads_no_content(tmp_path, monkeypatch):
    w = prepared(tmp_path)
    cutoff = _archive_artifact_tree(w)
    reads = []
    monkeypatch.setattr(media, "_verified_blob", lambda *args, **kwargs: reads.append(args))
    with pytest.raises(HostAPIError) as raised:
        media.artifact_content(w.record.artifact_id, w.record.sha256, None, _download_services(w))
    payload = raised.value.to_payload()
    assert (raised.value.code, raised.value.status) == ("RUNTIME_HISTORY_ARCHIVED", 404)
    assert payload["retryable"] is False and payload["outcome"] == "not_started"
    assert "archived_before=" + _timestamp(cutoff) in payload["message"]
    assert reads == []


def test_download_without_watermark_keeps_todays_503(tmp_path):
    """守卫：没有水位时下载照旧 503 HOST_NOT_READY，说明逐字不变。"""
    w = prepared(tmp_path)
    _archive_artifact_tree(w)
    _watermark(w.source.repo.db_path, None)
    with pytest.raises(HostAPIError) as raised:
        media.artifact_content(w.record.artifact_id, w.record.sha256, None, _download_services(w))
    assert raised.value.to_payload() == {
        "code": "HOST_NOT_READY", "message": "ARTIFACT_RUN_BINDING_UNAVAILABLE；未读取对外内容，请核验原登记或授权后重试。",
        "retryable": True, "outcome": "not_started"}


@pytest.mark.parametrize("case", ["registered_after_watermark", "registered_at_watermark", "no_watermark",
                                  "bad_watermark"])
def test_artifact_miss_without_hint_keeps_todays_error(tmp_path, case):
    """守卫：登记时刻不早于水位、或没有可用水位时，原错误逐项不变。"""
    w = prepared(tmp_path)
    _archive_artifact_tree(w)
    _watermark(w.source.repo.db_path, {"registered_after_watermark": repr(w.record.updated_at - 1),
                                       "registered_at_watermark": repr(w.record.updated_at),
                                       "no_watermark": None, "bad_watermark": "garbage"}[case])
    with pytest.raises(ObservationSourceError) as raised:
        registered_artifact(w.source, w.record.artifact_id, w.record.sha256, authority=w.authority)
    assert raised.value.code == "HOST_NOT_READY"
    assert raised.value.details == {"reason": "ARTIFACT_RUN_BINDING_UNAVAILABLE", "side_effect_state": "none",
                                    "next_action": "原登记run无法唯一关联当前Owner，禁止猜测归属。"}


def test_present_artifact_run_is_unaffected_by_a_watermark(tmp_path):
    """守卫：run 行还在时，哪怕水位在登记之后，照旧读出原登记与原字节。"""
    w = prepared(tmp_path)
    _watermark(w.source.repo.db_path, repr(time.time() + 10 * DAY))
    facts, record, content = registered_artifact(w.source, w.record.artifact_id, w.record.sha256,
                                                 authority=w.authority)
    assert content == w.path.read_bytes() and record.sha256 == w.record.sha256
    assert facts.task_id == w.task.task_id and facts.owner_id == w.source.owner


def test_list_page_does_not_read_the_registry_for_the_hint(tmp_path, monkeypatch):
    """守卫：列表页吞掉单条错误，归档的条目照旧使页面 coverage=unknown，且不为提示多读登记簿。"""
    w = prepared(tmp_path)
    _archive_artifact_tree(w)
    opened, real_open = [], observed.open_readonly_file_beneath
    monkeypatch.setattr(observed, "open_readonly_file_beneath",
                        lambda *args, **kwargs: opened.append(args) or real_open(*args, **kwargs))
    readers = _OwnerReaders(w.source.home, w.source.owner, w.store, w.source.repo,
                            workspace_task_path_template=w.source.workspace_task_path_template)
    with observation_request():
        page = readers.artifacts({"limit": 50})
    # coverage=unknown 只来自该条目的错误被吞掉，说明确实走到了未命中分支。
    assert page.records == () and page.coverage == "unknown"
    assert opened == []


# ---- 读方二、四：执行生命周期与操作回执（同一份真实 runtime.db） ----

def _outcome(name):
    return json.dumps({"args_hash": "h-" + name, "idempotency_scope": "operation", "idempotency_namespace": "ns",
                       "idempotency_key": "k-" + name, "result": {"ok": True}})


@pytest.fixture
def archived(tmp_path):
    """gone 树的回执先由 S2-6 退役（写墓碑），整棵树再由 S2-6b 删掉（水位 = CUTOFF）；tail 树占表尾留下。"""
    path = RuntimeRepository(tmp_path / "runtime.db").db_path
    with closing(sqlite3.connect(path)) as conn:
        _tree(conn, "gone")
        _tree(conn, "tail")
        for name in ("gone", "tail"):
            conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                         "tool_operation_generation,operation_type,status,settled_at,outcome_json,created_at,"
                         "updated_at) VALUES(?,?,?,1,1,'write_file','SUCCEEDED',?,?,?,?)",
                         (f"op-{name}", f"ar-{name}", f"at-{name}-1", OLD, _outcome(name), OLD, OLD))
        conn.commit()
        _set_mode(conn, (retention._RETIRE_MODE_KEY,), "enforce")
        assert _drain(retention.retire_terminal_tool_operations_step, conn, cutoff=CUTOFF, max_rows=60,
                      now=NOW)["retired_tool_operations"] == 1
        _set_mode(conn, trees._TREE_KEYS, "enforce")
        assert _drain(trees.retire_terminal_task_trees_step, conn, cutoff=CUTOFF, max_rows=60, now=NOW,
                      owner_home=tmp_path)["retired_task_trees"] == 1
        assert conn.execute("SELECT agent_run_id FROM tool_operation_tombstones").fetchall() == [("ar-gone",)]
        assert float(conn.execute("SELECT value FROM metadata WHERE key=?",
                                  (trees.TASK_TREES_ARCHIVED_BEFORE_KEY,)).fetchone()[0]) == CUTOFF
    return RuntimeRepository(path, read_only=True)


def _lifecycle_service(repo):
    return SimpleNamespace(runtime=repo, owner_id="local/main", store=None)


def _execution(name, *, thread_id="thread-x", ended_at=OLD + 2):
    return {"run_id": f"run-{name}", "attempt_id": f"at-{name}-1", "thread_id": thread_id, "task_id": None,
            "status": "done", "started_at": _timestamp(OLD), "ended_at": _timestamp(ended_at)}


def test_execution_lifecycle_miss_before_watermark_gives_the_hint(archived):
    with pytest.raises(BusinessError) as raised:
        execution_lifecycle(_lifecycle_service(archived), _execution("gone"))
    assert isinstance(raised.value, ObservationSourceError) and raised.value.code == "RUNTIME_HISTORY_ARCHIVED"
    assert raised.value.details["archived_before"] == _timestamp(CUTOFF)
    assert raised.value.details["reason"] == "OBSERVATION_NOT_FOUND"


@pytest.mark.parametrize("case", ["ended_at_watermark", "ended_after_watermark", "not_ended", "no_watermark",
                                  "bad_watermark"])
def test_execution_lifecycle_miss_without_hint_keeps_not_found(archived, case):
    """守卫：结束时刻不早于水位、没有结束时刻、或没有可用水位时，照旧 OBSERVATION_NOT_FOUND。"""
    ended_at = {"ended_at_watermark": CUTOFF, "ended_after_watermark": CUTOFF + DAY, "not_ended": None}.get(case, OLD + 2)
    if case in ("no_watermark", "bad_watermark"):
        _watermark(archived.db_path, None if case == "no_watermark" else "garbage")
    with pytest.raises(BusinessError) as raised:
        execution_lifecycle(_lifecycle_service(archived), _execution("gone", ended_at=ended_at))
    assert raised.value.code == "OBSERVATION_NOT_FOUND" and raised.value.details == {}


def test_execution_lifecycle_present_row_and_thread_mismatch_are_unchanged(archived):
    """守卫：行还在照旧返回生命周期；行在但线程不符不是未命中，结束时刻早于水位也照旧未找到。"""
    lifecycle, error, retries = execution_lifecycle(_lifecycle_service(archived), _execution("tail"))
    assert lifecycle["attempts"] == [{"attempt_id": "at-tail-1", "status": "done", "started_at": _timestamp(OLD),
                                      "ended_at": _timestamp(OLD + 2)}]
    assert error is None and retries == []
    with closing(sqlite3.connect(archived.db_path)) as db:
        db.execute("UPDATE tasks SET thread_id='thread-a' WHERE task_id='task-tail'")
        db.commit()
    with pytest.raises(BusinessError) as raised:
        execution_lifecycle(_lifecycle_service(archived), _execution("tail", thread_id="thread-b"))
    assert raised.value.code == "OBSERVATION_NOT_FOUND" and raised.value.details == {}


def test_receipt_of_an_archived_run_gives_the_hint(archived, tmp_path):
    with pytest.raises(BusinessError) as raised:
        business_operation_receipt(tmp_path, "local/main", None, archived, "op-gone")
    assert isinstance(raised.value, ObservationSourceError) and raised.value.code == "RUNTIME_HISTORY_ARCHIVED"
    assert raised.value.details["archived_before"] == _timestamp(CUTOFF)
    assert raised.value.details["reason"] == "OBSERVATION_NOT_FOUND"


def test_operations_get_maps_the_hint_to_404_with_archived_before(archived, tmp_path):
    readers = default_observation_readers(tmp_path, "local/main", None, archived)
    service = BusinessObservationService(tmp_path, owner_id="local/main", store=None, runtime=archived,
                                         readers=readers, cursor_key=b"k" * 32)
    actor = BusinessActor("local/main", "qa", service, lambda _action, _facts: True)
    with pytest.raises(BusinessError) as raised:
        service.query("operations.get", {"operation_id": "op-gone"}, actor=actor)
    assert _error_code(raised.value) == ("RUNTIME_HISTORY_ARCHIVED", 404, "not_started")
    details = {item["key"]: item["value"] for item in _error_details(raised.value)}
    assert details["archived_before"] == _timestamp(CUTOFF) and details["reason"] == "OBSERVATION_NOT_FOUND"
    # 同一服务上回执还在的操作照旧返回回执。
    assert service.query("operations.get", {"operation_id": "op-tail"}, actor=actor)["state"] == "completed"


@pytest.mark.parametrize("case", ["present", "settled_after_watermark", "no_watermark", "run_alive", "unknown"])
def test_receipt_without_an_archived_tombstone_keeps_todays_result(archived, tmp_path, case):
    """守卫：回执还在照旧返回；结算不早于水位、没有水位、墓碑所属 run 还在、或没有墓碑时照旧 None（未找到）。"""
    operation = {"present": "op-tail", "run_alive": "op-alive", "unknown": "op-unknown"}.get(case, "op-gone")
    if case == "settled_after_watermark":
        _watermark(archived.db_path, repr(OLD - DAY))
    elif case == "no_watermark":
        _watermark(archived.db_path, None)
    elif case == "run_alive":
        # 只退役了回执行、树还在：没有整树归档，不给提示。
        with closing(sqlite3.connect(archived.db_path)) as db:
            db.execute("INSERT INTO tool_operation_tombstones(operation_id,agent_run_id,attempt_id,"
                       "tool_operation_generation,status,request_fingerprint,settled_at,retired_at) "
                       "VALUES('op-alive','ar-tail','at-tail-1',1,'SUCCEEDED','fp',?,?)", (OLD, NOW))
            db.commit()
    receipt = business_operation_receipt(tmp_path, "local/main", None, archived, operation)
    if case == "present":
        assert receipt == {"operation_id": "op-tail", "state": "completed", "target_refs": ["op-tail"], "error": None}
    else:
        assert receipt is None


def test_receipt_from_another_source_still_wins_over_the_hint(archived, tmp_path):
    """守卫：运行时未命中但业务回执文件里有这条操作时，照旧返回该回执，不给提示。"""
    receipts = tmp_path / "data" / "business" / "receipts"
    receipts.mkdir(parents=True)
    (receipts / "op-gone.json").write_text(json.dumps({"owner_id": "local/main",
                                                       "receipt": {"result": {"space_id": "space-a"}}}),
                                           encoding="utf-8")
    assert business_operation_receipt(tmp_path, "local/main", None, archived, "op-gone") == {
        "operation_id": "op-gone", "state": "completed", "target_refs": ["space-a"], "error": None}


def test_error_taxonomy_declares_the_hint():
    from agent_py_agent.agent.contracts.error_taxonomy import error_contract

    contract = error_contract("RUNTIME_HISTORY_ARCHIVED")
    assert (contract.code, contract.category, contract.retryable, contract.recommended_action) == (
        "RUNTIME_HISTORY_ARCHIVED", "state", False, "change_strategy")
    assert "archived_before" in contract.recovery_hint

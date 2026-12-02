# LLM: 真实压缩写方在读方选择/准备/首次种子物化的各固定点之间提交冷转；读方保持原代次可验证一致快照，不报损坏。
# 模块用途: 覆盖#207 F1：边界读、选择返回后、首次provider种子物化三处冷转交错，重复推进有界及原代次损坏控制组。
from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import compact, message_scan, message_selection
from agent_py_agent.agent.conversation import compact_checkpoint as checkpoints
from agent_py_agent.agent.conversation.compact_guard import ConversationCompactError
from agent_py_agent.agent.conversation.compact_scope import THREAD_COMPACT_SCOPE
from agent_py_agent.agent.conversation.models import ConversationCompactCommit
from agent_py_agent.agent.runtime_errors import DataCorruptionError, data_corruption_detail
from agent_py_agent.tests.test_compact_scoped_checkpoint import compact_case
from agent_py_agent.tests.test_transcript_cold_rotation import _commit_rotation

# 写方线程各同步点的最长等待秒数；只防挂死，不作为时序同步手段。
_WAIT_S = 20


# 函数用途: 构造与发货阈值同量级的线程会话（大正文行），使冷转真实替换热文件。
def _shipped(case, monkeypatch):
    add = case.store.messages.append

    def append_workload(row, *args, **kwargs):
        if str(row.get("metadata", {}).get("dedupe_key", "")).startswith("key-"):
            row = {**row, "content": row["content"] + " complete sample detail" * 3000}
        return add(row, *args, **kwargs)

    monkeypatch.setattr(case.store.messages, "append", append_workload)
    return case


# 函数用途: 主线程会话的压缩夹具（Gateway/来源装载路径）。
def _thread_case(tmp_path, monkeypatch):
    case = compact_case.__wrapped__(tmp_path, monkeypatch)
    case.agent.config = SimpleNamespace()
    return _shipped(case, monkeypatch)


# 函数用途: 子代理线程的压缩夹具（child准备路径），复用原子代理首请求夹具。
def _child_case(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation.agent_thread import ensure_subagent_thread
    from agent_py_agent.tests.test_subagent_first_request_selection import child as child_fixture

    case = compact_case.__wrapped__(tmp_path, monkeypatch)
    case.agent.config = SimpleNamespace()
    host, task, _params = child_fixture.__wrapped__(tmp_path / "actual-child")
    host.backend = case.agent.backend
    host.home_paths = SimpleNamespace(owner_compact_dir=tmp_path / "actual-child" / "compact")
    case.agent, case.store = host, host.conversation_store
    case.thread_id = ensure_subagent_thread(host.subagents, task).thread_id
    return _shipped(case, monkeypatch), task


# LLM: 写方在独立线程追加24行并写好检查点后停在head提交前；读方到达固定点时放行并等写方完成head提交与冷转。
# 类用途: 以事件把一次真实压缩提交（含热文件冷转）放进读方指定的执行点，不用sleep同步。
class _Rotation:
    # 函数用途: 启动写方线程并等它停在提交前。
    def __init__(self, case, monkeypatch):
        self.prepared, self.allowed, self.published = threading.Event(), threading.Event(), threading.Event()
        self.result = {}
        shipped = message_scan.TRANSCRIPT_ROTATE_BYTES

        def before(_checkpoint_id):
            monkeypatch.setattr(message_scan, "TRANSCRIPT_ROTATE_BYTES", shipped)
            self.prepared.set()
            if not self.allowed.wait(_WAIT_S):
                raise AssertionError("writer was not released")

        def run():
            try:
                thread, rows, _original, path = _commit_rotation(case, monkeypatch, before_commit=before)
                self.result.update(thread=thread, rows=rows, path=path)
            except BaseException as exc:
                self.result["error"] = exc
            finally:
                self.published.set()

        self.worker = threading.Thread(target=run)
        self.worker.start()
        assert self.prepared.wait(_WAIT_S)

    # 函数用途: 放行写方并等待其完成head提交与冷转。
    def commit_now(self):
        self.allowed.set()
        assert self.published.wait(_WAIT_S)
        assert "error" not in self.result, self.result.get("error")
        assert self.result["path"].with_suffix(".manifest.json").is_file()

    # 函数用途: 结束写方线程（失败路径也不遗留线程）。
    def close(self):
        self.allowed.set()
        self.worker.join(_WAIT_S)


# 函数用途: 在select_message_snapshot读完清单、复核热inode之前插入冷转（F1原窗口）。
def _rotate_inside_boundary_read(monkeypatch, rotation):
    original = message_scan.transcript_manifest
    fired = []

    def observe(*args, **kwargs):
        result = original(*args, **kwargs)
        if not fired and sys._getframe(1).f_code.co_name == "select_message_snapshot":
            fired.append(True)
            rotation.commit_now()
        return result

    monkeypatch.setattr(message_scan, "transcript_manifest", observe)
    return fired


# 函数用途: 运行子代理准备（延后压缩），返回准备上下文。
def _prepare_child(case, task):
    from agent_py_agent.agent.conversation.agent_thread import (
        AgentThreadTurnInput,
        prepare_subagent_thread_turn,
    )

    return prepare_subagent_thread_turn(
        case.agent, task, turn=AgentThreadTurnInput("continue the case", task.runner_active_attempt_id),
        defer_compact=True,
    )


# 函数用途: 物化子代理准备好的首个provider种子。
def _seed_rows(context):
    from agent_py_agent.agent.conversation.history_seed import seed_provider_history_messages

    return seed_provider_history_messages(context.history_seed)


# 函数用途: 断言准备结果是原代次的完整一致快照，且下一次准备落在新代次与唯一保留行。
def _assert_coherent_then_new_generation(case, task, context, rotation):
    rows = [row.message_id for row in rotation.result["rows"]]
    assert context.compact_source.thread.compact_generation == 0
    assert [row.message_id for row in context.compact_source.messages] == rows
    assert len(_seed_rows(context)) == len(rows)
    fresh = _prepare_child(case, task)
    assert fresh.compact_source.thread.compact_generation == 1
    assert [row.message_id for row in fresh.compact_source.messages] == rows[-1:]


# LLM: 902a5b5上冷转落在清单读与inode复核之间即抛DataCorruptionError（escort w2b_rotate_verified_902a5b51aa_child）。
# 函数用途: child准备：边界读内冷转后在写锁下取得一致边界，保持原代次一致快照。
def test_child_prepare_survives_rotation_inside_boundary_read(tmp_path, monkeypatch):
    case, task = _child_case(tmp_path, monkeypatch)
    rotation = _Rotation(case, monkeypatch)
    try:
        fired = _rotate_inside_boundary_read(monkeypatch, rotation)
        context = _prepare_child(case, task)
    finally:
        rotation.close()
    assert fired == [True]
    _assert_coherent_then_new_generation(case, task, context, rotation)


# 函数用途: Gateway准备：同一窗口冷转不再映射为COMPACT_DATACORRUPTIONERROR，来源为原代次一致快照。
def test_gateway_prepare_survives_rotation_inside_boundary_read(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import request_context

    case = _thread_case(tmp_path, monkeypatch)
    rotation = _Rotation(case, monkeypatch)
    try:
        thread = case.store.threads.require(case.thread_id)
        assert thread.compact_generation == 0
        fired = _rotate_inside_boundary_read(monkeypatch, rotation)
        inputs = request_context.GatewayConversationLoadRequest(
            agent=case.agent, request={}, request_id="concurrent-selection", prompt="continue", defer_compact=True)
        loaded = request_context._load_gateway_compact_context(inputs, case.store, thread)
    finally:
        rotation.close()
    assert fired == [True]
    source = loaded[4]
    assert source.thread.compact_generation == 0
    assert [row.message_id for row in source.messages] == [row.message_id for row in rotation.result["rows"]]
    fresh = compact.load_conversation_compact_source(
        case.agent, case.store, case.store.threads.require(case.thread_id), scope=THREAD_COMPACT_SCOPE)
    assert fresh.thread.compact_generation == 1
    assert [row.message_id for row in fresh.messages] == [rotation.result["rows"][-1].message_id]


# LLM: 902a5b5上冷转落在选择返回后，装载器读最后选中行（compact.py:518）即在退役inode上抛DataCorruptionError。
# 函数用途: child准备：选择返回后冷转，重放经当前布局按虚拟坐标核hash沿用原快照。
def test_child_prepare_survives_rotation_after_selection_returns(tmp_path, monkeypatch):
    case, task = _child_case(tmp_path, monkeypatch)
    rotation = _Rotation(case, monkeypatch)
    original = compact.select_message_snapshot
    fired = []

    def completed_selection(*args, **kwargs):
        result = original(*args, **kwargs)
        if not fired:
            fired.append(True)
            rotation.commit_now()
        return result

    try:
        monkeypatch.setattr(compact, "select_message_snapshot", completed_selection)
        context = _prepare_child(case, task)
    finally:
        rotation.close()
    assert fired == [True]
    monkeypatch.setattr(compact, "select_message_snapshot", original)
    _assert_coherent_then_new_generation(case, task, context, rotation)


# LLM: 902a5b5上准备返回后冷转，首次provider种子物化（history_seed -> tool_ir_history）抛DataCorruptionError。
# 函数用途: 首次种子物化：冷转后仍按原快照逐行核hash物化全部原行，派发前不重新选择。
def test_first_provider_seed_materialization_survives_rotation(tmp_path, monkeypatch):
    case, task = _child_case(tmp_path, monkeypatch)
    rotation = _Rotation(case, monkeypatch)
    try:
        context = _prepare_child(case, task)
        rotation.commit_now()
        provider_rows = _seed_rows(context)
    finally:
        rotation.close()
    assert context.history_seed.compact_generation == 0
    assert len(provider_rows) == len(rotation.result["rows"])
    _assert_coherent_then_new_generation(case, task, context, rotation)


# LLM: 第二次压缩接在第一次冷转之后：追加新行、写gen2检查点并提交，热文件再次被冷转替换。
# 函数用途: 在写方线程完成一次gen1->gen2真实压缩提交与冷转；retained为上一代保留在热尾的行，须一并覆盖。
def _second_rotation(case, monkeypatch, retained):
    done = {}

    def run():
        try:
            before = case.store.threads.require(case.thread_id)
            rows = [case.store.messages.append({
                "thread_id": case.thread_id, "role": "user", "content": f"second-{number}:" + "正文" * 100,
                "metadata": {"dedupe_key": f"key-second-{number}"},
            }) for number in range(24)]
            boundary = case.store.messages.byte_offset_after(case.thread_id, rows[-2].message_id)
            checkpoint_id = checkpoints.write_compact_checkpoint(case.agent, checkpoints.CompactCheckpointRequest(
                thread=before, summary="第二次覆盖", operation_evidence={}, compact_rows=(retained, *rows[:-1]),
                retained_tail=(rows[-1],), source_end_byte_offset=boundary,
                projected_tokens_before=900, projected_tokens_after=300, policy=case.policy, forced=False,
                scope=THREAD_COMPACT_SCOPE,
            ))
            done["thread"] = case.store.threads.update_compact_state(case.thread_id, commit=ConversationCompactCommit(
                summary="第二次覆盖", operation_evidence={}, checkpoint_id=checkpoint_id,
                compacted_through_message_id=rows[-2].message_id, compacted_through_byte_offset=boundary,
                source_messages=before.compact_source_messages + 24, source_tool_pairs=0, publish_thread_view=True,
            ), expected_generation=before.compact_generation)
        except BaseException as exc:
            done["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    worker.join(_WAIT_S)
    assert not worker.is_alive() and "error" not in done, done.get("error")
    return done["thread"]


# LLM: 首次选择期间冷转一次、按锁内新边界重选期间再冷转一次：以既有COMPACT_SOURCE_CHANGED有界结束，
#   原因链保留带字段的选择期来源变化；902a5b5首次冷转即抛DataCorruptionError。
# 函数用途: 重复代次推进只重选一次，不无界重试、不触碰压缩head重置。
def test_repeated_rotation_during_reselection_ends_in_source_changed(tmp_path, monkeypatch):
    case = _thread_case(tmp_path, monkeypatch)
    rotation = _Rotation(case, monkeypatch)
    resets = []
    monkeypatch.setattr(compact, "_reset_unreachable_compact_head",
                        lambda *args, **kwargs: resets.append(kwargs) or pytest.fail("head reset on rotation"))
    position_index = message_selection.message_position_index
    covered_ids = message_selection._covered_ids
    calls = {"index": 0, "covered": 0}

    def first_attempt(*args, **kwargs):
        if threading.current_thread() is threading.main_thread():
            calls["index"] += 1
            if calls["index"] == 1:
                rotation.commit_now()
        return position_index(*args, **kwargs)

    def second_attempt(*args, **kwargs):
        calls["covered"] += threading.current_thread() is threading.main_thread()
        if calls["covered"] == 1 and threading.current_thread() is threading.main_thread():
            assert _second_rotation(case, monkeypatch, rotation.result["rows"][-1]).compact_generation == 2
        return covered_ids(*args, **kwargs)

    try:
        thread = case.store.threads.require(case.thread_id)
        monkeypatch.setattr(message_selection, "message_position_index", first_attempt)
        monkeypatch.setattr(message_selection, "_covered_ids", second_attempt)
        with pytest.raises(ConversationCompactError) as caught:
            compact.load_conversation_compact_source(case.agent, case.store, thread, scope=THREAD_COMPACT_SCOPE)
    finally:
        rotation.close()
    assert caught.value.code == "COMPACT_SOURCE_CHANGED"
    assert calls == {"index": 1, "covered": 1}
    assert resets == []
    cause = caught.value.__cause__
    assert isinstance(cause, DataCorruptionError)
    assert (cause.record_family, cause.invariant) == ("conversation.messages", "stable_source_during_selection")


# LLM: 选择回调把热文件换成不同字节（无冷转，hot_base不变）：仍是DataCorruptionError，带选择期不变量字段，不重选。
# 函数用途: 损坏且未推进的来源控制组：选择期。
def test_unchanged_layout_damage_during_selection_still_raises(tmp_path, monkeypatch):
    case = _thread_case(tmp_path, monkeypatch)
    rows = [case.store.messages.append({
        "thread_id": case.thread_id, "role": "user", "content": f"row-{number}", "metadata": {"dedupe_key": f"k{number}"},
    }) for number in range(3)]
    path = case.store.messages.storage.message_path(case.thread_id)
    calls = []

    def damaging_factory(_positions):
        calls.append(True)
        replacement = path.with_name(path.name + ".replacement")
        replacement.write_bytes(path.read_bytes().replace(b"row-1", b"row-X"))
        replacement.replace(path)
        return lambda _row: True

    with pytest.raises(DataCorruptionError) as caught:
        message_selection.select_message_snapshot(case.store.messages, case.thread_id,
                                                  selector_factory=damaging_factory)
    assert calls == [True]
    detail = data_corruption_detail(caught.value)
    assert (detail["record_family"], detail["invariant"], detail["record_key"]) == (
        "conversation.messages", "stable_source_during_selection", f"thread:{case.thread_id}")
    assert len(rows) == 3


# 函数用途: 损坏且未推进的来源控制组：重放期（换文件但无冷转）仍拒绝并带重放期不变量字段。
def test_unchanged_layout_damage_during_replay_still_raises(tmp_path, monkeypatch):
    case = _thread_case(tmp_path, monkeypatch)
    for number in range(3):
        case.store.messages.append({"thread_id": case.thread_id, "role": "user", "content": f"row-{number}",
                                    "metadata": {"dedupe_key": f"k{number}"}})
    selected = message_selection.select_message_snapshot(case.store.messages, case.thread_id)
    path = Path(selected.path)
    replacement = path.with_name(path.name + ".replacement")
    replacement.write_bytes(path.read_bytes().replace(b"row-2", b"row-Y"))
    replacement.replace(path)
    with pytest.raises(DataCorruptionError) as caught:
        tuple(selected)
    detail = data_corruption_detail(caught.value)
    assert (detail["record_family"], detail["invariant"], detail["record_key"]) == (
        "conversation.messages", "stable_source_during_replay", f"thread:{case.thread_id}")

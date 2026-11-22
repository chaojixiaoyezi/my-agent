"""B13 与 B08 同步边界的原执行器回归。"""
import threading

from agent_py_agent.agent.common.cancellation import CancellationToken
from agent_py_agent.agent.tooling.owner_tool_scheduler import OwnerToolScheduler, ToolWorkItem
from agent_py_agent.tests.test_tool_program import Probe, run


def test_program_inline_child_settles_before_original_owner_slot_is_reused(tmp_path):
    scheduler = OwnerToolScheduler.for_owner(tmp_path, 1)
    cancel = CancellationToken()
    seen = []
    probe = Probe()
    child_entered, release_child = threading.Event(), threading.Event()
    original = probe.execute

    def inside_child(params):
        seen.append(("child", threading.get_ident()))
        child_entered.set()
        assert release_child.wait(5)
        cancel.cancel("fixture")
        return original(params)

    probe.execute = inside_child

    def parent():
        seen.append(("parent", threading.get_ident()))
        return run(tmp_path, [
            {"id": "first", "tool": "probe", "arguments": {"value": "once"}},
            {"id": "cancelled", "tool": "probe", "arguments": {}},
        ], probe=probe, owner_scope_root=str(tmp_path), cancellation_token=cancel,
            trusted_run_context={"nested_tool_result_sink": observe})

    def observe(call, result):
        seen.append(("audit", call.call_id, call.run_id, call.attempt_id, result.status))

    work = scheduler.submit(ToolWorkItem("parent", parent))
    assert child_entered.wait(5)
    next_work = scheduler.submit(ToolWorkItem("next", lambda: "fresh"))
    assert not next_work.done()
    release_child.set()
    result, _ = work.result(5)

    assert next_work.result(5) == "fresh"
    assert seen[0][1] == seen[1][1]
    assert seen[2:] == [
        ("audit", "test-call/0:0", "test-run", "test-attempt", "succeeded"),
        ("audit", "test-call/1:0", "test-run", "test-attempt", "cancelled"),
    ]
    assert [row["value"] for row in probe.calls] == ["once"]
    assert not result.ok


def test_program_rejects_other_owner_while_holding_parent_permit(tmp_path):
    foreign = tmp_path / "other"
    foreign.mkdir()
    scheduler = OwnerToolScheduler.for_owner(tmp_path, 1)
    probe = Probe()
    work = scheduler.submit(ToolWorkItem("parent", lambda: run(
        tmp_path, [{"id": "denied", "tool": "probe", "arguments": {}}],
        probe=probe, owner_scope_root=str(foreign),
    )))
    result, _ = work.result(5)
    assert not result.ok
    assert probe.calls == []

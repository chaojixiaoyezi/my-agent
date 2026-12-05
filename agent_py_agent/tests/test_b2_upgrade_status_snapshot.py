"""PROD-2：/status 快照经唯一渲染器展示全部已核实事实；未知不是 0；页脚只在确有未知类别时出现；TUI 原文逐字节不变。"""

from agent_py_agent.agent.conversation.control_commands import (
    ConversationTaskStatus,
    NamedConversationWorkStatus,
    render_conversation_task_status,
)
from agent_py_agent.tests.test_b5a_s1_status_false_idle import _drain, _record, _snapshot
from agent_py_agent.tests.test_b5a_s1_status_false_idle import spool as spool  # noqa: F401

_FOOTER = "部分详情尚未核验。"


def _full_status(**changes):
    values = dict(
        state="running", task="整理 /home/example/project/report.md", elapsed_seconds=125.0, queued_count=2,
        recent_progress="读取文件", subagent_total=3, subagent_running=1, subagent_done=1, subagent_failed=1,
        subagent_other_labels=(("宿主停机中断", 1),), model_name="echo-model", user_role="管理员",
        active_mcp_subprocess_count=0,
        permission_mode="审批 auto（来源 owner）", compact_generation=4, verbose_level="normal",
        durable_work=(NamedConversationWorkStatus("goal", "g1", "running", 61.0),), quarantined_wakes=1,
    )
    values.update(changes)
    return ConversationTaskStatus(**values)


def test_tui_render_is_byte_identical_golden():
    expected = (
        "状态：运行中\n用户身份：管理员\n执行权限：审批 auto（来源 owner）\n任务：整理 report.md\n已运行：2分5秒\n"
        "最近进展：读取文件\n执行情况：主代理 1；子代理 3（运行 1，完成 1，异常 1：宿主停机中断 1）\n"
        "活跃 MCP 子进程：0\n等待中的消息：2\n"
        "模型：echo-model\n本会话累计模型用量：未知。\n上下文：当前占用未知（尚无本代调用快照）\n压缩次数：4\n"
        "过程显示：normal\nGoal：\n- g1｜1分1秒｜running\n"
        "已结案的后台唤醒：1 条（反复失败、不再自动领取；管理员可用 /wakes 查看）"
    )
    assert render_conversation_task_status(_full_status()).encode("utf-8") == expected.encode("utf-8")
    idle = render_conversation_task_status(ConversationTaskStatus())
    assert "执行情况：主代理 0；子代理 0（运行 0，完成 0，异常 0）" in idle and _FOOTER not in idle


def test_unknown_counts_are_marked_never_zero_and_drive_the_footer():
    unknown = _full_status(subagent_total=None, subagent_running=None, subagent_done=None, subagent_failed=None,
                           queued_count=None, model_name=None, monitors=None, im_task_status=None, durable_work=None)
    text = render_conversation_task_status(unknown)
    assert "执行情况：主代理 1；子代理 未核验" in text
    assert "None" not in text and "子代理 0" not in text and "等待中的消息" not in text
    assert "模型：" not in text and "Goal：" not in text and text.endswith(_FOOTER)
    running_known = render_conversation_task_status(_full_status(subagent_total=None, subagent_done=None,
                                                                 subagent_failed=None))
    assert "执行情况：主代理 1；子代理 运行 1（总数、完成、异常未核验）" in running_known
    assert running_known.endswith(_FOOTER)
    for field in ("queued_count", "model_name", "monitors", "im_task_status", "durable_work"):
        assert render_conversation_task_status(_full_status(**{field: None})).endswith(_FOOTER), field
    assert _FOOTER not in render_conversation_task_status(_full_status())


def test_gateway_snapshot_renders_known_facts_through_the_single_renderer(spool):  # noqa: F811
    paths, _wakes, root = spool
    write = paths.processing / "mine.json"
    import json

    write.write_text(json.dumps(_record("mine", "alice", status="processing")), encoding="utf-8")
    _drain(paths)
    result, coverage = _snapshot(paths, root)
    assert result["ok"] is True and coverage == "partial", result
    message = result["message"]
    for line in ("状态：运行中", "用户身份：普通用户", "任务：mine",
                 "执行情况：主代理 1；子代理 0（运行 0，完成 0，异常 0）",
                 "本会话累计模型用量：未知。", "上下文：当前占用未知（尚无本代调用快照）"):
        assert line in message.splitlines(), (line, message)
    facts = result["task_status"]
    assert facts["monitors"]["total"] == 0 and facts["queued_count"] == 0
    assert facts["subagent_total"] == 0 and facts["durable_work"] == ()
    assert _FOOTER not in message

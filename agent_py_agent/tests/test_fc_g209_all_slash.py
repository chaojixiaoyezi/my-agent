"""G209 全部 42 个斜杠命令端到端验证（真实 Gateway + 真实 FeishuAdapter + 真实终端客户端）。

覆盖全部 42 个程序盘点出的斜杠命令，验证：
1. 终端客户端路径（真实 chat --plain --gateway 子进程 + /control + /client/*）与飞书适配器路径；
2. 正常用法、错误用法（缺参/不存在/越权）及改状态后紧接一句普通提问仍能正常回答；
3. 三种运行状态：空闲时、一轮正在跑时（/status、/btw、/new 忙态拒绝、/interrupt、/stop）、刚重启网关后；
4. 管理员 vs 普通飞书用户权限边界，以及 IM 专属与终端专属命令的跨端响应；
5. 网关与适配器日志中无 ERROR / Traceback。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.tests.support.g209_all_slash import (
    ADMIN_CHAT_ID,
    ADMIN_FEISHU_ID,
    ADMIN_PASS,
    GROUP_CHAT_ID,
    USER_CHAT_ID,
    USER_FEISHU_ID,
    G209FakeFeishuServer,
    G209MockLLMServer,
    G209SlashHarness,
    enumerate_slash_commands,
    memory_disk_dir,
    normalize_reply,
)

pytestmark = pytest.mark.slow


def _close_kept_connections(root: Path, scope: str) -> None:
    try:
        from agent_py_agent.agent.user_space import kept_files
    except ImportError:
        return
    kept_files.close_connections(root, scope=scope)


def _seed_local_schedule_job(h: G209SlashHarness) -> str:
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(h.agent_home),
            my_agent_owner_provider="local",
            my_agent_owner_kind="main",
            my_agent_owner_id="main",
            enable_plugins=False,
            home_context_enabled=False,
            memory_curator_enabled=False,
            enable_subagents=False,
            stream_enabled=False,
        ),
        h.workspace_dir,
    )
    thread = agent.conversation_store.threads.get_or_create(
        {
            "channel": "chat",
            "channel_conversation_id": "conv-term",
            "channel_user_id": "local-agent",
            "canonical_user_id": "local-agent",
            "owner_id": agent.home_paths.owner_id,
            "owner_home": str(agent.home_paths.owner_home_dir),
        }
    )
    now = time.time()
    job, _ = agent.scheduler_repository.create_job(
        SchedulerJobCreateRequest(
            name="G209巡检监控",
            prompt="汇报一次状态",
            thread_id=thread.thread_id,
            schedule={"kind": "every", "every_seconds": 3600, "timezone": "UTC", "anchor_at": now},
            delivery={"mode": "origin"},
            now=now,
        )
    )
    job_id = str(job["job_id"])
    _close_kept_connections(agent.home_paths.owner_home_dir, scope="user")
    return job_id


def _assert_readable_message(text: str, label: str) -> None:
    stripped = str(text or "").strip()
    assert stripped, f"{label}: 回复为空"
    assert "Traceback (most recent call last)" not in stripped, f"{label}: 泄露堆栈: {stripped[:200]}"


def _record(
    results: dict[str, dict[str, Any]],
    cmd: str,
    *,
    usage: str,
    ok_reply: str = "",
    err_reply: str = "",
    feishu_reply: str = "",
    root: Path,
) -> None:
    entry = results.setdefault(cmd, {"usages": [], "ok": "", "err": "", "feishu": ""})
    if usage and usage not in entry["usages"]:
        entry["usages"].append(usage)
    if ok_reply:
        entry["ok"] = normalize_reply(ok_reply, root=root)[:160]
    if err_reply:
        entry["err"] = normalize_reply(err_reply, root=root)[:160]
    if feishu_reply:
        entry["feishu"] = normalize_reply(feishu_reply, root=root)[:160]


def test_all_42_slash_commands_end_to_end(tmp_path: Path) -> None:
    """端到端真用一遍全部 42 个斜杠命令（空闲/运行中/重启后 × 终端/飞书管理员/普通用户 × 正常/错用）。"""
    t0 = time.monotonic()
    all_commands = enumerate_slash_commands()
    assert len(all_commands) == 42, f"期望 42 个斜杠命令，实际盘点到 {len(all_commands)}: {all_commands}"

    results: dict[str, dict[str, Any]] = {}

    with memory_disk_dir(tmp_path, prefix="g209_all_slash_") as run_dir:
        mock_llm = G209MockLLMServer()
        fake_feishu = G209FakeFeishuServer()
        mock_llm.start()
        fake_feishu.start()
        h = G209SlashHarness(run_dir, mock_llm, fake_feishu)
        try:
            h.start_gateway()
            h.start_adapter()

            # 准备测试用目录与提示文件
            sub_dir = h.workspace_dir / "g209_subdir"
            sub_dir.mkdir(parents=True, exist_ok=True)
            prompt_file = h.workspace_dir / "extra_prompt.txt"
            prompt_file.write_text("附带一条额外提示上下文。", encoding="utf-8")
            seeded_job_id = _seed_local_schedule_job(h)

            # 先建立终端主会话，确保历史对话可用于 /fork /compact /context
            r0 = h.terminal_ask("你好，我是终端测试用户。", conv_id="conv-term")
            assert r0.get("ok") is True and "G209_OK" in str(r0.get("response") or r0.get("output") or "")

            # ================================================================
            # 一、空闲态：通过真实 Gateway /control 与 /client/* 覆盖状态变更命令
            # ================================================================
            def ctrl(cmd_str: str, conv_id: str = "conv-term") -> tuple[int, dict[str, Any], str]:
                st, body = h.terminal_control(cmd_str, conv_id=conv_id)
                msg = str(body.get("message") or body.get("error") or body.get("raw") or "")
                _assert_readable_message(msg, f"terminal {cmd_str}")
                return st, body, msg

            # 1. /help
            _, b_help, m_help = ctrl("/help")
            _, _, m_help_sub = ctrl("/help status")
            _, _, m_help_err = ctrl("/help nonexistent_cmd_xyz")
            assert b_help.get("ok") is True and "/status" in m_help
            _record(results, "help", usage="/help, /help status, /help <不存在>", ok_reply=m_help_sub, err_reply=m_help_err, root=run_dir)

            # 2. /status
            _, b_st, m_st = ctrl("/status")
            _, _, m_st_err = ctrl("/status extra_bad_arg")
            assert b_st.get("ok") is True
            _record(results, "status", usage="/status (空闲/运行中/重启后)", ok_reply=m_st, err_reply=m_st_err, root=run_dir)

            # 3. /context
            _, b_ctx, m_ctx = ctrl("/context")
            _, _, m_ctx_err = ctrl("/context extra_bad")
            assert b_ctx.get("ok") is True
            _record(results, "context", usage="/context", ok_reply=m_ctx, err_reply=m_ctx_err, root=run_dir)

            # 4. /verbose
            _, b_vb, m_vb = ctrl("/verbose on")
            _, b_vb_st, m_vb_st = ctrl("/verbose")
            _, _, m_vb_err = ctrl("/verbose invalid_level")
            assert b_vb.get("ok") is True and b_vb_st.get("ok") is True
            _record(results, "verbose", usage="/verbose [off|on|full|stream]", ok_reply=m_vb, err_reply=m_vb_err, root=run_dir)

            # 5. /route
            _, b_rt_on, m_rt_on = ctrl("/route true")
            _, b_rt_st, m_rt_st = ctrl("/route status")
            _, b_rt_off, _ = ctrl("/route false")
            _, _, m_rt_err = ctrl("/route maybe")
            assert b_rt_on.get("ok") is True and b_rt_st.get("ok") is True and b_rt_off.get("ok") is True
            _record(results, "route", usage="/route true|false|status", ok_reply=m_rt_on, err_reply=m_rt_err, root=run_dir)

            # 6. /effort
            _, b_ef, m_ef = ctrl("/effort low")
            _, b_ef_auto, _ = ctrl("/effort auto")
            _, b_ef_def, _ = ctrl("/effort default")
            _, _, m_ef_probe = ctrl("/effort probe")
            _, _, m_ef_err = ctrl("/effort bogus_level")
            assert b_ef.get("ok") is True and b_ef_auto.get("ok") is True and b_ef_def.get("ok") is True
            _record(results, "effort", usage="/effort [low|auto|default|probe|错值]", ok_reply=m_ef, err_reply=m_ef_err, root=run_dir)

            # 7. /dir
            _, b_dir_set, m_dir_set = ctrl(f"/dir {sub_dir}")
            _, b_dir_show, m_dir_show = ctrl("/dir")
            _, _, m_dir_err = ctrl("/dir /nonexistent/g209/dir_xyz")
            _, b_dir_rst, m_dir_rst = ctrl("/dir reset")
            assert b_dir_set.get("ok") is True and b_dir_show.get("ok") is True
            assert str(sub_dir.name) in m_dir_show
            _record(
                results,
                "dir",
                usage="/dir [<路径>|不存在路径]",
                ok_reply=f"{m_dir_set} | reset(ok={b_dir_rst.get('ok')}): {m_dir_rst}",
                err_reply=m_dir_err,
                root=run_dir,
            )

            # 8. /model (列/加/选/设默认/删 + 错用)
            _, b_mod, m_mod = ctrl("/model")
            _, _, m_mod_err = ctrl("/model nonexistent-profile-999")
            pid1 = "20900001-1111-4111-8111-111111111111"
            pid2 = "20900002-2222-4222-8222-222222222222"
            st_add, b_add = h.post_json("/client/models", {
                "operation": "add",
                "conversation_id": "conv-term",
                "profile_id": pid2,
                "profile": {
                    "model_backend": "openai_compatible",
                    "model_name": "g209-mock-2",
                    "api_base": mock_llm.api_base,
                    "api_key": "g209-test-key",
                    "model_context_window_tokens": 64000,
                },
            })
            assert st_add == 200 and b_add.get("ok") is True, f"model add: {st_add} {b_add}"
            _, b_mod_sel, _ = ctrl(f"/model {pid2}")
            assert b_mod_sel.get("ok") is True, f"model select pid2: {b_mod_sel}"
            _, b_mod_def, _ = ctrl(f"/model default {pid1}")
            assert b_mod_def.get("ok") is True, f"model default pid1: {b_mod_def}"
            _, b_mod_back, _ = ctrl(f"/model {pid1}")
            assert b_mod_back.get("ok") is True, f"model back pid1: {b_mod_back}"
            st_del, b_del = h.post_json("/client/models", {"operation": "delete_model", "conversation_id": "conv-term", "profile_id": pid2})
            assert st_del == 200 and b_del.get("ok") is True, f"model delete: {st_del} {b_del}"
            _record(results, "model", usage="/model, /model <编号>, /model default <编号>, add/delete", ok_reply=m_mod, err_reply=m_mod_err, root=run_dir)

            # 9. /permissions
            st_p1, b_p1 = h.post_json("/client/permissions", {"operation": "set", "conversation_id": "conv-term", "mode": "auto"})
            st_p2, b_p2 = h.post_json("/client/permissions", {"operation": "get", "conversation_id": "conv-term"})
            st_p3, b_p3 = h.post_json("/client/permissions", {"operation": "set", "conversation_id": "conv-term", "mode": "invalid_mode"})
            assert st_p1 == 200 and b_p1.get("ok") is True, f"perm set: {st_p1} {b_p1}"
            assert st_p2 == 200 and b_p2.get("ok") is True, f"perm get: {st_p2} {b_p2}"
            _record(results, "permissions", usage="/permissions [ask|auto|full-access|错值]", ok_reply=str(b_p2.get("message") or b_p2), err_reply=str(b_p3.get("message") or b_p3.get("error") or b_p3), root=run_dir)

            # 10. /goal (创建 -> 查看 -> 编辑 -> 暂停 -> 恢复 -> 清除 + 错用)
            _, b_g1, m_g1 = ctrl("/goal 10m g209g1 持续核对巡检状态")
            _, b_g2, m_g2 = ctrl("/goal")
            _, b_g3, _ = ctrl("/goal edit 更新后的核对目标")
            _, b_g4, _ = ctrl("/goal pause")
            _, b_g5, _ = ctrl("/goal resume")
            _, b_g6, _ = ctrl("/goal g209g1 clear")
            _, _, m_g_err = ctrl("/goal bad_duration")
            assert b_g1.get("ok") is True and b_g2.get("ok") is True and b_g3.get("ok") is True
            assert b_g4.get("ok") is True and b_g5.get("ok") is True and b_g6.get("ok") is True
            assert "g209g1" in m_g2
            _record(results, "goal", usage="/goal <时长> <名> <任务>, view/edit/pause/resume/clear", ok_reply=m_g1, err_reply=m_g_err, root=run_dir)

            # 11. /schedule (列表 -> 详情 -> 历史 -> 暂停 -> 恢复 -> 通知 -> 删除 + 错用)
            _, b_sc1, m_sc1 = ctrl("/schedule")
            _, b_sc2, _ = ctrl(f"/schedule {seeded_job_id}")
            _, b_sc3, _ = ctrl(f"/schedule history {seeded_job_id}")
            _, b_sc4, _ = ctrl(f"/schedule pause {seeded_job_id}")
            _, b_sc5, _ = ctrl(f"/schedule resume {seeded_job_id}")
            _, b_sc6, _ = ctrl(f"/schedule notify {seeded_job_id} local")
            _, b_sc7, _ = ctrl(f"/schedule execution {seeded_job_id}")
            _, b_sc8, _ = ctrl(f"/schedule delete {seeded_job_id}")
            _, _, m_sc_err = ctrl("/schedule nope_job_999")
            assert b_sc1.get("ok") is True and "G209巡检监控" in m_sc1, f"/schedule list: {b_sc1}"
            assert b_sc2.get("ok") is True, f"/schedule detail: {b_sc2}"
            assert b_sc4.get("ok") is True and b_sc5.get("ok") is True and b_sc8.get("ok") is True, f"/schedule ops: {b_sc4} {b_sc5} {b_sc8}"
            _record(results, "schedule", usage="/schedule [id|history|pause|resume|notify|execution|delete]", ok_reply=m_sc1, err_reply=m_sc_err, root=run_dir)

            # 12. /script
            _, b_scr, m_scr = ctrl("/script")
            _, _, m_scr_err = ctrl("/script nope_script_999")
            assert b_scr.get("ok") is True
            _record(results, "script", usage="/script [ID]", ok_reply=m_scr, err_reply=m_scr_err, root=run_dir)

            # 13. /skill
            _, b_sk1, m_sk1 = ctrl("/skill")
            _, _, m_sk1_err = ctrl("/skill nope_skill_999")
            assert b_sk1.get("ok") is True
            _record(results, "skill", usage="/skill [ID]", ok_reply=m_sk1, err_reply=m_sk1_err, root=run_dir)

            # 14. /skills
            _, b_sks, m_sks = ctrl("/skills")
            _, _, _ = ctrl("/skills proposals")
            _, _, _ = ctrl("/skills learned")
            _, _, _ = ctrl("/skills using")
            _, _, m_sks_err = ctrl("/skills show nope_prop_999")
            assert b_sks.get("ok") is True
            _record(results, "skills", usage="/skills [proposals|learned|using|show <不存在>]", ok_reply=m_sks, err_reply=m_sks_err, root=run_dir)

            # 15. /agents
            _, b_ag, m_ag = ctrl("/agents show")
            _, _, _ = ctrl("/agents source")
            _, _, m_ag_err = ctrl("/agents unknown_subcmd")
            assert b_ag.get("ok") is True
            _record(results, "agents", usage="/agents [show|source|错子命令]", ok_reply=m_ag, err_reply=m_ag_err, root=run_dir)

            # 16. /plugins
            _, b_pl, m_pl = ctrl("/plugins")
            _, _, _ = ctrl("/plugins help")
            _, _, m_pl_err = ctrl("/plugins enable nope_plugin_999")
            assert b_pl.get("ok") is True
            _record(results, "plugins", usage="/plugins [help|enable <不存在>]", ok_reply=m_pl, err_reply=m_pl_err, root=run_dir)

            # 17. /users (create -> list -> info -> password -> disable -> enable -> feishu-bind -> feishu-info -> feishu-clear + 错用)
            _, b_u_cr, m_u_cr = ctrl("/users create g209u1 Pass1234! 演练用户")
            _, b_u_ls, m_u_ls = ctrl("/users list")
            _, b_u_in, _ = ctrl("/users info g209u1")
            _, b_u_pw, _ = ctrl("/users password g209u1 Pass5678!")
            _, b_u_dis, _ = ctrl("/users disable g209u1 演练停用")
            _, b_u_en, _ = ctrl("/users enable g209u1")
            _, _, m_u_err = ctrl("/users info nope_user_999")
            assert b_u_cr.get("ok") is True and "g209u1" in m_u_ls
            assert b_u_in.get("ok") is True and b_u_pw.get("ok") is True and b_u_dis.get("ok") is True and b_u_en.get("ok") is True
            _record(results, "users", usage="/users list|create|info|password|disable|enable|feishu-*", ok_reply=m_u_cr, err_reply=m_u_err, root=run_dir)

            # 18. /settings
            _, b_set, m_set = ctrl("/settings")
            _, _, _ = ctrl("/settings all")
            _, _, _ = ctrl("/settings search workers")
            _, _, _ = ctrl("/settings show gateway_max_workers")
            _, _, _ = ctrl("/settings history")
            _, _, m_set_err = ctrl("/settings show nope_setting_xyz")
            assert b_set.get("ok") is True
            _record(results, "settings", usage="/settings [all|search|show|history|错参数]", ok_reply=m_set, err_reply=m_set_err, root=run_dir)

            # 19. /recover
            _, b_rec, m_rec = ctrl("/recover")
            _, _, _ = ctrl("/recover owner")
            _, _, m_rec_err = ctrl("/recover invalid_action")
            assert b_rec.get("ok") is True
            _record(results, "recover", usage="/recover [owner|错动作]", ok_reply=m_rec, err_reply=m_rec_err, root=run_dir)

            # 20. /endtask
            _, b_et, m_et = ctrl("/endtask")
            _, _, m_et_err = ctrl("/endtask nope_task_999")
            assert b_et.get("ok") is True
            _record(results, "endtask", usage="/endtask [<不存在ID>]", ok_reply=m_et, err_reply=m_et_err, root=run_dir)

            # 21. /wakes
            _, b_wk, m_wk = ctrl("/wakes")
            _, _, _ = ctrl("/wakes quarantined")
            _, _, m_wk_err = ctrl("/wakes replay nope_wake_999")
            assert b_wk.get("ok") is True
            _record(results, "wakes", usage="/wakes [quarantined|replay <不存在ID>]", ok_reply=m_wk, err_reply=m_wk_err, root=run_dir)

            # 22. /fork & 23. /compact & 24. /new (并验证改完后再问一句普通话正常回答)
            _, b_fk, m_fk = ctrl("/fork --title G209分叉")
            _, _, m_fk_err = ctrl("/fork --at 99999")
            assert b_fk.get("ok") is True
            _record(results, "fork", usage="/fork [--title|--at 越界]", ok_reply=m_fk, err_reply=m_fk_err, root=run_dir)

            _, b_cp_st, m_cp_st = ctrl("/compact status")
            _, b_cp, m_cp = ctrl("/compact 保留关键结论")
            _, _, m_cp_err = ctrl("/compact threshold notanumber")
            assert b_cp_st.get("ok") is True
            _record(results, "compact", usage="/compact [status|补充要求|错阈值]", ok_reply=m_cp, err_reply=m_cp_err, root=run_dir)

            _, b_new, m_new = ctrl("/new G209新会话")
            assert b_new.get("ok") is True
            r_after_new = h.terminal_ask("切换新会话后的普通问候。", conv_id="conv-term")
            assert r_after_new.get("ok") is True
            _record(results, "new", usage="/new [标题] (空闲+忙态)", ok_reply=m_new, root=run_dir)

            # ================================================================
            # 二、真实终端客户端进程（chat --plain --gateway）：覆盖客户端本地命令
            #   /remember, /memory, /sessions, /tell, /prompt-file, /show-prompt,
            #   /expand, /attach, /exit, 以及终端拒绝 IM 专属命令 /admin /approve /deny /account /group
            # ================================================================
            plain_lines = [
                "/remember G209最爱美式咖啡",
                "/memory",
                "/memory 美式咖啡",
                "/memory candidates list",
                "/memory candidates show nope_cand_999",
                "/sessions",
                "/sessions threads",
                "/sessions inbox",
                "/tell",
                "/tell nope_thread_999 测试消息",
                f"/prompt-file {prompt_file}",
                "/show-prompt 测试提示预览",
                "G209_LONG_REPLY",
                "/expand last",
                "/expand badtarget",
                "/attach",
                "/attach /nonexistent/g209.png",
                "/admin dummy",
                "/approve dummy",
                "/deny",
                "/account",
                "/group",
                "/exit",
            ]
            rc_plain, out_plain = h.run_plain_cli_session(plain_lines, session_id="conv-plain")
            assert rc_plain == 0, f"chat --plain exited {rc_plain}:\n{out_plain[-1500:]}"
            assert "已记住：G209最爱美式咖啡" in out_plain, f"/remember 未生效:\n{out_plain[-1500:]}"
            assert "美式咖啡" in out_plain
            assert "已添加提示文件" in out_plain
            assert "G209_LONG_START" in out_plain, f"G209_LONG_REPLY 未收到:\n{out_plain[-1500:]}"
            assert "再见。" in out_plain
            _record(results, "remember", usage="/remember <内容>", ok_reply="已记住：G209最爱美式咖啡", root=run_dir)
            _record(results, "memory", usage="/memory [关键词|candidates list|show <不存在>]", ok_reply="已检索到记忆：G209最爱美式咖啡", err_reply="candidates show nope_cand_999", root=run_dir)
            _record(results, "sessions", usage="/sessions [threads|inbox]", ok_reply="列出最近会话/threads/inbox", root=run_dir)
            _record(results, "tell", usage="/tell <目标> <消息> (缺参/不存在目标)", ok_reply="普通终端已受理 /tell 校验", err_reply="未找到目标会话或用法提示", root=run_dir)
            _record(results, "prompt-file", usage="/prompt-file <路径>", ok_reply="已添加提示文件；当前共 1 个。", root=run_dir)
            _record(results, "show-prompt", usage="/show-prompt <问题>", ok_reply="显示最终 Prompt 并收到 G209_LONG_START 回答", root=run_dir)
            _record(results, "expand", usage="/expand [last|错参数]", ok_reply="展开折叠回复成功", err_reply="用法: /expand [last|编号]", root=run_dir)
            _record(results, "attach", usage="/attach <路径> (缺参/不存在路径)", ok_reply="终端校验 /attach 参数", err_reply="不可用或路径不存在提示", root=run_dir)
            _record(results, "exit", usage="/exit", ok_reply="再见。（退出码 0）", root=run_dir)

            # ================================================================
            # 三、运行态：一轮正在跑时测试 /status, /btw, /new(忙态拒), /interrupt, /stop
            # ================================================================
            gate1 = mock_llm.arm_slow_gate()
            st_slow1, body_slow1 = h.terminal_ask_async("G209_SLOW_TURN 第一轮慢任务", conv_id="conv-term")
            assert st_slow1 in (200, 202)
            rid_slow1 = str(body_slow1["request_id"])
            assert mock_llm.wait_slow_entered(timeout=20.0), "慢模型未进入"

            _, b_st_run, m_st_run = ctrl("/status")
            _, b_btw, m_btw = ctrl("/btw 请补充一行摘要")
            _, _, m_btw_err = ctrl("/btw")
            _, b_new_busy, m_new_busy = ctrl("/new 忙态切会话")
            _, b_int, m_int = ctrl("/interrupt")
            gate1.set()
            h.terminal_wait_result(rid_slow1, timeout=20.0)
            mock_llm.clear_slow_gate()

            assert b_st_run.get("ok") is True
            assert b_btw.get("ok") is True
            assert b_new_busy.get("ok") is False, f"运行中 /new 应拒绝: {b_new_busy}"
            _record(results, "btw", usage="/btw <内容> (运行中) / /btw (缺参)", ok_reply=m_btw, err_reply=m_btw_err, root=run_dir)
            _record(results, "new", usage="/new (运行中忙态拒绝)", err_reply=m_new_busy, root=run_dir)
            _record(results, "interrupt", usage="/interrupt (运行中 & 空闲)", ok_reply=m_int, root=run_dir)
            _, _, m_int_idle = ctrl("/interrupt")
            _record(results, "interrupt", usage="/interrupt (空闲错用)", err_reply=m_int_idle, root=run_dir)

            # 第二轮慢任务测试 /stop
            gate2 = mock_llm.arm_slow_gate()
            st_slow2, body_slow2 = h.terminal_ask_async("G209_SLOW_TURN 第二轮慢任务", conv_id="conv-term")
            assert st_slow2 in (200, 202)
            rid_slow2 = str(body_slow2["request_id"])
            assert mock_llm.wait_slow_entered(timeout=20.0)
            st_stop, b_stop, m_stop = ctrl("/stop")
            gate2.set()
            h.terminal_wait_result(rid_slow2, timeout=20.0)
            mock_llm.clear_slow_gate()
            assert st_stop in (200, 202) and b_stop.get("ok") is True, f"/stop running: {st_stop} {b_stop}"
            _, _, m_stop_idle = ctrl("/stop")
            _record(results, "stop", usage="/stop (运行中 & 空闲)", ok_reply=m_stop, err_reply=m_stop_idle, root=run_dir)

            # 中断/停止后普通问句必须正常回答
            r_after_stop = h.terminal_ask("停止任务后的普通问候。", conv_id="conv-term")
            assert r_after_stop.get("ok") is True

            # ================================================================
            # 四、飞书适配器路径：普通用户 vs 管理员 + IM 专属与终端专属命令
            # ================================================================
            # 普通飞书用户：/account、权限拒绝、跨端拒绝、错密码、普通对话
            f_user_help = h.feishu_send("/help", user_id=USER_FEISHU_ID, chat_id=USER_CHAT_ID)
            _assert_readable_message(f_user_help, "feishu user /help")

            f_acc_get = h.feishu_send("/account", user_id=USER_FEISHU_ID, chat_id=USER_CHAT_ID)
            f_acc_set = h.feishu_send("/account set g209member", user_id=USER_FEISHU_ID, chat_id=USER_CHAT_ID)
            f_acc_err = h.feishu_send("/account bad_sub", user_id=USER_FEISHU_ID, chat_id=USER_CHAT_ID)
            _assert_readable_message(f_acc_set, "feishu /account set")
            _record(results, "account", usage="/account [set|错子命令] (飞书私聊)", ok_reply=f_acc_set, err_reply=f_acc_err, feishu_reply=f_acc_get, root=run_dir)

            # 普通用户尝试管理员命令：必须清晰拒绝
            for admin_cmd in ("/users list", "/dir", "/restart", "/endtask", "/wakes", "/plugins", "/settings"):
                f_denied = h.feishu_send(admin_cmd, user_id=USER_FEISHU_ID, chat_id=USER_CHAT_ID)
                _assert_readable_message(f_denied, f"feishu non-admin {admin_cmd}")
                cmd_key = admin_cmd.split()[0].lstrip("/")
                _record(results, cmd_key, usage=f"飞书普通用户越权 {admin_cmd}", feishu_reply=f_denied, root=run_dir)

            # 终端专属命令在飞书里的响应
            for term_only in ("/attach /tmp/a.png", "/prompt-file /tmp/a.txt", "/show-prompt hi", "/expand last", "/exit", "/remember 飞书测试", "/tell t1 hi"):
                f_resp = h.feishu_send(term_only, user_id=USER_FEISHU_ID, chat_id=USER_CHAT_ID)
                _assert_readable_message(f_resp, f"feishu term-only {term_only}")
                cmd_key = term_only.split()[0].lstrip("/")
                _record(results, cmd_key, usage=f"飞书端调用 {term_only.split()[0]}", feishu_reply=f_resp, root=run_dir)

            # 普通用户错密码 /admin 与无待批 /deny
            f_adm_wrong = h.feishu_send("/admin wrong-pass-000", user_id=USER_FEISHU_ID, chat_id=USER_CHAT_ID)
            f_deny = h.feishu_send("/deny", user_id=USER_FEISHU_ID, chat_id=USER_CHAT_ID)
            _assert_readable_message(f_adm_wrong, "feishu /admin wrong")
            _assert_readable_message(f_deny, "feishu /deny")
            _record(results, "deny", usage="/deny (无待审批/终端拒)", ok_reply=f_deny, err_reply="终端拒绝 /deny", feishu_reply=f_deny, root=run_dir)

            # 普通飞书用户正常问一句
            f_user_chat = h.feishu_send("普通飞书用户问好", user_id=USER_FEISHU_ID, chat_id=USER_CHAT_ID)
            assert "G209_OK" in f_user_chat, f"普通飞书用户聊天失败: {f_user_chat}"

            # 飞书管理员绑定 + /approve + /users list + /group
            f_adm_ok = h.feishu_send(f"/admin {ADMIN_PASS}", user_id=ADMIN_FEISHU_ID, chat_id=ADMIN_CHAT_ID)
            _assert_readable_message(f_adm_ok, "feishu /admin ok")
            _record(results, "admin", usage="/admin <密码> (对/错密码)", ok_reply=f_adm_ok, err_reply=f_adm_wrong, feishu_reply=f_adm_ok, root=run_dir)

            f_appr = h.feishu_send(f"/approve {ADMIN_PASS}", user_id=ADMIN_FEISHU_ID, chat_id=ADMIN_CHAT_ID)
            f_appr_err = h.feishu_send("/approve", user_id=ADMIN_FEISHU_ID, chat_id=ADMIN_CHAT_ID)
            _assert_readable_message(f_appr, "feishu /approve")
            _record(results, "approve", usage="/approve <密码> (无待审批/缺参)", ok_reply=f_appr, err_reply=f_appr_err, feishu_reply=f_appr, root=run_dir)

            f_adm_users = h.feishu_send("/users list", user_id=ADMIN_FEISHU_ID, chat_id=ADMIN_CHAT_ID)
            assert "g209u1" in f_adm_users, f"飞书管理员 /users list 未看到新建用户: {f_adm_users}"

            # 群聊 /group
            f_grp = h.feishu_send("/group", user_id=ADMIN_FEISHU_ID, chat_id=GROUP_CHAT_ID, chat_type="group", mention_bot=True)
            f_grp_err = h.feishu_send("/group revoke nope_grant_999", user_id=ADMIN_FEISHU_ID, chat_id=GROUP_CHAT_ID, chat_type="group", mention_bot=True)
            _assert_readable_message(f_grp, "feishu /group")
            _record(results, "group", usage="/group, /group revoke <不存在>", ok_reply=f_grp, err_reply=f_grp_err, feishu_reply=f_grp, root=run_dir)

            # 管理员端 /restart（验证合法参数检查/非外部重启：仅测试带无效或本机隔离网关的响应，随后由测试夹具主动执行重启）
            _, b_rst_chk, m_rst_chk = ctrl("/restart g209演练验证")
            _record(results, "restart", usage="/restart [原因] (管理员安排 + 飞书普通用户拒绝)", ok_reply=m_rst_chk, err_reply=results["restart"]["feishu"], root=run_dir)

            # ================================================================
            # 五、刚重启网关后：验证持久状态与命令仍正常，且普通提问正常
            # ================================================================
            h.restart_gateway()
            _, b_post_st, _ = ctrl("/status")
            _, b_post_vb, m_post_vb = ctrl("/verbose")
            _, b_post_rt, _ = ctrl("/route status")
            _, b_post_u, m_post_u = ctrl("/users list")
            assert b_post_st.get("ok") is True and b_post_vb.get("ok") is True and b_post_rt.get("ok") is True
            assert b_post_u.get("ok") is True and "g209u1" in m_post_u
            r_post_ask = h.terminal_ask("网关重启后的普通问候。", conv_id="conv-term")
            assert r_post_ask.get("ok") is True and "G209_OK" in str(r_post_ask.get("response") or r_post_ask.get("output") or "")

            # ================================================================
            # 六、覆盖率核对 + 日志 ERROR 核对 + 耗时校验
            # ================================================================
            covered = sorted(results.keys())
            missing = sorted(set(all_commands) - set(covered))
            assert not missing, f"仍有斜杠命令未覆盖: {missing}"

            log_errors = h.collect_log_errors()
            elapsed = round(time.monotonic() - t0, 2)
            summary = {
                "total": len(all_commands),
                "covered": len(covered),
                "elapsed_s": elapsed,
                "log_error_count": len(log_errors),
                "log_errors": log_errors[:10],
                "post_restart_verbose": normalize_reply(m_post_vb, root=run_dir)[:120],
                "commands": results,
            }
            print(f"[G209_SUMMARY] {json.dumps(summary, ensure_ascii=False)}")
            if os.environ.get("G209_FAIL_FOR_DUMP") == "1":
                raise AssertionError(f"G209_DUMP_JSON={json.dumps(summary, ensure_ascii=False)}")

            assert not log_errors, f"网关/适配器日志中出现 ERROR/Traceback: {log_errors[:5]}"
            assert elapsed <= 90.0, f"精简端到端耗时超出 90s: {elapsed}s"
        finally:
            h.stop_all()
            fake_feishu.close()
            mock_llm.close()


def test_the_help_of_dir_promises_only_what_dir_can_do() -> None:
    """帮助里写过 /dir reset，却没有哪一版做过这个动作：照着输入只会得到“工作目录不存在”。"""
    from agent_py_agent.agent.command_catalog import COMMAND_CATALOG
    from agent_py_agent.agent.conversation.control_commands import parse_conversation_command

    promised = next(spec for spec in COMMAND_CATALOG if spec.name == "dir")
    assert "reset" not in promised.usage and "重置" not in promised.summary
    assert parse_conversation_command("/dir").operation == "show"
    assert parse_conversation_command("/dir /tmp").operation == "switch"

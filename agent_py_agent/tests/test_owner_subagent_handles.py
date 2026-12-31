"""验证网关宿主在子代理运行、上下文、结果落盘与结果索引链路中不跟随个人目录内的越界链接。"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.orchestration.child_result_index import (
    child_result_index,
    child_result_index_from_nodes,
)
from agent_py_agent.agent.agent_core.orchestration.dispatch.capability_followup import (
    _capability_followup_instruction,
)
from agent_py_agent.agent.agent_core.subagent.run_flow import (
    _persist_runner_prompt_before_model,
)
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_archive.agent_run_workspace import (
    _write_final_report,
    ensure_agent_run_workspace,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.subagents.manager import (
    SubAgentManager,
    SubAgentManagerInitParams,
)
from agent_py_agent.agent.subagents.manager_runner_result_payload import (
    RecordRunnerResultParams,
)
from agent_py_agent.agent.subagents.models import SubAgentParsedOutput

HOMES = (
    "owners/local/main",
    "owners/providers/feishu/users/ou_1",
)


def _two_homes(tmp_path: Path, home_rel: str) -> tuple[Path, Path, Path]:
    data_root = tmp_path / "data"
    person = data_root / home_rel
    other = data_root / "owners/local/users/other"
    (person / "workspace").mkdir(parents=True)
    (other / "workspace").mkdir(parents=True)
    return data_root, person, other


def _person_manager(person: Path, conversation_store: object = None) -> SubAgentManager:
    return SubAgentManager(
        person / "agents",
        params=SubAgentManagerInitParams(
            conversation_store=conversation_store,
            workspace_root=person / "workspace",
            owner_home_dir=str(person),
            owner_scope_root=str(person),
        ),
    )


def _person_agent(data_root: Path, person: Path, home_rel: str) -> SimpleAgent:
    provider, kind, uid = (
        ("local", "main", "main")
        if home_rel == "owners/local/main"
        else ("feishu", "user", "ou_1")
    )
    return SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(data_root),
            my_agent_owner_provider=provider,
            my_agent_owner_kind=kind,
            my_agent_owner_id=uid,
            prompt_files=[],
        ),
        person / "workspace",
    )


@pytest.mark.parametrize("home_rel", HOMES)
def test_claim10_run_flow_prompt_copy_refuses_outside_links(
    tmp_path: Path, home_rel: str, caplog: pytest.LogCaptureFixture
) -> None:
    data_root, person, other = _two_homes(tmp_path, home_rel)
    other_soul = other / "SOUL.md"
    other_soul.write_text("other-soul", encoding="utf-8")
    other_dir = other / "prompt_drop"
    other_dir.mkdir()

    agent = _person_agent(data_root, person, home_rel)
    if home_rel == "owners/local/main":
        task = agent.subagents.create_run(goal="核对提示副本写入边界", allowed_tools=["read_file"])
    else:
        thread = agent.conversation_store.threads.get_or_create(
            {
                "owner_id": agent.home_paths.owner_id,
                "channel": "feishu",
                "channel_conversation_id": "conv-1",
                "channel_user_id": "ou_1",
                "canonical_user_id": "ou_1",
            }
        )
        task = agent.subagents.create_run(
            goal="核对提示副本写入边界",
            allowed_tools=["read_file"],
            owner=agent.home_paths.owner_id,
            attributes={"conversation_thread_id": thread.thread_id},
        )
        task.host_channel_actor = {
            "owner_id": agent.home_paths.owner_id,
            "source_thread_id": thread.thread_id,
            "entry_request_id": "req-1",
            "channel": "feishu",
            "conversation_id": "conv-1",
            "actor_id": "ou_1",
        }
        agent.subagents.save(task)

    prompt_path = Path(task.runner_prompt_file)
    prompt_path.unlink(missing_ok=True)
    prompt_path.symlink_to(other_soul)

    with caplog.at_level(logging.WARNING):
        run_result = agent.run_subagent(task.id, dry_run=False, probe=False)

    assert other_soul.read_text(encoding="utf-8") == "other-soul"
    assert run_result.ok is True
    assert any("拒绝" in record.getMessage() and "链接" in record.getMessage() for record in caplog.records)

    dir_link = person / "tasks/t-dir/work/agents/r-dir"
    dir_link.parent.mkdir(parents=True, exist_ok=True)
    dir_link.symlink_to(other_dir, target_is_directory=True)
    dir_task = SimpleNamespace(
        id="r-dir",
        task_workspace_dir=str(person / "tasks/t-dir"),
        runner_prompt_file=str(dir_link / "runner_prompt.md"),
    )
    fake_agent = SimpleNamespace(subagents=SimpleNamespace(load=lambda _rid: dir_task))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _persist_runner_prompt_before_model(fake_agent, "r-dir", "PROMPT-OUTSIDE")

    assert list(other_dir.iterdir()) == []
    assert any("拒绝" in record.getMessage() and "链接" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("home_rel", HOMES)
def test_claim10_agent_run_workspace_refuses_directory_link_before_mkdir(
    tmp_path: Path, home_rel: str
) -> None:
    _data_root, person, other = _two_homes(tmp_path, home_rel)
    other_dir = other / "workspace_drop"
    other_dir.mkdir()

    agents_dir = person / "tasks/t1/work/agents"
    agents_dir.mkdir(parents=True)
    run_link = agents_dir / "child-1"
    run_link.symlink_to(other_dir, target_is_directory=True)

    task = SimpleNamespace(
        id="child-1",
        parent_id="parent-1",
        status="RUNNING",
        goal="测试目录建树边界",
        task_workspace_dir=str(person / "tasks/t1"),
        agent_run_workspace_dir=str(run_link),
    )

    caught: NoFollowPathError | None = None
    try:
        ensure_agent_run_workspace(root=run_link, task=task, task_id="t1", now=10.0)
    except NoFollowPathError as exc:
        caught = exc

    assert list(other_dir.iterdir()) == []
    assert caught is not None
    assert "拒绝" in str(caught) and "链接" in str(caught)


@pytest.mark.parametrize("home_rel", HOMES)
def test_claim10_final_report_refuses_parent_and_leaf_links(
    tmp_path: Path, home_rel: str
) -> None:
    _data_root, person, other = _two_homes(tmp_path, home_rel)
    other_run_dir = other / "agents/child-2"
    other_run_dir.mkdir(parents=True)
    stamped_ns = 1_700_000_000 * 1_000_000_000
    os.utime(other_run_dir, ns=(stamped_ns, stamped_ns))

    work_dir = person / "tasks/t2/work"
    work_dir.mkdir(parents=True)
    (work_dir / "agents").symlink_to(other / "agents", target_is_directory=True)

    task = SimpleNamespace(
        id="child-2",
        status="DONE",
        result="不应写入他人目录的终态报告",
        task_workspace_dir=str(person / "tasks/t2"),
    )

    caught: NoFollowPathError | None = None
    try:
        _write_final_report(work_dir / "agents/child-2/final_report.md", task, "t2")
    except NoFollowPathError as exc:
        caught = exc

    assert not (other_run_dir / "final_report.md").exists()
    assert other_run_dir.stat().st_mtime_ns == stamped_ns
    assert caught is not None
    assert "拒绝" in str(caught) and "链接" in str(caught)


@pytest.mark.parametrize("home_rel", HOMES)
def test_claim11_runner_context_refuses_outside_links_and_keeps_context(
    tmp_path: Path, home_rel: str, caplog: pytest.LogCaptureFixture
) -> None:
    _data_root, person, other = _two_homes(tmp_path, home_rel)
    other_json = other / "ctx.json"
    other_md = other / "ctx.md"
    other_json.write_text("other-json", encoding="utf-8")
    other_md.write_text("other-md", encoding="utf-8")

    manager = _person_manager(person)
    task = manager.create_run(goal="核对执行上下文写入边界", allowed_tools=["read_file"])

    ctx_json_path = Path(task.execution_context_json)
    ctx_md_path = Path(task.execution_context_file)
    ctx_json_path.unlink(missing_ok=True)
    ctx_md_path.unlink(missing_ok=True)
    ctx_json_path.symlink_to(other_json)
    ctx_md_path.symlink_to(other_md)

    with caplog.at_level(logging.WARNING):
        context = manager.runner_context.write_execution_context(task.id)

    assert other_json.read_text(encoding="utf-8") == "other-json"
    assert other_md.read_text(encoding="utf-8") == "other-md"
    assert context.run_id == task.id
    assert any("拒绝" in record.getMessage() and "链接" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("home_rel", HOMES)
def test_claim11_runner_result_refuses_outside_link_and_settles_run(
    tmp_path: Path, home_rel: str, caplog: pytest.LogCaptureFixture
) -> None:
    _data_root, person, other = _two_homes(tmp_path, home_rel)
    other_soul = other / "SOUL.md"
    other_soul.write_text("other-soul", encoding="utf-8")

    manager = _person_manager(person)
    task = manager.create_run(goal="核对运行结果写入边界", allowed_tools=["read_file"])
    prepared = manager.lifecycle.prepare_runner_attempt(task.id)
    attempt_id = prepared.runner_active_attempt_id

    result_md_path = Path(prepared.runner_result_file)
    result_md_path.unlink(missing_ok=True)
    result_md_path.symlink_to(other_soul)

    with caplog.at_level(logging.WARNING):
        recorded = manager.runner_result.record_runner_result(
            RecordRunnerResultParams(
                run_id=task.id,
                attempt_id=attempt_id,
                dry_run=False,
                ok=True,
                status="DONE",
                message="子代理完成",
                backend="echo",
                response="完成正文",
            )
        )

    assert other_soul.read_text(encoding="utf-8") == "other-soul"
    assert recorded.status == "DONE"
    assert manager.load(task.id).status == "DONE"
    assert any("拒绝" in record.getMessage() and "链接" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("home_rel", HOMES)
def test_claim12_child_result_index_refuses_outside_output_and_artifact_links(
    tmp_path: Path, home_rel: str
) -> None:
    data_root, person, other = _two_homes(tmp_path, home_rel)
    other_secret = other / "secret.md"
    other_secret.write_text("line-one\nline-two\n", encoding="utf-8")
    other_output = other / "output.json"
    other_output.write_text(
        json.dumps({"artifacts": [{"path": str(other_secret)}]}),
        encoding="utf-8",
    )

    agent = _person_agent(data_root, person, home_rel)
    task = agent.subagents.create_run(goal="核对结果索引读取边界", allowed_tools=["read_file"])

    escape_artifact = person / "workspace/escape_ref.md"
    escape_artifact.symlink_to(other_secret)
    task.artifact_refs = [str(escape_artifact)]
    task.status = "DONE"
    agent.subagents.save(task)

    out_json_path = Path(task.output_json)
    out_json_path.unlink(missing_ok=True)
    out_json_path.symlink_to(other_output)

    loaded = agent.subagents.load(task.id)
    rows = child_result_index(agent, [loaded])
    row = rows[0]

    assert str(other_secret) not in row["primary_artifact_refs"]
    assert row["primary_artifact_stats"] == []
    assert "output_load_error" in row
    assert "拒绝" in str(row["output_load_error"].get("message", ""))

    report_link = Path(loaded.agent_run_final_report_md)
    report_link.unlink(missing_ok=True)
    report_link.symlink_to(other_secret)
    node_rows = child_result_index_from_nodes(
        [
            {
                "run_id": loaded.id,
                "status": "DONE",
                "artifact_refs": [str(escape_artifact)],
                "workspace_refs": {
                    "task_root": loaded.task_workspace_dir,
                    "agent_work_dir": loaded.agent_run_workspace_dir,
                    "final_report": str(report_link),
                },
            }
        ]
    )
    assert node_rows[0]["primary_artifact_stats"] == []

    node_report_only = child_result_index_from_nodes(
        [
            {
                "run_id": loaded.id,
                "status": "DONE",
                "workspace_refs": {
                    "task_root": loaded.task_workspace_dir,
                    "agent_work_dir": loaded.agent_run_workspace_dir,
                    "final_report": str(report_link),
                },
            }
        ]
    )
    assert node_report_only[0]["read_order"] == []


@pytest.mark.parametrize("home_rel", HOMES)
def test_claim12_capability_followup_refuses_outside_next_actions_link(
    tmp_path: Path, home_rel: str
) -> None:
    data_root, person, other = _two_homes(tmp_path, home_rel)
    other_next = other / "next_actions.json"
    other_next.write_text(
        json.dumps({"next_actions": ["OTHER_OWNER_PRIVATE_STEP"]}),
        encoding="utf-8",
    )

    agent = _person_agent(data_root, person, home_rel)
    task = agent.subagents.create_run(goal="核对授权续跑后续动作读取边界", allowed_tools=["read_file"])

    next_path = Path(task.next_actions_json)
    next_path.parent.mkdir(parents=True, exist_ok=True)
    next_path.unlink(missing_ok=True)
    next_path.symlink_to(other_next)

    records = [SimpleNamespace(step="capability_route", action="granted", run_id=task.id)]
    instruction = _capability_followup_instruction(agent, records)

    assert "OTHER_OWNER_PRIVATE_STEP" not in instruction
    assert "next_actions_load_error=" in instruction
    assert "拒绝" in instruction and "链接" in instruction


@pytest.mark.parametrize("home_rel", HOMES)
def test_f1_debrief_link_refused_and_work_log_kept(
    tmp_path: Path, home_rel: str, caplog: pytest.LogCaptureFixture
) -> None:
    _data_root, person, other = _two_homes(tmp_path, home_rel)
    other_soul = other / "SOUL.md"
    other_soul.write_text("other-soul\n", encoding="utf-8")

    manager = _person_manager(person)
    task = manager.create_run(goal="核对复盘文件链接拒写与工作日志保留", allowed_tools=["read_file"])
    prepared = manager.lifecycle.prepare_runner_attempt(task.id)

    debrief_path = Path(prepared.debrief_file)
    debrief_path.parent.mkdir(parents=True, exist_ok=True)
    debrief_path.unlink(missing_ok=True)
    debrief_path.symlink_to(other_soul)

    parsed = SubAgentParsedOutput(
        found=True,
        ok=True,
        summary="done",
        status="DONE",
        lessons=["CROSS_OWNER_DEBRIEF_WRITE"],
    )
    with caplog.at_level(logging.WARNING):
        recorded = manager.runner_result.record_runner_result(
            RecordRunnerResultParams(
                run_id=task.id,
                attempt_id=prepared.runner_active_attempt_id,
                dry_run=False,
                ok=True,
                status="DONE",
                message="复盘拒写测试",
                backend="echo",
                response="完成",
                structured_output=parsed,
            )
        )

    assert other_soul.read_text(encoding="utf-8") == "other-soul\n"
    assert recorded.status == "DONE"
    assert "subagent_runner:" in Path(prepared.work_log_file).read_text(encoding="utf-8")
    assert any("拒绝" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("home_rel", HOMES)
def test_f2_explicit_owner_home_blocks_cross_owner_and_gateway_config(
    tmp_path: Path, home_rel: str
) -> None:
    from agent_py_agent.agent.memory_archive.agent_run_workspace import (
        read_agent_run_bytes_nofollow,
        write_agent_run_text_nofollow,
    )

    data_root, person, other = _two_homes(tmp_path, home_rel)
    other_soul = other / "SOUL.md"
    other_soul.write_text("other-soul\n", encoding="utf-8")
    admin_pwd = data_root / "config/admin-password.json"
    admin_pwd.parent.mkdir(parents=True, exist_ok=True)
    admin_pwd.write_text('{"hash":"secret"}\n', encoding="utf-8")

    for victim, orig in ((other_soul, "other-soul\n"), (admin_pwd, '{"hash":"secret"}\n')):
        with pytest.raises(NoFollowPathError):
            read_agent_run_bytes_nofollow(victim, homes=(str(person),))
        with pytest.raises(NoFollowPathError):
            write_agent_run_text_nofollow(victim, "OVERWRITTEN", homes=(str(person),))
        assert victim.read_text(encoding="utf-8") == orig

        rows = child_result_index_from_nodes(
            [
                {
                    "run_id": "r-f2",
                    "status": "DONE",
                    "workspace_refs": {
                        "task_root": str(person / "tasks/t1"),
                        "agent_work_dir": str(person / "tasks/t1/work/agents/r-f2"),
                        "final_report": str(victim),
                    },
                }
            ]
        )
        assert rows[0]["read_order"] == []

    other_next = other / "next_actions.json"
    other_next.write_text(json.dumps({"next_actions": ["LEAKED_STEP"]}), encoding="utf-8")
    tampered_task = SimpleNamespace(
        id="r-tampered",
        next_actions_json=str(other_next),
        capability_grants=[],
        blockers=[],
        artifact_refs=[],
    )
    fake_agent = SimpleNamespace(
        subagents=SimpleNamespace(owner_scope_root=str(person), load=lambda _rid: tampered_task)
    )
    instruction = _capability_followup_instruction(
        fake_agent, [SimpleNamespace(step="capability_route", action="granted", run_id="r-tampered")]
    )
    assert "LEAKED_STEP" not in instruction
    assert "next_actions_load_error=" in instruction


@pytest.mark.parametrize("home_rel", HOMES)
def test_f3_intra_home_link_to_home_blocks_protected_host_and_h2_files(
    tmp_path: Path, home_rel: str
) -> None:
    from agent_py_agent.agent.memory_archive.agent_run_workspace import (
        read_agent_run_bytes_nofollow,
        write_agent_run_text_nofollow,
    )

    _data_root, person, _other = _two_homes(tmp_path, home_rel)
    perm = person / "permissions.json"
    perm.write_text('{"role":"user"}\n', encoding="utf-8")
    h2_key = person / "data/private_interactions/key.json"
    h2_key.parent.mkdir(parents=True, exist_ok=True)
    h2_key.write_text('{"k":"priv"}\n', encoding="utf-8")

    to_home = person / "to_home"
    to_home.symlink_to(person, target_is_directory=True)

    with pytest.raises(NoFollowPathError):
        write_agent_run_text_nofollow(to_home / "permissions.json", '{"role":"admin"}', homes=(str(person),))
    assert perm.read_text(encoding="utf-8") == '{"role":"user"}\n'

    with pytest.raises(NoFollowPathError):
        write_agent_run_text_nofollow(to_home / "logs/runner_prompt.md", "INJECTED", homes=(str(person),))
    assert not (person / "logs/runner_prompt.md").exists()

    with pytest.raises(NoFollowPathError):
        read_agent_run_bytes_nofollow(
            to_home / "data/private_interactions/key.json", task_root=to_home, homes=(str(person),)
        )


@pytest.mark.parametrize("home_rel", HOMES)
def test_f4_child_result_index_enforces_policy_on_external_and_ownerless_nodes(
    tmp_path: Path, home_rel: str
) -> None:
    data_root, person, other = _two_homes(tmp_path, home_rel)
    other_soul = other / "SOUL.md"
    other_soul.write_text("other-soul\n", encoding="utf-8")
    admin_pwd = data_root / "config/admin-password.json"
    admin_pwd.parent.mkdir(parents=True, exist_ok=True)
    admin_pwd.write_text('{"hash":"secret"}\n', encoding="utf-8")

    ext_proj = tmp_path / "ext_proj"
    ext_proj.mkdir()
    ext_sneak = ext_proj / "sneak.json"
    ext_sneak.symlink_to(admin_pwd)
    node_rows = child_result_index_from_nodes(
        [
            {
                "run_id": "r-ext",
                "status": "DONE",
                "artifact_refs": [str(ext_sneak)],
                "workspace_refs": {"owner_workspace_dir": str(ext_proj)},
            },
            {
                "run_id": "r-unanchored",
                "status": "DONE",
                "artifact_refs": [str(ext_sneak)],
                "workspace_refs": {},
            },
        ]
    )
    assert node_rows[0]["primary_artifact_stats"] == []
    assert node_rows[1]["primary_artifact_stats"] == []

    link_other = person / "workspace/link_other.md"
    link_admin = person / "workspace/link_admin.json"
    link_other.symlink_to(other_soul)
    link_admin.symlink_to(admin_pwd)

    for wide_root in (data_root, tmp_path):
        mgr = SubAgentManager(
            person / "agents",
            params=SubAgentManagerInitParams(
                workspace_root=wide_root,
                owner_home_dir=str(person),
                owner_scope_root=str(person),
            ),
        )
        task = mgr.create_run(
            goal="核对宽外部根下的策略拦截",
            allowed_tools=["read_file"],
            attributes={"output_files": [str(link_other), str(link_admin)]},
        )
        task.artifact_refs = [str(link_other), str(link_admin)]
        task.status = "DONE"
        mgr.save(task)
        row = child_result_index(SimpleNamespace(subagents=mgr), [mgr.load(task.id)])[0]
        assert row["primary_artifact_stats"] == []


@pytest.mark.parametrize("home_rel", HOMES)
def test_f6_auxiliary_workspace_file_links_do_not_block_context_or_result(
    tmp_path: Path, home_rel: str, caplog: pytest.LogCaptureFixture
) -> None:
    _data_root, person, other = _two_homes(tmp_path, home_rel)
    other_soul = other / "SOUL.md"
    other_soul.write_text("other-soul\n", encoding="utf-8")

    manager = _person_manager(person)
    task = manager.create_run(goal="核对辅助报告链接不阻断启动与收口", allowed_tools=["read_file"])
    prepared = manager.lifecycle.prepare_runner_attempt(task.id)

    for aux in (Path(prepared.agent_run_final_report_md), Path(prepared.agent_run_workspace_dir) / "agent.yaml"):
        aux.unlink(missing_ok=True)
        aux.symlink_to(other_soul)

    with caplog.at_level(logging.WARNING):
        ctx = manager.runner_context.write_execution_context(task.id)
        recorded = manager.runner_result.record_runner_result(
            RecordRunnerResultParams(
                run_id=task.id,
                attempt_id=prepared.runner_active_attempt_id,
                dry_run=False,
                ok=True,
                status="DONE",
                message="子代理完成",
                backend="echo",
                response="结果正文",
            )
        )

    assert ctx.run_id == task.id
    assert recorded.status == "DONE"
    assert manager.load(task.id).status == "DONE"
    assert other_soul.read_text(encoding="utf-8") == "other-soul\n"
    assert any("拒绝" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("home_rel", HOMES)
def test_f10_partial_manager_namespace_and_prompt_return_none(
    tmp_path: Path, home_rel: str
) -> None:
    data_root, person, _other = _two_homes(tmp_path, home_rel)
    admin_pwd = data_root / "config/admin-password.json"
    admin_pwd.parent.mkdir(parents=True, exist_ok=True)
    admin_pwd.write_text('{"hash":"secret"}\n', encoding="utf-8")

    ok_prompt = person / "tasks/t-ok/runner_prompt.md"
    ok_prompt.parent.mkdir(parents=True, exist_ok=True)
    ok_task = SimpleNamespace(
        id="r-ok",
        task_workspace_dir=str(person / "tasks/t-ok"),
        runner_prompt_file=str(ok_prompt),
    )
    only_home_mgr = SimpleNamespace(owner_home_dir=str(person), load=lambda _rid: ok_task)
    ret = _persist_runner_prompt_before_model(SimpleNamespace(subagents=only_home_mgr), "r-ok", "HELLO")
    assert ret is None
    assert ok_prompt.read_text(encoding="utf-8") == "HELLO"

    bad_task = SimpleNamespace(id="r-bad", runner_prompt_file=str(admin_pwd))
    only_scope_mgr = SimpleNamespace(owner_scope_root=str(person), load=lambda _rid: bad_task)
    _persist_runner_prompt_before_model(SimpleNamespace(subagents=only_scope_mgr), "r-bad", "PWNED")
    assert admin_pwd.read_text(encoding="utf-8") == '{"hash":"secret"}\n'

    art = person / "workspace/crlf.txt"
    art.write_bytes("甲\r\nβ\u2028".encode("utf-8"))
    idx_task = SimpleNamespace(
        id="r-idx",
        status="DONE",
        task_workspace_dir=str(person / "tasks/t-ok"),
        attributes={"output_files": [str(art)]},
    )
    rows = child_result_index(SimpleNamespace(subagents=SimpleNamespace(owner_home_dir=str(person))), [idx_task])
    assert rows[0]["primary_artifact_stats"] == [
        {"path": str(art), "size_bytes": 10, "line_count": 2, "char_count": 4}
    ]

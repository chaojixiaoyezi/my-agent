"""验证子代理链路保留合法安装链接、个人目录内链接、含链接项目、显式授权根，并在句柄打开期拦截目录替换。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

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
from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.memory_archive.agent_run_workspace import (
    ensure_agent_run_workspace,
    run_file_homes,
    write_agent_run_text_nofollow,
)
from agent_py_agent.agent.subagents.manager import (
    SubAgentManager,
    SubAgentManagerInitParams,
)
from agent_py_agent.agent.subagents.manager_runner_result_payload import (
    RecordRunnerResultParams,
)
from agent_py_agent.agent.subagents.models import CapabilityGrant

HOMES = (
    "owners/local/main",
    "owners/providers/feishu/users/ou_1",
)


@pytest.mark.parametrize("home_rel", HOMES)
def test_linked_data_root_and_intra_home_moved_project_keep_working(
    tmp_path: Path, home_rel: str
) -> None:
    real_data = tmp_path / "disk/data"
    way = tmp_path / "way"
    real_data.mkdir(parents=True)
    way.symlink_to(real_data, target_is_directory=True)

    person = way / home_rel
    real_ext_proj = tmp_path / "projects_new/app"
    moved_ext_proj = tmp_path / "projects_old/app"
    real_ext_proj.mkdir(parents=True)
    moved_ext_proj.parent.mkdir(parents=True)
    moved_ext_proj.symlink_to(real_ext_proj, target_is_directory=True)

    new_in_home = person / "new_sub"
    old_in_home = person / "old_sub"
    (person / "workspace").mkdir(parents=True)
    new_in_home.mkdir(parents=True)
    old_in_home.symlink_to(new_in_home, target_is_directory=True)

    manager = SubAgentManager(
        person / "agents",
        params=SubAgentManagerInitParams(
            workspace_root=moved_ext_proj,
            owner_home_dir=str(person),
            owner_scope_root=str(person),
        ),
    )
    task = manager.create_run(
        goal="在链接数据根与迁走后保留链接的项目目录中运行子代理",
        allowed_tools=["read_file"],
    )
    ws_paths = ensure_agent_run_workspace(
        root=old_in_home / "work/agents" / task.id,
        task=SimpleNamespace(id=task.id, status="RUNNING", goal=task.goal, task_workspace_dir=str(old_in_home)),
        task_id="t-in-home",
        now=20.0,
    )
    assert (real_data / home_rel / "new_sub/work/agents" / task.id / "state.json").is_file()
    state_doc = json.loads(Path(ws_paths.state_json).read_text(encoding="utf-8"))
    assert state_doc["version"] == 1 and state_doc["run_id"] == task.id

    ctx = manager.runner_context.write_execution_context(task.id)
    assert Path(ctx.execution_context_json).is_file()
    assert Path(ctx.execution_context_file).is_file()

    fake_agent = SimpleNamespace(subagents=manager)
    assert _persist_runner_prompt_before_model(fake_agent, task.id, "PROMPT-OK") is None
    assert Path(task.runner_prompt_file).read_text(encoding="utf-8") == "PROMPT-OK"

    prepared = manager.lifecycle.prepare_runner_attempt(task.id)
    recorded = manager.runner_result.record_runner_result(
        RecordRunnerResultParams(
            run_id=task.id,
            attempt_id=prepared.runner_active_attempt_id,
            dry_run=False,
            ok=True,
            status="DONE",
            message="正常完成",
            backend="echo",
            response="交付内容",
        )
    )
    assert recorded.status == "DONE"
    assert Path(prepared.runner_result_file).is_file()

    Path(task.next_actions_json).write_text(
        json.dumps({"next_actions": ["继续整理报告"]}),
        encoding="utf-8",
    )
    records = [SimpleNamespace(step="capability_route", action="granted", run_id=task.id)]
    instruction = _capability_followup_instruction(fake_agent, records)
    assert "继续整理报告" in instruction

    # 个人目录内链接若指向宿主受保护配置目录（如 config/），写入必须拒绝且报中文原因
    (person / "config").mkdir(exist_ok=True)
    bad_link = person / "to_config"
    bad_link.symlink_to(person / "config", target_is_directory=True)
    with pytest.raises(NoFollowPathError) as exc_info:
        write_agent_run_text_nofollow(
            bad_link / "Note.md",
            "blocked",
            homes=(str(person),),
        )
    assert "拒绝" in str(exc_info.value) or "配置" in str(exc_info.value)


@pytest.mark.parametrize("home_rel", HOMES)
def test_intra_home_file_links_project_links_and_granted_roots_keep_working(
    tmp_path: Path, home_rel: str
) -> None:
    data_root = tmp_path / "data"
    person = data_root / home_rel
    ws = person / "workspace"
    ws.mkdir(parents=True)

    # 1. 个人目录内普通文件符号链接
    real_doc = ws / "v2.md"
    real_doc.write_text("第一行\n第二行\n", encoding="utf-8")
    latest_link = ws / "latest.md"
    latest_link.symlink_to(real_doc)

    # 2. 含链接项目结构：node_modules/.bin、.venv、.git
    app = ws / "proj"
    (app / "node_modules/pkg").mkdir(parents=True)
    (app / "node_modules/.bin").mkdir(parents=True)
    (app / "node_modules/pkg/cli.js").write_text("console.log(1)\n", encoding="utf-8")
    cli_link = app / "node_modules/.bin/cli"
    cli_link.symlink_to(Path("../pkg/cli.js"))

    (app / ".venv/bin").mkdir(parents=True)
    (app / ".venv/pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    venv_link = app / ".venv/bin/cfg"
    venv_link.symlink_to(Path("../pyvenv.cfg"))

    (app / ".git/refs/heads").mkdir(parents=True)
    (app / ".git/refs/heads/main").write_text("0123456789abcdef\n", encoding="utf-8")
    git_link = app / ".git/HEAD_REF"
    git_link.symlink_to(Path("refs/heads/main"))

    # 3. 显式授权的外部根目录（及未授权外部目录对比）
    granted_ext = tmp_path / "granted_project"
    (granted_ext / "node_modules/tool").mkdir(parents=True)
    (granted_ext / "node_modules/.bin").mkdir(parents=True)
    ext_file = granted_ext / "deliverable.md"
    ext_file.write_text("外部授权产物\n", encoding="utf-8")
    (granted_ext / "node_modules/tool/index.js").write_text("export default 1\n", encoding="utf-8")
    ext_bin_link = granted_ext / "node_modules/.bin/tool"
    ext_bin_link.symlink_to(Path("../tool/index.js"))

    ungranted_ext = tmp_path / "ungranted_outside"
    ungranted_ext.mkdir()
    ungranted_file = ungranted_ext / "outside.md"
    ungranted_file.write_text("未授权外部内容\n", encoding="utf-8")
    sneak_link = ws / "sneak.md"
    sneak_link.symlink_to(ungranted_file)

    manager = SubAgentManager(
        person / "agents",
        params=SubAgentManagerInitParams(
            workspace_root=ws,
            owner_home_dir=str(person),
            owner_scope_root=str(person),
        ),
    )
    kept_refs = [
        str(latest_link),
        str(cli_link),
        str(venv_link),
        str(git_link),
        str(ext_file),
        str(ext_bin_link),
    ]
    all_candidates = [*kept_refs, str(sneak_link), "pyproject.toml"]
    task = manager.create_run(
        goal="核对保留链接与显式授权根产物统计",
        allowed_tools=["read_file"],
        extra_write_roots=[str(granted_ext)],
        attributes={"output_files": all_candidates},
    )
    task.status = "DONE"
    manager.save(task)
    loaded = manager.load(task.id)
    loaded.capability_grants.append(
        CapabilityGrant(
            id="g-ext",
            request_id="req-ext",
            grant_to_run_id=task.id,
            grant_type="filesystem",
            tools=["read_file"],
            path_scope=[str(granted_ext)],
        )
    )

    fake_agent = SimpleNamespace(subagents=manager)
    row = child_result_index(fake_agent, [loaded])[0]
    stat_paths = [item["path"] for item in row["primary_artifact_stats"]]
    assert stat_paths == kept_refs
    assert row["primary_artifact_refs"] == kept_refs
    assert all(item["line_count"] >= 1 for item in row["primary_artifact_stats"])

    node_rows = child_result_index_from_nodes(
        [
            {
                "run_id": task.id,
                "status": "DONE",
                "artifact_refs": [str(latest_link), str(cli_link), str(ext_file), str(ext_bin_link), str(sneak_link)],
                "workspace_refs": {
                    "task_root": task.task_workspace_dir,
                    "agent_work_dir": task.agent_run_workspace_dir,
                },
            }
        ],
        external_roots=(granted_ext,),
    )
    assert [item["path"] for item in node_rows[0]["primary_artifact_stats"]] == [
        str(latest_link),
        str(cli_link),
        str(ext_file),
        str(ext_bin_link),
    ]


@pytest.mark.parametrize("home_rel", HOMES)
def test_f8_moved_project_symlink_in_workspace_keeps_working(
    tmp_path: Path, home_rel: str
) -> None:
    data_root = tmp_path / "data"
    person = data_root / home_rel
    ws = person / "workspace"
    ws.mkdir(parents=True)

    real_moved = tmp_path / "external_disk/my_moved_proj"
    real_moved.mkdir(parents=True)
    moved_out = real_moved / "deliverable.md"
    moved_out.write_text("搬迁项目产物\n", encoding="utf-8")
    moved_link = ws / "my_moved_proj"
    moved_link.symlink_to(real_moved, target_is_directory=True)

    manager = SubAgentManager(
        person / "agents",
        params=SubAgentManagerInitParams(
            workspace_root=ws,
            owner_home_dir=str(person),
            owner_scope_root=str(person),
        ),
    )
    ref = str(moved_link / "deliverable.md")
    task = manager.create_run(
        goal="核对个人工作区内指向外部盘的已授权搬迁项目软链接",
        allowed_tools=["read_file"],
        extra_write_roots=[str(moved_link)],
        attributes={"output_files": [ref]},
    )
    task.status = "DONE"
    manager.save(task)
    loaded = manager.load(task.id)
    loaded.capability_grants.append(
        CapabilityGrant(
            id="g-moved",
            request_id="req-moved",
            grant_to_run_id=task.id,
            grant_type="filesystem",
            tools=["read_file"],
            path_scope=[str(moved_link)],
        )
    )
    row = child_result_index(SimpleNamespace(subagents=manager), [loaded])[0]
    assert row["primary_artifact_refs"] == [ref]
    assert [item["path"] for item in row["primary_artifact_stats"]] == [ref]


def test_f7_child_result_index_syscall_budget_at_n_and_10n(tmp_path: Path) -> None:
    import os as _os

    data_root = tmp_path / "data"
    person = data_root / "owners/local/main"
    other = data_root / "owners/local/users/other"
    ws = person / "workspace"
    ws.mkdir(parents=True)
    other.mkdir(parents=True)
    secret = other / "secret.md"
    secret.write_text("secret\n", encoding="utf-8")
    escape = ws / "escape.md"
    escape.symlink_to(secret)

    manager = SubAgentManager(
        person / "agents",
        params=SubAgentManagerInitParams(
            workspace_root=ws,
            owner_home_dir=str(person),
            owner_scope_root=str(person),
        ),
    )

    def measure(count: int) -> tuple[int, dict[str, object]]:
        refs: list[str] = []
        for idx in range(count):
            p = ws / f"art_{count}_{idx}.md"
            p.write_text(f"line-{idx}\n", encoding="utf-8")
            refs.append(str(p))
        refs.append(str(escape))
        task = manager.create_run(
            goal=f"计量 {count} 个产物的系统调用数",
            allowed_tools=["read_file"],
            attributes={"output_files": refs},
        )
        task.status = "DONE"
        manager.save(task)
        loaded = manager.load(task.id)
        agent = SimpleNamespace(subagents=manager)
        names = ("open", "stat", "lstat", "fstat", "readlink", "scandir", "mkdir", "rename", "replace", "unlink")
        total = 0
        originals = {name: getattr(_os, name) for name in names if hasattr(_os, name)}

        def wrap(fn):
            def counted(*a, **kw):
                nonlocal total
                total += 1
                return fn(*a, **kw)
            return counted

        try:
            for name, fn in originals.items():
                setattr(_os, name, wrap(fn))
            row = child_result_index(agent, [loaded])[0]
        finally:
            for name, fn in originals.items():
                setattr(_os, name, fn)
        return total, row

    calls_5, row_5 = measure(5)
    calls_50, row_50 = measure(50)
    assert len(row_5["primary_artifact_stats"]) == 5
    assert len(row_50["primary_artifact_stats"]) == 50
    assert str(escape) not in [item["path"] for item in row_50["primary_artifact_stats"]]
    assert calls_5 <= 120, f"5 artifacts took {calls_5} syscalls"
    assert calls_50 <= 550, f"50 artifacts took {calls_50} syscalls"
    assert (calls_50 - calls_5) <= 45 * 10, f"marginal calls too high: {calls_5} -> {calls_50}"


@pytest.mark.parametrize("home_rel", HOMES)
def test_handle_open_catches_midflight_directory_swap_to_outside_link(
    tmp_path: Path, home_rel: str
) -> None:
    data_root = tmp_path / "data"
    person = data_root / home_rel
    other = data_root / "owners/local/users/other"
    real_sub = person / "new_proj"
    real_sub.mkdir(parents=True)
    other.mkdir(parents=True)

    real_open_dir = nofollow_fs.open_directory_beneath
    swapped = False

    def swap_before_open(root, relative_parts, *args, **kwargs):
        nonlocal swapped
        if not swapped and relative_parts and relative_parts[0] == "new_proj":
            swapped = True
            real_sub.rmdir()
            real_sub.symlink_to(other, target_is_directory=True)
        return real_open_dir(root, relative_parts, *args, **kwargs)

    with patch.object(nofollow_fs, "open_directory_beneath", side_effect=swap_before_open):
        with pytest.raises(NoFollowPathError) as exc_info:
            write_agent_run_text_nofollow(
                real_sub / "runner_prompt.md",
                "MIDFLIGHT",
                homes=(str(person),),
            )

    assert swapped is True
    assert list(other.iterdir()) == []
    assert "拒绝" in str(exc_info.value) and "链接" in str(exc_info.value)


def test_a_subagent_folder_configured_outside_the_home_keeps_every_file(tmp_path: Path) -> None:
    """配置项 subagent_workspace 可以指到个人目录外：结果照常写全，父级照常看得到；别人的目录仍然拒绝。"""
    person, folder = tmp_path / "data/owners/local/main", tmp_path / "elsewhere/subs"
    product = folder / "report.md"
    manager = SubAgentManager(folder, params=SubAgentManagerInitParams(owner_home_dir=str(person), owner_scope_root=str(person)))
    task = manager.create_run(goal="g", allowed_tools=["read_file"], attributes={"output_files": [str(product)]})
    attempt = manager.lifecycle.prepare_runner_attempt(task.id).runner_active_attempt_id
    context = manager.runner_context.write_execution_context(task.id)
    agent = SimpleNamespace(subagents=manager)
    _persist_runner_prompt_before_model(agent, task.id, "PROMPT")
    product.write_text("product")
    manager.runner_result.record_runner_result(RecordRunnerResultParams(
        run_id=task.id, dry_run=False, ok=True, message="done", attempt_id=attempt, status="DONE"))
    done = manager.load(task.id)
    for path in (context.execution_context_json, context.execution_context_file, done.runner_prompt_file, done.runner_result_file):
        assert Path(path).is_relative_to(folder) and Path(path).stat().st_size, path
    [row] = child_result_index(agent, [done])
    assert row["primary_artifact_refs"] == [str(product)] and len(row["primary_artifact_stats"]) == 1
    assert "output_load_error" not in row
    other = person.parent.parent / "providers/feishu/users/ou_2/note.md"
    other.parent.mkdir(parents=True)
    with pytest.raises(NoFollowPathError):
        write_agent_run_text_nofollow(other, "FORGED", homes=run_file_homes(manager))
    assert not other.exists()

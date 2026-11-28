from __future__ import annotations

"""自学习 S1：子代理 lesson → 待确认 Skill 提案 → 用户 CLI 确认后经 guard 安装。"""

import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability import skill_proposals
from agent_py_agent.agent.capability.skill_proposals import (
    SkillProposalError,
    SkillProposalService,
    render_skill_markdown,
)
from agent_py_agent.agent.capability.skill_service import SkillsService
from agent_py_agent.agent.capability.skills import parse_skill_file
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.daily import DailyMemoryStore
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
from agent_py_agent.agent.memory_store.lessons import LessonRepository
from agent_py_agent.agent.memory_store.migration import MemoryMigrationService
from agent_py_agent.agent.memory_store.operations import memory_content_hash
from agent_py_agent.agent.settings import load_config
from agent_py_agent.agent.settings.config import AgentConfig, normalize_agent_config
from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.manager_runner_result_payload import RecordRunnerResultParams
from agent_py_agent.agent.subagents.models import SubAgentParsedOutput, SubAgentTask
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.cli.parser import main as cli_main

LESSON = "修改共享状态前先读取当前版本，再用精确版本做比较交换写入。"
GOAL = "修复并发写入导致的状态覆盖"


def _task(run_id: str = "run-1") -> SubAgentTask:
    return SubAgentTask(
        id=run_id,
        root_id="project-root",
        goal=GOAL,
        thought="",
        plan=[],
        output_json=f"/artifacts/{run_id}/output.json",
        updated_at=100.0,
    )


def _runtime(tmp_path: Path) -> SimpleNamespace:
    home = ensure_my_agent_home(tmp_path / "home")
    candidates = CandidateService(home.owner_memory_candidates_jsonl)
    manager = SubAgentManager(tmp_path / "subagents", candidate_service=candidates)
    return SimpleNamespace(home=home, candidates=candidates, manager=manager, service=SkillProposalService(home))


def _record_lesson(ctx: SimpleNamespace, lesson: str = LESSON, run_id: str = "run-1") -> list:
    return ctx.manager.memory_candidates.record_result_candidates(_task(run_id), lessons=[lesson], findings=[])


def seed_proposals_from_candidates(service: SkillProposalService, candidates: list[object]) -> list:
    """测试专用：替代已退役的 SkillProposalService.propose_from_candidates 写入提案并同步 S1 资产登记。"""
    from agent_py_agent.agent.capability.asset_promotion import register_asset
    from agent_py_agent.agent.capability.skill_learning_store import SkillLearningStore

    eligible = [item for item in candidates if skill_proposals.lesson_candidate_eligible(item)]
    if not eligible:
        return []
    now = skill_proposals._utc_now()
    drafts = [skill_proposals.build_lesson_proposal(item, now=now) for item in eligible]
    with service._locked():
        created = [service._create_if_absent(item) for item in drafts]
    result = [item for item in created if item is not None]
    for draft in drafts:
        item = service.show(draft.proposal_id)
        register_asset(
            SkillLearningStore.for_home(service.home_paths),
            kind="skill",
            asset_id=item.target.skill_name,
            asset={"body": item.draft.body},
            sha256=item.draft.sha256,
            source={"origin": "S1", "proposal_id": item.proposal_id},
            state="trial" if item.status == skill_proposals.PROPOSAL_COMMITTED else "candidate",
        )
    return result


def _proposal_ctx(tmp_path: Path, lesson: str = LESSON) -> SimpleNamespace:
    ctx = _runtime(tmp_path)
    [ctx.proposal] = seed_proposals_from_candidates(ctx.service, _record_lesson(ctx, lesson))
    return ctx


def _tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _proposal_path(ctx: SimpleNamespace) -> Path:
    return ctx.home.owner_skill_proposals_dir / f"{ctx.proposal.proposal_id}.json"


def _target(ctx: SimpleNamespace) -> Path:
    return ctx.home.owner_home_dir / "skills" / ctx.proposal.target.skill_name


def _staging_left(ctx: SimpleNamespace) -> list[Path]:
    return list(ctx.home.owner_skill_proposals_dir.glob(".staging-*"))


def test_self_learning_switch_defaults_on_in_yaml_dataclass_and_normalizer() -> None:
    shipped = load_config(Path(__file__).parents[1] / "config" / "agent_config.yaml")
    normalized, warnings = normalize_agent_config({"enable_self_learning": "false"})

    assert AgentConfig().enable_self_learning is True
    assert shipped.enable_self_learning is True
    assert normalized["enable_self_learning"] is False
    assert warnings == []


def test_explicit_off_agent_has_no_service_and_creates_no_directory(tmp_path: Path) -> None:
    agent = SimpleAgent(
        AgentConfig(my_agent_home=str(tmp_path / "home"), prompt_files=[], enable_self_learning=False),
        tmp_path / "workspace",
    )

    assert agent.subagents.skill_proposals is None
    assert agent.home_paths.owner_skill_proposals_dir == agent.home_paths.owner_data_dir / "skill_proposals"
    assert not agent.home_paths.owner_skill_proposals_dir.exists()


def test_enabled_agent_wires_service_to_scoped_owner_paths(tmp_path: Path) -> None:
    config = AgentConfig(
        my_agent_home=str(tmp_path / "home"),
        prompt_files=[],
        enable_self_learning=True,
        my_agent_owner_provider="feishu",
        my_agent_owner_kind="user",
        my_agent_owner_id="ou_1",
    )
    agent = SimpleAgent(config, tmp_path / "workspace")
    service = agent.subagents.skill_proposals
    owner_home = agent.home_paths.owner_home_dir

    assert isinstance(service, SkillProposalService)
    assert owner_home.parts[-4:] == ("providers", "feishu", "users", "ou_1")
    assert service.directory == owner_home / "data" / "skill_proposals"
    assert service.skills_root == owner_home / "skills"
    assert service.candidates_path == agent.home_paths.owner_memory_candidates_jsonl
    assert not service.directory.exists()


def test_one_lesson_yields_exactly_one_idempotent_proposal(tmp_path: Path) -> None:
    ctx = _runtime(tmp_path)
    recorded = _record_lesson(ctx)
    created = seed_proposals_from_candidates(ctx.service, recorded)
    replays = [seed_proposals_from_candidates(ctx.service, _record_lesson(ctx, run_id=run)) for run in ("run-1", "run-2")]
    files = sorted(ctx.home.owner_skill_proposals_dir.glob("*.json"))
    record = json.loads(files[0].read_text(encoding="utf-8"))
    candidate = recorded[0]
    expected_id = hashlib.sha256((candidate.candidate_id + candidate.content_hash).encode()).hexdigest()[:24]

    assert len(created) == 1 and replays == [[], []]
    assert [path.stem for path in files] == [created[0].proposal_id] == [expected_id]
    assert (record["schema_version"], record["status"], record["revision"]) == (
        "my-agent.skill-proposal.v1",
        "pending_confirmation",
        1,
    )
    assert record["trigger"] == "subagent_lesson_candidate"
    assert record["source"] == {
        "candidate_id": candidate.candidate_id,
        "content_hash": candidate.content_hash,
        "task_ids": ["project-root"],
        "run_ids": ["run-1"],
    }
    assert record["target"] == {"skill_name": f"lesson-{candidate.content_hash[:12]}", "before": "absent"}
    assert LESSON in record["draft"]["body"] and record["draft"]["description"].startswith("子代理经验：")
    assert GOAL in record["draft"]["when_to_use"]
    assert not (ctx.home.owner_home_dir / "skills" / record["target"]["skill_name"]).exists()


def test_scenario_wording_labels_applies_when_not_goal(tmp_path: Path) -> None:
    # applies_when 是“何时适用”的条件说明（这里来自任务 goal），场景标签措辞必须叫“适用场景”，不能叫“任务目标”。
    ctx = _proposal_ctx(tmp_path)
    when_to_use = ctx.proposal.draft.when_to_use
    assert when_to_use.startswith("处理与来源子代理任务相似的工作时参考；适用场景：")
    assert GOAL in when_to_use
    assert "任务目标" not in when_to_use
    # 无场景说明时用固定文案，仍不带“任务目标”字样。
    bare = skill_proposals.render_lesson_draft(SimpleNamespace(
        candidate_type="lesson", origin="subagent_lesson", source_task_ids=("project-root",),
        source_run_ids=("run-1",), status="observed", content=LESSON, content_hash="f" * 64,
        scope={"applies_when": ""}, candidate_id="memory-candidate-1",
    ), "lesson-ffffffffffff").when_to_use
    assert bare == "处理与来源子代理任务相似的工作时参考。"
    assert "任务目标" not in bare


def test_non_lesson_model_inferred_and_provenance_less_candidates_are_ignored(tmp_path: Path) -> None:
    ctx = _runtime(tmp_path)
    findings = ctx.manager.memory_candidates.record_result_candidates(
        _task(), lessons=[], findings=[{"id": "finding-1", "claim": "长期事实候选不是 Skill。", "confidence": 0.9}]
    )
    inferred = ctx.manager.memory_candidates.record_introspection_lesson(
        _task(), suggested_params={"timeout": 60}, failure_type="timeout", attempts=1, confidence=0.9
    )
    orphan = ctx.candidates.observe(
        CandidateObservation(
            candidate_type="lesson",
            content="没有任务来源的经验不能生成提案。",
            subject_key="subagent.lesson.orphan",
            scope=MemoryScope("project", "project:orphan"),
            origin="subagent_lesson",
            evidence_refs=({"source_ref": "manual-note"},),
            promotion_target="lesson",
        )
    )
    mislabeled = ctx.candidates.observe(
        CandidateObservation(
            candidate_type="long_term_fact",
            content="类型不是 lesson 的候选即使标成子代理经验也不能生成提案。",
            subject_key="subagent.lesson.mislabeled",
            scope=MemoryScope("project", "project:project-root"),
            origin="subagent_lesson",
            source_task_ids=("project-root",),
            source_run_ids=("run-1",),
        )
    )
    ignored = [*findings, inferred, orphan, mislabeled, SimpleNamespace(candidate_type="lesson")]

    assert (inferred.candidate_type, inferred.origin, orphan.status) == ("lesson", "model_inferred", "pending_review")
    assert (mislabeled.origin, mislabeled.status) == ("subagent_lesson", "pending_review")
    assert seed_proposals_from_candidates(ctx.service, ignored) == []
    assert not ctx.home.owner_skill_proposals_dir.exists()


def test_curator_migration_keeps_skill_proposal_directory(tmp_path: Path) -> None:
    ctx = _proposal_ctx(tmp_path)
    home = ctx.home
    legacy = home.owner_data_dir / "learning_drafts"
    legacy.mkdir(parents=True)
    (legacy / "draft.json").write_text(json.dumps({"content": "旧学习草稿。"}, ensure_ascii=False), encoding="utf-8")
    before = _tree(home.owner_skill_proposals_dir)
    migration = MemoryMigrationService(
        home_paths=home,
        candidates=ctx.candidates,
        long_term=JsonlMemory(
            home.owner_memory_long_term_jsonl,
            ops_path=home.owner_memory_ops_jsonl,
            candidate_service=ctx.candidates,
        ),
        daily=DailyMemoryStore(home.owner_memory_daily_dir),
        lessons=LessonRepository(home.owner_memory_lessons_dir, home.owner_memory_routing_index_md),
    )

    report = migration.apply()

    assert report.ok and report.applied
    assert "learning_drafts" in {finding.category for finding in report.findings}
    assert not legacy.exists()
    assert before and _tree(home.owner_skill_proposals_dir) == before
    assert [item.proposal_id for item in ctx.service.list()] == [ctx.proposal.proposal_id]


def _stale_revision(ctx: SimpleNamespace) -> int:
    return 2


def _occupied_target(ctx: SimpleNamespace) -> int:
    _target(ctx).mkdir(parents=True)
    (_target(ctx) / "SKILL.md").write_text("---\nname: mine\ndescription: 用户自己的 Skill\n---\n", encoding="utf-8")
    return 1


def _changed_candidate(ctx: SimpleNamespace) -> int:
    from dataclasses import replace

    from agent_py_agent.agent.memory_store import candidates

    # 模拟另一规范writer改写源记录；索引/摘要仍合法，拒绝原因必须是SOURCE_CHANGED而非坏账。
    service = ctx.candidates
    with service._locked_candidates():
        rows = service._load_unlocked()
        position = rows.index_for(ctx.proposal.source.candidate_id)
        content = "候选正文已被改写。"
        rows[position] = replace(rows[position], content=content, content_hash=memory_content_hash(content))
        candidates._write_candidates_unlocked(service.path, rows, admission=candidates._NullAdmission())
    return 1


def _redacted_candidate(ctx: SimpleNamespace) -> int:
    ctx.candidates.redact_content(content_hashes={ctx.proposal.source.content_hash})
    return 1


def _rejected_candidate(ctx: SimpleNamespace) -> int:
    ctx.candidates.transition(ctx.proposal.source.candidate_id, "rejected", reviewer="admin")
    return 1


def _deleted_candidate(ctx: SimpleNamespace) -> int:
    _rejected_candidate(ctx)
    ctx.candidates.delete_terminal([ctx.proposal.source.candidate_id])
    return 1


def _tampered_draft(ctx: SimpleNamespace) -> int:
    record = json.loads(_proposal_path(ctx).read_text(encoding="utf-8"))
    record["draft"]["body"] += "\n未经用户查看的新增内容。"
    _proposal_path(ctx).write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    return 1


@pytest.mark.parametrize(
    ("mutate", "code"),
    [
        (_stale_revision, "SKILL_PROPOSAL_REVISION_MISMATCH"),
        (_occupied_target, "SKILL_PROPOSAL_TARGET_EXISTS"),
        (_changed_candidate, "SKILL_PROPOSAL_SOURCE_CHANGED"),
        (_redacted_candidate, "SKILL_PROPOSAL_SOURCE_REDACTED"),
        (_rejected_candidate, "SKILL_PROPOSAL_SOURCE_INACTIVE"),
        (_deleted_candidate, "SKILL_PROPOSAL_SOURCE_MISSING"),
        (_tampered_draft, "SKILL_PROPOSAL_DRAFT_MISMATCH"),
    ],
)
def test_confirm_refusals_write_nothing_and_keep_proposal_pending(tmp_path: Path, mutate, code: str) -> None:
    ctx = _proposal_ctx(tmp_path)
    revision = mutate(ctx)
    proposal_before = _proposal_path(ctx).read_bytes()
    target_before = _tree(_target(ctx))

    outcome = ctx.service.confirm(ctx.proposal.proposal_id, revision)

    assert (outcome.ok, outcome.code, outcome.proposal) == (False, code, None)
    assert _proposal_path(ctx).read_bytes() == proposal_before
    assert _tree(_target(ctx)) == target_before
    assert ctx.service.show(ctx.proposal.proposal_id).status == "pending_confirmation"
    assert _staging_left(ctx) == []


def test_confirm_refuses_guard_caution_verdict(tmp_path: Path) -> None:
    ctx = _proposal_ctx(tmp_path, lesson="部署失败时不要用 chmod 777 放开整个目录，只给目标文件最小权限。")
    before = _proposal_path(ctx).read_bytes()

    outcome = ctx.service.confirm(ctx.proposal.proposal_id, 1)

    assert (outcome.ok, outcome.code) == (False, "SKILL_PROPOSAL_GUARD_BLOCKED")
    assert (outcome.detail["verdict"], outcome.detail["trust_level"]) == ("caution", "agent_generated")
    assert "insecure_perms" in outcome.detail["findings"]
    assert not _target(ctx).exists()
    assert _proposal_path(ctx).read_bytes() == before
    assert _staging_left(ctx) == []


def _raise_os_error(*_args, **_kwargs):
    raise OSError("simulated storage failure")


_FAILURE_PATCHES = {
    "install": (os, "replace", "SKILL_PROPOSAL_INSTALL_FAILED"),
    "commit": (skill_proposals, "write_json_file_atomic_unlocked", "SKILL_PROPOSAL_RECORD_WRITE_FAILED"),
}


@pytest.mark.parametrize("failure", sorted(_FAILURE_PATCHES))
def test_install_or_commit_failure_leaves_no_skill(tmp_path: Path, monkeypatch, failure: str) -> None:
    module, attribute, code = _FAILURE_PATCHES[failure]
    ctx = _proposal_ctx(tmp_path)
    before = _proposal_path(ctx).read_bytes()
    monkeypatch.setattr(module, attribute, _raise_os_error)

    outcome = ctx.service.confirm(ctx.proposal.proposal_id, 1)
    monkeypatch.undo()

    assert (outcome.ok, outcome.code) == (False, code)
    assert not _target(ctx).exists()
    assert _proposal_path(ctx).read_bytes() == before
    assert _staging_left(ctx) == []


def test_confirm_installs_skill_for_next_snapshot_only(tmp_path: Path) -> None:
    ctx = _proposal_ctx(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    skills = SkillsService(
        home_paths=ctx.home,
        workspace_root=workspace,
        policy_provider=lambda: resolve_effective_owner_policy(ctx.home),
    )
    name = ctx.proposal.target.skill_name
    earlier = skills.snapshot_for(workspace)

    outcome = ctx.service.confirm(ctx.proposal.proposal_id, 1)
    later = skills.snapshot_for(workspace)
    entry = later.resolve(name)

    assert (outcome.ok, outcome.code) == (True, "SKILL_PROPOSAL_COMMITTED")
    assert (outcome.proposal.status, outcome.proposal.revision) == ("committed", 2)
    assert outcome.proposal.receipt["guard_verdict"] == "safe"
    assert earlier.resolve(name) is None and earlier.fingerprint != later.fingerprint
    assert (entry.stable_id, entry.content_sha256) == (f"owner:{name}", ctx.proposal.draft.sha256)
    assert LESSON in later.read_body(name)
    assert ctx.service.show(ctx.proposal.proposal_id).revision == 2
    assert ctx.service.confirm(ctx.proposal.proposal_id, 2).code == "SKILL_PROPOSAL_NOT_PENDING"
    assert _staging_left(ctx) == []


def test_hostile_lesson_text_round_trips_through_skill_parser(tmp_path: Path) -> None:
    ctx = _proposal_ctx(tmp_path, lesson='C# 项目里 "配置" 先校验 # 再写入\r\n第二行说明 "引号结尾"')
    name = ctx.proposal.target.skill_name
    draft = ctx.proposal.draft
    path = tmp_path / "parsed" / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(render_skill_markdown(name, draft), encoding="utf-8")

    card = parse_skill_file(path, require_frontmatter=True)

    assert (card.name, card.description, card.when_to_use) == (name, draft.description, draft.when_to_use)
    assert "\r" not in draft.body and "C# 项目里" in draft.body


def test_invalid_missing_and_corrupt_proposals_return_structured_codes(tmp_path: Path) -> None:
    ctx = _proposal_ctx(tmp_path)
    _proposal_path(ctx).write_text("{not json", encoding="utf-8")

    assert ctx.service.confirm("../../escape", 1).code == "SKILL_PROPOSAL_INVALID_ID"
    assert ctx.service.reject("0" * 24, 1).code == "SKILL_PROPOSAL_NOT_FOUND"
    assert ctx.service.confirm(ctx.proposal.proposal_id, 1).code == "SKILL_PROPOSAL_CORRUPT"
    with pytest.raises(SkillProposalError) as listing:
        ctx.service.list()
    assert listing.value.code == "SKILL_PROPOSAL_CORRUPT"
    assert not _target(ctx).exists()


PROCEDURAL_LESSON = "1. 修改共享状态前先读取当前版本。\n2. 再用精确版本做比较交换写入。"


def _run_with(
    ctx: SimpleNamespace,
    proposals: object,
    *,
    lesson: str = LESSON,
    enqueue_callback: object | None = None,
) -> tuple:
    ctx.manager.skill_proposals = proposals
    if enqueue_callback is not None:
        ctx.manager.enqueue_lesson_candidates = enqueue_callback
    task = ctx.manager.create_run(goal=GOAL, thought="记录经验", plan=["整理"])
    structured = SubAgentParsedOutput(found=True, ok=True, status="DONE", summary="已完成", lessons=[lesson])
    result = ctx.manager.runner_result.record_runner_result(
        RecordRunnerResultParams(
            run_id=task.id,
            dry_run=False,
            ok=True,
            message="已完成",
            status="DONE",
            turn_end_reason="completed",
            structured_output=structured,
        )
    )
    saved = ctx.manager.load(task.id)
    return result, saved, Path(saved.work_log_file).read_text(encoding="utf-8")


def test_proposal_failure_never_affects_runner_result(tmp_path: Path) -> None:
    ctx = _runtime(tmp_path)

    def _exploding_enqueue(_candidates):
        raise RuntimeError("carrier queue unavailable")

    result, saved, work_log = _run_with(
        ctx,
        ctx.service,
        lesson=PROCEDURAL_LESSON,
        enqueue_callback=_exploding_enqueue,
    )

    assert result.ok is True and saved.status == "DONE"
    assert [item.candidate_type for item in ctx.candidates.list()] == ["lesson"]
    assert "skill_carrier_error=RuntimeError" in work_log
    assert not ctx.home.owner_skill_proposals_dir.exists()


def test_runner_result_keeps_proposal_pending_until_user_confirmation(tmp_path: Path) -> None:
    # 最新 R-7 / V2-4 边界：自主 runner 流程绝不生成 S1 待确认提案；程序型候选只走宿主自动入队回调，
    # 而显式调用 S1 SkillProposalService 时仍须经用户按精确 revision 确认后才会安装。
    ctx = _runtime(tmp_path)
    enqueued_ids: list[str] = []

    def _enqueue(candidates):
        queued = []
        for item in candidates:
            enqueued_ids.append(item.candidate_id)
            queued.append({"candidate_id": item.candidate_id, "request_key": "deadbeef01234567", "status": "queued"})
        return {"queued": queued, "refused": [], "deferred": []}

    result, saved, work_log = _run_with(
        ctx,
        ctx.service,
        lesson=PROCEDURAL_LESSON,
        enqueue_callback=_enqueue,
    )

    assert result.ok is True and saved.status == "DONE"
    assert len(enqueued_ids) == 1
    assert "skill_carrier_queued=1" in work_log
    assert "skill_proposals" not in work_log
    assert not ctx.home.owner_skill_proposals_dir.exists()

    # 直接显式 S1 提案接口仍保持 pending_confirmation，直到用户按准确 revision 确认。
    [proposal] = seed_proposals_from_candidates(ctx.service, _record_lesson(ctx))
    assert proposal.status == "pending_confirmation"
    assert not proposal.receipt
    assert ctx.service.confirm(proposal.proposal_id, proposal.revision).ok
    proposal = ctx.service.show(proposal.proposal_id)
    assert proposal.receipt["confirmed_by"] == "user" and proposal.receipt["guard_verdict"] == "safe"
    assert (ctx.home.owner_home_dir / "skills" / proposal.target.skill_name / "SKILL.md").is_file()


def test_runner_result_without_service_records_candidate_only(tmp_path: Path) -> None:
    ctx = _runtime(tmp_path)

    result, _saved, work_log = _run_with(ctx, None)

    assert result.ok is True
    assert [item.candidate_type for item in ctx.candidates.list()] == ["lesson"]
    assert "skill_proposals" not in work_log
    assert "skill_carrier" not in work_log
    assert not ctx.home.owner_skill_proposals_dir.exists()


def _config(tmp_path: Path) -> Path:
    config_path = tmp_path / "agent_config.yaml"
    config_path.write_text(f'my_agent_home: "{tmp_path / "home"}"\n', encoding="utf-8")
    return config_path


def _cli(capsys, config_path: Path, *argv: str) -> tuple[int, dict]:
    code = cli_main(["--config", str(config_path), "skills", "proposals", *argv, "--json"])
    return code, json.loads(capsys.readouterr().out)


def test_cli_list_show_confirm_reject_round_trip(tmp_path: Path, capsys) -> None:
    ctx = _runtime(tmp_path)
    first = seed_proposals_from_candidates(ctx.service, _record_lesson(ctx))[0]
    second = seed_proposals_from_candidates(ctx.service, _record_lesson(ctx, "写入用户文件前先备份原文件。", "run-2"))[0]
    config_path = _config(tmp_path)

    listed = _cli(capsys, config_path, "list")
    shown = _cli(capsys, config_path, "show", first.proposal_id)
    confirmed = _cli(capsys, config_path, "confirm", first.proposal_id, "--expected-revision", "1")
    rejected = _cli(capsys, config_path, "reject", second.proposal_id, "--expected-revision", "1")
    pending = _cli(capsys, config_path, "list", "--status", "pending_confirmation")
    again = _cli(capsys, config_path, "confirm", first.proposal_id, "--expected-revision", "2")

    assert listed[0] == 0 and listed[1]["self_learning_enabled"] is True
    assert {item["proposal_id"] for item in listed[1]["proposals"]} == {first.proposal_id, second.proposal_id}
    assert shown[0] == 0 and shown[1]["proposal"]["draft"]["sha256"] == first.draft.sha256
    assert confirmed[0] == 0 and confirmed[1]["code"] == "SKILL_PROPOSAL_COMMITTED"
    assert confirmed[1]["proposal"]["status"] == "committed"
    assert (ctx.home.owner_home_dir / "skills" / first.target.skill_name / "SKILL.md").is_file()
    assert rejected[0] == 0 and rejected[1]["proposal"]["status"] == "rejected"
    assert not (ctx.home.owner_home_dir / "skills" / second.target.skill_name).exists()
    assert pending[0] == 0 and pending[1]["proposals"] == []
    assert again[0] == 1 and again[1]["error_code"] == "SKILL_PROPOSAL_NOT_PENDING"


def test_cli_human_output_shows_review_facts(tmp_path: Path, capsys) -> None:
    ctx = _proposal_ctx(tmp_path)

    code = cli_main(["--config", str(_config(tmp_path)), "skills", "proposals", "show", ctx.proposal.proposal_id])
    output = capsys.readouterr().out

    assert code == 0
    for text in (ctx.proposal.proposal_id, "subagent_lesson_candidate", "project-root", LESSON, GOAL):
        assert text in output
    assert f"--expected-revision {ctx.proposal.revision}" in output


def _numbered_proposal(source, number, *, status=skill_proposals.PROPOSAL_PENDING):
    candidate_id = f"memory-candidate-fixture-{number}"
    identity = skill_proposals.skill_proposal_id(candidate_id, source.source.content_hash)
    return replace(source, source=replace(source.source, candidate_id=candidate_id),
                   proposal_id=identity, created_at=f"2099-01-01T00:00:00.{number:06d}+00:00", status=status)


def test_native_proposal_publication_advances_warm_index_across_scan_limit(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability.skill_proposal_index import ProposalIndexUnavailable

    ctx = _proposal_ctx(tmp_path)
    service, source = ctx.service, ctx.proposal

    proposal = partial(_numbered_proposal, source)

    def path(row):
        return service.directory / f"{row.proposal_id}.json"

    # 遗留存量跨过完整扫描预算，首读可以分批，但后续每次宿主落盘都必须能直接翻页。
    for number in range(258):
        archived = proposal(number, status=skill_proposals.PROPOSAL_REJECTED)
        path(archived).write_bytes(skill_proposals._encode_record(archived))
    read = skill_proposals._read_proposal
    reads = []

    def observe(leaf):
        reads.append(leaf)
        return read(leaf)

    def page(status=None):
        reads.clear()
        rows, _ = service.page(limit=1, status=status)
        assert len(reads) <= 2
        return rows

    monkeypatch.setattr(skill_proposals, "_read_proposal", observe)
    with pytest.raises(ProposalIndexUnavailable) as first:
        service.page(limit=1)
    assert first.value.code == "SKILL_PROPOSAL_INDEX_WARMING"
    for step in range(4):
        during_scan = replace(proposal(1000 + step, status=skill_proposals.PROPOSAL_REJECTED),
                              created_at="2000-01-01T00:00:00+00:00")
        with service._locked():
            assert service._create_if_absent(during_scan) == during_scan
        try:
            initial, _ = service.page(limit=1)
            break
        except ProposalIndexUnavailable as exc:
            assert exc.code == "SKILL_PROPOSAL_INDEX_WARMING"
    else:
        pytest.fail("原生提案持续发布导致冷建反复丢失游标")
    assert initial[0].proposal_id == proposal(257).proposal_id
    assert len(reads) <= 259 + step + 3  # 冷建不得在每次单条发布后重新解码历史。
    assert service.confirm(source.proposal_id, source.revision).ok
    assert page(skill_proposals.PROPOSAL_COMMITTED)[0].proposal_id == source.proposal_id
    for number in range(258, 262):
        row = proposal(number)
        with service._locked():
            assert service._create_if_absent(row) == row
        assert page()[0] == row
        assert service.reject(row.proposal_id, row.revision).ok
        assert page(skill_proposals.PROPOSAL_REJECTED)[0].proposal_id == row.proposal_id
    orphan = proposal(262)
    with service._locked():
        assert service._create_if_absent(orphan) == orphan
    assert page()[0] == orphan
    assert service.prune_orphaned(batch_count=32) == 1
    assert page(skill_proposals.PROPOSAL_PENDING) == ()

    # 外部替换一个已拒绝条目、删除另一个，再发布新提案；不能只应用宿主记录的变化。
    stale = replace(row, status=skill_proposals.PROPOSAL_PENDING, revision=row.revision + 2)
    external = proposal(263)
    replacement, new_file = tmp_path / "replacement", tmp_path / "new"
    replacement.write_bytes(skill_proposals._encode_record(stale))
    new_file.write_bytes(skill_proposals._encode_record(external))
    subprocess.run([
        sys.executable, "-c",
        "import os, sys\nos.replace(sys.argv[1], sys.argv[2])\nos.unlink(sys.argv[3])\nos.replace(sys.argv[4], sys.argv[5])",
        replacement, path(row), path(proposal(260)), new_file, path(external),
    ], cwd=tmp_path, timeout=10, check=True)
    reads.clear()
    for _ in range(3):
        try:
            pending, _ = service.page(limit=3, status=skill_proposals.PROPOSAL_PENDING)
            break
        except ProposalIndexUnavailable as exc:
            assert exc.code == "SKILL_PROPOSAL_INDEX_WARMING"
    else:
        pytest.fail("外部变更后提案分页未收敛")
    assert pending == (external, stale)
    assert len(reads) <= 5  # 两处变化的正文和本页两项，不能重读 259 份旧正文。
    rejected, _ = service.page(limit=3, status=skill_proposals.PROPOSAL_REJECTED)
    assert [item.proposal_id for item in rejected] == [proposal(n).proposal_id for n in (259, 258, 257)]


@pytest.mark.parametrize("invalid_position", ("same", "chain_start", "chain_middle"))
@pytest.mark.parametrize("changed_field", ("status", "created_at"))
def test_in_place_invalidation_survives_native_revision_chain(tmp_path, invalid_position, changed_field):
    from agent_py_agent.agent.capability.skill_proposal_index import (
        directory_generation,
        index_for,
    )

    ctx = _proposal_ctx(tmp_path)
    service, first = ctx.service, ctx.proposal
    next_proposals = [
        seed_proposals_from_candidates(service, _record_lesson(ctx, f"在提案修订前核验真实版本 {n}", f"run-{n}"))[0]
        for n in (2, 3)
    ]
    rows, _ = service.page(limit=3)
    original = directory_generation(service.directory)
    assert len(rows) == 3
    projection = index_for(service.directory)
    limit = skill_proposals._S1_PRUNE_MAX_INSPECT_COUNT
    assert projection._changes(original, original, limit) == {}
    original_build = projection.warm_progress().build
    if invalid_position == "chain_middle":
        earlier = next_proposals[1]
        assert service.reject(earlier.proposal_id, earlier.revision).ok

    # 外部原位改键不会刷新目录代次，首个校核片应将这个小目录的排序、筛选和游标一起更新。
    _, old_cursor_generation = service.page(limit=3)
    stale_generation = directory_generation(service.directory)
    edit = {"status": skill_proposals.PROPOSAL_REJECTED} if changed_field == "status" else {
        "created_at": "2099-01-01T00:00:00+00:00",
    }
    changed = replace(first, **edit, revision=first.revision + 1)
    _proposal_path(ctx).write_bytes(skill_proposals._encode_record(changed))
    assert directory_generation(service.directory) == stale_generation
    rows, new_cursor_generation = service.page(limit=3)
    expected = sorted(
        (service.show(item.proposal_id) for item in (first, *next_proposals)),
        key=lambda item: (item.created_at, item.proposal_id), reverse=True,
    )
    assert rows == tuple(expected) and changed in rows
    assert new_cursor_generation != old_cursor_generation
    for status in (skill_proposals.PROPOSAL_PENDING, skill_proposals.PROPOSAL_REJECTED):
        filtered, _ = service.page(status=status, limit=3)
        assert filtered == tuple(item for item in expected if item.status == status)

    if invalid_position != "same":
        later = next_proposals[0]
        # 已有读占住投影工位，原生写成功后将校核留给下一次请求。
        with projection.lock:
            assert service.reject(later.proposal_id, later.revision).ok
        current = directory_generation(service.directory)
        assert current != stale_generation
        # 真实的后续原生代次不能吞掉任何先前已发现的单叶差异。
        edges = set(projection.changes)
        assert (stale_generation, current, f"{later.proposal_id}.json") in edges
        if invalid_position == "chain_middle":
            assert (original, stale_generation, f"{earlier.proposal_id}.json") in edges

    rejected, _ = service.page(limit=3, status=skill_proposals.PROPOSAL_REJECTED)
    pending, _ = service.page(limit=3, status=skill_proposals.PROPOSAL_PENDING)
    if changed_field == "status":
        assert changed in rejected and first.proposal_id not in {row.proposal_id for row in pending}
    else:
        assert pending[0] == changed and first.proposal_id not in {row.proposal_id for row in rejected}
    assert projection.warm_progress().build is original_build


def test_unmapped_invalidation_in_middle_of_native_chain_requires_full_recheck(tmp_path):
    from agent_py_agent.agent.capability.skill_proposal_index import directory_generation, index_for

    ctx = _proposal_ctx(tmp_path)
    service = ctx.service
    later, = seed_proposals_from_candidates(service, _record_lesson(ctx, "核对中间未知代次", "run-next"))
    service.page(limit=2)
    original = directory_generation(service.directory)
    projection = index_for(service.directory)
    with projection.lock:
        assert service.reject(ctx.proposal.proposal_id, ctx.proposal.revision).ok
        middle = directory_generation(service.directory)
        assert service.reject(later.proposal_id, later.revision).ok
    current = directory_generation(service.directory)
    assert len({original, middle, current}) == 3
    assert {(original, middle, f"{ctx.proposal.proposal_id}.json"),
            (middle, current, f"{later.proposal_id}.json")} <= set(projection.changes)
    projection.invalidate(middle)
    assert projection._changes(original, current, skill_proposals._S1_PRUNE_MAX_INSPECT_COUNT) is None
    projection.invalidate(middle)
    rejected, _ = service.page(limit=2, status=skill_proposals.PROPOSAL_REJECTED)
    assert {row.proposal_id for row in rejected} == {ctx.proposal.proposal_id, later.proposal_id}


def test_concurrent_external_rename_is_not_hidden_by_native_change_hint(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability.skill_proposal_index import ProposalIndexUnavailable

    ctx = _proposal_ctx(tmp_path)
    service, native = ctx.service, ctx.proposal
    external, = seed_proposals_from_candidates(service, _record_lesson(ctx, "另一份原生提案", "run-external"))
    first, _ = service.page(limit=2, status=skill_proposals.PROPOSAL_PENDING)
    assert {row.proposal_id for row in first} == {native.proposal_id, external.proposal_id}

    updated = replace(external, status=skill_proposals.PROPOSAL_REJECTED, revision=external.revision + 1)
    staged = tmp_path / "external-revision.json"
    staged.write_bytes(skill_proposals._encode_record(updated))
    canonical = service.directory / f"{external.proposal_id}.json"
    write = skill_proposals.write_json_file_atomic_unlocked

    def native_then_external(path, row):
        write(path, row)
        # A 已经落盘但尚未登记代次；外部进程不参与 owner 锁，替换 B。
        subprocess.run([sys.executable, "-c", "import os,sys; os.replace(sys.argv[1], sys.argv[2])",
                        staged, canonical], check=True, timeout=10, cwd=tmp_path)

    monkeypatch.setattr(skill_proposals, "write_json_file_atomic_unlocked", native_then_external)
    assert service.reject(native.proposal_id, native.revision).ok
    assert service.show(external.proposal_id) == updated
    for _ in range(3):
        try:
            rejected, _ = service.page(limit=2, status=skill_proposals.PROPOSAL_REJECTED)
            break
        except ProposalIndexUnavailable as exc:
            assert exc.code in {"SKILL_PROPOSAL_INDEX_WARMING", "SKILL_PROPOSAL_INDEX_CHANGED"}
    else:
        pytest.fail("外部替换未能与原生修改收敛")
    assert {row.proposal_id for row in rejected} == {native.proposal_id, external.proposal_id}


@pytest.mark.parametrize("removed_status", [skill_proposals.PROPOSAL_PENDING, skill_proposals.PROPOSAL_REJECTED])
def test_unlocked_create_and_remove_within_native_hint_converge_on_warm_pages(tmp_path, monkeypatch, removed_status):
    from agent_py_agent.agent.capability.skill_proposal_index import ProposalIndexUnavailable

    ctx = _proposal_ctx(tmp_path)
    service, native = ctx.service, ctx.proposal
    proposal = partial(_numbered_proposal, native)

    def leaf(row):
        return service.directory / f"{row.proposal_id}.json"

    for number in range(520):
        row = proposal(number)
        leaf(row).write_bytes(skill_proposals._encode_record(row))
    removed = proposal(997, status=removed_status)
    added = proposal(998, status=skill_proposals.PROPOSAL_REJECTED)
    leaf(removed).write_bytes(skill_proposals._encode_record(removed))
    for _ in range(4):
        try:
            original, _ = service.page(limit=1, status=removed_status)
            break
        except ProposalIndexUnavailable as exc:
            assert exc.code == "SKILL_PROPOSAL_INDEX_WARMING"
    assert original == (removed,)
    stage = tmp_path / "new.json"
    stage.write_bytes(skill_proposals._encode_record(added))
    write = skill_proposals.write_json_file_atomic_unlocked

    def interleave(path, value):
        write(path, value)
        subprocess.run([sys.executable, "-c", "import os,sys; os.remove(sys.argv[1]); os.replace(*sys.argv[2:])",
                        leaf(removed), stage, leaf(added)], check=True, cwd=tmp_path, timeout=10)

    monkeypatch.setattr(skill_proposals, "write_json_file_atomic_unlocked", interleave)
    assert service.reject(native.proposal_id, native.revision).ok
    for _ in range(8):
        try:
            rows, _ = service.page(limit=3, status=skill_proposals.PROPOSAL_REJECTED)
            if {item.proposal_id for item in rows} == {native.proposal_id, added.proposal_id}:
                pending, _ = service.page(limit=1, status=skill_proposals.PROPOSAL_PENDING)
                if pending == (proposal(519),):
                    break
        except ProposalIndexUnavailable as exc:
            assert exc.code == "SKILL_PROPOSAL_INDEX_CHANGED"
    else:
        pytest.fail("连续暖读未消除外部新增或删除的提案差异")


@pytest.mark.parametrize("change, expected", [("delete", "SKILL_PROPOSAL_INDEX_CHANGED"),
                                              ("damage", "SKILL_PROPOSAL_CORRUPT")])
def test_selected_proposal_compares_disappearance_and_damage_with_current_record(tmp_path, monkeypatch, change, expected):
    from agent_py_agent.agent.capability.skill_proposal_index import ProposalIndexUnavailable

    ctx = _proposal_ctx(tmp_path)
    assert ctx.service.page(limit=1)[0] == (ctx.proposal,)
    original = ctx.service.show

    def disappear(proposal_id):
        leaf = _proposal_path(ctx)
        if change == "delete":
            leaf.unlink()
        else:
            leaf.write_bytes(b"{")
        return original(proposal_id)

    monkeypatch.setattr(ctx.service, "show", disappear)
    with pytest.raises((ProposalIndexUnavailable, SkillProposalError)) as refused:
        ctx.service.page(limit=1)
    assert refused.value.code == expected


def _second_proposal_writer(paths, creation, confirmation, ready):
    from agent_py_agent.agent.common.json_io import locked_json_path

    service = SkillProposalService(paths)
    with pytest.raises(BlockingIOError), locked_json_path(service.directory / skill_proposals._LOCK_NAME, blocking=False):
        pass
    with ready:
        ready.send("owner lock held")
    assert service._create_if_absent(creation) == creation
    assert service.confirm(confirmation.proposal_id, confirmation.revision).ok


def test_spawned_proposal_writer_serializes_create_and_confirm_with_reject(tmp_path):
    from multiprocessing import get_context

    ctx = _proposal_ctx(tmp_path)
    service, existing = ctx.service, ctx.proposal
    confirmation, = seed_proposals_from_candidates(service, _record_lesson(ctx, "异进程审核另一条", "another"))
    creation = _numbered_proposal(existing, 999)
    service.page(limit=3)
    spawn = get_context("spawn")
    receive, send = spawn.Pipe(duplex=False)
    worker = spawn.Process(target=_second_proposal_writer, args=(ctx.home, creation, confirmation, send))
    try:
        with receive, service._locked():
            worker.start()
            send.close()
            assert receive.poll(15) and receive.recv() == "owner lock held"
            assert service.reject(existing.proposal_id, existing.revision).ok
        worker.join(15)
        assert worker.exitcode == 0
    finally:
        send.close()
        if worker.is_alive():
            worker.terminate()
            worker.join(5)
        worker.close()
    rows, _ = service.page(limit=3)
    assert {row.proposal_id: row.status for row in rows} == {
        existing.proposal_id: skill_proposals.PROPOSAL_REJECTED,
        creation.proposal_id: skill_proposals.PROPOSAL_PENDING,
        confirmation.proposal_id: skill_proposals.PROPOSAL_COMMITTED,
    }


def test_proposal_create_with_another_owner_admission_never_writes(tmp_path):
    first = _proposal_ctx(tmp_path / "first")
    other = _proposal_ctx(tmp_path / "other")
    creation = _numbered_proposal(other.proposal, 123)
    with first.service._locked(), pytest.raises(skill_proposals.OwnerQuotaUnavailable):
        other.service._create_if_absent(creation)
    assert not (other.service.directory / f"{creation.proposal_id}.json").exists()


def test_post_write_verification_keeps_committed_receipt_and_reports_corrupt_record_on_read(tmp_path):
    ctx = _proposal_ctx(tmp_path)
    service = ctx.service
    other, = seed_proposals_from_candidates(service, _record_lesson(ctx, "另一份不合规记录", "another"))
    assert len(service.page(limit=2)[0]) == 2
    (service.directory / f"{other.proposal_id}.json").write_bytes(b"{")
    assert service.reject(ctx.proposal.proposal_id, ctx.proposal.revision).ok
    assert service.show(ctx.proposal.proposal_id).status == skill_proposals.PROPOSAL_REJECTED
    with pytest.raises(SkillProposalError) as refused:
        service.page(limit=2)
    assert refused.value.code == skill_proposals.CODE_CORRUPT


@pytest.mark.parametrize("change_after", [12, None], ids=["handle-change", "unknown-change"])
def test_leaf_change_witness_controls_filtered_projection(tmp_path, monkeypatch, change_after):
    from agent_py_agent.agent.capability import skill_proposal_index
    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError

    ctx = _proposal_ctx(tmp_path)
    path = _proposal_path(ctx)
    first_stat, witness = path.lstat(), 11
    reads = []
    original_read = skill_proposals._read_proposal
    original_identity = skill_proposal_index.file_identity_snapshot

    def identity(leaf):
        if leaf == path:
            if isinstance(witness, NoFollowPathError):
                raise witness
            return first_stat, witness
        return original_identity(leaf)

    def read(leaf):
        reads.append(leaf)
        return original_read(leaf)

    monkeypatch.setattr(skill_proposal_index, "file_identity_snapshot", identity)
    monkeypatch.setattr(skill_proposals, "_read_proposal", read)
    rejected = {"limit": 1, "status": skill_proposals.PROPOSAL_REJECTED}
    assert ctx.service.page(**rejected)[0] == ()
    reads.clear()
    assert ctx.service.page(**rejected)[0] == () and not reads

    # 模拟 Windows 路径 stat 不变。句柄能证实改变或缺乏可靠变更时，均须核对所选原件。
    item = replace(ctx.proposal, revision=2, status=skill_proposals.PROPOSAL_REJECTED)
    path.write_bytes(skill_proposals._encode_record(item))
    witness = change_after
    assert ctx.service.page(**rejected)[0] == (item,)
    if witness is None:
        path.write_bytes(skill_proposals._encode_record(ctx.proposal))
        assert ctx.service.page(**rejected)[0] == ()

    reads.clear()
    witness = NoFollowPathError("managed snapshot source changed")
    with pytest.raises(NoFollowPathError, match="managed snapshot source changed"):
        ctx.service.page(**rejected)
    assert not reads

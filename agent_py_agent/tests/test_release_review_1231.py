"""12-31 发版前会诊找到的几处：每条都先有会诊人的复现脚本，这里留下最短的一份。"""
from __future__ import annotations

KEPT_VIEW = False  # 这里要的正是磁盘上的散件本身

import hashlib
import json
import os
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.agent_tree import node_rendering
from agent_py_agent.agent.artifacts.registry import ArtifactRegistration, register_artifact
from agent_py_agent.agent.assets.usage_store import file_hasher
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError, open_user_binary
from agent_py_agent.agent.conversation import display_archive, runtime
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.scheduler.service import SchedulerService
from agent_py_agent.agent.subagents import result_artifact_evidence as evidence
from agent_py_agent.agent.subagents.controlled_exec_gateway import (
    ControlledExecRequest,
    plan_controlled_exec,
)
from agent_py_agent.agent.subagents.models import CapabilityGrant
from agent_py_agent.agent.subagents.task_trash import TaskTrashMoveRequest, move_to_task_trash
from agent_py_agent.agent.tooling import web_project_integrity
from agent_py_agent.agent.user_space import kept_files, storage_handoff
from agent_py_agent.cli import kept_export, older_package

_PEOPLE = ("owners/local/main", "owners/providers/feishu/users/probe")


@pytest.fixture(autouse=True)
def _writable():
    kept_files.declare_writable_process()


def _claims(tmp_path, person):
    home = tmp_path / person
    home.mkdir(mode=0o700, parents=True)
    store = ConversationStore(home / "conversations")
    thread = store.threads.create().thread_id
    return home, store, thread, {"thread_id": thread, "reason": "scheduled_job_due", "lease_seconds": 3600}


def _copy_back(home, store, thread, payload):
    """管理员从备份里补回一份旧散件：内容是旧的，修改时间却是现在。"""
    kept_files.close_connections(home, scope="user")
    path = store.storage.background_claim_path(thread)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))
    later = time.time() + 5
    os.utime(path, (later, later))
    return path


@pytest.mark.parametrize("person", _PEOPLE)
def test_an_older_claim_copied_back_does_not_end_the_running_one(tmp_path, person):
    home, store, thread, request = _claims(tmp_path, person)
    first = store.claims.acquire({**request, "task_id": "one"})
    finished = store.claims.finish({**request, "claim_id": first["claim_id"], "status": "finished"})
    running = store.claims.acquire({**request, "task_id": "two"})
    path = _copy_back(home, store, thread, finished)
    now = store.claims.load(thread)
    assert (now["task_id"], now["status"]) == ("two", "running")
    assert store.claims.acquire({**request, "task_id": "three"}) is None
    assert store.claims.renew({**request, "claim_id": running["claim_id"]})
    assert path.exists()  # 对不上的旧件留在原处供人核对


def test_a_late_copy_of_the_lease_does_not_reopen_a_finished_claim(tmp_path):
    home, store, thread, request = _claims(tmp_path, _PEOPLE[1])
    running = store.claims.acquire({**request, "task_id": "one"})
    leased = store.claims.load(thread)
    store.claims.finish({**request, "claim_id": running["claim_id"], "status": "finished"})
    _copy_back(home, store, thread, leased)
    assert store.claims.load(thread)["status"] == "finished"


def _finished_round(home):
    """一轮监控已经做完、结果冻结在待发队列里，还没送到用户。"""
    now = int(time.time())
    home.mkdir(parents=True)
    store = ConversationStore(home / "conversations")
    thread = store.threads.create().thread_id
    repo = SchedulerRepository(home / "scheduler", owner_provider="local", owner_kind="main", owner_id="local/main",
                               conversation_store=store)
    repo.create_job(SchedulerJobCreateRequest(
        name="监测", prompt="本轮监测", thread_id=thread, source_task_id="", misfire_grace_seconds=60, skill_refs=[],
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": now, "timezone": "UTC"},
        source_request_id="test", now=now - 100))
    service = SchedulerService(repo, conversation_store=store)
    service.enqueue_ready_runs(now=now)
    signal, = store.wakes.pending()
    claim = service.claim_wake(signal, lease_seconds=60, now=now).claim
    store.tasks.update_status({"task_id": claim.run_id, "status": "completed", "expected_status": "active"})
    wake = store.wakes.cache_delivery(signal.wake_signal_id, {
        "schema_version": "wake-owner-delivery.v2", "task_id": claim.run_id, "reason": signal.reason, "content": "监测结果"})
    service.finish(claim, status="done", response="监测结果", delivery_status="pending", now=now)
    repo.maintain_history_index()
    scheduler = SimpleNamespace(store=store, scheduler_service=service, claim_ttl_seconds=60)
    return store, repo, scheduler, wake, claim, now


def test_a_waiting_result_outlives_a_history_that_is_being_rewritten(tmp_path):
    store, repo, scheduler, wake, claim, now = _finished_round(tmp_path / _PEOPLE[0])
    whole = repo.history_path.read_bytes()
    repo.history_path.write_bytes(b"")
    with pytest.raises(Exception, match="") as waits:
        runtime._claim_scheduler_wake(scheduler, wake, now=now)
    assert "Pending" in type(waits.value).__name__
    assert len(store.wakes.pending()) == 1
    repo.history_path.write_bytes(whole)
    repo.maintain_history_index()
    assert repo.effect_run(claim.run_id, require_readable=True)["delivery_status"] == "pending"
    assert runtime._scheduled_delivery_pending(scheduler, wake)


def test_a_person_without_any_round_yet_is_not_held_up(tmp_path):
    repo = SchedulerRepository(tmp_path / "scheduler", owner_provider="local", owner_kind="main", owner_id="local/main")
    repo.history_path.parent.mkdir(parents=True, exist_ok=True)
    repo.history_path.write_bytes(b"")
    assert repo.effect_run("schedrun-1", require_readable=True) is None


def _reported(home, **fields):
    run = home / "runs" / "2026-12-31" / "one"
    run.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(**{"id": "sub1", "root_id": "root1", "task_workspace_dir": str(run), "task_dir": "", "attributes": {},
                              "child_ids": [], "allowed_write_roots": [], **fields})


def test_only_files_within_reach_of_the_subagent_are_registered(tmp_path):
    data = tmp_path / "data"
    home = data / _PEOPLE[1]
    secret, neighbour = data / "config" / "admin.json", data / "owners/providers/feishu/users/other/notes.md"
    elsewhere, granted = tmp_path / "srv" / "hosts.txt", tmp_path / "project" / "report.md"
    own = home / "workspace" / "own.md"
    for path in (secret, neighbour, elsewhere, granted, own):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("内容")
    task = _reported(home, allowed_write_roots=[str(granted.parent)])
    refused = [evidence._with_registry_ref(task, {"path": str(path)}) for path in (secret, neighbour, elsewhere)]
    assert all("registry_ref" not in item for item in refused)
    assert all("registry_ref" in evidence._with_registry_ref(task, {"path": str(path)}) for path in (granted, own))
    for path in (secret, neighbour):
        with pytest.raises(NoFollowPathError, match="不属于当前用户"):
            register_artifact(ArtifactRegistration(workspace_root=Path(task.task_workspace_dir), path=path, run_id="r1"))
    # 任务目录已经不在了，也不能把账本写到被点名的文件旁边。
    lost = _reported(home, task_workspace_dir=str(home / "gone"))
    assert "registry_ref" not in evidence._with_registry_ref(lost, {"path": str(secret)})
    assert [item.name for item in secret.parent.iterdir()] == ["admin.json"]


def test_an_alias_into_what_the_host_keeps_is_not_read(tmp_path):
    home = tmp_path / "data" / _PEOPLE[1]
    kept, plain = home / "data/private_interactions/oauth.json", home / "workspace/plain.md"
    for path in (kept, plain):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("内容")
    aliases = home / "workspace/alias.md", home / "workspace/folder"
    aliases[0].symlink_to(kept)
    aliases[1].symlink_to(kept.parent)
    for path in (aliases[0], aliases[1] / "oauth.json"):
        with pytest.raises(NoFollowPathError, match="由系统保管"):
            open_user_binary(path)
    (home / "workspace/honest.md").symlink_to(plain)
    for path in (home / "workspace/honest.md", kept):  # 本人文件的别名照读；宿主按原名读自己保管的照读
        with open_user_binary(path) as source:
            assert source.read().decode() == "内容"


def test_counting_findings_follows_no_link_and_never_waits(tmp_path):
    home = tmp_path / "data" / _PEOPLE[1]
    other = tmp_path / "data/owners/providers/feishu/users/other/list.txt"
    findings = home / "runs/2026-12-31/one/work/agents/sub/findings.jsonl"
    for path in (other, findings):
        path.parent.mkdir(parents=True)
        path.write_text("{}\n\n{}\n")
    payload = {"workspace_refs": {"agent_run_findings": str(findings)}}
    assert node_rendering._findings_recorded(payload) == 2
    findings.unlink()
    findings.symlink_to(other)
    assert node_rendering._findings_recorded(payload) == 0
    if not hasattr(os, "mkfifo"):
        return
    findings.unlink()
    os.mkfifo(findings)
    counted = []
    worker = threading.Thread(target=lambda: counted.append(node_rendering._findings_recorded(payload)), daemon=True)
    worker.start()
    worker.join(10)
    assert counted == [0]


def test_a_package_that_cannot_be_unpacked_names_the_reason():
    full = subprocess.CalledProcessError(2, ["tar"], stderr="tar: bundle/x: Cannot write: No space left on device\ntar: Exiting\n")
    assert older_package._said(full) == "CalledProcessError：tar: bundle/x: Cannot write: No space left on device"
    assert older_package._said(ValueError("没有安装内容")) == "ValueError：没有安装内容"
    assert older_package._said(EOFError()) == "EOFError"


def test_the_way_back_counts_every_loose_file_it_will_write(tmp_path):
    home = (tmp_path / "data" / _PEOPLE[1]).resolve()
    home.mkdir(mode=0o700, parents=True)
    store = ConversationStore(home / "conversations")
    threads = [store.threads.create().thread_id for _ in range(3)]
    for thread in threads:
        store.claims.acquire({"thread_id": thread, "reason": "scheduled_job_due", "lease_seconds": 60, "task_id": thread})
        display_archive.archive_display_rows(SimpleNamespace(conversation_store=store), thread_id=thread,
                                             rows=({"text": f"{n}巡检结果" * 200} for n in range(900)))
    kept_files.close_connections()
    before = set(home.rglob("*"))
    counted = SimpleNamespace(files=0, bytes=0)

    def add_file(size):
        counted.files += 1
        counted.bytes += size

    target = SimpleNamespace(owner_home=home, scope="owner")
    storage_handoff._count_loose(target, lambda _root: SimpleNamespace(add_file=add_file))
    assert set(home.rglob("*")) - before == set()  # 只数不写
    checks = []
    assert display_archive.export_display_days(home, lambda: checks.append(1)) == 3
    assert checks == [1]  # 停服核对一天的文件只做一次，不随页数增加
    kept_export.export_person(home)
    kept_files.close_connections()
    new = set(home.rglob("*")) - before
    files = [path for path in new if path.is_file()]
    assert len(files) > 12 and counted.files >= len(files)
    assert counted.bytes >= sum(path.stat().st_size for path in files)


def _filled(home, *names):
    for name in names:
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("内容")


def _trash(home, task, raw):
    return move_to_task_trash(TaskTrashMoveRequest(task_dir=task, source_path=home / raw, allowed_roots=[home]))


def test_the_host_deletes_nothing_the_subagent_could_not_delete_itself(tmp_path):
    home = tmp_path / "data" / _PEOPLE[1]
    task = home / "tasks/2026-12-31/one"
    kept = ("permissions.json", "data/private_interactions/card.json", "config/capability.yaml", "memory/SOUL_ADMIN_BASE.md",
            "workspace/runtime/state.json", "tasks/2026-12-31/one/data/pack_verification/ledger.json", "tasks/2026-12-30/two/a.md")
    own = ("workspace/notes.md", "workspace/project/a.md", "tasks/2026-12-31/one/draft.md", "tasks/2026-12-31/one/data/b.md",
           "tasks/2026-12-30/old/c.md")
    _filled(home, *kept, *own)
    above = ("workspace", "memory", "data", "tasks/2026-12-31/one/data", "tasks/2026-12-30", "tasks")
    for raw in (*kept[:-1], *above):
        result = _trash(home, task, raw)
        assert (result.moved, result.blockers) == (False, ["kept_by_host"]), raw
        assert "由系统保管" in result.reason
    assert all((home / name).is_file() for name in (*kept, *own))
    for raw in ("workspace/notes.md", "workspace/project", own[2], own[3], "tasks/2026-12-30/old"):
        assert _trash(home, task, raw).moved, raw
        assert not (home / raw).exists()


def test_deleting_an_alias_moves_the_alias_and_not_its_target(tmp_path):
    home = tmp_path / "data" / _PEOPLE[1]
    task = home / "tasks/2026-12-31/one"
    _filled(home, "data/private_interactions/card.json", "tasks/2026-12-31/one/draft.md")
    (task / "alias").symlink_to(home / "data/private_interactions/card.json")
    (task / "lost").symlink_to(home / "gone")
    grant = CapabilityGrant(id="g", request_id="r", grant_type="shell", grant_to_run_id="sub",
                            command_allowlist=["rm"], path_scope=[str(task)])
    for name in ("alias", "lost"):
        plan = plan_controlled_exec(ControlledExecRequest(command=f"rm {name}", workspace_root=task, grant=grant, cwd=task, task_dir=task))
        assert Path(plan.trash_hint["source_path"]) == task.resolve() / name
        result = move_to_task_trash(TaskTrashMoveRequest(task_dir=task, source_path=plan.trash_hint["source_path"]))
        assert result.moved and Path(result.destination).is_symlink() and not (task / name).is_symlink()
    assert (home / "data/private_interactions/card.json").read_text() == "内容"


def test_usage_records_say_nothing_about_other_peoples_files(tmp_path):
    data = tmp_path / "data"
    home, other = data / _PEOPLE[1], data / "owners/providers/feishu/users/other"
    _filled(home, "workspace/run.py")
    _filled(other, "workspace/run.py")
    (home / "workspace/link").symlink_to(other / "workspace")
    digest = file_hasher(home)
    known = hashlib.sha256("内容".encode()).hexdigest()
    assert digest(str(home / "workspace/run.py")) == known
    for path in (other / "workspace/run.py", home / "../other/workspace/run.py", home / "workspace/link/run.py"):
        assert digest(str(path)) == ""
    assert file_hasher(data / _PEOPLE[0])(str(other / "workspace/run.py")) == known
    # 大家的目录由运维挪走、原处留了链接：同一个文件的两种写法都认得出是谁的。
    moved = tmp_path / "moved"
    (data / "owners").rename(moved)
    (data / "owners").symlink_to(moved)
    for people in (data / "owners", moved):
        users = people / "providers/feishu/users"
        assert digest(str(users / "probe/workspace/run.py")) == known
        assert digest(str(users / "other/workspace/run.py")) == ""


def test_the_site_check_reads_no_page_behind_a_link(tmp_path):
    other = tmp_path / "data" / _PEOPLE[1] / "workspace/page.html"
    site = tmp_path / "project/site"
    _filled(site, "app.js")
    other.parent.mkdir(parents=True)
    other.write_text("{{ name }}")
    (site / "index.html").symlink_to(other)
    assert not web_project_integrity._is_server_side_template_project(site / "app.js", site)
    (site / "index.html").unlink()
    (site / "index.html").write_text("{{ name }}")
    assert web_project_integrity._is_server_side_template_project(site / "app.js", site)

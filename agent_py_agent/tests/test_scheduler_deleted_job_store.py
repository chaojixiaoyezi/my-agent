"""旧格式双端实账：单次编码紧凑发表，保全重装、重放和历史仍需的原始删除记录。"""
from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.script_store_support import (
    new_delivery_monitor_job,
    scheduler_installation_matches,
)
from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.scheduler import repository as scheduler
from agent_py_agent.agent.scheduler.monitor_state import monitor_create_precheck
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


@pytest.fixture(params=[OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "synthetic")])
def home(tmp_path, request):
    base = ensure_my_agent_home(tmp_path)
    return home_paths_with_owner(base, ensure_owner_home(base.root, request.param))


def _repo(home):
    return scheduler.SchedulerRepository(
        home.owner_scheduler_dir, owner_provider=home.owner_provider, owner_kind=home.owner_kind, owner_id=home.owner_id,
    )


def _request(key=""):
    return scheduler.SchedulerJobCreateRequest(
        name="合成监控", prompt="合成内容", thread_id="thread-synthetic",
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1000, "timezone": "UTC"},
        source_request_id=key, now=900,
    )


def _retire(repo, *, key="", now=1100):
    job = repo.create_job(_request(key))[0]
    return repo.delete_job(job["job_id"], expected_version=job["version"], now=now)


def _hot(repo):
    return json.loads(repo.store_path.read_bytes())["jobs"]


def _compact(payload):
    return (json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def test_pretty_ledger_rewrites_only_whitespace_and_intended_change(home):
    repo = _repo(home)
    seed = _retire(repo)
    replay = _retire(repo, key="retry:1")
    active = repo.create_job(_request("active:1"))[0]
    other = repo.create_job(_request("pause:1"))[0]
    payload = json.loads(repo.store_path.read_bytes())
    jobs = payload["jobs"]
    # 空请求号原生旧任务也可能以同 ID 回投；编号上界由删除记录持有。
    for number in range(5, 45):
        key = f"job_00000000000040008000{number:012x}"
        jobs[key] = {**jobs[seed["job_id"]], "job_id": key, "alias": f"job{number}"}
    pretty = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()
    repo.store_path.write_bytes(pretty)
    fresh = _repo(home)
    assert fresh.list_jobs()[1] == []
    assert repo.store_path.read_bytes() == pretty
    fresh.pause_job(other["job_id"], expected_version=1, now=1200)
    published = repo.store_path.read_bytes()
    assert len(published) < len(pretty) and published == _compact(json.loads(published))
    after = _hot(fresh)
    assert after[other["job_id"]]["status"] == "paused"
    assert {**after, other["job_id"]: jobs[other["job_id"]]} == jobs
    assert {job["job_id"] for job in fresh.list_jobs()[0]} == {active["job_id"], other["job_id"]}
    assert len(fresh.list_jobs(include_deleted=True)[0]) == len(jobs)
    assert monitor_create_precheck(fresh, source_request_id="retry:1", source_thread_id="thread-synthetic",
                                   creator=None, guard=None, now=10000) == (True, [])
    assert fresh.get_job(replay["job_id"], include_deleted=True) == replay
    original, deduped = fresh.create_job(_request("active:1"))
    assert deduped and original["job_id"] == active["job_id"]
    # 旧合同：空请求号不依据相同 create_fingerprint 拦截。
    new, deduped = fresh.create_job(_request())
    assert not deduped and new["alias"] == "job45" and new["create_fingerprint"] == seed["create_fingerprint"]


def test_prior_delivery_facts_and_reinstall_generation_survive_a_rewrite(home):
    repo = _repo(home)
    deleted = _retire(repo)
    key = deleted["job_id"]
    repo.create_job(_request("another"))
    facts = {key: {"before": deleted}}
    assert scheduler_installation_matches(home.owner_home_dir, facts, previous=True)
    descriptor = SimpleNamespace(id=key, owner_id=home.owner_id, enabled=False)
    meta = {"name": "新定义", "prompt": "新内容", "schedule": deleted["schedule"]}
    replacement = new_delivery_monitor_job(repo, descriptor, meta, repo._load_store_unlocked())
    assert replacement["status"] == "paused"
    assert replacement["alias"] == deleted["alias"]
    assert replacement["version"] == deleted["version"] + 1
    assert replacement["definition_generation"] == deleted["definition_generation"] + 1
    assert repo.get_job(key, include_deleted=True) == deleted


def test_one_encoding_per_commit_and_quota_matches_published_bytes(home, monkeypatch):
    repo = _repo(home)
    encodings, sizes = [], []
    dumps = json.dumps
    check = scheduler.OwnerQuotaAdmission.check
    assemble = scheduler._LedgerEncodingState._assemble_document

    def count(payload, *args, **kwargs):
        text = dumps(payload, *args, **kwargs)
        if isinstance(payload, dict) and payload.get("schema_version") == "scheduler_store.v1":
            encodings.append((text + "\n").encode())
        return text

    def count_assembly(state, store):
        text = assemble(state, store)
        encodings.append(text.encode())
        return text

    def check_sizes(self, changes, **kwargs):
        changes = list(changes)
        sizes.extend(row.final_size for row in changes if row.path == repo.store_path)
        return check(self, changes, **kwargs)

    # 新编码器逐行复用后只组装一次整账本；同时监听旧整本编码，不能双做。
    monkeypatch.setattr(scheduler._LedgerEncodingState, "_assemble_document", count_assembly)
    monkeypatch.setattr(json, "dumps", count)
    monkeypatch.setattr(scheduler.OwnerQuotaAdmission, "check", check_sizes)

    def verify_one_commit():
        emitted = repo.store_path.read_bytes()
        assert sizes == [len(emitted)]
        assert encodings == [emitted]
        assert emitted == (dumps(json.loads(emitted), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()
        encodings.clear()
        sizes.clear()

    job = repo.create_job(replace(_request(), prompt="合成\n内容\u2028一行"))[0]
    verify_one_commit()
    run = repo.reserve_due_runs(now=1000)[0]
    verify_one_commit()
    claim = repo.claim_run(run["run_id"], lease_seconds=30, now=1001)
    verify_one_commit()
    before = repo.store_path.read_bytes()
    assert repo.heartbeat_run(run["run_id"], claim["claim_id"], lease_seconds=60, now=1002)
    assert repo.store_path.read_bytes() == before and not encodings and not sizes
    # 有 target_outcome 的结果走预编码分支，普通收口走非预编码分支。
    repo.record_rule_result(run["run_id"], claim["claim_id"], {"n": 1}, target_outcome={})
    verify_one_commit()
    repo.finish_run(run["run_id"], claim["claim_id"], scheduler.SchedulerRunFinish(status="done", now=1003))
    verify_one_commit()
    assert repo.get_job(job["job_id"])["last_run_status"] == "done"
    assert repo.get_active_run(run["run_id"]) is None


def test_failed_publication_leaves_history_and_tombstones_recoverable(home, monkeypatch):
    repo = _repo(home)
    job = repo.create_job(_request())[0]
    run = repo.reserve_due_runs(now=1000)[0]
    claim = repo.claim_run(run["run_id"], lease_seconds=60, now=1001)
    repo.mark_run_running(run["run_id"], claim["claim_id"], now=1002)
    repo.finish_run(run["run_id"], claim["claim_id"], scheduler.SchedulerRunFinish(status="done", now=1003))
    deleted = repo.delete_job(job["job_id"], expected_version=None, now=1200)
    history = repo.history(job_id=job["job_id"])
    assert len(history[0]) == 1 and not history[1]
    before = repo.store_path.read_bytes()
    replace_file = json_io._replace_with_retry

    def interrupt(tmp, path):
        if path == repo.store_path:
            assert json.loads(tmp.read_bytes())["jobs"][job["job_id"]] == json.loads(before)["jobs"][job["job_id"]]
            raise OSError("synthetic interrupted publication")
        return replace_file(tmp, path)

    with monkeypatch.context() as patch:
        patch.setattr(json_io, "_replace_with_retry", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            repo.create_job(_request("next"))
    assert repo.store_path.read_bytes() == before
    fresh = _repo(home)
    assert fresh.create_job(_request("next"))[1] is False
    assert fresh.create_job(_request("next"))[1] is True
    assert fresh.history(job_id=job["job_id"]) == history
    assert fresh.effect_run(run["run_id"])["status"] == "done"
    assert fresh.delete_job(job["job_id"], expected_version=deleted["version"]) == deleted
    with pytest.raises(scheduler.SchedulerConflictError):
        fresh.delete_job(job["job_id"], expected_version=deleted["version"] + 1)
    with pytest.raises(scheduler.SchedulerNotFoundError):
        fresh.get_job(job["job_id"])
    assert len(fresh.list_jobs()[0]) == 1 and len(_hot(fresh)) == 2

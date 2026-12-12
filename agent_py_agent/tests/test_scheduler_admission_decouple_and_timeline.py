# LLM: R2/R3 验收：调度账本写锁（quota→资产根→store.json）与历史索引重建不得拖住用户请求的认领/准入；
#   GATEWAY_REQUEST_TIMELINE 追加 context_build_ms / admission_wait_reason / db_write_ms 且旧键不变。
#   飞书群 owner 与本机 TUI local/main 两种布局同场覆盖；历史账本按生产规模（约 14.6k 行 / 40 MB，与线上
#   local/main 同量级）生成，设置 MY_AGENT_R3_REAL_SCHEDULER_FIXTURES 时改用隔离目录里已改写路径的真实克隆。
# 模块用途: 验证调度争用下请求认领/准入有界、历史投影不在账本写锁内、时间线新字段准确。
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets import asset_root_lock
from agent_py_agent.agent.backends import get_backend
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import request_timeline, request_worker
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_owner_binding import bind_request_owner
from agent_py_agent.agent.scheduler import history_index as history_index_module
from agent_py_agent.agent.scheduler import repository as repository_module
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerStoreBusyError,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaEnforcer
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

GROUP_CHAT = "oc_r3_decouple_group"
# 线上 local/main 调度历史约 14.6k 行 / 40 MB；生成数据按同量级。
HISTORY_ROWS = 14_600
HISTORY_ROW_PAD = 2_500
# 争用方每次持锁秒数：远大于验收上限（认领 3 s），基线实现会被整段拖住。
LOCK_HOLD_SECONDS = 8.0
ACCEPTED_TO_CLAIMED_MAX_S = 3.0
ADMISSION_MAX_S = 3.0
# 冷 owner 构造上限：别名迁移有界取锁 + 来源迁移冷读的资产根读闸（既有有界等待，契约不变）+ 构造本身；与持锁时长无关。
COLD_OWNER_BUILD_MAX_S = (repository_module._ALIAS_MIGRATION_LOCK_WAIT_SECONDS
                          + repository_module._ASSET_LOCK_WAIT_SECONDS + 1.5)
BODY_END_TO_TERMINAL_MAX_S = 2.0
REAL_FIXTURES_ENV = "MY_AGENT_R3_REAL_SCHEDULER_FIXTURES"


@pytest.fixture(autouse=True)
def _clean_timelines():
    request_timeline._TIMELINES.clear()
    yield
    request_timeline._TIMELINES.clear()


def _layouts():
    return [
        pytest.param(OwnerIdentity.local_main(), "local-main", id="tui_local_main"),
        pytest.param(OwnerIdentity.provider_group("feishu", GROUP_CHAT), "feishu-group", id="feishu_group"),
    ]


def _repository(owner_home, owner: OwnerIdentity, home_root: Path) -> SchedulerRepository:
    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex

    return SchedulerRepository(
        owner_home.home_dir / "data" / "scheduler",
        owner_provider=owner.provider,
        owner_kind=owner.owner_kind,
        owner_id=owner_home.owner_id,
        default_timezone="Asia/Shanghai",
        quota_enforcer=OwnerQuotaEnforcer(owner_home.home_dir, max_bytes=0),
        due_index=SchedulerDueIndex(home_root / "global_index" / "scheduler_due.sqlite3"),
    )


def _real_rows(label: str):
    root = os.environ.get(REAL_FIXTURES_ENV, "")
    path = Path(root) / label / "history.jsonl" if root else None
    if path is None or not path.is_file():
        return None
    assert "/.my-agent" not in str(path.resolve()), "真实数据只能读隔离克隆"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# LLM: 行形状取自线上调度历史（scheduler_run.v1 全字段），只放大正文；job_id 指向本 owner 账本里的真实监控。
# 函数用途: 生成生产规模的调度历史 JSONL（或改写真实克隆的 owner），返回写入字节数。
def _seed_history(repo: SchedulerRepository, owner: dict, job_ids: list[str], label: str) -> int:
    rows = _real_rows(label)
    pad = "调度历史正文" * (HISTORY_ROW_PAD // 18)
    base = 1_789_848_841.0
    lines = []
    if rows is None:
        for index in range(HISTORY_ROWS):
            started = base + index * 60.0
            lines.append(json.dumps({
                "claim_expires_at": 0.0, "claim_id": "", "claimed_at": started + 1.0, "created_at": started,
                "delivery_reason": "non_subagent_completion", "delivery_status": "not_applicable",
                "dispatch_after": started, "ended_at": started + 70.0, "error_code": "", "error_message": "",
                "job_id": job_ids[index % len(job_ids)], "job_version": 1, "name": f"record-seq-{index}",
                "owner": owner, "prompt": f"在工作区 progress.csv 末尾追加一行 seq-{index}",
                "response": f"seq-{index} 已写入完成。{pad}", "run_id": f"srun_r3_{index:08d}",
                "runner_pid": 82098, "runner_start_time": None, "scheduled_for": started,
                "schema_version": "scheduler_run.v1", "skill_refs": [], "source_task_id": f"gwreq-r3-{index}",
                "started_at": started + 0.5, "status": "done" if index % 8 else "skipped",
                "thread_id": "thread-r3", "trigger": "due", "updated_at": started + 70.0,
                "wake_signal_id": f"wake-r3-{index}",
            }, ensure_ascii=False, sort_keys=True) + "\n")
    else:
        for row in rows:
            lines.append(json.dumps({**row, "owner": owner}, ensure_ascii=False, sort_keys=True) + "\n")
    data = "".join(lines).encode("utf-8")
    descriptor = os.open(repo.history_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    return len(data)


def _create_jobs(repo: SchedulerRepository, count: int) -> list[str]:
    # 创建人形状与线上账本一致：local/main 为 {"local": True}，飞书群为布置人的通道身份。
    local = repo.owner["provider"] == "local"
    creator = {"local": True} if local else {"channel": "feishu", "actor_id": "ou_r3_member"}
    ids = []
    for index in range(count):
        job, _deduped = repo.create_job(SchedulerJobCreateRequest(
            name=f"r3-monitor-{index}", prompt=f"巡检任务 {index}", thread_id="thread-r3", source_task_id="task-r3",
            schedule={"kind": "every", "every_seconds": 600, "anchor_at": 1_000, "timezone": "UTC"},
            misfire_grace_seconds=None, skill_refs=[], source_request_id=f"request:r3-{index}", now=900,
            creator=creator,
        ))
        ids.append(str(job["job_id"]))
    return ids


def _strip_alias(repo: SchedulerRepository, job_id: str) -> None:
    store = json.loads(repo.store_path.read_text(encoding="utf-8"))
    job = store["jobs"][job_id]
    job.pop("alias", None)
    job.pop("alias_migration", None)
    repo.store_path.write_text(json.dumps(store, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


# LLM: 争用方与线上一致：同一 owner 的资产根写锁 + store.json 叶锁整段持有数秒，另一线程不断换代 history.jsonl
#   逼出整份 v2 索引重建（40 MB 回填）。只作用于 pytest 临时 home。
# 类用途: 后台制造调度写锁争用与历史索引重建。
class _SchedulerContention:
    def __init__(self, repos: list[SchedulerRepository]):
        self.repos = repos
        self.stop = threading.Event()
        self.held = threading.Event()
        self.rebuild_rows = 0
        self.threads = [threading.Thread(target=self._hold, daemon=True),
                        threading.Thread(target=self._rebuild, daemon=True)]

    def __enter__(self):
        for thread in self.threads:
            thread.start()
        assert self.held.wait(10.0)
        return self

    def __exit__(self, *exc):
        self.stop.set()
        for thread in self.threads:
            thread.join(30.0)

    def _hold(self):
        from contextlib import ExitStack

        while not self.stop.is_set():
            with ExitStack() as locks:
                for repo in self.repos:
                    locks.enter_context(asset_root_lock(repo.root.parent.parent))
                    locks.enter_context(locked_json_path(repo.store_path))
                self.held.set()
                self.stop.wait(LOCK_HOLD_SECONDS)
            time.sleep(0.05)

    def _rebuild(self):
        while not self.stop.is_set():
            for repo in self.repos:
                data = repo.history_path.read_bytes()
                replacement = repo.history_path.with_name("history.jsonl.r3-replace")
                descriptor = os.open(replacement, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(data)
                os.replace(replacement, repo.history_path)  # 新 inode：索引整份重建
                deadline = time.monotonic() + 6.0
                while not self.stop.is_set() and time.monotonic() < deadline:
                    result = repo._advance_history_index_slice()
                    self.rebuild_rows += int(result.get("rows") or 0)
                    if result.get("complete"):
                        break


def _config(home: Path) -> AgentConfig:
    return AgentConfig(model_backend="echo", my_agent_home=str(home), enable_plugins=False, enable_tools=False,
                       gateway_per_user_owner_scoping=True, orphan_supervision_interval_seconds=0)


def _base_agent(home: Path) -> SimpleAgent:
    agent = SimpleAgent(_config(home), resolve_owner_home(home, OwnerIdentity.local_main()).home_dir)
    agent.backend = get_backend("echo", agent.config)
    return agent


def _feishu_group_payload(actor="ou_r3_member"):
    return {"metadata": {"channel": "feishu", "user_id": actor, "channel_chat_type": "group",
                         "channel_chat_id": GROUP_CHAT},
            "conversation": {"channel": "feishu", "channel_user_id": actor,
                             "channel_conversation_id": GROUP_CHAT, "canonical_user_id": actor}}


# 函数用途: 让 owner agent 照真实路径构造（含调度别名迁移），只把模型换成本地 echo 以便请求完整跑完。
def _echo_owner_agents(monkeypatch):
    original = request_worker._resolve_request_agent_for_owner

    def resolve(agent, owner, lease_stack=None):
        resolved = original(agent, owner, lease_stack)
        resolved.backend = get_backend("echo", resolved.config)
        return resolved

    monkeypatch.setattr(request_worker, "_resolve_request_agent_for_owner", resolve)


def _seed_owner(home: Path, owner: OwnerIdentity, label: str, *, legacy_alias: bool):
    owner_home = resolve_owner_home(home, owner)
    repo = _repository(owner_home, owner, home)
    job_ids = _create_jobs(repo, 12)
    size = _seed_history(repo, dict(repo.owner), job_ids, label)
    assert size >= 30 * 1024 * 1024 or _real_rows(label) is not None
    if legacy_alias:
        _strip_alias(repo, job_ids[0])
    return repo, job_ids


def _timeline_records(caplog) -> dict[str, dict]:
    records = {}
    for item in caplog.records:
        message = item.getMessage()
        if message.startswith("GATEWAY_REQUEST_TIMELINE request_id="):
            head, _, body = message.partition(" {")
            records[head.split("=", 1)[1]] = json.loads("{" + body)
    return records


# R2：owner agent 构造（用户请求 claimed→admitted 路径）在调度写锁被整段占用、40 MB 历史重建进行中时仍有界完成；
#   有旧监控待迁移时有界放弃并记延后，锁释放后由调度拍 asset 阶段收敛。
@pytest.mark.parametrize(("owner", "label"), _layouts())
def test_owner_agent_build_not_blocked_by_scheduler_store_lock_and_rebuild(tmp_path, monkeypatch, caplog, owner,
                                                                           label):
    home = tmp_path / "home"
    birth = _base_agent(home)
    if owner != OwnerIdentity.local_main():
        request_worker._resolve_request_agent(birth, bind_request_owner(birth, _feishu_group_payload()))
    repo, job_ids = _seed_owner(home, owner, label, legacy_alias=True)
    alias_spent = []
    original_migrate = SchedulerRepository.migrate_monitor_aliases

    def timed_migrate(self):
        begun = time.monotonic()
        try:
            return original_migrate(self)
        finally:
            alias_spent.append(time.monotonic() - begun)

    fresh_base = None if owner == OwnerIdentity.local_main() else _base_agent(home)
    monkeypatch.setattr(SchedulerRepository, "migrate_monitor_aliases", timed_migrate)
    with _SchedulerContention([repo]) as contention, caplog.at_level(logging.WARNING):
        started = time.monotonic()
        if fresh_base is None:
            built = SimpleAgent(_config(home), resolve_owner_home(home, owner).home_dir)
        else:
            built = request_worker._resolve_request_agent(fresh_base, bind_request_owner(fresh_base, _feishu_group_payload()))
        elapsed = time.monotonic() - started
        still_held = not _store_lock_free(repo)
    assert built.home_paths.owner_id == repo.owner["id"]
    assert still_held, "争用方必须在构造全程持有账本锁"
    # 基线：别名迁移无界等写锁，构造被整段持锁拖住（≈LOCK_HOLD_SECONDS）；修复后与持锁时长无关。
    assert elapsed < COLD_OWNER_BUILD_MAX_S < LOCK_HOLD_SECONDS, f"owner agent 构造被调度写锁拖住 {elapsed:.2f}s"
    assert alias_spent and max(alias_spent) < repository_module._ALIAS_MIGRATION_LOCK_WAIT_SECONDS + 0.5, alias_spent
    assert "SCHEDULER_STARTUP_MIGRATION_DEFERRED phase=aliases" in caplog.text
    assert contention.rebuild_rows > 0
    built_repo = built.scheduler_repository
    assert built_repo._monitor_aliases_deferred is True
    built_repo.converge_deferred_monitor_aliases()
    store = json.loads(repo.store_path.read_text(encoding="utf-8"))
    assert store["jobs"][job_ids[0]].get("alias"), "锁释放后调度拍收敛旧监控别名"
    assert built_repo._monitor_aliases_deferred is False


def _store_lock_free(repo) -> bool:
    try:
        with locked_json_path(repo.store_path, blocking=False):
            return True
    except BlockingIOError:
        return False


# R2：没有待迁移旧监控时别名迁移只做无锁预检，不取 quota/资产根/账本任何锁。
@pytest.mark.parametrize(("owner", "label"), _layouts())
def test_alias_precheck_takes_no_scheduler_lock(tmp_path, owner, label):
    home = tmp_path / "home"
    owner_home = resolve_owner_home(home, owner)
    repo = _repository(owner_home, owner, home)
    _create_jobs(repo, 3)
    with locked_json_path(repo.store_path), asset_root_lock(repo.root.parent.parent):
        started = time.monotonic()
        result = [None]
        worker = threading.Thread(target=lambda: result.__setitem__(0, repo.migrate_monitor_aliases()))
        worker.start()
        worker.join(5.0)
        assert not worker.is_alive()
    assert time.monotonic() - started < 0.5


# R2：账本写锁内只追加规范 JSONL，派生 SQLite 投影在 quota/资产根/账本锁全部释放后补写，事务返回时索引已追平。
@pytest.mark.parametrize(("owner", "label"), _layouts())
def test_history_projection_written_after_store_lock_release(tmp_path, monkeypatch, owner, label):
    home = tmp_path / "home"
    owner_home = resolve_owner_home(home, owner)
    repo = _repository(owner_home, owner, home)
    job_ids = _create_jobs(repo, 4)
    _seed_history(repo, dict(repo.owner), job_ids, label)
    for _ in range(4000):
        if repo._advance_history_index_slice().get("complete"):
            break
    observed = []
    original = history_index_module.SchedulerHistoryIndex._project_appended

    def project(index, records, sealed, deadline):
        observed.append(_store_lock_free(repo))
        return original(index, records, sealed, deadline)

    monkeypatch.setattr(history_index_module.SchedulerHistoryIndex, "_project_appended", project)
    # 到期很久的监控按 misfire=skip 结算为 skipped，经账本写事务追加历史。
    repo.reserve_due_runs(now=1_000_000)
    assert observed and all(observed), "历史投影不得在账本写锁内写 SQLite"
    found, complete = repo._history_index.membership(frozenset(_history_run_ids(repo)[-len(observed):]))
    assert complete and found, "事务返回时派生索引已追平"


def _history_run_ids(repo) -> list[str]:
    with repo.history_path.open("rb") as handle:
        handle.seek(max(0, repo.history_path.stat().st_size - 65536))
        tail = handle.read().splitlines()[1:]
    return [json.loads(line)["run_id"] for line in tail if line.strip()]


# R3：上下文构建分项按 IC-R3-TIMELINE-STEPS 读取；缺省时优雅回退。
def test_context_build_ms_reads_ic_r3_steps_and_falls_back():
    request_timeline.stamp("gwreq-ctx", "admitted", 100.0, attempt_id="a1")
    context = SimpleNamespace(
        context_prep_steps_ms={"compact_load": 12.5, "compact_read_file": 3.0, "compact_parse": 4.25,
                               "compact_index_query": 1.0, "history_source": 7.0, "artifacts": 2.0,
                               "workspace_task": 0.5},
        compact_cache_hit=True,
    )
    request_timeline.note_context_build("gwreq-ctx", context, 31.75, attempt_id="a1")
    record = request_timeline.complete("gwreq-ctx", at=101.0)
    assert record["context_build_ms"] == {
        "total_ms": 31.75, "compact_total_ms": 12.5, "compact_read_file_ms": 3.0, "compact_parse_ms": 4.25,
        "compact_index_query_ms": 1.0, "compact_cache_hit": True, "history_ms": 7.0, "artifacts_ms": 2.0,
        "workspace_task_ms": 0.5,
    }
    # R3-2 合入前：没有 context_prep_steps_ms / compact_cache_hit，只有旧 prep_steps_ms。
    request_timeline.stamp("gwreq-legacy", "admitted", 100.0)
    request_timeline.note_context_build("gwreq-legacy", SimpleNamespace(prep_steps_ms={"history_source": 9.0}), 20.0)
    legacy = request_timeline.complete("gwreq-legacy", at=101.0)["context_build_ms"]
    assert legacy["total_ms"] == 20.0 and legacy["history_ms"] == 9.0
    assert legacy["compact_read_file_ms"] is None and legacy["compact_cache_hit"] is False
    request_timeline.stamp("gwreq-bare", "admitted", 100.0)
    request_timeline.note_context_build("gwreq-bare", object(), None)
    bare = request_timeline.complete("gwreq-bare", at=101.0)["context_build_ms"]
    assert bare["total_ms"] is None and bare["compact_cache_hit"] is False
    assert all(bare[key] is None for key in bare if key.endswith("_ms"))
    request_timeline.stamp("gwreq-none", "admitted", 100.0)
    assert request_timeline.complete("gwreq-none", at=101.0)["context_build_ms"] is None


def _gateway(tmp_path):
    agent = SimpleAgent(AgentConfig(model_backend="echo", gateway_per_user_owner_scoping=False), tmp_path)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    return agent, paths


# R3：admission_wait_reason 只来自准入层/车道/记录锁的真实落盘或实测事实，四个取值逐一覆盖；db_write_ms 非负。
@pytest.mark.parametrize(("fact", "expected"), [
    (None, "none"),
    ("conversation_busy", "session_busy"),
    ("target_turn_unavailable", "lock_contention"),
    ("global_inflight", "lane_queue"),
    ("deferred:CONVERSATION_LANE_DEFERRED:conversation_pinned", "session_busy"),
    ("deferred:GATEWAY_HISTORY_INDEX_PENDING", "lock_contention"),
    ("lock_wait", "lock_contention"),
])
def test_admission_wait_reason_from_real_admission_state(tmp_path, fact, expected):
    agent, paths = _gateway(tmp_path)
    request_id = f"gwreq-reason-{abs(hash(str(fact))) % 10_000}"
    path = paths.inbox / f"{request_id}.json"
    payload = {"id": request_id, "kind": "ask", "status": "pending", "goal": "g", "created_at": time.time() - 1.0}
    if isinstance(fact, str) and fact.startswith("deferred:"):
        payload["deferred_reason"] = fact.split(":", 1)[1]
    write_json_file_atomic(path, payload)
    if fact in ("conversation_busy", "target_turn_unavailable", "global_inflight"):
        request_worker._record_admission_wait(request_worker._PendingGatewayRequest(path, payload), reason=fact)
    claim = claim_request(paths, path)
    assert claim is not None
    if fact == "lock_wait":
        request_timeline.add_db_write(request_id, 80.0, kind="stage_record", attempt_id=claim.execution_attempt_id,
                                      lock_wait_ms=75.0)
    record = request_timeline.complete(request_id)
    assert record["admission_wait_reason"] == expected
    assert record["admission_wait_reason"] in ("none", "session_busy", "lock_contention", "lane_queue")
    assert record["db_write_ms"] >= 0.0 and record["db_write_breakdown_ms"]["claim"] >= 0.0
    for key in ("accepted", "claimed", "admitted", "first_model_call", "body_end", "terminal_visible",
                "accepted_to_claimed_s", "request_age_at_claim_s", "attempt_ready_to_claimed_s", "lease_epoch"):
        assert key in record
    del agent


# R3：旧代次的准入等待不算进新代（回队后 attempt_ready_at 更新）。
def test_stale_admission_wait_from_previous_attempt_is_not_counted():
    request_timeline.stamp_claim("gwreq-stale", {
        "created_at": 10.0, "lease_started_at": 30.0, "attempt_ready_at": 25.0, "execution_attempt_id": "a2",
        "lease_epoch": 2, "admission_wait_reason": "conversation_busy", "admission_wait_at": 20.0,
        "admission_wait_count": 3,
    })
    record = request_timeline.complete("gwreq-stale", at=40.0)
    assert record["admission_wait_reason"] == "none"


# R2+R3 端到端：真实认领 + 真实 owner 解析/构造 + 真实执行（echo 模型）+ 真实终态提交，飞书群与 TUI local/main
#   在调度写锁整段占用、40 MB 历史重建并发时：accepted→claimed < 3 s、claimed→admitted < 3 s、body_end→terminal < 2 s；
#   时间线带 context_build_ms、admission_wait_reason、db_write_ms（含终态提交）。
@pytest.mark.parametrize(("owner", "label"), _layouts())
def test_gateway_request_claim_and_admission_bounded_under_scheduler_contention(tmp_path, monkeypatch, caplog,
                                                                                 owner, label):
    home = tmp_path / "home"
    birth = _base_agent(home)
    feishu = owner != OwnerIdentity.local_main()
    if feishu:
        request_worker._resolve_request_agent(birth, bind_request_owner(birth, _feishu_group_payload()))
    repo, _job_ids = _seed_owner(home, owner, label, legacy_alias=True)
    base = _base_agent(home)
    _echo_owner_agents(monkeypatch)
    paths = gateway_paths(base)
    ensure_gateway_folders(paths)
    request_ids = []
    with _SchedulerContention([repo]), caplog.at_level(logging.INFO):
        for index in range(3):
            request_id = f"gwreq-r3-{label}-{index}"
            payload = _feishu_group_payload() if feishu else {}
            row = bind_request_owner(base, payload)
            row.update(id=request_id, kind="ask", status="pending", goal=f"合成问候 {index}", created_at=time.time())
            write_json_file_atomic(paths.inbox / f"{request_id}.json", row)
            assert request_worker._process_gateway_request_path(base, paths, paths.inbox / f"{request_id}.json",
                                                                "r3-worker")
            request_ids.append(request_id)
        held = not _store_lock_free(repo)
    assert held
    records = _timeline_records(caplog)
    for request_id in request_ids:
        record = records[request_id]
        assert (paths.done / f"{request_id}.json").exists(), record
        assert record["accepted_to_claimed_s"] < ACCEPTED_TO_CLAIMED_MAX_S, record
        # 首条飞书群请求同时出生该 owner（冷构造，上限见 COLD_OWNER_BUILD_MAX_S）；其余请求复用已建 agent。
        cold = feishu and request_id == request_ids[0]
        assert record["claimed_to_admitted_s"] < (COLD_OWNER_BUILD_MAX_S if cold else ADMISSION_MAX_S), record
        assert record["body_end_to_terminal_visible_s"] < BODY_END_TO_TERMINAL_MAX_S, record
        assert isinstance(record["context_build_ms"], dict) and record["context_build_ms"]["total_ms"] >= 0.0
        assert record["admission_wait_reason"] == "none"
        assert record["db_write_ms"] >= 0.0
        assert {"claim", "stage_record", "audit", "terminal"} <= set(record["db_write_breakdown_ms"]), record
    if feishu:
        assert "SCHEDULER_STARTUP_MIGRATION_DEFERRED phase=aliases" in caplog.text

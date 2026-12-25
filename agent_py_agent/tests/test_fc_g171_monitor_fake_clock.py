"""假时钟端到端：后台规划器在安静、连聊、改计划、跨进程、锁库、多静默用户下均不漏跑定时监控。

覆盖 Part A 全部 7 个场景，每条同时验证本地用户（local/main）与飞书用户（feishu/user）。
"""
from __future__ import annotations

import sqlite3
import threading
import time as _real_time
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_wake_discovery
from agent_py_agent.agent.conversation import runtime as conv_runtime
from agent_py_agent.agent.conversation import store_wakes
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.owner_scoped_pool import OwnerScopedAgentPool
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.scheduler import dispatch as scheduler_dispatch
from agent_py_agent.agent.scheduler import due_index as scheduler_due_index
from agent_py_agent.agent.scheduler import repository as scheduler_repo
from agent_py_agent.agent.scheduler import service as scheduler_service
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.cli.models import GatewayRunContext

OWNERS = ("local", "feishu")
_BASE_WALL = 1_800_000_000.0
_BASE_MONO = 10_000.0
_MAX_LATENESS_SECONDS = 1.0


class _FakeClock:
    def __init__(self, wall: float = _BASE_WALL, mono: float | None = None) -> None:
        self.wall = float(wall)
        # 高于真实进程 monotonic，避免未打桩模块的 deadline 比较误判超时
        self.mono = float(_real_time.monotonic() + 100_000.0 if mono is None else mono)

    def time(self) -> float:
        return self.wall

    def monotonic(self) -> float:
        return self.mono

    def advance(self, seconds: float) -> None:
        assert seconds >= 0
        self.wall += seconds
        self.mono += seconds


class _FakeTimeProxy:
    """只替换目标模块的 time.time / time.monotonic，不影响 pytest 自身计时。"""

    def __init__(self, clock: _FakeClock) -> None:
        self._clock = clock

    def time(self) -> float:
        return self._clock.time()

    def monotonic(self) -> float:
        return self._clock.monotonic()

    def __getattr__(self, name: str):
        return getattr(_real_time, name)


class _ImmediateExecutor:
    """同步完成提交的任务，避免后台线程池与假时钟竞态。"""

    def submit(self, fn, *args, **kwargs) -> Future:
        fut: Future = Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001
            fut.set_exception(exc)
        return fut

    def shutdown(self, wait: bool = False, cancel_futures: bool = False) -> None:
        return None


def _install_fake_clock(monkeypatch: pytest.MonkeyPatch, clock: _FakeClock) -> None:
    proxy = _FakeTimeProxy(clock)
    for mod in (
        loops,
        conv_runtime,
        store_wakes,
        scheduler_dispatch,
        scheduler_due_index,
        scheduler_repo,
        scheduler_service,
        owner_wake_discovery,
    ):
        if hasattr(mod, "time"):
            monkeypatch.setattr(mod, "time", proxy)


class _Harness:
    """封装真实 _BackgroundMainSupervisor + _GatewaySchedulerDueController + 假时钟驱动。"""

    def __init__(self, tmp_path: Path, owner_kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path / "home"
        self.owner_kind = owner_kind
        self.clock = _FakeClock()
        _install_fake_clock(monkeypatch, self.clock)

        self.base_agent = SimpleAgent(
            AgentConfig(
                model_backend="echo",
                my_agent_home=str(self.root),
                my_agent_owner_provider="local",
                my_agent_owner_kind="main",
                my_agent_owner_id="main",
                enable_plugins=False,
                home_context_enabled=False,
                memory_curator_enabled=False,
                background_idle_owner_max_backoff_seconds=16,
                background_owner_wake_rescan_seconds=60,
                owner_agent_pool_max_agents=64,
            ),
            tmp_path,
        )
        gw_paths = gateway_paths_from_root(self.root / "gateway")
        self.context = GatewayRunContext(
            agent=self.base_agent,
            paths=gw_paths,
            config_path=tmp_path / "agent_config.yaml",
        )
        self.supervisor = loops._BackgroundMainSupervisor(self.context)
        self.due_controller = loops._GatewaySchedulerDueController(self.context)
        # 避免 curator / 历史修复 / 后台池线程干扰假时钟确定性
        self.supervisor._curator_async_enabled = False
        self.supervisor._next_curator_run_at = self.clock.mono + 10**9
        self.supervisor._executor = _ImmediateExecutor()
        self.supervisor._wake_event = loops.threading.Event()
        # 绑定 _OwnerWakeHints 以便真实通知路径生效，但不启动后台投影线程
        self.supervisor._wake_hints = None
        # 禁用真实 owner 退休以免安静 2 小时把驻留实例逐出后需要异步预热线程
        self.supervisor._next_owner_retire_at = self.clock.mono + 10**9
        # 拦截 _submit_scheduler_lane，让 prepare_tick 直接在当前帧同步推进调度入队
        self.supervisor._submit_scheduler_lane = lambda scheduler, now: False
        self.supervisor._base_scheduler._gateway_submit_scheduler_lane = self.supervisor._submit_scheduler_lane
        # 拦截 _safe_thread_tick，记录进入唤醒队列并按假时钟完成该轮监控
        self.recorded_rounds: dict[str, list[dict[str, float | str]]] = {}
        self._seen_run_ids: set[str] = set()
        self.supervisor._safe_thread_tick = self._handle_thread_tick

        # 构造目标 owner
        self.owner_pool = self.supervisor._ensure_owner_pool()
        assert self.owner_pool is not None
        if owner_kind == "local":
            self.owner = OwnerIdentity.local_main()
            self.owner_key = loops._BASE_SCHEDULER_KEY
            self.target_agent = self.base_agent
        else:
            self.owner = OwnerIdentity.provider_user("feishu", "ou_g171_target")
            self.owner_key = (self.owner.provider, self.owner.owner_kind, self.owner.owner_id)
            self.target_agent = self.owner_pool.get(self.owner)
            assert self.target_agent is not None
            self.supervisor._registry.record(self.owner)
            self.supervisor._sync_owner_schedulers()

        self.target_thread = self.target_agent.conversation_store.threads.get_or_create(
            {
                "channel": "feishu" if owner_kind == "feishu" else "tui",
                "channel_conversation_id": f"oc_{owner_kind}_monitor",
                "channel_user_id": self.owner.owner_id,
                "canonical_user_id": self.owner.owner_id,
                "owner_id": self.target_agent.home_paths.owner_id,
                "owner_home": str(self.target_agent.home_paths.owner_home_dir),
            }
        )
        self.target_repo_db = RuntimeRepository(runtime_db_path(self.target_agent.home_paths.owner_home_dir))

    def _scheduler_for_owner_key(self, owner_key: object):
        if owner_key == loops._BASE_SCHEDULER_KEY:
            return self.supervisor._base_scheduler
        return self.supervisor._owner_schedulers.get(owner_key) or self.supervisor._owner_schedulers.get(
            id(self.target_agent)
        )

    def _handle_thread_tick(self, scheduler, label: str, thread_id: str) -> list[object]:
        """当监控唤醒进入队列并被规划器挑中时，记录进入时刻并完成该轮，推动下一轮排程。"""
        now = self.clock.time()
        agent = scheduler.runtime.agent
        store = scheduler.store
        repo = agent.scheduler_repository
        service = agent.scheduler_service
        pending = [s for s in store.wakes.pending() if str(s.thread_id) == str(thread_id)]
        for signal in pending:
            meta = signal.metadata if isinstance(getattr(signal, "metadata", None), dict) else {}
            run_id = str(meta.get("scheduler_run_id") or signal.root_task_id or "").strip()
            if not run_id:
                store.wakes.mark_handled(signal.wake_signal_id, now=now)
                continue
            run = repo.get_active_run(run_id)
            if run is None:
                store.wakes.mark_handled(signal.wake_signal_id, now=now)
                continue
            assert run_id not in self._seen_run_ids, f"duplicate run dispatched: {run_id}"
            claimed = service.claim_wake(signal, now=now)
            if claimed.claim is None:
                # 和产品一样：这一轮的绑定还没补上，唤醒原样留着，下一次规划再领。
                assert claimed.status == "busy", f"failed to claim wake for {run_id}: {claimed}"
                continue
            self._seen_run_ids.add(run_id)
            job_id = str(run["job_id"])
            scheduled_for = float(run.get("scheduled_for") or now)
            self.recorded_rounds.setdefault(job_id, []).append(
                {
                    "run_id": run_id,
                    "trigger": str(run.get("trigger") or ""),
                    "scheduled_for": scheduled_for,
                    "enqueued_at": now,
                    "lateness": max(0.0, now - scheduled_for),
                }
            )
            repo.mark_run_running(run_id, claimed.claim.claim_id, now=now)
            repo.finish_run(
                run_id,
                claimed.claim.claim_id,
                SchedulerRunFinish(
                    status="done",
                    response="ok",
                    delivery_status="not_applicable",
                    delivery_reason="test_fake_clock",
                    now=now,
                ),
            )
            store.wakes.mark_handled(signal.wake_signal_id, now=now)
        return []

    def create_monitor(
        self,
        *,
        name: str = "每分钟监控",
        every_seconds: int = 60,
        anchor_at: float | None = None,
        repo: SchedulerRepository | None = None,
    ) -> dict[str, object]:
        now = self.clock.time()
        anchor = now if anchor_at is None else anchor_at
        target_repo = repo or self.target_agent.scheduler_repository
        job, _ = target_repo.create_job(
            SchedulerJobCreateRequest(
                name=name,
                prompt="例行检查",
                thread_id=self.target_thread.thread_id,
                schedule={
                    "kind": "every",
                    "every_seconds": every_seconds,
                    "timezone": "UTC",
                    "anchor_at": anchor,
                },
                creator={"local": True} if self.owner_kind == "local" else {"channel": "feishu", "actor_id": self.owner.owner_id},
                now=now,
            )
        )
        return job

    def simulate_user_chat(self, agent: SimpleAgent, owner: OwnerIdentity, *, is_local_main: bool = False) -> None:
        """模拟用户发来一条对话消息：写该用户的运行库 + 登记活动。"""
        db = RuntimeRepository(runtime_db_path(agent.home_paths.owner_home_dir))
        with db.transaction() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS g171_chat_log(ts REAL)")
            conn.execute("INSERT INTO g171_chat_log VALUES (?)", (self.clock.time(),))
        if is_local_main:
            self.supervisor._registry.note_main_activity()
        else:
            self.supervisor._registry.record(owner)

    def step(self, dt: float = 1.0) -> None:
        """推进假时钟并执行一拍到期控制器 + 后台监督器。"""
        if dt > 0:
            self.clock.advance(dt)
        self.due_controller.tick(now=self.clock.time())
        self.supervisor.tick()
        # 同步回收当拍提交的 immediate future
        self.supervisor._collect_finished_ticks()

    def assert_rounds(self, job_id: str, expected: int, tag: str) -> list[dict[str, float | str]]:
        rounds = self.recorded_rounds.get(job_id, [])
        if len(rounds) != expected:
            sched = self._scheduler_for_owner_key(self.owner_key)
            hist_rows, _ = self.target_agent.scheduler_repository.history(job_id=job_id, limit=3)
            hist_brief = [(r.get("status"), r.get("error_code"), round(float(r.get("scheduled_for") or 0) - _BASE_WALL, 1), round(float(r.get("ended_at") or 0) - _BASE_WALL, 1)) for r in hist_rows]
            diag = (
                f"next={round(float(self.target_agent.scheduler_repository.get_job(job_id).get('next_run_at') or 0) - _BASE_WALL, 1)} "
                f"now={round(self.clock.time() - _BASE_WALL, 1)} "
                f"runs={len(self.target_agent.scheduler_repository.active_runs_by_job()[0])} "
                f"wakes={len(self.target_agent.conversation_store.wakes.pending())} "
                f"hist={hist_brief}"
            )
            raise AssertionError(f"G171_DIAG {tag} got={len(rounds)} exp={expected} {diag}")
        return rounds

    def close(self) -> None:
        try:
            self.supervisor.shutdown()
        finally:
            kept_files.close_connections(self.root / "gateway", scope="gateway")
            kept_files.close_connections(self.target_agent.home_paths.owner_home_dir, scope="user")


@pytest.mark.parametrize("owner_kind", OWNERS)
def test_a1_two_hours_silence_every_round_on_time(tmp_path, monkeypatch, owner_kind):
    """场景 A1：建一个 60 秒监控后整整 2 小时完全安静，120 轮全部准时入队（<= 1s）。"""
    h = _Harness(tmp_path, owner_kind, monkeypatch)
    try:
        job = h.create_monitor(every_seconds=60)
        job_id = str(job["job_id"])
        # 先跑两拍让规划器建立签名并进入空闲退避
        h.step(0.0)
        h.step(1.0)
        # 推进整整 2 小时（7200 秒），外加 5 秒余量覆盖第 120 轮入队
        for _ in range(7205):
            h.step(1.0)
        rounds = h.recorded_rounds.get(job_id, [])
        max_late = max((float(r["lateness"]) for r in rounds), default=999.0)
        print(f"[G171-A1:{owner_kind}] expected=120 actual={len(rounds)} max_lateness={max_late:.2f}s")
        if len(rounds) != 120:
            sched = h._scheduler_for_owner_key(h.owner_key)
            diag = (
                f"next={h.target_agent.scheduler_repository.get_job(job_id).get('next_run_at')} "
                f"runs={len(h.target_agent.scheduler_repository.active_runs_by_job()[0])} "
                f"wakes={len(h.target_agent.conversation_store.wakes.pending())} "
                f"svc={getattr(sched, 'scheduler_service', None) is not None} "
                f"ready={sched.ready_thread_ids(now=h.clock.time()) if sched else None} "
                f"retry={h.supervisor._lane_retry.snapshot(str(h.owner_key))}"
            )
            raise AssertionError(f"G171_A1_DIAG[{owner_kind}] rounds={len(rounds)} {diag}")
        assert max_late <= _MAX_LATENESS_SECONDS, f"max lateness {max_late:.2f}s too late"
    finally:
        h.close()


@pytest.mark.parametrize("owner_kind", OWNERS)
def test_a2_same_user_continuous_chat_every_3s(tmp_path, monkeypatch, owner_kind):
    """场景 A2：同一用户每 3 秒持续聊天写库，60 秒监控 20 轮照常准时入队（<= 1s）。"""
    h = _Harness(tmp_path, owner_kind, monkeypatch)
    try:
        job = h.create_monitor(every_seconds=60)
        job_id = str(job["job_id"])
        h.step(0.0)
        total_seconds = 1205  # 20 分钟 + 5 秒余量 = 20 轮
        for sec in range(1, total_seconds + 1):
            if sec % 3 == 0:
                h.simulate_user_chat(
                    h.target_agent,
                    h.owner,
                    is_local_main=(owner_kind == "local"),
                )
            h.step(1.0)
        rounds = h.recorded_rounds.get(job_id, [])
        max_late = max((float(r["lateness"]) for r in rounds), default=999.0)
        print(f"[G171-A2:{owner_kind}] expected=20 actual={len(rounds)} max_lateness={max_late:.2f}s")
        h.assert_rounds(job_id, 20, "A2/A3")
        assert max_late <= _MAX_LATENESS_SECONDS, f"max lateness {max_late:.2f}s too late"
    finally:
        h.close()


@pytest.mark.parametrize("owner_kind", OWNERS)
def test_a3_only_other_users_chatting(tmp_path, monkeypatch, owner_kind):
    """场景 A3：只有其他用户在持续聊天写库，本用户完全安静，60 秒监控照常准时入队（<= 1s）。"""
    h = _Harness(tmp_path, owner_kind, monkeypatch)
    try:
        job = h.create_monitor(every_seconds=60)
        job_id = str(job["job_id"])
        others = []
        for idx in range(3):
            other_owner = OwnerIdentity.provider_user("feishu", f"ou_g171_chatter_{idx}")
            other_agent = h.owner_pool.get(other_owner)
            assert other_agent is not None
            h.supervisor._registry.record(other_owner)
            others.append((other_owner, other_agent))
        h.step(0.0)
        total_seconds = 1205  # 20 轮
        for sec in range(1, total_seconds + 1):
            if sec % 3 == 0:
                other_owner, other_agent = others[(sec // 3) % len(others)]
                h.simulate_user_chat(other_agent, other_owner, is_local_main=False)
            h.step(1.0)
        rounds = h.recorded_rounds.get(job_id, [])
        max_late = max((float(r["lateness"]) for r in rounds), default=999.0)
        print(f"[G171-A3:{owner_kind}] expected=20 actual={len(rounds)} max_lateness={max_late:.2f}s")
        h.assert_rounds(job_id, 20, "A2/A3")
        assert max_late <= _MAX_LATENESS_SECONDS, f"max lateness {max_late:.2f}s too late"
    finally:
        h.close()


@pytest.mark.parametrize("owner_kind", OWNERS)
def test_a4_shorten_pause_resume_and_manual_trigger(tmp_path, monkeypatch, owner_kind):
    """场景 A4：间隔 1 小时改短为 60 秒、暂停后再恢复、手动立刻跑一次，下次时间立即跟新计划走。"""
    h = _Harness(tmp_path, owner_kind, monkeypatch)
    try:
        repo = h.target_agent.scheduler_repository
        # 1) 先建 1 小时监控并进入空闲
        job = h.create_monitor(every_seconds=3600)
        job_id = str(job["job_id"])
        for _ in range(10):
            h.step(1.0)
        assert not h.recorded_rounds.get(job_id)

        # 2) 改短为 60 秒，立刻按新计划 60 秒后执行
        current = repo.get_job(job_id)
        changed_at = h.clock.time()
        repo.update_job(
            job_id,
            expected_version=int(current["version"]),
            patch={
                "schedule": {
                    "kind": "every",
                    "every_seconds": 60,
                    "timezone": "UTC",
                    "anchor_at": changed_at,
                }
            },
            now=changed_at,
        )
        for _ in range(65):
            h.step(1.0)
        rounds = h.recorded_rounds.get(job_id, [])
        assert len(rounds) == 1, f"after shorten expected 1 round, got {len(rounds)}"
        assert float(rounds[-1]["lateness"]) <= _MAX_LATENESS_SECONDS

        # 3) 暂停 150 秒期间不得再跑
        current = repo.get_job(job_id)
        repo.pause_job(job_id, expected_version=int(current["version"]), now=h.clock.time())
        for _ in range(150):
            h.step(1.0)
        assert len(h.recorded_rounds.get(job_id, [])) == 1, "paused monitor must not run"

        # 4) 恢复后按新计划准时跑
        current = repo.get_job(job_id)
        resumed_at = h.clock.time()
        resumed = repo.resume_job(job_id, expected_version=int(current["version"]), now=resumed_at)
        next_due = float(resumed["next_run_at"])
        wait_secs = int(max(1.0, next_due - resumed_at)) + 5
        for _ in range(wait_secs):
            h.step(1.0)
        rounds = h.recorded_rounds.get(job_id, [])
        assert len(rounds) == 2, f"after resume expected 2 rounds, got {len(rounds)}"
        assert float(rounds[-1]["lateness"]) <= _MAX_LATENESS_SECONDS

        # 5) 手动立刻触发一次，5 秒内入队
        manual_at = h.clock.time()
        repo.reserve_manual_run(job_id, now=manual_at)
        for _ in range(5):
            h.step(1.0)
        rounds = h.recorded_rounds.get(job_id, [])
        assert len(rounds) == 3, f"after manual trigger expected 3 rounds, got {len(rounds)}"
        assert rounds[-1]["trigger"] == "manual"
        # 手动触发没有到点的时刻可等：一拍排上，下一拍跑起来。
        assert float(rounds[-1]["enqueued_at"]) - manual_at <= 2 * _MAX_LATENESS_SECONDS
        max_late = max(float(r["lateness"]) for r in rounds)
        print(f"[G171-A4:{owner_kind}] expected=3 actual={len(rounds)} max_lateness={max_late:.2f}s")
    finally:
        h.close()


@pytest.mark.parametrize("owner_kind", OWNERS)
def test_a5_external_process_repository_creates_monitor(tmp_path, monkeypatch, owner_kind):
    """场景 A5：另一个进程（第二个 ScheduleRepository 实例）新建 1 分钟后到期的监控，准时跑。"""
    h = _Harness(tmp_path, owner_kind, monkeypatch)
    try:
        # 先让网关处于完全空闲状态
        for _ in range(20):
            h.step(1.0)

        # 模拟 CLI 独立进程：单独构造第二个 ScheduleRepository + 独立 SchedulerDueIndex
        owner_sched_root = h.target_agent.scheduler_repository.root
        ext_due_index = scheduler_due_index.SchedulerDueIndex(
            h.base_agent.home_paths.global_index_dir / "scheduler_due.sqlite3"
        )
        orig_owner = h.target_agent.scheduler_repository.owner
        orig_due_owner = h.target_agent.scheduler_repository.due_owner
        ext_repo = SchedulerRepository(
            owner_sched_root,
            owner_provider=str(orig_owner["provider"]),
            owner_kind=str(orig_owner["kind"]),
            owner_id=str(orig_owner["id"]),
            due_owner_id=str(orig_due_owner["id"]),
            due_index=ext_due_index,
        )
        job = h.create_monitor(name="外部CLI新建监控", every_seconds=60, repo=ext_repo)
        job_id = str(job["job_id"])

        # 推进 3 轮（185 秒），验证外部新建后按时跑且不丢后续轮次
        for _ in range(185):
            h.step(1.0)
        rounds = h.recorded_rounds.get(job_id, [])
        max_late = max((float(r["lateness"]) for r in rounds), default=999.0)
        print(f"[G171-A5:{owner_kind}] expected=3 actual={len(rounds)} max_lateness={max_late:.2f}s")
        h.assert_rounds(job_id, 3, "A5")
        assert max_late <= _MAX_LATENESS_SECONDS, f"max lateness {max_late:.2f}s too late"
    finally:
        h.close()


@pytest.mark.parametrize("owner_kind", OWNERS)
def test_a6_db_locked_for_2s_at_due_time_runs_once_without_miss_or_duplicate(tmp_path, monkeypatch, owner_kind):
    """场景 A6：到点瞬间用户库被另一个事务真的锁住 2 秒，锁一解开就跑起，不漏也不重复。"""
    h = _Harness(tmp_path, owner_kind, monkeypatch)
    try:
        job = h.create_monitor(every_seconds=60)
        job_id = str(job["job_id"])
        due_at = float(job["next_run_at"])
        h.step(0.0)

        # 推进到 due_at - 1s
        for _ in range(59):
            h.step(1.0)

        # 用独立 SQLite 连接锁住该用户的 user DB（BEGIN IMMEDIATE）。这个用户的规划在真线程里等锁，
        # 所以锁也按真时间放开；等掉的真时间再补给假时钟，算出来的迟到才是真的。
        user_db_path = kept_files.db_path_for_root(h.target_agent.home_paths.owner_home_dir, "user")
        locker = sqlite3.connect(str(user_db_path), timeout=0.05, isolation_level=None, check_same_thread=False)
        release = threading.Timer(2.0, locker.execute, args=("ROLLBACK",))
        try:
            locker.execute("BEGIN IMMEDIATE")
            began = _real_time.monotonic()
            release.start()
            h.step(1.0)  # t = due_at
            waited = _real_time.monotonic() - began
            if h.recorded_rounds.get(job_id):
                first_late = waited  # 等锁的这一步里就跑起来了
            else:
                release.join()
                h.step(waited)
                first_late = None
        finally:
            release.join()
            locker.close()

        # 解锁后再推进 65 秒（覆盖第一轮补跑 + 第二轮准时跑）
        for _ in range(65):
            h.step(1.0)

        rounds = h.recorded_rounds.get(job_id, [])
        h.assert_rounds(job_id, 2, "A6")
        if first_late is None:
            first_late = float(rounds[0]["enqueued_at"]) - due_at
        second_late = float(rounds[1]["lateness"])
        print(
            f"[G171-A6:{owner_kind}] expected=2 actual={len(rounds)} "
            f"locked_round_lateness={first_late:.2f}s next_round_lateness={second_late:.2f}s"
        )
        assert 1.9 <= first_late <= 4.0, f"expected delayed run shortly after 2s unlock, got {first_late:.2f}s"
        assert second_late <= _MAX_LATENESS_SECONDS, f"second round lateness {second_late:.2f}s too late"
    finally:
        h.close()


@pytest.mark.parametrize("owner_kind", OWNERS)
def test_a7_forty_quiet_users_one_monitor_no_per_tick_replan(tmp_path, monkeypatch, owner_kind):
    """场景 A7：40 个安静用户中只有 1 个有监控，该用户准时跑，其余 39 人不会每拍重新规划。"""
    h = _Harness(tmp_path, owner_kind, monkeypatch)
    try:
        # 构造 39 个完全安静的飞书用户并登记到监督器
        quiet_keys: list[object] = []
        for idx in range(39):
            q_owner = OwnerIdentity.provider_user("feishu", f"ou_g171_quiet_{idx:02d}")
            assert h.owner_pool.get(q_owner) is not None
            h.supervisor._registry.record(q_owner)
            quiet_keys.append((q_owner.provider, q_owner.owner_kind, q_owner.owner_id))
        # 确保全部 39 个静默用户都已同步进 _owner_schedulers
        for _ in range(10):
            h.supervisor._sync_owner_schedulers()

        job = h.create_monitor(every_seconds=60)
        job_id = str(job["job_id"])

        # 统计每个 owner 真正进入 prepare_tick（规划扫描）的次数
        plan_calls: dict[object, int] = dict.fromkeys(quiet_keys, 0)
        plan_calls[h.owner_key] = 0

        def _wrap_prepare(key, scheduler):
            orig = scheduler.prepare_tick

            def counted(*args, **kwargs):
                plan_calls[key] = plan_calls.get(key, 0) + 1
                return orig(*args, **kwargs)

            scheduler.prepare_tick = counted

        _wrap_prepare(loops._BASE_SCHEDULER_KEY, h.supervisor._base_scheduler)
        for key, sched in h.supervisor._owner_schedulers.items():
            _wrap_prepare(key, sched)

        # 推进 10 分钟（605 秒 = 10 轮）
        total_ticks = 605
        for _ in range(total_ticks):
            h.step(1.0)

        rounds = h.recorded_rounds.get(job_id, [])
        max_late = max((float(r["lateness"]) for r in rounds), default=999.0)
        quiet_counts = [plan_calls[k] for k in quiet_keys]
        max_quiet_plans = max(quiet_counts)
        avg_quiet_plans = sum(quiet_counts) / len(quiet_counts)
        print(
            f"[G171-A7:{owner_kind}] expected=10 actual={len(rounds)} max_lateness={max_late:.2f}s "
            f"ticks={total_ticks} quiet_max_plans={max_quiet_plans} quiet_avg_plans={avg_quiet_plans:.1f}"
        )
        h.assert_rounds(job_id, 10, "A7")
        assert max_late <= _MAX_LATENESS_SECONDS, f"max lateness {max_late:.2f}s too late"
        # 605 拍里退避上限 16 秒，每个安静用户规划次数应远低于总拍数（< 60 次，远非每拍 605 次）
        assert max_quiet_plans < total_ticks // 5, (
            f"quiet users replanned too often: max={max_quiet_plans} across {total_ticks} ticks"
        )
    finally:
        h.close()

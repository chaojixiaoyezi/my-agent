"""扫描成本收口:waiting_runs 投影缓存、runtime_snapshot 锁内全量解析与 owner 事实判定缓存的验收。

三组被测对象:
  ① ``SchedulerRepository.waiting_runs`` 的 store.json 投影缓存(repository.py):
     命中不得重复解析、外部改写必须立刻可见、内容摘要守卫必须兜住"同 stat 不同内容"、
     缓存必须只是投影(命中/清缓存/外部改写三态结论一致)。
  ② ``SchedulerRepository.runtime_snapshot`` 的锁外解析(repository.py):字段必须与旧实现
     (list_jobs + 锁内全量解析 runs)逐字一致,锁内不得再做 JSON 解析与逐 run 解析,
     外部改写立刻可见、陈旧探针必须退回权威读取、坏账本仍返回 unavailable。
  ③ ``owner_wake_discovery._owner_fact_kind`` 的事实判定缓存(owner_wake_discovery.py):
     键是 owner home 下相关文件的结构化签名,新增/删除/改写 wake、policy、子代理 run、
     任务账本、调度账本都必须立刻重新判定;时间边界之外的复用必须落在 TTL 内;
     签名异常一律回退现读。
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from pathlib import Path

import pytest

import agent_py_agent.agent.owner_wake_discovery as discovery
import agent_py_agent.agent.scheduler.repository as repository_module
from agent_py_agent.agent.common.json_io import write_json_file_atomic_unlocked
from agent_py_agent.agent.owner_wake_discovery import (
    _FACT_MAX_ENTRY_COUNT,
    _FACT_TTL_SECONDS,
    _owner_fact_signature,
    _owner_fact_signature_digest,
    discover_wake_pending_owner_page,
    discover_wake_pending_owners,
)
from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerStateError,
)

_OWNER = {"provider": "local", "kind": "main", "id": "local/main"}


# --------------------------------------------------------------------------------------
# 夹具
# --------------------------------------------------------------------------------------
def _repository(root: Path) -> SchedulerRepository:
    return SchedulerRepository(
        root,
        owner_provider="local",
        owner_kind="main",
        owner_id="local/main",
    )


def _run_row(run_id: str, status: str, *, waiting_since: float = 0.0) -> dict[str, object]:
    return {
        "scheduled_for": 1_000.0,
        "schema_version": "scheduler_run.v1",
        "owner": dict(_OWNER),
        "run_id": run_id,
        "job_id": "job_1",
        "thread_id": "thread-1",
        "status": status,
        "attempt": 1,
        "started_at": 1_000.0,
        "waiting_since": waiting_since,
        "updated_at": 1_000.0,
    }


def _write_store(path: Path, runs: dict[str, dict[str, object]], *, jobs: dict | None = None) -> None:
    path.write_text(
        json.dumps(
            {
                "schema_version": "scheduler_store.v1",
                "owner": dict(_OWNER),
                "jobs": jobs or {},
                "runs": runs,
                "updated_at": 1_000.0,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _store_with_waiting(count: int, *, total: int = 8) -> dict[str, dict[str, object]]:
    runs = {f"srun_{index:03d}": _run_row(f"srun_{index:03d}", "queued") for index in range(total)}
    for index in range(count):
        run_id = f"srun_{index:03d}"
        runs[run_id] = _run_row(run_id, "waiting", waiting_since=1_000.0 + index)
    return runs


class _ParseCounter:
    """统计 _parse_run 调用次数:命中投影缓存时必须是 0。"""

    def __init__(self) -> None:
        self.calls = 0

    def install(self, monkeypatch) -> None:
        counter = self
        original = SchedulerRepository._parse_run

        def counting(self, raw, *, terminal=False):  # noqa: ANN001
            counter.calls += 1
            return original(self, raw, terminal=terminal)

        monkeypatch.setattr(SchedulerRepository, "_parse_run", counting)


# LLM: 仅调整测试文件时间戳，显式越过共享投影可信窗口，不修改生产时钟或缓存判据。
# 函数用途: 让需要缓存命中的账本离开两秒保护窗口。
def _age_path(path: Path, *, seconds: float = 3.0) -> None:
    """把路径 mtime 拨到 seconds 秒前, 让 2 秒保护窗口判定通过。"""
    old_ns = int((time.time() - seconds) * 1_000_000_000)
    os.utime(path, ns=(old_ns, old_ns))


# LLM: 隔离新旧两套模块级投影和诊断计数，测试前后均复位，不改生产缓存策略。
# 函数用途: 防止等待行用例互相借缓存或统计而空转通过。
@pytest.fixture
def waiting_projection(monkeypatch):
    """投影缓存是模块级:用例前后清空,避免跨用例统计串味。"""
    # 容量登记也属于进程级状态；测试四项 LRU 时隔离别的 owner 池登记，生产扩容策略不变。
    capacity = repository_module.cache_capacity
    monkeypatch.setattr(capacity, "_SLOTS", dict.fromkeys(capacity._SLOTS, 0))
    caches = (repository_module._WAITING_PROJECTION_CACHE, repository_module._STORE_PROJECTION_CACHE)
    stats = (repository_module._WAITING_PROJECTION_STATS, repository_module._STORE_PROJECTION_STATS)
    for cache in caches:
        cache.clear()
    for counters in stats:
        for name in list(counters):
            counters[name] = 0
    yield repository_module
    for cache in caches:
        cache.clear()
    for counters in stats:
        for name in list(counters):
            counters[name] = 0


@pytest.fixture
def fact_cache(monkeypatch):
    """事实判定缓存是模块级:用例前后清空,并强制"值得缓存"分支。

    缓存行为用例必须真的走缓存路径才有意义(否则判定便宜时会自适应跳过缓存,用例变成
    空转);自适应阈值本身由 test_fact_cache_is_adaptive_for_cheap_evaluations 单独覆盖。
    """
    discovery._OWNER_FACT_CACHE.clear()
    for name in list(discovery._OWNER_FACT_STATS):
        discovery._OWNER_FACT_STATS[name] = 0
    monkeypatch.setattr(discovery, "_FACT_MIN_CACHED_SECONDS", 0.0)
    yield discovery
    discovery._OWNER_FACT_CACHE.clear()


def _wanting_ids(rows: list[dict[str, object]]) -> list[str]:
    return [str(row["run_id"]) for row in rows]


# --------------------------------------------------------------------------------------
# ① waiting_runs 投影
# --------------------------------------------------------------------------------------
# LLM: 真实 waiting_runs 读取可信账本，解析次数与共享 cheap_hit 同时证明复用。
# 函数用途: 验证第二次等待行读取不再解析任何 run。
def test_waiting_runs_reuses_projection_without_reparsing(tmp_path, waiting_projection, monkeypatch) -> None:
    """store.json 未变:第二次调用解析 0 条,结果逐字相同,并记一次命中。"""
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    _write_store(root / "store.json", _store_with_waiting(3))
    _age_path(root / "store.json")
    repository = _repository(root)
    counter = _ParseCounter()
    counter.install(monkeypatch)

    first_rows, first_errors = repository.waiting_runs()
    first_parses = counter.calls
    second_rows, second_errors = repository.waiting_runs()

    assert first_parses == 8
    assert counter.calls == first_parses  # 命中不再解析任何 run
    assert _wanting_ids(second_rows) == _wanting_ids(first_rows) == [
        "srun_000",
        "srun_001",
        "srun_002",
    ]
    assert second_errors == first_errors == []
    assert waiting_projection._STORE_PROJECTION_STATS["cheap_hit"] >= 1


# LLM: 先建立真实共享缓存，再外部改写账本，不能只靠两次冷读证明缓存失效。
# 函数用途: 验证外部改写后不会返回旧等待行。
def test_waiting_runs_sees_external_rewrite_immediately(tmp_path, waiting_projection) -> None:
    """外部改写 store.json(非本进程写):下一次调用必须看到新状态,不得读陈旧投影。"""
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    store_path = root / "store.json"
    _write_store(store_path, _store_with_waiting(2))
    _age_path(store_path)
    repository = _repository(root)
    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_000", "srun_001"]

    runs = _store_with_waiting(2)
    runs["srun_000"] = _run_row("srun_000", "running")
    _write_store(store_path, runs)

    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_001"]


# LLM: 此例强制完整读取；廉价命中不承诺每次摘要核验，同 stat 改写由完整读取守卫检出。
# 函数用途: 验证完整读取会发现同身份、不同内容的账本。
def test_waiting_runs_guard_catches_same_stat_different_content(
    tmp_path, waiting_projection, monkeypatch
) -> None:
    """粗粒度时间戳文件系统上的同尺寸原地改写:内容摘要守卫必须失效并重新解析。

    这里显式把 mtime_ns/size/inode 全部还原成缓存里的那一份,模拟"stat 键完全相同、内容已变"。
    """
    monkeypatch.setattr(repository_module, "_STORE_PROJECTION_FULL_READ_INTERVAL_SECONDS", 0.0)
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    store_path = root / "store.json"
    _write_store(store_path, _store_with_waiting(2))
    _age_path(store_path)
    repository = _repository(root)
    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_000", "srun_001"]

    stat_before = store_path.stat()
    payload = json.loads(store_path.read_text(encoding="utf-8"))
    payload["runs"]["srun_000"]["status"] = "running"
    rewritten = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    assert len(rewritten.encode("utf-8")) == stat_before.st_size  # 同尺寸(等长状态词)
    store_path.write_text(rewritten, encoding="utf-8")
    os.utime(store_path, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))

    rows, _errors = repository.waiting_runs()

    assert _wanting_ids(rows) == ["srun_001"]
    assert waiting_projection._STORE_PROJECTION_STATS["guard"] >= 1


# LLM: 新实例仍共享模块缓存，独立冷读须显式清共享投影；三态比较保留完整行及错误。
# 函数用途: 对比真实命中、清缓存和外部改写后的等待行结果。
def test_waiting_runs_three_state_consistency(tmp_path, waiting_projection) -> None:
    """三态一致:缓存命中 / 清缓存 / 外部改写 的结论必须与全新实例(无缓存)逐个相等。"""
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    store_path = root / "store.json"
    _write_store(store_path, _store_with_waiting(3))
    _age_path(store_path)
    repository = _repository(root)

    hit_rows, hit_errors = repository.waiting_runs()  # 冷启动 → 写入投影
    warm_rows, warm_errors = repository.waiting_runs()  # 命中
    assert waiting_projection._STORE_PROJECTION_STATS["cheap_hit"] >= 1
    waiting_projection._STORE_PROJECTION_CACHE.clear()
    cold_rows, cold_errors = repository.waiting_runs()  # 清缓存后重解析
    waiting_projection._STORE_PROJECTION_CACHE.clear()
    fresh_rows, fresh_errors = _repository(root).waiting_runs()  # 清共享缓存后全新实例冷读

    assert hit_rows == warm_rows == cold_rows == fresh_rows
    assert hit_errors == warm_errors == cold_errors == fresh_errors == []

    runs = _store_with_waiting(3)
    runs["srun_001"] = _run_row("srun_001", "done")
    _write_store(store_path, runs)
    rewritten_rows, _errors = repository.waiting_runs()
    waiting_projection._STORE_PROJECTION_CACHE.clear()
    expected_rows, _errors = _repository(root).waiting_runs()

    assert rewritten_rows == expected_rows
    assert _wanting_ids(rewritten_rows) == ["srun_000", "srun_002"]


# LLM: 先建立可信投影，再走原 claim/park/finish 写路径，下一次读取仍须看到新状态。
# 函数用途: 验证本进程状态变更不被旧缓存遮住。
def test_waiting_runs_in_process_mutation_is_visible(tmp_path, waiting_projection, monkeypatch) -> None:
    """本进程内 park/finish 走同一把权威写:下一轮对账必须立刻看到新状态。"""
    monkeypatch.setattr(repository_module, "_process_state", lambda _pid: "dead")
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    _write_store(
        root / "store.json",
        {"srun_001": _run_row("srun_001", "claimed")},
        jobs={"job_1": {"status": "active", "next_run_at": 1_100.0}},
    )
    _age_path(root / "store.json")
    repository = _repository(root)
    assert repository.waiting_runs()[0] == []

    claim = repository.claim_run("srun_001", lease_seconds=60, now=1_000.0)
    assert claim is not None
    parked = repository.park_run_waiting(
        "srun_001",
        str(claim["claim_id"]),
        response="waiting for child",
        now=1_001.0,
    )
    assert parked["status"] == "waiting"
    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_001"]

    from agent_py_agent.agent.scheduler.repository import SchedulerRunFinish

    repository.finish_waiting_run(
        "srun_001",
        SchedulerRunFinish(status="done", response="child finished", now=1_002.0),
    )
    assert repository.waiting_runs()[0] == []


# LLM: 先缓存有效账本，再写入坏 JSON，异常不得被旧投影吞掉。
# 函数用途: 验证账本损坏与修复都立即可见。
def test_waiting_runs_corrupt_store_never_serves_stale_projection(tmp_path, waiting_projection) -> None:
    """坏 store:结构化报错而不是回退到旧投影;修好后立刻恢复正确结论。"""
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    store_path = root / "store.json"
    _write_store(store_path, _store_with_waiting(1))
    _age_path(store_path)
    repository = _repository(root)
    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_000"]

    store_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(SchedulerStateError):
        repository.waiting_runs()

    _write_store(store_path, _store_with_waiting(2))
    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_000", "srun_001"]


def test_waiting_runs_missing_store_is_empty_and_recovers(tmp_path, waiting_projection) -> None:
    """store 不存在 = 空账本;文件随后出现必须立刻可见(缓存不绑定"缺失"状态)。"""
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    repository = _repository(root)
    assert repository.waiting_runs() == ([], [])

    _write_store(root / "store.json", _store_with_waiting(1))
    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_000"]


# LLM: 同一可信文件先由匹配 owner 建缓存，异身份读取仍须走原 owner 校验并拒绝。
# 函数用途: 验证共享投影不会跨 owner 身份喂数据。
def test_waiting_runs_projection_is_owner_scoped(tmp_path, waiting_projection) -> None:
    """同一路径、不同 owner 身份不得共享投影(逐条解析结果取决于 self.owner)。"""
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    _write_store(root / "store.json", _store_with_waiting(1))
    _age_path(root / "store.json")
    matching = _repository(root)
    foreign = SchedulerRepository(
        root,
        owner_provider="feishu",
        owner_kind="user",
        owner_id="u-9",
    )

    assert _wanting_ids(matching.waiting_runs()[0]) == ["srun_000"]
    with pytest.raises(SchedulerStateError):
        foreign.waiting_runs()  # owner 身份不符 → 结构化拒绝,不能被别人的投影喂饱


# LLM: 真实命中仍须返回独立副本，调用方篡改返回行不得污染共享投影。
# 函数用途: 验证等待行缓存不会被返回值修改。
def test_waiting_runs_returns_isolated_deep_copies(tmp_path, waiting_projection) -> None:
    """返回行是投影的 deepcopy:调用方改写不得污染缓存内容。"""
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    _write_store(root / "store.json", _store_with_waiting(1))
    _age_path(root / "store.json")
    repository = _repository(root)

    rows, _errors = repository.waiting_runs()
    rows[0]["status"] = "tampered"
    rows[0]["run_id"] = "srun_tampered"

    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_000"]


# LLM: 将排序和坏行错误一起缓存，再比较热读与冷读的完整结果。
# 函数用途: 验证共享投影保留等待行顺序及错误码。
def test_waiting_runs_keeps_error_rows_and_order(tmp_path, waiting_projection) -> None:
    """坏 run 仍进 errors、waiting 排序不变(投影只缓存结果,不改语义)。"""
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    runs = {
        "srun_003": _run_row("srun_003", "waiting", waiting_since=1_030.0),
        "srun_001": _run_row("srun_001", "waiting", waiting_since=1_010.0),
        "srun_bad": {"schema_version": "scheduler_run.v1", "owner": dict(_OWNER)},
        "srun_002": _run_row("srun_002", "waiting", waiting_since=1_010.0),
    }
    _write_store(root / "store.json", runs)
    _age_path(root / "store.json")
    repository = _repository(root)

    rows, errors = repository.waiting_runs()
    again, again_errors = repository.waiting_runs()

    assert _wanting_ids(rows) == ["srun_001", "srun_002", "srun_003"]
    assert errors == ["SCHEDULER_RUN_INVALID"]
    assert (again, again_errors) == (rows, errors)


# LLM: 强制完整读取以真正消费过期字节探针，不能让廉价命中绕开待测回退路径。
# 函数用途: 验证过期探针不会替代真实账本。
def test_waiting_runs_ignores_stale_probe_and_reparses(tmp_path, waiting_projection, monkeypatch) -> None:
    """锁外探针与锁内 stat 不一致(读盘后账本又被改写): 绝不当作命中,回退权威读取路径。"""
    monkeypatch.setattr(repository_module, "_STORE_PROJECTION_FULL_READ_INTERVAL_SECONDS", 0.0)
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    store_path = root / "store.json"
    _write_store(store_path, _store_with_waiting(2))
    _age_path(store_path)
    repository = _repository(root)
    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_000", "srun_001"]

    stale = repository_module._StoreBytesProbe(stat_key=(-1, -1, -1, -1), digest="stale", data=b"{}")
    monkeypatch.setattr(repository_module, "_probe_store_bytes", lambda path, **kwargs: stale)

    rows, errors = repository.waiting_runs()

    assert errors == []
    assert _wanting_ids(rows) == ["srun_000", "srun_001"]  # 权威路径给的是真实账本,不是 {} 探针


# LLM: 初始字节已可信，受控改写只触发解析身份变化分支，不能借新文件保护窗口空转通过。
# 函数用途: 验证解析竞态会放弃共享缓存且下次读取新内容。
def test_waiting_runs_skips_caching_when_store_changes_during_parse(
    tmp_path, waiting_projection, monkeypatch
) -> None:
    """解析期间账本被再次改写: 本次结论照常返回,但不写缓存(下次重新解析)。"""
    root = tmp_path / "owner" / "scheduler"
    root.mkdir(parents=True)
    store_path = root / "store.json"
    _write_store(store_path, _store_with_waiting(1))
    _age_path(store_path)
    repository = _repository(root)
    original = SchedulerRepository._load_store_from_bytes_unlocked

    def racing(self, data):  # noqa: ANN001
        store = original(self, data)
        runs = _store_with_waiting(1)
        runs["srun_000"] = _run_row("srun_000", "running")
        _write_store(store_path, runs)  # 模拟并发写: 解析完成后文件已变
        return store

    monkeypatch.setattr(SchedulerRepository, "_load_store_from_bytes_unlocked", racing)

    rows, _errors = repository.waiting_runs()

    assert _wanting_ids(rows) == ["srun_000"]  # 本次返回解析到的那一份
    assert repository.waiting_projection_cache_key() not in waiting_projection._STORE_PROJECTION_CACHE
    assert waiting_projection._STORE_PROJECTION_STATS["skip"] >= 1
    monkeypatch.undo()
    assert _wanting_ids(repository.waiting_runs()[0]) == []  # 下一次按新内容解析


# LLM: 测试内将共享 LRU 缩至四项，账本均可信且必须真正填满，不能以空缓存证明有界。
# 函数用途: 验证多账本的共享缓存严格受条目上界约束。
def test_waiting_projection_cache_is_bounded(tmp_path, waiting_projection, monkeypatch) -> None:
    """条目上界:多个账本不会让投影缓存无限增长。"""
    monkeypatch.setattr(repository_module, "_STORE_PROJECTION_MAX_ENTRIES_COUNT", 4)
    limit = waiting_projection._STORE_PROJECTION_MAX_ENTRIES_COUNT
    for index in range(limit + 2):
        root = tmp_path / f"owner-{index}" / "scheduler"
        root.mkdir(parents=True)
        _write_store(root / "store.json", _store_with_waiting(1))
        _age_path(root / "store.json")
        _repository(root).waiting_runs()

    assert len(waiting_projection._STORE_PROJECTION_CACHE) == limit


# LLM: 在真实 cheap_hit 计数点插入第五个可信 owner，核对提级后目标存活且确实淘汰旧项。
# 函数用途: 验证共享投影的命中与 LRU 提级不会留下并发淘汰窗口。
def test_waiting_projection_hit_survives_concurrent_lru_eviction(
    tmp_path, waiting_projection, monkeypatch
) -> None:
    """B 项验收回归: 命中判定与 LRU 更新必须原子,别的 owner 淘汰该 key 不得让调用崩。

    投影缓存是多 owner 共享的(不同 owner 的 store.json 文件锁不互斥),上限只有 4 条。
    旧实现"先 lookup 释放锁、再单独 move_to_end",中间被其它 owner 的写入挤掉就 KeyError。
    这里在命中路径上注入一次真实淘汰(填满缓存后让第 5 个 owner 写入)。
    """
    monkeypatch.setattr(repository_module, "_STORE_PROJECTION_MAX_ENTRIES_COUNT", 4)
    limit = waiting_projection._STORE_PROJECTION_MAX_ENTRIES_COUNT
    target = tmp_path / "owner-0" / "scheduler"
    target.mkdir(parents=True)
    _write_store(target / "store.json", _store_with_waiting(1))
    _age_path(target / "store.json")
    repository = _repository(target)
    assert _wanting_ids(repository.waiting_runs()[0]) == ["srun_000"]
    key = repository.waiting_projection_cache_key()
    # 填满后目标最旧；本次命中必须先提级，使注入写方淘汰的是另一旧项。
    for index in range(1, limit):
        root = tmp_path / f"owner-{index}" / "scheduler"
        root.mkdir(parents=True)
        _write_store(root / "store.json", _store_with_waiting(1))
        _age_path(root / "store.json")
        _repository(root).waiting_runs()
    assert len(waiting_projection._STORE_PROJECTION_CACHE) == limit
    assert next(iter(waiting_projection._STORE_PROJECTION_CACHE)) == key
    evicted_key = list(waiting_projection._STORE_PROJECTION_CACHE)[1]

    real_bump = waiting_projection._bump_store_projection_stat
    injected = {"done": False}

    # LLM: 仅在目标廉价命中后注入一次真实账本读取，递归 miss 不重复注入。
    # 函数用途: 在命中与返回之间模拟另一 owner 挤入共享 LRU。
    def bump_with_eviction(name: str) -> None:
        real_bump(name)
        if name == "cheap_hit" and not injected["done"]:
            injected["done"] = True
            intruder = tmp_path / "intruder" / "scheduler"
            intruder.mkdir(parents=True)
            _write_store(intruder / "store.json", _store_with_waiting(1))
            _age_path(intruder / "store.json")
            _repository(intruder).waiting_runs()  # 另一 owner 写入 → 真实 LRU 淘汰

    monkeypatch.setattr(waiting_projection, "_bump_store_projection_stat", bump_with_eviction)

    rows, errors = repository.waiting_runs()

    assert injected["done"], "必现竞态:注入必须真的发生,否则用例退化成空转"
    assert errors == []
    assert _wanting_ids(rows) == ["srun_000"]
    assert len(waiting_projection._STORE_PROJECTION_CACHE) == limit
    assert key in waiting_projection._STORE_PROJECTION_CACHE
    assert evicted_key not in waiting_projection._STORE_PROJECTION_CACHE


# LLM: 六个可信 owner 并发读取四项共享 LRU，强制发生缓存竞争，结果与上界同时验收。
# 函数用途: 验证多 owner 等待行缓存线程安全且不串数据。
def test_waiting_runs_is_thread_safe_across_many_owners(tmp_path, waiting_projection, monkeypatch) -> None:
    """5+ owner 并发: 结果按 owner 隔离、无异常,缓存始终有界。"""
    monkeypatch.setattr(repository_module, "_STORE_PROJECTION_MAX_ENTRIES_COUNT", 4)
    owners = []
    for index in range(6):
        root = tmp_path / f"owner-{index}" / "scheduler"
        root.mkdir(parents=True)
        _write_store(root / "store.json", _store_with_waiting(index + 1))
        _age_path(root / "store.json")
        owners.append((_repository(root), [f"srun_{position:03d}" for position in range(index + 1)]))

    errors: list[BaseException] = []
    mismatches: list[tuple[int, list[str]]] = []

    def hammer(position: int, repository, expected: list[str]) -> None:
        try:
            for _ in range(25):
                rows, load_errors = repository.waiting_runs()
                if load_errors or _wanting_ids(rows) != expected:
                    mismatches.append((position, _wanting_ids(rows)))
        except BaseException as exc:  # pragma: no cover - 把线程异常带回主线程断言
            errors.append(exc)

    threads = [
        threading.Thread(target=hammer, args=(position, repository, expected))
        for position, (repository, expected) in enumerate(owners)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    assert mismatches == []
    assert len(waiting_projection._STORE_PROJECTION_CACHE) == (
        waiting_projection._STORE_PROJECTION_MAX_ENTRIES_COUNT
    )
    # 并发结束后每个 owner 仍然给出自己的 waiting 行(缓存淘汰只影响耗时,不影响结论)。
    for repository, expected in owners:
        assert _wanting_ids(repository.waiting_runs()[0]) == expected


def test_byte_parse_matches_authoritative_reader(tmp_path) -> None:
    """缓存路径的字节解析与 read_json_object_report 的错误语义一致(不漂移)。"""
    from agent_py_agent.agent.common.json_io import read_json_object_report

    cases = {
        "object": b'{"a": 1}',
        "scalar": b"3",
        "list": b"[]",
        "broken": b"{oops",
        "non-utf8": b"\xff\xfe",
        "empty": b"",
    }
    for name, data in cases.items():
        path = tmp_path / f"{name}.json"
        path.write_bytes(data)
        payload, error = repository_module._parse_json_object_bytes(path, data)
        report = read_json_object_report(path, context="scheduler.store.read")
        assert payload == report.payload, name
        assert (error is not None) == (report.load_error is not None), name


# --------------------------------------------------------------------------------------
# ② runtime_snapshot 锁外解析
# --------------------------------------------------------------------------------------
def _every(anchor: float = 1_000, seconds: int = 600) -> dict[str, object]:
    return {"kind": "every", "every_seconds": seconds, "anchor_at": anchor, "timezone": "UTC"}


def _seed_job(repository: SchedulerRepository, name: str, *, at: str = "cron") -> dict[str, object]:
    schedule = _every() if at == "every" else {"kind": "cron", "expression": "0 9 * * *", "timezone": "UTC"}
    job, _deduped = repository.create_job(
        SchedulerJobCreateRequest(
            name=name,
            prompt=f"execute {name}",
            thread_id="thread-1",
            source_task_id="task-1",
            schedule=schedule,
            skill_refs=[],
            source_request_id=f"request:{name}",
            now=900,
        )
    )
    return job


# LLM: 参考口径直接读取原账本，健康同时包含坏 job 与坏 run；不沿产品聚合 helper 循环证明自己。
# 函数用途: 独立汇总快照字段，检查只读投影与损坏诊断的一致性。
def _reference_runtime_snapshot(repository: SchedulerRepository) -> dict[str, object]:
    try:
        jobs, errors = repository.list_jobs(include_deleted=False)
        with repository_module.locked_json_path(repository.store_path):
            store = repository._load_store_unlocked()  # noqa: SLF001
            active_runs = sum(
                1
                for raw in store["runs"].values()
                if (run := repository._parse_run(raw)[0]) is not None  # noqa: SLF001
                and run["status"] in repository_module._ACTIVE_RUN_STATUSES
            )
            errors.extend(error for raw in store["runs"].values() if (error := repository._parse_run(raw)[1]))
    except Exception as exc:  # noqa: BLE001 - 与实现同款兜底,参考实现要能对齐 unavailable
        return {
            "state": "unavailable",
            "health": "unavailable",
            "active_jobs": 0,
            "paused_jobs": 0,
            "active_runs": 0,
            "load_error_codes": [type(exc).__name__],
        }
    return {
        "state": "available",
        "health": "degraded" if errors else "healthy",
        "active_jobs": sum(1 for job in jobs if job["status"] == "active"),
        "paused_jobs": sum(1 for job in jobs if job["status"] == "paused"),
        "active_runs": active_runs,
        "load_error_codes": sorted(set(errors)),
        "schedule_kinds": sorted({str(job["schedule"]["kind"]) for job in jobs}),
    }


def _runtime_fixture(tmp_path) -> SchedulerRepository:
    """混合夹具: active/paused/deleted job + 活跃/终态/坏 run 行。"""
    store_path = tmp_path / "scheduler" / "store.json"
    store_path.parent.mkdir(parents=True)
    repository = _repository(store_path.parent)
    active = _seed_job(repository, "keep-every", at="every")
    paused = _seed_job(repository, "keep-daily")
    deleted = _seed_job(repository, "keep-gone")
    repository.pause_job(str(paused["job_id"]), expected_version=paused["version"], now=950)
    repository.delete_job(str(deleted["job_id"]), expected_version=deleted["version"], now=960)
    assert active["status"] == "active"
    store = json.loads(store_path.read_text(encoding="utf-8"))
    store["jobs"]["job_broken"] = {"schema_version": "scheduler_job.v1", "job_id": "job_broken"}
    store["runs"] = {
        "srun_active_1": _run_row("srun_active_1", "queued"),
        "srun_active_2": _run_row("srun_active_2", "running"),
        "srun_active_3": _run_row("srun_active_3", "waiting", waiting_since=1_000.0),
        "srun_done": _run_row("srun_done", "succeeded"),
        "srun_broken": {"schema_version": "scheduler_run.v1", "run_id": "srun_broken"},
        "srun_other_owner": {**_run_row("srun_other_owner", "running"), "owner": {"provider": "x"}},
    }
    store_path.write_text(json.dumps(store, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return repository


def test_runtime_snapshot_matches_reference_projection(tmp_path) -> None:
    """字段口径不变: 与旧实现(list_jobs + 锁内全量解析)逐字相等。"""
    repository = _runtime_fixture(tmp_path)

    snapshot = repository.runtime_snapshot()

    assert snapshot == _reference_runtime_snapshot(repository)
    assert snapshot["state"] == "available"
    assert snapshot["health"] == "degraded"  # 有一条坏 job → 错误码非空
    assert snapshot["active_jobs"] == 1
    assert snapshot["paused_jobs"] == 1
    assert snapshot["active_runs"] == 3
    assert snapshot["schedule_kinds"] == ["cron", "every"]
    assert snapshot["load_error_codes"] == ["SCHEDULER_OWNER_MISMATCH", "SCHEDULER_RUN_INVALID"]


def test_runtime_snapshot_parses_outside_the_lock(tmp_path, monkeypatch) -> None:
    """锁内只复核字节版本: 逐 run 解析与 JSON 解析都不得发生在持锁期间。"""
    repository = _runtime_fixture(tmp_path)
    held = {"now": False}
    observed: list[tuple[str, bool]] = []
    real_lock = repository_module.locked_json_path
    real_load_bytes = SchedulerRepository._load_store_from_bytes_unlocked
    real_load_locked = SchedulerRepository._load_store_unlocked
    real_parse = SchedulerRepository._parse_run
    lock_entries: list[int] = []

    @contextlib.contextmanager
    def tracking_lock(path):
        with real_lock(path):
            lock_entries.append(1)
            held["now"] = True
            try:
                yield
            finally:
                held["now"] = False

    def load_bytes(self, data):
        observed.append(("parse_store", held["now"]))
        return real_load_bytes(self, data)

    def load_locked(self):
        observed.append(("load_locked", held["now"]))
        return real_load_locked(self)

    def parse_run(self, raw, *, terminal=False):
        observed.append(("parse_run", held["now"]))
        return real_parse(self, raw, terminal=terminal)

    monkeypatch.setattr(repository_module, "locked_json_path", tracking_lock)
    monkeypatch.setattr(SchedulerRepository, "_load_store_from_bytes_unlocked", load_bytes)
    monkeypatch.setattr(SchedulerRepository, "_load_store_unlocked", load_locked)
    monkeypatch.setattr(SchedulerRepository, "_parse_run", parse_run)

    snapshot = repository.runtime_snapshot()

    assert snapshot["active_runs"] == 3
    assert lock_entries == [], "完整只读快照不应申请可写锁或等待写方"
    assert ("parse_store", True) not in observed, "JSON 全量解析不得发生在持锁期间"
    assert not [name for name, locked in observed if name == "parse_run" and locked], (
        "逐 run 解析不得发生在持锁期间"
    )
    assert [name for name, _locked in observed].count("parse_run") == 6  # 6 条 run 全部解析
    assert ("load_locked", False) not in observed, "探针可用时不得再走锁内权威读取"


def test_runtime_snapshot_sees_external_rewrite_immediately(tmp_path) -> None:
    """外部改写必须立刻可见: 不缓存、不返回陈旧结论。"""
    repository = _runtime_fixture(tmp_path)
    assert repository.runtime_snapshot()["active_runs"] == 3
    store_path = repository.store_path
    store = json.loads(store_path.read_text(encoding="utf-8"))
    store["runs"]["srun_new"] = _run_row("srun_new", "claimed")
    store["runs"]["srun_active_1"] = _run_row("srun_active_1", "succeeded")
    store_path.write_text(json.dumps(store, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    snapshot = repository.runtime_snapshot()

    assert snapshot["active_runs"] == 3  # 新增 1 条 claimed、1 条 queued 变终态 → 净持平
    assert snapshot == _reference_runtime_snapshot(repository)
    store["runs"]["srun_active_2"] = _run_row("srun_active_2", "succeeded")
    store_path.write_text(json.dumps(store, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert repository.runtime_snapshot()["active_runs"] == 2


def test_runtime_snapshot_ignores_stale_probe(tmp_path, monkeypatch) -> None:
    """探针字节已过期(读盘后账本又被改写): 绝不返回探针结论,退回锁内权威读取。"""
    repository = _runtime_fixture(tmp_path)
    stale = repository_module._StoreBytesProbe(stat_key=(-1, -1, -1, -1), digest="stale", data=b"{}")
    monkeypatch.setattr(repository_module, "_probe_store_bytes", lambda path, **kwargs: stale)

    snapshot = repository.runtime_snapshot()

    assert snapshot == _reference_runtime_snapshot(repository)
    assert snapshot["active_runs"] == 3  # 不是探针里的空账本


def test_runtime_snapshot_falls_back_when_probe_bytes_are_unreadable(
    tmp_path, monkeypatch
) -> None:
    """C 项验收回归: 坏的/旧的探针字节不得把可读账本报成 unavailable。

    真实竞态:锁外探针读到的是旧字节(或截断字节),解析失败;而此刻磁盘上的账本已经有效。
    文档承诺"复核不通过或探针不可用一律退回锁内权威读取",代码必须一致。
    """
    repository = _runtime_fixture(tmp_path)
    broken = repository_module._StoreBytesProbe(
        stat_key=(-1, -1, -1, -1), digest="stale", data=b"{ not json"
    )
    monkeypatch.setattr(repository_module, "_probe_store_bytes", lambda path, **kwargs: broken)

    snapshot = repository.runtime_snapshot()

    assert snapshot == _reference_runtime_snapshot(repository)
    assert snapshot["state"] == "available"
    assert snapshot["active_runs"] == 3
    assert snapshot["active_jobs"] == 1


def test_runtime_snapshot_unavailable_on_corrupt_store(tmp_path) -> None:
    """坏账本: 与旧实现同款 unavailable 兜底,不得抛给调用方。"""
    store_path = tmp_path / "scheduler" / "store.json"
    store_path.parent.mkdir(parents=True)
    repository = _repository(store_path.parent)
    store_path.write_text("{ not json", encoding="utf-8")

    snapshot = repository.runtime_snapshot()

    assert snapshot == _reference_runtime_snapshot(repository)
    assert snapshot["state"] == "unavailable"
    assert snapshot["load_error_codes"] == ["SchedulerStateError"]


def test_runtime_snapshot_missing_store_is_empty_and_visible(tmp_path) -> None:
    """账本还没建: available 且计数为 0;建好后下一次调用立刻反映。"""
    root = tmp_path / "scheduler"
    root.mkdir(parents=True)
    repository = _repository(root)

    missing = repository.runtime_snapshot()

    assert missing == _reference_runtime_snapshot(repository)
    assert missing["state"] == "available"
    assert (missing["active_jobs"], missing["paused_jobs"], missing["active_runs"]) == (0, 0, 0)
    _seed_job(repository, "later")
    assert repository.runtime_snapshot()["active_jobs"] == 1


# --------------------------------------------------------------------------------------
# ③ owner 事实判定缓存
# --------------------------------------------------------------------------------------
def _owner_home(owners: Path, owner_id: str) -> Path:
    home = owners / "providers" / "feishu" / "users" / owner_id
    (home / "workspace" / "runtime" / "workspaces" / "slug-x" / "conversations").mkdir(
        parents=True, exist_ok=True
    )
    return home


def _store_root(home: Path) -> Path:
    return home / "workspace" / "runtime" / "workspaces" / "slug-x" / "conversations"


def _write_policy(store_root: Path, name: str, *, enabled: bool, next_due_at: float | None = None) -> None:
    payload: dict[str, object] = {"enabled": enabled}
    if next_due_at is not None:
        payload["next_due_at"] = next_due_at
    policies = store_root / "progress_policies"
    policies.mkdir(parents=True, exist_ok=True)
    (policies / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")


def _write_wake(store_root: Path, name: str, kind: str = "normal") -> None:
    queue = store_root / "wake_queue" / kind
    queue.mkdir(parents=True, exist_ok=True)
    (queue / f"{name}.json").write_text(json.dumps({"status": "pending"}), encoding="utf-8")


def _write_subagent_run(home: Path, run_id: str, status: str) -> None:
    path = home / "agents" / run_id / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": run_id, "status": status}), encoding="utf-8")


def _write_task_ledger(home: Path, task_id: str) -> None:
    link = _store_root(home) / "tasks" / f"{task_id}.json"
    link.parent.mkdir(parents=True, exist_ok=True)
    link.write_text(json.dumps({"task_id": task_id, "status": "active"}), encoding="utf-8")
    ledger = home / "tasks" / "2024-01-01" / task_id / "work" / "state.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({"task_id": task_id, "status": "RUNNING"}), encoding="utf-8")


class _EvaluateCounter:
    """统计现读判定的调用次数(_owner_has_hard_facts / _owner_has_soft_facts)。"""

    def __init__(self) -> None:
        self.hard = 0
        self.soft = 0

    def install(self, monkeypatch) -> None:
        counter = self
        original_hard = discovery._owner_has_hard_facts
        original_soft = discovery._owner_has_soft_facts

        def hard(owner_home, *, deadline_out=None):  # noqa: ANN001
            counter.hard += 1
            return original_hard(owner_home, deadline_out=deadline_out)

        def soft(owner_home, *, deadline_out=None):  # noqa: ANN001
            counter.soft += 1
            return original_soft(owner_home, deadline_out=deadline_out)

        monkeypatch.setattr(discovery, "_owner_has_hard_facts", hard)
        monkeypatch.setattr(discovery, "_owner_has_soft_facts", soft)


def _page(owners: Path, limit: int = 8):
    return discover_wake_pending_owner_page(owners, limit=limit)


def test_fact_cache_hit_skips_live_predicates(fact_cache, monkeypatch, tmp_path) -> None:
    """owner 文件没变:第二次分页判定不再现读谓词,结论逐字相同,并记一次命中。"""
    owners = tmp_path / "owners"
    _write_policy(_store_root(_owner_home(owners, "u1")), "p", enabled=True, next_due_at=time.time() - 1)
    counter = _EvaluateCounter()
    counter.install(monkeypatch)

    first = _page(owners)
    hard_after_first = counter.hard
    second = _page(owners)

    # 首次判定按"探测一次 → 觉得贵 → 在签名窗口内再判一次"两步走(见 _owner_fact_kind):
    # 探测是"值不值得维护签名"的判据,窗口内那次才是被缓存的结论。命中路径不受影响。
    assert hard_after_first == 2
    assert counter.hard == 2  # 命中:第二次分页没有再现读
    assert [o.owner_id for o in first.owners] == [o.owner_id for o in second.owners] == ["u1"]
    assert first.hard_owners == second.hard_owners
    assert fact_cache._OWNER_FACT_STATS["hit"] >= 1


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda home: _write_wake(_store_root(home), "sig-1"), id="wake-added"),
        pytest.param(
            lambda home: _write_policy(_store_root(home), "p", enabled=True, next_due_at=time.time() - 1),
            id="policy-added",
        ),
        pytest.param(lambda home: _write_subagent_run(home, "run-1", "PENDING"), id="subagent-run-added"),
        pytest.param(lambda home: _write_task_ledger(home, "task-1"), id="task-ledger-added"),
    ],
)
def test_fact_cache_invalidated_when_hard_fact_appears(fact_cache, tmp_path, mutate) -> None:
    """新增硬事实(wake/policy/子代理 run/任务账本)后必须重新判定,不能吃旧结论。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    assert discover_wake_pending_owners(owners) == []  # 先缓存 none

    mutate(home)

    found = discover_wake_pending_owners(owners)
    assert [owner.owner_id for owner in found] == ["u1"]


def test_fact_cache_invalidated_when_hard_fact_disappears(fact_cache, tmp_path) -> None:
    """删除硬事实后必须重新判定(缓存不得把已消失的事实继续当权威)。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    _write_wake(_store_root(home), "sig-1")
    _write_subagent_run(home, "run-1", "PENDING")
    assert [owner.owner_id for owner in discover_wake_pending_owners(owners)] == ["u1"]

    for path in sorted((_store_root(home) / "wake_queue" / "normal").glob("*.json")):
        path.unlink()
    assert [owner.owner_id for owner in discover_wake_pending_owners(owners)] == ["u1"]  # 仍剩 run

    (home / "agents" / "run-1" / "state.json").unlink()
    assert discover_wake_pending_owners(owners) == []


def test_fact_cache_invalidated_when_policy_rewritten_in_place(fact_cache, tmp_path) -> None:
    """原地改写 policy(enabled true→false)必须立刻失效——只看目录 mtime 会漏掉这种变化。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    _write_policy(_store_root(home), "p", enabled=True, next_due_at=time.time() - 1)
    assert [owner.owner_id for owner in discover_wake_pending_owners(owners)] == ["u1"]

    _write_policy(_store_root(home), "p", enabled=False, next_due_at=time.time() - 1)

    assert discover_wake_pending_owners(owners) == []


def test_fact_cache_invalidated_when_subagent_run_settles_in_place(fact_cache, tmp_path) -> None:
    """子代理 run 原地从 PENDING 变 DONE:签名必须变(否则 owner 会被永久当硬活驱动)。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    _write_subagent_run(home, "run-1", "PENDING")
    assert [owner.owner_id for owner in discover_wake_pending_owners(owners)] == ["u1"]

    _write_subagent_run(home, "run-1", "DONE")

    assert discover_wake_pending_owners(owners) == []


def test_fact_cache_invalidated_when_scheduler_store_changes(fact_cache, tmp_path) -> None:
    """生产同源原子替换的调度账本变化必须重新判定，不依赖文件系统的 mtime 精度。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    now = time.time()
    for next_run_at, expected in ((now + 3_600, []), (now - 1, ["u1"])):
        path = home / "data" / "scheduler" / "store.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_file_atomic_unlocked(path, {
            "schema_version": "scheduler_store.v1",
            "jobs": {"job_1": {"status": "active", "next_run_at": next_run_at}},
            "runs": {},
        })
        assert [owner.owner_id for owner in discover_wake_pending_owners(owners)] == expected


def test_fact_cache_respects_policy_due_deadline(fact_cache, tmp_path) -> None:
    """未到期 policy:缓存有效期不得超过它到点的时刻,到点后必须重新现读。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    now = time.time()
    _write_policy(_store_root(home), "p", enabled=True, next_due_at=now + 30.0)

    assert discover_wake_pending_owners(owners) == []

    entry = fact_cache._OWNER_FACT_CACHE[str(home)]
    assert entry.kind == "none"
    # 有效期被"policy 到点"收紧(而不是吃满兜底 TTL)
    assert entry.valid_until - time.monotonic() <= 31.0
    assert entry.valid_until - time.monotonic() <= _FACT_TTL_SECONDS

    # 时间推进到 policy 到点之后:即使文件没变,也必须重新判定并判活。
    _write_policy(_store_root(home), "p", enabled=True, next_due_at=time.time() - 1)
    # 改写不换 inode、长度可能相同;Linux 的 mtime 按粗粒度时钟更新,毫秒内连写两次签名可能不变(车道上出现过),
    # 所以显式把 mtime 往后推 1 秒,保证缓存看得到这次改写。
    policy = _store_root(home) / "progress_policies" / "p.json"
    stat = policy.stat()
    os.utime(policy, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert [owner.owner_id for owner in discover_wake_pending_owners(owners)] == ["u1"]


def test_fact_cache_ttl_bound_expires_without_file_change(fact_cache, monkeypatch, tmp_path) -> None:
    """兜底 TTL:文件一个字节没变,超过 TTL 也必须重新现读(不得无限复用)。

    把兜底 TTL 设为 0 等价于"写完就到期":第二次调用必须重新现读而不是吃旧结论。
    """
    owners = tmp_path / "owners"
    _owner_home(owners, "u1")
    counter = _EvaluateCounter()
    counter.install(monkeypatch)
    monkeypatch.setattr(fact_cache, "_FACT_TTL_SECONDS", 0.0)

    assert discover_wake_pending_owners(owners) == []
    assert counter.hard == 2  # 探测 + 窗口内判定(值得缓存)
    assert discover_wake_pending_owners(owners) == []
    assert counter.hard == 4  # 到期后重新走一遍"探测 + 窗口内判定"
    assert fact_cache._OWNER_FACT_STATS["miss"] >= 2


def test_fact_cache_falls_back_to_live_read_when_signature_fails(
    fact_cache, monkeypatch, tmp_path
) -> None:
    """签名不可读:一律回退现读,结论不变且不写缓存(异常路径不得改变结论)。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    _write_wake(_store_root(home), "sig-1")
    monkeypatch.setattr(fact_cache, "_FACT_MIN_CACHED_SECONDS", 0.0)  # 强制走"值得缓存"的分支
    monkeypatch.setattr(
        fact_cache,
        "_owner_fact_signature_digest",
        lambda owner_home: (_ for _ in ()).throw(OSError("stat failed")),
    )

    assert [owner.owner_id for owner in discover_wake_pending_owners(owners)] == ["u1"]
    assert fact_cache._OWNER_FACT_CACHE == {}
    assert fact_cache._OWNER_FACT_STATS["fallback"] >= 1


def test_fact_cache_is_adaptive_for_cheap_evaluations(
    fact_cache, monkeypatch, tmp_path
) -> None:
    """自适应阈值:判定便宜时不为它维护签名(否则签名开销比判定本身还大)。

    阈值与判定耗时都是时间量,随机器负载等比变化;这里用"把阈值推到两端"验证机制本身,
    不依赖被测机器的绝对速度。
    """
    owners = tmp_path / "owners"
    _owner_home(owners, "u1")
    counter = _EvaluateCounter()
    counter.install(monkeypatch)

    monkeypatch.setattr(fact_cache, "_FACT_MIN_CACHED_SECONDS", 1e9)  # 任何判定都"便宜"
    assert discover_wake_pending_owners(owners) == []
    assert discover_wake_pending_owners(owners) == []
    assert counter.hard == 2  # 每次都现读,不吃缓存
    assert fact_cache._OWNER_FACT_CACHE == {}
    assert fact_cache._OWNER_FACT_STATS["cheap"] >= 2

    monkeypatch.setattr(fact_cache, "_FACT_MIN_CACHED_SECONDS", 0.0)  # 任何判定都"值得缓存"
    assert discover_wake_pending_owners(owners) == []
    assert discover_wake_pending_owners(owners) == []
    # 第 3 次调用=探测 + 窗口内判定(值得缓存);第 4 次命中缓存,不再现读
    assert counter.hard == 4
    assert fact_cache._OWNER_FACT_STATS["hit"] >= 1
    assert str(_owner_home(owners, "u1")) in fact_cache._OWNER_FACT_CACHE


# LLM: A 项验收回归。旧实现"先判定、后签名",两者可能落在不同快照上,于是缓存出
# (kind=旧状态结论, digest=新状态摘要) 这种从未同时成立的组合,后续按摘要命中它,
# 最长 _FACT_TTL_SECONDS 看不到新 wake/policy。下面用**真实函数 + 受控磁盘交错**覆盖:
# 只在"判定已返回、签名尚未计算"这个真实竞态窗口里写入新事实。
class _FactRaceInjector:
    """在判定返回之后、签名计算之前写入新事实,复现真实的 evaluate/signature 竞态。"""

    def __init__(self, fact_module, mutate, *, times: int = 1) -> None:
        self.module = fact_module
        self.mutate = mutate
        self.times = times
        self.evaluations: list[str] = []
        self._original = fact_module._evaluate_owner_fact_kind
        self._original_signature = fact_module._owner_fact_signature_digest

    def __enter__(self):
        injector = self

        def evaluate(owner_home, deadlines):  # noqa: ANN001
            kind = injector._original(owner_home, deadlines)
            injector.evaluations.append(kind)
            if len(injector.evaluations) <= injector.times:
                injector.mutate()
            return kind

        self.module._evaluate_owner_fact_kind = evaluate
        return self

    def __exit__(self, *exc):
        self.module._evaluate_owner_fact_kind = self._original
        self.module._owner_fact_signature_digest = self._original_signature
        return False


def _cached_fact(fact_module, home: Path):
    return fact_module._OWNER_FACT_CACHE.get(str(home))


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda store_root: _write_wake(store_root, "race-wake"), id="new-wake"),
        pytest.param(
            lambda store_root: _write_policy(
                store_root, "race-policy", enabled=True, next_due_at=time.time() - 1
            ),
            id="new-policy",
        ),
    ],
)
def test_fact_cache_binds_kind_to_the_evaluated_snapshot(fact_cache, tmp_path, mutate) -> None:
    """判定期间新增 wake/policy: 结论必须落在新快照上,且绝不缓存未经验证的组合。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    store_root = _store_root(home)

    with _FactRaceInjector(fact_cache, lambda: mutate(store_root)) as injector:
        first = fact_cache._owner_fact_kind(home)

    assert first == "hard", "判定期间落盘的新事实必须被这一轮的结论看见"
    # 探测 1 次 + 窗口内判定至少 1 次,上界 3 次(检测到快照变化时才有界重判一次);禁止无界重试
    assert 2 <= len(injector.evaluations) <= 3
    entry = _cached_fact(fact_cache, home)
    assert entry is not None
    assert entry.kind == "hard"
    assert entry.signature_digest == fact_cache._owner_fact_signature_digest(home)[0]
    # 关键不变式:缓存的 (kind, digest) 必须与当前磁盘自洽(旧实现会缓存 (none, 新摘要))
    _assert_cached_kind_matches_its_snapshot(fact_cache, home)

    # 之后再调用必须继续命中同一个真实结论(缓存没有把 none 固化下来)。
    assert fact_cache._owner_fact_kind(home) == "hard"
    assert fact_cache._OWNER_FACT_STATS["hit"] >= 1
    _assert_cached_kind_matches_its_snapshot(fact_cache, home)


def test_fact_cache_never_caches_unverified_snapshot_under_continuous_writes(
    fact_cache, tmp_path
) -> None:
    """判定期间持续被改写: 有界重判后只返回结论、不写缓存,也不允许异常冒泡。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    store_root = _store_root(home)
    _write_wake(store_root, "churn")
    wake = store_root / "wake_queue" / "normal" / "churn.json"
    generation = 0

    def always_write() -> None:
        nonlocal generation
        generation += 1
        # 保持单条待办，隔离摘要竞态与多条待办触发的分页逻辑。
        write_json_file_atomic_unlocked(wake, {"status": "pending", "updated_at": generation})

    with _FactRaceInjector(fact_cache, always_write, times=99) as injector:
        kind = fact_cache._owner_fact_kind(home)

    assert kind == "hard"
    assert len(injector.evaluations) == 3, "无界重试是不允许的(探测 + 最多两次窗口内判定)"
    assert _cached_fact(fact_cache, home) is None
    assert fact_cache._OWNER_FACT_STATS["unstable"] >= 1
    # 不缓存只是"下次现读":静默后再调用必须给出正确结论。
    assert fact_cache._owner_fact_kind(home) == "hard"
    _assert_cached_kind_matches_its_snapshot(fact_cache, home)


def test_fact_cache_discovers_new_wake_within_one_call_under_concurrency(
    fact_cache, tmp_path
) -> None:
    """并发读者 + 真实写入者: 写入停止后下一次调用必须发现新 wake(陈旧上界 ≤1 次调用)。

    并发本身只证明"不崩";这里再叠加受控竞态注入,保证**至少一次**判定跨在快照变化上,
    否则旧实现可能整轮都没撞上竞态,用例退化成空转。
    """
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    store_root = _store_root(home)
    stop = threading.Event()
    errors: list[BaseException] = []
    observations: list[str] = []
    counter = {"n": 0}

    def write_one() -> None:
        counter["n"] += 1
        _write_wake(store_root, f"concurrent-{counter['n']}")
        _write_policy(store_root, f"p-{counter['n']}", enabled=True, next_due_at=time.time() - 1)

    def writer() -> None:
        try:
            for _ in range(40):
                if stop.is_set():
                    return
                write_one()
                time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover - 只用于把线程异常带回主线程
            errors.append(exc)

    def reader() -> None:
        try:
            for _ in range(200):
                if stop.is_set():
                    return
                observations.append(fact_cache._owner_fact_kind(home))
        except BaseException as exc:  # pragma: no cover - 同上
            errors.append(exc)

    with _FactRaceInjector(fact_cache, write_one, times=3):
        threads = [threading.Thread(target=writer), threading.Thread(target=reader)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        stop.set()

    assert errors == []
    assert observations, "读者线程必须真的跑过判定"
    # 写入者已停止:最多一次调用(可能撞上竞态而只返回不缓存)之后必须给出 hard。
    results = [fact_cache._owner_fact_kind(home) for _ in range(2)]
    assert results[-1] == "hard"
    assert "none" not in results[1:], f"新 wake 不得被陈旧结论压住: {results}"
    _assert_cached_kind_matches_its_snapshot(fact_cache, home)


# LLM: 缓存不变式(判据是"摘要相同 ⇒ 结论必须相同"):只要条目摘要等于当前磁盘摘要,
# 它的 kind 就必须等于当前现读结论。旧实现会在竞态下留下 (none, 新状态摘要) 组合,
# 这条断言因此能稳定判定"缓存是否绑定了一份真实存在过的快照"。
# 函数用途: 断言事实缓存里没有与当前磁盘自相矛盾的条目。
def _assert_cached_kind_matches_its_snapshot(fact_module, home: Path) -> None:
    entry = fact_module._OWNER_FACT_CACHE.get(str(home))
    if entry is None:
        return
    current_digest, _files = fact_module._owner_fact_signature_digest(home)
    if entry.signature_digest != current_digest:
        return
    live_kind = fact_module._evaluate_owner_fact_kind(home, [])
    assert entry.kind == live_kind, (
        f"缓存条目与当前磁盘状态矛盾: cached={entry.kind} live={live_kind}"
    )


def test_fact_cache_three_state_consistency(fact_cache, tmp_path) -> None:
    """三态一致:命中 / 清缓存 / 外部改写 的页面结论与"清缓存现读"逐个相等。

    这条用例同时证明缓存不是第二套权威:清掉缓存后的结论只由磁盘事实决定,不因缓存状态而变。
    """
    owners = tmp_path / "owners"
    quiet = _owner_home(owners, "u-quiet")
    hard = _owner_home(owners, "u-hard")
    _write_policy(_store_root(hard), "p", enabled=True, next_due_at=time.time() - 1)
    soft = _owner_home(owners, "u-soft")
    state_path = soft / "memory" / "curator" / "state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "schema_version": "my-agent.memory-curator-state.v1",
                "last_processed_message_id": "",
                "last_processed_audit_event_id": "",
                "per_thread_cursors": {},
                "last_run_at": "",
                "last_success_at": "",
                "last_failure_at": "",
                "last_failure_code": "",
                "active_lease": {},
                "processed_count": 0,
                "candidate_count": 0,
                "daily_event_count": 0,
                "config_revision": "",
                "pending_reasons": ["turn_threshold"],
                "pending_requested_at": "",
                "last_daily_finalize_date": "",
            }
        ),
        encoding="utf-8",
    )
    assert _store_root(quiet).is_dir()

    page_hit = _page(owners)  # 冷启动写入投影
    page_warm = _page(owners)  # 命中投影缓存
    fact_cache._OWNER_FACT_CACHE.clear()
    page_cleared = _page(owners)  # 清缓存后现读

    for page in (page_warm, page_cleared):
        assert page.owners == page_hit.owners
        assert page.hard_owners == page_hit.hard_owners
        assert page.soft_owners == page_hit.soft_owners
    assert [owner.owner_id for owner in page_hit.hard_owners] == ["u-hard"]
    assert [owner.owner_id for owner in page_hit.soft_owners] == ["u-soft"]

    # 外部改写:硬事实消失 + 新的 wake 出现在 quiet owner 上
    (_store_root(hard) / "progress_policies" / "p.json").unlink()
    _write_wake(_store_root(quiet), "sig-1")
    rewritten = _page(owners)
    fact_cache._OWNER_FACT_CACHE.clear()
    rewritten_live = _page(owners)

    assert rewritten.owners == rewritten_live.owners
    assert [owner.owner_id for owner in rewritten.hard_owners] == ["u-quiet"]
    assert [owner.owner_id for owner in rewritten.soft_owners] == ["u-soft"]


def test_fact_cache_is_bounded_and_signature_covers_read_paths(fact_cache, tmp_path) -> None:
    """条目上界 + 签名确实覆盖判定读到的路径(wake/policy/agents/账本/调度/策展/db)。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    names = {name for name, _payload in _owner_fact_signature(home)}
    assert {
        "store_roots",
        "agents",
        "task_links",
        "ledger:runs",
        "ledger:tasks",
        "audit",
        "memory/curator/state.json",
        "memory/candidates.jsonl",
        "memory_policy.json",
        "data/scheduler/store.json",
        "runtime_db",
        "runtime_db-wal",
    } <= names
    # 提交必写主库或 WAL；-shm 每次只读打开都会改写，签进去会让判定自己的读取作废刚得到的结论。
    assert "runtime_db-shm" not in names
    assert any(name.startswith("wake_normal:") for name in names)

    for index in range(_FACT_MAX_ENTRY_COUNT + 2):
        _owner_home(owners, f"u{index:05d}")
    discover_wake_pending_owners(owners)
    assert len(fact_cache._OWNER_FACT_CACHE) <= _FACT_MAX_ENTRY_COUNT


def test_fact_signature_digest_changes_on_every_relevant_edit(fact_cache, tmp_path) -> None:
    """签名摘要:新增/删除/改写四类事实文件都必须改变摘要(逐项对照,不靠结论反推)。"""
    owners = tmp_path / "owners"
    home = _owner_home(owners, "u1")
    baseline, files = _owner_fact_signature_digest(home)
    assert files >= 0

    def digest() -> str:
        return _owner_fact_signature_digest(home)[0]

    _write_wake(_store_root(home), "sig-1")
    after_wake = digest()
    assert after_wake != baseline

    _write_policy(_store_root(home), "p", enabled=True, next_due_at=time.time() - 1)
    after_policy = digest()
    assert after_policy != after_wake

    _write_subagent_run(home, "run-1", "PENDING")
    after_agent = digest()
    assert after_agent != after_policy

    _write_task_ledger(home, "task-1")
    after_ledger = digest()
    assert after_ledger != after_agent

    settled = home / "agents" / "run-1" / "state.json"
    settled.write_text(json.dumps({"run_id": "run-1", "status": "DONE"}), encoding="utf-8")
    assert digest() != after_ledger


def test_scheduler_read_paths_do_not_parse_inside_the_lock(tmp_path, monkeypatch) -> None:
    """GW-03 收尾: 只读路径不得在锁内读盘或全量解析(逐条插桩断言,不靠计时)。

    覆盖每个调度 tick 都会跑的 queued_runs,以及工具/诊断路径 list_jobs/get_job/
    active_runs_by_job/corruption_report。写路径(_mutation_scope)必须保持锁内读-改-写,不在本用例范围。
    """
    repository = _runtime_fixture(tmp_path)
    held = {"now": False}
    observed: list[tuple[str, bool]] = []
    lock_entries: list[int] = []
    real_lock = repository_module.locked_json_path
    real_probe = repository_module._probe_store_bytes
    real_load_bytes = SchedulerRepository._load_store_from_bytes_unlocked
    real_load_locked = SchedulerRepository._load_store_unlocked
    real_parse = SchedulerRepository._parse_run

    @contextlib.contextmanager
    def tracking_lock(path):
        with real_lock(path):
            lock_entries.append(1)
            held["now"] = True
            try:
                yield
            finally:
                held["now"] = False

    def probe(path, **kwargs):
        observed.append(("probe", held["now"]))
        return real_probe(path, **kwargs)

    def load_bytes(self, data):
        observed.append(("parse_store", held["now"]))
        return real_load_bytes(self, data)

    def load_locked(self):
        observed.append(("load_locked", held["now"]))
        return real_load_locked(self)

    def parse_run(self, raw, *, terminal=False):
        observed.append(("parse_run", held["now"]))
        return real_parse(self, raw, terminal=terminal)

    monkeypatch.setattr(repository_module, "locked_json_path", tracking_lock)
    monkeypatch.setattr(repository_module, "_probe_store_bytes", probe)
    monkeypatch.setattr(SchedulerRepository, "_load_store_from_bytes_unlocked", load_bytes)
    monkeypatch.setattr(SchedulerRepository, "_load_store_unlocked", load_locked)
    monkeypatch.setattr(SchedulerRepository, "_parse_run", parse_run)

    repository.queued_runs(limit=8)
    repository.active_runs_by_job()
    jobs, _errors = repository.list_jobs()
    assert jobs, "夹具必须至少有一个可读 job(否则 get_job 用例不成立)"
    repository.get_job(str(jobs[0]["job_id"]))
    repository.corruption_report()

    assert lock_entries == [], "只读路径不应创建写锁，写 CAS 仍由变更入口负责"
    assert ("parse_store", True) not in observed, "JSON 全量解析不得发生在持锁期间"
    assert ("load_locked", True) not in observed, "探针可用时不得在锁内做权威读取"
    assert not [name for name, locked in observed if name == "parse_run" and locked], (
        "逐 run 解析不得发生在持锁期间"
    )
    assert [name for name, _locked in observed].count("parse_run") > 0, "逐 run 解析必须真的发生过"


# be 复审 S3：后台 1 秒一拍，正常的长等待（子代理跑几个小时）不能每拍都全量重算后续工作事实、再开一次进程托管事务；
# 过了宽限期的存量 waiting，同一个 run 的后续工作判定最多 60 秒算一次，别的 run 不受影响。
def test_stale_waiting_follow_up_is_checked_at_most_once_a_minute_per_run(tmp_path, monkeypatch) -> None:
    from dataclasses import replace

    from agent_py_agent.agent.scheduler import active_run_closeout
    from agent_py_agent.tests.test_scheduler_waiting_deadlock import (
        GRACE,
        _finish,
        _lifecycle_wake,
        _setup,
    )

    monkeypatch.setattr(active_run_closeout, "_stale_checked_at", {})
    agent, store, thread, claim = _setup(tmp_path)
    _lifecycle_wake(store, thread, claim)
    _finish(agent, thread, claim, runtime_status="unfinished", runtime_reason="TOOL_OPERATION_OUTCOME_UNKNOWN")
    since = float(agent.scheduler_repository.get_active_run(claim.run_id)["waiting_since"])
    policy = agent.scheduler_service.follow_up
    calls: list[str] = []

    # 函数用途: 记录每次真正执行的后续工作判定，再交给原判定。
    def counting(query):
        calls.append(query.task_id)
        return policy.facts(query)

    monkeypatch.setattr(agent.scheduler_service, "follow_up", replace(policy, facts=counting))
    for offset in (0.0, 1.0, 30.0, 59.9):
        assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + GRACE + offset) is None
    assert calls == [claim.run_id]
    assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + GRACE + 60.0) is None
    assert calls == [claim.run_id, claim.run_id]
    # 宽限期内根本不算。
    assert agent.scheduler_service.reconcile_waiting_run(claim.run_id, now=since + GRACE - 1) is None
    assert len(calls) == 2

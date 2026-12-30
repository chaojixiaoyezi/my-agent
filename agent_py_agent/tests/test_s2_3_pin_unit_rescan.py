"""S2-3a：引用投影按单元重读、热单元、提交扫、跨周期单元复用与直接路径策略复核。"""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import write_private_json_file_atomic
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_store import retention_apply as apply
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store import retention_scan_budget as budgets
from agent_py_agent.agent.memory_store.candidate_models import CandidateObservation, MemoryScope
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
from agent_py_agent.agent.memory_store.retention import MemoryRetentionService
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionAction
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
OLD = "2024-01-01T00:00:00+00:00"
POLICY_CHANGED = "MEMORY_RETENTION_POLICY_CHANGED"


@pytest.fixture(autouse=True)
def _entry_budget_and_clean_registries(monkeypatch):
    # 只按条目/字节预算切片，不让机器速度决定切片边界；用例结束关闭本进程的全部投影与待办。
    monkeypatch.setattr(budgets, "time", SimpleNamespace(monotonic=lambda: 0.0))
    with kept_files.writable_process_scope(False):
        yield
    with scan._PIN_BUILDS_LOCK:
        builds = [*scan._PIN_BUILDS.values(), *scan._CURRENT_PIN_BUILDS.values(),
                  *getattr(scan, "_PARKED_PIN_BUILDS", {}).values()]
        for registry in (scan._PIN_BUILDS, scan._CURRENT_PIN_BUILDS, scan._EXECUTION_PLANS,
                         getattr(scan, "_PARKED_PIN_BUILDS", {})):
            registry.clear()
    for build in builds:
        build.close()


@pytest.fixture
def clock(monkeypatch):
    # 引用时钟默认比墙钟快60秒：来源一写完即"已沉降"，只剩代次变化决定结果；用例可冻结到精确时刻。
    state = SimpleNamespace(frozen=None)
    monkeypatch.setattr(scan.reference_pins, "time", SimpleNamespace(
        time_ns=lambda: state.frozen if state.frozen is not None else time.time_ns() + 60_000_000_000))
    return state


def _owner(root, *, threads=0, entries=128):
    home = ensure_my_agent_home(root / "home")
    service = MemoryRetentionService(home_paths=home, candidates=CandidateService(home.owner_memory_candidates_jsonl))
    service.config = SimpleNamespace(retention_scan_slice_entries=entries, retention_scan_slice_bytes=8 * 1024 * 1024,
                                     retention_scan_slice_ms=10_000)
    for index in range(threads):
        _thread(home, f"t{index:03d}")
    return home, service


def _threads_dir(home):
    return Path(home.owner_home_dir) / "conversations" / "threads"


# 线程按业务更新时间判定年龄；metadata.source_refs 是线程正文里的引用字段。
def _thread(home, thread_id, *, days=0, refs=(), atomic=True):
    path = _threads_dir(home) / f"{thread_id}.json"
    thread = ConversationThread(thread_id=thread_id, canonical_user_id="probe",
                                updated_at=(NOW - timedelta(days=days)).timestamp(), metadata={"source_refs": list(refs)})
    if atomic:
        write_private_json_file_atomic(path, thread.to_dict())
    else:
        path.write_text(json.dumps(thread.to_dict()), encoding="utf-8")
    return path


def _expired_cache(home, name="expired.bin", text="x"):
    path = Path(home.owner_cache_dir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (1, 1))
    return path


# 已过回收宽限的回收容器：清除前须核对完整引用视图（依赖pins的类别），但不依赖Curator事实。
def _expired_trash(home, name):
    source = _expired_cache(home, name, "{}\n")
    destination = Path(home.owner_trash_dir) / "retention" / "cache" / Path(name).stem
    moved = apply._trash_file(home=home, action=MemoryRetentionAction(
        action_id=f"fixture-{Path(name).stem}", category="cache", operation="trash_file", path=source,
        reason="expired cache fixture", destination=destination, source_fingerprint=scan.file_fingerprint(source),
        cutoff_timestamp=NOW.timestamp()), now=NOW - timedelta(days=60))
    assert moved.status == "trashed" and destination.exists()
    return destination


def _task(home, task_id, *, status="DONE", updated_at=OLD):
    root = Path(home.owner_tasks_dir) / "2026-01-01" / task_id
    state = root / "work" / "state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"task_id": task_id, "status": status, "updated_at": updated_at}), encoding="utf-8")
    return root


def _set_policy(home, **updates):
    path = Path(home.owner_retention_json)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload.update(updates)
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


def test_owner_reference_lookup_resumes_and_uses_the_exact_owner_root(tmp_path, clock):
    home, _ = _owner(tmp_path)
    _thread(home, "protected", refs=("protected-record",))
    root = home.owner_home_dir

    for index in range(128):
        budget = budgets.RetentionScanBudget(max_entries=8, max_bytes=8 * 1024 * 1024, deadline=1)
        try:
            refs = scan.owner_protected_ref_ids(root, NOW.timestamp(), scan_budget=budget)
        except OSError as exc:
            assert "MEMORY_RETENTION_PIN_SCAN_PENDING" in str(exc)
            continue
        assert index > 0
        assert "protected-record" in refs
        break
    else:
        pytest.fail("owner 引用扫描未能按原预算续完")

    missing = tmp_path / "missing-owner"
    with pytest.raises(OSError, match="MEMORY_RETENTION_POLICY_MISSING"):
        scan.owner_protected_ref_ids(missing, NOW.timestamp())
    assert not missing.exists()


# 投影每次打开该来源前都先推进其mtime：该单元每次读取尝试都必然撞上代次变化；同时按路径计数打开次数。
def _churn_on_open(monkeypatch, path):
    original = scan._fingerprint_source
    state = SimpleNamespace(on=True, opens=Counter(), bump=time.time_ns())

    def opened(target):
        state.opens[Path(target)] += 1
        if state.on and Path(target) == path:
            state.bump = max(state.bump + 1_000_000, time.time_ns())
            os.utime(path, ns=(state.bump, state.bump))
        return original(target)

    monkeypatch.setattr(scan, "_fingerprint_source", opened)
    return state


def _tick(service, *, now=NOW):
    report = service.apply(now=now)
    progress = report.scan_cursor.get(scan._PIN_CURSOR_KEY, {})
    # 单元来源变化只让该单元重读；整份重启只留给全局前奏（owner清单、工作区、策略）。
    assert progress.get("phase") != "restart_required", progress
    return report, progress


def _ticks_to_settle(service, *, now=NOW):
    for tick in range(1, 257):
        report, _ = _tick(service, now=now)
        if not report.scan_partial:
            return tick
    pytest.fail("quiet owner did not settle")


def _settled_plan(service):
    cursor = {}
    for _ in range(64):
        plan = service.plan(now=NOW, scan_budget=budgets.RetentionScanBudget.default(), scan_cursor=cursor)
        cursor = plan.scan_cursor
        if not plan.scan_partial:
            return plan
    pytest.fail("quiet owner did not finish planning")


# 周期未结束时单元在规划构建器里，结束后随发布移交执行端。
def _unit_state(home, key):
    owner = Path(home.owner_home_dir)
    with scan._PIN_BUILDS_LOCK:
        projection = scan._PIN_BUILDS.get(owner) or scan._CURRENT_PIN_BUILDS[owner]
        return projection.units[key].state


# (a1) 一个线程每次读取都在变：三次失败后转热，只按元数据探测；其余类别照常推进，依赖引用的删除暂停。
def test_churning_thread_goes_hot_while_other_categories_keep_deleting(tmp_path, monkeypatch, clock):
    quiet_home, quiet = _owner(tmp_path / "quiet", threads=8)
    _thread(quiet_home, "old-1", days=400)
    _expired_cache(quiet_home)
    quiet_ticks = _ticks_to_settle(quiet)

    home, service = _owner(tmp_path / "churn", threads=8)
    expired = _thread(home, "old-1", days=400)
    cache = _expired_cache(home)
    churning = _threads_dir(home) / "t000.json"
    churn = _churn_on_open(monkeypatch, churning)
    for _ in range(2 * quiet_ticks):
        report, progress = _tick(service)
        if not cache.exists():
            break
    assert not cache.exists(), "one churning pin source must not stop non-pin categories"
    assert (progress["phase"], progress["hot"], progress["stale"], progress["changed"]) == ("hot", 1, 0, "thread")
    assert report.scan_partial and expired.exists()
    for _ in range(4):
        report, progress = _tick(service)
        assert progress["phase"] == "hot" and expired.exists()
    # 热单元不再整份重读：只有三次失败尝试真正打开过它；其他线程至多读取一次加首次发布前核验一次。
    assert churn.opens[churning] == 3
    others = [path for path in _threads_dir(home).glob("t*.json") if path != churning]
    assert others and max(churn.opens[path] for path in others) <= 2


# (a2) 每拍原子改写一个线程（换inode、目录随之变化）：只重读变化单元，投影不整份重启；冷来源核验不再跨切片，
# 引用视图照常完整发布，依赖引用的过期会话与不依赖引用的类别都照常回收。
def test_directory_rename_churn_never_restarts_the_whole_projection(tmp_path, monkeypatch, clock):
    quiet_home, quiet = _owner(tmp_path / "quiet", threads=20, entries=16)
    _thread(quiet_home, "old-1", days=400)
    _expired_cache(quiet_home)
    quiet_ticks = _ticks_to_settle(quiet)

    home, service = _owner(tmp_path / "churn", threads=20, entries=16)
    expired = _thread(home, "old-1", days=400)
    cache = _expired_cache(home)
    for tick in range(2 * quiet_ticks):
        _thread(home, "t000", refs=(f"revision-{tick}",))
        report, progress = _tick(service)
        if not cache.exists() and not expired.exists():
            break
    assert not cache.exists(), "directory churn must not stop non-pin categories"
    assert not expired.exists(), "directory churn must not stop pin-dependent categories"


# (a3) 待续执行动作在单元转热后不可能通过：丢弃待办，让重新规划继续推进不依赖引用的类别。
def test_hot_unit_drops_pending_pin_actions_so_replanning_continues(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=1)
    churning = _threads_dir(home) / "t000.json"
    expired = [_thread(home, f"old-{index}", days=400) for index in range(3)]
    monkeypatch.setattr(budgets.RetentionScanBudget, "default",
                        classmethod(lambda cls, config=None: cls(2, 1024 * 1024, float("inf"))))
    for _ in range(256):
        report = service.apply(now=NOW)
        if scan._EXECUTION_CURSOR_KEY in report.scan_cursor:
            break
    else:
        pytest.fail("fixture never left a pending pin action")
    assert any(action.status == "not_started" for action in report.actions)
    assert all(path.exists() for path in expired)

    churn = _churn_on_open(monkeypatch, churning)
    _thread(home, "t000", refs=("old-0",), atomic=False)
    cache = _expired_cache(home)
    for _ in range(256):
        report, progress = _tick(service)
        if not cache.exists():
            break
    else:
        pytest.fail("pending pin actions kept blocking replanning while a unit was hot")
    assert progress["hot"] == 1 and _unit_state(home, ("thread", churning)) == "hot"
    # S2-3h：执行端复核的是规划端共享的同一投影，首次失效可由stat代次检出（不打开正文）也计一次尝试；
    #   转热后不再打开它，打开次数不超过转热所需尝试数。
    assert 1 <= churn.opens[churning] <= scan._PIN_UNIT_HOT_ATTEMPT_COUNT
    assert all(path.exists() for path in expired)


# 共用场景：静默期留下一份删除两条过期线程的旧计划；随后t000改为引用old-1并持续改写，转热后再追加old-2。
#   t000最后一次成功读取不含任一引用，两条线程只靠"热单元使视图不完整"保护。
def _hot_reference_owner(tmp_path, monkeypatch):
    home, service = _owner(tmp_path, threads=4)
    churning = _threads_dir(home) / "t000.json"
    old1 = _thread(home, "old-1", days=400)
    old2 = _thread(home, "old-2", days=400)
    plan = _settled_plan(service)
    assert {action.path for action in plan.actions if action.category == "conversation"} == {old1, old2}

    _thread(home, "t000", refs=("old-1",), atomic=False)
    churn = _churn_on_open(monkeypatch, churning)
    cache = _expired_cache(home)
    for _ in range(16):
        report, progress = _tick(service)
        if progress.get("phase") == "hot" and not cache.exists():
            break
    else:
        pytest.fail("churning thread never went hot")
    assert (progress["hot"], progress["changed"]) == (1, "thread")
    assert old1.exists() and old2.exists()
    _thread(home, "t000", refs=("old-1", "old-2"), atomic=False)
    return SimpleNamespace(home=home, service=service, plan=plan, old1=old1, old2=old2, churning=churning,
                           churn=churn)


# (b) 热来源的引用（含最后一次读取之后才追加的）在规划、执行和外部通道上都不得删除。
def test_hot_references_and_post_read_additions_are_never_deleted(tmp_path, monkeypatch, clock):
    case = _hot_reference_owner(tmp_path, monkeypatch)
    for _ in range(8):
        report, progress = _tick(case.service)
        assert progress["phase"] == "hot" and report.scan_partial
        assert not [action for action in report.actions if action.category == "conversation"]
    assert case.old1.exists() and case.old2.exists()
    for _ in range(4):
        errors = []
        pins, complete = scan.current_retention_pins(case.home, (), errors, now=NOW)
        assert not complete and not pins.complete and not errors
    with pytest.raises(OSError, match="MEMORY_RETENTION_PIN_SOURCE_UNREADABLE"):
        scan.owner_protected_ref_ids(Path(case.home.owner_home_dir), NOW.timestamp())
    report = apply.execute_retention_plan(home=case.home, candidates=case.service.candidates, plan=case.plan,
                                          now=NOW, allowed_external_roots=case.service.conversation_roots)
    assert [action.status for action in report.actions if action.category == "conversation"] == ["not_started"]
    assert not [action for action in report.actions if action.status in {"trashed", "deleted"}]
    assert case.old1.exists() and case.old2.exists()


# (c) 热单元全部监视路径静默满阈值才回到重读：阈值前1秒仍热，阈值后1秒重读，按最新正文放行/保护。
def test_quiet_hot_unit_decays_and_is_reread(tmp_path, monkeypatch, clock):
    case = _hot_reference_owner(tmp_path, monkeypatch)
    case.churn.on = False
    _thread(case.home, "t000", refs=("old-2",), atomic=False)
    info = case.churning.stat()
    newest = max(info.st_mtime_ns, info.st_ctime_ns)
    quiet = scan._PIN_UNIT_HOT_QUIET_SECONDS * 1_000_000_000
    clock.frozen = newest + quiet - 1_000_000_000
    report, progress = _tick(case.service)
    assert (progress["phase"], progress["hot"]) == ("hot", 1) and case.old1.exists()
    clock.frozen = newest + quiet + 1_000_000_000
    for _ in range(32):
        report, progress = _tick(case.service)
        if not report.scan_partial:
            break
    else:
        pytest.fail(f"decayed unit did not converge: {progress}")
    assert not case.old1.exists() and case.old2.exists()


# (e1) 规划后才写入的法律保留：直接执行路径在候选阶段与首个动作前即停，零删除。
def test_legal_hold_written_after_planning_stops_the_direct_executor(tmp_path, clock):
    home, service = _owner(tmp_path, threads=2)
    expired = _thread(home, "old-1", days=400)
    cache = _expired_cache(home)
    plan = _settled_plan(service)
    assert {expired, cache} <= {action.path for action in plan.actions}
    _set_policy(home, legal_hold=True)
    report = apply.execute_retention_plan(home=home, candidates=service.candidates, plan=plan, now=NOW,
                                          allowed_external_roots=service.conversation_roots)
    assert expired.exists() and cache.exists()
    assert report.actions and all(action.status == "not_started" and action.reason.startswith(POLICY_CHANGED)
                                  for action in report.actions)
    assert report.scan_partial


# (e2) 第一个动作之后才写入的法律保留：剩余动作全部不开始。
def test_legal_hold_written_mid_execution_stops_the_remaining_actions(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=2)
    caches = [_expired_cache(home, f"expired-{index}.bin") for index in range(3)]
    expired = _thread(home, "old-1", days=400)
    plan = _settled_plan(service)
    assert {*caches, expired} <= {action.path for action in plan.actions}
    original, executed = apply._apply_action, []

    def first_then_hold(**kwargs):
        result = original(**kwargs)
        executed.append(result)
        if len(executed) == 1:
            _set_policy(home, legal_hold=True)
        return result

    monkeypatch.setattr(apply, "_apply_action", first_then_hold)
    report = apply.execute_retention_plan(home=home, candidates=service.candidates, plan=plan, now=NOW,
                                          allowed_external_roots=service.conversation_roots)
    assert len(executed) == 1
    stopped = [action for action in report.actions if action.status == "not_started"]
    assert len(stopped) == 1 and stopped[0].reason.startswith(POLICY_CHANGED) and report.scan_partial
    remaining = [path for path in (*caches, expired) if path != executed[0].path]
    assert len(remaining) == 3 and all(path.exists() for path in remaining)


# (e4, 双轨审查 D-P1-6) 法律保留让直接执行路径停下后，tmp/cache 的过期空目录清扫同样不做：规划后、首个动作后、
#   最后一个动作后（清扫之前）写入法律保留，三种时机下过期空目录都保留，本轮记 partial。
@pytest.mark.parametrize("when", ["before", "after_first", "after_last"])
def test_legal_hold_also_stops_the_ephemeral_directory_sweep(tmp_path, monkeypatch, clock, when):
    home, service = _owner(tmp_path, threads=2)
    caches = [_expired_cache(home, f"expired-{index}.bin") for index in range(2)]
    empties = [Path(root) / "stale-empty" for root in (home.owner_tmp_dir, home.owner_cache_dir)]
    for path in empties:
        path.mkdir(parents=True, exist_ok=True)
        os.utime(path, (1, 1))
    plan = _settled_plan(service)
    assert set(caches) <= {action.path for action in plan.actions}
    planned = sum(action.operation != "candidate_delete" for action in plan.actions)
    original, executed = apply._apply_action, []

    def hold_at(**kwargs):
        result = original(**kwargs)
        executed.append(result)
        if len(executed) == (1 if when == "after_first" else planned if when == "after_last" else 0):
            _set_policy(home, legal_hold=True)
        return result

    if when == "before":
        _set_policy(home, legal_hold=True)
    monkeypatch.setattr(apply, "_apply_action", hold_at)
    report = apply.execute_retention_plan(home=home, candidates=service.candidates, plan=plan, now=NOW,
                                          allowed_external_roots=service.conversation_roots)
    assert all(path.is_dir() for path in empties) and report.scan_partial


# (e3) 规划后才加入legal_hold_task_ids的任务：执行端不删除。
def test_task_put_on_legal_hold_after_planning_is_kept(tmp_path, clock):
    home, service = _owner(tmp_path, threads=1)
    task = _task(home, "held-later")
    plan = _settled_plan(service)
    assert any(action.category == "completed_task" and action.path == task for action in plan.actions)
    _set_policy(home, legal_hold_task_ids=["held-later"])
    report = apply.execute_retention_plan(home=home, candidates=service.candidates, plan=plan, now=NOW,
                                          allowed_external_roots=service.conversation_roots)
    assert (task / "work" / "state.json").exists()
    assert not [action for action in report.actions if action.path == task and action.status != "not_started"]
    assert all(action.reason.startswith(POLICY_CHANGED) for action in report.actions
               if action.status == "not_started")


# (e4) 已有待续执行动作，随后写入法律保留：下一拍什么都不执行（既有防线，回归守护）。
def test_pending_plan_executes_nothing_after_a_new_legal_hold(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=1)
    expired = [_thread(home, f"old-{index}", days=400) for index in range(3)]
    monkeypatch.setattr(budgets.RetentionScanBudget, "default",
                        classmethod(lambda cls, config=None: cls(2, 1024 * 1024, float("inf"))))
    for _ in range(256):
        report = service.apply(now=NOW)
        if scan._EXECUTION_CURSOR_KEY in report.scan_cursor:
            break
    else:
        pytest.fail("fixture never left a pending pin action")
    assert all(path.exists() for path in expired)
    _set_policy(home, legal_hold=True)
    report = service.apply(now=NOW)
    assert report.legal_hold and report.actions == ()
    assert all(path.exists() for path in expired)


# (f) 同一核验pass跨多次调用：某来源在前一片已核过后才变化，发布前同调用的提交扫必须发现并重读它。
# 冷且已核的来源只stat、不计量，不再让核验跨片：先原地改写目标，使它重读后走一次计量的字节复核；
# 复核完成后插入一次暂停，代表其后来源的复核（热组、超上限目录、首次复核）仍可能跨片。
def test_change_after_its_verify_slice_is_caught_before_publication(tmp_path, monkeypatch, clock):
    home, _ = _owner(tmp_path)
    for index in range(20):
        _thread(home, f"t{index:03d}", refs=(f"ref-{index:03d}",))
    target = _threads_dir(home) / "t005.json"
    roots = (Path(home.owner_home_dir) / "conversations",)

    def budget(entries):
        return budgets.RetentionScanBudget(entries, 8 * 1024 * 1024, float("inf"))

    pins, complete = scan.current_retention_pins(home, roots, [], now=NOW, scan_budget=budget(1_000_000))
    assert complete and "ref-005" in pins.ids
    _thread(home, "t005", refs=("ref-005b",), atomic=False)
    original, state = scan._PinProjection._verify_source, SimpleNamespace(checked=False, written=False)

    def traced(self, path):
        yield from original(self, path)
        if path == target and self.phase == "verify" and not state.checked:
            state.checked = True
            yield 1

    monkeypatch.setattr(scan._PinProjection, "_verify_source", traced)
    for _ in range(10_000):
        errors = []
        pins, complete = scan.current_retention_pins(home, roots, errors, now=NOW, scan_budget=budget(1))
        assert not errors
        if complete:
            break
        if state.checked and not state.written:
            _thread(home, "t005", refs=("ref-new",), atomic=False)
            state.written = True
    else:
        pytest.fail("verification never finished")
    assert state.written, "fixture must rewrite t005 after the slice that verified it"
    assert "ref-new" in pins.ids and "ref-005b" not in pins.ids


# 线程正文改写成超过解析递归上限的深嵌套 JSON：读取抛 RecursionError，不在引用投影的已知异常里。
def _poison(home, thread_id):
    path = _threads_dir(home) / f"{thread_id}.json"
    text = json.dumps(json.loads(path.read_text(encoding="utf-8")))
    path.write_text(text[:-1] + ', "deep": ' + "[" * 100_000 + "]" * 100_000 + "}", encoding="utf-8")


# (f2) 复核途中单元重读被未列出的异常打断：生成器已死，后续调用不得把上一次发布的结果当完整视图再发布。
def test_settle_that_dies_never_republishes_the_old_pins(tmp_path, clock):
    home, _ = _owner(tmp_path)
    for index in range(4):
        _thread(home, f"t{index:03d}", refs=(f"ref-{index:03d}",))
    roots = (Path(home.owner_home_dir) / "conversations",)
    budget = budgets.RetentionScanBudget(1_000_000, 8 * 1024 * 1024, float("inf"))
    pins, complete = scan.current_retention_pins(home, roots, [], now=NOW, scan_budget=budget)
    assert complete and "ref-001" in pins.ids
    _thread(home, "t900", refs=("ref-new",))
    _poison(home, "t001")
    for _ in range(4):
        try:
            pins, complete = scan.current_retention_pins(home, roots, [], now=NOW, scan_budget=budget)
        except RecursionError:
            continue
        assert not complete, "a dead verify republished the previous pins as complete"
    _thread(home, "t001", refs=("ref-001",))
    pins, complete = scan.current_retention_pins(home, roots, [], now=NOW, scan_budget=budget)
    assert complete and {"ref-001", "ref-new"} <= set(pins.ids)


# (f3) 同一场景走执行器：被新线程引用的回收容器不能因为复核死掉而被清除。
def test_executor_keeps_referenced_trash_when_a_reread_dies(tmp_path, clock):
    home, service = _owner(tmp_path, threads=4)
    first, second = _expired_trash(home, "old-00.bin"), _expired_trash(home, "old-01.bin")
    plan = _settled_plan(service)
    assert {first, second} <= {action.path for action in plan.actions
                               if action.category == "trash" and action.operation == "delete_tree"}
    _thread(home, "t900", refs=(str(Path(home.owner_cache_dir) / "old-01.bin"),))
    _poison(home, "t001")
    report = apply.execute_retention_plan(home=home, candidates=service.candidates, plan=plan, now=NOW,
                                          allowed_external_roots=service.conversation_roots, config=service.config)
    assert second.exists()
    assert all(action.status != "deleted" for action in report.actions if action.path == second)


# (g) Curator依赖来源持续变化：只关curator_complete，只挡会话删除；其他依赖引用的类别照常推进。
def test_hot_curator_dependencies_block_only_conversation_deletion(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=2)
    expired = _thread(home, "old-1", days=400)
    trash = _expired_trash(home, "old-cache.jsonl")
    journal = Path(home.owner_data_dir) / "retention" / "retired_threads.jsonl"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text("", encoding="utf-8")
    original = scan._PinProjection._curator_dependencies

    # 依赖读完后其来源又被写入：本次依赖读取作废（模拟持续追加的依赖账）。
    def racing(self, pins, state_path, state):
        yield from original(self, pins, state_path, state)
        os.utime(journal)
        raise scan._PinReadChanged(11, "pin source changed while reading", str(journal))

    monkeypatch.setattr(scan._PinProjection, "_curator_dependencies", racing)
    for _ in range(32):
        report, progress = _tick(service)
        if not trash.exists():
            break
    else:
        pytest.fail("curator dependency churn stopped non-conversation pin categories")
    assert (progress["phase"], progress["changed"]) == ("hot", "curator_deps")
    assert expired.exists()
    pins, complete = scan.current_retention_pins(home, (), [], now=NOW)
    assert complete and pins.complete and not pins.curator_complete


# (h) 候选账单元未决/转热时不发布任何候选删除动作；其他类别照常推进。
def test_hot_candidates_publish_no_candidate_actions(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=2)
    candidates = service.candidates
    row = candidates.observe(CandidateObservation(candidate_type="lesson", content="old", subject_key="test.old",
                                                  scope=MemoryScope("personal", "personal"), origin="model_inferred",
                                                  promotion_target="lesson"))
    candidates.path.write_text(json.dumps(replace(row, updated_at="2020-01-01T00:00:00+00:00",
                                                  last_observed_at="2020-01-01T00:00:00+00:00").to_record()) + "\n")
    plan = _settled_plan(service)
    assert [action.operation for action in plan.actions] == ["candidate_delete"]

    path = Path(candidates.path)
    churn = _churn_on_open(monkeypatch, path)
    os.utime(path, ns=(churn.bump, churn.bump))
    cache = _expired_cache(home)
    for _ in range(32):
        report, progress = _tick(service)
        assert not [action for action in report.actions if action.operation == "candidate_delete"]
        if not cache.exists():
            break
    else:
        pytest.fail("candidate churn stopped non-pin categories")
    assert (progress["phase"], progress["changed"]) == ("hot", "candidates")
    assert row.candidate_id in path.read_text(encoding="utf-8")


# (i) 策略属于全局前奏：读取中策略变化仍整份重启（回归守护，不能被单元化放宽）。
def test_policy_change_still_restarts_the_whole_projection(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=2)
    policy = Path(home.owner_retention_json)
    original, fired = scan._PinProjection._read, []

    def read(self, path):
        if path == policy and not fired:
            fired.append(path)
            _set_policy(home, cache_days=31)
        return (yield from original(self, path))

    monkeypatch.setattr(scan._PinProjection, "_read", read)
    report = service.apply(now=NOW)
    progress = report.scan_cursor[scan._PIN_CURSOR_KEY]
    assert fired and progress["phase"] == "restart_required"
    assert progress["change"]["source"] == "retention.json" and report.scan_partial


def _count_opens(monkeypatch):
    original, opens = scan._fingerprint_source, Counter()

    def opened(target):
        opens[Path(target)] += 1
        return original(target)

    monkeypatch.setattr(scan, "_fingerprint_source", opened)
    return opens


# (j) 新规划周期沿用上次发布已证实的单元：只重读真正变化的线程。
def test_next_cycle_rereads_only_the_changed_thread(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=8)
    _ticks_to_settle(service)
    opens = _count_opens(monkeypatch)
    changed = _thread(home, "t003", refs=("ref-new",), atomic=False)
    _ticks_to_settle(service)
    assert opens[changed] >= 1
    assert {path: opens[path] for path in _threads_dir(home).glob("*.json") if path != changed and opens[path]} == {}
    pins, complete = scan.current_retention_pins(home, (), [], now=NOW)
    assert complete and "ref-new" in pins.ids


# (k) 正式记忆与候选按日刷新。借用运行库的单元每轮重读，稳定的旧任务与线程继续沿用。
def test_time_dependent_units_refresh_after_a_day(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=2)
    memory = JsonlMemory(home.owner_memory_long_term_jsonl)
    memory.add("user", "fact", attributes={"source_refs": ["evidence"]})
    state = _task(home, "running-task", status="RUNNING", updated_at=NOW.isoformat()) / "work" / "state.json"
    run_state = Path(home.owner_home_dir) / "runs" / "2026-01-01" / "live-run" / "work" / "state.json"
    write_private_json_file_atomic(run_state, {"task_id": "live-task", "run_id": "live-run",
                                               "status": "RUNNING", "updated_at": NOW.isoformat()})
    _ticks_to_settle(service)
    opens = _count_opens(monkeypatch)
    _ticks_to_settle(service, now=NOW + timedelta(hours=12))
    assert (opens[Path(memory.path)], opens[state]) == (0, 0)
    assert opens[run_state] >= 1
    opens.clear()
    _ticks_to_settle(service, now=NOW + timedelta(days=1, seconds=1))
    assert opens[Path(memory.path)] >= 1 and opens[run_state] >= 1
    assert opens[state] == 0
    assert not [path for path in _threads_dir(home).glob("*.json") if opens[path]]


def _listing_steps(projection, path):
    stream, steps = projection._listing(path), []
    while True:
        try:
            steps.append(next(stream))
        except StopIteration as stop:
            return steps, stop.value


# S2-3c：同步上限内的目录单元一次列完只计一个条目，超出上限的成员恢复逐个计量。
def test_directory_unit_within_the_sync_bound_is_listed_in_one_budget_step(tmp_path, monkeypatch, clock):
    home, _ = _owner(tmp_path, threads=40)
    budget = budgets.RetentionScanBudget(1_000_000, 8 * 1024 * 1024, float("inf"))
    assert scan.current_retention_pins(home, (), [], now=NOW, scan_budget=budget)[1]
    with scan._PIN_BUILDS_LOCK:
        projection = scan._CURRENT_PIN_BUILDS[Path(home.owner_home_dir)]
    projection.budget = budgets.RetentionScanBudget(4, 8 * 1024 * 1024, float("inf"))
    steps, members = _listing_steps(projection, _threads_dir(home))
    assert steps == [1] and len(members) == 40
    monkeypatch.setattr(scan, "_PIN_DIRECTORY_SYNC_LIST_MEMBERS", 10)
    steps, members = _listing_steps(projection, _threads_dir(home))
    assert len(steps) >= 40 - 10 and len(members) == 40


# S2-3c：名字很多（含非线程侧车目录）的线程目录不再按剩余预算缩页逐页计量；
#   每拍原子改写其中一个线程时，每拍仍完成一次完整发布，依赖引用的删除照常推进。
def test_busy_directory_relisting_fits_in_every_tick(tmp_path, clock):
    home, service = _owner(tmp_path, threads=8)
    for index in range(400):
        (_threads_dir(home) / f"side-{index:04d}").mkdir()
    expired = _thread(home, "old-1", days=400)
    cache = _expired_cache(home)
    for tick in range(8):
        _thread(home, "t000", refs=(f"revision-{tick}",))
        report, progress = _tick(service)
        assert not report.scan_partial and not progress, progress
    assert not expired.exists() and not cache.exists()


# (d1, S2-3b) 槽位已满时按时间片轮转：长首建owner用满时间片后被停放，短owner在"时间片+自身片数+2"拍内完成；
#   长owner带同一令牌续跑并完成，结束时至多一个构建器且无停放。
def test_full_slots_rotate_by_quantum_and_the_parked_build_resumes(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(scan, "_pin_capacity", lambda: 1)
    _, alone = _owner(tmp_path / "alone", threads=2, entries=16)
    short_ticks = _ticks_to_settle(alone)
    _, long_service = _owner(tmp_path / "long", threads=120, entries=16)
    _, short_service = _owner(tmp_path / "short", threads=2, entries=16)
    report, progress = _tick(long_service)
    token = progress["token"]
    quantum = scan._PIN_SLOT_QUANTUM_SLICE_COUNT
    for tick in range(1, 512):
        report, _ = _tick(short_service)
        if not report.scan_partial:
            break
        long_report, long_progress = _tick(long_service)
        assert long_report.scan_partial and long_progress["token"] == token
    else:
        pytest.fail("short owner never got a slot")
    assert tick <= quantum + short_ticks + 2, (tick, short_ticks)
    for _ in range(512):
        long_report, long_progress = _tick(long_service)
        if not long_report.scan_partial:
            break
        assert long_progress["token"] == token
    else:
        pytest.fail("parked build did not resume to completion")
    with scan._PIN_BUILDS_LOCK:
        assert len(scan._PIN_BUILDS) <= 1 and not scan._PARKED_PIN_BUILDS


# (d2) 热owner每个周期都发布并交还槽位，不会独占唯一槽位（回归守护）。
def test_hot_owner_releases_its_slot_every_cycle(tmp_path, monkeypatch, clock):
    monkeypatch.setattr(scan, "_pin_capacity", lambda: 1)
    _, alone = _owner(tmp_path / "alone", threads=2)
    short_ticks = _ticks_to_settle(alone)
    hot_home, hot_service = _owner(tmp_path / "hot", threads=8)
    _churn_on_open(monkeypatch, _threads_dir(hot_home) / "t000.json")
    _, short_service = _owner(tmp_path / "short", threads=2)
    for tick in range(1, 64):
        _tick(hot_service)
        report, _ = _tick(short_service)
        if not report.scan_partial:
            break
    else:
        pytest.fail("hot owner kept the only slot")
    assert tick <= short_ticks + 2, (tick, short_ticks)


# S2-3d：100个年轻线程让一次全量核验几乎用满一片条目预算；12个已过宽限的缓存回收容器只依赖完整引用视图。
def _batch_owner(tmp_path):
    home, service = _owner(tmp_path, threads=100)
    containers = [_expired_trash(home, f"old-{index:02d}.bin") for index in range(12)]
    return home, service, containers


# 包装容器清除：每次清除后调用after(序号)，在同一执行调用的下一动作之前注入变化。
def _on_purge(monkeypatch, after):
    original, purged = apply._delete_tree, []

    def purge(action, **kwargs):
        result = original(action, **kwargs)
        purged.append(result.status)
        after(len(purged))
        return result

    monkeypatch.setattr(apply, "_delete_tree", purge)
    return purged


# 推进到第一次清除发生的那一调用，返回该调用的回执。
def _tick_until_first_purge(service, purged):
    for _ in range(64):
        report, _ = _tick(service)
        if purged:
            return report
    pytest.fail("no container was purged")


# (x1, S2-3d) 每个执行调用只做一次全量核验加提交扫：发布后同批其余依赖pins的清除只做stat提交扫，
#   一个调用清除多个容器，全量核验次数不随动作数增长。
def test_one_full_verify_per_apply_call_covers_several_deletions(tmp_path, monkeypatch, clock):
    _home, service, containers = _batch_owner(tmp_path)
    original, verifies = scan._PinProjection._verify, []

    def counted(projection):
        verifies.append(projection)
        return original(projection)

    monkeypatch.setattr(scan._PinProjection, "_verify", counted)
    calls = []
    for _ in range(64):
        verifies.clear()
        report, _ = _tick(service)
        calls.append((sum(action.category == "trash" and action.status == "deleted" for action in report.actions),
                      len(verifies)))
        if not any(path.exists() for path in containers):
            break
    assert not any(path.exists() for path in containers)
    most, verified = max(calls)
    assert most >= 2 and verified <= 1, calls


# (x2, S2-3d) 两次批内删除之间来源变化：下一动作删除前的stat提交扫发现失配即停批，下一调用全量核验读到新引用（守护）。
def test_source_change_between_batched_deletions_stops_the_batch(tmp_path, monkeypatch, clock):
    home, service, containers = _batch_owner(tmp_path)
    purged = _on_purge(monkeypatch, lambda count: count == 1 and _thread(home, "t050", refs=("ref-new",)))
    report = _tick_until_first_purge(service, purged)
    assert purged == ["deleted"]
    stopped = [action for action in report.actions if action.status == "not_started"]
    assert stopped and stopped[0].category == "trash" and report.scan_partial
    for _ in range(64):
        report, _ = _tick(service)
        if not any(path.exists() for path in containers):
            break
    assert not any(path.exists() for path in containers)
    errors = []
    pins, complete = scan.current_retention_pins(home, service.conversation_roots, errors, now=NOW)
    assert complete and not errors and "ref-new" in pins.ids


# (x3, S2-3d) 发布时尚未沉降、只在发布那次核过正文的来源，批内转为沉降后stat虽不变也须先补一次正文复核，
#   故本批停下由下一调用全量核验（守护）。
def test_source_settling_mid_batch_stops_the_batch(tmp_path, monkeypatch, clock):
    home, service, containers = _batch_owner(tmp_path)
    inode = (_threads_dir(home) / "t050.json").stat().st_ino
    state = SimpleNamespace(settled=False)
    original = scan.reference_pins._is_settled
    monkeypatch.setattr(scan.reference_pins, "_is_settled",
                        lambda stamp: original(stamp) and (stamp[1] != inode or state.settled))
    purged = _on_purge(monkeypatch, lambda count: setattr(state, "settled", True))
    report = _tick_until_first_purge(service, purged)
    assert purged == ["deleted"]
    assert [action.category for action in report.actions if action.status == "not_started"][:1] == ["trash"]
    for _ in range(64):
        report, _ = _tick(service)
        if not any(path.exists() for path in containers):
            break
    assert not any(path.exists() for path in containers)


# (x4, S2-3d) 本调用的时间上界一到批即停，不再做提交扫或删除；剩余动作留给下一调用（守护）。
def test_batch_stops_at_the_call_deadline(tmp_path, monkeypatch, clock):
    _home, service, containers = _batch_owner(tmp_path)
    clock_now = SimpleNamespace(value=0.0)
    monkeypatch.setattr(budgets, "time", SimpleNamespace(monotonic=lambda: clock_now.value))
    purged = _on_purge(monkeypatch, lambda count: count == 1 and setattr(clock_now, "value", 3600.0))
    report = _tick_until_first_purge(service, purged)
    assert purged == ["deleted"]
    assert [action.category for action in report.actions if action.status == "not_started"][:1] == ["trash"]
    assert sum(path.exists() for path in containers) == len(containers) - 1


# S2-3e：核验只为真实工作计量。冷态已核且未变的来源只差代次比对，交给发布前同一调用内的提交扫；
#   目录复列与单元列目录同一同步上限。来源数远大于单片条目时，单元变化后的重新核验不再跨调用。
def _pins_call(home, service):
    errors = []
    pins, complete = scan.current_retention_pins(
        home, (Path(home.owner_home_dir) / "conversations",), errors, now=NOW,
        scan_budget=budgets.RetentionScanBudget(128, 8 * 1024 * 1024, float("inf")), config=service.config)
    assert not errors
    return pins, complete


def _publish(home, service):
    for _ in range(256):
        if _pins_call(home, service)[1]:
            return
    pytest.fail("quiet projection never published")


# (y1, S2-3e) 600 个冷态已核线程里只有一个被原地改写（目录不变）：下一次调用就带着新引用完整发布。
#   此前核验按来源逐条计量，单片 128 条要跨约 5 次调用才发布一次。
def test_unchanged_cold_sources_do_not_spread_a_reverify_across_calls(tmp_path, clock):
    home, service = _owner(tmp_path, threads=600)
    _publish(home, service)
    for revision in range(3):
        _thread(home, "t005", refs=(f"ref-{revision}",), atomic=False)
        pins, complete = _pins_call(home, service)
        assert complete and f"ref-{revision}" in pins.ids


# (y2, S2-3e) 原子换名改写让线程目录在每次调用前都变：目录复列在同步上限内只计一步，每次调用都完整发布最新引用。
def test_threads_directory_relist_fits_in_the_publishing_call(tmp_path, clock):
    home, service = _owner(tmp_path, threads=600)
    _publish(home, service)
    for revision in range(3):
        _thread(home, "t005", refs=(f"ref-{revision}",))
        pins, complete = _pins_call(home, service)
        assert complete and f"ref-{revision}" in pins.ids
        assert f"ref-{revision - 1}" not in pins.ids


# (y3, S2-3e) 维护链路：另一个线程每拍都被原子改写，过期会话仍在有限拍内进回收站，改写中的线程保留。
#   此前每轮核验跨多拍，期间的改写让单元连续失败转热，依赖引用的删除一直暂停。
def test_expired_conversation_is_trashed_while_another_thread_keeps_changing(tmp_path, clock):
    home, service = _owner(tmp_path, threads=600)
    expired = _thread(home, "old-1", days=400)
    for tick in range(64):
        _thread(home, "t005", refs=(f"ref-{tick}",))
        report, _ = _tick(service)
        if not expired.exists():
            break
    else:
        pytest.fail("expired conversation was never trashed while another thread kept changing")
    assert [action.status for action in report.actions if action.path == expired] == ["trashed"]
    assert (_threads_dir(home) / "t005.json").exists()


# S2-3f：执行器自产的会话回收容器与退休账追加、本身不是来源的成员（会话回收容器、任务根）的删除，都按父来源目录的
#   精确增删差分在批内提交扫中接受；其余任何变化仍停批，由下一调用重新核验。
def _expired_conversations(tmp_path, count, *, days=400, curator=False, threads=8):
    home, service = _owner(tmp_path, threads=threads)
    if curator:
        _enable_curator(home, service)
    # 回收目录已存在：首个容器也按新增成员接受（目录登记为缺失时按代次变化停批，是允许的保守退路）。
    (Path(home.owner_trash_dir) / "retention" / "conversation").mkdir(parents=True, exist_ok=True)
    return home, service, [_thread(home, f"old-{index:02d}", days=days) for index in range(count)]


def _journal(home):
    return Path(home.owner_data_dir) / "retention" / "retired_threads.jsonl"


# Curator开启且审计里活线程t000仍待整理：退休账成为Curator依赖单元的来源（事先存在，追加才可按前缀摘要接受）。
def _enable_curator(home, service):
    service.config.memory_curator_enabled = True
    service.config.memory_curator_model_profile = "aux-profile"
    state = Path(home.owner_memory_curator_state_json)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"per_thread_cursors": {}}), encoding="utf-8")
    audit = Path(home.owner_audit_dir)
    audit.mkdir(parents=True, exist_ok=True)
    (audit / f"{NOW.date().isoformat()}.jsonl").write_text(json.dumps(
        {"event_id": "audit-1", "thread_id": "t000", "created_at": NOW.isoformat()}) + "\n", encoding="utf-8")
    _journal(home).parent.mkdir(parents=True, exist_ok=True)
    _journal(home).write_text("", encoding="utf-8")


# 只计执行器取引用视图期间开始的全量核验；同拍规划端首建/新周期的核验不属于执行调用。
def _count_verifies(monkeypatch):
    original, current, verifies = scan._PinProjection._verify, apply.current_retention_pins, []
    state = SimpleNamespace(executing=False)

    def counted(projection):
        if state.executing:
            verifies.append(projection)
        return original(projection)

    def pins(*args, **kwargs):
        state.executing = True
        try:
            return current(*args, **kwargs)
        finally:
            state.executing = False

    monkeypatch.setattr(scan._PinProjection, "_verify", counted)
    monkeypatch.setattr(apply, "current_retention_pins", pins)
    return verifies


# 逐拍推进到done()为真；返回每拍(该类别达到status的动作数, 本拍全量核验次数)。
def _ticks_until(service, verifies, done, *, category, status, before=lambda: None):
    calls = []
    for _ in range(64):
        before()
        verifies.clear()
        report, _ = _tick(service)
        calls.append((sum(action.category == category and action.status == status for action in report.actions),
                      len(verifies)))
        if done():
            return calls
    pytest.fail(f"{category} actions never finished: {calls}")


# 每拍开始后写入的文件都视为未沉降（同生产墙钟下刚写入两秒内），更早写入的照常沉降。
def _fresh_writes_unsettled(monkeypatch):
    original, state = scan.reference_pins._is_settled, SimpleNamespace(since=time.time_ns())
    monkeypatch.setattr(scan.reference_pins, "_is_settled",
                        lambda stamp: original(stamp) and max(stamp[4:6]) < state.since)
    return lambda: setattr(state, "since", time.time_ns())


# (z1, S2-3f) 一个执行调用回收多个过期会话：自产容器同步读墓碑判Curator依赖，回收目录按精确新增差分接受，
#   全量核验次数不随动作数增长。hot：本调用写入的都未沉降，已接受的墓碑须在后续每次提交扫中同步复读。
@pytest.mark.parametrize("hot", [False, True])
def test_several_conversation_trashes_in_one_apply_call(tmp_path, monkeypatch, clock, hot):
    _home, service, expired = _expired_conversations(tmp_path, 4)
    verifies = _count_verifies(monkeypatch)
    before = _fresh_writes_unsettled(monkeypatch) if hot else (lambda: None)
    calls = _ticks_until(service, verifies, lambda: not any(path.exists() for path in expired),
                         category="conversation", status="trashed", before=before)
    most, verified = max(calls)
    assert most >= 3 and verified <= 1, calls


# 包装会话回收：每次回收后调用after(序号)，在同一执行调用的下一动作之前注入变化。
def _on_conversation_trash(monkeypatch, after):
    original, trashed = apply._trash_conversation, []

    def trash(**kwargs):
        result = original(**kwargs)
        trashed.append(result.status)
        after(len(trashed))
        return result

    monkeypatch.setattr(apply, "_trash_conversation", trash)
    return trashed


def _tick_until_first_trash(service, trashed):
    for _ in range(64):
        report, _ = _tick(service)
        if trashed:
            return report
    pytest.fail("no conversation was trashed")


def _assert_batch_stopped(report, trashed):
    assert trashed == ["trashed"]
    stopped = [action for action in report.actions if action.status == "not_started"]
    assert stopped and stopped[0].category == "conversation" and report.scan_partial


def _count_unit_reads(monkeypatch):
    original, reads = scan._PinProjection._read_unit, Counter()

    def counted(projection, unit, reader):
        reads[unit.kind] += 1
        return (yield from original(projection, unit, reader))

    monkeypatch.setattr(scan._PinProjection, "_read_unit", counted)
    return reads


def _published(home, service):
    for _ in range(64):
        errors = []
        pins, complete = scan.current_retention_pins(home, service.conversation_roots, errors, now=NOW,
                                                     config=service.config)
        assert not errors
        if complete:
            return pins
    pytest.fail("projection never republished")


# 外部写入的、已开始恢复（墓碑带restore意图）的会话回收容器：读取依赖单元时进入curator_retirements。
def _restoring_container(home, thread_id):
    source = _threads_dir(home) / f"{thread_id}.json"
    moved = NOW - timedelta(days=1)
    container = scan._trash_destination(home, category="conversation", path=source, now=moved)
    (container / "payload").mkdir(parents=True)
    write_private_json_file_atomic(container / "tombstone.json", {
        "schema_version": "my-agent.memory-retention-tombstone.v2", "action_id": f"foreign-{thread_id}",
        "category": "conversation", "status": "trashed", "source_path": str(source), "authority_path": str(source),
        "payload_path": str(container / "payload"), "moved_at": moved.isoformat(),
        "restore": {"action_id": "foreign-restore", "members": {}}})
    return container


# (z2, S2-3f) 两次批内会话回收之间外部向回收目录放入一个已开始恢复的容器：回收目录不再精确等于原集合加本次新增，
#   停批（守护）；下一次完整发布重读依赖单元，该容器进入curator_retirements。
def test_foreign_trash_container_mid_batch_stops_the_batch(tmp_path, monkeypatch, clock):
    home, service, _expired = _expired_conversations(tmp_path, 3)
    foreign = []
    trashed = _on_conversation_trash(monkeypatch, lambda count: count == 1 and foreign.append(
        _restoring_container(home, "foreign-1")))
    _assert_batch_stopped(_tick_until_first_trash(service, trashed), trashed)
    assert foreign[0] in _published(home, service).curator_retirements


# (z3, S2-3f) Curator开启时退休账是依赖单元来源：批内会话回收后外部又追加一行，新增部分不再恰为本动作那一行，
#   停批且依赖单元失效待重读（守护）。
def test_foreign_journal_append_mid_batch_stops_the_batch(tmp_path, monkeypatch, clock):
    from agent_py_agent.agent.memory_store.retired_thread_journal import append_retired_thread

    home, service, _expired = _expired_conversations(tmp_path, 3, curator=True)
    owner = Path(home.owner_home_dir)
    trashed = _on_conversation_trash(monkeypatch, lambda count: count == 1 and append_retired_thread(
        home, thread_id="foreign-1", conversation_root=owner / "conversations", action_id="foreign-action",
        trash_container=Path(home.owner_trash_dir) / "retention" / "conversation" / "foreign-1",
        retired_at=NOW.timestamp()))
    _assert_batch_stopped(_tick_until_first_trash(service, trashed), trashed)
    with scan._PIN_BUILDS_LOCK:
        projection = scan._CURRENT_PIN_BUILDS[owner]
    assert projection.units[("curator_deps",)].state == "stale"
    assert len(_journal(home).read_text(encoding="utf-8").splitlines()) == 2


# (z4, S2-3f) Curator开启：会话回收提交后其负载里又出现可学习消息，容器依赖为"needed"、会进入curator_retirements，
#   提交扫不接受它而停批（守护）；下一次完整发布由依赖单元重读把它列入curator_retirements。
def test_needed_trash_container_is_not_accepted(tmp_path, monkeypatch, clock):
    from agent_py_agent.agent.conversation.store import ConversationStore

    home, service, _expired = _expired_conversations(tmp_path, 3, curator=True)
    trash, containers = Path(home.owner_trash_dir) / "retention" / "conversation", []

    def late_message(count):
        if count == 1:
            [container] = trash.iterdir()
            ConversationStore(container / "payload", initialize=False).messages.append(
                {"thread_id": "old-00", "role": "user", "content": "late", "now": NOW.timestamp(), "metadata": {}})
            containers.append(container)

    trashed = _on_conversation_trash(monkeypatch, late_message)
    _assert_batch_stopped(_tick_until_first_trash(service, trashed), trashed)
    assert containers[0] in _published(home, service).curator_retirements


# (z5, S2-3f) 一个执行调用清除多个过期会话回收容器：容器本身不是来源，按执行前lstat身份记入回收目录的精确删除差分，
#   全量核验次数不随动作数增长；下一调用核验时依赖单元只遗忘被清除的墓碑来源、保留贡献，不重读、curator_complete不掉。
#   活线程带引用（引用视图有 ID）：容器正文核对读负载里的线程文件（S2-3g）。
def test_several_conversation_trash_purges_in_one_apply_call(tmp_path, monkeypatch, clock):
    home, service, expired = _expired_conversations(tmp_path, 4, days=800, threads=8)
    _thread(home, "t000", refs=("unrelated-ref",))
    for _ in range(64):
        _tick(service, now=NOW - timedelta(days=40))
        if not any(path.exists() for path in expired):
            break
    containers = sorted((Path(home.owner_trash_dir) / "retention" / "conversation").iterdir())
    assert len(containers) == 4
    verifies = _count_verifies(monkeypatch)
    calls = _ticks_until(service, verifies, lambda: not any(path.exists() for path in containers),
                         category="trash", status="deleted")
    most, verified = max(calls)
    assert most >= 3 and verified <= 1, calls
    reads = _count_unit_reads(monkeypatch)
    assert _published(home, service).curator_complete and reads["curator_deps"] == 0, reads


# (z6, S2-3f) 一个执行调用回收多个已完成任务：任务根本身不是来源，按执行前lstat身份记入日期目录的精确删除差分，
#   根下工作目录与状态来源须仍消失；全量核验次数不随动作数增长。
def test_several_completed_task_trashes_in_one_apply_call(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=8)
    roots = [_task(home, f"done-{index:02d}") for index in range(4)]
    verifies = _count_verifies(monkeypatch)
    calls = _ticks_until(service, verifies, lambda: not any(path.exists() for path in roots),
                         category="completed_task", status="trashed")
    most, verified = max(calls)
    assert most >= 3 and verified <= 1, calls


# (z7, S2-3f) Curator开启：每次会话回收追加的退休账恰为本动作那一行即接受，同一调用回收多个会话；调用最后一个动作
#   登记的容器与追加在下一调用核验开头接受，依赖单元不重读，发布视图的退休账代次前移到当前代次。
def test_journal_appends_are_accepted_and_carried_into_the_next_call(tmp_path, monkeypatch, clock):
    home, service, expired = _expired_conversations(tmp_path, 4, curator=True)
    verifies = _count_verifies(monkeypatch)
    calls = _ticks_until(service, verifies, lambda: not any(path.exists() for path in expired),
                         category="conversation", status="trashed")
    most, verified = max(calls)
    assert most >= 3 and verified <= 1, calls
    reads = _count_unit_reads(monkeypatch)
    pins = _published(home, service)
    journal = _journal(home)
    assert reads["curator_deps"] == 0, reads
    assert len(journal.read_text(encoding="utf-8").splitlines()) == 4
    assert pins.curator_journal_source == (journal, scan.reference_pins._metadata_stamp(journal.stat()))


def _pin_errors(report):
    return [error for error in (*report.errors, *report.isolated_errors)
            if error.error_code == "MEMORY_RETENTION_PIN_SOURCE_UNREADABLE"]


# (g1, S2-3g) 会话回收容器的负载是目录：清除前的正文引用核对读其中的线程文件，而不是把目录当文件读。活线程带引用、
#   引用视图里有任一 ID 时，此前按目录读必然失败：容器每拍被判为受保护并记一条不可读错误，会话回收永不清除。
def test_conversation_trash_is_purged_while_other_threads_hold_references(tmp_path, clock):
    home, service, expired = _expired_conversations(tmp_path, 2, days=800, threads=8)
    _thread(home, "t000", refs=("unrelated-ref",))
    for _ in range(64):
        _tick(service, now=NOW - timedelta(days=40))
        if not any(path.exists() for path in expired):
            break
    containers = sorted((Path(home.owner_trash_dir) / "retention" / "conversation").iterdir())
    assert len(containers) == 2
    for _ in range(64):
        report, _ = _tick(service)
        assert not _pin_errors(report), _pin_errors(report)
        if not any(path.exists() for path in containers):
            break
    else:
        pytest.fail("conversation trash containers were never purged")


# (g2, S2-3g，守卫) 正文核对仍然生效：被回收线程的正文带一个仍被引用的 ID 时，该容器保留，另一个照常清除。
def test_conversation_trash_whose_thread_carries_a_pinned_id_is_kept(tmp_path, clock):
    home, service, expired = _expired_conversations(tmp_path, 2, days=800, threads=8)
    held = ConversationThread(thread_id="old-00", canonical_user_id="probe",
                              updated_at=(NOW - timedelta(days=800)).timestamp(),
                              metadata={"source_refs": [], "task_id": "task-pinned"})
    write_private_json_file_atomic(expired[0], held.to_dict())
    _thread(home, "t000", refs=("task-pinned",))
    for _ in range(64):
        _tick(service, now=NOW - timedelta(days=40))
        if not any(path.exists() for path in expired):
            break
    trash = Path(home.owner_trash_dir) / "retention" / "conversation"
    containers = {json.loads((container / "tombstone.json").read_text(encoding="utf-8"))["source_path"]: container
                  for container in trash.iterdir()}
    kept, purged = containers[str(expired[0])], containers[str(expired[1])]
    for _ in range(64):
        report, _ = _tick(service)
        if not purged.exists():
            break
    else:
        pytest.fail("the unpinned conversation trash container was never purged")
    assert kept.exists() and not _pin_errors(report)


def _projection(home):
    return scan._CURRENT_PIN_BUILDS[Path(home.owner_home_dir)]


# (d5a, 双轨审查 D-P1-5) 提交扫：post作用域既非settled也非本pass的来源不算干净，即使它现在已沉降、stat未变——
#   早先pass在未沉降时核过的字节不能为本次发布作证（与批内提交扫同一口径）。
def test_commit_sweep_rejects_a_source_last_verified_in_an_earlier_pass(tmp_path, clock):
    home, service = _owner(tmp_path, threads=2)
    _ticks_to_settle(service)
    projection = _projection(home)
    leaf = _threads_dir(home) / "t000.json"
    assert projection.sources[leaf][0] is not None and scan.reference_pins._is_settled(projection.sources[leaf][0])
    projection.contents["pass_token"] = object()
    assert projection._sweep()
    projection.post_scopes[leaf] = object()
    assert not projection._sweep()


# (d5b, 双轨审查 D-P1-5) 提交扫让某单元失效却未抛错时，settle 不得带着失效单元发布：回到重读，同一拍内发布完整视图。
def test_settle_rereads_a_unit_the_commit_sweep_invalidated(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=2)
    _ticks_to_settle(service)
    _thread(home, "t001", refs=("ref-new",))
    original, calls = scan._PinProjection._sweep, []

    def invalidating(projection):
        calls.append(1)
        clean = original(projection)
        if len(calls) == 1:
            projection._unit_changed(_threads_dir(home) / "t000.json")
        return clean

    monkeypatch.setattr(scan._PinProjection, "_sweep", invalidating)
    reads = _count_unit_reads(monkeypatch)
    report, _ = _tick(service)
    assert len(calls) >= 2 and not report.scan_partial, (calls, dict(reads))


# (p5, 双轨审查 B-P2-5) 规划端投影遇到预期之外的异常（如 RecursionError）时退休本次构建：异常照常上抛，下一拍从新构建
#   开始并能发布，不复用已死的生成器。
def test_unexpected_error_retires_the_planning_projection(tmp_path, monkeypatch, clock):
    home, service = _owner(tmp_path, threads=2)
    original, state = scan._PinProjection._verify, SimpleNamespace(raised=False)

    def explode_once(projection):
        if not state.raised:
            state.raised = True
            raise RecursionError("deeply nested pin source")
        return (yield from original(projection))

    monkeypatch.setattr(scan._PinProjection, "_verify", explode_once)
    with pytest.raises(RecursionError):
        for _ in range(64):
            _tick(service)
    assert Path(home.owner_home_dir) not in scan._PIN_BUILDS
    _ticks_to_settle(service)


@pytest.mark.parametrize("count", [1_000, 10_000])
def test_pin_unit_retains_only_facts_and_counts_each_generation_once(tmp_path, clock, count):
    home, _ = _owner(tmp_path)
    path = _threads_dir(home)
    path.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        _thread(home, f"row{index}", refs=(f"ref-{index}", "公用", "a\0b"), atomic=False)
    errors = []
    for _ in range(count):
        pins, complete = scan.current_retention_pins(home, (), errors, now=NOW, scan_budget=budgets.RetentionScanBudget(
            128, 8 * 1024 * 1024, float("inf")))
        assert not errors
        if complete:
            break
    assert complete
    snapshot = _projection(home)
    units = [u for u in snapshot.units.values() if u.kind == "thread"]
    assert len(units) == count
    assert sum(isinstance(u.pins, scan._RetentionPins) for u in units) == 0
    assert len(snapshot.pacing_files) == 0
    assert {"公用", "a\0b", "ref-0", f"ref-{count - 1}"} <= pins.ids
    assert pins.ids.isdisjoint({"a", "b", "公", "ref-", "ref-000"})
    assert len(set(pins.ids)) == len(pins.ids)
    before = snapshot.pacing(False)
    pins2, complete = scan.current_retention_pins(home, (), errors, now=NOW, scan_budget=budgets.RetentionScanBudget(
        count * 4, 8 * 1024 * 1024, float("inf")))
    assert complete and not errors and pins2 is pins
    assert snapshot.pacing(False) == before


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("change", ["change", "add", "remove", "damage"])
def test_changed_pin_source_before_or_after_publication(tmp_path, clock, change, after):
    home, _ = _owner(tmp_path)
    directory = _threads_dir(home)
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(1_000):
        _thread(home, f"row{index}", refs=(f"ref-{index}",), atomic=False)
    errors = []

    def advance():
        return scan.current_retention_pins(home, (), errors, now=NOW, scan_budget=budgets.RetentionScanBudget(
            128, 8 * 1024 * 1024, float("inf")))

    for _ in range(256):
        first, complete = advance()
        assert not errors
        snapshot = _projection(home)
        if complete == after and len(snapshot.units) > 100:
            break
    assert complete == after
    affected = next(u.primary[0] for u in snapshot.units.values() if u.kind == "thread" and u.pins is not None)
    old = f"ref-{affected.stem[3:]}"
    if change == "damage":
        affected.write_text("{")
    elif change == "remove":
        affected.unlink()
    else:
        _thread(home, "added" if change == "add" else affected.stem, refs=("new-id", "data/kept.bin"))
    for _ in range(256):
        pins, complete = advance()
        if complete or errors:
            break
    if change == "damage":
        assert not complete and errors and not pins.complete_for(affected, [])
        return
    assert complete and not errors
    assert ("new-id" in pins.ids) == (change in {"add", "change"})
    assert (old in pins.ids) == (change == "add")
    assert pins.paths.overlaps(home.owner_home_dir / "data/kept.bin") == (change in {"add", "change"})
    if after:
        assert old in first.ids and "new-id" not in first.ids


@pytest.mark.parametrize("count", [1_000, 10_000])
def test_candidate_pin_index_reads_each_branch_once_and_reopens_only_changes(tmp_path, count):
    from agent_py_agent.agent.memory_store.candidate_ledger import PlannedIndex
    from agent_py_agent.agent.memory_store.candidate_pin_index import CandidatePinIndex

    source = PlannedIndex(tmp_path / "candidates.jsonl")
    entries = {f"pos/{i}": f"id{i}" for i in range(count)}
    entries.update({f"row/id{i}": {"position": i, "record": {"byte_length": 10}} for i in range(count)})
    root = source.put_absent(None, entries.items())
    reads = Counter()

    def read(directory, seal, extension):
        reads[seal["ref"]] += 1
        yield seal["ref"]
        return source.staged[seal["ref"]]

    def refresh(index, root, size):
        reads.clear()
        return list(index.refresh(read, tmp_path, {"root": root, "count": size}))

    index = CandidatePinIndex()
    steps = refresh(index, root, count)
    assert len(steps) == len(reads) == len(source.staged)  # 去掉原来额外的 2N 次逐键回填
    assert max(reads.values()) == 1
    assert index.pending == set(range(count))
    for i in range(count):
        assert index.lookup(i) == (f"id{i}", {"byte_length": 10})
    index.pending.clear()
    assert not refresh(index, root, count) and not reads
    other = index.fork()
    changed = source.put(root, "row/id5", {"position": 5, "record": {"byte_length": 20}})
    refresh(other, changed, count)
    assert other.pending == {5} and len(reads) <= 65 and max(reads.values()) == 1
    assert other.lookup(5)[1]["byte_length"] == 20 and index.lookup(5)[1]["byte_length"] == 10
    other.pending.clear()
    shorter = source.remove(source.remove(changed, f"pos/{count - 1}"), f"row/id{count - 1}")
    refresh(other, shorter, count - 1)
    assert other.pending == {count - 1}
    other.pending.clear()
    refresh(other, changed, count)
    assert other.pending == {count - 1}
    with pytest.raises(ValueError):
        refresh(index.fork(), root, count - 1)
    wrong = source.put(root, "row/id5", {"position": True, "record": {"byte_length": 10}})
    broken = CandidatePinIndex()
    with pytest.raises(ValueError):
        refresh(broken, wrong, count)
        broken.lookup(5)


def test_maintenance_returns_at_first_slice_boundary_after_stop(tmp_path, clock, monkeypatch):
    from threading import Event

    home, service = _owner(tmp_path)
    _threads_dir(home).mkdir(parents=True, exist_ok=True)
    for index in range(1_000):
        _thread(home, f"row{index}", refs=(f"ref-{index}",), atomic=False)
    stop = Event()
    current = scan._PinProjection.current
    calls = []

    def stopping(projection, errors, *, target=None):
        result = current(projection, errors, target=target)
        calls.append(projection.pacing(False)["progress"])
        if len(calls) == 1:
            stop.set()
        return result

    def plan(cursor):
        return service.plan(now=NOW, scan_budget=budgets.RetentionScanBudget.default(), scan_cursor=cursor)

    monkeypatch.setattr(scan._PinProjection, "current", stopping)
    with scan._PIN_MAINTENANCE_STOP.set(stop):
        partial = plan({})
    assert not partial.errors and partial.scan_partial and len(calls) == 1
    with scan._PIN_MAINTENANCE_STOP.set(Event()):
        resumed = plan(partial.scan_cursor)
    assert not resumed.errors and len(calls) == 3 and calls[0] < calls[1] < calls[2]
    assert partial.scan_cursor[scan._PIN_CURSOR_KEY]["token"] == resumed.scan_cursor[scan._PIN_CURSOR_KEY]["token"]

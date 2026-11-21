"""60-TUI P0-1/0.3 回归：资产列表代次缓存、写者闸门、调度有界取锁、后台主循环进展年龄。

现场：每次组提示都在各资产根取 LOCK_SH 重读解析，60 个读者连续重叠；macOS flock 无写者优先，
调度 reserve_due_runs 的 LOCK_EX 排了 41 分钟，后台主循环整段冻结且 /status 看不出来。
"""

from __future__ import annotations

import logging
import os
import threading
import time

import pytest

from agent_py_agent.agent import assets as assets_pkg
from agent_py_agent.agent.assets import asset_root_lock
from agent_py_agent.agent.assets import workspace_assets as wa
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.gateway_parts.loop_health import (
    GatewayLoopHealth,
    evaluate_background_main_stall,
)
from agent_py_agent.agent.scheduler import SchedulerJobCreateRequest, SchedulerRepository
from agent_py_agent.agent.scheduler import repository as scheduler_repository


@pytest.fixture(autouse=True)
def _clean_list_cache():
    with wa._LIST_CACHE_LOCK:
        wa._LIST_BUILD_LOCKS.clear()
    _clear_catalog()
    yield
    _clear_catalog()
    with wa._LIST_CACHE_LOCK:
        wa._LIST_BUILD_LOCKS.clear()


def _clear_catalog():
    with wa._CATALOG_LOCK:
        wa._CATALOG_SNAPSHOTS.clear()


def _owner_home(tmp_path):
    home = tmp_path / "owner"
    home.mkdir()
    # 先经真实写口建出根锁文件（闸门只在写者遇到争用时建出），读者只打开已有锁。
    with asset_root_lock(home):
        pass
    return home


def _count_root_reads(monkeypatch):
    calls = []
    real = wa._read_lock

    def counting(root, parts):
        if tuple(parts) == (".asset-batch.lock",):
            calls.append(str(root))
        return real(root, parts)

    monkeypatch.setattr(wa, "_read_lock", counting)
    return calls


def test_cache_hit_takes_no_asset_lock_and_returns_clones(tmp_path, monkeypatch):
    home = _owner_home(tmp_path)
    _save_script(home, "warm")
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    first = overlay.list_assets("script")
    calls = _count_root_reads(monkeypatch)
    for _ in range(5):
        assert overlay.list_assets("workflow") == []
    again = overlay.list_assets("script")
    assert again == first and again is not first
    again[0]["metadata"]["mutated"] = True
    assert overlay.list_assets("script") == first
    assert calls == []


def test_empty_root_lock_exit_preserves_cache_and_commit_publishes(tmp_path, monkeypatch):
    home = _owner_home(tmp_path)
    _save_script(home, "warm")
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    calls = _count_root_reads(monkeypatch)
    with asset_root_lock(home):
        pass
    assert [row["id"] for row in overlay.list_assets("script")] == ["warm"]
    _save_script(home, "new")
    assert [row["id"] for row in overlay.list_assets("script")] == ["new", "warm"]
    assert calls == []


def test_cross_process_marker_change_invalidates_cache(tmp_path, monkeypatch):
    home = _owner_home(tmp_path)
    _save_script(home, "warm")
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    assert [row["id"] for row in overlay.list_assets("script")] == ["warm"]
    calls = _count_root_reads(monkeypatch)
    marker = home / ".asset-batch.lock"
    info = marker.stat()
    os.utime(marker, ns=(info.st_atime_ns, info.st_mtime_ns + 1_000_000))
    assert [row["id"] for row in overlay.list_assets("script")] == ["warm"]
    assert len(calls) == 1


def test_all_asset_list_reuses_committed_scripts_and_workflows(tmp_path, monkeypatch):
    home = _owner_home(tmp_path)
    _save_script(home, "warm")
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    calls = _count_root_reads(monkeypatch)
    assert [row["id"] for row in overlay.list_assets()] == ["warm"]
    assert calls == []
    overlay.list_assets("skill")
    assert len(calls) == 1


def test_concurrent_misses_build_once(tmp_path, monkeypatch):
    home = _owner_home(tmp_path)
    _save_script(home, "cold")
    _clear_catalog()
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    builds = []
    real = wa._capture_store_texts
    entered, release = threading.Event(), threading.Event()

    def slow(*args, **kwargs):
        builds.append(1)
        entered.set()
        assert release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(wa, "_capture_store_texts", slow)
    results = []
    threads = [threading.Thread(target=lambda: results.append(overlay.list_assets("script"))) for _ in range(8)]
    for thread in threads:
        thread.start()
    try:
        assert entered.wait(5)
    finally:
        release.set()
        for thread in threads:
            thread.join(5)
    assert len(results) == 8 and all(rows[0]["id"] == "cold" for rows in results)
    assert builds == [1]


def test_writer_is_not_starved_by_overlapping_readers(tmp_path):
    home = _owner_home(tmp_path)
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            with wa._read_lock(home, (".asset-batch.lock",)):
                time.sleep(0.02)

    readers = [threading.Thread(target=reader, daemon=True) for _ in range(8)]
    for thread in readers:
        thread.start()
    time.sleep(0.2)
    started = time.monotonic()
    try:
        with asset_root_lock(home, deadline_s=time.monotonic() + 5.0):
            waited = time.monotonic() - started
    finally:
        stop.set()
        for thread in readers:
            thread.join(5)
    assert waited <= 1.0, f"写者在连续重叠读者后面等了 {waited:.2f}s"


def test_nested_reader_skips_turnstile_while_writer_queues(tmp_path):
    home = _owner_home(tmp_path)
    inner_done = threading.Event()
    reader_in = threading.Event()
    release_outer = threading.Event()

    def nested_reader():
        with wa._read_lock(home, (".asset-batch.lock",)):
            reader_in.set()
            time.sleep(0.2)  # 写者此时已持闸门并在等根锁
            with wa._read_lock(home, (".asset-batch.lock",)):
                inner_done.set()
            release_outer.wait(5)

    thread = threading.Thread(target=nested_reader, daemon=True)
    thread.start()
    assert reader_in.wait(5)
    writer_done = threading.Event()

    def writer():
        with asset_root_lock(home):
            writer_done.set()

    writer_thread = threading.Thread(target=writer, daemon=True)
    writer_thread.start()
    assert inner_done.wait(3), "已持根读锁的线程嵌套读不能排在写者闸门后面（会互锁）"
    assert not writer_done.is_set()
    release_outer.set()
    thread.join(5)
    writer_thread.join(5)
    assert writer_done.is_set()


def test_turnstile_created_only_when_writer_meets_contention(tmp_path):
    home = _owner_home(tmp_path)
    turnstile = home / ".asset-batch.turnstile.lock"
    assert not turnstile.exists(), "无争用写不建闸门文件"
    held, release, entered = threading.Event(), threading.Event(), threading.Event()

    def reader():
        with wa._read_lock(home, (".asset-batch.lock",)):
            held.set()
            release.wait(10)

    def writer():
        with asset_root_lock(home):
            entered.set()

    reader_thread = threading.Thread(target=reader, daemon=True)
    reader_thread.start()
    assert held.wait(5)
    writer_thread = threading.Thread(target=writer, daemon=True)
    writer_thread.start()
    queued, deadline = False, time.monotonic() + 5
    while not queued and time.monotonic() < deadline:
        try:
            with assets_pkg.bounded_asset_locks(time.monotonic() + 0.05):
                assets_pkg.pass_asset_writer_turnstile(home)
        except BlockingIOError:
            queued = True
    assert queued and turnstile.is_file(), "读者持共享锁时写者建出并持闸门，新读者让位"
    assert not entered.is_set()
    release.set()
    reader_thread.join(5)
    writer_thread.join(5)
    assert entered.is_set()


def test_bounded_root_lock_times_out_without_leaking(tmp_path):
    home = _owner_home(tmp_path)
    held, release = threading.Event(), threading.Event()

    def holder():
        with asset_root_lock(home):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5)
    started = time.monotonic()
    with pytest.raises(BlockingIOError):
        with asset_root_lock(home, deadline_s=time.monotonic() + 0.3):
            pass
    assert time.monotonic() - started < 2.0
    release.set()
    thread.join(5)
    with asset_root_lock(home, deadline_s=time.monotonic() + 2.0):
        pass


def _due_scheduler(tmp_path):
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    repo = SchedulerRepository(home / "data" / "scheduler", owner_provider="local", owner_kind="main", owner_id="main")
    schedule = {"kind": "every", "every_seconds": 3600, "anchor_at": 200, "timezone": "UTC"}
    job, _created = repo.create_job(SchedulerJobCreateRequest(
        name="due", prompt="tick", thread_id="thread-a", schedule=schedule, now=100, misfire_grace_seconds=3600))
    return home, repo, job


def test_reserve_due_runs_skips_tick_when_asset_lock_busy(tmp_path, monkeypatch, caplog):
    home, repo, job = _due_scheduler(tmp_path)
    monkeypatch.setattr(scheduler_repository, "_RESERVE_ASSET_LOCK_WAIT_SECONDS", 0.3)
    held, release = threading.Event(), threading.Event()

    def holder():
        with asset_root_lock(home):
            held.set()
            release.wait(10)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5)
    due_at = float(job["next_run_at"]) + 1
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger=scheduler_repository.__name__):
        assert repo.reserve_due_runs(now=due_at) == []
    assert time.monotonic() - started < 3.0
    assert any("asset_lock_busy" in record.getMessage() for record in caplog.records)
    release.set()
    thread.join(5)
    reserved = repo.reserve_due_runs(now=due_at)
    assert [run["job_id"] for run in reserved] == [job["job_id"]]


def test_background_main_progress_age_and_stall_projection(monkeypatch):
    health = GatewayLoopHealth()
    idle = evaluate_background_main_stall(health.snapshot())
    assert idle["background_main_progress_age_s"] == 0.0 and idle["background_main_stalled"] is False
    health.mark_background_main_tick_started()
    snap = health.snapshot()
    assert snap["background_main_tick_inflight"] is True
    assert snap["background_main_thread_ident"] == threading.get_ident()
    start = snap["background_main_tick_started_monotonic"]
    wedged = evaluate_background_main_stall(snap, now=start + 130.0)
    assert wedged["background_main_stalled"] is True and wedged["background_main_stall_reason"] == "tick_wedged"
    assert health.note_background_main_stall(True) is True
    assert health.note_background_main_stall(True) is False
    health.mark_background_main_tick_finished()
    snap = health.snapshot()
    done = evaluate_background_main_stall(snap, now=snap["background_main_tick_finished_monotonic"] + 7.0)
    assert done["background_main_stalled"] is False
    assert done["background_main_progress_age_s"] == pytest.approx(7.0)
    assert snap["background_main_tick_count"] == 1


def test_generation_marker_and_counter_advance_on_writer_exit(tmp_path):
    home = _owner_home(tmp_path)
    before_counter = assets_pkg.asset_root_generation(home, "scripts")
    before_marker = assets_pkg.asset_generation_marker(home)
    time.sleep(0.01)
    with asset_root_lock(home):
        pass
    assert _generation_state(home) == (before_counter, before_marker)
    _save_script(home, "commit")
    assert assets_pkg.asset_root_generation(home, "scripts") > before_counter
    assert assets_pkg.asset_generation_marker(home) != before_marker
    # 无争用写一次非阻塞拿到根锁，不在根下多建闸门文件（小 owner 根的目录项数不变）。
    assert not (home / ".asset-batch.turnstile.lock").exists()


# 函数用途: 记一个根当前的进程内代次与跨进程标记。
def _generation_state(home, collection="scripts"):
    return assets_pkg.asset_root_generation(home, collection), assets_pkg.asset_generation_marker(home)


def _save_script(home, script_id, code="print('ok')\n"):
    return ScriptStore(home).save_script(AssetDescriptor(script_id, "script", script_id), code)


def test_no_change_and_failed_commits_keep_generation_and_cache(tmp_path, monkeypatch):
    """0a：无改动或失败的提交不推进代次、不刷新标记；列表缓存继续命中。"""
    home = _owner_home(tmp_path)
    _save_script(home, "kept")
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    overlay.list_assets("script")
    calls = _count_root_reads(monkeypatch)
    before = _generation_state(home)
    assert ScriptStore(home).delete_script("missing-script") is False  # 跟踪改动的写事务：取了根锁但没写
    assert _generation_state(home) == before
    with pytest.raises(RuntimeError), asset_root_lock(home):
        assets_pkg.note_asset_root_changed(home, "scripts")
        raise RuntimeError("提交失败")
    with pytest.raises(RuntimeError), asset_root_lock(home):
        raise RuntimeError("未跟踪写者失败")
    assert _generation_state(home) == before, "失败退出不推进代次"
    overlay.list_assets("script")
    assert calls == [], "无改动/失败提交后列表仍命中"


def test_generation_advances_per_root_and_collection_only(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    home_a, home_b = _owner_home(tmp_path / "a"), _owner_home(tmp_path / "b")
    overlay_b = wa.WorkspaceAssetOverlay(owner_home=home_b)
    overlay_a = wa.WorkspaceAssetOverlay(owner_home=home_a)
    overlay_b.list_assets("script")
    overlay_a.list_assets("workflow")
    before_b, before_wf = _generation_state(home_b), assets_pkg.asset_root_generation(home_a, "workflows")
    calls = _count_root_reads(monkeypatch)
    _save_script(home_a, "new-one")
    assert assets_pkg.asset_root_generation(home_a, "scripts") > before_wf
    assert assets_pkg.asset_root_generation(home_a, "workflows") == before_wf, "同根别的集合保持代次"
    assert _generation_state(home_b) == before_b, "无关的根保持代次"
    overlay_b.list_assets("script")
    assert calls == [], "无关根的缓存继续命中"
    assert [row["id"] for row in overlay_a.list_assets("script")] == ["new-one"]


def test_writer_a_commits_while_reader_b_lists(tmp_path):
    """A 写 B 读：B 在 A 提交期间读到旧的一致视图或新视图，A 提交后 B 的下一次列表必定看到新脚本。"""
    home = _owner_home(tmp_path)
    _save_script(home, "s-000")
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    seen, stop, errors = [], threading.Event(), []

    def reader():
        while not stop.is_set():
            try:
                seen.append(tuple(row["id"] for row in overlay.list_assets("script")))
            except Exception as exc:  # noqa: BLE001 断言里统一报告
                errors.append(exc)

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    for index in range(1, 6):
        _save_script(home, f"s-{index:03d}")
        assert f"s-{index:03d}" in {row["id"] for row in overlay.list_assets("script")}
    stop.set()
    thread.join(10)
    assert not errors, errors
    assert all(ids == tuple(sorted(ids)) and ids[:1] == ("s-000",) for ids in seen)


def test_decode_runs_outside_the_root_lock(tmp_path, monkeypatch):
    home = _owner_home(tmp_path)
    _save_script(home, "decoded")
    _clear_catalog()
    held = []
    real = wa._decode_store_texts

    def probe(root, kind, names, texts):
        held.append(str(home.absolute()) in getattr(assets_pkg._ASSET_LOCK_CONTEXT, "reading", ()))
        return real(root, kind, names, texts)

    monkeypatch.setattr(wa, "_decode_store_texts", probe)
    rows = wa.WorkspaceAssetOverlay(owner_home=home).list_assets("script")
    assert [row["id"] for row in rows] == ["decoded"] and held == [False], "解码必须在释放根共享锁之后"


def test_snapshot_miss_falls_back_to_the_locked_read(tmp_path, monkeypatch):
    home = _owner_home(tmp_path)
    _save_script(home, "fallback")
    _clear_catalog()

    def miss(root, kind, names, texts):
        raise wa._SnapshotMiss("fallback", "extra.json")

    monkeypatch.setattr(wa, "_decode_store_texts", miss)
    rows = wa.WorkspaceAssetOverlay(owner_home=home).list_assets("script")
    assert [row["id"] for row in rows] == ["fallback"]


def test_257th_key_never_evicts_a_build_lock_in_use():
    keys = [(((f"/root-{index}", "owner"),), "script") for index in range(wa._LIST_CACHE_MAX_ENTRIES)]
    for key in keys:
        with wa._list_build_lock(key):
            pass
    busy = keys[0]
    inside, release, second, order = threading.Event(), threading.Event(), threading.Event(), []

    def first_builder():
        with wa._list_build_lock(busy):
            inside.set()
            release.wait(10)
            order.append("first-done")

    def second_builder():
        second.set()
        with wa._list_build_lock(busy):
            order.append("second")

    one = threading.Thread(target=first_builder, daemon=True)
    one.start()
    assert inside.wait(5)
    with wa._list_build_lock((((f"/root-{wa._LIST_CACHE_MAX_ENTRIES}", "owner"),), "script")):
        pass  # 第 257 个 key：逐出空闲锁
    with wa._LIST_CACHE_LOCK:
        assert busy in wa._LIST_BUILD_LOCKS and wa._LIST_BUILD_LOCKS[busy][1] == 1, "在用的锁不能被逐出"
        assert len(wa._LIST_BUILD_LOCKS) <= 2
    two = threading.Thread(target=second_builder, daemon=True)
    two.start()
    assert second.wait(5)
    time.sleep(0.1)
    assert order == [], "同 key 仍排在同一把锁后面（单飞不破）"
    release.set()
    one.join(5)
    two.join(5)
    assert order == ["first-done", "second"]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="需要 POSIX 非 root 权限语义")
def test_cache_hit_rechecks_current_access(tmp_path):
    home = _owner_home(tmp_path)
    _save_script(home, "private")
    overlay = wa.WorkspaceAssetOverlay(owner_home=home)
    assert [row["id"] for row in overlay.list_assets("script")] == ["private"]
    os.chmod(home, 0o100)  # 仍可穿越（标记 stat 不变），但不能再列目录：撤销读权限
    try:
        with pytest.raises(PermissionError):
            overlay.list_assets("script")
    finally:
        os.chmod(home, 0o700)
    assert [row["id"] for row in overlay.list_assets("script")] == ["private"]


def test_reader_turnstile_courtesy_is_bounded(tmp_path, monkeypatch):
    """写者持闸门排在长读者后面时，新读者只礼让到上限就继续取根共享锁，不会无限等。"""
    monkeypatch.setattr(assets_pkg, "_ASSET_TURNSTILE_PASS_MAX_SECONDS", 0.2)
    home = _owner_home(tmp_path)
    held, release, entered = threading.Event(), threading.Event(), threading.Event()

    def long_reader():
        with wa._read_lock(home, (".asset-batch.lock",)):
            held.set()
            release.wait(10)

    def writer():
        with asset_root_lock(home):
            entered.set()

    reader_thread = threading.Thread(target=long_reader, daemon=True)
    reader_thread.start()
    assert held.wait(5)
    writer_thread = threading.Thread(target=writer, daemon=True)
    writer_thread.start()
    deadline = time.monotonic() + 5
    while not (home / ".asset-batch.turnstile.lock").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    started = time.monotonic()
    assets_pkg.pass_asset_writer_turnstile(home)
    assert time.monotonic() - started < 1.5, "礼让超过上限仍在等"
    release.set()
    reader_thread.join(5)
    writer_thread.join(5)
    assert entered.is_set()


def test_root_read_gate_caps_concurrent_in_process_readers(tmp_path):
    """60 个读者同进程时锁内区段被 GIL 交接拉长；进程内同根同时持共享锁读的线程不超过上限，闸表随引用归零清空。"""
    home = _owner_home(tmp_path)
    inside, peak, counter = [0], [0], threading.Lock()

    def reader():
        with wa._read_lock(home, (".asset-batch.lock",)):
            with counter:
                inside[0] += 1
                peak[0] = max(peak[0], inside[0])
            time.sleep(0.05)
            with counter:
                inside[0] -= 1

    threads = [threading.Thread(target=reader) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert 1 <= peak[0] <= assets_pkg._ASSET_ROOT_READERS_PER_PROCESS_COUNT
    assert assets_pkg._ASSET_READ_GATES == {}


def test_read_gate_never_queues_nested_reads(tmp_path, monkeypatch):
    """已持任一资产根的线程（同根或跨根嵌套读）不在进程内读者闸排队，上限为 1 也不互锁。"""
    monkeypatch.setattr(assets_pkg, "_ASSET_ROOT_READERS_PER_PROCESS_COUNT", 1)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    home_a, home_b = _owner_home(tmp_path / "a"), _owner_home(tmp_path / "b")
    done = threading.Event()

    def nested():
        with wa._read_lock(home_a, (".asset-batch.lock",)):
            with wa._read_lock(home_b, (".asset-batch.lock",)):
                with wa._read_lock(home_a, (".asset-batch.lock",)):
                    done.set()

    thread = threading.Thread(target=nested, daemon=True)
    thread.start()
    thread.join(5)
    assert done.is_set()
    assert assets_pkg._ASSET_READ_GATES == {}


def test_read_gate_queue_respects_call_chain_deadline(tmp_path, monkeypatch):
    """读者闸排队受调用链截止点约束：满额时有界读者按时报 AssetLockBusy，不持任何文件锁。"""
    monkeypatch.setattr(assets_pkg, "_ASSET_ROOT_READERS_PER_PROCESS_COUNT", 1)
    home = _owner_home(tmp_path)
    held, release = threading.Event(), threading.Event()

    def holder():
        with wa._read_lock(home, (".asset-batch.lock",)):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder, daemon=True)
    thread.start()
    assert held.wait(5)
    started = time.monotonic()
    with pytest.raises(assets_pkg.AssetLockBusy):
        with assets_pkg.bounded_asset_locks(time.monotonic() + 0.2):
            with wa._read_lock(home, (".asset-batch.lock",)):
                pass
    assert time.monotonic() - started < 2.0
    release.set()
    thread.join(5)
    assert assets_pkg._ASSET_READ_GATES == {}

"""T3-1: closed background watch panel skips finished/ without changing visible screen."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import background_process_view as bg
from agent_py_agent.agent.tooling.process_session_store import process_session_store_root
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.chat_parts import tui_threading
from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
from agent_py_agent.cli.chat_parts.tui_block_renderer import TuiRenderContext, render_tui_snapshot
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime


@pytest.fixture(autouse=True)
def _clear_bg_cache():
    bg._clear_background_process_view_cache()
    yield
    bg._clear_background_process_view_cache()


def _write_process_record(
    directory: Path,
    session_id: str,
    *,
    owner_home: Path,
    owner_id: str,
    thread_id: str,
    running: bool,
    command: str = "echo synthetic",
    old_mtime: bool = True,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    record = {
        "session_id": session_id,
        "status": "running" if running else "exited",
        "pid": 999999,
        "command": command,
        "cwd": str(owner_home),
        "started_at": 1700000000.0,
        "finished_at": None if running else 1700000001.0,
        "exit_code": None if running else 0,
        "access_scope": {
            "owner_home": str(owner_home),
            "owner_id": owner_id,
            "thread_id": thread_id,
        },
    }
    path = directory / f"{session_id}.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    if old_mtime:
        old = time.time() - 120
        os.utime(path, (old, old))
    return path


class _GatewayStub:
    supports_notice_thread_cursor = True

    def __init__(self, owner_home: Path, owner_id: str, thread_id: str) -> None:
        self.home_paths = SimpleNamespace(owner_home_dir=owner_home, owner_id=owner_id)
        self._thread_id = thread_id

    def request_background_notices(self, *args, **kwargs) -> dict[str, object]:
        return {
            "ok": True,
            "binding_state": "confirmed",
            "thread_id": self._thread_id,
            "notices": [],
            "cursor": 0,
            "transcript_events": [],
            "event_cursor": 0,
            "event_stream_id": "",
        }


def _render_closed_screen(runtime: TuiRuntime, nav: TuiAgentNavigationState) -> tuple[object, ...]:
    snap = nav.snapshot()
    ctx = TuiRenderContext(
        width=100,
        agent_name="my-agent",
        model_name="synthetic-model",
        workspace="/tmp/synthetic",
        now=1700000010.0,
        background_process_count=snap.background_process_count,
        background_watch_active=snap.background_watch_active,
        selected_agent_run_id=snap.selected_run_id,
        agent_view_depth=snap.depth,
    )
    frame = render_tui_snapshot(runtime.store.snapshot(), ctx)
    return (
        snap.background_process_count,
        snap.background_watch_active,
        tuple(frame.transcript_lines),
        tuple(frame.overlay_lines),
        tuple(frame.input_status_lines),
        tuple(frame.todo_lines),
        tuple(frame.agent_lines),
        tuple(frame.footer),
    )


@pytest.mark.parametrize(
    "identity",
    [OwnerIdentity.provider_user("feishu", "t3-1-user"), OwnerIdentity.local_main()],
)
def test_closed_panel_screen_matches_full_scan_with_mixed_processes(tmp_path, monkeypatch, identity):
    owner = resolve_owner_home(tmp_path, identity)
    home = owner.home_dir
    store_root = process_session_store_root(home, home)
    finished_dir = store_root / "finished"
    thread_id = "thr-t3-1-mix"

    for i in range(2):
        _write_process_record(
            store_root, f"bg-active-{i}",
            owner_home=home, owner_id=owner.owner_id, thread_id=thread_id,
            running=True, command=f"worker-{i}",
        )
    for i in range(6):
        _write_process_record(
            finished_dir, f"bg-done-{i}",
            owner_home=home, owner_id=owner.owner_id, thread_id=thread_id,
            running=False, command=f"finished-{i}",
        )
    monkeypatch.setattr(bg, "_managed_instance_still_live", lambda *_args: True)

    # Reference closed-panel screen from full scan (298dce7be behaviour: active_only=False).
    ref_runtime = TuiRuntime("t3-1-ref")
    ref_nav = TuiAgentNavigationState(ref_runtime)
    full = bg.list_background_processes(home, thread_id=thread_id, active_only=False, expected_owner_id=owner.owner_id)
    assert full["projection_ok"]
    assert full["active_count"] == 2
    assert len(full["items"]) == 8
    ref_nav.update_background_watch_rows(full["items"], active_count=full["active_count"])
    ref_screen = _render_closed_screen(ref_runtime, ref_nav)

    # Actual poll round via _consume_background_notices while panel is closed.
    runtime = TuiRuntime("t3-1-actual")
    nav = TuiAgentNavigationState(runtime)
    agent = _GatewayStub(home, owner.owner_id, thread_id)
    assert tui_threading._consume_background_notices(agent, "sess-t3-1", runtime, [None], set(), [0], nav)
    actual_screen = _render_closed_screen(runtime, nav)

    assert actual_screen == ref_screen
    assert nav.snapshot().background_process_count == 2
    assert not nav.snapshot().background_watch_active


@pytest.mark.parametrize(
    "identity",
    [OwnerIdentity.provider_user("feishu", "t3-1-open"), OwnerIdentity.local_main()],
)
def test_opening_panel_shows_finished_processes_within_one_second(tmp_path, monkeypatch, identity):
    owner = resolve_owner_home(tmp_path, identity)
    home = owner.home_dir
    store_root = process_session_store_root(home, home)
    finished_dir = store_root / "finished"
    thread_id = "thr-t3-1-open"

    _write_process_record(
        store_root, "bg-live-0",
        owner_home=home, owner_id=owner.owner_id, thread_id=thread_id,
        running=True, command="live-job",
    )
    for i in range(4):
        _write_process_record(
            finished_dir, f"bg-fin-{i}",
            owner_home=home, owner_id=owner.owner_id, thread_id=thread_id,
            running=False, command=f"done-job-{i}",
        )
    monkeypatch.setattr(bg, "_managed_instance_still_live", lambda *_args: True)

    runtime = TuiRuntime("t3-1-open")
    nav = TuiAgentNavigationState(runtime)
    agent = _GatewayStub(home, owner.owner_id, thread_id)
    stop = threading.Event()
    finished_loaded = threading.Event()
    observed_ids: list[set[str]] = []

    def _watch_rows_ids() -> set[str]:
        watch_rt = nav.active_runtime()
        for blk in watch_rt.store.snapshot().active_blocks:
            if blk.block_id == "background:watch":
                rows = (blk.metadata.get("display") or {}).get("rows") or ()
                return {row["session_id"] for row in rows}
        return set()

    def _on_invalidate() -> None:
        if nav.snapshot().background_watch_active:
            ids = _watch_rows_ids()
            if {"bg-live-0", "bg-fin-0", "bg-fin-1", "bg-fin-2", "bg-fin-3"}.issubset(ids):
                observed_ids.append(ids)
                finished_loaded.set()

    app = SimpleNamespace(invalidate=_on_invalidate)

    def _loop() -> None:
        wake = tui_threading._NoticeRefreshWake(runtime, nav, stop)
        seen: set[tuple[str, str]] = set()
        event_cursor = [0]
        try:
            while not stop.is_set():
                tui_threading._consume_background_notices(
                    agent, "sess-open", runtime, [app], seen, event_cursor, nav,
                )
                if nav.snapshot().background_watch_active:
                    _on_invalidate()
                if wake.wait(stop, 5.0):
                    break
        finally:
            wake.close()

    worker = threading.Thread(target=_loop, daemon=True)
    worker.start()
    try:
        # Wait for initial closed-panel poll to register the active process.
        deadline = time.monotonic() + 2.0
        while nav.snapshot().background_process_count < 1 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert nav.snapshot().background_process_count == 1

        # Open the background watch panel (select bg:watch + enter).
        opened_at = time.monotonic()
        assert nav.move_selection(1)
        assert nav.enter_selected()
        assert nav.snapshot().background_watch_active
        assert finished_loaded.wait(1.0), f"finished rows did not appear within 1s: {_watch_rows_ids()}"
        elapsed = time.monotonic() - opened_at
        assert elapsed < 1.0
        assert {"bg-live-0", "bg-fin-0", "bg-fin-1", "bg-fin-2", "bg-fin-3"}.issubset(observed_ids[-1])
    finally:
        stop.set()
        worker.join(2.0)


def test_regression_closed_panel_skips_finished_stats_at_n0_and_n1000(tmp_path):
    owner = resolve_owner_home(tmp_path, OwnerIdentity.local_main())
    home = owner.home_dir
    store_root = process_session_store_root(home, home)
    finished_dir = store_root / "finished"
    store_root.mkdir(parents=True, exist_ok=True)
    finished_dir.mkdir(parents=True, exist_ok=True)
    thread_id = "thr-t3-1-reg"

    def measure_stats(n_finished: int) -> int:
        bg._clear_background_process_view_cache()
        for p in list(finished_dir.glob("bg-*.json")):
            p.unlink()
        for i in range(n_finished):
            _write_process_record(
                finished_dir, f"bg-reg-{i:04d}",
                owner_home=home, owner_id=owner.owner_id, thread_id="thr-other",
                running=False,
            )
        runtime = TuiRuntime(f"t3-1-reg-{n_finished}")
        nav = TuiAgentNavigationState(runtime)
        agent = _GatewayStub(home, owner.owner_id, thread_id)
        # Warm caches.
        assert tui_threading._consume_background_notices(agent, "sess-reg", runtime, [None], set(), [0], nav)

        count = 0
        orig_lstat = os.lstat
        orig_stat = os.stat

        def count_lstat(path, *args, **kwargs):
            nonlocal count
            count += 1
            return orig_lstat(path, *args, **kwargs)

        def count_stat(path, *args, **kwargs):
            nonlocal count
            count += 1
            return orig_stat(path, *args, **kwargs)

        os.lstat = count_lstat
        os.stat = count_stat
        try:
            assert tui_threading._consume_background_notices(agent, "sess-reg", runtime, [None], set(), [0], nav)
        finally:
            os.lstat = orig_lstat
            os.stat = orig_stat
        return count

    stats_n0 = measure_stats(0)
    stats_n1000 = measure_stats(1000)
    # With T3-1, finished/ is not scanned while panel is closed, so N=1000 does no more stats than N=0.
    assert stats_n1000 <= stats_n0 + 20, f"closed panel scanned finished/: n0={stats_n0}, n1000={stats_n1000}"

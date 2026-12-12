"""T3-3: owner home is resolved once per poll round and tracks HOME/MY_AGENT_HOME/owner changes."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.home_paths import resolve_my_agent_home
from agent_py_agent.agent.conversation import background_process_view as bg
from agent_py_agent.agent.tooling.process_session_store import process_session_store_root
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.chat_parts import tui_threading
from agent_py_agent.cli.chat_parts.tui_agent_navigation import TuiAgentNavigationState
from agent_py_agent.cli.chat_parts.tui_runtime import TuiRuntime


@pytest.fixture(autouse=True)
def _clear_bg_cache():
    bg._clear_background_process_view_cache()
    yield
    bg._clear_background_process_view_cache()


def _write_active_record(owner_home: Path, owner_id: str, session_id: str, thread_id: str) -> Path:
    root = process_session_store_root(owner_home, owner_home)
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{session_id}.json"
    payload = {
        "session_id": session_id,
        "status": "running",
        "pid": 999999,
        "command": f"cmd-{session_id}",
        "cwd": str(owner_home),
        "started_at": 1700000000.0,
        "finished_at": None,
        "exit_code": None,
        "access_scope": {
            "owner_home": str(owner_home),
            "owner_id": owner_id,
            "thread_id": thread_id,
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    old = time.time() - 120
    os.utime(path, (old, old))
    return path


class _DynamicHomeAgent:
    supports_notice_thread_cursor = True

    def __init__(self, paths_provider, thread_id: str) -> None:
        self._paths_provider = paths_provider
        self._thread_id = thread_id

    @property
    def home_paths(self):
        return self._paths_provider()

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


def test_home_and_my_agent_home_changes_take_effect_on_next_round(tmp_path, monkeypatch):
    monkeypatch.setattr(bg, "_managed_instance_still_live", lambda *_args: True)

    # Round 1: MY_AGENT_HOME unset -> resolved via HOME/.my-agent.
    home_a = tmp_path / "home-a"
    home_b = tmp_path / "home-b"
    custom_home = tmp_path / "custom-agent-home"
    monkeypatch.delenv("MY_AGENT_HOME", raising=False)
    monkeypatch.setenv("HOME", str(home_a))

    def _current_owner_paths():
        owner = resolve_owner_home(resolve_my_agent_home(), OwnerIdentity.local_main())
        return SimpleNamespace(owner_home_dir=owner.home_dir, owner_id=owner.owner_id)

    paths_a = _current_owner_paths()
    _write_active_record(paths_a.owner_home_dir, paths_a.owner_id, "bg-home-a", "thr-env")

    runtime = TuiRuntime("t3-3-env")
    nav = TuiAgentNavigationState(runtime)
    agent = _DynamicHomeAgent(_current_owner_paths, "thr-env")

    assert tui_threading._consume_background_notices(agent, "sess-env", runtime, [None], set(), [0], nav)
    assert nav.snapshot().background_process_count == 1
    assert [r["session_id"] for r in nav._background_rows] == ["bg-home-a"]

    # Round 2: HOME changes -> next round uses new HOME.
    monkeypatch.setenv("HOME", str(home_b))
    paths_b = _current_owner_paths()
    assert paths_b.owner_home_dir != paths_a.owner_home_dir
    _write_active_record(paths_b.owner_home_dir, paths_b.owner_id, "bg-home-b", "thr-env")

    assert tui_threading._consume_background_notices(agent, "sess-env", runtime, [None], set(), [0], nav)
    assert nav.snapshot().background_process_count == 1
    assert [r["session_id"] for r in nav._background_rows] == ["bg-home-b"]

    # Round 3: MY_AGENT_HOME changes -> next round uses new MY_AGENT_HOME.
    monkeypatch.setenv("MY_AGENT_HOME", str(custom_home))
    paths_c = _current_owner_paths()
    assert paths_c.owner_home_dir != paths_b.owner_home_dir
    _write_active_record(paths_c.owner_home_dir, paths_c.owner_id, "bg-my-agent-home", "thr-env")

    assert tui_threading._consume_background_notices(agent, "sess-env", runtime, [None], set(), [0], nav)
    assert nav.snapshot().background_process_count == 1
    assert [r["session_id"] for r in nav._background_rows] == ["bg-my-agent-home"]


def test_owner_change_and_symlink_retarget_take_effect_on_next_round(tmp_path, monkeypatch):
    monkeypatch.setattr(bg, "_managed_instance_still_live", lambda *_args: True)

    feishu_a = resolve_owner_home(tmp_path, OwnerIdentity.provider_user("feishu", "owner-a"))
    feishu_b = resolve_owner_home(tmp_path, OwnerIdentity.provider_user("feishu", "owner-b"))
    _write_active_record(feishu_a.home_dir, feishu_a.owner_id, "bg-owner-a", "thr-own")
    _write_active_record(feishu_b.home_dir, feishu_b.owner_id, "bg-owner-b", "thr-own")

    current = {"owner": feishu_a}
    runtime = TuiRuntime("t3-3-owner")
    nav = TuiAgentNavigationState(runtime)
    agent = _DynamicHomeAgent(
        lambda: SimpleNamespace(owner_home_dir=current["owner"].home_dir, owner_id=current["owner"].owner_id),
        "thr-own",
    )

    assert tui_threading._consume_background_notices(agent, "sess-own", runtime, [None], set(), [0], nav)
    assert [r["session_id"] for r in nav._background_rows] == ["bg-owner-a"]

    # Switch owner between rounds.
    current["owner"] = feishu_b
    assert tui_threading._consume_background_notices(agent, "sess-own", runtime, [None], set(), [0], nav)
    assert [r["session_id"] for r in nav._background_rows] == ["bg-owner-b"]

    # Retarget a symlink with the exact same raw path string between rounds:
    # _begin_background_poll must refresh the resolved canonical path on the next round.
    link_dir = tmp_path / "home-link"
    link_dir.symlink_to(feishu_a.home_dir)
    current["owner"] = SimpleNamespace(home_dir=link_dir, owner_id=feishu_a.owner_id)
    report1 = tui_threading._begin_background_poll(agent, "sess-own", runtime, nav)
    assert report1.context[0] == str(feishu_a.home_dir.resolve())

    link_dir.unlink()
    link_dir.symlink_to(feishu_b.home_dir)
    current["owner"] = SimpleNamespace(home_dir=link_dir, owner_id=feishu_b.owner_id)
    report2 = tui_threading._begin_background_poll(agent, "sess-own", runtime, nav)
    assert report2.context[0] == str(feishu_b.home_dir.resolve())


def test_regression_poll_round_resolves_owner_home_once_not_repeatedly(tmp_path):
    owner = resolve_owner_home(tmp_path, OwnerIdentity.local_main())
    home = owner.home_dir
    store_root = process_session_store_root(home, home)
    store_root.mkdir(parents=True, exist_ok=True)
    runtime = TuiRuntime("t3-3-reg")
    nav = TuiAgentNavigationState(runtime)
    agent = _DynamicHomeAgent(
        lambda: SimpleNamespace(owner_home_dir=home, owner_id=owner.owner_id),
        "thr-reg",
    )

    # Warm round.
    assert tui_threading._consume_background_notices(agent, "sess-reg", runtime, [None], set(), [0], nav)

    # Count Path.resolve calls targeting owner_home during a single steady-state poll round.
    orig_resolve = Path.resolve
    orig_lstat = os.lstat
    home_resolves = 0
    lstats = 0
    home_str = str(home)

    def spy_resolve(self, *args, **kwargs):
        nonlocal home_resolves
        if str(self) == home_str:
            home_resolves += 1
        return orig_resolve(self, *args, **kwargs)

    def spy_lstat(path, *args, **kwargs):
        nonlocal lstats
        lstats += 1
        return orig_lstat(path, *args, **kwargs)

    Path.resolve = spy_resolve
    os.lstat = spy_lstat
    try:
        assert tui_threading._consume_background_notices(agent, "sess-reg", runtime, [None], set(), [0], nav)
    finally:
        Path.resolve = orig_resolve
        os.lstat = orig_lstat

    # On 298dce7be, owner_home is resolved 10+ times per round (ctx x5 + canonical + store_root x2 + dir_cache x2).
    # With T3-3, _background_watch_context resolves once per round and list_background_processes + store_root avoid duplicates.
    assert home_resolves <= 3, f"expected <=3 owner_home resolves per round, got {home_resolves} (lstats={lstats})"
    depth = len(home.parts) - 1
    # Baseline lstats at N=0 is > 10 * depth; with T3-3 it drops sharply (< 6 * depth).
    assert lstats < 6 * depth + 15, f"too many lstats at N=0: lstats={lstats}, depth={depth}, resolves={home_resolves}"

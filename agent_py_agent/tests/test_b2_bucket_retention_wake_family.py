"""W4 wave 1: memory retention must not re-list the flat wake directories once per expired thread."""
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

NOW = datetime.now(timezone.utc)
_WAKE_DIRS = ("dedupe", "urgent", "normal", "attempts", "quarantine", "quarantine/archive",
              "quarantine/replayed", "quarantine/replayed/batch-1")


def _write_json(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


def _wake_fixture(root: Path, own_threads: list[str]) -> dict[str, set[str]]:
    wake = root / "wake_queue"
    for name in _WAKE_DIRS:
        (wake / name).mkdir(parents=True, exist_ok=True)
    expected: dict[str, set[str]] = {thread_id: set() for thread_id in own_threads}
    for index in range(40):
        for key in range(6):
            _write_json(wake / "dedupe" / f"thread-other-{index:03d}.k{key}.json", {})
    for index in range(120):
        _write_json(wake / "attempts" / f"wake-other-{index:04d}.json", {"thread_id": f"thread-other-{index % 40:03d}"})
    for kind in ("urgent", "normal", "quarantine"):
        for index in range(4):
            _write_json(wake / kind / f"wake-{kind}-{index}.json", {"thread_id": f"thread-other-{index:03d}"})
    for position, thread_id in enumerate(own_threads):
        for key in ("a", "b.c"):
            path = wake / "dedupe" / f"{thread_id}.{key}.json"
            _write_json(path, {})
            expected[thread_id].add(path.name)
        attempt = wake / "attempts" / f"wake-own-{position}.json"
        _write_json(attempt, {"thread_id": thread_id})
        expected[thread_id].add(attempt.name)
    replayed = wake / "quarantine" / "replayed" / "batch-1" / "wake-replayed-0.json"
    _write_json(replayed, {"thread_id": own_threads[0]})
    expected[own_threads[0]].add(replayed.name)
    # A dedupe receipt of a thread whose id only shares a textual prefix must not be collected.
    _write_json(wake / "dedupe" / f"{own_threads[0]}0.k.json", {})
    _age_wake_dirs(root, 600)
    return expected


def _age_wake_dirs(root: Path, seconds: float) -> None:
    old = time.time() - seconds
    for name in _WAKE_DIRS:
        os.utime(root / "wake_queue" / name, (old, old))


def _wake_entry_total(root: Path) -> int:
    return sum(len(os.listdir(root / "wake_queue" / name)) for name in _WAKE_DIRS)


def _count_wake_io(monkeypatch, root: Path) -> dict[str, int]:
    counts = {"entries": 0, "reads": 0}
    wake = str(root / "wake_queue")
    real_scandir = os.scandir

    class _Counted:
        def __init__(self, inner):
            self._inner = inner

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def __iter__(self):
            return self

        def __next__(self):
            entry = next(self._inner)
            counts["entries"] += 1
            return entry

        def close(self):
            self._inner.close()

    def scandir(path="."):
        inner = real_scandir(path)
        if isinstance(path, (str, os.PathLike)) and os.fspath(path).startswith(wake):
            return _Counted(inner)
        return inner

    real_thread_of = scan._wake_file_thread

    def wake_file_thread(path, errors):
        counts["reads"] += 1
        return real_thread_of(path, errors)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(scan, "_wake_file_thread", wake_file_thread)
    return counts


def _conversation_root(tmp_path: Path, thread_ids: list[str]):
    home = ensure_my_agent_home(tmp_path / "home")
    root = Path(home.owner_home_dir) / "conversations"
    for name in ("threads", "messages"):
        (root / name).mkdir(parents=True, exist_ok=True)
    for name in ("channel_bindings.json", "user_latest_threads.json"):
        (root / name).write_text("{}", encoding="utf-8")
    for thread_id in thread_ids:
        thread = ConversationThread(thread_id=thread_id, canonical_user_id="test", updated_at=1)
        _write_json(root / "threads" / f"{thread_id}.json", thread.to_dict())
    return home, root


def _wake_names(paths) -> set[str]:
    return {Path(path).name for path in paths if "wake_queue" in Path(path).parts}


def test_conversation_scan_lists_each_wake_directory_once_per_slice(tmp_path, monkeypatch):
    thread_ids = [f"thread-guard-{index:03d}" for index in range(6)]
    home, root = _conversation_root(tmp_path, thread_ids)
    expected = _wake_fixture(root, thread_ids)
    entry_total = _wake_entry_total(root)
    wake_files = sum(1 for name in ("urgent", "normal", "attempts", "quarantine", "quarantine/archive",
                                    "quarantine/replayed/batch-1")
                     for path in (root / "wake_queue" / name).glob("*.json"))
    counts = _count_wake_io(monkeypatch, root)
    errors = []
    actions = scan._conversation_actions(home=home, policy=MemoryRetentionPolicy(), held_task_ids=frozenset(),
                                         roots=(root,), now=NOW, errors=errors)
    assert errors == []
    assert sorted(action.record_id for action in actions) == thread_ids
    for action in actions:
        assert _wake_names(action.related_paths) == expected[action.record_id]
    # Bounded by the wake directories' own size; the base re-listed and re-read them for every expired thread.
    assert counts["reads"] == wake_files
    assert counts["entries"] <= entry_total


def test_shared_wake_index_matches_fresh_listing_and_tracks_directory_changes(tmp_path):
    thread_ids = ["thread-alpha", "thread-beta"]
    _, root = _conversation_root(tmp_path, thread_ids)
    expected = _wake_fixture(root, thread_ids)
    broken = root / "wake_queue" / "attempts" / "wake-broken.json"
    broken.write_text("{", encoding="utf-8")
    _age_wake_dirs(root, 600)
    threads = {thread_id: ConversationThread(thread_id=thread_id, canonical_user_id="test", updated_at=1)
               for thread_id in thread_ids}
    shared = scan._WakeFamilyIndex(root / "wake_queue")
    for thread_id, thread in threads.items():
        fresh_paths, fresh_errors = scan._conversation_related_paths(root, thread)
        paths, errors = scan._conversation_related_paths(root, thread, wake_index=shared)
        assert (paths, errors) == (fresh_paths, fresh_errors)
        assert _wake_names(paths) == expected[thread_id]
        assert [error.error_code for error in errors] == ["MEMORY_RETENTION_CONVERSATION_WAKE_INVALID"]

    # An entry added or removed after the shared listing is seen by the next query, both while the
    # directory stamp is still inside the coarse trust window and after it has aged.
    added = root / "wake_queue" / "attempts" / "wake-added.json"
    _write_json(added, {"thread_id": "thread-beta"})
    removed = root / "wake_queue" / "dedupe" / "thread-alpha.a.json"
    removed.unlink()
    paths, _ = scan._conversation_related_paths(root, threads["thread-beta"], wake_index=shared)
    assert _wake_names(paths) == expected["thread-beta"] | {added.name}
    _age_wake_dirs(root, 300)
    paths, _ = scan._conversation_related_paths(root, threads["thread-alpha"], wake_index=shared)
    assert _wake_names(paths) == expected["thread-alpha"] - {removed.name}
    added.unlink()
    _age_wake_dirs(root, 200)
    paths, _ = scan._conversation_related_paths(root, threads["thread-beta"], wake_index=shared)
    assert _wake_names(paths) == expected["thread-beta"]

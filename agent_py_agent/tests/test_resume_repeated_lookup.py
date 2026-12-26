"""显式续跑再次查同一旧编号时重核原件，位置和覆盖都不能替原件决定身份。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.contracts import storage_lane_budget
from agent_py_agent.agent.user_space import directory_paging
from agent_py_agent.cli.resume_loop import _load_task_facts
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _home
from agent_py_agent.tests.test_resume_complete_search import _card


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("count", [130, 1300])
@pytest.mark.parametrize("source", ["tasks", "runs"])
def test_lookup_keeps_only_verified_position(tmp_path, monkeypatch, channel, count, source):
    env = _home(tmp_path, channel)
    agent = SimpleNamespace(home_paths=env.home)
    old = env.root / source / "2025-01-01"
    visits = []
    if source == "tasks":
        page = directory_paging.directory_page
        for i in range(count):
            _card(old / str(i), str(i))
        keys, cursor, done = [], {}, False
        while not done:
            names, cursor, done = page(env.root, ("tasks", old.name), cursor, 128)
            keys.extend(names)
        work = _card(old / keys[-1], "old")

        def measure(root, parts, resume, limit, **options):
            result = page(root, parts, resume, limit, **options)
            if parts == ("tasks", old.name):
                visits.extend(result[0])
            return result

        monkeypatch.setattr(directory_paging, "directory_page", measure)
    else:
        monkeypatch.setattr(storage_lane_budget, "STORAGE_LANE_SLICE_BYTES", 4096)
        work = _card(old / "first", "old")
        index = env.home.global_index_active_runs_jsonl
        index.parent.mkdir(parents=True, exist_ok=True)

        def entry(folder, key):
            return json.dumps({"owner_id": env.home.owner_id, "task_id": key, "run_path": str(folder)}) + "\n"

        index.write_text(entry(work, "old") + "".join(entry(work, str(i)) for i in range(count - 1)))
        open_prefix = nofollow_fs.open_readonly_file_beneath

        def measure(root, parts, **options):
            if parts[-1] == index.name:
                visits.append(parts)
            return open_prefix(root, parts, **options)

        monkeypatch.setattr(nofollow_fs, "open_readonly_file_beneath", measure)
    found = _load_task_facts(agent, "old")
    assert found and found["run_workspace"]["work_dir"] == str(work)
    assert len(visits) == (count if source == "tasks" else 1)
    visits.clear()
    assert _load_task_facts(agent, "old") == found
    repeated = len(visits)
    if source == "tasks":
        before = (old.stat().st_mtime_ns, old.stat().st_ctime_ns)
        _card(work.parent, "changed")
        assert _load_task_facts(agent, "old") is None
        assert _load_task_facts(agent, "old") is None
        _card(work.parent, "old")
        assert (old.stat().st_mtime_ns, old.stat().st_ctime_ns) == before
        assert _load_task_facts(agent, "old") == found
    else:
        newer = _card(old / "second", "old")
        with index.open("a") as out:
            out.write(entry(newer, "old"))
        assert _load_task_facts(agent, "old")["run_workspace"]["work_dir"] == str(newer)
    assert repeated == 0

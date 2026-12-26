"""续跑查老目录要逐页核实原件，不能把没查完或坏原件报成不存在。"""
import json
from datetime import date, timedelta
from math import ceil
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts import storage_lane_budget
from agent_py_agent.agent.conversation.task_locator import TASK_LOCATOR_SCAN_MAX_FILES
from agent_py_agent.agent.user_space import directory_paging
from agent_py_agent.cli.local_commands import _run_owned_agent
from agent_py_agent.cli.resume_loop import _load_task_facts
from agent_py_agent.tests.test_fr_monitor_task_record_pack import CHANNELS, _home


def _card(root, key):
    work = root / "work"
    work.mkdir(parents=True, exist_ok=True)
    (work / "task.yaml").write_text(f'task_id: "{key}"\nrequest_id: "{key}"\n')
    (work / "run_workspace.json").write_text(json.dumps({"task_id": key, "run_id": key}))
    return work


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("count", [130, 1300])
def test_find_last_old_task(tmp_path, monkeypatch, channel, count):
    env = _home(tmp_path, channel)
    agent = SimpleNamespace(home_paths=env.home)
    parts = ("tasks", "2025-02-01")
    day = env.root.joinpath(*parts)
    for i in range(count):
        _card(day / f"folder-{i}", f"old-{i}")
    read = directory_paging.directory_page
    cursor = {}
    done = False
    while not done:
        page, cursor, done = read(env.root, parts, cursor, TASK_LOCATOR_SCAN_MAX_FILES)
        if page:
            last = page[-1]
    _card(day / last, "old")
    visits = []

    def measure(root, keys, resume, limit, **options):
        page, cursor, done = read(root, keys, resume, limit, **options)
        if keys == parts:
            assert 0 < limit <= TASK_LOCATOR_SCAN_MAX_FILES
            visits.append(len(page))
        return page, cursor, done

    monkeypatch.setattr(directory_paging, "directory_page", measure)
    facts = _load_task_facts(agent, "old")
    assert facts and facts["task_id"] == "old"
    assert sum(visits) == count and len(visits) == ceil(count / TASK_LOCATOR_SCAN_MAX_FILES)
    _card(day / last, "changed")
    assert _load_task_facts(agent, "old") is None
    assert sum(visits) == 2 * count


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("reason", ["查找未完成", "原件不可读", "未找到"])
def test_resume_failure_message(tmp_path, monkeypatch, capsys, channel, reason):
    env = _home(tmp_path, channel)
    agent = SimpleNamespace(home_paths=env.home)
    work = _card(env.root / "tasks/2025-02-01/project", "old")
    ref = "missing"
    if reason == "查找未完成":
        def interrupted(root, keys, cursor, limit, **options):
            raise OSError("目录暂不可读")
        monkeypatch.setattr(directory_paging, "directory_page", interrupted)
    elif reason == "原件不可读":
        (work / "run_workspace.json").write_bytes(b"{")
        ref = "old"
    args = SimpleNamespace(resume=ref, save=False, delivery_contract_file="")
    assert _run_owned_agent(agent, args, []) == 2
    text = capsys.readouterr().out
    assert reason in text and "未启动" in text
    assert ("未找到" in text) == (reason == "未找到")


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("index", ["tasks", "runs"])
def test_resume_older_index_page(tmp_path, monkeypatch, channel, index):
    env = _home(tmp_path, channel)
    agent = SimpleNamespace(home_paths=env.home)
    monkeypatch.setattr(storage_lane_budget, "STORAGE_LANE_SLICE_BYTES", 4096)
    work = _card(env.root / "runs/2025-01-01/old-root", "old")
    ref = env.home.global_index_active_tasks_jsonl.with_name(f"active_{index}.jsonl")
    ref.parent.mkdir(parents=True, exist_ok=True)
    with ref.open("w") as out:
        for i in range(260):
            key = "old" if i == 0 else f"other-{i}"
            out.write(json.dumps({"owner_id": env.home.owner_id, "task_id": key,
                                  "task_path": str(work.parent), "run_path": str(work)}) + "\n")
    found = _load_task_facts(agent, "old")
    assert found and found["task_id"] == "old"


@pytest.mark.parametrize("channel", CHANNELS)
def test_last_day_and_unfinished_index(tmp_path, channel, capsys):
    env = _home(tmp_path, channel)
    agent = SimpleNamespace(home_paths=env.home)
    root = env.root / "tasks"
    for i in range(130):
        (root / str(date(2025, 1, 1) + timedelta(days=i))).mkdir(parents=True)
    page, _, complete = directory_paging.directory_page(env.root, ("tasks",), {}, TASK_LOCATOR_SCAN_MAX_FILES)
    assert not complete
    outside = next(day for day in root.iterdir() if day.name not in page)
    _card(outside / "folder", "older")
    index = env.home.global_index_active_tasks_jsonl
    index.parent.mkdir(parents=True, exist_ok=True)
    index.write_bytes(b'{"owner_id":')
    assert _load_task_facts(agent, "older")["task_id"] == "older"
    args = SimpleNamespace(resume="missing", save=False, delivery_contract_file="")
    assert _run_owned_agent(agent, args, []) == 2
    assert "查找未完成" in capsys.readouterr().out

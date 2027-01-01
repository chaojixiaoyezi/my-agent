"""很久没人用的任务文件夹先进回收站，在那里又没人动过才删；有人在用的、没了结的、写着它路径的都不动。"""
import json
import os
import time
from datetime import date, timedelta

import pytest

from agent_py_agent.agent.common.home_paths import (
    UNUSED_TASK_DAYS,
    UNUSED_TRASH,
    owner_run_storage_key,
)
from agent_py_agent.agent.conversation.host_notices import pending_host_notices
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.memory_store.jsonl import JsonlMemory
from agent_py_agent.agent.memory_store.retention_models import MemoryRetentionPolicy
from agent_py_agent.agent.user_space import old_work
from agent_py_agent.agent.user_space.home_indexes import (
    RunIndexRef,
    publish_workspace_refs,
    register_run_ref,
)
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
    resolve_storage_lane,
    validate_lane_receipt,
)

DAY = 86400
MADE = date.today()
OLD = MADE.isoformat()
# 文件夹的状态时间改不了，所以东西现在建，把“现在”往后拨。
LATER = time.time() + (UNUSED_TASK_DAYS + 2) * DAY
LATER_DAY = date.fromtimestamp(LATER).isoformat()


@pytest.fixture(autouse=True)
def linux_disk(monkeypatch):
    # Mac 上读文件不留时间，这里按线上（Linux 默认挂法）来。
    monkeypatch.setattr(old_work, "_reads_leave_traces", lambda _fd: True)
    monkeypatch.setattr(old_work, "_open_programs", lambda: iter(()))


def person(tmp_path, name="synthetic", **policy):
    home = home_paths(tmp_path / "home")
    home = home_paths_with_owner(home, resolve_owner_home(home.root, OwnerIdentity.provider_user("feishu", name)))
    (home.owner_data_dir / "scheduler").mkdir(parents=True)
    home.owner_scheduler_store_json.write_text(json.dumps({"jobs": {}, "runs": {}}))
    home.owner_retention_json.write_text(json.dumps({**MemoryRetentionPolicy().to_dict(), **policy}))
    return home


@pytest.fixture
def home(tmp_path):
    return person(tmp_path)


def write(path, text="x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def task(home, name, text="内容"):
    return write(home.owner_tasks_dir / OLD / name / "data" / "a.csv", text)


def run_record(home, task_id, status, source="gateway"):
    work = home.owner_runs_dir / OLD / owner_run_storage_key(task_id) / "work"
    write(work / "state.json", json.dumps({"status": status, "task_id": task_id, "primary_run_id": task_id}))
    write(work / "run_workspace.json", json.dumps({"source": source, "task_id": task_id}))
    return work.parent


def slice_(home, cursor, now, *, seconds=30.0, items=128):
    deadline = time.monotonic() + seconds
    receipt = resolve_storage_lane("task_workspaces")(StorageLaneRequest(
        kind="task_workspaces", home=home, now=now, cursor=cursor, budget=StorageLaneBudget(items, 8 << 20, deadline),
        legal_hold=False, include_global_indexes=False, pressure=None, commit=None))
    assert validate_lane_receipt(receipt) == receipt
    json.dumps(receipt["cursor"], ensure_ascii=False).encode()  # 维护状态就是这样落盘的
    return receipt


def clean(home, now=LATER, cursor=None, **budget):
    receipts = [slice_(home, cursor or {}, now, **budget)]
    while not receipts[-1]["complete"]:
        assert len(receipts) < 200
        receipts.append(slice_(home, receipts[-1]["cursor"], now, **budget))
    return receipts


def chat_of(home):
    store = ConversationStore(home.owner_home_dir / "conversations")
    return store, store.threads.get_or_create({
        "canonical_user_id": "u", "channel": "feishu", "channel_conversation_id": "oc_lab", "channel_user_id": "ou_lab",
        "owner_id": home.owner_id, "owner_home": str(home.owner_home_dir)})


def trashed(home, top="tasks", now=LATER):
    return home.owner_home_dir / top / UNUSED_TRASH / date.fromtimestamp(now).isoformat() / OLD


def test_unused_folders_wait_in_the_trash_and_then_go(home):
    store, chat = chat_of(home)
    report, run = task(home, "季度报表"), run_record(home, "gwreq-1", "DONE")
    for name in ("gwreq-1", "stask-2"):
        (home.owner_tasks_dir / OLD / name / "output").mkdir(parents=True)

    early = clean(home, time.time() + (UNUSED_TASK_DAYS - 1) * DAY)[-1]
    assert report.exists() and early["deleted_items"] == early["retired_task_trees"] == 0

    receipts = clean(home, cursor=early["cursor"])
    assert receipts[-1]["cursor"] == {"through": date.fromtimestamp(LATER).isoformat()}
    assert sum(row["deleted_items"] for row in receipts) == 2, "空壳直接去掉"
    assert (trashed(home) / "季度报表/data/a.csv").read_text() == "内容" and not report.exists()
    assert (trashed(home, "runs") / run.name / "work/state.json").exists() and not run.exists()
    assert not (home.owner_tasks_dir / OLD).exists()
    [notice] = pending_host_notices(store, chat.thread_id)
    assert "1 个任务文件夹" in notice.text and "季度报表" in notice.text and "再过 30 天还没人用就删除" in notice.text
    # 提示行模型看不见；聊天里另有一句，它才知道“留着”是要真挪回去。
    [told] = store.messages.recent(chat.thread_id, limit=5)
    assert (told.role, told.channel) == ("assistant", "feishu") and notice.text in told.content
    assert "挪回 tasks/原日期/ 才算留下；只答应不挪，到期照样会删" in told.content

    clean(home, LATER + 29 * DAY)
    assert trashed(home).exists()
    clean(home, LATER + 30 * DAY)
    assert not trashed(home).exists() and not trashed(home, "runs").exists()
    assert os.listdir(home.owner_trash_dir / UNUSED_TRASH) == []
    assert clean(home, LATER + 30 * DAY, {"through": date.fromtimestamp(LATER + 30 * DAY).isoformat()})[-1]["items"] == 0


# 技能可以分组放，也会带自己的小脚本；工作流存成 JSON，中文可能写成转义。
NOTES = {"技能提到": "skills/日报/SKILL.md", "分组的技能提到": "skills/写作/日报/SKILL.md", "技能自带的脚本提到": "skills/日报/scripts/run.py",
         "脚本提到": "scripts/s1/main.py", "散放的脚本提到": "scripts/说明.md", "工作流提到": "workflows/w1/workflow.json",
         "通用技能提到": "workspace/.agents/skills/日报/references/数据.md", "经验提到": "memory/lessons/a.md"}


@pytest.mark.parametrize("why", ["改过", "读过", "加过文件", "任务提到", *NOTES, "老记忆提到", "记忆提到",
                                 "正在跑", "没了结", "差一天", "还在跑", "派出去的没完"])
def test_a_folder_that_is_used_or_unfinished_stays(home, monkeypatch, why):
    host_made = {"没了结": "stask-7", "差一天": "stask-7", "还在跑": "srun_7", "派出去的没完": "stask-7"}
    name = host_made.get(why, "网关运维")
    file, recent = task(home, name), LATER - DAY
    path = f"tasks/{OLD}/{name}/data/a.csv"
    if why == "改过":
        os.utime(file, (time.time(), recent))
    elif why == "读过":
        os.utime(file, (recent, time.time()))
    elif why == "加过文件":
        os.utime(file.parent, (recent, recent))
    elif why == "任务提到":
        home.owner_scheduler_store_json.write_text(json.dumps({"jobs": {"j": {"prompt": "跑 " + path}}, "runs": {}}))
    elif why in NOTES:
        write(home.owner_home_dir / NOTES[why], json.dumps({"input": path}) if why == "工作流提到" else "数据在 " + path)
    elif why == "老记忆提到":
        write(home.owner_memory_long_term_jsonl, json.dumps({"text": path}) + "\n")
    elif why == "记忆提到":
        memory = JsonlMemory(home.owner_memory_long_term_jsonl)
        memory.add("user", "模板在 " + path, kind="fact")
        memory.migrate_tiers()
        assert OLD.encode() not in home.owner_memory_long_term_jsonl.read_bytes(), "正文在分片里，不在这个文件里"
    elif why == "正在跑":
        monkeypatch.setattr(old_work, "_open_programs", lambda: iter([f"/x/{path}\0".encode()]))
    elif why == "没了结":
        run_record(home, name, "PAUSED")
    elif why == "差一天":
        # 任务文件夹按世界时分日期，运行记录按本地时间分。
        (home.owner_runs_dir / OLD).mkdir(parents=True)
        os.rename(run_record(home, name, "BLOCKED"), home.owner_runs_dir / OLD / "x")
        next_day = home.owner_runs_dir / (MADE + timedelta(days=1)).isoformat()
        next_day.mkdir()
        os.rename(home.owner_runs_dir / OLD / "x", next_day / owner_run_storage_key(name))
    elif why == "派出去的没完":
        run_record(home, name, "RUNNING", "background_main_agent")
        store, chat = chat_of(home)
        store.tasks.bind({"thread_id": chat.thread_id, "task_id": name, "goal": "写报告"})
    else:
        run_record(home, name, "RUNNING", "scheduler_tool")
        home.owner_scheduler_store_json.write_text(json.dumps({"jobs": {}, "runs": {name: {"task_id": name}}}))
    other = task(home, "没人用的")

    assert clean(home)[-1]["errors"] == []
    assert file.exists() and not other.exists()
    assert any(home.owner_runs_dir.glob("2*")) is (why in host_made)


def test_a_folder_that_was_moved_back_starts_over(home):
    file = task(home, "网关运维")
    past = time.time() - 300 * DAY
    for path in (file, file.parent, file.parent.parent):
        os.utime(path, (past, past))
    clean(home)
    (home.owner_tasks_dir / OLD).mkdir()
    os.rename(trashed(home) / "网关运维", home.owner_tasks_dir / OLD / "网关运维")

    # 挪回来的这一刻就是新的起点，里面的文件再旧也要重新等满天数。
    clean(home, time.time() + UNUSED_TASK_DAYS * DAY - 3600, {"day": LATER_DAY, "through": ""})
    assert file.exists()
    clean(home)
    assert not file.exists()


def test_the_log_gets_one_line_a_day(home, caplog):
    for n in range(5):
        run_record(home, f"gwreq-{n}", "DONE")
    assert len(clean(home, items=1)) >= 5, "分很多拍做"
    clean(home, LATER + 30 * DAY, items=1)
    lines = [row.getMessage().split(" ", 2)[2] for row in caplog.records if "OLD_WORK_MOVED" in row.getMessage()]
    assert lines == ["moved=5 deleted=0", "moved=0 deleted=5"]


@pytest.mark.parametrize("used", [False, True])
def test_a_big_tree_is_looked_at_and_deleted_in_pieces(home, used):
    root = home.owner_tasks_dir / OLD / "大项目"
    for folder in range(6):
        for file in range(60):
            write(root / f"目录{folder}" / f"{file:03}.txt")
    if used:
        os.utime(root / "目录5" / "059.txt", (LATER, LATER))

    receipts = clean(home, seconds=-1, items=1000)
    assert 6 <= len(receipts) <= 20
    assert root.exists() is used
    if not used:
        gone = clean(home, LATER + 30 * DAY, seconds=-1, items=1000)
        assert len(gone) >= 5 and os.listdir(home.owner_trash_dir / UNUSED_TRASH) == []


def test_garbled_names_survive_in_the_saved_position():
    name = os.fsdecode("报表.txt".encode("gbk"))
    with pytest.raises(UnicodeEncodeError):
        name.encode()
    assert old_work._code("a") < old_work._code("a" + name) < old_work._code("b")
    old_work._code(name).encode()


def test_read_only_folders_and_links_are_removed_without_touching_the_target(home, tmp_path):
    others = write(person(tmp_path, "other").owner_workspace_dir / "他的.txt", "别人的")
    file = task(home, "只读")
    os.symlink(others.parent, file.parent / "链接")
    file.parent.chmod(0o555)
    clean(home)
    assert (trashed(home) / "只读").exists()
    clean(home, LATER + 30 * DAY)
    assert not trashed(home).exists() and others.read_text() == "别人的"


def test_one_broken_record_keeps_only_its_own_folder(home):
    broken, good = task(home, "stask-1"), task(home, "没人用的")
    (run_record(home, "stask-1", "DONE") / "work" / "state.json").write_text("{")
    last = clean(home)[-1]
    assert broken.exists() and not good.exists() and {row["code"] for row in last["errors"]} == {"JSONDecodeError"}


@pytest.mark.parametrize(("days", "after", "moved"), [(0, 4000, False), (200, 199, False), (200, 201, True)])
def test_the_persons_own_number_of_days_counts(tmp_path, days, after, moved):
    home = person(tmp_path, completed_task_days=days)
    file = task(home, "a")
    clean(home, time.time() + after * DAY)
    assert file.exists() is not moved


def test_without_read_times_only_empty_folders_go(home, monkeypatch):
    monkeypatch.setattr(old_work, "_reads_leave_traces", lambda _fd: False)
    file, empty = task(home, "a"), home.owner_tasks_dir / OLD / "gwreq-1" / "output"
    empty.mkdir(parents=True)
    clean(home)
    assert file.exists() and not empty.exists()


def test_a_task_handed_out_and_finished_goes_even_if_its_record_says_running(home):
    store, chat = chat_of(home)
    file = task(home, "stask-7")
    run_record(home, "stask-7", "RUNNING", "background_main_agent")
    store.tasks.bind({"thread_id": chat.thread_id, "task_id": "stask-7", "goal": "写报告"})
    store.tasks.update_status({"task_id": "stask-7", "status": "completed"})
    clean(home)
    assert not file.exists() and not any(home.owner_runs_dir.glob("2*"))


def test_what_is_used_or_put_into_the_trash_later_is_not_deleted(home):
    for name in ("没人动", "从回收站里用"):
        task(home, name)
    clean(home)
    kept = trashed(home) / "从回收站里用/data/a.csv"
    os.utime(kept, (LATER + 10 * DAY, time.time()))
    # 有人自己往很早的一天里放东西：那一天早就满了，也要从放进去的时候算起。
    own = write(home.owner_tasks_dir / UNUSED_TRASH / "2025-01-01" / "2025-01-01" / "我放的" / "a.txt")
    os.utime(own, (LATER + 10 * DAY, LATER + 10 * DAY))

    clean(home, LATER + 30 * DAY)
    assert kept.exists() and own.exists() and not (trashed(home) / "没人动").exists()
    clean(home, LATER + 41 * DAY)
    assert not kept.exists() and not own.exists()


def test_an_empty_folder_a_script_writes_into_stays(home):
    output = home.owner_tasks_dir / OLD / "告警输出"
    output.mkdir(parents=True)
    write(home.owner_home_dir / "scripts" / "s1" / "main.py", f"out = 'tasks/{OLD}/告警输出'")
    clean(home)
    assert output.exists()


def test_with_too_many_scripts_to_read_only_empty_shells_go(home, monkeypatch):
    monkeypatch.setattr(old_work, "MENTION_FILES_LIMIT_COUNT", 20)
    for number in range(21):
        write(home.owner_home_dir / "skills" / "大包" / f"{number}.md", "说明")
    file, shell = task(home, "没人用的"), home.owner_tasks_dir / OLD / "stask-9"
    shell.mkdir()
    last = clean(home)[-1]
    assert file.exists() and not shell.exists() and last["errors"][0]["code"] == "TOO_MANY_NOTES"
    monkeypatch.setattr(old_work, "MENTION_FILES_LIMIT_COUNT", 40)
    clean(home, LATER + 30 * DAY, {"through": date.fromtimestamp(LATER).isoformat()})
    assert not file.exists()


def test_odd_things_in_the_folders_do_not_stop_the_cleaning(home, tmp_path):
    before = [(MADE - timedelta(days=days)).isoformat() for days in (1, 2, 3)]
    write(home.owner_tasks_dir / before[0], "名字像日期的文件")
    (tmp_path / "elsewhere").mkdir()
    os.symlink(tmp_path / "elsewhere", home.owner_tasks_dir / before[1])
    (home.owner_tasks_dir / before[2] / "a").mkdir(parents=True)
    (home.owner_tasks_dir / before[2]).chmod(0)
    (home.owner_workspace_dir / ".agents").mkdir(parents=True)
    os.symlink(tmp_path / "elsewhere", home.owner_workspace_dir / ".agents" / "skills")
    odd, good = task(home, "stask-1"), task(home, "没人用的")
    (run_record(home, "stask-1", "DONE") / "work" / "state.json").write_text("[1]")

    last = clean(home)[-1]
    (home.owner_tasks_dir / before[2]).chmod(0o700)
    assert odd.exists() and not good.exists() and len(last["errors"]) >= 4
    assert (home.owner_tasks_dir / before[1]).is_symlink() and (home.owner_tasks_dir / before[0]).is_file()


@pytest.mark.parametrize("cursor", [
    {"day": "x"}, {"day": 5}, {"through": 7}, {"day": LATER_DAY, "shelf": ["别处", "y"], "after": ""},
    {"day": LATER_DAY, "shelf": "tasks", "after": ""}, {"day": LATER_DAY, "shelf": ["tasks", OLD], "after": "zz"}])
def test_an_unreadable_position_costs_one_day(home, cursor):
    file = task(home, "没人用的")
    last = clean(home, cursor=cursor)[-1]
    assert last["cursor"] == {"through": "", "failed": LATER_DAY} and last["errors"]
    assert clean(home, cursor=last["cursor"])[-1]["items"] == 0, "今天不再试"
    clean(home, LATER + DAY, last["cursor"])
    assert not file.exists()


def test_a_clock_that_ran_ahead_does_not_switch_the_cleaning_off(home):
    file = task(home, "没人用的")
    clean(home, cursor={"through": "2099-01-01"})
    assert not file.exists()


def test_the_person_is_told_as_soon_as_there_is_a_chat(home):
    task(home, "季度报表")
    last = clean(home)[-1]
    assert last["retired_task_trees"] == 1 and last["cursor"]["told"] == 1
    store, chat = chat_of(home)
    later = clean(home, LATER + DAY, last["cursor"])[-1]
    [notice] = pending_host_notices(store, chat.thread_id)
    assert "季度报表" in notice.text and "told" not in later["cursor"]
    clean(home, LATER + 2 * DAY, later["cursor"])
    assert len(store.messages.recent(chat.thread_id, limit=5)) == 1, "只说一次"


def index_pass(home, now):
    """总索引核对走完一遍，返回报的错和一共看了几项。"""
    receipt, errors, items = {"cursor": {}, "complete": False}, [], 0
    while not receipt["complete"]:
        receipt = validate_lane_receipt(resolve_storage_lane("global_indexes")(StorageLaneRequest(
            kind="global_indexes", home=home, now=now, cursor=receipt["cursor"], budget=StorageLaneBudget(128, 8 << 20, None),
            legal_hold=False, include_global_indexes=True, pressure=None, commit=None)))
        errors += [(error["code"], error["reason"]) for error in receipt["errors"]]
        items += receipt["items"]
    return errors, items


def test_the_shared_index_lets_go_of_cleared_records(home):
    day, other = home.owner_runs_dir / OLD, home.owner_runs_dir / (MADE + timedelta(days=1)).isoformat()
    records = [run_record(home, "gwreq-1", "DONE"), run_record(home, "srun_2", "RUNNING", "scheduler_precheck")]
    helper = records[0] / "work" / "agents" / "helper-1"
    write(helper / "state.json", json.dumps({"status": "DONE", "task_id": "gwreq-1", "run_id": "helper-1"}))
    register_run_ref(home, RunIndexRef(home.owner_id, "helper-1", "gwreq-1", helper, "DONE"))
    for record, task_id in zip(records, ("gwreq-1", "srun_2"), strict=True):
        assert publish_workspace_refs(home, task_id=task_id, run_id=task_id, root=record)["status"] == "published"
    assert index_pass(home, time.time())[0] == []

    clean(home)
    assert not day.exists() and index_pass(home, LATER)[0] == [], "收走了的不算出错"
    other.mkdir()
    errors, items = index_pass(home, LATER + 9 * DAY)
    assert errors == [] and items <= 4, "以后每天只看日期，不再逐行去找"

    # 没到天数就不见了的，不是清理收走的，照旧报。
    lost = run_record(home, "gwreq-3", "DONE")
    publish_workspace_refs(home, task_id="gwreq-3", run_id="gwreq-3", root=lost)
    os.rename(lost, home.owner_home_dir / "别处")
    assert {reason for _code, reason in index_pass(home, time.time())[0]} == {"FileNotFoundError"}


def test_a_folder_swapped_at_the_last_moment_is_not_moved(home, monkeypatch):
    file = task(home, "网关运维")
    folder = home.owner_tasks_dir / OLD / "网关运维"

    def swap(*_args):
        os.rename(folder, folder.with_name("挪走的"))
        write(folder / "刚写的.txt")
        return False

    monkeypatch.setattr(old_work, "_still_wanted", swap)
    clean(home)
    assert (folder / "刚写的.txt").exists() and not file.exists()


def test_a_kept_folder_is_looked_at_every_thirty_days():
    def due(age, through):
        return old_work._due(MADE, MADE + timedelta(days=age), MADE + timedelta(days=through) if through is not None else None, 90)

    assert [due(89, None), due(90, None), due(90, 89), due(91, 90), due(119, 118), due(120, 119), due(150, 149)] == [
        False, True, True, False, False, True, True]
    assert due(125, 117), "那几天网关没开，开起来要补上"
    assert old_work._day("2026-99-99") is old_work._day(UNUSED_TRASH) is None

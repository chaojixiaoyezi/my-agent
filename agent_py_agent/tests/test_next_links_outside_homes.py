"""个人目录以外的文件夹（配置、日志、网关状态）和数据根可以经链接到达；个人目录里面换成链接就拒绝。"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.common.nofollow_fs import open_private_regular
from agent_py_agent.agent.path_access_policy import owner_home_by_layout, owner_home_containing

HOMES = ("owners/local/main", "owners/local/users/u1", "owners/providers/feishu/users/ou_x", "owners/providers/feishu/groups/oc_x")


def _every_way(folder: Path) -> None:
    """同一个文件夹里，各种读、写、追加、加锁都走一遍。"""
    record = folder / "record.json"
    with json_io.locked_json_path(record):
        json_io.write_private_json_file_atomic_no_newline_unlocked(record, {"v": 1}, durable=True)
    assert json_io.read_json_object_report(record).payload == {"v": 1}
    json_io.write_private_text_file_atomic_unlocked(record, '{"v": 2}')
    assert json.loads(json_io.read_private_text(record)) == {"v": 2}
    json_io.write_private_bytes_file_atomic_unlocked(record, b'{"v": 3}')
    assert json_io._read_raw_file_bytes(record) == b'{"v": 3}'
    lines = folder / "lines.jsonl"
    json_io.append_private_jsonl_records_unlocked(lines, [{"n": 1}])
    json_io.append_private_jsonl_records_unlocked(lines, [{"n": 2}])
    with lines.open("a") as torn:
        torn.write('{"n": ')
    json_io.append_private_jsonl_records_unlocked(lines, [{"n": 3}])
    assert [json.loads(line)["n"] for line in lines.read_text().splitlines()] == [1, 2, 3]
    json_io.write_private_json_file_atomic_no_newline_unlocked(folder / "new/deeper/record.json", {"v": 4})
    assert json_io.read_json_object_report(folder / "new/deeper/record.json").payload == {"v": 4}
    with json_io.terminal_json_path(record) as retire:
        record.unlink()
        retire()
    assert not record.with_name("record.json.lock").exists()


@pytest.mark.parametrize("place", ["config", "logs/daily", *HOMES])
@pytest.mark.parametrize("linked", ["nothing", "data root", "above data root"])
def test_data_root_may_be_reached_through_a_link(tmp_path, place, linked):
    disk = tmp_path / "disk"
    (disk / "data" / place).mkdir(parents=True)
    link = tmp_path / "way"
    if linked == "data root":
        link.symlink_to(disk / "data", target_is_directory=True)
    elif linked == "above data root":
        link.symlink_to(disk, target_is_directory=True)
    root = {"nothing": disk / "data", "data root": link, "above data root": link / "data"}[linked]
    _every_way(root / place)


@pytest.mark.parametrize("level", ["config", "config/profiles"])
def test_folders_outside_a_home_may_be_moved_away_behind_a_link(tmp_path, level):
    folder = tmp_path / "data/config/profiles"
    folder.mkdir(parents=True)
    moved = tmp_path / "data" / level
    moved.rename(tmp_path / "elsewhere")
    moved.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    _every_way(folder)


@pytest.mark.parametrize("shared", ["link", "second name"])
def test_a_settings_file_may_be_a_link_or_have_a_second_name(tmp_path, shared):
    kept = tmp_path / "kept.json"
    kept.write_text('{"v": 1}')
    settings = tmp_path / "data/config/settings.json"
    settings.parent.mkdir(parents=True)
    settings.symlink_to(kept) if shared == "link" else os.link(kept, settings)
    assert json_io.read_json_object_report(settings).payload == {"v": 1}
    assert json.loads(json_io.read_private_text(settings)) == {"v": 1}
    json_io.append_private_text_unlocked(settings, "\n")
    assert kept.read_text() == '{"v": 1}\n'
    json_io.write_private_text_file_atomic_unlocked(settings, '{"v": 2}')
    assert json_io.read_json_object_report(settings).payload == {"v": 2}


@pytest.mark.parametrize("home", HOMES)
@pytest.mark.parametrize("level", ["home", "runs", "runs/r1"])
@pytest.mark.parametrize("above", [False, True])
def test_inside_a_home_a_link_is_refused_and_nothing_appears_behind_it(tmp_path, home, level, above):
    root = tmp_path / "data"
    person, other = root / home, root / "owners/local/other"
    for folder in (person, other):
        (folder / "runs/r1").mkdir(parents=True)
        (folder / "runs/r1/record.json").write_text('{"of": "%s"}' % folder.name)
    if above:  # 数据根经链接到达时，里面的规矩不变
        (tmp_path / "way").symlink_to(root, target_is_directory=True)
        person = tmp_path / "way" / home
    swapped, target = (person, other) if level == "home" else (person / level, other / level)
    swapped.rename(tmp_path / "aside")
    swapped.symlink_to(target, target_is_directory=True)
    before = {path: path.read_bytes() for path in other.rglob("*") if path.is_file()}
    record = person / "runs/r1/record.json"
    for refused in (
        lambda: json_io._read_raw_file_bytes(record),
        lambda: json_io.read_private_text(record),
        lambda: json_io.write_private_json_file_atomic_no_newline_unlocked(record, {"v": 1}),
        lambda: json_io.write_private_text_file_atomic_unlocked(record, "x"),
        lambda: json_io.append_private_jsonl_records_unlocked(record, [{"v": 1}]),
        lambda: json_io.append_private_jsonl_records_unlocked(record.with_name("new.jsonl"), [{"v": 1}]),
        lambda: json_io.write_private_json_file_atomic_no_newline_unlocked(record.parent / "deeper/new.json", {"v": 1}),
        lambda: open_private_regular(record.with_name("taken"), os.O_WRONLY | os.O_CREAT | os.O_EXCL),
        lambda: json_io.locked_json_path(record).__enter__(),
    ):
        with pytest.raises(OSError):
            refused()
    assert {path: path.read_bytes() for path in other.rglob("*") if path.is_file()} == before


def test_a_link_as_the_file_itself_is_refused_inside_a_home(tmp_path):
    person, other = tmp_path / HOMES[0], tmp_path / HOMES[1]
    person.mkdir(parents=True)
    other.mkdir(parents=True)
    (other / "record.json").write_text('{"of": "other"}')
    record = person / "record.json"
    record.symlink_to(other / "record.json")
    for refused in (lambda: json_io.read_private_text(record), lambda: json_io.append_private_text_unlocked(record, "x")):
        with pytest.raises(OSError):
            refused()
    assert (other / "record.json").read_text() == '{"of": "other"}'


@pytest.mark.parametrize("home", HOMES)
def test_a_home_is_known_by_its_place_alone(home):
    root = Path("/srv/Data")
    for path in (root / home, root / home / "runs/r1/record.json"):
        assert owner_home_by_layout(path) == owner_home_containing(path, root) == root / home
    for path in (root / "config/settings.json", root / "owners", root / "owners/local", root / "owners/providers/feishu/users"):
        assert owner_home_by_layout(path) is None and owner_home_containing(path, root) is None

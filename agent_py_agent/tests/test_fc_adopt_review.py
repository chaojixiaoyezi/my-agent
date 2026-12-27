"""旧文件搬进库、再导回旧版：没接成的原件不丢，提交以前什么都不删，落盘以后才收走原件。"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES

TASKS = ("workspace", "runtime", "workspaces", "w", "conversations", "session_tasks")
FAMILY = FAMILIES["user_ws_conv_session_task"]


@pytest.fixture
def person(tmp_path):
    root = tmp_path / "home" / "owners" / "local" / "alice"
    root.joinpath(*TASKS).mkdir(parents=True, mode=0o700)
    yield root
    kept_files.close_connections(root, scope="user")


@pytest.fixture
def gateway(tmp_path):
    root = tmp_path / "gateway"
    (root / "input_receipts").mkdir(parents=True)
    yield root
    kept_files.close_connections(root, scope="gateway")


def _old_file(person: Path, name: str, body: bytes = b"{}") -> Path:
    path = person.joinpath(*TASKS, name)
    path.write_bytes(body)
    os.utime(path, ns=(1_700_000_000_000_000_000,) * 2)
    return path


def _next_process(root: Path, scope: str = "user") -> None:
    kept_files.close_connections(root, scope=scope)
    kept_files._JUST_TAKEN_OVER.clear()  # caplog 留着出错的现场，刚才那次接的收尾对象也就一直在；换了进程就没有了


def test_a_file_that_could_not_be_read_at_the_switch_is_never_thrown_away(person, monkeypatch, caplog):
    good, closed = _old_file(person, "good.json"), _old_file(person, "closed.json", b'{"v": 1}')
    read = kept_files.OlderFiles.read

    def refuse(older, path):
        if path == closed:
            raise PermissionError(13, "Permission denied", str(path))
        return read(older, path)

    with monkeypatch.context() as patch:
        patch.setattr(kept_files.OlderFiles, "read", refuse)
        assert kept_files.exists(good) and not good.exists()
    assert closed.read_bytes() == b'{"v": 1}' and not kept_files.exists(closed)

    # 又能读了，但看不出切换以后有人动过它：不放回，也不删，说清楚。
    _next_process(person)
    with monkeypatch.context() as patch:
        patch.setattr(kept_files, "_untouched_since", lambda path, moment: moment > 0)
        assert not kept_files.exists(closed)
    assert closed.read_bytes() == b'{"v": 1}'
    assert "reason=no_row_and_older_than_switch" in caplog.text

    # 改好了权限（ctime 在切换以后）：接进来，原件收走。
    _next_process(person)
    closed.chmod(0o640)
    assert kept_files.read(closed) == b'{"v": 1}' and not closed.exists()


def test_a_leftover_whose_row_is_in_the_database_is_removed(person):
    path = _old_file(person, "a.json", b'{"v": 1}')
    kept_files.write(path, b'{"v": 2}')
    _old_file(person, "a.json", b'{"v": 1}')
    _next_process(person)
    assert kept_files.read(path) == b'{"v": 2}' and not path.exists()


def test_a_relative_root_waits_for_the_commit_too(gateway, monkeypatch):
    monkeypatch.chdir(gateway.parent)
    told = []
    with kept_files.transaction(Path("gateway")):
        kept_files.after_commit(Path("gateway"), lambda: told.append("relative"))
        kept_files.after_commit(gateway, lambda: told.append("absolute"))
        assert told == []
    assert told == ["relative", "absolute"]


def test_marks_of_a_rolled_back_switch_are_forgotten(person):
    _old_file(person, "a.json")
    with pytest.raises(RuntimeError, match="stop"), kept_files.transaction(person, scope="user"):
        kept_files.switch_family(person, FAMILY)
        kept_files.switch_family(person, FAMILY)
        assert kept_files.is_enabled(person, scope="user")
        raise RuntimeError("stop")
    assert not kept_files.is_family_marked(person, FAMILY)
    assert not kept_files.is_enabled(person, scope="user")
    assert kept_files.read(person.joinpath(*TASKS, "a.json")) == b"{}"


def test_one_receipt_with_odd_fields_does_not_stop_the_gateway(gateway, caplog):
    folder = gateway / "input_receipts"
    (folder / "good.json").write_text(json.dumps({"state": "consumed", "status": "delivered"}))
    (folder / "odd.json").write_text(json.dumps({"state": "open", "status": ["not", "a", "word"]}))
    kept_files.enable_gateway_on_startup(gateway)
    assert kept_files.exists(folder / "good.json") and not (folder / "good.json").exists()
    assert (folder / "odd.json").exists()
    assert "OLDER_SOURCE_HELD" in caplog.text


@pytest.mark.parametrize("durable", [True, False])
def test_originals_go_only_when_their_rows_are_on_the_disk(person, monkeypatch, durable):
    path = _old_file(person, "a.json", b'{"v": 1}')
    real, seen = kept_files.transaction, []

    @contextmanager
    def watch(root, **options):
        counters = "SELECT family, changes FROM kept_families ORDER BY family"
        with real(root, **options) as conn:
            before = conn.execute(counters).fetchall()
            yield conn
            # 值没变的提交一页都不写、也就不落盘，前面那笔还是没有着落。
            changed = conn.execute(counters).fetchall() != before
        seen.append((options.get("durable", True), path.exists(), changed))

    with real(person, scope="user", durable=durable):
        assert kept_files.read(path) == b'{"v": 1}'
        assert path.exists()
        monkeypatch.setattr(kept_files, "transaction", watch)
    assert not path.exists()
    # 外层没有落盘，就先补一笔落盘的提交，那时原件还在；外层已经落盘，不多写。
    assert seen == ([] if durable else [(True, True, True)])


def test_originals_stay_when_the_disk_does_not_take_the_rows(person, monkeypatch, caplog):
    path = _old_file(person, "a.json", b'{"v": 1}')
    real = kept_files.transaction

    @contextmanager
    def full(*_args, **_options):
        raise sqlite3.OperationalError("database or disk is full")
        yield

    with real(person, scope="user", durable=False):
        assert kept_files.read(path) == b'{"v": 1}'
        monkeypatch.setattr(kept_files, "transaction", full)
    assert path.read_bytes() == b'{"v": 1}'
    assert "OLDER_SOURCE_KEPT_FOR_NOW" in caplog.text


def test_the_way_back_keeps_a_different_original_beside_the_row(gateway):
    path = gateway / "input_receipts" / "a.json"
    kept_files.enable_gateway_on_startup(gateway)
    kept_files.write(path, b'{"v": 2}')
    same = gateway / "input_receipts" / "same.json"
    kept_files.write(same, b'{"v": 3}')
    path.write_bytes(b'{"v": 1}')
    same.write_bytes(b'{"v": 3}')
    kept_files.export_all(gateway)
    assert path.read_bytes() == b'{"v": 2}' and same.read_bytes() == b'{"v": 3}'
    aside = [p for p in path.parent.iterdir() if p.name.startswith("a.json.older-")]
    assert [p.read_bytes() for p in aside] == [b'{"v": 1}']
    assert len(list(path.parent.iterdir())) == 3

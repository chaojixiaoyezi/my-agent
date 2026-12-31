"""协作和使用摘要的受管文件合同。所有别名均在同一个临时项目中。"""
import hashlib
import os

import pytest

from agent_py_agent.agent.assets.usage_store import file_hasher
from agent_py_agent.agent.collaboration import CollaborationStore
from agent_py_agent.agent.collaboration.external_mailbox_adapter import (
    create_external_mailbox_layout,
)
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.io.jsonl import append_jsonl


@pytest.fixture(params=["owners/local/main", "owners/providers/feishu/users/u"])
def project(tmp_path, request):
    folder = tmp_path / request.param / "project"
    folder.mkdir(parents=True)
    return folder


def test_invalid_board_does_not_prevent_construction(project, caplog):
    root = project / "collaboration"
    root.symlink_to(project / "absent", target_is_directory=True)
    store = CollaborationStore(root)
    assert "COLLABORATION_DIRECTORY_REFUSED" in caplog.text
    assert not (project / "absent").exists()
    root.unlink()
    store.add_participant({"case_id": "test", "agent_id": "agent"})
    assert (root / "participants/test.jsonl").is_file()


def test_case_enumeration_uses_the_managed_directory(project):
    store = CollaborationStore(project / "collaboration")
    moved = store.root / "previous"
    store.cases_dir.rename(moved)
    store.cases_dir.symlink_to(moved, target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        store._all_cases()
    store.cases_dir.unlink()
    moved.rename(store.cases_dir)
    assert store._all_cases() == []


def test_usage_digest_accepts_a_second_name_but_no_link(project):
    path = project / "script"
    path.write_bytes(b"content")
    os.link(path, project / "other")
    (project / "alias").symlink_to(path)
    digest = file_hasher(project)
    assert digest(str(path)) == digest(str(project / "other")) == hashlib.sha256(b"content").hexdigest()
    assert digest(str(project / "alias")) == digest(str(project)) == ""


def test_private_append_requires_a_single_regular_file(project):
    path = project / "events.jsonl"
    path.touch()
    os.link(path, project / "old")
    with pytest.raises(NoFollowPathError):
        append_jsonl(path, {"seq": 1})
    assert path.stat().st_size == 0


def test_moved_project_keeps_one_private_ledger(tmp_path):
    moved = tmp_path / "moved"
    moved.mkdir()
    project = tmp_path / "project"
    project.symlink_to(moved, target_is_directory=True)
    store = CollaborationStore(project / "collaboration")
    request = {"case_id": "test", "agent_id": "agent"}
    store.add_participant(request)
    path = moved / "collaboration/participants/test.jsonl"
    data = path.read_bytes()
    os.link(path, moved / "old")
    with pytest.raises(NoFollowPathError):
        store.add_participant(request)
    assert path.read_bytes() == data
    (moved / "old").unlink()
    store.add_participant(request)
    assert len(path.read_bytes().splitlines()) == 2


def test_mailbox_actor_is_managed_below_granted_root(tmp_path):
    mailbox = tmp_path / "mail"
    (mailbox / "original").mkdir(parents=True)
    actor = mailbox / "helper"
    actor.symlink_to(mailbox / "original", target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        create_external_mailbox_layout(mailbox, "helper")
    actor.unlink()
    assert create_external_mailbox_layout(mailbox, "helper").actor_inbox_path.parent.is_dir()

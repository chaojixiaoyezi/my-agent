"""发布批号只标识代际，期间新增的正常会话引用仍必须在退役前生效。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.tests.test_storage_linux_no_birthtime import (
    _owner,
    _row,
    _source,
    _store,
    _without_birth,
)


@pytest.mark.parametrize("feishu", [False, True])
def test_same_owner_revision_still_rechecks_new_conversation(tmp_path, monkeypatch, feishu):
    root, layout = _owner(tmp_path, monkeypatch, feishu)
    store = _store(root, "one")
    item = _row(store, 1)
    assert bodies.activate_workspace(root, store, layout=layout)["state"] == "active"
    _without_birth(monkeypatch, root, store.db_path)
    work = bodies.WorkspacePass(layout=layout)
    for _ in range(32):
        if work.check(root) == "ready":
            break
    assert work.selected == store.db_path
    stamp = bodies._pin_owner_stamp(root)
    assert stamp and not (root / "conversations/threads/sample.json").exists()
    _source(root, item)
    assert bodies._pin_owner_stamp(root) == stamp and bodies._pin_batch(root) is work.batch

    store._short_body_ticket.pin_batch = work.batch
    now = datetime.now(UTC) + timedelta(days=8)
    result = bodies.retire_owner_short_bodies(root, store, now=now)
    assert result["state"] == "references_pending"
    for _ in range(32):
        result = bodies.retire_owner_short_bodies(root, store, now=now)
        if result["state"] == "complete":
            break
    assert result["state"] == "complete" and result["counts"] == {"pinned": 1}
    assert store._content_file(item.id).is_file()

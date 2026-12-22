"""全体用户共用的到期索引写坏了：先保全再重建，网关照常启动；各 owner 的 store.json 仍是账本，原启动补扫把他们重新登记。"""
import gc
import random
from collections import OrderedDict

import pytest

from agent_py_agent.agent.scheduler import due_index
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.tests.test_res_w14_scheduler_history_self_heal import _create_job


@pytest.mark.parametrize("damage", [
    lambda content: content[: len(content) // 2],
    lambda content: content[:100] + random.Random(2).randbytes(3996) + content[4096:],
    lambda content: random.Random(1).randbytes(len(content)),
], ids=["cut_in_half", "schema_page", "random_bytes"])
def test_damaged_shared_due_index_is_rebuilt_from_the_owner_ledgers(tmp_path, monkeypatch, caplog, damage):
    monkeypatch.setattr(due_index, "_SCHEMA_INITIALIZED_DBS", OrderedDict())
    path = tmp_path / "global_index" / "scheduler_due.sqlite3"
    _create_job(SchedulerRepository(
        tmp_path / "owners" / "providers" / "feishu" / "users" / "ou_other" / "data" / "scheduler",
        owner_provider="feishu", owner_kind="user", owner_id="ou_other", due_index=SchedulerDueIndex(path),
    ), now=1000.0, name="monitor")
    due = SchedulerDueIndex(path).snapshot()
    assert [row.owner_id for row in due] == ["ou_other"]

    # 新进程：没有上一代验证过的库，上一代的 WAL 已并回主文件，留下的主文件写坏了。
    due_index._SCHEMA_INITIALIZED_DBS.clear()
    gc.collect()
    for tail in ("-wal", "-shm"):
        path.with_name(path.name + tail).unlink(missing_ok=True)
    path.write_bytes(damage(path.read_bytes()))

    started = SchedulerDueIndex(path)

    assert started.repair_legacy_owner_ledgers(tmp_path / "owners")["indexed"] == 1
    assert started.snapshot() == due
    assert f"SCHEDULER_DUE_INDEX_REBUILT path={path}" in caplog.text

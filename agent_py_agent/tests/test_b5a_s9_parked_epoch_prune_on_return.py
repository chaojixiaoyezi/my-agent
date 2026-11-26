"""B5A-S9：退役时仍借出中的连接归还后，该库已无活连接就删掉停放代次表项。

- T5A-23：退役一个仍有借出中连接的库，代次表项保留（借出的连接归还时据此不再停放）；原实现在它归还、关闭之后不删
  表项，要等下一次退役该库，动态库路径的表项就一直留着。现在归还关闭时复核：该库已无活连接即删；同库仍有别的借出中
  连接时保留，等最后一条归还。
"""
from __future__ import annotations

import os
import threading
from pathlib import Path

from agent_py_agent.agent.runtime_db import recovery_guard
from agent_py_agent.tests.test_t4_r1_parking_review import (  # noqa: F401 - _drain_parked 是自动夹具
    _drain_parked,
    _hold,
    _parked,
    _seed,
    _start,
)

# 跨线程等待的上限（秒）。
_WAIT_SECONDS = 10.0


# LLM: 另一线程借出一条可停放连接并占着，返回放行函数；放行后等线程结束并核对它已归还。
# 函数用途: 开始一次借用并返回结束它的函数。
def _borrow(path):
    holding, release = threading.Event(), threading.Event()
    thread, box = _start(_hold(path, holding, release))
    assert holding.wait(_WAIT_SECONDS)

    # LLM: 放行借用线程，等它归还连接后返回。
    # 函数用途: 结束这次借用。
    def finish():
        release.set()
        thread.join(_WAIT_SECONDS)
        assert not thread.is_alive() and box.get("value") == "returned", box

    return finish


# LLM: 退役时唯一的连接借出中：表项保留；它归还（不再停放、直接关闭）之后表项随即删除，不必再退役一次。
# 函数用途: 锁定最后一条借出连接归还时删掉代次表项。
def test_returning_the_last_borrowed_connection_drops_the_epoch_entry(tmp_path):
    path = tmp_path / "busy.sqlite3"
    _seed(path)
    target = Path(os.path.abspath(path))
    finish = _borrow(path)
    recovery_guard.retire_parked_runtime_connections(target)
    assert target in recovery_guard._PARKED_EPOCHS, "借出中的连接还活着，表项保留"
    finish()
    assert _parked(path) == [], "退役之前借出的连接归还时不再停放"
    assert target not in recovery_guard._PARKED_EPOCHS, "撤修复：表项要留到下一次退役该库"


# LLM: 同库两条借出中的连接：先归还的一条关闭后另一条仍活着，表项保留；最后一条归还后删除。
# 函数用途: 锁定仍有活连接时不删表项。
def test_the_entry_stays_until_the_last_borrowed_connection_returns(tmp_path):
    path = tmp_path / "busy.sqlite3"
    _seed(path)
    target = Path(os.path.abspath(path))
    first, second = _borrow(path), _borrow(path)
    recovery_guard.retire_parked_runtime_connections(target)
    epoch = recovery_guard._PARKED_EPOCHS.get(target)
    first()
    assert recovery_guard._PARKED_EPOCHS.get(target) == epoch, "另一条借出中的连接还活着，表项保留"
    second()
    assert target not in recovery_guard._PARKED_EPOCHS
    assert _parked(path) == []

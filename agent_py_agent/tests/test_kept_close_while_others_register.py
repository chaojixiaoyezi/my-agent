"""停网关时关数据库：别的线程正好在登记新的一类，关的那一步不能报错退出（12-26 断电演练里真碰到过一次）。"""
from __future__ import annotations

import threading

from agent_py_agent.agent.user_space import kept_files


def test_closing_one_root_while_other_threads_register_families(tmp_path):
    gone, stays = tmp_path / "gateway", tmp_path / "somebody"
    done = threading.Event()

    def register(number: int) -> None:
        turn = 0
        while not done.is_set():
            turn += 1
            kept_files._ENABLED_FAMILIES.add(f"user:{stays}:family-{number}-{turn % 500}")
            kept_files._CHECKED_LEGACY_FAMILIES.add(f"user:{stays}:family-{number}-{turn % 500}")
            if turn % 500 == 0:
                kept_files.close_connections(stays, scope="user")

    others = [threading.Thread(target=register, args=(number,)) for number in range(4)]
    for one in others:
        one.start()
    try:
        for _ in range(3000):
            kept_files._ENABLED_FAMILIES.add(f"gateway:{gone}:requests")
            kept_files.close_connections(gone, scope="gateway")
            assert f"gateway:{gone}:requests" not in kept_files._ENABLED_FAMILIES
    finally:
        done.set()
        for one in others:
            one.join()
        kept_files.close_connections(stays, scope="user")

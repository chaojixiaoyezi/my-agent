"""A benign same-owner startup failure releases only the retired SDK's own task."""
from __future__ import annotations

import asyncio
import gc
import json
import queue
import threading
import weakref
from importlib.metadata import version

import pytest
from lark_oapi.ws import client as sdk

from agent_py_agent.agent.adapter import feishu_ws
from agent_py_agent.agent.adapter.protocol import FeishuEventDisposition


@pytest.mark.parametrize("separate_cache_loop", [False, True], ids=["common-loop", "separate-cache-loop"])
@pytest.mark.parametrize("failure", ["exhausted", "client-response"])
def test_failed_start_retires_owned_sdk_cache_and_truly_exits(monkeypatch, capsys, separate_cache_loop, failure):
    transport_loop = asyncio.new_event_loop()
    observed = queue.SimpleQueue()
    audit = {"attempts": 0, "exits": 0, "cache_loop": None, "other": None}
    weak_cache, weak_cron, weak_client = [], [], []
    transport = feishu_ws.FeishuWsClient(
        app_id="cli_own_synthetic_lab", app_secret="own-synthetic-only",
        on_payload=lambda _: FeishuEventDisposition("accepted"),
    )
    count = 12
    original_init = sdk.Client.__init__

    async def unrelated():
        await asyncio.Event().wait()

    def construct(inner, *args, **kwargs):
        if not separate_cache_loop:
            asyncio.set_event_loop(transport_loop)
        original_init(inner, *args, **kwargs)
        cache = inner._cache
        cron = cache._cron
        assert isinstance(cron, asyncio.Task)
        assert (cron.get_loop() is transport_loop) is not separate_cache_loop
        if audit["other"] is None:
            audit["cache_loop"] = cron.get_loop()
            audit["other"] = cron.get_loop().create_task(unrelated())
        assert cron.get_loop() is audit["cache_loop"] and not audit["other"].done()
        weak_client.append(weakref.ref(inner))
        weak_cache.append(weakref.ref(cache))
        weak_cron.append(weakref.ref(cron))

    def unavailable(inner):
        audit["attempts"] += 1
        inner._reconnect_count = inner._reconnect_nonce = 0
        if failure == "client-response":
            raise sdk.ClientException(400, "ordinary synthetic discovery response")
        raise sdk.ServerException(503, "ordinary synthetic discovery unavailable")

    class NoClockDelay(threading.Event):
        def wait(self, timeout=None):
            if audit["attempts"] == count:
                observed.put(transport.close().status)
            return self.is_set()

    def exited():
        audit["exits"] += 1

    monkeypatch.setattr(sdk, "loop", transport_loop)
    monkeypatch.setattr(sdk.Client, "__init__", construct)
    monkeypatch.setattr(sdk.Client, "_get_conn_url", unavailable)
    transport._stop_event = NoClockDelay()
    worker = feishu_ws.run_ws_client_thread(transport, exited)
    worker.join(timeout=20)
    assert not worker.is_alive()
    try:
        assert observed.get_nowait() == "stop_requested"
        assert (audit["attempts"], audit["exits"]) == (count, 1)
        gc.collect()
        remaining = sum((task := ref()) is not None and not task.done() for ref in weak_cron)
        caches = sum(ref() is not None for ref in weak_cache)
        clients = sum(ref() is not None for ref in weak_client)
        assert not audit["other"].done()
        with capsys.disabled():
            print("738_RETIRED " + json.dumps({
                "sdk": version("lark-oapi"), "failure": failure, "split_loop": separate_cache_loop,
                "starts": audit["attempts"], "worker_exited": not worker.is_alive(), "exits": audit["exits"],
                "cache_crons": remaining, "cache_objects": caches, "sdk_clients": clients,
                "unrelated_alive": not audit["other"].done(),
            }, sort_keys=True))
        assert remaining == caches == 0, f"{count} 次合法启动结束后仍有 {remaining} 个清理任务、{caches} 个 SDK 缓存"
        assert clients <= 1
    finally:
        # The fixture created and owns these loops. No production task enumeration is involved.
        for loop in dict.fromkeys((audit["cache_loop"], transport_loop)):
            if loop is not None:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()

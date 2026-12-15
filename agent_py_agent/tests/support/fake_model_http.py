"""测试专用的模型末跳替身；保留真实的排队、选池、超时和响应生命周期。"""

from __future__ import annotations

import time
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.backends import gateway_helpers as gateway
from agent_py_agent.agent.backends import keepalive_transport


class MissingModelResponse(AssertionError):
    """未提供内存响应不是网络错误，不能进入传输重试。"""


class FakeModelHTTP:
    """仅显式使用夹具的测试生效；不改标准库或其他 HTTP 客户端。"""

    def __init__(self, monkeypatch, nodeid):
        self.nodeid = nodeid
        self.handlers = ()
        self.capacities = []
        self._answer = None
        self._pool = True
        self._proxies = {}

        # 两个模块只看见自己的 request 视图。主机代理不参与选路；代理合同可注入合成配置。
        request = SimpleNamespace(
            Request=urllib.request.Request,
            HTTPHandler=urllib.request.HTTPHandler,
            HTTPSHandler=urllib.request.HTTPSHandler,
            ProxyHandler=self._proxy_handler,
            getproxies=lambda: {},
            build_opener=self._build_opener,
        )
        local = SimpleNamespace(request=request, parse=urllib.parse, error=urllib.error)
        monkeypatch.setattr(gateway, "urllib", local)
        monkeypatch.setattr(keepalive_transport, "urllib", local)
        monkeypatch.setattr(gateway, "pooled_urlopen", self._pooled)
        monkeypatch.setattr(gateway, "keepalive_target", self._target)

    def respond(self, answer, *, pool=True, proxies=None):
        """默认跟随真实信封；pool=False 只让本用例改走 opener。"""
        self._answer = answer
        self._pool = pool
        self._proxies = dict(proxies or {})

    def _target(self, pool, url):
        return keepalive_transport.keepalive_target(pool if self._pool else None, url)

    def _proxy_handler(self, proxies=None):
        return urllib.request.ProxyHandler(self._proxies if proxies is None else proxies)

    def _build_opener(self, *handlers):
        self.handlers = handlers
        return SimpleNamespace(open=self._direct)

    def _direct(self, req, *, timeout):
        return self._send(req, timeout, 0)

    def _pooled(self, target, req, options):
        return self._send(req, options.read_timeout, target.pool.max_idle_per_key)

    def _send(self, req, timeout, capacity):
        if self._answer is None:
            host = urllib.parse.urlsplit(req.full_url).hostname
            raise MissingModelResponse(f"{self.nodeid}: 模型 HTTP 未设置假响应，未发送到 {host}")
        self.capacities.append(capacity)
        return self._answer(req, timeout=timeout)

    def assert_missing(self, url):
        """只调用已绑定的内存替身，缺桩反例不会把请求交给真实 opener 或连接池。"""
        assert gateway.urllib.request.build_opener == self._build_opener
        assert gateway.pooled_urlopen == self._pooled
        req = urllib.request.Request(url)
        target = SimpleNamespace(pool=SimpleNamespace(max_idle_per_key=64))
        options = SimpleNamespace(read_timeout=30)
        opener = self._build_opener()
        started = time.perf_counter()
        with pytest.raises(MissingModelResponse) as direct:
            opener.open(req, timeout=options.read_timeout)
        with pytest.raises(MissingModelResponse) as pooled:
            self._pooled(target, req, options)
        assert time.perf_counter() - started < 2
        for failure in (direct, pooled):
            assert self.nodeid in str(failure.value)
            assert urllib.parse.urlsplit(url).hostname in str(failure.value)
        assert not self.capacities

"""LLM: 三方复审 H03（= GPT-6 Pro P1-02）回归：owner 出站策略收窄时 web_search 的真实请求也要逐跳过闸、固定 IP。

- 收窄策略下内置 provider 不再走 urllib.urlopen（它会自行解析 DNS、自动跟随重定向）；每一跳（含重定向）先过与 web_fetch
  相同的网络闸，再按判定 IP 连接，原主机名保持在 Host/SNI。
- 被拒绝的重定向目标从不建立连接；失败按原 provider 失败口径记录，带出站原因码。
- 不带受检传输的自定义 provider 在收窄策略下失败关闭（EGRESS_TRANSPORT_UNCHECKED），不调用它自己的传输。
- 未收窄（无策略/开放）时 urlopen 路径逐字节不变（Option B 开放模式契约）。
测试不联网：DNS 解析与固定连接都由测试替身提供，并记录每一次连接。
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request

import pytest

from agent_py_agent.agent.contracts.gates.network_safety import NetworkEgressPolicy
from agent_py_agent.agent.tooling import web_fetch_runtime, web_search
from agent_py_agent.agent.tooling.web_search import (
    BingHtmlProvider,
    WebSearchProvider,
    WebSearchTool,
)

_BING_PAGE = (
    '<ol><li class="b_algo"><h2><a href="https://docs.example.com/guide">Example guide</a></h2>'
    '<div class="b_caption"><p>Example snippet</p></div></li></ol>'
)
_ADDRESSES = {
    "www.bing.com": ("93.184.216.20",),
    "elsewhere.example.org": ("93.184.216.30",),
    "metadata.example.net": ("169.254.169.254",),
}


class _Response:
    def __init__(self, status, body=b"", location=""):
        self.status, self.reason, self._body = status, "OK" if status < 300 else "Moved", body
        self.headers = {"Content-Type": "text/html; charset=utf-8", **({"Location": location} if location else {})}

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def read(self, amount=-1):
        return self._body if amount is None or amount < 0 else self._body[:amount]


class _Connection:
    def close(self):
        pass


# 函数用途: 安装测试 DNS 与固定连接替身；返回解析记录与连接记录（主机、固定 IP、端口、URL）。
@pytest.fixture
def transport(monkeypatch):
    resolved: list[str] = []
    connected: list[tuple[str, str, int, str]] = []
    script: dict[str, _Response] = {}

    def resolve(host):
        resolved.append(host)
        return _ADDRESSES.get(host, ("93.184.216.99",))

    def send_pinned(hop):
        connected.append((hop.target.host, hop.target.ip, hop.target.port, hop.url))
        return _Connection(), script[hop.url]

    def no_urlopen(*_args, **_kwargs):
        raise AssertionError("收窄策略下不能走 urllib.urlopen（自行解析 DNS、自动跟随重定向）")

    monkeypatch.setattr(web_search, "_default_network_resolver", resolve)
    monkeypatch.setattr(web_fetch_runtime, "_send_pinned", send_pinned)
    monkeypatch.setattr(urllib.request, "urlopen", no_urlopen)
    return resolved, connected, script


def _bing_url(query):
    return "https://www.bing.com/search?" + urllib.parse.urlencode({"q": query, "setlang": "en"})


def _tool(policy, providers=None):
    tool = WebSearchTool(timeout=5, providers=providers or [BingHtmlProvider(timeout=5)])
    tool.network_egress_policy = policy
    return tool


def test_restricted_policy_search_connects_only_to_the_gate_pinned_address(transport):
    resolved, connected, script = transport
    script[_bing_url("units")] = _Response(200, _BING_PAGE.encode())
    outcome = _tool(NetworkEgressPolicy("public_only", source="default")).execute({"query": "units"})
    assert outcome.ok, outcome.output
    assert json.loads(outcome.output)["results"][0]["url"] == "https://docs.example.com/guide"
    assert connected == [("www.bing.com", "93.184.216.20", 443, _bing_url("units"))]
    assert "www.bing.com" in resolved


def test_restricted_policy_redirect_to_a_denied_hop_is_never_connected(transport):
    _resolved, connected, script = transport
    script[_bing_url("meta")] = _Response(302, location="https://metadata.example.net/latest/meta-data")
    outcome = _tool(NetworkEgressPolicy("public_only", source="default")).execute({"query": "meta"})
    assert not outcome.ok and outcome.error_code == "TOOL_UNAVAILABLE"
    failures = json.loads(outcome.output)["provider_failures"]
    assert failures[0]["provider"] == "bing_html" and failures[0]["error"].startswith(("EGRESS_", "NETWORK_"))
    assert [hop[0] for hop in connected] == ["www.bing.com"]


def test_allowlist_policy_redirect_outside_the_allowlist_is_never_connected(transport):
    _resolved, connected, script = transport
    script[_bing_url("away")] = _Response(302, location="https://elsewhere.example.org/landing")
    policy = NetworkEgressPolicy("allowlist", allow=("www.bing.com:443",), source="explicit")
    outcome = _tool(policy).execute({"query": "away"})
    assert not outcome.ok
    failures = json.loads(outcome.output)["provider_failures"]
    assert failures[0]["error"] == "EGRESS_NOT_ALLOWLISTED"
    assert [hop[0] for hop in connected] == ["www.bing.com"]


def test_restricted_policy_http_error_keeps_the_provider_failure_shape(transport):
    _resolved, _connected, script = transport
    script[_bing_url("busy")] = _Response(503, b"busy")
    outcome = _tool(NetworkEgressPolicy("public_only", source="default")).execute({"query": "busy"})
    assert not outcome.ok
    assert json.loads(outcome.output)["provider_failures"] == [{"provider": "bing_html", "error": "HTTP 503"}]


def test_custom_provider_without_checked_transport_fails_closed_under_restriction(transport):
    calls = []

    class _OwnTransport(WebSearchProvider):
        name = "own_transport"
        endpoint = ("www.bing.com", 443)

        def search(self, query, limit):
            calls.append(query)
            return [{"source": "x", "title": "t", "url": "https://docs.example.com/a", "snippet": "s"}]

    outcome = _tool(NetworkEgressPolicy("public_only", source="default"), [_OwnTransport()]).execute({"query": "q"})
    assert not outcome.ok and calls == []
    assert json.loads(outcome.output)["provider_failures"][0]["error"] == "EGRESS_TRANSPORT_UNCHECKED"
    # 未收窄时自定义 provider 行为不变。
    assert _tool(None, [_OwnTransport()]).execute({"query": "q"}).ok and calls == ["q"]


# 普通 owner 的 open 出站层也走逐跳校验传输（test_b2w2_net_default_egress_open 覆盖）；只有无 owner 出站层保持 urlopen。
@pytest.mark.parametrize("policy", [None])
def test_unrestricted_policy_keeps_the_urlopen_path(monkeypatch, transport, policy):
    _resolved, connected, _script = transport
    opened = []

    class _UrlopenResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def read(self, amount):
            return _BING_PAGE.encode()[:amount]

        def close(self):
            pass

    def urlopen(request, timeout):
        opened.append((request.full_url, timeout))
        return _UrlopenResponse()

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    outcome = _tool(policy).execute({"query": "units"})
    assert outcome.ok and opened == [(_bing_url("units"), 5)] and connected == []

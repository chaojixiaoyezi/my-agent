"""741/745: a plain-http authenticated request builds no TLS context and still refuses redirects."""
import http.client
import http.server
import threading
import urllib.error
import urllib.request

import pytest

from agent_py_agent.agent.common import authenticated_http


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:1/elsewhere")
            self.end_headers()
            return
        body = self.headers.get("Authorization", "").encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()
    thread.join()


def test_plain_http_request_creates_no_tls_context_and_keeps_auth(server, monkeypatch):
    created = []
    original = http.client._create_https_context
    monkeypatch.setattr(http.client, "_create_https_context",
                        lambda *a, **k: created.append(a) or original(*a, **k))
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    for _ in range(20):
        request = urllib.request.Request(server + "/ok", headers={"Authorization": "Bearer lab-synthetic-placeholder"})
        with authenticated_http.open_authenticated_request(request, timeout=5) as response:
            assert response.read() == b"Bearer lab-synthetic-placeholder"
    assert created == []


def test_plain_http_redirect_is_still_refused(server, monkeypatch):
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    request = urllib.request.Request(server + "/redirect", headers={"Authorization": "Bearer lab-synthetic-placeholder"})
    with pytest.raises(urllib.error.HTTPError) as caught:
        authenticated_http.open_authenticated_request(request, timeout=5)
    assert caught.value.code == 302
    caught.value.close()


def test_https_request_keeps_the_stock_tls_opener(monkeypatch):
    created = []
    original = http.client._create_https_context
    monkeypatch.setattr(http.client, "_create_https_context",
                        lambda *a, **k: created.append(a) or original(*a, **k))
    request = urllib.request.Request("https://127.0.0.1:1/", headers={"Authorization": "Bearer lab-synthetic-placeholder"})
    with pytest.raises(urllib.error.URLError):
        authenticated_http.open_authenticated_request(request, timeout=2)
    assert len(created) == 1

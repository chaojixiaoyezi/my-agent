"""真实 Gateway 往返中，预热后的日常请求不再进入解释器导入表。"""

import builtins
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from agent_py_agent.agent.gateway_parts import http_handlers
from agent_py_agent.tests.test_gateway_delegated_scope_contract import (
    _gateway,
    _message,
    _post,
    _workspace,
)


def test_warmed_http_admission_progress_and_control_do_not_reimport(tmp_path, monkeypatch):
    with _gateway(tmp_path, monkeypatch) as (server, agent, _paths):
        directory = agent.home_paths.owner_home_dir / "workspace" / "imports"
        directory.mkdir(parents=True)

        def ordinary_request(index):
            body = _message("独立排队", workspace=_workspace(directory))
            if index % 2:
                body.pop("metadata")
            status, receipt = _post(server, agent, "/ask", body)
            assert status == 202 and receipt["workspace_path"] == str(directory.resolve()), receipt
            request_id = receipt["request_id"]
            status, result = _post(server, agent, f"/result/{request_id}", None, method="GET")
            assert status == 202 and result["request_id"] == request_id, result
            status, progress = _post(server, agent, f"/progress/{request_id}", None, method="GET")
            assert status == 200 and progress["request_id"] == request_id, progress
            status, status_page = _post(server, agent, "/status", None, method="GET")
            assert status == 200 and isinstance(status_page, dict)
            status, help_page = _post(server, agent, "/control", _message("", command="/help"))
            assert status == 200 and help_page["ok"] is True, help_page

        ordinary_request(0)
        ordinary_request(1)
        imports = []
        lock = Lock()
        original_import = builtins.__import__

        def observed_import(name, globals=None, locals=None, fromlist=(), level=0):
            if globals is http_handlers.__dict__:
                with lock:
                    imports.append((name, tuple(fromlist or ())))
            return original_import(name, globals, locals, fromlist, level)

        with monkeypatch.context() as capture:
            capture.setattr(builtins, "__import__", observed_import)
            with ThreadPoolExecutor(max_workers=4) as workers:
                list(workers.map(ordinary_request, range(8)))
        assert not imports, imports

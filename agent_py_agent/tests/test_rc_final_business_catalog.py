"""确定性交错验证业务登记与并发工具目录更新。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Event, current_thread
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import business_api
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams


@pytest.mark.parametrize('owner_id', ('local/main', 'providers/feishu/users/rc-final'))
def test_business_catalog_refresh_serializes_with_other_entries(tmp_path, monkeypatch, owner_id):
    registry = ToolRegistry(ToolRegistryParams(
        workspace_root=tmp_path,
        owner_scope_root=str(tmp_path) if owner_id != 'local/main' else '',
        operation_owner_id=owner_id,
        max_chars=1000,
        max_entries=20,
        max_matches=10,
        web_max_chars=1000,
        http_timeout=10,
        catalog_limit=10,
        retrieval_limit=3,
        vector_search_enabled=False,
        defer_mcp_connect=True,
    ))
    agent = SimpleNamespace(tools=registry, config=SimpleNamespace(business_spaces_enabled=True))
    ready = {'spaces.list'}
    monkeypatch.setattr(business_api, '_local_business_services',
        lambda _: SimpleNamespace(ready=ready.__contains__, _default_projection=False))
    business_api.register_business_tools(agent)
    previous = registry.tools['business_space']
    assert 'read_business_asset' not in registry.tools
    read_file = registry.tools['read_file']
    registry.update_tools({'read_file': None})
    generation = registry._tool_registry_generation
    ready.add('assets.get')

    acquiring = Event()
    main = current_thread()
    catalog_lock = registry._tool_catalog_lock

    class _ObservedCatalogLock:
        def __enter__(self):
            if current_thread() is not main:
                acquiring.set()
            return catalog_lock.__enter__()

        def __exit__(self, *exc):
            return catalog_lock.__exit__(*exc)

    monkeypatch.setattr(registry, '_tool_catalog_lock', _ObservedCatalogLock())
    with ThreadPoolExecutor(max_workers=1) as worker:
        with registry._mcp_prepare_lock:
            with registry._tool_catalog_lock:
                refresh = worker.submit(business_api.register_business_tools, agent)
                assert acquiring.wait(5), '业务登记未尝试取得目录锁'
                assert registry.tools['business_space'] is previous
                assert 'read_business_asset' not in registry.tools
                registry.update_tools({'read_file': read_file})
                assert registry._tool_registry_generation == generation + 1
            # 即使另一条链持有 MCP 准备锁，业务目录仍可提交。
            refresh.result(timeout=5)

    current = registry.tools['business_space']
    asset_reader = registry.tools['read_business_asset']
    assert current is not previous
    assert set(current._ready_action_names) == {'spaces.list', 'assets.get'}
    assert registry.tools['read_file'] is read_file
    assert registry._tool_registry_generation == generation + 2
    business_api.register_business_tools(agent)
    assert registry.tools['business_space'] is current
    assert registry.tools['read_business_asset'] is asset_reader
    assert registry._tool_registry_generation == generation + 2

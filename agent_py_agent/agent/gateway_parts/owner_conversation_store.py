# LLM: 模型配置、插件与C历史共用原owner会话路径；显式config/home叶子不加载Agent、不另算路径或复制线程账本。
# 模块用途: 按原运行目录解析器组装会话Store；被动历史只读打开，不能创建冷用户目录。

from __future__ import annotations

from types import SimpleNamespace


# LLM: 冷 owner 沿原 canonical 地址组装 Store；initialize=False 不建目录，模型配置与插件管理均不初始化 Agent。
# 函数用途: 取得当前 owner 的原线程存储，避免轻量管理入口借用基础 owner 的路径。
def owner_conversation_store(base_agent: object, scoped_home: object, *, initialize: bool = True):
    from ..settings.thread_model_selection import default_model_profile_id
    from .request_worker import _config_without_runtime_paths

    same_owner = all(getattr(base_agent.home_paths, field, None) == getattr(scoped_home, field, None)
                     for field in ("owner_provider", "owner_kind", "owner_id"))
    if same_owner and getattr(base_agent, "conversation_store", None) is not None:
        return base_agent.conversation_store
    config = base_agent.config if same_owner else _config_without_runtime_paths(base_agent)
    host = SimpleNamespace(config=config, home_paths=scoped_home)
    return owner_conversation_store_from_config(
        config, scoped_home, initialize=initialize, model_default=lambda: default_model_profile_id(host),
    )


# LLM: S5-7 只读入口的冷判定。owner只经原scope裁决；base owner、已驻留实例、受管账号及任何裁决/核验异常一律返回None，
#   交回调用方原解析路径（原错误包装、LRU与活跃登记不变）。只有原路径必然新建实例的冷owner才只读打开原canonical会话库：
#   不构造Agent、不登记活跃owner、不建目录；与已驻留实例读同一份持久账本。
#   B5B：会话库根解析后须仍是规范根下按段拼出的原路径（中间任何一级是符号链接都不同），否则返回None，由原路径
#   （逐级 no-follow 建目录）拒绝该链接；组装 home 与 Store 也在同一兜底里，异常同样返回None。
# 函数用途: 为历史、原文分页与控制回执线程解析给出冷owner的只读会话库；返回None表示沿原路径取实例。
def cold_owner_read_store(base_agent: object, scope: object):
    from ..io.verified_read_cache import resolve_directory_cached
    from ..plugin_host.owner_context import require_unmanaged_pool_owner
    from ..user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_config,
        resolve_owner_home,
    )
    from .control_service import resolve_gateway_scope_owner
    from .request_worker import _resolve_loaded_request_agent_for_owner

    try:
        config = getattr(base_agent, "config", None)
        owner = resolve_gateway_scope_owner(base_agent, scope)
        if owner == owner_identity_from_config(config):
            return None
        require_unmanaged_pool_owner(config, owner)
        if _resolve_loaded_request_agent_for_owner(base_agent, owner) is not None:
            return None
        scoped_home = home_paths_with_owner(base_agent.home_paths, resolve_owner_home(base_agent.home_paths.root, owner))
        store = owner_conversation_store(base_agent, scoped_home, initialize=False)
        workspace = store.storage.root
        if resolve_directory_cached(workspace) != workspace:
            return None
    except Exception:  # noqa: BLE001 原路径自行失败关闭并给出原错误类别
        return None
    return store


# LLM: config和home须由原owner裁决给出；调用方负责foreign覆盖清空。本叶子只复用唯一runtime_paths，不初始化Agent或推导第二目录。
#   initialize=False保留原只读语义；model_default只沿原wrapper注入，历史读取不能创建线程或触发该回调。
# 函数用途: 从显式配置与规范owner home打开原会话库，供无业务Agent的C读取已有历史。
def owner_conversation_store_from_config(config, scoped_home, *, initialize=False, model_default=None):
    from ..conversation.store import ConversationStore
    from ..user_space.runtime_paths import resolve_runtime_paths_for_agent

    paths = resolve_runtime_paths_for_agent(config, scoped_home.owner_home_dir, scoped_home).paths
    return ConversationStore(paths["conversation_workspace"], initialize=initialize, model_default=model_default)


def refresh_owner_conversation_views(store, *, config, run_slice, stop_requested) -> None:
    """只从已解析会话库维护两个定位投影；每片独立计量，调用宿主管理提交。"""
    from ..conversation.background_agents import background_agent_index
    from ..memory_store.retention_scan_budget import RetentionScanBudget

    def refresh_roster(*, budget):
        return background_agent_index(store).refresh_page(budget=budget)

    for refresh in (store.session_tasks.refresh_list_index, refresh_roster):
        if stop_requested():
            break
        run_slice(lambda refresh=refresh: refresh(budget=RetentionScanBudget.default(config)))

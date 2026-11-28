"""结构化数据遍历使用的 Mapping 判定，避免内建 JSON 节点争用 ABC 的共享缓存。"""

from abc import get_cache_token
from collections.abc import Mapping
from threading import local
from types import MappingProxyType

_last_mapping = local()


def is_mapping(value: object) -> bool:
    """内建映射无需查询 ABC。自定义类型仍沿 Mapping 的完整判定。"""
    kind = type(value)
    return kind is dict or kind is MappingProxyType or isinstance(value, Mapping)


def is_structured_mapping(value: object) -> bool:
    kind = type(value)
    if kind is dict or kind is MappingProxyType:
        return True
    if (kind is str or kind is list or kind is tuple or kind is int or kind is float
            or kind is bool or kind is bytes or value is None):
        return False

    if value.__class__ is not kind:
        # 代理可按实例报告不同的类型，不能借用同类另一实例的判断。
        return isinstance(value, Mapping)
    token = get_cache_token()
    last = getattr(_last_mapping, "entry", None)
    if last is not None and last[0] is kind and last[1] == token:
        return last[2]
    if type(kind).__hash__ is None and any(base is dict or base is Mapping for base in kind.__mro__):
        mapped = True
    else:
        mapped = issubclass(kind, Mapping)
    # 每个线程仅保留上一种非常规类型；新注册虚拟子类后自动失效。
    _last_mapping.entry = kind, token, mapped
    return mapped

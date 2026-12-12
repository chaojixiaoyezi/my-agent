"""W5: business validation schemas are cached read-only closures; thaw keeps its output with an exact-type fast path."""
from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType

import pytest

from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.schemas import freeze, thaw


class _Mapping(Mapping):
    def __init__(self, data):
        self._data = data

    def __getitem__(self, key):
        return self._data[key]

    def __iter__(self):
        return iter(self._data)

    def __len__(self):
        return len(self._data)






def test_thaw_output_is_unchanged_for_frozen_and_mapping_inputs():
    value = {"a": [1, {"b": (2, 3)}, MappingProxyType({"c": None})], "d": "x", "e": 1.5, "f": True}
    assert thaw(freeze(value)) == {"a": [1, {"b": [2, 3]}, {"c": None}], "d": "x", "e": 1.5, "f": True}
    assert thaw(_Mapping({"k": _Mapping({"n": (1,)})})) == {"k": {"n": [1]}}
    assert thaw(MappingProxyType({"x": [MappingProxyType({})]})) == {"x": [{}]}




def test_nested_projection_honors_late_virtual_mapping_registration():
    class Virtual:
        def items(self):
            return [("nested", (1,))]

    value = Virtual()
    assert thaw({"item": value})["item"] is value
    Mapping.register(Virtual)
    assert thaw(freeze({"item": value})) == {"item": {"nested": [1]}}


def test_mapping_projection_checks_reported_class_for_each_proxy():
    class Proxy:
        def __init__(self, reported):
            self.reported = reported

        @property
        def __class__(self):
            return self.reported

        def items(self):
            return [("k", "v")]

    self_typed = Proxy(Proxy)
    as_mapping = Proxy(dict)
    assert thaw([self_typed, as_mapping, self_typed]) == [self_typed, {"k": "v"}, self_typed]


def test_projection_traverses_nominal_mappings_with_unhashable_metaclasses():
    class UnhashableType(type):
        __hash__ = None

    class CustomDict(dict, metaclass=UnhashableType):
        pass

    value = CustomDict(k=(1, 2))
    assert thaw(freeze(value)) == {"k": [1, 2]}

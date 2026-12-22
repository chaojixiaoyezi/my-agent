"""合法原地配置编辑与同一时钟刻度的坏值必须按本次实际字节处理。"""
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import cache_freshness
from agent_py_agent.agent.settings import capability_config


@pytest.mark.parametrize('second_read_age', [0, 3])
def test_equal_size_yaml_edit_in_one_tick_does_not_reuse_previous_value(tmp_path, monkeypatch, second_read_age):
    path = tmp_path / 'capability.yaml'
    key = 'background_user_action_notice_enabled'
    path.write_text(f'{key}: false\n', encoding='utf-8')
    tick = 2_000_000_000
    clock = [tick]
    monkeypatch.setattr(cache_freshness, 'time', SimpleNamespace(time=lambda: clock[0]))
    stat_key = capability_config._config_stat_key

    def one_tick(path):
        return (*stat_key(path)[:4], tick * 10**9, tick * 10**9)

    monkeypatch.setattr(capability_config, '_config_stat_key', one_tick)
    value, _ = capability_config.load_capability_config_report(path)
    assert value.background_user_action_notice_enabled is False
    before = one_tick(path)
    path.write_text(f'{key}: maybe\n', encoding='utf-8')
    assert one_tick(path) == before
    clock[0] += second_read_age
    with pytest.raises(ValueError, match=key):
        capability_config.load_capability_config_report(path)

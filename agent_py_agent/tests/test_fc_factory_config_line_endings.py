"""只迁移临时 YAML 的出厂配置段，不启动安装或服务。"""
import pytest

from scripts.private_release.installer import upgrade_existing_config_defaults

_OLD = (
    "# 停止后台服务时最多等它多久自己退出，超时就强制结束。",
    "# 任务都跑得比较久、希望停止时更温和，可以调大。",
    "gateway_stop_timeout: 20",
)
_NEW = ("# 新版停止等待时间", "gateway_stop_timeout: 5")
_OWN = ("gateway_http_control_lane_workers: 9", "gateway_native_stream_max: 8",
        "background_admin_threads_per_owner: 7", "# 自己的备注", "my_label: sample")


@pytest.mark.parametrize(("other", "first", "second", "last"), [
    ("\r\n", "\n", "\n", "\n"), ("\n", "\r\n", "\r\n", "\r\n"),
    ("\r\n", "\n", "\r\n", ""), ("\n", "\n", "\n", "\n"), ("\r\n", "\r\n", "\r\n", "\r\n"),
])
def test_migration_changes_untouched_block_and_preserves_other_bytes(tmp_path, capsys, other, first, second, last):
    config = tmp_path / "agent_config.yaml"
    prefix = other.join(_OWN) + other + other
    config.write_bytes((prefix + _OLD[0] + first + _OLD[1] + second + _OLD[2] + last).encode())
    template = "\n".join(_NEW) + "\n"

    upgrade_existing_config_defaults(config, template)

    assert "gateway_stop_timeout: 20 → 5" in capsys.readouterr().out
    expected = (prefix + first.join(_NEW) + last).encode()
    assert config.read_bytes() == expected
    upgrade_existing_config_defaults(config, template)
    assert config.read_bytes() == expected
    assert capsys.readouterr().out == ""


def test_migration_keeps_user_comment_in_mixed_file(tmp_path, capsys):
    config = tmp_path / "agent_config.yaml"
    contents = ("\r\n".join(_OWN) + "\r\n\r\n" + "\n".join(("# 自己的停止说明", *_OLD[1:])) + "\n").encode()
    config.write_bytes(contents)
    upgrade_existing_config_defaults(config, "\n".join(_NEW))
    assert config.read_bytes() == contents
    assert capsys.readouterr().out == ""

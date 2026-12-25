"""安装升级仅迁移已知旧并发默认；所有文件都在pytest临时目录。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
import types
from pathlib import Path

import pytest

from scripts.private_release import installer

_TEMPLATE = """# 测试发行模板
gateway_user_inflight_limit: 128
gateway_global_inflight_limit: 500
# HTTP请求池容量
gateway_http_max_request_workers: 32
# HTTP在途请求容量
gateway_http_max_outstanding_requests: 256
# 控制面VIP快速车道，stop/cancel和健康检查不排在普通线程后面
gateway_http_control_lane_workers: 10
# Web/SSE独立流池，飞书不占用
gateway_native_stream_max: 128
# 后台会话全局线程池
background_owner_workers: 128
# 普通owner后台并发
background_threads_per_owner: 2
# 管理员后台并发
background_admin_threads_per_owner: 64
# Owner实例池上限
owner_agent_pool_max_agents: 128
gateway_port: 8420
"""

_OLD_CONFIG = """# 用户模型与端口必须原样保留
api_key: "user-private-placeholder"
model_name: "user-choice"
gateway_port: 18420
gateway_workspace: "/custom/workspace"

# 用户的请求额度注释
gateway_user_inflight_limit: 50
gateway_global_inflight_limit: 900
gateway_http_max_request_workers: 16
gateway_http_max_outstanding_requests: 128
background_owner_workers: 32
background_threads_per_owner: 4
owner_agent_pool_max_agents: 64
# 已退役的进程数配置
# 旧Count0说明
gateway_worker_process_count: 0
# 未知字段也要保留
custom_unknown_key: "keep-me"
"""


# LLM: 只在临时prefix造既有配置与本次发行模板，不启动安装或服务。
# 函数用途: 准备真实initialize_data升级分支的输入。
def _prepare(tmp_path, config_text=_OLD_CONFIG, template=_TEMPLATE, *, python_dir="python3.14"):
    prefix = tmp_path / "app"
    config_dir = prefix / "data/config"
    config_dir.mkdir(parents=True)
    config = config_dir / "agent_config.yaml"
    config.write_text(config_text, encoding="utf-8")
    release = tmp_path / "release"
    package = release / "runtime/lib" / python_dir / "site-packages/agent_py_agent/config"
    package.mkdir(parents=True)
    (package / "agent_config.yaml").write_text(template, encoding="utf-8")
    return prefix, release, config


# LLM: 模板和既有配置都在临时目录；同时验证首装与旧配置迁移，不依赖系统解释器版本。
# 函数用途: 检查3.11/3.12/3.14/3.14t布局的配置模板都真正参与安装。
@pytest.mark.parametrize("python_dir", ["python3.11", "python3.12", "python3.14", "python3.14t"])
@pytest.mark.parametrize("existing", [False, True])
def test_initialize_data_resolves_bundled_runtime_template(tmp_path, python_dir, existing):
    prefix, release, config = _prepare(tmp_path, python_dir=python_dir)
    if not existing:
        config.unlink()
    installer.initialize_data(prefix, release)
    text = config.read_text(encoding="utf-8")
    assert _value(text, "gateway_port") == "18420"
    assert _value(text, "gateway_http_control_lane_workers") == "10"
    assert _value(text, "gateway_native_stream_max") == "128"
    assert config.stat().st_mode & 0o777 == 0o600
    if existing:
        assert 'model_name: "user-choice"' in text
        assert 'gateway_workspace: "/custom/workspace"' in text


# LLM: 只读取顶层标量，重复键返回None，不能把重复追加误当通过。
# 函数用途: 取得唯一一行配置值。
def _value(text, key):
    matches = re.findall(rf"^{re.escape(key)}:[ \t]*([^\r\n#]*?)(?:[ \t]*#.*)?$", text, re.M)
    return matches[0].strip() if len(matches) == 1 else None


# 使用实际随包模板；只初始化临时目录，不启动安装服务或触碰用户配置。
@pytest.mark.parametrize("existing,expected", [(None, "64"), ("", None), ("0", "0"), ("32", "32")])
def test_main_http_pool_fresh_install_and_upgrade(tmp_path, existing, expected):
    from agent_py_agent.agent.settings.config import load_config

    key = "model_http_max_idle_connections"
    template = Path(__file__).resolve().parents[1] / "config" / "agent_config.yaml"
    initial = f"{key}: {existing}\n" if existing else ""
    prefix, release, config = _prepare(tmp_path, config_text=initial, template=template.read_text(encoding="utf-8"))
    if existing is None:
        config.unlink()
    installer.initialize_data(prefix, release)
    assert _value(config.read_text(encoding="utf-8"), key) == expected
    assert load_config(config).model_http_max_idle_connections == int(expected or "64")


# LLM: 走initialize_data既有配置分支，保留非迁移数据的精确内容与用户端口。
# 函数用途: 验证旧机器升级迁移、补齐、删除及0600权限，并检查二次升级幂等。
def test_initialize_data_migrates_old_defaults_and_adds_new_keys(tmp_path):
    prefix, release, config = _prepare(tmp_path)
    installer.initialize_data(prefix, release)
    text = config.read_text(encoding="utf-8")
    for preserved in (
        'api_key: "user-private-placeholder"', 'model_name: "user-choice"',
        'gateway_workspace: "/custom/workspace"', 'custom_unknown_key: "keep-me"',
        '# 用户的请求额度注释',
    ):
        assert preserved in text
    assert _value(text, "gateway_port") == "18420"
    assert _value(text, "gateway_global_inflight_limit") == "900"
    for key, expected in (
        ("gateway_http_max_request_workers", "32"),
        ("gateway_http_max_outstanding_requests", "256"),
        ("gateway_user_inflight_limit", "128"),
        ("owner_agent_pool_max_agents", "128"),
        ("background_threads_per_owner", "2"),
        ("background_owner_workers", "128"),
        ("gateway_http_control_lane_workers", "10"),
        ("gateway_native_stream_max", "128"),
        ("background_admin_threads_per_owner", "64"),
    ):
        assert _value(text, key) == expected
    assert "VIP快速车道" in text and "飞书不占用" in text
    assert "gateway_worker_process_count" not in text
    assert "旧Count0" not in text and "已退役的进程数配置" not in text
    assert config.stat().st_mode & 0o777 == 0o600
    installer.initialize_data(prefix, release)
    assert config.read_text(encoding="utf-8") == text


# LLM: 压测用的是新出厂值，老机器的配置文件里却明写着旧出厂值；不换掉，升上来的机器和测过的就不是同一个样子。
# 函数用途: 1117、1208 写进配置的旧节奏值换成现在随包模板的值，用户自己改过的不动。
def test_upgrade_brings_the_old_pace_to_the_packaged_one(tmp_path):
    template = (Path(__file__).resolve().parents[1] / "config" / "agent_config.yaml").read_text(encoding="utf-8")
    old = {"gateway_event_hub_ring_events": "0", "gateway_event_fallback_poll_seconds": "0.0",
           "retention_scan_slice_ms": "25", "gateway_worker_idle_retire_seconds": "30.0"}
    text = "".join(f"{key}: {value}  # 说明\n" for key, value in old.items())
    prefix, release, config = _prepare(tmp_path, config_text=text, template=template)
    installer.initialize_data(prefix, release)
    migrated = config.read_text(encoding="utf-8")
    assert {key: _value(migrated, key) for key in old} == {key: _value(template, key) for key in old}
    assert migrated.count("# 说明") == len(old)
    own = {"gateway_event_hub_ring_events": "512", "gateway_event_fallback_poll_seconds": "5",
           "retention_scan_slice_ms": "40", "gateway_worker_idle_retire_seconds": "12.5"}
    config.write_text("".join(f"{key}: {value}\n" for key, value in own.items()), encoding="utf-8")
    installer.upgrade_existing_config_defaults(config, template)
    assert {key: _value(config.read_text(encoding="utf-8"), key) for key in own} == own


# 1117 随包的原文，逐字抄自发行版；1208 的更新没有动过它们。
_FACTORY_1117 = """# 停止后台服务时最多等它多久自己退出，超时就强制结束。
# 任务都跑得比较久、希望停止时更温和，可以调大。
gateway_stop_timeout: 20

# 默认关闭；开启后，write_file/edit_file/apply_patch 沿原回执反馈有界 JSON 语法观察。
# 不拦截分块或故意无效的文本，不自动修复、不扫描目录，也不决定任务是否完成。
enable_file_syntax_diagnostics: false
"""


# LLM: 出厂旧值和管理员自己关的开关写法一样，只能靠上面的说明分辨；分不清就会在每次更新时把人家关掉的又打开。
# 函数用途: 没人动过的 1117 出厂项换成新版的说明和值；管理员改过的、以后又改的都不动，重复更新不写盘。
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_upgrade_replaces_only_untouched_factory_text_of_1117(tmp_path, newline, capsys):
    template = (Path(__file__).resolve().parents[1] / "config" / "agent_config.yaml").read_text(encoding="utf-8")
    prefix, release, config = _prepare(tmp_path, template=template)
    config.write_bytes(_FACTORY_1117.replace("\n", newline).encode("utf-8"))
    installer.initialize_data(prefix, release)
    migrated = config.read_bytes().decode("utf-8").replace(newline, "\n")
    assert _value(migrated, "gateway_stop_timeout") == _value(template, "gateway_stop_timeout") == "5"
    assert _value(migrated, "enable_file_syntax_diagnostics") == "true"
    assert "停止或重启后台服务时最多等它多久" in migrated and "默认关闭；开启后" not in migrated
    assert "gateway_stop_timeout: 20 → 5" in capsys.readouterr().out

    switched_off = migrated.replace("enable_file_syntax_diagnostics: true", "enable_file_syntax_diagnostics: false")
    config.write_bytes(switched_off.encode("utf-8"))
    installer.initialize_data(prefix, release)
    assert config.read_bytes().decode("utf-8") == switched_off and "→" not in capsys.readouterr().out

    chosen = _FACTORY_1117.replace("timeout: 20", "timeout: 45").replace("# 不拦截", "# 我们自己关的。不拦截")
    config.write_text(chosen, encoding="utf-8")
    installer.initialize_data(prefix, release)
    kept = config.read_text(encoding="utf-8")
    assert _value(kept, "gateway_stop_timeout") == "45" and _value(kept, "enable_file_syntax_diagnostics") == "false"


# LLM: 摘要写错一位就悄悄什么都不换；用 1117 真的随包文件走一遍才算数，换完的值 1208 也认得。
# 函数用途: 1117 发行版的整个配置文件更新后，五项都是新版的值，也都等于 1208 自己的出厂值。
def test_upgrade_of_the_file_1117_shipped_replaces_all_five(tmp_path):
    from agent_py_agent.tests._old_release_trees import release_1117, release_1208

    shipped = "agent_py_agent/config/agent_config.yaml"
    template = (Path(__file__).resolve().parents[1] / "config" / "agent_config.yaml").read_text(encoding="utf-8")
    old = (release_1117() / shipped).read_text(encoding="utf-8")
    prefix, release, config = _prepare(tmp_path, config_text=old, template=template)
    installer.initialize_data(prefix, release)
    text, online = config.read_text(encoding="utf-8"), (release_1208() / shipped).read_text(encoding="utf-8")
    for key in installer._OLD_FACTORY_BLOCKS:
        assert _value(old, key) != _value(text, key) == _value(template, key) == _value(online, key), key


# LLM: 自定义值不属于已知旧出厂值，保持原字节；带引号旧默认的行内注释也保留。
# 函数用途: 验证有限迁移不覆盖用户自定义容量或其它内容。
def test_upgrade_keeps_custom_values_and_inline_comments(tmp_path):
    custom = """gateway_port: 18420
# 用户注释
gateway_http_max_request_workers: 96  # 手写说明
gateway_user_inflight_limit: "50"  # 保留行内说明
background_owner_workers: 96
background_threads_per_owner: "3"
gateway_http_control_lane_workers: 0
gateway_native_stream_max: 3
background_admin_threads_per_owner: 5
custom_unknown_key: [a, b]
"""
    prefix, release, config = _prepare(tmp_path, config_text=custom)
    installer.initialize_data(prefix, release)
    assert config.read_text(encoding="utf-8") == custom.replace(
        'gateway_user_inflight_limit: "50"', 'gateway_user_inflight_limit: 128')


# LLM: 仅替代最终原子rename令其失败，原文件字节/权限必须保持且无残留临时文件。
# 函数用途: 验证写盘失败不能破坏已有配置。
def test_upgrade_write_failure_keeps_original_file(tmp_path, monkeypatch):
    _prefix, _release, config = _prepare(tmp_path)
    config.chmod(0o600)
    before = config.read_bytes()

    # LLM: 故障注入只作用于此测试临时配置的最终替换。
    # 函数用途: 模拟原子替换失败。
    def fail(*_args, **_kwargs):
        raise OSError("replace failed")

    monkeypatch.setattr(installer.os, "replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        installer.upgrade_existing_config_defaults(config, _TEMPLATE)
    assert config.read_bytes() == before
    assert config.stat().st_mode & 0o777 == 0o600
    assert [path.name for path in config.parent.iterdir()] == ["agent_config.yaml"]


# LLM: 不完整模板不能制造虚假默认；已有用户数据保持，缺项须明确告警。
# 函数用途: 检查无法补齐时的可观测降级。
def test_upgrade_skips_key_absent_from_template(tmp_path, capsys):
    _prefix, _release, config = _prepare(tmp_path)
    installer.upgrade_existing_config_defaults(config, _TEMPLATE.replace("gateway_native_stream_max: 128\n", ""))
    text = config.read_text(encoding="utf-8")
    assert _value(text, "gateway_http_control_lane_workers") == "10"
    assert _value(text, "background_admin_threads_per_owner") == "64"
    assert "gateway_native_stream_max" not in text
    assert "gateway_native_stream_max" in capsys.readouterr().out
    assert 'api_key: "user-private-placeholder"' in text


# LLM: 内容已经完成迁移时不替换inode或权限，避免重复升级无谓写盘。
# 函数用途: 验证已有新参数不重复追加且无变更即无写入。
def test_upgrade_repeat_is_idempotent(tmp_path):
    current = "gateway_port: 18420\ngateway_http_control_lane_workers: 10\ngateway_native_stream_max: 128\nbackground_admin_threads_per_owner: 64\nbackground_threads_per_owner: 2\n"
    _prefix, _release, config = _prepare(tmp_path, config_text=current)
    config.chmod(0o600)
    before = config.stat()
    installer.upgrade_existing_config_defaults(config, _TEMPLATE)
    assert config.read_text(encoding="utf-8") == current
    assert config.stat().st_ino == before.st_ino
    assert config.stat().st_mtime_ns == before.st_mtime_ns


# LLM: 缩进的#行可能是用户块标量内容，不是退役键注释；嵌套同名键也不是全局配置。
# 函数用途: 防止删除退役项时顺带截断用户的多行文字或改写嵌套未知设置。
def test_upgrade_keeps_indented_scalar_content_and_nested_values(tmp_path):
    original = """custom_map:
  gateway_user_inflight_limit: 50
custom_notes: |
  # 这行是用户文字而非YAML注释
# 已退役的进程数配置
gateway_worker_process_count: 0
gateway_http_control_lane_workers: 0
gateway_native_stream_max: 0
background_admin_threads_per_owner: 7
"""
    _prefix, _release, config = _prepare(tmp_path, config_text=original)
    installer.upgrade_existing_config_defaults(config, _TEMPLATE)
    assert config.read_text(encoding="utf-8") == original.replace(
        "# 已退役的进程数配置\ngateway_worker_process_count: 0\n", "")


# LLM: 覆盖出厂历史中的另一组已知值，不能只认最早的16/32；所有新键已存在避免混入补齐影响。
# 函数用途: 检查64线程、8全局后台和16管理员这组历史默认都能迁移。
def test_upgrade_handles_other_historical_defaults(tmp_path):
    original = "gateway_http_max_request_workers: 64\nbackground_owner_workers: 8\nbackground_admin_threads_per_owner: 16\ngateway_http_control_lane_workers: 0\ngateway_native_stream_max: 0\n"
    _prefix, _release, config = _prepare(tmp_path, config_text=original)
    installer.upgrade_existing_config_defaults(config, _TEMPLATE)
    expected = original.replace("workers: 64", "workers: 32").replace("workers: 8", "workers: 128").replace("owner: 16", "owner: 64")
    assert config.read_text(encoding="utf-8") == expected


# 独立固定旧版出厂原文；不能从待测实现导入，以免签名写错时测试仍绿。
_HTTP_KEY = "model_http_max_idle_connections"
_OLD_COMMENT = (
    "# 主模型 HTTP 调用（Chat Completions/Anthropic 兼容接口）每条线路保留的空闲长连接上限，0~256。"
    "0 表示不复用连接（原行为）；大于 0 时同一服务商线路的回合复用 TCP/TLS 连接，空闲超过 60 秒自动关闭。"
)
_OLD_PAIR = f"{_OLD_COMMENT}\n{_HTTP_KEY}: 0"
_HTTP_MIGRATION = "model-http-reuse-default-v1"


def _http_bundle(tmp_path, version, pair):
    bundle = tmp_path / version
    path = bundle / "runtime/lib/python3.14t/site-packages/agent_py_agent/config/agent_config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(f"{_TEMPLATE}im_progress_cards_enabled: true\n{pair}\n", encoding="utf-8")
    manifest = {
        "schema": installer.SCHEMA, "version": version, "architecture": os.uname().machine,
        "python_layout": "python3.14t",
        "files": {str(path.relative_to(bundle)): {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}},
    }
    (bundle / "release.json").write_text(json.dumps(manifest))
    return bundle


@pytest.fixture
def http_install(tmp_path, monkeypatch):
    # 两份最小合成发行包：真实校验、写回、切换；无可执行服务、无进程或系统单元发现。
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "prefix"
    installer.install(_http_bundle(tmp_path, "old", _OLD_PAIR), prefix)
    upgrade = _http_bundle(tmp_path, "new", f"{_HTTP_KEY}: 64")
    return prefix, prefix / "data/config/agent_config.yaml", upgrade


def test_http_reuse_upgrade_once_with_summary_and_later_manual_off(http_install, monkeypatch, capsys):
    prefix, config, upgrade = http_install
    before = config.read_bytes().replace(b"\n", b"\r\n") + b"# custom\r\n"
    config.write_bytes(before)
    config.chmod(0o640)
    # CLI 仅模拟停启服务和宿主发现，不替换安装、迁移、回执或摘要。
    monkeypatch.setattr(installer, "__file__", str(upgrade / "installer.py"))
    monkeypatch.setattr(sys, "argv", ["installer", "--prefix", str(prefix), "--update"])
    monkeypatch.setattr(installer, "resolve_install_prefix", lambda selected: selected)
    monkeypatch.setattr(installer, "skill_link_preflight", lambda _: [])
    monkeypatch.setattr(installer, "plan_supervisor_unit_reconcile",
                        lambda *_: {"unit_path": prefix / "absent", "unit_after": None})
    monkeypatch.setattr(installer, "update_services", lambda _, restore=None: (False, False, "all"))
    monkeypatch.setattr(installer, "_linux_bwrap_preflight", lambda _: None)
    assert installer.main() == 0
    assert config.read_bytes() == before.replace(f"{_HTTP_KEY}: 0".encode(), f"{_HTTP_KEY}: 64".encode())
    summary = capsys.readouterr().out
    assert "连接复用" in summary and "已开启" in summary and f"{_HTTP_KEY}: 0" in summary
    assert config.stat().st_mode & 0o777 == 0o640
    marker = prefix / installer.MARKER
    record = json.loads(marker.read_bytes())["config_migrations"][_HTTP_MIGRATION]
    assert (record["phase"], record["old_value"], record["new_value"]) == ("completed", 0, 64)
    snapshot = config.stat(), marker.read_bytes()
    assert installer.main() == 0
    assert "连接复用" not in capsys.readouterr().out
    assert (config.stat().st_ino, config.stat().st_mtime_ns) == (snapshot[0].st_ino, snapshot[0].st_mtime_ns)
    assert marker.read_bytes() == snapshot[1]
    config.write_bytes(before)
    assert installer.main() == 0
    assert config.read_bytes() == before and "连接复用" not in capsys.readouterr().out


@pytest.mark.parametrize("pair", [
    f"{_HTTP_KEY}: 0", f"# 手动关闭\n{_HTTP_KEY}: 0", _OLD_PAIR.replace(": 0", ": 32"),
    _OLD_PAIR + " # off", _OLD_PAIR + " ", _OLD_PAIR.replace(": 0", ":  0"),
    _OLD_PAIR.replace(": 0", ': "0"'), _OLD_PAIR.replace("\n", "\n\n"),
    _OLD_PAIR + f"\n{_HTTP_KEY}: 32", f"{_HTTP_KEY} : 32\n" + _OLD_PAIR, "",
], ids=["no-comment", "changed-comment", "32", "inline", "space", "spacing", "quoted", "gap",
        "duplicate-last", "duplicate-first", "absent"])
def test_http_reuse_never_rewrites_user_settings(http_install, pair):
    prefix, config, upgrade = http_install
    original = config.read_text().replace(_OLD_PAIR, pair)
    config.write_text(original)
    stat = config.stat()
    installer.install(upgrade, prefix)
    assert config.read_text() == original
    assert config.stat().st_ino == stat.st_ino and config.stat().st_mtime_ns == stat.st_mtime_ns
    config.write_text(original.replace(pair, _OLD_PAIR, 1) if pair else original + _OLD_PAIR)
    opted_out = config.read_bytes()
    installer.install(upgrade, prefix)
    assert config.read_bytes() == opted_out


def test_http_reuse_checks_previous_install_template(tmp_path, monkeypatch):
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    prefix = tmp_path / "prefix"
    installer.install(_http_bundle(tmp_path, "first", f"{_HTTP_KEY}: 64"), prefix)
    config = prefix / "data/config/agent_config.yaml"
    manual = config.read_text().replace(f"{_HTTP_KEY}: 64", _OLD_PAIR)
    config.write_text(manual)
    installer.install(_http_bundle(tmp_path, "next", f"{_HTTP_KEY}: 64"), prefix)
    assert config.read_text() == manual


@pytest.mark.parametrize("stage", ["config", "completion"])
def test_http_reuse_resumes_atomic_publication(http_install, monkeypatch, stage):
    prefix, config, upgrade = http_install
    original = config.read_bytes()
    marker = prefix / installer.MARKER
    native = os.replace

    def interrupt(source, target):
        if (stage == "config" and Path(target) == config) or (
            stage == "completion" and Path(target) == marker
            and json.loads(Path(source).read_bytes()).get("config_migrations", {}).get(
                _HTTP_MIGRATION, {}).get("phase") == "completed"
        ):
            raise OSError("interrupted")
        native(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            installer.install(upgrade, prefix)
    changed = original.replace(f"{_HTTP_KEY}: 0".encode(), f"{_HTTP_KEY}: 64".encode())
    assert config.read_bytes() == (original if stage == "config" else changed)
    assert json.loads(marker.read_bytes())["config_migrations"][_HTTP_MIGRATION]["phase"] == "prepared"
    installer.install(upgrade, prefix)
    assert config.read_bytes() == changed
    assert json.loads(marker.read_bytes())["config_migrations"][_HTTP_MIGRATION]["phase"] == "completed"


def test_http_reuse_survives_intermediate_template_update(http_install):
    prefix, config, upgrade = http_install
    # 曾换到默认 64、尚未带本迁移的发行版：current 已是 64，首装记录仍指向旧模板。
    intermediate = _http_bundle(prefix / "releases", "middle", f"{_HTTP_KEY}: 64")
    (prefix / "current").unlink()
    (prefix / "current").symlink_to(intermediate)
    installer.install(upgrade, prefix)
    assert _value(config.read_text(), _HTTP_KEY) == "64"


@pytest.fixture
def release_with_stamp(tmp_path, monkeypatch):
    # 只给最小合成发行包添加清单内的身份文件，没有任何可执行服务。
    monkeypatch.setattr(installer, "active_processes", lambda _: [])
    bundle = _http_bundle(tmp_path, "v1", _OLD_PAIR)
    relative = "runtime/my-agent-release.json"
    source = bundle / relative
    source.write_bytes(json.dumps({"commit": "a" * 40, "git_sha": "a" * 40}).encode())
    os.utime(source, ns=(0, 0))
    path = bundle / "release.json"
    manifest = json.loads(path.read_bytes())
    manifest["files"][relative] = {"sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    path.write_text(json.dumps(manifest), encoding="utf-8")
    prefix = tmp_path.resolve() / "prefix"
    return bundle, prefix, prefix / "releases/v1", relative


def test_archive_release_stamp_gets_install_time(release_with_stamp):
    from agent_py_agent.agent.user_space.storage_activation import _ReleaseLayout

    bundle, prefix, target, relative = release_with_stamp
    before = time.time_ns()
    installer.install(bundle, prefix)
    after = time.time_ns()
    installed = target / relative
    info = installed.stat()
    assert before <= info.st_mtime_ns <= after
    assert _ReleaseLayout(target, prefix, prefix / "releases").stamp() == (
        info.st_dev, info.st_ino, info.st_mtime_ns,
    )
    assert (bundle / relative).stat().st_mtime_ns == 0
    assert installed.read_bytes() == (bundle / relative).read_bytes()
    assert installer.verify(target) == installer.verify(bundle)


def test_reinstall_preserves_positive_release_stamp(release_with_stamp):
    bundle, prefix, target, relative = release_with_stamp
    positive_ns = 1_600_000_000_000_000_000
    os.utime(bundle / relative, ns=(positive_ns, positive_ns))
    installer.install(bundle, prefix)
    stamp = target / relative
    initial = stamp.stat()
    assert initial.st_mtime_ns == positive_ns
    installer.install(bundle, prefix)
    after = stamp.stat()
    assert os.path.samestat(initial, after)
    assert after.st_mtime_ns == initial.st_mtime_ns


def test_group_writable_install_dirs_still_get_the_stamp(release_with_stamp):
    # umask 002 主机：前缀和 releases 为 0775，归档里的戳文件为 0664。仍须写入安装时间，不能拒绝更新。
    bundle, prefix, target, relative = release_with_stamp
    prefix.mkdir(parents=True)
    os.chmod(prefix, 0o775)
    os.chmod(bundle / relative, 0o664)
    previous = os.umask(0o002)
    try:
        before = time.time_ns()
        installer.install(bundle, prefix)
        after = time.time_ns()
    finally:
        os.umask(previous)
    assert (prefix / "releases").stat().st_mode & 0o020
    info = (target / relative).stat()
    assert info.st_mode & 0o020
    assert before <= info.st_mtime_ns <= after


@pytest.mark.parametrize(("systemd", "enabled"), ((True, True), (True, False), (False, False)),
                         ids=("enabled", "not_installed", "no_systemd"))
def test_the_installer_says_when_nothing_restarts_a_dead_gateway(tmp_path, monkeypatch, systemd, enabled):
    prefix, command = tmp_path / "prefix", str(tmp_path / "prefix/bin/my-agent-preview")
    monkeypatch.setattr(installer, "_update_service_paths", lambda _prefix: types.SimpleNamespace(root=tmp_path))
    monkeypatch.setattr(installer, "_installed_supervisor_unit", lambda *_: "my-agent-gw-supervisor.service" if enabled else None)
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/usr/bin/systemctl" if systemd and name == "systemctl" else None)
    monkeypatch.setattr(installer.getpass, "getuser", lambda: "appuser")
    monkeypatch.setattr(installer.subprocess, "run", lambda *_a, **_k: pytest.fail("只提示，不执行任何命令"))
    notice = installer._unattended_gateway_notice(prefix, command)
    if enabled:
        assert notice is None
    elif systemd:
        assert notice.splitlines()[1:] == ["loginctl enable-linger appuser", f"{command} gateway supervisor install-service"]
    else:
        assert f"{command} gateway start --ready-timeout 30" in notice and f"{command} gateway supervisor start" in notice
        assert "enable-linger" not in notice

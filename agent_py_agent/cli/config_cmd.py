
"""部署者通过本地 CLI 维护白名单中的配置，敏感值按参数登记脱敏显示。"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from agent_py_agent.agent.settings import load_config
from agent_py_agent.agent.settings.config_io import format_config_parse_diagnostic
from agent_py_agent.agent.settings.parameter_changes import (
    CLI_DEPLOYMENT_WRITABLE_KEYS,
    ChangeOrigin,
    WritePaths,
    cli_deployment_write_scope,
    set_parameter,
)
from agent_py_agent.agent.settings.user_config_capability import (
    mask_value,
    packaged_config_path,
    read_config_fact,
)


def add_config_subcommands(sub: argparse._SubParsersAction) -> None:
    setter = sub.add_parser("config-set", help="设置宿主部署白名单内的配置项，保留注释并原子写回")
    setter.add_argument("key", help="配置键名,如 feishu_app_id")
    setter.add_argument("value", help="要设置的值")
    setter.set_defaults(func=cmd_config_set)
    getter = sub.add_parser("config-get", help="读取一个配置项当前值(敏感字段脱敏)")
    getter.add_argument("key", help="配置键名")
    getter.set_defaults(func=cmd_config_get)


# LLM: 部署白名单由参数服务提供；旧值只取已解析和脱敏的用户覆盖，写入经同一事务校验。
# 函数用途: 委托 typed 服务读取写前展示值并写配置和账本，展示安全前后值或具体失败原因；未知故障继续向上传播。
def cmd_config_set(args) -> int:
    key = str(args.key)
    if key not in CLI_DEPLOYMENT_WRITABLE_KEYS:
        allowed = ", ".join(sorted(CLI_DEPLOYMENT_WRITABLE_KEYS))
        print(f"⚠️ '{key}' 不在可自助设置白名单({allowed})。\n   为防误改安全相关配置,其他字段请手动编辑配置文件。")
        return 1
    path = Path(args.config)
    if not path.exists():
        print(f"❌ 配置文件不存在: {path}")
        return 1
    config = load_config(path)
    _print_parse_warnings(config)
    # 配置事实已统一去引号并脱敏；只用用户覆盖，不把随包默认值误报成写前旧值。
    previous = read_config_fact(key, user_path=path, default_path=packaged_config_path(), config=config)["user_value"]
    before = previous if previous is not None else "(新增)"
    with cli_deployment_write_scope():
        report = set_parameter(key, args.value, paths=WritePaths(user_path=path), origin=ChangeOrigin("cli"))
    if not report.get("ok"):
        print(f"❌ {report.get('code', 'CONFIG_WRITE_FAILED')}: {report.get('error') or '配置写入失败，原因未知。'}")
        return 1
    print(f"✅ 已设置 {key}: {before} → {mask_value(key, str(args.value))}\n   写入 {path}\n   {report['note']}")
    return 0


def cmd_config_get(args) -> int:
    """原始覆盖来自参数事实，实际生效值来自正式loader；二者均脱敏，结构错误明确展示。"""
    path = Path(args.config)
    if not path.exists():
        print(f"❌ 配置文件不存在: {path}")
        return 1
    key = str(args.key)
    config = load_config(path)
    _print_parse_warnings(config)
    fact = read_config_fact(key, user_path=path, default_path=packaged_config_path(), config=config)
    source = config.config_source_for(key)
    effective = mask_value(key, getattr(config, key)) if source else fact["effective"]
    if (fact["source"] == "missing" and not source) or effective == "":
        print(f"(未设置) {key}")
    else:
        print(f"{key}: {effective}")
    raw = fact["user_value"] if fact["user_value"] is not None else "(未覆盖)"
    print(f"raw: {raw}")
    print(f"effective: {effective} (source: {source.get('source') if source else fact['source']})")
    return 0


def _print_parse_warnings(config) -> None:
    # 只展示W0脱敏结构事实，不把类型校验中的原始值或底层异常字符串拼回终端。
    for diagnostic in config.config_parse_diagnostics:
        print(f"⚠️ 配置读取告警：{format_config_parse_diagnostic(diagnostic)}", file=sys.stderr)


__all__ = ["add_config_subcommands", "cmd_config_get", "cmd_config_set"]

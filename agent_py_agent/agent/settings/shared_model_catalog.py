# 模块用途: 读取与发布管理员共享的模型引用和初始模型，不保存另一份秘密或模型权威。
# LLM: 共享目录只存显式发布引用、可选的「其他用户初始模型」及随机代次；来源目录先于发布目录加原锁，凭据始终只在管理员私有文件。
#   初始模型必须是已发布的共享引用，撤销该共享时同次清除；改动须同步 test_shared_initial_model。
# 模块用途: 管理共享模型的发布和撤销版本，以及管理员给其他用户指定的初始模型，不复制密钥或自动开放已有配置。

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

from ..common import step_looks
from ..common.json_io import (
    _read_raw_file_bytes,
    locked_json_path,
    write_json_file_atomic_unlocked,
)
from ..common.settled_files import SettledFile
from ..contracts.owner_access import is_permission_admin
from .model_provider_schema import ModelProfileError, resolved_model, validate_catalog_generation

_SCHEMA = "shared_model_catalog.v2"


# LLM: 共享 ID 必须显式使用 namespace，UUID 之外不接受路径、URL 或其他 owner 身份。
# 函数用途: 校验共享模型引用，返回管理员原模型编号；普通模型返回空值。
def shared_profile_key(value: object) -> str:
    if not isinstance(value, str) or not value.startswith("shared:"):
        return ""
    try:
        key = str(UUID(value.removeprefix("shared:")))
    except ValueError as exc:
        raise ModelProfileError("共享模型编号无效。") from exc
    if value != "shared:" + key:
        raise ModelProfileError("共享模型编号无效。")
    return key


# LLM: 唯一目录定位于可信 config_dir，不读取请求提供的路径；目录本身不含连接凭证。
# 函数用途: 定位管理员共享开关文件。
def shared_catalog_path(home: object) -> Path:
    return Path(home.config_dir) / "shared-model-profiles.json"


# LLM: v1 只在内存迁移为未知代次；v2 必须有随机代次，损坏不能洗为空表或覆盖，普通读取无写入。
# 函数用途: 读取原共享引用与发布版本，缺失目录表示从未发布。
def _read_catalog(home: object, *, once_per_step: bool = False) -> dict:
    path = shared_catalog_path(home)
    try:
        raw = (step_looks.StepFile if once_per_step else SettledFile)(path, _read_raw_file_bytes).read_bytes()
    except (FileNotFoundError, NotADirectoryError):  # absent: 还没有发布过共享模型
        return {"schema": _SCHEMA, "profiles": [], "catalog_generation": None}
    try:
        data = json.loads(raw.decode("utf-8"))
        if data["schema"] == "shared_model_catalog.v1":
            if "catalog_generation" in data:
                raise ValueError("legacy generation")
            data = {**data, "schema": _SCHEMA, "catalog_generation": None}
        elif data["schema"] == _SCHEMA:
            validate_catalog_generation(data["catalog_generation"])
        else:
            raise ValueError("schema")
        if not isinstance(data["profiles"], list):
            raise ValueError("schema")
        keys = {shared_profile_key(value) for value in data["profiles"]}
        if "" in keys:
            raise ValueError("id")
        initial = data.get("initial_profile")
        if initial is not None and (not shared_profile_key(initial) or initial not in data["profiles"]):
            raise ValueError("initial")
        return data
    except (KeyError, TypeError, ValueError) as exc:
        raise ModelProfileError("共享模型目录损坏，未覆盖已有配置。") from exc


# LLM: 管理员来源始终是可信根下固定 local/main，不能由快照或请求传入路径；与普通解析和版本 guard 共用。
# 函数用途: 定位原管理员模型文件，保证共享解析、初始化和采用复核使用同一把锁。
def _admin_profiles_path(home: object) -> Path:
    from .model_profiles import model_profiles_path

    identity = SimpleNamespace(config_dir=home.config_dir, owner_provider="local",
                               owner_kind="main", owner_id="local/main")
    return model_profiles_path(identity)


# LLM: 返回原私有秘密数据，只能由服务端解析或版本复核消费；不能直接公开整个对象。
# 函数用途: 读取共享目录唯一管理员来源，不创建第二份连接配置。
def _admin_profiles(home: object, *, once_per_step: bool = False) -> dict:
    from .model_profiles import read_model_profiles

    return read_model_profiles(_admin_profiles_path(home), once_per_step=once_per_step)


# LLM: 授权和 OAuth 共享禁令只有这一读取路径；代次未知不改变原普通解析的授权语义。
# 函数用途: 同时读取原发布事实和原模型来源，供普通解析及持久版本快照复用。
def _shared_source(home: object, profile_id: str) -> tuple[dict, dict]:
    catalog = _read_catalog(home, once_per_step=True)
    key = shared_profile_key(profile_id)
    if not key or profile_id not in catalog["profiles"]:
        raise ModelProfileError("共享模型未开放或已撤销，请在 /model 重新选择。")
    data = _admin_profiles(home, once_per_step=True)
    if key not in data["profiles"]:
        raise ModelProfileError("共享模型原配置已删除，请在 /model 重新选择。")
    if data["providers"][data["profiles"][key]["provider_id"]].get("auth"):
        raise ModelProfileError("订阅/OAuth 登录仅供所属用户使用，不能跨用户共享。")
    return data, catalog


# LLM: 只在持有原共享目录锁的事务调用；发布内容与随机代次同次 replace，失败不能提前改内存版本。
# 函数用途: 原子保存共享引用并轮换发布版本，复用原文件不保存凭据。
def _save_catalog(home: object, catalog: dict) -> None:
    saved = {"schema": _SCHEMA, "profiles": catalog["profiles"], "catalog_generation": uuid4().hex}
    if catalog.get("initial_profile") in catalog["profiles"]:
        saved["initial_profile"] = catalog["initial_profile"]
    else:
        catalog.pop("initial_profile", None)
    write_json_file_atomic_unlocked(shared_catalog_path(home), saved)
    catalog.update(saved)


# LLM: 发布及 OAuth 边界复用 _shared_source，离线设置可显式跳过启用检查；不因读取而初始化版本。
# 函数用途: 解析已授权共享连接，普通执行与版本快照保持同一来源及用途检查。
def resolve_shared_model(home: object, profile_id: str, *, capability: str = "agentic", require_enabled: bool = True) -> dict:
    data, _ = _shared_source(home, profile_id)
    return resolved_model(data, shared_profile_key(profile_id), capability=capability, require_enabled=require_enabled)


def shared_model_provider_id(home: object, profile_id: str) -> str:
    data, _ = _shared_source(home, profile_id)
    return data["profiles"][shared_profile_key(profile_id)]["provider_id"]


# LLM: 公开投影不带代次、其他私有模型或凭据；旧发布目录只读，不触发初始化或改变原 available 语义。
# 函数用途: 给模型选择框补充已开放选项，已删除来源不再展示。
def public_shared_profiles(home: object) -> list[dict]:
    return _public_shared_rows(home, _read_catalog(home, once_per_step=True))


def public_status_model_menu(home: object) -> tuple[list[dict], str]:
    """状态展示的一代共享行和初始标签；不返回发布目录、凭据或可执行模型配置。"""
    catalog = _read_catalog(home, once_per_step=True)
    return _public_shared_rows(home, catalog), str(catalog.get("initial_profile") or "")


def _public_shared_rows(home: object, catalog: dict) -> list[dict]:
    keys = {shared_profile_key(value) for value in catalog["profiles"]}
    if not keys:
        return []
    from .model_profiles import public_model_profiles

    data = _admin_profiles(home, once_per_step=True)
    selected = {key: row for key, row in data["profiles"].items() if key in keys}
    public = public_model_profiles({**data, "profiles": selected}, SimpleNamespace())
    return [{**row, "id": "shared:" + row["id"], "shared": True} for row in public["profiles"] if row["id"] in selected]


# LLM: 原来源→发布锁顺序与 generation guard 一致；显式发布迁移旧来源，撤销不依赖损坏/已删来源且每次换代。
# 函数用途: 原子发布或撤销 API Key 模型并使旧建议失效，不改变会话选择，也不共享 OAuth。
def set_shared_profile(agent: object, profile_id: object, enabled: object) -> None:
    from .model_profiles import _save_profiles

    if not is_permission_admin(agent.home_paths):
        raise ModelProfileError("只有管理员可以发布或撤销共享模型。")
    if not isinstance(enabled, bool):
        raise ModelProfileError("共享开关必须为布尔值。")
    try:
        key = str(UUID(str(profile_id)))
    except ValueError as exc:
        raise ModelProfileError("请选择管理员自己保存的模型编号。") from exc
    path = shared_catalog_path(agent.home_paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    with locked_json_path(_admin_profiles_path(agent.home_paths)), locked_json_path(path):
        if enabled:
            data = _admin_profiles(agent.home_paths)
            if key not in data["profiles"]:
                raise ModelProfileError("管理员模型配置不存在。")
            if data["providers"][data["profiles"][key]["provider_id"]].get("auth"):
                raise ModelProfileError("订阅/OAuth 登录仅供所属用户使用，不能跨用户共享。")
            resolved_model(data, key, capability=data["profiles"][key]["capability"])
            if data["catalog_generation"] is None:
                _save_profiles(_admin_profiles_path(agent.home_paths), data)
        catalog = _read_catalog(agent.home_paths)
        keys = {shared_profile_key(value) for value in catalog["profiles"]}
        keys.add(key) if enabled else keys.discard(key)
        catalog["profiles"] = ["shared:" + value for value in sorted(keys)]
        _save_catalog(agent.home_paths, catalog)


# LLM: 只读；目录不存在视为未设置，目录损坏抛 ModelProfileError（不能当作未设置而悄悄换成部署模型）。
# 函数用途: 返回管理员给其他用户指定的初始模型引用（shared:<id>），没有设置返回空串。
def initial_profile_key(home: object) -> str:
    return str(_read_catalog(home, once_per_step=True).get("initial_profile") or "")


# LLM: 只有管理员可设；只接受管理员自己的 API Key 模型（OAuth 账号不能给别人用），设置时同次发布共享；空值清除。
#   原来源→发布锁顺序与 set_shared_profile 一致，每次保存都换代，旧建议失效。
# 函数用途: 设置或清除「其他用户的初始模型」；会写共享目录，可能同时把该模型开放共享。
def set_initial_profile(agent: object, profile_id: object) -> None:
    if not is_permission_admin(agent.home_paths):
        raise ModelProfileError("只有管理员可以指定其他用户的初始模型。")
    path = shared_catalog_path(agent.home_paths)
    path.parent.mkdir(parents=True, exist_ok=True)
    if profile_id in (None, ""):
        with locked_json_path(path):
            catalog = _read_catalog(agent.home_paths)
            catalog.pop("initial_profile", None)
            _save_catalog(agent.home_paths, catalog)
        return
    set_shared_profile(agent, profile_id, True)
    key = "shared:" + str(UUID(str(profile_id)))
    with locked_json_path(path):
        catalog = _read_catalog(agent.home_paths)
        if key not in catalog["profiles"]:
            raise ModelProfileError("这个模型刚被撤销共享，初始模型未设置，请重新选择。")
        catalog["initial_profile"] = key
        _save_catalog(agent.home_paths, catalog)

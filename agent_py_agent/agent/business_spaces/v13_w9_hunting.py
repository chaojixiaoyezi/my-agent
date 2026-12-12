"""模型分析与 owner 隔离的保存查询和回溯策略。"""
from __future__ import annotations

import json
from dataclasses import replace
from uuid import uuid4

from ..plugin_host.errors import HostAPIError
from .v13_w9_datasources import (
    w9_check_query,
    w9_get,
    w9_list,
    w9_now,
    w9_page,
    w9_require_space,
    w9_write,
)


# LLM: 任务沿 W0 assistant/job 生命周期提交，模型上下文只含请求参数。
# 函数用途: 创建自然语言转查询异步任务。
def translate(call):
    from ..gateway_parts.business_api_v13 import v13_start_model_job
    space_id = w9_require_space(call, call.params.get("space_id"))
    instruction = json.dumps({"prompt": call.params["prompt"],
        "target": call.params["target"], "result_format": "JSON"}, ensure_ascii=False)
    return v13_start_model_job(call, kind="nl_query_translation", space_id=space_id,
        instruction=instruction)


def search(call):
    from ..gateway_parts.business_api_v13 import v13_start_model_job

    space_id = w9_require_space(call, call.params.get("space_id"))
    instruction = json.dumps({"prompt": call.params["query"], "result_format": "JSON"}, ensure_ascii=False)
    return v13_start_model_job(call, kind="hunt_agent", space_id=space_id, instruction=instruction)


# LLM: 公共投影只返回合同字段，内部 owner 与扩展字段不暴露。
# 函数用途: 构造保存狩猎的闭合视图。
def _hunt_view(record):
    return {key: record[key] for key in ("hunt_id", "space_id", "name", "description",
        "query", "language", "created_by", "last_run", "revision",
        "created_at", "updated_at")}


# LLM: 即使知道 ID，也不能绕过 owner 与当前空间访问核验。
# 函数用途: 检查并返回一条本 owner 可见的狩猎记录。
def _hunt(call, record):
    if record is None or record.get("owner_id") != call.owner_id:
        raise HostAPIError("RESOURCE_NOT_FOUND", 404)
    w9_require_space(call, record["space_id"])
    return record


# LLM: 已核验空间过滤后再进入 HMAC 分页，避免跨空间游标读取。
# 函数用途: 分页列出当前空间的保存狩猎。
def list_saved(call):
    space_id = w9_require_space(call, call.params.get("space_id"))
    rows = [_hunt_view(row) for row in w9_list(call, "saved_hunts")
        if row.get("space_id") == space_id and row.get("owner_id") == call.owner_id]
    rows.sort(key=lambda row: row["hunt_id"])
    scoped = replace(call, params={**call.params, "space_id": space_id})
    return w9_page(scoped, "saved_hunts", rows)


# LLM: 不把不存在或其它 owner 的记录降级为空成功。
# 函数用途: 读取一条保存狩猎。
def get_saved(call):
    return {"hunt": _hunt_view(_hunt(call, w9_get(call, "saved_hunts", call.params["hunt_id"])))}


# LLM: 保存前检查只读语法。
# 函数用途: 在幂等事务中创建新的保存查询。
def create_saved(call):
    space_id = w9_require_space(call, call.params.get("space_id"))

    # LLM: 校验放在回调内，重放不再次执行。
    # 函数用途: 校验并保存唯一的新狩猎记录。
    def mutate(records):
        w9_check_query(call.params["query"])
        identifier, now = "hunt-" + uuid4().hex, w9_now(call)
        record = {"hunt_id": identifier, "space_id": space_id, "owner_id": call.owner_id,
            "name": call.params["name"], "description": call.params.get("description", ""),
            "query": call.params["query"], "language": call.params.get("language", "sql"),
            "created_by": call.subject_id,
            "last_run": None, "revision": 1, "created_at": now, "updated_at": now}
        records[identifier] = record
        return {"hunt": _hunt_view(record)}

    return w9_write(call, "saved_hunts", mutate)


# LLM: owner、空间与 CAS 都基于锁内最新记录，避免旧快照覆盖。
# 函数用途: 按版本删除保存狩猎并支持幂等重放。
def delete_saved(call):
    identifier = call.params["hunt_id"]

    # LLM: 收据重放在事务层处理，真实删除只发生一次。
    # 函数用途: 核验并移除最新记录。
    def mutate(records):
        record = _hunt(call, records.get(identifier))
        if call.expected_revision != record["revision"]:
            raise HostAPIError("REVISION_CONFLICT", 409)
        del records[identifier]
        return {"hunt_id": identifier, "deleted": True}

    return w9_write(call, "saved_hunts", mutate)


# LLM: 默认策略是合同明示值，不把缺配置解释成启用。
# 函数用途: 返回本 owner 的回溯策略或未配置默认值。
def get_retro_settings(call):
    record = w9_get(call, "retro_hunt_settings", call.owner_id)
    if record is None:
        return {"settings": {"enabled": False, "lookback_days": 30,
            "indicator_types": ["ip", "domain", "sha256", "md5", "url"],
            "max_matches_per_sync": 100, "revision": 0, "updated_at": None}, "configured": False}
    return _settings_view(record)


# LLM: 内部 owner 和 created_at 不属于公开设置，不能直接回传整条记录。
# 函数用途: 生成回溯策略的闭合公开投影。
def _settings_view(record):
    return {"settings": {key: record[key] for key in ("enabled", "lookback_days",
        "indicator_types", "max_matches_per_sync", "revision", "updated_at")}, "configured": True}


# LLM: CAS 比对锁内当前记录版本，首次写入仅接受版本零。
# 函数用途: 原子更新本 owner 回溯策略。
def set_retro_settings(call):
    # LLM: 不使用锁外读取值覆盖，收据仍由共享事务管理。
    # 函数用途: 校验版本并提交新策略。
    def mutate(records):
        previous = records.get(call.owner_id)
        if previous is not None and previous.get("owner_id") != call.owner_id:
            raise HostAPIError("RESOURCE_NOT_FOUND", 404)
        revision = previous["revision"] if previous else 0
        if call.expected_revision != revision:
            raise HostAPIError("REVISION_CONFLICT", 409)
        now = w9_now(call)
        record = {**call.params, "owner_id": call.owner_id, "revision": revision + 1,
            "created_at": previous["created_at"] if previous else now, "updated_at": now}
        records[call.owner_id] = record
        return _settings_view(record)

    return w9_write(call, "retro_hunt_settings", mutate)


# LLM: 只解析结构化 JSON，完整输出 schema 由 W0 job registry 最终校验。
# 函数用途: 解析模型作业对象，拒绝自由文本或非对象结果。
def _model_object(text):
    result = json.loads(text)
    if not isinstance(result, dict):
        raise ValueError("JOB_RESULT_INVALID")
    return result


# LLM: SQL 即使来自模型也须过共享只读检查，不能凭模型宣称安全。
# 函数用途: 完成翻译作业的领域结果检查。
def finalize_translation(text):
    result = _model_object(text)
    if result.get("target") == "sql":
        w9_check_query(result.get("query", ""))
    return result


# LLM: 狩猎结果保持结构化原文，W0 按 hunt_agent schema 核验后才发布。
# 函数用途: 解析异步狩猎的最终结果。
def finalize_hunt(text):
    return _model_object(text)

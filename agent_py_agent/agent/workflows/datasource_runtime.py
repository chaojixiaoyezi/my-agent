"""脚本工作区、运行身份与子进程绑定；执行仍交原脚本沙箱。"""
from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path

from ..assets.descriptor import (
    clean_json,
)
from ..common.nofollow_fs import (
    append_text_beneath,
)

_SCRIPT_WORKSPACE = ContextVar('script_workspace', default=None)
_ASSET_IM_NOTIFIER = ContextVar('asset_im_notifier', default=None)
_SCRIPT_EXECUTION_RECORD = ContextVar('script_execution_record', default=None)


# LLM: 仅可信执行包装器绑定已验版本；副本按Owner/脚本/workspace隔离，用户子进程不继承宿主ContextVar。
# 函数用途: 让原runner的Store加载取得本次已核对的同份代码与合同。
@contextmanager
def bind_script_execution_record(owner_home, script_id, workspace_root, record):
    key = (Path(owner_home).absolute(), script_id, Path(workspace_root).resolve() if workspace_root else None)
    token = _SCRIPT_EXECUTION_RECORD.set((key, deepcopy(record)))
    try:
        yield
    finally:
        _SCRIPT_EXECUTION_RECORD.reset(token)


# LLM: 仅同调用栈的相同授权范围命中，返回独立副本；不把持久字段或模型输入当作快照授权。
# 函数用途: 给原ScriptStore加载器取得当前执行记录。
def script_execution_record(owner_home, script_id, workspace_root):
    current = _SCRIPT_EXECUTION_RECORD.get()
    if current is None:
        return None
    key = (Path(owner_home).absolute(), script_id, Path(workspace_root).resolve() if workspace_root else None)
    return deepcopy(current[1]) if current[0] == key else None


# LLM: 只有可信调用方可绑定workspace，线程/异步上下文退出即恢复；不从脚本输入或持久投影取得路径权限。
# 函数用途: 给既有runner的Store读取传递同Owner的项目覆盖范围。
@contextmanager
def bind_script_workspace(owner_home, workspace_root):
    token = _SCRIPT_WORKSPACE.set((Path(owner_home).absolute(), workspace_root))
    try:
        yield
    finally:
        _SCRIPT_WORKSPACE.reset(token)


# LLM: 必须匹配原Owner，不能把一个Owner的项目环境传播给另一个Owner的Store。
# 函数用途: 读取当前脚本执行栈的可信项目范围。
def script_workspace_root(owner_home):
    current = _SCRIPT_WORKSPACE.get()
    return current[1] if current and current[0] == Path(owner_home).absolute() else None


# LLM: 通道回调由宿主原投递链注入，owner必须一致；不从通知正文、配置文件或脚本取得发送权限。
# 函数用途: 在本调用栈绑定可用IM outbox的入队回调，退出不保留通道句柄。
@contextmanager
def bind_asset_im_notifier(owner_home, notifier):
    token = _ASSET_IM_NOTIFIER.set((Path(owner_home).absolute(), notifier))
    try:
        yield
    finally:
        _ASSET_IM_NOTIFIER.reset(token)


# LLM: 本Owner固定nofollow账本先落盘；可用的宿主outbox回调仅入队，缺通道或失败不影响原业务；queued不冒称已送达。
# 函数用途: 记录资产通知，并尽力交给当前活跃IM通道。
def emit_asset_im_notification(owner_home: str | Path, *, event_type: str, title: str, message: str, payload: Mapping):
    notice = clean_json({'event_type': event_type, 'title': title, 'message': message,
                         'payload': dict(payload), 'created_at': datetime.now(timezone.utc).isoformat()})
    result = {'recorded': False, 'delivery_status': 'no_channel'}
    try:
        append_text_beneath(owner_home, ('workspace', 'runtime', 'notifications', 'im_alerts.jsonl'),
                            json.dumps(notice, ensure_ascii=False, allow_nan=False) + '\n')
        result['recorded'] = True
    except (OSError, ValueError):
        result['record_error'] = 'NOTIFICATION_STORE_UNAVAILABLE'
    binding = _ASSET_IM_NOTIFIER.get()
    if binding and binding[0] == Path(owner_home).absolute() and callable(binding[1]):
        try:
            sent = binding[1](notice)
            result['delivery_status'] = (sent if sent in ('queued', 'no_channel', 'unavailable')
                                         else ('queued' if sent is None or bool(sent) else 'unavailable'))
        except Exception:
            result['delivery_status'] = 'unavailable'
    return result


# 兼容任务文档中的大小写拼法，生产调用统一使用小写名称。
emit_Asset_im_notification = emit_asset_im_notification


# LLM: 硬门失败零执行且保留明确机器码与合同，不伪造退出成功或调用模型恢复。
# 函数用途: 构造脚本预检失败的标准脚本结果。
def _preflight_failure(script_id, record, code, check):
    from .models import ScriptExecutionResult
    stamp = time.time()
    return ScriptExecutionResult(script_id, False, None, 0, stamp, stamp, {}, '', code, code, True,
        {'script_id': script_id, 'error_code': code, 'io_contract': record.get('io_contract', {}),
         'source_check': check}, source_check=check, phase='preflight', effect_outcome='not_started')


# LLM: 时限从接缝入口开始，非法时限仍交原runner返回其原配置错误，不新增解释路径。
# 函数用途: 取得包含预检的整步截止时间。
def _script_deadline(record, options, started):
    try:
        timeout = float(options.get('timeout_seconds', record.get('timeout_seconds') or 30))
    except (ValueError, TypeError, OverflowError):
        return None
    return started + timeout if math.isfinite(timeout) and 0 < timeout <= 3600 else None


# 函数用途: 绑定本次核验的定义，只执行一次，原样返回运行器的副作用判定。
def run_bound_script(
    owner_home, script_id, inputs=None, *, runner=None, workspace_root=None,
    timeout_seconds=None, network_access=None, options=None, scheduled=False,
):
    from .script_runner import ScriptRunner, _EntrypointMissing, load_script

    started = time.monotonic()
    run_opts = dict(options or {})
    for key, val in (('timeout_seconds', timeout_seconds), ('network_access', network_access)):
        if val is not None:
            run_opts[key] = val
    with bind_script_workspace(owner_home, workspace_root):
        # 仅定时固定脚本二次核验后可以复用本栈绑定，前台与注入的运行器完全保留原约定。
        # _prepare 仍用同一 key 取独立副本、校验入口和冻结实际启动定义。
        record = None
        if scheduled and type(runner) is ScriptRunner:
            record = script_execution_record(owner_home, script_id, workspace_root)
            if record is None:
                return _preflight_failure(script_id, {}, 'SCRIPT_REVISION_DRIFT', {})
        bound = record is not None and record.get('code') and not record.get('descriptor')
        if not bound:
            try:
                record = load_script(owner_home, script_id)[1]
            except _EntrypointMissing:
                return _preflight_failure(script_id, {}, 'ENTRYPOINT_MISSING', {})
        deadline = _script_deadline(record, run_opts, started)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _preflight_failure(script_id, record, 'SCRIPT_TIMEOUT', {})
            run_opts['timeout_seconds'] = remaining
        if bound:
            return runner.run_script(script_id, inputs, **run_opts)
        runner = runner or ScriptRunner(owner_home, workspace_root=workspace_root)
        with bind_script_execution_record(owner_home, script_id, workspace_root, record):
            return runner.run_script(script_id, inputs, **run_opts)


def sdk_preload_bootstrap():
    """先定位只读包与凭据客户端；工作上下文类型留到脚本实际 import 时初始化。安装包没有源码，入口只有 __init__.pyc。"""
    return ('import os,runpy,sys,importlib.util as u;'
        'p=sys.argv.pop(1)+"/agent_py_agent";f=p+"/__init__.py";'
        's=u.spec_from_file_location("agent_py_agent",f if os.path.exists(f) else f+"c",submodule_search_locations=[p]);'
        'm=u.module_from_spec(s);sys.modules["agent_py_agent"]=m;s.loader.exec_module(m);'
        'import agent_py_agent.agent.workflows,agent_py_agent.runtime_sdk;')

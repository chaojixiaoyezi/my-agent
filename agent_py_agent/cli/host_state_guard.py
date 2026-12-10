from __future__ import annotations

# LLM: H3（3a 最终裁定的顺手项，2026-10-02）：模型在宿主命令沙箱里跑 my-agent CLI 时宿主状态只读（A 类），而 CLI 每条命令都要
#   构造完整 SimpleAgent、启动时写 workspace/runtime 下的本地库，所以起不来（Full Access 和隔离 owner 都这样）。这里只把这种失败
#   换成一行结构化错误：判断只读结构化事实——宿主给沙箱命令设的环境标记（path_access_policy.HOST_STATE_READ_ONLY_ENV，由
#   tooling/shell._subprocess_text_env 设）加异常的 errno / sqlite 错误码，不解析报错文字；其它异常原样抛出，沙箱外的 CLI 行为不变。
#   只读子命令走只读启动已由 3a 于 2026-10-03 定乙不做，见 docs/design/CLI_READONLY_STARTUP.md；本模块只映射 H3 沙箱中的宿主状态权限失败。
# 模块用途: 让 my-agent CLI 在模型命令沙箱里因宿主状态只读起不来时，输出结构化错误码而不是 sqlite/权限异常堆栈。
import errno
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager

from ..agent.path_access_policy import HOST_STATE_READ_ONLY_ENV

# 常量用途: 表示“没有写权限”的 errno（Seatbelt 拒写是 EPERM，bwrap 只读挂载是 EROFS，普通权限是 EACCES）。
_PERMISSION_ERRNOS = frozenset({errno.EPERM, errno.EACCES, errno.EROFS})
# 常量用途: 表示“没有写权限”的 sqlite 主错误码：SQLITE_PERM=3、SQLITE_READONLY=8、SQLITE_CANTOPEN=14（库或伴随文件建不出来）。
_SQLITE_PERMISSION_CODES = frozenset({3, 8, 14})
# 常量用途: 结构化错误码，写在 stderr 的一行里，模型和人都按它判断。
CLI_HOST_STATE_READ_ONLY = "CLI_HOST_STATE_READ_ONLY"
# 沙箱里起不来的宿主状态子命令 → 可直接照抄的内置工具调用；按顺序取第一条全部词都出现在命令行里的映射，未列出的保持通用提示。
_tool_hints = (
    (("runtime-stale-attempts", "--settle"), 'runtime_governance {"action":"settle_stale_attempts","admin_authorized":true}'),
    (("runtime-stale-attempts",), 'runtime_governance {"action":"reconcile_preview"}'),
    (("home-retention",), 'runtime_governance {"action":"reconcile_preview"}'),
    (("home-index-rebuild",), 'runtime_governance {"action":"reconcile_preview"}'),
    (("gateway", "status"), 'gateway_status {}'),
    (("credentials", "revoke"), 'request_credentials {"operation":"revoke","credential_ref":"<cred_ 引用>"}'),
    (("credentials", "status"), 'request_credentials {"operation":"status","credential_ref":"<cred_ 引用>"}'),
    (("credentials",), 'request_credentials {"operation":"list"}'),
)


# LLM: 包住非交互命令的整个执行（启动和命令本身）：沙箱里命令真要写宿主状态时同样给这个码，不崩出堆栈。退出码 1。
# 函数用途: 在命令沙箱里把宿主状态只读导致的权限类失败换成一行结构化错误并退出。
@contextmanager
def host_state_read_only_guard() -> Iterator[None]:
    try:
        yield
    except Exception as exc:
        if not _host_state_permission_failure(exc):
            raise
        path = str(getattr(exc, "filename", "") or "")
        hint = _tool_hint(sys.argv[1:])
        advice = f"请改用内置工具：{hint}" if hint else "请改用对应的内置工具。"
        print(f"my-agent: error_code={CLI_HOST_STATE_READ_ONLY} path={path} "
              f"在模型命令的沙箱里宿主状态只读，my-agent CLI 起不来；{advice}", file=sys.stderr)
        raise SystemExit(1) from exc


# LLM: 只比对命令行里的固定子命令词，不解析参数值；无匹配返回空串，调用方退回通用提示。
# 函数用途: 为沙箱里起不来的子命令给出准确的内置工具调用。
def _tool_hint(argv: list[str]) -> str:
    words = set(argv)
    for required, hint in _tool_hints:
        if all(word in words for word in required):
            return hint
    return ""


# LLM: 只认宿主设的标记 "1" 和结构化错误码；Python 3.10 的 sqlite 异常没有 sqlite_errorcode，按不是权限失败处理（原样抛出）。
# 函数用途: 判断一个异常是否是“命令沙箱里宿主状态只读”造成的权限失败。
def _host_state_permission_failure(exc: BaseException) -> bool:
    if os.environ.get(HOST_STATE_READ_ONLY_ENV) != "1":
        return False
    import sqlite3

    # 脱敏包装会隐藏 traceback 的 context，但权限事实仍在原异常链；不读取文案或公开内层路径。
    # 链深与循环都设界，异常对象不能让 CLI 错误处理本身无限遍历。
    seen: set[int] = set()
    for _ in range(16):
        if id(exc) in seen:
            break
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno in _PERMISSION_ERRNOS:
            return True
        code = getattr(exc, "sqlite_errorcode", None) if isinstance(exc, sqlite3.Error) else None
        if type(code) is int and (code & 0xFF) in _SQLITE_PERMISSION_CODES:
            return True
        cause = exc.__cause__ if exc.__cause__ is not None else exc.__context__
        if cause is None:
            break
        exc = cause
    return False


__all__ = ["CLI_HOST_STATE_READ_ONLY", "host_state_read_only_guard"]

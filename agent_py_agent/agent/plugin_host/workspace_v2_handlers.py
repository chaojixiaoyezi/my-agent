# LLM: 内部handler仅接已核owner；W4/W6先核来源/能力/线程/幂等，路径不能扩权，所有用户相对路径逐段nofollow。
# 模块用途: 提供通用文件预览、20MiB上传下载及有界只读Git观察，不执行仓库自定义diff或fsmonitor。
from __future__ import annotations

import base64
import codecs
import hashlib
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from os import stat as _stat
from pathlib import Path

from ..common.directory_lock import locked_private_directory
from ..common.fd_wait import fd_ready
from ..common.nofollow_fs import (
    NoFollowPathError,
    open_directory_beneath,
    open_readonly_file_beneath,
)
from ..common.process_spawn import spawn_popen
from ..conversation.workspace_context import validate_workspace_directory
from ..path_access_policy import HOST_STATE_OWNER_DIRS
from ..user_space.owner_resolver import OwnerIdentity
from .authorization import workspace_directory
from .capabilities_v2_handlers import _parts
from .errors import HostAPIError

_MAX, _GIT_MAX = 20 * 1024 * 1024, 256 * 1024


@dataclass(frozen=True)
class _GitInspectionLimits:
    timeout_seconds: float = 5.0
    max_entries: int = 20_000
    max_depth: int = 64


_GIT_LIMITS = _GitInspectionLimits()


# LLM: 内外工作根及子路径均按Unicode casefold与inode拒绝.git及宿主控制目录/runs，不能误杀普通前缀。
# 函数用途: 拒绝把当前家目录内的运行状态当作工作区文件。
def _forbid_internal(home, target):
    if any(part.casefold() == ".git" for part in target.parts):
        raise HostAPIError("PATH_OUTSIDE_WORKSPACE", 403)
    t_parts = tuple(p.casefold() for p in target.parts)
    for base in (home, home.resolve(strict=False)):
        h_parts = tuple(p.casefold() for p in base.parts)
        if t_parts[:len(h_parts)] == h_parts:
            rel = t_parts[len(h_parts):]
            if any(rel[:len(parts)] == tuple(p.casefold() for p in parts) for parts in (*HOST_STATE_OWNER_DIRS, ("runs",))):
                raise HostAPIError("WORKSPACE_PATH_INVALID")
    inodes = set()
    for parts in (*HOST_STATE_OWNER_DIRS, ("runs",)):
        try:
            st = home.joinpath(*parts).lstat()
            inodes.add((st.st_dev, st.st_ino))
        except OSError:
            pass
    if inodes:
        for node in (target, *target.parents):
            try:
                st = node.lstat()
                if (st.st_dev, st.st_ino) in inodes:
                    raise HostAPIError("WORKSPACE_PATH_INVALID")
            except HostAPIError:
                raise
            except OSError:
                pass
# LLM: 目录I/O前先拒绝.git组件，再核owner内外根与控制目录；持有字面路径FD，resolve不能放行根链接。
# 函数用途: 验证根并在全程持有目录FD，所有异常关闭资源。
@contextmanager
def _directory(context, payload, parts=()):
    descriptor = -1
    try:
        home = context.owner_home.home_dir
        root = home / Path(payload["workspace_dir"]).expanduser()
        _forbid_internal(home, root.joinpath(*parts))
        if ".." in root.parts:
            raise HostAPIError("WORKSPACE_PATH_INVALID")
        if root.is_relative_to(home):
            validate_workspace_directory(root, owner_home=home, is_admin=context.identity == OwnerIdentity.local_main(),
                                         home_root=context.owner_home.root)
        else:
            root = workspace_directory(context, str(root))
        _forbid_internal(home, root.joinpath(*parts))
        prefix = root.parts[1:]
        descriptor = open_directory_beneath(root.anchor, (*prefix, *parts), require_dir_fd=True)
        yield root, prefix, descriptor
    except HostAPIError:
        raise
    except (OSError, ValueError, TypeError, KeyError):
        raise HostAPIError("WORKSPACE_PATH_INVALID") from None
    finally:
        if descriptor >= 0:
            os.close(descriptor)
# LLM: 限额严格整型，bool/零/超上限均拒绝，不能借大整数变成无界读取。
# 函数用途: 检查数量或字节预算。
def _limit(value, maximum):
    if type(value) is not int or not 1 <= value <= maximum:
        raise HostAPIError("INVALID_SCHEMA")
    return value
# LLM: 逐项先滤控制目录和任意大小写.git再lstat，不跟随链接，仅展示普通单链接文件/目录。
# 函数用途: 返回查询匹配的直接子项，跳过Git内部噪声。
def list_workspace_files(context, payload):
    parts, items = _parts(payload["relative_path"]) if payload.get("relative_path") else (), []
    limit = _limit(payload.get("limit", 200), 2000)
    with _directory(context, payload, parts) as (root, _, descriptor):
        with os.scandir(descriptor) as entries:
            for entry in entries:
                try:
                    _forbid_internal(context.owner_home.home_dir, root.joinpath(*parts, entry.name))
                except HostAPIError:
                    continue
                info = entry.stat(follow_symlinks=False)
                if entry.name.casefold() == ".git" or payload.get("query", "").casefold() not in entry.name.casefold():
                    continue
                if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode) and info.st_nlink == 1):
                    continue
                items.append({"name": entry.name, "relative_path": "/".join((*parts, entry.name)),
                              "kind": "dir" if stat.S_ISDIR(info.st_mode) else "file",
                              "size_bytes": info.st_size, "modified_at": info.st_mtime})
                if len(items) == limit:
                    break
        return {"workspace_dir": str(root), "relative_path": "/".join(parts), "items": items}
# LLM: 相对文件另核控制目录，只读普通单链接文件；至多读取预算+1字节，不把预览行数当总行数。
# 函数用途: 读取一份有界字节预览。
def _read(home, root, prefix, path, limit):
    parts = _parts(path)
    _forbid_internal(home, root.joinpath(*parts))
    with os.fdopen(open_readonly_file_beneath(root.anchor, (*prefix, *parts)), "rb") as stream:
        return stream.read(limit + 1), os.fstat(stream.fileno()).st_size
# LLM: 经当前home的控制目录检查后预览；UTF8切在多字节中不误判binary，截断总行数未知。
# 函数用途: 返回文本行范围或二进制预览。
def read_workspace_file(context, payload):
    limit = _limit(payload.get("max_bytes", 262144), _MAX)
    with _directory(context, payload) as (root, prefix, _):
        raw, size = _read(context.owner_home.home_dir, root, prefix, payload["path"], limit)
        truncated, raw = len(raw) > limit, raw[:limit]
        try:
            content = codecs.getincrementaldecoder("utf-8")().decode(raw, final=not truncated)
            if "\x00" in content:
                raise UnicodeError
        except UnicodeError:
            return {"path": payload["path"], "is_binary": True, "content": base64.b64encode(raw).decode(),
                    "total_lines": None, "start_line": None, "end_line": None, "size_bytes": size, "truncated": truncated, "sha256": hashlib.sha256(raw).hexdigest()}
        lines = content.splitlines(keepends=True)
        start = _limit(payload.get("start_line", 1), 2**31 - 1)
        end = _limit(payload.get("end_line", max(start, len(lines))), 2**31 - 1)
        if end < start:
            raise HostAPIError("INVALID_SCHEMA")
        selected = "".join(lines[start - 1:end])
        return {"path": payload["path"], "is_binary": False, "content": selected,
                "total_lines": None if truncated else len(lines), "start_line": start, "end_line": min(end, len(lines)),
                "size_bytes": size, "truncated": truncated,
                "sha256": hashlib.sha256(selected.encode("utf-8")).hexdigest()}
# LLM: 上传固定在uploads且拒绝内部控制目标；解码前后都限额，原子nofollow写提交后故障保持unknown。
# 函数用途: 保存通用模板或媒体，不按扩展名另造领域接口。
def upload_workspace_file(context, payload):
    parts = _parts(payload.get("path", payload.get("filename", "")))
    parts = parts if parts[0] == "uploads" else ("uploads", *parts)
    encoded = payload.get("data_base64")
    if not isinstance(encoded, str) or len(encoded) > 4 * ((_MAX + 2) // 3):
        raise HostAPIError("PAYLOAD_TOO_LARGE", 413)
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise HostAPIError("INVALID_SCHEMA") from None
    if len(raw) > _MAX:
        raise HostAPIError("PAYLOAD_TOO_LARGE", 413)
    revision = payload.get("expected_revision")
    if revision is not None and (type(revision) is not int or revision < 0):
        raise HostAPIError("INVALID_SCHEMA")
    # 历史整数版本采用文件 mtime_ns，0 表示缺失；检查和发表共用同一 owner 锁。
    with _owner_file_lock(context), _directory(context, payload) as (root, prefix, _):
        _forbid_internal(context.owner_home.home_dir, root.joinpath(*parts))
        parent = open_directory_beneath(root.anchor, (*prefix, *parts[:-1]), create=True, require_dir_fd=True)
        try:
            current, current_revision = _entry_state(parent, parts[-1])
            if current == "dir" or revision is not None and revision != current_revision:
                raise _FileConflict(current_revision=current_revision)
            try:
                write_bytes_atomic_beneath(root.anchor, (*prefix, *parts), raw,
                    parent_fd=parent, expected_state=(current, current_revision))
                saved_revision = os.stat(parts[-1], dir_fd=parent, follow_symlinks=False).st_mtime_ns
            except OSError:
                raise HostAPIError("OUTCOME_UNKNOWN", 503, "unknown") from None
        finally:
            os.close(parent)
    return {"path": "/".join(parts), "size_bytes": len(raw), "revision": saved_revision}
# LLM: 下载目标经过同一控制目录门，不默默截断大文件，20MiB上限按原字节计算。
# 函数用途: 下载完整通用文件。
def download_workspace_file(context, payload):
    with _directory(context, payload) as (root, prefix, _):
        raw, size = _read(context.owner_home.home_dir, root, prefix, payload["path"], _MAX)
        if len(raw) > _MAX:
            raise HostAPIError("PAYLOAD_TOO_LARGE", 413)
        return {"path": payload["path"], "data_base64": base64.b64encode(raw).decode(), "size_bytes": size}
# LLM: 宿主构造的Git路径规格标记类；普通用户str不会被误认为宿主规格，始终保持--literal-pathspecs。
# 类用途: 结构化区分宿主生成的:(literal)/:(exclude,icase)规格与用户原始路径字符串。
class _Spec(str):
    pass
# LLM: 固定argv禁shell、外部diff/fsmonitor和锁写；管道最多读256KiB+1，超时/超量立即清理子进程。
# 函数用途: 在已持目录FD内执行一条有界只读Git命令。
def _git_remaining(deadline, *, retryable=True):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _git_timeout(retryable)
    return remaining


def _git_timeout(retryable):
    return HostAPIError("WORKSPACE_GIT_TIMEOUT", 503 if retryable else 504,
                        message="Git 查询超出时间预算，请稍后重试。")


def _git(descriptor, arguments, deadline=None):
    output = bytearray()
    shared_deadline = deadline is not None
    if not shared_deadline:
        deadline = time.monotonic() + _GIT_LIMITS.timeout_seconds
    _git_remaining(deadline, retryable=shared_deadline)
    env = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0", "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_LAZY_FETCH": "1"}
    lit = () if any(isinstance(a, _Spec) for a in arguments) else ("--literal-pathspecs",)
    git = ["git", "--no-pager", *lit, "--attr-source=4b825dc642cb6eb9a060e54bf8d69288fbee4904", "-c", "core.attributesFile=" + os.devnull, "-c", "core.fsmonitor=false", "-c", "color.ui=never", "-c", "color.diff=never", "-c", "color.status=never", "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "-c", "diff.srcPrefix=a/", "-c", "diff.dstPrefix=b/", "-c", "core.worktree=.", *arguments]
    if shared_deadline:
        git[1:1] = ["--git-dir=.git", "--work-tree=."]
    command = [sys.executable, "-c", "import os,sys; os.fchdir(int(sys.argv[1])); os.execvpe(sys.argv[2],sys.argv[2:],os.environ)", str(descriptor), *git]
    with spawn_popen(command, cwd="/", pass_fds=(descriptor,), env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        try:
            while fd_ready(process.stdout, timeout=_git_remaining(deadline, retryable=shared_deadline)):
                chunk = os.read(process.stdout.fileno(), min(65536, _GIT_MAX + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > _GIT_MAX:
                    process.kill()
                    break
            else:
                raise _git_timeout(shared_deadline)
            process.wait(timeout=_git_remaining(deadline, retryable=shared_deadline))
            if process.returncode and len(output) <= _GIT_MAX:
                raise HostAPIError("WORKSPACE_GIT_FAILED")
        except subprocess.TimeoutExpired:
            raise _git_timeout(shared_deadline) from None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    return bytes(output[:_GIT_MAX]).decode("utf-8", "replace"), len(output) > _GIT_MAX
_ESC = {b"n": b"\n", b"t": b"\t", b"r": b"\r", b"b": b"\b", b"f": b"\f", b"v": b"\v", b"a": b"\a", b"\\": b"\\", b'"': b'"'}
_PFX = ("a/", "b/", "i/", "w/", "c/", "o/", "1/", "2/")
# LLM: 解码Git双引号与八进制字节/C转义路径，按需剥离展示前缀，未知前缀返回None触发整块拒绝。
# 函数用途: 还原Git diff头中的带引号或转义路径。
def _unq(token, strip_prefix=True):
    if token.startswith('"') or token.endswith('"'):
        if not re.fullmatch(r'"(?:\\.|[^"\\])*"', token):
            return None
        raw = re.sub(rb"\\([0-7]{1,3}|.)", lambda m: bytes([int(m[1], 8)]) if m[1].isdigit() else _ESC.get(m[1], m[1]), token[1:-1].encode())
        token = raw.decode("utf-8", "replace")
    return token if not strip_prefix else (token[2:] if token.startswith(_PFX) else None)
# LLM: 过滤落入宿主控制目录或runs的Git变更与diff块，按行首diff头与C转义路径严格拦截。
# 函数用途: 拆解Git状态与diff并剔除受保护子目录条目。
def _git_filter(home, root, status, diff):
    # LLM: 逐项校验相对路径是否触碰宿主受保护目录，任一为None或越界即整块拒绝。
    # 函数用途: 判断Git状态或diff条目涉及的路径集合是否全部安全。
    def _ok(paths):
        try:
            for p in paths:
                if p is None:
                    return False
                if p:
                    _forbid_internal(home, root / p)
            return True
        except HostAPIError:
            return False
    entries, changed = iter(status.split("\x00")), []
    branch = next(entries, "").removeprefix("## ").split("...")[0].removeprefix("No commits yet on ")
    for entry in filter(None, entries):
        code, rel = entry[:2], entry[3:]
        old = next(entries, "") if ("R" in code or "C" in code) else ""
        if _ok((rel, old)):
            changed.append({"status": code.strip(), "path": rel})
    kept = []
    for chunk in re.split(r"(?m)(?=^diff --git )", diff):
        if not chunk.startswith("diff --git "):
            continue
        head, hdr = chunk.split("\n", 1)[0][11:], chunk.split("\n@@", 1)[0].splitlines()[1:]
        ren = [_unq(ln.split(" ", 2)[2], False) for ln in hdr if ln.startswith(("rename from ", "rename to ", "copy from ", "copy to "))]
        pm = [_unq(ln[4:].split("\t", 1)[0]) for ln in hdr if ln.startswith(("--- ", "+++ ")) and ln[4:].strip() != "/dev/null"]
        known = {p for p in (*ren, *pm) if p}
        pairs = [(lp, rp) for m in re.finditer(r" ", head) if (lp := _unq(head[:m.start()])) is not None and (rp := _unq(head[m.end():])) is not None]
        hp = next((p for p in pairs if known and set(p) <= known), next((p for p in pairs if not known and (p[0] == p[1] or p[0].rpartition("/")[0] == p[1].rpartition("/")[0])), pairs[0] if pairs else (None,)))
        if len(hp) == 2 and _ok((*hp, *ren, *pm)):
            kept.append(chunk)
    return branch, changed, "".join(kept)
def _git_metadata_changed():
    return HostAPIError("WORKSPACE_GIT_METADATA_CHANGED", 503,
                        message="Git 元数据在核验期间发生变化，请稍后重试。")


def _git_metadata_limit():
    return HostAPIError("WORKSPACE_GIT_METADATA_LIMIT", 503,
                        message="Git 元数据超出核验项数或深度上限，请在仓库维护后重试。")


def _git_metadata_denied():
    return HostAPIError("WORKSPACE_GIT_EXTERNAL_METADATA_DENIED", 403,
                        message="Git 元数据含外置引用、链接或特殊文件，请使用独立仓库。")


def _check_git_metadata(descriptor, deadline, remaining, max_depth):
    # 每次启动从持有的工作区 FD 重新检查，两个命令共用请求总预算。

    def scan(parent, name, observed, depth):
        nonlocal remaining
        _git_remaining(deadline)
        if depth > max_depth:
            raise _git_metadata_limit()
        directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            expected = _entry_identity(observed)
            if _entry_identity(os.fstat(directory)) != expected:
                raise _git_metadata_changed()
            with os.scandir(directory) as entries:
                for entry in entries:
                    _git_remaining(deadline)
                    if remaining == 0:
                        raise _git_metadata_limit()
                    remaining -= 1
                    if entry.name.casefold() in {"commondir", "alternates", "attributes"}:
                        raise _git_metadata_denied()
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(info.st_mode):
                        scan(directory, entry.name, info, depth + 1)
                    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise _git_metadata_denied()
            if _entry_identity(os.fstat(directory)) != expected:
                raise _git_metadata_changed()
        finally:
            os.close(directory)

    _git_remaining(deadline)
    observed = _stat(".git", dir_fd=descriptor, follow_symlinks=False)
    if not stat.S_ISDIR(observed.st_mode):
        raise _git_metadata_denied()
    try:
        scan(descriptor, ".git", observed, 0)
    except (FileNotFoundError, NotADirectoryError):
        raise _git_metadata_changed() from None
    _git_remaining(deadline)
    return _entry_identity(observed), remaining


def _check_git_metadata_root(descriptor, expected, deadline):
    _git_remaining(deadline)
    try:
        observed = _stat(".git", dir_fd=descriptor, follow_symlinks=False)
    except FileNotFoundError:
        raise _git_metadata_changed() from None
    if not stat.S_ISDIR(observed.st_mode):
        raise _git_metadata_denied()
    if _entry_identity(observed) != expected:
        raise _git_metadata_changed()


# LLM: Git启动前核目标控制目录和nofollow；NUL分隔保留换行/空格文件名，状态不足时不宣称clean。
# 函数用途: 返回Git分支、变更清单和有界diff；workspace.git.inspect可由注册层映射同一函数。
def inspect_workspace_git(context, payload):
    limits = _GIT_LIMITS
    deadline = time.monotonic() + limits.timeout_seconds
    parts = _parts(payload["path"]) if payload.get("path") else ()
    path = "/".join(parts)
    with _directory(context, payload) as (root, prefix, descriptor):
        home = context.owner_home.home_dir
        _forbid_internal(home, root / path)
        if parts:
            _git_remaining(deadline)
            parent = open_directory_beneath(root.anchor, (*prefix, *parts[:-1]), require_dir_fd=True)
            try:
                if stat.S_ISLNK(os.stat(parts[-1], dir_fd=parent, follow_symlinks=False).st_mode):
                    raise HostAPIError("WORKSPACE_PATH_INVALID")
            except FileNotFoundError:
                pass
            finally:
                os.close(parent)
        ex = [_Spec(f":(exclude,icase){home.joinpath(*p).relative_to(root).as_posix()}")
              for p in (*HOST_STATE_OWNER_DIRS, ("runs",)) if home.joinpath(*p).is_relative_to(root)]
        specs = [_Spec(f":(literal){path or '.'}"), *ex]
        metadata, remaining = _check_git_metadata(descriptor, deadline, limits.max_entries, limits.max_depth)
        _check_git_metadata_root(descriptor, metadata, deadline)
        status, limited = _git(descriptor, ["status", "--porcelain=v1", "-b", "-z", "--ignore-submodules=all", "--", *specs], deadline)
        _check_git_metadata_root(descriptor, metadata, deadline)
        metadata, _ = _check_git_metadata(descriptor, deadline, remaining, limits.max_depth)
        _check_git_metadata_root(descriptor, metadata, deadline)
        diff, truncated = _git(descriptor, ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--ignore-submodules=all", "--", *specs], deadline)
        _check_git_metadata_root(descriptor, metadata, deadline)
        branch, changed, diff = _git_filter(home, root, status, diff)
        _git_remaining(deadline)
        return {"branch": branch, "clean": not changed and not diff and not limited and not truncated,
                "changed_files": changed, "diff": diff, "truncated": limited or truncated}


class _FileConflict(HostAPIError):
    """冲突只公开当前内容标识，不回显路径、正文或异常链。"""

    # LLM: 公开值只能由领域显式提供，不解析异常文案，也不接受开放式错误字段。
    # 函数用途: 保存当前内容哈希或上传整数版本，供调用方重新读取后重试。
    def __init__(self, *, current_sha256=None, current_revision=None):
        super().__init__("REVISION_CONFLICT", 409)
        self.details = {key: value for key, value in
            (("current_sha256", current_sha256), ("current_revision", current_revision)) if value is not None}

    # LLM: 只在原错误字段之外加结构化当前值，不泄露底层路径或正文。
    # 函数用途: 把冲突的当前标识带到原门户错误信封。
    def to_payload(self):
        return {**super().to_payload(), "details": self.details}


# LLM: 词法拒绝先于I/O，内部门的错误不能通过新动作换成成功。
# 函数用途: 检查新文件动作的相对路径。
def _write_parts(value):
    """在打开目录前拒绝字面越界；不把 resolve 的结果当作新授权。"""
    try:
        parts = _parts(value)
        if any(part.startswith("-") for part in parts):
            raise ValueError("option-like path")
        return parts
    except (HostAPIError, ValueError, TypeError):
        raise HostAPIError("PATH_OUTSIDE_WORKSPACE", 403) from None


@contextmanager
# LLM: 同一owner所有门户写共享跨进程锁；锁不能代替对非合作文件写者的父FD复核。
# 函数用途: 串行处理本人门户文件写入。
def _owner_file_lock(context):
    """跨进程共用同一 owner 锁，使读取 CAS 到原子发表之间不夹入另一门户写。"""
    with locked_private_directory(context.owner_home.home_dir, relative_parts=("tmp",),
                                  lock_name=".workspace-files.lock"):
        yield


@contextmanager
# LLM: 默认工作根取认证owner事实，新动作参数不能指定owner或任意工作根。
# 函数用途: 经原目录授权门取得新文件动作的安全根。
def _write_directory(context, payload, parts):
    """新接口默认使用认证 owner 的工作区；显式目录仍只走原授权门。"""
    selected = {"workspace_dir": str(context.owner_home.workspace_dir), **payload}
    try:
        with _directory(context, selected) as opened:
            _forbid_internal(context.owner_home.home_dir, opened[0].joinpath(*parts))
            yield opened
    except HostAPIError as error:
        if error.code.startswith("WORKSPACE_"):
            raise HostAPIError("PATH_OUTSIDE_WORKSPACE", 403) from None
        raise
    except (NoFollowPathError, NotADirectoryError):
        raise HostAPIError("PATH_OUTSIDE_WORKSPACE", 403) from None


# LLM: 路径由上层词法核验，元数据仅相对已持有的父FD读取。
# 函数用途: 不跟随链接地读取叶条目状态。
def _entry_stat(parent, name):
    """固定父 FD 的元数据读取；不修改全局 os.stat 的平台能力语义。"""
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


# LLM: 内容读取前后必须包含类型、链接数及变更时间，不能只比较大小。
# 函数用途: 提取文件一致性检查所需的元数据指纹。
def _entry_identity(item):
    return (item.st_dev, item.st_ino, item.st_mode, item.st_nlink,
            item.st_size, item.st_mtime_ns, item.st_ctime_ns)


# LLM: 整叶读取按最初字节数有界，前后指纹不一致时不能签出有效CAS标识。
# 函数用途: 从固定父FD读取普通单链接文件的完整哈希与上传版本。
def _entry_state(parent, name):
    """只从固定父 FD 读取单链接普通文件；按首次 size 读取，增长不能制造无限循环。"""
    try:
        before = _entry_stat(parent, name)
    except FileNotFoundError:
        return "absent", 0
    if stat.S_ISDIR(before.st_mode):
        return "dir", before.st_mtime_ns
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise HostAPIError("PATH_OUTSIDE_WORKSPACE", 403)
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=parent)
    try:
        opened = os.fstat(descriptor)
        if _entry_identity(opened) != _entry_identity(before):
            raise _FileConflict(current_sha256="unknown")
        digest, remaining = hashlib.sha256(), before.st_size
        while remaining:
            chunk = os.read(descriptor, min(65536, remaining))
            if not chunk:
                raise _FileConflict(current_sha256="unknown")
            digest.update(chunk)
            remaining -= len(chunk)
        if (_entry_identity(os.fstat(descriptor)) != _entry_identity(before)
                or _entry_identity(_entry_stat(parent, name)) != _entry_identity(before)):
            raise _FileConflict(current_sha256="unknown")
        return digest.hexdigest(), before.st_mtime_ns
    finally:
        os.close(descriptor)


# LLM: FD 是 CAS 所检查的父目录；字面父链被换名时拒绝，不把新路径当作原授权对象。
# 函数用途: 发表前确认当前路径仍然指向一直持有的父目录。
def _verify_write_parent(root, relative_parts, parent_fd):
    observed = open_directory_beneath(root, relative_parts[:-1], require_dir_fd=True)
    try:
        wanted, current = os.fstat(parent_fd), os.fstat(observed)
        if (wanted.st_dev, wanted.st_ino) != (current.st_dev, current.st_ino):
            raise HostAPIError("PATH_OUTSIDE_WORKSPACE", 403)
    finally:
        os.close(observed)


# LLM: 本地发表接缝保留原故障注入口；CAS、临时叶和rename全用调用者持有的同一父FD。
# 函数用途: 刷盘后复查父目录与叶内容，再原子替换文件，发表后故障始终返回unknown。
def write_bytes_atomic_beneath(root, relative_parts, payload, *, parent_fd, expected_state):
    _verify_write_parent(root, relative_parts, parent_fd)
    name = relative_parts[-1]
    temporary = "." + name + ".tmp-" + secrets.token_hex(16)
    descriptor, committed = -1, False
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=parent_fd)
        remaining = memoryview(payload)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError("文件未完整写入")
            remaining = remaining[written:]
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        _verify_write_parent(root, relative_parts, parent_fd)
        observed = _entry_state(parent_fd, name)
        if observed != expected_state:
            raise _FileConflict(current_sha256=observed[0], current_revision=observed[1])
        os.replace(temporary, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        committed = True
        os.fsync(parent_fd)
        _verify_write_parent(root, relative_parts, parent_fd)
    except (OSError, HostAPIError):
        if committed:
            raise HostAPIError("OUTCOME_UNKNOWN", 503, "unknown") from None
        raise
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            os.unlink(temporary, dir_fd=parent_fd)
        except FileNotFoundError:
            pass


# LLM: 调用方持有owner锁且已读取整叶状态；不允许缺失CAS条件的无条件覆盖。
# 函数用途: 验证内容版本或仅创建的显式前置条件。
def _file_cas(payload, current):
    """写入必须显式选择内容 CAS 或仅创建，不能默默覆盖。"""
    expected = payload.get("expected_sha256")
    if payload.get("create_only") is True:
        if current != "absent":
            raise _FileConflict(current_sha256=current)
        if expected not in (None, "absent"):
            raise HostAPIError("INVALID_SCHEMA")
    elif not isinstance(expected, str) or (expected != "absent" and re.fullmatch(r"[0-9a-f]{64}", expected) is None):
        raise HostAPIError("INVALID_SCHEMA")
    elif current != expected:
        raise _FileConflict(current_sha256=current)


# LLM: 仅有界创建指定父链和叶目录，发表前后复核父FD；创建后异常不能冒充未执行。
# 函数用途: 在本人工作区创建目录，不递归删除或扩大工作根。
def mkdir_workspace_file(context, payload):
    """只创建指定目录或有限父链；文件占位和链接都不转成目录。"""
    parts = _write_parts(payload.get("path"))
    with _owner_file_lock(context), _write_directory(context, payload, parts) as (root, prefix, _):
        try:
            parent = open_directory_beneath(root.anchor, (*prefix, *parts[:-1]),
                                            create=payload.get("parents", False), require_dir_fd=True)
            try:
                _verify_write_parent(root.anchor, (*prefix, *parts), parent)
                try:
                    existing = _entry_stat(parent, parts[-1])
                except FileNotFoundError:
                    existing = None
                if existing is not None:
                    if stat.S_ISLNK(existing.st_mode) or stat.S_ISREG(existing.st_mode) and existing.st_nlink != 1:
                        raise HostAPIError("PATH_OUTSIDE_WORKSPACE", 403)
                    if not stat.S_ISDIR(existing.st_mode):
                        raise HostAPIError("STATE_CONFLICT", 409)
                    return {"path": "/".join(parts), "created": False}
                _verify_write_parent(root.anchor, (*prefix, *parts), parent)
                os.mkdir(parts[-1], 0o700, dir_fd=parent)
                try:
                    os.fsync(parent)
                    _verify_write_parent(root.anchor, (*prefix, *parts), parent)
                except (OSError, HostAPIError):
                    raise HostAPIError("OUTCOME_UNKNOWN", 503, "unknown") from None
                return {"path": "/".join(parts), "created": True}
            finally:
                os.close(parent)
        except (FileNotFoundError, FileExistsError):
            raise HostAPIError("STATE_CONFLICT", 409) from None


# LLM: 同一父FD贯穿整叶CAS、临时写与发表，原子替换前重核父链和叶内容，失败不盲重试。
# 函数用途: 以内容哈希前置条件写入有界文件。
def write_workspace_file(context, payload):
    """在原 owner 锁内验证整文件 sha256，并由既有 nofollow 原子写叶发表。"""
    parts = _write_parts(payload.get("path"))
    encoded = payload.get("content_b64")
    if not isinstance(encoded, str):
        raise HostAPIError("INVALID_SCHEMA")
    if len(encoded) > 4 * ((_MAX + 2) // 3):
        raise HostAPIError("LIMIT_EXCEEDED")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise HostAPIError("INVALID_SCHEMA") from None
    if len(raw) > _MAX:
        raise HostAPIError("LIMIT_EXCEEDED")
    with _owner_file_lock(context), _write_directory(context, payload, parts) as (root, prefix, _):
        parent = open_directory_beneath(root.anchor, (*prefix, *parts[:-1]), require_dir_fd=True)
        try:
            current, revision = _entry_state(parent, parts[-1])
            _file_cas(payload, current)
            try:
                write_bytes_atomic_beneath(root.anchor, (*prefix, *parts), raw,
                    parent_fd=parent, expected_state=(current, revision))
            except NoFollowPathError:
                raise HostAPIError("PATH_OUTSIDE_WORKSPACE", 403) from None
            except OSError:
                raise HostAPIError("OUTCOME_UNKNOWN", 503, "unknown") from None
        finally:
            os.close(parent)
    return {"path": "/".join(parts), "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw), "created": current == "absent"}


# LLM: 只删除匹配整叶CAS的文件或空目录，父链变更拒绝；删除后刷盘错误是未知结果。
# 函数用途: 删除当前版本的单个工作区条目。
def delete_workspace_file(context, payload):
    """删除只接受整文件 CAS 或空目录标识，不提供递归删除。"""
    parts = _write_parts(payload.get("path"))
    expected = payload.get("expected_sha256")
    if not isinstance(expected, str) or (expected not in {"dir", "absent"} and re.fullmatch(r"[0-9a-f]{64}", expected) is None):
        raise HostAPIError("INVALID_SCHEMA")
    with _owner_file_lock(context), _write_directory(context, payload, parts) as (root, prefix, _):
        try:
            parent = open_directory_beneath(root.anchor, (*prefix, *parts[:-1]), require_dir_fd=True)
        except FileNotFoundError:
            raise HostAPIError("RESOURCE_NOT_FOUND", 404) from None
        try:
            current, revision = _entry_state(parent, parts[-1])
            if current == "absent":
                raise HostAPIError("RESOURCE_NOT_FOUND", 404)
            if current != expected:
                raise _FileConflict(current_sha256=current)
            _verify_write_parent(root.anchor, (*prefix, *parts), parent)
            observed = _entry_state(parent, parts[-1])
            if observed != (current, revision):
                raise _FileConflict(current_sha256=observed[0])
            try:
                if current == "dir":
                    os.rmdir(parts[-1], dir_fd=parent)
                else:
                    os.unlink(parts[-1], dir_fd=parent)
            except OSError:
                raise _FileConflict(current_sha256=current) from None
            try:
                os.fsync(parent)
                _verify_write_parent(root.anchor, (*prefix, *parts), parent)
            except (OSError, HostAPIError):
                raise HostAPIError("OUTCOME_UNKNOWN", 503, "unknown") from None
            return {"deleted": True}
        finally:
            os.close(parent)

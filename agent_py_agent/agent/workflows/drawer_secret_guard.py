"""在注入凭据前固定的抽屉内检查本次写入，命中后才建立宿主隔离区。"""
from __future__ import annotations

import os
import stat
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

from ..common.nofollow_fs import (
    NoFollowPathError,
    _openat_directory,
    _openat_file,
    open_directory_beneath,
)
from ..path_access_policy import HOST_SECRET_DIR_NAME, agent_home_root_for_owner
from ..tooling.host_output_redaction import _material_raw_values, credential_echo_variants
from ..user_space.task_credential_schema import credential_field_is_secret

_SCAN_INCOMPLETE = 'SCRIPT_DRAWER_SCAN_INCOMPLETE'


def quarantine_dir(owner: Path) -> Path:
    # 正式 owner 共用已被宿主隐藏的 secrets，独立 runner 也只使用宿主传入的根。
    return (agent_home_root_for_owner(owner) or owner) / HOST_SECRET_DIR_NAME / 'drawer_quarantine'


def _version(info):
    return info.st_dev, info.st_ino, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _identity(info):
    # 目录增删子项、旧文件原地改写都能刷新 ctime，不能据此认定名字变了。
    return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode), getattr(info, 'st_gen', 0)


def _names(paths):
    text = '、'.join(paths)
    return text if len(text) <= 384 else f'{text[:384]}…（共 {len(paths)} 个文件）'


class DrawerSecretGuard:
    """只匹配实际交给本次子进程的字段，不扩大到整个会话的脱敏快照。"""

    def __init__(self, owner: Path, script_id: str, *, max_bytes=8 * 1024 * 1024, max_entries=4096):
        self.owner = owner
        self.script_id = script_id
        self.max_bytes = self.remaining = max_bytes
        self.max_entries = self.entries = max_entries
        self.descriptors = ExitStack()
        self.drawer_fd = self.quarantine_fd = None
        self.isolated, self.failed = [], []
        self.warning = ''
        self.original = {}
        self.listed = set()
        self.baseline_complete = False

    def start(self):
        self.drawer_fd = open_directory_beneath(self.owner, ('script_data', self.script_id), require_dir_fd=True)
        self.descriptors.callback(os.close, self.drawer_fd)
        # 只记本轮开始前的目录项身份，不读正文，也不占用退出时的检查额度。
        self.descriptors.callback(self.original.clear)
        try:
            self.baseline_complete = self._scan(self.drawer_fd, (), None)
        except OSError as exc:
            self._warn('.', f'启动前目录核验失败，errno={exc.errno}')
        self.entries = self.max_entries
        self.launch_ns = time.time_ns()

    def finish(self, capture, error, stdout, stderr):
        try:
            with self.descriptors:
                if self.drawer_fd is None or not capture.get('started'):
                    return error, stdout, stderr
                values = (
                    value for _, material in capture.get('cred_lease_materials', ())
                    for value in _material_raw_values(material, include_field=credential_field_is_secret)
                )
                # 密码控件允许非空的纯空白值，抽屉也必须检查其原文和编码。
                variants = credential_echo_variants(values, include_whitespace=True)
                patterns = tuple(value.encode() for value in (*variants, *capture.get('datasource_variants', ())))
                if patterns:
                    self._scan(self.drawer_fd, (), patterns)
        except OSError as exc:
            self._warn('.', f'目录检查或关闭失败，errno={exc.errno}')
        if not (self.isolated or self.failed):
            if self.warning:
                stderr = '\n'.join(filter(None, (stderr, self.warning)))
                # 静默监控只看结构化结果。保留超时、非零退出和清理失败各自的首因。
                if not error and capture.get('exit_code') == 0 and not capture.get('cleanup_error'):
                    error = _SCAN_INCOMPLETE
            return error, stdout, stderr
        # 不再投影命中时的子进程输出，也不让它进入产物发布与投递。取消仍由调用方原样上抛。
        lines = [error or capture.get('error_code'), self.warning]
        if self.isolated:
            lines.append(f'脚本把账号密码写进了抽屉文件 {_names(self.isolated)}，已隔离；请改脚本只存水位线等状态')
        if self.failed:
            lines.append(f'抽屉文件 {_names(self.failed)} 含账号密码，隔离未确认；请先停用该脚本，检查隔离区权限和文件状态')
        code = 'SCRIPT_DRAWER_QUARANTINE_FAILED' if self.failed else 'SCRIPT_DRAWER_CREDENTIAL_QUARANTINED'
        return code, '', '\n'.join(filter(None, lines))

    def _warn(self, label, reason):
        if not self.warning:
            self.warning = (f'{_SCAN_INCOMPLETE}：脚本已运行，抽屉文件 {label} 未查完（{reason}），'
                            '不能确认没有账号密码。请先检查未扫描内容，抽屉只存水位线等状态。')

    def _name_changed(self, scope, name, info) -> bool | None:
        key = scope, name
        if key in self.original:
            before = self.original[key]
            return None if before is None else before != _identity(info)
        # 启动前没有查完的目录里，缺少记录不能证明是新名字。
        return True if self.baseline_complete or scope in self.listed else None

    def _scan(self, parent, parts, patterns) -> bool:
        recording = patterns is None
        complete = True
        scope = _identity(os.fstat(parent))
        with os.scandir(parent) as children:
            for entry in children:
                if not self.entries:
                    self._warn('/'.join(parts) or '.', f'已达 {self.max_entries} 个目录项上限，后续条目未扫描')
                    return False
                self.entries -= 1
                matched = False
                if not recording:
                    raw = os.fsencode(entry.name)
                    matched = any(value in raw for value in patterns)
                # 旧项仍可能有待检查的子项或正文，诊断中连同命中的祖先名一起隐藏。
                display = '[已隐藏]' if recording or matched else ''.join(
                    c if c.isprintable() else '?' for c in entry.name)
                path = (*parts, display)
                label = '/'.join(path)
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError as exc:
                    complete = False
                    if matched:
                        self.failed.append(f'{label}（errno={exc.errno}）')
                    else:
                        if recording:
                            self.original[scope, entry.name] = None
                        self._warn(label, f'无法核验目录项，errno={exc.errno}')
                    continue
                if recording:
                    self.original[scope, entry.name] = _identity(info)
                elif matched:
                    changed = self._name_changed(scope, entry.name, info)
                    if changed:
                        self._contain(parent, entry.name, label, info, matched_name=True)
                        continue
                    if changed is None:
                        self.failed.append(f'{label}（启动前目录项身份未确认）')
                try:
                    # 改写旧文件不会更新父目录时间，因此不能按目录时间剪枝。
                    if stat.S_ISDIR(info.st_mode):
                        if len(path) > 32:
                            complete = False
                            self._warn(label, '目录超过 32 层')
                            continue
                        child = _openat_directory(parent, entry.name)
                        try:
                            if not self._scan(child, path, patterns):
                                complete = False
                        finally:
                            os.close(child)
                    elif recording or max(info.st_mtime_ns, info.st_ctime_ns) < self.launch_ns:
                        continue
                    elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                        self._inspect(parent, entry.name, info, label, patterns, matched_name=matched)
                    else:
                        self._warn(label, '链接或非普通文件，未读取')
                except OSError as exc:
                    complete = False
                    self._warn(label, f'无法核验文件，{type(exc).__name__} errno={exc.errno}')
        if recording:
            self.listed.add(scope)
        return complete

    def _inspect(self, parent, name, info, label, patterns, *, matched_name):
        fd = _openat_file(parent, name, os.O_RDONLY, 0o600, observed=info)
        try:
            data = os.read(fd, min(info.st_size, self.remaining))
            self.remaining -= len(data)
            if not any(value in data for value in patterns):
                if len(data) < info.st_size:
                    self._warn(label, f'本次上限 {self.max_bytes} 字节，此文件剩余 {info.st_size - len(data)} 字节未读')
                elif _version(os.fstat(fd)) != _version(info):
                    self._warn(label, '检查期间文件发生变化')
                return
            self._contain(parent, name, label, info, matched_name=matched_name, fd=fd)
        finally:
            os.close(fd)

    def _contain(self, parent, name, label, info, *, matched_name, fd=None):
        try:
            self._isolate(parent, name, info, fd)
            if matched_name:
                # 目标 inode 正确也不能排除并发写者重建了含凭据的原名。
                try:
                    os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    self.failed.append(f'{label}（隔离后原名仍可见）')
                    return
        except NoFollowPathError:
            self.failed.append(f'{label}（路径身份或权限不符）')
        except OSError as exc:
            self.failed.append(f'{label}（errno={exc.errno}）')
        else:
            self.isolated.append(label)

    def _isolate(self, parent, name, info, fd):
        if self.quarantine_fd is None:
            destination = quarantine_dir(self.owner)
            day = time.strftime('%Y-%m-%d', time.gmtime())
            target = open_directory_beneath(destination.parent.parent, (HOST_SECRET_DIR_NAME, destination.name, day),
                                            create=True, require_dir_fd=True)
            try:
                directory = os.fstat(target)
                if directory.st_uid != os.geteuid() or stat.S_IMODE(directory.st_mode) != 0o700:
                    raise NoFollowPathError('隔离区不是宿主私有目录')
            except BaseException:
                os.close(target)
                raise
            self.descriptors.callback(os.close, target)
            self.quarantine_fd = target
        key = uuid.uuid4().hex
        if _version(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _version(info):
            raise NoFollowPathError('抽屉文件在隔离前已变化')
        os.rename(name, key, src_dir_fd=parent, dst_dir_fd=self.quarantine_fd)
        moved = os.stat(key, dir_fd=self.quarantine_fd, follow_symlinks=False)
        if not os.path.samestat(info, moved) or stat.S_IFMT(info.st_mode) != stat.S_IFMT(moved.st_mode):
            raise NoFollowPathError('隔离文件身份已变化')
        directory = stat.S_ISDIR(moved.st_mode)
        if not directory and not stat.S_ISREG(moved.st_mode):
            return  # 只隔离名字，绝不打开特殊文件或修改链接目标。
        if not directory and moved.st_nlink != 1:
            raise NoFollowPathError('隔离文件仍有其它链接')
        with ExitStack() as opened:
            if fd is None:
                fd = (_openat_directory(self.quarantine_fd, key) if directory else
                      _openat_file(self.quarantine_fd, key, os.O_RDONLY, 0o600, observed=moved))
                opened.callback(os.close, fd)
            if not os.path.samestat(info, os.fstat(fd)):
                raise NoFollowPathError('隔离项在设定权限前已变化')
            os.fchmod(fd, 0o700 if directory else 0o600)

"""只复用已核验为空的普通canonical消息页；权限、活动及易失事件从不进入缓存。"""
from __future__ import annotations

import math
import os
import stat
import threading
import time
from collections import OrderedDict

from ..common.nofollow_fs import open_directory_beneath
from ..conversation.message_stream import read_background_response_page
from ..conversation.store import ConversationStore
from ..conversation.store_messages import MessageStore

# 进程内只保存空页和源版本，不保存通知正文；独立事件中心容量，默认ring=0同样生效。
_EMPTY_PAGE_CAPACITY_COUNT = 512
_EMPTY_PAGES = OrderedDict()
_EMPTY_PAGES_LOCK = threading.Lock()


def _plain_message_source_stamp(store, thread_id):
    """限定已知原生读口；plain布局只依赖一个JSONL，冷热manifest出现即退出缓存。"""
    if type(store) is not ConversationStore or type(store.messages) is not MessageStore or store.messages.storage is not store.storage:
        return None
    path = store.storage.message_path(thread_id)
    descriptor = open_directory_beneath(store.storage.root, path.parent.relative_to(store.storage.root).parts, require_dir_fd=True)
    try:
        try:
            os.stat(path.with_suffix('.manifest.json').name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            return None  # 分段/准备中/损坏清单都由原完整读口核验，不拿hot文件stamp替整个布局。
        parent = os.fstat(descriptor)
        try:
            info = os.stat(path.name, dir_fd=descriptor, follow_symlinks=False)
        except FileNotFoundError:
            source = None
        else:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            if not os.access(path, os.R_OK):
                return None
            source = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)
        # 目录身份防重建/换代；源append改变size，规范rewrite/删除重建改变inode，原位变化改变mtime/ctime。
        return (parent.st_dev, parent.st_ino, parent.st_mode, source)
    finally:
        os.close(descriptor)


def read_idle_message_page(agent, store, thread_id, *, scope, after, display):
    """每次经原scope解析后才调用；只减省空消息页源读取，不复用整份通知响应。"""
    def read():
        return read_background_response_page(store, thread_id, after=after,
            include_foreground=display.foreground_messages, include_display_checkpoints=display.display_checkpoints)

    window = getattr(getattr(agent, 'config', None), 'gateway_idle_notice_reuse_seconds', 0)
    if type(window) not in (int, float) or not math.isfinite(window) or window <= 0:
        return read()
    try:
        before = _plain_message_source_stamp(store, thread_id)
    except (OSError, ValueError, TypeError, AttributeError):
        return read()
    if before is None:
        return read()
    key = (str(store.storage.root), thread_id, scope.user_id, scope.channel, scope.conversation_id,
           scope.all_user_access, after, display.foreground_messages, display.display_checkpoints)
    now = time.monotonic()
    with _EMPTY_PAGES_LOCK:
        cached = _EMPTY_PAGES.pop(key, None)
        if cached is not None and cached[0] == before and now - cached[1] < window:
            _EMPTY_PAGES[key] = cached
            return [], cached[2], True
    result = read()
    notices, cursor, ok = result
    if notices or not ok:
        return result
    try:
        after_stamp = _plain_message_source_stamp(store, thread_id)
    except (OSError, ValueError, TypeError, AttributeError):
        return result
    if before == after_stamp:
        with _EMPTY_PAGES_LOCK:
            _EMPTY_PAGES[key] = (before, now, cursor)
            while len(_EMPTY_PAGES) > _EMPTY_PAGE_CAPACITY_COUNT:
                _EMPTY_PAGES.popitem(last=False)
    return result


def notice_cursor_reset(store, thread_id, cursor_thread_id, after):
    """只根据当前已鉴权绑定和已核实的消息源尺寸重置游标。"""
    if cursor_thread_id is None:
        return ""
    if cursor_thread_id != thread_id:
        return "thread_changed" if cursor_thread_id else "thread_unanchored"
    if not after:
        return ""
    try:
        stamp = _plain_message_source_stamp(store, thread_id)
    except (OSError, ValueError, TypeError, AttributeError):
        return ""
    if stamp is not None:
        source = stamp[-1]
        if source is None or source[2] < after:
            return "message_cursor_truncated"
    return ""


class _NoticeWatch:
    """保存仅供唤醒的作用域水位。任何变化仍重新走正式通知读口。"""

    def __init__(self, store, thread_id, owner_agent):
        import weakref

        self._store = store
        self._thread_id = thread_id
        try:
            self._owner_agent = weakref.ref(owner_agent) if owner_agent is not None else None
        except TypeError:
            self._owner_agent = None
        self.source_key = (str(store.storage.root), id(owner_agent) if self._owner_agent else None)
        self._before = self.read_stamp()

    def read_stamp(self):
        from ..conversation.background_transcript import peek_background_transcript_stamp

        try:
            source = _plain_message_source_stamp(self._store, self._thread_id)
            if source is not None:
                # 空线程的等待只看自己的文件。另一线程新建共用父目录不构成本线程变化。
                source = source[-1] or ()
        except FileNotFoundError:
            source = ()
        except (OSError, ValueError, TypeError, AttributeError):
            source = None
        agent = self._owner_agent() if self._owner_agent is not None else None
        transcript = peek_background_transcript_stamp(agent, self._thread_id) if agent is not None else ()
        return source, transcript

    def anchor_transcript(self, stamp):
        """从首个正式读口接收同一次锁内水位，不用竞争期间的未知值作为变化基线。"""
        if self._before[1] is None:
            self._before = (self._before[0], stamp)

    def changed(self, stamp):
        previous_source, previous_transcript = self._before
        source, transcript = stamp
        return ((source is not None and source != previous_source)
            or (transcript is not None and transcript != previous_transcript))


def capture_notice_watch(store, thread_id, owner_agent):
    return _NoticeWatch(store, thread_id, owner_agent)

"""只复用已核验为空的普通canonical消息页；权限、活动及易失事件从不进入缓存。"""
from __future__ import annotations

import math
import os
import stat
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar

from ..common.nofollow_fs import open_directory_beneath
from ..conversation.message_stream import read_background_response_page
from ..conversation.store import ConversationStore
from ..conversation.store_messages import MessageStore

# 进程内只保存空页和源版本，不保存通知正文；独立事件中心容量，默认ring=0同样生效。
_EMPTY_PAGE_CAPACITY_COUNT = 512
_EMPTY_PAGES = OrderedDict()
_EMPTY_PAGES_LOCK = threading.Lock()
# S4-5n：一次 notices 读取内“读前”消息源观测的备忘；只在 notice_pre_read_stamps 期间绑定，停泊探针从不使用。
_PRE_READ_STAMPS: ContextVar[dict | None] = ContextVar("notice_pre_read_source_stamps", default=None)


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


# LLM: T5A-25：只给停泊唤醒用，不进空页缓存、不做游标重置。分段布局（有 manifest）取 manifest 与 hot 文件身份对：
#   追加改 hot 文件，换段改 manifest。不是原生读口、没有 manifest、叶子不安全或读不到时返回 None（未知，正式读口兜底）。
# 函数用途: 返回分段消息布局的唤醒观测。
def _segmented_message_stamp(store, thread_id):
    if type(store) is not ConversationStore or type(store.messages) is not MessageStore or store.messages.storage is not store.storage:
        return None
    from ..conversation.store_messages import _transcript_revision

    try:
        revision = _transcript_revision(store.storage.message_path(thread_id))
    except Exception:
        return None
    return revision if revision[0] is not None else None


# LLM: S5-4c：停泊探针的快路径，只在能证明普通布局的单文件观测未变时返回基线（就是此刻的观测），不做 nofollow
#   目录遍历。按绝对路径 lstat hot 文件：与基线逐项相同（同一 (dev, ino)，size/mtime/ctime/mode 未变）即同一文件未被
#   追加、改写或换段，空基线（没有消息文件）要它仍不存在；两种情况都还要 manifest 仍不存在（换段的准备阶段先写
#   manifest 再换 hot 文件）。其余情况（有差异、出现 manifest、不是原生读口、观测出错）一律返回 None，交完整观测判定，
#   唤醒结论与原来相同。硬链接、属主/权限/ACL 变化都会改 ctime；父目录不可搜索时 lstat 报错。
# 函数用途: 能证明消息源未变时用两次 lstat 给出停泊探针的源观测（即基线），否则返回 None。
def _unchanged_plain_source(store, thread_id, baseline):
    if type(store) is not ConversationStore or type(store.messages) is not MessageStore or store.messages.storage is not store.storage:
        return None
    path = store.storage.message_path(thread_id)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    except (OSError, ValueError):
        return None
    if info is None:
        if baseline != ():
            return None
    elif (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode) != baseline:
        return None
    try:
        os.lstat(path.with_suffix('.manifest.json'))
    except FileNotFoundError:
        return baseline
    except (OSError, ValueError):
        return None
    return None


# LLM: 同一次读取里游标重置判定与等待水位都是“读前”观测，背靠背各做一次 nofollow 目录遍历；这里只让它们共用第一次
#   的结果。备忘随上下文结束丢弃，不跨请求、不跨线程；读后复核（空页缓存的 after）与停泊探针始终重新观测。
#   异常不进备忘，下一调用方照原样重新观测。3.14t 上本段内启动的线程（及本段内复制的 Context）会继承这份绑定：备忘
#   记下创建线程，别的线程一律按未绑定处理；退出时连同 owner 键一起清空，此后任何线程（含创建线程里运行的继承
#   Context）都按未绑定处理，既拿不到旧观测，也不会钉住 store。
# 函数用途: 为一次 notices 读取绑定读前消息源观测备忘，退出时清空并还原。
@contextmanager
def notice_pre_read_stamps():
    memo = {"owner": threading.get_ident()}
    token = _PRE_READ_STAMPS.set(memo)
    try:
        yield
    finally:
        memo.clear()
        _PRE_READ_STAMPS.reset(token)


# LLM: 备忘键含 store 对象本身（命中时再核 is 同一对象），值是 _plain_message_source_stamp 的原返回；未绑定、已清空
#   （没有 owner 键）或不是创建线程（继承来的 Context）时直接观测。保留键 "owner" 是字符串，真实键是元组，不会冲突。
# 函数用途: 返回本次读取的读前消息源观测，同一读取内只做一次。
def _pre_read_source_stamp(store, thread_id):
    memo = _PRE_READ_STAMPS.get()
    if memo is None or memo.get("owner") != threading.get_ident():
        return _plain_message_source_stamp(store, thread_id)
    key = (id(store), thread_id)
    cached = memo.get(key)
    if cached is not None and cached[0] is store:
        return cached[1]
    value = _plain_message_source_stamp(store, thread_id)
    memo[key] = (store, value)
    return value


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


# LLM: S4-5n：消息源观测取本次读取的读前备忘（与等待水位共用一次 nofollow 遍历）；判定规则不变。
# 函数用途: 按当前已鉴权绑定和已核实的消息源尺寸给出游标重置原因（无需重置为空串）。
def notice_cursor_reset(store, thread_id, cursor_thread_id, after):
    """只根据当前已鉴权绑定和已核实的消息源尺寸重置游标。"""
    if cursor_thread_id is None:
        return ""
    if cursor_thread_id != thread_id:
        return "thread_changed" if cursor_thread_id else "thread_unanchored"
    if not after:
        return ""
    try:
        stamp = _pre_read_source_stamp(store, thread_id)
    except (OSError, ValueError, TypeError, AttributeError):
        return ""
    if stamp is not None:
        source = stamp[-1]
        if source is None or source[2] < after:
            return "message_cursor_truncated"
    return ""


class _NoticeWatch:
    """保存仅供唤醒的作用域水位。任何变化仍重新走正式通知读口。"""

    # LLM: S4-5n：初始水位取本次读取的读前观测（不晚于原构造时刻），之后的探针一律重新观测。
    # 函数用途: 绑定线程与 owner 弱引用，并记录唤醒判断的初始水位。
    def __init__(self, store, thread_id, owner_agent):
        import weakref

        self._store = store
        self._thread_id = thread_id
        try:
            self._owner_agent = weakref.ref(owner_agent) if owner_agent is not None else None
        except TypeError:
            self._owner_agent = None
        self.source_key = (str(store.storage.root), id(owner_agent) if self._owner_agent else None)
        self._before = self.read_stamp(pre_read=True)

    # LLM: pre_read 只由构造时的水位使用（与同一读取的游标重置共用读前观测，水位只会更早、不会漏变化）；
    #   停泊探针按默认值每次重新观测：S5-4c 先走 lstat 快路径，它给不出结论时才做完整观测。
    # 函数用途: 读取本线程消息源与后台过程流的唤醒水位。
    def read_stamp(self, *, pre_read=False):
        from ..conversation.background_transcript import peek_background_transcript_stamp

        try:
            source = None if pre_read else _unchanged_plain_source(self._store, self._thread_id, self._before[0])
            if source is None:
                source = (_pre_read_source_stamp if pre_read else _plain_message_source_stamp)(self._store, self._thread_id)
                if source is not None:
                    # 空线程的等待只看自己的文件。另一线程新建共用父目录不构成本线程变化。
                    source = source[-1] or ()
                else:
                    # T5A-25：分段布局没有单文件观测；不再按“未变”处理，否则只有追加消息时要等到长轮询截止。
                    source = _segmented_message_stamp(self._store, self._thread_id)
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

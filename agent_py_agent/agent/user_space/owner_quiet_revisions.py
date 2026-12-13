"""只为可完整观察的安静目录签发可丢票据。所有方法由发现器已有页锁串行。"""
from __future__ import annotations

import os
import select
import stat
import sys
from collections import OrderedDict

from ..common.nofollow_fs import open_directory_beneath


class QuietOwnerRevisions:
    """先订阅目录及可原地改写的文件，再读事实；未覆盖的身份保留原来的复核周期。

    只做零等待 vnode 读取，不启动线程，不观察 SQLite（关闭旁观 FD 会破坏进程锁）。
    容量不足、非本地卷、复杂布局和未知内容绝不能用父目录未变来证明安静。
    """

    max_owners = 1024
    max_descriptors = 2048
    batch = 128

    @classmethod
    def create(cls, owners):
        if sys.platform != "darwin" or not hasattr(select, "kqueue"):
            return None
        try:
            import resource

            limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
            return cls(owners, min(cls.max_descriptors, limit // 8))
        except (OSError, ValueError, AttributeError):
            return None

    def __init__(self, owners, capacity, *, queue=None):
        self.owners = owners
        self.capacity = capacity
        self.handles = {}
        self.watched = OrderedDict()
        self.retry = OrderedDict()
        self.storage = OrderedDict()
        self.dirty = OrderedDict()
        self.topology = self.database = None
        self.audit_at = 0.0
        self.queue = select.kqueue() if queue is None else queue

    def close(self):
        try:
            self.queue.close()
        finally:
            while self.handles:
                fd, _key = self.handles.popitem()
                try:
                    os.close(fd)
                except OSError:
                    pass  # 单个已失效的描述符不妨碍其他票据全部归还。
        self.watched.clear()
        self.retry.clear()
        self.storage.clear()
        self.dirty.clear()

    def _release(self, key):
        for fd in self.watched.pop(key, ()):
            self.handles.pop(fd)
            os.close(fd)  # 关闭即撤销 vnode 注册及未取事件。

    def discard(self, key):
        self._release(key)
        self.retry.pop(key, None)
        self.storage.pop(key, None)
        self.dirty.pop(key, None)

    def _subscribe(self, fd, key):
        self.watched[key].append(fd)
        self.handles[fd] = key
        flags = (select.KQ_NOTE_DELETE | select.KQ_NOTE_RENAME | select.KQ_NOTE_REVOKE
                 | select.KQ_NOTE_ATTRIB | select.KQ_NOTE_WRITE | select.KQ_NOTE_EXTEND | select.KQ_NOTE_LINK)
        change = select.kevent(fd, filter=select.KQ_FILTER_VNODE,
                               flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags=flags)
        self.queue.control([change], 0, 0)
        return os.fstat(fd)

    def begin(self, key, home, *, local_volume):
        self.discard(key)
        if len(self.watched) + len(self.retry) >= self.max_owners or len(self.storage) >= self.max_owners:
            raise OverflowError("owner revision capacity")
        self.watched[key] = []
        try:
            parts = home.relative_to(self.owners).parts
            if len(self.handles) + 4 > self.capacity:
                return False
            # 这里只证明没有运行库、影子切换、账本或其他嵌套事实；不遍历未知子树。
            directory = open_directory_beneath(self.owners, parts, require_dir_fd=True)
            root = self._subscribe(directory, key)
            if not local_volume(directory):
                return False
            for name in ("data", "scheduler", "store.json"):
                with os.scandir(directory) as entries:
                    entry = next(entries, None)
                    if entry is None:
                        break
                    if entry.name != name or next(entries, None) is not None:
                        return False
                status = os.stat(name, dir_fd=directory, follow_symlinks=False)
                if name == "store.json":
                    if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                        return False
                    flags = os.O_EVTONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                else:
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
                directory = os.open(name, flags, dir_fd=directory)
                actual = self._subscribe(directory, key)
                if actual.st_dev != root.st_dev or not os.path.samestat(status, actual):
                    return False
            return os.path.samestat(root, home.lstat())
        except (OSError, ValueError, AttributeError):
            return False

    def finish(self, key, quiet, retry_at):
        if not quiet:
            self._release(key)
            self.retry[key] = retry_at
            self.storage[key] = None

    def poll(self):
        events = self.queue.control(None, self.batch, 0)
        if len(events) == self.batch:
            raise OSError("owner revision batch full")
        for event in events:
            if event.flags & select.KQ_EV_ERROR or event.ident not in self.handles:
                raise OSError("owner revision stream unavailable")
            key = self.handles[event.ident]
            self.dirty[key] = None
            self.storage[key] = None

    def pending(self, now):
        return bool(self.dirty or (self.retry and next(iter(self.retry.values())) <= now))

    def take(self, now, limit):
        # 未证明的条目以相同的原退避时间入队；探测完成才重新排在队尾。
        while self.retry and len(self.dirty) < limit:
            key, at = next(iter(self.retry.items()))
            if at > now:
                break
            self.retry.pop(key)
            self.dirty[key] = None
        if not self.dirty and self.watched and now >= self.audit_at:
            self.audit_at = now + 60  # 200 个安静 owner 至少 200 分钟；不刷新整批。
            self.dirty[next(iter(self.watched))] = None
        return [self.dirty.popitem(last=False)[0] for _ in range(min(len(self.dirty), limit))]

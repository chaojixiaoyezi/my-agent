"""只为可完整观察的安静目录签发可丢票据。所有方法由发现器已有页锁串行。"""
from __future__ import annotations

import os
import select
import stat
import sys
from collections import OrderedDict

from ..common.keyed_heap import KeyedHeap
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
        # 只收已有 vnode 票据的定时 owner。原到期索引唤醒执行，堆另保留磁盘发现的复查点。
        self.deadlines = KeyedHeap()
        self.source_epoch = None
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
        self.deadlines = KeyedHeap()

    def _release(self, key):
        for fd in self.watched.pop(key, ()):
            self.handles.pop(fd)
            os.close(fd)  # 关闭即撤销 vnode 注册及未取事件。

    def discard(self, key):
        self._release(key)
        self.deadlines.discard(key)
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

    def _observe_layout(self, key, directory, name, metadata, children):
        # 目录本身已订阅。只略过不承载唤醒事实的已知旁件，不能略过运行库、影子库、未知目录或链接。
        # 有旁件时只签发唤醒观察，不签发“无存储”票据；升级器继续沿原路径检查。
        present = False
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name == name:
                    present = True
                    continue
                self.storage[key] = None
                if entry.name in children:
                    if len(self.handles) >= self.capacity:
                        raise ValueError("owner revision capacity")
                    status = entry.stat(follow_symlinks=False)
                    if not stat.S_ISDIR(status.st_mode) or status.st_dev != os.fstat(directory).st_dev:
                        raise ValueError("unverified side directory")
                    fd = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
                    if not os.path.samestat(self._subscribe(fd, key), status):
                        raise ValueError("side directory changed")
                    self._observe_layout(key, fd, None, *children[entry.name])
                    continue
                if entry.name not in metadata:
                    raise ValueError("unknown owner entry")
                status = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
                    raise ValueError("unverified metadata")
        return present

    def begin(self, key, home, *, local_volume):
        self.discard(key)
        if len(self.watched) + len(self.retry) >= self.max_owners or len(self.storage) >= self.max_owners:
            raise OverflowError("owner revision capacity")
        self.watched[key] = []
        try:
            parts = home.relative_to(self.owners).parts
            if len(self.handles) + 4 > self.capacity:
                return False
            # 只认完全可观察的无运行库布局。任何未知项都保留原复查，不遍历未知子树。
            directory = open_directory_beneath(self.owners, parts, require_dir_fd=True)
            root = self._subscribe(directory, key)
            if not local_volume(directory):
                return False
            # 维护首轮会留下固定旁件。memory 必须为空；各级目录照常订阅，出现任何新项就撤票复查。
            layout = (
                ("data", {".asset-batch.lock", ".owner-quota.lock", ".owner-quota-ledger.json",
                          "audit_log.jsonl", "audit_log.jsonl.lock"}, {
                    "memory": ((), {}),
                    "trash": ((".memory-retention-v2.lock",), {}),
                }),
                ("scheduler", {"maintenance.json", "maintenance.json.lock"}, {
                    "storage-migration": ({"manifest.json", "manifest.json.lock", "checkpoint.json", "runner.lock"}, {}),
                    "retired_business": ((), {"v1": (("receipt.json",), {})}),
                }),
                ("store.json", {"store.json.lock", "store.preimage.json", "history.index.v2.sqlite3"}, {}),
            )
            for name, metadata, children in layout:
                if not self._observe_layout(key, directory, name, metadata, children):
                    if key in self.storage:
                        return False
                    break
                if len(self.handles) >= self.capacity:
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

    def remember_due(self, key, epoch, due):
        if self.deadlines and self.source_epoch != epoch:
            return False
        self.source_epoch = epoch
        self.deadlines.put(key, due)
        self.storage[key] = None  # 调度账本不是无存储票据。
        return True

    def pending(self, now, wall):
        return bool(self.dirty or (self.retry and next(iter(self.retry.values())) <= now)
                    or (self.deadlines and self.deadlines.first()[0] <= wall))

    def take(self, now, limit, wall):
        while self.deadlines and len(self.dirty) < limit:
            at, key = self.deadlines.first()
            if at > wall:
                break
            self.deadlines.discard(key)
            self.dirty[key] = None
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

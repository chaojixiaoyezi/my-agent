"""规划线程私有的就绪索引；登记量与现存 scheduler 一一对应，不保留过期堆节点。"""
from __future__ import annotations

from collections import OrderedDict, UserDict
from pathlib import Path

from ..agent.user_space.owner_resolver import owner_identity_from_config


class OwnerSchedulers(UserDict):
    """已有构建、换代及退休路径仍只改原表；每键最多留一份待同步变更。"""

    def __init__(self, initial=None):
        self.changed = OrderedDict()
        super().__init__(initial)

    def __setitem__(self, key, value):
        if self.data.get(key) is not value:
            self.changed[key] = None
        self.data[key] = value

    def __delitem__(self, key):
        del self.data[key]
        self.changed[key] = None


class _Deadlines:
    """可按键删除的最小堆，序号打平同刻，避免不同类型的 owner 键参与比较。"""

    def __init__(self):
        self.rows = []
        self.positions = {}
        self.sequence = 0

    def _place(self, i, row):
        self.rows[i] = row
        self.positions[row[2]] = i

    def _up(self, i, row):
        while i and row < self.rows[(i - 1) // 2]:
            parent = (i - 1) // 2
            self._place(i, self.rows[parent])
            i = parent
        self._place(i, row)

    def discard(self, key):
        i = self.positions.pop(key, None)
        if i is None:
            return
        row = self.rows.pop()
        size = len(self.rows)
        if i == size:
            return
        if i and row < self.rows[(i - 1) // 2]:
            self._up(i, row)
            return
        while (child := 2 * i + 1) < size:
            if child + 1 < size and self.rows[child + 1] < self.rows[child]:
                child += 1
            if self.rows[child] > row:
                break
            self._place(i, self.rows[child])
            i = child
        self._place(i, row)

    def set(self, key, deadline):
        self.discard(key)
        self.sequence += 1
        row = (deadline, self.sequence, key)
        self.rows.append(row)
        self._up(len(self.rows) - 1, row)

    def due(self, now):
        return bool(self.rows and self.rows[0][0] <= now)


class _ReadyOrder(OrderedDict):
    """保留宿主显式调整轮转起点的接口；自动规划只按键增删和弹出队首。"""

    def index(self, key):
        return tuple(self).index(key)

    def rotate(self, steps):
        if self:
            for _ in range(-steps % len(self)):
                self.move_to_end(next(iter(self)))


class OwnerReadiness:
    """到期和新活动排入公平队列；仅剩余预算可以做两秒一次的盘探测。"""

    def __init__(self):
        self.order = _ReadyOrder()
        self.following = OrderedDict()
        self.wave = 0
        self.batch_until = None
        self.deadlines = _Deadlines()
        self.probes = OrderedDict()
        self.epoch = 0
        self.links = {}
        self.targets = {}
        self.base = None

    def attach(self, key, scheduler):
        agent = getattr(getattr(scheduler, "runtime", None), "agent", None)
        config = getattr(agent, "config", None)
        root = getattr(getattr(getattr(scheduler, "store", None), "storage", None), "root", None)
        tags = []
        if agent is not None:
            tags.append(id(agent))
        if config is not None:
            try:
                owner = owner_identity_from_config(config)
            except (TypeError, ValueError):
                pass  # 不可用身份仍走原规划错误处理，不给它套用其他身份的活动。
            else:
                tags.append((owner.provider, owner.owner_kind, owner.owner_id))
        if root is not None:
            try:
                tags.append(str(Path(root).absolute()))
            except (OSError, TypeError, ValueError):
                pass  # 不能为单个不可用目录中断整个队列，原规划路径仍会核验来源。
        self.links[key] = tags
        for tag in tags:
            self.targets.setdefault(tag, {})[key] = None

    def remove(self, key):
        self.order.pop(key, None)
        self.following.pop(key, None)
        self.probes.pop(key, None)
        self.deadlines.discard(key)
        for tag in self.links.pop(key, ()):
            group = self.targets[tag]
            del group[key]
            if not group:
                del self.targets[tag]

    def activate(self, key):
        self.probes.pop(key, None)
        self.deadlines.discard(key)
        if key in self.order:
            return
        if self.batch_until is not None or self.following:
            # 重复通知不能把上一波留队者改成新到者。
            self.following.setdefault(key, self.wave)
        else:
            self.order[key] = None

    def schedule(self, key, check, probe, now):
        if check <= now:
            self.activate(key)
            return
        self.order.pop(key, None)
        self.following.pop(key, None)
        self.deadlines.set(key, check)
        self.probes[key] = (self.epoch, probe)
        self.probes.move_to_end(key)

    def promote(self, now, limit):
        # 每波在同一时刻封住两条队列：先取此前留队的活动项，再取当时已到期的项。
        # 本波内的新活动和访问后的回排只进入下波；已有队首不占转移额度。
        cutoff = self.batch_until
        if cutoff is not None:
            # 重新打开退避时不能沿用关闭期间的无穷水位；中途唤醒也可能已取空本波。
            cutoff = min(now, cutoff)
            if not self.deadlines.due(cutoff):
                cutoff = None
        for _ in range(limit):
            if cutoff is None and self.deadlines.due(now):
                cutoff = now
                self.wave += 1
            if self.following and (cutoff is None or next(iter(self.following.values())) < self.wave):
                key, _ = self.following.popitem(last=False)
            elif cutoff is not None:
                key = self.deadlines.rows[0][2]
                self.probes.pop(key, None)
                self.deadlines.discard(key)
                if not self.deadlines.due(cutoff):
                    cutoff = None
            else:
                break
            self.order[key] = None
        self.batch_until = cutoff

    def probe_due(self, now):
        if not self.probes:
            return False
        epoch, deadline = next(iter(self.probes.values()))
        return epoch != self.epoch or deadline <= now

    def take_probe(self):
        key, _ = self.probes.popitem(last=False)
        self.deadlines.discard(key)
        return key

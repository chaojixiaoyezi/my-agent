"""Per-source latest-state journal and bounded periodic SQLite projections.

A feed is written/drained under its source lock. At most current live keys plus
the last reader generation can be pending: unobserved add+remove cancels out.
The gateway serializes projection updates with its existing health view lock.
"""
from __future__ import annotations

from collections import Counter, OrderedDict
from itertools import islice

from ..common.keyed_heap import KeyedHeap


class GaugeFeed:
    def __init__(self):
        self.known = set()
        self.pending = {}

    def set(self, key, value):
        if value is None and key not in self.known:
            self.pending.pop(key, None)
        else:
            self.pending[key] = value

    def take(self):
        updates, self.pending = self.pending, {}
        for key, value in updates.items():
            if value is None:
                self.known.discard(key)
            else:
                self.known.add(key)
        return updates


class PoolGauges:
    """All indices are subsets of a live ledger, connection or engine group."""

    def __init__(self):
        self.rows = {}
        self.counts = Counter()
        self.leases = {}
        self.pooled = {}
        self.guarded = {}
        self.queues = {}
        self.rank = KeyedHeap()
        self.oldest = KeyedHeap()
        self.budget = {}
        self.busy = KeyedHeap()
        self.budget_counts = Counter()
        self.engines = {}
        self.external = {}
        self.engine_rank = KeyedHeap()
        self.wal_dirty = OrderedDict()
        self.wal_audit = OrderedDict()
        self.wal = KeyedHeap()
        self.dirty = set()

    def _change(self, path, kind, delta):
        path = str(path)
        row = self.rows.get(path)
        if row is None:
            row = self.rows[path] = dict(reserved=0, reserved_by_lane={}, in_use=0, idle=0, closing=0, queued=0)
        row[kind] += delta
        self.counts[kind] += delta
        self.dirty.add(path)
        return row

    def _charge(self, path, kind, delta):
        path = str(path)
        row = self.budget.setdefault(path, {"idle": 0, "in_use": 0})
        row[kind] += delta
        self.budget_counts[kind] += delta
        if total := row["idle"] + row["in_use"]:
            self.busy.put(path, (-total, path))
            self.wal_dirty[path] = self.wal_audit[path] = None
        else:
            del self.budget[path]
            self.busy.discard(path)
            self.wal_dirty.pop(path, None)
            self.wal_audit.pop(path, None)
            self.wal.discard(path)

    def _connection(self, identity, delta):
        # Pool takes precedence for health; budget historically preferred the guard.
        pool = self.pooled.get(identity)
        guard = self.guarded.get(identity)
        if pool is None and guard is None:
            return
        path, leased, closed, since = pool or guard
        path = str(path)
        self._change(path, "closing" if closed else "in_use" if leased else "idle", delta)
        if not closed and leased and since is not None:
            if delta > 0:
                if path not in self.leases:
                    self.leases[path] = KeyedHeap()
                self.leases[path].put(identity, since)
            else:
                self.leases[path].discard(identity)
                if not self.leases[path]:
                    del self.leases[path]
        path, leased, _, _ = guard or pool
        self._charge(path, "in_use" if leased else "idle", delta)

    def _engine(self, key, path, row, sign):
        name = row["database"]
        group = self.external.setdefault(name, dict(backend=row["backend"], in_use=0, idle=0, engines={}))
        if sign == 1:
            group["engines"][key] = row
        else:
            del group["engines"][key]
        for kind in ("idle", "in_use"):
            delta = sign * row[kind]
            group[kind] += delta
            if delta and row["backend"] == "sqlite":
                self._charge(path, kind, delta)
        if group["engines"]:
            self.engine_rank.put(name, (-group["in_use"] - group["idle"], name))
        else:
            self.engine_rank.discard(name)
            del self.external[name]

    def update(self, pooled, guarded, reserved, queued, external):
        for changes, source in ((pooled, self.pooled), (guarded, self.guarded)):
            for key, value in changes.items():
                self._connection(key, -1)
                if value is None:
                    source.pop(key, None)
                else:
                    source[key] = value
                self._connection(key, 1)
        for (_, path, lane), count in reserved.items():
            row = self._change(path, "reserved", 0)
            previous = row["reserved_by_lane"].pop(lane, 0)
            if count:
                row["reserved_by_lane"][lane] = count
            self._change(path, "reserved", (count or 0) - previous)
        for key, count in queued.items():
            previous = self.queues.pop(key, 0)
            if count:
                self.queues[key] = count
            self._change(key[0] if isinstance(key, tuple) else key, "queued", (count or 0) - previous)
        for key, current in external.items():
            previous = self.engines.pop(key, None)
            if previous:
                self._engine(key, *previous, -1)
            if current:
                self.engines[key] = current
                self._engine(key, *current, 1)
        for path in self.dirty:
            row = self.rows[path]
            pressure = row["reserved"] + row["queued"] + row["closing"]
            if not pressure and not row["idle"] and not row["in_use"]:
                self.rank.discard(path)
                self.oldest.discard(path)
                del self.rows[path]
                continue
            since = self.leases[path].first()[0] if path in self.leases else float("inf")
            self.rank.put(path, (-pressure, since, -row["in_use"], path))
            self.oldest.put(path, since)
        self.dirty.clear()

    def health(self, now, limit):
        def seconds(since):
            return round(max(0.0, now - since), 3)
        top = {}
        for path in self.rank.top(limit):
            row = self.rows[path]
            top[path] = dict(row, reserved_by_lane=dict(row["reserved_by_lane"]),
                             oldest_lease_seconds=seconds(self.oldest.get(path)))
        totals = {kind: self.counts[kind] for kind in ("reserved", "in_use", "idle", "closing", "queued")}
        totals["databases"] = len(self.rows)
        return top, totals, seconds(self.oldest.first()[0]) if self.oldest else 0.0

    def budget_top(self, limit):
        totals = dict(in_use=self.budget_counts["in_use"], idle=self.budget_counts["idle"], databases=len(self.budget))
        top = {path: dict(self.budget[path]) for path in self.busy.top(limit)}
        pools = {}
        for name in self.engine_rank.top(limit):
            group = self.external[name]
            pools[name] = dict(group, engines=list(islice(group["engines"].values(), limit)))
        return dict(total=totals, by_db=top), pools

    def wal_batch(self, limit):
        # Reserve an audit slot even when the write queue is continuously replenished.
        batch = {}
        if self.wal_audit:
            first = next(iter(self.wal_audit))
            self.wal_audit.move_to_end(first)
            batch[first] = None
        # New or changed DBs take precedence over unchanged pages. The audit slot
        # above advances even on a sustained write burst.
        while self.wal_dirty and len(batch) < max(128, limit):
            path, _ = self.wal_dirty.popitem(last=False)
            batch[path] = None
        return batch

    def wal_result(self, sizes, limit):
        for path, size in sizes.items():
            if path not in self.budget or size is None:
                self.wal.discard(path)
            else:
                self.wal.put(path, (-size, path))
        return [(-self.wal.get(path)[0], path) for path in self.wal.top(limit)]

"""A replaceable min-queue. Callers own serialization and the live-key capacity."""
from __future__ import annotations

import heapq


class KeyedHeap:
    """Exactly one node per live key; ties never require comparing the keys."""

    def __init__(self):
        self._nodes = []
        self._positions = {}

    def __len__(self):
        return len(self._nodes)

    def __contains__(self, key):
        return key in self._positions

    def first(self):
        return self._nodes[0]

    def get(self, key, default=None):
        index = self._positions.get(key)
        return default if index is None else self._nodes[index][0]

    def put(self, key, priority):
        index = self._positions.get(key)
        if index is None:
            index = len(self._nodes)
            self._nodes.append((priority, key))
        self._place(index, (priority, key))

    def discard(self, key):
        index = self._positions.pop(key, None)
        if index is None:
            return
        last = self._nodes.pop()
        if index < len(self._nodes):
            self._place(index, last)

    def _place(self, index, node):
        nodes, slots = self._nodes, self._positions
        while index and nodes[(index - 1) // 2][0] > node[0]:
            parent = (index - 1) // 2
            nodes[index] = nodes[parent]
            slots[nodes[index][1]] = index
            index = parent
        while (child := 2 * index + 1) < len(nodes):
            if child + 1 < len(nodes) and nodes[child + 1][0] < nodes[child][0]:
                child += 1
            if nodes[child][0] >= node[0]:
                break
            nodes[index] = nodes[child]
            slots[nodes[index][1]] = index
            index = child
        nodes[index] = node
        slots[node[1]] = index

    def top(self, limit):
        """Read k ordered keys, without copying or temporarily removing the rest."""
        nodes = self._nodes
        frontier = [(nodes[0][0], 0)] if nodes else []
        for _ in range(min(limit, len(nodes))):
            _, index = heapq.heappop(frontier)
            yield nodes[index][1]
            for child in (2 * index + 1, 2 * index + 2):
                if child < len(nodes):
                    heapq.heappush(frontier, (nodes[child][0], child))

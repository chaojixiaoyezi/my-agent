"""Charge fixed time to each deadline check in the calling test thread, not to host scheduling."""
from __future__ import annotations

import time
from threading import get_ident


class StoragePageClock:
    def __init__(self, monkeypatch, *modules, step_ns=10_000):
        self.caller = get_ident()
        self.now_ns = time.monotonic_ns()
        self.step_ns = step_ns
        for module in modules:
            monkeypatch.setattr(module, "time", self)

    def monotonic(self):
        if get_ident() != self.caller:
            return time.monotonic()
        self.now_ns += self.step_ns
        return self.now_ns / 1_000_000_000

    def __getattr__(self, name):
        return getattr(time, name)

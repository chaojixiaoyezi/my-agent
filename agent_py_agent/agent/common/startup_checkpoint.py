"""仅在发起启动的线程中，在可恢复边界检查中止；不传给后续业务线程。"""
from __future__ import annotations

from contextlib import contextmanager
from threading import local

startup_clock = local()


@contextmanager
def startup_checks(check):
    previous = getattr(startup_clock, "check", None)
    startup_clock.check = check
    try:
        yield
    finally:
        startup_clock.check = previous


def startup_checkpoint(note="", *, paced=False, step="", waiting=False):
    check = getattr(startup_clock, "check", None)
    if check is not None:
        check(paced=paced, step=step, note=note, waiting=waiting)

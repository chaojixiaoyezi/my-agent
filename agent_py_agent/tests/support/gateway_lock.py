"""通过真实线程持有文件锁，供主线程验证竞争下的结果。"""

import threading
from contextlib import contextmanager


@contextmanager
def held_lock(lock, *, released=None):
    entered, release = threading.Event(), threading.Event()
    errors = []

    def hold():
        try:
            with lock:
                entered.set()
                release.wait(10)
            if released is not None:
                released.set()
        except BaseException as error:
            errors.append(error)
            entered.set()

    thread = threading.Thread(target=hold)
    thread.start()
    assert entered.wait(5)
    assert not errors
    try:
        yield release
    finally:
        release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert not errors

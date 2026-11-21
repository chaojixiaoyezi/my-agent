"""共享执行片的同步适配。"""


def finish_immediate_steps(steps):
    """只执行不会挂起的同一业务路径。"""
    try:
        next(steps)
    except StopIteration as stop:
        return stop.value
    finally:
        steps.close()
    raise RuntimeError("同步执行片意外挂起")

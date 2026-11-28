"""Gateway 长驻控制器的冷启动入口；关闭、唤醒和等待均由具体服务负责。"""
import threading
from collections.abc import Callable


def start_gateway_loop_thread(name: str, target: Callable, args: tuple = ()) -> threading.Thread:
    """只在控制器启动时创建守护线程；返回原句柄，供所有者停止后等待退出。"""
    thread = threading.Thread(name=name, target=target, args=args, daemon=True)
    thread.start()
    return thread

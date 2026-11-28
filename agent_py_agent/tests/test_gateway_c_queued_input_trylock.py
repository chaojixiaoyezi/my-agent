"""真实队列文件的阻塞、非阻塞、权限与损坏分类。"""
import threading

import pytest

from agent_py_agent.agent.common import json_io as common_json
from agent_py_agent.agent.gateway_parts import io


class HeldResource:
    # LLM: 所有事件/句柄都只属于本测试，不进入产品registry或执行身份。
    # 函数用途: 准备持锁者、原操作结束事件与有限观察窗。
    def __init__(self):
        self.acquired = threading.Event()
        self.release = threading.Event()
        self.finished = threading.Event()
        self.deadline_released = threading.Event()
        self.holder_done = threading.Event()
        self.errors = []
        self.threads = []

    # LLM: 使用原gateway或common锁，真实OS锁及各自线程锁均不mock；只在明确调用位置开始竞争。
    # 函数用途: 从另一个线程持有指定原JSON资源，原操作长等时由观察线程解除本次测试。
    def hold(self, path, family):
        assert not self.threads
        lock = io.locked_file_transition if family == 'gateway' else common_json.locked_json_path

        def holder():
            try:
                with lock(path):
                    self.acquired.set()
                    assert self.release.wait(5), 'test lock release was not requested'
            except BaseException as error:
                self.errors.append(error)
                self.acquired.set()
            finally:
                self.holder_done.set()

        def watchdog():
            if not self.finished.wait(0.3):
                self.deadline_released.set()
                self.release.set()

        self.threads = [threading.Thread(target=holder), threading.Thread(target=watchdog)]
        self.threads[0].start()
        assert self.acquired.wait(2) and not self.errors
        self.threads[1].start()

    # LLM: 原操作返回后只归还本测试资源，不删除目录或清理他人线程；保留已实际发生等待的事实。
    # 函数用途: 确保红绿两种产品版本运行后都无本测试线程残留。
    def close(self):
        self.finished.set()
        self.release.set()
        for thread in self.threads:
            thread.join(3)
            assert not thread.is_alive()
        assert not self.errors


@pytest.mark.parametrize('operation', ['read', 'write'])
def test_count0_default_json_helpers_still_wait_for_original_resource(tmp_path, operation):
    path = tmp_path / 'default.json'
    io.write_json_file_atomic(path, {'value': 1})
    held = HeldResource()
    held.hold(path, 'gateway' if operation == 'read' else 'common')
    try:
        if operation == 'read':
            report = io.read_json_file_report(path)
            assert report.payload == {'value': 1} and not report.lock_busy
        else:
            io.write_json_file_atomic(path, {'value': 2})
        assert held.deadline_released.is_set()
    finally:
        held.close()


def test_nonblocking_reader_retains_original_busy_and_corruption_classification(tmp_path):
    path = tmp_path / 'classification.json'
    io.write_json_file_atomic(path, {'value': 1})
    held = HeldResource()
    held.hold(path, 'gateway')
    try:
        report = io.read_json_file_report(path, blocking=False)
        held.finished.set()
        assert report.lock_busy and report.load_error is not None and report.payload == {}
        assert not held.deadline_released.is_set()
    finally:
        held.close()
    path.write_text('broken JSON')
    corrupt = io.read_json_file_report(path, blocking=False)
    assert corrupt.load_error is not None and not corrupt.lock_busy


def test_nonblocking_write_uses_original_bytes_and_private_permissions(tmp_path):
    first, second = tmp_path / 'first.json', tmp_path / 'second.json'
    payload = {'正文': [True, 1, 1.0, -0.0]}
    io.write_json_file_atomic(first, payload)
    io.write_json_file_atomic(second, payload, blocking=False)
    assert first.read_bytes() == second.read_bytes() and not second.read_bytes().endswith(b'\n')
    assert second.stat().st_mode & 0o777 == 0o600

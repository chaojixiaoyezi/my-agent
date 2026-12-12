"""并发控制测试。"""
from __future__ import annotations

import unittest

from agent_py_agent.agent.concurrency.exceptions import ConcurrencyConflictError

        # 至少一个线程会成功，一个会失败


class TestConcurrencyConflictError(unittest.TestCase):
    """并发冲突异常测试。"""

    def test_error_attributes(self):
        """测试异常属性。"""
        error = ConcurrencyConflictError(
            task_id="test-task",
            expected_version=5,
            actual_version=3,
        )

        self.assertEqual(error.task_id, "test-task")
        self.assertEqual(error.expected_version, 5)
        self.assertEqual(error.actual_version, 3)

    def test_error_message(self):
        """测试异常消息。"""
        error = ConcurrencyConflictError(
            task_id="test-task",
            expected_version=5,
            actual_version=3,
        )

        self.assertIn("test-task", str(error))
        self.assertIn("5", str(error))
        self.assertIn("3", str(error))


if __name__ == "__main__":
    unittest.main()

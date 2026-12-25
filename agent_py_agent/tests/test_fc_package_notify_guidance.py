"""没有配置可选通知机器人时，安装包里的两处说明都能独立使用。"""
import unittest
from types import SimpleNamespace

from agent_py_agent.agent.adapter.feishu_people import notify_refusal
from agent_py_agent.agent.contracts.errors import error_contract
from agent_py_agent.agent.delivery.registry import ChannelAdapterRegistry


class PackageNotifyGuidance(unittest.TestCase):
    def assert_setup_guidance(self, text):
        for field in ("agent_config.yaml", "feishu_notify_app_id", "feishu_notify_app_secret", "重启 Gateway"):
            self.assertIn(field, text)
        self.assertNotIn("docs/", text)

    def test_first_use_with_no_notify_channel(self):
        agent = SimpleNamespace(delivery_service=SimpleNamespace(registry=ChannelAdapterRegistry()))
        code, text = notify_refusal(agent)
        self.assertEqual(code, "FEISHU_NOTIFY_NOT_CONFIGURED")
        self.assert_setup_guidance(text)

    def test_public_error_hint(self):
        self.assert_setup_guidance(error_contract("FEISHU_NOTIFY_NOT_CONFIGURED").recovery_hint)

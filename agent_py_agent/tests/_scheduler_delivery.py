"""调度提醒共享内存替身：通道能力沿用内置声明，回执状态由场景指定。"""
from types import SimpleNamespace

from agent_py_agent.agent.conversation.channels import FakeDeliveryService


class RecordingDelivery(FakeDeliveryService):
    def __init__(self, status: str):
        super().__init__()
        self.status = status
        self.sent: list[str] = []

    def deliver(self, context, envelope):
        self.sent.append(envelope.content)
        return SimpleNamespace(delivery_status=self.status)

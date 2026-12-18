from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from agentinfer_team.client.harnesses.codex import MailDelivery, RpcError
from agentinfer_team.client.messages import Messages


class MessagesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.messages = Messages(Path(directory.name), ["a", "b", "c"])

    def test_concurrent_sends_keep_one_valid_json_log(self):
        def send(index):
            sender, recipient = ("a", "b") if index % 2 else ("b", "a")
            return self.messages.send(sender, recipient, str(index))

        with ThreadPoolExecutor(max_workers=6) as pool:
            sent = list(pool.map(send, range(30)))
        log = json.loads(self.messages.path("a", "b").read_text())
        self.assertEqual({row["id"] for row in log}, {row["id"] for row in sent})
        self.assertEqual(len(self.messages.received("b", "queued")), 15)
        self.assertFalse(self.messages.received("c", "queued"))
        with self.assertRaises(ValueError):
            self.messages.send("a", "../c", "bad address")

    def test_steer_ack_and_codex_confirmation_are_distinct(self):
        self.messages.send("a", "b", "消息")
        delivery = MailDelivery("b", self.messages)
        delivery.thread = "thread"
        call = Mock(return_value={"turnId": "active"})
        client = SimpleNamespace(call=call)
        delivery.submit(client, "turn/steer", {"threadId": "thread", "expectedTurnId": "active"})

        method, params = call.call_args.args
        self.assertEqual(method, "turn/steer")
        self.assertEqual(params["expectedTurnId"], "active")
        self.assertIn("消息", params["input"][0]["text"])
        self.assertEqual(len(self.messages.received("b", "pending")), 1)
        delivery.confirm(params["clientUserMessageId"])
        delivery.complete_turn("active")
        self.assertEqual(len(self.messages.received("b", "delivered")), 1)
        self.assertFalse(self.messages.received("b", "queued"))

    def test_send_many_creates_separate_conversations(self):
        sent = list(self.messages.send_many("a", ["b", "c", "b"], "同一条消息"))
        self.assertEqual([row["to"] for row in sent], ["b", "c"])
        self.assertNotEqual(sent[0]["id"], sent[1]["id"])
        self.assertEqual(self.messages.read(self.messages.path("a", "b")), sent[:1])
        self.assertEqual(self.messages.read(self.messages.path("a", "c")), sent[1:])
        self.assertFalse(self.messages.path("b", "c").exists())

    def test_send_many_checks_all_recipients_before_saving(self):
        with self.assertRaisesRegex(ValueError, "missing"):
            list(self.messages.send_many("a", ["b", "missing"], "消息"))
        self.assertFalse(self.messages.path("a", "b").exists())

    def test_atomic_replacement_invalidates_the_cache_at_the_same_mtime(self):
        message = self.messages.send("a", "b", "同一时间戳")
        path = self.messages.path("a", "b")
        stamp = path.stat().st_mtime_ns
        reader = Messages(path.parent, ["a", "b"])
        self.assertEqual(reader.received("b", "queued"), [message])

        self.messages.update([message], status="pending")
        os.utime(path, ns=(stamp, stamp))
        self.assertFalse(reader.received("b", "queued"))
        self.assertEqual(reader.received("b", "pending")[0]["id"], message["id"])

    def test_turn_race_and_recovery(self):
        self.messages.send("a", "b", "待投递")
        delivery = MailDelivery("b", self.messages)
        delivery.thread = "thread"
        params = {"threadId": "thread", "expectedTurnId": "old"}
        client = SimpleNamespace(call=Mock(side_effect=RpcError("turn has ended")))
        delivery.submit(client, "turn/steer", params)
        self.assertEqual(len(self.messages.received("b", "queued")), 1)

        client.call = Mock(return_value={"turnId": "new"})
        delivery.submit(client, "turn/steer", params | {"expectedTurnId": "new"})
        receipt = client.call.call_args.args[1]["clientUserMessageId"]
        resumed = MailDelivery("b", self.messages)
        resumed.thread = "thread"
        client.call = Mock(return_value={"thread": {"turns": [
            {"items": [{"type": "userMessage", "clientId": receipt}]},
        ]}})
        resumed.recover(client)
        self.assertEqual(len(self.messages.received("b", "delivered")), 1)

    def test_offline_message_joins_the_opening_turn(self):
        self.messages.send("a", "b", "离线期间发送")
        delivery = MailDelivery("b", self.messages)
        delivery.thread = "thread"

        def accept(method, params):
            self.assertEqual(method, "turn/start")
            self.assertIn("原有任务", params["input"][0]["text"])
            self.assertIn("离线期间发送", params["input"][0]["text"])
            delivery.confirm(params["clientUserMessageId"])
            return {"turn": {"id": "turn"}}

        client = SimpleNamespace(call=accept, turn_completed=False)
        delivery.submit(client, "turn/start", {"threadId": "thread"}, "原有任务")
        self.assertEqual(len(self.messages.received("b", "delivered")), 1)

import json
from pathlib import Path
from unittest import TestCase
from uuid import uuid4

from agent_bridge.protocol import message_v2 as messages
from agent_bridge.protocol.core import Fault, Engine, Journal, strict_json_loads
from unittest.mock import patch

from agent_bridge.protocol.core import read_json
from agent_bridge.sessions.broker import Broker, Simulated
from support import fixture, pairing


class ProtocolTests(TestCase):
    def setUp(self):
        self.op, self.conv = str(uuid4()), str(uuid4())
        self.task = messages.default_contract("First line\nC# --flag")
        self.msg = messages.build(self.op, self.conv, "demo", "policy", self.task)

    def test_round_trip(self):
        self.assertEqual(messages.validate(self.msg, "demo", "policy"), self.task)

    def test_operation_replay_has_stable_message_id(self):
        same = messages.build(self.op, self.conv, "demo", "policy", self.task)
        self.assertEqual(same, self.msg)

    def test_target_and_policy_are_bound(self):
        for target, policy in [("other", "policy"), ("demo", "wrong")]:
            with self.subTest(target=target), self.assertRaises(Fault):
                messages.validate(self.msg, target, policy)

    def test_extra_authority_denied(self):
        self.msg["permissions"] = ["write"]
        with self.assertRaises(Fault):
            messages.validate(self.msg, "demo", "policy")

    def test_duplicate_key_rejected(self):
        with self.assertRaises(Fault):
            strict_json_loads('{"key":1,"key":2}')

    def test_restart_never_repeats_an_unknown_operation(self):
        root = fixture()
        Journal(root / "events").add("accepted", operation_id=self.op,
                                     conversation_id=self.conv)
        engine = Engine(root, lambda *_: self.fail("unexpected execution"))
        self.assertEqual(engine.view(self.op)["status"], "execution_unknown")

    def test_example_is_a_valid_contract(self):
        path = Path(__file__).resolve().parents[1] / "examples" / "task.json"
        task = json.loads(path.read_bytes())
        self.assertEqual(messages.contract(task), task)

    def test_structured_session_and_reconciliation(self):
        root = fixture()
        pairing(root)
        config = read_json(root / "config.json")
        config.update(backend="simulated", synthetic_only=True)
        binding = read_json(root / "protocol-v2.json")
        sent = []

        class LocalPeer(Simulated):
            def call(self, request, timeout=20):
                if request["action"] == "send-structured":
                    env = request["envelope"]
                    task = messages.validate(env, "demo", binding["policy_ref"])
                    sent.append(env["operationId"])
                    request = dict(action="send", operation_id=env["operationId"],
                                   conversation_id=env["conversationId"], text=task["objective"])
                reply = super().call(request, timeout)
                if request["action"] == "hello":
                    reply["capabilities"] = messages.card(binding)
                return reply

        with patch("agent_bridge.sessions.broker.Simulated", LocalPeer):
            broker = Broker(root, config)
            try:
                first = dict(action="ask", context="fixture", project="demo",
                             task="echo", operation_id=self.op, text="sample")
                broker.handle(first)
                result = broker.handle(dict(action="wait", operation_id=self.op, timeout=5))
                self.assertEqual(result["status"], "agent_completed")
                self.assertEqual(broker.handle(first)["answer"], "sample")
                next_id = str(uuid4())
                broker.handle(dict(action="continue-task", from_operation=self.op,
                                   operation_id=next_id, text="recall"))
                broker.handle(dict(action="wait", operation_id=next_id, timeout=5))
                queried = broker.handle(dict(action="query", operation_id=next_id))
                self.assertEqual(queried["answer"], "sample")
                self.assertEqual(queried["conversation_id"], result["conversation_id"])
                self.assertEqual(sent, [self.op, next_id])
            finally:
                broker.handle(dict(action="stop"))
                broker.manager.join(5)
                self.assertFalse(broker.manager.is_alive())

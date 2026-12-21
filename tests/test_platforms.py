"""Native route translation and a real local-only IPC round trip."""
import os
from pathlib import Path
import sys
import threading
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from agent_bridge.cli import parser, route
from agent_bridge.platforms import native, ipc
from agent_bridge.protocol.core import Fault, new_json, read_json
from agent_bridge.transports import transfers
from support import fixture, pairing


class NativeTests(TestCase):
    def setUp(self):
        self.root = fixture()
        self.op = str(uuid4())
        self.conv = str(uuid4())
        self.entry = dict(target="demo", kind="mailbox", messages={"path": str(self.root)},
                          data={"path": str(self.root)}, mailbox=str(self.root / "demo-box"),
                          session=str(self.root / "session.json"),
                          data_config=str(self.root / "data.json"))

    def args(self, *args):
        return parser().parse_args(["--target", "demo", *args])

    def test_ask(self):
        text = "First line\n第二行 --flag / spaces"
        args = self.args("ask", "--context", "fixture", "--project", "p", "--task", "t",
                         "--text", text, "--conversation", self.conv, "--operation-id", self.op)
        cmd = native.command(self.entry, args)
        self.assertEqual(cmd[cmd.index("--conversation") + 1], self.conv)
        self.assertEqual(cmd[cmd.index("--token") + 1], self.op)
        self.assertIn("--text=" + text, cmd)
        self.assertIn("--no-wait", cmd)

    def test_mailbox_requires_conversation(self):
        args = self.args("ask", "--context", "demo", "--project", "p", "--task", "t", "--text", "a")
        with self.assertRaisesRegex(Fault, "conversation_required"):
            native.command(self.entry, args)

    def test_wait_uses_native_id(self):
        args = self.args("wait", "--operation-id", self.op)
        self.assertEqual(native.command(self.entry, args)[-2:], ["--message-id", self.op])
        self.entry["kind"] = "directory"
        self.assertIn("--operation", native.command(self.entry, args))

    def test_directory_keeps_context(self):
        args = self.args("ask", "--context", "isolated", "--task", "t", "--project", "p",
                         "--text", "x", "--operation-id", self.op)
        self.entry["kind"] = "directory"
        call = native.command(self.entry, args)
        self.assertEqual(call[1:5], ["--context=isolated", "ask", "--project=p", "--task=t"])
        self.assertIn(self.op, call)

    def test_incompatible_direction(self):
        args = self.args("download", "--transfer-id", self.op, "--destination", str(self.root))
        with self.assertRaisesRegex(Fault, "unsupported_native_action"):
            native.command(self.entry, args)

    def test_mismatched_target(self):
        args = self.args("status")
        self.entry["target"] = "different"
        with self.assertRaisesRegex(Fault, "native_target_mismatch"):
            native.command(self.entry, args)

    def test_no_automatic_transfer(self):
        args = self.args("plan-transfer", "--label", "batch", "--source", str(self.root))
        call = native.command(self.entry, args)
        self.assertIn("plan", call)
        self.assertNotIn("run", call)
        tid = uuid4().hex
        for action, expected in [("transfer-status", "status"), ("resume-transfer", "run")]:
            args = self.args(action, "--transfer-id", tid)
            command = native.command(self.entry, args)
            self.assertIn(tid, command)
            self.assertIn(expected, command)

    def test_transfer_backend_ids(self):
        args = self.args("resume-transfer", "--transfer-id", self.op)
        with self.assertRaisesRegex(Fault, "native_transfer_id_required"):
            native.command(self.entry, args)

    def test_route_cannot_override_state(self):
        reg = self.root / "registry.json"
        new_json(reg, {"kind": "native", "platform": sys.platform})
        args = self.args("check")
        args.state = self.root
        with self.assertRaisesRegex(Fault, "do_not_take_state"):
            route(args, reg, [])

    def test_unknown_peer_plan_rejected(self):
        self.entry.update(kind="peer", plans=str(self.root))
        args = self.args("peer-send", "--context", "case", "--operation-id", self.op)
        with self.assertRaises(FileNotFoundError):
            native.command(self.entry, args)

    def test_receipt_belongs_to_other_transfer(self):
        pairing(self.root)
        source = self.root / "samples"
        source.mkdir()
        new_json(source / "example.json", {"example": 1})
        plan = transfers.plan(self.root, source)
        with patch.object(transfers, "DataClient") as wire:
            wire.call.return_value = dict(status="verified", transfer_id=str(uuid4()))
            with self.assertRaisesRegex(Fault, "receipt_manifest_mismatch"):
                transfers.upload(self.root, plan, transport=wire)


class IpcTests(TestCase):
    def test_real_local_ipc(self):
        root = fixture() / "private-runtime"
        root.mkdir(mode=0o700)
        unique = uuid4().hex
        address = ipc.address(root) if os.name == "nt" else b"\0agent-bridge-test-" + unique.encode()
        # connect resolves address in its defining module, not the re-export.
        implementation = sys.modules[ipc.connect.__module__]
        with patch.object(implementation, "address", return_value=address):
            auth = ipc.key(root)
            if sys.platform == "linux":
                path = root / "private" / "ipc.auth"
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertTrue(ipc.key(root) == auth)
            listener = ipc.SecureListener(address)
            errors = []
            def serve():
                try:
                    conn = listener.accept()
                    if conn is None:
                        raise RuntimeError("No local connection")
                    try:
                        ipc.authenticate_server(conn, auth)
                        ipc.send(conn, {"reply": ipc.receive(conn)["sample"]})
                    finally:
                        conn.close()
                except Exception as exc:
                    errors.append(type(exc).__name__)
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            try:
                conn = ipc.connect(root)
                try:
                    ipc.send(conn, {"sample": unique})
                    self.assertTrue(conn.poll(5))
                    self.assertEqual(ipc.receive(conn), {"reply": unique})
                finally:
                    conn.close()
            finally:
                thread.join(5)
                listener.close()
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

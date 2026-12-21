from unittest import TestCase
from agent_bridge.cli import parser
from agent_bridge.protocol.core import Fault, digest, new_bytes, new_json
from agent_bridge.routing import resolve, verify_binding
from support import fixture, pairing


class RoutingTests(TestCase):
    def setUp(self):
        self.home = fixture()
        self.client = self.home / "client"
        self.root = self.client / "runtime"
        self.root.mkdir(parents=True)
        pairing(self.root)
        self.registry = self.home / "routes.json"

    def test_check_is_local(self):
        args = parser().parse_args(["--target", "demo", "check"])
        self.assertEqual(args.action, "check")
        root, adapter = resolve(args.target, self.root, None)
        self.assertIsNone(adapter)
        verify_binding(root, args.target)

    def test_wrong_pair_refused(self):
        with self.assertRaisesRegex(Fault, "requested_target_mismatch"):
            verify_binding(self.root, "other")

    def test_no_fallback(self):
        with self.assertRaises(Fault):
            resolve("demo", None, None)

    def test_local_adapter_pin(self):
        body = b"# synthetic fixture"
        new_bytes(self.client / "bridge.py", body)
        new_json(self.registry, {"demo": dict(directory="client", sha256=digest(body))})
        root, adapter = resolve("demo", None, self.registry)
        self.assertEqual(root, self.root)
        self.assertEqual(adapter, self.client / "bridge.py")

    def test_changed_adapter_refused(self):
        new_bytes(self.client / "bridge.py", b"# different")
        new_json(self.registry, {"demo": dict(directory="client", sha256="0" * 64)})
        with self.assertRaisesRegex(Fault, "client_changed"):
            resolve("demo", None, self.registry)

    def test_parent_traversal_refused(self):
        new_json(self.registry, {"demo": dict(directory="../outside", sha256="0" * 64)})
        with self.assertRaisesRegex(Fault, "invalid_route"):
            resolve("demo", None, self.registry)

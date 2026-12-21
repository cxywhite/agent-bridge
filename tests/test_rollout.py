"""Fresh offline fixtures for transport, locking and selection."""
import json
import sys
from unittest import TestCase, skipUnless
from unittest.mock import patch

from agent_bridge import release, rollout
from support import fixture


class PacketTests(TestCase):
    def test_commit_and_packet_binding(self):
        files = {n: b"demo\n" for n in ["bridge.py", ".gitignore", "tests/run.py", "pyproject.toml"]}
        commit = "f" * 40
        folder = fixture() / "client"
        digest = release.build(folder, commit, files)["manifest_sha256"]
        packet = rollout.pack(folder, commit, digest)
        self.assertEqual(rollout.unpack(packet, commit, digest), files)
        for args in [(packet, "a" * 40, digest), (packet, commit, "b" * 64),
                     (b'{"../outside":"AA=="}', commit, digest)]:
            with self.assertRaises(ValueError):
                rollout.unpack(*args)

    def test_historical_recovery(self):
        pins = [release.sha(b"old")]
        rows = [["first"], ["next"]]
        for args in [["--operation-id", "old"], ["--transfer-id=old"]]:
            self.assertEqual(rollout.pinned(rows, args, pins), rows[0])
        self.assertEqual(rollout.pinned(rows, ["--operation-id", "new"], pins), rows[1])
        with self.assertRaises(ValueError):
            rollout.pinned(rows, ["--operation-id=old", "--operation-id=new"], pins)


@skipUnless(sys.platform == "linux", "Linux native deployment")
class SelectionTests(TestCase):
    def setUp(self):
        local = fixture() / ".local"
        local.mkdir(mode=0o700)
        self.home = local / "tools"
        self.home.mkdir(mode=0o700)
        registry = json.dumps(dict(platform="linux", kind="native",
                                   routes={"demo": {"target": "demo"}})).encode()
        release.create(local / "registry.json", registry)
        release.create(self.home / "registry.sha256", release.sha(registry).encode())
        (self.home / "routes").mkdir(mode=0o700)
        self.route = self.home / "routes" / "demo"
        self.route.mkdir(mode=0o700)
        self.manager = rollout.Manager(self.home)
        self.old = ["a" * 40, "b" * 64]
        self.new = ["c" * 40, "d" * 64]

    def test_in_flight_route(self):
        with rollout.lock(self.route, False):
            with self.assertRaisesRegex(ValueError, "route_busy"):
                with rollout.lock(self.route, True):
                    self.fail("concurrent writer")
        self.assertEqual(rollout.history(self.route), [])

    def test_append_only_selection_and_rollback(self):
        m = self.manager
        with patch.object(m, "preflight"), patch.object(m, "verified"), \
                patch.object(rollout, "runtime_files", return_value={}):
            m.select("demo", self.old, 0, reviewed=True)
            m.select("demo", self.new, 1)
            with self.assertRaisesRegex(ValueError, "stale_generation"):
                m.select("demo", self.old, 1)
            with self.assertRaisesRegex(ValueError, "not_previous"):
                m.select("demo", self.new, 2, rollback=True)
            m.select("demo", self.old, 2, rollback=True)
        self.assertEqual(rollout.history(self.route), [self.old, self.new, self.old])

    def test_refuse_unreviewed_runtime_change(self):
        rollout.record(self.route, self.old, 0)
        with patch.object(self.manager, "preflight"), patch.object(self.manager, "verified"), \
                patch.object(rollout, "runtime_files", side_effect=[{}, {"entry": "changed"}]):
            with self.assertRaisesRegex(ValueError, "compatibility_review"):
                self.manager.select("demo", self.new, 1)
        self.assertEqual(rollout.history(self.route), [self.old])

    def test_invalid_target_and_incomplete_history(self):
        with self.assertRaises(ValueError):
            self.manager.route("../demo")
        (self.route / "partial").mkdir(mode=0o700)
        with self.assertRaisesRegex(ValueError, "invalid_history"):
            rollout.history(self.route)

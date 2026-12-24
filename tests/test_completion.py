"""Isolated delivery receipts, interrupted transfers and independent inventory checks."""
import base64
from unittest import TestCase
from unittest.mock import Mock
from uuid import uuid4

from agent_bridge.protocol.core import CHUNK, Fault, digest, encoded, new_bytes
from agent_bridge.scheduler import completion
from support import fixture


def acknowledged(state="completed"):
    ticket = dict(job_id=str(uuid4()), target="PRIVATE")
    return dict(ticket=ticket, state=state, ack_at=100,
                receipt=dict(ticket=ticket, released=True, state=state, reason="exit"))


class CompletionTests(TestCase):
    def setUp(self):
        self.root = fixture()
        self.folder = self.root / "delivery"
        self.link = self.root / "binding.json"
        self.data = [bytes([i]) * (i+1) for i in range(53)]
        self.data[1] = b"x" * (CHUNK + 2)
        self.manifest = dict(files=[dict(name=f"PRIVATE/file{i}", size=len(b), sha256=digest(b))
                                    for i, b in enumerate(self.data)])
        self.identity = dict(operation_id=str(uuid4()), transfer_id=str(uuid4()),
                             manifest_sha256=digest(encoded(self.manifest)))
        self.downloads = []
        self.stop = None

    def call(self, req):
        self.assertEqual(req["transfer_id"], self.identity["transfer_id"])
        if req["action"] == "status":
            return dict(status="verified", manifest=self.manifest, files=len(self.data),
                        bytes=sum(map(len, self.data)), transfer_id=req["transfer_id"],
                        manifest_sha256=digest(encoded(self.manifest)))
        self.assertEqual(req["action"], "download")
        i, start = req["file"], req["offset"]
        if self.stop == (i, start):
            raise EOFError("PRIVATE")
        self.downloads.append((i, start))
        raw = self.data[i][start:start+CHUNK]
        return dict(data=base64.b64encode(raw).decode(), offset=start+len(raw), sha256=digest(raw))

    def receive(self):
        return completion.receive(self, self.folder, self.link, self.identity)

    def inspect(self):
        return completion.artifacts(self.folder, self.manifest["files"])

    def test_summary_preserves_53_files_after_inventory_timeout(self):
        self.receive()
        observe = Mock(side_effect=completion.BannerTimeout("PRIVATE"))
        status = acknowledged()
        row = completion.summary(status, self.inspect, observe, previous=123)
        self.assertEqual(row["artifacts"]["verified"], 53)
        self.assertEqual(row["artifacts"]["missing"], 0)
        self.assertEqual(row["execution"]["state"], "completed")
        self.assertEqual(row["resource_release"]["state"], "verified")
        self.assertEqual(row["inventory"]["state"], "unavailable")
        self.assertEqual(row["inventory"]["stage"], "ssh_banner")
        self.assertEqual(row["inventory"]["last_verified_at"], 123)
        self.assertIsNone(row["inventory"]["files"])
        self.assertEqual(row["next_action"], ["check_original_inventory"])
        self.assertFalse(row["submitted"] or row["automatic_retry"])
        for private in ("PRIVATE", status["ticket"]["job_id"], *self.identity.values()):
            self.assertNotIn(private, str(row))
        self.assertEqual(row, completion.summary(status, self.inspect, observe, previous=123))
        self.assertEqual(observe.call_count, 2)

    def test_partial_disconnect_reuses_verified_files_and_original_id(self):
        self.stop = (1, CHUNK)
        with self.assertRaises(EOFError):
            self.receive()
        first = self.folder / "PRIVATE/file0"
        original = first.stat()
        row = completion.summary(acknowledged(), self.inspect)
        self.assertEqual(row["artifacts"]["verified"], 1)
        self.assertEqual(row["artifacts"]["missing"], 52)
        self.assertIn("resume_original_download", row["next_action"])
        self.assertFalse((self.folder / "PRIVATE/file1").exists())
        self.stop = None
        self.assertEqual(self.receive()["verified"], 53)
        self.assertEqual(self.downloads.count((0, 0)), 1)
        self.assertEqual(first.stat().st_mtime_ns, original.st_mtime_ns)
        self.manifest["files"][1]["sha256"] = "0"*64
        with self.assertRaisesRegex(Fault, "version_changed"):
            self.receive()
        self.assertEqual(first.read_bytes(), self.data[0])

    def test_conflicting_local_file_and_wrong_operation_are_preserved(self):
        self.stop = (1, 0)
        with self.assertRaises(EOFError):
            self.receive()
        conflict = self.folder / "PRIVATE/file1"
        new_bytes(conflict, b"original")
        self.assertEqual(self.inspect()["invalid"], 1)
        with self.assertRaisesRegex(Fault, "local_conflict"):
            self.receive()
        self.identity["operation_id"] = str(uuid4())
        with self.assertRaisesRegex(Fault, "link_changed"):
            self.receive()
        self.assertEqual(conflict.read_bytes(), b"original")

    def test_limits_and_names_before_first_download(self):
        item = self.manifest["files"][0]
        for files in ([dict(item, name="../outside")], [item, dict(item, name="private/FILE0")],
                      [item, dict(item, name="PRIVATE/file0/child")],
                      [dict(item, size=completion.MAX_FILE+1)], [item]*1001):
            manifest = dict(files=files)
            with self.assertRaises(Fault):
                completion.manifest_files(manifest, digest(encoded(manifest)))
        self.assertFalse(self.folder.exists())
        self.assertFalse(self.downloads)

    def test_inventory_limits_and_missing_or_failed_evidence(self):
        row = completion.summary(dict(state="completed"), observe=lambda: dict(state="partial"))
        self.assertEqual(row["execution"]["state"], "unknown")
        self.assertEqual(row["resource_release"]["state"], "unknown")
        self.assertIsNone(row["artifacts"]["expected"])
        self.assertEqual(row["inventory"]["state"], "partial")
        self.assertIn("use_bounded_transfer", row["next_action"])
        result = completion.summary(acknowledged("failed"), Mock(side_effect=OSError("PRIVATE")),
                                    lambda: dict(state="verified", count=3, size=99, inventory="a"*64))
        self.assertEqual(result["execution"]["state"], "failed")
        self.assertEqual(result["resource_release"]["state"], "verified")
        self.assertEqual(result["inventory"]["state"], "complete")
        self.assertEqual(result["artifacts"]["code"], "delivery_unverified")
        self.assertNotIn("PRIVATE", str(result))

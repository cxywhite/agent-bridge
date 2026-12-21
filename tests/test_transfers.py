from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from agent_bridge.transports import transfers
from agent_bridge.protocol.core import CHUNK, Fault, new_bytes, read_json, relative
from receiver import DataStore
from support import fixture, pairing


class TransferTests(TestCase):
    def setUp(self):
        self.root = fixture()
        pairing(self.root)
        self.samples = self.root / "samples"
        self.samples.mkdir()
        self.payload = b"x" * (CHUNK + 11)
        self.source = self.samples / "example.bin"
        new_bytes(self.source, self.payload)
        self.store = DataStore(self.root / "incoming")

    def call(self, request):
        return self.store.handle(request)

    def test_pause_resume_download(self):
        plan = transfers.plan(self.root, self.source)
        tid = plan["transfer_id"]
        result = transfers.upload(self.root, plan, transport=self, pause_after=1)
        self.assertEqual(result["offset"], CHUNK)
        saved = read_json(self.root / "transfers" / tid / "plan.json")
        receipt = transfers.upload(self.root, saved, transport=self)
        self.assertEqual(receipt["transfer_id"], tid)
        dest = self.samples / "result"
        with patch.object(transfers, "DataClient") as mock:
            mock.return_value.__enter__.return_value = self
            transfers.download(self.root, tid, dest)
            with self.assertRaisesRegex(Fault, "download_target_exists"):
                transfers.download(self.root, tid, dest)
        self.assertEqual(read_json(dest / "transfer-receipt.json"), receipt)
        self.assertEqual((dest / "example.bin").read_bytes(), self.payload)

    def test_reject_invalid_receipt_before_writing(self):
        dest = self.samples / "unverified"
        tid = str(uuid4())
        with patch.object(transfers, "DataClient") as mock:
            wire = mock.return_value.__enter__.return_value
            wire.call.return_value = dict(status="verified", transfer_id=tid,
                                          manifest={}, manifest_sha256="invalid")
            with self.assertRaisesRegex(Fault, "receipt_manifest_mismatch"):
                transfers.download(self.root, tid, dest)
        self.assertFalse(dest.exists())

    def test_unapproved_path(self):
        with self.assertRaisesRegex(Fault, "outside_authorized_roots"):
            transfers.download(self.root, str(uuid4()), self.root / "outside")

    def test_path_names(self):
        for name in ("../escape", "/absolute", "CON", "x.key", ".hidden", "a:b"):
            with self.subTest(name=name), self.assertRaises(Fault):
                relative(name)

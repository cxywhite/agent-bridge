from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from agent_bridge.transports import transfers
from agent_bridge.transports.progress import Progress, confirmed
from agent_bridge import diagnostics
from argparse import Namespace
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

    def test_progress_resume_and_stale_status(self):
        plan = transfers.plan(self.root, self.source)
        tid = plan["transfer_id"]
        meter = Progress(tid)
        folder = self.root / "transfers" / tid
        meter.bind(folder, plan["manifest"])
        meter.enter("transfer_ack")
        wire = transfers.DataClient.__new__(transfers.DataClient)
        wire.process = type("Process", (), dict(stdin=None, stdout=None))
        sent = []
        def send(_, request):
            sent.append(self.call(request))
        with patch.object(transfers, "write_frame", send), patch.object(
                transfers, "read_frame", lambda _: sent.pop()):
            result = transfers.upload(self.root, plan, transport=wire, pause_after=1, progress=meter)
            self.assertEqual(result["status"], "paused")
            self.assertEqual(meter.report(final=True)["sent_bytes"], CHUNK)
            args = Namespace(action="transfer-status", transfer_id=tid)
            with patch.object(transfers, "DataClient", side_effect=EOFError):
                with self.assertRaises(EOFError) as caught:
                    transfers.tracked(self.root, args)
            row = diagnostics.describe(caught.exception, args.action)
            self.assertEqual(row["transfer_id"], tid)
            self.assertTrue(row["progress"]["cached"] and row["progress"]["stale"])
            self.assertEqual(row["progress"]["confirmed_bytes"], CHUNK)
            self.assertFalse(row["progress"]["verified"])
            resumed = Progress(tid)
            resumed.bind(folder, plan["manifest"])
            transfers.upload(self.root, plan, transport=wire, progress=resumed)
            final = resumed.report(final=True)
            self.assertTrue(final["verified"])
            self.assertEqual(final["confirmed_bytes"], len(self.payload))
            self.assertEqual(final["new_confirmed_bytes"], 11)
            self.assertEqual(final["sent_bytes"], 11)
            self.assertIsNone(final["remote_readback_seconds"])
            self.assertNotIn("progress", read_json(folder / "receipt.json"))

    def test_receiving_must_match_exact_plan(self):
        plan = transfers.plan(self.root, self.source)
        state = self.call(dict(action="begin", transfer_id=plan["transfer_id"], manifest=plan["manifest"]))
        for bad in (dict(offsets=[True]), dict(offsets=[]), dict(offsets=[-1]), dict(offsets=[CHUNK+12]),
                    dict(manifest_sha256="a"*64), dict(transfer_id=str(uuid4())), dict(status="verified")):
            with self.assertRaises(Fault):
                confirmed(dict(state, **bad), plan["transfer_id"], plan["manifest"])

    def test_lost_commit_reply_recovered_without_chunk_replay(self):
        plan = transfers.plan(self.root, self.source)
        actions = []
        def drop(request):
            actions.append(request["action"])
            result = self.call(request)
            if request["action"] == "commit":
                raise EOFError()
            return result
        with patch.object(transfers, "DataClient") as client:
            client.call.side_effect = drop
            with self.assertRaises(EOFError):
                transfers.upload(self.root, plan, transport=client)
            actions.clear()
            receipt = transfers.upload(self.root, plan, transport=client)
        self.assertEqual(actions, ["begin"])
        self.assertEqual(read_json(self.root / "transfers" / plan["transfer_id"] / "receipt.json"), receipt)

    def test_changed_source_cannot_resume(self):
        plan = transfers.plan(self.root, self.source)
        transfers.upload(self.root, plan, transport=self, pause_after=1)
        with patch.object(transfers, "file_hash", return_value="f"*64):
            with self.assertRaisesRegex(Fault, "source_changed"):
                transfers.upload(self.root, plan, transport=self)
        self.assertEqual(self.call(dict(action="status", transfer_id=plan["transfer_id"]))["offsets"], [CHUNK])

    def test_unacknowledged_write_and_throttle(self):
        plan = transfers.plan(self.root, self.source)
        events = []
        meter = Progress(plan["transfer_id"], events.append)
        meter.bind(self.root / "transfers" / plan["transfer_id"], plan["manifest"])
        wire = transfers.DataClient.__new__(transfers.DataClient)
        wire.process = type("Process", (), dict(stdin=None, stdout=None))
        with patch.object(transfers, "write_frame"), patch.object(transfers, "read_frame", side_effect=EOFError):
            with self.assertRaises(EOFError):
                wire.call({}, progress=meter, size=20)
        meter.report()
        meter.report()
        self.assertEqual(len(events), 1)
        self.assertEqual(meter.sent, 20)
        self.assertIsNone(meter.offset)

    def test_path_names(self):
        for name in ("../escape", "/absolute", "CON", "x.key", ".hidden", "a:b"):
            with self.subTest(name=name), self.assertRaises(Fault):
                relative(name)

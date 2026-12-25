"""Synthetic weight bytes and CPU arithmetic only. No access to mounted data or CUDA."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

from agent_bridge.protocol.core import Fault, digest, encoded
from agent_bridge.scheduler import attempts, ouro
from support import fixture
from test_planning import job


def sample():
    return {"a": dict(dtype="BF16", shape=[2, 2], data_offsets=[0, 8]),
            "b": dict(dtype="BF16", shape=[1], data_offsets=[8, 10])}


def image(header):
    raw = encoded(header)
    raw += b" " * (-len(raw) % 8)
    return len(raw).to_bytes(8, "little") + raw + bytes(range(10))


class OuroTests(TestCase):
    def test_coalesced_transfers_preserve_offsets_device_and_content(self):
        # Model header order may differ from physical order. Simulate BF16 with byte pairs.
        raw = bytes(i % 251 for i in range(1024))
        copies = []
        class Block:
            def __init__(inner, data):
                inner.data = data

            def to(inner, device):
                copies.append((device,len(inner.data)))
                inner.device = device
                return inner

            def narrow(inner, dim, start, size):
                self.assertEqual(dim,0)
                part = inner.data[2*start:2*(start+size)]
                return Mock(view=lambda *shape: (inner.device,part,shape))
        torch = Mock(frombuffer=lambda buffer,dtype,offset,count: Block(buffer[offset:offset+2*count]))
        spans = {"model.layers.12.x": (512,768,(128,)), "model.embed_tokens.weight": (0,256,(8,16)),
                 "model.layers.0.x": (256,512,(128,)), "lm_head.weight": (768,1024,(4,32))}
        mark = Mock()
        for count in (1,2):
            copies.clear()
            mark.reset_mock()
            devices = ["a","b"][:count]
            result = ouro.copy_weights(raw, spans, devices, torch, mark)
            self.assertEqual(copies, [(d,1024//count) for d in devices])
            self.assertEqual(mark.call_count,count)
            for key,(lo,hi,shape) in spans.items():
                self.assertEqual(result[key],(devices[ouro.stage(key,count)],raw[lo:hi],shape))

    def test_transfer_limits_and_full_synthetic_layout(self):
        from math import prod
        spans = {"bias": (0,2,(1,)), "norm": (2,258,(128,)), "other": (260,516,(128,))}
        self.assertEqual(len(list(ouro.transfer_groups(spans,1))),3)
        spans, cursor = {}, 0
        for key,shape in sorted(ouro.layout().items()):
            end = cursor + prod(shape)*2
            spans[key] = (cursor,end,shape)
            cursor = end
        for count in (1,2):
            groups = list(ouro.transfer_groups(spans,count))
            self.assertLess(len(groups),len(spans))
            self.assertEqual(sum(b-a for _,a,b,_ in groups),cursor)
            restored = {}
            for rank,lo,hi,group in groups:
                self.assertTrue(hi-lo <= 128*ouro.gpu.MIB or len(group)==1)
                for key,offset,size,shape in group:
                    self.assertEqual(ouro.stage(key,count),rank)
                    self.assertEqual(offset*2 % 256,0)
                    restored[key] = (lo+offset*2,lo+(offset+size)*2,shape)
            self.assertEqual(restored,spans)

    def test_native_teardown_is_bounded_and_requires_single_thread(self):
        metrics = {}
        with patch.object(ouro.linux_worker, "single_threaded", side_effect=[False, True]):
            ouro._settle_worker(metrics)
        self.assertEqual(metrics["thread_rechecks"],1)
        with patch.object(ouro.linux_worker, "single_threaded", return_value=False), \
                patch.object(ouro.time, "sleep") as pause:
            with self.assertRaisesRegex(Fault, "worker_still_active"):
                ouro._settle_worker({})
            self.assertEqual(pause.call_count,40)

    def test_ordered_pipeline_and_pressure_abort(self):
        from io import BytesIO
        from hashlib import sha256
        import threading
        data = b"abcdefghijk"
        read_second = threading.Event()
        owner = threading.get_ident()
        checksum = sha256()
        class Digest:
            def update(inner, part):
                self.assertNotEqual(owner, threading.get_ident())
                self.assertTrue(read_second.wait(2))
                checksum.update(part)
        class Stream(BytesIO):
            def readinto(inner, part):
                if inner.tell():
                    read_second.set()
                return super().readinto(part[:3])
        stats, image = {}, bytearray(len(data))
        ouro._read_body(Stream(data), image, Digest(), stats, lambda: True)
        self.assertEqual((stats["chunks"], image, checksum.digest()), (4, data, sha256(data).digest()))
        for name in ("read_ms","pipeline_ms","hash_ms","hash_cpu_ms","hash_wait_ms"):
            self.assertGreaterEqual(stats[name], 0)
        with self.assertRaisesRegex(Fault, "host_capacity"):
            ouro._read_body(BytesIO(data), image, checksum, {}, lambda: False)
        with self.assertRaisesRegex(Fault, "truncated"):
            ouro._read_body(BytesIO(b""), image, checksum, {}, None)
        with self.assertRaisesRegex(ValueError, "checksum"):
            ouro._read_body(BytesIO(data), image, Mock(update=Mock(side_effect=ValueError("checksum"))), {}, None)
        self.assertFalse(any(t.name.startswith("ouro-hash") for t in threading.enumerate()))

    def setUp(self):
        self.root = fixture()
        self.path = self.root / "model.safetensors"
        self.shapes = {"a": [2, 2], "b": [1]}

    def test_single_ram_copy_and_hash_recheck(self):
        raw = image(sample())
        with self.path.open("xb") as stream:
            stream.write(raw)
        stats = {}
        body, rows = ouro.load_image(self.path, len(raw), digest(raw), self.shapes, timings=stats)
        self.assertEqual((stats["body_bytes"], stats["chunks"]), (10, 1))
        self.assertGreaterEqual(stats["allocation_ms"], 0)
        self.assertGreaterEqual(stats["header_ms"], 0)
        self.assertEqual(body, bytes(range(10)))
        self.assertEqual(rows["b"], (8, 10, (1,)))
        from agent_bridge.scheduler import inventory
        from agent_bridge.protocol.core import new_bytes
        new_bytes(self.root/"config.json",b"{}")
        row = inventory.scan(self.root,headers=True,scope="fixture")
        loader = inventory.Loader(self.root,row["preparation"],lambda:"fixture")
        loaded = ouro.load_image(self.path,len(raw),digest(raw),self.shapes,loader=loader)
        self.assertEqual(loaded,(body,rows))
        with self.assertRaisesRegex(Fault,"model_changed"):
            ouro.load_image(self.path,len(raw),"b"*64,self.shapes,loader=loader)
        with self.assertRaisesRegex(Fault, "model_changed"):
            ouro.load_image(self.path, len(raw), "a"*64, self.shapes)
        with self.assertRaisesRegex(Fault, "model_size"):
            ouro.load_image(self.path, len(raw)+1, digest(raw), self.shapes)

    def test_bad_layout_offsets_dtype_and_keys(self):
        for patch_row in (dict(shape=[True]), dict(data_offsets=[6,8]), dict(data_offsets=[9,11]),
                          dict(data_offsets=[8,10.0]), dict(dtype="F16"), dict(extra="bad")):
            header = sample()
            header["b"].update(patch_row)
            with self.assertRaises(Fault):
                ouro.decode(header, 10, self.shapes)
        with self.assertRaisesRegex(Fault, "model_keys"):
            ouro.decode(dict(sample(), unexpected={}), 10, self.shapes)
        with self.assertRaisesRegex(Fault, "payload_size"):
            ouro.decode(sample(), 12, self.shapes)

    def test_truncated_header_and_excessive_sizes(self):
        for index, raw in enumerate((b"trunc", (8000000).to_bytes(8, "little")+b"test",
                                     (256).to_bytes(8, "little")+b"{}")):
            path = self.root / str(index)
            with path.open("xb") as stream:
                stream.write(raw)
            with self.assertRaisesRegex(Fault, "model_header"):
                ouro.load_image(path, len(raw), digest(raw), self.shapes)

    def test_single_and_dual_rank_dataflow(self):
        self.assertEqual(len(ouro.layout()), 269)
        values = []
        for count in (1, 2):
            steps, transfers, first, gates = [], [], [], []
            position = [0]
            def transfer(value, rank):
                transfers.append(rank)
                position[0] = rank
                return value
            def block(value, layer, rank):
                self.assertEqual(position[0], rank)
                name = f"model.layers.{layer}.self_attn.q_proj.weight"
                self.assertEqual(ouro.stage(name, count), rank)
                steps.append(layer)
                return (37 * value + layer) % 65521
            def done(value):
                self.assertEqual(position[0], count-1)
                gates.append(value)
                return value + 1
            value = ouro.forward(1, count, block, transfer, first.append, done)
            self.assertEqual(steps, list(range(24))*4)
            self.assertEqual(transfers, [] if count == 1 else [1,0,1,0,1,0,1])
            self.assertEqual(first, list(range(count)))
            self.assertEqual(len(gates), 4)
            values.append((value, gates))
        self.assertEqual(values[0], values[1])

    def test_registration_is_a_fixed_template(self):
        pins = ouro.Pins(self.path, 2869336434, "a"*64, "b"*64, "c"*64, "torch-test")
        template = dict(job(0), task=ouro.TASK, requires=dict(ouro.BUDGET),
                        versions=ouro.versions(pins))
        def build(task, cards):
            registration = attempts.Registration(attempts.checksum(task), cards)
            return ouro.handler(task, registration, pins, lambda j: True,
                                lambda j: frozenset(), lambda req: False)
        h = build(template, 2)
        self.assertTrue(h.guarded)
        with self.assertRaisesRegex(Fault, "host_capacity"):
            with h.prepare(template):
                self.fail("must not prepare")
        for field in ("model", "dataset", "environment", "code"):
            task = deepcopy(template)
            task["versions"][field] = "changed"
            with self.assertRaisesRegex(Fault, "unregistered"):
                build(task, 1)
        with self.assertRaises(Fault):
            build(dict(template, params=dict(seed=0, extra=7)), 1)
        with self.assertRaises(Fault):
            build(template, 3)

    def test_cuda_mismatch_before_loading_weights(self):
        driver = Mock()
        driver.cuInit.return_value = driver.cuDeviceGetCount.return_value = 0
        with patch("ctypes.CDLL", return_value=driver):
            with self.assertRaisesRegex(Fault, "group_mismatch"):
                ouro.verify_cuda(("card",))
        driver.cuDeviceGet.assert_not_called()

    def test_prediction_requires_reviewed_tokens_and_distinct_profile(self):
        self.assertEqual(ouro.checked_prediction(ouro.IDS, 9, b"output", digest(b"output")), 9)
        with self.assertRaisesRegex(Fault, "model_reference_mismatch"):
            ouro.checked_prediction(ouro.IDS, 9, b"other", digest(b"output"))
        for ids in ([], [True], [0] * 33, [-1], [ouro.VOCAB], ["12"], "text"):
            with self.assertRaises(Fault):
                ouro.token_params(ids)
        pins = ouro.Pins(self.path, 2869336434, "a"*64, "b"*64, "c"*64, "trial")
        task = dict(job(0), task=ouro.PREDICT, params=ouro.token_params([1, 7]),
                    versions=ouro.versions(pins, predict=True), requires=dict(ouro.BUDGET))
        registration = attempts.Registration(attempts.checksum(task))
        def build(ids):
            return ouro.handler(task, registration, pins, lambda _: True,
                                lambda _: frozenset(), lambda _: False, input_ids=ids)
        self.assertTrue(build([1, 7]).guarded)
        with self.assertRaisesRegex(Fault, "unregistered"):
            build([7, 1])
        for token in (False, -1, ouro.VOCAB):
            with self.assertRaisesRegex(Fault, "invalid_model_prediction"):
                ouro.prediction_digest(task, token)

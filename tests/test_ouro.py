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
    def setUp(self):
        self.root = fixture()
        self.path = self.root / "model.safetensors"
        self.shapes = {"a": [2, 2], "b": [1]}

    def test_single_ram_copy_and_hash_recheck(self):
        raw = image(sample())
        with self.path.open("xb") as stream:
            stream.write(raw)
        body, rows = ouro.load_image(self.path, len(raw), digest(raw), self.shapes)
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

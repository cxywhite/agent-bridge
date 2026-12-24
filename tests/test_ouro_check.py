"""Fixed synthetic header summaries. Never open a mounted file."""
from math import prod
from unittest import TestCase
from unittest.mock import patch

from agent_bridge import cli, gpu
from agent_bridge.protocol.core import Fault, digest, encoded, new_json
from agent_bridge.scheduler import dispatch, ouro, ouro_check
from support import fixture


def response(packet):
    layout = ouro.layout()
    return dict(schema="bridge-ouro-header/1", target="east", node="a", **packet,
                tensors=len(layout), read_bytes=31096, shape=digest(encoded(layout)),
                size=31096+2*sum(prod(dims) for dims in layout.values()), header_sha256="a"*64,
                gpu=False, submitted=False, persistent=False)


class HeaderTests(TestCase):
    def test_metadata_only_on_pinned_route(self):
        compile(dispatch.SETUP + ouro_check.PROBE, "<header-check>", "exec")
        registry = fixture() / "registry.json"
        new_json(registry, {})
        args = cli.parser().parse_args(["--target", "east", "gpu-ouro-header", "--collection", "models"])
        def call(cfg, cid, verb, packet):
            self.assertEqual((cid, verb, set(packet)), ("pinned", "ouro-header", {"collection", "nonce"}))
            return response(packet)
        def check(args, reg, argv):
            self.assertEqual(args.action, "check")
            return dict(target="east", network=False)
        config = dict(node="a", target="east")
        with patch.object(dispatch, "endpoint", return_value=(config, "pinned")), \
                patch.object(dispatch, "exchange", side_effect=call) as exchange:
            row = gpu.run(args, registry, check, cli.parser)
            self.assertEqual(row["tensors"], 269)
            self.assertFalse(row["gpu"] or row["submitted"] or row["weights_verified"] or row["runnable"])
            self.assertTrue(row["layout_verified"])
            args.collection = "../other"
            with self.assertRaises(Fault):
                gpu.run(args, registry, check, cli.parser)
            exchange.assert_called_once()

    def test_changed_layout_or_binding(self):
        config = dict(node="a", target="east")
        packet = dict(nonce="a"*32, collection="models")
        row = response(packet)
        for change in (dict(target="west"), dict(read_bytes=2049), dict(nonce="b"*32),
                       dict(collection="other"), dict(tensors=270), dict(size=2**62),
                       dict(shape="b"*64), dict(persistent=True), dict(weights_verified=True)):
            with self.assertRaises(Fault):
                ouro_check.verify(dict(row, **change), config, packet)

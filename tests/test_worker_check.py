"""Synthetic worker check responses only. No contacts or native processes."""
from unittest import TestCase
from unittest.mock import patch

from agent_bridge import cli, gpu
from agent_bridge.protocol.core import Fault, digest, new_json
from agent_bridge.scheduler import dispatch, worker_check
from support import fixture


def response(nonce):
    proof = digest(("bridge-worker-check/1/" + nonce).encode())
    rows = [dict(code=code, held=2, released=2, peak_kib=16384,
                 proof=proof if code == 0 else "", cpu_us=1200) for code in (0, 17, -14)]
    return dict(schema="bridge-worker-check/1", target="east", node="a", results=rows,
                free_mib=1000, elapsed_us=180000, gpu=False, submitted=False, persistent=False)


class WorkerCheckTests(TestCase):
    def test_bound_cli_and_fresh_proof(self):
        compile(dispatch.SETUP + worker_check.PROBE, "<linux-check>", "exec")
        registry = fixture() / "registry.json"
        new_json(registry, {})
        args = cli.parser().parse_args(["--target", "east", "gpu-worker-check"])
        def call(cfg, cid, verb, packet):
            self.assertEqual((cid, verb, set(packet)), ("pinned", "worker-check", {"nonce"}))
            return response(packet["nonce"])
        def check(args, reg, argv):
            self.assertEqual(args.action, "check")
            return dict(target="east", network=False)
        with patch.object(dispatch, "endpoint", return_value=({"node":"a"}, "pinned")), \
                patch.object(dispatch, "exchange", side_effect=call) as exchange:
            row = gpu.run(args, registry, check, cli.parser)
            self.assertEqual(row["exit_codes"], [0, 17, -14])
            self.assertFalse(row["gpu"] or row["submitted"] or row["persistent"])
            self.assertEqual(row["child_cpu_us"], 3600)
            exchange.assert_called_once()
        with patch.object(dispatch, "endpoint", return_value=({"node":"a"}, "pinned")), \
                patch.object(dispatch, "exchange", side_effect=TimeoutError()) as exchange:
            with self.assertRaisesRegex(Fault, "unconfirmed"):
                gpu.run(args, registry, check, cli.parser)
            exchange.assert_called_once()

    def test_reject_wrong_target_replay_and_failed_release(self):
        for field, value in (("target", "west"), ("node", "b"), ("submitted", True), ("gpu", 0),
                             ("results", []), ("persistent", True)):
            with self.assertRaises(Fault):
                worker_check.verify(dict(response("a"), **{field:value}), "east", "a", "a")
        with self.assertRaises(Fault):
            worker_check.verify(response("a"), "east", "a", "b")
        for key, value in (("code", False), ("held", 1), ("released", 1), ("peak_kib", 131073)):
            row = response("a")
            row["results"][0][key] = value
            with self.assertRaises(Fault):
                worker_check.verify(row, "east", "a", "a")

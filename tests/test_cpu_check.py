"""Synthetic CPU reference and bounded file reads. No framework imports."""
from contextlib import nullcontext
import math
from unittest import TestCase
from unittest.mock import Mock

from agent_bridge.protocol.core import encoded, Fault
from agent_bridge.scheduler import cpu_check, inventory


class CpuCheckTests(TestCase):
    def test_scalar_reference_and_mismatch(self):
        raw = b"\x80\x3f" * (4096*4)
        rows = [[1/math.sqrt(1.000001)]*4096 for _ in range(4)]
        self.assertEqual(len(cpu_check.validate(raw,rows)),64)
        rows[-1][-1] = 0
        with self.assertRaisesRegex(Fault, "embedding_mismatch"):
            cpu_check.validate(raw,rows)
        with self.assertRaisesRegex(Fault, "embedding_values"):
            cpu_check.validate(bytes(len(raw)),rows)

    def test_read_four_rows_only(self):
        key = "model.embed_tokens.weight"
        size = 248320*4096*2
        header = encoded({key:dict(shape=[248320,4096],dtype="BF16",data_offsets=[0,size])})
        prefix = len(header).to_bytes(8,"little")
        file = Mock()
        file.read.side_effect = [prefix, header]+[bytes(8192)]*4
        loader = Mock()
        loader.prepared = dict(files={"w":dict(size=size+8+len(header))})
        loader.open.return_value = nullcontext(file)
        reader = inventory.Reader()
        self.assertEqual(len(cpu_check.read_rows(loader,{key:"w"},reader)),32768)
        self.assertEqual(reader.used,32768+len(header)+8)
        self.assertEqual(loader.verify.call_count,2)
        file.read.side_effect = [prefix,header]
        with self.assertRaisesRegex(Fault,"inventory_read_limit"):
            cpu_check.read_rows(loader,{key:"w"},inventory.Reader(128))
        with self.assertRaisesRegex(Fault,"embedding_index"):
            cpu_check.read_rows(loader,{key:"w","a."+key:"w"},reader)

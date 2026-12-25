"""Bounded CPU check for Qwen3.5-9B embeddings. Never load model or remote Python code."""
import hashlib
import math
import struct
import sys

from agent_bridge.protocol.core import need, strict_json_loads

ROWS = (0, 42, 314, 152)
WIDTH = 4096


def read_rows(loader, index, reader):
    """Use a previously header-checked inventory and its bound Loader."""
    loader.verify(reader)
    need(type(index) is dict, "embedding_index")
    names = [k for k in index if type(k) is str and k.endswith(".embed_tokens.weight")]
    need(len(names) == 1, "embedding_index")
    name = index[names[0]]
    need(type(name) is str and name in loader.prepared["files"], "embedding_shard")
    with loader.open(name) as stream:
        def read(n):
            need(reader.remaining >= n, "inventory_read_limit")
            data = stream.read(n)
            need(len(data) == n, "embedding_short_read")
            reader.used += n
            reader.remaining -= n
            return data
        size = int.from_bytes(read(8), "little")
        need(2 <= size <= 1048576, "embedding_header")
        header = strict_json_loads(read(size))
        entry = header[names[0]]
        start, end = entry["data_offsets"]
        need(entry["dtype"] == "BF16" and entry["shape"] == [248320, WIDTH]
             and type(start) is type(end) is int and start >= 0
             and end-start == 248320*WIDTH*2
             and size+8+end <= loader.prepared["files"][name]["size"], "embedding_layout")
        parts = []
        for i in ROWS:
            stream.seek(8+size+start+i*WIDTH*2)
            parts.append(read(WIDTH*2))
    loader.verify(reader)
    return bytearray(b"".join(parts))


def validate(raw, output):
    """Check all coordinates against an independent scalar BF16 + RMS calculation."""
    need(len(raw) == len(ROWS)*WIDTH*2 and len(output) == len(ROWS), "embedding_length")
    encoded = bytearray()
    for i, values in enumerate(output):
        need(len(values) == WIDTH, "embedding_length")
        data = raw[i*WIDTH*2:(i+1)*WIDTH*2]
        vector = [struct.unpack("<f", b"\0\0"+pair)[0] for pair, in struct.iter_unpack("<2s", data)]
        need(all(math.isfinite(x) for x in vector) and any(vector), "embedding_values")
        scale = math.sqrt(math.fsum(x*x for x in vector)/WIDTH+1e-6)
        for x, y in zip(vector, values):
            need(math.isclose(x/scale, y, rel_tol=1e-5, abs_tol=1e-6), "embedding_mismatch")
            encoded.extend(struct.pack("<f", y))
    return hashlib.sha256(encoded).hexdigest()


def check(raw, torch):
    need(sys.byteorder == "little" and not torch.cuda.is_initialized(), "cpu_only")
    with torch.inference_mode():
        rows = torch.frombuffer(raw, dtype=torch.bfloat16).view(len(ROWS), WIDTH)
        ids = torch.arange(len(ROWS), device="cpu")
        values = torch.nn.functional.embedding(ids, rows).float()
        result = torch.nn.functional.rms_norm(values, (WIDTH,), eps=1e-6)
        need(result.device.type == "cpu" and not torch.cuda.is_initialized(), "cpu_only")
        return validate(raw, result.tolist())

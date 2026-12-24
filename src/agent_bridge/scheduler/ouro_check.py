"""Bounded metadata-only verification of the fixed Ouro safetensors layout."""
import math
import subprocess
from uuid import uuid4

from .. import gpu
from ..protocol.core import Fault, digest, encoded, need
from ..protocol.message_v2 import exact
from . import dispatch, ouro, planning

COLLECTIONS = ("models", "loop_transformer_model")

PROBE = r'''
import math
from agent_bridge.protocol.core import safe_path, strict_json_loads
assert manifest['schema']=='bridge-live-pool/1' and req['verb']=='ouro-header'
params=req['packet']
assert set(params)=={'collection','nonce'} and re.fullmatch('[0-9a-f]{32}',params['nonce'])
assert params['collection'] in ('models','loop_transformer_model')
root=Path('/root/share')
path=safe_path(root/params['collection']/'Ouro-1.4B'/'model.safetensors')
mounts={Path(line.split()[4]) for line in Path('/proc/self/mountinfo').read_text().splitlines()}
assert root in mounts and not any(root in p.parents and (p==path or p in path.parents) for p in mounts)
info=path.lstat()
assert stat.S_ISREG(info.st_mode) and info.st_nlink==1
with path.open('rb',buffering=0) as stream:
 assert os.path.samestat(info,os.fstat(stream.fileno()))
 prefix=stream.read(8)
 n=int.from_bytes(prefix,'little')
 assert len(prefix)==8 and 0<n<=131072 and n%8==0 and 8+n<info.st_size
 raw=stream.read(n)
 assert len(raw)==n
 end=os.fstat(stream.fileno())
 assert end.st_size==info.st_size and end.st_mtime_ns==info.st_mtime_ns
header=strict_json_loads(raw)
assert type(header) is dict
shape={}
spans=[]
for key,row in header.items():
 if key=='__metadata__':continue
 assert type(row) is dict and set(row)=={'shape','dtype','data_offsets'} and row['dtype']=='BF16'
 dims=row['shape']
 assert type(dims) is list and 1<=len(dims)<=2 and all(type(v) is int and 1<=v<=65536 for v in dims)
 lo,hi=row['data_offsets']
 assert type(lo) is type(hi) is int and hi-lo==math.prod(dims)*2
 spans.append((lo,hi))
 shape[key]=dims
offset=0
for lo,hi in sorted(spans):
 assert lo==offset
 offset=hi
assert offset+8+n==info.st_size
result=dict(schema='bridge-ouro-header/1',target=manifest['target'],node=manifest['node'],
            nonce=params['nonce'],collection=params['collection'],shape=sha(encoded(shape)),
            tensors=len(shape),size=info.st_size,read_bytes=n+8,header_sha256=sha(prefix+raw),
            gpu=False,submitted=False,persistent=False)
sys.stdout.buffer.write(encoded(result)+b'\n')
'''


def verify(row, config, packet):
    exact(row, {"schema", "target", "node", "nonce", "collection", "shape", "tensors", "size",
                "read_bytes", "header_sha256", "gpu", "submitted", "persistent"}, "invalid_header_response")
    need(row["schema"] == "bridge-ouro-header/1" and row["target"] == config["target"]
         and row["node"] == config["node"] and row["collection"] == packet["collection"]
         and row["nonce"] == packet["nonce"] and row["gpu"] is row["submitted"] is row["persistent"] is False,
         "header_binding_changed")
    layout = ouro.layout()
    planning.integer(row["read_bytes"], 16, ouro.MAX_HEADER+8)
    planning.integer(row["size"], 1, 2**63-1)
    planning.integer(row["tensors"], len(layout), len(layout))
    need(row["read_bytes"] % 8 == 0 and row["size"] == row["read_bytes"] + 2*sum(
        math.prod(dims) for dims in layout.values()) and digest(encoded(layout)) == row["shape"],
        "model_layout_changed")
    ouro.linux_worker.fingerprint(row["header_sha256"])
    return dict(schema=row["schema"], target=row["target"], tensors=len(layout),
                read_bytes=row["read_bytes"], size=row["size"], header_sha256=row["header_sha256"],
                layout_verified=True, weights_verified=False, gpu=False, submitted=False, runnable=False)


def run(args, registry, route, parser):
    target = gpu.label(args.target)
    need(args.state is None and args.collection in COLLECTIONS and registry is not None
         and registry.is_file(), "invalid_header_request")
    command = ["--target", target, "check"]
    check = route(parser().parse_args(command), registry, command)
    need(check["target"] == target and check["network"] is False, "header_binding_changed")
    config, cid = dispatch.endpoint(registry.parent / "gpu-live", target, registry)
    packet = dict(collection=args.collection, nonce=uuid4().hex)
    try:
        row = dispatch.exchange(config, cid, "ouro-header", packet)
    except (OSError, ValueError, subprocess.SubprocessError, Fault) as exc:
        raise Fault("model_header_unconfirmed") from exc
    return verify(row, config, packet)

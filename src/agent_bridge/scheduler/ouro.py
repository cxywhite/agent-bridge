"""Opt-in Ouro-1.4B verification and bounded next-token inference."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import hashlib
import math
import os
from pathlib import Path
import stat
import time
from uuid import UUID

from .. import gpu
from ..protocol.core import Fault, digest, encoded, need, safe_path, strict_json_loads
from . import inventory, linux_worker, live

TASK = "ouro-forward-check"
PREDICT = "ouro-next-token"
BUDGET = dict(min_free_mib=8192, memory_mib=4096, cpu_cores=1, runtime_seconds=45)
IDS = (0, 42, 314, 152)
LAYERS = 24
LOOPS = 4
HIDDEN = 2048
VOCAB = 49152
FFN = 5632
MAX_HEADER = 128 * 1024


@dataclass(frozen=True)
class Pins:
    weights: Path
    size: int
    sha256: str
    logits_sha256: str
    driver_sha256: str
    torch_version: str


def versions(pins, *, predict=False):
    environment = digest(encoded([pins.torch_version, pins.driver_sha256]))
    return dict(code="ouro-next-1" if predict else "ouro-fixed-1",
                dataset="reviewed-ids-1" if predict else "fixed-ids-1", environment=environment,
                model=pins.sha256)


def layout():
    shape = {"model.embed_tokens.weight": [VOCAB, HIDDEN], "lm_head.weight": [VOCAB, HIDDEN],
             "model.norm.weight": [HIDDEN], "model.early_exit_gate.weight": [1, HIDDEN],
             "model.early_exit_gate.bias": [1]}
    for layer in range(LAYERS):
        name = f"model.layers.{layer}."
        for key in ("input_layernorm", "input_layernorm_2", "post_attention_layernorm",
                    "post_attention_layernorm_2"):
            shape[name + key + ".weight"] = [HIDDEN]
        for proj in "qkvo":
            shape[name + f"self_attn.{proj}_proj.weight"] = [HIDDEN, HIDDEN]
        for proj in ("gate", "up", "down"):
            shape[name + f"mlp.{proj}_proj.weight"] = ([HIDDEN, FFN] if proj == "down"
                                                        else [FFN, HIDDEN])
    return shape


def decode(header, size, shapes):
    """Validate the complete dense BF16 layout before exposing buffer offsets."""
    need(type(header) is dict and set(header) - {"__metadata__"} == set(shapes), "model_keys")
    spans = []
    for key, shape in shapes.items():
        row = header[key]
        need(type(row) is dict and set(row) == {"dtype", "shape", "data_offsets"}
             and row["dtype"] == "BF16" and row["shape"] == shape
             and all(type(n) is int for n in row["shape"]), "model_shape")
        pair = row["data_offsets"]
        need(type(pair) is list and len(pair) == 2 and all(type(x) is int for x in pair)
             and pair[1] - pair[0] == 2 * math.prod(shape), "model_offsets")
        spans.append((pair[0], pair[1], key))
    cursor = 0
    for lo, hi, _ in sorted(spans):
        need(lo == cursor and hi <= size, "model_offsets")
        cursor = hi
    need(cursor == size, "model_payload_size")
    return {key: (lo, hi, tuple(shapes[key])) for lo, hi, key in spans}


def _disk_read():
    try:
        with open("/proc/self/io", encoding="ascii") as stream:
            return next(int(row.split()[1]) for row in stream if row.startswith("read_bytes:"))
    except (OSError, StopIteration, ValueError, IndexError):
        return None


def _settle_worker(metrics):
    """After join, Linux can still list a native thread during its final teardown."""
    started = time.perf_counter_ns()
    for retry in range(41):
        if linux_worker.single_threaded():
            metrics["thread_rechecks"] = retry
            metrics["thread_settle_ms"] = (time.perf_counter_ns()-started)/1e6
            return
        if retry < 40:
            time.sleep(.005)
    raise Fault("model_worker_still_active")


def _read_body(stream, image, hasher, metrics, capacity):
    """Overlap one in-order hash with the next disjoint read. Join before fork."""
    view = memoryview(image)
    read = wait = hashed = hash_cpu = offset = chunks = 0
    before = _disk_read()
    start = time.perf_counter_ns()
    check_at = start

    def update(part):
        tick, cpu = time.perf_counter_ns(), time.thread_time_ns()
        hasher.update(part)
        return time.perf_counter_ns()-tick, time.thread_time_ns()-cpu

    pending = None
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="ouro-hash") as worker:
        while offset < len(view):
            tick = time.perf_counter_ns()
            if capacity is not None and tick >= check_at:
                need(capacity() is True, "model_host_capacity")
                check_at = tick + 1_000_000_000
            tick = time.perf_counter_ns()
            got = stream.readinto(view[offset:offset+4*gpu.MIB])
            read += time.perf_counter_ns()-tick
            need(got and got > 0, "model_truncated")
            if pending is not None:
                tick = time.perf_counter_ns()
                wall, cpu = pending.result()
                wait += time.perf_counter_ns()-tick
                hashed += wall
                hash_cpu += cpu
            pending = worker.submit(update, view[offset:offset+got])
            offset += got
            chunks += 1
        tick = time.perf_counter_ns()
        wall, cpu = pending.result()
        wait += time.perf_counter_ns()-tick
    elapsed = time.perf_counter_ns()-start
    after = _disk_read()
    metrics.update(chunks=chunks, body_bytes=offset, pipeline_ms=elapsed/1e6,
                   read_ms=read/1e6, hash_ms=(hashed+wall)/1e6, hash_cpu_ms=(hash_cpu+cpu)/1e6,
                   hash_wait_ms=wait/1e6, storage_read_bytes=(
                       after-before if None not in (before, after) and after >= before else None))


def load_image(path, size, expected, shapes, *, loader=None, timings=None, capacity=None):
    """Use one bounded, owned RAM copy. Never import model code or unpickle data."""
    metrics = timings if timings is not None else {}
    started = time.perf_counter_ns()
    path = safe_path(path)
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_size == size, "model_size")
    if loader is not None:
        need(path.parent == loader.folder and list(loader.prepared["files"]) == [path.name],
             "model_preparation_scope")
        loader.verify()
    with (loader.open(path.name) if loader else path.open("rb", buffering=0)) as stream:
        need(os.path.samestat(info, os.fstat(stream.fileno())), "model_changed")
        prefix = stream.read(8)
        n = int.from_bytes(prefix, "little")
        need(len(prefix) == 8 and 0 < n <= MAX_HEADER and n % 8 == 0 and n+8 < size, "model_header")
        raw = stream.read(n)
        need(len(raw) == n, "model_header")
        body_size = size - 8 - n
        spans = decode(strict_json_loads(raw), body_size, shapes)
        hasher = hashlib.sha256(prefix + raw)
        tick = time.perf_counter_ns()
        metrics["header_ms"] = (tick-started)/1e6
        if capacity is not None:
            need(capacity() is True, "model_host_capacity")
        tick = time.perf_counter_ns()
        image = bytearray(body_size)
        metrics["allocation_ms"] = (time.perf_counter_ns()-tick)/1e6
        _read_body(stream, image, hasher, metrics, capacity)
        end = os.fstat(stream.fileno())
        need(not stream.read(1) and end.st_size == size and info.st_mtime_ns == end.st_mtime_ns
             and hasher.hexdigest() == expected, "model_changed")
    return image, spans


def stage(key, count):
    need(count in (1, 2), "invalid_stage_count")
    if count == 1 or key == "model.embed_tokens.weight":
        return 0
    if key.startswith("model.layers."):
        return int(key.split(".")[2]) // (LAYERS // 2)
    return 1


def transfer_groups(spans, count):
    """Adjacent BF16 tensors on one device can share a single GPU allocation."""
    group = []
    for key, (lo, hi, shape) in sorted(spans.items(), key=lambda item: item[1][0]):
        rank = stage(key, count)
        # Keep the alignment of fresh CUDA allocations. Never pad, repack or split a tensor.
        if group and (rank != owner or lo != end or (lo-start) % 256 or hi-start > 128*gpu.MIB):
            yield owner, start, end, group
            group = []
        if not group:
            owner, start = rank, lo
        group.append((key, (lo-start)//2, (hi-lo)//2, shape))
        end = hi
    if group:
        yield owner, start, end, group


def copy_weights(image, spans, devices, torch, mark):
    weights, started = {}, set()
    for rank, start, end, group in transfer_groups(spans, len(devices)):
        host = torch.frombuffer(image, dtype=torch.bfloat16, offset=start, count=(end-start)//2)
        block = host.to(devices[rank])
        if rank not in started:
            mark(rank, "allocated")
            started.add(rank)
        for key, offset, size, shape in group:
            weights[key] = block.narrow(0, offset, size).view(*shape)
    return weights


def schedule(count):
    """Every loop starts on rank zero. Normalization and the exit gate live on the last rank."""
    need(count in (1, 2), "invalid_stage_count")
    for step in range(LOOPS):
        for layer in range(LAYERS):
            yield step, layer, layer // (LAYERS // count)


def forward(x, count, block, transfer, first_work, finish_loop):
    current = 0
    for step, index, rank in schedule(count):
        if rank != current:
            x = transfer(x, rank)
            current = rank
        x = block(x, index, rank)
        if step == 0 and index == rank * (LAYERS // count):
            first_work(rank)
        if index == LAYERS-1:
            x = finish_loop(x)
    return x


def verify_cuda(cards):
    import ctypes as c
    driver = c.CDLL(str(live.DRIVER))
    count = c.c_int()
    need(driver.cuInit(0) == 0 and driver.cuDeviceGetCount(c.byref(count)) == 0
         and count.value == len(cards), "cuda_group_mismatch")
    for rank, card in enumerate(cards):
        dev, identity = c.c_int(), (c.c_ubyte * 16)()
        need(driver.cuDeviceGet(c.byref(dev), rank) == 0
             and driver.cuDeviceGetUuid(c.byref(identity), dev) == 0
             and UUID(bytes=bytes(identity)) == UUID(card[4:]), "cuda_device_mismatch")


def token_params(ids):
    need(type(ids) is list and 1 <= len(ids) <= 32
         and all(type(i) is int and 0 <= i < VOCAB for i in ids), "invalid_model_tokens")
    return dict(seed=0, **{f"token{i}": value for i, value in enumerate(ids)})


def prediction_digest(job, token):
    need(job["task"] == PREDICT and type(token) is int and 0 <= token < VOCAB,
         "invalid_model_prediction")
    return digest(encoded([job, token]))


def checked_prediction(ids, token, scores, reference):
    need(type(token) is int and 0 <= token < VOCAB, "invalid_model_prediction")
    if tuple(ids) == IDS:
        need(digest(scores) == reference, "model_reference_mismatch")
    return token


def evaluate(prepared, cards, mark, *, ids=IDS, predict=False, reference=None):
    """One process, one or two cards, host-staged activations. No distributed listener."""
    image, spans, torch_version, driver, identity = prepared
    need(live.DRIVER.resolve(strict=True) == driver and driver_identity(driver) == identity,
         "changed_driver_file")
    mark(0, "import_start")
    import torch
    import torch.nn.functional as fn
    mark(0, "torch_loaded")
    need(torch.__version__ == torch_version and not torch.cuda.is_initialized(), "model_runtime")
    verify_cuda(cards)
    mark(0, "driver_verified")
    count = len(cards)
    need(torch.cuda.device_count() == count, "cuda_group_mismatch")
    torch.set_num_threads(1)
    torch.use_deterministic_algorithms(True)
    dtype = torch.bfloat16
    devices = [f"cuda:{i}" for i in range(count)]
    for i in range(count):
        with torch.cuda.device(i):
            free, total = torch.cuda.mem_get_info()
            need(torch.cuda.is_bf16_supported() and free >= BUDGET["min_free_mib"]*gpu.MIB,
                 "model_capacity_changed")
            torch.cuda.set_per_process_memory_fraction(5120*gpu.MIB/total, device=i)
            mark(i, "cuda_ready")
    constants = []
    with torch.inference_mode():
        weights = copy_weights(image, spans, devices, torch, mark)
        for i in range(count):
            torch.cuda.synchronize(i)
            mark(i, "weights_ready")
        for i, device in enumerate(devices):
            pos = torch.arange(len(ids), device=device, dtype=torch.float32)
            inv = 1.0 / (1_000_000.0 ** (torch.arange(0, 128, 2, device=device).float()/128))
            phase = torch.outer(pos, inv).repeat(1, 2)
            mask = torch.ones(len(ids), len(ids), dtype=torch.bool, device=device).triu(1)
            constants.append((phase.cos().to(dtype), phase.sin().to(dtype), mask))

        def norm(x, key):
            z = x.float()
            return weights[key] * (z * torch.rsqrt(z.square().mean(-1, keepdim=True)+1e-6)).to(dtype)

        entered = set()

        def block(x, index, rank):
            if rank not in entered:
                mark(rank, "block_entered")
                entered.add(rank)
            prefix = f"model.layers.{index}."
            cos, sin, mask = constants[rank]
            h = norm(x, prefix + "input_layernorm.weight")

            def projection(name):
                value = fn.linear(h, weights[prefix + f"self_attn.{name}_proj.weight"])
                y = value.view(len(ids), 16, 128).transpose(0, 1)
                if name == "v":
                    return y
                first, second = y.chunk(2, dim=-1)
                return y*cos + torch.cat((-second, first), dim=-1)*sin

            q, k, v = (projection(name) for name in "qkv")
            scores = (q @ k.transpose(-1, -2)) * (128**-0.5)
            attn = fn.softmax(scores.masked_fill(mask, float("-inf")), dim=-1, dtype=torch.float32)
            out = (attn.to(dtype) @ v).transpose(0, 1).contiguous().view(len(ids), HIDDEN)
            out = fn.linear(out, weights[prefix + "self_attn.o_proj.weight"])
            x = x + norm(out, prefix + "input_layernorm_2.weight")
            h = norm(x, prefix + "post_attention_layernorm.weight")
            up = fn.linear(h, weights[prefix + "mlp.up_proj.weight"])
            gate = fn.silu(fn.linear(h, weights[prefix + "mlp.gate_proj.weight"]))
            down = fn.linear(gate*up, weights[prefix + "mlp.down_proj.weight"])
            return x + norm(down, prefix + "post_attention_layernorm_2.weight")

        x = fn.embedding(torch.tensor(ids, device=devices[0], dtype=torch.long), weights["model.embed_tokens.weight"])

        def first_work(rank):
            torch.cuda.synchronize(rank)
            mark(rank, "first_work")
            mark(rank, "running")

        def finish_loop(value):
            value = norm(value, "model.norm.weight")
            score = fn.linear(value[-1:], weights["model.early_exit_gate.weight"],
                              weights["model.early_exit_gate.bias"])
            need(math.isfinite(score.item()), "model_gate_invalid")
            return value

        x = forward(x, count, block, lambda value, rank: value.cpu().to(devices[rank]),
                    first_work, finish_loop)
        result = fn.linear(x[-1:], weights["lm_head.weight"]).float().cpu()
        need(tuple(result.shape) == (1, VOCAB) and torch.isfinite(result).all().item(), "model_output")
        scores = bytes(result.contiguous().view(torch.uint8).flatten().tolist())
        if predict:
            return checked_prediction(ids, int(result.argmax().item()), scores, reference)
        return digest(scores)


def driver_identity(path):
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def handler(job, policy, pins, authorize, permitted, headroom, *, deadline=None, input_ids=None, scope=None,
            timings=None):
    """Only the trusted local registry can construct this inference handler."""
    policy.check(job)
    shapes = layout()
    body = 2 * sum(math.prod(shape) for shape in shapes.values())
    need(type(pins) is Pins and pins.weights.is_absolute() and pins.weights.name == "model.safetensors"
         and type(pins.size) is int and body+8 < pins.size <= body+8+MAX_HEADER
         and type(pins.torch_version) is str and 0 < len(pins.torch_version) <= 64, "invalid_model_pins")
    for value in (pins.sha256, pins.logits_sha256, pins.driver_sha256):
        linux_worker.fingerprint(value)
    predict = input_ids is not None
    params = token_params(input_ids) if predict else {"seed": 0}
    need(job["task"] == (PREDICT if predict else TASK) and job["requires"] == BUDGET and job["params"] == params
         and job["versions"] == versions(pins, predict=predict),
         "unregistered_model_workload")

    @contextmanager
    def prepare(current):
        metrics = timings if timings is not None else {}
        metrics.clear()
        started, cpu = time.perf_counter_ns(), time.process_time_ns()
        policy.check(current)
        need(authorize(current) is True and headroom(dict(BUDGET)) is True, "model_host_capacity")
        need(linux_worker.single_threaded(), "model_worker_not_isolated")
        driver = live.DRIVER.resolve(strict=True)
        need(driver.parent == live.DRIVER.parent, "unexpected_driver_path")
        identity = driver_identity(driver)
        tick = time.perf_counter_ns()
        live.check_file(driver, pins.driver_sha256)
        metrics["driver_ms"] = (time.perf_counter_ns()-tick)/1e6
        tick = time.perf_counter_ns()
        need(callable(scope), "model_preparation_scope")
        folder = pins.weights.parent
        row = inventory.scan(folder, headers=True, scope=scope())
        need("preparation" in row, "model_preparation_incomplete")
        loader = inventory.Loader(folder, row["preparation"], scope)
        metrics["inventory_ms"] = (time.perf_counter_ns()-tick)/1e6
        image, spans = load_image(pins.weights, pins.size, pins.sha256, shapes, loader=loader,
                                  timings=metrics, capacity=lambda: headroom(dict(BUDGET)))
        _settle_worker(metrics)
        need(authorize(current) is True and driver_identity(driver) == identity, "model_approval_changed")
        metrics.update(prepare_ms=(time.perf_counter_ns()-started)/1e6,
                       cpu_ms=(time.process_time_ns()-cpu)/1e6)
        yield (image, spans, pins.torch_version, driver, identity), loader

    def current_inputs(prepared):
        payload, loader = prepared
        loader.verify()
        return driver_identity(payload[3]) == payload[4]

    ids = tuple(input_ids) if predict else IDS
    def compute(prepared, cards, mark):
        return evaluate(prepared[0], cards, mark, ids=ids, predict=predict, reference=pins.logits_sha256)

    expected = (lambda token: prediction_digest(job, token)) if predict else pins.logits_sha256
    worker = linux_worker.handler(job, policy, authorize, permitted, prepare, compute, expected,
                                  deadline=deadline)
    return replace(worker, recheck=current_inputs)

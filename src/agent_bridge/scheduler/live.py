"""Single-node GPU Pool. Observation never reserves a device or starts a worker."""
import hashlib
import os
from pathlib import Path
import stat
import subprocess
import time
from uuid import UUID

from .. import gpu
from ..protocol.core import Fault, digest, encoded, need, safe_path, uid
from ..protocol.message_v2 import exact
from . import execution, planning, pool

SCHEMA = "bridge-live-pool/1"
TASK = "gpu-transfer-check"
VERSIONS = dict(code="transfer-1", environment="cuda-driver-1", dataset="synthetic-1", model="none")
BUDGET = dict(cpu_cores=1, memory_mib=1024, runtime_seconds=10, min_free_mib=2048)
DRIVER = Path("/usr/lib/x86_64-linux-gnu/libcuda.so.1")


def workload(job, target):
    planning.validate_job(job, {target})
    need(job["task"] == TASK and job["requires"] == BUDGET and job["versions"] == VERSIONS
         and set(job["params"]) == {"seed"} and job["params"]["seed"] < 2**31,
         "unregistered_pool_workload")


def check_file(path, pin):
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022
         and info.st_size <= 160 * gpu.MIB, "invalid_driver_file")
    hasher = hashlib.sha256()
    with path.open("rb") as f:
        need(os.path.samestat(os.fstat(f.fileno()), info), "changed_driver_file")
        for chunk in iter(lambda: f.read(gpu.MIB), b""):
            hasher.update(chunk)
    need(hasher.hexdigest() == pin, "driver_binding_changed")


def sample(manifest):
    check_file(Path(pool.SMI), manifest["smi_sha256"])
    snap = pool.read_snapshot()
    registry = manifest["devices"]
    actual = {d["uuid"]: d for d in snap["devices"]}
    need(not snap["errors"] and 0 < len(registry) == len(actual) <= 16
         and set(actual) == {g["uuid"] for g in registry}, "pool_inventory_changed")
    for entry in registry:
        d = actual[entry["uuid"]]
        need(gpu.GPU.fullmatch(d["uuid"]) and d["minor"] == entry["minor"]
             and d["total_bytes"] == entry["total_bytes"], "pool_device_changed")
        st = Path("/dev/nvidia" + str(d["minor"])).lstat()
        need(stat.S_ISCHR(st.st_mode) and os.major(st.st_rdev) == entry["major"]
             and os.minor(st.st_rdev) == d["minor"], "pool_device_node_changed")
    return snap


def authorization(base, manifest, job):
    # Only trusted maintenance can register this exact job in this release.
    # No CLI, incoming request, or change in occupancy creates an approval.
    if job is None:
        return 0
    target = manifest["target"]
    workload(job, target)
    path = safe_path(base / "approvals" / (uid(job["operation_id"]) + ".json"))
    if not path.exists():
        return 0
    st = path.lstat()
    need(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o077,
         "invalid_approval_file")
    grant = gpu.load(path, 4096)
    exact(grant, {"operation_id", "task_sha256", "release_sha256", "expires_at", "target"},
          "invalid_pool_approval")
    end = grant["expires_at"]
    need(grant["operation_id"] == job["operation_id"] and grant["target"] == target
         and grant["task_sha256"] == execution.checksum(job)
         and grant["release_sha256"] == execution.checksum(manifest)
         and type(end) is int and 0 < end <= job["authorization"]["expires_at"],
         "pool_approval_mismatch")
    return end if time.time() + BUDGET["runtime_seconds"] <= end else 0


def headroom():
    return (len(os.sched_getaffinity(0)) >= BUDGET["cpu_cores"] and
            pool.host_memory_available()["MemAvailable"] >= 2 * BUDGET["memory_mib"] * gpu.MIB)


def inspect(base, manifest, job):
    end = authorization(base, manifest, job)
    snap = sample(manifest)
    rows = []
    for entry in manifest["devices"]:
        d = next(item for item in snap["devices"] if item["uuid"] == entry["uuid"])
        reason = pool.eligible(d, entry, {"gpu": "auto"}, snap, BUDGET["min_free_mib"] * gpu.MIB)
        rows.append(dict(index=d["index"], free_mib=d["free_bytes"] // gpu.MIB,
                         used_mib=d["used_bytes"] // gpu.MIB, utilization=d["utilization"],
                         reason=reason or "candidate"))
    if not any(r["reason"] == "candidate" for r in rows):
        state = "waiting_for_gpu"
    elif not end:
        state = "approval_required"
    elif not headroom():
        state = "waiting_for_capacity"
    else:
        state = "candidate"
    return dict(schema=SCHEMA, node=manifest["node"], target=manifest["target"], state=state,
                devices=rows, task_approved=bool(end), reserved=False, submitted=False,
                automatic_retry=False)


def payload(job):
    return hashlib.sha256(encoded([TASK, job["params"]["seed"], job["repeat"]])).digest() * 128


def driver_roundtrip(card, data):
    """Fixed 4 KiB round trip in a dedicated short-lived child. No user code or paths."""
    import ctypes as c
    os.environ.clear()
    os.environ.update(CUDA_VISIBLE_DEVICES=card, CUDA_CACHE_DISABLE="1", PATH="/usr/bin:/bin")
    cuda = c.CDLL(str(DRIVER))

    def call(fn, *args):
        need(fn(*args) == 0, "cuda_driver_failure")

    count, device = c.c_int(), c.c_int()
    call(cuda.cuInit, 0)
    call(cuda.cuDeviceGetCount, c.byref(count))
    need(count.value == 1, "cuda_device_count")
    call(cuda.cuDeviceGet, c.byref(device), 0)
    identity = (c.c_ubyte * 16)()
    call(cuda.cuDeviceGetUuid, c.byref(identity), device)
    need(UUID(bytes=bytes(identity)) == UUID(card[4:]), "cuda_device_mismatch")
    ctx, address = c.c_void_p(), c.c_uint64()
    call(cuda.cuDevicePrimaryCtxRetain, c.byref(ctx), device)
    call(cuda.cuCtxSetCurrent, ctx)
    size = c.c_size_t(len(data))
    call(cuda.cuMemAlloc_v2, c.byref(address), size)
    out = c.create_string_buffer(len(data))
    call(cuda.cuMemcpyHtoD_v2, address, data, size)
    call(cuda.cuMemcpyDtoH_v2, out, address, size)
    need(out.raw == data, "cuda_payload_mismatch")
    return digest(out.raw)


def run_check(base, manifest, job, assignment, until):
    import signal
    import resource
    card = assignment["uuid"]
    data = payload(job)
    path = DRIVER.resolve(strict=True)
    need(path.parent == DRIVER.parent, "unexpected_driver_path")
    check_file(path, manifest["driver_sha256"])
    # Recheck after verifying the large driver binary, while still holding both locks.
    snap = sample(manifest)
    d = next(item for item in snap["devices"] if item["uuid"] == card)
    entry = next(item for item in manifest["devices"] if item["uuid"] == card)
    need(not pool.eligible(d, entry, {"gpu": "auto"}, snap, BUDGET["min_free_mib"] * gpu.MIB)
         and headroom() and authorization(base, manifest, job) and time.time() < until,
         "final_capacity_changed")
    read_fd, write_fd = os.pipe()
    try:
        pid = os.fork()
    except BaseException:
        os.close(read_fd)
        os.close(write_fd)
        raise
    if pid == 0:
        try:
            os.close(read_fd)
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
            signal.alarm(BUDGET["runtime_seconds"])
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
            os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
            if time.time() >= until or not authorization(base, manifest, job):
                os._exit(75)
            if os.write(write_fd, driver_roundtrip(card, data).encode()) == 64:
                os._exit(0)
        except BaseException:
            pass
        os._exit(71)
    os.close(write_fd)
    try:
        child, status = os.waitpid(pid, 0)
        need(child == pid, "gpu_exit_unknown")
        code = os.waitstatus_to_exitcode(status)
        raw = os.read(read_fd, 65)
    finally:
        os.close(read_fd)
    if code == -signal.SIGALRM:
        return "timeout", 124, None
    if code:
        return "failed", code, None
    need(raw == digest(data).encode(), "gpu_result_mismatch")
    return "completed", 0, raw.decode()


def handle(base, manifest, verb, packet):
    need(manifest["schema"] == SCHEMA and verb in ("capacity", "submit", "query"), "wrong_pool_action")
    if verb == "capacity":
        return inspect(base, manifest, packet)
    job = packet["job"]
    workload(job, manifest["target"])
    root = base / "state"
    end = 0
    if verb == "submit":
        end = authorization(base, manifest, job)
        need(end, "pool_approval_required")
    policy = execution.Policy(manifest["target"], manifest["node"], TASK, VERSIONS, BUDGET, 1,
                              manifest["devices"], root / "locks", end, {"seed": (0, 2**31-1)})

    def capacity(budget, slot):
        return slot == 0 and headroom() and authorization(base, manifest, job) == end

    def worker(task, assignment, until):
        return run_check(base, manifest, task, assignment, until)

    node = execution.Node(root, policy, capacity, worker, lambda: sample(manifest))
    return node.peek(packet) if verb == "query" else node.execute(packet)


def probe(ledger, registry, target, route, parser, job=None):
    from . import dispatch
    need(registry is not None and ledger is not None and ledger.name == "gpu-live", "pool_not_configured")
    args = ["--target", target, "check"]
    binding = route(parser().parse_args(args), registry, args)
    need(binding["target"] == target and binding["network"] is False, "gpu_pair_mismatch")
    cfg, cid = dispatch.endpoint(ledger, target, registry)
    try:
        row = dispatch.exchange(cfg, cid, "capacity", job)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise Fault("pool_unavailable") from exc
    exact(row, {"schema", "target", "node", "state", "devices", "reserved", "submitted",
                "automatic_retry", "task_approved"}, "invalid_capacity_report")
    need(row["schema"] == SCHEMA and row["target"] == target and row["node"] == cfg["node"]
         and row["reserved"] is False and row["submitted"] is False and row["automatic_retry"] is False
         and type(row["task_approved"]) is bool and type(row["devices"]) is list
         and 0 < len(row["devices"]) <= 16 and row["state"] in
         ("candidate", "waiting_for_gpu", "waiting_for_capacity", "approval_required"), "pool_mismatch")
    seen = set()
    for item in row["devices"]:
        exact(item, {"index", "used_mib", "free_mib", "utilization", "reason"}, "invalid_capacity")
        for key in ("index", "used_mib", "free_mib"):
            planning.integer(item[key], low=0)
        need(item["index"] not in seen, "duplicate_pool_device")
        seen.add(item["index"])
        if item["reason"] == "candidate":
            need(item["used_mib"] <= 512 and item["free_mib"] >= BUDGET["min_free_mib"]
                 and type(item["utilization"]) is int and 0 <= item["utilization"] <= 5,
                 "invalid_candidate")
    if row["state"] == "candidate":
        need(job is not None and row["task_approved"] and
             any(d["reason"] == "candidate" for d in row["devices"]), "missing_pool_approval")
    return row


def plan(args, ledger, registry, route, parser, data):
    need(not args.snapshot and not args.also_target and data["schema"] == planning.QUEUE,
         "single_live_pool_required")
    target = args.target
    planning.validate(data, [target])
    need(len(data["jobs"]) == 1, "one_live_job_required")
    job = data["jobs"][0]
    workload(job, target)
    started = time.time()
    row = probe(ledger, registry, target, route, parser, job)
    definition = data["pools"][target]
    need(definition["node"] == row["node"] and definition["observed_at"] <= started,
         "wrong_pool_declaration")
    # A fresh probe can withdraw permission, never extend the reviewed deadline.
    until = definition["observed_at"] + 90
    slots = []
    if row["state"] == "candidate":
        slots = sorted((d["free_mib"], target, d["index"], until)
                       for d in row["devices"] if d["reason"] == "candidate")
    result = planning.plan(data, [target], [], time.time(), ledger,
                           live_inventory=(slots, {target: row["state"]}))
    result["pool"] = row
    if args.action == "gpu-plan":
        return result
    need(args.action == "gpu-permit" and row["task_approved"], "pool_approval_required")
    return planning.issue(args, ledger, result, route, parser, registry)

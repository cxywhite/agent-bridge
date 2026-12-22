"""A fixed CPU-only acceptance workload. No real GPU discovery or use."""
import hashlib
import os
import signal
import time

from .. import gpu
from ..protocol.core import need
from . import execution, pool

TASK = "bridge-cpu-proof"
VERSIONS = dict(code="proof-1", dataset="synthetic-1", model="none", environment="python3")
BUDGET = dict(min_free_mib=1, cpu_cores=1, memory_mib=128, runtime_seconds=2)
CARD = "GPU-00000000-0000-4000-8000-000000000001"


def policy(root, manifest):
    return execution.Policy(manifest["target"], manifest["node"], TASK, VERSIONS, BUDGET, 1,
                            [dict(uuid=CARD, minor=0)], root / "locks", manifest["expires_at"],
                            dict(seed=(0, 2**31-1), case=(0, 2)))


def capacity(budget, slot):
    # One private slot; check real host headroom twice. A child hard limit bounds memory.
    return (slot == 0 and budget == BUDGET and len(os.sched_getaffinity(0)) >= 1
            and pool.host_memory_available()["MemAvailable"] >= 2 * budget["memory_mib"] * gpu.MIB)


def synthetic_device():
    return dict(sampled_monotonic=time.monotonic(), devices=[
        dict(uuid=CARD, minor=0, index=0, mig_enabled=False, process_count=0,
             free_bytes=gpu.MIB, total_bytes=gpu.MIB, used_bytes=0, reserved_bytes=0,
             utilization=0, compute_mode="Default")])


def proof(seed, repeat):
    block = f"bridge-proof-1:{seed}:{repeat}".encode()
    for _ in range(4096):
        block = hashlib.sha256(block).digest()
    return block.hex()


def worker(job, assignment, until):
    """Fork only the built-in function. Kernel locks stay held even on supervisor loss."""
    import resource
    need(assignment["uuid"] == CARD and time.time() < until, "pilot_start_reconcile")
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
            memory = BUDGET["memory_mib"] * gpu.MIB
            resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
            resource.setrlimit(resource.RLIMIT_CPU, (1, 1))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
            if time.time() >= until:
                os._exit(75)
            case = job["params"]["case"]
            if case == 1:
                os._exit(17)
            if case == 2:
                time.sleep(BUDGET["runtime_seconds"] + 1)
                os._exit(70)
            value = proof(job["params"]["seed"], job["repeat"]).encode()
            if os.write(write_fd, value) == 64:
                os._exit(0)
        except BaseException:
            pass
        os._exit(71)
    os.close(write_fd)
    try:
        child, status = os.waitpid(pid, 0)
        need(child == pid, "worker_exit_unknown")
        code = os.waitstatus_to_exitcode(status)
        raw = os.read(read_fd, 65)
    finally:
        os.close(read_fd)
    if code == -signal.SIGALRM:
        return "timeout", 124, None
    if code != 0:
        return "failed", code, None
    need(raw == proof(job["params"]["seed"], job["repeat"]).encode(), "pilot_output_mismatch")
    return "completed", 0, raw.decode()


def handle(base, manifest, verb, packet):
    need(verb in ("submit", "query"), "invalid_execution_action")
    root = base / "state"
    node = execution.Node(root, policy(root, manifest), capacity, worker, synthetic_device)
    return node.execute(packet) if verb == "submit" else node.peek(packet)

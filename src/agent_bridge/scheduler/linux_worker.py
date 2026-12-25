"""One trusted Linux child controls a whole registered group. No shell or job-supplied code."""
from copy import deepcopy
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time

from .. import gpu
from ..protocol.core import Fault, encoded, need, strict_json_loads
from . import attempts, runtime

STARTUP = ("import_start", "torch_loaded", "driver_verified")
STEPS = STARTUP + ("cuda_ready", "allocated", "first_work", "weights_ready", "warming", "running",
                   "block_entered")
MAX_RESULT = 4096


def fingerprint(value):
    need(type(value) is str and re.fullmatch("[0-9a-f]{64}", value), "invalid_worker_digest")
    return value


def single_threaded():
    # A Python thread count alone misses native BLAS and CUDA threads.
    return (sys.platform == "linux" and sys.flags.isolated and sys.dont_write_bytecode
            and threading.current_thread() is threading.main_thread()
            and "torch" not in sys.modules and "cupy" not in sys.modules
            and len(os.listdir("/proc/self/task")) == 1)


def send(fd, row):
    data = encoded(row) + b"\n"
    need(len(data) <= 200 and os.write(fd, data) == len(data), "worker_pipe_full")


def child(fd, cards, seconds, valid, compute):
    """All process-wide changes occur in the newly forked child, before library import."""
    import resource
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGALRM})
    signal.alarm(seconds)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_CPU, (seconds, seconds))
    os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
    # Preserve inherited file locks. Prevent model diagnostics reaching the control stream.
    with open(os.devnull, "r+b", buffering=0) as null:
        for dest in (0, 1, 2):
            os.dup2(null.fileno(), dest)
    os.environ.clear()
    os.environ.update(CUDA_VISIBLE_DEVICES=",".join(cards), CUDA_CACHE_DISABLE="1",
                      OMP_NUM_THREADS="1", MKL_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1",
                      CUBLAS_WORKSPACE_CONFIG=":4096:8", HOME="/nonexistent",
                      XDG_CACHE_HOME="/nonexistent", PATH="/usr/bin:/bin")
    ticks = int(Path("/proc/self/stat").read_bytes().rsplit(b") ", 1)[1].split()[19])
    boot = time.time_ns() - time.clock_gettime_ns(time.CLOCK_BOOTTIME)
    send(fd, ["worker", os.getpid(), boot // 1000 + ticks * 1_000_000 // os.sysconf("SC_CLK_TCK")])
    seen = set()

    def mark(index, step):
        need(type(index) is int and 0 <= index < len(cards) and step in STEPS
             and (index, step) not in seen, "invalid_worker_event")
        seen.add((index, step))
        send(fd, [index, step, time.monotonic_ns() // 1000, time.time_ns() // 1000])

    if not valid():
        return 75
    result = compute(mark)
    if (0, "torch_loaded") in seen:
        import resource
        peaks = [sys.modules["torch"].cuda.max_memory_allocated(i) for i in range(len(cards))]
        send(fd, ["peak", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss, peaks])
    if type(result) is int:
        send(fd, ["token", result])
    else:
        send(fd, ["result", fingerprint(result)])
    return 0


def supervise(cards, seconds, valid, compute):
    """A single fork inherits the parent's whole group of flock descriptions."""
    need(single_threaded() and signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL,
         "worker_requires_dedicated_linux_host")
    need(1 <= len(cards) <= 2 and all(type(c) is str and gpu.GPU.fullmatch(c) for c in cards)
         and len({c.lower() for c in cards}) == len(cards)
         and type(seconds) is int and 1 <= seconds <= 300, "invalid_worker_limits")
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        try:
            need(read_fd > 2 and write_fd > 2 and valid(), "worker_launch_reconcile")
            pid = os.fork()
            if pid == 0:
                try:
                    os.close(read_fd)
                    code = child(write_fd, cards, seconds, valid, compute)
                except BaseException:
                    code = 71
                os._exit(code)
        finally:
            os.close(write_fd)
        need(type(pid) is int and pid > 0, "worker_pid_unknown")
        waited, status = os.waitpid(pid, 0)
        need(waited == pid and (os.WIFEXITED(status) or os.WIFSIGNALED(status)),
             "worker_exit_unknown")
        code = os.waitstatus_to_exitcode(status)
        raw = os.read(read_fd, MAX_RESULT + 1)
        # A retained writer or excess bytes cannot prove completion.
        need(len(raw) <= MAX_RESULT and not os.read(read_fd, 1), "worker_pipe_reconcile")
        return pid, code, raw
    finally:
        os.close(read_fd)


def receipt(cards, trace, expected, pid, code, raw):
    """Only a reaped child, matching output and observed per-card work can succeed."""
    need(type(raw) is bytes and len(raw) <= MAX_RESULT and (not raw or raw.endswith(b"\n"))
         and type(code) is int and -127 <= code <= 255, "worker_result_reconcile")
    attempts.number(pid, 1)
    rows = [strict_json_loads(line) for line in raw.splitlines()]
    need(len(rows) <= 3 + len(cards) * len(STEPS) and all(type(r) is list for r in rows),
         "worker_result_reconcile")
    if rows:
        first = rows.pop(0)
        need(len(first) == 3 and first[0] == "worker" and type(first[1]) is int
             and first[1] == pid, "worker_identity_mismatch")
        for card in cards:
            trace.worker(card, pid, first[2])
    prediction = None
    if code == 0:
        if callable(expected):
            need(rows and len(rows[-1]) == 2 and rows[-1][0] == "token", "worker_output_mismatch")
            prediction = rows.pop()[1]
            expected = fingerprint(expected(prediction))
        else:
            need(rows and rows.pop() == ["result", fingerprint(expected)], "worker_output_mismatch")
    elif rows and rows[-1][:1] == ["result"]:
        rows.pop()
    if rows and rows[-1][:1] == ["peak"]:
        peak = rows.pop()
        need(len(peak) == 3 and type(peak[2]) is list and len(peak[2]) == len(cards)
             and type(peak[1]) is int and 0 < peak[1] <= 2**40 and
             all(type(n) is int and 0 <= n <= 2**40 for n in peak[2]), "worker_peak_invalid")
        for card, value in zip(cards, peak[2]):
            trace.records[trace.keys[card]].update(worker_rss_kib=peak[1], torch_peak_bytes=value)
    last = trace.header["at"][0]
    seen = set()
    startup = 0
    for row in rows:
        need(len(row) == 4, "invalid_worker_event")
        index, step, mono, wall = row
        need(type(index) is int and 0 <= index < len(cards) and step in STEPS, "invalid_worker_event")
        if step in STARTUP:
            need(index == 0 and startup < len(STARTUP) and STARTUP[startup] == step
                 and len(seen) == startup, "invalid_worker_event")
            startup += 1
        else:
            need(startup in (0, len(STARTUP)) and (step == "cuda_ready" or (index, "cuda_ready") in seen),
                 "invalid_worker_event")
        need((step not in ("weights_ready", "first_work") or (index, "allocated") in seen)
             and (step != "block_entered" or ((index, "weights_ready") in seen and (index, "first_work") not in seen))
             and (not startup or step != "first_work" or (index, "block_entered") in seen)
             and (index, step) not in seen and type(mono) is int
             and last <= mono <= int(trace.monotonic()*1_000_000), "invalid_worker_event")
        last = mono
        seen.add((index, step))
        trace.sequence += 1
        trace.records[trace.keys[cards[index]]][step] = [mono, attempts.number(wall, 1), trace.sequence]
    for index, card in enumerate(cards):
        if code == 0:
            need(all((index, step) in seen for step in ("cuda_ready", "allocated", "first_work")),
                 "worker_missing_device_evidence")
        trace.records[trace.keys[card]]["exit_code"] = code
        if code == 0:
            trace.records[trace.keys[card]]["result_sha256"] = expected
            if prediction is not None:
                trace.records[trace.keys[card]]["next_token_id"] = prediction
    return (code,) * len(cards)


def handler(job, policy, authorize, permitted, prepare, evaluate, expected, *, deadline=None):
    """Only trusted host code supplies a reference digest or token validator."""
    task = deepcopy(job)
    policy.check(task)
    if not callable(expected):
        fingerprint(expected)
    seconds = task["requires"]["runtime_seconds"]
    need(policy.cards in (1, 2) and seconds <= 300 and callable(permitted), "invalid_worker_limits")

    def approved(current):
        return single_threaded() and authorize(current) is True

    def run(prepared, devices, trace, valid):
        cards = tuple(d["uuid"] for d in devices)
        need(len(set(cards)) == len(cards) == policy.cards, "invalid_worker_group")
        limit = seconds if deadline is None else min(seconds, int(deadline-time.monotonic()))
        need(limit > 0, "worker_deadline_elapsed")
        info = supervise(cards, limit, valid, lambda mark: evaluate(prepared, cards, mark))
        try:
            return receipt(cards, trace, expected, *info)
        except (KeyError, TypeError, ValueError, RecursionError) as exc:
            raise Fault("worker_result_reconcile") from exc

    return runtime.Handler(policy, approved, prepare, run, permitted, guarded=True)

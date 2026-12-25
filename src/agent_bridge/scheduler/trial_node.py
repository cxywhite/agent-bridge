"""Short, one-shot trials inside a verified private checkout. No service or listener."""
from contextlib import ExitStack, nullcontext
import os
from pathlib import Path
import stat
import sys
import time
from uuid import UUID, uuid5

from .. import gpu
from ..protocol.core import Fault, digest, encoded, need, safe_path, uid
from . import attempts, execution, knowledge, linux_worker, live, ouro, planning, pool, progress, runtime, resources

CASES = ("advisor", "attempts", "completion", "consultation", "domain", "knowledge", "linux_worker",
         "ouro", "progress", "runtime", "scheduler", "observation", "check_protocol")
CPU_LIMITS = dict(min_free_mib=2048, memory_mib=128, cpu_cores=1, runtime_seconds=4)
CPU_VERSIONS = dict(code="cpu-trial-1", environment="linux", dataset="synthetic", model="none")


def suite(root):
    import resource
    import unittest
    from uuid import uuid4

    root.mkdir(mode=0o700)
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    resource.setrlimit(resource.RLIMIT_AS, (512 * gpu.MIB,) * 2)
    resource.setrlimit(resource.RLIMIT_CPU, (45, 45))

    def offline(event, args):
        if event in {"socket.bind", "socket.connect", "subprocess.Popen", "os.system", "os.fork"}:
            raise RuntimeError("isolated trial")

    def fixture():
        case = root / uuid4().hex
        case.mkdir(mode=0o700)
        return case

    sys.addaudithook(offline)
    sys.path.insert(0, str(root.parent / "code" / "tests"))
    import support
    support.fixture = fixture
    tests = unittest.defaultTestLoader.loadTestsFromNames(["test_" + name for name in CASES])
    result = unittest.TestResult()
    tests.run(result)
    bad = [(test.id(), text.splitlines()[-1].split(":")[0][:50])
           for test, text in result.errors + result.failures]
    ok = result.wasSuccessful() and not result.skipped and result.testsRun >= 60
    return dict(state="passed" if ok else "failed", count=result.testsRun,
                skipped=len(result.skipped), errors=len(result.errors), failed=len(result.failures),
                issues=bad[:5], rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def shared(pin, revision, environment):
    reader = knowledge.shared_reader(
        Path("/root/test_agent/agent-knowledge-system/knowledge.pyz"), pin)
    def allowed(scope, source, rev, version):
        return (scope, source, rev, version) == ("shared", "operation-recovery", revision, environment)
    api = knowledge.Knowledge("shared", reader, allowed)
    row = api.search(environment, "任务断线后如何按原编号对账", ["原编号", "续传"])
    return {key: row[key] for key in ("state", "reference_only", "reference") if key in row}


def pins(profile, driver, collection):
    need(collection in ("models", "loop_transformer_model"), "trial_collection")
    path = Path("/root/share") / collection / "Ouro-1.4B" / "model.safetensors"
    return ouro.Pins(path, 2869336434, linux_worker.fingerprint(profile["model"]),
                     linux_worker.fingerprint(profile["logits"]), linux_worker.fingerprint(driver),
                     profile["torch"])


def workload(kind, op, targets, expires, cards, model, input_ids=None):
    need(kind in ("ouro", "cpu") and type(cards) is int and cards in (1, 2), "trial_workload")
    real = kind == "ouro"
    limits = dict(ouro.BUDGET if real else CPU_LIMITS)
    task = ouro.TASK if real else "cpu-trial"
    params = dict(seed=0)
    if input_ids is not None:
        need(real, "trial_workload")
        task, params = ouro.PREDICT, ouro.token_params(input_ids)
    return dict(task=task, operation_id=uid(op), params=params,
                repeat=cards-1, versions=ouro.versions(model, predict=input_ids is not None)
                if real else dict(CPU_VERSIONS),
                preferred=targets[0], requires=limits,
                authorization=dict(targets=targets, expires_at=expires,
                                   max_runtime_seconds=limits["runtime_seconds"]))


def synthetic(op):
    """A real Linux child and real file locks, with only synthetic devices and arithmetic."""
    devices = [dict(index=i, minor=i, uuid="GPU-" + str(uuid5(UUID(op), str(i))),
                    process_count=0, utilization=0, compute_mode="Default", mig_enabled=False,
                    free_bytes=8*pool.GIB, total_bytes=8*pool.GIB, used_bytes=0, reserved_bytes=0)
               for i in range(2)]
    def source():
        return dict(devices=devices, sampled_monotonic=time.monotonic())
    return devices, source


def cpu_eval(seed, cards, mark):
    total = 0
    for index in range(len(cards)):
        mark(index, "cuda_ready")  # protocol markers on simulated devices only
        part = list(range(index, 1024, len(cards)))
        mark(index, "allocated")
        total += sum(part)
        mark(index, "first_work")
    return digest(encoded([seed, total]))


def admission(supervisor, facts):
    return dict(supervisor.report(facts), cpu_trial=supervisor.allows(CPU_LIMITS, facts),
                ouro=supervisor.allows(ouro.BUDGET, facts))


def valid_mount(path):
    safe_path(path)
    mounts = {Path(line.split()[4]) for line in Path("/proc/self/mountinfo").read_text().splitlines()}
    share = Path("/root/share")
    return share in mounts and not any(share in p.parents and (p == path or p in path.parents)
                                       for p in mounts)


def model_scope(path, manifest, supervisor, version):
    need(valid_mount(path), 'model_mount_changed')
    entries = resources.read_text('/proc/self/mountinfo').splitlines()
    mounts = [line for line in entries if line.split()[4] == '/root/share']
    need(len(mounts) == 1, 'model_mount_changed')
    return digest(encoded([manifest['node'], supervisor.identity, mounts[0], version]))


def bounds(offset, wall=time.time, mono=time.monotonic):
    low, high = offset
    need(type(low) is type(high) is int and -60000 <= low <= high <= 60000
         and high-low <= 10000, "trial_clock_uncertain")
    start = wall(), mono()
    def current():
        elapsed = mono()-start[1]
        if 0 <= elapsed < 100 and abs(wall()-start[0]-elapsed) < 0.2:
            return low/1000-0.2, high/1000+0.2
        return None
    return current


def report(gate, job, policy, ticket, evidence):
    row = gate.query(job, policy, ticket)
    info = dict(receipt=row, state=row["state"], operation_id=job["operation_id"],
                cards=policy.cards, task=job["task"])
    if row["state"] != "not_started":
        data = evidence.read(1)
        need(data["state"] == "recorded" and data["header"]["ticket"] == attempts.checksum(ticket)
             and sorted(data["records"]) == data["header"]["devices"]
             and len(data["records"]) == policy.cards, "trial_progress_missing")
        start = data["header"]["at"][0]
        records = list(data["records"].values())
        if any("torch_peak_bytes" in r for r in records):
            info.update(torch_peak_bytes=sorted(r["torch_peak_bytes"] for r in records),
                        worker_rss_kib=max(r["worker_rss_kib"] for r in records))
        info.update(evidence=data["sha256"], exit_codes=[r["exit_code"] for r in records],
                    elapsed_ms=max(r["released"][0]-start for r in records)/1000)
        for record in records:
            if "import_start" in record:
                markers = ("initializing", *linux_worker.STARTUP, "cuda_ready", "allocated",
                           "weights_ready", "block_entered", "first_work")
                info["startup_ms"] = {k: (record[k][0]-start)/1000 for k in markers if k in record}
        if row["state"] == "completed":
            hashes = {r["result_sha256"] for r in records}
            need(len(hashes) == 1 and all(r["exit_code"] == 0 for r in records), "trial_result_mismatch")
            info.update(result_sha256=hashes.pop(),
                        first_work_ms=sorted((r["first_work"][0]-start)/1000 for r in records))
            if job["task"] == ouro.PREDICT:
                token = records[0]["next_token_id"]
                need(all(ouro.prediction_digest(job, r["next_token_id"]) == info["result_sha256"]
                         for r in records), "trial_prediction_mismatch")
                info["next_token_id"] = token
    return info


def existing_locks(stack, base, group):
    """Honor previously provisioned UUID locks without creating files in the live pool."""
    import fcntl
    directory = pool.safe_dir(base / "state" / "locks")
    stack.callback(os.close, directory)
    for card in sorted(group):
        try:
            fd = os.open(card+".lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK,
                         dir_fd=directory)
        except FileNotFoundError:
            continue
        stack.callback(os.close, fd)
        st = os.fstat(fd)
        need(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_uid == os.geteuid()
             and not st.st_mode & 0o077, "trial_invalid_lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
    return True


def await_group(node, job, ticket, cards, seconds, deadline, *, clock=time.monotonic, sleep=time.sleep):
    """Only poll before consumption. No locks held and no restart after a refusal."""
    until = min(clock()+seconds, deadline)
    while node.live_at_node(job, ticket) and clock() < deadline:
        if not node.ready_for_dispatch(job):
            return (), "capacity"
        first = node.eligible(job, node.source())
        if len(first) >= cards and clock()+.25 < deadline:
            sleep(.25)
            sample = node.source()
            sample["devices"] = [d for d in sample["devices"] if d["uuid"] in first]
            group = node.choose(job, sample)
            if group and clock() < deadline and node.live_at_node(job, ticket):
                return group, sample
        left = until-clock()
        if left <= 0:
            return (), "device"
        sleep(min(.5, left))
        if clock() >= until:
            return (), "device"
    return (), "expired"


def execute(base, root, manifest, spec, job, policy, ticket, gate, evidence, model, supervisor):
    real = model is not None
    op = job["operation_id"]
    clock = bounds(spec["offset"])
    started = time.monotonic()
    queued = spec.get("queue_seconds", 0)
    need(type(queued) is int and 0 <= queued <= 15 and (real or not queued), "invalid_prepare_window")
    timings = {}
    if real:
        import importlib.metadata
        need(valid_mount(model.weights) and importlib.metadata.version("torch") == model.torch_version,
             "trial_model_environment")
        devices = manifest["devices"]
        def source():
            return live.sample(manifest)
    else:
        devices, source = synthetic(op)
    allowed = frozenset(d["uuid"] for d in devices)

    def authorize(current):
        return current == job and clock() is not None and time.monotonic()-started < 45

    def permit(current):
        return allowed if authorize(current) else frozenset()

    if real:
        worker = ouro.handler(job, policy, model, authorize, permit, supervisor.allows,
                              deadline=started+45, input_ids=spec.get("input_ids"), timings=timings,
                              scope=lambda: model_scope(model.weights, manifest, supervisor, job["versions"]))
    else:
        worker = linux_worker.handler(job, policy, authorize, permit, lambda _: nullcontext(op),
                                      cpu_eval, digest(encoded([op, 1024*1023//2])))
    cache = runtime.ReadyCache(1, 4096, 30)
    node = runtime.LocalNode(gate, {op: worker}, cache, devices, root / "locks", source, supervisor.allows,
                             node_id=manifest["node"], evidence=evidence, clock_bounds=clock)

    extra = {}
    def refuse(reason):
        gate.refuse(job, policy, ticket, reason)
        return extra

    interval = node.interval()
    if interval and 0 < ticket["issued"]-interval[0] <= 10:
        time.sleep(ticket["issued"]-interval[0])
    if not node.live_at_node(job, ticket):
        return refuse("expired")
    if real and not queued and len(node.eligible(job, source())) < policy.cards:
        return refuse("device")
    try:
        if not node.prepare(job):
            return refuse("capacity")
        prepared_ms = round((time.monotonic()-started)*1000, 3)
        if real:
            waiting = time.monotonic()
            group, sample = await_group(node, job, ticket, policy.cards, queued, started+45)
            timings["device_wait_ms"] = round((time.monotonic()-waiting)*1000, 3)
            extra.update(timings=timings, prepared_ms=prepared_ms)
        else:
            sample = source()
            group = node.choose(job, sample)
        if not group:
            return refuse(sample if real else "device")
        # The deployed pool takes this same sole slot before any UUID lock. New
        # per-UUID lock files are confined to the batch, including on unused cards.
        slot = execution.locked(base / "state" / "slots" / "0") if real else nullcontext(True)
        with slot as held, ExitStack() as stack:
            if not held:
                return refuse("capacity")
            if real and not existing_locks(stack, base, group):
                return refuse("device")
            node.launch(job, ticket, group, connected=True)
        return dict(extra, prepared_ms=prepared_ms,
                    indices=[d["index"] for d in sample["devices"] if d["uuid"] in group])
    finally:
        cache.close()


def handle(base, folder, manifest, packet, *, supervisor=None):
    import resource
    import signal
    mode = packet["mode"]
    if mode in ('observe', 'launch', 'probe'):
        need(isinstance(supervisor, resources.Supervisor), 'supervisor_required')
    if mode == 'probe':
        import importlib.metadata
        need(set(packet) == {'target','node','batch','mode','pin'}, 'invalid_trial_probe')
        sample = live.handle(base, manifest, 'capacity', None)
        need(sample['submitted'] is sample['reserved'] is sample['task_approved'] is False,
             'invalid_trial_probe')
        return dict(exists=True, driver=manifest['driver_sha256'], torch=importlib.metadata.version('torch'),
                    slot=(base/'state'/'slots'/'0').is_dir(),
                    possible_cards=sum(r['reason'] in ('candidate','device_busy','memory_in_use','insufficient_free_memory')
                                       and r['free_mib']+r['used_mib']>=ouro.BUDGET['min_free_mib']
                                       for r in sample['devices']),
                    eligible=[r['index'] for r in sample['devices']
                              if r['reason']=='candidate' and r['free_mib']>=ouro.BUDGET['min_free_mib']],
                    admission=admission(supervisor, resources.observe()), clock_ms=time.time_ns()//1000000)
    if mode == 'observe':
        from . import inspection
        from ..protocol.core import relative
        need(set(packet) == {'target', 'node', 'batch', 'mode', 'pin', 'model', 'collection', 'headers', 'kv', 'nonce'}, 'invalid_inspection')
        need(type(packet['nonce']) is str and len(packet['nonce']) == 32
             and all(c in '0123456789abcdef' for c in packet['nonce']), 'invalid_inspection_nonce')
        need(packet['collection'] in ('models', 'loop_transformer_model') and type(packet['headers']) is bool, 'invalid_inspection')
        model = None
        if packet['model'] is not None:
            need(len(relative(packet['model']).parts) == 1, 'model_name_scope')
            model = Path('/root/share') / packet['collection'] / packet['model']
        kv = Path('/root/myshare') / relative(packet['kv']) if packet['kv'] is not None else None
        signal.alarm(25)
        try:
            row = inspection.inspect(model, packet['headers'], kv, folder,
                                     scope=lambda: model_scope(model, manifest, supervisor, packet['pin']))
            facts = row['resources']
            facts['admission'] = admission(supervisor, facts)
            return dict(row, nonce=packet['nonce'])
        finally:
            signal.alarm(0)
    if mode == "knowledge":
        return shared(packet["reader"], packet["revision"], packet["pin"])
    if mode != "query":
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        signal.alarm(90)
        os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
    if mode == "tests":
        start = time.monotonic()
        result = suite(folder / "tests")
        result.update(seconds=round(time.monotonic()-start, 4))
        planning.persist(folder / "tests.json", result)
        return result
    need(mode in ("launch", "query"), "invalid_trial_mode")
    spec = packet["spec"]
    kind, cards, op = spec["kind"], spec["cards"], uid(spec["operation_id"])
    model = (pins(spec["profile"], manifest["driver_sha256"], spec["collection"])
             if kind == "ouro" else None)
    job = workload(kind, op, spec["targets"], spec["expires"], cards, model, spec.get("input_ids"))
    policy = attempts.Registration(attempts.checksum(job), cards)
    target = manifest["target"]
    ticket = attempts.verify(job, policy, packet["ticket"], target)
    name = f"{kind}-{cards}"
    root = safe_path(folder / name)
    if mode == "launch":
        need(gpu.load(folder / "tests.json", 4096)["state"] == "passed", "trial_tests_required")
        need(0 < spec["expires"]-ticket["issued"] <= 180 and ticket["generation"] == 1,
             "trial_expiry")
        # An exclusive directory fences the same workload even with a new UUID.
        root.mkdir(mode=0o700)
        for part in ("gate", "evidence", "locks"):
            (root / part).mkdir(mode=0o700)
        planning.persist(root / "intent.json", dict(spec=spec, ticket=ticket, pin=packet["pin"]))
    intent = gpu.load(root / "intent.json", 8192)
    need(encoded(intent) == encoded(dict(spec=spec, ticket=ticket, pin=packet["pin"])),
         "trial_intent_changed")
    gate = attempts.Gate(root / "gate", target)
    evidence = progress.Evidence(root / "evidence", 65536, 2)
    extra = {}
    if mode == "launch":
        # This entrypoint is invoked only by the authenticated maintenance client,
        # after readback from its exclusive Authority. No DSH or queue input.
        class Confirmation:
            def status(self, task, rule):
                need(task == job and rule == policy, "trial_grant_changed")
                return packet["committed"]
        gate.accept(job, policy, ticket, Confirmation())
        try:
            extra = execute(base, root, manifest, spec, job, policy, ticket, gate, evidence, model, supervisor)
        except (OSError, ValueError, Fault, RuntimeError, KeyError, TypeError) as exc:
            code = str(exc) if isinstance(exc, Fault) else type(exc).__name__
            planning.persist(root / "incident.json", dict(code=code, operation_id=op))
            return dict(state="reconcile", operation_id=op, code=code)
    try:
        row = report(gate, job, policy, ticket, evidence)
    except Fault:
        incident = root / "incident.json"
        reason = gpu.load(incident, 4096)["code"] if incident.is_file() else "missing_receipt"
        return dict(state="reconcile", operation_id=op, code=reason)
    if mode == "launch":
        planning.persist(folder / (name+".json"), dict(**extra, **{k:v for k,v in row.items()
                                                                  if k != "receipt"}))
    elif (folder / (name+".json")).is_file():
        recorded = gpu.load(folder / (name+".json"), 8192)
        need(all(recorded.get(k) == v for k,v in row.items() if k != "receipt"), "trial_summary_changed")
        extra = {k:recorded[k] for k in ("timings","prepared_ms","indices") if k in recorded}
    return dict(**row, **extra)

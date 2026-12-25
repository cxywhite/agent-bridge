"""Opt-in Windows delivery to a pinned, owner-provisioned Linux pilot."""
from contextvars import ContextVar
from pathlib import Path
import re
import subprocess
import sys
import time

from .. import gpu
from ..protocol.core import Fault, digest, encoded, need, read_json, safe_path, strict_json_loads, uid
from ..protocol.message_v2 import exact
from ..routing import resolve
from . import execution, maintenance, planning

DISCOVERY_DEADLINE = ContextVar("discovery_deadline", default=None)


def arguments(modes):
    from . import field
    field.arguments(modes)
    modes.add_parser("gpu-pool-status", help="Read registered GPU pool capacity without reserving")
    modes.add_parser("gpu-worker-check", help="Check Linux child exits and synthetic locks on CPU only")
    header = modes.add_parser("gpu-ouro-header", help="Read only the fixed Ouro tensor header")
    header.add_argument("--collection", required=True, choices=("models", "loop_transformer_model"))
    audit = modes.add_parser("gpu-readiness", help="Compare two live samples per target, never execute")
    preflight = modes.add_parser("gpu-preflight", help="Discover registered observation routes offline")
    for command in (audit, preflight):
        command.add_argument("--also-target", action="append", default=[])
        command.add_argument("--gpu-count", type=int, default=1)
        command.add_argument("--min-free-mib", type=int, default=2048)
    source = preflight.add_mutually_exclusive_group()
    source.add_argument("--observe", action="store_true", help="Explicitly request live maintenance samples")
    preflight.add_argument("--as-ready", action="store_true",
                           help="With --observe, stream compact JSON lines before the final report")
    source.add_argument("--snapshot", type=Path, help="Read an Observer or Router snapshot offline")
    preflight.add_argument('--inspection-batch', help='Explicitly select an approved read-only inspection checkout')
    preflight.add_argument('--inspection-sha256')
    run = modes.add_parser("gpu-execute", help="Deliver one reviewed v2 permit to a provisioned node")
    run.add_argument("--queue", type=Path, required=True)
    run.add_argument("--operation-id", required=True)
    run.add_argument("--approve-sha256", required=True)
    query = modes.add_parser("gpu-execution-status", help="Reconcile the original execution without starting it")
    query.add_argument("--operation-id", required=True)


# This program is constant. The remote shell never receives a task, path or JSON argument.
VERIFY = r'''
import hashlib, json, os, re, stat, sys
from pathlib import Path
assert __debug__ and sys.flags.isolated and sys.dont_write_bytecode and os.geteuid()==0
os.umask(0o077)
limit=65536
raw=sys.stdin.buffer.read(limit+1)
assert len(raw)<=limit
req=json.loads(raw)
assert set(req)=={'release','manifest','identity','verb','packet'}
assert re.fullmatch('bridge-execution-[a-z0-9-]{1,48}',req['release'])
base=Path('/root/test_agent/work')/req['release']
s=base.lstat()
assert [s.st_dev,s.st_ino]==req['identity'] and stat.S_ISDIR(s.st_mode)
for p in (*reversed(base.parents), base):
 st=p.lstat()
 assert stat.S_ISDIR(st.st_mode) and st.st_uid==0 and not st.st_mode&0o022
assert not s.st_mode&0o077 and s.st_dev==os.stat('/').st_dev
for line in Path('/proc/self/mountinfo').read_text().splitlines():
 p=Path(line.split()[4])
 assert p==Path('/') or (p!=base and p not in base.parents and base not in p.parents)
def read(p):
 st=p.lstat()
 assert stat.S_ISREG(st.st_mode) and st.st_nlink==1 and st.st_uid==0 and not st.st_mode&0o077
 assert st.st_size<=1048576 and p.resolve()==p
 return p.read_bytes()
def sha(b):return hashlib.sha256(b).hexdigest()
raw=read(base/'manifest.json')
assert sha(raw)==req['manifest']
manifest=json.loads(raw)
src=base/'src'
assert stat.S_ISDIR(src.lstat().st_mode)
seen={}
for root,dirs,files in os.walk(src,followlinks=False):
 for item in [Path(root)]+[Path(root)/n for n in dirs]:
  st=item.lstat()
  assert stat.S_ISDIR(st.st_mode) and st.st_uid==0 and not st.st_mode&0o077
 for f in files:
  p=Path(root)/f
  assert p.suffix=='.py'
  seen[str(p.relative_to(src))]=sha(read(p))
assert seen==manifest['files']
os.chdir(base)
'''

DEVICE_VIEW = r'''
def device_view():
 def available(name,kind):
  try:
   return kind(os.lstat('/dev/'+name).st_mode)
  except FileNotFoundError:
   return False
  except OSError:
   return None
 control=available('nvidiactl',stat.S_ISCHR)
 cards=[available('nvidia'+str(i),stat.S_ISCHR) for i in range(32)]
 count=None if None in cards else sum(cards)
 return dict(control=control,numbered_devices=count,index_limit=32)
'''

# Only the maintenance client selects this fixed program. The small observer
# checkout contains no execution handler, worker, or task ledger.
OBSERVE_ONLY = VERIFY.replace('bridge-execution-', 'bridge-observer-') + DEVICE_VIEW + r'''
import resource, signal
assert req['verb']=='phase9' and manifest['schema']=='bridge-inspection-only/1'
assert manifest['container']==maintenance_identity
packet=req['packet']
assert set(packet)=={'target','node','batch','mode','pin','model','collection','headers','kv','nonce'}
assert packet['mode']=='observe' and re.fullmatch('[0-9a-f]{32}',packet['nonce'])
assert req['release']=='bridge-observer-'+packet['batch']
assert all(packet[k]==manifest[k] for k in ('target','node','batch','pin'))
assert packet['collection'] in ('models','loop_transformer_model') and type(packet['headers']) is bool
signal.alarm(25)
os.nice(10)
os.sched_setaffinity(0,{min(os.sched_getaffinity(0))})
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
resource.setrlimit(resource.RLIMIT_CPU,(10,10))
resource.setrlimit(resource.RLIMIT_AS,(512*1048576,)*2)
sys.path.insert(0,str(src))
from agent_bridge.protocol.core import encoded,relative,safe_path
from agent_bridge.scheduler import inspection,resources
supervisor=resources.Supervisor(maintenance_scope,maintenance_identity)
def mounted(root,path):
 lines=resources.read_text('/proc/self/mountinfo').splitlines()
 mounts=[Path(line.split()[4]) for line in lines]
 assert mounts.count(root)==1 and not any(root in m.parents and (m==path or m in path.parents or path in m.parents) for m in mounts)
 line=lines[mounts.index(root)]
 assert sha(line.encode())==manifest['mounts'][str(root)]
 safe_path(path)
 return sha(encoded([manifest['node'],maintenance_identity,line,packet['pin']]))
model=kv=None
if packet['model'] is not None:
 assert len(relative(packet['model']).parts)==1
 model=Path('/root/share')/packet['collection']/packet['model']
 mounted(Path('/root/share'),model)
if packet['kv'] is not None:
 kv=Path('/root/myshare')/relative(packet['kv'])
 mounted(Path('/root/myshare'),kv)
result=inspection.inspect(model,packet['headers'],kv,scope=lambda:mounted(Path('/root/share'),model))
result['gpu']['device_view']=device_view()
facts=result['resources']
facts['admission']=dict(supervisor.report(facts),cpu_trial=False,ouro=False)
result.update({k:packet[k] for k in ('target','node','batch','pin','nonce')})
result.update(scope='inspection_only',can_submit=False)
sys.stdout.buffer.write(encoded(result))
'''

SETUP = VERIFY + r'''
sys.path.insert(0,str(src))
if manifest['schema']=='bridge-live-pool/1':
 from agent_bridge.scheduler.live import handle
else:
 assert manifest['schema']=='bridge-node/1'
 from agent_bridge.scheduler.pilot import handle
from agent_bridge.protocol.core import encoded
'''

POOL_SCOPE = r'''
def host_allows(job):
 import time
 # An additional upper bound for the fixed legacy CPU/GPU workers. It never
 # replaces the pinned policy, its approval, or its in-lock device checks.
 s=maintenance_scope
 now=time.time()
 req=job['requires']
 amount=req['memory_mib']
 return (isinstance(s,dict) and s['schema']=='bridge-host-scope/1' and s['identity']==maintenance_identity
         and 0<=now-s['observed_at']<5 and now<s['valid_until']
         and type(amount) is int and 0<amount<=4096 and type(req['cpu_cores']) is int
         and req['cpu_cores']==1 and s['memory_bytes']>=2*1048576*amount)
'''

BOOT = SETUP + POOL_SCOPE + r'''
if req['verb']=='readiness':
 import time
 assert manifest['schema']=='bridge-live-pool/1'
 limits=req['packet']
 assert set(limits)=={'cards','minimum'}
 n,m=limits['cards'],limits['minimum']
 assert type(n) is int and 1<=n<=32 and type(m) is int and 2048<=m<2**31
 checks=[]
 for i in range(2):
  sample=handle(base,manifest,'capacity',None)
  assert sample['submitted'] is sample['reserved'] is sample['task_approved'] is False
  assert sample['target']==manifest['target'] and sample['node']==manifest['node']
  checks.append(sample['devices'])
  if not i:time.sleep(0.25)
 allowed=[{d['index'] for d in sample if d['reason']=='candidate' and d['free_mib']>=m} for sample in checks]
 stable=sorted(allowed[0]&allowed[1])
 result=dict(target=manifest['target'],node=manifest['node'],checks=checks,candidates=len(stable),
             stable=stable,cards=n,minimum=m,remote_clock=int(time.time()*1000),
             approved=False,submitted=False,reserved=False)
elif req['verb']=='submit' and not host_allows(req['packet']['job']):
 # Never fabricate a node receipt outside the registered execution ledger.
 sys.exit(84)
else:
 result=handle(base,manifest,req['verb'],req['packet'])
 if req['verb']=='capacity' and result['state']=='candidate' and not host_allows(req['packet']):
  result['state']='waiting_for_capacity'
sys.stdout.buffer.write(encoded(result)+b'\n')
'''


def endpoint(ledger, target, registry, allow_inspection=False):
    need(sys.platform == "win32" and sys.flags.isolated and sys.dont_write_bytecode and __debug__,
         "owner_windows_entry_required")
    need(ledger is not None, "missing_execution_ledger")
    path = ledger / "endpoints" / (gpu.label(target) + ".json")
    cfg = gpu.load(path, 4096)
    keys = {"target", "node", "alias", "binding", "release", "manifest", "identity"}
    if type(cfg) is dict and cfg.get("scope") == "inspection_only":
        need(allow_inspection, "inspection_only_endpoint")
        exact(cfg, keys | {"scope", "batch", "pin"}, "invalid_inspection_endpoint")
        need(re.fullmatch("[0-9]{8}-[a-z0-9]{1,16}", cfg["batch"])
             and re.fullmatch("[0-9a-f]{64}", cfg["pin"])
             and cfg["release"] == "bridge-observer-" + cfg["batch"], "invalid_inspection_endpoint")
    else:
        exact(cfg, keys, "invalid_execution_endpoint")
        need(re.fullmatch("bridge-execution-[a-z0-9-]{1,48}", cfg["release"]), "invalid_endpoint_binding")
    need(cfg["target"] == target and re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9.-]{0,62}", cfg["alias"])
         and re.fullmatch("[0-9a-f]{64}", cfg["manifest"]), "invalid_endpoint_binding")
    gpu.label(cfg["node"])
    reg = read_json(registry)
    need(reg["kind"] == "pinned", "pinned_routes_required")
    routes = safe_path(reg["registry"])
    need(digest(routes.read_bytes()) == reg["sha256"], "registry_changed")
    runtime, _ = resolve(target, None, routes)
    raw = safe_path(runtime / "protocol-v2.json").read_bytes()
    need(digest(raw) == cfg["binding"], "endpoint_binding_changed")
    binding = strict_json_loads(raw)
    need(binding["target_label"] == target, "endpoint_target_changed")
    return cfg, binding["container_id_sha256"]


def exchange(config, container_sha, verb, packet):
    program = BOOT
    timeout = 35
    if "scope" in config:
        need(config["scope"] == "inspection_only" and verb == "phase9"
             and packet.get("mode") == "observe", "inspection_only_endpoint")
        need(all(packet.get(k) == config[k] for k in ("target", "node", "batch", "pin")),
             "inspection_binding_changed")
        program = OBSERVE_ONLY
    elif verb == "phase9":
        from . import field
        program = field.program(packet["mode"], packet.get("pin"))
        if packet["mode"] in ("tests", "launch", "prepare"):
            timeout = 105
    elif verb == "worker-check":
        from .worker_check import PROBE
        program = SETUP + PROBE
    elif verb == "ouro-header":
        from .ouro_check import PROBE
        program = SETUP + PROBE
    request = {k: config[k] for k in ("release", "manifest", "identity")}
    mode = packet.get("mode") if verb == "phase9" else None
    deadline = DISCOVERY_DEADLINE.get()
    if deadline is not None:
        need(mode in ("status", "probe", "observe"), "discovery_read_only")
        timeout = min(timeout, deadline - time.perf_counter())
        if timeout <= 0:
            raise TimeoutError()
    raw, prior = maintenance.invoke(config["alias"], container_sha, program,
                                    encoded(dict(request, verb=verb, packet=packet)), timeout=timeout,
                                    readonly=mode in ("status", "probe", "observe", "progress") or verb in ("readiness","capacity"),
                                    with_budget=mode in ("probe", "observe", "launch", "prepare") or verb in ("submit", "capacity"))
    row = strict_json_loads(raw)
    stats = maintenance.observation()
    if stats and mode in ("status", "probe", "observe", "progress"):
        row["transport"] = dict(stats)
        if prior:
            row["transport"]["recovered_from"] = prior
    elif prior and mode in ("status", "probe", "observe", "progress"):
        row["transport"] = dict(attempts=2, recovered_from=prior, submission_retried=False)
    return row


def reconcile(ledger, permit, cfg, verb, send, *, packet=None):
    """Only submit can create an intent. Any transport ambiguity leaves it intact."""
    d = permit["decision"]
    op = uid(d["operation_id"])
    root = safe_path(ledger / "executions")
    need(root.is_dir(), "missing_execution_ledger")
    path = safe_path(root / (op + ".intent.json"))
    final = safe_path(root / (op + ".receipt.json"))
    pin = execution.checksum(cfg)
    if verb == "submit":
        need(not path.exists() and not final.exists(), "execution_exists_query_original_id")
        need(execution.checked_request(packet, cfg["target"], cfg["node"]) == d and
             packet["approve_sha256"] == permit["approve_sha256"], "unreviewed_dispatch")
        need(permit["state"] == "recorded" and time.time() < d["valid_until"], "expired_execution")
        planning.persist(path, dict(endpoint=pin, packet=packet))
    else:
        need(verb == "query" and path.is_file(), "missing_execution_intent")
        intent = gpu.load(path, 65536)
        packet = intent["packet"]
        need(intent["endpoint"] == pin and execution.checked_request(packet, cfg["target"], cfg["node"]) == d
             and packet["approve_sha256"] == permit["approve_sha256"], "execution_intent_mismatch")
    try:
        row = execution.verify(send(verb, packet), d)
    except (OSError, EOFError, ValueError, TypeError, KeyError, Fault, subprocess.SubprocessError, RecursionError) as exc:
        error = Fault("execution_unknown_query_original_id")
        if hasattr(exc, "transport_code"):
            error.transport_code = exc.transport_code
        raise error from None
    if row["state"] == "completed":
        from . import pilot
        if packet["job"]["task"] == pilot.TASK:
            job = packet["job"]
            need(job["params"]["case"] == 0 and row["assignment"]["uuid"] == pilot.CARD
                 and row["result_sha256"] == pilot.proof(job["params"]["seed"], job["repeat"]),
                 "pilot_result_mismatch")
        else:
            from . import live
            if packet["job"]["task"] == live.TASK:
                need(row["assignment"]["uuid"] != pilot.CARD and
                     row["result_sha256"] == digest(live.payload(packet["job"])), "pool_result_mismatch")
    if row["state"] in execution.TERMINAL:
        try:
            planning.persist(final, row)
        except FileExistsError:
            need(encoded(gpu.load(final, 4096)) == encoded(row), "conflicting_execution_receipt")
    else:
        need(not final.exists(), "missing_remote_evidence")
    return row


def run(args, registry, ledger, route, parser):
    target = args.target
    op = uid(args.operation_id)
    check = ["--target", target, "check"]
    binding = route(parser().parse_args(check), registry, check)
    need(binding["target"] == target and binding["network"] is False, "gpu_pair_mismatch")
    permit = planning.status(ledger, target, op)
    cfg, container = endpoint(ledger, target, registry)

    def send(verb, packet):
        return exchange(cfg, container, verb, packet)

    if args.action == "gpu-execution-status":
        return reconcile(ledger, permit, cfg, "query", send)
    need(args.action == "gpu-execute" and args.approve_sha256 == permit["approve_sha256"],
         "gpu_review_changed")
    queue = gpu.load(args.queue, gpu.MIB)
    planning.validate(queue, list(queue["pools"]))
    jobs = [job for job in queue["jobs"] if job["operation_id"] == op]
    need(len(jobs) == 1, "execution_job_missing")
    packet = dict(schema=execution.REQUEST, decision=permit["decision"], job=jobs[0],
                  approve_sha256=args.approve_sha256)
    if getattr(args, "pool", False):
        from . import live
        live.workload(jobs[0], target)
        execution.checked_request(packet, target, cfg["node"])
        need(permit["state"] == "recorded", "expired_execution")
        need(not safe_path(ledger / "executions" / (op + ".intent.json")).exists(),
             "execution_exists_query_original_id")
        report = live.probe(ledger, registry, target, route, parser, jobs[0])
        need(report["state"] == "candidate", "live_pool_unavailable")
    return reconcile(ledger, permit, cfg, "submit", send, packet=packet)

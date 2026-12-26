"""Pinned, short-lived field verification. All submitted payloads are fixed by this client."""
from argparse import Namespace
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
import re
import subprocess
import time

from .. import gpu
from ..protocol.core import Fault, digest, encoded, need, safe_path, uid
from . import attempts, completion, dispatch, ouro, planning, pool, runtime, trial_node

MODULES = ("advisor", "attempts", "broker", "completion", "coordinator", "domain", "execution", "knowledge", "resources", "inventory", "inspection",
           "linux_worker", "live", "observer", "ouro", "placement", "planning", "pool",
           "progress", "router", "runtime", "trial_node")
MODES = ("probe", "plan", "stage", "status", "tests", "knowledge", "cpu", "ouro", "reconcile", "prepare")


def bundle():
    """Fixed source list. No routing, credentials, user paths or archives supplied by jobs."""
    root = Path(__file__).resolve().parents[3]
    core = ("__init__", "gpu", "cli", "diagnostics", "routing", "protocol/__init__", "protocol/core",
            "protocol/message_v2", "protocol/checks", "protocol/progress", "protocol/dsh", "platforms/__init__", "platforms/linux", "platforms/ipc", "sessions/__init__",
            "sessions/client_v2", "sessions/broker", "scheduler/__init__")
    names = (["agent_bridge/" + m + ".py" for m in core]
             + ["agent_bridge/scheduler/" + m + ".py" for m in MODULES]
             + ["tests/test_" + m + ".py" for m in (*trial_node.CASES, "gpu", "planning")]
             + ["tests/support.py"])
    files = {}
    for name in names:
        path = safe_path((root if name.startswith("tests/") else root / "src") / name)
        need(path.is_file() and path.stat().st_size <= 131072, "trial_file_unavailable")
        files[name] = path.read_bytes().decode("utf-8")
        compile(files[name], name, "exec")
    need(len(encoded(files)) <= 700000, "trial_bundle_size")
    return files, digest(encoded(files))


def arguments(modes):
    inspect = modes.add_parser("gpu-inspect", help="Read fixed resource and model metadata from an approved checkout")
    inspect.add_argument('--batch', required=True)
    inspect.add_argument('--approve-sha256', required=True)
    inspect.add_argument('--collection', choices=('models', 'loop_transformer_model'), default='models')
    inspect.add_argument('--model-name')
    inspect.add_argument('--headers', action='store_true')
    inspect.add_argument('--kv-relative', help='Existing path beneath /root/myshare, read-only')
    report = modes.add_parser("gpu-completion", help="Read original exit, release, delivery and inventory evidence")
    receive = modes.add_parser("gpu-receive", help="Receive or resume one approved v2 artifact manifest")
    for command in (report, receive):
        command.add_argument("--batch", required=True)
        command.add_argument("--review-sha256", required=True)
        command.add_argument("--operation-id", required=True)
        command.add_argument("--transfer-id", required=command is receive)
    report.add_argument("--observe", action="store_true", help="Refresh only the original batch inventory")
    receive.add_argument("--manifest-sha256", required=True)
    receive.add_argument("--destination", type=Path, required=True)
    llm = modes.add_parser("gpu-llm", help="Run the registered Ouro forward check or query its original ID",
                           description="Run one reviewed Ouro-1.4B forward pass on one or two GPUs "
                           "on a single node. Requires a separately deployed worker and a pinned review. "
                           "This is not a general model server. Use --status to reconcile the original ID.")
    llm.add_argument("--batch", required=True)
    llm.add_argument("--review-sha256", required=True)
    llm.add_argument("--operation-id", required=True)
    behavior = llm.add_mutually_exclusive_group()
    behavior.add_argument("--status", action="store_true", help="Only query the original owner")
    behavior.add_argument("--wait-seconds", type=int, default=0,
                          help="Recheck only while no permit has been issued, up to 180 seconds")
    cmd = modes.add_parser("gpu-trial", help="Isolated acceptance on a pinned maintenance route")
    cmd.add_argument("--batch", required=True)
    cmd.add_argument("--mode", required=True, choices=MODES)
    cmd.add_argument("--approve-sha256")
    cmd.add_argument("--also-target")
    cmd.add_argument("--cards", type=int, choices=(1, 2))
    cmd.add_argument("--operation-id")
    cmd.add_argument("--review-sha256")
    cmd.add_argument("--recover-unissued-cpu", action="store_true",
                     help="Recover only a proven pre-grant collision between two registered CPU fixtures")
    cmd.add_argument("--confirm-unstarted-prepare", metavar="INVENTORY_SHA256",
                     help="Recheck a verified empty RAM-check ledger after the original transport timeout")


# The shell command never receives a path, program or expression from a task.
SETUP = r'''
assert manifest['schema']=='bridge-live-pool/1'
packet=req['packet']
assert req['verb']=='phase9'
assert packet['target']==manifest['target'] and packet['node']==manifest['node']
batch=packet['batch']
assert re.fullmatch('[0-9]{8}-[a-z0-9]{1,16}',batch)
folder=base.parent/('bridge-phase9-'+batch)
assert folder.parent==base.parent
for line in Path('/proc/self/mountinfo').read_text().splitlines():
 mount=Path(line.split()[4])
 assert mount!=folder and folder not in mount.parents
space=os.statvfs(base.parent)
free=space.f_bavail*space.f_frsize//1048576
'''


PROBE = r'''
import importlib.metadata, time
assert set(packet)=={'target','node','batch','mode'} and packet['mode']=='probe'
from agent_bridge.scheduler.live import handle
sample=handle(base,manifest,'capacity',None)
assert sample['submitted'] is sample['reserved'] is sample['task_approved'] is False
try: torch_version=importlib.metadata.version('torch')
except importlib.metadata.PackageNotFoundError:torch_version=None
locks=base/'state'/'locks'
from agent_bridge.scheduler import pool
result=dict(target=manifest['target'],node=manifest['node'],batch=batch,
            exists=os.path.lexists(folder),free_mib=free,python=list(sys.version_info[:3]),
            cpu=len(os.sched_getaffinity(0)),torch=torch_version,clock_ms=time.time_ns()//1000000,
            existing_locks=[i for i,d in enumerate(manifest['devices']) if (locks/(d['uuid']+'.lock')).is_file()],
            available_mib=pool.host_memory_available()['MemAvailable']//1048576,
            driver=manifest['driver_sha256'],
            devices=len(sample['devices']),eligible=[r['index'] for r in sample['devices']
            if r['reason']=='candidate' and r['free_mib']>=8192],
            slot=(base/'state'/'slots'/'0').is_dir(),driver_pin='driver_sha256' in manifest)
sys.stdout.buffer.write(encoded(result)+b'\n')
'''


ISOLATED = r'''
import time
def wire(value):
 return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()
def private(p):
 s=p.lstat()
 assert stat.S_ISDIR(s.st_mode) and s.st_uid==0 and s.st_dev==base.stat().st_dev
 assert not s.st_mode&0o077 and p.resolve()==p
def save(p,b):
 with p.open('xb') as f:
  f.write(b)
  f.flush()
  os.fsync(f.fileno())
 assert read(p)==b
class InventoryLimit(Exception):pass
def tree(root):
 out={}
 total=0
 def fail(e):raise e
 for here,dirs,files in os.walk(root,followlinks=False,onerror=fail):
  private(Path(here))
  for sub in dirs:private(Path(here)/sub)
  for name in files:
   p=Path(here)/name
   size=p.lstat().st_size
   if len(out)>=4096 or size>1048576 or total+size>8388608:raise InventoryLimit
   data=read(p)
   assert len(data)==size
   total+=len(data)
   assert len(out)<4096 and total<=8388608
   out[str(p.relative_to(root))]=data
 return out
'''

PROOF = r'''
def proof(items,name,row):
 def record(suffix):return json.loads(items[name+'/'+suffix])
 intent=record('intent.json')
 ticket=intent['ticket']
 assert intent['pin']==approved and ticket['target']==manifest['target']
 assert ticket['job_id']==row['operation_id']==intent['spec']['operation_id']
 assert name==intent['spec']['kind']+'-'+str(row['cards'])
 def gate(step):
  key=sha(wire([ticket['experiment'],ticket['generation'],step]))
  value=record('gate/'+key+'.json')
  assert value['sha256']==sha(wire(value['body']))
  return value['body']
 assert gate('accepted')==ticket
 state=gate('gate')
 assert state['ticket']==ticket
 if row['state']=='not_started':
  assert state['state']=='not_started' and state['released'] is True
  return {'consumed':False,'released':True}
 assert state['state']=='consumed' and row['state'] in ('completed','failed')
 assert gate('exit')==dict(ticket=ticket,state=row['state'],released=True,reason='exit')
 start=record('evidence/000001.begin')
 end=record('evidence/000001.end')
 assert start==end['header'] and start['ticket']==sha(wire(ticket))
 assert start['target']==ticket['target'] and start['attempt_id']==ticket['attempt_id']
 assert start['job_id']==ticket['job_id'] and start['generation']==ticket['generation']
 assert row['evidence']==end['sha256']==sha(wire(dict(header=start,records=end['records'])))
 assert start['devices']==sorted(end['records']) and len(start['devices'])==row['cards']
 times=[]
 assert sorted(r['exit_code'] for r in end['records'].values())==sorted(row['exit_codes'])
 assert max(r['released'][0]-start['at'][0] for r in end['records'].values())/1000==row['elapsed_ms']
 for item in end['records'].values():
  if row['state']=='completed':
   assert item['exit_code']==0 and item['result_sha256']==row['result_sha256'] and item['worker'][0]>0
   if 'input_ids' in intent['spec']:assert item['next_token_id']==row['next_token_id']
   events=['initializing','cuda_ready','allocated','first_work','exited','released']
   if name.startswith('ouro'):
    events.insert(3,'weights_ready')
    if 'block_entered' in item:events.insert(4,'block_entered')
    if 'import_start' in item:events[1:1]=['import_start','torch_loaded','driver_verified']
   ticks=[item[event][0]-start['at'][0] for event in events]
   assert ticks==sorted(ticks) and ticks[0]>=0
   times.append(dict(zip(events,[n/1000 for n in ticks])))
 assert sorted(t['first_work'] for t in times)==row.get('first_work_ms',[])
 if 'torch_peak_bytes' in row or any('torch_peak_bytes' in r for r in end['records'].values()):
  assert sorted(r['torch_peak_bytes'] for r in end['records'].values())==row['torch_peak_bytes']
  assert max(r['worker_rss_kib'] for r in end['records'].values())==row['worker_rss_kib']
 if row['state']=='completed' and ('startup_ms' in row or any('import_start' in t for t in times)):
  assert [{k:v for k,v in t.items() if k not in ('exited','released')}
          for t in times if 'import_start' in t]==[row['startup_ms']]
 return dict(consumed=True,released=True,steps_ms=times)
'''

PREPARE = r'''
def prepare_only():
 import resource, signal
 from agent_bridge.protocol.core import uid, Fault
 from agent_bridge.scheduler import ouro, attempts, resources, runtime, linux_worker
 assert set(packet)=={'target','node','batch','mode','pin','operation_id','profile','collection','driver','review'}
 op=uid(packet['operation_id'])
 assert manifest['driver_sha256']==packet['driver'] and json.loads(read(folder/'tests.json'))['state']=='passed'
 assert not os.path.lexists(folder/'prepare.json')
 os.environ['CUDA_VISIBLE_DEVICES']=''
 os.sched_setaffinity(0,{min(os.sched_getaffinity(0))})
 os.nice(10)
 resource.setrlimit(resource.RLIMIT_CORE,(0,0))
 resource.setrlimit(resource.RLIMIT_CPU,(35,35))
 resource.setrlimit(resource.RLIMIT_AS,(4096*1048576,)*2)
 def offline(event,args):
  if event in {'socket.connect','socket.bind','subprocess.Popen','os.system','os.fork'}:
   raise RuntimeError('cpu_only')
 sys.addaudithook(offline)
 start=time.monotonic()
 signal.alarm(45)
 supervisor=resources.Supervisor(maintenance_scope,maintenance_identity)
 model=trial_node.pins(packet['profile'],packet['driver'],packet['collection'])
 job=trial_node.workload('ouro',op,[manifest['target']],int(time.time())+60,1,model)
 policy=attempts.Registration(attempts.checksum(job),1)
 def allowed(current):
  return current==job and time.monotonic()-start<45 and supervisor.allows(ouro.BUDGET)
 timings={}
 cache=runtime.ReadyCache(1,4096,30)
 handler=ouro.handler(job,policy,model,allowed,lambda _:frozenset(),supervisor.allows,timings=timings,
    scope=lambda:trial_node.model_scope(model.weights,manifest,supervisor,job['versions']))
 intent=dict(operation_id=op,review=packet['review'],pin=approved,target=manifest['target'])
 result=dict(**intent,state='waiting_for_capacity',weights_verified=False,ram_image_loaded=False,
             gpu_started=False,inference=False,automatic_retry=False)
 if not allowed(job):return {k:v for k,v in result.items() if k not in identity}
 save(folder/'prepare-intent.json',wire(intent))
 try:
  if not cache.prepare(job,handler):raise Fault("model_cache_full")
  if not linux_worker.single_threaded():raise Fault("model_worker_still_active")
  tick=time.monotonic()
  cache.sweep(supervisor.allows)
  if op not in cache.items or not allowed(job):raise Fault("model_capacity_lost")
  if not cache.prepare(job,handler) or cache.loads!=1 or cache.hits!=1:raise Fault("model_reuse_miss")
  if not allowed(job):raise Fault("model_recheck_expired")
  timings['reuse_ms']=round((time.monotonic()-tick)*1000,4)
  result.update(state='completed',weights_verified=True,ram_image_loaded=True,
                bytes=model.size,tensors=len(cache.items[op]['value'][0][1]),sha256=model.sha256,
                preparation_sha256=cache.items[op]['value'][1].pin,rechecked=True,timings=timings,
                loads=cache.loads,hits=cache.hits,observed_at=int(time.time()),
                collection=packet['collection'],torch=model.torch_version)
 except (OSError,Fault,MemoryError,ValueError,RuntimeError,AssertionError) as exc:
  result.update(state='failed',reason=str(exc) if isinstance(exc,Fault) else type(exc).__name__,
                timings=timings,loads=cache.loads,hits=cache.hits)
 finally:
  cache.close()
  result['cache_entries_after_release']=len(cache.items)
 result.update(seconds=round(time.monotonic()-start,4),rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
 save(folder/'prepare.json',wire(result))
 return {k:v for k,v in result.items() if k not in identity}
'''


PROCESS = r'''
code=folder/'code'
mode=packet['mode']
assert packet['pin']==approved and mode==action
identity=dict(target=manifest['target'],node=manifest['node'],batch=batch,pin=approved)
descriptor=dict(**identity,release=req['manifest'])
if mode=='stage':
 assert set(packet)=={'target','node','batch','mode','pin','files'} and free>=1024
 files=packet['files']
 assert sha(wire(files))==approved and set(files)==set(allowlist)
 assert all(re.fullmatch(r'(?:agent_bridge|tests)/(?:[a-z_]+/)?[a-z0-9_]+\.py',n) for n in files)
 assert not os.path.lexists(folder)
 folder.mkdir(mode=0o700)
 private(folder)
 code.mkdir(mode=0o700)
 for name,data in files.items():
  path=code/name
  path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
  private(path.parent)
  save(path,data.encode())
 save(folder/'bundle.json',wire(descriptor))
if not os.path.lexists(folder):
 assert mode=='status'
 result={'state':'absent'}
else:
 private(folder)
 if mode in ('status','stage'):
  try:items=tree(folder)
  except InventoryLimit:
   if mode!='status':raise
   sys.stdout.buffer.write(wire(dict(**identity,state='partial',code='inventory_limit'))+b'\n')
   sys.exit(0)
  summary={n:sha(b) for n,b in items.items()}
  result=dict(state='verified',count=len(items),size=sum(map(len,items.values())),
              inventory=sha(wire(summary)),free_mib=free,code_files=len([n for n in items if n.startswith('code/')]),
              records=sorted(n for n in items if n.count('/')==0)[:12])
  result['proofs']={}
  if 'prepare-intent.json' in items:
   intent=json.loads(items['prepare-intent.json'])
   assert intent['pin']==approved and intent['target']==manifest['target']
   result['prepare']=dict(intent,state='incomplete')
   if 'prepare.json' in items:
    receipt=json.loads(items['prepare.json'])
    assert all(receipt[k]==v for k,v in intent.items()) and receipt['gpu_started'] is receipt['inference'] is False
    result['prepare']=receipt
  for name in ('tests','cpu-1','cpu-2','ouro-1','ouro-2'):
   if name+'.json' in items:
    result[name]=json.loads(items[name+'.json'])
    if name!='tests':
     result['proofs'][name]=proof(items,name,result[name])
     result['proofs'][name]['ticket_sha256']=sha(wire(json.loads(items[name+'/intent.json'])['ticket']))
   elif (folder/name).exists():result[name]={'state':'incomplete'}
  if not items.get('bundle.json'):
   result['state']='incomplete'
  else:
   assert items['bundle.json']==wire(descriptor)
   assert sha(wire({n[5:]:b.decode() for n,b in items.items() if n.startswith('code/')}))==approved
 else:
  assert free>=1024 and read(folder/'bundle.json')==wire(descriptor)
  private(code)
  assert sha(wire({n:b.decode() for n,b in tree(code).items()}))==approved
  os.chdir(folder)
  sys.path.insert(0,str(code))
  from agent_bridge.scheduler import trial_node
  if mode=='prepare':
   result=prepare_only()
  elif mode=='progress':
   from agent_bridge.protocol.dsh import read_markers
   result=read_markers(packet,maintenance_identity)
  elif mode in ('launch','probe') or (mode=='observe' and hasattr(getattr(trial_node,'resources',None),'Supervisor')):
   supervisor=trial_node.resources.Supervisor(maintenance_scope,maintenance_identity)
   result=trial_node.handle(base,folder,manifest,packet,supervisor=supervisor)
  else:
   result=trial_node.handle(base,folder,manifest,packet)
sys.stdout.buffer.write(wire(dict(**identity,**result))+b'\n')
'''


def program(mode, pin=None):
    if mode == "probe" and pin is None:
        return dispatch.SETUP + SETUP + PROBE
    need(mode in ("stage", "tests", "knowledge", "status", "launch", "query", "observe", "probe", "progress", "prepare")
         and type(pin) is str and re.fullmatch("[0-9a-f]{64}", pin), "invalid_trial_mode")
    prefix = dispatch.VERIFY
    names = []
    if mode == "stage":
        files, expected = bundle()
        need(pin == expected, "trial_sources_changed")
        names = sorted(files)
        prefix = prefix.replace("limit=65536", "limit=720000", 1)
    constants = f"\napproved={pin!r}\naction={mode!r}\nallowlist={names!r}\n"
    return prefix + SETUP + constants + ISOLATED + PROOF + (PREPARE if mode=="prepare" else "") + PROCESS


def connect(args, registry, route, parser, name):
    target = gpu.label(name)
    need(args.state is None and registry is not None and registry.is_file()
         and re.fullmatch("[0-9]{8}-[a-z0-9]{1,16}", args.batch), "invalid_trial_request")
    command = ["--target", target, "check"]
    checked = route(parser().parse_args(command), registry, command)
    need(checked["network"] is False and checked["target"] == target, "trial_pair_changed")
    if getattr(args, "action", None) == "gpu-inspect":
        return dispatch.endpoint(registry.parent / "gpu-live", target, registry, True)
    return dispatch.endpoint(registry.parent / "gpu-live", target, registry)


def request(endpoint, batch, mode, **fields):
    config, cid = endpoint
    ids = dict(target=config["target"], node=config["node"], batch=batch)
    packet = dict(ids, mode=mode, **fields)
    if mode == 'observe':
        from uuid import uuid4
        packet['nonce'] = uuid4().hex
    start = time.time_ns()//1_000_000
    mono = time.monotonic()
    try:
        row = dispatch.exchange(config, cid, "phase9", packet)
    except (OSError, subprocess.SubprocessError, ValueError, Fault) as exc:
        if mode in ("status", "probe", "observe", "progress") and isinstance(exc, (OSError, subprocess.SubprocessError)):
            if isinstance(exc, completion.BannerTimeout):
                code = "ssh_banner_timeout"
            elif isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
                code = "timeout"
            elif isinstance(exc, ConnectionError):
                code = getattr(exc, "transport_code", "connection_closed")
            else:
                code = "connection_unavailable"
            error = Fault(code)
            error.stage, error.submission = "transport", "not_submitted"
            if hasattr(exc, "failure_hop"):
                error.failure_hop = exc.failure_hop
            raise error from exc
        if mode in ("status", "probe", "observe", "progress"):
            error = Fault('wrong_execution_container' if str(exc)=='wrong_execution_container'
                          else 'observation_unverified')
            error.stage, error.submission = 'transport', 'not_submitted'
            raise error from exc
        error = Fault("trial_unconfirmed_query_original")
        if hasattr(exc, "transport_code"):
            error.transport_code = exc.transport_code
        if hasattr(exc, "failure_hop"):
            error.failure_hop = exc.failure_hop
        raise error from exc
    end = time.time_ns()//1_000_000
    need(type(row) is dict and all(row.get(k) == v for k, v in ids.items()), "trial_binding_changed")
    if mode != "probe" or "pin" in fields:
        need(row.get("pin") == fields["pin"], "trial_release_changed")
    if mode == 'observe':
        need(row.get('nonce') == packet['nonce'] and row.get('schema') == 'bridge-inspection/1'
             and row.get('submitted') is False and row.get('reservation') is False, 'inspection_receipt_changed')
        sent, _ = dispatch.maintenance.sample_start(mono, start/1000)
        done = time.monotonic()
        row['query_ms'] = round((done-mono)*1000)
        age = round((done-sent)*1000)
        row['gpu']['sample_age_upper_ms'] = age
        row['gpu']['fresh_for_decision'] = age < 5000 and row['gpu']['state'] == 'observed'
        if age >= 5000:
            expire_budget(row.get("resources", {}))
    if mode == "status" and row.get("state") == "verified":
        row["verified_at"] = end // 1000
    if mode == "probe":
        need(type(row["clock_ms"]) is int and 0 <= end-start <= 20000 and
             abs((time.monotonic()-mono)*1000 - (end-start)) < 200, "trial_clock_uncertain")
        row["offset_ms"] = [start-row["clock_ms"]-1, end-row["clock_ms"]+1]
    return row


def reviewed(args, registry):
    root = safe_path(registry.parent / "scheduler" / ("phase9-" + args.batch))
    data = gpu.load(root / "review.json", 4096)
    need(attempts.checksum(data) == args.review_sha256 and data["batch"] == args.batch
         and data["pin"] == args.approve_sha256 and args.target in data["nodes"],
         "trial_review_changed")
    return root, data


def expire_budget(row):
    if "admission" in row:
        row["admission"].update(state="expired", cpu_trial=False, ouro=False, eligible_mib=None)


def capacity(row, kind):
    budget = row.get("admission", {})
    return budget.get("state") == "verified" and budget.get("cpu_trial" if kind == "cpu" else "ouro") is True


def preparation_cost(proof, sample, profile, collection):
    """Only same-batch verified CPU measurements can influence a short-lived route."""
    if not isinstance(proof, dict) or not isinstance(proof.get("timings"), dict):
        return None
    stamp, now = proof.get("observed_at"), sample.get("clock_ms")
    cost = proof["timings"].get("prepare_ms")
    if (proof.get("state") == "completed" and proof.get("weights_verified") is True
            and proof.get("sha256") == profile["model"] and proof.get("torch") == profile["torch"]
            and proof.get("collection") == collection and proof.get("rechecked") is True
            and type(stamp) is type(now) is int and 0 <= now-1000*stamp < 300000
            and type(cost) in (int, float) and 0 < cost <= 45000):
        return cost


def select(samples, kind, cards, queue_seconds=0):
    eligible = [i for i, row in enumerate(samples) if capacity(row, kind)
                and (kind == "cpu" or (row["slot"] and len(row["eligible"]) >= cards))]
    if not eligible and kind == "ouro" and queue_seconds:
        eligible = [i for i, row in enumerate(samples) if capacity(row, kind) and row["slot"]
                    and row.get("possible_cards", 0) >= cards]
    if not eligible:
        return None
    estimates = {i: samples[i].get("prepare_ms") for i in eligible}
    return runtime.rank_preparation(eligible, estimates)[0]


def cpu_ledger(root, review, op):
    """Independent acceptance fixtures only. Real experiments share one authority."""
    if "cpu_checks" not in review:
        return root
    target = review["cpu_checks"].get(op)
    need(target in review["nodes"], "unregistered_cpu_check")
    return safe_path(root / ("cpu-check-" + gpu.label(target)))


def unissued_cpu(root, review, args, primary):
    """Prove the old grant belongs to a *different*, completed synthetic check."""
    op = args.operation_id
    record = gpu.load(root / (op+".json"),8192)
    spec = record["spec"]
    code = "cpu_collision_unproven"
    need(record["target"] == args.target and record["operation_id"] == op == spec["operation_id"]
         and record["review"] == args.review_sha256 and record["endpoint"] == attempts.checksum(primary)
         and spec["kind"] == "cpu" and spec["cards"] == args.cards and spec["targets"] == [args.target], code)
    job = trial_node.workload("cpu",op,spec["targets"],spec["expires"],args.cards,None)
    experiment = planning.experiment(job)
    legacy = attempts.Authority(root)
    need(legacy.store.get(attempts.checksum(["job",op])) is None, code)
    other = legacy.store.get(attempts.checksum(["experiment",experiment]))
    need(other and other["job_id"] != op, code)
    previous = uid(other["job_id"])
    target = review["cpu_checks"].get(previous)
    need(target in review["nodes"] and target != args.target, code)
    prior = gpu.load(root / (previous+".json"),8192)
    need(prior["target"] == target and prior["review"] == args.review_sha256
         and prior["spec"]["kind"] == "cpu" and prior["spec"]["cards"] == args.cards, code)
    task = trial_node.workload("cpu",previous,[target],prior["spec"]["expires"],args.cards,None)
    status = legacy.status(task,attempts.Registration(attempts.checksum(task),args.cards))
    need(status["state"]=="completed" and status["ticket"]["target"]==target
         and status["receipt"]["released"] is True, code)


def delivery(args, registry, route, parser):
    """Resolve only the original operation and its authenticated endpoint. Never grant or acknowledge."""
    need(registry is not None and registry.is_file() and args.state is None
         and re.fullmatch("[0-9]{8}-[a-z0-9]{1,16}", args.batch), "invalid_trial_request")
    op = uid(args.operation_id)
    root = safe_path(registry.parent / "scheduler" / ("phase9-" + args.batch))
    review = gpu.load(root / "review.json", 4096)
    need(review["batch"] == args.batch and attempts.checksum(review) == args.review_sha256,
         "trial_review_changed")
    scoped = cpu_ledger(root, review, op)
    if (scoped / (op+".json")).is_file():
        root = scoped
    record = gpu.load(root / (op + ".json"), 8192)
    spec = record["spec"]
    owner = gpu.label(record["target"])
    need(record["operation_id"] == spec["operation_id"] == op and record["review"] == args.review_sha256
         and args.target == spec["targets"][0] and owner in spec["targets"] and owner in review["nodes"],
         "completion_binding_changed")
    config, cid = connect(args, registry, route, parser, owner)
    need(record["endpoint"] == attempts.checksum((config, cid)), "trial_endpoint_changed")
    model = trial_node.pins(review["profile"], review["nodes"][owner]["driver"], spec["collection"])
    job = trial_node.workload(spec["kind"], op, spec["targets"], spec["expires"], spec["cards"], model,
                              spec.get("input_ids"))
    policy = attempts.Registration(attempts.checksum(job), spec["cards"])
    status = attempts.Authority(root).status(job, policy)
    if "ticket" in status:
        need(status["ticket"]["target"] == owner, "completion_owner_changed")

    def inventory():
        try:
            row = request((config, cid), args.batch, "status", pin=review["pin"])
        except Fault as exc:
            if isinstance(exc.__cause__, (OSError, subprocess.SubprocessError)):
                raise exc.__cause__
            raise
        if row.get("state") == "verified" and status.get("receipt"):
            name = f"{spec['kind']}-{spec['cards']}"
            proof = row["proofs"][name]
            need(row[name]["operation_id"] == op and row[name]["state"] == status["state"]
                 and proof["ticket_sha256"] == attempts.checksum(status["ticket"])
                 and proof["released"] is True, "inventory_operation_mismatch")
        return row

    def local_files():
        from .. import cli
        from ..transports import transfers
        tid = uid(args.transfer_id)
        runtime, adapter, _ = cli.binding(Namespace(target=owner, state=None, action="download"), registry)
        need(adapter is not None, "pinned_routes_required")
        data = transfers.runtime_config(runtime)
        need(data["v2_binding"]["target_label"] == owner
             and data["v2_binding"]["container_id_sha256"] == cid, "delivery_target_changed")
        link = safe_path(root / ("delivery-" + tid + ".json"))
        base = dict(operation_id=op, transfer_id=tid, target=owner, review=args.review_sha256,
                    endpoint=record["endpoint"])
        if args.action == "gpu-receive":
            need(status.get("receipt") and status["state"] in ("completed", "failed"),
                 "delivery_requires_exit")
            folder = safe_path(args.destination)
            identity = dict(base, destination=str(folder),
                            manifest_sha256=completion.fingerprint(args.manifest_sha256))
        else:
            saved = gpu.load(link, gpu.MIB)
            identity = saved["identity"]
            need(all(identity[k] == v for k, v in base.items()), "delivery_link_changed")
            folder = safe_path(identity["destination"])
        need(any(safe_path(p) in folder.parents for p in data["allowed_local_roots"]),
             "download_outside_authorized_roots")
        if args.action == "gpu-receive":
            try:
                with transfers.DataClient(data) as wire:
                    return completion.receive(wire, folder, link, identity)
            except Fault as exc:
                if str(exc) in {"delivery_version_changed", "delivery_link_changed", "delivery_limit",
                                "delivery_local_conflict", "download_target_exists", "transfer_not_verified",
                                "delivery_path_conflict", "download_hash_mismatch", "download_chunk_mismatch"}:
                    raise
                raise Fault("delivery_check_original_transfer") from exc
        items = completion.manifest_files(saved["manifest"], identity["manifest_sha256"])
        return completion.artifacts(folder, items)

    if args.action == "gpu-receive":
        return dict(artifacts=local_files(), submitted=False, automatic_retry=False)
    previous = None
    try:
        saved = gpu.load(root / ("status-" + owner + ".json"), 16384)
        if (saved["batch"] == args.batch and saved["pin"] == review["pin"] and saved["target"] == owner
                and saved["node"] == config["node"] and saved["state"] == "verified"
                and type(saved["verified_at"]) is int and 0 < saved["verified_at"] <= time.time()):
            previous = saved["verified_at"]
    except completion.ERRORS:
        pass
    return completion.summary(status, local_files if args.transfer_id else None,
                              inventory if args.observe else None, previous)


def llm(args, registry, route, parser):
    """An opt-in wait rechecks admission only. Never retry a submission or an unknown result."""
    seconds = getattr(args, "wait_seconds", 0)
    planning.integer(seconds, 0, 180)
    need(not (seconds and args.status), "llm_status_cannot_wait")
    if not seconds:
        return llm_once(args, registry, route, parser)
    deadline = time.perf_counter() + seconds
    checks = 0
    # Fixed backoff also bounds the number of samples if a clock stops advancing.
    for delay in (5, 10, 20, 40, 60, None):
        row = llm_once(args, registry, route, parser)
        checks += 1
        if (delay is None or row.get("query_only") is not False
                or row.get("operation_id") != args.operation_id
                or row.get("state") not in ("waiting_for_gpu", "waiting_for_capacity")
                or row.get("submitted") is not False or row.get("permit_issued") is not False
                or time.perf_counter()+delay >= deadline):
            break
        time.sleep(delay)
        if time.perf_counter() >= deadline:
            break
    return dict(row, admission_checks=checks)


def llm_once(args, registry, route, parser):
    """Resolve the reviewed declaration locally. No task-supplied command, path or backend."""
    need(args.state is None and registry is not None and registry.is_file()
         and re.fullmatch("[0-9]{8}-[a-z0-9]{1,16}", args.batch), "invalid_trial_request")
    op = uid(args.operation_id)
    root = safe_path(registry.parent / "scheduler" / ("phase9-" + args.batch))
    review = gpu.load(root / "review.json", 4096)
    need(review["batch"] == args.batch and attempts.checksum(review) == args.review_sha256,
         "trial_review_changed")
    jobs = review.get("jobs")
    need(type(jobs) is dict and type(jobs.get(op)) is dict, "llm_unregistered_operation")
    job = jobs[op]
    predict = job.get("task") == ouro.PREDICT
    fields = {"task", "cards", "targets", "model"}
    if "queue_seconds" in job:
        planning.integer(job["queue_seconds"], 1, 15)
        fields.add("queue_seconds")
    need(set(job) == (fields | {"input_ids"} if predict else fields)
         and job["model"] == "Ouro-1.4B" and job["task"] in (ouro.TASK, ouro.PREDICT),
         "llm_unregistered_task")
    if predict:
        ouro.token_params(job["input_ids"])
    planning.integer(job["cards"], 1, 2)
    targets = job["targets"]
    observers = review.get("observers", {})
    need(type(observers) is dict and type(targets) is list and 1 <= len(targets) <= 4-len(observers)
         and targets[0] == args.target and not set(observers).intersection(targets)
         and all(gpu.label(t) in review["nodes"] for t in targets)
         and len(set(targets)) == len(targets), "llm_target_mismatch")
    record = safe_path(root / (op + ".json"))
    owner = args.target
    query = record.exists() or args.status
    if args.status and not record.exists():
        store = attempts.Store(root)
        queue = store.get(attempts.checksum(["queued", op]))
        need(queue is not None, "llm_no_local_intent")
        need(queue["review"] == args.review_sha256 and type(queue["since_ns"]) is int
             and 0 < queue["since_ns"] <= time.time_ns(), "trial_queue_changed")
        need(store.get(attempts.checksum(["job", op])) is None and not record.exists(),
             "trial_reconcile_original")
        return dict(state="queued" if time.time()+150 <= review["until"] else "review_expired",
                    operation_id=op, query_only=True, automatic_retry=False, submitted=False,
                    permit_issued=False, queued_at_ns=queue["since_ns"],
                    waited_ms=(time.time_ns()-queue["since_ns"])//1000000)
    if query:
        need(record.is_file(), "llm_no_local_intent")
        previous = gpu.load(record, 8192)
        owner = previous["target"]
        spec = previous["spec"]
        need(owner in targets and spec["targets"] == targets and spec["cards"] == job["cards"]
             and spec["kind"] == "ouro" and spec.get("input_ids") == job.get("input_ids"),
             "llm_intent_mismatch")
    else:
        need(bundle()[1] == review["pin"], "trial_sources_changed")
        need(int(time.time()) + 150 <= review["until"], "trial_review_expired")
    command = Namespace(**dict(vars(args), target=owner, approve_sha256=review["pin"],
                                mode="reconcile" if query else "ouro", cards=job["cards"],
                                also_target=targets[1] if len(targets) >= 2 else None,
                                execution_targets=targets,
                                queue_seconds=job.get("queue_seconds", 0), input_ids=job.get("input_ids")))
    primary = connect(command, registry, route, parser, owner)
    row = coordinate(command, primary, registry, route, parser)
    if row["state"] not in ("waiting_for_gpu", "waiting_for_capacity"):
        row["target"] = gpu.load(record, 8192)["target"]
    if row["state"] == "completed":
        row["reference_verified"] = not predict or job["input_ids"] == list(ouro.IDS)
    return dict(row, automatic_retry=False, query_only=query)


def discover(routes, readers, probe, kind, cards):
    """Only read jobs run concurrently. No worker may grant, launch or write the ledger."""
    samples = [dict(target=cfg["target"], eligible=[], unavailable="deadline")
               for cfg, _ in routes]
    reports = {cfg["target"]: "pending" for cfg, _ in readers}
    transient = {"timeout", "connection_closed", "connection_unavailable", "ssh_banner_timeout",
                 "ssh_banner_closed", "ssh_proxy_forward_failed", "ssh_maxstartups"}

    def observe(endpoint):
        cfg, _ = endpoint
        row = request(endpoint, cfg["batch"], "observe", pin=cfg["pin"],
                      model=None, collection="models", headers=False, kv=None)
        return row["gpu"]["state"]

    cutoff = time.perf_counter() + 9

    def bounded(fn, item):
        token = dispatch.DISCOVERY_DEADLINE.set(cutoff)
        try:
            return fn(item)
        finally:
            dispatch.DISCOVERY_DEADLINE.reset(token)

    executor = ThreadPoolExecutor(max_workers=4)
    try:
        until = cutoff
        pending = {executor.submit(bounded, probe, item): i for i, item in enumerate(routes)}
        pending.update({executor.submit(bounded, observe, item): item[0]["target"] for item in readers})
        while any(type(i) is int for i in pending.values()):
            done, _ = wait(pending, timeout=max(0, until-time.perf_counter()), return_when=FIRST_COMPLETED)
            if not done:
                break
            for future in done:
                i = pending.pop(future)
                try:
                    value = future.result()
                except Fault as exc:
                    if str(exc) not in transient:
                        raise
                    if type(i) is int:
                        samples[i]["unavailable"] = str(exc)
                    else:
                        reports[i] = str(exc)
                    continue
                if type(i) is str:
                    reports[i] = value
                    continue
                samples[i] = value
                # Give near-simultaneous results a short tie-break window. Never
                # wait for a slow peer to finish before dispatching a ready group.
                if (select([value], kind, cards) is not None
                        and time.perf_counter() < value["ready_until"]):
                    until = min(until, time.perf_counter()+.15)
                elif capacity(value, kind) and time.perf_counter()+.25 < value["ready_until"]:
                    until = min(until, value["ready_until"]-.25)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)
    return samples, reports


def coordinate(args, primary, registry, route, parser):
    """One durable authority. An uncertain launch can only be queried by the original ID."""
    root, review = reviewed(args, registry)
    need("jobs" not in review or args.action == "gpu-llm", "llm_registered_entry_required")
    op = uid(args.operation_id)
    recover = getattr(args,"recover_unissued_cpu",False)
    need(not recover or ("cpu_checks" in review and args.mode == "cpu"), "cpu_recovery_scope")
    if "cpu_checks" in review:
        need(args.mode in ("cpu", "reconcile") and not args.also_target
             and review["cpu_checks"].get(op) == args.target, "unregistered_cpu_check")
        scoped = cpu_ledger(root, review, op)
        if args.mode == "reconcile":
            if (scoped / (op+".json")).is_file():
                root = scoped
        else:
            if recover:
                unissued_cpu(root,review,args,primary)
            else:
                need(not (root / (op+".json")).exists(), "trial_reconcile_original")
            scoped.mkdir(mode=0o700, exist_ok=True)
            root = scoped
    pin = args.approve_sha256
    path = safe_path(root / (op + ".json"))
    book = attempts.Authority(root)
    if args.mode == "reconcile":
        record = gpu.load(path, 8192)
        need(record["target"] == args.target and record["review"] == args.review_sha256
             and record["operation_id"] == op, "trial_wrong_owner")
        chosen = primary
    else:
        need(not path.exists() and args.cards in (1, 2), "trial_reconcile_original")
        routes = [primary]
        peers = getattr(args, "execution_targets", [])[1:] or ([args.also_target] if args.also_target else [])
        for peer in peers:
            need(peer in review["nodes"] and peer != args.target, "trial_invalid_peer")
            routes.append(connect(args, registry, route, parser, peer))
        readers = []
        if args.action == "gpu-llm":
            for label, checksum in review.get("observers", {}).items():
                read = Namespace(**dict(vars(args), action="gpu-inspect"))
                endpoint = connect(read, registry, route, parser, label)
                need(endpoint[0].get("scope") == "inspection_only"
                     and attempts.checksum(endpoint) == checksum, "trial_observer_changed")
                readers.append(endpoint)
        targets = [cfg["target"] for cfg, _ in routes]
        all_routes = routes + readers
        need(len({cfg["node"] for cfg, _ in all_routes}) == len(all_routes)
             and len({cid for _, cid in all_routes}) == len(all_routes), "trial_duplicate_endpoint")
        queued = None
        if args.action == "gpu-llm":
            key = attempts.checksum(["queued", op])
            queued = book.store.get(key)
            if queued is None:
                queued = dict(review=args.review_sha256, since_ns=time.time_ns())
                book.store.put(key, queued)
            need(queued["review"] == args.review_sha256 and 0 < queued["since_ns"] <= time.time_ns(),
                 "trial_queue_changed")
        name = f"{args.mode}-{args.cards}"
        def verify(item):
            check = request(item, args.batch, "status", pin=pin)
            need(check["state"] == "verified" and check.get("tests", {}).get("state") == "passed"
                 and name not in check, "trial_not_ready_or_used")
            if recover:
                need(not any(k in check for k in ("cpu-1","cpu-2")) and check.get("proofs")=={},
                     "cpu_collision_unproven")
            return check.get("prepare")

        def probe(item):
            proof = verify(item)
            start = time.monotonic()
            ready_until = time.perf_counter() + pool.MAX_SNAPSHOT_AGE
            sample = dict(request(item, args.batch, "probe", pin=pin),
                          deadline=start + pool.MAX_SNAPSHOT_AGE, ready_until=ready_until)
            need(sample["target"] == item[0]["target"], "trial_binding_changed")
            cfg = review["nodes"][sample["target"]]
            need(sample["exists"] and sample["driver"] == cfg["driver"]
                 and sample["torch"] == review["profile"]["torch"], "trial_node_changed")
            if args.mode == "ouro":
                sample["prepare_ms"] = preparation_cost(proof, sample, review["profile"], cfg["collection"])
            return sample

        samples, reports = discover(routes, readers, probe, args.mode, args.cards)
        stale = []
        now_mono = time.monotonic()
        for sample in samples:
            if "unavailable" in sample:
                continue
            if now_mono >= sample["deadline"]:
                stale.append(sample["target"])
                sample["eligible"] = []
                expire_budget(sample)
        queue_seconds = getattr(args, "queue_seconds", 0)
        index = select(samples, args.mode, args.cards, queue_seconds)
        observed = {s["target"]: None if s["target"] in stale or "unavailable" in s else s["eligible"]
                    for s in samples}
        decision = dict(observers=reports,
                        unavailable={s["target"]:s["unavailable"] for s in samples if "unavailable" in s},
                        estimates_ms={s["target"]:s.get("prepare_ms") for s in samples})
        if queued:
            decision.update(queued_at_ns=queued["since_ns"],
                            waited_ms=(time.time_ns()-queued["since_ns"])//1000000)
        if index is None:
            state = "waiting_for_gpu" if any(capacity(s, args.mode) for s in samples) else "waiting_for_capacity"
            return dict(state=state, observed=observed, expired_targets=stale, operation_id=op,
                        admission={s["target"]: s.get("admission") for s in samples},
                        decision=decision, permit_issued=False, submitted=False)
        chosen = routes[index]
        target = targets[index]
        cfg = review["nodes"][target]
        now = int(time.time())
        need(now+150 <= review["until"], "trial_review_expired")
        spec = dict(kind=args.mode, cards=args.cards, operation_id=op, targets=targets, expires=now+150,
                    profile=review["profile"], collection=cfg["collection"], offset=samples[index]["offset_ms"])
        if getattr(args, "input_ids", None) is not None:
            spec["input_ids"] = args.input_ids
        if queue_seconds:
            spec["queue_seconds"] = queue_seconds
        record = dict(target=target, review=args.review_sha256, operation_id=op, spec=spec,
                      observed=observed, decision=decision, endpoint=attempts.checksum(chosen))
    need(record["endpoint"] == attempts.checksum(chosen), "trial_endpoint_changed")
    spec = record["spec"]
    target = record["target"]
    model = trial_node.pins(review["profile"], review["nodes"][target]["driver"], spec["collection"])
    job = trial_node.workload(spec["kind"], op, spec["targets"], spec["expires"], spec["cards"], model,
                              spec.get("input_ids"))
    policy = attempts.Registration(attempts.checksum(job), spec["cards"])
    if args.mode != "reconcile":
        need(book.status(job,policy) == dict(state="waiting",generation=0), "trial_reconcile_original")
        need(time.perf_counter() < samples[index]["ready_until"], "trial_sample_expired")
        planning.persist(path, record)
        book.grant(job, policy, target, now=now, until=now+90, expected_generation=0)
    status = attempts.Authority(root).status(job, policy)
    ticket = status.get("ticket")
    need(ticket and ticket["target"] == target, "trial_missing_grant")
    if args.mode != "reconcile":
        need(status["state"] == "unresolved", "trial_reconcile_original")
        result = request(chosen, args.batch, "launch", pin=pin, spec=spec, ticket=ticket,
                         committed=status)
    else:
        result = request(chosen, args.batch, "query", pin=pin, spec=spec, ticket=ticket)
    need(result["operation_id"] == op, "trial_operation_changed")
    if result["state"] == "reconcile":
        return result
    receipt = result["receipt"]
    need(attempts.validate_receipt(ticket, receipt) == result["state"], "trial_bad_receipt")
    if result["state"] == "completed":
        if job["task"] == ouro.PREDICT:
            expected = ouro.prediction_digest(job, result["next_token_id"])
        else:
            expected = (model.logits_sha256 if spec["kind"] == "ouro"
                        else digest(encoded([op, 1024*1023//2])))
        need(result["result_sha256"] == expected and result["exit_codes"] == [0]*policy.cards
             and len(result["first_work_ms"]) == policy.cards, "trial_invalid_proof")

    class Receiver:
        def query(self, task, rule, grant):
            need(task == job and rule == policy and grant == ticket, "trial_receipt_changed")
            return receipt
    node = Receiver()
    node.target = target
    final = book.acknowledge(job, policy, ticket, node)
    need(final["receipt"] == receipt, "trial_conflicting_receipt")
    return dict({k:v for k,v in result.items() if k != "receipt"}, observed=record["observed"],
                decision=record.get("decision"), attempt_id=ticket["attempt_id"],
                acknowledged=True, reason=receipt["reason"])


def prepare_only(args, registry, primary):
    root = safe_path(registry.parent / "scheduler" / ("phase9-" + args.batch))
    review = gpu.load(root / "prepare-review.json",4096)
    op = uid(args.operation_id)
    need(review["schema"]=="bridge-ram-check/1" and attempts.checksum(review)==args.review_sha256
         and review["batch"]==args.batch and review["pin"]==args.approve_sha256
         and review["program"]==digest(PREPARE.encode()) and int(time.time())+60<=review["until"]
         and not args.cards and not args.also_target, "prepare_review_changed")
    node = review["nodes"][args.target]
    need(node["operation_id"]==op, "unregistered_ram_check")
    path = safe_path(root / ("prepare-"+op+".json"))
    intent = dict(target=args.target,operation_id=op,review=args.review_sha256)
    expected = getattr(args,"confirm_unstarted_prepare",None)
    if expected is None:
        need(not path.exists(),"trial_reconcile_original")
        planning.persist(path,intent)
    else:
        # The remote program must exclusively persist prepare-intent BEFORE opening weights.
        # This path never applies to GPU launches, a pending intent, or a partial inventory.
        code = "prepare_not_proven_unstarted"
        need(re.fullmatch("[0-9a-f]{64}", expected) and path.is_file()
             and gpu.load(path,4096)==intent and time.time()-path.stat().st_mtime>105, code)
        current = request(primary,args.batch,"status",pin=review["pin"])
        need(current.get("state")=="verified" and current.get("inventory")==expected
             and current.get("records")==["bundle.json","tests.json"] and "prepare" not in current
             and current.get("tests",{}).get("state")=="passed" and current.get("proofs")=={}
             and int(time.time())+60<=review["until"], code)
    row = request(primary,args.batch,"prepare",pin=review["pin"],operation_id=op,review=args.review_sha256,
                  profile=review["profile"],collection=node["collection"],driver=node["driver"])
    need(row["operation_id"]==op and row["review"]==args.review_sha256 and row["gpu_started"] is False
         and row["inference"] is False and row["state"] in ("completed","failed","waiting_for_capacity"),
         "prepare_receipt_changed")
    if row["state"]=="completed":
        need(row["sha256"]==review["profile"]["model"] and row["tensors"]==len(ouro.layout())
             and row["hits"]==row["loads"]==1 and row["cache_entries_after_release"]==0
             and row["weights_verified"] is row["ram_image_loaded"] is row["rechecked"] is True,
             "prepare_receipt_changed")
    return row


def run(args, registry, route, parser):
    primary = connect(args, registry, route, parser, args.target)
    mode, pin = args.mode, args.approve_sha256
    need(getattr(args,"confirm_unstarted_prepare",None) is None or mode=="prepare",
         "prepare_recovery_scope")
    if mode == "probe":
        return request(primary, args.batch, mode)
    if mode == "status":
        return request(primary, args.batch, mode, pin=pin)
    if mode == "reconcile":
        # A new checkout must not prevent readback of a previously approved bundle.
        return coordinate(args, primary, registry, route, parser)
    files, expected = bundle()
    if mode == "plan":
        return dict(sha256=expected, files=len(files), bytes=sum(len(t.encode()) for t in files.values()),
                    network=False)
    need(pin == expected, "trial_sources_changed")
    if mode == "prepare":
        return prepare_only(args,registry,primary)
    if mode in ("stage", "tests", "knowledge"):
        extra = dict(files=files) if mode == "stage" else {}
        if mode == "knowledge":
            _, review = reviewed(args, registry)
            need(review["nodes"][args.target]["installed_reader"] is True, "trial_reader_unavailable")
            extra = dict(reader=review["reader"], revision=review["revision"])
        return request(primary, args.batch, mode, pin=pin, **extra)
    return coordinate(args, primary, registry, route, parser)

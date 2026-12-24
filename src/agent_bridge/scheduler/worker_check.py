"""A bounded, CPU-only check of Linux primitives inside one pinned live container."""
import subprocess
from uuid import uuid4

from .. import gpu
from ..protocol.core import Fault, digest, need
from ..protocol.message_v2 import exact
from . import dispatch, planning

# Fixed maintenance program after dispatch.SETUP. All synthetic locks are anonymous.
# No queue, execution handler, GPU API, user file, interpreter input or persistent state.
PROBE = r'''
import fcntl, resource, signal, time
assert manifest['schema']=='bridge-live-pool/1' and req['verb']=='worker-check'
assert set(req['packet'])=={'nonce'}
nonce=req['packet']['nonce']
assert re.fullmatch('[0-9a-f]{32}',nonce)
assert len(os.listdir('/proc/self/task'))==1 and signal.getsignal(signal.SIGCHLD)==signal.SIG_DFL
fs=os.statvfs(base)
free_mib=fs.f_bavail*fs.f_frsize//1048576
assert free_mib>0
def trial(case):
 locks=[]
 contenders=[]
 for i in range(2):
  fd=os.memfd_create('bridge-test-slot',os.MFD_CLOEXEC)
  fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
  locks.append(fd)
  contenders.append(os.open('/proc/self/fd/'+str(fd),os.O_RDWR|os.O_CLOEXEC))
 go,ready=os.pipe2(os.O_CLOEXEC)
 rx,tx=os.pipe2(os.O_NONBLOCK|os.O_CLOEXEC)
 pid=os.fork()
 if pid==0:
  try:
   os.close(rx)
   os.close(ready)
   for fd in contenders:os.close(fd)
   signal.signal(signal.SIGALRM,signal.SIG_DFL)
   signal.pthread_sigmask(signal.SIG_UNBLOCK,{signal.SIGALRM})
   signal.alarm(3)
   resource.setrlimit(resource.RLIMIT_CORE,(0,0))
   resource.setrlimit(resource.RLIMIT_CPU,(1,1))
   resource.setrlimit(resource.RLIMIT_AS,(128*1048576,128*1048576))
   os.sched_setaffinity(0,{min(os.sched_getaffinity(0))})
   os.environ.clear()
   os.environ['CUDA_VISIBLE_DEVICES']=''
   assert os.read(go,1)==b'1'
   if case==1:os._exit(17)
   if case==2:
    signal.setitimer(signal.ITIMER_REAL,0.15)
    signal.pause()
    os._exit(70)
   data=sha(('bridge-worker-check/1/'+nonce).encode()).encode()
   assert os.write(tx,data)==64
   os._exit(0)
  except BaseException:
   os._exit(71)
 os.close(go)
 os.close(tx)
 for fd in locks:os.close(fd)
 blocked=0
 try:
  for fd in contenders:
   try:fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
   except BlockingIOError:blocked+=1
  assert blocked==2
  assert os.write(ready,b'1')==1
 finally:
  os.close(ready)
  waited,status,usage=os.wait4(pid,0)
 assert waited==pid
 code=os.waitstatus_to_exitcode(status)
 data=os.read(rx,65)
 os.close(rx)
 assert code==(0,17,-signal.SIGALRM)[case] and len(data)==(64 if case==0 else 0)
 for fd in contenders:
  fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
  os.close(fd)
 return dict(code=code,held=blocked,released=2,proof=data.decode('ascii'),
             peak_kib=usage.ru_maxrss,cpu_us=round((usage.ru_utime+usage.ru_stime)*1000000))
start=time.monotonic_ns()
results=[trial(i) for i in range(3)]
result=dict(schema='bridge-worker-check/1',target=manifest['target'],node=manifest['node'],
            results=results,free_mib=free_mib,elapsed_us=(time.monotonic_ns()-start)//1000,
            gpu=False,submitted=False,persistent=False)
sys.stdout.buffer.write(encoded(result)+b'\n')
'''


def verify(row, target, node, nonce):
    exact(row, {"schema", "target", "node", "results", "free_mib", "elapsed_us",
                "gpu", "submitted", "persistent"}, "invalid_worker_check")
    need(row["schema"] == "bridge-worker-check/1" and row["target"] == target
         and row["node"] == node and row["gpu"] is row["submitted"] is row["persistent"] is False,
         "worker_check_binding")
    planning.integer(row["free_mib"], high=2**63-1)
    planning.integer(row["elapsed_us"], 100_000, 35_000_000)
    results = row["results"]
    need(type(results) is list and len(results) == 3, "worker_check_incomplete")
    proof = digest(("bridge-worker-check/1/" + nonce).encode("ascii"))
    for case, code in zip(results, (0, 17, -14)):
        exact(case, {"code", "held", "released", "proof", "peak_kib", "cpu_us"},
              "invalid_worker_case")
        need(type(case["code"]) is int and case["code"] == code
             and case["proof"] == (proof if code == 0 else ""), "worker_check_outcome")
        for name in ("held", "released"):
            planning.integer(case[name], 2, 2)
        planning.integer(case["peak_kib"], 1, 128*1024)
        planning.integer(case["cpu_us"], 0, 1_000_000)
    return dict(schema=row["schema"], target=target, exit_codes=[c["code"] for c in results],
                locks_per_case=2, all_released=True, free_mib=row["free_mib"],
                elapsed_us=row["elapsed_us"], child_peak_kib=max(c["peak_kib"] for c in results),
                child_cpu_us=sum(c["cpu_us"] for c in results), gpu=False, submitted=False,
                persistent=False, automatic_retry=False)


def run(args, registry, route, parser):
    target = gpu.label(args.target)
    need(args.state is None and registry is not None and registry.is_file(), "missing_worker_binding")
    command = ["--target", target, "check"]
    check = route(parser().parse_args(command), registry, command)
    need(check["target"] == target and check["network"] is False, "worker_check_binding")
    config, cid = dispatch.endpoint(registry.parent / "gpu-live", target, registry)
    nonce = uuid4().hex
    try:
        row = dispatch.exchange(config, cid, "worker-check", dict(nonce=nonce))
    except (OSError, ValueError, subprocess.SubprocessError, Fault) as exc:
        raise Fault("worker_check_unconfirmed") from exc
    return verify(row, target, config["node"], nonce)

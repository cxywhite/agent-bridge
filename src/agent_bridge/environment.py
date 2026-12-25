"""Read-only environment probe. The interpreter is chosen by the trusted launcher."""
import importlib.metadata as metadata
import importlib.util
import os
from pathlib import Path
import re
import site
import sys
import time

# Reviewed Linux subset of SakanaAI/doc-to-lora@baa85db4d5df9b29d618af432d6ebf28b3ad5a29.
LOCK_SHA256 = "aad28ccd5f4acb3f555743ece818ffc9d6553ed4370ff69cc2a5001cf7003394"
PINS = {"torch": "2.6.0", "transformers": "4.51.3", "peft": "0.15.2", "accelerate": "1.6.0"}


def capability(name):
    try:
        return "allowed" if importlib.util.find_spec(name) else "missing"
    except (ImportError, ValueError, OSError):
        return "unknown"


def creation(policy, partial=None):
    checks = {k: policy.get(k, "unknown") for k in ("workspace_create", "symlink")}
    checks.update(venv=capability("venv"), ensurepip=capability("ensurepip"))
    blocked = next((k for k, v in checks.items() if v in ("denied", "missing")), None)
    unknown = next((k for k, v in checks.items() if v != "allowed"), None)
    action = "review_partial_directory" if partial else (
        "request_separate_maintenance_authorization" if unknown else "review_creation_scope")
    return dict(checks=checks, stage=blocked or unknown, partial=partial, next_action=action,
                state="blocked" if blocked or partial else "unknown" if unknown else "supported")


def versions(name):
    # metadata.distributions can silently skip unreadable directories.
    for entry in sys.path:
        if not entry:
            continue
        try:
            if os.path.isdir(entry):
                with os.scandir(entry) as entries:
                    next(entries, None)
            else:
                os.stat(entry)
        except FileNotFoundError:
            continue
    found = set()
    for dist in metadata.distributions(name=name):
        version = dist.version
        if not version or not re.fullmatch(r"[A-Za-z0-9.+_-]{1,96}", version):
            return None
        found.add(version)
    return found


def compare(name, expected):
    try:
        seen = versions(name)
    except (OSError, ValueError, TypeError, KeyError, UnicodeError):
        seen = None
    installed = next(iter(seen)) if seen and len(seen) == 1 else None
    state = "unknown"
    if installed:
        state = "match" if installed == expected else "mismatch"
    elif seen == set():
        state = "missing"
    return dict(package=name, expected=expected, installed=installed, state=state,
                source="importlib.metadata")


def observe(details=False, expected_prefix=None, policy=None):
    applicable = sys.platform == "linux" and sys.version_info >= (3, 10)
    isolated = False
    if expected_prefix is not None:
        prefix = Path(expected_prefix)
        isolated = (Path(sys.prefix) == prefix and sys.prefix != sys.base_prefix
                    and site.ENABLE_USER_SITE is False and sys.flags.isolated == 1
                    and all(prefix in Path(p).parents for p in sys.path
                            if p.endswith(("site-packages", "dist-packages"))))
    rows = [compare(k, v) for k, v in PINS.items()] if applicable else []
    sufficient = bool(rows) and all(r["state"] == "match" for r in rows)
    return dict(observed_at=int(time.time()), python=list(sys.version_info[:3]),
                valid_for_seconds=60, role="maintenance_observer",
                interpreter="system" if expected_prefix is None else "isolated",
                isolation_verified=isolated, creation=creation(policy or {}),
                lock_sha256=LOCK_SHA256, scope="doc-to-lora-four-pins", applicable=applicable,
                dependencies_satisfied=(None if not applicable or any(r["state"] == "unknown" for r in rows)
                                        else sufficient),
                isolation_and_pins_verified=isolated and sufficient,
                packages=[r for r in rows if details or r["state"] != "match"])


# Executed only through maintenance.invoke after the pinned route and container checks.
PROBE = r'''
import json,os,stat,sys,hashlib,signal,resource
from pathlib import Path
signal.alarm(12)
resource.setrlimit(resource.RLIMIT_AS,(512*1048576,)*2)
resource.setrlimit(resource.RLIMIT_CORE,(0,0))
assert maintenance_scope and maintenance_scope['memory_bytes']>=512*1048576
assert maintenance_scope['identity']==maintenance_identity
q=json.loads(sys.stdin.buffer.read(1024))
base=Path('/root/test_agent/work')/('bridge-phase9-'+q['batch'])
for line in Path('/proc/self/mountinfo').read_text().splitlines():
    p=Path(line.split()[4])
    assert p==Path('/') or (p!=base and p not in base.parents and base not in p.parents)
for p in (*reversed(base.parents),base):
    s=p.lstat()
    assert stat.S_ISDIR(s.st_mode) and not s.st_mode&0o022 and s.st_uid==0
assert not s.st_mode&0o077
p=base/'environment.py'
s=p.lstat()
assert stat.S_ISREG(s.st_mode) and s.st_nlink==1 and s.st_uid==0 and not s.st_mode&0o022 and s.st_size<=65536
body=p.read_bytes()
assert hashlib.sha256(body).hexdigest()==q['sha256']
ns={'__name__':'probe'}
exec(compile(body,'environment.py','exec'),ns)
if q['interpreter']=='system':
    print(json.dumps(ns['observe'](q['details'])))
else:
    import subprocess
    v=base/'empty'
    exe=v/'bin/python3'
    packages=v/'lib'/('python%d.%d'%sys.version_info[:2])/'site-packages'
    for path in (v,exe,packages,v/'pyvenv.cfg'):
        assert path.resolve(strict=True)==path and path.stat().st_uid==0
    assert not list(packages.iterdir())
    assert 'include-system-site-packages = false' in (v/'pyvenv.cfg').read_text().splitlines()
    assert exe.stat().st_size==Path(sys.executable).stat().st_size
    assert exe.read_bytes()==Path(sys.executable).read_bytes()
    code=body+b'\nimport json\nprint(json.dumps(observe(sys.argv[2]=="1",sys.argv[1])))'
    child=subprocess.run([str(exe),'-I','-B','-',str(v),str(int(q['details']))],
                         input=code,timeout=6,check=True,capture_output=True)
    result=json.loads(child.stdout)
    assert result['isolation_verified']
    print(json.dumps(result))
'''


def remote(args, registry):
    from .scheduler import dispatch, maintenance
    from .protocol.core import digest, encoded, need, safe_path, strict_json_loads
    need(registry and re.fullmatch(r"[0-9]{8}-[a-z0-9]{1,16}", args.batch), "invalid_environment_batch")
    cfg, cid = dispatch.endpoint(registry.parent / "gpu-live", args.target, registry, True)
    payload = dict(batch=args.batch, details=args.details, interpreter=args.interpreter,
                   sha256=digest(safe_path(__file__).read_bytes()))
    raw, _ = maintenance.invoke(cfg["alias"], cid, PROBE, encoded(payload), timeout=20,
                                readonly=True, with_budget=True)
    result = strict_json_loads(raw)
    need(result["lock_sha256"] == LOCK_SHA256, "environment_lock_changed")
    return dict(result, target=args.target)

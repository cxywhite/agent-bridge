"""Offline bundle transport and per-route, append-only Linux client selection."""
import argparse
import base64
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import uuid4

if __package__:
    from . import release
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import release

require = release.require
MAX_PACKET = 16 * 1024 * 1024


def check_id(commit, digest):
    require(re.fullmatch("[0-9a-f]{40}", commit) and
            re.fullmatch("[0-9a-f]{64}", digest), "bad_release_id")


def pack(bundle, commit, digest):
    release.verify(bundle, commit, digest)
    records = json.loads((bundle / "manifest.json").read_bytes())["files"]
    packet = json.dumps({n: base64.b64encode((bundle / "source" / n).read_bytes()).decode()
                         for n in records}).encode()
    require(len(packet) <= MAX_PACKET, "packet_too_large")
    return packet


def unpack(packet, commit, digest):
    check_id(commit, digest)
    require(len(packet) <= MAX_PACKET, "packet_too_large")
    values = json.loads(packet)
    release.valid_files(values)
    files = {n: base64.b64decode(v, validate=True) for n, v in values.items()}
    require(release.sha(release.manifest_bytes(commit, files)) == digest, "wrong_packet")
    return files


def private(path):
    release.check_path(path)
    st = path.stat()
    require(path.is_dir() and st.st_uid == os.geteuid() and not st.st_mode & 0o077
            and not path.is_mount(), "private_local_directory_required")


@contextmanager
def lock(path, exclusive):
    import fcntl
    private(path)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX | fcntl.LOCK_NB) if exclusive else fcntl.LOCK_SH)
        except BlockingIOError:
            raise ValueError("route_busy") from None
        yield
    finally:
        os.close(fd)


def history(route):
    rows = []
    for n, entry in enumerate(sorted(route.iterdir()), 1):
        private(entry)
        parts = entry.name.split("-")
        require(len(parts) == 3 and parts[0] == f"{n:08d}", "invalid_history")
        check_id(*parts[1:])
        rows.append(parts[1:])
    return rows


def record(route, version, generation):
    check_id(*version)
    rows = history(route)
    require(len(rows) == generation, "stale_generation")
    require(not rows or rows[-1] != version, "already_active")
    # A single non-replacing directory creation publishes the entire decision.
    name = f"{generation + 1:08d}-" + "-".join(version)
    (route / name).mkdir(mode=0o700)
    fd = os.open(route, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    require(history(route) == rows + [version], "selection_readback_failed")


def pinned(rows, argv, pins):
    # Pin existing operation/transfer IDs without persisting their raw values.
    ids = []
    for i, arg in enumerate(argv):
        for key in ("--operation-id", "--transfer-id"):
            if arg == key and i + 1 < len(argv):
                ids.append(argv[i + 1])
            elif arg.startswith(key + "="):
                ids.append(arg.split("=", 1)[1])
    require(len(ids) <= 1, "ambiguous_identifier")
    if ids and release.sha(ids[0].encode()) in pins:
        return rows[0]
    return rows[-1]


def runtime_files(bundle):
    files = json.loads((bundle / "manifest.json").read_bytes())["files"]
    tools = {"src/agent_bridge/release.py", "src/agent_bridge/rollout.py"}
    return {n: v for n, v in files.items()
            if n == "bridge.py" or (n.startswith("src/") and n not in tools)}


class Manager:
    def __init__(self, home):
        require(sys.platform == "linux" and sys.flags.isolated and sys.dont_write_bytecode,
                "linux_isolated_mode_required")
        self.home = home
        private(home)
        self.registry = home.parent / "registry.json"
        private(home.parent)
        release.check_path(self.registry)
        pin = home / "registry.sha256"
        release.check_path(pin)
        raw = self.registry.read_bytes()
        require(release.sha(raw) == pin.read_text().strip(), "registry_drift")
        config = json.loads(raw)
        require(config["platform"] == "linux" and config["kind"] == "native",
                "native_registry_required")
        self.routes = config["routes"]

    def route(self, target):
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", target)
                and target in self.routes and self.routes[target]["target"] == target,
                "unknown_target")
        route = self.home / "routes" / target
        private(route)
        return route

    def verified(self, version):
        check_id(*version)
        bundle = self.home / "releases" / version[0]
        private(bundle)
        release.verify(bundle, *version)
        private(self.home / "passed" / "-".join(version))
        return bundle

    def stage(self, version, packet):
        files = unpack(packet, *version)
        for name in ("releases", "trials", "passed"):
            private(self.home / name)
        bundle = self.home / "releases" / version[0]
        with lock(self.home / "releases", True):
            if not bundle.exists():
                release.build(bundle, version[0], files)
            release.verify(bundle, *version)
            mark = self.home / "passed" / "-".join(version)
            if not mark.exists():
                trial = self.home / "trials" / uuid4().hex
                release.build(trial, version[0], files)
                release.verify(trial, *version)
                test = subprocess.run([sys.executable, "-I", "-B", "tests/run.py"],
                                      cwd=trial / "source", stdout=subprocess.PIPE,
                                      stderr=subprocess.STDOUT, timeout=180)
                release.create(trial / "test.log", test.stdout)
                require(test.returncode == 0 and re.search(rb"Ran [1-9]\d* tests?", test.stdout)
                        and test.stdout.rstrip().endswith(b"OK"), "offline_tests_failed")
                release.verify(bundle, *version)
                mark.mkdir(mode=0o700)
        return release.verify(self.verified(version), *version)

    def preflight(self, target, version):
        self.route(target)
        root = self.verified(version) / "source"
        code = ("import sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
                "from agent_bridge.cli import main;"
                "raise SystemExit(main(['--target',sys.argv[2],'check'],registry=Path(sys.argv[3])))")
        p = subprocess.run([sys.executable, "-I", "-B", "-c", code,
                            str(root / "src"), target, str(self.registry)],
                           capture_output=True, timeout=30)
        require(p.returncode == 0, "binding_check_failed")
        result = json.loads(p.stdout)
        require(result["network"] is False and result["target"] == target and
                result["client"] == self.routes[target]["kind"] and
                result["binding"] == "local_files_verified", "unexpected_check")
        return result

    def select(self, target, version, generation, reviewed=False, rollback=False):
        route = self.route(target)
        rows = history(route)
        require(len(rows) == generation, "stale_generation")
        if rollback:
            require(len(rows) >= 2 and rows[-2] == version, "not_previous_version")
        self.preflight(target, version)
        if rows:
            same = runtime_files(self.verified(rows[-1])) == runtime_files(self.verified(version))
            require(same or reviewed, "runtime_change_needs_compatibility_review")
        else:
            require(reviewed, "baseline_review_required")
        with lock(route, True):
            self.verified(version)
            record(route, version, generation)
        return dict(target=target, generation=generation + 1, commit=version[0])

    def dispatch(self, argv):
        if argv in (["--help"], ["-h"]):
            print("bridge.py --target <target> <action> [options]")
            return 0
        if argv and argv[0].startswith("--target="):
            argv = ["--target", argv[0].split("=", 1)[1], *argv[1:]]
        require(len(argv) >= 3 and argv[0] == "--target" and
                not any(a == "--target" or a.startswith("--target=") for a in argv[2:]),
                "one_explicit_target_required")
        target = argv[1]
        route = self.route(target)
        with lock(route, False):
            rows = history(route)
            require(rows, "no_active_release")
            pins = self.home / "legacy" / (target + ".json")
            release.check_path(pins)
            version = pinned(rows, argv, json.loads(pins.read_bytes()))
            source = self.verified(version) / "source"
            sys.path.insert(0, str(source / "src"))
            from agent_bridge.cli import main
            return main(argv, registry=self.registry)


def main():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("action", choices=["pack", "stage", "status", "check", "activate", "rollback"])
    p.add_argument("--bundle", type=Path)
    p.add_argument("--target")
    p.add_argument("--commit")
    p.add_argument("--sha256")
    p.add_argument("--generation", type=int)
    p.add_argument("--compatibility-reviewed", action="store_true")
    a = p.parse_args()
    if a.action != "status":
        check_id(a.commit, a.sha256)
    if a.action == "pack":
        sys.stdout.buffer.write(pack(a.bundle, a.commit, a.sha256))
        return
    manager = Manager(Path(__file__).absolute().parent)
    version = [a.commit, a.sha256]
    if a.action == "stage":
        result = manager.stage(version, sys.stdin.buffer.read(MAX_PACKET + 1))
    elif a.action == "status":
        route = manager.route(a.target)
        with lock(route, False):
            rows = history(route)
            if rows:
                manager.verified(rows[-1])
            result = dict(target=a.target, generation=len(rows), recent=rows[-2:])
    elif a.action == "check":
        result = manager.preflight(a.target, version)
    else:
        result = manager.select(a.target, version, a.generation, a.compatibility_reviewed,
                                a.action == "rollback")
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as exc:
        print(str(exc) if type(exc) is ValueError else type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)

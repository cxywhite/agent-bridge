"""Offline source bundles. Run this file from a trusted checkout with -I -B."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess
import sys


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def check_path(path):
    require(path.is_absolute() and ".." not in path.parts, "absolute_path_required")
    for p in [*reversed(path.parents), path]:
        info = p.lstat()
        require(not stat.S_ISLNK(info.st_mode) and
                not getattr(info, "st_file_attributes", 0) & 1024, "path_alias")
        if stat.S_ISREG(info.st_mode):
            require(info.st_nlink == 1, "hard_link")
        else:
            require(stat.S_ISDIR(info.st_mode), "unexpected_file_type")


def valid_files(names):
    require({"bridge.py", "pyproject.toml", "tests/run.py", ".gitignore"} <= set(names),
            "incomplete_source")
    require(len({n.lower() for n in names}) == len(names), "duplicate_path")
    for name in names:
        require(re.fullmatch(r"(?:\.github/workflows/offline\.yml|\.github/ISSUE_TEMPLATE/feedback\.md|\.github/pull_request_template\.md|\.gitignore|"
                             r"README\.md|SECURITY\.md|CONTRIBUTING\.md|bridge\.py|"
                             r"pyproject\.toml|docs/[\w-]+\.md|docs/assets/task-receipt(?:-mobile)?\.svg|examples/task\.json|"
                             r"tests/\w+\.py|src/agent_bridge/(?:\w+/)?\w+\.py)",
                             name, re.ASCII), "outside_release_scope")
        require(not any(re.fullmatch(r"CON|PRN|AUX|NUL|COM\d|LPT\d", s.split(".")[0], re.I)
                        for s in name.split("/")), "reserved_filename")


def committed_files(commit):
    require(re.fullmatch("[0-9a-f]{40}", commit), "full_commit_required")
    root = Path(__file__).resolve().parents[2]

    def git(*args):
        return subprocess.check_output(["git", "--no-replace-objects", *args], cwd=root)

    require(git("cat-file", "-t", commit) == b"commit\n", "commit_required")
    blobs = {}
    for row in git("ls-tree", "-rz", commit).split(b"\0")[:-1]:
        meta, name = row.decode("ascii").split("\t")
        mode, kind, oid = meta.split()
        require((mode, kind) == ("100644", "blob") and name not in blobs,
                "unexpected_tree_entry")
        blobs[name] = oid
    valid_files(blobs)
    rules = git("cat-file", "blob", blobs[".gitignore"]).decode().splitlines()
    allowed = {s[2:] for s in rules if s.startswith("!/") and not s.endswith("/")}
    require(allowed == set(blobs), "review_file_list")
    return {n: git("cat-file", "blob", oid) for n, oid in blobs.items()}


def create(path, raw):
    with path.open("xb") as stream:
        stream.write(raw)
    require(path.read_bytes() == raw, "readback_failed")


def manifest_bytes(commit, files):
    manifest = {"format": 1, "commit": commit, "component": "client",
                "files": {n: {"size": len(b), "sha256": sha(b)} for n, b in files.items()}}
    return json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode() + b"\n"


def build(folder, commit, files):
    valid_files(files)
    check_path(folder.parent)
    require(folder.is_absolute() and folder.name not in ("", ".."), "bad_output")
    raw = manifest_bytes(commit, files)
    folder.mkdir(mode=0o700)
    source = folder / "source"
    source.mkdir()
    for name, body in sorted(files.items()):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        check_path(path.parent)
        create(path, body)
    create(folder / "manifest.json", raw)
    return verify(folder, commit, sha(raw))


def verify(folder, commit, expected):
    check_path(folder)
    require({p.name for p in folder.iterdir()} == {"source", "manifest.json"},
            "unexpected_bundle_layout")
    path = folder / "manifest.json"
    check_path(path)
    require(path.is_file() and path.stat().st_size <= 1048576, "invalid_manifest")
    raw = path.read_bytes()
    require(sha(raw) == expected, "manifest_digest_mismatch")
    data = json.loads(raw)
    require(data["format"] == 1 and data["component"] == "client" and
            re.fullmatch("[0-9a-f]{40}", commit) and data["commit"] == commit,
            "wrong_release")
    files = data["files"]
    valid_files(files)
    source = folder / "source"
    check_path(source)
    require(sys.platform == "win32" or not source.is_mount(), "mounted_source")
    dirs = {p for n in files for p in (source / n).parents if p.is_relative_to(source)}
    pending = [source]
    seen = set()
    while pending:
        for item in pending.pop().iterdir():
            check_path(item)
            if item.is_dir():
                require(item in dirs and (sys.platform == "win32" or not item.is_mount()), "unexpected_directory")
                pending.append(item)
                continue
            name = item.relative_to(source).as_posix()
            require(name in files, "unexpected_file")
            record = files[name]
            require(item.stat().st_size == record["size"] and
                    sha(item.read_bytes()) == record["sha256"], "file_mismatch: " + name)
            seen.add(name)
    require(seen == set(files), "missing_file")
    return {"commit": commit, "manifest_sha256": expected, "verified_files": len(seen)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    subs = parser.add_subparsers(dest="action", required=True)
    for action in ("build", "verify"):
        sub = subs.add_parser(action, allow_abbrev=False)
        sub.add_argument("folder", type=Path)
        sub.add_argument("--commit", required=True)
        if action == "verify":
            sub.add_argument("--sha256", required=True)
    args = parser.parse_args()
    try:
        if args.action == "build":
            result = build(args.folder, args.commit, committed_files(args.commit))
        else:
            result = verify(args.folder, args.commit, args.sha256)
        print(json.dumps(result))
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as exc:
        print(str(exc) if isinstance(exc, ValueError) else type(exc).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

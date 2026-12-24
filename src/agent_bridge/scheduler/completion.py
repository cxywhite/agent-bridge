"""Read-only completion summaries and a separate, explicit verified receiver."""
import base64
import os
import re
import stat
import subprocess
import time

from .. import gpu
from ..protocol.core import CHUNK, Fault, digest, encoded, need, new_bytes, new_json, relative, safe_path, uid
from . import attempts

MAX_FILE = 16 * gpu.MIB
MAX_TOTAL = 64 * gpu.MIB
ERRORS = (Fault, OSError, ValueError, TypeError, KeyError, EOFError, RecursionError, subprocess.SubprocessError)


class BannerTimeout(TimeoutError):
    """Only for an explicit SSH banner timeout, without the private diagnostic."""


def fingerprint(value):
    need(type(value) is str and re.fullmatch("[0-9a-f]{64}", value), "invalid_delivery_digest")
    return value


def manifest_files(manifest, pin):
    need(type(manifest) is dict and set(manifest) == {"files"}
         and attempts.checksum(manifest) == fingerprint(pin), "delivery_version_changed")
    items = manifest["files"]
    need(type(items) is list and 1 <= len(items) <= 1000 and len(encoded(manifest)) <= gpu.MIB // 2,
         "delivery_limit")
    names, parents = set(), set()
    total = 0
    for item in items:
        need(type(item) is dict and set(item) == {"name", "size", "sha256"}, "invalid_delivery_manifest")
        path = relative(item["name"])
        name = str(path).casefold()
        ancestors = {str(p).casefold() for p in path.parents}
        need(name not in names | parents and not ancestors & names, "delivery_path_conflict")
        names.add(name)
        parents.update(ancestors)
        fingerprint(item["sha256"])
        size = item["size"]
        need(type(size) is int and 0 <= size <= MAX_FILE, "delivery_limit")
        total += size
        need(total <= MAX_TOTAL, "delivery_limit")
    return items


def inspect_file(folder, item):
    path = safe_path(folder / item["name"])
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    need(stat.S_ISREG(info.st_mode), "delivery_path_conflict")
    if info.st_size != item["size"]:
        return "invalid"
    with path.open("rb") as stream:
        need(os.path.samestat(info, os.fstat(stream.fileno())), "delivery_path_conflict")
        data = stream.read(info.st_size + 1)
    return "verified" if len(data) == info.st_size and digest(data) == item["sha256"] else "invalid"


def artifacts(folder, items):
    states = [inspect_file(folder, item) for item in items]
    missing = states.count("missing")
    return dict(scope="transfer_manifest", manifest_complete=True, expected=len(items),
                received=len(items)-missing, verified=states.count("verified"), missing=missing,
                invalid=states.count("invalid"), verified_bytes=sum(
                    item["size"] for item, state in zip(items, states) if state == "verified"))


def receive(wire, folder, link, identity):
    """Only commit whole checked files. A disconnect discards at most one in-memory file."""
    tid = uid(identity["transfer_id"])
    pin = fingerprint(identity["manifest_sha256"])
    folder, link = safe_path(folder), safe_path(link)
    prior = gpu.load(link, gpu.MIB) if link.exists() else None
    if prior is not None:
        need(prior["identity"] == identity and folder.is_dir(), "delivery_link_changed")
    else:
        need(not os.path.lexists(folder), "download_target_exists")
    receipt = wire.call(dict(action="status", transfer_id=tid))
    need(type(receipt) is dict, "invalid_delivery_receipt")
    need(receipt["status"] == "verified" and receipt["transfer_id"] == tid, "transfer_not_verified")
    need(receipt["manifest_sha256"] == pin, "delivery_version_changed")
    items = manifest_files(receipt["manifest"], pin)
    need(type(receipt["files"]) is type(receipt["bytes"]) is int and receipt["files"] == len(items)
         and receipt["bytes"] == sum(i["size"] for i in items),
         "delivery_counts_changed")
    if prior is None:
        folder.mkdir()
        new_json(link, dict(identity=identity, manifest=receipt["manifest"]))
    else:
        need(prior["manifest"] == receipt["manifest"], "delivery_version_changed")
    for i, item in enumerate(items):
        state = inspect_file(folder, item)
        if state == "verified":
            continue
        need(state == "missing", "delivery_local_conflict")
        data = bytearray()
        while len(data) < item["size"]:
            part = wire.call(dict(action="download", transfer_id=tid, file=i, offset=len(data)))
            need(type(part) is dict and type(part["offset"]) is int, "invalid_delivery_chunk")
            chunk = base64.b64decode(part["data"], validate=True)
            need(0 < len(chunk) <= CHUNK and len(data)+len(chunk) == part["offset"] <= item["size"]
                 and digest(chunk) == part["sha256"], "download_chunk_mismatch")
            data.extend(chunk)
        need(digest(data) == item["sha256"], "download_hash_mismatch")
        path = safe_path(folder / item["name"])
        path.parent.mkdir(parents=True, exist_ok=True)
        new_bytes(path, data)
    result = artifacts(folder, items)
    need(result["verified"] == len(items), "delivery_readback_mismatch")
    return result


def summary(status, delivery=None, observe=None, previous=None):
    """Only a bound acknowledgement can attest exit and release. No submission callbacks."""
    execution = dict(state="unknown", evidence=None)
    release = dict(state="unknown")
    if "receipt" in status:
        state = attempts.validate_receipt(status["ticket"], status["receipt"])
        need(state == status["state"], "completion_state_changed")
        execution.update(state=state, evidence="gate_ack", verified_at=status["ack_at"])
        release.update(state="verified", evidence="released_receipt")
    files = dict(scope="transfer_manifest", manifest_complete=False, expected=None, received=None,
                 verified=None, missing=None, invalid=None, verified_bytes=None)
    actions = []
    if execution["state"] == "unknown":
        actions.append("query_original_operation")
    if delivery:
        try:
            files = delivery()
            if files["invalid"]:
                actions.append("inspect_local_conflict")
            elif files["missing"]:
                actions.append("resume_original_download")
        except ERRORS:
            files["code"] = "delivery_unverified"
            actions.append("check_original_transfer")
    inventory = dict(scope="batch", state="unavailable", stage="inventory", code="not_requested",
                     last_verified_at=previous, files=None, bytes=None)
    if observe:
        try:
            row = observe()
            if row.get("state") == "partial":
                inventory.update(state="partial", code="inventory_limit")
                actions.append("use_bounded_transfer")
            else:
                need(row["state"] == "verified" and type(row["count"]) is int
                     and 0 <= row["count"] <= 4096 and type(row["size"]) is int
                     and 0 <= row["size"] <= 8*gpu.MIB, "inventory_invalid")
                fingerprint(row["inventory"])
                inventory.update(state="complete", code=None, files=row["count"], bytes=row["size"],
                                 last_verified_at=int(time.time()))
        except ERRORS as exc:
            if isinstance(exc, BannerTimeout):
                inventory.update(stage="ssh_banner", code="timeout")
            elif isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
                inventory.update(stage="transport", code="timeout")
            elif isinstance(exc, (OSError, subprocess.SubprocessError)):
                inventory.update(stage="transport", code="unavailable")
            else:
                inventory["code"] = "inventory_unverified"
            actions.append("check_original_inventory")
    else:
        actions.append("check_original_inventory")
    return dict(schema="bridge-completion/1", execution=execution, resource_release=release,
                artifacts=files, inventory=inventory, next_action=actions,
                submitted=False, automatic_retry=False)

"""Validate the local configuration before any IPC or network activity."""
from pathlib import Path
import re

from agent_bridge.protocol.core import digest, need, read_json, safe_path, uid


def resolve(target, state, registry):
    """Resolve an explicit runtime or a pinned local client. Never guess a target."""
    need(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", target), "invalid_target")
    if state is not None:
        need(state.is_absolute(), "absolute_state_required")
        return safe_path(state), None
    need(registry is not None and registry.is_file(), "state_or_local_registry_required")
    routes = read_json(safe_path(registry))
    need(target in routes, "target_not_registered")
    route = routes[target]
    folder = Path(route["directory"])
    need(not folder.anchor and ".." not in folder.parts, "invalid_route")
    home = safe_path(registry.parent)
    client = safe_path(home / folder / "bridge.py")
    need(home in client.parents and client.is_file(), "client_missing")
    need(digest(client.read_bytes()) == route["sha256"], "client_changed")
    return safe_path(client.parent / "runtime"), client


def verify_binding(root, target):
    config = read_json(root / "config.json")
    binding = read_json(root / "protocol-v2.json")
    need(config["backend"] == "ssh", "ssh_pairing_required")
    need(uid(config["pair_id"]) == binding["pair_id"], "local_v2_pair_mismatch")
    need(binding["target_label"] == config.get("target_label", target) == target,
         "requested_target_mismatch")
    fingerprint = binding["container_id_sha256"]
    need(fingerprint == config.get("container_id_sha256", fingerprint),
         "container_binding_mismatch")
    need(bool(fingerprint and binding["policy_ref"]), "binding_incomplete")

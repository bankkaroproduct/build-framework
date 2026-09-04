#!/usr/bin/env python3
"""Validate release manifests and enforce the ordinary 15-minute slot clock."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import platform
import re
import stat
import subprocess
import sys
import time
from typing import Any

HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
ID = re.compile(r"^[a-z0-9][a-z0-9._-]{7,79}$")
COMPONENT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{2,79}$")
VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
REASON_CODE = re.compile(r"^[A-Z][A-Z0-9_]{2,63}$")
PLACEHOLDER = re.compile(r"(?:__[A-Z0-9_]+__|\$\{[^}]+\}|\b(?:TBD|TODO|CHANGEME)\b)", re.I)
URL_USERINFO = re.compile(r"://[^/@\s]+@")
LANES = {"frontend_only", "stateless_backend", "stateful_backend"}
PHASES = {"admission", "backup", "cutover", "verification", "rollback"}
PHASE_BUDGET_SECONDS = {
    "admission": 120,
    "backup": 180,
    "cutover": 240,
    "verification": 180,
    "rollback": 180,
}
GATE_PHASE_BY_ID = {
    "global-lock": "admission",
    "live-baseline": "admission",
    "configuration-contract": "admission",
    "private-backup": "backup",
    "exact-install": "cutover",
    "state-transition": "cutover",
    "live-identity": "cutover",
    "serving-topology": "cutover",
    "health-readiness": "cutover",
    "auth-contract": "cutover",
    "bounded-logs": "verification",
    "out-of-scope-unchanged": "verification",
    "rollback-verification": "rollback",
}
CORE_GATE_IDS = set(GATE_PHASE_BY_ID)
SPECIAL_FAILURE_IDS = {"slot-deadline", "clock-integrity"}
OUTCOMES = {
    "rejected_at_admission",
    "halted_before_mutation",
    "deployed_verified",
    "rolled_back",
    "incident_recovery_continues",
}
CONTROL_ROOT = pathlib.Path.home() / ".bankkaro-deployment-control"


class ManifestError(ValueError):
    pass


def _host_boot_id() -> str:
    try:
        if sys.platform == "darwin":
            boot_marker = subprocess.check_output(
                ["/usr/sbin/sysctl", "-n", "kern.boottime"],
                text=True, timeout=2).strip()
        elif sys.platform.startswith("linux"):
            boot_marker = subprocess.check_output(
                ["/usr/bin/uptime", "-s"], text=True, timeout=2).strip()
        else:
            raise OSError("portable boot marker unavailable")
    except (OSError, subprocess.SubprocessError):
        estimated_boot = int(time.time() - time.monotonic())
        boot_marker = f"estimated:{estimated_boot // 300}"
    return hashlib.sha256(
        f"{platform.node()}\0{boot_marker}".encode("utf-8")).hexdigest()


def _clock_values(args: argparse.Namespace) -> tuple[int, int, int]:
    test_epoch = getattr(args, "now_epoch", None)
    test_wall_ns = getattr(args, "now_wall_ns", None)
    test_monotonic_ns = getattr(args, "now_monotonic_ns", None)
    now_epoch = int(time.time() if test_epoch is None else test_epoch)
    now_wall_ns = int(
        time.time_ns() if test_wall_ns is None and test_epoch is None
        else now_epoch * 1_000_000_000 if test_wall_ns is None
        else test_wall_ns
    )
    now_monotonic_ns = int(time.monotonic_ns()
                           if test_monotonic_ns is None else test_monotonic_ns)
    return now_epoch, now_wall_ns, now_monotonic_ns


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise ManifestError(code)


def _walk_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _walk_strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_strings(child)


def _sha256_file(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _verified_regular_digest(path: pathlib.Path, label: str) -> str:
    _safe_private_parent(path)
    before = os.lstat(path)
    _require(stat.S_ISREG(before.st_mode) and not stat.S_ISLNK(before.st_mode),
             f"{label}_NOT_REGULAR")
    _require(before.st_uid == os.geteuid() and before.st_nlink == 1,
             f"{label}_OWNER_OR_LINK_INVALID")
    _require(stat.S_IMODE(before.st_mode) & 0o022 == 0,
             f"{label}_WRITABLE_BY_OTHERS")
    digest = _sha256_file(path)
    after = os.lstat(path)
    identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    _require(identity_before == identity_after, f"{label}_CHANGED_DURING_HASH")
    return digest


def _load_json(path: pathlib.Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    _require(isinstance(value, dict), "MANIFEST_NOT_OBJECT")
    return value


def _load_json_snapshot(path: pathlib.Path, label: str) -> tuple[dict[str, Any], str]:
    _safe_private_parent(path)
    before = os.lstat(path)
    _require(stat.S_ISREG(before.st_mode) and not stat.S_ISLNK(before.st_mode),
             f"{label}_NOT_REGULAR")
    _require(before.st_uid == os.geteuid() and before.st_nlink == 1,
             f"{label}_OWNER_OR_LINK_INVALID")
    _require(stat.S_IMODE(before.st_mode) & 0o022 == 0,
             f"{label}_WRITABLE_BY_OTHERS")
    _require(0 < before.st_size <= 2 * 1024 * 1024, f"{label}_SIZE_INVALID")
    payload = path.read_bytes()
    after = os.lstat(path)
    identity_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    identity_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    _require(identity_before == identity_after and len(payload) == before.st_size,
             f"{label}_CHANGED_DURING_READ")
    value = json.loads(payload.decode("utf-8"))
    _require(isinstance(value, dict), f"{label}_NOT_OBJECT")
    return value, hashlib.sha256(payload).hexdigest()


def validate_manifest(manifest: dict[str, Any]) -> None:
    required = {
        "schema_version", "release_id", "environment", "lane", "authorization",
        "runner", "components", "rollback_rehearsal", "overlays", "state_transition",
        "timing", "attestations", "active_gates", "acceptance_smoke",
    }
    _require(set(manifest) == required, "TOP_LEVEL_FIELDS_INVALID")
    _require(manifest["schema_version"] == "1.0", "SCHEMA_VERSION_INVALID")
    _require(isinstance(manifest["release_id"], str) and ID.fullmatch(manifest["release_id"]) is not None,
             "RELEASE_ID_INVALID")
    _require(manifest["environment"] == "protected-staging", "ENVIRONMENT_NOT_PROTECTED_STAGING")
    _require(manifest["lane"] in LANES, "LANE_INVALID")
    for value in _walk_strings(manifest):
        _require(PLACEHOLDER.search(value) is None, "UNRESOLVED_PLACEHOLDER")

    authorization = manifest["authorization"]
    _require(set(authorization) == {
        "approval_reference", "approved_components", "staging", "production",
    },
             "AUTHORIZATION_FIELDS_INVALID")
    _require(isinstance(authorization["approval_reference"], str)
             and len(authorization["approval_reference"]) >= 8,
             "APPROVAL_REFERENCE_MISSING")
    _require(authorization["staging"] is True and authorization["production"] is False,
             "AUTHORIZATION_SCOPE_INVALID")

    runner = manifest["runner"]
    _require(set(runner) == {"id", "version", "sha256"}, "RUNNER_FIELDS_INVALID")
    _require(isinstance(runner["id"], str) and COMPONENT_ID.fullmatch(runner["id"]),
             "RUNNER_ID_INVALID")
    _require(isinstance(runner["version"], str) and VERSION.fullmatch(runner["version"]),
             "RUNNER_VERSION_INVALID")
    _require(isinstance(runner["sha256"], str) and HEX64.fullmatch(runner["sha256"]),
             "RUNNER_HASH_INVALID")

    def git_identity(value: Any, code: str) -> None:
        _require(isinstance(value, dict), f"{code}_NOT_OBJECT")
        _require(isinstance(value.get("commit"), str) and HEX40.fullmatch(value["commit"]),
                 f"{code}_COMMIT_INVALID")
        _require(isinstance(value.get("tree"), str) and HEX40.fullmatch(value["tree"]),
                 f"{code}_TREE_INVALID")

    components = manifest["components"]
    _require(isinstance(components, list) and 1 <= len(components) <= 8,
             "COMPONENTS_INVALID")
    component_ids: set[str] = set()
    for component in components:
        _require(isinstance(component, dict) and set(component) == {
            "id", "repository", "candidate", "expected_live", "rollback",
        }, "COMPONENT_FIELDS_INVALID")
        component_id = component["id"]
        _require(isinstance(component_id, str) and COMPONENT_ID.fullmatch(component_id)
                 and component_id not in component_ids,
                 "COMPONENT_ID_INVALID_OR_DUPLICATE")
        component_ids.add(component_id)
        repository = component["repository"]
        _require(isinstance(repository, str) and 8 <= len(repository) <= 300,
                 "COMPONENT_REPOSITORY_INVALID")
        _require(URL_USERINFO.search(repository) is None
                 and "?" not in repository and "#" not in repository,
                 "COMPONENT_REPOSITORY_MAY_CONTAIN_SECRET")
        for role in ("candidate", "rollback"):
            artifact = component[role]
            code = f"{component_id.upper().replace('-', '_')}_{role.upper()}"
            _require(isinstance(artifact, dict)
                     and set(artifact) == {"commit", "tree", "artifact_sha256"},
                     f"{code}_FIELDS_INVALID")
            git_identity(artifact, code)
            _require(isinstance(artifact["artifact_sha256"], str)
                     and HEX64.fullmatch(artifact["artifact_sha256"]),
                     f"{code}_ARTIFACT_HASH_INVALID")
        expected = component["expected_live"]
        _require(isinstance(expected, dict)
                 and set(expected) == {"commit", "tree", "artifact_sha256"},
                 "EXPECTED_LIVE_FIELDS_INVALID")
        git_identity(expected, f"{component_id.upper().replace('-', '_')}_EXPECTED_LIVE")
        _require(isinstance(expected["artifact_sha256"], str)
                 and HEX64.fullmatch(expected["artifact_sha256"]),
                 "EXPECTED_LIVE_ARTIFACT_HASH_INVALID")
        _require((component["candidate"]["commit"], component["candidate"]["tree"])
                 != (component["rollback"]["commit"], component["rollback"]["tree"]),
                 "CANDIDATE_EQUALS_ROLLBACK")

    approved_components = authorization["approved_components"]
    _require(isinstance(approved_components, list)
             and len(approved_components) == len(set(approved_components))
             and set(approved_components) == component_ids,
             "AUTHORIZATION_COMPONENT_SCOPE_INVALID")

    rollback = manifest["rollback_rehearsal"]
    _require(isinstance(rollback, dict)
             and set(rollback) == {"evidence_sha256", "proven_max_seconds"},
             "ROLLBACK_REHEARSAL_FIELDS_INVALID")
    _require(isinstance(rollback["evidence_sha256"], str)
             and HEX64.fullmatch(rollback["evidence_sha256"]) is not None,
             "ROLLBACK_REHEARSAL_HASH_INVALID")
    _require(type(rollback["proven_max_seconds"]) is int
             and 1 <= rollback["proven_max_seconds"] <= 180,
             "ROLLBACK_PROOF_OVER_BUDGET")

    overlays = manifest["overlays"]
    _require(isinstance(overlays, list) and len(overlays) <= 8, "OVERLAYS_INVALID")
    overlay_ids: set[str] = set()
    for overlay in overlays:
        _require(isinstance(overlay, dict) and set(overlay) == {"id", "version", "sha256"},
                 "OVERLAY_FIELDS_INVALID")
        _require(isinstance(overlay["id"], str) and COMPONENT_ID.fullmatch(overlay["id"])
                 and overlay["id"] not in overlay_ids, "OVERLAY_ID_INVALID_OR_DUPLICATE")
        overlay_ids.add(overlay["id"])
        _require(isinstance(overlay["version"], str) and VERSION.fullmatch(overlay["version"]),
                 "OVERLAY_VERSION_INVALID")
        _require(isinstance(overlay["sha256"], str) and HEX64.fullmatch(overlay["sha256"]),
                 "OVERLAY_HASH_INVALID")

    state = manifest["state_transition"]
    _require(set(state) == {"classification", "recovery_policy"}, "STATE_FIELDS_INVALID")
    _require(state["classification"] in {"none", "backward_compatible", "reversible", "reset_to_empty"},
             "STATE_CLASSIFICATION_INVALID")
    _require(isinstance(state["recovery_policy"], str) and 8 <= len(state["recovery_policy"]) <= 300,
             "STATE_RECOVERY_POLICY_INVALID")
    if manifest["lane"] == "frontend_only":
        _require(state["classification"] == "none", "FRONTEND_STATE_TRANSITION_FORBIDDEN")

    timing = manifest["timing"]
    _require(isinstance(timing, dict)
             and set(timing) == {"admission_seconds", "active_window_seconds",
                                 "rollback_decision_seconds", "rollback_target_seconds"}
             and timing["admission_seconds"] == 120
             and timing["active_window_seconds"] == 900
             and timing["rollback_decision_seconds"] == 720,
             "TIMING_FIELDS_OR_CONSTANTS_INVALID")
    _require(type(timing["rollback_target_seconds"]) is int
             and 1 <= timing["rollback_target_seconds"] <= 180,
             "ROLLBACK_TARGET_OVER_BUDGET")

    attestations = manifest["attestations"]
    _require(set(attestations).issubset({
        "linux_ci_sha256", "independent_review_sha256", "rollback_rehearsal_sha256",
        "runner_conformance_sha256", "provider_contract_sha256",
    }), "ATTESTATION_FIELDS_INVALID")
    for key in ("linux_ci_sha256", "independent_review_sha256",
                "rollback_rehearsal_sha256", "runner_conformance_sha256"):
        _require(isinstance(attestations.get(key), str) and HEX64.fullmatch(attestations[key]),
                 f"{key.upper()}_INVALID")
    _require(attestations["rollback_rehearsal_sha256"] == rollback["evidence_sha256"],
             "ROLLBACK_REHEARSAL_ATTESTATION_MISMATCH")
    if "provider_contract_sha256" in attestations:
        _require(HEX64.fullmatch(attestations["provider_contract_sha256"]) is not None,
                 "PROVIDER_CONTRACT_HASH_INVALID")

    gates = manifest["active_gates"]
    _require(isinstance(gates, list) and 1 <= len(gates) <= 20, "ACTIVE_GATES_INVALID")
    all_gates = gates + [manifest["acceptance_smoke"]]
    ids: set[str] = set()
    for gate in all_gates:
        gate_required = {
            "id", "version", "phase", "hazard", "evidence", "predicate", "timeout_seconds",
            "max_attempts", "failure_action", "secret_policy", "certification_sha256",
        }
        allowed = gate_required | {"transient_retry_reason_codes"}
        _require(isinstance(gate, dict) and gate_required.issubset(gate)
                 and set(gate).issubset(allowed), "GATE_FIELDS_INVALID")
        _require(isinstance(gate["id"], str) and COMPONENT_ID.fullmatch(gate["id"])
                 and gate["id"] not in ids, "GATE_ID_INVALID_OR_DUPLICATE")
        ids.add(gate["id"])
        _require(isinstance(gate["version"], str)
                 and VERSION.fullmatch(gate["version"]) is not None, "GATE_VERSION_INVALID")
        _require(gate["phase"] in PHASES, "GATE_PHASE_INVALID")
        if gate is not manifest["acceptance_smoke"]:
            _require(gate["id"] in GATE_PHASE_BY_ID, "ACTIVE_GATE_NOT_ALLOWLISTED")
            _require(gate["phase"] == GATE_PHASE_BY_ID[gate["id"]],
                     "MANDATORY_GATE_PHASE_MISMATCH")
        minimums = {"hazard": 8, "evidence": 3, "predicate": 3}
        maximums = {"hazard": 300, "evidence": 300, "predicate": 500}
        for key in minimums:
            _require(isinstance(gate[key], str)
                     and minimums[key] <= len(gate[key]) <= maximums[key],
                     f"GATE_{key.upper()}_INVALID")
        _require(type(gate["timeout_seconds"]) is int and 1 <= gate["timeout_seconds"] <= 120,
                 "GATE_TIMEOUT_INVALID")
        _require(type(gate["max_attempts"]) is int and gate["max_attempts"] in {1, 2},
                 "GATE_ATTEMPT_CAP_INVALID")
        reasons = gate.get("transient_retry_reason_codes", [])
        _require(isinstance(reasons, list) and len(reasons) <= 5 and len(reasons) == len(set(reasons)),
                 "TRANSIENT_RETRY_REASONS_INVALID")
        _require(all(isinstance(reason, str) and REASON_CODE.fullmatch(reason)
                     for reason in reasons), "TRANSIENT_RETRY_REASON_FORMAT_INVALID")
        if gate["max_attempts"] == 2:
            _require(len(reasons) >= 1, "RETRY_WITHOUT_TRANSIENT_REASON")
        else:
            _require(len(reasons) == 0, "TRANSIENT_REASON_WITHOUT_RETRY")
        _require(gate["failure_action"] in {
            "halt_before_mutation", "rollback", "incident_recovery_only",
        },
                 "GATE_FAILURE_ACTION_INVALID")
        expected_action = {
            "admission": "halt_before_mutation",
            "backup": "halt_before_mutation",
            "cutover": "rollback",
            "verification": "rollback",
            "rollback": "incident_recovery_only",
        }[gate["phase"]]
        _require(gate["failure_action"] == expected_action, "GATE_PHASE_ACTION_MISMATCH")
        _require(gate["secret_policy"] == "names-and-digests-only", "GATE_SECRET_POLICY_INVALID")
        _require(isinstance(gate["certification_sha256"], str)
                 and HEX64.fullmatch(gate["certification_sha256"]) is not None,
                 "GATE_CERTIFICATION_HASH_INVALID")

    active_ids = {gate["id"] for gate in gates}
    _require(active_ids == CORE_GATE_IDS, "MANDATORY_ACTIVE_GATE_SET_INVALID")
    _require(manifest["acceptance_smoke"]["phase"] == "verification",
             "ACCEPTANCE_SMOKE_PHASE_INVALID")
    for phase, budget in PHASE_BUDGET_SECONDS.items():
        total = sum(gate["timeout_seconds"] for gate in all_gates if gate["phase"] == phase)
        _require(total <= budget, f"{phase.upper()}_GATE_BUDGET_EXCEEDED")


def slot_decision(elapsed_ns: int, phase: str) -> tuple[str, str]:
    _require(elapsed_ns >= 0, "MONOTONIC_CLOCK_MOVED_BACKWARDS")
    if elapsed_ns >= 900_000_000_000:
        return "INCIDENT_RECOVERY_ONLY", "ACTIVE_WINDOW_EXHAUSTED"
    if phase == "rollback":
        return "CONTINUE", "WITHIN_ROLLBACK_BUDGET"
    phase_deadline_ns = {
        "admission": 120_000_000_000,
        "backup": 300_000_000_000,
        "cutover": 540_000_000_000,
        "verification": 720_000_000_000,
    }[phase]
    if elapsed_ns >= phase_deadline_ns:
        if phase in {"admission", "backup"}:
            return "HALT_NOW", f"{phase.upper()}_DEADLINE_REACHED"
        return "ROLLBACK_NOW", f"{phase.upper()}_DEADLINE_REACHED"
    return "CONTINUE", "WITHIN_PHASE_BUDGET"


def _absolute_unresolved(raw_path: str) -> pathlib.Path:
    path = pathlib.Path(raw_path).expanduser()
    if not path.is_absolute():
        path = pathlib.Path.cwd() / path
    return path


def _safe_private_parent(path: pathlib.Path) -> None:
    parent = path.parent
    details = os.lstat(parent)
    _require(stat.S_ISDIR(details.st_mode) and not stat.S_ISLNK(details.st_mode),
             "OUTPUT_PARENT_NOT_REAL_DIRECTORY")
    _require(details.st_uid == os.geteuid(), "OUTPUT_PARENT_OWNER_INVALID")
    _require(stat.S_IMODE(details.st_mode) & 0o022 == 0, "OUTPUT_PARENT_WRITABLE_BY_OTHERS")

    current = parent
    while current != current.parent:
        details = os.lstat(current)
        _require(not stat.S_ISLNK(details.st_mode), "OUTPUT_PATH_HAS_SYMLINK_ANCESTOR")
        current = current.parent


def _write_exclusive(path: pathlib.Path, value: dict[str, Any]) -> None:
    _safe_private_parent(path)
    payload = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o400)
    complete = False
    try:
        os.fchmod(fd, 0o400)
        written = 0
        while written < len(payload):
            count = os.write(fd, payload[written:])
            _require(count > 0, "OUTPUT_WRITE_INCOMPLETE")
            written += count
        os.fsync(fd)
        details = os.fstat(fd)
        _require(stat.S_ISREG(details.st_mode) and details.st_uid == os.geteuid()
                 and stat.S_IMODE(details.st_mode) == 0o400 and details.st_nlink == 1,
                 "OUTPUT_SECURITY_INVARIANT_FAILED")
        complete = True
    finally:
        os.close(fd)
    if complete:
        parent_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        parent_fd = os.open(path.parent, parent_flags)
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)


def _verify_overlays(manifest: dict[str, Any], raw_overlays: list[str]) -> dict[str, str]:
    supplied: dict[str, str] = {}
    for raw in raw_overlays:
        _require(isinstance(raw, str) and raw.count("=") == 1, "OVERLAY_ARGUMENT_INVALID")
        overlay_id, raw_path = raw.split("=", 1)
        _require(overlay_id not in supplied and raw_path, "OVERLAY_ARGUMENT_DUPLICATE_OR_EMPTY")
        supplied[overlay_id] = _verified_regular_digest(
            _absolute_unresolved(raw_path), "OVERLAY")
    expected = {overlay["id"]: overlay["sha256"] for overlay in manifest["overlays"]}
    _require(supplied == expected, "OVERLAY_SET_OR_HASH_MISMATCH")
    return supplied


def _verify_named_evidence(raw_items: list[str], expected: dict[str, str], label: str) -> dict[str, str]:
    supplied: dict[str, str] = {}
    for raw in raw_items:
        _require(isinstance(raw, str) and raw.count("=") == 1,
                 f"{label}_ARGUMENT_INVALID")
        evidence_id, raw_path = raw.split("=", 1)
        _require(evidence_id in expected and evidence_id not in supplied and raw_path,
                 f"{label}_ARGUMENT_UNKNOWN_DUPLICATE_OR_EMPTY")
        supplied[evidence_id] = _verified_regular_digest(
            _absolute_unresolved(raw_path), label)
    _require(set(supplied) == set(expected), f"{label}_SET_MISMATCH")
    _require(all(supplied[key] == expected[key] for key in expected),
             f"{label}_HASH_MISMATCH")
    return supplied


def _verify_release_evidence(
        manifest: dict[str, Any], raw_attestations: list[str], raw_gate_certifications: list[str]
) -> tuple[dict[str, str], dict[str, str]]:
    expected_attestations = dict(manifest["attestations"])
    expected_certifications = {
        gate["id"]: gate["certification_sha256"]
        for gate in manifest["active_gates"] + [manifest["acceptance_smoke"]]
    }
    return (
        _verify_named_evidence(raw_attestations, expected_attestations, "ATTESTATION"),
        _verify_named_evidence(
            raw_gate_certifications, expected_certifications, "GATE_CERTIFICATION"),
    )


def _verify_approval(
        manifest: dict[str, Any], manifest_sha256: str, approval_path: pathlib.Path,
        now_epoch: int
) -> tuple[dict[str, Any], str]:
    control_root = CONTROL_ROOT
    root_details = os.lstat(control_root)
    _require(stat.S_ISDIR(root_details.st_mode) and not stat.S_ISLNK(root_details.st_mode)
             and root_details.st_uid == os.geteuid()
             and stat.S_IMODE(root_details.st_mode) == 0o700,
             "TRUSTED_CONTROL_ROOT_INVALID")
    _require(approval_path.parent.resolve(strict=True) == control_root.resolve(strict=True),
             "APPROVAL_OUTSIDE_TRUSTED_CONTROL_ROOT")
    parent_details = os.lstat(approval_path.parent)
    _require(stat.S_ISDIR(parent_details.st_mode) and not stat.S_ISLNK(parent_details.st_mode)
             and parent_details.st_uid == os.geteuid()
             and stat.S_IMODE(parent_details.st_mode) == 0o700,
             "APPROVAL_CONTROL_DIRECTORY_NOT_PRIVATE")
    file_details = os.lstat(approval_path)
    _require(stat.S_ISREG(file_details.st_mode) and not stat.S_ISLNK(file_details.st_mode)
             and file_details.st_uid == os.geteuid() and file_details.st_nlink == 1
             and stat.S_IMODE(file_details.st_mode) == 0o400,
             "APPROVAL_FILE_NOT_IMMUTABLE_PRIVATE")
    approval, approval_sha256 = _load_json_snapshot(approval_path, "APPROVAL")
    required = {
        "schema_version", "approval_id", "approval_reference", "release_id",
        "manifest_sha256", "environment", "lane", "components", "staging",
        "production", "single_attempt", "issued_by", "issued_at_epoch",
    }
    _require(set(approval) == required and approval["schema_version"] == "1.0",
             "APPROVAL_FIELDS_INVALID")
    _require(isinstance(approval["approval_id"], str)
             and ID.fullmatch(approval["approval_id"]), "APPROVAL_ID_INVALID")
    _require(approval["approval_reference"] == manifest["authorization"]["approval_reference"]
             and approval["release_id"] == manifest["release_id"]
             and approval["manifest_sha256"] == manifest_sha256
             and approval["environment"] == manifest["environment"]
             and approval["lane"] == manifest["lane"],
             "APPROVAL_RELEASE_BINDING_MISMATCH")
    _require(approval["staging"] is True and approval["production"] is False
             and approval["single_attempt"] is True,
             "APPROVAL_SCOPE_INVALID")
    _require(isinstance(approval["issued_by"], str)
             and 3 <= len(approval["issued_by"]) <= 120
             and PLACEHOLDER.search(approval["issued_by"]) is None,
             "APPROVAL_ISSUER_INVALID")
    _require(type(approval["issued_at_epoch"]) is int
             and 1 <= approval["issued_at_epoch"] <= now_epoch + 300,
             "APPROVAL_TIME_INVALID")
    approval_components = approval["components"]
    _require(isinstance(approval_components, list)
             and len(approval_components) == len(manifest["components"]),
             "APPROVAL_COMPONENTS_INVALID")
    approved_by_id: dict[str, dict[str, Any]] = {}
    for component in approval_components:
        _require(isinstance(component, dict) and set(component) == {"id", "candidate"},
                 "APPROVAL_COMPONENT_FIELDS_INVALID")
        component_id = component["id"]
        candidate = component["candidate"]
        _require(isinstance(component_id, str) and component_id not in approved_by_id
                 and isinstance(candidate, dict)
                 and set(candidate) == {"commit", "tree", "artifact_sha256"},
                 "APPROVAL_COMPONENT_INVALID_OR_DUPLICATE")
        approved_by_id[component_id] = candidate
    expected_candidates = {
        component["id"]: component["candidate"] for component in manifest["components"]
    }
    _require(approved_by_id == expected_candidates
             and set(approved_by_id) == set(manifest["authorization"]["approved_components"]),
             "APPROVAL_COMPONENT_SCOPE_OR_IDENTITY_MISMATCH")
    _require(approval_path.name == f"{manifest['release_id']}.approval.json",
             "APPROVAL_NAME_MUST_MATCH_RELEASE_ID")
    return approval, approval_sha256


def _consume_approval(
        approval_path: pathlib.Path, approval: dict[str, Any], manifest_sha256: str,
        receipt_path: pathlib.Path, now_epoch: int
) -> str:
    approval_scope_sha256 = hashlib.sha256(
        (approval["approval_reference"] + "\0" + manifest_sha256
         + "\0protected-staging").encode("utf-8")
    ).hexdigest()
    claim_path = approval_path.parent / f"approval-scope-{approval_scope_sha256}.consumed.json"
    claim = {
        "schema_version": "1.0",
        "approval_id": approval["approval_id"],
        "approval_scope_sha256": approval_scope_sha256,
        "release_id": approval["release_id"],
        "manifest_sha256": manifest_sha256,
        "receipt_name": receipt_path.name,
        "consumed_epoch": now_epoch,
        "status": "CONSUMED",
    }
    _write_exclusive(claim_path, claim)
    return _sha256_file(claim_path)


def command_validate(args: argparse.Namespace) -> int:
    path = _absolute_unresolved(args.manifest)
    manifest, manifest_sha256 = _load_json_snapshot(path, "MANIFEST")
    validate_manifest(manifest)
    runner_path = _absolute_unresolved(args.runner_file)
    runner_sha256 = _verified_regular_digest(runner_path, "RUNNER")
    _require(runner_sha256 == manifest["runner"]["sha256"], "RUNNER_HASH_MISMATCH")
    attestation_hashes, gate_certification_hashes = _verify_release_evidence(
        manifest, getattr(args, "attestation", []), getattr(args, "gate_cert", []))
    approval_path = _absolute_unresolved(args.approval_file)
    _require(approval_path.parent.resolve(strict=True) != path.parent.resolve(strict=True),
             "APPROVAL_TRUST_BOUNDARY_INVALID")
    test_epoch = getattr(args, "now_epoch", None)
    now_epoch = int(time.time() if test_epoch is None else test_epoch)
    approval, approval_sha256 = _verify_approval(
        manifest, manifest_sha256, approval_path, now_epoch)
    overlay_hashes = _verify_overlays(manifest, getattr(args, "overlay", []))
    print(json.dumps({"status": "PASS", "release_id": manifest["release_id"],
                      "manifest_sha256": manifest_sha256,
                      "runner_sha256": runner_sha256,
                      "approval_id": approval["approval_id"],
                      "approval_sha256": approval_sha256,
                      "attestation_hashes": attestation_hashes,
                      "gate_certification_hashes": gate_certification_hashes,
                      "overlay_hashes": overlay_hashes}, sort_keys=True))
    return 0


def command_start(args: argparse.Namespace) -> int:
    manifest_path = _absolute_unresolved(args.manifest)
    manifest, manifest_sha256 = _load_json_snapshot(manifest_path, "MANIFEST")
    validate_manifest(manifest)
    runner_path = _absolute_unresolved(args.runner_file)
    runner_sha256 = _verified_regular_digest(runner_path, "RUNNER")
    _require(runner_sha256 == manifest["runner"]["sha256"], "RUNNER_HASH_MISMATCH")
    attestation_hashes, gate_certification_hashes = _verify_release_evidence(
        manifest, getattr(args, "attestation", []), getattr(args, "gate_cert", []))
    approval_path = _absolute_unresolved(args.approval_file)
    _require(approval_path.parent.resolve(strict=True) != manifest_path.parent.resolve(strict=True),
             "APPROVAL_TRUST_BOUNDARY_INVALID")
    overlay_hashes = _verify_overlays(manifest, getattr(args, "overlay", []))
    now_epoch, now_wall_ns, now_monotonic_ns = _clock_values(args)
    approval, approval_sha256 = _verify_approval(
        manifest, manifest_sha256, approval_path, now_epoch)
    receipt_path = _absolute_unresolved(args.receipt)
    _require(receipt_path.name == f"{manifest['release_id']}.receipt.json",
             "RECEIPT_NAME_MUST_MATCH_RELEASE_ID")
    _safe_private_parent(receipt_path)
    approval_consumption_sha256 = _consume_approval(
        approval_path, approval, manifest_sha256, receipt_path, now_epoch)
    receipt = {
        "schema_version": "1.0",
        "release_id": manifest["release_id"],
        "manifest_sha256": manifest_sha256,
        "runner_sha256": runner_sha256,
        "approval_id": approval["approval_id"],
        "approval_reference": approval["approval_reference"],
        "approval_issued_by": approval["issued_by"],
        "approval_sha256": approval_sha256,
        "approval_consumption_sha256": approval_consumption_sha256,
        "attestation_hashes": attestation_hashes,
        "gate_certification_hashes": gate_certification_hashes,
        "overlay_hashes": overlay_hashes,
        "components": [
            {
                "id": component["id"],
                "candidate": dict(component["candidate"]),
                "expected_live": dict(component["expected_live"]),
                "rollback": dict(component["rollback"]),
            }
            for component in manifest["components"]
        ],
        "gates": [
            {
                "id": gate["id"], "version": gate["version"], "phase": gate["phase"],
                "timeout_seconds": gate["timeout_seconds"],
                "max_attempts": gate["max_attempts"],
            }
            for gate in manifest["active_gates"] + [manifest["acceptance_smoke"]]
        ],
        "started_epoch": now_epoch,
        "started_wall_ns": now_wall_ns,
        "host_boot_id": _host_boot_id(),
        "rollback_by_epoch": now_epoch + 720,
        "incident_epoch": now_epoch + 900,
        "rollback_by_wall_ns": now_wall_ns + 720_000_000_000,
        "incident_wall_ns": now_wall_ns + 900_000_000_000,
        "started_monotonic_ns": now_monotonic_ns,
        "rollback_by_monotonic_ns": now_monotonic_ns + 720_000_000_000,
        "incident_monotonic_ns": now_monotonic_ns + 900_000_000_000,
        "rollback_target_seconds": manifest["timing"]["rollback_target_seconds"],
        "status": "ACTIVE",
    }
    _write_exclusive(receipt_path, receipt)
    print(json.dumps({"status": "ACTIVE", "release_id": manifest["release_id"],
                      "rollback_by_epoch": receipt["rollback_by_epoch"],
                      "incident_epoch": receipt["incident_epoch"]}, sort_keys=True))
    return 0


def _safe_receipt(path: pathlib.Path) -> dict[str, Any]:
    _safe_private_parent(path)
    details = os.lstat(path)
    _require(stat.S_ISREG(details.st_mode) and not stat.S_ISLNK(details.st_mode),
             "RECEIPT_NOT_REGULAR")
    _require(stat.S_IMODE(details.st_mode) == 0o400 and details.st_nlink == 1,
             "RECEIPT_MODE_OR_LINK_INVALID")
    _require(details.st_uid == os.geteuid(), "RECEIPT_OWNER_INVALID")
    receipt = _load_json(path)
    required = {
        "schema_version", "release_id", "manifest_sha256", "runner_sha256",
        "approval_id", "approval_reference", "approval_issued_by", "approval_sha256",
        "approval_consumption_sha256",
        "attestation_hashes", "gate_certification_hashes", "overlay_hashes",
        "components", "gates", "started_epoch", "started_wall_ns", "host_boot_id",
        "rollback_by_epoch", "incident_epoch", "rollback_by_wall_ns",
        "incident_wall_ns", "started_monotonic_ns",
        "rollback_by_monotonic_ns", "incident_monotonic_ns", "rollback_target_seconds",
        "status",
    }
    _require(set(receipt) == required and receipt["schema_version"] == "1.0"
             and receipt["status"] == "ACTIVE", "RECEIPT_FIELDS_INVALID")
    _require(path.name == f"{receipt['release_id']}.receipt.json",
             "RECEIPT_NAME_MUST_MATCH_RELEASE_ID")
    _require(receipt["rollback_by_epoch"] == receipt["started_epoch"] + 720
             and receipt["incident_epoch"] == receipt["started_epoch"] + 900,
             "RECEIPT_EPOCH_DEADLINES_INVALID")
    _require(receipt["rollback_by_wall_ns"] == receipt["started_wall_ns"] + 720_000_000_000
             and receipt["incident_wall_ns"] == receipt["started_wall_ns"] + 900_000_000_000,
             "RECEIPT_WALL_DEADLINES_INVALID")
    _require(receipt["rollback_by_monotonic_ns"] == receipt["started_monotonic_ns"] + 720_000_000_000
             and receipt["incident_monotonic_ns"] == receipt["started_monotonic_ns"] + 900_000_000_000,
             "RECEIPT_MONOTONIC_DEADLINES_INVALID")
    _require(type(receipt["rollback_target_seconds"]) is int
             and 1 <= receipt["rollback_target_seconds"] <= 180,
             "RECEIPT_ROLLBACK_TARGET_INVALID")
    _require(isinstance(receipt["host_boot_id"], str)
             and HEX64.fullmatch(receipt["host_boot_id"]),
             "RECEIPT_HOST_BOOT_ID_INVALID")
    return receipt


def _effective_elapsed_ns(
        receipt: dict[str, Any], now_wall_ns: int, now_monotonic_ns: int
) -> int:
    _require(receipt["host_boot_id"] == _host_boot_id(), "HOST_OR_BOOT_CHANGED")
    monotonic_elapsed = now_monotonic_ns - int(receipt["started_monotonic_ns"])
    wall_elapsed = now_wall_ns - int(receipt["started_wall_ns"])
    _require(monotonic_elapsed >= 0, "MONOTONIC_CLOCK_MOVED_BACKWARDS")
    _require(wall_elapsed >= -5_000_000_000, "WALL_CLOCK_MOVED_BACKWARDS")
    return max(monotonic_elapsed, wall_elapsed, 0)


def _ensure_attempt_not_terminal(
        receipt_path: pathlib.Path, receipt: dict[str, Any]
) -> None:
    result_path = receipt_path.parent / f"{receipt['release_id']}.result.json"
    _require(not result_path.exists(), "ATTEMPT_ALREADY_TERMINAL")


def command_check(args: argparse.Namespace) -> int:
    receipt_path = _absolute_unresolved(args.receipt)
    receipt = _safe_receipt(receipt_path)
    _ensure_attempt_not_terminal(receipt_path, receipt)
    now_epoch, now_wall_ns, now_monotonic_ns = _clock_values(args)
    mutation_exists = _mutation_marker_path(receipt_path, receipt).exists()
    failure_path = _failure_marker_path(receipt_path, receipt)
    rollback_failure_path = _rollback_failure_marker_path(receipt_path, receipt)
    try:
        elapsed_ns = _effective_elapsed_ns(receipt, now_wall_ns, now_monotonic_ns)
    except ManifestError as error:
        if not mutation_exists:
            print(json.dumps({
                "status": "HALT_NOW", "reason_code": str(error),
                "elapsed_seconds": 900,
            }, sort_keys=True))
            return 15
        if not failure_path.exists():
            _record_failure(
                receipt_path, receipt, "clock-integrity", str(error),
                now_epoch, now_wall_ns, now_monotonic_ns)
        print(json.dumps({
            "status": "INCIDENT_RECOVERY_ONLY", "reason_code": str(error),
            "elapsed_seconds": 900,
        }, sort_keys=True))
        return 30
    elapsed_seconds = elapsed_ns // 1_000_000_000
    if failure_path.exists():
        failure = _safe_failure_marker(receipt_path, receipt)
        if rollback_failure_path.exists():
            rollback_failure = _safe_rollback_failure_marker(receipt_path, receipt)
            decision, reason = "INCIDENT_RECOVERY_ONLY", rollback_failure["reason_code"]
        elif elapsed_ns >= int(failure["deadline_elapsed_ns"]):
            decision, reason = "INCIDENT_RECOVERY_ONLY", "ROLLBACK_DEADLINE_REACHED"
        elif _rollback_marker_path(receipt_path, receipt).exists():
            _safe_rollback_marker(receipt_path, receipt)
            decision, reason = ("CONTINUE", "WITHIN_ROLLBACK_BUDGET") \
                if args.phase == "rollback" else ("ROLLBACK_NOW", failure["reason_code"])
        else:
            decision, reason = "ROLLBACK_NOW", failure["reason_code"]
    elif args.phase == "rollback":
        raise ManifestError("ROLLBACK_WITHOUT_RECORDED_FAILURE")
    else:
        decision, reason = slot_decision(elapsed_ns, args.phase)
        if decision != "CONTINUE" and mutation_exists:
            _record_failure(
                receipt_path, receipt, "slot-deadline", reason,
                now_epoch, now_wall_ns, now_monotonic_ns)
            if decision != "INCIDENT_RECOVERY_ONLY":
                decision = "ROLLBACK_NOW"
        elif decision != "CONTINUE":
            decision = "HALT_NOW"
    print(json.dumps({"status": decision, "reason_code": reason,
                      "elapsed_seconds": elapsed_seconds}, sort_keys=True))
    return {"CONTINUE": 0, "HALT_NOW": 15, "ROLLBACK_NOW": 20,
            "INCIDENT_RECOVERY_ONLY": 30}[decision]


def _rollback_marker_path(receipt_path: pathlib.Path, receipt: dict[str, Any]) -> pathlib.Path:
    return receipt_path.parent / f"{receipt['release_id']}.rollback.json"


def _mutation_marker_path(receipt_path: pathlib.Path, receipt: dict[str, Any]) -> pathlib.Path:
    return receipt_path.parent / f"{receipt['release_id']}.mutation.json"


def _failure_marker_path(receipt_path: pathlib.Path, receipt: dict[str, Any]) -> pathlib.Path:
    return receipt_path.parent / f"{receipt['release_id']}.failure.json"


def _rollback_failure_marker_path(
        receipt_path: pathlib.Path, receipt: dict[str, Any]
) -> pathlib.Path:
    return receipt_path.parent / f"{receipt['release_id']}.rollback-failure.json"


def _conservative_failure_elapsed_ns(
        receipt: dict[str, Any], now_wall_ns: int, now_monotonic_ns: int
) -> tuple[int, str]:
    try:
        return _effective_elapsed_ns(receipt, now_wall_ns, now_monotonic_ns), "TRUSTED"
    except ManifestError as error:
        return 900_000_000_000, str(error)


def _safe_failure_marker(
        receipt_path: pathlib.Path, receipt: dict[str, Any]
) -> dict[str, Any]:
    marker_path = _failure_marker_path(receipt_path, receipt)
    marker, _ = _load_json_snapshot(marker_path, "FAILURE_MARKER")
    details = os.lstat(marker_path)
    _require(stat.S_IMODE(details.st_mode) == 0o400 and details.st_nlink == 1,
             "FAILURE_MARKER_MODE_OR_LINK_INVALID")
    required = {
        "schema_version", "release_id", "receipt_sha256", "failed_gate_id",
        "reason_code", "occurred_epoch", "occurred_wall_ns", "occurred_monotonic_ns",
        "failure_elapsed_ns", "deadline_epoch", "deadline_wall_ns",
        "deadline_monotonic_ns", "deadline_elapsed_ns", "clock_status", "status",
    }
    _require(set(marker) == required and marker["schema_version"] == "1.0"
             and marker["status"] == "FAILURE_RECORDED"
             and marker["release_id"] == receipt["release_id"]
             and marker["receipt_sha256"] == _sha256_file(receipt_path),
             "FAILURE_MARKER_FIELDS_INVALID")
    eligible_gates = {
        gate["id"] for gate in receipt["gates"] if gate["phase"] != "rollback"
    } | SPECIAL_FAILURE_IDS
    _require(marker["failed_gate_id"] in eligible_gates
             and isinstance(marker["reason_code"], str)
             and REASON_CODE.fullmatch(marker["reason_code"]),
             "FAILURE_TRIGGER_INVALID")
    failure_elapsed_ns = int(marker["failure_elapsed_ns"])
    expected_deadline = min(
        failure_elapsed_ns + receipt["rollback_target_seconds"] * 1_000_000_000,
        900_000_000_000,
    )
    remaining_ns = max(0, expected_deadline - failure_elapsed_ns)
    _require(0 <= failure_elapsed_ns
             and marker["deadline_elapsed_ns"] == expected_deadline
             and marker["deadline_wall_ns"] == marker["occurred_wall_ns"] + remaining_ns
             and marker["deadline_monotonic_ns"] == marker["occurred_monotonic_ns"] + remaining_ns
             and marker["deadline_epoch"] == marker["occurred_epoch"]
             + remaining_ns // 1_000_000_000
             and (marker["clock_status"] == "TRUSTED"
                  or marker["clock_status"] in {
                      "HOST_OR_BOOT_CHANGED", "MONOTONIC_CLOCK_MOVED_BACKWARDS",
                      "WALL_CLOCK_MOVED_BACKWARDS",
                  }),
             "FAILURE_DEADLINE_INVALID")
    return marker


def _record_failure(
        receipt_path: pathlib.Path, receipt: dict[str, Any], failed_gate_id: str,
        reason_code: str, now_epoch: int, now_wall_ns: int, now_monotonic_ns: int
) -> dict[str, Any]:
    _safe_mutation_marker(receipt_path, receipt)
    eligible_gates = {
        gate["id"] for gate in receipt["gates"] if gate["phase"] != "rollback"
    } | SPECIAL_FAILURE_IDS
    _require(failed_gate_id in eligible_gates, "FAILURE_GATE_INVALID")
    _require(isinstance(reason_code, str) and REASON_CODE.fullmatch(reason_code),
             "FAILURE_REASON_CODE_INVALID")
    failure_elapsed_ns, clock_status = _conservative_failure_elapsed_ns(
        receipt, now_wall_ns, now_monotonic_ns)
    deadline_elapsed_ns = min(
        failure_elapsed_ns + receipt["rollback_target_seconds"] * 1_000_000_000,
        900_000_000_000,
    )
    remaining_ns = max(0, deadline_elapsed_ns - failure_elapsed_ns)
    marker = {
        "schema_version": "1.0",
        "release_id": receipt["release_id"],
        "receipt_sha256": _sha256_file(receipt_path),
        "failed_gate_id": failed_gate_id,
        "reason_code": reason_code,
        "occurred_epoch": now_epoch,
        "occurred_wall_ns": now_wall_ns,
        "occurred_monotonic_ns": now_monotonic_ns,
        "failure_elapsed_ns": failure_elapsed_ns,
        "deadline_epoch": now_epoch + remaining_ns // 1_000_000_000,
        "deadline_wall_ns": now_wall_ns + remaining_ns,
        "deadline_monotonic_ns": now_monotonic_ns + remaining_ns,
        "deadline_elapsed_ns": deadline_elapsed_ns,
        "clock_status": clock_status,
        "status": "FAILURE_RECORDED",
    }
    _write_exclusive(_failure_marker_path(receipt_path, receipt), marker)
    return marker


def command_record_failure(args: argparse.Namespace) -> int:
    receipt_path = _absolute_unresolved(args.receipt)
    receipt = _safe_receipt(receipt_path)
    _ensure_attempt_not_terminal(receipt_path, receipt)
    _require(not _rollback_marker_path(receipt_path, receipt).exists(),
             "FAILURE_AFTER_ROLLBACK_TRIGGER_FORBIDDEN")
    now_epoch, now_wall_ns, now_monotonic_ns = _clock_values(args)
    marker = _record_failure(
        receipt_path, receipt, args.failed_gate_id, args.reason_code,
        now_epoch, now_wall_ns, now_monotonic_ns)
    print(json.dumps({
        "status": "FAILURE_RECORDED", "release_id": receipt["release_id"],
        "failed_gate_id": marker["failed_gate_id"],
        "reason_code": marker["reason_code"],
        "deadline_epoch": marker["deadline_epoch"],
        "clock_status": marker["clock_status"],
    }, sort_keys=True))
    return 0


def _safe_mutation_marker(
        receipt_path: pathlib.Path, receipt: dict[str, Any]
) -> dict[str, Any]:
    marker_path = _mutation_marker_path(receipt_path, receipt)
    marker, _ = _load_json_snapshot(marker_path, "MUTATION_MARKER")
    details = os.lstat(marker_path)
    _require(stat.S_IMODE(details.st_mode) == 0o400 and details.st_nlink == 1,
             "MUTATION_MARKER_MODE_OR_LINK_INVALID")
    required = {
        "schema_version", "release_id", "receipt_sha256", "component_id",
        "action_code", "started_epoch", "started_wall_ns", "started_monotonic_ns",
        "elapsed_ns", "status",
    }
    _require(set(marker) == required and marker["schema_version"] == "1.0"
             and marker["status"] == "MUTATION_STARTED"
             and marker["release_id"] == receipt["release_id"]
             and marker["receipt_sha256"] == _sha256_file(receipt_path),
             "MUTATION_MARKER_FIELDS_INVALID")
    _require(marker["component_id"] in {
        component["id"] for component in receipt["components"]
    } and isinstance(marker["action_code"], str)
      and REASON_CODE.fullmatch(marker["action_code"])
      and type(marker["elapsed_ns"]) is int
      and 0 <= marker["elapsed_ns"] < 720_000_000_000,
      "MUTATION_MARKER_TRIGGER_INVALID")
    return marker


def command_mark_mutation(args: argparse.Namespace) -> int:
    receipt_path = _absolute_unresolved(args.receipt)
    receipt = _safe_receipt(receipt_path)
    _ensure_attempt_not_terminal(receipt_path, receipt)
    _require(args.component_id in {
        component["id"] for component in receipt["components"]
    }, "MUTATION_COMPONENT_INVALID")
    _require(isinstance(args.action_code, str) and REASON_CODE.fullmatch(args.action_code),
             "MUTATION_ACTION_CODE_INVALID")
    _require(not _rollback_marker_path(receipt_path, receipt).exists(),
             "MUTATION_AFTER_ROLLBACK_TRIGGER_FORBIDDEN")
    _require(not _failure_marker_path(receipt_path, receipt).exists(),
             "MUTATION_AFTER_FAILURE_FORBIDDEN")
    now_epoch, now_wall_ns, now_monotonic_ns = _clock_values(args)
    elapsed_ns = _effective_elapsed_ns(receipt, now_wall_ns, now_monotonic_ns)
    _require(elapsed_ns < 720_000_000_000, "MUTATION_AT_OR_AFTER_FORWARD_DEADLINE")
    marker = {
        "schema_version": "1.0",
        "release_id": receipt["release_id"],
        "receipt_sha256": _sha256_file(receipt_path),
        "component_id": args.component_id,
        "action_code": args.action_code,
        "started_epoch": now_epoch,
        "started_wall_ns": now_wall_ns,
        "started_monotonic_ns": now_monotonic_ns,
        "elapsed_ns": elapsed_ns,
        "status": "MUTATION_STARTED",
    }
    _write_exclusive(_mutation_marker_path(receipt_path, receipt), marker)
    print(json.dumps({
        "status": "MUTATION_STARTED", "release_id": receipt["release_id"],
        "component_id": args.component_id, "action_code": args.action_code,
    }, sort_keys=True))
    return 0


def _safe_rollback_marker(
        receipt_path: pathlib.Path, receipt: dict[str, Any]
) -> dict[str, Any]:
    marker_path = _rollback_marker_path(receipt_path, receipt)
    marker, _ = _load_json_snapshot(marker_path, "ROLLBACK_MARKER")
    details = os.lstat(marker_path)
    _require(stat.S_IMODE(details.st_mode) == 0o400 and details.st_nlink == 1,
             "ROLLBACK_MARKER_MODE_OR_LINK_INVALID")
    required = {
        "schema_version", "release_id", "receipt_sha256", "failure_sha256", "failed_gate_id",
        "reason_code", "started_epoch", "started_wall_ns", "started_monotonic_ns",
        "failure_elapsed_ns", "deadline_epoch", "deadline_wall_ns",
        "deadline_monotonic_ns", "deadline_elapsed_ns", "clock_status", "status",
    }
    _require(set(marker) == required and marker["schema_version"] == "1.0"
             and marker["status"] == "ROLLBACK_ACTIVE"
             and marker["release_id"] == receipt["release_id"],
             "ROLLBACK_MARKER_FIELDS_INVALID")
    _require(marker["receipt_sha256"] == _sha256_file(receipt_path),
             "ROLLBACK_MARKER_RECEIPT_MISMATCH")
    failure = _safe_failure_marker(receipt_path, receipt)
    failure_path = _failure_marker_path(receipt_path, receipt)
    _require(marker["failure_sha256"] == _sha256_file(failure_path)
             and marker["failed_gate_id"] == failure["failed_gate_id"]
             and marker["reason_code"] == failure["reason_code"]
             and marker["failure_elapsed_ns"] == failure["failure_elapsed_ns"]
             and marker["deadline_elapsed_ns"] == failure["deadline_elapsed_ns"]
             and marker["deadline_monotonic_ns"] == failure["deadline_monotonic_ns"]
             and marker["deadline_wall_ns"] == failure["deadline_wall_ns"]
             and marker["deadline_epoch"] == failure["deadline_epoch"]
             and marker["clock_status"] == failure["clock_status"],
             "ROLLBACK_MARKER_FAILURE_MISMATCH")
    return marker


def _safe_rollback_failure_marker(
        receipt_path: pathlib.Path, receipt: dict[str, Any]
) -> dict[str, Any]:
    marker_path = _rollback_failure_marker_path(receipt_path, receipt)
    marker, _ = _load_json_snapshot(marker_path, "ROLLBACK_FAILURE_MARKER")
    details = os.lstat(marker_path)
    _require(stat.S_IMODE(details.st_mode) == 0o400 and details.st_nlink == 1,
             "ROLLBACK_FAILURE_MARKER_MODE_OR_LINK_INVALID")
    required = {
        "schema_version", "release_id", "receipt_sha256", "rollback_sha256",
        "failed_gate_id", "reason_code", "occurred_epoch", "occurred_wall_ns",
        "occurred_monotonic_ns", "elapsed_ns", "clock_status", "status",
    }
    _require(set(marker) == required and marker["schema_version"] == "1.0"
             and marker["status"] == "ROLLBACK_FAILURE_RECORDED"
             and marker["release_id"] == receipt["release_id"]
             and marker["receipt_sha256"] == _sha256_file(receipt_path),
             "ROLLBACK_FAILURE_MARKER_FIELDS_INVALID")
    rollback_path = _rollback_marker_path(receipt_path, receipt)
    _safe_rollback_marker(receipt_path, receipt)
    rollback_gate_ids = {
        gate["id"] for gate in receipt["gates"] if gate["phase"] == "rollback"
    }
    _require(marker["rollback_sha256"] == _sha256_file(rollback_path)
             and marker["failed_gate_id"] in rollback_gate_ids
             and isinstance(marker["reason_code"], str)
             and REASON_CODE.fullmatch(marker["reason_code"])
             and type(marker["elapsed_ns"]) is int and marker["elapsed_ns"] >= 0
             and (marker["clock_status"] == "TRUSTED"
                  or marker["clock_status"] in {
                      "HOST_OR_BOOT_CHANGED", "MONOTONIC_CLOCK_MOVED_BACKWARDS",
                      "WALL_CLOCK_MOVED_BACKWARDS",
                  }),
             "ROLLBACK_FAILURE_TRIGGER_INVALID")
    return marker


def command_begin_rollback(args: argparse.Namespace) -> int:
    receipt_path = _absolute_unresolved(args.receipt)
    receipt = _safe_receipt(receipt_path)
    _ensure_attempt_not_terminal(receipt_path, receipt)
    _safe_mutation_marker(receipt_path, receipt)
    failure = _safe_failure_marker(receipt_path, receipt)
    now_epoch, now_wall_ns, now_monotonic_ns = _clock_values(args)
    marker = {
        "schema_version": "1.0",
        "release_id": receipt["release_id"],
        "receipt_sha256": _sha256_file(receipt_path),
        "failure_sha256": _sha256_file(_failure_marker_path(receipt_path, receipt)),
        "failed_gate_id": failure["failed_gate_id"],
        "reason_code": failure["reason_code"],
        "started_epoch": now_epoch,
        "started_wall_ns": now_wall_ns,
        "started_monotonic_ns": now_monotonic_ns,
        "failure_elapsed_ns": failure["failure_elapsed_ns"],
        "deadline_epoch": failure["deadline_epoch"],
        "deadline_wall_ns": failure["deadline_wall_ns"],
        "deadline_monotonic_ns": failure["deadline_monotonic_ns"],
        "deadline_elapsed_ns": failure["deadline_elapsed_ns"],
        "clock_status": failure["clock_status"],
        "status": "ROLLBACK_ACTIVE",
    }
    marker_path = _rollback_marker_path(receipt_path, receipt)
    _write_exclusive(marker_path, marker)
    print(json.dumps({
        "status": "ROLLBACK_ACTIVE", "release_id": receipt["release_id"],
        "failed_gate_id": failure["failed_gate_id"], "reason_code": failure["reason_code"],
        "deadline_epoch": failure["deadline_epoch"],
        "clock_status": failure["clock_status"],
    }, sort_keys=True))
    return 0


def command_record_rollback_failure(args: argparse.Namespace) -> int:
    receipt_path = _absolute_unresolved(args.receipt)
    receipt = _safe_receipt(receipt_path)
    _ensure_attempt_not_terminal(receipt_path, receipt)
    _safe_mutation_marker(receipt_path, receipt)
    _safe_failure_marker(receipt_path, receipt)
    rollback_path = _rollback_marker_path(receipt_path, receipt)
    _safe_rollback_marker(receipt_path, receipt)
    rollback_gate_ids = {
        gate["id"] for gate in receipt["gates"] if gate["phase"] == "rollback"
    }
    _require(args.failed_gate_id in rollback_gate_ids, "ROLLBACK_FAILURE_GATE_INVALID")
    _require(isinstance(args.reason_code, str) and REASON_CODE.fullmatch(args.reason_code),
             "ROLLBACK_FAILURE_REASON_CODE_INVALID")
    now_epoch, now_wall_ns, now_monotonic_ns = _clock_values(args)
    elapsed_ns, clock_status = _conservative_failure_elapsed_ns(
        receipt, now_wall_ns, now_monotonic_ns)
    marker = {
        "schema_version": "1.0",
        "release_id": receipt["release_id"],
        "receipt_sha256": _sha256_file(receipt_path),
        "rollback_sha256": _sha256_file(rollback_path),
        "failed_gate_id": args.failed_gate_id,
        "reason_code": args.reason_code,
        "occurred_epoch": now_epoch,
        "occurred_wall_ns": now_wall_ns,
        "occurred_monotonic_ns": now_monotonic_ns,
        "elapsed_ns": elapsed_ns,
        "clock_status": clock_status,
        "status": "ROLLBACK_FAILURE_RECORDED",
    }
    _write_exclusive(_rollback_failure_marker_path(receipt_path, receipt), marker)
    print(json.dumps({
        "status": "INCIDENT_RECOVERY_ONLY", "release_id": receipt["release_id"],
        "failed_gate_id": args.failed_gate_id, "reason_code": args.reason_code,
        "clock_status": clock_status,
    }, sort_keys=True))
    return 30


def command_finish(args: argparse.Namespace) -> int:
    receipt_path = _absolute_unresolved(args.receipt)
    receipt = _safe_receipt(receipt_path)
    _ensure_attempt_not_terminal(receipt_path, receipt)
    _require(args.outcome in OUTCOMES, "OUTCOME_INVALID")
    live_path = _absolute_unresolved(args.live_identities_file)
    live_document, live_sha256 = _load_json_snapshot(live_path, "LIVE_IDENTITIES")
    _require(set(live_document) == {"schema_version", "release_id", "components"}
             and live_document["schema_version"] == "1.0"
             and live_document["release_id"] == receipt["release_id"],
             "LIVE_IDENTITIES_HEADER_INVALID")
    live_components = live_document["components"]
    _require(isinstance(live_components, list)
             and len(live_components) == len(receipt["components"]),
             "LIVE_COMPONENTS_INVALID")
    live_by_id: dict[str, dict[str, str]] = {}
    for component in live_components:
        _require(isinstance(component, dict)
                 and set(component) == {"id", "commit", "tree", "artifact_sha256"},
                 "LIVE_COMPONENT_FIELDS_INVALID")
        component_id = component["id"]
        _require(isinstance(component_id, str) and component_id not in live_by_id,
                 "LIVE_COMPONENT_ID_INVALID_OR_DUPLICATE")
        _require(isinstance(component["commit"], str) and HEX40.fullmatch(component["commit"]),
                 "LIVE_COMMIT_INVALID")
        _require(isinstance(component["tree"], str) and HEX40.fullmatch(component["tree"]),
                 "LIVE_TREE_INVALID")
        _require(isinstance(component["artifact_sha256"], str)
                 and HEX64.fullmatch(component["artifact_sha256"]),
                 "LIVE_ARTIFACT_HASH_INVALID")
        live_by_id[component_id] = component
    _require(set(live_by_id) == {component["id"] for component in receipt["components"]},
             "LIVE_COMPONENT_SET_MISMATCH")

    gate_path = _absolute_unresolved(args.gate_summary_file)
    gate_document, gate_summary_sha256 = _load_json_snapshot(gate_path, "GATE_SUMMARY")
    _require(set(gate_document) == {
        "schema_version", "release_id", "manifest_sha256", "results",
    } and gate_document["schema_version"] == "1.0"
      and gate_document["release_id"] == receipt["release_id"]
      and gate_document["manifest_sha256"] == receipt["manifest_sha256"],
      "GATE_SUMMARY_HEADER_INVALID")
    results = gate_document["results"]
    _require(isinstance(results, list) and len(results) == len(receipt["gates"]),
             "GATE_RESULT_COUNT_INVALID")
    expected_gates = {gate["id"]: gate for gate in receipt["gates"]}
    result_by_id: dict[str, dict[str, Any]] = {}
    for gate_result in results:
        _require(isinstance(gate_result, dict) and set(gate_result) == {
            "id", "version", "status", "reason_code", "started_epoch", "finished_epoch",
            "duration_ms", "attempts", "evidence_sha256", "evidence_reference",
        }, "GATE_RESULT_FIELDS_INVALID")
        gate_id = gate_result["id"]
        _require(isinstance(gate_id, str) and gate_id in expected_gates
                 and gate_id not in result_by_id, "GATE_RESULT_ID_INVALID_OR_DUPLICATE")
        _require(gate_result["version"] == expected_gates[gate_id]["version"],
                 "GATE_RESULT_VERSION_MISMATCH")
        _require(gate_result["status"] in {"PASS", "FAIL", "ERROR", "SKIPPED"},
                 "GATE_RESULT_STATUS_INVALID")
        _require(isinstance(gate_result["reason_code"], str)
                 and REASON_CODE.fullmatch(gate_result["reason_code"]),
                 "GATE_RESULT_REASON_INVALID")
        _require(type(gate_result["duration_ms"]) is int
                 and 0 <= gate_result["duration_ms"]
                 <= expected_gates[gate_id]["timeout_seconds"] * 1000,
                 "GATE_RESULT_DURATION_INVALID")
        _require(type(gate_result["started_epoch"]) is int
                 and type(gate_result["finished_epoch"]) is int
                 and gate_result["started_epoch"] >= receipt["started_epoch"]
                 and gate_result["finished_epoch"] >= gate_result["started_epoch"]
                 and (gate_result["finished_epoch"] - gate_result["started_epoch"]) * 1000
                 <= gate_result["duration_ms"] + 999,
                 "GATE_RESULT_TIMESTAMPS_INVALID")
        expected_attempt_range = ({0} if gate_result["status"] == "SKIPPED"
                                  else set(range(1, expected_gates[gate_id]["max_attempts"] + 1)))
        _require(type(gate_result["attempts"]) is int
                 and gate_result["attempts"] in expected_attempt_range,
                 "GATE_RESULT_ATTEMPTS_INVALID")
        _require(isinstance(gate_result["evidence_sha256"], str)
                 and HEX64.fullmatch(gate_result["evidence_sha256"]),
                 "GATE_RESULT_EVIDENCE_HASH_INVALID")
        _require(isinstance(gate_result["evidence_reference"], str)
                 and 3 <= len(gate_result["evidence_reference"]) <= 200
                 and PLACEHOLDER.search(gate_result["evidence_reference"]) is None
                 and URL_USERINFO.search(gate_result["evidence_reference"]) is None
                 and "?" not in gate_result["evidence_reference"]
                 and "#" not in gate_result["evidence_reference"],
                 "GATE_RESULT_EVIDENCE_REFERENCE_INVALID")
        if gate_result["status"] == "SKIPPED":
            _require(gate_result["duration_ms"] == 0
                     and gate_result["evidence_sha256"] == "0" * 64
                     and gate_result["evidence_reference"] == "none",
                     "SKIPPED_GATE_RESULT_INVALID")
        result_by_id[gate_id] = gate_result
    _require(set(result_by_id) == set(expected_gates), "GATE_RESULT_SET_MISMATCH")
    now_epoch, now_wall_ns, now_monotonic_ns = _clock_values(args)
    clock_status = "TRUSTED"
    mutation_marker_path = _mutation_marker_path(receipt_path, receipt)
    mutation_exists = mutation_marker_path.exists()
    try:
        elapsed_ns = _effective_elapsed_ns(receipt, now_wall_ns, now_monotonic_ns)
    except ManifestError as error:
        no_mutation_clock_halt = (
            args.outcome in {"rejected_at_admission", "halted_before_mutation"}
            and not mutation_exists
        )
        if args.outcome != "incident_recovery_continues" and not no_mutation_clock_halt:
            raise
        elapsed_ns = 900_000_000_000
        clock_status = str(error)
    if clock_status == "TRUSTED":
        _require(all(result["finished_epoch"] <= now_epoch + 5 for result in results),
                 "GATE_RESULT_FROM_FUTURE")
    else:
        _require(all(result["finished_epoch"] <= receipt["incident_epoch"]
                     for result in results),
                 "UNTRUSTED_CLOCK_GATE_RESULT_OUTSIDE_RECEIPT_WINDOW")
    elapsed_seconds = elapsed_ns // 1_000_000_000
    _require(type(args.outage_seconds) is int
             and 0 <= args.outage_seconds <= elapsed_seconds,
             "OUTAGE_DURATION_INVALID")
    rollback_marker_path = _rollback_marker_path(receipt_path, receipt)
    failure_marker_path = _failure_marker_path(receipt_path, receipt)
    rollback_failure_marker_path = _rollback_failure_marker_path(receipt_path, receipt)
    rollback_marker: dict[str, Any] | None = None
    failure_marker: dict[str, Any] | None = None
    rollback_failure_marker: dict[str, Any] | None = None
    if args.outcome in {"rolled_back", "incident_recovery_continues"}:
        failure_marker = _safe_failure_marker(receipt_path, receipt)
        rollback_marker = _safe_rollback_marker(receipt_path, receipt)
    else:
        _require(not rollback_marker_path.exists(),
                 "NON_ROLLBACK_OUTCOME_AFTER_ROLLBACK_TRIGGER_FORBIDDEN")
        _require(not failure_marker_path.exists(),
                 "NON_ROLLBACK_OUTCOME_AFTER_RECORDED_FAILURE_FORBIDDEN")
    if rollback_failure_marker_path.exists():
        _require(args.outcome == "incident_recovery_continues",
                 "NON_INCIDENT_OUTCOME_AFTER_ROLLBACK_FAILURE_FORBIDDEN")
        rollback_failure_marker = _safe_rollback_failure_marker(receipt_path, receipt)
    mutation_marker: dict[str, Any] | None = None
    if args.outcome in {"deployed_verified", "rolled_back", "incident_recovery_continues"}:
        mutation_marker = _safe_mutation_marker(receipt_path, receipt)
    else:
        _require(not mutation_marker_path.exists(),
                 "NO_MUTATION_OUTCOME_AFTER_MUTATION_FORBIDDEN")
    forward_ids = {
        gate_id for gate_id, gate in expected_gates.items() if gate["phase"] != "rollback"
    }
    rollback_ids = set(expected_gates) - forward_ids
    if failure_marker is not None:
        failed_gate_id = failure_marker["failed_gate_id"]
        failure_reason = failure_marker["reason_code"]
        if failed_gate_id in SPECIAL_FAILURE_IDS:
            allowed_special_reasons = {
                "slot-deadline": {
                    "ADMISSION_DEADLINE_REACHED", "BACKUP_DEADLINE_REACHED",
                    "CUTOVER_DEADLINE_REACHED", "VERIFICATION_DEADLINE_REACHED",
                    "ACTIVE_WINDOW_EXHAUSTED",
                },
                "clock-integrity": {
                    "HOST_OR_BOOT_CHANGED", "MONOTONIC_CLOCK_MOVED_BACKWARDS",
                    "WALL_CLOCK_MOVED_BACKWARDS",
                },
            }
            _require(failure_reason in allowed_special_reasons[failed_gate_id],
                     "SPECIAL_FAILURE_REASON_INVALID")
            _require(any(
                result_by_id[gate_id]["status"] in {"FAIL", "ERROR"}
                and result_by_id[gate_id]["reason_code"] == failure_reason
                for gate_id in forward_ids
            ), "SPECIAL_FAILURE_GATE_RESULT_MISMATCH")
        else:
            _require(result_by_id[failed_gate_id]["status"] in {"FAIL", "ERROR"}
                     and result_by_id[failed_gate_id]["reason_code"] == failure_reason,
                     "FAILURE_GATE_RESULT_MISMATCH")
    if rollback_failure_marker is not None:
        rollback_failed_gate_id = rollback_failure_marker["failed_gate_id"]
        _require(result_by_id[rollback_failed_gate_id]["status"] in {"FAIL", "ERROR"}
                 and result_by_id[rollback_failed_gate_id]["reason_code"]
                 == rollback_failure_marker["reason_code"],
                 "ROLLBACK_FAILURE_GATE_RESULT_MISMATCH")
    if args.outcome == "deployed_verified":
        _require(elapsed_ns < 720_000_000_000,
                 "SUCCESS_AT_OR_AFTER_ROLLBACK_DEADLINE_FORBIDDEN")
        _require(args.state_changed and not args.rollback_ran,
                 "DEPLOYED_OUTCOME_FLAGS_INVALID")
        _require(all(
            {key: live_by_id[component["id"]][key]
             for key in ("commit", "tree", "artifact_sha256")} == component["candidate"]
            for component in receipt["components"]
        ), "DEPLOYED_LIVE_IDENTITY_MISMATCH")
        _require(all(result_by_id[gate_id]["status"] == "PASS" for gate_id in forward_ids)
                 and all(result_by_id[gate_id]["status"] == "SKIPPED"
                         for gate_id in rollback_ids),
                 "DEPLOYED_GATE_RESULTS_INVALID")
    elif args.outcome in {"rejected_at_admission", "halted_before_mutation"}:
        _require(not args.state_changed and not args.rollback_ran,
                 "NO_MUTATION_OUTCOME_FLAGS_INVALID")
        _require(all(
            {key: live_by_id[component["id"]][key]
             for key in ("commit", "tree", "artifact_sha256")} == component["expected_live"]
            for component in receipt["components"]
        ), "NO_MUTATION_LIVE_IDENTITY_MISMATCH")
        phase_order = {
            "admission": 0, "backup": 1, "cutover": 2,
            "verification": 3, "rollback": 4,
        }
        ordered_gate_ids = [
            gate["id"] for _, gate in sorted(
                enumerate(receipt["gates"]),
                key=lambda item: (phase_order[item[1]["phase"]], item[0]),
            )
        ]
        failed_positions = [
            index for index, gate_id in enumerate(ordered_gate_ids)
            if result_by_id[gate_id]["status"] in {"FAIL", "ERROR"}
        ]
        _require(len(failed_positions) == 1, "NO_MUTATION_GATE_RESULTS_INVALID")
        failed_position = failed_positions[0]
        failed_gate_id = ordered_gate_ids[failed_position]
        failed_phase = expected_gates[failed_gate_id]["phase"]
        allowed_failure_phases = ({"admission"}
                                  if args.outcome == "rejected_at_admission"
                                  else {"backup", "cutover", "verification"})
        _require(failed_phase in allowed_failure_phases
                 and all(result_by_id[gate_id]["status"] == "PASS"
                         for gate_id in ordered_gate_ids[:failed_position])
                 and all(result_by_id[gate_id]["status"] == "SKIPPED"
                         for gate_id in ordered_gate_ids[failed_position + 1:]),
                 "NO_MUTATION_GATE_RESULTS_INVALID")
        if clock_status != "TRUSTED":
            _require(result_by_id[failed_gate_id]["reason_code"] == clock_status,
                     "NO_MUTATION_CLOCK_FAILURE_RESULT_MISMATCH")
    elif args.outcome == "rolled_back":
        _require(rollback_marker is not None
                 and elapsed_ns < int(rollback_marker["deadline_elapsed_ns"])
                 and elapsed_ns < 900_000_000_000,
                 "ROLLBACK_AT_OR_AFTER_DEADLINE_FORBIDDEN")
        _require(args.rollback_ran, "ROLLBACK_OUTCOME_FLAGS_INVALID")
        _require(all(
            {key: live_by_id[component["id"]][key]
             for key in ("commit", "tree", "artifact_sha256")} == component["rollback"]
            for component in receipt["components"]
        ), "ROLLBACK_LIVE_IDENTITY_MISMATCH")
        _require(all(result_by_id[gate_id]["status"] == "PASS" for gate_id in rollback_ids)
                 and any(result_by_id[gate_id]["status"] in {"FAIL", "ERROR"}
                         for gate_id in forward_ids),
                 "ROLLBACK_GATE_RESULTS_INVALID")
    elif args.outcome == "incident_recovery_continues":
        _require(rollback_marker is not None
                 and (rollback_failure_marker is not None
                      or elapsed_ns >= int(rollback_marker["deadline_elapsed_ns"])
                      or elapsed_seconds >= 900),
                 "INCIDENT_BEFORE_ROLLBACK_DEADLINE")
        _require(args.rollback_ran, "INCIDENT_OUTCOME_FLAGS_INVALID")
        _require(any(result_by_id[gate_id]["status"] in {"FAIL", "ERROR"}
                     for gate_id in rollback_ids), "INCIDENT_GATE_RESULTS_INVALID")
    next_owner = {
        "deployed_verified": "product-acceptance",
        "rejected_at_admission": "development",
        "halted_before_mutation": "development",
        "rolled_back": "development",
        "incident_recovery_continues": "incident-response",
    }[args.outcome]
    reason_codes = sorted({
        result["reason_code"] for result in results if result["status"] in {"FAIL", "ERROR"}
    }) or ["ALL_REQUIRED_GATES_PASSED"]
    result = {
        "schema_version": "1.0",
        "release_id": receipt["release_id"],
        "manifest_sha256": receipt["manifest_sha256"],
        "runner_sha256": receipt["runner_sha256"],
        "approval_id": receipt["approval_id"],
        "approval_reference": receipt["approval_reference"],
        "approval_issued_by": receipt["approval_issued_by"],
        "approval_sha256": receipt["approval_sha256"],
        "approval_consumption_sha256": receipt["approval_consumption_sha256"],
        "attestation_hashes": receipt["attestation_hashes"],
        "gate_certification_hashes": receipt["gate_certification_hashes"],
        "overlay_hashes": receipt["overlay_hashes"],
        "started_epoch": receipt["started_epoch"],
        "finished_epoch": now_epoch,
        "elapsed_seconds": elapsed_seconds,
        "clock_status": clock_status,
        "outcome": args.outcome,
        "live_components": live_components,
        "live_identities_sha256": live_sha256,
        "gate_summary_sha256": gate_summary_sha256,
        "gate_reason_codes": reason_codes,
        "outage_seconds": args.outage_seconds,
        "next_owner": next_owner,
        "state_changed": args.state_changed,
        "rollback_ran": args.rollback_ran,
        "rollback_trigger": None if rollback_marker is None else {
            "failed_gate_id": rollback_marker["failed_gate_id"],
            "reason_code": rollback_marker["reason_code"],
            "started_epoch": rollback_marker["started_epoch"],
            "deadline_epoch": rollback_marker["deadline_epoch"],
        },
        "failure_recorded": None if failure_marker is None else {
            "failed_gate_id": failure_marker["failed_gate_id"],
            "reason_code": failure_marker["reason_code"],
            "occurred_epoch": failure_marker["occurred_epoch"],
            "deadline_epoch": failure_marker["deadline_epoch"],
            "clock_status": failure_marker["clock_status"],
        },
        "rollback_failure_recorded": None if rollback_failure_marker is None else {
            "failed_gate_id": rollback_failure_marker["failed_gate_id"],
            "reason_code": rollback_failure_marker["reason_code"],
            "occurred_epoch": rollback_failure_marker["occurred_epoch"],
            "clock_status": rollback_failure_marker["clock_status"],
        },
        "mutation_started": None if mutation_marker is None else {
            "component_id": mutation_marker["component_id"],
            "action_code": mutation_marker["action_code"],
            "started_epoch": mutation_marker["started_epoch"],
        },
    }
    result_path = receipt_path.parent / f"{receipt['release_id']}.result.json"
    _write_exclusive(result_path, result)
    print(json.dumps({"status": "TERMINAL", "outcome": args.outcome,
                      "live_identities_sha256": live_sha256}, sort_keys=True))
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser()
    sub = root.add_subparsers(dest="command", required=True)
    validate = sub.add_parser("validate")
    validate.add_argument("manifest")
    validate.add_argument("runner_file")
    validate.add_argument("approval_file")
    validate.add_argument("--attestation", action="append", default=[], metavar="ID=PATH")
    validate.add_argument("--gate-cert", action="append", default=[], metavar="ID=PATH")
    validate.add_argument("--overlay", action="append", default=[], metavar="ID=PATH")
    validate.set_defaults(func=command_validate)
    start = sub.add_parser("start")
    start.add_argument("manifest")
    start.add_argument("runner_file")
    start.add_argument("approval_file")
    start.add_argument("receipt")
    start.add_argument("--attestation", action="append", default=[], metavar="ID=PATH")
    start.add_argument("--gate-cert", action="append", default=[], metavar="ID=PATH")
    start.add_argument("--overlay", action="append", default=[], metavar="ID=PATH")
    start.set_defaults(func=command_start)
    check = sub.add_parser("check")
    check.add_argument("receipt")
    check.add_argument("phase", choices=["admission", "backup", "cutover", "verification", "rollback"])
    check.set_defaults(func=command_check)
    mark_mutation = sub.add_parser("mark-mutation")
    mark_mutation.add_argument("receipt")
    mark_mutation.add_argument("component_id")
    mark_mutation.add_argument("action_code")
    mark_mutation.set_defaults(func=command_mark_mutation)
    record_failure = sub.add_parser("record-failure")
    record_failure.add_argument("receipt")
    record_failure.add_argument("failed_gate_id")
    record_failure.add_argument("reason_code")
    record_failure.set_defaults(func=command_record_failure)
    begin_rollback = sub.add_parser("begin-rollback")
    begin_rollback.add_argument("receipt")
    begin_rollback.set_defaults(func=command_begin_rollback)
    record_rollback_failure = sub.add_parser("record-rollback-failure")
    record_rollback_failure.add_argument("receipt")
    record_rollback_failure.add_argument("failed_gate_id")
    record_rollback_failure.add_argument("reason_code")
    record_rollback_failure.set_defaults(func=command_record_rollback_failure)
    finish = sub.add_parser("finish")
    finish.add_argument("receipt")
    finish.add_argument("outcome", choices=sorted(OUTCOMES))
    finish.add_argument("live_identities_file")
    finish.add_argument("gate_summary_file")
    finish.add_argument("outage_seconds", type=int)
    finish.add_argument("--state-changed", action=argparse.BooleanOptionalAction, required=True)
    finish.add_argument("--rollback-ran", action=argparse.BooleanOptionalAction, required=True)
    finish.set_defaults(func=command_finish)
    return root


def main() -> int:
    args = parser().parse_args()
    try:
        return args.func(args)
    except (ManifestError, json.JSONDecodeError, OSError, KeyError, TypeError) as error:
        print(json.dumps({"status": "ERROR", "reason_code": str(error)}, sort_keys=True))
        return 10


if __name__ == "__main__":
    sys.exit(main())

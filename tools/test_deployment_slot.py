import hashlib
import json
import pathlib
import tempfile
import unittest

try:
    from . import deployment_slot
except ImportError:
    import deployment_slot


ROOT = pathlib.Path(__file__).resolve().parent


class DeploymentSlotTests(unittest.TestCase):
    def manifest(self):
        return json.loads((ROOT / "release-manifest.example.json").read_text(encoding="utf-8"))

    def assert_invalid(self, value, code):
        with self.assertRaisesRegex(deployment_slot.ManifestError, code):
            deployment_slot.validate_manifest(value)

    def write_packet(self, root, value):
        runner = root / "runner.sh"
        runner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        runner.chmod(0o700)
        value["runner"]["sha256"] = hashlib.sha256(runner.read_bytes()).hexdigest()
        attestations = []
        for key in value["attestations"]:
            evidence = root / f"attestation-{key}.json"
            evidence.write_text(json.dumps({"id": key, "status": "PASS"}), encoding="utf-8")
            digest = hashlib.sha256(evidence.read_bytes()).hexdigest()
            value["attestations"][key] = digest
            attestations.append(f"{key}={evidence}")
        value["rollback_rehearsal"]["evidence_sha256"] = value["attestations"][
            "rollback_rehearsal_sha256"]
        gate_certifications = []
        for gate in value["active_gates"] + [value["acceptance_smoke"]]:
            certification = root / f"gate-{gate['id']}.json"
            certification.write_text(json.dumps({
                "id": gate["id"], "version": gate["version"], "status": "CERTIFIED",
            }), encoding="utf-8")
            gate["certification_sha256"] = hashlib.sha256(
                certification.read_bytes()).hexdigest()
            gate_certifications.append(f"{gate['id']}={certification}")
        manifest = root / "manifest.json"
        manifest.write_text(json.dumps(value), encoding="utf-8")
        manifest_sha256 = hashlib.sha256(manifest.read_bytes()).hexdigest()
        control = root / "control"
        control.mkdir(mode=0o700)
        control.chmod(0o700)
        deployment_slot.CONTROL_ROOT = control
        approval = control / f"{value['release_id']}.approval.json"
        approval.write_text(json.dumps({
            "schema_version": "1.0",
            "approval_id": "approval-example-001",
            "approval_reference": value["authorization"]["approval_reference"],
            "release_id": value["release_id"],
            "manifest_sha256": manifest_sha256,
            "environment": value["environment"],
            "lane": value["lane"],
            "components": [
                {"id": component["id"], "candidate": component["candidate"]}
                for component in value["components"]
            ],
            "staging": True,
            "production": False,
            "single_attempt": True,
            "issued_by": "user:mohsin",
            "issued_at_epoch": 900,
        }, sort_keys=True), encoding="utf-8")
        approval.chmod(0o400)
        return manifest, runner, approval, attestations, gate_certifications

    def start_args(self, manifest, runner, approval, attestations, gate_certifications,
                   receipt, **overrides):
        values = {
            "manifest": str(manifest), "runner_file": str(runner),
            "approval_file": str(approval), "receipt": str(receipt),
            "attestation": attestations, "gate_cert": gate_certifications,
            "overlay": [], "now_epoch": 1000, "now_monotonic_ns": 2_000_000_000,
        }
        values.update(overrides)
        return type("Args", (), values)

    def write_live_identities(self, root, value, role="candidate", overrides=None):
        components = []
        for component in value["components"]:
            identity = {"id": component["id"], **component[role]}
            components.append(identity)
        if overrides:
            components[0].update(overrides)
        path = root / "live-identities.json"
        path.write_text(json.dumps({
            "schema_version": "1.0",
            "release_id": value["release_id"],
            "components": components,
        }), encoding="utf-8")
        return path

    def add_frontend_component(self, value):
        component = json.loads(json.dumps(value["components"][0]))
        component["id"] = "frontend"
        component["repository"] = "https://github.com/bankkaroproduct/example-frontend.git"
        component["candidate"] = {
            "commit": "8" * 40, "tree": "9" * 40, "artifact_sha256": "a" * 64,
        }
        component["expected_live"] = {
            "commit": "b" * 40, "tree": "c" * 40, "artifact_sha256": "d" * 64,
        }
        component["rollback"] = {
            "commit": "b" * 40, "tree": "c" * 40, "artifact_sha256": "d" * 64,
        }
        value["components"].append(component)
        value["authorization"]["approved_components"].append("frontend")

    def write_gate_summary(self, root, value, receipt, outcome="success"):
        receipt_data = json.loads(receipt.read_text(encoding="utf-8"))
        results = []
        gates = value["active_gates"] + [value["acceptance_smoke"]]
        for gate in gates:
            if outcome == "success":
                status = "SKIPPED" if gate["phase"] == "rollback" else "PASS"
            elif outcome == "rollback":
                status = "FAIL" if gate["id"] == value["acceptance_smoke"]["id"] else "PASS"
            elif outcome == "incident":
                status = ("FAIL" if gate["phase"] == "rollback"
                          or gate["id"] == value["acceptance_smoke"]["id"] else "PASS")
            elif outcome == "cutover_halt":
                if gate["id"] == "exact-install":
                    status = "ERROR"
                elif gate["phase"] in {"admission", "backup"}:
                    status = "PASS"
                else:
                    status = "SKIPPED"
            elif outcome == "admission_clock_halt":
                status = "ERROR" if gate["id"] == "global-lock" else "SKIPPED"
            else:
                if gate["id"] == "private-backup":
                    status = "FAIL"
                elif gate["phase"] == "admission":
                    status = "PASS"
                else:
                    status = "SKIPPED"
            reason = {
                "PASS": "GATE_PASSED",
                "FAIL": "SMOKE_FAILED",
                "ERROR": "CUTOVER_DEADLINE_REACHED",
                "SKIPPED": "NOT_RUN",
            }[status]
            if outcome == "admission_clock_halt" and status == "ERROR":
                reason = "HOST_OR_BOOT_CHANGED"
            results.append({
                "id": gate["id"], "version": gate["version"], "status": status,
                "reason_code": reason,
                "started_epoch": receipt_data["started_epoch"],
                "finished_epoch": receipt_data["started_epoch"],
                "duration_ms": 0 if status == "SKIPPED" else 10,
                "attempts": 0 if status == "SKIPPED" else 1,
                "evidence_sha256": ("0" if status == "SKIPPED" else "e") * 64,
                "evidence_reference": ("none" if status == "SKIPPED"
                                       else f"evidence/{gate['id']}.json"),
            })
        path = root / "gate-summary.json"
        path.write_text(json.dumps({
            "schema_version": "1.0", "release_id": value["release_id"],
            "manifest_sha256": receipt_data["manifest_sha256"], "results": results,
        }), encoding="utf-8")
        return path

    def mark_mutation(self, receipt, *, now_epoch=1048, now_monotonic_ns=50_000_000_000):
        args = type("Args", (), {
            "receipt": str(receipt), "component_id": "service",
            "action_code": "INSTALL_CANDIDATE", "now_epoch": now_epoch,
            "now_monotonic_ns": now_monotonic_ns,
        })
        deployment_slot.command_mark_mutation(args)

    def begin_rollback(self, receipt, *, now_epoch=1498, now_monotonic_ns=500_000_000_000,
                       begin_epoch=None, begin_monotonic_ns=None):
        mutation = receipt.parent / receipt.name.replace(".receipt.json", ".mutation.json")
        if not mutation.exists():
            self.mark_mutation(receipt)
        failure_args = type("Args", (), {
            "receipt": str(receipt), "failed_gate_id": "public-route-smoke",
            "reason_code": "SMOKE_FAILED", "now_epoch": now_epoch,
            "now_monotonic_ns": now_monotonic_ns,
        })
        deployment_slot.command_record_failure(failure_args)
        begin_args = type("Args", (), {
            "receipt": str(receipt),
            "now_epoch": now_epoch if begin_epoch is None else begin_epoch,
            "now_monotonic_ns": (now_monotonic_ns if begin_monotonic_ns is None
                                 else begin_monotonic_ns),
        })
        deployment_slot.command_begin_rollback(begin_args)

    def test_example_is_valid(self):
        deployment_slot.validate_manifest(self.manifest())

    def test_placeholder_is_rejected(self):
        value = self.manifest()
        value["runner"]["id"] = "__RUNNER_ID__"
        self.assert_invalid(value, "UNRESOLVED_PLACEHOLDER")

    def test_active_window_cannot_expand(self):
        value = self.manifest()
        value["timing"]["active_window_seconds"] = 901
        self.assert_invalid(value, "TIMING_FIELDS_OR_CONSTANTS_INVALID")

    def test_rollback_must_fit_three_minutes(self):
        value = self.manifest()
        value["rollback_rehearsal"]["proven_max_seconds"] = 181
        self.assert_invalid(value, "ROLLBACK_PROOF_OVER_BUDGET")

    def test_retry_requires_named_transient_reason(self):
        value = self.manifest()
        value["active_gates"][0]["max_attempts"] = 2
        self.assert_invalid(value, "RETRY_WITHOUT_TRANSIENT_REASON")

    def test_boolean_is_not_a_valid_attempt_count(self):
        value = self.manifest()
        value["active_gates"][0]["max_attempts"] = True
        self.assert_invalid(value, "GATE_ATTEMPT_CAP_INVALID")

    def test_repository_userinfo_is_rejected(self):
        value = self.manifest()
        value["components"][0]["repository"] = "https://token@example.invalid/repository.git"
        self.assert_invalid(value, "COMPONENT_REPOSITORY_MAY_CONTAIN_SECRET")

    def test_gate_ids_are_unique(self):
        value = self.manifest()
        value["acceptance_smoke"]["id"] = value["active_gates"][0]["id"]
        self.assert_invalid(value, "GATE_ID_INVALID_OR_DUPLICATE")

    def test_mandatory_gate_cannot_be_omitted(self):
        value = self.manifest()
        value["active_gates"] = [
            gate for gate in value["active_gates"] if gate["id"] != "private-backup"
        ]
        self.assert_invalid(value, "MANDATORY_ACTIVE_GATE_SET_INVALID")

    def test_phase_budget_cannot_expand(self):
        value = self.manifest()
        for gate in value["active_gates"]:
            if gate["id"] == "exact-install":
                gate["timeout_seconds"] = 111
                break
        self.assert_invalid(value, "CUTOVER_GATE_BUDGET_EXCEEDED")

    def test_phase_controls_failure_action(self):
        value = self.manifest()
        value["active_gates"][0]["failure_action"] = "rollback"
        self.assert_invalid(value, "GATE_PHASE_ACTION_MISMATCH")

    def test_mandatory_gate_phase_cannot_move(self):
        value = self.manifest()
        value["active_gates"][0]["phase"] = "backup"
        value["active_gates"][0]["failure_action"] = "halt_before_mutation"
        self.assert_invalid(value, "MANDATORY_GATE_PHASE_MISMATCH")

    def test_state_change_requires_gate(self):
        value = self.manifest()
        value["active_gates"] = [
            gate for gate in value["active_gates"] if gate["id"] != "state-transition"
        ]
        self.assert_invalid(value, "MANDATORY_ACTIVE_GATE_SET_INVALID")

    def test_minute_twelve_forces_rollback(self):
        self.assertEqual(
            deployment_slot.slot_decision(720_000_000_000, "verification"),
            ("ROLLBACK_NOW", "VERIFICATION_DEADLINE_REACHED"),
        )

    def test_rollback_can_continue_after_minute_twelve(self):
        self.assertEqual(
            deployment_slot.slot_decision(720_000_000_000, "rollback"),
            ("CONTINUE", "WITHIN_ROLLBACK_BUDGET"),
        )

    def test_minute_fifteen_is_incident_recovery_only(self):
        self.assertEqual(
            deployment_slot.slot_decision(900_000_000_000, "rollback"),
            ("INCIDENT_RECOVERY_ONLY", "ACTIVE_WINDOW_EXHAUSTED"),
        )

    def test_receipt_is_never_overwritten(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            receipt = root / f"{value['release_id']}.receipt.json"
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            args = self.start_args(
                manifest, runner, approval, attestations, certifications, receipt)
            deployment_slot.command_start(args)
            with self.assertRaises(FileExistsError):
                deployment_slot.command_start(args)

    def test_approval_is_single_use_across_attempt_directories(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            first = root / f"{value['release_id']}.receipt.json"
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, first))
            second_root = root / "second-attempt"
            second_root.mkdir(mode=0o700)
            second = second_root / f"{value['release_id']}.receipt.json"
            with self.assertRaises(FileExistsError):
                deployment_slot.command_start(self.start_args(
                    manifest, runner, approval, attestations, certifications, second,
                    now_epoch=1001, now_monotonic_ns=3_000_000_000))

    def test_approval_scope_cannot_be_reissued_under_a_new_id(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            first = root / f"{value['release_id']}.receipt.json"
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, first))
            approval.chmod(0o600)
            approval_value = json.loads(approval.read_text(encoding="utf-8"))
            approval_value["approval_id"] = "approval-example-002"
            approval.write_text(json.dumps(approval_value, sort_keys=True), encoding="utf-8")
            approval.chmod(0o400)
            second_root = root / "reissued-attempt"
            second_root.mkdir(mode=0o700)
            second = second_root / f"{value['release_id']}.receipt.json"
            with self.assertRaises(FileExistsError):
                deployment_slot.command_start(self.start_args(
                    manifest, runner, approval, attestations, certifications, second,
                    now_epoch=1001, now_monotonic_ns=3_000_000_000))

    def test_receipt_clock_uses_monotonic_time(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            receipt = root / f"{value['release_id']}.receipt.json"
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            start = self.start_args(
                manifest, runner, approval, attestations, certifications, receipt)
            deployment_slot.command_start(start)
            self.mark_mutation(receipt)
            check = type("Args", (), {
                "receipt": str(receipt), "phase": "verification",
                "now_epoch": 1720,
                "now_monotonic_ns": 722_000_000_000,
            })
            self.assertEqual(deployment_slot.command_check(check), 20)

    def test_wall_clock_cutoff_survives_host_sleep(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            receipt = root / f"{value['release_id']}.receipt.json"
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            start = self.start_args(
                manifest, runner, approval, attestations, certifications, receipt)
            deployment_slot.command_start(start)
            check = type("Args", (), {
                "receipt": str(receipt), "phase": "verification",
                "now_epoch": 1720, "now_monotonic_ns": 100_000_000_000,
            })
            self.assertEqual(deployment_slot.command_check(check), 15)

    def test_receipt_symlink_is_rejected(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            real = root / "real.json"
            link = root / "link.json"
            real.write_text("{}", encoding="utf-8")
            real.chmod(0o600)
            link.symlink_to(real)
            with self.assertRaisesRegex(deployment_slot.ManifestError, "RECEIPT_NOT_REGULAR"):
                deployment_slot._safe_receipt(link)

    def test_late_success_is_rejected(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            receipt = root / f"{value['release_id']}.receipt.json"
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            live = self.write_live_identities(root, value)
            start = self.start_args(
                manifest, runner, approval, attestations, certifications, receipt)
            deployment_slot.command_start(start)
            self.mark_mutation(receipt)
            gate_summary = self.write_gate_summary(root, value, receipt)
            finish = type("Args", (), {
                "receipt": str(receipt),
                "outcome": "deployed_verified",
                "live_identities_file": str(live),
                "gate_summary_file": str(gate_summary), "outage_seconds": 0,
                "state_changed": True, "rollback_ran": False,
                "now_epoch": 1721, "now_monotonic_ns": 723_000_000_000,
            })
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError,
                    "SUCCESS_AT_OR_AFTER_ROLLBACK_DEADLINE_FORBIDDEN"):
                deployment_slot.command_finish(finish)

    def test_admission_deadline_halts_without_forward_work(self):
        self.assertEqual(
            deployment_slot.slot_decision(120_000_000_000, "admission"),
            ("HALT_NOW", "ADMISSION_DEADLINE_REACHED"),
        )

    def test_admission_deadline_after_mutation_forces_rollback(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            receipt = root / f"{value['release_id']}.receipt.json"
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            self.mark_mutation(receipt)
            check = type("Args", (), {
                "receipt": str(receipt), "phase": "admission",
                "now_epoch": 1120, "now_monotonic_ns": 122_000_000_000,
            })
            self.assertEqual(deployment_slot.command_check(check), 20)
            failure_path = root / f"{value['release_id']}.failure.json"
            failure = json.loads(failure_path.read_text(encoding="utf-8"))
            self.assertEqual(failure["failed_gate_id"], "slot-deadline")
            self.assertEqual(failure["reason_code"], "ADMISSION_DEADLINE_REACHED")

    def test_extra_active_gate_is_rejected(self):
        value = self.manifest()
        extra = dict(value["active_gates"][-2])
        extra["id"] = "rerun-full-suite"
        value["active_gates"].append(extra)
        self.assert_invalid(value, "ACTIVE_GATE_NOT_ALLOWLISTED")

    def test_runner_digest_must_match_manifest(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            value["runner"]["sha256"] = "f" * 64
            manifest.write_text(json.dumps(value), encoding="utf-8")
            args = self.start_args(
                manifest, runner, approval, attestations, certifications,
                root / f"{value['release_id']}.receipt.json")
            with self.assertRaisesRegex(deployment_slot.ManifestError, "RUNNER_HASH_MISMATCH"):
                deployment_slot.command_start(args)

    def test_attestation_file_must_match_manifest_digest(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            evidence_path = pathlib.Path(attestations[0].split("=", 1)[1])
            evidence_path.write_text("changed", encoding="utf-8")
            args = self.start_args(
                manifest, runner, approval, attestations, certifications,
                root / f"{value['release_id']}.receipt.json")
            with self.assertRaisesRegex(deployment_slot.ManifestError, "ATTESTATION_HASH_MISMATCH"):
                deployment_slot.command_start(args)

    def test_approval_is_bound_to_exact_candidate(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            approval.chmod(0o600)
            approval_value = json.loads(approval.read_text(encoding="utf-8"))
            approval_value["components"][0]["candidate"]["commit"] = "f" * 40
            approval.write_text(json.dumps(approval_value), encoding="utf-8")
            approval.chmod(0o400)
            args = self.start_args(
                manifest, runner, approval, attestations, certifications,
                root / f"{value['release_id']}.receipt.json")
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError,
                    "APPROVAL_COMPONENT_SCOPE_OR_IDENTITY_MISMATCH"):
                deployment_slot.command_start(args)

    def test_approval_control_directory_must_be_private(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            approval.parent.chmod(0o755)
            args = self.start_args(
                manifest, runner, approval, attestations, certifications,
                root / f"{value['release_id']}.receipt.json")
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError,
                    "TRUSTED_CONTROL_ROOT_INVALID"):
                deployment_slot.command_start(args)

    def test_deployed_result_is_bound_to_candidate_identity(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value, overrides={
                "commit": "a" * 40, "tree": "b" * 40,
            })
            start = self.start_args(
                manifest, runner, approval, attestations, certifications, receipt)
            deployment_slot.command_start(start)
            self.mark_mutation(receipt)
            gate_summary = self.write_gate_summary(root, value, receipt)
            finish = type("Args", (), {
                "receipt": str(receipt),
                "outcome": "deployed_verified", "live_identities_file": str(live),
                "gate_summary_file": str(gate_summary), "outage_seconds": 0,
                "state_changed": True,
                "rollback_ran": False, "now_epoch": 1100,
                "now_monotonic_ns": 102_000_000_000,
            })
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError, "DEPLOYED_LIVE_IDENTITY_MISMATCH"):
                deployment_slot.command_finish(finish)

    def test_halt_before_mutation_is_bound_to_expected_live_identity(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value, role="expected_live")
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            gate_summary = self.write_gate_summary(root, value, receipt, outcome="halt")
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "halted_before_mutation",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 0, "state_changed": False, "rollback_ran": False,
                "now_epoch": 1100, "now_monotonic_ns": 102_000_000_000,
            })
            deployment_slot.command_finish(finish)

    def test_cutover_deadline_without_mutation_can_finish_halted(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            receipt = root / f"{value['release_id']}.receipt.json"
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            live = self.write_live_identities(root, value, role="expected_live")
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            check = type("Args", (), {
                "receipt": str(receipt), "phase": "cutover",
                "now_epoch": 1540, "now_monotonic_ns": 542_000_000_000,
            })
            self.assertEqual(deployment_slot.command_check(check), 15)
            gate_summary = self.write_gate_summary(
                root, value, receipt, outcome="cutover_halt")
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "halted_before_mutation",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 0, "state_changed": False, "rollback_ran": False,
                "now_epoch": 1540, "now_monotonic_ns": 542_000_000_000,
            })
            deployment_slot.command_finish(finish)

    def test_paired_deployment_writes_one_canonical_result(self):
        value = self.manifest()
        self.add_frontend_component(value)
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value)
            start = self.start_args(
                manifest, runner, approval, attestations, certifications, receipt)
            deployment_slot.command_start(start)
            self.mark_mutation(receipt)
            gate_summary = self.write_gate_summary(root, value, receipt)
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "deployed_verified",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 3, "state_changed": True,
                "rollback_ran": False, "now_epoch": 1100,
                "now_monotonic_ns": 102_000_000_000,
            })
            deployment_slot.command_finish(finish)
            result_path = root / f"{value['release_id']}.result.json"
            result = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual([item["id"] for item in result["live_components"]],
                             ["service", "frontend"])
            self.assertEqual(result_path.stat().st_mode & 0o777, 0o400)
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError, "ATTEMPT_ALREADY_TERMINAL"):
                deployment_slot.command_finish(finish)
            check = type("Args", (), {
                "receipt": str(receipt), "phase": "verification",
                "now_epoch": 1101, "now_monotonic_ns": 103_000_000_000,
            })
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError, "ATTEMPT_ALREADY_TERMINAL"):
                deployment_slot.command_check(check)
            mark = type("Args", (), {
                "receipt": str(receipt), "component_id": "service",
                "action_code": "INSTALL_CANDIDATE", "now_epoch": 1101,
                "now_monotonic_ns": 103_000_000_000,
            })
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError, "ATTEMPT_ALREADY_TERMINAL"):
                deployment_slot.command_mark_mutation(mark)
            begin = type("Args", (), {
                "receipt": str(receipt), "now_epoch": 1101,
                "now_monotonic_ns": 103_000_000_000,
            })
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError, "ATTEMPT_ALREADY_TERMINAL"):
                deployment_slot.command_begin_rollback(begin)

    def test_paired_rollback_is_bound_to_rollback_artifacts(self):
        value = self.manifest()
        self.add_frontend_component(value)
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value, role="rollback")
            start = self.start_args(
                manifest, runner, approval, attestations, certifications, receipt)
            deployment_slot.command_start(start)
            self.begin_rollback(receipt)
            gate_summary = self.write_gate_summary(root, value, receipt, outcome="rollback")
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "rolled_back",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 15, "state_changed": True,
                "rollback_ran": True, "now_epoch": 1600,
                "now_monotonic_ns": 602_000_000_000,
            })
            deployment_slot.command_finish(finish)

    def test_recorded_failure_forbids_success_outcome(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value)
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            self.mark_mutation(receipt)
            failure = type("Args", (), {
                "receipt": str(receipt), "failed_gate_id": "public-route-smoke",
                "reason_code": "SMOKE_FAILED", "now_epoch": 1098,
                "now_monotonic_ns": 100_000_000_000,
            })
            deployment_slot.command_record_failure(failure)
            gate_summary = self.write_gate_summary(root, value, receipt)
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "deployed_verified",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 0, "state_changed": True, "rollback_ran": False,
                "now_epoch": 1100, "now_monotonic_ns": 102_000_000_000,
            })
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError,
                    "NON_ROLLBACK_OUTCOME_AFTER_RECORDED_FAILURE_FORBIDDEN"):
                deployment_slot.command_finish(finish)

    def test_failed_first_write_can_finish_rolled_back_without_state_change(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value, role="rollback")
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            self.begin_rollback(receipt)
            gate_summary = self.write_gate_summary(root, value, receipt, outcome="rollback")
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "rolled_back",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 0, "state_changed": False, "rollback_ran": True,
                "now_epoch": 1600, "now_monotonic_ns": 602_000_000_000,
            })
            deployment_slot.command_finish(finish)
            result = json.loads(
                (root / f"{value['release_id']}.result.json").read_text(encoding="utf-8"))
            self.assertFalse(result["state_changed"])
            self.assertTrue(result["rollback_ran"])

    def test_recorded_failure_must_match_gate_result(self):
        value = self.manifest()
        self.add_frontend_component(value)
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value, role="rollback")
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            self.begin_rollback(receipt)
            gate_summary = self.write_gate_summary(root, value, receipt, outcome="rollback")
            gate_document = json.loads(gate_summary.read_text(encoding="utf-8"))
            for result in gate_document["results"]:
                if result["id"] == value["acceptance_smoke"]["id"]:
                    result["reason_code"] = "DIFFERENT_FAILURE"
            gate_summary.write_text(json.dumps(gate_document), encoding="utf-8")
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "rolled_back",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 15, "state_changed": True, "rollback_ran": True,
                "now_epoch": 1600, "now_monotonic_ns": 602_000_000_000,
            })
            with self.assertRaisesRegex(
                    deployment_slot.ManifestError, "FAILURE_GATE_RESULT_MISMATCH"):
                deployment_slot.command_finish(finish)

    def test_rollback_deadline_starts_when_failure_is_declared(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            start = self.start_args(
                manifest, runner, approval, attestations, certifications, receipt)
            deployment_slot.command_start(start)
            self.begin_rollback(
                receipt, now_epoch=1098, now_monotonic_ns=100_000_000_000,
                begin_epoch=1198, begin_monotonic_ns=200_000_000_000)
            check = type("Args", (), {
                "receipt": str(receipt), "phase": "rollback",
                "now_epoch": 1278,
                "now_monotonic_ns": 280_000_000_000,
            })
            self.assertEqual(deployment_slot.command_check(check), 30)

    def test_host_change_after_mutation_can_enter_incident_recovery(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value)
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            self.mark_mutation(receipt)
            original_boot_id = deployment_slot._host_boot_id
            try:
                deployment_slot._host_boot_id = lambda: "f" * 64
                check = type("Args", (), {
                    "receipt": str(receipt), "phase": "verification",
                    "now_epoch": 1100, "now_monotonic_ns": 102_000_000_000,
                })
                self.assertEqual(deployment_slot.command_check(check), 30)
                begin = type("Args", (), {
                    "receipt": str(receipt), "now_epoch": 1100,
                    "now_monotonic_ns": 102_000_000_000,
                })
                deployment_slot.command_begin_rollback(begin)
                gate_summary = self.write_gate_summary(
                    root, value, receipt, outcome="incident")
                gate_document = json.loads(gate_summary.read_text(encoding="utf-8"))
                for result in gate_document["results"]:
                    if result["id"] == value["acceptance_smoke"]["id"]:
                        result["status"] = "ERROR"
                        result["reason_code"] = "HOST_OR_BOOT_CHANGED"
                gate_summary.write_text(json.dumps(gate_document), encoding="utf-8")
                finish = type("Args", (), {
                    "receipt": str(receipt), "outcome": "incident_recovery_continues",
                    "live_identities_file": str(live),
                    "gate_summary_file": str(gate_summary), "outage_seconds": 10,
                    "state_changed": True, "rollback_ran": True,
                    "now_epoch": 1100, "now_monotonic_ns": 102_000_000_000,
                })
                deployment_slot.command_finish(finish)
            finally:
                deployment_slot._host_boot_id = original_boot_id

    def test_host_change_before_mutation_can_finish_rejected(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value, role="expected_live")
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            original_boot_id = deployment_slot._host_boot_id
            try:
                deployment_slot._host_boot_id = lambda: "f" * 64
                check = type("Args", (), {
                    "receipt": str(receipt), "phase": "admission",
                    "now_epoch": 1100, "now_monotonic_ns": 102_000_000_000,
                })
                self.assertEqual(deployment_slot.command_check(check), 15)
                gate_summary = self.write_gate_summary(
                    root, value, receipt, outcome="admission_clock_halt")
                finish = type("Args", (), {
                    "receipt": str(receipt), "outcome": "rejected_at_admission",
                    "live_identities_file": str(live),
                    "gate_summary_file": str(gate_summary), "outage_seconds": 0,
                    "state_changed": False, "rollback_ran": False,
                    "now_epoch": 1100, "now_monotonic_ns": 102_000_000_000,
                })
                deployment_slot.command_finish(finish)
                result = json.loads(
                    (root / f"{value['release_id']}.result.json").read_text(
                        encoding="utf-8"))
                self.assertEqual(result["clock_status"], "HOST_OR_BOOT_CHANGED")
            finally:
                deployment_slot._host_boot_id = original_boot_id

    def test_backward_wall_clock_before_mutation_can_finish_rejected(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value, role="expected_live")
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            check = type("Args", (), {
                "receipt": str(receipt), "phase": "admission", "now_epoch": 990,
                "now_monotonic_ns": 102_000_000_000,
            })
            self.assertEqual(deployment_slot.command_check(check), 15)
            gate_summary = self.write_gate_summary(
                root, value, receipt, outcome="admission_clock_halt")
            gate_document = json.loads(gate_summary.read_text(encoding="utf-8"))
            for result in gate_document["results"]:
                if result["id"] == "global-lock":
                    result["reason_code"] = "WALL_CLOCK_MOVED_BACKWARDS"
            gate_summary.write_text(json.dumps(gate_document), encoding="utf-8")
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "rejected_at_admission",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 0, "state_changed": False, "rollback_ran": False,
                "now_epoch": 990, "now_monotonic_ns": 102_000_000_000,
            })
            deployment_slot.command_finish(finish)
            result = json.loads(
                (root / f"{value['release_id']}.result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["clock_status"], "WALL_CLOCK_MOVED_BACKWARDS")

    def test_backward_wall_clock_after_mutation_can_finish_incident(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value, role="rollback")
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            self.mark_mutation(receipt)
            check = type("Args", (), {
                "receipt": str(receipt), "phase": "verification", "now_epoch": 990,
                "now_monotonic_ns": 102_000_000_000,
            })
            self.assertEqual(deployment_slot.command_check(check), 30)
            begin = type("Args", (), {
                "receipt": str(receipt), "now_epoch": 990,
                "now_monotonic_ns": 102_000_000_000,
            })
            deployment_slot.command_begin_rollback(begin)
            gate_summary = self.write_gate_summary(root, value, receipt, outcome="incident")
            gate_document = json.loads(gate_summary.read_text(encoding="utf-8"))
            for result in gate_document["results"]:
                if result["id"] == value["acceptance_smoke"]["id"]:
                    result["status"] = "ERROR"
                    result["reason_code"] = "WALL_CLOCK_MOVED_BACKWARDS"
            gate_summary.write_text(json.dumps(gate_document), encoding="utf-8")
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "incident_recovery_continues",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 0, "state_changed": True, "rollback_ran": True,
                "now_epoch": 990, "now_monotonic_ns": 102_000_000_000,
            })
            deployment_slot.command_finish(finish)
            result = json.loads(
                (root / f"{value['release_id']}.result.json").read_text(encoding="utf-8"))
            self.assertEqual(result["clock_status"], "WALL_CLOCK_MOVED_BACKWARDS")

    def test_rollback_gate_failure_enters_incident_immediately(self):
        value = self.manifest()
        with tempfile.TemporaryDirectory(dir=ROOT) as raw:
            root = pathlib.Path(raw)
            manifest, runner, approval, attestations, certifications = self.write_packet(root, value)
            receipt = root / f"{value['release_id']}.receipt.json"
            live = self.write_live_identities(root, value, role="rollback")
            deployment_slot.command_start(self.start_args(
                manifest, runner, approval, attestations, certifications, receipt))
            self.begin_rollback(
                receipt, now_epoch=1098, now_monotonic_ns=100_000_000_000)
            rollback_failure = type("Args", (), {
                "receipt": str(receipt), "failed_gate_id": "rollback-verification",
                "reason_code": "ROLLBACK_HEALTH_FAILED", "now_epoch": 1150,
                "now_monotonic_ns": 152_000_000_000,
            })
            self.assertEqual(
                deployment_slot.command_record_rollback_failure(rollback_failure), 30)
            check = type("Args", (), {
                "receipt": str(receipt), "phase": "rollback", "now_epoch": 1150,
                "now_monotonic_ns": 152_000_000_000,
            })
            self.assertEqual(deployment_slot.command_check(check), 30)
            gate_summary = self.write_gate_summary(root, value, receipt, outcome="incident")
            gate_document = json.loads(gate_summary.read_text(encoding="utf-8"))
            for result in gate_document["results"]:
                if result["id"] == "rollback-verification":
                    result["reason_code"] = "ROLLBACK_HEALTH_FAILED"
            gate_summary.write_text(json.dumps(gate_document), encoding="utf-8")
            finish = type("Args", (), {
                "receipt": str(receipt), "outcome": "incident_recovery_continues",
                "live_identities_file": str(live), "gate_summary_file": str(gate_summary),
                "outage_seconds": 10, "state_changed": True, "rollback_ran": True,
                "now_epoch": 1150, "now_monotonic_ns": 152_000_000_000,
            })
            deployment_slot.command_finish(finish)
            result = json.loads(
                (root / f"{value['release_id']}.result.json").read_text(encoding="utf-8"))
            self.assertEqual(
                result["rollback_failure_recorded"]["reason_code"],
                "ROLLBACK_HEALTH_FAILED")


if __name__ == "__main__":
    unittest.main()

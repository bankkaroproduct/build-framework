# Protected-staging admission and 15-minute slot controller

This directory contains the secret-free control layer for ordinary BankKaro protected-staging
releases. It validates an immutable packet before live mutation, binds authority and evidence to
actual files, records the first mutation and rollback trigger, applies the 12/15-minute clock, and
writes one immutable terminal result.

The controller does **not** connect to a server, acquire the remote staging lock, install an artifact
or stop a process. The exact reviewed project runner performs those actions. Its independent
supervisor must apply child-process timeouts, call this controller at every boundary, and immediately
obey `HALT_NOW`, `ROLLBACK_NOW` and `INCIDENT_RECOVERY_ONLY`.

## What development supplies before the slot

- a manifest that validates against `release-manifest.schema.json`;
- exact candidate, current-live and rollback identities for every component in a paired release;
- the exact reviewed runner file;
- actual Linux CI, independent-review and rollback-rehearsal evidence files (plus provider evidence
  only when declared), each matching the manifest digest;
- actual certification files for every required gate and the one acceptance smoke;
- any declared overlay file.

The gatekeeper—not development—creates the exact-manifest approval record from the user's existing
authorization. For live BankKaro work, only the canonical controller at
`/Users/mohsin/Downloads/Deployment/deployment_process/deployment_slot.py` is authorized; every
controller copy resolves the same account-level control root at `~/.bankkaro-deployment-control`.
Fill the approval with the
exact manifest hash and candidate identities, keep that directory `0700`, and make the approval file
`0400`. The controller rejects approval records anywhere else and consumes the exact approval-reference
and manifest scope once, even if someone reissues it under a different approval ID. A
manifest reference or a bare 64-character digest is never sufficient authority or evidence. The
Build Framework/project copy exists for development validation and certification; it is not a live
deployment authority.

## Required operator sequence

For live work, run from `/Users/mohsin/Downloads/Deployment` with `<CONTROL_DIR>` set to
`deployment_process` and `<APPROVAL>` set to
`~/.bankkaro-deployment-control/RELEASE-ID.approval.json`. Development may use `tools` only for offline packet
validation. Repeat `--attestation`, `--gate-cert` and `--overlay` for the exact sets declared in the
manifest:

```text
python3 <CONTROL_DIR>/deployment_slot.py validate \
  RELEASE-MANIFEST.json VERSIONED-RUNNER <APPROVAL> \
  --attestation linux_ci_sha256=LINUX-CI-EVIDENCE \
  --attestation independent_review_sha256=REVIEW-EVIDENCE \
  --attestation rollback_rehearsal_sha256=ROLLBACK-EVIDENCE \
  --attestation runner_conformance_sha256=RUNNER-CONFORMANCE-EVIDENCE \
  --gate-cert global-lock=GLOBAL-LOCK-CERT \
  ...

python3 <CONTROL_DIR>/deployment_slot.py start \
  RELEASE-MANIFEST.json VERSIONED-RUNNER <APPROVAL> \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json \
  --attestation ... --gate-cert ...

python3 <CONTROL_DIR>/deployment_slot.py check \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json admission
python3 <CONTROL_DIR>/deployment_slot.py check \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json backup
python3 <CONTROL_DIR>/deployment_slot.py check \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json cutover
```

Immediately before the first live write, the independent supervisor records it:

```text
python3 <CONTROL_DIR>/deployment_slot.py mark-mutation \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json COMPONENT-ID INSTALL_CANDIDATE
```

After cutover it checks `verification`. At the first post-mutation failure it immediately writes the
first-failure record. `check` writes that record itself for clock cutoffs. The supervisor then invokes
the exact rollback; a delayed rollback invocation cannot move the recorded deadline:

```text
python3 <CONTROL_DIR>/deployment_slot.py record-failure \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json FAILED-GATE-ID REASON_CODE
python3 <CONTROL_DIR>/deployment_slot.py begin-rollback \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json
python3 <CONTROL_DIR>/deployment_slot.py check \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json rollback
```

The immutable first-failure record starts a separate deadline equal to the manifest target (maximum
180 seconds), never later than minute 15; delaying the rollback-start marker cannot extend it. Wall and
monotonic clocks are both checked; host/boot changes and material backward clock movement fail closed.
If `rollback-verification` returns `FAIL` or `ERROR` before that deadline, record it immediately; the
controller returns `INCIDENT_RECOVERY_ONLY` without waiting for the clock to expire:

```text
python3 <CONTROL_DIR>/deployment_slot.py record-rollback-failure \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json rollback-verification REASON_CODE
```

At terminal state, provide two secret-free JSON evidence files: `LIVE-IDENTITIES.json` contains the
actual commit/tree/artifact digest for every component, and `GATE-SUMMARY.json` contains every gate's
version, PASS/FAIL/ERROR/SKIPPED status, reason code, start/end epochs, bounded duration, attempt count,
evidence digest and secret-free evidence reference. The controller compares duration/attempts to the
admitted gate and derives `RELEASE-ID.result.json`; callers cannot choose or overwrite it. Once that
result exists, checks and transition commands are rejected.

```text
python3 <CONTROL_DIR>/deployment_slot.py finish \
  PRIVATE-ATTEMPT/RELEASE-ID.receipt.json deployed_verified \
  LIVE-IDENTITIES.json GATE-SUMMARY.json OUTAGE-SECONDS \
  --state-changed --no-rollback-ran
```

## Stable decisions

| Exit | Decision | Required action |
|---:|---|---|
| `0` | `CONTINUE` | Continue only the declared phase |
| `15` | `HALT_NOW` | Stop before mutation and return one reason-coded handback |
| `20` | `ROLLBACK_NOW` | Stop forward work, record the trigger and invoke exact rollback |
| `30` | `INCIDENT_RECOVERY_ONLY` | Report incident and continue only recovery/safe-stop work; this is immediate on a conclusive rollback-gate failure |
| `10` | Invalid/unsafe input | Halt before mutation, or trigger rollback if mutation exists |

## Change certification

Run before accepting controller/schema changes:

```text
python3 -m py_compile <CONTROL_DIR>/deployment_slot.py <CONTROL_DIR>/test_deployment_slot.py
python3 -m unittest -v <CONTROL_DIR>/test_deployment_slot.py
```

Also validate `release-manifest.example.json` and `approval.example.json` against their JSON schemas.
Any controller, schema, hard-gate or clock change needs independent review and a new runner digest.
Historical runners listed in `../LEGACY-RUNNERS-QUARANTINED.md` are not compatible release runners.

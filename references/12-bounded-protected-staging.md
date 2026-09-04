# 12 — Bounded protected-staging deployment

Shared protected staging is real infrastructure. It needs stronger control than an ephemeral preview, but it must not become a two-hour test laboratory. The answer is to move evidence creation before the lock and make the live cutover short, deterministic and reversible.

## Ownership

Development owns:

- code, fixes, fixtures and migrations;
- clean Linux CI, full suites, browser matrices and provider-contract evidence;
- immutable candidate and rollback artifacts;
- the machine-readable release manifest and every referenced attestation;
- deterministic smoke definitions and fixes to false-negative gates;
- a rollback rehearsal proven to finish in 180 seconds or less.

The Deployment Gatekeeper owns:

- admission or rejection of the complete packet within two minutes;
- one exclusive staging lock and fresh live-baseline reconciliation;
- attempt-unique verified recovery handle, plus a fresh state snapshot where mutable state requires it;
- exact-artifact cutover without hotfixing;
- live identity, process/listener, health, auth, bounded logs and one acceptance smoke;
- automatic rollback and a truthful final live-state report.

An independent Reviewer certifies changes to reusable runners, the manifest schema and hard-gate definitions. It does not repeat a broad review of an already attested SHA during the active deployment slot.

## The ordinary 15-minute state machine

The clock starts when the deployment runner attempts the real global staging lock. Both wall and
monotonic time apply; whichever is further advanced controls the cutoff, and host/boot changes fail closed.

| Elapsed | Required state |
|---:|---|
| 0:00–2:00 | Manifest, authority, exact artifacts, expected baseline, runner, lock and rollback admission |
| 2:00–5:00 | Attempt-unique recovery handle verified, required fresh state snapshot complete, and atomic-cutover preparation complete |
| 5:00–9:00 | Exact cutover plus identity, topology, listener, health and auth checks green |
| 9:00–12:00 | Bounded logs, out-of-scope check and one declared API or browser acceptance smoke green |
| 12:00 | Terminal success, or stop all forward work and start exact rollback |
| 12:00–15:00 | Rollback identity, health, smoke and state integrity restored |
| 15:00 | If recovery is incomplete, declare an incident and continue recovery/safe-stop work only |

The clock is a forward-work cutoff, never permission to abandon recovery. Destructive, irreversible, database-wide or provably over-budget changes require a separately approved maintenance plan; they cannot be disguised as an ordinary deployment.

## Admission packet

The exact release manifest must prove:

1. candidate commit/tree and immutable artifact digest;
2. expected live baseline and authorized protected-staging environment;
3. rollback commit/tree/artifact plus a successful rehearsal of at most 180 seconds;
4. actual immutable Linux CI and independent exact-SHA review evidence files whose bytes match the manifest digests;
5. the versioned runner digest and independent supervisor conformance evidence;
6. lane and state-transition classification;
7. one deterministic smoke with binary predicate and timeout;
8. each active gate's hazard, evidence, predicate, timeout, attempt cap, secret policy, certification digest and failure action;
9. production is explicitly unauthorized;
10. no blocking finding or unresolved placeholder remains;
11. actual certification files for every exact gate ID/version, not bare digest strings.

An incomplete packet is returned immediately to development with one reason code. Deployment does not reconstruct it.

The manifest's approval reference is not authority by itself. The gatekeeper resolves the human's
existing exact approval into a separate private read-only record in the one account-level control
root shared by every controller copy, bound to the exact manifest and
candidate identities, then consumes that approval-reference/manifest scope once even if its approval
ID is changed. Do not ask the human to repeat the same exact approval.
Once the lock attempt begins, proceed without a conversational pause to one terminal outcome. Halt,
rollback and incident recovery are already prescribed actions.

An unready release must not monopolize a deployment queue. Validate packets ahead of the lock;
return failed packets to development with one reason code and evidence reference; release staging;
then take the next admitted release. Do not keep the deployment task open while development fixes a
gate. A corrected candidate is a new immutable packet and attempt. Only an incident or explicit
environment freeze blocks the rest of the staging queue.

## What may block under the lock

Only checks that can change the immediate continue/rollback decision belong in the slot:

- exclusive lock and admitted baseline unchanged;
- attempt-unique verified recovery handle, plus a fresh private snapshot for mutable state;
- required configuration identity/ownership/mode without displaying values;
- exact atomic install and declared state transition;
- exact live build identity;
- process/worker/listener topology;
- bounded health/dependency checks;
- direct non-mutating auth rejection/acceptance;
- bounded new-log interval free of declared fatal patterns and secrets;
- one declared end-to-end smoke;
- out-of-scope components unchanged;
- exact rollback identity, health, smoke and state integrity after failure.

`FAIL`, `ERROR`, missing evidence, ambiguity, drift or timeout means halt before mutation or roll back after mutation.

The independent supervisor records the first live mutation immediately before it occurs. On the first
post-mutation failure it writes the immutable first-failure record, which starts a separate deadline of
at most 180 seconds capped by minute 15; it then records rollback start and begins exact rollback.
A conclusive rollback-verification `FAIL` or `ERROR` creates a second immutable failure record and
enters incident recovery immediately rather than waiting for that deadline.

The machine profile requires these gate IDs: `global-lock`, `live-baseline`,
`configuration-contract`, `private-backup`, `exact-install`, `state-transition`,
`live-identity`, `serving-topology`, `health-readiness`, `auth-contract`,
`bounded-logs`, `out-of-scope-unchanged` and `rollback-verification`, plus one
separate acceptance smoke. Total declared timeouts are capped by phase: 120 seconds
for admission, 180 for backup, 240 for cutover, 180 for verification and 180 for
rollback. A gate timeout is the total allowance across all attempts.

## What is prohibited under the lock

Run these before admission or after safe rollback:

- full suites, browser matrices, lint, typing, dependency/security/performance/accessibility review;
- repeated review of the same attested SHA;
- unrelated provider calls or broad evidence gathering;
- artifact builds, gate creation, command invention or false-negative diagnosis;
- unrelated cleanup, backup pruning, documentation and long observation periods.

No application patch, gate patch, privilege escalation, weakened host control or substituted environment is allowed in the slot.

## Gate certification

Every hard gate is versioned before release and proves:

- known-good evidence → `PASS`;
- known-bad evidence → `FAIL`;
- missing/partial/unreadable evidence → bounded `ERROR`;
- runtime and attempt caps are enforced;
- output contains no secret or user data;
- evidence records release ID, gate version, duration, status, reason and evidence digest/reference.

Retries are off by default. One retry is permitted only for a manifest-named transient reason and never extends the phase deadline.

Never compare a pseudo-file, socket, pipe or device directly with a regular file. Capture it once into a private regular file, verify the captured subject/topology did not change, canonicalize only when ordering is non-contractual, then compare regular files or digests.

## Terminal outcomes

Each attempt produces exactly one operational result:

- `REJECTED_AT_ADMISSION — RETURNED TO DEVELOPMENT`
- `HALTED BEFORE MUTATION — NO RELEASE`
- `DEPLOYED + VERIFIED`
- `ROLLED BACK — NO RELEASE`
- `INCIDENT — RECOVERY CONTINUES`

The report states actual live identity, whether anything changed, whether rollback ran, outage duration, reason codes and next owner. Command success alone is never proof of deployment.

## Enforcement assets

Use `tools/deployment_slot.py` with `tools/release-manifest.schema.json`,
`tools/approval.schema.json` and `tools/RUNNER-CONTRACT.md`. The controller validates and binds
evidence, returns clock decisions, creates never-overwritten transition records, and writes a separate
immutable result. It does not deploy or kill processes. The exact project runner performs live work;
an independent supervisor enforces deadlines around child commands, records mutation/rollback
transitions and immediately obeys controller decisions so a hung process cannot evade the clock.

Changes to the schema, clock, outcome rules or hard-gate vocabulary require independent review, a new runner version/digest and the certification suite in `tools/test_deployment_slot.py`.

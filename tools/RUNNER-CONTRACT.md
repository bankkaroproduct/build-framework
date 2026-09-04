# Project runner and supervisor contract

**Version:** 1.0.0
**Purpose:** make the universal controller's decisions mandatory in the project-specific deployment
path without putting credentials or server commands in the universal framework.

## Required architecture

Each project supplies one immutable runner and one independent supervisor. They may be packaged in a
single reviewed executable, but the supervisor must control the runner process rather than relying on
the runner to stop itself.

The supervisor must:

1. run full packet `validate` before attempting the shared-staging lock;
2. start the controller receipt immediately before the real lock attempt;
3. enforce each manifest gate's total timeout around the child process, including descendants;
4. call `check` at every phase boundary and immediately before every forward action;
5. call `mark-mutation` and fsync its result immediately before the first live write;
6. on the first child error, signal, timeout or failed gate, prevent further forward commands, call
   `record-failure` immediately, then call `begin-rollback` and invoke the exact admitted rollback
   without asking a human (`check` records its own clock-deadline failure);
7. on rollback-gate `FAIL`/`ERROR`, call `record-rollback-failure` and enter incident recovery
   immediately; otherwise continue rollback only until its first-failure deadline, then declare
   incident recovery and apply the declared containment/safe-stop path;
8. always release the real staging lock after a terminal safe state, then return a reason-coded result;
9. produce only secret-free live-identity and gate-summary evidence accepted by `finish`.

The runner must:

- acquire and prove the real cross-host staging lock used by every release;
- operate only on manifest-declared components and exact candidate/rollback artifacts;
- expose deterministic phase operations for admission, recovery preparation, cutover, verification,
  rollback and live-state reporting;
- maintain exactly one declared serving topology;
- never prompt, build, patch, install dependencies, broaden tests or diagnose during the active slot;
- terminate its children when the supervisor cancels a phase;
- leave no secret, environment value, token, provider body or user data in evidence or logs.

## Conformance evidence owned by development

Independent review must exercise the complete packaged runner/supervisor and prove:

- known-good release reaches terminal success before minute 12;
- pre-mutation FAIL/ERROR/timeout makes no live change and releases the lock;
- post-mutation FAIL/ERROR/timeout records the first failure, creates the rollback-start marker and
  restores the exact rollback pair;
- a hung child is killed with descendants and cannot evade the phase or 12/15-minute deadline;
- a delayed rollback invocation cannot move the immutable first-failure deadline, and a failure at
  minute N receives no more than the manifest rollback target from that first failure;
- rollback-gate failure creates an immutable second-failure record and enters incident recovery
  immediately, without waiting out the remaining rollback budget;
- host sleep, wall-clock movement and host/boot change fail closed;
- a reused exact approval-reference/manifest scope, receipt, mutation marker, failure marker,
  rollback marker, result or backup identifier is rejected;
- parallel releases cannot both acquire staging;
- reports contain no protected values.

The conformance report, exact runner digest and gate certifications are immutable release evidence.
A release with no conforming project runner is returned to development during admission. The
Deployment Gatekeeper never repairs or assembles the runner under the staging lock.

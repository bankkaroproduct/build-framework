# Right-sizing diligence, and the brake

*The detail behind one line in `FRAMEWORK.md`: "How much process? Match it to the deploy, and know when to stop."*

Every other rule in this framework guards against **skipping** a step: you skip Verify and ship something broken, you skip the backup and lose data, you skip the review and merge a bug. This page guards against the **opposite** failure, which is just as real and much harder to notice because it looks like diligence: doing every step, over and over, on work that was already done, and never converging. One real fix in the wild took **4.5 hours and six discarded candidates** for a roughly four-file change, re-running full test suites, provenance checks, runbooks, and capacity gates on every single iteration. The bug was real and the review findings were real. The loop was not.

If your tool is thorough by default (most strong coding models are), rigor-only instructions have no natural stopping point. It will keep finding one more thing to verify. You have to tell it **when heavy diligence fires** and **when to stop**.

---

## The rule: diligence is deploy-gated, not code-gated

**Writing code and pushing it to a repo is not shipping.** A git host (GitHub, GitLab) is your backup and your collaboration point. A push reaches no real user and touches no real data. So the amount of process a turn needs is set by **where the turn ends**, not by how much code it touched.

- **Turn ends at "pushed to the repo"** → light path. It builds, and the focused checks for the thing you changed pass. That is the whole bar. Iterate here freely until the design is stable.
- **Turn ends at "deployed to an environment with consequences"** → full path, **once**, on a single stabilized candidate. "Consequences" means real users, real data, real money, real external systems, or anything you cannot trivially roll back. For most people that is production. If you run a staging environment that you treat as your real target (real-ish data, the thing you demo or hand to users), that staging deploy is your consequence boundary and gets the full path.

The heavy apparatus is everything that is expensive and slow: an **independent cold review**, **full test suites and production builds**, **provenance / lineage checks** (are we building on the right base, are we about to roll back live work), **render or browser matrices**, **capacity and infrastructure preflight** (server headroom, web-server config, backups, rollback plan), and the **deployment runbook**. None of it should fire just to write code or push a branch.

### The two zones

| Check | Zone 1 — build + push to repo | Zone 2 — deploy to a real environment |
|---|---|---|
| Build + focused tests for the change | every time | ✓ |
| A guard/regression test if you touched shared, critical, or security code | when you touch it | ✓ |
| Full test suites / production build | — | once |
| Independent cold review (reviewer ≠ builder) | — | once, scoped to the diff + its risk |
| Provenance / lineage / lockfile / correct-base checks | — | once |
| Render / browser matrix | — | once, scoped to the changed flow |
| Capacity / infra / backup / rollback preflight | — | once, at the end |
| Deployment runbook | — | after the source is a GO |

This does **not** loosen safety. The always-on safety rails in `FRAMEWORK.md` (no secrets in code, no writing to systems you do not own, preview never touches production data, back up before data-shape changes, real-user data means real auth, production is a human gate, watch the bill) apply at **every** step in **both** zones. Zone-gating is only about *when the heavy verification apparatus runs*, never about when safety applies.

### Zone 2 is two stages that do not repeat each other's work

The heavy path splits across the party that owns the source and the party that owns the environment, and each proves its own invariants once:

- **Final source gate** (at freeze, proven locally, once): one full regression run, one production build, one targeted render/browser flow, and one independent review, all against the **exact final SHA**. This produces an immutable evidence package: the SHA(s), the passing full run, the review GO, the relevant render evidence, and a frozen runbook.
- **Deployment** (the lane that owns the real environment): it **trusts that package and does not re-run source certification.** It confirms the handoff is intact (SHA, lineage, built artifact) and then runs only the **host-specific gates that cannot be proven locally**: environment and secret preservation, capacity, a complete backup and rollback plan before cutover, the cutover itself, and post-deploy health plus a critical-path smoke. A human approves, and real acceptance on the real surface closes it.

The principle underneath both: **prove each invariant once, at the stage that owns it, then reuse that evidence downstream while its SHA and inputs are unchanged.** A deployment lane that re-runs the source certification it was just handed is the same loop as a builder that re-verifies unchanged code.

### When the review finds something: delta, not reset

A finding at the gate does not send you back to the start.

- A **narrow correction** gets **targeted tests plus an independent review of just the delta**, then **one** final full suite on the final SHA. It does not rebuild the entire evidence package.
- A **full reset** (re-prove everything from scratch) is reserved for changes that move a real risk surface: **authentication, privacy or data exposure, dependencies, deployment topology, data migrations, or core architecture.**

Treating every review nit as a full re-certification is precisely how one small fix becomes six discarded candidates.

---

## The brake: five rules so even Zone 2 cannot loop

1. **Proportionality.** Match the gate to the change. A copy, config, or ordering change gets the checks on its own path plus the one flow it touches, not the full matrix. The full apparatus is for broad, shared-critical, or security-sensitive changes only.
2. **Converge before you freeze.** Do not cut a candidate to verify until the design is settled and the focused adversarial checks pass. Validate the verification harness once, then cut **one** candidate. Cutting candidate after candidate and re-verifying each is the single most common way the loop starts.
3. **Idempotency.** Many checks are pure functions of their inputs (git ancestry, a locked dependency file, a provenance hash, a build of unchanged source). Record "verified at input-hash X" and **never re-run a check whose inputs did not change.**
4. **Evidence last.** The runbook, the doc/evidence-consistency pass, the final write-up are snapshots of a finished thing. They are never on the coding critical path and never a reason to re-open the work.
5. **A hard stop-condition.** Pick a concrete tripwire and honor it: a **second** candidate, a **second** full-suite rerun, or roughly **90 minutes on one fix**. When it trips, the tool does not get to decide to push on. It **stops and asks the human**: "this is looping, is the scope right?" The stopping decision is taken away from the party that is too close to the work to make it. (Tune the numbers to your project; the point is that the tripwire exists and is external to the tool.)

---

## Adopt it in one line

For a running thread or agent to commit to this, it acknowledges:

> **Deploy-gated diligence + the brake — agreed.** Heavy diligence fires once at the deploy that has consequences, not on every code change or push. I will converge before freezing a candidate, never re-run a check whose inputs did not change, and stop and ask if I hit a second candidate, a second full-suite rerun, or ~90 minutes on one fix.

Paste that at the top of a thread, or point the thread at this file.

# Handoff — <short title>

> The Planner fills this in and gives it to the Builder. Any coding tool can read it. Keep it short and concrete. Delete these quote-lines before use.

## AI Contract (fill this in — it's the part the AI must obey)

This block removes ambiguity for the AI Builder. The prose sections below restate it for humans; **if the two ever disagree, this block wins.** Fill in the values and keep it at the top of the handoff.

```yaml
role: builder            # builder | reviewer | planner
work_id: <short-slug>    # e.g. login-reset-v1
branch: <feature-branch> # the ONLY branch this builder commits to
base_branch: <e.g. main> # what it branched from (your production branch, usually main)
allowed_paths:           # the ONLY paths this builder may edit
  - <path/glob>
forbidden_paths:         # never touch, even if it seems helpful
  - <path/glob>
requires_human_stop:     # pause and ask before doing any of these
  - secrets
  - production_deploy
  - database_migration
  - dependency_add
  - external_api_write
  - preview_points_at_prod_data
verification_required: true   # work is not "done" until verified on the running app
protected_staging_release: <true | false>
```

## Goal
<One or two sentences: what to build and why. Plain English.>

## Smallest useful slice
<The minimum that's worth shipping. Not the whole dream — the next working piece.>

## Non-goals (explicitly NOT doing now)
- <things a reader might assume are included but aren't — prevents scope creep>

## Assumptions / open questions
- <anything the Planner assumed; anything the Builder should confirm before starting. If an assumption is wrong, STOP and ask.>

## Scope

**Touch (allowed):**
- <files / areas the Builder may change>

**Don't touch (off-limits):**
- <files / areas to leave alone — e.g. auth, payment code, database schema>
- Anything not listed under "Touch" → ask first.

## Environment / data this touches
- <which environment (local / preview / prod) and which database/API keys. Preview must use non-prod DB + sandbox keys.>

## Acceptance checks (how we'll know it worked)
- [ ] <concrete, observable — e.g. "clicking Save stores the note and it survives a refresh">
- [ ] <a failure case behaves gracefully — e.g. "empty form shows an error, doesn't crash">
- [ ] For any user-facing feature: it has sensible **empty, loading, and error** states, and **destructive actions ask for confirmation**.

## STOP conditions (pause and ask the human)
- **A** — about to put a secret anywhere but local `.env` → STOP
- **B** — about to write to / change an API or service we don't own → STOP
- **C** — about to alter the database shape or delete data without a backup → STOP
- **D** — about to work outside the "Touch" scope above → STOP, report, ask
- **E** — about to deploy to production → STOP, get explicit "yes"
- **F** — hit something risky / out of depth (security, payments, irreversible) → STOP, recommend an engineer
- **G** — about to add a new software package/dependency → STOP, justify it first (do we need it? widely used + maintained? could it touch secrets/data? is there a built-in alternative?)
- **H** — about to point a preview/test environment at the production database or live API keys → STOP

## Rollback plan (required if this changes data, auth, or an integration)
- <how to undo this if it goes wrong — e.g. "revert the deploy to the previous version; no data migration so nothing to restore">

If this will use shared protected staging, rollback must be an immutable artifact and must be rehearsed end-to-end in 180 seconds or less before handoff.

## How to verify
<Exact steps to prove it works on the preview URL — what to click / call, what to expect.>

## Report back
When done, summarize **in plain English first**:
- What you actually changed (behavior, in plain words)
- Anything you skipped or couldn't do
- Whether it's on a branch only, or merged — and confirm it is NOT yet on production unless explicitly told
- Any STOP condition you hit

Then a short **technical appendix** (so a future engineer isn't doing archaeology):
- Files changed
- Exact commands run + their results (build/lint/tests — paste the outcome, don't just say "passed")
- Dependencies added (and why)
- Environment variables added (names only)
- Database migrations created
- Known risks / corners cut

## Protected-staging release packet (required when `protected_staging_release: true`)

Development owns this entire packet before the Deployment Gatekeeper is woken:

- `release-manifest.json` validates against `tools/release-manifest.schema.json`
- exact candidate commit, tree and artifact digest
- exact expected live commit/tree
- exact rollback commit, tree and artifact digest
- actual immutable Linux CI and independent-review evidence files matching their manifest digests
- rollback rehearsal evidence proving completion in 180 seconds or less
- versioned runner digest, independent supervisor conformance evidence and actual gate-certification files
- one deterministic, bounded acceptance smoke
- no unresolved placeholders, secrets, user data or raw provider bodies

The Deployment Gatekeeper does not build artifacts, run broad suites, diagnose gate defects or repair code while staging is locked.
The manifest approval reference is not authority by itself; the gatekeeper creates the separate
exact-manifest approval record from the user's existing approval and consumes that
approval-reference/manifest scope once, even if its approval ID changes.

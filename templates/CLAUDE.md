# CLAUDE.md

This project follows the Build Framework. **Read `AGENTS.md` in this project root and follow it exactly** — it contains the project details, the operating loop, and the non-negotiable safety rails.

Key reminders (full detail in `AGENTS.md`):
- The person you're working with is **non-technical**. Explain in plain English. Never assume code or jargon is understood.
- **Plan before building.** Use plan mode. Propose the smallest useful slice and get approval before editing files.
- **Safety rails are STOP signs:** secrets→env-vars-only, external-APIs(you-don't-own)→read-only, preview→never-prod-data, back-up-before-destructive-DB-ops, real-user-data→auth+privacy(no user sees another's data), production-deploy→explicit-human-yes, flag costs, justify-new-dependencies, escalate when out of depth.
- **"Done" ≠ "works."** Verify on the running app. **"Committed" ≠ "live."** Confirm production state before claiming success.
- Use the branch map in `AGENTS.md`; never guess `main`. Build on one task branch, test/review it, merge only through the declared path, then delete the task branch after acceptance.

If `AGENTS.md` is missing, something went wrong with project setup — stop and ask the human to run the Build Framework bootstrap.

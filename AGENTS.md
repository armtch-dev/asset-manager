# Agent instructions

This project is not yet built. The complete, authoritative build plan is in **`PLAN.md`** —
read it in full before writing any code, then implement it phase by phase (§11 "Build order").

Ground rules:
- Technology choices in PLAN.md §2 are settled; do not substitute frameworks or databases.
- Runtime dependencies are pinned to `requirements.txt` (owner-curated). Flag any addition
  explicitly rather than silently adding it.
- Business logic goes in `app/services/`; API routers and web routes stay thin (PLAN.md §3).
- Every phase must end with passing tests and a runnable app.

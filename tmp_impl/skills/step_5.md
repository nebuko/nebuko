# Step 5: Docs and skill sentence

## Instructions
1. `docs/epic-workflow.md`:
   - Fix the command everywhere to `/nebuko run workflow --name epic --personal` (the current `run workflow epic` form is wrong).
   - Add an `epic-plan` section covering:
     - `epic-plan -> epic`, and the single human gate on `plan`;
     - the `<epicPlan>` format;
     - validation at finalize;
     - the idempotency marker;
     - fail-closed validation;
     - other-repo tasks as text proposals;
     - repo resolution via `REPO_NAME`.
   - Add the v1 limits: project repo only, no dispatch, no integration branch. Phases 2 and 3 are follow-ups.
   - Add the new Files entries.
2. `defaults/skills/epic-tracking.md`: add one sentence saying that dashboard rows whose ref ends in `(proposal)` are text proposals and are not collected.

## Expected outcome
- `uv run pytest tests src/nebuko/engine/lib` passes.
- `grep -n "run workflow epic" docs/epic-workflow.md` returns nothing.

## File context
- Read/modify: `docs/epic-workflow.md`, `defaults/skills/epic-tracking.md`.
- Reference: the implemented behaviour from steps 1 to 4.

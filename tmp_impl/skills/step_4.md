# Step 4: init_dashboard script and epic-plan workflow

## Instructions
1. Create `src/nebuko/engine/lib/epic/init_dashboard.py` with `run(repo, number, *, transport=None)` and `main(argv=None)`.
   - Re-read and validate the plan the same way as `create_issues` (reuse `read_plan`; trusted source only).
   - Get `{id: ref}` from `find_existing`.
   - Build `AddOp`s for plan tasks whose ID is not already in the current `EpicState`: state `todo`, `depends_on` set, `ref` = the created ref.
   - Proposal tasks (repo differs from the run repo) use ref `<repo> (proposal)` and a `next` note saying it is a text proposal.
   - Apply via `OpApplier` and `update_issue_body`, reusing the `apply_to_epic` write path. Refactor with care and keep its behaviour.
   - A re-run adds nothing and leaves the body unchanged.
   - A project-repo task with no created issue returns exit 1 and writes nothing.
2. Create `defaults/workflows/epic-plan.yaml`: `analyze -> context -> plan -> create_issues -> init_dashboard`.
   - `plan`: agent `architect`, `human_gate: true`, conditions `approved -> create_issues`, `rejected -> plan`. The prompt requires the architecture and a final `<epicPlan>` JSON block (IDs `T1..`, `repo`, `title`, `body`, `depends_on`, `complexity`).
   - `plan` declares two output fields, as `plan-orchestration.yaml` does after #1548: `plan` (heading "Planning artifact", the free-form plan) and `epic_plan` (`validator: epic_plan`). Both are needed: the gated comment renders only declared fields.
   - `create_issues`: script `python -m nebuko.engine.lib.epic.create_issues`; `approved -> init_dashboard`, `rejected -> plan`.
   - `init_dashboard`: script `python -m nebuko.engine.lib.epic.init_dashboard`; `approved -> null`, `rejected -> plan`.
   - Follow the step shapes in `defaults/workflows/plan-orchestration.yaml` and `epic.yaml`.
3. Tests:
   - shape test next to `epic/test_workflow.py`, including the `plan` step's `plan` and `epic_plan` output fields and the validator;
   - add `epic-plan.yaml` to `ANALYZING_WORKFLOWS` in `tests/engine/test_delegation_instructions.py`;
   - collect test: after `init_dashboard`, `epic` collect reads every CREATED row without `invalid_ref`; proposal rows (`<repo> (proposal)`) are expected to report `invalid_ref`, and the test asserts that too;
   - a second `init_dashboard` run leaves the issue body unchanged.

## Expected outcome
- `uv run pytest tests src/nebuko/engine/lib` passes.

## File context
- Read/modify: `epic/init_dashboard.py` (new), `epic/apply.py` (write path), `epic/create_issues.py` (from step 3), `defaults/workflows/epic-plan.yaml` (new), `defaults/workflows/plan-orchestration.yaml` and `defaults/workflows/epic.yaml` (shape reference), `epic/test_workflow.py`, `tests/engine/test_delegation_instructions.py`.

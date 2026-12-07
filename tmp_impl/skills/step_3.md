# Step 3: create_issues script

## Instructions
1. Create `src/nebuko/engine/lib/epic/issues.py`:
   - `marker(repo, epic, task_id) -> "<!-- nebuko:epic:<repo>#<N> task:<id> -->"`.
   - `build_body(task, repo, epic, dep_refs)`: the verbatim `task.body`, then `Part of <repo>#<N>`, then `Depends on: <refs>` when there are any, then the marker.
   - `find_existing(repo, epic, *, transport=None) -> dict[str, str]`: scan `list_issues` with `state=all` and `since=<epic created_at>`, skip PRs, keep only bot-authored issues (`GH_BOT_LOGIN`, else the authenticated user), match the marker regex, return `{task_id: "owner/repo#N"}`.
   - Raise on a truncated scan (20 pages of 100 reached) so the caller fails closed.
2. Create `src/nebuko/engine/lib/epic/create_issues.py` with `read_plan`, `run(repo, number, *, transport=None)` and `main(argv=None)`. `main` uses `add_target_args` and `resolve_target`; `repo` is the resolved project repo from step 1.
   - `read_plan`: find the `plan` step output via `StepOutputRecord.index(load_state_from_issue(...).current_context)`, as `epic/apply.py` does for sync. Read the `epic_plan` section from ALL parts of that output (long outputs are split into `Part 2/2` etc.; `StepOutputRecord.comment_id` is only the first part). Check how the engine records and splits parts before writing this. Never read other thread comments.
   - `run`: `parse_plan(text, epic=number)`. On `PlanInvalid`, print the errors and return 1 with nothing created.
   - Create tasks in `topo_order`, skip tasks whose marker already exists, build bodies with dep refs.
   - Tasks whose `repo` differs from the run repo (compared case-insensitively) are not created: print them as text proposals with no `@@` and no `/nebuko`.
   - Print a JSON map `{id: ref or null}` to stdout. Any API failure returns 1.
3. Tests:
   - block in part 2 of the plan output is found;
   - a later human comment and a later third-party comment with a different `<epicPlan>` are ignored;
   - FakeTransport: one issue per project-repo task with marker, back-link and dep refs; second run creates nothing; invalid plan creates nothing; other-repo task becomes a proposal; truncated scan fails closed; repo-name case differences do not turn a project task into a proposal.

## Expected outcome
- `uv run pytest src/nebuko/engine/lib/epic` passes.
- Re-running with the same plan creates zero issues.

## File context
- Read/modify: `epic/issues.py` (new), `epic/create_issues.py` (new), `epic/apply.py` (reference for sync), `epic/target.py`, `epic/plan.py` (from step 2), `github_client.py` (from step 2).
- Reference: engine comment posting/splitting code and thread helpers (`get_comment_body`).

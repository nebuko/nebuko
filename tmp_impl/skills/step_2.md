# Step 2: GitHub create/list helpers, plan parser and epic_plan validator

## Instructions
1. `src/nebuko/engine/lib/github_client.py`:
   - `create_issue(repo, title, body, *, transport=None) -> dict | None`: run `api --method POST /repos/{repo}/issues --input -` with `input_data=json.dumps({"title": title, "body": body})`, `mutative=True`. Never pass the body as `-f body=` (E2BIG on large bodies). Copy how `post_comment` sends its body (#1526).
   - `list_issues(repo, *, state="all", since=None, page=1, transport=None) -> list[dict] | None`: GET `/repos/{repo}/issues?state=..&since=..&per_page=100&page=..`.
2. Create `src/nebuko/engine/lib/epic/plan.py`:
   - `PlanTask` (pydantic, `extra="forbid"`): `id`, `repo`, `title`, `body`, `depends_on: list[str] = []`, `complexity: Literal["low","medium","high"] = "medium"`.
   - `EpicPlan`: `epic: int`, `tasks: list[PlanTask]`.
   - `PlanInvalid(ValueError)` with `errors: list[str]`.
   - `parse_plan(text, epic=None) -> EpicPlan`: extract the `<epicPlan>...</epicPlan>` JSON block; validate block present, valid JSON, required fields (`id`, `repo`, `title`, `body`), duplicate IDs, `depends_on` naming existing IDs, no cycles. If `epic` is given it must equal the plan's `epic`. Collect all errors into one `PlanInvalid`.
   - `topo_order(plan) -> list[PlanTask]`: dependencies first.
   - `validate_epic_plan(text) -> list[str]`: runs `parse_plan` without an epic number and returns the error list (empty when valid).
3. `src/nebuko/engine/lib/plan_artifact.py`: register `epic_plan` in `FIELD_VALIDATORS`. Entries are `Callable[[str], None]` that raise `ValueError`, not list-returning. Add a thin wrapper that calls `parse_plan` and raises `ValueError("; ".join(errors))` on `PlanInvalid`. A bad plan must be refused at finalize, before the gate.
4. Tests (FakeTransport style from `epic/test_collect_apply.py`):
   - each invalid case: duplicate ID, unknown `depends_on`, cycle, missing fields, bad JSON, missing block;
   - the validator registration (`FIELD_VALIDATORS["epic_plan"]` raises `ValueError` on a bad plan and passes on a good one);
   - `create_issue` sends the body on stdin, not in args;
   - `list_issues` builds the query string and paginates correctly.

## Expected outcome
- `uv run pytest src/nebuko/engine/lib` passes.
- A bad `<epicPlan>` raises from the `epic_plan` validator.

## File context
- Read/modify: `github_client.py`, `epic/plan.py` (new), `plan_artifact.py`, and tests next to them.
- Reference: `epic/test_collect_apply.py` for the transport fake; #1548 for validator conventions.

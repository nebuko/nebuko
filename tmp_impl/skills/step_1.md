# Step 1: depends_on in the epic model, ops and target repo

## Instructions
1. `src/nebuko/engine/lib/epic/state.py`: add `depends_on: list[str] = Field(default_factory=list)` to `EpicTask`.
2. `src/nebuko/engine/lib/epic/ops.py`: add `depends_on: list[str] = Field(default_factory=list)` to `AddOp` and pass it into the `EpicTask` built by the add path.
3. `OpApplier.apply`: after all ops are applied in memory, add errors for:
   - any `depends_on` ID that is not an existing task ID;
   - any dependency cycle (self-cycle and longer cycles).
   Keep all-or-nothing: on any error nothing is written.
4. `src/nebuko/engine/lib/epic/test_ops.py`: add tests for valid deps, unknown ID, self-cycle, 3-node cycle, and old state JSON without `depends_on` still loading.
5. `src/nebuko/engine/lib/epic/target.py`: `resolve_target` resolves the repo as `--repo`, then env `REPO_NAME`, then `GITHUB_REPOSITORY`. Compare repo names case-insensitively (lowercase both sides wherever a repo is compared to the run repo).
6. Tests for target resolution (in the epic test package):
   - `GITHUB_REPOSITORY=<login>/nebuko-personal` and `REPO_NAME=<org>/<repo>` resolve to `<org>/<repo>`;
   - `--repo` takes precedence;
   - `GITHUB_REPOSITORY` is the fallback.

## Expected outcome
- `uv run pytest src/nebuko/engine/lib/epic` passes.
- Existing state JSON without `depends_on` loads with an empty list.

## File context
- Read/modify: `epic/state.py`, `epic/ops.py`, `epic/target.py`, `epic/test_ops.py`.
- Do not touch the workflow YAML or the GitHub client in this step.

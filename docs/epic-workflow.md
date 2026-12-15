# Epic workflow

The `epic` workflow turns a GitHub issue into an epic manager. The epic issue
tracks several issues and PRs and keeps a dashboard of their state in its body.

Run it manually, or on a schedule: `/nebuko run workflow --name epic --personal`. The
epic is the triggering issue. Changes in other repos do not wake it up; a
terminal `epic-task` child does (see Waking the epic).

## `epic-plan` → `epic`

`epic-plan` turns one broad issue into an approved plan, child issues and a
dashboard. Then `epic` tracks them. Run `epic-plan` first:

1. **`analyze` → `context` → `plan`** (agent). The architect writes the high-level
   architecture and ends with an `<epicPlan>` JSON block:

   ```json
   {"epic": 12, "tasks": [
     {"id": "T1", "repo": "owner/repo", "title": "…", "body": "…problem, acceptance criteria…",
      "depends_on": [], "complexity": "medium"}
   ]}
   ```

   `plan` is the only `human_gate`. Approving it is the one human approval of the
   epic. The `epic_plan` validator refuses the turn until the block is valid.
2. **`create_issues`** (script). Creates one issue per project-repo task, with
   `title` and `body` copied verbatim from the approved plan. No agent writes
   issue content after approval. Each body carries the marker
   `<!-- nebuko:epic:<repo>#<N> task:<id> -->`, a `Part of <repo>#<N>` back-link
   and its dependency refs. A re-run finds existing issues by the marker and
   creates nothing twice. Any invalid plan fails closed: nothing is created and
   the workflow routes back to `plan` with the errors.
3. **`init_dashboard`** (script). Writes the epic's `EPIC_STATE` region from the
   created refs, one `todo` row per task with its dependencies. After it runs,
   `epic` tracks the epic with no manual setup.

Plan validation checks duplicate IDs, unknown `depends_on` IDs, cycles and
missing fields. The repo is resolved from `REPO_NAME`, then `GITHUB_REPOSITORY`.

## How it works

1. **`collect`** (script) reads the epic body, finds the dashboard's `EPIC_STATE`
   block, and fetches the live state of every tracked ref. A PR counts as
   `merged` only when `pull_request.merged_at` is set; a PR that was closed
   without merging reports `closed`.
2. **`sync`** (PO agent, `epic-tracking` skill) compares the plan with the
   collected status. It emits `dashboard_ops`, a JSON list of `add`, `set`,
   `note` and `drop` operations, plus optional text `proposals`.
3. **`apply`** (script) validates the ops and, only if all of them pass, writes
   the dashboard region back into the epic body.

The engine owns the region between `<!-- nebuko:dashboard:start -->` and
`<!-- nebuko:dashboard:end -->`. Text outside the markers is never changed.
The region holds the hidden `EPIC_STATE` JSON and the table rendered from it.

## Rules `apply` enforces

- IDs are stable and never reused, including after a `drop`.
- `done` needs an `evidence` link.
- A task is removed only by `drop`, and `drop` needs a reason.
- States are limited to `todo`, `in_progress`, `blocked`, `done` and `diverged`.
- Any failing op rejects the whole list, so the dashboard is never partly updated.

## Human gate

`sync` has no `human_gate` in v1. Dashboard ops are reversible and `apply`
validates them, so nothing is written outside the epic. Proposals are text
only. A later `propose` → `apply_proposals` split, gated by a human, comes with
cross-repo writes (after #1506).

## Rejections and the retry loop

When `apply` rejects an op list, it exits 1, writes nothing, and the workflow
routes back to `sync`. The rejection reasons are in the step's output, so the
PO can correct its ops.

If the same rejection keeps happening, the loop is bounded by the engine's loop
guard, not by this workflow. The run then ends without writing the dashboard,
and the last rejection stays visible in the thread. Fix the ops or the epic
body, then start the run again.

## Autonomous mode (phase 2)

After the plan approval the engine starts the children itself. A human still
approves the plan and merges each child PR.

- **`epic-task`** (`defaults/workflows/epic-task.yaml`) is the default chain
  without the plan gate. The plan is posted for the record.
- **`dispatch`** (last step of `epic`) does nothing unless `epic.autonomous: true`
  is set in `.nebuko/nebuko.yaml`. When enabled, it claims each task that is `todo`, has every
  dependency's PR merged, and fits `max_concurrent`. It writes the task as
  `in_progress` with a claim, then dispatches the child through the lane. The
  payload carries `org_repo` and `issue_number`, the task's issue. A failed send
  releases the claim. A task whose ref is outside the epic's repo is never claimed.
  A wake id already in `wakes` is skipped. A claim older than
  `claim_timeout_minutes` (180) is stale: the task is marked `blocked` and the
  epic posts one ping naming it. Stale claims hold no capacity.
- **Blocked on a child wake.** The wake that starts an `epic` run names the child
  issue, the reason and the child's note in its `client_payload`; `dispatch` maps
  that back to the task and, before planning, marks it `blocked` with a note in
  three cases: the child **held for input** (the note carries the child's
  question); the child **failed** at `max_attempts_per_task`; or its **review kept
  rejecting** for `max_review_rounds` rounds. One ping per task (deduped in
  `EpicState.pinged`, like the stale path) names the task and the question. A
  failed child below both caps goes back to `todo` with the attempt spent, so the
  next dispatch retries it. `approved` and `scheduled` wakes change nothing.
  Because a blocked task is no longer `in_progress`, it frees its concurrency slot
  and the other ready tasks still start in the same dispatch.
- **Lanes** (`epic/lane.py`). On a personal repo the dispatch goes through the
  token broker (`NEBUKO_BROKER_URL`, OIDC from the runner). On a user repo it is
  `repository_dispatch` on the project repo. Tokens are never logged.
- **Limits** (`epic:` in `.nebuko/nebuko.yaml`): `max_child_runs` (20) is the
  only budget that stops dispatch today. `max_child_runs`, `max_concurrent` (2),
  `max_attempts_per_task` (5) and `max_review_rounds` (4) are configured;
  `max_attempts_per_task` and `max_review_rounds` are enforced on a child wake
  (they block the task, see above);
  `max_agent_turns` (400) and `max_cost_usd` are read but not enforced, because
  the epic does not record their totals yet. When `max_child_runs` is reached,
  `dispatch` posts one notice with the totals and starts nothing more.

Not yet wired: the continuation of children that stop mechanically, the
`/nebuko stop` action and limit resets on resume, the broker endpoint
with its refusal checks (token-broker repo), and the epic context in the child's
prompt (the epic link, architecture section and dependency refs). The child
run consumer reads the command from `prompt_body`
(`/nebuko run workflow --name epic-task`), `org_repo`, `issue_number` and `actor`.

## Waking the epic (`epic-wake`)

When an `epic-task` run reaches a terminal state — review approved, held for
input, or failed after the soft-retry budget — the engine wakes the epic
(`epic/wake.py`, one choke point in `Engine.run`). The child finds its epic from
the marker in its own issue body (`<!-- nebuko:epic:<repo>#<N> task:<id> -->`),
then sends a `nebuko-run` dispatch for that epic through the same lane as
`dispatch`; the `epic` pipeline (collect → sync → apply → dispatch) then runs.

- **Same channel as `dispatch`.** `lane.send("nebuko-run", payload)`, with
  `prompt_body: "/nebuko run workflow --name epic"` and the epic issue as
  `issue_number`. It is a machine dispatch, never a comment: the human-only
  `/nebuko` comment guard is untouched and out of scope.
- **Idempotent and serialised per epic.** The key `(epic, reason, child_run)` is
  written to `EpicState.wakes` before the dispatch (and released when the lane
  refuses), so a repeat of the same wake sends nothing. Wake dispatches share the
  per-epic `concurrency:` group (`…-issue-<epic#>`, `cancel-in-progress: false`)
  on the `repository_dispatch` / `workflow_call` paths; an `issue_comment` run
  never selects that group because it carries no `wake` field.
- **Safety net.** `.github/workflows/nebuko-epic-safety-net.yaml` is an opt-in
  cron (repository variables `NEBUKO_EPIC_CRON_ENABLED=true`, `NEBUKO_EPIC_ISSUE`,
  optional `NEBUKO_EPIC_REPO`) that only *dispatches* the `epic` wake; it never
  runs the engine on schedule (ADR-0017 Guard 3).
- **Reasons.** `approved`, `held`, `failed`; the scheduled net sends
  `scheduled`. An advancing step, a non-`epic-task` workflow and an `ERROR` exit
  send nothing.

## Limits

- **Single repo only** until #1407 lands. The broker token covers only the
  calling repo, so `collect` cannot read other repos and proposals cannot be
  written to them. Refs in other repos report `unavailable`.
- **Project repo only for `epic-plan` (v1).** A task whose `repo` is another
  repo is not created. It becomes a text proposal in the step output, and its
  dashboard row has ref `<repo> (proposal)`. `collect` does not read proposal
  rows.
- **Autonomy is opt-in and incomplete.** `epic` ends with a `dispatch` step that
  starts the `epic-task` child for each ready task only when `epic.autonomous` is
  true. A terminal child wakes the epic again (see Waking the epic); continuation,
  the stop command and the broker endpoint are not wired yet. Agent turns and cost
  are not recorded, so only `max_child_runs` can stop dispatch today. A wake is
  deduplicated by `(epic, reason, child_run)` and serialised per epic by the wake
  concurrency group, but the task claim itself is still a write plus read-back, so
  a wake is not a hard lock on the dashboard.
- **No integration branch.** Child PRs do not target `epic/<N>` and there is no
  final review PR. Both are phase 3.
- **Thread noise.** Each script step posts a start notice and a completion
  comment, so one sync adds about four bot comments. A quiet mode for script
  steps is a follow-up.
- **Trigger.** Start with a manual or cron run. Event-driven sync is a follow-up.
- **Python on PATH.** `collect` and `apply` run `python -m nebuko.engine.lib.epic.*`
  in the checkout, so the Python on the runner must have nebuko installed.
- **Bot comments can trigger runs.** Proposals must not contain `@@<agent>` or
  `/nebuko` text. The `epic-tracking` skill forbids both.

## Running a workflow against another issue (`target_issue`)

Phase 2 dispatches each child as its own run. The epic should instead run its
tasks itself, one after the other, inside one run (#1582 / #1592). That needs the
engine to run a workflow against an issue other than the one that triggered the
run. This section is the spike finding plus the mechanism that landed; the
loop stage itself is #B.

### Findings

1. **How tightly is a run tied to its trigger?** Very — but through one choke
   point. `GitHubAdapter._issue_number()` returned `Trigger.number`, and every
   engine read/write goes through `(self._require_repo(), self._issue_number())`:
   the snapshot read, `post`, `load_state`/`save_state`, `set_status`,
   `unsubscribe_thread`. `PlatformAdapter` has no issue parameter. Secondary
   couplings: branch naming (`git/branch_scaffold.py`, `feature/issue-<n>-…`),
   PR finalize (`git/pr_finalize.py`, `Closes #<n>` + `issue_repo`), the agent
   child's identity (`_ensure_child_identity` seeds `TARGET_NUMBER`), the
   circuit breaker, the start notices and `RunContext.target_ref()`.
2. **Can a run read/write state on issue N while triggered from E?** Yes. The
   GitHub client already takes `(repo, issue_number)` everywhere, and state is
   read out of the thread comments, so an adapter bound to N reads and writes N's
   state with no new transport. Same repo works; a child in another repo works
   only if the run's token can reach it — out of scope here (no broker, K1).
3. **Is per-task agent context isolated?** Yes, structurally: a subcall is a
   fresh adapter plus a fresh `Engine` in the same process, matching what
   `step_driver.py` already does per step (fresh engine, fresh adapter, env
   snapshot/reset).
4. **Smallest change:** an explicit `target_issue` bound on the adapter (so the
   single choke point moves), surfaced as `--target-issue` / `TARGET_ISSUE` and
   threaded through the run context and child identity.

### The mechanism (landed)

- `GitHubAdapter(target_issue=N)`: `_issue_number()` prefers `N`, so the
  snapshot, comments, labels, mute and state reads all target N. `None` is
  byte-for-byte today's behavior. `LocalAdapter` accepts the kwarg for
  constructor parity.
- `--target-issue` / `TARGET_ISSUE`: `main` exports it and builds every adapter
  with it; `Engine._target_issue()` reads it back from the env, falling back to
  the adapter's binding.
- Everything else follows N: `_ensure_child_identity` forces `TARGET_NUMBER=N`
  (so `ensure_pr`, the epic scripts and the prompt facts follow it), the branch
  is `feature/issue-<N>-<title of N>`, `PrFinalizer` links `Closes <repo>#N`, the
  start notices and the circuit breaker name N, and the epic wake is sent for N.
- The epic issue E keeps only its own state (the `child_issues` list below).
- Two adapters can coexist in one run: one bound to E (epic state), one bound to
  N (the child).

### Epic state: `child_issues`

`WorkflowState.child_issues` is the epic's progress list, in plan order:

```json
"child_issues": [
  {"url": "https://github.com/owner/repo/issues/912", "state": "done"},
  {"url": "https://github.com/owner/repo/issues/913", "state": "running"},
  {"url": "https://github.com/owner/repo/issues/914", "state": "todo"}
]
```

`state` is `todo` / `running` / `done`. The list defaults to empty and is
omitted from the serialized state when empty, so every non-epic blob round-trips
byte-identically. Each child issue carries its own full `WorkflowState` in its
own thread; the epic stores only these statuses, which is what a resume reads to
find the first child that is not `done`.

### The `child_implementation` stage (built in #B)

New `epic` stage, after the plan gate:

1. A script step seeds `child_issues` from the created refs (all `todo`).
2. Loop: pick the first child that is not `done`; mark it `running` in the epic
   state on E; run the child's entry workflow **in-process** as a fresh session
   (fresh adapter + engine, env reset, `target_issue=N`) so its state store points
   at N, exactly like a human `/nebuko run workflow` on N; on completion mark it
   `done` on E; next.
3. Exit when every child is `done`. No `repository_dispatch`, no token broker.

A `running` child found at resume is evidence of an interrupted subcall: the
loop re-runs it (its own state on N says where it stopped).

### Out of scope here

- The loop stage and the `epic.yaml` wiring (#B).
- Cross-repo children (needs token access to that repo; no broker work).
- An integration branch and a final review PR (phase 3).

### Files

- `src/nebuko/adapters/github.py`, `src/nebuko/adapters/local.py`
- `src/nebuko/engine/lib/run_context.py`
- `src/nebuko/engine/lib/workflow_state/sub_domains/child_issue_ref/`
- `src/nebuko/engine/run_loop.py`

## Files

- `src/nebuko/engine/lib/epic/`: `state.py`, `region.py`, `ops.py`, `collect.py`,
  `apply.py`, `target.py`, `plan.py`, `issues.py`, `create_issues.py`,
  `init_dashboard.py`, `limits.py`, `lane.py`, `dispatch.py`, `wake.py`
- `src/nebuko/engine/lib/plan_artifact.py` (`epic_plan` validator)
- `defaults/workflows/epic.yaml`
- `defaults/workflows/epic-plan.yaml`
- `defaults/workflows/epic-task.yaml`
- `defaults/skills/epic-tracking.md`

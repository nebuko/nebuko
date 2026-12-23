# Epic workflow

The `epic` workflow turns a GitHub issue into an epic manager. The epic issue
tracks several issues and PRs and keeps a dashboard of their state in its body.

Run it manually, or on a schedule: `/nebuko run workflow --name epic --personal`. The
epic is the triggering issue. Changes in other repos do not wake it up; a
terminal `epic-task` child does (see Waking the epic).

## `epic-plan` → `epic`

`epic-plan` turns one broad issue into an approved plan, child issues and a
dashboard. Then `epic` tracks them. Run `epic-plan` first:

1. **`analyze` → `context` → `plan`** (agent). The architect writes the epic document
   `architecture.md` (see Epic documents) and a short plan comment, which ends with an
   `<epicPlan>` JSON block:

   ```json
   {"epic": 12, "tasks": [
     {"id": "T1", "repo": "owner/repo", "title": "…", "body": "…problem, acceptance criteria…",
      "depends_on": [], "complexity": "medium"}
   ]}
   ```

   `plan` is the only `human_gate`. Approving it is the one human approval of the
   epic. The `epic_plan` validator refuses the turn until the block is valid, and the
   `epic_architecture_doc` validator refuses it until `architecture.md` has all 13 section
   markers. The error names the missing sections.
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

### Epic documents

The architect writes one hand-written source: `.nebuko/epics/<n>/architecture.md`,
through `write_epic_doc`, in the 0–10 format of
[epic-document-format.md](epic-document-format.md). Each section is wrapped in a
`<!-- nebuko:section <id> -->` marker. The document lives on the epic's never-merged
branch and draft PR, not in the issue. The plan comment carries only sections 0, 3
and 9, the `<epicPlan>` block, and a link line the engine adds.

Just before the gate, the engine publishes the documents in the `plan` step's PR
finalize. It runs these steps in order:

1. **`prepare_docs`** derives the rest from the validated `<epicPlan>`. It writes
   `plan.json` and `tasks/*.md` (the same files `create_issues` reads), fills section 6
   of `architecture.md`, and writes `contract.md` from section 5a when that has content.
2. **`publish_docs`** commits the folder to `epic/<n>-docs` and opens or reuses one
   draft PR. The PR is never merged by the engine.
3. **`record_docs`** stores the PR and the commit-pinned links on the epic. The plan
   comment then gets the line `Epic docs: PR #N, architecture.md at <sha>`, which is
   added to the body before it is posted.

If any step fails, the epic records `docs_error`, the run fails, and `create_issues`
refuses to run. A rejected plan republishes on the next run.

Children receive the epic context through the links: sections 0–3 of
`architecture.md`, and the interface contract (`contract.md`) under
`### Interface contract (section 5a)`, once. The contract is reviewed against the
diff by `epic-task`. When the epic is complete, the completion notice asks a human
to merge the docs PR, or to close it on GitHub and delete its branch. The engine
closes and deletes nothing itself.

### Editing epic docs outside `epic-plan` (#1650)

Any other agent run on an epic with a docs PR (a `session`, an ad-hoc `/nebuko run agent`,
or a workflow step other than the `epic-plan` `plan` step) can revise the docs:

- **Seeding.** Before the agent runs, the engine copies the docs branch's whole
  `.nebuko/epics/<n>/` folder into the checkout (`seed_docs_folder`). The agent edits the
  current files, and the publish changes only what the agent edited.
- **`architecture.md` is the only source.** The publish (`publish_session_docs`) takes
  `architecture.md` alone. It restores every other file from the docs branch: `plan.json`
  and `tasks/*.md` are generated from the branch's `plan.json`, and `contract.md` from
  section 5a. Edits to `plan.json` or `tasks/*.md` are dropped, and the posted answer says
  that task changes need a re-plan. Changing tasks is a re-plan, not a session edit.
- **Choosing the path by run origin.** Only the `plan` step's own run of `epic-plan` uses
  `publish_for_gate`: `WORKFLOW_NAME` is `epic-plan`, the step is `plan`, and the run is
  not ad-hoc (`RUN_KIND` is empty). Every other run uses the session path, so a session on
  a held gate never fails on the missing `<epicPlan>`.
- **No docs commit without an edit.** When `architecture.md` matches the docs branch, the
  publish does nothing. The docs branch fast-forwards from the remote, so a republish of an
  unchanged tree adds no commit.
- **No checkout, no push.** The agent is told the engine publishes the docs. The deny
  list blocks `git checkout`, `git switch` and `git push` during an agent run, and the
  session's branch is checked before the PR is opened, so a branch switch fails early.
  An epic-docs-only change set creates no commit and no PR.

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
4. **`run`** (script) runs the tasks themselves, one after the other, in this
   process (see Autonomous mode).

The engine owns the region between `<!-- nebuko:dashboard:start -->` and
`<!-- nebuko:dashboard:end -->`. Text outside the markers is never changed.
The region holds the hidden `EPIC_STATE` JSON and the table rendered from it.

## Rules `apply` enforces

- IDs are stable and never reused, including after a `drop`.
- `done` needs an `evidence` link.
- A task is removed only by `drop`, and `drop` needs a reason.
- States are limited to `todo`, `in_progress`, `gated`, `blocked`, `done` and `diverged`.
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
- **`run`** (last step of `epic`, `epic/loop.py`) is a sequential in-process
  orchestrator and does nothing unless `epic.autonomous: true` is set in
  `.nebuko/nebuko.yaml`. When enabled it walks `EPIC_STATE.tasks` in list order,
  picks the first task that is `todo` (or `gated` / an interrupted
  `in_progress`) whose dependencies are **merged**, claims it (`in_progress`, one
  more `attempts`, one more `counters.child_runs`), and runs `epic-task` **in this
  process** against the task's issue. A task whose dependencies are not merged
  yet is scanned past, so an independent task listed after it still runs; the
  wait only stops the loop once nothing else can run, and the merge-wake
  (below) re-runs the epic when the dependency's PR lands. Then it records the
  summary and moves on to the next task. Nothing is dispatched: no
  `repository_dispatch`, no broker `/dispatch`, and no agent posts a `/nebuko`
  command. Membership is by construction — only tasks in the validated
  `EPIC_STATE.tasks` list ever run.
- **Context isolation.** Each task gets a fresh adapter bound to
  `TARGET_ISSUE=<task issue>`, a fresh engine per step and a reset environment,
  so the agent starts with a clean context plus the epic block
  (`{{ epic_context }}`: epic link, task ID, approved plan link, dependency
  refs). The task's own `WORKFLOW_STATE` lives on the task issue; the epic keeps
  only the summary (state, evidence, attempts).
- **Resume.** A later `/nebuko run workflow --name epic` picks up a `gated` or
  interrupted task instead of restarting it: the child is re-run from its own
  state on the task issue, at the step it stopped on (`/nebuko resume` for a
  hold, `--step <name>` otherwise).
- **Outcomes.** approved and merged → `done` (evidence is the child's PR when it
  opened one); a hold → `gated`; a failure below the caps → retried in the loop;
  a mechanical failure (token expiry, step cap, recoverable finalize, crash) →
  retried in the loop up to `max_attempts_per_task`.
- **Stops.** The loop ends on a human gate, `max_attempts_per_task`,
  `max_review_rounds` rejects, `max_child_runs` / `max_agent_turns` /
  `max_cost_usd` (via `reached()`), a dependency that is not merged, or
  `halted`. A budget stop posts **one** notice carrying the totals and setting
  `EpicState.limit_notified`; a later run at the same limit stays silent. A
  blocked task reuses the blocked ping and the `EpicState.pinged` dedupe. A
  dependency wait needs no human action: its notice says the engine re-runs the
  epic when the PR merges.
- **Dependency gating is merge-only.** `_dependency_done` reads
  `collect_status`: a dependent starts when its dependency's tracked PR reports
  `merged`, never on the dashboard's `done` alone (a row turns `done` on child
  approval, which may precede the merge).
- **Limits** (`epic:` in `.nebuko/nebuko.yaml`): `max_attempts_per_task` (5) and
  `max_review_rounds` (4) bound one task; `max_child_runs` (20),
  `max_agent_turns` (400) and the optional `max_cost_usd` (none) bound the whole
  epic. Each finished child folds its totals into `EpicState.counters`: agent
  turns are the child thread's `bot-agent-` markers `// 2` (the circuit-breaker
  rule), and cost sums the `StateMetrics.cost` recorded in the child's history
  entries, so unmeasured spend stays 0 and is never estimated. `max_concurrent`
  is kept for state compatibility only: the loop is strictly sequential.
- **Stop.** `/nebuko stop` (human-only) sets `EpicState.halted`, so no further
  task is dispatched; a child already running finishes its step, because the
  loop is sequential and the flag only blocks the *next* dispatch. It is
  epic-only: a target without a dashboard region is refused. A non-terminal
  `/nebuko stop` posted by a bot is ignored.
- **Resume.** `/nebuko resume --personal` on a halted epic (or one whose budget
  notice was posted) clears `halted` and `limit_notified`; the counters are
  kept, because raising a limit means editing `epic:`. Run
  `/nebuko run workflow --name epic` afterwards to dispatch again.

Not yet wired: parallel execution (out of scope for #1607; the only case in
which a broker `/dispatch` becomes relevant again).

## Merge wake

`.github/workflows/nebuko-epic-merge-wake.yaml` runs on `pull_request: [closed]`
with a `merged == true` guard. It runs `epic/wake.py`, which resolves the open
dashboard tracking the merged PR — a row matching the PR ref directly, or the
task issue the PR closes (`Closes #N`) — and posts one `repository_dispatch` of
type `nebuko-run` with `wake: "epic"`, the same payload shape as the safety net.
The existing per-epic `concurrency:` group in `nebuko-workflow.yaml` serialises
that run against a running epic. A PR no epic tracks wakes nothing. No comment
and no `/nebuko` command is involved: the human only approves the plan and
merges PRs.

## Safety net

`.github/workflows/nebuko-epic-safety-net.yaml` is an opt-in cron (repository
variables `NEBUKO_EPIC_CRON_ENABLED=true`, `NEBUKO_EPIC_ISSUE`, optional
`NEBUKO_EPIC_REPO`) that dispatches an ordinary `/nebuko run workflow --name
epic` for the epic issue; it never runs the engine on schedule (ADR-0017 Guard
3). With the in-process loop it is the recovery path for an epic job that was
cut short: a later epic run resumes the task that was in flight.

## Limits

- **Single repo only** until #1407 lands. The broker token covers only the
  calling repo, so `collect` cannot read other repos and proposals cannot be
  written to them. Refs in other repos report `unavailable`.
- **Project repo only for `epic-plan` (v1).** A task whose `repo` is another
  repo is not created. It becomes a text proposal in the step output, and its
  dashboard row has ref `<repo> (proposal)`. `collect` does not read proposal
  rows.
- **Autonomy is opt-in and incomplete.** `epic` ends with the in-process `run`
  loop that executes one task at a time only when `epic.autonomous` is true; a
  task's claim is a write plus read-back, and the loop is strictly sequential.
  Interrupting the epic job is recoverable (a later epic run resumes), and
  `/nebuko stop` plus `/nebuko resume --personal` halt and lift the loop.
  Agent turns and cost are recorded per child, so every budget in `epic:` can
  stop the loop.
- **No integration branch.** Child PRs do not target `epic/<N>` and there is no
  final review PR. Both are phase 3.
- **Thread noise.** Each script step posts a start notice and a completion
  comment, so one sync adds about four bot comments. A quiet mode for script
  steps is a follow-up.
- **Trigger.** Start with a manual or cron run. Event-driven sync is a follow-up;
  only a merged child PR wakes the epic (see Merge wake).
- **Python on PATH.** `collect` and `apply` run `python -m nebuko.engine.lib.epic.*`
  in the checkout, so the Python on the runner must have nebuko installed.
- **Bot comments can trigger runs.** Proposals must not contain `@@<agent>` or
  `/nebuko` text. The `epic-tracking` skill forbids both.

## Running a workflow against another issue (`target_issue`)

Phase 2 used to dispatch each child as its own run. The epic now runs its
tasks itself, one after the other, inside one run (#1607). That needed the
engine to run a workflow against an issue other than the one that triggered the
run. This section is the spike finding plus the mechanism that landed.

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
  start notices and the circuit breaker name N.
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

### The sequential loop stage (landed in #1607)

The `epic` workflow's last step, `run` (`epic/loop.py`):

1. Read `EPIC_STATE.tasks` on E and pick the first task that is `todo`, `gated`
   or an interrupted `in_progress` whose dependencies are `done`/merged.
2. Claim it on E (`in_progress`, one more attempt and child run).
3. Run `epic-task` **in-process** as a fresh session (fresh adapter + engine, env
   reset, `target_issue=N`) so its state store points at N, exactly like a human
   `/nebuko run workflow` on N.
4. Record the summary on E (`done` / `gated` / `blocked` / retry) and continue.

Exit on a human gate, the attempt or review cap, a budget limit, an unmerged
dependency or a halted epic. A budget stop posts one notice with the totals
(deduped by `EpicState.limit_notified`); a blocked task keeps the `pinged`
dedupe. A `gated`/interrupted task found at resume is re-run from its own state
on N.

### Out of scope here

- Cross-repo children (needs token access to that repo; no broker work).
- Parallel execution; the only case in which a broker `/dispatch` returns.
- An integration branch and a final review PR (phase 3).

### Files

- `src/nebuko/adapters/github.py`, `src/nebuko/adapters/local.py`
- `src/nebuko/engine/lib/run_context.py`
- `src/nebuko/engine/lib/workflow_state/sub_domains/child_issue_ref/`
- `src/nebuko/engine/run_loop.py`

## Files

- `src/nebuko/engine/lib/epic/`: `state.py`, `region.py`, `ops.py`, `collect.py`,
  `apply.py`, `target.py`, `plan.py`, `issues.py`, `create_issues.py`,
  `init_dashboard.py`, `limits.py`, `loop.py`, `wake.py`
- `src/nebuko/engine/lib/plan_artifact.py` (`epic_plan` validator)
- `defaults/workflows/epic.yaml`
- `defaults/workflows/epic-plan.yaml`
- `defaults/workflows/epic-task.yaml`
- `defaults/skills/epic-tracking.md`

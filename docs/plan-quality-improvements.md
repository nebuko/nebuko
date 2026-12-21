# Catching integration bugs before the gate: related work, lifecycle checks and plan critique

## Summary

Most serious bugs in recent Nebuko plans appeared where pieces of work meet: between
issues, between runs, and between engine phases. The architect missed them because each run
starts without memory of earlier issues and can't read the code. A human review caught them
by checking each plan against the code. This document proposes four changes that make that
review part of the flow:

1. **Related work** becomes a required section of the context report.
2. **A lifecycle check** becomes a required section of the planning artifact.
3. **An engine pitfalls document** records known traps, and gate feedback adds to it.
4. **A plan critique step** runs in a fresh agent, with read access, before each plan gate.

The goal is fewer gate rejections, fewer approved plans that are wrong, and less human
review effort per issue.

## Why

### What happened

The epic-artifacts work (#1615 to #1621) and its first real use (#1627) produced these
findings. A human-side review caught all of them by reading the code. Neither the Nebuko
architect nor the review agent caught any of them.

| Issue | Bug | Where it sat | Caught at |
|---|---|---|---|
| #1615 | The epic number was read from `ISSUE_NUMBER`, which isn't set in the engine step | Environment between workflow steps | Code review (the review agent had approved) |
| #1616 | `publish.json` lived in the runner and was gone in the next run | Between runs | Plan gate |
| #1617 | A gate on a script step: rejection feedback is lost and no approval notice is sent | Gate mechanics | Plan gate |
| #1617 | A failed publish could still be approved past | Phase order: the gate is saved before the PR step | Plan gate |
| #1619 | The contract never reached the heading the review rule looks for | Between #1616's code and #1618's prompt | Plan gate |
| #1619 | Two hand-written copies of the plan, in the comment and in the files | Between a comment and files | Plan gate |
| #1621 | A re-plan overwrote suggestions the human had applied | Between runs, and the docs branch | Code review (the review agent had approved) |
| #1627 | A session run during a held gate replaced the plan's recorded output | Saved state | Live run |
| #1627 | `apply` read only part 1 of a split comment, so the epic loop never ran | Between comments | Live run |
| #1648 | The fix was planned only for `epic/`, but the general input resolver had the same bug | Engine-wide reader | Plan gate |
| #1649 | Ad-hoc runs detected by an empty step, which the backfill always fills | Environment set before the agent runs | Plan gate |
| #1650 | A session publish would delete `plan.json` and the task files on the docs branch | Between the checkout and the docs branch | Plan gate |
| #1650 | A session on a held gate would take the `epic-plan` publish path and block `create_issues` | Run origin versus workflow name | Plan gate |

None of these was a bug inside a single function. Each one only shows when you know how
another issue, another run or another engine phase behaves.

### Why the architect missed them

Four reasons, from most to least important.

1. **No memory across issues.** Each run starts with the issue body and the context
   report. The reviewer who caught the bugs had read #1616's code, #1649's code and the
   #1627 incident. The architect hadn't. Its plans often say "Not examined" or
   "Not verified" on exactly the parts that later broke.
2. **No read access.** The architect's tools are `think`, `finalize`, `complexity_review`,
   `fetch_comment_bodies` and `write_epic_doc`. It can't open a file, so it depends on the
   context agent, which answers the questions it was asked and doesn't look for
   interactions.
3. **It checks its own work.** A plan written and checked in one context is checked for
   consistency with itself, not against the code and other work. A pre-mortem ("what
   breaks?") finds different things than "plan this".
4. **The model.** On #1650 the architect ran Sonnet and the context agent ran Haiku. A
   stronger model helps, but without the facts from points 1 and 2 it wouldn't have caught
   these bugs either.

### What it costs today

- Most issues needed at least one rejected plan, and several needed two.
- The human reviewer had to read the code at almost every gate.
- Two bugs reached merge-ready code with the review agent's approval, and two more surfaced
  only in a live run.

## Proposed changes

### 1. Related work in the context report

**Where:** `defaults/skills/context-research.md`. It already mentions `gh issue list` and
`gh pr list` "to find related items", but that is optional and doesn't say what to look for.

**Change:** add a required report section, **Related work**, built from four searches:

1. **Same files, recently merged:** `git log --since=30.days -- <files the request names>`,
   with each commit linked to its PR or issue.
2. **Same files, still open:** open PRs that touch those files, as a conflict or ordering
   risk.
3. **Same area by keyword:** open and in-progress issues that mention the symbols or folders
   involved (for example `.nebuko/epics`, `step_outputs`).
4. **Gate feedback on those issues:** the reject and approve-with-feedback comments, where
   pitfalls are already written in plain text.

**Output:** a table of at most 10 rows, with the issue or PR, its status, why it matters and
the pitfall it records.

**What it would have caught:**
- **#1650:** #1616's `_mirror` (search 1) and the #1649 dependency (search 2).
- **#1648:** the general input resolver, by keyword `comment_id`.

### 2. Lifecycle check in the planning artifact

**Where:** `defaults/skills/planning.md`, next to the `## Coverage` section it already
requires.

**Change:** a required `## Lifecycle check` section. For each change in `## Decision`, the
plan answers:

| Question | Bugs it targets |
|---|---|
| Which run executes it, and what survives to the next run? Only committed and pushed files, the issue's state and its comments survive. | #1616, #1617, #1621 |
| Where does it sit in the phase order: validate, then state (the gate is saved), then `_pr_finalize`, then the comment is posted? | #1617, #1619 |
| Which environment variables and state fields does it read, and who sets them? | #1615, #1649 |
| Who else reads or writes the same file, record or comment? | #1619, #1627, #1648 |
| Which config layers must change: defaults, `.nebuko/agents` and the personal layer? | #1621 |

As with claims today, any answer the architect couldn't verify goes to `## Questions` with a
default. Nothing unverified goes into `## Decision`.

### 3. Engine pitfalls document

**Where:** a new `docs/engine-pitfalls.md`. The context agent always includes it in its
report, and the planner must check the plan against it.

**Seed content:**

1. A gate approval starts a fresh run with a fresh checkout. Only committed and pushed files,
   the issue's state and its comments survive.
2. Phase order: validate, then state (the gate is saved), then `_pr_finalize`, then the
   comment is posted. The gate is armed before any publish, and the comment goes out after it.
3. `_agent_env` backfills `WORKFLOW_NAME` and `WORKFLOW_STEP` from the saved state, so an
   ad-hoc run inherits the held step.
4. The engine step has `TARGET_NUMBER`, not `ISSUE_NUMBER`. Read it through `run_context`.
5. Long answers are split into several comments. Every reader of a recorded comment must
   join the parts (#1648).
6. `.nebuko/epics/` is kept off the run branch. The docs live only on `epic/<n>-docs`, a
   checkout from `main` doesn't have them, and a publish mirrors the folder, deleting
   whatever is missing.
7. Single source: `plan.json`, `tasks/*.md`, section 6 and `contract.md` are generated from
   `<epicPlan>` and `architecture.md`. Never hand-write them.
8. A script step can't hold a gate. The approval notice is only sent after agent runs, and
   rejecting with feedback re-runs the gated step.
9. The personal agent config overrides the defaults, so a new tool must also be granted
   there.
10. Single-job lane: `$GITHUB_ENV` carries over between steps, the credential expires after
    about 33 minutes, and runs stop at a step cap.
11. The architect can't read files. It depends on the context agent.
12. Test failures reported from the dev's sandbox aren't reliable. Trust the engine's
    `run_tests` step.

**How it grows:** when a gate is rejected, or a review requests changes, for a reason that
isn't specific to the issue, the run's final report proposes one new line for this document.
A human approves it like any other doc change. The document stays short: each entry is one
sentence with an issue reference.

### 4. Plan critique step

**Where:** a new `critic` role, or a review mode, wired between `plan` and the human gate in
the planning workflows (`default`, `epic-plan`).

**How it works:**

- **Input:** the plan, the requirements ledger, the pitfalls document and read access to the
  repo. It does not see the architect's reasoning.
- **Task:** a pre-mortem. "Assume this plan was implemented and failed. What broke, at the
  edges with other runs, other issues and engine phases?" For each finding it gives evidence
  (file and line, or issue number), or marks it `speculative`. At most 5 findings.
- **One round:** the architect answers each finding as fixed, declined (with the reason) or
  moved to `## Questions`. Then the gate opens. The gate comment lists the declined
  findings, so the human sees them.
- **A different agent run, not the architect reviewing itself.** A different model helps,
  but fresh context and read access matter more.

### Supporting changes

- **Read-only tools for the architect while planning,** so it can verify its own claims
  instead of passing "dev step 0 must confirm" to the implementation.
- **A stronger model for the context agent on engine work,** for example Sonnet for
  judging relevance. Haiku is fine for the mechanical searches.

## How the flow changes

Before:

```mermaid
flowchart LR
  A[analyze] --> C[context] --> P[plan] --> G{human gate}
  G -- reject with feedback --> P
  G -- approve --> I[implement] --> R[review]
```

After:

```mermaid
flowchart LR
  A[analyze] --> C["context<br/>+ related work<br/>+ pitfalls"]
  C --> P["plan<br/>+ lifecycle check"]
  P --> K["critique<br/>(fresh agent, read access)"]
  K --> P2["revise<br/>(one round)"]
  P2 --> G{human gate}
  G -- reject with feedback --> P
  G -- approve --> I[implement] --> R[review]
  G -. "lifecycle reason" .-> D[(engine-pitfalls.md)]
  D -. read by .-> C
```

**What changes for the human:**

- **At the gate,** the plan arrives already checked against the code and against related
  work, with the critic's declined findings listed.
- **Fewer review rounds:** findings that needed a rejected plan today get fixed before the
  gate.
- **Feedback compounds:** a reason given once at a gate becomes a pitfalls line that future
  plans are checked against.

## Costs and risks

| Risk | Mitigation |
|---|---|
| More tokens per issue (one critique run, larger context reports) | Run the critique on `epic-plan` and high-complexity plans first. Cap related work at 10 rows and findings at 5. |
| Noise: generic findings ("add error handling") | Require evidence for each finding, or the `speculative` label. Declined findings are visible, so weak critiques are easy to spot. |
| Critique and revision never converge | Exactly one round, then the gate. |
| The pitfalls document goes stale or grows too long | One sentence per entry with an issue reference. Remove entries when the engine change makes them obsolete. Additions go through human review. |
| The lifecycle check becomes a form filled with boilerplate | The critic checks it first. An answer without a file, phase or issue reference counts as unverified. |

## Rollout

1. **Pitfalls document and related work.** Docs and skill changes only, so the cheapest and
   available immediately.
2. **Lifecycle check** in `planning.md`, enforced like `## Coverage`.
3. **Read-only tools** for the architect during planning steps.
4. **Critique step,** on `epic-plan` first, then `default` for high-complexity issues.

## How to measure

Track these per issue, before and after:

- plan gate rejections;
- the share of rejections whose reason is in the pitfalls document, or would have been;
- bugs found after the review agent approved (code review or live run);
- human review time per issue, roughly.

Two targets: no rejection should repeat a reason already in the pitfalls document, and the
review agent should not approve a plan with an open lifecycle question.

## Open questions

- Should the critic be a new role, or a mode of the review agent with a planning prompt?
- Should the critique run only on `epic-plan` and high-complexity plans, or everywhere?
- Who approves additions to the pitfalls document: the human at the gate, or a separate
  review?

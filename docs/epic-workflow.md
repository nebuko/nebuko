# Epic workflow

The `epic` workflow turns a GitHub issue into an epic manager. The epic issue
tracks several issues and PRs and keeps a dashboard of their state in its body.

Run it manually, or on a schedule: `/nebuko run workflow epic --personal`. The
epic is the triggering issue. Changes in other repos do not wake it up.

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

## Limits

- **Single repo only** until #1407 lands. The broker token covers only the
  calling repo, so `collect` cannot read other repos and proposals cannot be
  written to them. Refs in other repos report `unavailable`.
- **Thread noise.** Each script step posts a start notice and a completion
  comment, so one sync adds about four bot comments. A quiet mode for script
  steps is a follow-up.
- **Trigger.** Start with a manual or cron run. Event-driven sync is a follow-up.
- **Python on PATH.** `collect` and `apply` run `python -m nebuko.engine.lib.epic.*`
  in the checkout, so the Python on the runner must have nebuko installed.
- **Bot comments can trigger runs.** Proposals must not contain `@@<agent>` or
  `/nebuko` text. The `epic-tracking` skill forbids both.

## Files

- `src/nebuko/engine/lib/epic/`: `state.py`, `region.py`, `ops.py`, `collect.py`,
  `apply.py`, `target.py`
- `defaults/workflows/epic.yaml`
- `defaults/skills/epic-tracking.md`

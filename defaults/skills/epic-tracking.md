---
description: "Epic tracking: emit validated dashboard ops (add, set, note, drop) against the epic's EPIC_STATE from the engine-collected status."
---

# Epic Tracking Skill

You maintain the dashboard of one epic issue. You never write the table. You emit a list of ops in `dashboard_ops`, and the engine's `apply` step validates and writes them. `apply` writes nothing unless every op passes, so a bad op costs one retry.

## Inputs

- `collect` output: the status of every tracked ref (`kind`, `status`, `tracked`).
- The current `EPIC_STATE` dashboard rows in the epic body.

Trust `collect` over the thread. Do not infer that work is done from a comment.

## Op contract

`dashboard_ops` is one JSON list. Each op has `op` and `id`:

```json
[
  {"op": "add",  "id": "T7", "ref": "owner/repo#1502", "title": "Broker retry"},
  {"op": "set",  "id": "T3", "state": "done", "evidence": "owner/repo#1491"},
  {"op": "note", "id": "T5", "text": "diverged: scope moved to broker"},
  {"op": "drop", "id": "T2", "reason": "superseded by T7"}
]
```

- `add`: `id`, `ref` (`owner/repo#N`), `title`. Optional `state` (default `todo`), `evidence`, `next`.
- `set`: `id` plus at least one of `state`, `evidence`, `next`.
- `note`: `id`, `text`. Records a fact; it does not change the state.
- `drop`: `id`, `reason`. The only way to remove a row.
- No other fields are allowed.

## ID rules

- IDs are stable. Never rename or renumber a task.
- IDs are never reused, even after a `drop`. A new task takes the next unused ID.
- An `add` with an ID that exists or was dropped is rejected.

## States

Only these values are allowed: `todo`, `in_progress`, `blocked`, `done`, `diverged`.

- `done` needs `evidence` (the merged PR or closed issue), either in this op or already on the row.
- `diverged` means the scope moved. Pair it with a `note` that says how.
- `drop` is for superseded or cancelled work. Give the reason.

## Mentions and commands

Proposals and notes are posted in the epic thread. Never write `@@<agent>` or `/nebuko` in any text, because it would start another run. Write `owner/repo#N` links instead of mentions.

## Output

- `dashboard_ops`: the JSON list. Emit `[]` when nothing changed.
- `proposals` (optional): issues to create or edit in other repos, as plain text. Nothing is written outside the epic in v1. Dashboard rows whose ref ends in `(proposal)` are text proposals and are not collected.
- `headline`: one line that says what changed.

If `apply` rejected your previous ops, the errors are in your context. Correct the ops; do not repeat them unchanged.

---
description: "Emit the <planWorkflow> block on the gated plan step for an approved multi-step plan sharing one PR, so the engine can scaffold a per-step workflow."
---

## Plan Orchestration Mode (dynamic plan workflow)

For an approved plan of **2+ sequential steps sharing a single PR**, emit a `<planWorkflow>` block so the engine scaffolds a branch-mounted workflow; each step then runs its own @@dev round with review in the same PR.

**On the gated `plan` step** (the planning turn after @@context), write the block in the `plan_workflow` section, after the planning artifact. It is part of the single planning artifact, not a second artifact. `finalize` is refused until the `plan_workflow` section holds a valid block; the error names the problem, so fix it and call `finalize` again on the same turn. Use this shape:
```
<planWorkflow>
{
  "issue": N,
  "steps": [
    {
      "title": "...",
      "instructions": "...",
      "complexity": "medium",
      "model": null
    }
  ]
}
</planWorkflow>
```
One entry per step, in execution order. Keep the JSON readable (one field per line, pretty-printed): the human approves the steps from the gated comment, where GitHub hides the `<planWorkflow>` tag but shows its JSON. `instructions` must be detailed and self-contained (@@dev scaffolds skill files from this text alone). `complexity` is `low`/`medium`/`high`; `model` is `null` unless a specific model is required. A `steps` list must not be empty. Then call `finalize(turn_outcome={appreciation:'approved', complexity:…})` on the same turn.

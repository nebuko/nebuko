---
description: "Emit the <planWorkflow> block on the gated plan step for an approved multi-step plan sharing one PR, so the engine can scaffold a per-step workflow."
---

## Plan Orchestration Mode (dynamic plan workflow)

For an approved plan of **2+ sequential steps sharing a single PR**, emit a `<planWorkflow>` block so the engine scaffolds a branch-mounted workflow; each step then runs its own @@dev round with review in the same PR.

**On the gated `plan` step** (the planning turn after @@context), write the block in the `plan_workflow` section, after the planning artifact. It is part of the single planning artifact, not a second artifact. A plan without a valid block is rejected after approval and sent back to `plan` with the reason, so add it in the same turn. Use this shape:
```
<planWorkflow>
{"issue": N, "steps": [{"title": "...", "instructions": "...", "complexity": "medium", "model": null}, ...]}
</planWorkflow>
```
One entry per step, in execution order. `instructions` must be detailed and self-contained (@@dev scaffolds skill files from this text alone). `complexity` is `low`/`medium`/`high`; `model` is `null` unless a specific model is required. Then call `finalize(turn_outcome={appreciation:'approved', complexity:…})` on the same turn.

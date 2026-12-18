# Epic document format: why and what each section is for

## Why we move to this format

Today the epic plan is one `<epicPlan>` JSON blob in a comment, and each child issue body is a small unit with no epic context. Two problems follow:

1. **Unreadable for humans.** Nobody can review a JSON blob and judge whether the plan is right.
2. **No shared context.** A child run sees its own task only. It cannot check its work against the epic's decisions or interfaces.

The fix is one markdown document per epic, kept on a never-merged epic branch + PR (see `epic-artifacts-plan.md`). It is:

- **Referenceable by URL**, so child issues and prompts can inject it as main context.
- **Reviewable and amendable** in the PR (comments, `suggestion` blocks).
- **Checkable**: requirement IDs (R/K/NG/Q) link goals to tasks, tests and code, so review can verify coverage and contract compliance.
- **Machine-friendly**: each part is a `<!-- nebuko:section -->`, so the engine can verify presence and extract parts per child.

## Prior art this draws on

The structure is a blend of common design-doc practices, not a single standard:

- **Design docs / RFCs** (Google design docs, Rust RFCs, Python PEPs): context, goals/non-goals, alternatives, risks, open questions.
- **ADR / MADR** (Architecture Decision Records): decision + alternatives considered + consequences; a change log instead of silent rewrites.
- **arc42 / C4**: separate architecture details (infra, data, network, diagram) from the decision.
- **Requirements traceability**: stable IDs, mapped to tasks and to verification.

## Sections

| # | Section | Purpose | Benefit |
|---|---|---|---|
| 0 | **Header**: status, epic #, approved SHA, last update | Say which version of the doc is current and approved. | Readers and children know if they read the approved text. A changed SHA flags a post-approval edit. |
| 1 | **Context**: problem, current state, trigger | Explain why the epic exists. | A new reader or a child run understands the need without the thread. |
| 2 | **Goals / non-goals / requirements** (R/K/NG/Q ledger) | Fix scope with stable IDs: R requirement, K constraint, NG non-goal, Q quality goal. | Scope creep is visible. Every later section can cite IDs. |
| 3 | **Decision**: chosen approach, product + architecture impact | State what we do and its impact. | One place to validate the direction at the gate. |
| 3.1 | **Alternatives considered** (table, verdict) | Record rejected options and why. | Avoids re-debating. Shows the choice was weighed. |
| 4 | **Architecture details**: infra, data, network, external deps, diagram | Describe the target system shape. | Impact on the technical architecture is validated before any code. |
| 5a | **Interface contract**: signatures, schemas, APIs, and one `A→B:` line per `depends_on` edge | The exact interfaces to build, and what each dependent task consumes from its prerequisite (file path and format, signature, env var or CLI flag). | Children implement the same contract. Review checks the diff against it. |
| 5b | **Change map**: Repo / Module / Change / What / Why (R-ids) | Where each change lands and which requirement it serves. | Scope per repo and module is clear. Every change traces to a requirement. |
| 6 | **Implementation plan** (generated from `plan.json`) | Tasks with R-ids and acceptance criteria. | Rendered from the JSON, so doc and engine input cannot drift. Humans review markdown, not JSON. |
| 7 | **Verification**: requirement → test/check | Say how each requirement is proven. | Gaps (a requirement with no check) are visible at review time. |
| 8 | **Risks, migration, backward compatibility**, with four `###` headings: `Secrets`, `Network and external services`, `Cost and limits`, `Failure modes` | List what could break and how we roll out, and cover each concern. `None, because …` is a valid body. | Surfaces breaking changes and rollout order before work starts. Each concern is addressed before work starts. |
| 9 | **Open questions** (with a default answer) | Track unknowns without blocking. | Work proceeds on the default. Once answered, the item moves to section 3 or 10. |
| 10 | **Change log**: post-approval amendments, affected tasks | Record every change after approval. | Children and reviewers see what moved and which tasks it touches. Useful for later debugging. |

## Rules

- Section 6 is generated from `plan.json`. Never hand-edit it.
- Every `depends_on` pair in the epic plan has an `A→B:` (or `A->B:`) line in section 5a, naming what B consumes from A. The validator checks presence only.
- Section 8 has the four `###` headings (`Secrets`, `Network and external services`, `Cost and limits`, `Failure modes`), each with a non-empty body. Headings match case-insensitively.
- Requirement IDs are stable. Never renumber them. Retire an ID instead.
- After approval, change the doc only through a change-log entry (section 10).
- Each child receives sections 0–3 and 5a plus its own task. The whole document stays available by URL.

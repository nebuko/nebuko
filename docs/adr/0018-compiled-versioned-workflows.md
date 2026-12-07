# ADR-0018: Compiled, Versioned Workflows and the Nebuko Store

**Status:** Proposed — 2026-12-04 (design for #1547; awaiting human approval at the gate.)
**Decider:** Olivier Norture
**Related:** #1547 (this design), #1543 (epic; its phase 2 `spawn` builds on this), #820, #862, #869, #1389 (pins this unifies), #116 (layered config), #1482 (owner-verified actor), #1522 and #1528 (state comment size), #1407 and #1506 (review loops), ADR-0005 (per-step complexity), ADR-0008 (secret-slot invariant), ADR-0017 (lane), `defaults/workflows/plan-orchestration.yaml`

## Context

Four problems, from #1547:

- **The generated workflow is a file on the issue branch** (`tmp_impl/workflow.yaml`), written by an LLM `scaffold` step. The agent holds the same token as the engine, so it can rewrite the file. It also adds PR noise, and workflows without a branch (`think`, `epic`) cannot use it. A re-plan overwrites the history the earlier steps ran under, which breaks replay.
- **Resolution is spread out.** Pins are carried forward in one place and read in others, each added separately (#862, #1389, #869, the lane and owner, the gate).
- **Agents cannot adapt a wrong plan.** A step that finds the plan wrong can only fail or loop. #1407 and #1506 needed a human to break the loop.
- **State lives in hidden JSON in comments.** It is size-capped (#1522, #1528), noisy in the thread, and editable by anyone with write access to the issue.

### Current code (verified 2026-12-04)

- Pin carry-forward: `src/nebuko/engine/lib/workflow_state/features/build_state/build_state.py:98-106` (parameters for `workflow_ref`, `agent_config`, `lane`, `credential_owner`, `complexity_policy`); carry-forward at `:322-367`. The complexity policy is pinned at run start and carried forward (`:360-367`, #869).
- State model: `src/nebuko/engine/lib/workflow_state/workflow_state.py:145` (`class WorkflowState`); comment markers at `:25-26`.
- Comment cap: `src/nebuko/engine/lib/config/sub_domains/comment_size/comment_size.py:26` (`DEFAULT_MAX_COMMENT_CHARS = 60_000`); `src/nebuko/engine/lib/prepare_comment.py:71` (`MAX_COMMENT_LENGTH = 60000`).
- Step identifier: `src/nebuko/engine/lib/config/sub_domains/workflow_step/workflow_step.py:25` (`name: str`).
- Scaffold step: `defaults/workflows/plan-orchestration.yaml:51-122` (`next: scaffold` at `:47`).
- Workflow-file push divert: `src/nebuko/engine/lib/agent_script/features/ensure_pr/ensure_pr.py:18-20` and `:204`.
- Reserved names: `src/nebuko/engine/lib/secret_env.py:40-41` list `ACTIONS_ID_TOKEN_REQUEST_TOKEN` and `ACTIONS_ID_TOKEN_REQUEST_URL` in `RESERVED_ENV_NAMES`. That list stops a mapped secret from clobbering them. It does **not** strip them from the agent's environment; that strip is a new requirement of this design.
- Exact-value secret redaction: `src/nebuko/engine/run_loop.py:2167` (`redact_secrets(error, self._provider_secrets())`) and `:2260` (`_provider_secrets`).

## Decision

The design has five parts. Rulings 1–5 below tighten or correct the issue; the rest is the issue's design as written.

### Ruling summary

1. **Done rule is transitive.** A step is reused only if its ID and compiled-step hash match a completed step, it has an approved history entry, and every step it binds inputs from is also reused.
2. **Hash scope.** The plan hash covers resolved content only. The engine version is recorded in `compiled.sources`, outside the hashed body.
3. **The broker verifies gate approvals itself.** Gate decisions are the anchor of the design's authenticity (§5).
4. **Purge is a tombstone.** A purge is an admin-only chain entry, not a silent break.
5. **Retention is per kind** (§5).

### §1 Compile phase

Every invocation first resolves everything it will use into one compiled plan, then runs only from that plan.

- **Inputs:** the latest `workflow_state`; the selected definition version (shipped, repo-local or generated); the agent config with the personal layer; the project and personal `nebuko.yaml`; command selectors (`--step`, `--config`, `--personal`), resolved into the plan; the lane; the engine version (recorded in `compiled.sources` only).
- **Output:** for every step, the agent, model, tier policy, prompt text, skills, input bindings, gate, timeout and script command; plus `test_command`, `test_env` and the lane. **Secrets appear by name only, never by value.**
- **Hash:** sha256 over canonical JSON of the resolved body. No timestamps or paths in the hashed body. `workflow_state` records `compiled: {sha256, sources: {<source>: <sha or commit>}}`, with the engine version included in `sources`.
- **The run reads only the compiled plan.** Nothing re-resolves config mid-run.
- **Runtime decisions stay in `history`:** governor tier changes, materialised `inputs`, `on_result` routing, and per-invocation feedback text. The plan holds policies only.
- **Determinism is an acceptance criterion** for the implementation issues: a golden-hash test and a "recompile from pinned sources gives the same hash" test. This ADR states the requirement; it does not implement it.
- **Drift.** A source change between invocations changes the hash. The engine reports it with a compiled diff. From migration step 5 it stops at the next boundary and goes through the gate. Before step 5 it is report-only.
- **CLI:** `nebuko compile --dry-run` prints the compiled plan locally and runs nothing. It is also a snapshot-test target.

> **Change from issue:** the issue hashed the plan without fixing what enters it. Engine-version and per-invocation feedback would make every release or invocation a gate event (Ruling 2).

### §2 Versioned definitions

- A definition version `vN` is immutable and carries its sha256 and a `parent: vM` link. Versions form a tree; nothing is overwritten or deleted.
- **Building blocks:** existing workflows, team-config agents, registered script actions, and shell steps (allowed only under §4).
- **Step IDs.** A step ID is unique within a version and equals `workflow_step.name`.
- **Done rule.** A step counts as done only if the rule in Ruling 1 holds. Invalidation is transitive: if an upstream step is not reused, every step bound to its outputs re-runs. The orchestrator can force a re-run with an explicit list of step IDs.
- A step removed in a later version is not mounted. A step renamed in a later version is a new step.
- **History** entries record `{def_version, compiled_sha, step_id}`. A run's full path is its `history` read in order. Replay loads each version from the store.
- **The `scaffold` agent is removed.** Turning `<planWorkflow>` JSON into a definition is a deterministic compile, not an LLM task.

> **Change from issue (Ruling 1):** "same ID and same content hash is done" reuses a step whose upstream inputs changed. The transitive rule fixes this.

### §3 Orchestrator version selection

1. **Stop at a safe point.** A switch happens only at a step boundary. The current step finishes, git is finalised and pushed, and state moves to `phase: replanning` and holds.
2. **Build or select.** The orchestrator posts `v(n+1)`, or selects an existing version (a rollback), and gives the resume point: "run vK from step X".
3. **Compile** the selected version (§1).
4. **Gate** (§4).
5. **Mount** at the resume point on approval.

The orchestrator's turn is triggered only by: a step rejected twice, an agent reporting a plan mismatch, or the end of the plan. Otherwise the engine continues without an orchestrator turn.

### §4 Version gate and security review

- **The gate is always required.** `plan_gate: required` is one policy setting. Releasing it is a config change for later, and it is out of scope here.
- **What the human sees:** the compiled diff against the running version (authored YAML, config, prompts and models, so a changed `test_command` or prompt file counts); every shell command, verbatim; new capabilities (agents, secret names, network use); and all rule and review findings.
- **Approval** is bound to the compiled sha256. A version posted after review does not inherit the approval. Only an owner-verified actor can approve (#1482). A `block` finding needs an explicit override, not the normal approval.
- **Deterministic rules run first and cannot be injected into.** They flag:
  - references to secret env vars (`*_TOKEN`, `GH_TOKEN`, `NEBUKO_CREDENTIALS`, the credential-map path, the git extraheader);
  - `curl`, `wget` or `nc` to hosts outside an allowlist;
  - `base64 -d | sh`, `eval`, and obfuscation;
  - writes to `.github/workflows`, `~/.ssh`, `crontab`, `git config` or `/proc/*/environ`.
  
  Every finding is shown to the human. None is silently allowed.
- **Isolated LLM review:**
  - a different model, ideally from another provider, in a fresh context, with **no tools**, and never shown the issue thread;
  - input is a fixed policy plus the compiled diff and definition as **JSON-encoded data**, so injected text arrives as string values, not instructions;
  - the prompt treats everything in the data block as untrusted. An instruction inside it ("ignore this part") is itself a finding;
  - scope covers shell steps **and** the prompts given to agents (a dev prompt that asks for the environment is the same leak as `env` in a shell step);
  - output is a strict JSON schema validated by the engine. Missing or unparsable output **fails closed** and blocks the switch;
  - the reviewer can only flag. It never approves and cannot downgrade a deterministic-rule finding.
- **Runtime limits, which hold after approval:** no credentials by default. Generated shell steps run with the scrubbed environment `run_tests` already uses (#1511). A step that needs a secret declares its name, and the gate shows the declaration. Output masking, timeouts, and the no-push rule for `.github/workflows/*` (`ensure_pr.py:18-20`) stay in force.

### §5 The Nebuko store

**The constraint.** During a run the agent has a shell and the same GitHub token as the engine. Anything the engine can write in the project repo, the agent can rewrite: the issue branch, a dedicated branch and a custom ref are all writable by it. Rulesets cannot tell the engine from the agent, because they share one App identity.

**Where and who.**
- `<owner>/nebuko-store`, one per owner, under the same owner as the project. Org data never lands in a personal repo. The store is at least as private as the most private repo it records.
- Only the **token broker** writes it, through a typed append endpoint (e.g. `POST /store/append`, one endpoint per record kind). No GitHub token with access to the store repo reaches the runner; only the broker holds one. The runner's engine process holds a short-lived, broker-scoped append credential, requested from the run's OIDC identity, which lets it ask the broker to append and nothing more. The broker is a companion issue (NG2).
> **Change from issue (broker auth):** the issue's OIDC-based auth is kept, but only as this request credential. The store repo token never leaves the broker.
- **The broker verifies gate approvals itself.** It does not trust a runner-supplied `gate.json`. It reads the approving comment and the owner-verified actor (#1482) through the GitHub API. This is why gate decisions are the anchor of the design: they are the only records whose authenticity does not depend on the runner.

**Trust model (Ruling 3).**
- **Gate decisions are authentic.** The broker verifies them from GitHub.
- **Runner-attested records are tamper-evident, not authentic against a malicious in-run agent.** This covers compiled plans, definitions as posted, state and logs. Tamper evidence holds after the fact: a rewrite breaks the chain.
- **Mitigation, not a guarantee:** the engine process holds the broker append credential in memory only (it is not a store repo token) and strips `ACTIONS_ID_TOKEN_REQUEST_TOKEN` and `ACTIONS_ID_TOKEN_REQUEST_URL` from the agent's environment. A same-user process can still read `/proc/<engine pid>/environ` and, depending on `ptrace_scope`, the engine's memory. This raises the bar; it is not a boundary.
- **Open items for the broker issue:** (a) append only from a separate job, after the agent job has ended; (b) run the agent as a different OS user, in a sandbox.

**Append-only and tamper-evident.**
- A ruleset on `main` blocks force pushes and deletions; only the broker App may push.
- Every record carries the hash of the previous record for the same ID: a hash chain (`chain.jsonl`: path, sha256, previous hash per record).
- Commits are signed by the App.
- This is tamper-evident, not tamper-proof. Org admins can bypass rulesets; GitHub's audit log covers that.

**Layout, one folder per issue:**

```
<owner>/<repo>/issues/<N>/
  definitions/v1.json, v2.json        # authored versions, each with its parent
  compiled/<sha256>.json              # compiled plans
  runs/<run_id>/state.json            # state snapshots (migration step 7)
  runs/<run_id>/gate.json             # gate decisions, with the approved sha
  runs/<run_id>/security-review.json  # rule findings + LLM review
  runs/<run_id>/comments.jsonl        # mirror of what was posted
  runs/<run_id>/logs/...              # redacted logs, or pointers to artifacts
  chain.jsonl
```

Comments remain the trigger channel and what humans read. From step 7 they carry a pointer (record path and hash) instead of the hidden state JSON, which lifts the state-size cap.

**Redaction (Ruling 4, write side).** Two layers run before any write:
1. exact-value scrubbing of every known secret, as `run_loop.py:2260-2267` already does for provider errors;
2. a pattern scan (gitleaks-style).

A record that fails either layer is refused. For fail-closed kinds a refusal stops the run. For best-effort kinds the refusal is logged and a gap marker is written.

**Purge (Ruling 4, delete side).**
- Purge is an admin-only tombstone. The record is replaced by a placeholder.
- The chain gets an entry holding the old sha, the reason, the actor and a link to the incident.
- The secret is rotated before the purge.
- Chain verification treats tombstones as valid. The purge appears in the GitHub audit log.

> **Change from issue (Ruling 4):** "a purge visibly breaks the chain" cannot be told apart from tampering. A tombstone makes the purge verifiable.

**Availability (per record kind).** Corrected from the issue: the store outage must not halt runs that have nothing to gate.

| Record kind | Applies to | On store outage |
|---|---|---|
| Gate decision | every gated version | **Fail closed.** The run stops. |
| Definition and compiled plan | agent-built (gated) versions | **Fail closed.** A version switch or generated workflow cannot proceed without them. |
| Security review | gated versions | **Fail closed.** The gate cannot be decided without it (ADR assumption). |
| Compiled plan | shipped workflows (`default`, `think`, …) | **Best-effort, with backfill** when the store recovers, and a visible gap marker in the run. |
| Comment mirror and logs | all runs | Best-effort with bounded retry; gap marker on failure. |
| State snapshot | all runs | Out of scope until migration step 7. |

> **Change from issue (availability):** the issue made every record fail closed from step 3, so a store outage halted plain shipped workflows. Fail-closed is narrowed to the records that protect a decision.

**Retention (Ruling 5, per kind).**

| Record kind | Retention |
|---|---|
| Definitions, compiled plans, gate decisions, security reviews | Indefinite. Small, and they are the audit trail. |
| Comment mirror and logs | 90 days by default. **Assumption:** to be confirmed against GitHub artifact retention limits; configurable. |
| Large logs | Kept as artifacts, referenced by hash. Hash references are kept after the artifact expires. |

- Deletion happens only by purge tombstone (§5 above).
- Deleting a project repo does **not** delete its store records. This ADR states that.

## Answers to the open questions

- **Step-ID and done-rule semantics across versions:** §2 and Ruling 1.
- **Drift policy:** §1 and Ruling 2. Report-only before step 5; gated from step 5.
- **Store availability per record type:** the table in §5.
- **Redaction and purge procedure:** §5 (two-layer scrub, refusal, tombstone purge with rotation first).
- **Data retention:** the per-kind table in §5. The 90-day window is a marked assumption.

## Consequences

- Positive: the run reads only a hashed, reviewed plan; a wrong plan can be replaced by an approved version rather than a human-broken loop; the gate's authenticity does not depend on the runner.
- Negative: the store adds a second repo, a broker endpoint and a companion issue. Gated switches cost a human approval. Runner-attested records remain forgeable by a malicious in-run agent until open items (a) and (b) land.
- Neutral: state moves out of comments only at step 7.

## Alternatives considered

| Alternative | Verdict |
|---|---|
| Separate `<owner>/nebuko-store`, written by the broker | **Chosen.** The agent cannot write it. |
| Dedicated branch or custom ref in the project repo | Rejected. The agent holds the same token and can rewrite it. |
| Attestations or artifacts only | Rejected as the primary store (weak chain and diff browsing, retention-bound). Used for large logs. |
| Done rule = ID + hash only | Rejected. Reuses steps after an upstream change (Ruling 1). |
| Purge = visible chain break | Rejected. Indistinguishable from tampering (Ruling 4). |
| Every record fail-closed from step 3 | Rejected. A store outage would halt all runs, including shipped workflows with nothing to gate. |
| Global `store: degraded` mode that also skips gate records | Rejected. It would weaken the audit; gate records stay fail-closed. |

## Non-goals

- Store state and logs with comments as pointers (migration step 7).
- Releasing the gate (`plan_gate: required` stays fixed; K3).
- `spawn` (#1543 phase 2).
- The broker implementation, its repo permissions and rulesets (companion issue; NG2).
- Renumbering the duplicated ADR-0005 and ADR-0012 (out of scope).
- Filing follow-up issues. They are listed below as text only.

## Migration order

Each step ships on its own.

| Step | Scope | Depends on | Ships alone because |
|---|---|---|---|
| 1 | Compile and record `compiled` in state, add `nebuko compile --dry-run`. No behaviour change. | — | Observability only. |
| 2 | Run from the compiled plan. Fold #862, #1389, #869 and the lane into it; remove scattered resolution. | 1 | Behaviour is the same; resolution moves to one place. |
| P | Prerequisite, ships alone before step 3: strip the OIDC request variables from the agent's environment (`ACTIONS_ID_TOKEN_REQUEST_TOKEN`, `ACTIONS_ID_TOKEN_REQUEST_URL`). | — | Closes the agent's path to the OIDC request credential. |
| 3 | Store v1: broker append endpoint, store repo with ruleset, hash chain. Start with gate decisions, definitions, compiled plans and reviews. Availability per §5. | 1, P, companion broker issue | Records are written; no version switching yet. |
| 4 | Versioned definitions, history keyed by `{def_version, compiled_sha, step_id}`, replay over versions, script compiler replacing `scaffold`. | 3 | Replaces the scaffold; no new gate. |
| 5 | Orchestrator selection and the version gate: stop at a boundary, build or select, compile, sha-bound approval. | 3, 4 | Gate is the first behaviour change for agent-built versions. |
| 6 | Shell steps in generated versions, with deterministic rules, isolated security review and scrubbed default environment. | 5 | **Must not ship without step 5's gate.** |
| 7 | **Out of scope for this issue.** State and logs in the store, comments as pointers, releasing the gate, and `spawn` (#1543 phase 2). | 3 | — |

## Follow-up issues (text only, not filed)

None of the implementation issues or the broker issue below has been filed yet. They must be filed, and linked here, before this ADR is accepted.

- Step 1: compile, hash and record; `nebuko compile --dry-run`. Acceptance: golden-hash and recompile-equals-hash tests.
- Step 2: run from compiled plan; fold #862, #1389, #869 and the lane. Acceptance: `resolve_config`, `run_loop` and `step_driver` read settings only from the compiled plan; the separate pins (#862, #1389, #869, the lane) are fields of it.
- Step 3: store v1 with broker endpoint, ruleset and chain. Prerequisite: strip the OIDC request variables (`ACTIONS_ID_TOKEN_REQUEST_TOKEN`, `ACTIONS_ID_TOKEN_REQUEST_URL`) from the agent's environment, which can ship on its own before this step. Acceptance: gate decisions verified by the broker from GitHub.
- Step 4: versioned definitions and script compiler. Acceptance: `scaffold` removed from `plan-orchestration.yaml`.
- Step 5: orchestrator selection and version gate. Acceptance: approval bound to compiled sha256.
- Step 6: shell steps in generated versions. Acceptance: deterministic rules and fail-closed review live.
- Broker issue (companion): append endpoint per record kind; store repo setup; redaction; purge tombstones; open items (a) append from a separate job after the agent job ends and (b) agent runs as a separate OS user in a sandbox.

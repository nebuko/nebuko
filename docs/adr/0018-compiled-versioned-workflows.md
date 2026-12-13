# ADR-0018: Compiled, Versioned Workflows and the Nebuko Store

**Status:** Proposed — 2026-12-04; revised 2026-12-10 (design for #1547; awaiting human approval at the gate.)
**Decider:** Olivier Norture
**Related:** #1547 (this design), #1543 (epic; its phase 2 `spawn` builds on this), #820, #862, #869, #1389 (pins this unifies), #116 (layered config), #1482 (owner-verified actor), #1522 and #1528 (state comment size), #1407 and #1506 (review loops), ADR-0005 (per-step complexity), ADR-0008 (secret-slot invariant), ADR-0017 (lane), `defaults/workflows/plan-orchestration.yaml`

## Context

Four problems, from #1547:

- **The generated workflow is a file on the issue branch** (`tmp_impl/workflow.yaml`), written by an LLM `scaffold` step. The agent holds the same token as the engine, so it can rewrite the file. It also adds PR noise, and workflows without a branch (`think`, `epic`) cannot use it. A re-plan overwrites the history the earlier steps ran under, which breaks replay.
- **Resolution is spread out.** Pins are carried forward in one place and read in others, each added separately (#862, #1389, #869, the lane and owner, the gate).
- **Agents cannot adapt a wrong plan.** A step that finds the plan wrong can only fail or loop. #1407 and #1506 needed a human to break the loop.
- **State lives in hidden JSON in comments.** It is size-capped (#1522, #1528), noisy in the thread, and editable by anyone with write access to the issue.

### Current code (verified 2026-12-08)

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
3. **Gate approvals are verified against GitHub at mount.** The engine re-checks the approving comment before mounting a version (§3, §5). `nebuko store verify` repeats the check as an audit.
4. **Purge.** The planned end state is crypto-shredding, scoped per run (per-run key for run records, per-issue key for issue-level records), with a tombstone record. **It is deferred** because KMS keys cost too much at volume (§5, Deferred: crypto-shredding). Until then, the only defence is redaction before writing, and the GitHub-repo backend has an admin purge procedure (§5).
5. **Retention is per kind, with concrete periods** (§5). Periods are enforced by a lock only on the `s3-objectlock` backend.

> **Change from issue (design amendment):** Rulings 3–5 are amended in §5. The broker is no longer in the trust model, the first backend is a dedicated GitHub repo written by a writer job (S3 Object Lock is a planned second backend), purge by crypto-shredding is planned but deferred, and retention has concrete periods.
>
> **Change from issue (cost amendment, 2026-12-10):** the human decided to start with a GitHub repo backend because it costs nothing and allows a live check of the design before new infrastructure, and to remove KMS from the first delivery.

### Configuration and deployment modes

> **Change from issue (design amendment):** the issue had no deployment modes. These keys switch on the optional parts (§2–§5), so the default install behaves as it does today.

- **The compile phase is always on.** It is an internal refactor with no external dependency.
- **`agent_workflows: false` (default)** in `.nebuko/nebuko.yaml`. When off: shipped and repo-local definitions only, no orchestrator selection, no generated shell steps (§2, §3 and §4 are inactive).
- **`store.backend: none | github-repo | s3-objectlock`** (default `none`). `github-repo` is the first backend delivered; `s3-objectlock` is planned (§5). With `none`, nothing changes from today: state and records stay in comments.
- **These keys are read from the default branch only**, never from the run's branch, because an agent can edit `nebuko.yaml` on its branch. Changing them is drift and goes through the gate.
- **Reduced mode:** `agent_workflows: true` with `store.backend: none` is allowed. Definitions and compiled plans live in pinned comments, gate approvals are checked by the engine (#1482), and the gate notice states that there is no tamper-evident trail.
  - The fail-closed rules in §5 apply to the **record's home**. With `none`, that home is the pinned comment: if posting or pinning it fails, the version switch is blocked. A store outage cannot occur, so no record is skipped silently.
  - Gate decisions are recorded as the approving comment ID plus the sha256 it binds to. Nothing else is written.
  - The pinned comment holds the definition and its compiled sha256. If the definition exceeds the 60k comment cap (`comment_size.py:26`), it is split across parts. The full compiled plan (prompts included) is not stored; it is regenerated by recompiling from the pinned sources, and the recompile must reproduce the sha256.
  - Agent-built versions are not refused in this mode; they are gated exactly as in the store mode, with the weaker audit trail stated.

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
5. **Mount** at the resume point, only after the engine re-checks the gate approval against GitHub. The approving comment must exist, its author must be an owner-verified actor (#1482), and the sha256 recorded in `gate.json` must equal the compiled sha256 about to mount. If any check fails, or GitHub cannot be reached, nothing mounts: the run ends held (`awaiting_input`) with a notice naming the failed check. This check is enforced by the engine, not by a later manual `store verify`.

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

> **Change from issue (design amendment):** the store is a **store interface** written directly by a separate writer job, with no broker in the trust model. The first backend is a dedicated GitHub repo (no new infrastructure, no cost). A bucket with Object Lock (`s3-objectlock`) is the planned second backend. The broker is an optional add-on (see Follow-up issues).
>
> **Change from issue (cost amendment):** the first delivery has no KMS and no crypto-shredding. The sections below mark which rules apply to which backend.

**Backends at a glance.**

| | `github-repo` (first) | `s3-objectlock` (planned) |
|---|---|---|
| Infrastructure and cost | None; a private repo | Bucket, IAM/OIDC federation, later KMS |
| Immutability | Tamper-evident only: ruleset blocks force pushes and deletions, signed commits, hash chain. Org admins can bypass rulesets; GitHub's audit log covers that. | Tamper-proof until retention ends, for everyone, credential holders included |
| Purge of a leak | Admin procedure (below), visible in the audit log | Crypto-shredding (deferred) |
| Retention | Kept until an admin removes it; periods below are targets, not locks | Compliance-mode lock per object |

**`github-repo` backend.**
- **Where:** `<owner>/nebuko-store`, one private repo per owner, under the same owner as the project. It is at least as private as the most private repo it records. Same key layout as below, used as file paths on `main`.
- **Who writes:** only the writer job (see Writer placement). It uses a credential for the store repo only (a fine-grained token or a separate GitHub App installation with `contents: write` on that one repo, not the project repo's token). The credential exists only in the writer job.
- **Protection:** a ruleset on `main` blocks force pushes and deletions and requires signed commits; only the writer identity may push. This is **tamper-evident, not tamper-proof**.
- **Chain and concurrency:** the same `chain/<seq>.json` scheme. The Contents API `PUT` without a `sha` fails when the path exists, which is the conditional create. The head is found by listing `chain/` through the git trees API (the contents API caps a directory listing at 1000 entries). A per-issue `concurrency:` group serialises writer jobs.
- **Known limits, to measure in the live check:** repo size growth and API rate limits at 1K+ issues per day; the store repo may need sharding by owner or period. These are the reasons the S3 backend stays planned.
- **Admin purge for a leak:** rotate the secret first; then an admin rewrites history to remove the object, and a tombstone record states the path, reason, actor and incident link. This breaks the chain visibly and is recorded in GitHub's audit log. It is accepted for this backend because there is no lock to honour and the alternative (KMS) is deferred.

**The constraint.** During a run the agent has a shell and the same GitHub token as the engine. Anything the engine can write in the project repo, the agent can rewrite: the issue branch, a dedicated branch and a custom ref are all writable by it. Rulesets cannot tell the engine from the agent, because they share one App identity.

**`s3-objectlock` backend (planned, not in the first delivery).** `store.backend` (see Configuration and deployment modes) selects the store. It is an S3-compatible API with **Object Lock in compliance mode, versioning, and conditional writes** (`If-None-Match: *`). AWS S3 is the reference; MinIO and others are usable only if they support both Object Lock compliance mode and conditional writes. GCS bucket lock and Azure immutable blob are not S3-compatible and have different retention models; they would be separate backends later, not covered here. Object Lock must be enabled when the bucket is created. One bucket per owner, under the same owner as the project. The bucket is at least as private as the most private repo it records.

**Writes go through the writer job; no broker is needed for writes.** On `s3-objectlock`, immutability comes from the bucket: once written, a record cannot be changed or deleted by anyone, holders of the credentials included, until its retention ends. A `PutObject` on an existing key only adds a version.

**Credentials (`s3-objectlock`).** For `github-repo`, see its backend section. Least privilege, scoped to the issue prefix where the backend supports it:
- writer job: `PutObject`, `GetObject` (to read the previous chain entry), and `ListBucket` restricted by an `s3:prefix` condition to `<owner>/<repo>/issues/<N>/`, used to find the chain head (see Concurrency);
- no `DeleteObject`, no retention changes, no governance bypass;
- short-lived OIDC federation is preferred (for example `aws-actions/configure-aws-credentials`); static keys in secrets are discouraged.

**Writer placement and timing.** Every store write happens in a **writer job**, and no agent ever runs in a job that holds store credentials. The writer job is a separate job from any agent job, so separate jobs run on separate VMs, and the agent never sees the credentials. This replaces "the engine holds the credential in memory" and closes open item (a).
- **Records reach the writer through an outbox.** The agent job writes pending records to a `store-outbox/` artifact. The writer job validates each outbox record's schema and recomputes its hash before writing; a record that fails validation is refused under the redaction rules below. The agent is not trusted to supply correct hashes or chain links.
- **Engine-produced records are not written by the job that produces them.** Gate decisions and the comment mirror are handed to the writer job the same way as the outbox.
- **Fail-closed writes are synchronous at a job boundary.** A version switch (§3) ends the agent job in `phase: replanning`. The run then reaches a writer job, which writes the definition, compiled plan and review records. The run ends with the gate held.
- **The gate is a human action, not a job.** Approval (`/nebuko approve gate`) starts a new run. Its first writer job writes the gate record **before** any agent job starts. The agent job then mounts the approved version. The gate record is therefore always written before the switch takes effect.
- **Best-effort records** (comment mirror, logs, shipped-workflow compiled plans) are written by the writer job at the end of the run, with backfill as described in the availability table.

**Switch sequence.**
1. The agent job ends in `phase: replanning`, and its outbox is uploaded.
2. The writer job writes the definition, compiled plan and review records.
3. The run ends with the gate held.
4. The human approves, which starts a new run.
5. That run's writer job writes the gate record before any agent job starts.
6. The agent job runs the mount check in §3 step 5, and mounts the version only if it passes.

**Trust model (Ruling 3, amended).**
- **History is immutable** because of the bucket (`s3-objectlock`), not because of who writes it. On `github-repo` it is only tamper-evident: the ruleset, signed commits and the hash chain make a change visible, but an org admin can bypass the ruleset.
- **Gate decisions are verified before mount.** Gate records store the approving comment ID and the sha256 it binds to. The engine re-checks the approval and the owner-verified actor (#1482) against GitHub before mounting (§3 step 5). `nebuko store verify` repeats that check as an audit. GitHub stays the source of truth for approvals.
- **Runner-written records can be forged but never altered.** The writer job raises the bar. Keep migration prerequisite **P** (strip the OIDC request variables from the agent's environment). Open item (b) (run the agent as a different OS user, in a sandbox) stays open.
- **Broker add-on, not part of the trust model.** It could offer scoped short-lived credentials, a signature on write as a neutral witness, and continuous verification.

**Read access is enforced by bucket credentials, not by the CLI.** Anyone holding read credentials for the bucket can read the objects directly. Enforcement is therefore the bucket policy or IAM, which limits read credentials to people who may read the project repo, or a service that hands out read access after checking GitHub permission (the optional broker add-on). The `nebuko store show` and `nebuko store verify` check of GitHub read access to the project repo is **advisory**: a convenience, not a control.

**Immutable and tamper-evident.**
- On `s3-objectlock`, Object Lock in compliance mode stops any change or deletion until retention ends, for everyone, including the credential holders.
- Every record carries the hash of the previous record for the same ID: a hash chain. WORM stops modification but not omission; the chain detects gaps. This is the main integrity control on `github-repo`.
- **The chained hash covers the stored bytes**, not a separate plaintext hash. In the first delivery these are the plain record bytes. When crypto-shredding lands, they become the ciphertext, wrapped data key and nonce, so a shredded record keeps the chain verifiable and no plaintext hash is stored that could confirm a guessed secret. Defining the hash over stored bytes now avoids a chain format change later.
- **Concurrency.** Chain entries are one object per sequence number, `chain/<seq>.json`, where `<seq>` is a 12-digit zero-padded integer (`chain/000000000001.json`). Lexicographic order then equals numeric order. Each entry holds the path, the sha256 of the stored bytes and the previous entry's hash. To find the head, the writer lists `chain/` with `ListObjectsV2` (`ListBucket`, restricted by `s3:prefix`), following continuation tokens through every page (1000 keys per page), and takes the last key. It reads that entry, computes the next one and creates it with a conditional create (`If-None-Match: *` on S3; the equivalent precondition on other backends). A precondition failure means another writer won the slot: the writer re-lists the head and retries, with a bounded retry count. The listing cost grows with chain length, which is acceptable for per-issue chains. A mutable head pointer is not used, because it would be an object that can be rewritten. A GitHub `concurrency:` group per issue serialises writer jobs as a second guard. No object is ever overwritten, so Object Lock is not needed to prevent forks; it prevents rewrites.

**Layout, one prefix per issue (object keys):**

```
<owner>/<repo>/issues/<N>/
  definitions/v1.json, v2.json        # authored versions, each with its parent
  compiled/<sha256>.json              # compiled plans
  runs/<run_id>/state.json            # state snapshots (migration step 7)
  runs/<run_id>/gate.json             # gate decisions, with the approved sha
  runs/<run_id>/security-review.json  # rule findings + LLM review
  runs/<run_id>/comments.jsonl        # mirror of what was posted
  runs/<run_id>/logs/...              # redacted log objects, under the same lock
  chain/<seq>.json                    # one hash-chain entry per sequence number
```

Comments remain the trigger channel and what humans read. From step 7 they carry a pointer (record path and hash) instead of the hidden state JSON, which lifts the state-size cap.

**Redaction (Ruling 4, write side).** Two layers run before any write:
1. exact-value scrubbing of every known secret, as `run_loop.py:2260-2267` already does for provider errors;
2. a pattern scan (gitleaks-style).

A record that fails either layer is refused. For fail-closed kinds a refusal stops the run. For best-effort kinds the refusal is logged and a gap marker is written.

**Deferred: crypto-shredding (Ruling 4, delete side, planned).** Not in the first delivery. KMS keys cost about 1 USD per key per month on AWS. With per-run keys at 1K+ issues per day, that is unmanageable, so the key model must be redesigned to bound and control the cost before this ships. The design below is the **starting point to be revised**, not a commitment; it is kept so the store format (hash over stored bytes, per-scope key IDs in records) does not need to change later. Candidate cost levers for that later design: one key per owner or per period rather than per run, envelope encryption with a shared key and per-scope data keys held in a cheaper key store, and encrypting only the record kinds that can carry secrets (logs, mirror). Until then: the `github-repo` backend uses the admin purge above, and `s3-objectlock` must not ship without a decided purge path for leaks, because compliance-mode objects cannot be removed.
- **Key scope: one key per run for run records, one per issue for issue-level records.** Run records (gate decisions, security reviews, comment mirror, logs, state snapshots) are encrypted with a fresh data key, wrapped by that run's key. Issue-level records (definitions and compiled plans) are wrapped by the issue key. Keys are per scope, not per record, to bound the key count; the implementation issue must measure the count against the provider's limits.
- **Why per run.** A leaked secret usually sits in one run's records. Destroying that run's key erases the leak and leaves the issue's definitions, gate decisions and reviews for other runs readable.
- **Limit, stated plainly.** A secret that reaches an issue-level record (a definition or compiled plan) can only be erased by destroying the issue key. That destroys every issue-level record of the issue, which is the version audit trail. It is an admin-only escalation, requires an incident link in the tombstone, and needs a human decision. Run records of the issue stay under their own keys.
- **Permissions.** Writers need only encrypt and data-key generation under the relevant key. Readers need decrypt. Neither needs key deletion.
- **Purge is admin-only and schedules the key for deletion.** The locked ciphertext stays, but it cannot be read once the key is gone. KMS key deletion has a waiting period (7–30 days on AWS), so a purge is **not instant**: the tombstone records the schedule, and reads stay possible until the key is actually deleted.
- **Non-AWS backends** use the equivalent key service (for example KES for MinIO).
- The chain gets a tombstone record stating the key scope (run or issue) and key ID, the key-deletion schedule, the reason, the actor and a link to the incident. Chain verification treats tombstones as valid.
- The secret is rotated before the purge. Redaction before writing (both layers) still applies; crypto-shredding does not replace it.
- The same mechanism covers erasure requests.

> **Change from issue (Ruling 4, amended):** a tombstone that replaces a locked object cannot work under compliance mode. Crypto-shredding (deferred) would make the record unreadable without touching the object, and the tombstone would keep the purge verifiable.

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

**Retention (Ruling 5, per kind, amended).** On `s3-objectlock`, retention is a compliance-mode lock set on each object when it is written. On `github-repo` there is no lock: the same periods are the target, and records are kept until an admin removes them by the purge procedure or a later cleanup job. Defaults, configurable per kind:

| Record kind | Default retention |
|---|---|
| Definitions, compiled plans, gate decisions, security reviews | 1 year, extendable. They are the audit trail. |
| Comment mirror and logs | 90 days. **Assumption:** to be confirmed against the bucket provider's lock limits. |

> **Change from issue (Ruling 5, amended):** "indefinite" becomes "long, extendable". Large logs are ordinary objects under the same lock, so the artifact workaround is dropped.

- On `s3-objectlock`, a lock can be extended, never shortened. Objects are removed by lifecycle rules once their lock ends; earlier removal is impossible.
- Erasure before expiry: admin purge on `github-repo`; crypto-shredding on `s3-objectlock` once designed (deferred).
- Deleting a project repo does **not** delete its store records. This ADR states that.

## Answers to the open questions

- **Step-ID and done-rule semantics across versions:** §2 and Ruling 1.
- **Drift policy:** §1 and Ruling 2. Report-only before step 5; gated from step 5.
- **Store availability per record type:** the table in §5.
- **Redaction and purge procedure:** §5 (two-layer scrub, refusal; admin purge with rotation first on `github-repo`; crypto-shredding planned and deferred for cost).
- **Data retention:** the per-kind table in §5. One year for audit records (extendable); 90 days for the comment mirror and logs, a marked assumption.

> **Change from issue (design amendment):** the purge answer names an admin purge now and crypto-shredding later, and the retention answer names concrete periods.

## Consequences

- Positive: the run reads only a hashed, reviewed plan; a wrong plan can be replaced by an approved version rather than a human-broken loop; the gate's authenticity does not depend on the runner.
- Negative: the first delivery needs a store repo and a writer job, and no new paid infrastructure. The `github-repo` backend is tamper-evident only (admins can bypass rulesets) and may hit size and rate limits at high volume, which the live check must measure. An Object Lock bucket and KMS keys are deferred. Until crypto-shredding lands, a leak is handled by an admin history rewrite that visibly breaks the chain. Gated switches cost a human approval. Runner-written records can be forged, though never altered, until open item (b) lands.
- Negative (workflow structure): the reusable workflow gains a separate writer job, and the personal lane's single-job driver is split into writer and agent jobs. Writes happen only at job boundaries, so a record cannot be written mid-job. The `.github/workflows/` change is delivered as a human-applied patch (see the ops note in AGENTS.md), so step 3 cannot land without a human applying it.
- Neutral: state moves out of comments only at step 7.

## Alternatives considered

| Alternative | Verdict |
|---|---|
| Store interface; first backend a dedicated GitHub repo written by the writer job | **Chosen for the first delivery.** No new infrastructure or cost, allows a live check of the design. Tamper-evident only. |
| Object-locked S3-compatible bucket, written by the writer job | **Planned second backend.** Immutable by the bucket, not by who writes. Deferred: needs new infrastructure, and its purge path (KMS) is too costly at volume as designed. |
| Git repo written by the broker (the previous design) | Rejected as written: the broker is not needed for writes. The repo backend itself is kept, now written by the writer job. |
| Dedicated branch or custom ref in the project repo | Rejected. The agent holds the same token and can rewrite it. |
| Attestations or artifacts only | Rejected as the primary store (weak chain and diff browsing, retention-bound). Not needed for large logs, which are ordinary bucket objects. |
| Done rule = ID + hash only | Rejected. Reuses steps after an upstream change (Ruling 1). |
| Purge = visible chain break | Rejected. Indistinguishable from tampering (Ruling 4). |
| Every record fail-closed from step 3 | Rejected. A store outage would halt all runs, including shipped workflows with nothing to gate. |
| Global `store: degraded` mode that also skips gate records | Rejected. It would weaken the audit; gate records stay fail-closed. |

## Non-goals

- Store state and logs with comments as pointers (migration step 7).
- The `s3-objectlock` backend, KMS and crypto-shredding (migration step 8; planned, deferred for cost).
- Releasing the gate (`plan_gate: required` stays fixed).
- `spawn` (#1543 phase 2).
- The broker add-on (optional; see Follow-up issues).
- Renumbering the duplicated ADR-0005 and ADR-0012 (out of scope).
- Filing follow-up issues in this ADR's change. Filing is deferred to the gate (see Follow-up issues).

## Migration order

Each step ships on its own.

| Step | Scope | Depends on | Ships alone because |
|---|---|---|---|
| 1 | Compile and record `compiled` in state, add `nebuko compile --dry-run`. No behaviour change. | — | Observability only. |
| 2 | Run from the compiled plan. Fold #862, #1389, #869 and the lane into it; remove scattered resolution. | 1 | Behaviour is the same; resolution moves to one place. |
| P | Prerequisite, ships alone before step 3: strip the OIDC request variables from the agent's environment (`ACTIONS_ID_TOKEN_REQUEST_TOKEN`, `ACTIONS_ID_TOKEN_REQUEST_URL`). | — | Closes the agent's path to the OIDC request credential. |
| 3 | Store interface, `github-repo` backend, writer job (a `.github/workflows/` change, delivered as a human-applied patch) and the personal lane's job split, `nebuko store verify` and hash chain. No KMS, no crypto-shredding. Start with gate decisions, definitions, compiled plans and reviews. Availability per §5. | 1, P | Records are written; no version switching yet. |
| 4 | Versioned definitions, history keyed by `{def_version, compiled_sha, step_id}`, replay over versions, script compiler replacing `scaffold`. | 3 | Replaces the scaffold; no new gate. |
| 5 | Orchestrator selection and the version gate: stop at a boundary, build or select, compile, sha-bound approval. | 3, 4 | Gate is the first behaviour change for agent-built versions. |
| 6 | Shell steps in generated versions, with deterministic rules, isolated security review and scrubbed default environment. | 5 | **Must not ship without step 5's gate.** |
| 7 | **Out of scope for this issue.** State and logs in the store, comments as pointers, releasing the gate, and `spawn` (#1543 phase 2). | 3 | — |
| 8 | **Out of scope for this issue; planned.** `s3-objectlock` backend and a cost-bounded crypto-shredding design. The key model is redesigned first (cost at 1K+ issues per day), after the step 3 live check gives volume numbers. | 3 | A new backend behind the same interface; no change to records. |

## Open items

- **(a) Agent access to store write credentials.** Closed by the writer job and the outbox (§5), given prerequisite **P**.
- **(c) Cost-bounded purge for `s3-objectlock`.** Open. Crypto-shredding needs a key model that stays affordable at high volume (step 8).
- **(b) Agent runs as the engine's OS user.** Open. Tracked by the follow-up issue below.

## Follow-up issues (text only, not filed)

**Decision: filing is deferred to the gate.** The implementation issues below are not filed by this ADR's change. The human gate files them, links them here, and only then accepts the ADR. The broker add-on is optional and is not required before acceptance.

- Step 1: compile, hash and record; `nebuko compile --dry-run`. Acceptance: golden-hash and recompile-equals-hash tests.
- Step 2: run from compiled plan; fold #862, #1389, #869 and the lane. Acceptance: `resolve_config`, `run_loop` and `step_driver` read settings only from the compiled plan; the separate pins (#862, #1389, #869, the lane) are fields of it.
- Step 3: store interface with the `github-repo` backend, writer job (reusable-workflow change, human-applied patch), personal-lane job split, `nebuko store verify` and hash chain. Includes the live check: measure repo growth and API rate limits per issue volume, and report numbers for step 8. Prerequisite: strip the OIDC request variables (`ACTIONS_ID_TOKEN_REQUEST_TOKEN`, `ACTIONS_ID_TOKEN_REQUEST_URL`) from the agent's environment, which can ship on its own before this step. Acceptance: `nebuko store verify` re-checks gate approvals against GitHub.
- Step 4: versioned definitions and script compiler. Acceptance: `scaffold` removed from `plan-orchestration.yaml`.
- Step 5: orchestrator selection and version gate. Acceptance: approval bound to compiled sha256; the mount check (§3 step 5) refuses to mount on a failed or unreachable GitHub check.
- Step 6: shell steps in generated versions. Acceptance: deterministic rules and fail-closed review live.
- Step 8 issue (planned, not required before acceptance): `s3-objectlock` backend and a cost-bounded crypto-shredding design. Acceptance: the per-key and per-request cost at 1K+ issues per day is estimated and bounded before any KMS key is created.
- Broker add-on issue (optional, not required before acceptance): scoped short-lived credentials, a signature on write as a neutral witness, and continuous verification.
- Open item (b) issue: the agent runs as a separate OS user in a sandbox.

# Reference

Machine-readable contracts used by nebuko: the `AGENT_RUN_CONFIG` dispatch
sentinel, the workflow YAML grammar, the `WORKFLOW_STATE` v1 JSON schema, the
environment-variable catalog, and the bot marker conventions.

---

## AGENT_RUN_CONFIG

`AGENT_RUN_CONFIG` is a single-line HTML-comment sentinel that carries a
compact JSON payload. It is a durable, **engine-rendered record** of a run's
hand-off: the engine builds it from typed state (the `dispatch_next` /
`call_agent` control-plane tools) and appends it to the posted comment exactly
once. Agents do **not** emit it themselves (issue #876); the parser below is
retained only as a compatibility input for legacy comments. The canonical
matching pattern is defined in `engine/lib/validate_output.py`; all consumers
(output building, comment preparation) reuse it from there.

```
<!-- AGENT_RUN_CONFIG {"dispatch": {"status": "advance"}, "complexity": "medium"} -->
```

Single line + HTML comment means no multi-line boundary ambiguity and no leak
into rendered GitHub comments. A sentinel split across lines never matches.

### Canonical Contract (`AgentRunConfig`)

The payload is validated by the canonical model `AgentRunConfig`
(`engine/lib/config/sub_domains/agent_run_config/agent_run_config.py`),
shared by the validator and the routing helpers. Two invariants hold:

1. **At least one action is required** — one of `task`, `dispatch` or
   `function_call`. An empty payload is invalid.
2. **`task` and `function_call` are mutually exclusive** — they are two
   different ways to name a target; combining them is rejected.

`task` is therefore **not** required: a dispatch-only sentinel such as
`{"dispatch": {"status": "advance"}}` is valid. See
[handoff-and-callback.md](./handoff-and-callback.md) for the full contract,
the `callback` return address, and the routing-precedence cascade.

### Dispatch Object

The current dispatch contract (see
`engine/lib/workflow_state/sub_domains/dispatch/dispatch.py`):

| Field | Type | Description |
|-------|------|-------------|
| `status` | string | Agent outcome: `advance`, `loop`, `hold`, or `terminate`. The workflow engine resolves routing from this plus the workflow definition. |
| `task_hint` | string | Optional suggested next agent (overrides workflow YAML). |
| `complexity` | string | Complexity for the downstream agent: `low`, `medium`, `high`. When unset, the downstream workflow step's declared `steps[].complexity` applies, else `medium` (issue #787). Auto-adjusts temperature (see [configuration.md](./configuration.md)). |
| `reasoning` | string | Reasoning effort: `none`, `low`, `medium`, `xhigh` (`high` is an alias for `xhigh`). Only applies while thinking is enabled in the LLM config. |
| `model` | string | Optional LLM model override for the downstream agent. |
| `temperature` | float | Sampling override. |
| `top_p` | float | Nucleus sampling override. |
| `top_k` | int | Top-K selection override. |
| `min_p` | float | Minimum-P sampling override. |
| `presence_penalty` | float | Presence penalty override. |
| `repetition_penalty` | float | Repetition penalty override. |
| `workflow` | string | Optional workflow name override (file in `workflows/`). |
| `step` | string | Optional step name override within the workflow. |
| `branch` | string | Optional condition key for conditional routing. |
| `parent_workflow` | string | Parent workflow name when entering a sub-workflow. |
| `parent_workflow_step` | string | Parent step that triggered the sub-workflow. |
| `skills` | string | Optional skill(s) for the downstream agent. |
| `pin` | bool | When true, pin this step's output comment(s) so downstream agents receive their full body verbatim (mirrors the `PIN_COMMENT` workflow input / env var). |
| `reason` | string | Optional free-text explanation of the dispatch decision. |

Defaults: `status: "advance"`, `reasoning: "none"`, everything else
empty/null. An unset `complexity` falls back to the workflow step's declared
`steps[].complexity`, else `"medium"` (issue #787).

### Legacy Flat Fields (Backward Compatibility)

Older sentinels use flat fields instead of `dispatch` (see the README schema
table): `task` (the target agent role; required only when neither `dispatch`
nor `function_call` is present), `skills` (string[]),
`complexity`, `reasoning`, `round` (dev↔review callback counter),
`temperature`, `top_p`, `top_k`, `repetition_penalty`, `model`, `workflow`,
`step`, `branch`.

Examples:

```
<!-- AGENT_RUN_CONFIG {"task": "review", "complexity": "medium"} -->
<!-- AGENT_RUN_CONFIG {"task": "dev", "round": 2} -->
<!-- AGENT_RUN_CONFIG {"task": "context", "workflow": "default", "step": "context"} -->
<!-- AGENT_RUN_CONFIG {"task": "dev", "complexity": "low", "top_p": 0.1, "top_k": 10, "repetition_penalty": 1.2} -->
```

**Rule:** human users trigger agents with `@@mention`; only agents may use
`AGENT_RUN_CONFIG`. Bot agents cannot use `@@mention` to avoid self-triggering
loops.

---

## `nebuko run agent`

Runs one configured agent from a terminal as a generated one-step workflow on the local
adapter, then prints its answer. The run state lives in a temporary directory.

```bash
nebuko run agent --name dev --task "Summarise the open PRs"
nebuko run agent --name dev --complexity high --temperature 0.2 --config agent-config.yaml
nebuko run agent --name session --history full --task "Tidy docs/design.md"
```

| Flag | Effect |
|---|---|
| `--name <agent>` | Required. Must be declared in the agent config (exit `2` otherwise). |
| `--config <file>` | Agent config to use; maps to `AGENT_CONFIG_PATH`. |
| `--complexity low\|medium\|high` | Complexity tier of the step; maps to `CONFIG_COMPLEXITY`. Defaults to `medium`. |
| `--temperature <float>` | Sampling override; maps to `CONFIG_TEMPERATURE`. |
| `--history last\|full` | Thread history injected into the prompt; maps to `CONFIG_HISTORY`. Overrides the agent's `history:` field; default `last` (issue #1577). |
| `--task <text>` | Step prompt for the agent. Defaults to `Run as the <agent> agent.` |

Exit codes: `0` success, `1` run failure, `2` usage error.

A standalone run is a **single turn**: with no workflow there is no next step, so
its job ends as terminal after the agent answers (`/nebuko run agent` and the
`@@<agent>` mention behave alike). The one exception is an explicit hand-off
(`finalize` with `agent_call`/`dispatch_next`): the job advances once to that
agent, whose own turn then ends it (issue #1594).

## Workflow YAML Grammar

Workflows are first-class YAML definitions in `workflows/` (local) or fetched
from the nebuko repo (zero-copy). See [workflows.md](./workflows.md). The
graph-level invariants below are checked offline by
[`python -m engine lint`](./lint.md).

| Key | Scope | Type | Required | Description |
|-----|-------|------|----------|-------------|
| `name` | file | string | yes | Workflow name (must match the filename). |
| `description` | file | string | no | Human-readable description. |
| `inputs` | file | list | no | Typed parameters this workflow requires — its function signature (issue #813). Each entry is a `name`/`kind`/`required` spec. See [workflows.md](./workflows.md#typed-inputs-and-outputs). |
| `inputs[].name` | input | string | yes | Parameter name, referenced downstream through `input.<name>`. |
| `inputs[].kind` | input | `exec`\|`str` | yes | `exec` = a deterministic provider command materialized by the engine; `str` = a constant. |
| `inputs[].required` | input | bool | no | When true (default), a failed/absent value fails the consuming step deterministically, before the agent runs. |
| `outputs` | file | string[] | no | The workflow's results, each naming a **step** whose posted comment is that result (issue #756; a bare string coerces to a one-element list). Supersedes the pre-#756 opaque `<call-step>.<name>` return values. |
| `steps` | file | list | yes | Ordered list of steps. The first step is the workflow's entry point. |
| `steps[].name` | step | string | yes | Unique step name. |
| `steps[].agent` | step | string | one of `agent`/`workflow`/`repo`/`script` | Agent role executing the step. |
| `steps[].workflow` | step | string/path | one of `agent`/`workflow`/`repo`/`script` | Sub-workflow to mount instead of an agent (name or path like `tmp_impl/workflow.yaml`). |
| `steps[].script` | step | object | one of `agent`/`workflow`/`repo`/`script` | Deterministic, non-agent script execution (see below). |
| `steps[].script.command` | script | string | yes (with `script`) | Executable to run (`uv`, `git`, or a repo-relative script such as `scripts/test.sh`). Absolute paths and `..` segments are rejected. |
| `steps[].script.args` | script | string[] | no | Arguments passed to `command` (argv list, no shell interpolation). Entries survive to the child process verbatim, spaces and quotes included. |
| `steps[].script.working_dir` | script | string | no | Repo-relative working directory for the command; defaults to the checkout root. Absolute paths and `..` segments are rejected. |
| `steps[].script.env` | script | map<string,string> | no | Extra environment variables for the command; these override inherited variables with the same key. |
| `steps[].script.timeout_minutes` | script | int | no | Execution timeout in minutes (≥ 1; default 30, capped at 60). |
| `steps[].script.checkout` | script | `session`\|`workflow` | no | Which checkout the command runs on (issue #1327). `session` (default) checks out the pushed dev branch at its SHA, read-only, so the command sees the code under review; `workflow` keeps the workflow's own ref (the opt-out). |
| `steps[].pre_hook` | step | object | no | Deterministic command run **in the session workspace immediately before the agent** (issue #884). Fail-closed: a non-zero exit or timeout skips the agent and fails the step. Agent steps only. |
| `steps[].post_hook` | step | object | no | Deterministic command run **in the session workspace immediately after the agent attempt** (issue #884), even when the agent fails. Fail-open: its failure is recorded but never changes the step outcome or routing. Agent steps only. |
| `steps[].pre_hook\|post_hook.path` | hook | string | yes (with the hook) | Repo-relative path of the script to run. Absolute paths and `..` segments are rejected. |
| `steps[].pre_hook\|post_hook.args` | hook | string[] | no | Arguments passed to the hook (argv list, no shell interpolation). |
| `steps[].pre_hook\|post_hook.timeout_minutes` | hook | int | no | Execution timeout in minutes (≥ 1; default 30, capped at 60). |
| `steps[].next` | step | string/null | no | Next step name, or `null` for terminal. |
| `steps[].conditions` | step | list | no | Conditional routing, evaluated in order. |
| `steps[].conditions[].on_result` | condition | string | yes | Result key reported by the agent (e.g., `approved`, `rejected`, `default`). |
| `steps[].conditions[].next` | condition | string/null | yes | Target step for that result. |
| `steps[].tools` | step | string[] | no | Tools added to the step's agent for this step only; adds, never removes the agent's own tools (issue #1630). Agent steps only. |
| `steps[].skill` | step | entry[] | no | Skill attachments for this step (files in `defaults/skills/`). Each entry is a bare name (legacy, means `inject`) or `- inject: [names]` / `- discover: [names]`; the step's mode wins over the agent's for a repeated name (issue #955; see [agents-and-skills.md](./agents-and-skills.md#the-skills-system)). |
| `steps[].prompt` | step | string | no | Standing instruction injected into this step's agent context (multi-line YAML blocks supported). May interpolate upstream step comments with `{{ <step> }}` (issue #756). See [workflows.md](./workflows.md#step-instructions-prompt). |
| `steps[].complexity` | step | string | no | Declared complexity tier for this step's agent invocation: `low`, `medium`, or `high`. A dispatch `complexity` overrides it; otherwise it selects `agents.<name>.complexity_overrides.<tier>` and the tier temperature floor (issue #787; see [configuration.md](./configuration.md#complexity-overrides-per-tier-configuration)). |
| `steps[].human_gate` | step | bool | no | Security boundary: the engine intercepts every advancing dispatch and holds the workflow until an identity-verified human releases it with `/nebuko approve gate` / `/nebuko reject gate` (see [workflows.md](./workflows.md#human-gates)). |
| `steps[].inputs` | step | map or list | no | Call-site wiring (issue #813). On a `workflow` call step the keys are the callee's declared inputs; on an `agent` consumer step the values are `input.<name>` (a workflow parameter) or a bare `<step>` (that step's posted comment, issue #756). A list of step names (`inputs: [plan, implement]`) is shorthand for a map of `ref` bindings. Each value is one of `exec` (argv), `str` (constant), or a bare string meaning a `ref`. A bare `<step>` value is the step's context selection and replaces its default context; a dotted `<step>.<field>` value adds that one section to the default. A mapping value can set `required: false` (e.g. `{ref: analyze.requirements, required: false}`) so the step still runs when the value can't be resolved. |

Minimal valid workflow:

```yaml
name: my-workflow
description: "A minimal two-step workflow"
trigger:
  agents: [architect]
steps:
  - name: analyze
    agent: architect
    next: review
  - name: review
    agent: review
    next: null
```

**Rules:**
- Step names must be unique within the workflow.
- `next` / `conditions[].next` must reference a valid step name or `null`.
- Conditions are evaluated in order; include a catch-all (e.g., `default`) to
  keep routing deterministic.
- A step must declare exactly one of `agent`, `workflow`, `repo`, or `script`.
- A `script` step is deterministic and non-agent: it runs `script.command`
  with `script.args` as argv (no shell), posts its output as a comment, then
  advances. Consecutive `script` steps run in one engine invocation over the
  same checkout, so state one step creates is visible to the next. The
  result is reported as `pass` (exit 0) or `fail` (non-zero exit / timeout) so
  `conditions[]` can route on it (e.g., `on_result: fail → dev`). **A failing
  script still advances** the workflow in v1 — it does not hold or terminate;
  the successor (usually an agent) receives the raw failure output.
- A workflow's declared `inputs`/`outputs` make it a typed function: every
  declared input must be bound **exactly once** at each `workflow` call site, a
  binding's kind must match the declaration (a `ref` is kind-preserving), and
  every reference must resolve in scope. `python -m engine lint` checks this
  offline (rules [L8–L10](./lint.md#rule-reference)).

Script step example:

```yaml
steps:
  - name: run-tests
    script:
      command: uv             # required (executable or repo-relative script)
      args: ["run", "pytest"]  # optional argv list
      working_dir: src         # optional, repo-relative
      env:                     # optional, overrides inherited keys
        CI: "true"
      timeout_minutes: 15      # optional, default 30
    next: review
```

Typed inputs example — a super-parent pushes concrete commands, a middle
workflow **forwards** them, and the leaf **consumes** them (block style is
canonical; a bare-string value is a `ref`):

```yaml
# super-parent.yaml — the composition root supplies the arguments
name: super-parent
steps:
  - name: spec-driven
    workflow: spec-driven
    inputs:
      setup_dev_env:
        exec: ["nix", "develop", "-c", "true"]
      run_test:
        exec: ["nix", "develop", "-c", "pytest", "."]
```

```yaml
# spec-driven.yaml — declares its parameters and forwards them unchanged
name: spec-driven
inputs:
  - name: setup_dev_env
    kind: exec
  - name: run_test
    kind: exec
outputs:
  - build
steps:
  - name: build
    workflow: spec-driven-impl
    inputs:
      setup_dev_env: input.setup_dev_env   # bare string ⇒ ref (kind-preserving)
      run_test: input.run_test
```

```yaml
# spec-driven-impl.yaml — the leaf consumes; `exec` runs just-in-time here
name: spec-driven-impl
inputs:
  - name: setup_dev_env
    kind: exec
  - name: run_test
    kind: exec
steps:
  - name: stub_and_implement
    agent: dev
    inputs:
      setup_dev_env: input.setup_dev_env
      run_test: input.run_test        # materialized immediately before the agent
```

Forwarding an `exec` input forwards the **command spec, not its output**: the
engine materializes it exactly once, at the deepest consuming step's
prompt-assembly seam, so freshness is depth-invariant. See
[ADR-0009](./adr/0009-workflows-as-typed-functions.md).

---

## WORKFLOW_STATE v1

The workflow engine persists state inside issue comments as a collapsed
JSON section between two markers:

```html
<!-- WORKFLOW_STATE_START -->
{ ...state JSON... }
<!-- WORKFLOW_STATE_END -->
```

Model: `engine/lib/workflow_state/workflow_state.py`
(`WorkflowState`, Pydantic `BaseModel`). Every agent step produces a fresh
full-snapshot state (no delta updates); the last state found in a comment body
is authoritative.

| Field | Type | Description |
|-------|------|-------------|
| `run_id` | int | Monotonically increasing invocation counter: the Nth state update in this workflow run (issue #821). Carried across the trigger->agent hand-off so a reset is detectable. |
| `schema_version` | int | Payload shape generation this state was written at (`STATE_SCHEMA_VERSION`, currently 5). Legacy blobs still carrying the old `version` key are read as generation 3, with that value migrated into `run_id` (issue #821). Generation 5 adds `thread` and the per-step `history[].inputs` ledger (issue #872); older snapshots deserialize with empty defaults. |
| `workflow` | string | Name of the active workflow. |
| `step` | string | Current step name. |
| `agent` | string | Agent role executing the current step. |
| `phase` | string | High-level phase (`analysis`, `planning`, `execution`, ...). |
| `history` | HistoryEntry[] | Summarized records of prior steps (see below). |
| `thread` | ThreadRecord[] | The issue's **thread ledger** (issue #872): one classified, id-keyed metadata record per issue artifact (issue body, command, engine output, agent output, human feedback). Reconciled against the full comment list between runs; the prompt's `## Recent thread` is rendered from the relevant records. Body-marker bot-ness is anchored to the engine's own `GET /user` account (or a genuine bot account), so a forged marker cannot reach the trusted flow. |
| `pinned_comment_ids` | int[] | Comment IDs injected **verbatim** into the next agent's context; every other included comment is injected as a summary/excerpt. |
| `current_context` | object | Free-form shared data between agents (pending tasks, constraints, decisions, `last_run_status`, ...). |
| `parent_workflow` | string \| null | Parent workflow name when inside a sub-workflow. Derived view of the second-to-last `position` frame. |
| `parent_workflow_step` | string \| null | Parent step that mounted the sub-workflow. |
| `position` | StepRef[] | The run's full nested call-stack — flat, outermost-first; the last frame is the step actually executing (issue #638). Engine-owned, carried forward across transitions: entry appends a frame, an intra-workflow move replaces the leaf, return-to-parent pops it (issue #812). |
| `issue` | IssueInfo \| null | Static issue metadata: `number`, `url`, `title`, `author`, `repo`. |
| `pull_request` | PullRequestInfo \| null | Same shape as `issue`, for PR contexts. |
| `dispatch` | Dispatch \| null | Outcome + runtime preferences of the current agent (see [Dispatch Object](#dispatch-object)). |
| `resolution` | StepResolution \| null | Full context of the step-resolution decision (debugging): resolved role, prompt location, matched rule, applied config, timestamp. |
| `gate_decision` | GateDecision \| null | Latest engine-owned human-gate decision (issue #648): `status` (`approved`/`rejected`), `decided_by`, `decided_at`, `feedback`, `comment_id`, and the `position` hold instance it consumes. |
| `gate_history` | GateDecision[] | Append-only audit of every gate decision (issue #648). |
| `secret_scan` | SecretScan \| null | Secret-scan record for the run (issue #1347): what the pre-push and pre-post scans redacted, by location and rule — never the value. `null` on legacy blobs and on a run that never scanned. See [SecretScan](#secretscan). |

### HistoryEntry

| Field | Type | Description |
|-------|------|-------------|
| `step` | string | Step name. |
| `agent` | string | Agent role. |
| `summary` | string | One-line summary of what happened. |
| `comment_ids` | int[] | GitHub comment IDs of the step output (multi-part agent messages are posted as several comments; legacy snapshots storing a scalar `comment_id` are coerced to a list on load). |
| `inject_context` | bool | Whether the comment should be included in the next agent's context. |
| `artifacts` | string[] | Paths to artifacts produced by the step. |
| `pin` | bool | Whether this entry's `comment_ids` are injected verbatim (their ids are unioned into `pinned_comment_ids` during state enrichment). |
| `result` | string \| null | Reported result (`approved`, `rejected`, ...). |
| `dispatch` | Dispatch \| null | Routing decision emitted by this step (same shape as the top-level [Dispatch Object](#dispatch-object)); `null` for legacy entries that predate the field. Makes the history a replayable movement log. |
| `position` | StepRef[] | The mount stack recorded for this step (issue #638). After every run `history[-1].position` equals `WorkflowState.position`; faithful stacks let the terminal unwind recover the ancestor chain one level at a time (issue #812). |
| `metrics` | StateMetrics \| null | Metrics of **this step's** agent invocation (full `Metrics` payload; issue #792). `history[-1].metrics` is the single metrics authority. |
| `inputs` | StepInputRecord[] | The step's materialized deterministic inputs (issue #872): `name`, `binding` (`exec`/`str`/`ref`), `ok`, `detail`, the resolved `value` (capped at `MAX_VALUE_CHARS`), and a `truncated` flag. Empty for legacy entries. |

### ThreadRecord

One metadata-only provenance record per GitHub issue artifact (issue #872) —
the unit the reconciler dedups on and the renderer draws from. Bodies are **not**
copied into state; they stay in the thread.

| Field | Type | Description |
|-------|------|-------------|
| `kind` | string | `issue-body` \| `command` \| `engine-output` \| `agent-output` \| `human-feedback`. The `engine-output` / `agent-output` kinds are derived **only** for a bot author; a non-bot author can only be a `command` or `human-feedback`. |
| `id` | int | GitHub REST id (issue id or comment id). |
| `url` | string | `html_url` permalink. |
| `user_id` | int | Author's GitHub user id. |
| `user_login` | string | Author's login. |
| `user_name` | string | Author's display name (best-effort; REST payloads omit it, so usually empty). |
| `created_at` | string | ISO-8601 creation timestamp. |
| `author_association` | string | GitHub `author_association` (`OWNER`, `MEMBER`, ...). |
| `trusted` | bool | Whether a human-authored record (`command` / `human-feedback`) may be rendered as trusted context (allowlisted association **and** the run's trigger author); untrusted records appear only in the flagged unverified appendix. |
| `deleted` | bool | Set when the id vanishes from the fetched comment list (frozen record kept for audit). |

### StepInputRecord

Persisted form of one materialized step input (issue #872).

| Field | Type | Description |
|-------|------|-------------|
| `name` | string | Input name. |
| `binding` | string | Binding kind that produced the value (`exec`/`str`/`ref`). |
| `ok` | bool | Whether materialization succeeded. |
| `detail` | string | Failure detail (empty on success). |
| `value` | string | Resolved value, truncated to `MAX_VALUE_CHARS`. |
| `truncated` | bool | Whether `value` was capped. |

### SecretScan

Persisted secret-scan record (issue #1347), model
`engine/lib/workflow_state/sub_domains/secret_scan/secret_scan.py`. Written by
the pre-push git guard and the comment publish seam; the next comment renders a
warning from it. See
[features.md — Secret Scanning and Redaction](./features.md#secret-scanning-and-redaction-issue-1347).

| Field | Type | Description |
|-------|------|-------------|
| `status` | string | `clean` when nothing matched, `redacted` once a value was replaced. A redaction is permanent for the run: a later clean scan never resets it. |
| `findings` | SecretFinding[] | Every redaction, oldest first, deduplicated by location + rule. |
| `at` | string | Step the latest scan ran in (`""` when unknown). |

`SecretFinding` is `{file, line, rule}`: `file` is the path (or the comment
source label, e.g. `answer`), `line` the 1-based line inside it, `rule` the
scanner rule that matched. The matched value itself is never persisted.

### Annotated Example

```json
{
  "run_id": 1,
  "schema_version": 5,
  "workflow": "default",
  "step": "context",
  "agent": "context",
  "phase": "analysis",
  "history": [
    {"step": "analyze", "agent": "architect", "summary": "Issue analyzed, plan requested", "comment_ids": [1029384], "result": "advance", "dispatch": {"status": "advance", "task_hint": "context", "complexity": "high"}, "inputs": [{"name": "diff", "binding": "exec", "ok": true, "detail": "", "value": "diff --git ...", "truncated": false}], "metrics": {"run_id": "1bb4941e-0bbf-432b-b79c-0b408feea07f", "model_name": "default", "agent_role": "architect", "input_tokens": 8365, "output_tokens": 1143, "max_context_window": 0, "cache_hit_rate": 0.44, "cache_hit_tokens": 3680, "reasoning_tokens": 120, "tool_call_latency_ms": 19685.7, "agent_runtime_ms": 19685.7, "nb_tool_calls": 0, "tool_call_error_rate": 0.0, "review_fix_requests": 0}}
  ],
  "thread": [
    {"kind": "issue-body", "id": 5794187059, "url": "https://github.com/o/r/issues/501", "user_id": 12345, "user_login": "olivier-norture", "user_name": "", "created_at": "2026-10-01T00:00:00Z", "author_association": "OWNER", "trusted": true, "deleted": false},
    {"kind": "agent-output", "id": 1029384, "url": "https://github.com/o/r/issues/501#issuecomment-1029384", "user_id": 99, "user_login": "nebuko[bot]", "user_name": "", "created_at": "2026-10-02T00:00:00Z", "author_association": "NONE", "trusted": false, "deleted": false}
  ],
  "pinned_comment_ids": [],
  "current_context": {"last_run_status": "success"},
  "parent_workflow": null,
  "parent_workflow_step": null,
  "issue": {"number": 501, "url": "https://github.com/o/r/issues/501", "title": "write documentation", "author": "olivier-norture", "repo": "o/r"},
  "pull_request": null,
  "dispatch": {"status": "advance", "complexity": "high"},
  "resolution": {"role_name": "context", "matched_rule": "workflow:default/step:context", "timestamp": "2026-09-04T21:05:53Z"}
}
```

### Step Output Fields: Requirements Ledger and Coverage (issue #1257)

Two output fields carry the requirements ledger and its plan coverage as
markdown tables (see [ADR-0016](./adr/0016-requirements-ledger.md)).

**How to use.** The `analyze` step writes a `requirements` field: a table with
one row per ledger entry — ID (`R<n>` requirement, `K<n>` constraint,
`NG<n>` non-goal, `Q<n>` quality goal), kind, one atomic checkable statement,
a source (short quote or comment link), and an origin (`explicit` or
`inferred`). Mark inferred rows so the human gate can confirm or remove them;
ambiguities become `## Questions` entries with the default you proceed with —
never stop and wait. The `plan` step writes a `coverage` field: one row per
ledger ID with `covered by` (the decision or implementation step that covers
it) and `verified by` (the test name or check). Every R and K must appear;
a row may instead be `deferred: <reason>` (use it only for work genuinely out
of scope, with the reason). Each NG entry is checked as "not violated", and Q
entries rank the options in `## Approaches considered`.

**How it works.** The engine parses the IDs from the `requirements` body of
the analyze output and the `coverage` body of the plan output
(`src/nebuko/engine/ledger.py`). When the plan step's `output.fields`
declares `coverage`, the finalize path compares the enforced IDs (R and K
only — NG and Q are prompt/critique-checked, never refused) against the
covered and deferred rows; a missing ID refuses the finalize in the same turn
with `coverage missing: R3, K1` (sorted, comma-joined), like the no-report
refusal. The check is fail-open: no `coverage` field, no ledger in run state,
or an unparseable ledger (warning only) makes the check a no-op, so default
and legacy workflows are unaffected. Metrics emitted: ledger size, number of
`inferred` entries, and coverage refusals per run
(`LedgerMetricsCollector`).

---

## External Reference JSON

Contract for the fenced ```json block `@@context` emits inside
`### EXTERNAL REFERENCES` of its context report. It is an **array** with one
object per reference; the human-readable entries and this block must cover the
same references. This block is the access path for tool-less agents (e.g. `@@architect`)
([features.md — External Reference Sharing](./features.md#external-reference-sharing)).

| Field | Type | Description |
|-------|------|-------------|
| `url` | string | The reference URL. |
| `date` | string | ISO-8601 UTC fetch date. |
| `chunks` | string[] | Verbatim, unedited excerpts of the page relevant to the issue (≤ ~2,000 tokens per reference, ≈ ≤ 8,000 chars; ≤ ~20K tokens across the whole run). |
| `summary` | string | 1–3 sentences on the article's relevance/interest to the specific issue or question. |
| `score` | number | Float in `0.0`–`1.0`: level of interest/relevance to the issue (not source credibility). |

```json
[
  {
    "url": "https://docs.searxng.org/dev/search_api.html",
    "date": "2026-09-23T09:25:00Z",
    "chunks": ["SearXNG supports querying via a simple HTTP API ..."],
    "summary": "Documents the /search endpoint used by @@context; confirms results[].content is snippet-only.",
    "score": 0.9
  }
]
```

The block must be valid JSON: no comments, no trailing commas, no prose
outside the fence. There is no code model for this contract (prompt-only);
this table is the source of truth.

---

## Environment Variables Catalog

Variables the orchestrator sets/consumes per run:

| Variable | Set by | Description |
|----------|--------|-------------|
| `TARGET_NUMBER` | `event_normalizer.py` | Issue/PR number the run targets. |
| `TRIGGER_BODY` | `event_normalizer.py` | Raw text of the triggering issue body or comment. |
| `TRIGGER_AUTHOR` | `event_normalizer.py` | Author of the triggering event. |
| `EVENT_TYPE` | `event_normalizer.py` | GitHub event type (`issues`, `issue_comment`, `workflow_call`, ...). |
| `ROLE_NAME` | `resolve_config` / `resolve_workflow` | Resolved agent role (`architect`, `context`, `dev`, `review`, ...). |
| `PROMPT_LOCATION` | `resolve_config` / `resolve_workflow` | Path to the resolved prompt file. |
| `WORKFLOW_NAME` | `resolve_config` / `resolve_workflow` | Resolved workflow name. |
| `WORKFLOW_STEP` | `resolve_config` / `resolve_workflow` | Resolved current step name. |
| `WORKFLOW_NEXT` | `resolve_config` / `resolve_workflow` | Next step name after the current one. |
| `STEP_PROMPT_FILE` | `resolve_config` / `resolve_workflow` | Path to the step's standing instruction file (`steps[].prompt`). Empty when the step has no prompt. |
| `CONFIG_COMPLEXITY` | `resolve_config` | Effective tier for this run (`low`/`medium`/`high`): an explicit dispatch `complexity`, else the step's `steps[].complexity`, else `medium`. Drives `agents.<name>.complexity_overrides.<tier>` and the tier temperature floor (issue #787). |
| `CONFIG_HISTORY` | `resolve_config` | Thread-history mode (`last`/`full`): the `--history` flag (CLI, `/nebuko run agent` or `@@<agent> --history`) wins, else `agents.<name>.history`, else `last`. `full` injects the whole discussion — every human comment and agent output in order plus the issue body, under a character budget — for a run whose step declares no `inputs` (issue #1577). |
| `RUN_SCRIPT` | `resolve_config` | `"true"` when the resolved step is a deterministic `script` step (no agent runs). |
| `SCRIPT_PATH` | `resolve_config` | The step's `script.command` verbatim (executable or repo-relative script). |
| `SCRIPT_ARGS` | `resolve_config` | JSON array of the step's `script.args` argv entries (empty array when none); decoded with `json.loads` at spawn. |
| `SCRIPT_WORKING_DIR` | `resolve_config` | Repo-relative working directory for the script (from `script.working_dir`; empty → checkout root). |
| `SCRIPT_ENV` | `resolve_config` | JSON object of extra environment variables (from `script.env`; empty object when none), overlaid on the engine environment. |
| `SCRIPT_CHECKOUT` | `resolve_config` / `resolve_workflow` | Checkout the script runs on (from `script.checkout`): `session` (default) or `workflow` (issue #1327). |
| `SCRIPT_TIMEOUT_MINUTES` | `resolve_config` | Script timeout in minutes (empty → default 30). |
| `PARENT_WORKFLOW` | `resolve_config` / `resolve_workflow` | Parent workflow name when the run is nested in a sub-workflow mount; empty at top level. Derived from the second-to-last `position` frame. |
| `PARENT_WORKFLOW_STEP` | `resolve_config` | Step in the parent workflow that mounted a sub-workflow. |
| `WORKFLOW_POSITION` | `resolve_config` / `resolve_workflow` | Single-line JSON of the run's full mount stack (`WorkflowState.position`). |
| `WORKFLOW_POSITION_PATH` | `resolve_config` / `resolve_workflow` | Human-readable `wf/step\|wf/step\|...` rendering of `WORKFLOW_POSITION`. |
| `STEP_INPUTS` | `resolve_config` | Single-line JSON of a resolved step's typed-input wiring (issue #813): the consumer step's own bindings plus the call-frame chain (each frame's callee, call step and frozen bindings) derived from the carried-forward `WORKFLOW_POSITION`. Emitted only when the run actually wires something. Empty/absent otherwise. |
| `HISTORY_COMMENT_COUNT` | reusable workflow (`history_comment_count`) / `.nebuko/nebuko.yaml` | Thread-context bound (ADR-0003, issues #844/#872). Unset or non-positive → the prompt's `## Recent thread` renders the **full relevant flow** classified from the thread ledger; a positive N caps it to the last N relevant records (pinned comments always added on top). Precedence: workflow input > manifest `history_comment_count` > built-in default (5 for the loop guard's raw-history fallback). |
| `AGENT_CONFIG_PATH` | reusable workflow (`agent_config_path`) / `.nebuko/nebuko.yaml` / `/nebuko run workflow --config` | Path to the layered agent config. Precedence: per-run `--config` > workflow input > manifest `agent_config` > `agent-config.yaml`. |
| `AGENT_CONFIG` | `resolve_config` | Raw `--config` value of the run's `/nebuko run workflow` command (issue #1389); `build_output` persists it as `WorkflowState.agent_config` so later hand-off comments keep the same config. Absent when the run selected none. |
| `CIRCUIT_BREAKER_THRESHOLD` | reusable workflow (`circuit_breaker_threshold`) / `.nebuko/nebuko.yaml` | Bot-marker count that trips the circuit breaker. Precedence: workflow input > manifest `circuit_breaker_threshold` > `15`. |
| `PIN_COMMENT` | reusable workflow (`pin_comment`) / `.nebuko/nebuko.yaml` | Pin every agent step output comment. OR-ed: `true` from the input or the manifest's `pin_comment` wins. |
| `NEBUKO_BASE_BRANCH` | `.nebuko/nebuko.yaml` (`base_branch`) | Base branch for the scaffold, evidence checkout, PR finalizer and handoff branches (e.g. `master`). Precedence: `NEBUKO_BASE_BRANCH` > `GITHUB_BASE_REF` > remote `origin/HEAD` > `main`. |
| `DEBUG` | user (`DEBUG=true` in body) / flag | Enables verbose debug logging. |
| `OPENROUTER_API_KEY` | repo secret | LLM provider token (OpenRouter). |
| `LOCAL_VLLM_API_TOKEN` | repo secret (optional) | Local vLLM provider token. |
| `COMMANDCODE_API_KEY` | repo secret (optional) | CommandCode subscription token — see [subscription-plans.md](./subscription-plans.md). |
| `CLAUDE_CODE_OAUTH_TOKEN` | repo secret (optional) | Claude Code subscription token from `claude setup-token` — see [claude-code.md](./claude-code.md). Exported by the reusable workflow only when set, and `::add-mask::`ed. |
| `GH_PAT` | repo secret (PAT fallback only) | Fine-grained GitHub PAT used for git push and API calls when the Nebuko App is not installed. App-mode runs mint a short-lived installation token from the OIDC broker instead. |

`event_normalizer.py` emits `KEY=value` pairs (multi-line values use HEREDOC
form `KEY<<EOF ... EOF`) for `eval $(...)` consumption; `query_context.py`
writes to `GITHUB_ENV` the same way.

---

## Bot Marker Conventions

| Marker | Purpose |
|--------|---------|
| `<!-- bot-workflow-terminal -->` | Universal bot marker prepended (line 1) to every CI-posted comment. Makes human-vs-bot classification deterministic. Defined as `BOT_MARKER` in `github_client.py`. |
| `<!-- bot-agent-{name} -->` | Per-agent marker identifying which agent posted a comment (e.g., `<!-- bot-agent-architect -->`). Used by circuit breaker and metrics extraction. |
| `<!-- bot-agent-script -->` | Pseudo-role marker for deterministic `script` steps (issue #541): the step output is posted under this fixed tag so repeated runs update rather than duplicate, and circuit-breaker marker counting stays intact. |
| `<!-- AGENT_RUN_CONFIG ... -->` | Dispatch sentinel — see [AGENT_RUN_CONFIG](#agent_run_config). Canonical regex in `validate_output.py`: `<!--(?:[ \t])*AGENT_RUN_CONFIG[ \t]+(\{.*?\})(?:[ \t])*-->` (single-line, no DOTALL). |
| `<!-- WORKFLOW_STATE_START -->` ... `<!-- WORKFLOW_STATE_END -->` | Collapsed JSON workflow-state section — see [WORKFLOW_STATE v1](#workflow_state-v1). Per-step agent metrics live in its `history` entries. |
| `<!-- po-agent-state: round=N,status=S -->` | Issue-refinement agent state markers (see `AGENTS.md`). |

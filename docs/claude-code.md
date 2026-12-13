# Claude Code backend

A role can run through [Claude Code](https://claude.com/claude-code) instead of
the OpenHands model loop. Claude Code brings its own tools, context management
and model calls; the engine around it (workflow routing, the closing report,
publication, hooks) stays Nebuko's. You can bill your own Claude subscription or
an API key.

The runtime is the official `claude-agent-sdk`, which drives the plain `claude`
binary in headless mode and hosts an **in-process MCP server** for the engine's
tools — no sidecar, no out-of-process bridge. See
[architecture.md § Harness Port](./architecture.md#harness-port-issue-1368) for
the seam itself.

For how this run is triggered and where the engine runs (repo secrets, a PAT or
the CLI), see [triggers-and-modes.md](./triggers-and-modes.md).

## Quick start (hosted runner)

1. Mint a long-lived subscription token with `claude setup-token` and copy it.
2. Store it as the repository secret `CLAUDE_CODE_OAUTH_TOKEN`
   (*Settings → Secrets and variables → Actions*).
3. Start from the tracked profile
   [`agent-config-anthropic.yaml`](../.nebuko/agents/agent-config-anthropic.yaml)
   (every role on `backend: "claude-code"`), or switch individual roles as
   shown below.

The reusable workflow declares the secret and exports it into the job
environment **only when it is non-empty** (`::add-mask::`ed, never echoed), so
an empty value can never shadow a token the runner already provides. The
comment trigger workflow forwards it (`secrets: CLAUDE_CODE_OAUTH_TOKEN`), and
the engine removes it from the environment of every backend except
`claude-code` before the agent is built — an OpenHands run in the same workflow
never has it, so a prompt-injected agent cannot exfiltrate it through the
`terminal` tool.

Then comment `/nebuko run workflow --name default` on an issue.

> **Every agent that uses the claude-code provider must say
> `backend: "claude-code"`.** That covers `CLAUDE_CODE_OAUTH_TOKEN` *and* a
> `claude-code/*` model path, including `complexity_overrides.<tier>.model`
> swaps. The default backend is `openhands`, so an agent that only points its
> model at the provider is a config error. A subscription token may only be
> exercised by the unmodified Claude Code binary (ADR 0017 rule 1); running it
> through the OpenHands/litellm loop risks the account being banned. It is
> enforced twice: `lint-config` rule
> [`C12`](./lint.md#c12-claude-credentials--subscription-tokens-are-binary-only)
> and a terminal run-time refusal (`ClaudeCredentialError`) before any provider
> call. The metered `ANTHROPIC_API_KEY` lane is fine with `claude-code/*` model
> paths. Detection is by env-var name and model prefix, so an unusual spelling
> can slip through (see #1394).

> **Billing.** A subscription token bills the seat that minted it. Only use it
> in a repo where you are the triggerer; for shared/org automation use
> `ANTHROPIC_API_KEY` (Console) instead. The reasoning, the rejected
> alternatives and the compliance rules are in
> [ADR-0017](./adr/0017-claude-code-subscription-credential-strategies.md).

## Per-user credential repo (`nebuko init claude-code-repo`)

To keep your subscription token out of a shared repository, run the setup
command from a terminal where `gh` is logged in as the account that owns the
runs:

```bash
nebuko init claude-code-repo               # --pin-ref <ref> (default: main)
```

It creates a private `<your-login>/nebuko-personal` repository, asks for
your `claude setup-token` value and stores it only as that repo's
`CLAUDE_CODE_OAUTH_TOKEN` secret (piped to `gh secret set`; Nebuko never stores
or logs it), writes a thin workflow pinned to the reusable workflow's commit
SHA, and prints the GitHub App installation link to finish the setup.

The generated workflow refuses to run unless the triggering actor is the
repository owner, so only you can start a run in that repo. An existing repo is
refused before anything is written; a missing token creates nothing.

The workflow forwards every provider secret the reusable workflow accepts
(`MISTRAL_API_KEY`, `OPENROUTER_API_KEY`, `COMMANDCODE_API_KEY`,
`CHEAPERINFERENCE_API_KEY`, `OPENCODE_GO_API_KEY`, `LOCAL_VLLM_API_TOKEN`,
`BRAVE_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`), so a secret stored on the personal repo
reaches the engine.

### Pin states

A personal repo is in one of three states:

| State | Caller `uses:` ref | How it gets there | Update |
|-------|--------------------|-------------------|--------|
| Following latest | `latest` (moves to each stable release) | Created from `nebuko/nebuko-personal-template` | `--update` reports nothing to do; `--update --pin` pins it |
| Pinned | a full commit SHA, with a `# nebuko vX.Y.Z` comment after `--update --pin` | `nebuko init claude-code-repo`, `--update --pin`, or `--update --pin-ref <ref>`, or the setup page | `--update` re-renders at its current pin; `--pin-ref <ref>` moves it to another ref |
| Pinned and old | an older SHA | A pin made before the latest release | Run `--update --pin` (or `--update`) to move it |

Following `latest` runs each new release with your own `CLAUDE_CODE_OAUTH_TOKEN`;
pin the repo if you want to choose when a release reaches it (ADR-0017 amendment, #1487).

```bash
nebuko init claude-code-repo --update            # re-render at the current pin (or --pin-ref <ref>)
nebuko init claude-code-repo --update --pin      # pin to the current release commit
```

`--update` opens a pull request from `nebuko/update-pin` that changes only
`.github/workflows/nebuko-run.yaml`. It needs the `workflow` scope on your `gh`
token (`gh auth refresh -s workflow`). A repo that follows `latest` is reported as
having nothing to update unless you pass `--pin`.

The template repository `nebuko/nebuko-personal-template` is static: its caller
workflow follows the moving `latest` tag, so it is not republished on each release. A
maintainer publishes it once by rendering it with the engine and pushing the result.
The default render ref is `latest`:

```bash
nebuko init claude-code-repo --render-to ./nebuko-personal-template
```

### Dispatch payload fields

A continuation dispatched to your repo may carry two optional `client_payload`
fields, read by the engine from the event (not forwarded through `with:`):

- `step`: the workflow step to run. Missing or blank runs the first step.
- `agent_config`: the agent config file name to run that step with. It is matched
  by name against the configs found in the repo; paths and unknown names are refused.

Both are only valid with a `/nebuko run workflow` prompt; any other prompt is
skipped with `dispatch step/agent_config require a /nebuko run workflow prompt`.

A `step` dispatch is a `run workflow` entry. `_resolve_human_path` in
`resolve_route.py` enters the step without calling `_gate_pending` or `_armed_gate`,
which only the resume, outcome and bot paths consult, so the dispatch does not check
a gate lock. A `/nebuko approve gate` comment on the org issue cannot release a gate
for a user-repo workflow (see Known limits). A dispatched `approve gate` to the
personal repo can, when it comes from the repository owner with write access on the
project repo (ADR 0017, issue #1482).

- `single_step`: `true` runs exactly one step and stops, as before single-job mode.
  The same switch is `WORKFLOW_SINGLE_STEP=1` in the job environment.

### Single-job user-repo runs

While the lane is `user-repo` on a `repository_dispatch`, the engine runs the
whole workflow in one job: each automatic step runs in the same process after the
previous one, with a fresh engine and thread snapshot, and posts its own comment
without the `<!-- workflow-continue -->` token (only `<!-- bot-workflow-terminal -->`).
The loop stops at the first of:

- a gate or hold, a failed step, a refusal, or the terminal step (the engine posts
  its own notice) — a standalone `run agent` / `@@agent` turn also ends here,
  unless the agent hands off (issue #1594);
- a new human comment on the issue (it is left in the thread, not acted on);
- the step cap `WORKFLOW_MAX_STEPS` (default 6);
- the wall-clock budget `WORKFLOW_WALL_CLOCK_S` (default 3000 s): a step starts only
  if `elapsed + step budget` fits, where the step budget is
  `AGENT_SOFT_TIMEOUT_MINUTES` + `WIND_DOWN_TIMEOUT_MINUTES` (defaults 20 + 8 = 28 min
  when unset: the soft run and its wind-down). Before each step the token is checked
  with a cheap authenticated read; a 401 stops the run.

The driver posts a notice only for the stops it causes (human comment, step cap,
wall clock, expired token, unreadable thread). Each notice says how to continue
today: dispatch the next step with `step=<next step>`. `/nebuko resume` is the route
only once the token broker routes human comments to dispatches (token-broker#53
slice 1); until then the lane-binding guard refuses it.

In loop mode `timings.json` is a JSON list with one record per step
(`{"step": N, ...phase timings}`), and the metrics file is per step
(`metrics-<run_id>-step-N.json`).

`WORKFLOW_SINGLE_JOB=1` turns the loop on for any lane; `WORKFLOW_SINGLE_JOB=0`
turns it off.

### Lane and re-baseline troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Bot continuation refused with `lane-binding`: "runs in the user-repo lane" | The workflow started in `<login>/nebuko-personal`, and this run is in another lane | Resume in `<login>/nebuko-personal` |
| Refused with `lane-binding`: "no trusted workflow state" | The thread's state comments are not from `nebuko[bot]`, or the hand-off is undecodable | Resume in the owner's repo, or start over with `/nebuko run workflow` |
| Fresh `/nebuko run workflow` still refused on a later step | Not expected: a fresh run re-baselines the lane to shared | Report it; it is a regression |
| State shows `lane: user-repo` after a re-baseline | `lane_changed_from` / `lane_changed_by` record the move | Expected: the starter moved the lane on purpose |

## Lane D: per-user repo (manual dispatch and troubleshooting)

Operator notes for the per-user repo above, from the manual dispatch runs (tracked
in #1388 and #1099). Until the bridge is deployed, every run is started by hand.

### Setup

- Run `nebuko init claude-code-repo` (optional `--pin-ref <ref>`, default `main`)
  where `gh` is logged in as the repo owner.
- The token comes from the `CLAUDE_CODE_OAUTH_TOKEN` env var if set, otherwise
  from a hidden prompt. Produce it with `claude setup-token`.
- The command refuses if `<login>/nebuko-personal` already exists.
- Install the GitHub App on that repo only:
  <https://github.com/apps/nebuko/installations/new>. This is needed for the
  bridge, **not** for the manual dispatch below.

### Workflow template

`.github/workflows/nebuko-run.yaml` is rendered by `render_workflow`:

| Field | Value |
|-------|-------|
| `on` | `repository_dispatch`, type `nebuko-run` |
| `owner-guard` job | asserts `client_payload.actor == github.repository_owner` (guard 4) |
| `with:` `prompt_body` | `client_payload.prompt_body` |
| `with:` `org_repo` | `client_payload.org_repo` |
| `with:` `issue_number` | `client_payload.issue_number` |
| `with:` `agent_config_path` | `agent-config-anthropic.yaml` |
| `with:` `wake`, `wake_reason`, `child_run` | `client_payload.<field>` (per-epic serialisation) |
| `with:` `child_issue`, `wake_note`, `review_rounds` | `client_payload.<field>` (which epic task the wake blocks, issue #1580) |
| `secrets:` `CLAUDE_CODE_OAUTH_TOKEN` | the user repo's own secret |
| `secrets:` `GH_PAT` | `client_payload.gh_token` (org-repo token, see below) |

- **Pin.** `uses:` must name a full 40-character commit SHA, because `uses:`
  cannot track a branch. `render_workflow` rejects anything else.
- **Bump.** There is no bump command. Resolve the new SHA with
  `gh api repos/nebuko/nebuko/commits/main --jq .sha`, edit the `@<sha>` in
  `nebuko-run.yaml`, and commit. Re-running `init` will not help, because it
  refuses an existing repo.

### Manual dispatch

```bash
gh api repos/<login>/nebuko-personal/dispatches \
  -f event_type=nebuko-run \
  -f 'client_payload[actor]=<login>' \
  -f 'client_payload[org_repo]=<org>/<repo>' \
  -F "client_payload[issue_number]=<N>" \
  -f 'client_payload[prompt_body]=/nebuko run workflow' \
  -f "client_payload[gh_token]=<org-repo token>"
```

- The agent reads the target issue's title and body; the prompt is only the command.
- `actor` must equal the repo owner, or guard 4 fails the run.
- Optional fields:
  - `-f 'client_payload[step]=<step>'` runs that step. It needs the
    `/nebuko run workflow` prompt above.
  - `-f 'client_payload[agent_config]=agent-config-anthropic.yaml'` runs the step
    with that agent config.
  - `-F 'client_payload[single_step]=true'` runs exactly one step and stops. Send it
    only to turn the loop off: never send the string `"false"`; any non-empty value
    turns it on.
- **Warning:** the org-repo token in `gh_token` is visible to the repo owner in
  the run. Use a short-lived token (see below).

### Org-repo token requirements

Until the bridge mints the token:

- Fine-grained token, resource owner = the org, scoped to the target repo only.
- Permissions: Issues, Pull requests and Contents, read and write.
- The org may need to approve the token before it works.
- Fallback: a classic `repo` PAT. It needs SSO authorization for the org.
- Use a 1-day expiry and revoke the token after the run.
- See [adoption.md](./adoption.md) and [nebuko-init.md](./nebuko-init.md) for
  the general setup; they are not repeated here.

### Troubleshooting

Each row cites the issue or PR that fixed the symptom, or the Lane D runs that showed it when no fix exists yet.

| Symptom | Cause | Fix reference |
|---------|-------|---------------|
| `run-task` skipped, run is green | The workflow in the user repo predates #1426, or the event is not `repository_dispatch` `nebuko-run` | #1426 |
| `Bad credentials` at checkout | `gh_token` is invalid, expired or truncated. Check it with `GH_TOKEN=<token> gh api repos/<org>/<repo>/issues/<N>` | Open. Lane D runs 44302540158–44332921102 on olivier-norture/nebuko-personal (per-run URLs not recorded; no fix issue) |
| 404 on comments, issue or labels | The token is not scoped to the org repo or lacks Issues permission, or the engine is older than the fixes in #1429 and #1431 (issues #1428, #1430). The log line `[phase:repo] target repo ...` shows which repo the engine uses | #1429, #1431 |
| `Failed to authenticate ... 401 OAuth access token is invalid` | `CLAUDE_CODE_OAUTH_TOKEN` expired or revoked; rotate it with `claude setup-token`. #1434 (closed) only makes this a distinct error; it does not refresh the token | #1434 (error reporting) |
| `refusing to push the base branch` | A dispatch run without a feature branch to push to | Open. No fix issue yet (the dispatch-branch issue is not filed). #1432 is a different symptom (a successful analyze reported as failed) and is not a fix for this row |
| `run refused: rule 'lane-binding' failed (no trusted workflow state ...)`, posted by nebuko[bot], label `nebuko:refused` | The org workflow tried to run or continue a workflow that belongs to a user repo. Expected for any org-side command on such an issue; the refusal is the safety net. One extra such comment right after the first hand-off is a known wake-up of the org workflow | #1443, #1450 (merged); #1459 (open) |
| skip `dispatch step/agent_config require a /nebuko run workflow prompt` | `step` or `agent_config` was sent with another prompt | #1449 |
| A PR is not opened although commits were pushed to the feature branch | Observed once in a dispatch run; cause not identified yet. Open the PR by hand: `gh pr create --head <branch> --base main --body "Closes #<N>"` | Open. Lane D runs 44302540158–44332921102 on olivier-norture/nebuko-personal (per-run URLs not recorded; no fix issue yet) |

### Known limits

Current behaviour and the follow-ups still open:

- The loop runs in one job on the user repo until a gate, a hold, a failure, a
  human comment, the step cap (6) or the wall-clock budget stops it (see
  "Single-job user-repo runs"). After a stop the owner dispatches
  `step=<next step>`. Bot-started continuations are not routed to the user repo yet: the
  design issue #1433 is closed, but the routing is still open.
- Comment commands on the org issue never use the user's credential. The org
  workflow cannot run a user-repo workflow, so `/nebuko approve gate` and similar
  comments are refused with `lane-binding` and the approval is NOT recorded. The
  owner dispatches `/nebuko approve gate` to the personal repo instead (issue #1482;
  the project-repo permission lookup must be measured once, see ADR 0017). The
  `step=<next step>` dispatch does not check the gate lock (see "Manual dispatch").
- The bridge is not deployed (token-broker#53).
- Per-run Actions minutes apply to the user's repo. The 6 h job cap applies to
  the single job, so the wall-clock budget (`WORKFLOW_WALL_CLOCK_S`, default 3000 s)
  is what bounds a loop run.

Update this section after the dispatch-branch issue (not yet filed) and the
continuation routing land. #1388's done-when criterion that every troubleshooting row
links to its run stays open until per-run URLs are recorded.

### Credential rules

- The secret lives only in the user's repo. Never store it in a shared repo.
- Guard 3 (`nebuko-workflow.yaml`): schedule, actor-less and bot-started runs
  are refused. Bot continuations are allowed only under the rule from #1427.
  A `repository_dispatch` created by the broker's bot is attributed to
  `client_payload.actor` when it equals `github.repository_owner`; any other
  payload actor is refused (ADR 0017, #1490).
- Guard 4 (`owner-guard` job): asserts `client_payload.actor` equals the
  repository owner before any job that can reach the token.
- Never use the shared org token for a user-started workflow. The repo owner
  can read it during the run.

## Per-role switch

```yaml
providers:
  claude-code:
    api_url: "https://api.anthropic.com"
    api_token_env: "CLAUDE_CODE_OAUTH_TOKEN"

llms:
  claude-sonnet:
    model_path: "claude-code/sonnet"   # last segment = Claude Code model alias
    provider: "${providers.claude-code}"

agents:
  dev:
    backend: "claude-code"             # required for claude-code/* models
    model: "${llms.claude-sonnet}"
```

Roles can be mixed: only the ones that say `backend: claude-code` use it. The
last segment of the model's `model_path` is the Claude Code model alias
(`sonnet`, `opus`, `opus[1m]`, `haiku` or a full id such as `claude-opus-5`).
`api_url` is unused by this harness; only `api_token_env` matters.

## How a step runs

| Stage | OpenHands backend | Claude Code backend |
|-------|-------------------|---------------------|
| Work loop | SDK `Agent`, Nebuko tools | `claude-agent-sdk` drives the headless `claude` binary; Claude Code's own tools |
| System prompt | Nebuko's static prompt | Claude Code's own, plus `CLAUDE.md` / `AGENTS.md` and a short engine preamble |
| Dynamic context (team, exit rules) | system suffix | same suffix, sent with the user message |
| Engine tools | native SDK tools | in-process MCP server, surfaced as `mcp__nebuko__*` |
| Verdict and report | `finalize` tool call | `mcp__nebuko__finalize` tool call in a dedicated closing turn |
| Missing verdict | dispatch recall | same bounded recall passes |
| Timeout | watchdog + wind-down | same: the watchdog interrupts the session, never closes it |

The closing turn narrows the tool surface to `mcp__nebuko__finalize` (enforced
by a `PreToolUse` hook) and asks for the same `turn_outcome` the `finalize` tool
takes (`appreciation`, `hold_kind`, `agent_call`, `round`, `note`, `complexity`,
`pin`); it is validated and recorded identically on both backends.

The closing prompt is built by `build_closing_prompt` in
`nebuko.engine.harness.base`, the same builder the OpenHands backend uses, so
both backends carry one outcome rule block (`CLOSING_OUTCOME_RULES`): `hold`
means blocked and needs a human, and finished work is `approved`. The recall
prompt states the same rule. If a step ends `hold` with a note that says the
work is complete or delivered, the engine logs a `step … ended 'hold' but its
note says the work is done` warning naming the step and model. Routing is
unchanged; the warning only makes a parked finished step visible.

## Differences to know about

- `temperature`, sampling and `token_budget` are ignored: Claude Code owns its
  tools and compacts its own context.
- A role's declared `tools` map onto the Claude Code built-ins that serve the
  same role (`terminal`→`Bash`, `read`→`Read`, `edit`/`file_editor`→`Edit`,
  `write`→`Write`, `task_tracker`→`TodoWrite`); `think` and `finish` have no
  equivalent. The engine tools (`finalize`, `terminal_batch`,
  `complexity_review`, `fetch_comment_bodies`, `report_scaffold_branch`) are
  served by the in-process MCP server.
- `discover`-mode skills are a config error on this backend (the SDK's skill
  catalog is not wired); `inject`-mode skills still travel in the prompt.
- Declared `mcp_servers` become SDK stdio configs, so MCP tokens keep flowing
  through the same secret slots.
- The permission mode is `acceptEdits`: Claude Code can edit files and run
  commands in the checkout. Run it on a disposable runner, not a machine you
  care about.
- The SDK ships the `claude` binary in its wheel, so no Node.js or `npx`
  install is needed — `uv sync --extra runtime` is enough.
- The live `claude` smoke test is opt-in (`NEBUKO_LIVE_CLAUDE=1`) and never
  runs in CI.
- Metrics parity with OpenHands:
  - `input_tokens` is the total prompt side, `input + cache_read + cache_creation`,
    matching OpenHands where prompt tokens include cached ones. The governor's
    `high-token-burn` threshold reads this value. The raw split is kept in
    `cache_hit_tokens` (cache reads) and the cache-write field.
  - Each Claude Code `tool_use` is recorded as an action and its `tool_result` as
    an observation, so `nb_tool_calls`, `tool_calls_per_tool` and the tool error
    rate are counted the same way as for OpenHands. The governor's `large-scope`
    threshold therefore fires for this backend.
  - The analyze/finalize summary is the agent's final text, truncated to 300
    characters, as on OpenHands. Neither backend has a separate summary field, so
    the engine does not fill a default. A bare summary means the agent gave none.

## Structured closing output (opt-in)

Set `structured_output: true` on a `claude-code` agent and its closing turn also
fills the step's `output:` fields through the SDK's `output_format`. It is off by
default. `finalize` still carries `report` and `turn_outcome`; the schema covers
the output fields only (`OutputContract.json_schema()`):

- text fields are strings; optional fields may read `not applicable`;
- table fields are arrays of rows keyed by their columns (or `not applicable`);
- the `requirements` ledger must carry at least one R/K/NG/Q row, so a ledger-less
  report takes the same single retry, then the missing-ledger notice.

Any structured failure (`is_error`, `error_max_structured_output_retries`, a missing
`structured_output`, a payload the contract rejects, or a session that cannot be
resumed) falls back to the prose-marker closing.

**How it runs.** `output_format` is a client-level option, so enabling it on the
session would constrain every work turn. The work turns run on the normal client;
the closing turn resumes the same Claude Code session in a fresh client with
`output_format` set. `StructuredOutput` is denied on work turns and is allowed in
the closing turn only after `finalize` has recorded a result.

**Measured** (`claude-agent-sdk` 0.2.179, the SDK default model, throwaway scripts
outside the repo; the findings are the basis for the design above):

| Probe | Result |
|---|---|
| `output_format` on a whole session, `StructuredOutput` denied on the work turn | 4 turns, about $0.017-0.019, against 1 turn and about $0.004 without (n=2, toy prompt) |
| `StructuredOutput` called before `finalize` | the turn ends; `finalize` never runs (n=1) |
| `finalize` first, then `StructuredOutput`, gated on the recorded result | both run; `structured_output` is populated (n=5 across runs) |
| Resumed closing client keeps the work turn's context | yes (recalled a word from the work turn) |
| Closing turn, prose vs structured, same harness path (n=2 each) | prose: 2.8-3.4 s, 319-453 output tokens, about 15k cache-read tokens. Structured: 4.5-4.6 s, 535-559 output tokens, about 2.1k cache-read tokens. Work + closing cost about $0.042-0.043 structured, against $0.011-0.034 prose (prose totals are session-cumulative) |

Not measured: a real nebuko step with and without the option (the figures above are
a two-turn toy session); the SDK's own validation of the ledger pattern; permission
modes other than `acceptEdits`; models other than the default.

**SDK floor.** `claude-agent-sdk>=0.2.179`, the version the runs above were made on.
`output_format`, `resume` and `ResultMessage.structured_output` are present in the
SDK from 0.1.7, but 0.1.7 has no `tools` option and a plain query fails on 0.1.18
in this environment, so the floor is pinned to the verified version rather than the
introduction version.

## Self-hosted runners

Running on your own machine, with the token kept in the runner's private `.env`
instead of a GitHub secret (ADR-0017's Lane R), is **not implemented yet** —
`nebuko init anthropic-local-runner` is tracked as a follow-up (#1393). Until
then use the hosted path above, or a normal `runs_on: "self-hosted"` runner that
exports `CLAUDE_CODE_OAUTH_TOKEN` in its own environment.

## Runner strategy (`runner_strategy`)

The reusable workflow's `runner_strategy` input picks where jobs run:

- `static` (default): jobs run on `runs_on`.
- `per-user`: jobs run on a runner labelled `nebuko-<event author login>`, so
  each user's Claude Code token stays in that user's runner environment.

The workflow refuses these combinations with an error:

- `per-user` together with the shared `CLAUDE_CODE_OAUTH_TOKEN` secret.
- `per-user` with a static `runs_on` starting with `nebuko-`.
- The claude-code backend (a `CLAUDE_CODE_OAUTH_TOKEN` is passed) for bot,
  schedule or actor-less events. Use the API-key lane for those runs.

Credentials reach steps through `env`, never through `with:` inputs (ADR-0008).
A caller-provided `GH_PAT` is used directly and skips the OIDC token broker.

## Lane flags and personal config (issue #1479)

- Add `--personal` to a `/nebuko run|resume|approve gate|reject gate` comment to
  run it on your own credential and agent config (`nebuko-personal` repo).
  `--project` moves a personal run back to the project lane. Both together is
  refused. A flagless command or agent mention on a personal thread is refused;
  name the lane you want with the flag. Plain prose on that thread gets no reply.
- Personal runs take their agent config only from `nebuko-personal`
  (`.nebuko/agents`) or the shipped defaults. The project's `.nebuko/agents` is
  not used, so a project's dedicated dev prompt does not apply to personal runs.
- `nebuko-personal/.nebuko/nebuko.yaml` reads only `agent_config` and `access`;
  other keys are ignored with a warning. `access:` is a list of `owner/repo`
  names the token broker may request credentials for, so the agent can read
  them (for example `gh issue list -R <repo>`). It is a request only. The
  broker checks the personal lane as follows: the commenter needs at least read
  on the extra repository; the run's ref is not checked; the extra repository's
  `.nebuko/access.yaml` is not checked. Both lanes also require the same owner
  as the project, the App installed on the extra repository, and at most 20
  entries (see [Cross-repository access](configuration.md#cross-repository-access)).
- A config that needs a secret the personal repo does not provide stops the run
  with the missing secret's name.
- The project's caller workflow skips only the exact one-flag `--personal`
  shapes; any other comment with the flag starts a runner, and the engine skips
  it without a reply (or answers a malformed command with its usage hint).
- The personal repo checkout (`.nebuko-personal`) is not yet done by the reusable
  workflow (issue 1483). Without it, a personal run reads only the shipped
  `defaults/agents`, and its first comment says the checkout is missing.


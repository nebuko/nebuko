<!-- nebuko:section 0 -->
# Epic #1627: Nebuko on Harbor benchmarks (SWE-bench Verified/Pro, Terminal-Bench 2)
Status: proposed (revision 3, record then publish). Approval pending.
<!-- /nebuko:section -->

<!-- nebuko:section 1 -->
## 1. Context
- Harbor launches an agent inside a task container. Nebuko is GitHub-issue driven.
- `PlatformAdapter` is the single platform seam; `LocalAdapter` is network-free (run dir: `trigger.json`, `journal.md`, `state.json`, `latest_answer.md`, `console.txt`). `--adapter local --run-dir` exists in `run_loop.main` but is undocumented and unverified end to end.
- `ensure_pr.py` calls `git`/`gh` directly (no adapter indirection). `git` is acceptable; `gh` is GitHub-specific and needs a forge port later (follow-up issue). v1 adds `--offline` (`NEBUKO_OFFLINE=1`), which disables fetch, pull, push and `gh`.
- Nothing about Harbor, SWE-bench or Terminal-Bench exists in the repo. The Harbor agent interface is unverified (T1).
- Requirement from the owner: v1 runs the Harbor way, with no GitHub during the benchmark. Nebuko material (tasks, answers, close summary, patch) is extracted after the run to build an issue. v2 (out of scope): a Nebuko workflow that starts the bench from an issue.
<!-- /nebuko:section -->

<!-- nebuko:section 2 -->
## 2. Goals / non-goals / requirements
- R1: Harbor can run Nebuko as an agent on a task container.
- R2: Each trial is visible as a GitHub issue: tasks, agent answers, close summary.
- R3: The solution is available as a patch in the run dir. A PR in a target repo is an optional extra of `nebuko publish`, only when an issue is built from the traces (Harbor may run the trial without network).
- R4: Benchmark runs use `--offline`: no remote operation (fetch, pull, push, `gh`). GitHub can neither fail nor alter a trial.
- R5: No human gate in bench runs.
- R6: Bench chain is the default chain minus the human gate: analyze → context → plan → implement → review. The workflow name is a CLI flag.
- R7: The trial holds no GitHub token and no secret is written to the run dir, logs or patch. `nebuko publish` is run manually after the bench, with the narrowest token (one repo, issues only). A workflow wrapping Harbor and publish is a follow-up, once the orchestration is known.
- R8: LLM and network reachability are Harbor's concern; the shim does no preflight and no per-trial cap.
- K1: `github` and `local` adapters and default workflows are unchanged.
- NG1: No hosted execution (ADR-0019). NG2: No leaderboard/scoring code. NG3: No Harbor fork.
- Q1, Q3, Q4: see section 9.
<!-- /nebuko:section -->

<!-- nebuko:section 3 -->
## 3. Decision
Option 1 only: record, then publish. A live mirror adapter and starting Harbor from an issue are dropped.
1. Harbor agent shim (`integrations/harbor`) installs Nebuko and runs the engine headless with the `local` adapter. The run dir, in a dedicated nebuko folder, is the only output.
2. `nebuko publish --run-dir D --repo R` replays a run dir into a GitHub issue: task as body, journal entries as comments, close summary, and `solution.patch` as a collapsed comment (issues take no attachments). v1 makes no PR. Publishing is separate from the trial, so GitHub never affects a trial.
3. `bench.yaml`: analyze → context → plan → implement → review, no human gate, automatic close summary.
4. `--offline` flag (`NEBUKO_OFFLINE=1`): disables every remote operation (fetch, pull, push, `gh`) and implies patch mode: `ensure_pr` writes `artifacts/solution.patch`. Without it behaviour is unchanged. Follow-ups: forge port (e.g. GitLab); `publish` opens a PR from `solution.patch`; wrapper workflow (Harbor, then publish); start a run from a saved state; v2 bench started from an issue.
<!-- /nebuko:section -->

<!-- nebuko:section 3.1 -->
## 3.1 Alternatives considered
| Approach | Pros | Cons | Verdict |
|---|---|---|---|
| Record with `local` adapter, then `nebuko publish` | Harbor-launchable, no token or network in the trial, GitHub cannot affect a trial | Issue appears after the run, not live | ✅ |
| Live `mirror` adapter (dual write) | Live issue view | Token and network in the trial, new adapter, two writers | no |
| Dedicated adapter only (GitHub as authority) | Simple | Needs network and a token per trial; GitHub outage fails trials | no |
| Dedicated workflow only | Small | Harbor cannot launch it | no |
| Start the bench from an issue (v2) | Native Nebuko view | Harbor owns the trial lifecycle | later |
<!-- /nebuko:section -->

<!-- nebuko:section 4 -->
## 4. Architecture details
Flow: Harbor → `NebukoAgent` (shim) → writes `trigger.json` → `nebuko run workflow --name bench --adapter local --offline --run-dir D` → engine loop → `LocalAdapter` writes the run dir (`<seq>_<step>.md`, `journal.md`, `latest_answer.md`) → `ensure_pr` in patch mode writes `artifacts/solution.patch`. Later, outside the trial: `nebuko publish --run-dir D --repo R` builds the GitHub issue.
- Authority: the run dir is the only record. Nothing is sent to GitHub during the trial.
- Publish failures never affect a trial; `published.json` makes a re-run resume.
- Bench workflow: bounded review rounds; the last step posts a close summary.
<!-- /nebuko:section -->

<!-- nebuko:section 5a -->
## 5a. Interface contract
**(a) T4→T5 patch artifact.**
- Written by `ensure_pr` in patch mode (implied by `--offline`) via `adapter.write_artifact("solution.patch", text)`. It lands at `<run-dir>/artifacts/solution.patch`. T1 confirms that `artifact_dir()` resolves there; if not, T1 records the real path and T4/T5 use it.
- Format: UTF-8 unified diff from `git diff --binary <base>` (working tree vs base commit, incl. new files via `git add -N`). Empty file means no change.
- Companion `<run-dir>/artifacts/base_commit.txt`: the base sha, one line.
- Patch mode makes no push and no `gh` call. Secrets are stripped from the file: none are ever put in it by Nebuko.
- T5 reads this path only, and copies it unchanged to Harbor's log dir.

**(b) T2 `nebuko publish`.**
- `nebuko publish --run-dir D --repo R` replays a finished run dir into a GitHub issue after the run: task as body, one comment per journal entry in order, close summary, `solution.patch` as a collapsed `<details>` comment, then closes. No mirror adapter, no dual write. `published.json` (`{"repo","issue_number","posted":N}`, no token) makes a re-run resume without duplicates.
- Token: `NEBUKO_PUBLISH_TOKEN` (one repo, issues only) or ambient `gh` auth; never written to the run dir. Issue title `[bench] <dataset>/<task_id>`.

**(c) Outputs** in `<run-dir>`: no new format. Each agent output is `<run-dir>/<run_sequence>_<step_name>.md` (e.g. `6_implement.md`, then `7_implement.md` after a timeout), plus `latest_answer.md`, `journal.md` and `artifacts/solution.patch`. Run dir: `./.nebuko-bench/runs/<dataset>/<task_id>/` (root override `NEBUKO_BENCH_RUNS_DIR`), kept after the trial. Env in: `NEBUKO_OFFLINE`.

**(d) CLI.** No new run command: the shim calls `nebuko run workflow --name <workflow> --adapter local --run-dir D --offline` (workflow default `bench`). `nebuko publish` is the only new command.
<!-- /nebuko:section -->

<!-- nebuko:section 5b -->
## 5b. Change map
- `docs/bench-harbor.md` (T1, T6)
- `nebuko publish` command and its module (T2)
- `defaults/workflows/bench.yaml` (T3)
- `--offline` flag and `engine/lib/agent_script/features/ensure_pr/ensure_pr.py` (T4)
- `integrations/harbor/` (T5)
- smoke test under `tests/` (T6)
<!-- /nebuko:section -->

<!-- nebuko:section 6 -->
# Epic plan

| ID | Title | Repo | Complexity | Depends on |
|---|---|---|---|---|
| T1 | [Spike: verify headless local-adapter run and Harbor agent API](tasks/T1-spike-verify-headless-local-adapter-run.md) | `nebuko/nebuko` | medium | none |
| T2 | [Add `nebuko publish` command (run dir to GitHub issue)](tasks/T2-add-nebuko-publish-command-run-dir-to-gi.md) | `nebuko/nebuko` | medium | T1 |
| T3 | [Add bench.yaml workflow without human gates](tasks/T3-add-bench-yaml-workflow-without-human-ga.md) | `nebuko/nebuko` | low | T1 |
| T4 | [Add `--offline` flag and patch artifact to ensure_pr](tasks/T4-add-offline-flag-and-patch-artifact-to-e.md) | `nebuko/nebuko` | medium | T1 |
| T5 | [Harbor agent shim package (integrations/harbor)](tasks/T5-harbor-agent-shim-package-integrations-h.md) | `nebuko/nebuko` | medium | T3, T4 |
| T6 | [Offline end-to-end smoke test and bench docs](tasks/T6-offline-end-to-end-smoke-test-and-bench.md) | `nebuko/nebuko` | medium | T2, T5 |

## T1 — Spike: verify headless local-adapter run and Harbor agent API

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** none

Run `nebuko run workflow --name <wf> --adapter local --run-dir <dir>` end to end in a temp git repo with a stub or real LLM and no GitHub token. List what fails. Check human-gate behaviour. Find every network and `gh` touch point (fetch, pull, push, `gh` in ensure_pr and elsewhere) that `--offline` must disable. Confirm: (1) where adapter.artifact_dir() resolves (contract expects <run-dir>/artifacts/); (2) the exact run dir file names (`<run_sequence>_<step>.md`, `latest_answer.md`, `journal.md`) and that journal.md splits into one entry per engine comment (needed by `publish`); (3) how the dataset/task id reaches the run dir path. Check the current Harbor agent interface (installed-agent class, install and run hooks) and pin a version. Document ENGINE_ADAPTER, ENGINE_RUN_DIR and --target-issue plus findings in docs/bench-harbor.md. Acceptance: the doc exists with the findings; gaps are listed as follow-up notes.

## T2 — Add `nebuko publish` command (run dir to GitHub issue)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Add the `nebuko publish --run-dir D --repo R` command (contract: architecture.md 5a(b)). It replays a finished run dir into a GitHub issue: title `[bench] <dataset>/<task_id>`, task as body, one comment per journal entry in order, a close summary, `artifacts/solution.patch` as a collapsed `<details>` comment, then closes the issue. v1 opens no PR. `published.json` (`{"repo","issue_number","posted":N}`, no token) in the run dir makes a re-run resume without duplicate comments. Token: `NEBUKO_PUBLISH_TOKEN` (one repo, issues only) or ambient `gh` auth; never written to the run dir, logs or error messages. Decide and document how a patch over the comment size limit is handled (split or truncate with a note). Acceptance: tests with a faked `gh` cover ordering, resume without duplicates, the large patch case, and that the token never appears in the run dir, logs or errors; the github and local adapters are unchanged.

## T3 — Add bench.yaml workflow without human gates

- **Repo:** `nebuko/nebuko`
- **Complexity:** low
- **Depends on:** T1

Add defaults/workflows/bench.yaml: the default chain without its human gate, i.e. analyze → context → plan → implement → review, with a bounded implement↔review loop, no human_gate on any step, and an automatic close summary posted at the end. Acceptance: it passes `nebuko lint`, and a test proves no step is gated and the step order matches the chain above.

## T4 — Add `--offline` flag and patch artifact to ensure_pr

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Add a required-for-bench `--offline` flag (`NEBUKO_OFFLINE=1`) to the run command. It disables every remote operation (fetch, pull, push, `gh`; touch points listed by T1) and implies patch mode. In patch mode `ensure_pr` writes the diff via adapter.write_artifact("solution.patch", text), landing at <run-dir>/artifacts/solution.patch (contract: architecture.md 5a(a)). Format: UTF-8 unified diff from `git diff --binary <base>` including new files; also write <run-dir>/artifacts/base_commit.txt (one line, the base sha). Without `--offline` the current behaviour is unchanged. Acceptance: tests cover both modes; with `--offline` neither `gh` nor any network git command is invoked; the patch contains no secret from the environment.

## T5 — Harbor agent shim package (integrations/harbor)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T3, T4

Add integrations/harbor/ with a NebukoAgent class for the Harbor interface confirmed in T1. It installs Nebuko, writes the instruction into trigger.json, and runs `nebuko run workflow --name <workflow> --adapter local --run-dir D --offline` (workflow default `bench`, an agent kwarg) with the LLM env passed through. D is `./.nebuko-bench/runs/<dataset>/<task_id>/` (override root with `NEBUKO_BENCH_RUNS_DIR`) and stays in place after the trial. It then copies latest_answer.md, the `<run_sequence>_<step>.md` files, logs and `artifacts/solution.patch` to Harbor's log dir. The trial holds no GitHub token; the shim does no LLM preflight and no per-trial cap. Acceptance: tests with a faked environment cover command construction, run dir location and artifact collection; no secret is written to the run dir, logs or the copied patch.

## T6 — Offline end-to-end smoke test and bench docs

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T2, T5

Add a smoke test: fake Harbor environment, temp git repo, stub LLM. It runs the shim, checks that the answer and patch are collected, then runs `nebuko publish` on the run dir with a faked `gh` and checks the issue (body, comments, patch comment, close) and the resume behaviour. Finish docs/bench-harbor.md (setup, env vars, run dir, `--offline`, `nebuko publish` and token scope, SWE-bench and Terminal-Bench examples, follow-ups). Acceptance: the full pytest command is green.
<!-- /nebuko:section -->

<!-- nebuko:section 7 -->
## 7. Verification
Unit tests per task: publish ordering, resume and large patch with a faked `gh`; no gated step in bench.yaml; `--offline` never calls `gh` or a network git command; no secret in run dir, logs or patch. T6 smoke test: shim run, then `publish`. Full `uv run pytest tests src/nebuko/engine/lib` green.
<!-- /nebuko:section -->

<!-- nebuko:section 8 -->
## 8. Risks and migration
- Local adapter path may not run end to end (T1 finds out; gaps become follow-ups).
- `--offline` may miss a hidden network call (T1 lists the touch points; T4 tests them).
- Harbor API drift: pin the version in T1.
- `.nebuko-bench/` must stay out of git (ignore it).
- Token leakage: scrub tests (R7).
- No migration; additive, default behaviour unchanged.
<!-- /nebuko:section -->

<!-- nebuko:section 9 -->
## 9. Open questions
- Q1: Publish repo? Default: dedicated `nebuko-bench` repo passed as `--repo`.
- Q3: Harbor agent interface/version? Default: installed-agent style; T1 confirms and pins.
- Q4: Bring back the per-trial cap and `usage.json` (dropped in r3)? Default: no.
- Follow-ups, not in scope: PR from `solution.patch`; wrapper workflow (Harbor, then publish); forge port replacing direct `gh`; start a run from a saved state; v2 bench started from an issue.
<!-- /nebuko:section -->

<!-- nebuko:section 10 -->
## 10. Change log
- r1: initial plan.
- r2 (gate rejection feedback): added contract for T4→T5 patch artifact and T2 mirror scope/state file (5a); bench chain is analyze → context → plan → implement → review without gate, workflow name as CLI flag; secret rules (narrow token, no secret in run dir/logs/patch) in T2/T5; LLM reachability preflight in T5; per-trial cap and `usage.json` in T5.
- r3 (PR #1633 review): record then publish. `mirror` adapter dropped; shim runs `nebuko run workflow --name bench --adapter local --offline`; new `nebuko publish` (T2) builds the issue after the run; `--offline` replaces `NEBUKO_PR_MODE` (T4); run dir `./.nebuko-bench/runs/<dataset>/<task_id>/`; no new outputs (`<run_sequence>_<step>.md`); R7 trial holds no token; R8 preflight and R9 cap/`usage.json` dropped; Q2 closed.
<!-- /nebuko:section -->

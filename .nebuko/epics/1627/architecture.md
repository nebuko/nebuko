<!-- nebuko:section 0 -->
# Epic #1627: Nebuko on Harbor benchmarks (SWE-bench Verified/Pro, Terminal-Bench 2)
Status: proposed (revision 2, after gate rejection with feedback). Approval pending.
<!-- /nebuko:section -->

<!-- nebuko:section 1 -->
## 1. Context
- Harbor launches an agent inside a task container. Nebuko is GitHub-issue driven.
- `PlatformAdapter` is the single platform seam; `LocalAdapter` is network-free (run dir: `trigger.json`, `journal.md`, `state.json`, `latest_answer.md`, `console.txt`). `--adapter local --run-dir` exists in `run_loop.main` but is undocumented and unverified end to end.
- `ensure_pr.py` calls `git`/`gh` directly (no adapter indirection). `git` is acceptable; `gh` is GitHub-specific and needs a forge port and adapter later (separate follow-up issue). v1 adds a required `--offline` flag (`NEBUKO_OFFLINE=1`) that disables every remote operation: fetch, pull, push, `gh`.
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
- R8: LLM and network reachability are Harbor's concern; the shim does no preflight.
- R9: Per-trial cap (turns or cost) and per-trial usage written to the run dir.
- K1: `github` and `local` adapters and default workflows are unchanged.
- NG1: No hosted execution (ADR-0019). NG2: No leaderboard/scoring code. NG3: No Harbor fork.
- Q1–Q3: see section 9.
<!-- /nebuko:section -->

<!-- nebuko:section 3 -->
## 3. Decision
Option 1 only: record, then publish. A live mirror adapter and starting Harbor from an issue are dropped.
1. Harbor agent shim (`integrations/harbor`) installs Nebuko and runs the engine headless with the `local` adapter. The run dir, in a dedicated nebuko folder, is the only output.
2. `nebuko publish --run-dir D --repo R` replays a run dir into a GitHub issue: task as body, journal entries as comments, close summary, and `solution.patch` attached. v1 makes no PR. Publishing is separate from the trial, so GitHub never affects a trial.
3. `bench.yaml`: analyze → context → plan → implement → review, no human gate, automatic close summary.
4. `NEBUKO_PR_MODE=patch|pr` in `ensure_pr` (default `pr`, unchanged), and the required `--offline` flag (`NEBUKO_OFFLINE`) that disables every remote operation (fetch, pull, push, `gh`) and implies patch mode. A forge port/adapter (e.g. GitLab) is a separate follow-up issue. Other follow-ups: `publish` opens a PR from `solution.patch`; start a run from a saved state; v2 bench started from an issue.
<!-- /nebuko:section -->

<!-- nebuko:section 3.1 -->
## 3.1 Alternatives considered
| Approach | Pros | Cons | Verdict |
|---|---|---|---|
| Layered: shim + mirror adapter + bench workflow | Harbor-launchable, issue view kept, failure-isolated | Four pieces | ✅ |
| Dedicated adapter only (GitHub as authority) | Simple | Needs network and a token per trial; GitHub outage fails trials | no |
| Dedicated workflow only | Small | Harbor cannot launch it; no issue view in container | no |
| Local adapter only | Trivial | No issue view | no |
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
- Written by `ensure_pr` in patch mode via `adapter.write_artifact("solution.patch", text)`. It lands at `<run-dir>/artifacts/solution.patch`. T1 confirms that `artifact_dir()` resolves there; if not, T1 records the real path and T4/T5 use it.
- Format: UTF-8 unified diff from `git diff --binary <base>` (working tree vs base commit, incl. new files via `git add -N`). Empty file means no change.
- Companion `<run-dir>/artifacts/base_commit.txt`: the base sha, one line.
- Patch mode makes no push and no `gh` call. Secrets are stripped from the file: none are ever put in it by Nebuko.
- T5 reads this path only, and copies it unchanged to Harbor's log dir.

**(b) T2 mirror.**
**(b) T2 `nebuko publish`.**
- `nebuko publish --run-dir D --repo R` replays a finished run dir into a GitHub issue after the run: task as body, one comment per journal entry in order, close summary, `solution.patch` as a collapsed comment, then closes. No mirror adapter, no dual write. `published.json` (`{"repo","issue_number","posted":N}`, no token) makes a re-run resume without duplicates.
- Token: `NEBUKO_PUBLISH_TOKEN` (one repo, issues only) or ambient `gh` auth; never written to the run dir. Issue title `[bench] <dataset>/<task_id>`.

**(c) Outputs** in `<run-dir>`: no new format. The local adapter produces the same outputs Nebuko produces today, with each agent output as `<run-dir>/<run_sequence>_<step_name>.md` (e.g. `6_implement.md`, then `7_implement.md` after a timeout), plus `latest_answer.md`, `journal.md` and `artifacts/solution.patch`. Env in: `NEBUKO_PR_MODE`, `NEBUKO_OFFLINE`.

**(d) CLI.** No new run command: the shim calls the existing `nebuko run workflow --name <workflow>` (default `bench`) with `--adapter local`. `nebuko publish` is the only new command.
<!-- /nebuko:section -->

<!-- nebuko:section 5b -->
## 5b. Change map
- `docs/bench-harbor.md` (T1, T6)
- `src/nebuko/adapters/mirror.py`, `adapters/__init__.py`, `engine/run_loop.py` (`--adapter` choices) (T2)
- `defaults/workflows/bench.yaml` (T3)
- `engine/lib/agent_script/features/ensure_pr/ensure_pr.py` (T4)
- `integrations/harbor/` (T5)
- smoke test under `tests/` (T6)
<!-- /nebuko:section -->

<!-- nebuko:section 6 -->
# Epic plan

| ID | Title | Repo | Complexity | Depends on |
|---|---|---|---|---|
| T1 | [Spike: verify headless local-adapter run and Harbor agent API](tasks/T1-spike-verify-headless-local-adapter-run.md) | `nebuko/nebuko` | medium | none |
| T2 | [Add `mirror` platform adapter (local authoritative, GitHub mirrored best-effort)](tasks/T2-add-mirror-platform-adapter-local-author.md) | `nebuko/nebuko` | medium | T1 |
| T3 | [Add bench.yaml workflow without human gates](tasks/T3-add-bench-yaml-workflow-without-human-ga.md) | `nebuko/nebuko` | low | T1 |
| T4 | [ensure_pr: add patch mode via NEBUKO_PR_MODE](tasks/T4-ensure-pr-add-patch-mode-via-nebuko-pr-m.md) | `nebuko/nebuko` | medium | T1 |
| T5 | [Harbor agent shim package (integrations/harbor)](tasks/T5-harbor-agent-shim-package-integrations-h.md) | `nebuko/nebuko` | medium | T2, T3, T4 |
| T6 | [Offline end-to-end smoke test and bench docs](tasks/T6-offline-end-to-end-smoke-test-and-bench.md) | `nebuko/nebuko` | medium | T5 |

## T1 — Spike: verify headless local-adapter run and Harbor agent API

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** none

Run `nebuko --adapter local --run-dir <dir>` end to end in a temp git repo with a stub or real LLM and no GitHub token. List what fails. Check human-gate behaviour and whether ensure_pr needs `gh`. Confirm: (1) where adapter.artifact_dir() resolves (contract expects <run-dir>/artifacts/); (2) how a workflow name reaches the engine (flag or env) for a `--workflow` option; (3) which counter can enforce a per-trial turn or cost cap. Check the current Harbor agent interface (installed-agent class, install and run hooks) and pin a version. Document ENGINE_ADAPTER, ENGINE_RUN_DIR and --target-issue plus findings in docs/bench-harbor.md. Acceptance: the doc exists with the findings; gaps are listed as follow-up notes.

## T2 — Add `mirror` platform adapter (local authoritative, GitHub mirrored best-effort)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Add src/nebuko/adapters/mirror.py. It delegates ALL PlatformAdapter methods to LocalAdapter. Mirrored methods (see architecture.md 5a(b)): `post` only, plus closing the mirror issue when a posted body carries the workflow-terminal marker. Labels, reactions, state, history and delete_issue_comments are NOT mirrored. One issue per task, titled `[bench] <dataset>/<task_id>`, created on first post. The mirror issue number is stored in `<run-dir>/mirror.json` as {"repo","issue_number","created_at"}; the file never holds a token; if creation fails the file stays absent and is retried on the next post. Config: NEBUKO_MIRROR_REPO, NEBUKO_MIRROR_TOKEN (documented as fine-grained: one repo, Issues read/write only). Mirror errors are logged without secrets and swallowed. Register `mirror` in build_adapter and the `--adapter` choices in run_loop.main. Acceptance: tests show history/state come only from the local side; mirror failures never raise; the token never appears in the run dir, logs or error messages; the github and local adapters are unchanged.

## T3 — Add bench.yaml workflow without human gates

- **Repo:** `nebuko/nebuko`
- **Complexity:** low
- **Depends on:** T1

Add defaults/workflows/bench.yaml: the default chain without its human gate, i.e. analyze → context → plan → implement → review, with a bounded implement↔review loop, no human_gate on any step, and an automatic close summary posted at the end. Acceptance: it passes `nebuko lint`, and a test proves no step is gated and the step order matches the chain above.

## T4 — ensure_pr: add patch mode via NEBUKO_PR_MODE

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

In ensure_pr.py add `NEBUKO_PR_MODE=patch|pr`; default stays `pr` (current behaviour unchanged when unset). `patch` mode writes the diff via adapter.write_artifact("solution.patch", text), landing at <run-dir>/artifacts/solution.patch (contract: architecture.md 5a(a)). Format: UTF-8 unified diff from `git diff --binary <base>` including new files; also write <run-dir>/artifacts/base_commit.txt (one line, the base sha). No push and no `gh` call in patch mode. Acceptance: tests cover both modes; in patch mode `gh` is never invoked; the patch contains no secret from the environment.

## T5 — Harbor agent shim package (integrations/harbor)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T2, T3, T4

Add integrations/harbor/ with a NebukoAgent class for the Harbor interface confirmed in T1. It installs Nebuko, preflights the LLM API (fails with a clear message if unreachable, before starting), writes the instruction into trigger.json, runs `nebuko --adapter mirror --run-dir D` with the workflow named by `--workflow` (default `bench`), NEBUKO_PR_MODE=patch and LLM/mirror env passed through. It enforces a per-trial cap (NEBUKO_BENCH_MAX_TURNS / NEBUKO_BENCH_MAX_COST_USD) and writes <run-dir>/usage.json {turns, cost_usd, input_tokens, output_tokens}. It then copies latest_answer.md, logs, usage.json and the patch from <run-dir>/artifacts/solution.patch (T4 contract, 5a(a)) to Harbor's log dir. Acceptance: tests with a faked environment cover command construction, artifact collection, preflight failure, cap enforcement and usage.json; no secret is written to the run dir, logs or the copied patch; mirror failure does not fail the trial.

## T6 — Offline end-to-end smoke test and bench docs

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T5

Add a smoke test: fake Harbor environment, temp git repo, stub LLM. It runs the shim, checks that the answer, patch and usage.json are collected, and checks that a mirror failure does not fail the run. Finish docs/bench-harbor.md (setup, env vars, token scope, how to read the mirror issues, SWE-bench and Terminal-Bench examples). Acceptance: the full pytest command is green.
<!-- /nebuko:section -->

<!-- nebuko:section 7 -->
## 7. Verification
Unit tests per task (mirror failure swallowed; no gated step; patch mode never calls `gh`; no secret in run dir/logs/patch; preflight failure message; cap enforced; `usage.json` written). T6 offline smoke test. Full `uv run pytest tests src/nebuko/engine/lib` green.
<!-- /nebuko:section -->

<!-- nebuko:section 8 -->
## 8. Risks and migration
- Local adapter path may not run end to end (T1 finds out; gaps become follow-ups).
- Harbor API drift: pin the version in T1.
- Cost on benchmarks: caps (R9).
- Token leakage: scrub tests (R7).
- No migration; additive, default behaviour unchanged.
<!-- /nebuko:section -->

<!-- nebuko:section 9 -->
## 9. Open questions
- Q1: Mirror repo? Default: dedicated `nebuko-bench` repo via `NEBUKO_MIRROR_REPO`.
- Q2: Real PR or patch only? Default: patch always; PR to the mirror repo only if a token with PR permission is set.
- Q3: Harbor agent interface/version? Default: installed-agent style; T1 confirms and pins.
- Q4: Which counter enforces the per-trial cap? Default: turns from the journal, plus cost if the engine exposes it; T1 confirms.
<!-- /nebuko:section -->

<!-- nebuko:section 10 -->
## 10. Change log
- r1: initial plan.
- r2 (gate rejection feedback): added contract for T4→T5 patch artifact and T2 mirror scope/state file (5a); bench chain is analyze → context → plan → implement → review without gate, workflow name as CLI flag; secret rules (narrow token, no secret in run dir/logs/patch) in T2/T5; LLM reachability preflight in T5; per-trial cap and `usage.json` in T5.
<!-- /nebuko:section -->

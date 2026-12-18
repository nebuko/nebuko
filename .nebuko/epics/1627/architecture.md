<!-- nebuko:section 0 -->
# Epic #1627: Run Nebuko on Harbor benchmarks (SWE-bench Verified/Pro, Terminal-Bench 2)
Status: proposed. Approval pending.
<!-- /nebuko:section -->

<!-- nebuko:section 1 -->
## 1. Context
Harbor runs an "agent" against each benchmark task inside a container and scores the result. Nebuko has no Harbor integration. Nebuko already has a `PlatformAdapter` seam with a network-free `LocalAdapter` (`--adapter local --run-dir`). It has `defaults/workflows/*.yaml` and `ensure_pr.py`, which calls `git` and `gh` directly. The owner wants runs to stay visible as GitHub issues: the task, agent answers, close summary and the PR.
Unverified assumptions: Harbor's agent API (an installed-agent style class with an install step and a run command), and whether the local adapter runs end to end. Both are covered by T1.
<!-- /nebuko:section -->

<!-- nebuko:section 2 -->
## 2. Goals / non-goals / requirements
- R1: Harbor can launch Nebuko on a task from an instruction and a container working dir, with no human interaction.
- R2: Each task run is mirrored on a GitHub issue (task, agent answers, close summary).
- R3: A PR (or a patch) is produced for each run, for visibility only. Scoring uses the container filesystem.
- R4: Bench behaviour lives in config (workflow, adapter), not forks of the engine.
- K1: Existing `github` and `local` adapters and default workflows keep their behaviour.
- K2: A GitHub outage or missing token must not fail the benchmark run (the mirror is best-effort).
- NG1: No hosted execution (ADR-0019).
- NG2: No leaderboard or result-analysis tooling.
- Q1: Which repo hosts the mirror issues and PRs?
<!-- /nebuko:section -->

<!-- nebuko:section 3 -->
## 3. Decision
Do both, in layers. They answer different questions.
1. **A thin Harbor agent adapter** (new package outside the engine core). It is required, because Harbor only knows its own agent interface. It installs Nebuko in the container, writes the task instruction as a trigger, runs `nebuko --adapter mirror`, and collects logs and the answer.
2. **A `mirror` platform adapter**. The `LocalAdapter` stays authoritative (state, history, loop guard). Each `post` and close summary is also pushed best-effort to a GitHub issue. This keeps the issue view without making the benchmark depend on GitHub.
3. **A dedicated `bench.yaml` workflow**: no human gates, a bounded dev→review loop, an automatic close summary.
4. **A PR mode switch** in `ensure_pr`: `patch` (default for bench, writes a diff artifact) or `pr` (pushes to the mirror repo).
No engine fork. The adapter seam and workflow config carry the differences.
<!-- /nebuko:section -->

<!-- nebuko:section 3.1 -->
## 3.1 Alternatives considered
| Approach | Pros | Cons | Verdict |
|---|---|---|---|
| Harbor shim + mirror adapter + bench workflow | Matches existing seams; GitHub is optional | Three pieces | ✅ |
| Harbor shim only, use the `github` adapter | Simplest | Each task needs a real GitHub issue and token; one outage fails the run; human-gate risk | no |
| Dedicated workflow only | No Python glue | Harbor cannot call it; does not solve the issue view | no |
| Harbor shim + `local` adapter only | Hermetic | Loses the GitHub issue view the owner asked for | partial (fallback when no token) |
<!-- /nebuko:section -->

<!-- nebuko:section 4 -->
## 4. Architecture details
Flow: Harbor → `NebukoHarborAgent` (in container) → `nebuko --adapter mirror --run-dir D --target-issue N` → engine → `MirrorAdapter` (delegates to `LocalAdapter`, then best-effort `GitHubAdapter.post` to the mirror issue) → `ensure_pr` in `patch` or `pr` mode. The shim reads `D/latest_answer.md` and the logs, and uploads them to Harbor's log dir.
Mirror issue creation: one issue per Harbor task id, created by the shim or the adapter on first post. Title is `[bench] <dataset>/<task_id>`. Failures are logged and swallowed (K2).
Credentials: the LLM key and an optional `GH_TOKEN` are passed through Harbor's agent env.
<!-- /nebuko:section -->

<!-- nebuko:section 5a -->
## 5a. Interface contract
- `build_adapter("mirror", run_dir=..., repo=..., issue=None)` returns a `PlatformAdapter`. `--adapter` gains the `mirror` choice.
- Env: `NEBUKO_MIRROR_REPO`, `NEBUKO_PR_MODE=patch|pr`.
- Harbor agent: class `NebukoAgent` with `name()`, an install step and a run command (exact base class set in T1).
<!-- /nebuko:section -->

<!-- nebuko:section 5b -->
## 5b. Change map
- `src/nebuko/adapters/mirror.py` (new), `adapters/__init__.py`, `engine/run_loop.py` (choice list).
- `defaults/workflows/bench.yaml` (new).
- `engine/lib/agent_script/features/ensure_pr/ensure_pr.py` (PR mode).
- `integrations/harbor/` (new package + tests).
- `docs/bench-harbor.md` (new, documents the previously undocumented local adapter flags).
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

Run `nebuko --adapter local --run-dir <dir>` end to end in a temp git repo with a stub or real LLM and no GitHub token. List what fails. Check the human-gate behaviour, and whether ensure_pr needs `gh`. Check the current Harbor agent interface (installed-agent class, install and run hooks) and pin a version. Write the findings and the document for `ENGINE_ADAPTER`, `ENGINE_RUN_DIR` and `--target-issue` in docs/bench-harbor.md. Acceptance: the doc exists with the findings. Gaps found are listed as follow-up notes.

## T2 — Add `mirror` platform adapter (local authoritative, GitHub mirrored best-effort)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Add src/nebuko/adapters/mirror.py. It delegates all PlatformAdapter methods to LocalAdapter. On `post` it also posts to a GitHub issue in NEBUKO_MIRROR_REPO, creating one issue per task (`[bench] <dataset>/<task_id>`) on first post. Mirror errors are logged and swallowed. Register `mirror` in build_adapter and the `--adapter` choices in run_loop.main. Acceptance: unit tests show that history and state come only from the local side, and that mirror failures do not raise. The `github` and `local` adapters are unchanged.

## T3 — Add bench.yaml workflow without human gates

- **Repo:** `nebuko/nebuko`
- **Complexity:** low
- **Depends on:** T1

Add defaults/workflows/bench.yaml: dev→review loop with bounded rounds, no human_gate, and an automatic close summary step. Acceptance: it passes `nebuko lint`, and a test shows that no step is gated.

## T4 — ensure_pr: add patch mode via NEBUKO_PR_MODE

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

In ensure_pr.py add `NEBUKO_PR_MODE=patch|pr`. `patch` writes the diff to an artifact through the adapter and makes no push or `gh` call. `pr` keeps the current behaviour, which stays the default when the variable is unset. Acceptance: tests cover both modes. In patch mode, `gh` is never invoked.

## T5 — Harbor agent shim package (integrations/harbor)

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T2, T3, T4

Add integrations/harbor/ with a NebukoAgent class for the Harbor interface confirmed in T1. It installs Nebuko, writes the instruction into trigger.json, runs `nebuko --adapter mirror --run-dir D` with workflow bench, NEBUKO_PR_MODE=patch and the LLM and GH env passed through, then copies latest_answer.md, logs and the patch to Harbor's log dir. Acceptance: unit tests with a faked environment cover command construction and artifact collection.

## T6 — Offline end-to-end smoke test and bench docs

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T5

Add a smoke test: fake Harbor environment, temp git repo, stub LLM. It runs the shim, checks that the answer and patch are collected, and checks that a mirror failure does not fail the run. Finish docs/bench-harbor.md (setup, env vars, how to read the mirror issues, SWE-bench and Terminal-Bench examples). Acceptance: the full pytest command is green.
<!-- /nebuko:section -->

<!-- nebuko:section 7 -->
## 7. Verification
Unit tests per task. A smoke test with a fake Harbor environment (temp git repo, stub LLM) checks the whole path offline. Mirror failure injection checks K2. Run the full pytest command at the end.
<!-- /nebuko:section -->

<!-- nebuko:section 8 -->
## 8. Risks and migration
- Local adapter path may be incomplete (never run end to end): T1 finds out first.
- Harbor API drift: keep the shim thin and pin the Harbor version.
- Benchmark containers may lack network or git history: patch mode is the default.
- Mirror issue spam: dedicated repo, one issue per task.
No migration; all changes are additive.
<!-- /nebuko:section -->

<!-- nebuko:section 9 -->
## 9. Open questions
- Q1: Which repo hosts mirror issues/PRs? Default: a dedicated `<owner>/nebuko-bench` repo via `NEBUKO_MIRROR_REPO`.
- Q2: Should the PR be real or only a patch? Default: patch artifact in the run, plus a PR to the mirror repo only when a token is set.
- Q3: Harbor's current agent interface and version. Default: installed-agent style (install + run command); confirmed in T1.
<!-- /nebuko:section -->

<!-- nebuko:section 10 -->
## 10. Change log
- v1: initial plan.
<!-- /nebuko:section -->

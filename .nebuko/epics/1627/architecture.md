<!-- nebuko:section 0 -->
# Epic #1627: Nebuko on Harbor benchmarks (revision 3)
Status: plan, approval pending. Epic: nebuko/nebuko#1627.
<!-- /nebuko:section -->

<!-- nebuko:section 1 -->
## 1. Context
Harbor runs benchmarks (SWE-bench Verified/Pro, Terminal-Bench 2) by launching an agent per trial in a sandbox. The user wants Nebuko to run as that agent and still keep the GitHub issue view: what must be done, agent answers, closing summary and the PR. Inside a Harbor trial the network and GitHub write access are unwanted, so the issue view cannot be written live.
<!-- /nebuko:section -->

<!-- nebuko:section 2 -->
## 2. Goals / non-goals / requirements
- R1: A Harbor agent shim runs a Nebuko workflow on a trial task.
- R2: The trial writes a local run dir with per-step answers, a journal and a patch artifact.
- R3: `nebuko publish` replays a run dir to a GitHub issue (answers, summary, PR).
- R4: Publish is resumable and idempotent (`published.json`).
- R5: A dedicated `bench` workflow exists in `defaults/workflows/`.
- R6: `--offline` runs with no network and no `gh` calls.
- R7: A smoke test covers shim then publish with a faked `gh`.
- R8: No preflight and no per-trial cost cap.
- NG1: No change to the default workflows' behaviour.
- NG2: No live GitHub writes during a trial.
- Q1..Q4: see section 9.
<!-- /nebuko:section -->

<!-- nebuko:section 3 -->
## 3. Decision
Both, but thin: a dedicated `bench` workflow plus a Harbor adapter shim, joined by a **record, then publish** split. During the trial Nebuko runs offline and records everything to a run dir. Afterwards `nebuko publish` creates the GitHub issue, posts the recorded answers and summary, and opens the PR from the patch. The issue view is kept without GitHub access in the sandbox.
<!-- /nebuko:section -->

<!-- nebuko:section 3.1 -->
## 3.1 Alternatives considered
- Adapter only, live GitHub writes: breaks sandbox isolation, rate limits, flaky. Rejected.
- Workflow only, no adapter: Harbor cannot launch it. Rejected.
- Mirror adapter (live mirror of issue to a store): more moving parts than a replay. Rejected in r3.
- Record then publish (chosen): isolation, resumable, one new command.
<!-- /nebuko:section -->

<!-- nebuko:section 4 -->
## 4. Architecture details
Flow: Harbor trial -> shim -> `nebuko run workflow --name bench --adapter local --run-dir D --offline` -> run dir D -> (after trial) `nebuko publish --run-dir D --repo R` -> issue comments + PR.
Run dir: `./.nebuko-bench/runs/<dataset>/<task_id>/` (override `NEBUKO_BENCH_RUNS_DIR`). Files: `<run_sequence>_<step>.md`, `latest_answer.md`, `journal.md`, `artifacts/solution.patch`, `published.json`.
`--offline` implies patch mode: the result is a diff, not a PR.
<!-- /nebuko:section -->

<!-- nebuko:section 5a -->
## 5a. Interface contract
- Publish: `nebuko publish --run-dir D --repo R`; token `NEBUKO_PUBLISH_TOKEN`, else ambient `gh` auth; resume state in `D/published.json` (JSON list of posted files).
- Run: `nebuko run workflow --name bench --adapter local --run-dir D --offline`.
- T1→T2: spike note `<epic>/tasks/spike.md` (markdown) lists network and `gh` touch points; T2 reads the `gh` call list to implement publish.
- T1→T3: spike note names the engine hooks the `bench` workflow must use; T3 reads the hook names from it.
- T3→T4: workflow file `defaults/workflows/bench.yaml` (name `bench`); T4 runs it with `--offline`.
- T4→T5: CLI flags `--adapter local --run-dir D --offline` and artifact `D/artifacts/solution.patch` (unified diff); T5 invokes them and returns the patch to Harbor.
- T2→T6: `nebuko publish --run-dir D --repo R` and `D/published.json`; T6 invokes it with a faked `gh` on PATH.
- T5→T6: shim entry point `nebuko.bench.harbor_agent.NebukoAgent` (class path); T6 drives it on a fixture task.
<!-- /nebuko:section -->

<!-- nebuko:section 5b -->
## 5b. Change map
- `defaults/workflows/bench.yaml` (new, T3)
- `src/nebuko/engine/lib/publish/` (new, T2)
- run command `--offline`, patch artifact (T4)
- `src/nebuko/bench/harbor_agent.py` (new, T5)
- `tests/bench/` (new, T6)
<!-- /nebuko:section -->

<!-- nebuko:section 6 -->
# Epic plan

| ID | Title | Repo | Complexity | Depends on |
|---|---|---|---|---|
| T1 | [Spike: Harbor agent interface and Nebuko network/gh touch points](tasks/T1-spike-harbor-agent-interface-and-nebuko.md) | `nebuko/nebuko` | medium | none |
| T2 | [Add `nebuko publish --run-dir D --repo R`](tasks/T2-add-nebuko-publish-run-dir-d-repo-r.md) | `nebuko/nebuko` | medium | T1 |
| T3 | [Add the `bench` workflow in defaults/workflows](tasks/T3-add-the-bench-workflow-in-defaults-workf.md) | `nebuko/nebuko` | low | T1 |
| T4 | [Add `--offline` run mode and patch artifact](tasks/T4-add-offline-run-mode-and-patch-artifact.md) | `nebuko/nebuko` | medium | T3 |
| T5 | [Harbor agent shim](tasks/T5-harbor-agent-shim.md) | `nebuko/nebuko` | medium | T4 |
| T6 | [Smoke test: shim then publish](tasks/T6-smoke-test-shim-then-publish.md) | `nebuko/nebuko` | medium | T2, T5 |

## T1 — Spike: Harbor agent interface and Nebuko network/gh touch points

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** none

Problem: we need to know the Harbor agent interface and version, and every place a Nebuko run touches the network or `gh`.

Acceptance criteria:
- A spike note lists the pinned Harbor version and agent interface.
- The note lists all network and `gh` calls in a run.
- The note names the engine hooks the `bench` workflow must use.

## T2 — Add `nebuko publish --run-dir D --repo R`

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T1

Replay a recorded run dir to a GitHub issue: post `<run_sequence>_<step>.md` answers, the summary, and open the PR from `artifacts/solution.patch`.

Acceptance criteria:
- Token from `NEBUKO_PUBLISH_TOKEN`, else ambient `gh` auth.
- `published.json` makes publish resumable and idempotent.
- A patch over the comment size limit is truncated with a note.
- Unit tests with a faked `gh`.

## T3 — Add the `bench` workflow in defaults/workflows

- **Repo:** `nebuko/nebuko`
- **Complexity:** low
- **Depends on:** T1

Add `defaults/workflows/bench.yaml`, a workflow suited to benchmark tasks, using the hooks named in the spike.

Acceptance criteria:
- Workflow resolves by name `bench`.
- Existing workflows are unchanged.
- A resolution/lint test passes.

## T4 — Add `--offline` run mode and patch artifact

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T3

`nebuko run workflow --name bench --adapter local --run-dir D --offline` runs with no network and no `gh` calls, implies patch mode, and writes `D/artifacts/solution.patch`, `latest_answer.md` and `journal.md`.

Acceptance criteria:
- Run dir default `./.nebuko-bench/runs/<dataset>/<task_id>/`, override `NEBUKO_BENCH_RUNS_DIR`.
- No PR is created in offline mode.
- Tests prove no network or `gh` call is made.

## T5 — Harbor agent shim

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T4

Add `nebuko.bench.harbor_agent.NebukoAgent` that runs the offline `bench` workflow for a Harbor trial and returns the patch.

Acceptance criteria:
- No token, preflight or per-trial cap.
- Invokes the T4 command and reads `artifacts/solution.patch`.
- Unit tests with a stubbed run.

## T6 — Smoke test: shim then publish

- **Repo:** `nebuko/nebuko`
- **Complexity:** medium
- **Depends on:** T2, T5

End-to-end test: run the shim on a fixture task, then `nebuko publish` with a faked `gh` on PATH.

Acceptance criteria:
- Asserts answer comments, summary and PR call.
- A second publish is a no-op (idempotent).
- Runs in the default pytest suite.
<!-- /nebuko:section -->

<!-- nebuko:section 7 -->
## 7. Verification
Unit tests per task; T6 smoke test runs the shim on a fixture, then `publish` against a fake `gh`, and asserts comments, summary, PR call and resume idempotence. Full `uv run pytest tests src/nebuko/engine/lib`.
<!-- /nebuko:section -->

<!-- nebuko:section 8 -->
## 8. Risks and migration
### Secrets
`NEBUKO_PUBLISH_TOKEN` is used only by `publish`, never inside the trial sandbox, and never logged.
### Network and external services
Trials run offline. `publish` uses GitHub via `gh`. Harbor version and interface are unverified (Q3).
### Cost and limits
No per-trial cap (R8); LLM cost is unbounded per trial. GitHub comment size limit applies to long patches.
### Failure modes
Publish interrupted: rerun resumes from `published.json`. Patch over comment limit: attach as file or truncate (default: truncate with note). Harbor API drift: shim breaks, caught by T6.
<!-- /nebuko:section -->

<!-- nebuko:section 9 -->
## 9. Open questions
- Q1: Which repo receives published issues? Default: a dedicated bench repo given by `--repo`.
- Q2: closed.
- Q3: Harbor interface and version? Default: current stable agent interface, pinned in T1.
- Q4: Bring back per-trial cap and `usage.json`? Default: no.
<!-- /nebuko:section -->

<!-- nebuko:section 10 -->
## 10. Change log
- r1/r2: initial plans (mirror adapter).
- r3: record then publish; mirror dropped; R9 removed; Q2 closed.
- r3.1: plan re-emitted with the `<epicPlan>` block.
<!-- /nebuko:section -->

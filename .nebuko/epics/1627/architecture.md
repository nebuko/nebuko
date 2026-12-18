<!-- nebuko:section 0 -->
# Epic #1627: Run Nebuko on Harbor benchmarks (Terminal-Bench 2, SWE-bench family)
Status: proposed (round 3, after human rejection feedback). Approval pending.
<!-- /nebuko:section -->

<!-- nebuko:section 1 -->
## 1. Context
- Harbor (PyPI `harbor` 0.29.0, Python >=3.12) runs trials: start env, agent, verifier, reward. A custom agent is a Python class passed as `module:Class` (`BaseInstalledAgent` installs and runs a CLI in the task env). Read.
- Nebuko has no Harbor reference. Its host seam is `PlatformAdapter` (`github`, `local`). The `local` adapter already runs the full engine with no GitHub. Measured.
- `nebuko run agent` runs one agent only; `nebuko run workflow` is a comment grammar, not a CLI. Measured.
- The user wants the GitHub issue experience during a bench run: task, agent answers, summary on close, PR.
- Not verified: whether Harbor task envs can reach GitHub, and whether a PR can be opened from a trial.
<!-- /nebuko:section -->

<!-- nebuko:section 2 -->
## 2. Goals / non-goals / requirements
Requirements
- R1: Harbor can run Nebuko via `--agent nebuko.bench.harbor_agent:NebukoAgent`.
- R2: The bench runs Nebuko's chain (default chain without its human gate), not a bare dev step. The CLI takes the workflow name as a flag.
- R3: Each trial is mirrored, best effort, to a GitHub issue: task body, agent answers, end summary, PR when possible.
- R4: Secrets: the mirror token is the narrowest possible (one repo, issues only). No secret is written to the run dir, usage.json or the summary.
- R5: Network: install() and the runbook check the LLM API is reachable from the task env and fail with a clear message. The mirror stays best effort.
- R6: Cost: a per-trial cap (turns or cost); per-trial usage in usage.json.
- K1: Engine core never imports harbor; harbor is an optional extra.
- K2: A mirror failure never fails a trial.
Non-goals
- NG1: Hosting Harbor inside GitHub Actions.
- NG2: Changing the `github` adapter or the engine routing.
- NG3: Publishing scores.
Questions: see section 9.
<!-- /nebuko:section -->

<!-- nebuko:section 3 -->
## 3. Decision
Installed agent plus local run plus MirrorAdapter.
- `NebukoAgent` (BaseInstalledAgent) is the only Harbor-facing class. It is not a PlatformAdapter: Harbor is the caller, not a thread host.
- `bench.yaml` is the default chain without its human gate (no epic-task). The CLI is `nebuko run workflow --name <wf>`; the agent passes `--name bench` by default and the name is configurable.
- `MirrorAdapter` wraps `LocalAdapter`: the local journal is the source of truth; every post is copied best effort to a GitHub issue.
- The mirror token is a fine-grained token limited to one repo with issues write only. Secrets are redacted from everything written to disk or posted.
- install() checks that the LLM API is reachable and fails clearly; the mirror is never a hard dependency.
- A per-trial cap (turns or cost) stops runaway runs; usage per trial goes to usage.json.
<!-- /nebuko:section -->

<!-- nebuko:section 3.1 -->
## 3.1 Alternatives considered
- Dedicated Harbor `PlatformAdapter` only: rejected, Harbor is not a thread host and loses the issue view.
- `harbor`-side external agent (BaseAgent): rejected, would reimplement the Nebuko loop.
- GitHub as source of truth for the bench: rejected, a network failure would fail trials.
- Bare dev step bench: rejected by the human; it would not benchmark Nebuko's chain.
<!-- /nebuko:section -->

<!-- nebuko:section 4 -->
## 4. Architecture details
Trial: Harbor creates env, `NebukoAgent.install()` (uv, pinned nebuko, LLM reachability check), `run()` executes `nebuko run workflow --name bench --task-file instruction.md --adapter mirror` with caps, then `populate_context_post_run()` reads usage.json. The mirror creates one issue per trial lazily (task as body), mirrors each post, posts the summary (agent_metrics aggregation, diff), and tries a PR only if `NEBUKO_BENCH_PR=1`. Mirror requests have short timeouts and swallow errors.
<!-- /nebuko:section -->

<!-- nebuko:section 5a -->
## 5a. Interface contract
- CLI: `nebuko run workflow --name W (--task T | --task-file F) [--adapter local|mirror] [--run-dir D] [--max-turns N] [--max-cost-usd X]`.
- Env: `NEBUKO_BENCH_REPO`, `NEBUKO_BENCH_MIRROR`, `NEBUKO_BENCH_PR`, `NEBUKO_BENCH_MIRROR_TOKEN`.
- usage.json: per-trial tokens, cost, turns, cap hit flag. No secrets.
- `MirrorAdapter(inner, repo, token)` satisfies PlatformAdapter.
<!-- /nebuko:section -->

<!-- nebuko:section 5b -->
## 5b. Change map
`src/nebuko/engine/run_cli.py` (workflow resource, caps), `defaults/workflows/bench.yaml`, `src/nebuko/adapters/mirror.py`, `src/nebuko/adapters/__init__.py`, `src/nebuko/bench/{summary,harbor_agent}.py`, `pyproject.toml` (bench extra), `docs/benchmarks.md`, `docs/reference.md`, tests.
<!-- /nebuko:section -->

<!-- nebuko:section 6 -->
<!-- /nebuko:section -->

<!-- nebuko:section 7 -->
## 7. Verification
Unit tests with stub Harbor base class and fake GitHub client; PORT_METHODS conformance for the mirror; test that bench.yaml has no human_gate and keeps the default chain; secret-leak test over run dir, usage.json and summary; optional slow smoke test with harbor.
<!-- /nebuko:section -->

<!-- nebuko:section 8 -->
## 8. Risks and migration
- Task env without network or Python 3.12: install() fails clearly.
- Cost blowup: per-trial cap.
- Secret leakage: redaction plus a test.
- Harbor API drift: pinned version in the extra.
No migration: all additions.
<!-- /nebuko:section -->

<!-- nebuko:section 9 -->
## 9. Open questions
- Q1: Which repo hosts mirror issues? Default: `NEBUKO_BENCH_REPO`; unset means no mirroring.
- Q2: PR from a trial? Default: off unless `NEBUKO_BENCH_PR=1`; the diff is always in the summary.
- Q3: Python >=3.12 and uv in task images? Default: install() installs uv.
- Q4: Cap defaults? Default: 60 turns, no cost cap.
- Q5: Issue per trial or per run? Default: per trial.
<!-- /nebuko:section -->

<!-- nebuko:section 10 -->
## 10. Change log
- Round 3: bench runs the default chain minus gate; workflow name flag; secrets, network and cost requirements added.
<!-- /nebuko:section -->

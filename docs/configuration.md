# Repository configuration: `.nebuko/nebuko.yaml`

The optional manifest holds the non-secret engine settings of one repository.
It is read from the caller's checkout; secrets never go in it. Every key is
optional. Unknown keys are ignored, so a newer manifest does not break an older
engine.

## Keys

| Key | Env var | Default | Meaning |
|-----|---------|---------|---------|
| `base_branch` | `NEBUKO_BASE_BRANCH` | `main` | The default branch. The engine resolves it once per run, with its commit `NEBUKO_BASE_SHA`; `git_diff` diffs against that commit, and the evidence checkout resolves against the branch. Letters, digits and `._/-`, at most 200 characters, no `..`, no leading `-`; anything else fails the run with a clear error. |
| `test_command` | `NEBUKO_TEST_COMMAND` | none | Shell command that runs the repo's tests. The shipped `run_tests` step runs it with `eval` from the workspace. Blank counts as unset. |
| `test_timeout_minutes` | `NEBUKO_TEST_TIMEOUT_MINUTES` | `20` | Minutes allowed for `run_tests`. |
| `test_env` | none (not exported) | none | Extra environment variables the `run_tests` child may inherit: exact names, or prefixes ending in `*`. See [The `run_tests` environment](#the-run_tests-environment). |
| `merge_main` | | `true` | Script steps merge `origin/<base_branch>` first, so they test what CI tests. A step opts out with its own `NEBUKO_MERGE_MAIN=0`. The shipped `git_diff` and `run_tests` opt out, so they test the branch head: a semantic conflict with newer base commits (no textual conflict) shows up in CI on the merge commit, not in `run_tests`. Other script steps, such as the red-test loop's `run_tests`, still merge. |
| `unsubscribe_on_start` | | `true` | Every run the engine mutes the token's notifications on the issue (GraphQL `updateSubscription`, state `IGNORED`), so Nebuko's comments do not notify. The mute is verified: when the thread is not `IGNORED`, the run logs the observed state and the token's login. It acts on the account the token posts as, never on the author: the author is muted only when the token is the author's own PAT (`GH_PAT`). On the personal lane and with an App token the mute applies to the bot, which does not stop the author's notifications; the run logs `muted <login>; the author <author> is not muted` once. The engine cannot unsubscribe another account, so to filter the author's notifications use the mail header `X-GitHub-Reason` (`subscribed` versus `mention`). To follow a thread again, subscribe on GitHub and set `unsubscribe_on_start: false`, because the next run would mute it again. Mentions and the human-action notices (for example `@author ... waiting for your approval`) still notify on purpose, and so does the final ping at the end of the run. |
| `default_workflow` | | `default` | Workflow used when none is named. |
| `agent_config` | `AGENT_CONFIG_PATH` | | Agent config file. |
| `access` | none (read by the token step) | `[]` | `owner/repo` names the run asks the token broker for credentials to (see [Cross-repository access](#cross-repository-access)). |
| `circuit_breaker_threshold` | `CIRCUIT_BREAKER_THRESHOLD` | | Agent calls allowed per issue. |
| `history_comment_count` | `HISTORY_COMMENT_COUNT` | | Comments read as history. |
| `pin_comment` | `PIN_COMMENT` | `false` | Pin the bot's comment. |
| `max_run_time` | `WORKFLOW_WALL_CLOCK_S` (seconds) | about 30 min (`3000` s) | Longest single-job run, see [Run limits](#run-limits-max_run_time-and-max_run_steps). `30m`, `5h`, `90m`, seconds, or `0` (no Nebuko limit). |
| `max_run_steps` | `WORKFLOW_MAX_STEPS` | `6` | Most steps a single-job run starts; `0` for no cap. |
| `epic` | none | see below | Autonomous epic budget: `autonomous` (`false`), `max_child_runs` (`20`), `max_agent_turns` (`400`), `max_cost_usd` (none = no ceiling, read from recorded run metrics), plus the per-task caps `max_attempts_per_task` (`5`) and `max_review_rounds` (`4`). See [`docs/epic-workflow.md`](epic-workflow.md). |
| `features.secret_scan` | | `false` | Opt-in secret scanning. |

Precedence is explicit env or workflow input, then the manifest, then the
built-in default. An empty input counts as unset.

## Run limits (`max_run_time` and `max_run_steps`)

Both keys bound a single-job user-repo run (see
[`docs/claude-code.md`](claude-code.md#single-job-user-repo-runs)).

- `max_run_time` accepts `30m`, `5h`, `90m`, `45s`, a number of seconds, or `0`.
  `0` means Nebuko sets no run-time limit: the run then stops only on a gate, a
  hold, the terminal step, a new human comment, the step cap, or the runner's job
  timeout. Unset, it is 3000 s, so a run stops after about 30 minutes.
- `max_run_steps` is a step count; `0` means no cap. Unset, it is 6.
- Precedence: the env vars (`WORKFLOW_WALL_CLOCK_S`, `WORKFLOW_MAX_STEPS`, kept for
  compatibility) > the personal repo's `.nebuko/nebuko.yaml` (personal-lane runs
  only; it is per user and does not change other users' runs) > this repo's
  manifest > the default. An env value of `0` means no limit.
- A value the driver cannot read is a lint error in this manifest (`lint-config`
  reports rule `C13-run-limits`). In the personal manifest it is logged and the next
  layer is used, because nothing lints the personal repo.
- The runner's job limit caps every run. On GitHub-hosted runners a job is killed at
  6 h, so Nebuko starts a step only if it finishes at least 10 min before that
  (`WORKFLOW_JOB_CEILING_S` overrides the ceiling, for self-hosted runners). A value
  above the job's `timeout-minutes` has no effect beyond that timeout.
- Token life: the org token lasts one hour. A run longer than that may fail
  mid-step with a 401. Until token refresh between steps lands (#1635), a value
  above one hour (or `0`) is accepted, but the run logs a warning and posts it once,
  in its first notice: `max_run_time … exceeds the token life`. The expired-token
  check before each step still stops the run cleanly between steps.

## Script steps read the committed manifest

The engine resolves the base once per run, before the first step: the base name,
its commit (`NEBUKO_BASE_SHA`) and the manifest committed at that commit. Script
steps read these from that snapshot. In the single-job loop an agent step shares
the checkout, so no script step reads refs after the snapshot. A script step takes
`test_command` and `test_timeout_minutes` from the committed manifest,
`origin/<base_branch>:.nebuko/nebuko.yaml`, not from the working tree. The session checkout is the branch under review, and
the dev agent can edit it. Reading the working tree would let a branch change the
command that runs on its own code.

- A `test_command` changed on the branch does not change what `run_tests` runs.
  It takes effect once it is merged to the base branch.
- The base ref is found without the working tree: the engine's `NEBUKO_BASE_BRANCH`,
  else the remote's default branch (`origin/HEAD`), else `main`. A working-tree
  `base_branch` is ignored, so a branch cannot point the lookup at a ref it made.
- A repo with no committed manifest on the base branch gets no manifest settings
  in script steps. `run_tests` then reports `no test_command configured`.
- If the committed manifest cannot be read (`origin/<base>` not fetched, or git
  fails) or is invalid, `run_tests` says so, exits 0 so review still runs, and
  logs a warning. It does not report `no test_command configured`.

**Trust model.** `test_command` runs with `eval` inside the engine job. That job
holds the provider secrets and the GitHub token. Whoever can merge to the base
branch can therefore run arbitrary commands in the job, as with any CI
workflow. The committed-manifest rule keeps a branch under review from changing
the command by editing it; it does not sandbox the command. Treat the base
branch's protection as the control for this setting. Repo-local workflow
overrides under `.nebuko/workflows/` have the same property.

### The `run_tests` environment

`run_tests` does not pass the engine's environment to the tests. The tests are
branch code, and they run next to the engine's credentials. The child gets only:

- `PATH`, `HOME`, `LANG`, `TERM`, `CI`, `TMPDIR`, `XDG_CACHE_HOME`, `SSL_CERT_FILE`,
  `SSL_CERT_DIR`;
- variables with the `UV_`, `PYTHON` and `LC_` prefixes, unless the name looks
  like a secret (it contains `TOKEN`, `PASSWORD`, `SECRET`, `CREDENTIAL` or `KEY`);
- the `NEBUKO_*` values the step sets itself (`NEBUKO_TEST_COMMAND`,
  `NEBUKO_TEST_TIMEOUT_MINUTES`, `NEBUKO_BASE_BRANCH`, `NEBUKO_BASE_SHA`,
  `NEBUKO_MANIFEST_NOTE`);
- the step's own `env`.

Tests that need more name them in `test_env`, read from the base snapshot like
`test_command`:

```yaml
test_command: npm test
test_env: [NODE_OPTIONS, "npm_config_*", NPM_TOKEN]
```

- An **exact name** passes if it is set in the engine's environment, even when it
  looks like a secret. You opted in on purpose. The value is then visible to branch
  code: a branch can print it or send it anywhere the tests can reach.
- A **prefix entry** (`name*`) passes the names it covers that do not look like a
  secret. `npm_config_*` passes `npm_config_registry` and not `npm_config_authtoken`.
- A **deny-list** overrides `test_env`, for both forms. These never reach the child:
  - `GH_TOKEN`, `GITHUB_TOKEN`, `GH_PAT`;
  - names starting with `ACTIONS_`, `CLAUDE_CODE_`, `ANTHROPIC_`, `WORKFLOW_` or `NEBUKO_`
    (except the `NEBUKO_*` values the step sets);
  - the `api_token_env` names of every agent config: the shipped `defaults/agents`,
    the repo's `.nebuko/agents` and the personal snapshot.
- A **prefix entry** is refused whole when it is a prefix of one of the guard prefixes
  of the guard prefixes `ACTIONS_`, `CLAUDE_CODE_`, `ANTHROPIC_`, `WORKFLOW_`, `NEBUKO_`
  and `GITHUB_`, or starts with one of them. So `GIT*` and `A*` are refused, because
  they cover `GITHUB_` and `ANTHROPIC_`. An exact name such as `GITHUB_SHA` or `GITHUB_REF_NAME` can still be
  opted in, with the visibility warning above.
- If an agent config cannot be read, **every exact name** is refused for that run and
  every prefix entry is refused too, because an unreadable file may declare any name as
  its `api_token_env`.

A refused entry does not stop the step. The step runs without it, the output
starts with a line such as `test_env exact name 'GH_TOKEN' refused: it is an engine
credential or lane value`, and the engine logs a warning. The step exits as usual.

Examples by ecosystem:

| Ecosystem | `test_command` | `test_env` |
|-----------|----------------|------------|
| Java (Gradle or Maven) | `./gradlew test` | `[JAVA_HOME]` |
| Rust | `cargo test` | `[CARGO_HOME, RUSTUP_HOME]` |
| Node (private registry) | `npm test` | `[NODE_OPTIONS, "npm_config_*", NPM_TOKEN]` |
| Go | `go test ./...` | `[GOPATH, GOCACHE, GOFLAGS, GOPRIVATE]` |

## `nebuko init`

`nebuko init` asks for the test command (blank for none, or `--test-command`) and
the default branch (`main`, or `--base-branch`). It writes both keys to
`.nebuko/nebuko.yaml` in the setup pull request.

- If the file exists, only the two keys change. Other keys, comments and their
  order are kept. The result is parsed again and must equal the old mapping with
  just these keys changed.
- If that edit is not safe (for example the key's line has a trailing comment,
  or the file is not a mapping), init refuses before writing and prints the
  lines to add by hand. It never overwrites the file.
- A file that cannot be read for a reason other than 404 also stops init.

## Cross-repository access

By default the agent's `gh` and `git` calls reach only the project repository.
When the token broker returns a `credentials` list, the engine routes calls per
repository through a credential map:

- **Read token** — read-only calls (`gh issue list`, `gh api` GET, GraphQL
  queries, `gh search`) against a listed repository.
- **Write token** — everything else (`GH_TOKEN`). A write to a repository the
  map does not grant write on fails with a 403, as it does without the map.

Routing is decided by the call kind, not by retrying a failed call. Unknown
`gh` subcommands count as writes.

The map is written to a 0600 file under `RUNNER_TEMP`, outside the workspace,
and its path is passed in `NEBUKO_CREDENTIAL_MAP_FILE`. With no map, nothing
changes. The file permission does not hide tokens from the agent: it runs as
the same user, so a read token is exposed to the agent as `GH_TOKEN` is today.
Do not treat the map as a security boundary.

The `gh` and git-credential shims run the engine's venv Python
(`sys.executable -I -m ...`). PyInstaller-frozen builds are not supported.

Limits: the broker only grants repositories with the same owner as the
project, and never more than the triggering user can already do. Cloning extra
repositories and cross-owner access are out of scope.

The project's `access:` key lists the extra `owner/repo` repositories the run
asks for, for example `access: [acme/docs]`. The token step reads it from
`.nebuko/nebuko.yaml` at the run's commit and sends it to the broker as
`extra_repos`. With no `access:`, no request body is sent. It is a request only.
On this project lane the broker grants a listed repository only if its
`.nebuko/access.yaml` allows the project and the run's ref is the default branch
(`no_opt_in`, `ref_not_default`). The personal lane (`access:` in
`nebuko-personal`, see [claude-code.md](claude-code.md)) checks the commenter's
read permission on the extra repository instead, and neither the ref nor the
opt-in file. Both lanes require the same owner as the project, the App installed
on the extra repository, and at most 20 entries. The token step reads the file with `yq` (v4) or `python3` with PyYAML; if neither parses
it, it skips the list with a notice.

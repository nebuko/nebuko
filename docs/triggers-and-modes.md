# Triggers and modes

How Nebuko is started, where the engine runs, and what credential it needs.
The rule behind this page is recorded in
[ADR-0018](adr/0018-trigger-layers-and-no-hosted-execution.md).

## The rule: no hosted execution

Nebuko-operated infrastructure never runs the engine for a user and never holds a
user's LLM credential. The credential lives where the engine runs:

- the user's own repository secrets, used by the user's own GitHub Actions;
- the user's own machine, for the CLI;
- the user's own runner.

The project's broker holds only the GitHub App's private key and the webhook
secret, per the design in [ADR-0017](adr/0017-claude-code-subscription-credential-strategies.md)
and [adoption.md](adoption.md). Changing this rule needs a new ADR (see ADR-0018).

## Layers

Each layer is optional. No layer requires the one below it to exist.

1. **Core, no third-party service.** The engine and the reusable workflow
   `.github/workflows/nebuko-workflow.yaml` (`workflow_call`). Credentials are
   repository secrets or a PAT (`GH_PAT`, a secret, not an input). Starts: a
   workflow in the repo that calls the reusable workflow, or the CLI.
2. **Convenience layer (opt-in, operated by the project).** A token broker
   (short-lived scoped tokens instead of a PAT), a webhook bridge (a comment
   becomes a `repository_dispatch`, so the project repo needs no workflow file
   and no secret), and a setup page. The broker and the webhook bridge are
   reported as implemented in `nebuko/token-broker`. That code is not in this
   repository, so its status is not verified here. The setup page
   (setup.nebuko.dev) is reported as deployed, with the same caveat. Its
   create-from-template link points at `nebuko/nebuko-personal-template`, a
   public template repository whose caller workflow follows the moving `latest`
   tag (the release workflow moves `latest` for stable releases). A repo created
   from it runs each stable release with its owner's credential; pinning is the
   control (see ADR-0017). Self-hosters never need them.
3. **One normalized trigger.** Every entry point builds the same `Trigger`
   (`src/nebuko/engine/models.py`). The engine does not care which one fired.

### The `Trigger` contract

| Field | Set by | Source |
|-------|--------|--------|
| `author` | the event | the login that triggered the event |
| `body` | the event | the comment or prompt text |
| `type` | the event | a free string (`Trigger.type` is not validated); the event names used today are `issue`, `issue_comment`, `workflow_dispatch` and `pull_request_review_comment` |
| `number` | the event | the issue or PR number |
| `issue_body` | the event | the body of the issue (`""` when unavailable) |
| `payload` | the event | the raw event JSON, for legacy resolvers |
| `org_repo` | `client_payload.org_repo` | target `owner/name` for a `repository_dispatch`; `""` otherwise |
| `step` | `client_payload.step` | optional step to run; `None` when absent |
| `agent_config` | `client_payload.agent_config` | optional agent config; `None` when absent |

`org_repo`, `step` and `agent_config` come only from `client_payload`, so only a
sender who can send a dispatch can set them. The Lane D template also rejects
any dispatch whose `client_payload.actor` is not the repo owner (guard 4).

## Trigger table

| Trigger | Needs a workflow file | Where the engine runs | Credential | Layer | Status |
|---------|-----------------------|-----------------------|------------|-------|--------|
| Comment on an issue (`/nebuko ...`) | Yes, in the project repo (the caller listens to `issues` closed and `issue_comment` created) | Project repo's Actions | Repo secrets or `GH_PAT` | Core | Implemented |
| `repository_dispatch` (`nebuko-run`) | Yes, the Lane D caller `.github/workflows/nebuko-run.yaml` | The receiving repo's Actions | Repo secrets or `GH_PAT` (`client_payload.gh_token`) | Core | Implemented for the Lane D template only (`nebuko init claude-code-repo`). A generic caller for other systems is not shipped. |
| `workflow_dispatch` | Yes | Actions | Repo secrets or `GH_PAT` | Core | Not implemented yet. The reusable workflow has no such trigger and no caller ships one. |
| `schedule` (cron) | Yes, a `schedule:` caller with a fixed task | Project or personal repo's Actions | Repo secrets or `GH_PAT` | Core | Not implemented yet. The example below is illustrative and untested. |
| CLI (`nebuko run agent`) | No | The user's machine | The user's environment | Core | Not implemented yet (#1451). The `nebuko` script today has `lint`, `lint-config`, `init` and the one-step runner. |
| `--personal` comment via the webhook | Only in the user's `nebuko-personal` repo | The user's own Actions | The user's own secret, sealed in the browser | Convenience | Reported as implemented in `nebuko/token-broker` (not verified in this repository; see `docs/webhook.md` there). A comment whose first line is the `nebuko run` command with `--personal` becomes a `repository_dispatch` on the commenter's private `nebuko-personal` repo, and the run happens in the user's own Actions. |

## Choosing a mode

- **Self-hosted with a PAT.** Use this if you want no third-party service. Add the
  caller workflow to your repo, put your provider key in repo secrets and `GH_PAT`
  in the secrets, and the comment trigger works. Nothing else is needed.
- **GitHub with the setup page.** Use this for the personal lane (`--personal`).
  The setup page is reported as deployed at setup.nebuko.dev (not verified in this
  repository). Its create-from-template link uses the public template
  `nebuko/nebuko-personal-template` (`latest` tracks stable releases; see
  ADR-0017 for the trade-off and pinning). The code is in `nebuko/token-broker`,
  not in this repository. Your credential is sealed in
  the browser and sent straight to your repo's secrets. Nebuko never stores it.
- **CLI only.** Use this to run the engine on your own machine with your own
  environment. `nebuko run agent` is not implemented yet (#1451), so today the
  CLI covers `lint`, `lint-config`, `init` and the one-step runner.

## Reference path: the workflow

The reusable workflow is the reference path. It is auditable, has no service
dependency, and is how other platforms integrate: they send a
`repository_dispatch` to a repo that has the Lane D caller.

### Cron example (illustrative, not implemented)

A `schedule:` caller with a fixed task. This shows the shape only; the
`schedule` trigger is not implemented yet, and the example is untested. The
claude-code subscription backend refuses `schedule` and actor-less runs (Guard 3
in `nebuko-workflow.yaml` and ADR-0017), so a scheduled run needs a provider API
key secret and a non-claude-code agent config.

```yaml
name: Nebuko nightly

on:
  schedule:
    - cron: "0 6 * * *"

jobs:
  nebuko:
    uses: nebuko/nebuko/.github/workflows/nebuko-workflow.yaml@<40-char-sha>
    with:
      prompt_body: "/nebuko run workflow"
      issue_number: 123
    secrets:
      GH_PAT: ${{ secrets.GH_PAT }}
      # Placeholder: replace OPENROUTER_API_KEY with your provider's api_token_env.
      OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
```

### Dispatch example (one HTTP call)

Any system that can make an HTTP request can start a run in a repo that has the
Lane D caller (`nebuko-run.yaml`):

```bash
curl -sS -X POST \
  -H "Authorization: Bearer $GITHUB_TOKEN" \
  -H "Accept: application/vnd.github+json" \
  https://api.github.com/repos/<owner>/<repo>/dispatches \
  -d '{
    "event_type": "nebuko-run",
    "client_payload": {
      "actor": "<owner>",
      "org_repo": "<org>/<repo>",
      "issue_number": 42,
      "prompt_body": "/nebuko run workflow",
      "gh_token": "<short-lived org-repo token>"
    }
  }'
```

The payload fields match [claude-code.md](claude-code.md#lane-d-per-user-repo-manual-dispatch-and-troubleshooting).
`actor` must equal the repo owner. The `gh_token` is the token for the org
repository (`org_repo`) and is visible to the repo owner in the run, so use a
short-lived token. The token in the `Authorization` header needs contents write
on the receiving repository, which is the caller's own repository, not the target
org repository.

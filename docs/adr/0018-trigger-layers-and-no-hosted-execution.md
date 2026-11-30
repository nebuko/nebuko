# ADR-0018: Trigger Layers and the No-Hosted-Execution Rule

**Status:** Proposed — 2026-11-30. Section 1 (the rule) and section 3 are the decision; section 4 is open (two App options, the decider has not chosen) and must be decided before this ADR is Accepted.
**Decider:** Olivier Norture (to confirm section 4)
**Related:** `docs/triggers-and-modes.md`, ADR-0017 (credential strategies, rule 2 "no custody", guards 1–6, Lane R #1393), `docs/claude-code.md`, `docs/adoption.md`, `src/nebuko/engine/models.py` (`Trigger`), issues #1099, #1451, token-broker #53, #56, #62

## Context

Nebuko has several ways to start a run: a comment on an issue, a
`repository_dispatch` to a per-user repo, a cron schedule, a CLI, and a future
bridge that turns a comment into a dispatch. Without a written rule, the
convenience features (a token broker, a webhook bridge, a setup page) could drift
into hosting the engine or holding a user's LLM credential. That would break the
custody guarantee of ADR-0017 and make Nebuko unusable without a third-party
service.

## Decision

### 1. No hosted execution (the rule)

Nebuko-operated infrastructure never runs the engine for a user and never holds a
user's LLM credential. The credential lives where the engine runs: the user's own
repository secrets (run in the user's own GitHub Actions), the user's own machine
(CLI), or the user's own runner. This extends ADR-0017 rule 2 ("No custody") from
credentials to execution.

Today the project's broker holds only the GitHub App's private key and the
webhook secret. The user's provider key or Claude token is sealed in the browser
and sent straight to GitHub. The only token that transits is the one-hour project
installation token placed in a dispatch payload. It is not stored, and the repo
owner can see it in the event. These are design claims from ADR-0017 and
`docs/adoption.md`. The broker and setup page are not in this repository.

### 2. Three layers, each optional

1. **Core, no third-party service.** The engine and the reusable workflow. The
   credential is repo secrets or a PAT (`GH_PAT`). Triggers: the comment workflow,
   `workflow_dispatch`, `schedule`, `repository_dispatch`, and the CLI.
2. **Convenience layer (opt-in, operated by the project).** The token broker, the
   webhook bridge and the setup page. Self-hosters never need them, and no layer
   requires the layer below it.
3. **One normalized trigger.** Every entry point builds the same `Trigger` model
   (`src/nebuko/engine/models.py`). The engine does not care which one fired. The
   fields and who may set them are documented in `docs/triggers-and-modes.md`.

The reusable workflow is the reference path. It is auditable, depends on no
service, and is how other platforms integrate through `repository_dispatch`.

### 3. Changing the rule

Changing rule 1 requires a new ADR. Changing it is not a feature. The decisions
that would need to be made first include:

- a listener or self-hosted runner on the user's side (the parked Lane R, #1393,
  is the closest existing design). Its guards 1–6 in ADR-0017 apply, including
  the owner-assert guard (guard 4) and the insider-risk guard;
- whether any Nebuko-operated component may receive or relay a user's LLM
  credential, even briefly;
- who runs the engine, and whose Actions minutes and provider account pay for it.

### 4. Implications for the GitHub Apps

The broker's webhook needs a GitHub App that subscribes to the `issue_comment`
event. Two options are open. The decider has not chosen between them, so neither
is adopted here.

- **Option A: the main Nebuko App.** One App to install, with the webhook enabled
  and `issue_comment` subscribed. The main App is changed.
  Trade-off: every issue comment in every repository where the App is installed
  is delivered to the broker, including adopters who never opted into the personal
  lane. The broker verifies the signature, answers 202 for anything that is not a
  personal command, keeps no comment text, and logs reason codes only. Adopters
  would need to be told before the webhook is enabled.
- **Option B: a separate opt-in App for the personal lane** (staging:
  `nebuko-staging`, token-broker #62). The main App is not changed. Only users who
  install this App get the `issue_comment` subscription.
  Trade-off: a second App to install and maintain, and the webhook bridge is only
  reachable through it. The main App's installations never reach the broker.

The issue's stated preference is Option B, because it keeps the subscription away
from adopters who did not opt in. The privacy note and setup lessons are tracked
in token-broker #64. Whichever option is chosen, the way back is to blank the
webhook URL in the App settings.

Rule 1 is unchanged by this decision. The broker still never runs the engine and
never holds a user's LLM credential.

## Consequences

- Docs and the README link to one page of trigger facts. Each trigger row is
  marked implemented or "not implemented yet", and only the code in this repo
  counts as implemented.
- The engine's `Trigger` contract is the seam for any future adapter. A new
  platform adapter must build the same `Trigger` and must not add hosted execution.
- The broker and the webhook bridge are reported as implemented in
  `nebuko/token-broker` (see its `docs/webhook.md`), not in this repository. That
  status is not verified here and must be checked there.
- Open inconsistency: ADR-0017 places `gh_token` in the dispatch payload in two
  places (around lines 133–135 and 192–193) with different wording. This ADR
  follows the issue: the one-hour project token is in the payload. The ADR-0017
  wording is not changed here.

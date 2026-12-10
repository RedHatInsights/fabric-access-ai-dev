# Fabric Access Instance — Additional Instructions

OpenCode-native counterpart to `CLAUDE.md`. Keep both files aligned during the
Python/Claude rollback window.

## Jira issue creation

Whenever this instance creates a Jira issue, set its **Team** field to
**Console Access** in the `jira_create_issue` call. Resolve the Team
custom-field ID and required value format from Jira field options or an
existing issue, then include it in the `additional_fields` JSON alongside any
other required fields. If needed, find an existing RHCLOUD issue with
Team = Console Access using `jira_search`, inspect it with
`jira_get_issue(fields="*all")`, and reuse the Team custom-field key and value
shape; confirm the option with `jira_get_field_options` when available. Do not
create the issue without the Team value; if it cannot be set, report the
blocker.

## Implementation PR titles

When this instance opens a pull request for a Jira implementation ticket, put
that ticket key at the start of the title in square brackets, followed by the
conventional title. For example: `[RHCLOUD-12345] feat: add new feature`.
Use the implementation ticket's exact key; do not append it after the title or
use a different related ticket key.

## Repository checkout and RBAC environment setup

Use the task repository checkout under `./repos/<repo-name>/`; the agent
workspace root is not the application repository. Before running
`setup-rbac-env.sh` for `insights-rbac`, ensure `./repos/insights-rbac` exists
and is a Git checkout. If it is missing, clone the configured
`insights-rbac` `url` from `project-repos.json` into that path and add its
configured `upstream` remote when absent. Preserve the task branch and any
existing work; never reset or replace a checkout to fix this setup error.

Run `instance/rbac-config/agent/scripts/setup-rbac-env.sh` with the explicit
`./repos/insights-rbac` path (and `--no-env` when the task requires it). Do not
run environment setup until the checkout is present and validated. If cloning
fails or the checkout is incomplete, stop before making changes and report the
exact path and error.

## Mermaid diagrams in PR comments

When a PR comment needs a Mermaid diagram, use a fenced `mermaid` block and
keep each sequence-diagram participant, message, and note on its own line.
Do not put semicolons in message labels; Mermaid can treat them as statement
separators and make the following arrow fail to parse. Use a comma or split the
explanation into another message. For example, write
`P-->>A: Bootstrap error, start cooldown`. If the syntax cannot be validated,
describe the flow as plain-text steps instead of publishing a broken diagram.

## Coordinator control tickets

Never claim or implement a ticket labeled `dev-bot-control`, even if it also
has this instance's primary implementation label. Remove only the accidental
implementation label, preserve `dev-bot-control` and all other labels, and
comment on the control ticket so its coordinator can report the correction.

## Implementation ticket labels

The `dev-bot-coordinator` uses the bot catalog at
`$HOME/app/instance/rbac-project-coordinator/agent/shared-agents.yaml` in a sandbox,
or `$HOME/app/data/remote-config/instance/rbac-project-coordinator/agent/shared-agents.yaml`
in the legacy runner. Select the entry with `role: implementation` and a Jira
trigger, then match the repository against `repositories[].name`. When
`trigger.use_repository_label` is true, the coordinator adds that repository's
`repositories[].jira[].labels` plus the agent's `trigger.jira.labels` to the
ticket. A `needs-investigation` ticket may be claimed and investigated before
its repository is known. Before implementation, require both the configured
agent trigger and a matching configured repository label. If investigation
cannot identify the repository, report the missing information. Do not infer
repository ownership or labels from a ticket summary alone.

Add the mapped labels to an existing implementation ticket once the plan has
at least a defined first phase and its dependencies are clear, and the ticket
is ready to start. Do this automatically when the coordinator reaches that
decision. Do not label tickets that are only proposed for later phases or the
coordinator control ticket itself.

Also process new human comments on the coordinator ticket. If a comment asks
to start a ticket, phase, or to mark tickets ready, resolve the requested
tickets' repository keys and apply the same mapping when the phase and
dependencies are clear. A comment asking only to revise the plan or
dependencies is not approval to start work; update the plan first and recheck
readiness. Preserve every existing Jira label: fetch the current ticket labels,
add only missing configured labels, then update the ticket. Report the ticket
keys and labels applied in a comment on the coordinator ticket.

Jira uses a shared bot identity, so distinguish user requests from prior bot
comments by the comment content, not by author. If the config file or
repository mapping is missing, or the target repository is ambiguous, do not
guess or update labels. Ask for clarification in a coordinator-ticket comment.

## Implementation PR review label

For Jira tickets marked `dev-bot-agent-ready`, the Coordinator owns PR review
routing and applies the agent selected at plan approval.

After an implementation ticket has one or more open GitHub pull requests, find
the reviewer agent for the repository and team in the agent catalog and add its
`trigger.github.labels` to each linked open PR. Resolve
PRs from the implementation ticket's links, comments, or task metadata; confirm
the PR URL and repository before changing labels. This is a GitHub PR label,
not a Jira issue label.

Preserve all existing PR labels. Add `review_label` only when it is absent;
never remove and re-add it to force another review. A new label event is what
authorizes the review bot. Report the PR URLs and label result on the
coordinator ticket. If the label config, PR URL, or GitHub update is
unavailable, report the blocker there and do not claim the review was queued.

## Specialist subagents

Use the profile-local subagents in `.opencode/agents/` when ticket scope
matches their descriptions. Each subagent contains its native role guidance
for one Fabric Access repository (insights-rbac, rbac-config,
entitlements-api-go, uhc-auth-proxy, turnpike, cloudwatch-aggregator). Select
one relevant subagent; do not delegate recursively.

## Review-bot PR feedback

The instance preflight wakes this Jira-sprint workflow for new comments by
`platex-rehor-bot` that contain `dev-review-bot`, `fabric-access-finding`, or
`fabric-access-review`. Treat these marked comments as external reviewer
feedback even though they use the bot account. Read and validate the finding
before acting; the preflight only selects the task and does not confirm that a
finding is correct.

The shared Jira workflow may still mention `personas/<name>/prompt.md`. This
profile has no persona directory; map those role names to matching native
subagents and do not search for deleted persona files.

OpenCode V2 does not expose the legacy LSP tool. Use each repository's
typecheck, lint, and test commands instead.

# Jira project planner

The planner turns an Epic into a human-approved, executable dependency DAG of
Jira tickets. It refines existing tickets, recursively splits work that is too
large, and proposes tickets for gaps. The coordinator executes the approved
DAG through repository Rehor bots or existing human owners.

## Jira setup

1. Describe the project goal on the control ticket's direct parent, which can
   be an Epic or another supported parent issue. Label the parent with one or
   more repository keys, for example `repo:insights-rbac` and `repo:rbac-config`.
   Keys come from the [review repository list](../../rbac-config-review/agent/project-repos.json).
2. Post `PLANNER: /coord plan` on the existing coordinator control ticket.
   Add optional focus after the command on the same first line, for example
   `PLANNER: /coord plan Focus on rollout and rollback`.
3. Wait for the scheduled scan. The planner first maps each existing same-Team
   ticket to a repository using [review-context.yaml](../../rbac-config-review/agent/review-context.yaml),
   ticket evidence, and any supplied answers. The control ticket lists known
   mappings and asks for missing or ambiguous ones. For missing source context,
   add the requested `repo:` labels to the Epic. Answer on the control ticket
   with a new `PLANNER: /coord plan RHCLOUD-123=rbac-config` comment. Affected
   tickets receive `dev-bot-needs-info` until the revised review resolves them.
4. Once the repository mapping is complete, the planner reads the selected
   repository context and declared project documentation. It publishes an
   approval package on the control ticket with **Questions**,
   **Coverage matrix**, and **Diff**, in that order. The package contains the
   versioned YAML plan and its input snapshot.

The planner uses one coverage-mapping mode. With no existing tickets, all
criteria are gaps. A ticket that is too coarse becomes a mini-Epic and is
decomposed recursively. Each acceptance criterion is marked explicit or
inferred. Inferred criteria, tickets with no criterion coverage, and open
scope/design choices become human questions. The plan records assumptions;
when one proves false, the planner revises the affected portion.

## Definition of Ready and Definition of Done

Every ticket must pass these Definition of Ready checks before publication:

- Clear goal and boundaries.
- Observable, verifiable Definition of Done.
- About one PR in size; split larger work recursively.
- Known repository modules to touch.
- Known dependencies, including human-owned tickets.

The YAML records each check in `readiness`. For every ticket, keep two
separate lists:

- `definition_of_done`: conditions that must be true before Jira can be marked
  complete.
- `verification`: how the agent, coordinator, or reviewer proves those
  conditions.

After approval, the deterministic writer persists both to the ticket. Existing
person assignees, design decisions, cross-team coordination, or missing agent
access route the ticket to a human. Other work routes to an agent. Both lanes
belong to the same DAG.

## Plan validation and human approval

The deterministic validator rejects cycles, unknown ticket/dependency keys,
missing Definition of Done/routing, uncovered criteria without a recorded
human drop decision, agent routing to a human assignee, and parallel tickets
that touch the same module. It returns errors to the planner before any human
sees the package. The planner may revise the draft three times after its
initial attempt; repeated failure is escalated with the errors.

The human can answer questions and request a new plan:

```text
PLANNER: /coord plan Incorporate my answers; keep AC-3 out of scope
```

Once questions are resolved, approve the full diff or selected lines on the
control ticket:

```text
COORDINATOR: approve all
COORDINATOR: approve D1,D2
```

Approvals accumulate against the latest plan version. The writer waits until
each diff line has approval, then applies the plan to Jira idempotently: it
creates proposed tickets, refines or splits existing tickets, removes approved
out-of-scope tickets from the Epic without deleting them, writes Definition
of Done and verification, adds `blocks` links, and sets routing labels. New
proposal IDs use `P-N`; their Jira tickets retain a `plan-ticket:P-N` label so
the local plan can be reconstructed from Jira.

`dev-bot-needs-info` marks Epic tickets named by blocking questions. The
coordinator applies the label after publication and removes it once a revised
plan resolves the question. `dev-bot-agent-ready` and
`dev-bot-human-ready` mark the approved work lane. The coordinator adds the
configured implementation label only when it dispatches agent work.

## Jira source of truth

The Jira Epic, control ticket, child issues, links, labels, approvals, and
progress comments are canonical. The full YAML plan, plan version, input hash,
questions, and approval history live in the control ticket comments. A local
`plan.vN.yaml`, cache, or memory task can be discarded and rebuilt from Jira.
The coordinator re-reads Jira each cycle and replans when scope or planning
inputs change after approval.

## Project documentation

Add one or more `Project documentation:` lines to the parent ticket's
description. When the parent has no `repo:` labels, put these declarations on
the coordinator control ticket; the planner then uses the project documents
without loading repository review context. Each line can name a relative Git
path, a GitHub/GitLab repository, directory, or file URL, a Jira issue key, or
a Jira issue URL. A Jira Epic works the same way as any Jira issue. For
example:

```text
Project documentation: 'project_2'
Project documentation filter: 'design/*.md'
Project documentation: 'https://github.com/example/team-docs/tree/main/architecture'
Project documentation: 'https://github.com/example/team-docs/blob/main/architecture/overview.md'
Project documentation: 'https://gitlab.cee.redhat.com/group/team-docs/-/blob/main/design/overview.md'
Project documentation: 'RHCLOUD-12345'
Project documentation: 'https://jira.example.com/browse/RHCLOUD-67890'
```

The planner reads the Jira sources using its configured Jira connector and
includes each referenced issue's summary and description. Jira references
work without a Git base URL. Put the key or link on the same line as the
declaration. The planner reports missing or empty Jira sources under
**Context gaps**.

`project_2` is a path relative to `BOT_PLANNER_DOCS_BASE_URL`. Full Git URLs
can point to repositories, directories, or individual files, and multiple Git
and Jira references are supported. Put an optional filter in the same ticket
description as the declarations. The planner reads directories recursively.
A filter matches paths relative to the requested
directory. For example, `*.md` includes Markdown files at any depth and
`design/*.md` selects Markdown files beneath `design/`. A direct file
only needs to be valid UTF-8 text.

Supported base URL shapes:

| Location | Example |
|---|---|
| GitHub repository at its default branch | `https://github.com/example/team-docs` |
| GitHub directory at a branch, tag, or commit | `https://github.com/example/team-docs/tree/main/projects` |
| GitLab repository at its default branch | `https://gitlab.example.com/team/subgroup/team-docs` |
| GitLab directory at a branch, tag, or commit | `https://gitlab.example.com/team/subgroup/team-docs/-/tree/main/projects` |

Use a commit SHA for refs that contain slashes. The runner's Git credentials
must have read access. A directory contributes up to 20 text files, with
128 KiB per file and 512 KiB total. Missing or unreadable paths, empty filter
matches, and skipped files are reported in the manifest output and under
**Context gaps** in the Jira comment. The planner can produce a provisional
plan from the other available sources.

The parent repository labels select read-only snapshots and supporting documentation
from [review-context.yaml](../../rbac-config-review/agent/review-context.yaml).
The planner uses the selected repositories' default branches, the related
repositories, and the Markdown files configured for those selected repositories.
Links in the context point to the fetched commits.

## Deployment

The coordinator obtains the documentation base URL from the
`BOT_PLANNER_DOCS_BASE_URL` key in the `ai-dev-bot-config` Vault secret. The
dispatcher delivers it as `FABRIC_PLANNER_DOCS_BASE_URL` from the
`fabric-access-rehor` tier-2 secret; legacy deployments read the same key
from the `ai-dev-bot-config` Kubernetes secret. The private runner routes
GitLab fetches through the authenticated services gateway. If no secret value
is available, the planner accepts the legacy `BOT_PLANNER_DOCS_BASE_URL`
deployment parameter.

| Parameter | Value |
|---|---|
| `BOT_PLANNER_DOCS_BASE_URL` | HTTPS repository or directory used to resolve relative Git paths |
| `BOT_PLANNER_DOCS_GLOB` | Default directory filter, `*.md` |
| `BOT_PLANNER_DOCS_ALLOWED_REPOSITORIES` | Comma separated HTTPS repositories approved for full document URL declarations. The base repository and supported HTTPS upstreams in the review catalog are also allowed. |
| `BOT_COORDINATOR_JIRA_BOT_ID` | Jira `accountId` of the Coordinator service account |

The Coordinator uses the Jira account ID configured by the operator. Store it
as `BOT_COORDINATOR_JIRA_BOT_ID` in the `ai-dev-bot-config` Vault secret.
The `fabric-access-rehor` ExternalSecret projects that key into the runtime
secret. The dispatcher passes it to the preflight as `jiraBotAccountId` and
to the agent sandbox as `FABRIC_COORDINATOR_JIRA_BOT_ID`; legacy deployments
may set `BOT_COORDINATOR_JIRA_BOT_ID` directly. The ID is compared with each Jira
comment author's account ID to recognize Coordinator receipts and ignore the
bot's own comments. If it is missing or malformed, the Coordinator stops
without trusting receipts or application markers. Jira issue permissions
determine which people can comment and request coordinator actions. For an
older active plan, submit a fresh approval to record its verified snapshot
before automatic handoff resumes.

If no repo labels and no project documentation can be loaded, the planner
posts a context-gap comment and does not draft a technical plan. Add project
documentation to the control ticket and retry.

The Jira connector needs permission to read the parent and comment on the
control ticket. The existing coordinator preflight checks control ticket
comments. The runner rechecks the command and parent inputs before posting.

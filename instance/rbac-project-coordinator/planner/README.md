# Jira project planner

The planner turns an Epic into a human-approved, executable dependency DAG of
Jira tickets. It refines existing tickets, recursively splits work that is too
large, and proposes tickets for gaps. The coordinator executes the approved
DAG through repository Rehor bots or existing human owners.

## Jira setup

1. Describe the project goal on the control ticket's direct parent, which can
   be an Epic or another supported parent issue. Every direct Epic child is
   included in the plan regardless of Jira Team. Repository labels such as
   `repo:insights-rbac` and `repo:rbac-config` add implementation context;
   keys come from the [review repository list](../../rbac-config-review/agent/project-repos.json).
   Labels on the control ticket and child tickets also contribute candidate
   repositories. The planner checks each label against the child's work and
   repository code before assigning it.
2. Post `/coord plan` on the existing coordinator control ticket.
   Add optional focus after the command on the same first line, for example
   `/coord plan Focus on rollout and rollback`.
3. Wait for the scheduled scan. The planner maps each existing direct child
   ticket to a repository using [review-context.yaml](../../rbac-config-review/agent/review-context.yaml),
   labels from the control ticket, parent Epic, and child tickets, ticket
   descriptions, source code, and any supplied answers. Labels are evidence,
   not blanket routing: the planner checks that the selected repository fits
   each ticket. The control ticket lists known mappings and asks only about
   unresolved choices. Missing mappings do not stop planning: affected tickets
   are parked on blocking ticket-scoped questions and state the lane they will
   have after unparking. Add `repo:` labels
   to the control ticket, parent Epic, or affected child ticket where they best
   describe the work, or clarify the mapping with a new `/coord plan` request.
   Existing Jira Team assignments are preserved. For a child without a Team,
   the planner recommends the control ticket's Team and parks the ticket on the
   missing implementation route until someone updates its Jira ownership field.
4. The planner reads selected repository context and declared documentation
   when available. It publishes an approval package even when context is
   incomplete, with **Questions**,
   **Coverage matrix**, and **Proposed changes**, in that order. The package contains the
   versioned YAML plan and its input snapshot.

The planner uses one coverage-mapping mode. With no existing tickets, all
criteria are gaps. A ticket that is too coarse becomes a mini-Epic and is
decomposed recursively. Each acceptance criterion is marked explicit or
inferred. Inferred criteria, tickets with no criterion coverage, and open
scope/design choices become human questions. The plan records assumptions;
when one proves false, the planner revises the affected portion.

Questions should be plain-language decisions, not requests for the user to
design the code. The planner inspects repositories, tests, issue links, and
child descriptions to identify modules, paths, API behavior, and verification
steps. If a genuine product or scope choice remains, the question should say
what is unclear, summarize the evidence, explain why the answer matters, and
recommend a concrete option.

For each existing direct Epic child ticket, the planner context includes the
full description and any Jira field named **Acceptance Criteria** or **AC**.
Use these details to clarify the ticket's scope and preserve its requirements
when refining or splitting it. Surface conflicts with the parent criteria as
blocking questions.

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

You can answer several questions in one comment. Start each answer on its
own line with the published question ID.

```text
answer Q-1: Keep AC-3 out of scope for this release.
answer Q-2: Start the rollout with canaries.
```

Post `/coord plan` as a separate comment to incorporate the answers.
If a plan already considered an answer and left the question open, post a
new answer comment for that question before requesting another plan.

Once questions are resolved, approve all or selected proposed changes on the
control ticket:

```text
/coord plan approve all
/coord plan approve D1,D2
```

Approvals accumulate against the latest plan version. The writer waits until
each proposed change has approval, then applies the plan to Jira idempotently: it
creates proposed tickets, refines or splits existing tickets, removes approved
out-of-scope tickets from the Epic without deleting them, writes Definition
of Done and verification, adds `blocks` links, and sets routing labels. New
proposal IDs use `P-N`; their Jira tickets retain a `plan-ticket:P-N` label so
applied proposal IDs can be matched to Jira tickets.

`dev-bot-needs-info` marks Epic tickets named by blocking questions. The
coordinator applies the label after publication and removes it once a revised
plan resolves the question. `dev-bot-agent-ready` and
`dev-bot-human-ready` mark the approved work lane. The coordinator adds the
configured implementation label only when it dispatches agent work.

Questions declare `scope: tickets` or `scope: epic`. A ticket-scoped question
names one or more tickets and can be answered without changing project scope;
those tickets are parked during approval while the rest of the plan proceeds.
An Epic-scoped question keeps approval blocked. Older plans without `scope`
are treated as Epic-scoped.

Parking reasons include open ticket questions, missing implementation routes,
incomplete external blockers, dependent tickets, and an accepted manual park.
The coordinator records reasons on the ticket, adds `dev-bot-unclarified`, and
keeps parked work out of the executable DAG. Criteria covered only by parked
tickets are marked `deferred`. A ticket can be unparked only after every reason
is resolved; its dependents are recalculated from the DAG.

`/coord resolve` reads the latest 50 Jira comments per issue and applies the
configured per-ticket and run limits. Rehor starts the same resolve workflow
after new comments, a cleared external blocker, or a completed Fullsend batch
when those settings are enabled; a manual command is not needed for those scans.
Resolver context includes read-only snapshots of routed repositories, declared
project and review documents, and open PRs for planned tickets. Actions can cite
only paths, documents, PRs, Jira issues, and comments verified in that context.
`/coord accept` records the human decision. Validated answers to ticket-scoped
questions, manual parks, and unparks for non-question reasons update the current
plan as a minor revision directly. Dependency changes also apply directly when
they preserve the validated parking set and acyclic DAG. Unparking a ticket
parked on a question, answering an Epic-scoped question, scope changes, ticket
creation, refinement, rerouting, and unresolved closure decisions go through the
Planner and still require `/coord plan approve` before Jira writes or handoffs. The direct close track requires a merged PR
that references an already-done ticket, or an existing Jira duplicate link to
a ticket in the same Epic. Without the duplicate link, route the proposal
through the Planner and require approval. `/coord reopen KEY` is limited to
tickets with a Coordinator closure footer. Use `/coord park KEY [reason]` and
`/coord unpark KEY` for explicit manual parking changes.

Approved decisions and ticket-specific plan changes are also recorded in each
affected Jira description's bounded `Coordinator updates` block. It uses stable
plan references, keeps the five newest detailed entries, and folds older
entries into a deterministic summary. The Coordinator strips this block before
snapshot hashing, while the Planner can read it as evidence. Preserve it when
editing a ticket description.

The Resolver can record a factual answer automatically only in `auto-factual`
mode when a verified citation supports it with high confidence. Under
`confirm-all`, factual answers are proposed as `R-N` actions too. Policy,
product, priority, and scope choices always need a human decision. An
`scope: tickets` question parks its named tickets and dependents; an open
`scope: epic` question blocks approval and triggers a full planning run.
`/coord reject R-N <reason>` records a rejection without applying the action.
Use `/coord steps` to set answer mode, automatic scan triggers, and the
control/Epic/child/external/total comment limits.

Accepted Resolver Planner-track actions start a draft from the `/coord accept`
comment. The Planner builds an incremental guard from the saved plan and live
ticket snapshot. It limits changes to the affected tickets and direct DAG
neighbours, permits phase recomputation and covered/deferred flips, and caps
new proposals at the accepted create actions. A stale plan, an open Epic-scoped
question, a large affected set, or a human `/coord plan` request selects a full
run. The deterministic validator checks incremental bounds before publication;
published state drops the temporary guard so later direct updates are not
restricted by it. Accepted Resolver actions are marked consumed only after the
plan comment and task document are published.

## Jira source of truth

Jira is canonical for the Epic, control ticket, child issues, links, labels,
approvals, and progress comments. The validated `planner-plan-v1` Bot Memory
task document stores the structured plan, repository mappings, version, input
hash, questions, and assumptions. Jira comments carry readable plan and
repository-review summaries with request receipts, not YAML or JSON. Local
`plan.vN.yaml` and `repository-review.yaml` files are temporary drafts. The
coordinator re-reads Jira each cycle and replans when scope or planning inputs
change after approval. If an existing task has no planner document, do not
rebuild it from old comments; ask for a fresh `PLANNER: /coord plan` request.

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
| `COORDINATOR_CLOSED_STATUSES` | Comma separated Jira status names considered closed; defaults to `Done,Closed,Resolved`. Jira transition IDs are discovered at runtime. |
| `COORDINATOR_REOPEN_STATUSES` | Comma separated Jira status names allowed for `/coord reopen`; defaults to `To Do,Open,Reopened`. |

The dispatcher reads Jira `/myself` through its authenticated host-side route
and passes the verified account ID in the sandbox input envelope's
`metadata.verifiedJiraAccountId`. Coordinator helpers compare that value with
Jira comment authors to recognize receipts and ignore the bot's own comments;
they do not call Jira REST from the sandbox. No Jira account ID Vault setting
is required. Jira issue permissions determine which people can comment and
request coordinator actions. For an older active plan, submit a fresh approval
to record its verified snapshot before automatic handoff resumes.

If no parent description, existing direct Epic children, human answers, project
documentation, or repository context is available, the planner still publishes
a question-only draft. It does not invent implementation tickets or acceptance
criteria. Missing repository details on existing tickets become blocking
ticket-scoped questions; every existing ticket stays in a minimal plan and
unready work is parked, stating the lane it will have after unparking, until a
revised plan resolves those questions.

The Jira connector needs permission to read the parent and comment on the
control ticket. The existing coordinator preflight checks control ticket
comments. The runner rechecks the command and parent inputs before posting.

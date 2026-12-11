# fabric-access-ai-dev

Custom bot runner instance for the Fabric Access team, built on [dev-bot](https://github.com/RedHatInsights/platform-frontend-ai-dev).

Focused on [insights-rbac](https://github.com/RedHatInsights/insights-rbac) — a Django REST Framework microservice providing Role-Based Access Control for console.redhat.com.

## Architecture

Uses dev-bot as a git submodule. The submodule ships `Dockerfile.runner` which builds the full bot image and runs instance-specific customization hooks from this repo.

```
fabric-access-ai-dev/
├── dev-bot/        # Git submodule (don't modify)
├── setup.sh        # Custom build steps (dnf install, pip install, etc.)
├── instance/       # Extra files COPYed into the image
│   ├── rbac-config/              # Jira-sprint instance
│   │   └── agent/
│   │       ├── instance.yaml        # workflow: jira-sprint
│   │       ├── project-repos.json
│   │       ├── mcp.json
│   │       └── personas/
│   ├── rbac-config-konflux/      # Konflux PR-squash instance
│   ├── rbac-project-coordinator/ # Jira coordinator with an independent planner workflow
│   │   └── agent/shared-agents.yaml   # Runtime catalog of bot triggers and repo scope
│   ├── rbac-config-pr-label/     # GitHub PR-label instance (label: dev-bot)
│   │   └── agent/
│   │       ├── instance.yaml        # workflow: ./workflows/pr-label
│   │       ├── project-repos.json
│   │       └── workflows/pr-label/
│   └── rbac-config-review/       # GitHub review-only instance (label: dev-bot-review)
│       └── agent/
│           ├── instance.yaml        # workflow: ./workflows/review-only
│           ├── project-repos.json   # PR review allowlist
│           ├── review-context.yaml  # related repos and direct Markdown links
│           └── workflows/review-only/
└── README.md
```

One instance = one workflow. `rbac-config` still starts from Jira. Jira implementation PRs use a title that starts with the ticket key, such as `[RHCLOUD-12345] feat: add new feature`. `rbac-config-pr-label` watches open GitHub PRs labeled `dev-bot`, creates a memory-server task, and pushes commits / review suggestions onto that same PR. It adds a bracketed Jira key at the start of a PR title when one is missing, creates and links a Jira Task when a labeled PR has no key, and updates that Jira issue to **Release Pending** when the PR merges.

To run the PR-label instance, deploy a **second** bot with the same image. Do not copy the Jira bot's `BOT_LABEL` or `BOT_INSTANCE_ID`.

| Parameter | Required | Example |
|-----------|----------|---------|
| `BOT_CONFIG_PATH` | yes | `instance/rbac-config-pr-label` |
| `BOT_NAME` | yes | a name distinct from the Jira bot (e.g. `devbot-fabric-access-pr-label`) |
| `BOT_INSTANCE_ID` | yes, **must differ** from the Jira and Konflux bots | e.g. `fabric-access-pr-label` |
| `BOT_PR_LABEL` | no (defaults to `dev-bot`) | GitHub PR label to watch |
| `BOT_LABEL` | ignored by this workflow | leave as-is; it is the Jira ticket label |

The GitHub label is `BOT_PR_LABEL`, not `BOT_LABEL`, so a copied Jira deploy target cannot accidentally search for the Jira label on GitHub.

### Review-only instance

`rbac-config-review` scans the GitHub repositories in its `project-repos.json`
for open PRs carrying the label configured by `review-context.yaml` (currently
`dev-bot-review`). It reviews at most one PR per cycle and publishes a GitHub
summary with inline comments for verified findings. The workflow is read-only
for source code. Its settings, review-context and dimensions YAML, selection
rules, and review stages are documented in the
[review bot README](instance/rbac-config-review/README.md).

The GitHub PR label is `review-context.yaml: review_label`; deployment
`BOT_LABEL` identifies the runner and does not control PR selection. The review
instance configuration lives under `instance/rbac-config-review` and is
deployed separately from the Jira and PR-label instances. This profile handles
GitHub PRs; the `app-interface` GitLab repository needs an MR adapter before it
can enter this queue.

No Dockerfile in this repo — Konflux points at `dev-bot/Dockerfile.runner`.

## Jira project coordinator

instance/rbac-project-coordinator runs the Jira coordinator and planner. The
planner turns a parent Epic and all its direct child tickets into a human-approved
dependency DAG. It refines coarse tickets, fills coverage gaps, checks
readiness, and routes each ticket to a repository Rehor bot or a human. The
coordinator applies approved changes in Jira, dispatches unblocked agent work,
tracks human-owned work, and reports progress. Jira is canonical; local plans
and memory are disposable.

Deploy a separate bot target using deploy/template.yaml or
deploy/rbac-config-template.yaml, with a distinct BOT_NAME and
BOT_INSTANCE_ID. Set these coordinator parameters:

| Parameter | Value |
|---|---|
| BOT_CONFIG_PATH | instance/rbac-project-coordinator |
| BOT_LABEL | dev-bot-coordinator |
| BOT_EXECUTION_ENGINE | coordinator |
| REHOR_OPENCODE_DEPLOYMENT_CONFIG | /home/botuser/app/instance/rbac-project-coordinator/opencode-deployment.json |

The target also needs the repository allowlist and Jira credentials. The
review bot and coordinator/planner reference a team in the catalog's top-level
`teams` mapping for Jira project, Team ID, field, and labels. The coordinator
checks that a control ticket's project and Team match its configured team.
For review follow-ups the target repository selects its owning team; for
example, `insights-chrome` uses Console - Framework and `inventory-api` uses
Console - Kessel.

The review bot and coordinator/planner read the catalog for bot roles, Team
references, trigger filters, repository scope, and per-repository Jira labels.
Set `AGENTS_CONFIG_PATH` to an absolute local file path or a GitLab file URL,
such as `https://example.invalid/group/project/-/blob/main/path/shared-agents.yaml`.
GitLab `/-/blob/` and `/-/raw/` URLs use the authenticated Git transport;
URL-encode slashes in branch names. The dispatcher delivers this value from the
`fabric-access-rehor` tier-2 secret to the coordinator and review sandboxes.
If unset or empty, the bundled
`instance/rbac-project-coordinator/agent/shared-agents.yaml` is used; a configured
catalog that cannot be read stops the workflow.
The dispatcher's coordinator preflight still requires literal `project`,
`teamFieldId`, and `implementationLabel` parameters in
`instance/rbac-project-coordinator/agent/instance.yaml`; keep them aligned with
the catalog. The review and implementation preflights also retain their
literal trigger labels. With `use_repository_label: true`, implementation
requires both the agent's trigger label and a matching configured repository
label, such as `repo:insights-rbac`. A `needs-investigation` ticket can start
an investigation before the repository is known. The coordinator applies both
labels when it dispatches an approved implementation ticket.
The configured catalog is the source of truth; the copy under `instance/` is
bundled into the Fabric bot image. Repository scope is per bot,
and the current implementation bot uses one repository label for each of its
seven configured target repositories. Team values no longer come from
`BOT_TEAM_FIELD_ID`, `FABRIC_TEAM_FIELD_ID`, `BOT_TEAM_ID`, or the
`BOT_JIRA_TEAM_ID_*`, `FABRIC_JIRA_TEAM_ID_*`, `BOT_JIRA_TEAM_NAME_*`, and
`FABRIC_JIRA_TEAM_NAME_*` environment variables. Review-specific
`BOT_JIRA_PROJECT_*`, `FABRIC_JIRA_PROJECT_*`, `BOT_JIRA_LABELS_*`, and
`FABRIC_JIRA_LABELS_*` are replaced by team settings in the catalog. The Chrome
component ID remains deployment supplied. The separate PR-label workflow still
uses `BOT_JIRA_PROJECT` / `FABRIC_JIRA_PROJECT`.

### Prepare Jira and use the flow

1. Put the project goal and acceptance criteria on the parent Epic. Add
   repo:<name> labels for the repositories the planner may use, and declare
   project documentation on the Epic or control ticket when needed.
2. Keep one open direct-child control ticket for the Team, set its Jira
   Team field, and add dev-bot-coordinator. Keep repository, phase, and
   implementation labels off the control ticket. Previous control tickets can
   remain under the same parent after completion.
3. Make implementation tickets direct children of the same Epic with the same
   Team ID. The planner includes all such tickets in its coverage map.
4. Request a plan on the control ticket:

   ~~~text
   /coord plan
   ~~~

   The scheduled scan first maps the existing tickets to repositories using
   review-context.yaml and the available ticket evidence. It lists known
   mappings on the control ticket and asks for any missing ones. Add requested
   repository labels to the Epic and answer with a new `/coord plan`
   comment. Tickets needing clarification receive `dev-bot-needs-info`.
   After the mapping is resolved, the planner publishes Questions, a Coverage
   matrix, and an individually identified Diff, in that order.
5. Answer blocking questions and request a revised plan if needed. Approve the
   current diff with:

   ~~~text
   approve all
   ~~~

   or approve selected diff IDs:

   ~~~text
   approve D1,D2
   ~~~

   Selected approvals accumulate; the coordinator applies changes only after
   every line in the current diff is approved. A revised plan has a new
   version and requires approval for its changed diff.
6. The coordinator creates or refines Jira tickets, records Definition of Done
   and verification, adds dependency links, sets agent or human lane labels,
   and dispatches eligible unblocked agent tickets. It notifies existing human
   owners when their tickets unblock. Agent PRs go through dev-bot-review; a
   human reviews and merges.
7. After all tickets and Epic-level acceptance criteria are verified, request
   completion:

   ~~~text
   /coord complete
   ~~~

   The coordinator transitions the Epic and control ticket to Release Pending.
   It does not close either issue automatically.

Post these commands on the control ticket.

- `/coord status` requests a fresh project status.
- `/coord tickets` lists direct Epic work tickets with a short description and acceptance criteria. Large tables show how many rows were omitted.
- `/coord agents` shows the agent names and repository counts from the active shared catalog.
- `/coord ask <question>` asks a project question, for example `/coord ask What’s blocking phase 01?`. The Coordinator uses the current project context to answer. Plain-language questions also work.

Definition of Ready means the ticket has a clear goal and boundaries,
observable done criteria, about one PR of work, known touched modules, and
known dependencies. Definition of Done lists the conditions that must be true
to complete the ticket. Verification separately records how those conditions
are checked. Human and agent tickets share one dependency DAG.

The preflight is read-only. Scheduled scans process requests, so no manual bot
run is required. Jira actions re-read and verify state before mutation.

See the [end-to-end planner and coordinator flow](docs/coordinator-planner-flow.md),
the [planner setup guide](instance/rbac-project-coordinator/planner/README.md),
and the [coordinator workflow](instance/rbac-project-coordinator/agent/workflows/project-coordinator/AGENTS.md).

## Build

```bash
git submodule update --init --recursive
docker build -f dev-bot/Dockerfile.runner -t fabric-access-ai-dev:local .
```

Or use the helper script:

```bash
./build.sh
```

## Customization

- **setup.sh** — runs as root during build. Install packages, write config, etc.
- **instance/** — files COPYed to `/home/botuser/app/instance/` in the image.

## Updating dev-bot

```bash
cd dev-bot && git pull origin master && cd ..
git add dev-bot
git commit -m "chore: update dev-bot submodule"
```

Konflux also opens automated PRs when dev-bot merges new features.

## Konflux

```yaml
dockerfile: dev-bot/Dockerfile.runner
path-context: .
```

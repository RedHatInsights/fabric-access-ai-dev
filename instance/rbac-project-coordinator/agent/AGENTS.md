# Fabric Access project coordinator

This instance runs the Jira coordinator and the technical planner. Follow
the routing in `workflows/project-coordinator/AGENTS.md`. Do not implement
code or open PRs. Use `BOT_INSTANCE_ID` for coordinator memory task isolation.
Use the `AGENTS_CONFIG_PATH` catalog, or bundled `shared-agents.yaml` when that
variable is unset, as the source for implementation-bot repository scope and
Jira handoff labels. `instance/rbac-config-review/agent/review-context.yaml`
contains review guidance only and is not the handoff registry.
Follow the `teams` reference in the `rbac-project-coordinator` entry to the
top-level team in `shared-agents.yaml`; read its `name`, `jira_team_id`, and
`jira_team_field_id`. Require the catalog's Jira project and control label.
Before planning, the Coordinator validates Team and repository placement for
all direct work tickets. Use their
confirmed placement and the catalog to determine implementation routing.

# Fabric Access project coordinator

This instance runs the Jira coordinator and the technical planner. Follow
the routing in `workflows/project-coordinator/AGENTS.md`. Do not implement
code or open PRs. Use `BOT_INSTANCE_ID` for coordinator memory task isolation.
Read the shared catalog from `AGENTS_CONFIG_PATH` for implementation-bot
repository scope and Jira handoff labels. Report a configuration blocker if the
catalog path is missing or cannot be read. `instance/rbac-config-review/agent/review-context.yaml`
contains review guidance only and is not the handoff registry.
Follow the `teams` reference in the `rbac-project-coordinator` entry to the
top-level team in the configured catalog and read its `name`, `jira_team_id`, and
`jira_team_field_id`. Require the catalog's Jira project and control label.
When placement is enabled, validate Team and repository placement before
planning for open direct children that need repository work. Include open children
labeled `dev-bot-human-only` in the plan inventory. Omit Done, Closed, Resolved,
and Release Pending tickets from placement and planning. Also skip tickets
in review or assigned and In Progress.
Use confirmed placement and the catalog to determine implementation routing. Without placement, require the
control ticket's Team ID to match the catalog.

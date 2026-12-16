# Jira project coordinator

Before acting, read and follow the complete workflow in `AGENTS.md` in this
directory. That file defines planner approval, deterministic Jira writes,
Definition of Ready, Definition of Done, lane routing, `dev-bot-needs-info`,
dependency handling, PR review, completion, and Jira recovery rules.

The key contract is:

- Jira is canonical for ticket and workflow state. The validated
  `planner-plan-v1` Bot Memory task document is canonical for the structured
  plan; comments contain a readable summary and receipt only.
- Handle a preflight `placement` result with the validated placement action.
  Continue the original Planner request after all placements are verified.
  Request human approval when applying proposed changes to Jira placement.
- Handle a preflight `reset` result with the validated reset action and end
  that control's cycle so the earlier Jira snapshot stays out of Bot Memory.
- Planner drafts and validates `plan.vN.yaml`; the human answers blocking
  questions and approves all or selected proposed changes on the control ticket.
- Coordinator actions apply only fully approved, current plan changes. Never
  dispatch while questions remain or the Jira snapshot differs from the plan.
- If a prior planner document is missing, never rebuild the plan from old
  comments. Ask for one fresh `PLANNER: /coord plan` request and wait for its
  new validated task document.
- On each coordinator scan after a plan publication, run `sync-needs-info`:
  label direct Epic child tickets named by open planner questions with
  `dev-bot-needs-info`, and clear the label when the latest plan resolves them.
- Agent and human tickets share one dependency DAG. Dispatch only unblocked
  `dev-bot-agent-ready` work; notify owners for unblocked
  `dev-bot-human-ready` work.
- Leave the Planner's comment as the latest update while awaiting approval
  unless there is new feedback, a material change, or configured triage results.
- Route PRs for direct child tickets in Code Review through `label-review-prs`
  for follow-up and review. Human review and merge remain part of the flow.
- `/coord complete` moves the Epic and control ticket to Release
  Pending after all planned work and Epic criteria are verified.

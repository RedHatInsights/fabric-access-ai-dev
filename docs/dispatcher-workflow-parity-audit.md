# Fabric dispatcher workflow and parity audit

**Reviewed on 2026-11-30** · Fabric `main` at `9bc414c` · Rehor `master` at `9114963`

Fabric pins the reviewed Rehor commit. The audit covers dispatcher discovery, workflow behavior, and security boundaries. Discovery and registry tests used local copies with synthetic inputs. The deployed image, sandbox network access, and live Jira and GitHub writes still need verification. [Fabric revision](https://github.com/RedHatInsights/fabric-access-ai-dev/tree/9bc414c) · [Rehor revision](https://github.com/OpenShift-Fleet/rehor/tree/9114963)

## P0 — Dispatcher rejects the PR label profile

The dispatcher emitted this cycle record at `2026-11-30T19:21:04.786Z`.

```json
{"level":50,"time":"2026-11-30T19:21:04.786Z","event":"preflight.cycle","status":"failure","repository":"https://github.com/RedHatInsights/fabric-access-ai-dev.git","decision":"discovery-error"}
```

The PR label profile declares `preflights` twice, at lines 6 and 52. Rehor requires unique YAML keys. Profile discovery aborts for the whole repository when one profile fails, so none of the five profiles reaches preflight execution that cycle. Fabric #215 fixed the same problem in the Konflux profile. The current dispatcher log omits the file and reason for YAML parsing errors. [PR label profile](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-config-pr-label/agent/instance.yaml#L52) · [Fabric #215](https://github.com/RedHatInsights/fabric-access-ai-dev/pull/215) · [Discovery](https://github.com/OpenShift-Fleet/rehor/blob/9114963/packages/agent-dispatcher/src/agent-profiles.ts#L212) · [Logging](https://github.com/OpenShift-Fleet/rehor/blob/9114963/packages/agent-dispatcher/src/dispatcher-cycle.ts#L231)

I reproduced the cycle decision with the pinned Rehor build. In a scratch copy, I removed the duplicate declaration while keeping the `pr-label:` task scope, review bot markers, both CodeRabbit logins, and `fabric-pr-label`. All five profiles then passed discovery and registry validation.

Consolidate the PR label declaration and add a Fabric CI gate that loads all five profiles using the pinned dispatcher and registry. Log the config revision, profile, relative file and line, and a sanitized category such as `duplicate-yaml-key`. Keep raw YAML and secret values out of logs.

## Workflow parity after discovery

| Profile | Registered preflights | Behavior in the reviewed code |
| --- | --- | --- |
| Jira implementation | `gh-pr-status`, `gl-mr-status`, `jira-sprint` | Active sprint work gets priority and backlog intake is enabled. A coordinator handoff can wait for queue capacity. [Jira intake](https://github.com/OpenShift-Fleet/rehor/blob/9114963/packages/preflights/src/preflights/jira-sprint/index.ts#L204) |
| Konflux | `gh-pr-status`, `fabric-konflux-bot-prs` | The profile has one preflight declaration and validated against the registry. [Profile](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-config-konflux/agent/instance.yaml#L9) |
| PR label | `gh-pr-status`, `fabric-pr-label` | Rehor discovers labeled bot PRs. The consolidated profile keeps CodeRabbit feedback. Workflow instructions leave Jira unassigned and archive the task after merge reconciliation. [Discovery](https://github.com/OpenShift-Fleet/rehor/blob/9114963/packages/preflights/src/preflights/fabric-pr-label/index.ts#L114) · [Merge handling](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-config-pr-label/agent/workflows/pr-label/AGENTS.md#L138) |
| Review | `fabric-review-queue` | The queue uses `dev-bot-review`. Approval publication has a ledger mismatch described below. [Profile](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-config-review/agent/instance.yaml#L37) |
| Coordinator and planner | `fabric-project-state` | `PLANNER: /coord plan` routes to the Terra planner subagent within the coordinator profile. Coordinator handoff has no sprint gate. [Routing](https://github.com/OpenShift-Fleet/rehor/blob/9114963/packages/preflights/src/preflights/fabric-project-state/index.ts#L199) · [Planner persona](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-project-coordinator/agent/.opencode/agents/project-planner.md#L2) · [Handoff](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-project-coordinator/agent/workflows/project-coordinator/actions.py#L486) |

## P1 — Coordinator approval can reject a valid refinement

`approve_setup` checks whether the planner package is current before it applies Jira changes. For `refine` and `split`, both the Python and TypeScript validators compare the live summary and description with the proposed values at that point. A synthetic refinement reported `current = False` while the original issue was intact and `current = True` once the proposed values were already present. [Approval order](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-project-coordinator/agent/workflows/project-coordinator/actions.py#L794) · [Python comparison](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-project-coordinator/agent/workflows/project-coordinator/coordinator_helpers.py#L605) · [TypeScript comparison](https://github.com/OpenShift-Fleet/rehor/blob/9114963/packages/preflights/src/preflights/fabric-project-state/planner.ts#L140)

Validate the original snapshot before the first write, then record and verify which approved changes were applied. Make retries resume partial writes without accepting unrelated edits. Exercise approval through the Jira writes and handoff in the same regression test.

## P1 — Jira comment text is used as proof of authorship

Rehor reduces Jira comments to an ID, body, and creation time. Fabric recognizes coordinator and planner receipts from text markers, and the approval path checks wording without verifying the commenter's authority. A formatted comment can therefore be classified as a bot receipt or an authorized approval without a corresponding identity check. [Comment normalization](https://github.com/OpenShift-Fleet/rehor/blob/9114963/packages/preflights/src/preflights/fabric-project-state/snapshot.ts#L262) · [Receipt parsing](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-project-coordinator/agent/workflows/project-coordinator/coordinator_helpers.py#L263) · [Approval validation](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-project-coordinator/agent/workflows/project-coordinator/actions.py#L655)

Carry immutable Jira account IDs through discovery and recheck them in the Jira write path. Require the configured bot identity for plan receipts, verify the approver's authority, and bind approval to the plan version and diff being applied.

## P1 — Rejected findings can block review approval publication

The evidence pipeline writes verifier-rejected findings to the ledger as `rejected`. The approval helper only accepts `open` and `addressed`, so a ledger with a rejected candidate fails synchronization even when there are no open findings. I reproduced that validation error with a synthetic ledger. The approval label can also remain visible after the reviewed revision changes. [Ledger writer](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-config-review/agent/workflows/review-only/review_evidence.py#L911) · [Approval helper](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-config-review/agent/workflows/review-only/review_approval_label.py#L117)

Treat verifier-rejected entries as nonblocking while retaining them in the review history. Require a check tied to the reviewed revision before using the bot's result for automerge.

## P1 — PR label workflow needs a verified Jira link before transitions

The merge workflow can obtain a Jira issue key from the PR title and transition that issue to Release Pending. A title is editable and does not establish that a ticket belongs to the PR. [Merge workflow](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-config-pr-label/agent/workflows/pr-label/AGENTS.md#L138)

Verify the PR-to-ticket link and the allowed Jira project before changing issue status. Persist the verified association in task metadata and use it for subsequent reconciliation.

## P2 — Planner documents need dispatcher deployment wiring

Relative document declarations depend on `BOT_PLANNER_DOCS_BASE_URL`. The Fabric coordinator profile declares neither that setting nor GitLab egress. The planner runner fetches Git documents directly, so setting the URL alone does not establish that the sandbox can read it. [Planner settings](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-project-coordinator/agent/workflows/project-planner/planner.py#L199) · [Git document fetch](https://github.com/RedHatInsights/fabric-access-ai-dev/blob/9bc414c/instance/rbac-project-coordinator/agent/workflows/project-planner/build_planner_context.py#L193)

Verify the deployed coordinator receives the docs setting and can read `https://gitlab.cee.redhat.com/project-kessel/ddr-context/`. Restrict document fetches to approved hosts and repository paths. Validate one relative path, one explicit Git file or directory, and one Jira document reference through the deployed planner route.

## Verification results

- Rehor passed 207 focused preflight and discovery tests. Five additional dispatcher tests were blocked by local loopback socket permissions.
- The Fabric coordinator, planner, and review Python run had 149 passes, 22 failures, and 12 setup errors. Planner fixtures still import the removed `project_coordinator` module. The separate repository mapping suite passed all eight tests.
- Finish with a stage smoke test that runs discovery, routes a planner request through publication and approval, picks up a handoff without an active sprint, handles CodeRabbit feedback and archives a merged PR label task, and publishes a review with a rejected candidate. Verify that the sandbox image contains the same workflow revision as the dispatcher config.

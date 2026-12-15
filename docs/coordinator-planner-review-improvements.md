# Ten improvements for the coordinator, planner, and review bot

Start with **planner coverage after ticket removal** and **review findings that merge by mistake**. Both can give a human a plausible, successful result while hiding work. Each has a small offline fixture and can be fixed independently.

These proposals were compared with `bot-improvement-proposals.md` and `coordinator-planner-review.md` in `new_222/docs`. Those files are byte-identical. The observations below come from local workflow code and synthetic Jira, Git, and GitHub inputs. The acceptance checks describe what a change should pass.

## Planner

### 1. Show what the Epic will cover after the plan takes effect

In a one-ticket fixture, `DEMO-17` was the only ticket covering `AC-1`. The plan proposed removing it from the Epic. Validation returned zero errors and the approval table still showed `AC-1 | covered | DEMO-17`. The validator and renderer both count every ticket listed in the proposal. [Coverage validation](../instance/rbac-project-coordinator/agent/workflows/project-planner/plan_contract.py#L149) · [Approval table](../instance/rbac-project-coordinator/agent/workflows/project-planner/plan_contract.py#L336)

Build the set of tickets that will belong to the Epic after the proposed changes. Use it for coverage and for checking that each retained ticket still has its planned prerequisites. In the approval table, show which ticket takes over a criterion when its current owner leaves.

**Acceptance check.** Removing the sole owner of `AC-1` identifies the uncovered criterion. Transferring it to a second retained ticket validates and names that ticket in the table. An explicitly human-approved drop is shown as dropped. A retained ticket depending on the removed one identifies the unresolved dependency.

### 2. Carry a human’s answer into the next planning request

A control-ticket fixture contained a human reply of “90 days” and a later command, `PLANNER: /coord plan Incorporate my answer`. Changing the reply to “120 days” produced the same planner request and digest. The builder reads the comments but carries forward the command’s focus. The validator also requires a blocking question for every criterion whose origin is inferred, even after a human confirms it. [Request builder](../instance/rbac-project-coordinator/agent/workflows/project-planner/planner.py#L144) · [Inferred criteria](../instance/rbac-project-coordinator/agent/workflows/project-planner/plan_contract.py#L63) · [Approval gate](../instance/rbac-project-coordinator/agent/workflows/project-coordinator/actions.py#L766)

Give each open question a stable ID. Carry the question, criterion, and its explicitly linked Jira answer into the next manifest and request digest. Keep the criterion’s original provenance and record its decision separately. The approval package can then say “Retention confirmed at 90 days” and link back to the reply. Leave an ambiguous answer attached to an open question for clarification.

**Acceptance check.** A revision incorporates an answer posted separately or in the plan command. Editing the linked answer during drafting invalidates that draft. An unrelated comment has no effect. After local state is discarded, the same Jira comments reconstruct the same decision. Normal plan approval still follows.

### 3. Catch file conflicts without serializing unrelated repositories

The current plan format calls these values `touched_modules`, but does not say whether an entry names a file, directory, or symbolic module. In a fixture, two unordered tickets both declaring the exact module string `docs` failed validation even though they routed to different repositories. In the same repository, the distinct strings `docs` and `docs/usage.md` passed validation because the current check does not infer parent-directory overlap. [Repository routing](../instance/rbac-project-coordinator/agent/workflows/project-planner/plan_contract.py#L126) · [Module overlap check](../instance/rbac-project-coordinator/agent/workflows/project-planner/plan_contract.py#L196)

Let new plans distinguish a file edit, a directory-wide edit, and a named module. Compare normalized paths within the routed repository, using path components for directory boundaries. Older module names can still match by repository and name. Cross-repository API contracts can carry explicit dependencies.

**Acceptance check.** Two repositories can update their own `docs/` in parallel. In one repository, a declared directory-wide edit to `./docs/` overlaps `docs/usage.md` and asks the planner to narrow the scope or order the work. Sibling directories `api/` and `api-v2/` stay independent.

## Coordinator

### 4. Identify work affected when a completed prerequisite reopens

In a fixture where B depended on A and C depended on B, A reopened after B reached `Release Pending`. The coordinator still offered C for dispatch because its direct prerequisite B counted as complete. An unrelated ticket D was also ready. [Readiness evaluation](../instance/rbac-project-coordinator/agent/workflows/project-coordinator/coordinator_helpers.py#L718) · [Execution rules](../instance/rbac-project-coordinator/agent/workflows/project-coordinator/AGENTS.md#L101)

When Jira records a transition from complete to incomplete, follow the dependent tickets in the approved graph. Record the issue key and the Jira changelog entry ID with the notice so repeated scans can recognize that particular reopening. Show the owner which completed result may need rechecking, which PR is in flight, and which new handoff relies on that result. Hold those new handoffs until the prerequisite is restored or the owner records that the intermediate result is still valid. Recheck each ticket’s direct prerequisites before dispatch.

**Acceptance check.** With A reopened, show B to its owner, hold C, and dispatch D. Repeat the scan and restart the runner. Exactly one notice exists for that reopening. Restoring A releases C after a fresh readiness check. A second reopening creates a new notice. If B already has an open PR, link the owner to it for review.

### 5. Follow a handed-off PR through renames, CI failures, and closure

The coordinator looks for open PRs with a matching ticket key in the title. In a dispatcher fixture, renaming a PR to omit that key, merging it, and closing it unmerged each produced the same empty ticket-to-PR list. A new head with failing CI produced the same PR snapshot as the previous passing head. The implementation bot already reports verified PR URLs on the coordinator ticket. [Dispatcher PR reader](https://github.com/RedHatInsights/platform-frontend-ai-dev/blob/80c5f8e580b919e39b6a63c4ad8b5315a4d35210/packages/preflights/src/preflights/fabric-project-state/reads.ts#L127) · [Implementation handoff](../instance/rbac-config/agent/AGENTS.md#L93)

Record each verified repository and PR number with the Jira handoff. Read tracked PRs by number on later scans and recover those bindings from Jira after a restart. Include PR state, head SHA, and CI outcome in the coordinator’s progress comparison. Reuse the review workflow’s distinction between merged and closed without merge. A failed lookup should preserve the binding and report the unreadable state. [Coordinator progress comparison](https://github.com/RedHatInsights/platform-frontend-ai-dev/blob/80c5f8e580b919e39b6a63c4ad8b5315a4d35210/packages/preflights/src/preflights/fabric-project-state/index.ts#L309) · [Review lifecycle](../instance/rbac-config-review/agent/workflows/review-only/AGENTS.md#L139)

**Acceptance check.** Rename a tracked PR, push a failing revision, then close it unmerged. The coordinator follows the same PR and reports each actionable change once. In a separate merge case with Jira still open, it reports the outstanding Jira reconciliation. A ticket with two linked PRs retains both histories.

## Review

### 6. Preserve two nearby findings when they require different fixes

In a fixture, two reviewers reported independent defects in `importer.py`. One found a redundant lookup per row on line 42. The other found that the last record was skipped on line 45. The merger returned one finding, “One lookup per record,” promoted it from low to high severity, and credited both reviewers. It uses proximity as sufficient evidence of duplication, takes the longest evidence text for the surviving claim, and takes the highest severity in the group. [Merge rule](../instance/rbac-config-review/agent/workflows/review-only/merge_review_results.py#L28) · [Claim and severity selection](../instance/rbac-config-review/agent/workflows/review-only/merge_review_results.py#L89)

Use proximity and title similarity to find pairs worth comparing. Preserve each original claim and source until the comparison establishes that both describe the same failing operation, trigger, and outcome. If fixing one would leave the other reproducible, keep both for verification. Apply the publication limit after making that distinction. [Finding and evidence format](../instance/rbac-config-review/agent/workflows/review-only/AGENTS.md#L557)

**Acceptance check.** The import fixture yields two candidates with their original severities. Two paraphrases of the skipped-record defect yield one verified finding with both sources. Varying the planned pass order and worker return order produces the same claims, severities, and set of supporting reviewers.

### 7. Review changes that have no changed line to comment on

A local Git diff contained a 100% rename from `old.md` to `new.md` and a change to the executable bit on `run.sh`. The impact report returned `changed_files=[]`. Risk validation rejected both changed paths. The impact report and the risk validator derive file membership from added and removed text lines, and the review selector consumes that inventory. [Impact report](../instance/rbac-config-review/agent/workflows/review-only/impact_analysis.py#L99) · [Risk validation](../instance/rbac-config-review/agent/workflows/review-only/review_evidence.py#L655) · [Review selection](../instance/rbac-config-review/agent/workflows/review-only/review_skills.py#L271)

Build a file inventory for the pinned PR comparison, including old and new paths, change type, file modes, and binary changes. Use it for review selection and file-level risk evidence. Keep the line diff for inline findings. A mode-only change can then be explained in the summary using the path and mode transition.

**Acceptance check.** A rename, executable-bit change, and binary replacement each appear in the inventory. A Markdown edit bundled with a script mode change receives the applicable code review passes. Risk evidence can cite `run.sh`, and inline comments still require a real changed line.

### 8. Accept exact citations to configured project documents

The review context includes commit-pinned documents from `frontend-experience-docs` for `insights-chrome`. A citation to a line in one of those loaded documents failed evidence validation with “Source is not pinned in this snapshot.” The validator resolves evidence through the target and related code checkouts, while document entries record a local file and pinned URL separately. [Configured documents](../instance/rbac-config-review/agent/review-context.yaml#L104) · [Document loading](../instance/rbac-config-review/agent/workflows/review-only/build_context.py#L242) · [Evidence resolver](../instance/rbac-config-review/agent/workflows/review-only/review_evidence.py#L82)

Record each loaded document’s repository, commit, original path, local snapshot, and permalink in the review manifest. Allow evidence to cite only that exact file and an in-range line. Keep document references distinct from code references, so a documentation citation alone cannot satisfy the existing code-evidence requirement for a cross-repository defect. [Cross-repository evidence rule](../instance/rbac-config-review/agent/workflows/review-only/AGENTS.md#L599)

**Acceptance check.** A line in a configured pinned document renders its immutable permalink. A neighboring undeclared document, wrong commit, and out-of-range line fail validation. A document citation alone cannot validate a cross-repository code defect.

### 9. Notify a human owner once when their ticket becomes ready

The coordinator’s readiness assessment returns a human-ready ticket with its owner and dependencies. It does not retain whether that owner has already been notified. An offline fixture returned the same ready item when the ticket was newly unblocked, already In Progress, and reassigned to another person. An unassigned human-ready ticket also appears in this list. The workflow calls for notifying owners of newly unblocked work, and the existing Jira comment action supports stable action IDs. [Human readiness](../instance/rbac-project-coordinator/agent/workflows/project-coordinator/coordinator_helpers.py#L728) · [Notification rule](../instance/rbac-project-coordinator/agent/workflows/project-coordinator/AGENTS.md#L113) · [Idempotent comment action](../instance/rbac-project-coordinator/agent/workflows/project-coordinator/actions.py#L1378)

Key the notice to the ticket, readiness transition, and current owner. If there is no owner, surface “needs an owner” once without assigning anyone. Do not send a new-start notice after work has begun. If an authorized owner change occurs while the ticket remains ready, notify the new owner with the existing context. Recover the notification key from Jira comments after restart.

**Acceptance check.** Repeated scans and a coordinator restart produce one notice for a newly ready ticket. An unassigned ticket gets one owner-needed notice. A valid reassignment notifies the new owner once. An In Progress ticket does not receive another start notice after an unrelated Jira edit.

### 10. Resume a pending publication after a fresh review runner starts

The review workflow persists a validated summary and publication body for retry. The runner-restoration instructions note that fresh sandboxes do not restore all auxiliary publication inputs, then stop the retry. A publication interrupted after one inline comment can therefore lack the data needed to finish after the runner is replaced. This closes the gap between the existing retry path and artifact recovery across fresh runners. [Fresh-run restoration](../instance/rbac-config-review/agent/workflows/review-only/AGENTS.md#L124) · [Persisted publication](../instance/rbac-config-review/agent/workflows/review-only/persist_pending_publication.py#L70)

Persist the minimum sanitized inputs needed to publish remaining inline comments, the summary, and label updates, or store them through a durable content-addressed reference. Bind the retry to task, repository, PR, base and head SHAs, operation, and ledger update count. On recovery, inspect GitHub markers and the existing summary ID before continuing. Recheck the task’s paused state and current PR revision at every write.

**Acceptance check.** Publish the first of two inline comments, discard the runner directory, then resume in a fresh runner. Complete the remaining comment and one summary without duplicates or reviewer calls. A changed PR revision, missing artifact, or mismatched digest stops publication and identifies the mismatch.

## Implementation plan and Rehor ownership

“Core Rehor” below means the shared dispatcher/preflight code checked out under the `dev-bot` submodule. Its current checkout is `88bae6c`, from `RedHatInsights/platform-frontend-ai-dev`. The review and Jira workflow instructions, validators, and actions are owned by this repository.

| # | Work area | This repository | Core Rehor change |
|---|---|---|---|
| 1 | Validate coverage after ticket removals | `project-planner/plan_contract.py`, approval renderer, planner tests | No |
| 2 | Preserve human answers when replanning | `project-planner/planner.py`, `build_planner_context.py`, `plan_contract.py`, coordinator approval checks and tests | No |
| 3 | Scope conflict checks by repository and typed path | `project-planner/plan_contract.py`, planner instructions and tests | No |
| 4 | Reconcile downstream work when a blocker reopens | `project-coordinator/coordinator_helpers.py`, `actions.py`, workflow instructions and tests | No planned change. The current preflight fingerprints child status, which should wake the workflow for a Jira status change. Verify this in integration. |
| 5 | Track handed-off PRs by stable identity and revision | Coordinator receipt format and progress handling | **Yes.** Extend `fabric-project-state` PR reads and snapshot triggering in `reads.ts` and `index.ts`, with preflight tests. |
| 6 | Keep distinct nearby review findings separate | `review-only/merge_review_results.py` and tests | No |
| 7 | Include renames, binaries, and mode-only changes | `review-only/impact_analysis.py`, `review_skills.py`, `review_evidence.py` and tests | No |
| 8 | Cite configured documents by pinned revision | `review-only/build_context.py`, `review_evidence.py`, review instructions and tests | No |
| 9 | Notify human owners idempotently | `project-coordinator/coordinator_helpers.py`, `actions.py`, workflow instructions and tests | No |
| 10 | Resume publication in a fresh runner | Review restoration and publication helpers, workflow instructions and tests | No |

### Sequence

1. **Set plan contracts first.** Define typed `touched_paths` while keeping existing `touched_modules` plans readable. Define how question IDs, answer comment IDs, and confirmed criteria are represented. Then implement post-change coverage and repository-scoped conflict detection in the planner validator. Update the planner instructions and approval rendering to expose those decisions.
2. **Close the coordinator lifecycle gaps.** Add reopened-blocker propagation from the latest approved DAG, keyed to the observed Jira status transition. Add durable, idempotent readiness notices for human owners, including the unassigned case. Keep actions scoped to affected descendants and re-read Jira before a new handoff.
3. **Extend core Rehor PR tracking.** Agree on a durable PR binding written by the coordinator, such as a Jira receipt containing ticket, repository, and PR number. Have the preflight load that binding and query the PR by number, including lifecycle, head SHA, and check results. Include those fields in the change fingerprint so renames, new commits, failed checks, merges, and unmerged closures wake the coordinator. Land the core reader and trigger tests alongside the coordinator receipt handling.
4. **Fix review accuracy before retry behavior.** Correct finding consolidation, add a pinned file-change inventory, and enable exact pinned-document references. Keep inline comments anchored to actual changed lines. Then make pending publication artifacts recoverable across runner replacement and test interrupted publication from a clean temporary directory.
5. **Run an end-to-end staging pass.** Publish a plan with an inferred question and a separate answer, approve a change that removes a covered ticket, and exercise a same-repository path overlap. Reopen a completed blocker and confirm affected branches pause while unrelated work proceeds. Track a PR through a title change, failing head, merge, and unmerged close. Publish a review with nearby independent findings, a binary or mode-only change, and a configured-document citation. Interrupt review publication and resume it on a fresh runner.

### Core Rehor delivery boundary

Only recommendation **5** requires core Rehor changes based on the current code paths. Its PR reader currently selects open PRs by ticket key in the title and fingerprints the resulting PR list. The affected core files are [reads.ts](https://github.com/RedHatInsights/platform-frontend-ai-dev/blob/88bae6c8008beab3791c649aeafb6adf06d0417f/packages/preflights/src/preflights/fabric-project-state/reads.ts#L127) and [index.ts](https://github.com/RedHatInsights/platform-frontend-ai-dev/blob/88bae6c8008beab3791c649aeafb6adf06d0417f/packages/preflights/src/preflights/fabric-project-state/index.ts#L306). Recommendations **4** and **9** can use the current child status and update fields already included in the fingerprint, so the coordinator behavior can stay in this repository. [Current fingerprint fields](https://github.com/RedHatInsights/platform-frontend-ai-dev/blob/88bae6c8008beab3791c649aeafb6adf06d0417f/packages/preflights/src/preflights/fabric-project-state/snapshot.ts#L389) The remaining recommendations are handled by this repository’s planner and review workflow.

## Verification scope

The Fabric workspace was at `1c46494` and the comparison checkout at `45339f8`. The planner request check used stubbed Jira reads and isolated an unrelated import in the workspace. The coverage, overlap, finding-merge, and file-inventory checks exercised the local helpers directly. Coordinator checks used synthetic issue graphs and an in-memory GitHub response. The cited dispatcher PR reader and scheduling files matched both repositories’ pinned revisions and the working submodule. Production frequency and deployment behavior remain unmeasured.

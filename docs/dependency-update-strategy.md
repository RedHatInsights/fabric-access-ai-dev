# Dependency & CVE Lifecycle Strategies

## Overview

This document summarizes the team's agreed approach to automating and managing dependency updates across repositories, reducing manual review burden while maintaining security and stability.

---

## Why

Modern repositories accumulate dozens of dependency PRs per week. Each one needs to be noticed, assessed, and either merged or dismissed — and at scale this becomes a serious drain on team capacity.

Key reasons this is a problem:

- **Volume is unsustainable:** A typical repository with Renovate/Mintmaker enabled can generate 20–50+ dependency PRs per week across patch, minor, and major updates. Multiply that across many repositories and the review burden is constant.
- **Most updates are low-risk but still require a human decision:** Patch and minor updates are usually safe to merge, yet without automation they still land in someone's review queue and compete with feature work.
- **PRs get ignored or delayed:** When the volume is too high, engineers learn to ignore dependency PRs. This leads to updates piling up, increasing the gap between current and latest versions, and raising the cost of eventually catching up.
- **Delayed updates increase security exposure:** Unmerged dependency PRs mean known vulnerabilities stay in the codebase longer than necessary.
- **Manual review is inconsistent:** Different engineers apply different thresholds — some merge quickly, others hold for deeper review. There is no shared standard for what requires human attention.
- **Complex updates have no clear owner:** Updates requiring extra steps (regenerating lock files, tracking LTS versions, reading migration guides) often stall because standard automation cannot handle them and no one picks them up manually.

---

## Goals

- Reduce notification spam from dependency PRs
- Minimize manual review overhead for routine updates
- Handle complex updates reliably (go.sum, LTS tracking, migration guides)
- Standardize repository onboarding to Renovate/Mintmaker
- Maintain security and stability for high-risk changes
- Validate the listed approaches on the Current Scope before broader rollout

## Five-Team CVE Impact Strategy

The CVE effort should be run as a shared risk-reduction program, not as a security-only queue. Each team owns a distinct part of the path from vulnerability discovery to verified remediation.

### Team impact and responsibilities

| Team | Primary impact | Responsibilities | Expected outcome |
|---|---|---|---|
| Security / AppSec | Moves from chasing status to setting risk policy | Monitor advisories, validate severity and exploitability, define remediation SLAs, approve exceptions, and publish a weekly risk view | Consistent prioritization and fewer ambiguous escalations |
| Platform / DevEx | Builds the paved road for detection and safe updates | Maintain dependency scanning, Renovate/Mintmaker rules, SBOM generation, reusable update workflows, and CI guardrails | Faster identification and lower manual effort for routine fixes |
| Product Engineering teams | Own the code and services affected by a CVE | Triage impact, update dependencies or apply mitigations, add regression coverage, and provide service-level evidence | Fixes are delivered by the team closest to the affected system |
| QA / Release Engineering | Protects release quality while shortening the path to production | Define focused validation suites, verify upgrade compatibility, coordinate emergency releases, and record test evidence | Security fixes ship quickly without bypassing quality controls |
| SRE / Operations | Verifies exposure and production closure | Identify deployed versions, confirm runtime exposure, apply configuration or compensating controls, monitor rollout, and verify the fix in production | No “fixed in source but still exposed” gaps |

### Operating model

1. **Detect and classify:** Security or automated tooling creates one tracked CVE record with affected components, reachable services, severity, exploitability, and an accountable engineering team.
2. **Assign and time-box:** The owning engineering team accepts the record within one business day. Security sets the target based on risk: critical actively exploited issues require immediate action; high-risk issues receive a short remediation window; medium and low issues are planned into normal maintenance.
3. **Remediate in the smallest safe change:** Platform provides an automated update path where possible. Engineering chooses the upgrade or mitigation, while QA defines only the validation needed for the affected behavior.
4. **Release and verify:** Release Engineering coordinates the deployment. SRE confirms the vulnerable version is no longer deployed, checks telemetry, and closes the record only after production evidence is attached.
5. **Learn and reduce recurrence:** The five teams review overdue items, exceptions, repeat vulnerabilities, and automation gaps monthly. Improvements are prioritized by risk reduction and engineer hours saved.

### Phased rollout

| Phase | Timing | Focus | Exit criteria |
|---|---|---|---|
| Baseline | Weeks 1–2 | Inventory repositories, dependencies, deployed versions, owners, and current CVE backlog | Every in-scope repository has an owner and scan result |
| Pilot | Weeks 3–6 | Apply the workflow to RBAC and one representative service from each participating team | At least one critical/high CVE completes detection-to-production with evidence |
| Scale | Weeks 7–12 | Standardize workflows, dashboards, SLA reporting, and exception handling across all five teams | 90%+ of repositories use the standard path and no unowned critical/high findings remain |
| Optimize | Ongoing | Tune grouping, auto-merge rules, test coverage, and runtime verification | Lower mean time to remediate without increased rollback or incident rates |

### Measures of impact

Track both security outcomes and team cost:

- Mean time from CVE publication to triage, fix merged, and production verification
- Percentage of critical/high CVEs remediated within SLA
- Number and age of unowned or overdue findings
- Percentage of routine patch updates merged automatically
- Engineer hours spent per CVE and number of manual dependency PRs reviewed
- Production exposure after a fix is merged
- Rollback rate, regression rate, and incidents caused by security upgrades

The program is successful when risk decreases for all five teams without creating a permanent security-response tax for any one team. Security owns the policy, Platform owns the automation, Engineering owns the fix, QA/Release owns safe delivery, and SRE owns production confirmation.

---

## Approaches

### Approach 1 — PR Consolidation Workflow
Group dependency PRs by environment and dependency level before merging, rather than processing them one by one.

- **How it works:** A workflow collects open dependency PRs, buckets them (e.g. all minor frontend deps for staging), and opens a single consolidated PR per bucket
- **Solves:** Notification overload and repeated review of low-risk updates
- **Trade-off:** Slightly delayed merges; individual PR traceability is reduced

### Approach 2

### Approach 3

### Approach …

---

## Current Scope

- **Teams:** Access & Management, Security/AppSec, Platform/DevEx, QA/Release Engineering, SRE/Operations
- **Repositories:**
  - RBAC

---

## Next Steps

Project Kessel was selected as the first pilot for the CVE automation rollout.

Execute the rollout through targeted repository audits, administrator enablement, and direct maintainer support.

### 1. Audit repositories and gather data

- Start with Project Kessel and inspect each target repository for an existing `renovate.json` configuration.
- Record whether Renovate/MintMaker is enabled, whether PRs are currently auto-merging, and which dependency classes are covered.
- Create a gap list covering repositories without automation, incomplete rules, failed pipelines, and repositories with no accountable maintainer.

### 2. Coordinate with a Project Kessel organization administrator

- Meet with a Project Kessel organization administrator to establish the organization-wide custom properties and the security-policy bypass rule for the **Conflux bot**.
- The implementation lead can guide the administrator through the setup or, if approved, accept temporary organization-admin access to configure the policy and properties directly.
- Document the final settings, approver, expiry/review date, and rollback procedure.

### 3. Distribute boilerplate configurations and enable auto-merge

- Provide maintainers with tested boilerplate `renovate.json` files, including rules for automatically updating base images such as UBI Minimal in Dockerfiles.
- Have repository maintainers set the `MintMaker Automerge: true` custom property after the bot bypass is available.
- Start with patch and security updates, then expand to minor updates only after CI and rollback behavior are validated.

### 4. Run MintMaker Automerge

- Run [`mintmaker-automerge`](https://github.com/gwenneg/mintmaker-automerge) for the Project Kessel pilot.
- Validate that the Conflux bot bypass, `MintMaker Automerge: true` property, CI checks, and merge rules work as intended.
- Capture successful merges, skipped updates, failures, and manual interventions for the pilot evaluation.

### 5. Apply the consolidation workflow

- Apply the consolidation workflow to group related dependency PRs and reduce backlog noise.
- Use consolidation tooling to squash related PRs and resolve merge conflicts created by existing dependency backlogs.
- Verify that consolidated PRs retain traceability, pass the required checks, and do not combine incompatible or high-risk updates.

### 6. Evaluate results and continue engaging teams directly

- Evaluate the Project Kessel pilot using automation coverage, auto-merge success rate, CVE remediation time, backlog reduction, merge conflicts, and regressions.
- Before engaging additional teams, create a shared checklist showing what is enabled, pending, or blocked for each repository.
- Continue working directly with maintainer teams one at a time to address the remaining gaps; this engagement can proceed in parallel with pilot evaluation.
- Use the evaluation results to refine the boilerplate, merge rules, consolidation workflow, and rollout criteria before broader adoption.

### Immediate delivery sequence

| Window | Deliverable |
|---|---|
| Week 1 | Project Kessel repository inventory, current auto-merge status, and prioritized gap list |
| Week 2 | Organization-admin session and documented Conflux bot policy/custom-property setup |
| Weeks 3–4 | Boilerplate `renovate.json` distributed; first maintainers enable `MintMaker Automerge: true` |
| Weeks 5–6 | MintMaker Automerge and the consolidation workflow piloted on Project Kessel |
| Weeks 6–8 | Pilot results evaluated while direct maintainer-team engagement proceeds in parallel |

---

## Success Metrics

| Metric | Current Value |
|---|---|
| Time-to-merge for routine dependency PRs | |
| Time between CVE disclosure and fix merged | |
| Time between fix merged and production verification | |
| Critical/high CVEs remediated within SLA | |
| Unowned critical/high findings | |
| Manual dependency PRs reviewed per team | |

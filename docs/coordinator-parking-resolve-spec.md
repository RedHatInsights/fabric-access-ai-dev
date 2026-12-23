# Coordinator: parking and `/coord resolve` — specification

Status: source of truth for fabric-access-ai-dev PR #308 and Rehor PR #803
(which replaces #801/#802). Every change in this area is checked
against the numbered requirements below, not against chat history or earlier
PRs. Fabric PR #302 is superseded and closed.

## Decisions

- **D1 — Factual answers.** A factual answer is recorded automatically
  (`auto-factual`) only when at least one of its verified citations is a comment
  written by a human (`author_class: human`). Answers backed only by code, PRs, docs, or
  bot/triage comments are published as `R-N` recommendations and need
  `/coord accept`.
- **D2 — Lane after unpark.** A parked ticket's plan routing states the lane it
  will have after unparking; "unclear" is never a reason for the human lane.
  Unparking for `question` reasons goes through the incremental planner track.
  Unparking for `external_dependency`, `no_implementation_agent`,
  `dependent_of` and `manual` reasons goes through the direct track and
  restores the planned lane.
- **D3 — Module structure before merge.** `actions.py` is split into focused
  modules before PR #308 merges, as a behavior-preserving move in its own
  commits, separate from behavior fixes.

## A. Question scope

- **R-A1** Every planner question has `scope: tickets | epic` (schema + contract).
- **R-A2** `scope: tickets` requires non-empty `ticket_ids`; the validator rejects otherwise.
- **R-A3** The planner uses `epic` when an answer could change scope, criteria
  or tickets beyond `ticket_ids`, and when unsure.
- **R-A4** A question without `scope` (older plans) is treated as `epic`.
- **R-A5** Any open `epic` question blocks `approve`, `/coord create` and every handoff.

## B. Park reasons

- **R-B1** Reasons are structured: `question` (question IDs),
  `no_implementation_agent` (repository, Team), `external_dependency` (blocker
  key, status at parking, in_epic), `dependent_of` (parked ancestors),
  `manual` (text, author, source comment).
- **R-B2** `no_implementation_agent` applies only to unassigned tickets whose
  planned lane is agent and whose repository/Team has no catalog route.
- **R-B3** External blockers include `Blocks` links to tickets outside the
  Epic; complete means a status in COMPLETE_STATUSES; external tickets are
  never planned or modified.
- **R-B4** The planner emits a `parking` list; the validator recomputes
  `dependent_of`, `no_implementation_agent` and `external_dependency` and
  rejects a disagreeing list.
- **R-B5** A parked ticket's routing lane is the lane after unparking (D2).
  The validator rejects a human lane whose only reason is an open question or
  missing clarity.
- **R-B6** The planner comment shows "Parked on approval" with each ticket,
  its reasons, question IDs and blocker keys.

## C. Approve

- **R-C1** Approve is allowed when no open `epic` question exists.
- **R-C2** For each parked existing ticket the writer adds `dev-bot-unclarified`,
  stores reasons in a Bot Memory parking record (plan version, timestamp) and
  writes a `parked` footer entry with a `[park-reasons] …` line; labels are
  verified; re-runs are idempotent.
- **R-C3** Parked `P-N` proposals are not created; diff items touching only
  parked tickets are skipped.
- **R-C4** The footer line is the fallback for reasons when the Bot Memory
  record is missing; the record wins when both exist.

## D. Planning, handoff, status, preflight

- **R-D1** Planner context marks parked tickets with reasons, open questions and new answers.
- **R-D2** Parked tickets leave the executable DAG but stay in inventory and coverage.
- **R-D3** Criteria covered only by parked tickets are `deferred`; validation accepts it.
- **R-D4** No active ticket depends on a parked ticket.
- **R-D5** `/coord park KEY [text]` and `/coord unpark KEY` are recorded in the
  footer and the parking record; `/coord unpark` of a `question`-parked ticket
  starts the planner track (D2).
- **R-D6** Handoff skips parked tickets; ticket-scoped questions do not block handoff.
- **R-D7** `/coord complete` is refused while parked tickets exist.
- **R-D8** `/coord status` lists parked tickets with reasons and blocker statuses.
- **R-D9** `/coord create` refuses while an `epic` question is open and never
  creates parked proposals.
- **R-D10** Preflight: `dev-bot-unclarified` is a planning label (changes
  re-plan); readiness excludes parked tickets; the fingerprint includes
  statuses of parked tickets' external blockers; Python/TS parity fixtures are
  byte-identical in both repositories.
- **R-D11** `dev-bot-needs-info` mirroring is unchanged.
- **R-D12** The preflight and Python scope Epic children to the control
  ticket's Team when it has one; a control ticket without a Team scopes the
  whole Epic across Teams (no filter). This is the intended way to coordinate
  across Teams and is allowed only with placement enabled. Agent handoff is
  still limited to the bot's catalog Team or an approved catalog delegation;
  other-Team tickets without a delegation stay in the human lane. Every child
  must include the Team field in the Jira response (missing field = error,
  empty value = no Team). Python and TS share a parity fixture covering a
  control with Team, a control without Team, and children with other or no Team.

## E. `/coord resolve` command and settings

- **R-E1** `/coord resolve` can run at any time; it is plan feedback.
- **R-E2** `/coord resolve KEY all` lifts the per-ticket limit for one ticket.
- **R-E3** Settings via `/coord steps`: `resolve answers auto-factual|confirm-all`
  (default `auto-factual`, limited by D1), `resolve after-triage` (false),
  `resolve on-unblock` (true), `resolve on-comments` (false),
  `resolve comment-limit <control> <epic> <child> <external> <total>`
  (default `30 20 10 5 100`). Shown in `/coord steps` and `/coord status`.

## F. Comment intake

- **R-F1** Watermark is a marker in the Coordinator's own `RESOLVER:` comment:
  `[resolve-watermark: <ISO> · last-ids: <IDs>]`; first run starts at the
  current plan's publication; never stored in Bot Memory.
- **R-F2** After a verified publish the watermark becomes the run's start time
  (or the last processed comment time when the total cap was hit); boundary
  IDs are skipped next time.
- **R-F3** Tickets read: control ticket, Epic, all direct children (active,
  parked, recently completed), external blockers, tickets linked from open questions.
- **R-F4** All authors except the Coordinator; author classes `human`,
  `triage`, `review`, `other_bot`; `/coord` commands and own markers excluded
  from input and limits.
- **R-F5** Newest comments per ticket up to its limit; skipped counts reported
  per ticket; total-cap priority: control, Epic, questioned, parked, external,
  rest by newest activity; the watermark advances past skipped comments.
- **R-F6** The preflight passes at most the 50 newest comments per ticket in
  `resolver_context`; Python applies the watermark and the R-F5 limits to that
  set. When all 50 comments of a ticket are newer than the watermark, the
  report says "more than 50 new" for that ticket instead of an exact skipped count.

## G. Triage

- **R-G1** Built-in triage emits `[triage-verdict] <KEY>: <ready|clarify|split|close> · <reason> · <evidence>`.
- **R-G2** Fullsend output is ordinary `triage` input; verdicts are extracted
  with a verbatim quote.
- **R-G3** Fullsend completion = completion label (default `triaged`) AND a
  Fullsend comment after the queue time; `timed_out` after 24h; `after-triage`
  waits for the whole batch.
- **R-G4** Fullsend-added labels are excluded from planning labels in Python and TS.

## H. Resolver and validation

- **R-H1** The resolver classifies every new comment exactly once
  (`actionable | informational | noise`); one retry, then "needs human review".
- **R-H2** Action types: `answer, unpark, park, close, create, refine,
  add_dependency, remove_dependency, reroute, escalate`.
- **R-H3** Comment citations are verified (ticket, author, verbatim quote);
  paths, Jira keys and PRs are verified; an action without verified citations is dropped and reported.
- **R-H4** Factual answers follow D1; everything else is `decision`.
- **R-H5** Comments on the Epic always yield `decision` kind — enforced
  deterministically by source role, not only by the subagent prompt.
- **R-H6** Review and other bots never count as a human decision.
- **R-H7** `unpark` requires every stored reason resolved, checked from Jira
  (blockers), the catalog (routes) and accepted answers (questions).
- **R-H8** Each action carries its track (K).

## I. Publish and accept

- **R-I1** One `RESOLVER:` comment: intake summary, recorded answers, direct
  changes, planner changes, new questions, parked status, triage progress, watermark.
- **R-I2** `/coord accept R-…|all`, `/coord reject R-N <reason>`; the accepting
  human is the author of record; the source comment stays cited.
- **R-I3** The watermark advances only after the comment is posted and verified.

## K. Hybrid application

- **R-K1** Direct track: accepted answers that only resolve ticket-scoped
  questions, `park`, `unpark` for non-question reasons (D2),
  `add/remove_dependency`, `close` with `already_done`/`duplicate`.
- **R-K2** Direct validation: DAG acyclic, automatic `dependent_of` parking,
  consistent reasons, coverage changes only `covered`/`deferred`, close rules (J).
- **R-K3** Direct writes reuse the approve writer actions, verify, are
  idempotent and produce a minor plan revision `vN.M` with an action log.
- **R-K4** Planner track: `create`, `refine`, `reroute`, obsolete `close`, Epic
  scope changes, escalations, and `question`-reason unparks (D2).
- **R-K5** Incremental runs may change only affected tickets and their direct
  DAG neighbours (except phase recomputation and coverage flips).
- **R-K6** Direct track first, then planner track; full re-plan when an `epic`
  question exists, the plan is stale, the affected set covers more than half
  of active work, or a human runs `/coord plan`.

## J. Closure

- **R-J1** `already_done` needs a merged PR referencing the ticket; `duplicate`
  needs `duplicate_of` in the Epic (without a Jira duplicates link it goes to
  the planner track); `obsolete` always goes to the planner track.
- **R-J2** `close-ticket`: allowed transition to a configured closed status,
  resolution, citation comment, `closed` footer entry, verification,
  idempotency, snapshot guard.
- **R-J3** `/coord reopen KEY`; Done closures complete in the DAG; Duplicate
  closures move dependencies to `duplicate_of`.

## Audit

- **R-X1** Every park, unpark, classification, answer, acceptance, rejection,
  direct write, minor revision and closure records author, source comment and
  quote, citations, plan version, timestamp and watermark range.
- **R-X2** Decisions and scope changes are never accepted automatically.

## Module layout (D3)

`project-coordinator/` after the split (names may be adjusted, responsibilities not):

| Module | Responsibility |
|---|---|
| `actions.py` | CLI entry, command dispatch, shared Jira write helpers |
| `parking.py` | park reasons, parking records, labels |
| `resolver_intake.py` | watermark, comment collection, limits, author classes |
| `resolver_validation.py` | resolution schema, citation checks, D1/R-H5 rules, track tagging |
| `resolver_report.py` | `RESOLVER:` comment rendering and parsing |
| `resolver_records.py` | Bot Memory resolver run state, accept/reject |
| `resolver_direct.py` | direct track writes and minor revisions |
| `resolver_incremental.py` | planner-track inputs and affected-set validation |
| `closure.py` | close-ticket, reopen, duplicate dependency transfer |
| `triage.py` | triage verdicts and Fullsend completion |

`actions.py` keeps thin wrappers so CLI action names and arguments stay unchanged.

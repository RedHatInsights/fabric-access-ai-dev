# review-only workflow

`rbac-config-review` is a separate, review-only Rehor bot instance (not yet
deployed). Each cycle it reviews at most one GitHub PR labeled in
`review-context.yaml`, across the repositories in `project-repos.json`. It
never edits, commits, pushes, submits a GitHub approval or change request, or
merges — it keeps one GitHub review summary per PR and edits it in place each
cycle. It can add `dev-bot-review-approved` as a workflow label after the
verified ledger has no open findings; it does not submit an `APPROVE` review.
It also posts one idempotent inline thread per actionable finding, using the
same finding ID in the status summary and inline comment. The status comment
contains the PR purpose and expandable review-comment cards only. Each card
shows its stable ID, colored status badge, source avatar and name, short claim,
and source link. Expansion explains what the comment says, when it applies,
why it matters, the suggested fix, any human decision or verified fix evidence,
and what closes it. Sources include this Rehor reviewer, CodeRabbit, Fullsend,
other GitHub bot accounts, and human commenters. The only visible statuses are
`Pending`, `Accepted`, `Addressed`, and `Rejected`: human decisions alone can
set `Accepted` or `Rejected`; `Addressed` requires verifier-confirmed code
evidence; all other actionable comments remain `Pending`. Informational and
superseded entries are retained in the ledger for ID stability but are not
shown as actionable comments. `Accepted` remains open. Publish the updated
status before resolving inline threads marked `Addressed` or human-`Rejected`.
Verifier-refuted code candidates are retained internally but do not appear as
review comments. The `review-ledger-v1` Bot Memory task document stores the
validated ledger and risk assessment. GitHub comments carry readable status
summaries and revision markers only; the bot never restores structured state
from historical comments. If an existing task has review history but its task
document is missing, preflight asks for an explicit fresh `/review-bot
re-review` request and does not import the old history.

Adding the configured review label is the only event that automatically
authorizes a full review. A changed head/base SHA or a `/review-bot re-review`
comment requires an organization member to approve a marked PR comment before
the bot starts a full review. A verified organization member can use
`/review-bot verify` to check prior findings and accepted participant comments.
Waiting for approval on one
PR does not block other queued PRs.

## Stages

```mermaid
flowchart LR
    Config[("review-context.yaml<br/>project-repos.json")] --> A
    GH1["GitHub PR"] --> A
    Memory[("bot-memory")] <--> A
    subgraph Cycle["one cycle, at most one PR"]
        A["Rehor preflight<br/>(fabric-review-queue)"] -->|authorized full review| X["Clear prior approval label<br/>(review_approval_label.py)"]
        A -->|other review work| B["Context<br/>(build_context.py)"]
        X --> B
        B --> P["Select review profile<br/>(review_skills.py)"]
        P --> R["Classify risk first<br/>(review-risk-assessor)"]
        R --> C["Review<br/>(docs-only: three focused passes;<br/>package-only: two focused passes;<br/>otherwise applicable dimensions)"]
        C --> M["Check missing context<br/>(missing-context-detector)"]
        M --> D["Verify<br/>(review-verifier)"]
        D --> E["Publish<br/>(comments, summary, risk + approval labels)"]
    end
    E --> GH2["GitHub review summary + inline threads + risk label"]
    E --> GH3["dev-bot-review-approved<br/>empty or fully addressed ledger only"]
    E -.-> Memory

    classDef script fill:#e2e3e5,stroke:#6c757d,color:#000;
    classDef ai fill:#f8d7da,stroke:#a94442,color:#000;
    class A,B,E,P,X script;
    class C,M,D,R ai;
```

Gray = deterministic script, $0, no model call. Red = an LLM reasons over
pinned context and can be wrong. `R`, `C`, `M`, and `D` spend tokens during a
review; `A`, `B`, `E`, `P`, and `X` are plain Python. Dependency-only changes
use `package-upgrades` and `cross-repo-dependencies`; mixed changes retain the
normal applicable dimensions and add both package checks. The risk assessor,
missing-context detector, and verifier remain part of the review. Preflight
checks comments before a feedback cycle so bot-authored updates alone do not
start a model session. Context building separately collects PR conversation
comments, inline review comments, and submitted review bodies for the review
ledger. It excludes this bot's own comments, `/review-bot` commands, and
`Review bot: yes/no` approval replies, while retaining human and other bot
feedback.

| Piece | File | Script or AI | Role |
|---|---|---|---|
| Queue | Rehor `fabric-review-queue` preflight | Script | Scans configured repositories and candidate PRs with bounded concurrency; picks one newly label-authorized review, approval-gated revision/re-review, feedback pass, or lifecycle reconciliation; checks unseen human comments before a feedback session |
| Config validation | `review_config.py` | Script | Loads and strictly validates `review-context.yaml` (GitHub URL shape, `.md`-only doc links, unique ids) |
| Context builder | `build_context.py` | Script | Checks out the PR head read-only, clones related repos at a pinned SHA, fetches configured Markdown docs at a pinned commit, writes `manifest.json` |
| Skill preparation | `review_skills.py` | Script | Selects dimensions, reads selected recipe YAML at a pinned commit, and generates per-run review skills |
| Package upgrade profile | `dimensions.yaml` + `review_skills.py` | Script | Routes dependency-manifest-only diffs to a dedicated Luna `package-upgrades` reviewer plus `cross-repo-dependencies`; it checks official changelogs and CVE advisories against application use |
| Documentation-only profile | `dimensions.yaml` + `review_skills.py` | Script | Routes documentation-only diffs to `documentation`, `cross-repo-dependencies`, and `architecture` instead of the full default dimension set |
| Impact analysis | `impact_analysis.py` | Script | Deterministically (no LLM) extracts changed identifiers from the diff and `git grep`-matches them in related repos → `impact.json`'s `consumer_usages` (candidates, not confirmed breakage) |
| PR command detection | Rehor `fabric-review-queue` preflight, `rereview_requests.py`, `review_bot_commands.py` | Script | Finds exact verification/re-review commands and new `/review-bot` requests in top-level comments, inline threads, and submitted review bodies; the runner answers generic requests from pinned context after organization-membership checks |
| Jira issue creation | `.opencode/agents/jira-ticket-creator.md`, `jira_create.py` | **AI** (content planner) + script (trusted creation) | Plans public issue content for an explicit Jira request or an authorized cross-repo follow-up, then a deterministic helper reads the Team from the catalog configured by `AGENTS_CONFIG_PATH`, resolves the repository's deployment settings in-process, verifies the Team option and component, and creates or reuses the issue by an idempotency marker |
| Model routing | `review_skills.py` + `dimensions.yaml` | Script | Resolves each pass's preference to its configured Terra, Luna, or package-upgrade worker in `review_plan` |
| Review criteria | `skills/dimensional-review/SKILL.md` | **AI** (review-terra / review-luna / review-package-upgrades) | Multi-dimension review; package upgrades inspect official release notes and advisories |
| Review workers | `.opencode/agents/review-terra.md`, `review-luna.md`, `review-package-upgrades.md` | **AI** (subagents) | Read-only workers; only the package-upgrade worker can search and fetch upstream sources |
| Result merge | `merge_review_results.py` | Script | Validates worker results, groups duplicates, and ranks findings by consensus, severity, and confidence |
| Risk classifier | `.opencode/agents/review-risk-assessor.md` | **AI** (subagent) | First subagent after context is pinned; independently classifies risk before dimension review |
| Context questions and answers | `context_questions.py` | Script | Posts one marked question per comment and finds PR-author answers for the detector to assess |
| Missing-context detector | `.opencode/agents/missing-context-detector.md` | **AI** (subagent) | Asks zero or more distinct material questions (one per comment, no fixed cap), then evaluates author answers against pinned context |
| Explanation quality | `skills/explanatory-answer/SKILL.md` | **AI** (review-runner) | General guidance for direct answers, causal reasoning, evidence, and requested Mermaid diagrams; this workflow maps it to finding fields |
| Verifier | `.opencode/agents/review-verifier.md` | **AI** (subagent) | Independently challenges proposed code findings and every new or edited human or bot comment disposition using pinned sources |
| Evidence gate | `review_evidence.py` | Script | Rejects findings without pinned locations/references; caps code findings at seven; requires a disposition and independent verdict for new, edited, or reconsidered participant comments; requires suppressed duplicates to remain linked to open comments and stops publication when a dimension fails |
| Risk label publisher | `review_risk_label.py` | Script | Rechecks PR SHAs, applies exactly one risk label, and removes conflicting risk labels |
| Verified approval label | `review_approval_label.py` | Script | Clears `dev-bot-review-approved` before a new full review; synchronizes it after full review or verification only when no code finding or participant suggestion remains open |
| Review ledger transport | Rehor `fabric-review-queue` preflight, `task_document_state.py`, `restore_review_ledger.py` | Script | Reads and validates the task document, then materializes a temporary per-cycle ledger for the runner |
| Pending publication persistence | `persist_pending_publication.py` | Script | Stores validated review state in the Bot Memory task document and records retry metadata before GitHub publication |
| Inline publisher | `post_inline_comments.py` | Script | Posts or updates one anchored comment per confirmed finding on the current PR head, deduplicated by finding ID |
| Review thread resolver | `resolve_review_threads.py` | Script | Resolves only inline comments whose verifier-confirmed `Addressed` or explicit human `Rejected` status was published in the status ledger |

The learning-extraction dimension and the GitHub KISS recipe are opt-in.
For the KISS recipe, the bot's Python processor
reads its YAML directly and generates a per-run skill; no Goose runtime is
required. The generated skill gets the same pinned PR, related repositories,
docs, and impact report as the built-in passes. Recipe extensions and test
execution are not enabled by importing a recipe. The `high` level includes
the applicable built-in dimensions, including documentation and observability.
Sol is the model for the primary `review-runner`; Terra is the default for
dimensions without an explicit preference. Each dimension's `model_preference`
selects a read-only worker: Terra uses `review-terra`, Luna uses `review-luna`,
and the `package-upgrades` preference uses `review-package-upgrades`.
`review_plan` records the resolved worker. The runner gives each worker its
dimension and the guide and manifest paths. Dimensions run in plan order in
batches of at most four, and the runner records each batch before the next.
`review-verifier` checks proposed findings and claimed fixes on Luna. An empty
findings list uses an empty verdicts file. The risk assessor uses
Luna at high effort as the first subagent once per full review, after context
is pinned and before dimension workers; it does not run for verification or
comment replies. If a preferred worker fails, that dimension is recorded as
failed instead of being silently rerun on another model.
The high preset remains the default. A documentation-only diff selects the
`documentation_only_profile`: `documentation`, `cross-repo-dependencies`, and
`architecture`, plus repository-required skills. These passes check the docs
against the change, declared cross-repository sharing, and design boundaries.
This avoids starting every default skill for a text-only change. Mixed code and
documentation changes still select the full applicable set, and an explicit
`--focus` uses its named dimensions plus repository-required skills.

Dependency-manifest-only changes use the `package_upgrade_profile` instead of
the high preset: only `package-upgrades` and `cross-repo-dependencies` run,
plus any repository-required skills. This keeps package-only updates focused
while checking official changelogs from old to new versions, application
compatibility, advisory-confirmed CVE ranges, and declared cross-repository
consumers. The dedicated low-cost Luna package reviewer checks official
release notes, and the verifier fetches only sources cited by package findings.
Mixed code and dependency changes keep
the normal applicable dimensions and add both package passes. Explicit
`--focus` runs retain their requested selection. The risk assessor,
missing-context detector, and verifier continue as part of the full-review
flow.
Both package-specific passes must complete before the bot can publish a clean
result or add `dev-bot-review-approved`. If either pass fails or returns
invalid output, leave the task retryable and report the failed pass; do not
treat one pass's empty findings as a clean package review.

The documentation-only profile reduces dimension workers only. The risk
assessor and missing-context check still run for a full review, and the
verifier runs when findings or fixes need checking.

Each repository can list dimension names in `review-context.yaml` under
`repositories.<repo-key>.skills`. These skills always run for that repository,
including when their catalog entry has `default: false` or the selected level
would exclude them. For example, a repository may explicitly include
`goose-kiss-review`. These names are combined with the default or focused
dimensions without duplicates. Unknown or duplicate skill names are
configuration errors.

Set `format: custom` beside a repository's `skills` to use those skills'
layout for detailed inline comments. Each selected skill must complete and its
actual result is saved. The runner formats each new confirmed finding from a
selected formatting skill using its pinned guide; other findings use the
standard inline layout. The evidence gate enforces the required ID,
severity, dimension, location, trigger, scenario, expected result, actual
result, impact, evidence, and suggested-fix fields. The actual result describes
the incorrect behavior reached by the scenario. The status summary stays
compact and identical across formats. An independent verifier checks each skill's inline layout and
attribution before publication.

## The task queue: Rehor `fabric-review-queue` preflight

Runs every cycle, before any AI session. For every repo in
`project-repos.json`, it lists open PRs carrying `review_label` and classifies
each one — a session only launches if a PR survives all of this. It also
checks tracked tasks missing from the open labeled list for merge, closure, or
legacy-state reconciliation:

1. **Filters out**: drafts, tasks with status `paused` or `archived`, PRs
   authored by the configured bot account except `platex-rehor-bot`, and PRs
   missing a head/base SHA. PRs from `platex-rehor-bot` remain eligible even
   when it is the configured `GH_USER_NAME`. Paused tasks are skipped across
   review, feedback, and lifecycle handling, regardless of SHA changes or new
   comments. An operator must unpause the task before the queue can act on it.
2. **Classifies survivors** into one kind (first match wins):

   | Kind | Condition | Priority |
   |---|---|---|
   | `resume` | Task status is `in_progress`/`pr_changes` and its stored active head/base pair matches the PR | 0 (highest) |
   | `review` | A new event added the configured label, or the current head/base pair differs from the stored review pair and needs approval | 1 |
   | `verify` | A new exact `/review-bot verify` comment from an organization member asks to check open findings and accepted participant comments | 1 |
   | `command_reply` | A tracked, unpaused task has one or more organization-member top-level, inline, or submitted-review comments beginning with `/review-bot` that are not an exact top-level `verify` or `re-review` command | 1 |
   | `feedback_check` | SHA unchanged and preflight finds unseen human issue/review feedback; `/review-bot re-review` requests approval for a fresh pass | 2 |
   | `merge_complete` | GitHub confirms a tracked PR has merged | 0 |
   | `closed_unmerged` | GitHub confirms a tracked PR closed without merging | 0 |
   | `reconcile_open` | A legacy `done` task is still open | 3 |

   Jira requests are detected within the ordinary feedback cycle after
   organization membership is verified. A failed creation leaves its request
   comment unseen so a later cycle can retry it. Everything else
   (already reviewed, nothing newer) is excluded. A posted review moves the
   task to `pr_open`; lifecycle-only work archives it only after a live GitHub
   response includes `mergedAt`. Closed, unmerged PRs are paused, not archived;
   reopening them does not resume a paused task.
3. **Picks exactly one** candidate across every repo, sorted by
   `(priority, updatedAt, repo, number)` — one PR per cycle, oldest
   highest-priority first.
4. **Authorization and capacity gates**: a new GitHub `labeled` event for the
   configured label authorizes a full review automatically. A currently
   present label without a new label event does not. Head/base changes and
   re-review commands use one approval comment per PR. Repeated scans reuse
   it; a new re-review command or changed head/base edits it in place with a
   new request ID, so older replies cannot authorize the new request. Any
   member of the repository's GitHub organization can reply
   `Review bot: yes <RA-ID>` or `Review bot: no <RA-ID>`. Only a verified yes
   response authorizes a full pass. Waiting or declining excludes that PR for
   this preflight run and the queue continues to other PRs. A brand-new review
   is skipped if 10 tasks are already active, even if otherwise authorized.
   The bot applies `dev-bot-review-waiting-for-approval` while waiting and
   removes it after a verified yes or no response.
   `/review-bot verify` needs no full-review approval and takes precedence over
   a pending re-review request. Preflight accepts it only from a verified
   organization member and limits it to the prior ledger; the re-review request
   remains for a later cycle. A successful verification records its UTC time,
   checked head, and command links in the status review, then posts one
   idempotent reply for each command with a link back to that review.
   An interrupted, already-authorized review resumes without asking again.

Before context building, every model batch, verification, and publication, the
runner re-reads task state. If the task is paused, it stops further review work
and posts nothing; an operator must unpause it before the queue resumes.

Re-review and verification commands are matched exactly from new top-level
comments, bounded by the preflight timestamp, and deduplicated using comment
IDs in task state. `/review-bot re-review` only starts an approval request; it
does not authorize a full review. `/review-bot verify` checks prior open
findings and accepted participant comments, updates the existing status review
without incrementing its review number, and resolves threads only for findings whose addressed state the
verifier confirms. Both commands require a verified organization member.
Ordinary feedback does not trigger a full review. Before starting a feedback
session, preflight checks issue comments, review comments, and submitted reviews
for unseen human-authored activity. Bot-authored updates alone do not invoke the
model. Same-second feedback IDs are saved to prevent replay.
New comments beginning with `/review-bot` on a tracked, unpaused PR are answered
using a manifest pinned to the current head and base. When available, the
manifest includes the tracked status review, validated ledger findings, and
finding threads with replies. An exact `/review-bot learning-extraction` request
from an organization member runs just the learning-extraction worker and
replies with reusable lessons and pinned evidence. Command replies keep the
review counter and finding ledger intact. Exact top-level
`/review-bot verify` and `/review-bot re-review` commands retain their
verification and approval-gated review behavior. Replies to inline or review-
body comments are posted as top-level PR comments linked to the source.
Requests arriving after a review starts are left for a later cycle. A validated
but unfinished publication is recorded in task state so retries reuse its body
and number rather than counting another review.
When the queue otherwise has no work, it also checks comments at the stored
timestamp boundary: GitHub's second-precision `updatedAt` can be unchanged by
a request made in that same second. This uses GitHub API calls but does not
start an AI session when the PR only has bot comments.

### What identifies a task

Every task has three identity fields, always used together:

- **`external_key`** — `task_key(repo, number)` =
  `review-only:github:<owner>/<repo>#<number>` (e.g.
  `review-only:github:project-kessel/insights-rbac#42`). Built once by the
  Rehor preflight and threaded through every subsequent `task_get`/
  `task_update` call for that PR.
- **`source_type`** — always `"github"` (this instance reviews GitHub PRs
  only; a GitLab MR would need an `"gitlab"` adapter, not built).
- **`instance_id`** — `$BOT_INSTANCE_ID` (e.g. `fabric-access-review`).

All three matter because bot-memory is **shared** across instances —
`rbac-config` (the Jira sprint bot), `rbac-config-konflux`, and this review
instance can all have tasks in the same memory server. The Rehor preflight
filters strictly on
`source_type == "github" and external_key.startswith("review-only:github:")`
— so even a task for the exact same PR number created by a different
instance is invisible to this one. It includes archived records to keep their
unique keys reserved; a labeled PR with an archived task is skipped until the
existing task is unarchived. There is no author-based or label-based task
filtering; the `external_key` prefix *is* the isolation boundary.

### Memory: task state vs. the shared RAG store

`bot-memory` provides two different things, and this instance treats them
differently. **Task state** (`task_add`/`task_update`/`bot_status_update`)
keeps the SHA pairs, `review_id`, `update_count`, and workflow checkpoints.
The `review-ledger-v1` Bot Memory task document is the durable findings
ledger; a local `ledger_path` is only a per-cycle working copy restored from
that document. The GitHub status review is a readable summary with a revision
marker.
The **shared RAG learning store**
(`memory_store`/`memory_search`, categories `learning`/`review_feedback`/
`codebase_pattern`, also readable team-wide via the read-only `team-memory`
MCP endpoint) is read-only for this instance — `review-runner.md`'s
permissions deny `bot-memory_memory_store` and `bot-memory_memory_delete`.
It still searches that store for leads (AGENTS.md step 2), it just never
writes a new learning or feedback entry to it; its own history lives in task
state, not shared memory.

## Building context

What `build_context.py` actually does, zooming into the "Context" stage box
above — every fetch is pinned to an exact SHA/commit as it happens:

**Data sources** — everything `build_context.py` reads from outside itself:

```mermaid
flowchart TD
    subgraph Config["Local config"]
        S1[("review-context.yaml<br/>related repos + doc links")]
        S2[("project-repos.json<br/>repo_key → upstream URL")]
    end
    subgraph GH["GitHub"]
        S3["PR metadata + diff<br/>(gh pr view / gh pr diff)"]
        S4["PR repo git remote<br/>(pull/&lt;n&gt;/head)"]
        S5["Related repos git remote<br/>(shallow clone)"]
        S6["Doc files via API<br/>(contents endpoint)"]
    end

    classDef config fill:#fff3cd,stroke:#b38600,color:#000;
    classDef github fill:#d9edf7,stroke:#31708f,color:#000;
    class S1,S2 config;
    class S3,S4,S5,S6 github;
```

**Pipeline** — each step names the source(s) it consumes, in order:

```mermaid
flowchart TD
    P1["Resolve target repo<br/>(project-repos.json)"] --> P2["Verify head/base SHA<br/>(PR metadata)"]
    P2 --> P3["Snapshot diff,<br/>extract search terms<br/>(PR diff)"]
    P3 --> P4["Checkout PR head<br/>(pinned, PR repo git)"]
    P4 --> P5["Clone/refresh related repos,<br/>pin SHA, git grep terms<br/>(review-context.yaml + related repos git)"]
    P5 --> P6["Fetch docs, pin to commit<br/>(review-context.yaml + doc files API)"]
    P6 --> P7["impact_analysis.py"]
    P7 --> M[("manifest.json<br/>+ impact.json")]
```

A failed related-repo clone or doc fetch doesn't abort the run — it's
recorded as `{"error": ...}` on that one entry, surfaced later as
`unavailable_sources` rather than silently skipped.

### manifest.json: the trust boundary

The complete, pinned snapshot: the PR's identity and SHAs, the local
checkout path, each related repo's pinned SHA/path/grep matches, each
fetched doc's pinned permalink, and a pointer to `impact.json`.

It exists because the pipeline needs one object that answers "what did we
actually fetch, and at exactly which revision?" — and that object then
doubles as the **authorization list for evidence**. `review_evidence.py`'s
`validate_ref()`/`source_root()` reject any finding whose cited `{repo, sha,
file, line}` isn't something `manifest.json` actually pinned. A finding can't
invent a convenient-sounding reference to a repo or revision nobody fetched —
only what's in the manifest is citable at all.

### impact.json: the cheap cross-repo pre-filter

A deterministic (no LLM), purely textual report: which identifiers changed
in the diff, and which related-repo `git grep` hits also contain one of
those identifiers (`consumer_usages`) — each tagged `"status": "candidate"`,
plus `unavailable_sources` for anything that failed to fetch.

It exists so the AI reviewer doesn't have to manually re-search every
related repo for every changed name on every cycle — that's slow and
expensive to do by hand, in an LLM turn, for each identifier. The script
does that legwork once, cheaply, and hands the `cross-repo-dependencies`
dimension a shortlist of concrete candidates to check instead. It is
explicitly leads, not verdicts: plain string matching can't tell a real
dependency from a coincidental name collision, which is exactly why a
candidate still has to survive the review skill's judgment, review-verifier's
refutation, and `review_evidence.py`'s pinned-reference check before it can
become a published finding.

## One review cycle

```mermaid
sequenceDiagram
    participant Q as Preflight
    participant R as review-runner
    participant L as review-luna
    participant U as review-package-upgrades
    participant T as review-terra
    participant V as review-verifier
    participant M as missing-context-detector
    participant GH as GitHub

    Q->>R: one PR (review / resume / feedback_check / lifecycle-only)
    Note over Q,R: skipped entirely if no PR needs attention
    rect rgb(226, 227, 229)
        R->>GH: review_approval_label.py --mode clear (authorized new full review only)
        R->>R: build_context.py → manifest + impact + review plan (package profile or normal dimensions)
    end
    rect rgb(248, 215, 218)
        loop Batches of up to four dimensions
            par Terra-preference passes
                R->>T: Run assigned passes with pinned context
                T->>R: Dimension JSON results
            and Luna-preference passes
                R->>L: Run assigned passes with pinned context
                L->>R: Dimension JSON results
            and Package-upgrade passes
                R->>U: Check changelog and advisory against app use
                U->>R: Dimension JSON with source URLs
            end
            R->>R: Record results by dimension
        end
        R->>R: Merge dimension results + explanatory-answer
        R->>M: Check for material missing context
        M->>R: One question per comment, or no questions
        R->>V: findings + pinned context
        V->>R: verdicts.json (confirmed/refuted/uncertain)
    end
    rect rgb(226, 227, 229)
      R->>R: review_evidence.py → expandable review-comment cards + publication + inline/context comments + ledger
    end
    R->>GH: post/update inline threads and context questions
    R->>GH: create/update one status summary with expandable review-comment cards and source links
    R->>GH: synchronize dev-bot-review-approved only when ledger has no open findings
    R->>Q: task_update (status=pr_open, reviewed SHA, review_id, update_count)
```

Lifecycle-only work skips context generation and review publication. It
rechecks the live PR state, then sets `archived` for a merged PR, `paused` for
a closed unmerged PR, or `pr_open` when reconciling an open PR. Legacy `done`
tasks remain eligible for lifecycle checks until a merged task is archived.

Gray bands are script (no model call); the red band is where Terra or Luna
reviews the selected dimensions and Luna's review-verifier tries to refute
proposed findings.

## Finding shape

The selected review passes are converted into this schema before the
verifier/evidence steps:

```json
{
  "findings": [
    {
      "id": "F1",
      "category": "cross_repo|contract|deploy|invariant|local",
      "source_dimensions": ["correctness"],
      "severity": "blocking|suggestion|nit",
      "location": {"repo": "owner/repo", "file": "path", "line": 1, "side": "added|removed"},
      "claim": "...",
      "trigger": "specific input or code path",
      "impact": "...",
      "scenario": ["step 1", "step 2"],
      "expected_result": "The client reads the replacement field documented for this response.",
      "actual_result": "The handler returns the replacement under a different field, so the client cannot read it.",
      "evidence": {
        "explanation": "... [R1].",
        "refs": [{"id": "R1", "repo": "owner/repo", "sha": "40-character pinned SHA", "file": "path", "line": 1}]
      },
      "suggested_fix": "..."
    }
  ]
}
```

A `cross_repo` finding must cite a concrete related-repository reference —
normally a `consumer_usages` entry from `impact.json` — never the
`review-context.yaml` relationship declaration alone.

## Ledger: one review, updated over time

The first cycle writes an initial `ledger.json` with every confirmed finding
marked open, then stores the validated ledger and risk assessment in the PR's
`review-ledger-v1` Bot Memory task document. Later cycles restore a temporary
working copy from that document and carry finding IDs forward. The status
review contains a readable summary and a revision marker only; it is not a
state store.

From a task's second cycle onward, `review_evidence.py` also takes a prior
`ledger.json` (every finding ever confirmed for this task) restored from the
Bot Memory task document, and a proposed re-check of each `open` entry:

```json
{"verifications": [
  {"finding_id": "F1", "status": "addressed|still_open|uncertain",
   "explanation": "...",
   "refs": [{"repo": "owner/repo", "sha": "...", "file": "path", "line": 1}]}
]}
```

`refs` is required only for `"addressed"` — review-verifier must also confirm
those (same adversarial check as new findings) before the ledger entry closes.
`"still_open"`/`"uncertain"` need no verdict. One re-check per currently-open
entry is required; the merged result becomes the new `ledger.json`. The posted
review body has a `Review N` heading, a one-sentence description of what the PR
changes, and expandable cards for actionable review comments. Each card shows
its source avatar/name, stable ID, one of the four allowed statuses, a short
claim, and a link to the original discussion. Expansion explains the comment,
impact, suggested fix, relevant human-decision or verification evidence, and
the condition for closing it. Review numbers omit the `#` prefix so GitHub does
not treat them as issue links.

The task document is validated against JSON Schema and semantic rules before
every read and write. It stores only the state needed to resume the review;
raw source lines and unpublished verifier analysis are excluded. Open,
addressed, and human-rejected findings retain their short explanation, impact,
suggested fix, and pinned references. Legacy addressed tombstones remain valid
and link back to their original thread. Verifier-refuted candidates remain
ID-only tombstones so IDs are never reused. Never include credentials,
secrets, or private instructions. Before posting, status, inline, and context-comment
publishers reject recognized credential patterns and some common personal or
payment identifiers without echoing their values. This guard covers common
token/key formats, credential assignments, email addresses, SSNs, and
payment-card numbers; it is not a general secret or personal-data detector,
so review text must still avoid sensitive details. Preflight reads the task
document and never imports state from comments or legacy files. If an existing
task has prior review activity but the document is missing, it posts one
idempotent PR comment asking for `/review-bot re-review`; an explicit fresh
request followed by the usual organization-member approval starts a new
ledger at update count 0. It does not carry forward old finding IDs or
decisions. An invalid document blocks the cycle rather than being replaced.
Preflight continues scanning other PRs while waiting. An empty bot-owned
pending review for the current head with no review comments can be reused
after authorization. If the empty draft targets an older head, omit its
tracked review ID and publish a new status review. Pending reviews with
content or inline comments still require manual reconciliation.

## Explaining a review finding

The general `explanatory-answer` skill supplies the writing approach. This
workflow's finding schema maps a direct answer to `claim`, the circumstance to
`trigger`, the why and reasoning to `evidence.explanation` with pinned
`evidence.refs`, the consequence to `impact`, and the correction to
`suggested_fix`. Each finding also states the expected behavior and the
incorrect actual behavior reached by its scenario. Re-check explanations use
the same causal chain. PR findings
use prose because the summary is compact and inline threads have limited width.
During a feedback check, a verified member can ask how or why a finding occurs.
The bot answers from pinned context in the same inline thread or as a top-level
reply, using `explanatory-answer`; the reply carries a hidden
`dev-review-bot:fabric-access-explanation:<source-comment-id>` marker and does
not start a new review.

For longer replies, use this structure and omit optional sections when they
add no value. A simple answer may need only the first line:

````markdown
**Answer:** <direct response>
**Why or how:** <mechanism in a clear sequence>
**Reasoning:** <pinned facts and evidence supporting the answer>
**Example:** <only when useful>
**Implication:** <what follows or what to do, when relevant>

```mermaid
flowchart TD
    A[Request] --> B[Verified mechanism]
    B --> C[Result]
```

<!-- dev-review-bot:fabric-access-explanation:<source-comment-id> -->
````

Include the Mermaid block when a commenter explicitly asks for a diagram and
the pinned facts support one. Without an explicit request, include it only
when it materially improves understanding. Keep it out of status summaries
and original finding comments.

For example, [PR #3567](https://github.com/project-kessel/insights-rbac/pull/3567#discussion_r4511659742)
has a documentation mismatch:

- **What:** The example calls the replacement field `v2_alternative` and puts
  human-readable guidance in `error`.
- **When:** A client handles a blocked `create_role_v1` result using that example.
- **Why:** The handler returns a machine code in `error`, guidance in `message`,
  and the replacement in `use_instead`. For `list_access` it returns
  `allowed_applications`, which the docs call `v2_excluded_applications`.
- **Reasoning:** Looking up `v2_alternative` finds no value; displaying
  `error` shows only the machine code. The documented path therefore cannot
  reliably choose or explain the replacement.
- **Impact:** A client following the example may omit the V2 tool guidance.
- **Fix:** Align the documented fields with the emitted response.

## Example comments

The publisher replaces `review-comment:F1` with the GitHub URL of the inline
thread. Finding IDs use code styling to avoid wrapping.

```markdown
## Review 2

This PR aligns the documented role response with the fields returned by the handler.

Expand an item to see what it means, why it matters, the suggested fix, and what closes it.

### Review comments

<details>
<summary><code>F1</code> · <img src="https://img.shields.io/badge/Pending-805B2A?style=for-the-badge" height="22" alt="Pending"> · 🤖 Rehor · <strong>Replacement operation is missing from the response</strong> · <a href="https://github.com/owner/repo/pull/42#discussion_r123">Link</a></summary>
<blockquote>
<p><strong>What the comment says</strong> · Clients cannot discover the replacement operation.</p>
<p><strong>When it happens</strong> · A client handles a denied request using the response fields.</p>
<p><strong>Why it matters</strong> · The client cannot guide users to the supported operation.</p>
<p><strong>Suggested fix</strong> · Return the replacement operation in the documented field.</p>
<p><strong>Close when</strong> · Implement the expected behavior and run <code>/review-bot verify</code>; the verifier must confirm the fix.</p>
</blockquote>
</details>

<details>
<summary><code>C1</code> · <img src="https://img.shields.io/badge/Accepted-365C82?style=for-the-badge" height="22" alt="Accepted"> · 🤖 CodeRabbit · <strong>Add a regression test for the new response field</strong> · <a href="https://github.com/owner/repo/pull/42#discussion_r456">Link</a></summary>
<blockquote>
<p><strong>What it means</strong> · The reviewer requested coverage for the response change.</p>
<p><strong>Human decision</strong> · A human accepted the suggestion; it remains open until the test is added and verified.</p>
<p><strong>Close when</strong> · Add the test and run <code>/review-bot verify</code>.</p>
</blockquote>
</details>

<details>
<summary><code>F3</code> · <img src="https://img.shields.io/badge/Addressed-3C674E?style=for-the-badge" height="22" alt="Addressed"> · 🤖 Rehor · <strong>Clarify the response documentation</strong> · <a href="https://github.com/owner/repo/pull/42#discussion_r789">Link</a></summary>
<blockquote>
<p><strong>What the comment says</strong> · The documented field name did not match the response.</p>
<p><strong>Fix verification</strong> · The verifier confirmed the updated field name in the current code.</p>
<p><strong>Close when</strong> · The fix is verified and the inline thread is resolved.</p>
</blockquote>
</details>

<details>
<summary><code>F2</code> · <img src="https://img.shields.io/badge/Rejected-844D55?style=for-the-badge" height="22" alt="Rejected"> · 🤖 Rehor · <strong>Use a different response field</strong> · <a href="https://github.com/owner/repo/pull/42#discussion_r987">Link</a></summary>
<blockquote>
<p><strong>Human decision</strong> · 👤 @developer explicitly rejected this suggestion. <a href="https://github.com/owner/repo/pull/42#discussion_r988">Decision comment</a></p>
<p><strong>Close when</strong> · The human rejection is recorded and the inline thread is resolved.</p>
</blockquote>
</details>

<!-- dev-review-bot:fabric-access-review:<head_sha>:<base_sha> -->
```

The revision marker binds the summary to the head and base SHAs. The structured
ledger and risk assessment remain in Bot Memory, not in the GitHub comment.

The linked inline comment carries the evidence needed to act. For example, if
the documentation describes a V2 rejection response differently from the
handler, make the trigger and each client step concrete:

```markdown
**[F1]** V2 rejection response hides the replacement operation from clients.

**Severity:** blocking

**Dimension:** api-contract

**Location:** `api/response.py:42`

**Trigger:** A client calls a tool unavailable to a V2 organization and follows the documented response shape.

**Scenario:**
1. Using an organization configured for V2, request a tool the handler rejects for V2 organizations.
2. The handler returns `error: "tool_not_available_for_v2_org"`, puts the explanation in `message`, and names the replacement in `use_instead`.
3. The client follows the docs and reads `v2_alternative` for the replacement; that field is absent, so the client has no operation to call.

**Expected result:** The response follows the documented shape: `error` contains the human-readable explanation and `v2_alternative` contains the replacement operation.

**Actual result:** `error` contains only `tool_not_available_for_v2_org`; the explanation is in `message` and the replacement is in `use_instead`, so a client following the docs finds neither value where expected.

**Impact:** The client cannot select the supported V2 operation.

**Evidence:** The pinned handler returns the machine code in `error`, explanation in `message`, and replacement in `use_instead` ([handler source](https://github.com/org/repo/blob/<sha>/api/response.py#L42)). The pinned docs describe `error` as the explanation and `v2_alternative` as the replacement ([API docs](https://github.com/org/repo/blob/<sha>/docs/api.md#L12)).

**Suggested fix:** Align the handler and docs: either emit the documented fields or update the docs and clients to use `message` and `use_instead`.

<!-- dev-review-bot:fabric-access-finding:F1 -->

<!-- dev-review-bot:comment-footer:start -->
---

**Status Comment:** [View review status](https://github.com/org/repo/pull/42#pullrequestreview-123)

**Next steps:**
- Comment `/review-bot <question or request>` for an answer based on the pinned PR and review context.
- Comment `/review-bot learning-extraction` to ask for reusable lessons from this PR.
- After changes, comment `/review-bot verify` to recheck existing findings.
- Comment `/review-bot re-review` to request a full review (approval required).
<!-- dev-review-bot:comment-footer:end -->
```

A context question is a separate top-level comment with one direct question,
severity `question`, dimension `missing-context-detector`, a realistic scenario,
and pinned evidence. It does not appear in the finding count. Every bot comment
except the status review has the same footer; approval and context questions
also include their exact answer command. Before the first status review exists,
the footer says status is pending. The footer sync updates earlier comments
with the direct status link after publication. An `action_required` answer
comment also states the expected and incorrect actual results; `no_change`,
`needs_more_context`, and initial context questions omit those results unless
the pinned evidence establishes them.

The summary and inline thread are the PR review comments (GitHub). Separately,
`bot_status_update`
("Use bot_status_update with this instance ID at cycle start and end",
AGENTS.md) drives the dashboard banner, not a PR comment — `state`
(`working`/`idle`/`error`), `message`, `external_key?`, `repo?`,
`instance_id?`:

```
bot_status_update(instance_id="fabric-access-review", state="working",
  message="Reviewing PR #42", external_key="review-only:github:project-kessel/insights-rbac#42",
  repo="insights-rbac")
...
bot_status_update(instance_id="fabric-access-review", state="idle",
  message="Posted Review 3")
```

or, when preflight found nothing to do that cycle:

```
bot_status_update(instance_id="fabric-access-review", state="idle",
  message="No PR needs review")
```

## Guardrails

- **review-runner** permissions deny `edit`, all subagents except
  `missing-context-detector`, `review-terra`, `review-luna`,
  `review-package-upgrades`, and
  `review-verifier`, `webfetch`, `websearch`, and the shell patterns
  `git push*`, `git commit*`, `gh pr merge*`, `gh pr edit*`, `gh pr
  review*--approve*`.
- **missing-context-detector** permissions deny `edit`, `shell`, all subagents,
  `webfetch`, and `websearch`; it evaluates context and answers against pinned
  sources.
- **review-terra** and **review-luna** deny `edit`, `shell`, all subagents,
  `webfetch`, and `websearch`; they review only the supplied dimension guide
  and pinned sources.
- **review-package-upgrades** denies `edit`, `shell`, and all subagents; it can
  search for and fetch official package changelogs and advisories only for the
  `package-upgrades` pass.
- **review-verifier** denies `edit`, `shell`, all subagents, and `websearch`.
  It can fetch only the official changelog or advisory URLs cited by
  `package-upgrades` findings.
- Idempotency: a task's `review_id` (once set) means every later cycle edits
  that same review via `PUT .../reviews/<review_id>` instead of posting a new
  one — there is at most one review summary per PR. The inline publisher
  upserts comments by finding ID for the current head, so retries do not
  duplicate a thread. Summary headings use `Review N` (without `#N`), followed
  by a short PR-purpose sentence and expandable cards for actionable review
  comments. Each card shows its source avatar/name, stable ID, status badge,
  short claim, and discussion link. Expansion shows the explanation, impact,
  suggested fix, relevant decision or verification, and closure condition.
  Inline comments start with the same ID; custom formats preserve their selected
  skill's detailed layout. GitHub may create separate review records for inline
  comments; the tracked `review_id` remains the summary review's ID. A
  `<!-- dev-review-bot:fabric-access-review:<head_sha>:<base_sha> -->`
  marker in the summary records which revision it reflects. `feedback_check`
  cycles do not touch `review_id` or inline threads unless a fresh label-add
  event or an approved re-review starts the normal review path. Verified member feedback is
  recorded in task state; this instance cannot write to shared memory.
- Related repositories and linked docs are read-only context — they never
  expand the PR queue, and `review-context.yaml` is the only source of
  cross-repo relationships (no inferring or fetching unlisted repos).

## Related

- `AGENTS.md` (this workflow) — full step-by-step instructions
- `skills/dimensional-review/SKILL.md` (`../../skills/dimensional-review/SKILL.md`) — dimension catalog and the `rbac-config-review`-specific dispatch/output overrides
- `skills/explanatory-answer/SKILL.md` (`../../skills/explanatory-answer/SKILL.md`) — general explanation guidance mapped to findings by this workflow
- `../../review-context.yaml` — declared repo relationships and doc links
- `../../../../../dev-bot/packages/preflights/README.md` — the shared preflight contract used by Rehor's `fabric-review-queue`

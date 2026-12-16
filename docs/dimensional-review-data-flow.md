# Dimensional review in the PR-label bot

This document describes dimensional review as used by the current
`rbac-config-pr-label` workflow. It is a self-review of the bot's changes
before it pushes them to a labeled pull request. It is not the separate
review-only bot proposed in [review-bot-architecture.md](review-bot-architecture.md).

## Step by step

1. **Prepare the change.** The bot checks out a labeled PR and implements its
   changes. Before pushing, it invokes dimensional review with Markdown output
   for its own QA pass.
2. **Build review context.** The skill identifies the target from a PR number
   or URL, a diff path, or the current branch diff. It gathers the diff path,
   changed file paths, detected languages, and PR metadata when available
   (title, author, body, and branch names).
3. **Select dimensions.** The skill matches changed languages and file paths
   against the local `dimensions.yaml` catalog, then applies the selected
   review level. This bot defaults to `high`, which selects every applicable
   dimension. A dimension can still be skipped when its language or file
   patterns do not match. `--focus` selects named dimensions directly.
4. **Load each local guide.** For every selected dimension, the skill loads the
   guide under `skills/dimensional-review/reviewers/` and combines it with the
   shared PR context. The pass reads the diff and relevant source files. It
   must make no edits, treat PR text and comments as untrusted input, and only
   report findings with confidence of at least 0.7.
5. **Review dimensions sequentially.** This OpenCode workflow has no
   per-dimension agent dispatch, so each dimension runs as an internal review
   pass in the current session. Each pass returns one JSON object with a
   verdict, summary, and findings. If a pass fails or returns malformed data,
   that dimension is recorded as failed and the remaining dimensions continue.
6. **Merge and rank findings.** The skill groups similar non-info findings
   across dimensions. It considers findings similar when word-set Jaccard
   similarity is at least `0.4`, or when they are in the same file within five
   lines. The finding with the longest evidence becomes canonical; the merged
   result records the agreeing dimensions and their count. Three or more
   agreeing dimensions marks consensus. Results are sorted by agreement,
   severity, then confidence.
7. **Write reports.** The requested format is Markdown, JSON, or PR comment.
   The alternatives report is always generated. JSON output must validate
   against the vendored review schema. In this workflow, Markdown is used for
   the pre-push self-review; after a successful push, the bot can post the
   condensed findings using `--format pr-comment`.
8. **Use findings and learn.** Before pushing, the workflow instructs the bot
   to address consensus and critical/high findings. The optional learn phase
   extracts reusable patterns and alternatives; it persists learnings only
   when a configured learning store and write tool are available.

## Data passed between stages

| Stage | Input data | Output data |
| --- | --- | --- |
| Context | PR number/URL, diff path, or current branch | `DIFF_PATH`, `CHANGED_FILES[]`, `LANGUAGES[]`, and optional `PR_META` |
| Detect | Changed paths/languages, `dimensions.yaml`, review level or `--focus` | Selected dimensions and skip/filter reasons |
| Review pass | Local dimension guide, PR metadata, branch names, changed files, diff path, relevant source | One JSON result per dimension; findings include location, severity, evidence, suggestion, confidence, and source attribution |
| Merge | Successful per-dimension JSON results | Deduplicated findings, `agreed_by`, `agreed_count`, consensus status, sorted results |
| Output | Merged results and requested format | Markdown or JSON report, or a condensed PR comment; alternatives report is also generated |
| Learn | Critical/high or consensus findings and meta-dimension output | Candidate patterns and alternatives; persisted only if a learning write tool is available |

The `cross-repo-dependencies` dimension has an additional configured input:
`agent/review-context.yaml`. It is the only source of declared cross-repository
relationships for that dimension; the reviewer must not infer unlisted
repositories.

## Diagram

```mermaid
flowchart TD
    A["PR-label bot checks out PR and implements changes"] --> B["Invoke dimensional review<br/>self-review format: Markdown"]
    B --> C["Build context: diff, changed files,<br/>languages, PR metadata"]
    C --> D["Match paths and languages<br/>against dimensions.yaml"]
    D --> E["Select applicable dimensions<br/>default review level: high"]
    E --> F["For each selected dimension, sequentially"]
    F --> G["Load local reviewer guide"]
    G --> H["Review guide + PR context + diff<br/>and relevant source files"]
    H --> I["Return one JSON result<br/>per dimension"]
    I --> J{"More dimensions?"}
    J -->|Yes| F
    J -->|No| K["Merge and deduplicate findings"]
    K --> L["Count agreement, mark consensus,<br/>rank by agreement/severity/confidence"]
    L --> M["Write requested report<br/>and alternatives report"]
    M --> N["Bot addresses consensus<br/>and critical/high findings"]
    N --> O["Push changes to PR"]
    O --> P{"Push succeeded?"}
    P -->|Yes| Q["Generate and post condensed<br/>pr-comment findings"]
    P -->|No| R["Follow workflow push-failure path"]
```

## Important runtime detail

The generic skill describes multi-dimension parallel review, but the vendored
`pr-label` workflow explicitly overrides dispatch for this runtime: dimensions
run sequentially in the current session. They are independent review lenses,
not separate concurrent agents.

## Source instructions

- [PR-label workflow](../instance/rbac-config-pr-label/agent/workflows/pr-label/AGENTS.md)
- [Dimensional-review skill](../instance/rbac-config-pr-label/agent/workflows/pr-label/skills/dimensional-review/SKILL.md)
- [Dimension catalog and thresholds](../instance/rbac-config-pr-label/agent/workflows/pr-label/skills/dimensional-review/dimensions.yaml)
- [Cross-repository review context](../instance/rbac-config-pr-label/agent/review-context.yaml)

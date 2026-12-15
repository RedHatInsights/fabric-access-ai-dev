# Multi-repository review bot: proposed architecture

This page describes a **new, review-only bot instance**. It uses the existing
runner image and shared memory server. The review workflow and repository
context configuration shown here are proposed; they are not deployed yet.

## Components and data flow

```mermaid
flowchart LR
    subgraph Sources[Inputs]
        PRs[GitHub PRs and GitLab MRs]
        Repos[Allowed repositories]
        ContextMap[Related repository map]
        Docs[Direct GitHub Markdown links]
        Skill[Existing review skill]
    end

    subgraph Instance[Review-only bot deployment]
        Queue[Scheduled preflight]
        Reviewer[Review one PR or MR]
        ContextReader[Build cross-repository context]
    end

    Memory[(Shared bot memory server)]
    Feedback[Posted review and human replies]

    Repos --> Queue
    PRs --> Queue
    Queue -->|eligible change| Reviewer
    Skill --> Reviewer
    ContextMap --> ContextReader
    Docs --> ContextReader
    ContextReader -->|related code and docs with revisions| Reviewer
    Memory -->|task state| Queue
    Memory -->|current and related repo lessons| Reviewer
    Reviewer -->|comments only| Feedback
    Reviewer -->|reviewed SHA and findings| Memory
    Feedback -->|accepted or corrected guidance| Memory
    Feedback -->|new commit or renewed request| Queue
```

The instance has its own `BOT_NAME`, `BOT_INSTANCE_ID`, and `BOT_CONFIG_PATH`.
It shares the runner image, proxy, and memory server with the existing bots.
`project-repos.json` is the repository allowlist. A dedicated `bot-review`
label is the proposed opt-in signal; discovery reads that label from each
allowed repository. GitHub and GitLab need separate discovery and posting
adapters, even though they feed the same review loop.

## One review cycle

```mermaid
flowchart TD
    Start([Scheduled cycle]) --> Discover[Find labeled open PRs and MRs]
    Discover --> Eligible{Eligible work?}
    Eligible -->|No| Idle([Stop until next cycle])
    Eligible -->|Yes| Select[Select one change]
    Select --> State[Read task by host, repo, and number]
    State --> Reviewed{Head SHA already reviewed?}
    Reviewed -->|Yes, no new request| Idle
    Reviewed -->|No or renewed request| Context[Read diff, discussion, repo rules, and review skill]
    Context --> Related[Identify affected integrations from the repository map]
    Related --> Docs[Read related repository code and all configured Markdown links]
    Docs --> Recall[Search current and related repo memory]
    Recall --> Review[Run review skill and verify each finding]
    Review --> Publish[Post summary and actionable inline comments]
    Publish --> Save[Save task state: head SHA, review URL, context revisions]
    Save --> Done([Cycle complete])

    Later[Later cycle: human reply or new commit] --> Learn{Outcome known?}
    Learn -->|Confirmed or corrected| Store[Store sourced learning in memory]
    Learn -->|Unclear| Wait[Keep as task context only]
    Store --> Start
    Wait --> Start
```

The task key should be stable, for example
`review-only:project-kessel/insights-rbac#42`, with `source_type` set to
`github` or `gitlab` — the same convention `pr-label:<owner/repo>#<number>` /
`source_type="github"` uses in the existing PR-label instance, so the host
lives in one field instead of two. The task stores `last_reviewed_sha`, review URL,
revisions of consulted repositories and docs, and skill version. A new commit
or explicit new request makes the same task eligible again. One cycle handles
one change, which bounds cost and avoids duplicate comments.

## Related repositories and external documentation

Add an instance-owned `review-context.yaml`. Each reviewed repository has a
list of related repositories and any number of direct links to GitHub `.md`
files:

```yaml
repositories:
  insights-rbac:
    related:
      - id: rbac-config
        url: https://github.com/project-kessel/rbac-config
        relationship: role and permission configuration
      - id: hbi
        url: https://github.com/ORG/HBI-REPO
        relationship: host inventory integration
      - id: kessel-inventory
        url: https://github.com/ORG/KESSEL-INVENTORY-REPO
        relationship: inventory authorization contract
    docs:
      - id: rbac-overview
        url: https://github.com/ORG/DOCS-REPO/blob/main/docs/rbac-overview.md
      - id: inventory-contract
        url: https://github.com/ORG/DOCS-REPO/blob/main/docs/inventory-contract.md
```

The `ORG/...` values are placeholders for the actual HBI, Kessel Inventory,
and docs repositories. Add as many `related` and `docs` entries as needed;
there is no fixed count. Each `docs.url` points directly to one Markdown file,
not a repository root or directory. The same file can appear in more than one
repository's context.

For an `insights-rbac` PR, the reviewer first knows that `rbac-config`, HBI,
and Kessel Inventory are related. It examines the diff to identify which
integration is affected, then reads the corresponding code or API contract in
those repositories. It also fetches every configured Markdown file for
`insights-rbac`; large files can be searched in chunks. GitHub refs are
resolved to commit SHAs, and findings link to the exact code or document
revision used. Related repositories are read-only context; they do not become
additional PRs for this workflow to review unless they are separately present
in `project-repos.json` and opted in.

The relationship map is explicit configuration. Memory can add useful past
lessons, but it should not invent or override these relationships. If a linked
repo or file is unavailable, the review records that limitation instead of
treating an old memory as current documentation. Private-source credentials
belong in the existing proxy or secret path, not in `review-context.yaml`.

## How cross-repository context is built

This happens after preflight selects a PR or MR and before the review skill
runs. The context builder performs these steps for that one change:

1. **Read the change:** Fetch the PR head and base, record their SHAs, and
   extract changed files, symbols, permission names, API routes, event names,
   and configuration keys from the diff and discussion.
2. **Resolve known relationships:** Read `review-context.yaml` for the target
   repository. This supplies the related repository list and all direct
   Markdown links. Related repositories do not need to be in the review
   allowlist; the bot only reads them.
3. **Inspect related code:** Fetch each related repository at a recorded
   default-branch SHA. Search for identifiers and contracts touched by the PR,
   then read matching code, tests, and local guidance. Keep a short statement
   of each declared relationship even when no matching code is found.
4. **Read linked docs:** Fetch every configured `.md` file through GitHub.
   Record the resolved commit SHA and file URL. For large files, select the
   relevant sections for the review prompt while retaining the full file for
   follow-up searches.
5. **Recall lessons:** Search memory for the target repository and affected
   related repositories. Include only lessons with a source and a clear link
   to the current change; code and current docs take precedence when they
   conflict with a memory.
6. **Assemble the review context:** Pass the review skill a bounded bundle
   containing the PR diff, relationship summary, matching code excerpts,
   relevant doc sections, memory results, and source URLs with SHAs. A
   finding must cite the underlying code or document, not merely the
   relationship declaration or a memory.

For example, if an `insights-rbac` PR changes a permission identifier, the
builder searches `rbac-config` for that identifier and checks the HBI and
Kessel Inventory interfaces where the permission could be used. It includes
only verified matches and applicable Markdown guidance in the review context.
If one related repository cannot be read, the reviewer can continue with the
available evidence and report the missing source.

## Memory and review boundaries

- Before reviewing, search `codebase_pattern` and `review_feedback` memories
  for the current repository and affected related repositories. Use broader
  memories only when relevant.
- After a review, save task progress through the memory-server task tools.
  Store a reusable lesson only when code, docs, or human feedback supports it;
  include the source PR/MR URL and repository.
- The bot may post review comments. It does not approve, commit, push,
  create Jira work, or modify branches.
- Keep the review skill as the source of review criteria. The workflow owns
  discovery, context gathering, posting, deduplication, and learning.

The existing [custom-workflow guide](../dev-bot/docs/presets/custom-workflows.md)
describes workflow directories and the preflight contract. Review and PR-label
discovery now run through Rehor's registered `fabric-review-queue` and
`fabric-pr-label` preflights.

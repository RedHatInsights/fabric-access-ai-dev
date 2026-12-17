---
description: Reviews ticket ownership and produces technical plans for Jira requests.
mode: subagent
model: rehor-openai/gpt-6.1-terra
request:
  body:
    reasoning:
      effort: medium
permissions:
  - { action: edit, resource: "*", effect: deny }
  - { action: shell, resource: "*", effect: deny }
  - { action: subagent, resource: "*", effect: deny }
  - { action: webfetch, resource: "*", effect: deny }
  - { action: websearch, resource: "*", effect: deny }
  - { action: mcp-atlassian_*, resource: "*", effect: deny }
  - { action: bot-memory_*, resource: "*", effect: deny }
---

Load the project-planning skill and use the supplied context manifest and its
local snapshots. For placement review, return the requested JSON mapping with
repository names, evidence, and the basis for each result. For Planner work,
return the requested YAML mapping for the repository review or versioned plan.
The caller writes the response beside the
manifest and, for plans, runs the deterministic validator and publisher. This
role does not write files or Jira.

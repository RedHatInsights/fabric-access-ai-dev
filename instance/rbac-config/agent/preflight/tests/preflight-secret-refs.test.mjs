import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { discoverAgentProfiles } from "../../../../../dev-bot/packages/agent-dispatcher/dist/agent-profiles.js";
import { containsSecretTemplate } from "../../../../../dev-bot/packages/agent-dispatcher/dist/secret-rendering.js";
import { validateConfig, validateResolvedParams } from "../../../../../dev-bot/packages/preflights/dist/index.js";
import { createPopulatedRegistry } from "../../../../../dev-bot/packages/preflights/dist/preflights/index.js";

test("coordinator preflight declares current catalog settings without project secrets", async () => {
  const profiles = await discoverAgentProfiles(fileURLToPath(new URL("../../../../../", import.meta.url)));
  const coordinator = profiles.find((profile) => profile.name === "rbac-project-coordinator");
  const entry = coordinator.preflights.find((item) => item.id === "fabric-project-state");
  const catalog = JSON.parse(await readFile(new URL("../../../../../tests/fixtures/fabric-agent-catalog.json", import.meta.url), "utf8"));
  const coordinatorAgent = catalog.agents["rbac-project-coordinator"];
  const team = catalog.teams[coordinatorAgent.teams[0]];
  const implementation = catalog.agents["rbac-config"];
  assert.deepEqual(entry.with, {
    controlLabel: "dev-bot-coordinator",
    teamFieldId: "customfield_10001",
    implementationLabel: "hcc-ai-platform-accessmanagement",
    project: "RHCLOUD",
    includeBacklog: true,
    blocked_retry_minutes: 120,
    placement_required: true,
    repository_catalog: coordinator.sandboxEnv.AGENTS_CONFIG_PATH,
  });
  const localRepositories = JSON.parse(await readFile(
    new URL("../../../../rbac-project-coordinator/agent/project-repos.json", import.meta.url), "utf8",
  ));
  assert.deepEqual(localRepositories, {});
  assert.equal(containsSecretTemplate(entry.with), false);
  assert.equal(coordinator.sandboxEnv.FABRIC_JIRA_PROJECT, undefined);
  assert.equal(entry.with.controlLabel, coordinatorAgent.trigger.jira.labels[0]);
  assert.equal(entry.with.teamFieldId, team.jira_team_field_id);
  assert.equal(entry.with.project, team["jira-project"]);
  assert.equal(entry.with.implementationLabel, implementation.trigger.jira.labels[0]);
  const sprint = profiles.find((profile) => profile.name === "rbac-config").preflights.find((item) => item.id === "jira-sprint");
  assert.equal(sprint.with.label, implementation.trigger.jira.labels[0]);
  const review = profiles.find((profile) => profile.name === "rbac-config-review").preflights.find((item) => item.id === "fabric-review-queue");
  assert.equal(review.with.review_label, catalog.agents["rbac-config-review"].trigger.github.labels[0]);
  const registry = createPopulatedRegistry();
  assert.deepEqual(profiles.map(({ name }) => name), [
    "rbac-config", "rbac-config-konflux", "rbac-config-pr-label",
    "rbac-config-review", "rbac-project-coordinator",
  ]);
  for (const profile of profiles) {
    const config = validateConfig(profile.preflights, registry, {
      deferValue: containsSecretTemplate,
    });
    if (profile.name === "rbac-config-pr-label") {
      assert.ok(config.ok);
      const status = config.entries.find(({ id }) => id === "gh-pr-status");
      assert.equal(status.params.task_key_prefix, "pr-label:");
      assert.deepEqual(status.params.feedback_bot_authors, ["coderabbitai", "coderabbitai[bot]"]);
    }
    assert.equal(config.ok, true, `${profile.name}: ${JSON.stringify(config)}`);
  }
  assert.equal(validateResolvedParams(registry.get("fabric-project-state"), entry.with).ok, true);
});

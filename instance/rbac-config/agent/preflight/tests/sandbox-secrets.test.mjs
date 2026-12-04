import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { discoverAgentProfiles } from "../../../../../dev-bot/packages/agent-dispatcher/dist/agent-profiles.js";
import { renderSandboxEnvironment, scanSecretReferences } from "../../../../../dev-bot/packages/agent-dispatcher/dist/secret-rendering.js";

const SECRET_NAME = "fabric-access-rehor";
const BOT_ID_SECRET_NAME = "ai-dev-bot-config";
const reference = (key, name = SECRET_NAME) => "${{ secret('" + name + "', '" + key + "') }}";

// The exact per-profile sandbox.env maps. Every FABRIC_ name is a nonreserved
// alias the pinned dispatcher accepts where reserved BOT_ names are rejected;
// in the sandbox each delivery is required (helpers fail closed when missing).
const EXPECTED_SANDBOX = {
  "rbac-config": {
    SLACK_WEBHOOK_URL: reference("slack-webhook-url"),
  },
  "rbac-config-konflux": {},
  "rbac-config-pr-label": {
    SLACK_WEBHOOK_URL: reference("slack-webhook-url"),
    FABRIC_JIRA_PROJECT: "RHCLOUD",
  },
  "rbac-config-review": {
    AGENTS_CONFIG_PATH: reference("AGENTS_CONFIG_PATH"),
    FABRIC_JIRA_COMPONENT_ID_INSIGHTS_CHROME: reference("bot-jira-component-id-insights-chrome"),
  },
  "rbac-project-coordinator": {
    AGENTS_CONFIG_PATH: reference("AGENTS_CONFIG_PATH"),
    FABRIC_PLANNER_DOCS_BASE_URL: reference("BOT_PLANNER_DOCS_BASE_URL"),
    FABRIC_COORDINATOR_JIRA_BOT_ID: reference("BOT_COORDINATOR_JIRA_BOT_ID", BOT_ID_SECRET_NAME),
  },
};

// The catalog, review component and Slack keys supplied by App Interface.
const EXPECTED_KEYS = [
  "AGENTS_CONFIG_PATH",
  "BOT_COORDINATOR_JIRA_BOT_ID",
  "BOT_PLANNER_DOCS_BASE_URL",
  "bot-jira-component-id-insights-chrome",
  "slack-webhook-url",
].sort();
const EXPECTED_REFERENCES = [
  `${BOT_ID_SECRET_NAME}:BOT_COORDINATOR_JIRA_BOT_ID`,
  `${SECRET_NAME}:AGENTS_CONFIG_PATH`,
  `${SECRET_NAME}:BOT_PLANNER_DOCS_BASE_URL`,
  `${SECRET_NAME}:bot-jira-component-id-insights-chrome`,
  `${SECRET_NAME}:slack-webhook-url`,
].sort();

test("every profile declares its exact sandbox.env map over the remaining keys", async () => {
  const profiles = await discoverAgentProfiles(fileURLToPath(new URL("../../../../../", import.meta.url)));
  assert.equal(profiles.length, 5);
  const byName = new Map(profiles.map((profile) => [profile.name, profile]));
  assert.deepEqual([...byName.keys()].sort(), Object.keys(EXPECTED_SANDBOX).sort());
  const referenced = new Set();
  for (const [name, expected] of Object.entries(EXPECTED_SANDBOX)) {
    const profile = byName.get(name);
    assert.deepEqual(profile.sandboxEnv, expected, `sandbox.env map mismatch for ${name}`);
    for (const references of Object.values(profile.sandboxEnv).map((template) => scanSecretReferences(template))) {
      for (const item of references) {
        assert.ok([SECRET_NAME, BOT_ID_SECRET_NAME].includes(item.name), `unexpected Secret name in ${name}`);
        referenced.add(`${item.name}:${item.key}`);
      }
    }
  }
  assert.deepEqual([...referenced].sort(), EXPECTED_REFERENCES, "secret references must match the explicit map");
});

test("every reference renders from synthetic data and a missing component key fails the review render", async () => {
  const profiles = await discoverAgentProfiles(fileURLToPath(new URL("../../../../../", import.meta.url)));
  const synthetic = new Map(EXPECTED_KEYS.map((key) => [key, Buffer.from(`synthetic:${key}`)]));
  const reader = async (name) => {
    assert.ok([SECRET_NAME, BOT_ID_SECRET_NAME].includes(name));
    return synthetic;
  };
  for (const profile of profiles) {
    if (Object.keys(profile.sandboxEnv).length === 0) continue;
    const rendered = await renderSandboxEnvironment(profile.sandboxEnv, reader);
    assert.equal(Object.keys(rendered).length, Object.keys(profile.sandboxEnv).length);
    for (const [name, value] of Object.entries(rendered)) {
      const configured = profile.sandboxEnv[name];
      if (scanSecretReferences(configured).length) {
        assert.ok(value.startsWith("synthetic:"), `${profile.name}:${name} rendered unexpectedly`);
      } else {
        assert.equal(value, configured, `${profile.name}:${name} did not preserve its literal`);
      }
    }
  }
  // Review Jira project, Team and labels come from the catalog; only the
  // Chrome component ID remains a review sandbox delivery.
  const review = profiles.find((profile) => profile.name === "rbac-config-review");
  const withoutComponent = new Map(synthetic);
  withoutComponent.delete("bot-jira-component-id-insights-chrome");
  await assert.rejects(
    renderSandboxEnvironment(review.sandboxEnv, async () => withoutComponent),
    (error) => error.failure === "missing-key" && error.category === "configuration",
  );
  const withoutCatalog = new Map(synthetic);
  withoutCatalog.delete("AGENTS_CONFIG_PATH");
  for (const name of ["rbac-config-review", "rbac-project-coordinator"]) {
    const profile = profiles.find((item) => item.name === name);
    await assert.rejects(
      renderSandboxEnvironment(profile.sandboxEnv, async () => withoutCatalog),
      (error) => error.failure === "missing-key" && error.category === "configuration",
    );
  }
  const withoutPlannerDocs = new Map(synthetic);
  withoutPlannerDocs.delete("BOT_PLANNER_DOCS_BASE_URL");
  const coordinator = profiles.find((item) => item.name === "rbac-project-coordinator");
  await assert.rejects(
    renderSandboxEnvironment(coordinator.sandboxEnv, async () => withoutPlannerDocs),
    (error) => error.failure === "missing-key" && error.category === "configuration",
  );
});

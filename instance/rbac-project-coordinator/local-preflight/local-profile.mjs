import { discoverAgentProfiles } from "./packages/agent-dispatcher/dist/agent-profiles.js";

export async function discoverLocalProfiles(checkout) {
  const controlLabel = process.env.BOT_LABEL;
  if (!controlLabel || !/^[A-Za-z0-9:_-]+$/.test(controlLabel)) {
    throw new Error("Set LOCAL_COORDINATOR_LABEL to a valid Jira label");
  }

  const profiles = await discoverAgentProfiles(checkout);
  // Local scans run outside the deployment schedule and target a test label.
  return profiles.map(({ schedule, ...profile }) => ({
    ...profile,
    preflightEnv: { ...profile.preflightEnv, BOT_LABEL: controlLabel },
    preflights: profile.preflights?.map((entry) => {
      const id = typeof entry === "string" ? entry : entry.id;
      if (id !== "fabric-project-state") return entry;
      const params = typeof entry === "string" ? {} : entry.with;
      return { id, with: { ...params, controlLabel } };
    }),
  }));
}

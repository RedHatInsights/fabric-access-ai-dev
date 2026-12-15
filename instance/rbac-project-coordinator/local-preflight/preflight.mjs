import { loadInstanceRepos, runTsPreflight } from "./packages/agent-dispatcher/dist/preflight-engine-ts.js";
import { discoverLocalProfiles } from "./local-profile.mjs";

function requiredEnv(name) {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`Run ./run.sh to configure ${name}`);
  return value;
}

try {
  const proxyBaseUrl = requiredEnv("AGENT_DISPATCHER_SERVICE_GATEWAY_URL");
  const memory = { baseUrl: requiredEnv("BOT_MEMORY_URL"), token: requiredEnv("BOT_MEMORY_TOKEN") };
  const [profile] = await discoverLocalProfiles("/config");
  const entry = profile.preflights?.[0];
  if (profile.preflights?.length !== 1 || (typeof entry === "string" ? entry : entry?.id) !== "fabric-project-state") {
    throw new Error("Expected the coordinator profile to declare only fabric-project-state");
  }

  const result = await runTsPreflight({
    profile,
    wiring: {
      instanceId: profile.preflightEnv.BOT_INSTANCE_ID,
      instanceEnv: profile.preflightEnv,
      repos: await loadInstanceRepos(profile.instanceDir),
      proxyBaseUrl,
      memory,
    },
  });
  console.log(JSON.stringify(result, null, 2));
  if (result.action === "error") process.exitCode = 1;
} catch (error) {
  console.error(error.message);
  process.exitCode = 1;
}

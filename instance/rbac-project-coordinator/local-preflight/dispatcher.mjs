import { setTimeout as sleep } from "node:timers/promises";
import { SessionDispatcher } from "./packages/agent-dispatcher/dist/dispatch-sessions.js";
import { intervalMs, runDispatcherCycle } from "./packages/agent-dispatcher/dist/dispatcher-cycle.js";
import { buildInputEnvelope } from "./packages/agent-dispatcher/dist/input-envelope.js";
import { discoverLocalProfiles } from "./local-profile.mjs";

const checkoutPath = "/config";
const repositoryUrl = "https://github.com/RedHatInsights/fabric-access-ai-dev";
const coordinatorUrl = "http://coordinator:8082";
const headers = { Authorization: `Bearer ${process.env.BOT_MEMORY_TOKEN}` };
const dispatcher = new SessionDispatcher();
const stopping = new AbortController();
const { signal } = stopping;
for (const event of ["SIGINT", "SIGTERM"]) process.once(event, () => stopping.abort());

function log(event, fields = {}) {
  console.log(JSON.stringify({ time: new Date().toISOString(), event, ...fields }));
}

async function coordinatorBusy() {
  const response = await fetch(`${coordinatorUrl}/status`, {
    headers,
    signal: AbortSignal.any([signal, AbortSignal.timeout(5_000)]),
  });
  if (!response.ok) throw new Error("Coordinator status unavailable");
  const status = await response.json();
  if (typeof status?.busy !== "boolean") throw new Error("Invalid coordinator status");
  return status.busy;
}

async function launch(_profile, _agentId, _prompt, decision) {
  const input = buildInputEnvelope(decision);
  if (input.status !== "built" || signal.aborted) return "not-created";
  const { runId } = input.envelope;
  const url = `${coordinatorUrl}/run/${runId}`;
  let started = false;

  function acknowledgeStart() {
    if (started) return;
    started = true;
    decision.onSandboxProvisioned?.();
    log("coordinator.dispatch", { runId, status: "started" });
  }

  function complete(result) {
    if (result.started) acknowledgeStart();
    log("coordinator.dispatch", {
      runId, status: result.code === 0 ? "finished" : "failed", exitCode: result.code,
    });
    return started ? "gone" : "not-created";
  }

  try {
    const response = await fetch(url, {
      method: "POST",
      headers: { ...headers, "Content-Type": "application/json" },
      body: input.serialized,
      signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
    });
    if (response.status === 200) return complete(await response.json());
    if (response.status === 202) {
      if ((await response.json()).started) acknowledgeStart();
    } else if ([400, 401, 404, 409, 413, 503].includes(response.status)) {
      log("coordinator.dispatch", { runId, status: "rejected", httpStatus: response.status });
      return "not-created";
    }
  } catch {
    if (!signal.aborted) log("coordinator.dispatch", { runId, status: "checking" });
  }

  // Keep the reservation until the service confirms the run has ended.
  // Short status requests allow recovery after an admission or status connection drops.
  while (!signal.aborted) {
    try {
      const response = await fetch(url, {
        headers,
        signal: AbortSignal.any([signal, AbortSignal.timeout(15_000)]),
      });
      if (response.status === 200) return complete(await response.json());
      if (response.status === 202 && (await response.json()).started) acknowledgeStart();
      if (response.status === 404) {
        log("coordinator.dispatch", { runId, status: started ? "lost" : "not-created" });
        return started ? "gone" : "not-created";
      }
    } catch {
      // The run may still be active. Try to confirm its state again.
    }
    await sleep(5_000, undefined, { signal }).catch((error) => {
      if (error.name !== "AbortError") throw error;
    });
  }
  return "unknown";
}

const options = {
  repositoriesJson: JSON.stringify([repositoryUrl]),
  cacheRoot: "/tmp",
  env: { BOT_MEMORY_URL: process.env.BOT_MEMORY_URL },
  memoryCredential: async () => process.env.BOT_MEMORY_TOKEN,
  serviceGatewayUrl: new URL(process.env.AGENT_DISPATCHER_SERVICE_GATEWAY_URL),
  dependencies: {
    syncRepositories: async (_cacheRoot, [repository]) => [{ name: repository.name, path: checkoutPath, revision: "local" }],
    discoverProfiles: discoverLocalProfiles,
  },
  dispatcher,
  signal,
  launch,
};

log("dispatcher.started", { intervalMs, controlLabel: process.env.BOT_LABEL });
while (!signal.aborted) {
  let busy;
  try {
    busy = await coordinatorBusy();
  } catch {
    if (!signal.aborted) log("dispatcher.cycle", { status: "skipped", reason: "coordinator status unavailable" });
  }
  if (busy === true) {
    log("dispatcher.cycle", { status: "skipped", reason: "session in progress" });
  } else if (busy === false && !signal.aborted) {
    try {
      await runDispatcherCycle(options);
    } catch {
      log("dispatcher.cycle", { status: "failed" });
    }
  }
  await sleep(intervalMs, undefined, { signal }).catch((error) => {
    if (error.name !== "AbortError") throw error;
  });
}
log("dispatcher.stopped");

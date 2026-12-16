import { spawn } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, open, rm } from "node:fs/promises";
import { createServer } from "node:http";

const bearer = `Bearer ${process.env.LOCAL_DISPATCH_TOKEN}`;
const maxInputBytes = 1024 * 1024;
const runPath = /^\/run\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i;
// Coordinator workflow tools use the dispatcher's standard input path.
const input = "/tmp/rehor-input.json";
let activeRun;
let lastRun;
let child;
let stopping = false;

function log(event, fields = {}) {
  console.log(JSON.stringify({ time: new Date().toISOString(), event, ...fields }));
}

function reply(response, status, payload) {
  response.writeHead(status, { "Content-Type": "application/json" });
  response.end(JSON.stringify(payload));
}

const server = createServer(async (request, response) => {
  if (request.method === "GET" && request.url === "/health") return response.writeHead(200).end();
  if (request.method === "GET" && request.url === "/status") {
    if (request.headers.authorization !== bearer) return response.writeHead(401).end();
    if (stopping) return response.writeHead(503).end();
    return reply(response, 200, { busy: Boolean(activeRun) });
  }
  const runId = runPath.exec(request.url)?.[1];
  if (!runId || !["GET", "POST"].includes(request.method)) return response.writeHead(404).end();
  if (request.headers.authorization !== bearer) return response.writeHead(401).end();
  if (activeRun?.id === runId) return reply(response, 202, { started: activeRun.started });
  if (lastRun?.id === runId) return reply(response, 200, lastRun.result);
  if (activeRun) return response.writeHead(409).end();
  if (request.method === "GET") return response.writeHead(404).end();
  if (stopping) return response.writeHead(503).end();

  const size = Number(request.headers["content-length"]);
  if (!Number.isSafeInteger(size) || size <= 0 || size > maxInputBytes) {
    return response.writeHead(413).end();
  }
  const run = { id: runId, started: false };
  activeRun = run;
  let directory;
  let inputCreated = false;
  let outcome = { code: 1, signal: null };
  try {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    const body = Buffer.concat(chunks);
    if (JSON.parse(body.toString("utf8")).runId !== runId) return response.writeHead(400).end();
    if (stopping) return response.writeHead(503).end();
    directory = await mkdtemp("/tmp/coordinator-run-");
    const file = await open(input, "wx", 0o600);
    inputCreated = true;
    try {
      await file.writeFile(body);
    } finally {
      await file.close();
    }
    if (stopping) return response.writeHead(503).end();

    const { LOCAL_DISPATCH_TOKEN, ...env } = process.env;
    child = spawn("/opt/rehor/sandbox-bootstrap.py", [], {
      env: { ...env, REHOR_INPUT_SOURCE: "sandbox", REHOR_INPUT_FILE: input, REHOR_RUNTIME_PARENT: directory },
      stdio: ["ignore", "inherit", "inherit"],
    });
    const closed = new Promise((resolve) => child.once("close", (...result) => resolve(result)));
    await once(child, "spawn");
    run.started = true;
    log("coordinator.process", { runId, status: "started", pid: child.pid });
    reply(response, 202, { started: true });
    const [code, signal] = await closed;
    outcome = { code, signal };
    log("coordinator.process", { runId, status: "exited", code, signal });
  } catch (error) {
    log("coordinator.process", { runId, status: "failed", error: error.code ?? error.name });
    if (!response.headersSent) reply(response, 500, { started: false });
  } finally {
    child = undefined;
    const paths = [inputCreated ? input : undefined, directory].filter(Boolean);
    for (const path of paths) await rm(path, { recursive: true, force: true })
      .catch(() => log("coordinator.cleanup", { status: "failed" }));
    lastRun = { id: runId, result: { started: run.started, ...outcome } };
    activeRun = undefined;
  }
});

for (const event of ["SIGINT", "SIGTERM"]) {
  process.once(event, () => {
    stopping = true;
    server.close();
    child?.kill("SIGTERM");
  });
}
server.listen(8082, "0.0.0.0", () => log("coordinator.ready"));

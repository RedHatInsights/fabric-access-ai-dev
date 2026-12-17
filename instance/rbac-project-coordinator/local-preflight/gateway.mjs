import { createServer } from "node:http";
import { readFile } from "node:fs/promises";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";

const bearer = `Bearer ${process.env.BOT_MEMORY_TOKEN}`;
const jiraAuth = Buffer.from(`${process.env.JIRA_USERNAME}:${process.env.JIRA_API_TOKEN}`).toString("base64");
const jira = { base: process.env.JIRA_URL, authorization: `Basic ${jiraAuth}` };
const github = { base: process.env.GITHUB_API_URL, authorization: `Bearer ${process.env.GH_TOKEN}` };
const memory = { base: "http://memory-server:8080" };
const catalogRoute = "/gitlab/api/v4/projects/project-kessel%2Fddr-context/repository/files/dev-bots%2Fshared-agents.yaml";

const routes = [
  { method: "POST", path: /^\/jira\/rest\/api\/3\/search\/jql$/, prefix: "/jira", upstream: jira },
  { method: "GET", path: /^\/jira\/rest\/api\/2\/(myself|issue\/[\w-]+(\/comment)?)$/, prefix: "/jira", upstream: jira },
  { method: "GET", path: /^\/github\/repos\/[\w.-]+\/[\w.-]+\/pulls$/, prefix: "/github", upstream: github },
  { method: "GET", path: /^\/memory\/api\/tasks$/, prefix: "/memory", upstream: memory },
  { method: "POST", path: /^\/memory\/mcp$/, prefix: "/memory", upstream: memory },
  { method: "DELETE", path: /^\/memory\/mcp$/, prefix: "/memory", upstream: memory },
];
const requestHeaders = ["accept", "content-type", "mcp-protocol-version", "mcp-session-id"];
const responseHeaders = ["content-type", "mcp-session-id", "retry-after"];

createServer(async (request, response) => {
  if (request.method === "GET" && request.url === "/health") {
    response.writeHead(200).end();
    return;
  }
  if (request.headers.authorization !== bearer) {
    response.writeHead(401).end();
    return;
  }

  const controller = new AbortController();
  response.once("close", () => controller.abort());
  try {
    const { pathname, search } = new URL(request.url, "http://services-gateway");
    if (request.method === "GET" && pathname === catalogRoute && search === "?ref=main") {
      const catalog = await readFile("/local/shared-agents.yaml");
      response.writeHead(200, { "content-type": "application/json" }).end(
        JSON.stringify({ encoding: "base64", content: catalog.toString("base64") }),
      );
      return;
    }
    const route = routes.find(({ method, path }) => method === request.method && path.test(pathname));
    if (!route) {
      response.writeHead(404).end();
      return;
    }
    const url = new URL(route.upstream.base);
    url.pathname = url.pathname.replace(/\/$/, "") + pathname.slice(route.prefix.length);
    url.search = search;
    const headers = new Headers();
    for (const name of requestHeaders) {
      if (request.headers[name]) headers.set(name, request.headers[name]);
    }
    if (route.upstream.authorization) headers.set("authorization", route.upstream.authorization);

    const upstream = await fetch(url, {
      method: request.method,
      headers,
      ...(request.method === "POST" ? { body: request, duplex: "half" } : {}),
      redirect: "error",
      signal: controller.signal,
    });
    for (const name of responseHeaders) {
      const value = upstream.headers.get(name);
      if (value) response.setHeader(name, value);
    }
    response.writeHead(upstream.status);
    if (upstream.body) await pipeline(Readable.fromWeb(upstream.body), response);
    else response.end();
  } catch {
    if (!response.headersSent) response.writeHead(502).end();
    else response.destroy();
  }
}).listen(8080, "0.0.0.0");

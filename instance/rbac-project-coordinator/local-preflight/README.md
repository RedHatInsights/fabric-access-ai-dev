# Local dispatcher and coordinator

## Run

On macOS, check that the Podman machine is running and a Compose provider is available.

```sh
podman machine list
podman compose version
```

If the machine is stopped, run `podman machine start`. Make sure `openssl` and `locauthn` are on your `PATH` and the credential contexts below are configured.

```sh
./instance/rbac-project-coordinator/local-preflight/run.sh
```

Both modes use `python3` and your Mac's GitLab SSH credentials to fetch `dev-bots/shared-agents.yaml` from `main` at startup. Preflight reads the same catalog copy as the Coordinator. It supplies repository upstreams and Jira implementation routes. Set `AGENTS_CONFIG_PATH` in your shell to use a different GitLab file URL. [Shared agent catalog](https://gitlab.cee.redhat.com/project-kessel/ddr-context/-/blob/main/dev-bots/shared-agents.yaml)

The runner builds the Rehor dispatcher, coordinator, runtime proxy, and Bot Memory from `~/Projects/rehor` by default. If that checkout has local preflight edits, the runner uses a clean linked worktree with the current implementation when one is available; otherwise set `REHOR_CHECKOUT` to a clean current checkout. An explicit `REHOR_CHECKOUT` always takes precedence. The dispatcher reads the live coordinator profile from `rbac-ai-dev`. It checks immediately and every 30 seconds. It runs preflight only when the coordinator service confirms it is idle and launches one coordinator run on `start`. The dispatcher skips preflight while a run is active, including after a dispatcher restart, or while the service status is unavailable. Local scans run outside the profile's deployed schedule. Press Ctrl+C to stop the stack.

For a separate Rehor checkout, select it explicitly:

```sh
REHOR_CHECKOUT=/path/to/rehor ./instance/rbac-project-coordinator/local-preflight/run.sh
```

Add `dev-bot-coordinator-test` to your test control ticket. Both local modes select that label by default. Set `LOCAL_COORDINATOR_LABEL` to use another test label. The coordinator applies the same label to its workspace copy of the shared catalog. For planner tests, use the normal state labels on the control ticket, such as `dev-bot-coordinator:needs-plan`.

Local preflight skips paused and archived Jira tasks, including their outstanding plan or placement requests. Closing a tracked Jira control ticket routes an archive action to the bundled Coordinator, including for a paused task. With placement enabled, preflight also skips an unchanged control ticket once its snapshot is saved, even if the ticket has no state label. Skipped scans still run on the 30-second schedule.

While a control waits for placement or its first plan, preflight launches the coordinator only for unanswered human feedback or a pending planning or placement request. A launched request with no result is retried after the profile's `blocked_retry_minutes` interval, which defaults to 120 minutes for this profile. New human input can wake a pending plan sooner. The 30-second poll logs `decision: skip` during idle cycles and makes no model call.

## Credentials

The runner loads these values through `locauthn` when you invoke it.

| Setting | `locauthn` context | Required access |
| --- | --- | --- |
| `JIRA_USERNAME` | `tokens:JIRA_USER_REHOR` | Rehor bot's Jira Cloud account email. |
| `JIRA_API_TOKEN` | `tokens:JIRA_API_TOKEN_REHOR` | Read the Jira project, issues, and comments. Coordinator actions need permission to update issues and post comments. |
| `JIRA_URL` | `tokens:JIRA_URL` | Jira Cloud base URL. |
| `GH_TOKEN` | `tokens:GITHUB_TOKEN_REHOR` | Read repositories, documentation, and pull requests. PR comment actions need permission to post comments. |
| `OPENAI_API_KEY` | `tokens:OPENAI_API_KEY` | Access to the profile's `gpt-6-luna` model. Used in dispatcher mode. |
| `GITLAB_TOKEN` | `tokens:GITLAB_TOKEN_DDR` | Read private GitLab repositories and planner documents. Used in dispatcher mode. |
| `GL_USERNAME` | `tokens:GITLAB_USERNAME` | GitLab account that owns the token. Used in dispatcher mode. |

Use the coordinator's Jira account if you want `/myself` to identify the same bot account that wrote existing coordinator comments. The local gateway supplies the Jira and GitHub credentials. `GITHUB_API_URL` defaults to `https://api.github.com` and can be overridden in `.env`.

The runtime proxy uses the GitLab credentials for private repositories and planner documents. Set `FABRIC_PLANNER_DOCS_BASE_URL` when the project declares relative Git document paths. The full coordinator can make changes in Jira and post PR comments using its Jira and GitHub credentials.

## Logs

The terminal streams build logs, dispatcher decisions, and coordinator output. The same output is saved to a `coordinator-*.log` file next to `run.sh`. The runner prints its full path at startup. The dispatcher emits `preflight.run` and `preflight.cycle` records. `coordinator.dispatch` logs the handoff and exit status, and the Compose `coordinator` service prints the runner logs. The dispatcher checks run status until the coordinator finishes and cleans up, including after a temporary connection failure. The log file remains after Ctrl+C and container cleanup.

## Run one preflight

```sh
./instance/rbac-project-coordinator/local-preflight/run.sh preflight
```

This mode uses the Jira and GitHub settings above. It runs `fabric-project-state` once and prints the JSON decision and any preflight payload to stdout.

| `action` | Meaning | Exit status |
| --- | --- | --- |
| `start` | The preflight found actionable work and returned a payload. | `0` |
| `skip` | The preflight found no changed coordinator tickets to process. | `0` |
| `error` | The preflight failed. Read `transcript` for the reason. | `1` |

## Local Bot Memory

Open [the Rehor dashboard](http://127.0.0.1:18080/) while dispatcher mode is running. It shows the local Bot Memory data and recorded coordinator runs. Set `BOT_MEMORY_DASHBOARD_PORT` in your shell if port `18080` is in use. The runner prints the dashboard URL at startup.

While the stack is running, the dispatcher uses `http://services-gateway:8080/memory/mcp` inside Compose. The gateway checks the generated `BOT_MEMORY_TOKEN` and forwards requests to `http://memory-server:8080/mcp`, which the coordinator uses directly. The local database starts empty and persists in the `rbac-coordinator-preflight_memory-data` volume.

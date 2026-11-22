# Project services and visual previews

`bin/ltc-services` manages one set of services per LetThemCook registry. It reads
project, workspace member, task and run IDs from that registry. Desired state,
the last healthy branch deployment and status observations are in
`DATABASE.services.sqlite3`. The private `DATABASE.services/` directory holds
the manager lock, deploy checkouts and service logs. Use one registry and one
manager for a given set of endpoints.

## Service profile

Keep the profile with operator-controlled configuration and pass its path when
registering a service. The manager stores the supplied profile with the request.
Use a trusted command that stays in the foreground, keeps its descendants in its
process group and binds its HTTP server to the supplied IPv4 loopback address and
port. The backend runs in the task worktree for a preview, or in a detached local
clone at the requested revision for a branch service.

```json
{
  "argv": ["/usr/bin/python3", "-m", "http.server", "{port}", "--bind", "{host}", "--directory", "dist"],
  "port": 23104,
  "health": "/",
  "fonts": ["/assets/project.woff2"],
  "startup_seconds": 10
}
```

The example expects the checkout to have a ready `dist` directory. Supply the
command as an argument array. `{host}` expands to `127.0.0.1` and `{port}`
expands to a private backend port. The command also receives `HOST`, `PORT` and
`LTC_SERVICE_REVISION`. The profile's `port` is the stable loopback address used
by clients. There is no dependency installation or Git fetch in the manager.
Prepare any separately authorized build and dependencies through the project's
approved workflow. A branch snapshot includes tracked files at the exact commit.
For development servers such as Vite, use strict port mode and configure the
approved preview hostname and any required HMR settings in the project profile.

Readiness requires an owned loopback listener and HTTP 200 for the root page,
the health URL and every listed font. List the fonts referenced by the page.
The probe checks HTTP status and recognizes WOFF, WOFF2, OpenType and TrueType
headers, so an HTML fallback fails even if it returns 200. Browser rendering
and full font decoding remain part of visual acceptance.

## Operator commands

Use the same absolute registry path for each command. The project ID and task
ID come from `ltc-db`. The run ID comes from the verified Cook receipt.

```sh
bin/ltc-services --db "$registry" preview PROJECT_ID TASK_ID RUN_ID --profile preview.json
bin/ltc-services --db "$registry" deploy PROJECT_ID main INTEGRATED_COMMIT --profile main.json
bin/ltc-services --db "$registry" status
bin/ltc-services --db "$registry" run
bin/ltc-services --db "$registry" stop task:PROJECT_ID:TASK_ID
```

Queue `preview` only once the Chef has classified the task as visual and
approved its intended reviewers. Preview profiles require `tailnet`, the exact
name from Tailscale's `CurrentTailnet.Name`, and `https_port`, a dedicated,
distinct nonprivileged port. The preview uses only the run's verified worktree
while its task is open. The observation records the Git revision and dirty
state at start, plus the current worktree HEAD and dirty state. Requeue with
`--retry` after a correction to reset the retry budget. To restart a live
preview with the same profile, withdraw it, wait for `stopped`, and queue it
again.

A branch key is `branch:PROJECT_ID:MEMBER_ID:BRANCH` with member ID `0` for a
single-repository project. Use `--member NAME` with a workspace. `deploy` verifies
that its full commit ID matches the named local branch before queueing. Probes
run against a new backend while the current one serves on the same endpoint.
After the new backend passes, new connections go to it and existing streams
are closed for reconnect. If the new deployment fails, the previous healthy
revision stays on the endpoint and its revision stays recorded for restart.
`--retry` explicitly retries a rejected deployment. Change a branch
service's stable port by withdrawing the service first.

## Tailnet access

Establish ACLs or grants restricting the node and dedicated HTTPS port to the
intended reviewers before registering a preview. HTTPS and MagicDNS must
already be available to the node. On an eligible node the manager uses a
foreground [Tailscale Serve session](https://tailscale.com/docs/reference/examples/serve).
It reads the raw Serve configuration through the local CLI to detect existing
foreground routes, background routes and Funnel ports. It verifies the
expected session, destination, private HTTPS state and HTTP 200 through the
HTTPS endpoint before publishing the URL. If the CLI, daemon, approved tailnet,
config inspection or HTTPS checks are unavailable, status shows the cause and
withholds the review URL. Use the local URL on the Mac for diagnosis. The CLI
can be selected with `run --tailscale /absolute/path/to/tailscale`.

Withdrawals first disable forwarding and then terminate the manager's
foreground Serve subprocess. Tailscale releases the associated session.
The manager leaves existing routes alone. It relies on the daemon's
foreground listener conflict checks to reject concurrent route claims.
Before sharing on a newly configured tailnet, use a second approved device
to check the page and fonts and a device outside the approved audience to
check that the route is inaccessible. The manager's host-side probe cannot
verify audience policy.

## Login and recovery

Generate a per-registry LaunchAgent from the stable, accepted LetThemCook
checkout, with the Python, Git, lsof and Tailscale CLI available on the agent's
PATH. The generator writes the plist to stdout. Installation and bootstrapping
are separate operator actions in the logged-in user's GUI domain.

```sh
bin/ltc-services --db "$registry" launch-agent > /path/to/reviewed-service-agent.plist
```

The agent runs at login and keeps one foreground manager alive. The manager
takes an exclusive registry lock. Each server group and Serve session is tied
to a private pipe that closes on manager exit. The group keeper holds the lock
until that group has been stopped. On restart, the manager revalidates
registered worktrees and the branch source, restarts the last healthy branch
revision first, and reconciles enabled requests. It waits for the approved
Tailnet before recreating routes. The registered source must still contain the
commit object of the last healthy deploy. The project manager owns only these HTTP
services. Herdr, Boss and Chef login recovery call it independently.
This design targets recovery after login and leaves system boot and FileVault
unlock behavior to the host.

## Integration contract

- **Onboarding** can check `git`, `lsof`, Python and optional Tailscale and
  deliver the reviewed profiles and LaunchAgent to the operator. Only explicit
  visual preview registration can request Serve.
- **Chef workflow** queues the visual preview using the assigned registry, task
  and verified run. It shares the ready HTTPS `url` after reviewer access is
  confirmed. On acceptance, queue `stop task:PROJECT_ID:TASK_ID` before removing
  the worktree. Moving a task to `done` or `cancelled` also withdraws the preview.
- **Integration** calls `deploy` after the authorized local branch update
  succeeds, passing its exact full commit and configured branch-service
  profile. Preview and branch service keys are independent. Integration
  callers can safely replay the same request.
- **Cleanup** waits for a fresh `stopped` observation for any registered preview
  of the worktree before removing it. A withdrawn request awaiting
  reconciliation is `stopping`. A service that never registered has no row.
- **Whatsup** consumes `ltc-services --db DATABASE status` as JSON. Join task
  records on integer `project` and `task` and branch records on `project`,
  `member` and `branch`. Display the verified `url`, active `revision`,
  `target_revision`, `state`, `problem` and `observed_at` (Unix seconds).
  `degraded` can have a healthy old URL. `local_only` has only a diagnostic
  `local_url`. Pending, stopping, stopped and unavailable records have no
  review URL. Service observations older than 30 seconds are suppressed for
  live links.
These are call points for the lifecycle and status callers. This manager can
be exercised in an isolated registry without enabling those callers.

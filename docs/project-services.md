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
name from Tailscale's `CurrentTailnet.Name`, plus a dedicated nonprivileged
`https_port` or an explicit `http_port`. Each Tailnet port must be distinct
from the local endpoint and from the other Tailnet port. The preview uses
only the run's verified worktree while its task is open. The observation records the Git revision and dirty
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

Establish ACLs or grants restricting the node and dedicated port to the
intended reviewers before registering a preview. MagicDNS must be available.
HTTPS remains preferred when a profile supplies `https_port` and this node
can obtain a certificate. Enabling HTTPS and issuing a certificate are
operator actions. The manager uses a foreground
[Tailscale Serve session](https://tailscale.com/docs/features/tailscale-serve).
It reads the raw Serve configuration and refuses a port already held by a
foreground route, background route or Funnel. It verifies the exact
foreground session, transport and destination and checks that the endpoint
responds before reporting a URL. It only starts Serve in the foreground, and
never invokes Funnel or a global route command.

For a guarded HTTP preview, the Chef verifies the exact Tailscale login of
each intended reviewer and explicitly records those logins in the preview
profile. These fields supplement the ordinary server fields:

```json
{
  "tailnet": "approved-tailnet",
  "http_port": 23105,
  "reviewer_logins": ["reviewer@example.com"]
}
```

Add a separate `https_port` for preferred HTTPS when available. Setting
`http_port` authorizes HTTP if HTTPS is absent or the node lacks certificate
eligibility. A failed HTTPS connection or port conflict does not downgrade
automatically. Legacy HTTPS-only profiles continue relying on their Tailnet
grants. A profile with `reviewer_logins` enforces the same allowlist over
either transport.

Guarded routes require native Tailscale tunnel mode. The HTTP reachability
probe connects to the node's Tailscale address with the exact MagicDNS
authority. Serve strips request-supplied identity headers and sets the
authenticated `Tailscale-User-Login`; the loopback gateway requires that
exact login, the expected authority, and the private route's upstream path.
Requests without identity and from tagged nodes are denied. The gateway
withholds cookies and credentials from the upstream app, rejects cross-origin
browser traffic and restricts the preview to GET and HEAD. Use the exact
reported MagicDNS URL. [Serve identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers)

HTTP traffic between Tailnet devices is encrypted by the tunnel. Browsers
still see HTTP, so HTTPS-only browser features are unavailable. The
guarded preview supports read-only pages and assets, including font downloads.
Use a trusted app whose GET and HEAD endpoints are safe to invoke.
The default guard permits only GET and HEAD on both HTTP and HTTPS.
A separately opted-in interactive profile can exercise same-origin forms and
WebSockets with disposable data. [Tailscale HTTPS and browser behavior](https://tailscale.com/docs/how-to/set-up-https-certificates)

The host-side probe can confirm it reached the protected gateway without
being a listed reviewer. Before sharing, have a reviewer on an approved
user-owned Tailnet device confirm the exact URL, page and font responses.
Check that a different account gets a refusal at the gateway or is blocked
by the port grant. On an unavailable daemon, mismatched tailnet, port or
readiness failure the status reports the cause and leaves only the on-host URL.
You can select the CLI with `run --tailscale /absolute/path/to/tailscale`.

Withdrawals first disable forwarding and then terminate the manager's
foreground Serve subprocess. Tailscale releases the associated session.
The manager relies on the daemon's foreground listener conflict checks to
reject concurrent route claims. The manager's host-side probe cannot verify
the full audience policy.

## Registry board over Tailnet

The manager can serve a read-only board for one explicit registry. The index,
project list and ticket details include **all projects in that registry**. Use
this only when every listed reviewer may read the entire registry. Establish
Tailnet access rules for the chosen port and intended reviewers before queuing.

Use a dedicated, unused loopback port and different Tailnet ports. The manager
does not adopt an existing `ltc-tasks` listener. Choosing a different local port
keeps the existing local board available. This example explicitly permits HTTP
over the Tailnet tunnel. Include a distinct `https_port` to prefer HTTPS.

```json
{
  "port": 22098,
  "tailnet": "approved-tailnet",
  "http_port": 23106,
  "reviewer_logins": ["reviewer@example.com"]
}
```

```sh
bin/ltc-services --db "$registry" board --profile board-tailnet.json
bin/ltc-services --db "$registry" status
bin/ltc-services --db "$registry" stop board
```

Run the existing service manager for the same registry, either in the foreground
or through its installed user LaunchAgent. The `board` command queues desired
state. It does not install or restart the manager. The manager verifies the
registry's identity, owned loopback process and health response before starting
Serve. It restores the board and its private foreground route after restart.
The route requires the exact MagicDNS authority and an authenticated, listed
Tailnet login. It forwards GET and HEAD to the loopback Host expected by the
board and keeps the local health endpoint private. An occupied port, changed
registry, or missing or unverified Tailnet leaves the Tailnet URL unpublished.
A deliberate registry replacement requires re-queuing after verifying the new
registry. Use `--retry` to reset the retry budget after resolving a failure.

Check the URL in `status` from an approved second device and confirm that an
unapproved account is denied. Stopping the board withdraws only its managed
route and process. The existing local board remains available on its port.

## Registry usage dashboard over Tailnet

The same manager can restore a separate Usage dashboard and private
foreground Serve route after restart. The dashboard reads this host's
aggregate usage and uses the selected registry for attribution. Set
`reviewer_logins` to a list containing only the exact login of the current
Tailscale user. Restrict the dedicated Tailnet port to that account in the
Tailnet policy. Use an unused loopback port so the existing local dashboard
can keep its listener.

```json
{
  "port": 30170,
  "tailnet": "approved-tailnet",
  "http_port": 23107,
  "reviewer_logins": ["owner@example.com"]
}
```

Include a distinct `https_port` to prefer HTTPS when the node can issue a
certificate. Specifying `http_port` opts into HTTP over the encrypted
Tailnet tunnel. After approval, use the stable LetThemCook checkout and
the existing manager for this registry.

```sh
bin/ltc-services --db "$registry" usage --profile usage-tailnet.json
bin/ltc-services --db "$registry" status
bin/ltc-services --db "$registry" stop usage
```

The `usage` observation shows the private URL once the route passes
verification. If only loopback is available, it shows `local_url` and the
route failure. Re-queue after verifying a deliberate registry replacement.
Use `--retry` after resolving a failure that exhausted the retry budget.

For live verification, open the status URL on a second device signed in
to the approved account. Confirm the dashboard loads, the usage API and
font return HTTP 200, and the same URL fails with Tailscale disconnected
or from an already available unapproved account. Confirm Whatsup shows
the private link, the board still responds on its original URL, and the
dashboard URL works again after an approved manager restart.

## Login and recovery

On macOS, normal root setup and project onboarding from the stable LetThemCook
checkout reconcile two per-registry LaunchAgents for the signed-in user.

```sh
bin/ltc-onboard --db "$registry" root --harness codex
bin/ltc-login --db "$registry" status
```

The service job (also available separately through
`ltc-services launch-agent`) starts the foreground manager at login.
The manager takes an exclusive registry lock, verifies prior ownership,
and restores desired state without creating duplicate services. The branch
server restores its last healthy revision while the commit object remains
available. A still-eligible preview is restored after the approved Tailnet
is available. Tailscale configuration and access policy remain under the
operator's control.

The Chef job opens the installed Herdr app when needed, once per Mac boot,
then reconciles its local Spaces. It uses the existing guarded launcher
for the Boss and project Chefs. A matching existing tab is preserved.
A missing Chef is resumed only in the project's pinned local Space, using
the canonical registered checkout. The native hook must have recorded
the exact session through a matching policy receipt, and Herdr must confirm
the prior terminal is absent. A different or missing saved Space folder
appears as a warning in `ltc-login status`. New Chef terminals receive the
registered checkout explicitly. A repeated or uncertain launch attempt is held for
inspection during that boot. Use `--herdr-bundle /path/to/Herdr.app` if the
app cannot be located from the installed CLI.

An existing or loaded job with a conflicting definition causes a refusal.
A subsequent onboarding shell may have a different PATH. The job retains
its previously installed PATH. An interrupted installation can be repeated,
and onboarding reports a blocked job while preserving the project and Chef. Check the per-project
diagnostics from `ltc-login status` and the service statuses from
`ltc-services status`. LaunchAgent installation applies after graphical
login. It cannot unlock FileVault, reopen a missing or remote Space,
repair a restored shell tab, or complete native provider sign-in and
workspace trust. Older Chef conversations need a verified native hook
event or a manual resume through the existing policy. A restored native
terminal still needs to bind its watcher through the normal Chef flow. For
an already verified and bound Chef, each tick also recovers a missing project
watcher and records its result in `ltc-login status`. This uses the existing
Chef job. See [mail recovery and supported wake states](message-broker.md#sygnał-i-wybudzanie).
[Apple LaunchAgents](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)

## Integration contract

- **Onboarding** can check `git`, `lsof`, Python and optional Tailscale and
  deliver the reviewed profiles and LaunchAgent to the operator. Only explicit
  visual preview registration can request Serve.
- **Chef workflow** queues the visual preview using the assigned registry, task
  and verified run. It shares the ready Tailnet `url` after reviewer access is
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

## Normal workflow adapters

The base supervisor and guarded HTTP are on local main in `4a77ded`.
The adapters use onboarding #99, the accepted finalization receipt from #101,
the Chef action boundary in #103, and the Whatsup view from #98. The Usage
footer from #97/#100 keeps its existing source.

1. **Onboard.** The operator can opt a single-repository project in with
   `ltc-onboard add/create --branch-service-profile PROFILE --service-branch main`
   alongside the normal onboarding arguments. For an existing project or
   workspace member, use
   `ltc-services configure-branch PROJECT_ID BRANCH --profile PROFILE [--member NAME]`.
   Supply a trusted, operator-reviewed command. Profiles are copied into
   the private service registry. Registration prepares the branch for its
   next accepted integration. Normal macOS onboarding installs or verifies
   the jobs for login recovery. Preflight reports optional local and
   Tailnet capability without starting services.
2. **Review and integrate.** Register the assigned visual worktree with
   `ltc-services preview`. When `ltc-cook-control finalize` verifies the
   approved integration, it queues the exact resulting branch commit if a
   matching opt-in profile exists. The enqueue is idempotent on a retry.
   An already advanced target is handled by its newer verified integration.
3. **Withdraw and clean up.** Finalization asks the manager to withdraw the
   task preview and reports pending until the current generation is recorded
   as stopped. Retry finalization with the original accepted commit IDs.
   Manual and weekly cleanup check the same stop receipt before removing
   the worktree. Preview registration and reconciliation use the same task
   lock as removal. A registered preview on another run of the same task
   also blocks removal until withdrawal is confirmed.
4. **Read status.** Both forms of Whatsup consume the current project
   service observations. The live task preview is scoped to the latest
   registered run on an open task. Branch status shows the serving and
   requested revisions. Links expire when their observations go stale.
   Cook report URLs, Lavish, the board and Usage are rendered independently.

The isolated tests cover the operator onboarding profile, an exact Git
integration that queues a branch backend, withdrawal through the real manager
before finalization, manual cleanup refusal, and normal Whatsup JSON and
text with project-scoped and stale observations. Before enabling the workflow
on a real project, approve its profile, login agent and Tailnet port grants.
Live approval still requires the reviewer-device checks described above.

### Interactive Tailnet preview

Use this opt-in only with a trusted preview backend running on disposable data
without production accounts or credentials. Verify the reviewers' exact
Tailscale logins and establish port grants before starting the preview. Add an
`interactive` block to the guarded profile on a dedicated port:

```json
{
  "http_port": 23105,
  "reviewer_logins": ["reviewer@example.com"],
  "interactive": {
    "allow_http": true,
    "form_paths": ["/feedback"],
    "websocket_paths": {"/events": "preview-v1"}
  }
}
```

Also supply `tailnet` and the ordinary backend fields. An optional
`https_port` lets the manager prefer HTTPS/WSS if a trusted certificate is
available. `allow_http` explicitly opts this preview into HTTP and `ws://`
inside the encrypted Tailnet when HTTPS is unavailable. The URL remains
HTTP to the browser. Whatsup and the JSON status expose the certificate
limitation when HTTP is selected. Browsers or app features requiring a secure
origin may still require HTTPS. HTTPS-only interactive profiles stay
local-only if the node cannot obtain a certificate.
[Tailscale HTTPS and browser behavior](https://tailscale.com/docs/how-to/set-up-https-certificates)

- **Forms.** The gateway accepts bounded URL-encoded POST only on literal
  listed paths. The request needs the exact browser Origin and a
  reviewer-bound CSRF token. Same-origin JavaScript obtains the token from
  `GET /.well-known/ltc-preview-csrf` and sends it as
  `X-LTC-Preview-CSRF` on submit. A plain form needs a small submit handler
  to set that header. Preserve the app's validation and authorization before
  writes. The gateway withholds cookies, authorization headers and the
  gateway token from the backend. Cross-origin redirects are refused in
  interactive profiles. Forms that require cookies, credentials, file uploads
  or JSON bodies remain outside this mode.
- **WebSocket.** The gateway verifies the reviewer, exact Origin, literal
  upgrade path and the configured subprotocol before it opens the backend
  connection. Use `null` for a path with no subprotocol. It validates the
  backend's 101 handshake and relays a bounded stream. The app remains
  responsible for parsing frames, authorizing messages, and enforcing
  application-specific message limits. Connections are limited per reviewer,
  idle time and total lifetime. Withdrawal closes both sides and waits for
  active streams to drain before recording the stop receipt. URL queries,
  WebSocket extensions, and HMR setups that rely on query tokens are outside
  this mode. [OWASP WebSocket security](https://cheatsheetseries.owasp.org/cheatsheets/WebSocket_Security_Cheat_Sheet.html)

An example same-origin form handler sends only synthetic data:

```js
const auth = await fetch("/.well-known/ltc-preview-csrf", { credentials: "omit" });
if (!auth.ok) throw new Error("Preview reviewer verification failed");
const { token } = await auth.json();
const result = await fetch("/feedback", {
  method: "POST",
  credentials: "omit",
  headers: { "X-LTC-Preview-CSRF": token },
  body: new URLSearchParams({ message: "Synthetic preview feedback" })
});
if (!result.ok) throw new Error("Preview form submission failed");
```

For live acceptance, use an approved second Tailnet device to check the page,
fonts, one allowed form submission and a WebSocket reconnect. Confirm a
different account is denied and that withdrawing the preview disconnects an
active socket before cleanup. Isolated tests exercise the gateway and
simulated Serve path. A live review still depends on approved port grants,
reviewer access and actual browser support for the selected origin.

### When HTTPS is unavailable

Use a guarded `http_port` when the named audience and read-only preview
requirements permit it. Otherwise the service stays `local_only`, bound to
`127.0.0.1` on the Mac, with `local_url` available for on-host review. If the
reviewer already has an authorized SSH connection to the Mac over the Tailnet and forwarding is permitted, they may open a
temporary tunnel from their own device without changing any Serve routes:

```sh
ssh -N -o ExitOnForwardFailure=yes -L 127.0.0.1:REVIEW_PORT:127.0.0.1:PREVIEW_PORT SSH_TARGET
```

Use the review device's `http://127.0.0.1:REVIEW_PORT/` while that session stays
connected. This requires preexisting individual SSH access and works per
reviewer. It does not provide a shared HTTPS URL or reproduce HTTPS-origin
behavior. Check the page and fonts from the review device. Keep the manager
local-only when SSH is unavailable. Enabling Tailscale HTTPS is a separate
operator decision and issuance publishes the node's DNS name in Certificate
Transparency logs. [Tailscale HTTPS configuration](https://tailscale.com/docs/how-to/set-up-https-certificates)

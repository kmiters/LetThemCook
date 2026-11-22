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
The current guard permits only GET and HEAD on both HTTP and HTTPS.
The interactive follow-up covers same-origin forms, app sessions and
WebSocket/HMR. Review those features on the host until that profile is
available. [Tailscale HTTPS and browser behavior](https://tailscale.com/docs/how-to/set-up-https-certificates)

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

## Rollout into the normal workflow

Integrate the supervisor and guarded HTTP commits into local main after the
Chef signals authorization and the accepted #101 and #103 changes are on
main. Then apply each integration against the accepted owner command.
Onboarding #99 and Whatsup #98 are already on main. The Usage changes from
#97 and #100 are on main as well. Preserve their footer in Whatsup. Service
link rendering can proceed independently of Usage attribution. The release
gate for #104 is successful end-to-end verification of the normal workflow.

| Order | Entry point and change | Acceptance through the entry point |
| --- | --- | --- |
| 1. Onboarding | Extend `ltc-onboard preflight` and `inspect_dependencies` in `bin/ltc_onboarding_preflight.py`. Report `lsof` and local service readiness, plus optional Tailscale states for missing CLI, stopped daemon, wrong tailnet and HTTPS unavailable. Offer the LaunchAgent generated by `ltc-services launch-agent` and a per-project, per-member profile selection after the project ID has been assigned by `ltc-onboard add/create`. Freeze the selected profile into each queued request. | `preflight` with a missing CLI or disabled HTTPS leaves registration usable and existing configuration untouched. Repeating `add/create` preserves the selection and yields the same LaunchAgent label and command. A nonvisual project queues no preview. Check that generation starts no process and does not write the service registry. |
| 2. Accepted integration and preview withdrawal | In the next authorized Chef integration action, add a guarded receipt for the accepted task, run, project/member, target ref, and exact before/after commits. There is currently no repository integration command. Wire the receipt into the action that performs and verifies the Git update. Use its after commit for `ltc-services deploy` after Git succeeds, and withdraw the task preview when acceptance closes the review. Place the tool binding after #103. | In a fixture repository, accept and integrate a known commit, interrupt after the Git update and retry. The verified receipt queues once and the branch serves exactly the resulting commit. Rejected acceptance, failed Git updates, unknown profiles and mismatched projects must not queue deployments. A bad deployment preserves the old endpoint. |
| 3. Cleanup guard | After #101, add the service gate at the shared manual/weekly removal path. At this baseline it is `verify_cleanup` and the final revalidation in `finish_cleanup` in `bin/ltc_cook_control.py`. Apply it during plan and again before Git removal. Use the project/task key conservatively if the preview moved between runs. Share a per-task lock with preview queueing and reconciliation to protect the final check and remove race. | `ltc-cleanup plan` and `ltc-cook-control cleanup RUN_ID` refuse pending, ready, local-only, unavailable or stopping previews and preserve the tree. Both paths become eligible on an owned stop receipt or a verified absent registration. A superseded run and a concurrent preview request cannot evade the guard. |
| 4. Whatsup projection | After #98, join service observations in `ltc_whatsup.main` before rendering, including the structured output. Extend `bin/ltc_whatsup_summary.py` to render on the task and project/member rows. Match task, project and assigned run for previews. Keep report/Lavish links distinct from live service links and keep the existing Usage footer. | Run `ltc-whatsup --json PROJECT` and `ltc-whatsup PROJECT` with ready, stale, stopping, degraded and local-only services in two projects. Only the matching open task gets a live preview URL. A degraded branch shows its serving and requested revisions. Manual report/Lavish links and the footer survive absent or unreadable service data. |

Persist the integration intent before the Git update and verify the resulting
ref before recording success. Record the deploy and stop requests separately so
a failed enqueue can be retried without repeating Git. If the ref has already
advanced, surface the superseded receipt and handle the newest verified
integration. A bare `ltc-db task update --status done` also closes existing
previews through reconciliation, but it carries no target ref, revision or
acceptance evidence for a deployment.

For cleanup, use the per-task lock before a new preview may acquire a runtime
resource, and check the task remains open while holding it. Under the same lock,
cleanup checks for a matching stop receipt or sidecar absence and holds the lock
through removal. While cleanup owns the project registry write transaction,
acquire the task lock non-blockingly and report a retryable refusal on conflict.
A stop receipt for the current generation remains valid after its observation
timestamp ages out. Preview links use a freshness window independently. A
missing service row may mean there was no registration. An unreadable or
invalid service registry must keep removal blocked. Leave terminal close
independent of worktree removal.

Run the new entry-point tests in the owner patches, followed by the full
Python suite. The supervisor's isolated CLI tests already exercise actual Git
integration as input, read-only LaunchAgent generation, a status change through
`ltc-db`, pending withdrawal and verified closure, the no-HTTPS fallback and
foreign port/route preservation. They establish the existing boundary for the
future adapters. The table specifies the additional checks for the automatic
wiring and optional second-device acceptance.

### Interactive preview follow-up

Keep the GET/HEAD profile as the default. Add a separate, opt-in interactive
profile with browser-trusted HTTPS and WSS. It depends on the guarded reviewer
check, a verified certificate for the preview origin, and dedicated test
backends with disposable data and credentials. The normal lifecycle must
already be able to withdraw a preview, close its connections and prevent
cleanup from removing its worktree until shutdown is recorded. The current
node's lack of HTTPS certificate eligibility leaves interactive Tailnet
review pending.

- **Forms.** Allow explicit method and path pairs on the assigned backend,
  starting with same-origin POST to declared form actions. Check the exact
  origin and reviewer before forwarding. Require the app's CSRF token
  validation before writes. Set body and upload limits, timeouts and per-user
  request limits. Scope any preview session to the current task, reviewer and
  origin. Use Secure, HttpOnly and appropriate SameSite cookies for app
  sessions and keep production credentials out of the fixture. Test an
  allowed submission, invalid or missing CSRF, a different origin, an
  unlisted user, and an oversized body.
  [OWASP CSRF prevention](https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html)
- **WebSocket and HMR.** Allow upgrades on declared paths and subprotocols.
  Verify the reviewer and exact browser origin before opening the upstream
  connection. Use a maintained WebSocket implementation with per-reviewer
  connection limits, message-size limits and idle deadlines. Keep
  app-level authorization for messages that change state. Track active
  sockets and close them on withdrawal, access revocation, expiry or
  backend replacement. Test an allowed WSS/HMR flow, wrong or missing
  Origin, missing identity, a rejected upgrade, oversized messages and
  closure of an active socket.
  [OWASP WebSocket security](https://cheatsheetseries.owasp.org/cheatsheets/WebSocket_Security_Cheat_Sheet.html)

Run the follow-up against isolated loopback fixtures first, then verify a
form submission and a WebSocket reconnect from an approved second Tailnet
device. Include a denied reviewer as a negative check and confirm the
existing GET/HEAD profile still refuses POST and Upgrade. The follow-up
depends on an approved HTTPS endpoint and, if needed, separate authorization
to install a WebSocket dependency.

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

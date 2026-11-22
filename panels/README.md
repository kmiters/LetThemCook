# Local panel foundation

Run `python3 panels/preview.py --no-open` from the repository root. Open the printed loopback URL. The server runs in the foreground until interrupted. Python serves the checked-in distribution, loads Atlas release into an isolated in-memory SQLite database and sets it to query-only before accepting a request. It has no registry or log-directory argument. A reviewer can switch sample states, open a task in the classic renderer and follow the classic-board link to compare the registered count. The Usage and report samples are available in the header. All scenarios are fictional.

## Existing contracts at 87a262a

| Surface | Routes and data | States and behavior to retain in its pilot |
|---|---|---|
| Board, `bin/ltc-tasks` | Registry-specific loopback port. `/` lists projects, `/projects/ID[/]` shows lanes, `/projects/ID/tasks/ID[/]` shows details. `/health` identifies the selected DB. `/board.css`, `/board.js`, two `/brand/*.png` assets. | Empty registry, empty project/lane, four visible lanes, cancelled tasks in total and addressable by ID. Task brief/legacy description, optional saved reports and validated review links. Project/member selection and cross-project isolation, 404, unavailable registry 503, conditional HEAD/ETag/304 and visible-page polling. |
| Usage, `bin/ltc-usage` | Independent loopback port 30169 by default. `/`, `/api/usage`, `/health`, favicon, CSS, scripts, marks, brand images, chart license and WOFF2. Exact allowlist in the launcher's `ROUTES`. | Local counters, source/model selection, six periods, date bounds, daily details, breakdown and chart keyboard controls. Loading, empty/partial history, unknown price, partial pricing, read errors, refresh failure. Its chart build, adapter and totals are still owned by Usage. |
| Saved report | `ltc-lavish report PROJECT TASK_ID [--report-id ID]` selects by project, member, task and run and renders escaped standalone HTML. There is no public reports index. | Newlines, optional review link, missing selection, stable outcome/validation IDs, local light/dark CSS. |
| Snapshot | Private Lavish review URL and provider assets, original image and numbered overlays. | Preserve geometry, session identity, feedback delivery and lifetime. Review capture and delivery stay outside this package. |

## Design and package ownership

The project Chef reviews changes to the primitives, token meanings, status keys and fixture contract. Record breaking changes here, update the sample, component tests and asset manifest together. Version 1 exposes Shell, Nav, Card, Badge, Button, Tabs, Select, Table, EmptyState and ErrorState. Tabs support arrow keys, Home and End. Buttons invoke local callbacks. Selection never persists.

The board's neutral canvas, red active underline, two local marks and labelled status dots carry over. Usage supplies variable Inter, tabular figures, blue focus and the token/cost series colors. The report contributes New York Card, Badge and Button slots. `src/tokens.css` maps these to surfaces, ink, muted text, borders, controls, focus, status and chart colors. All panels follow the system scheme. Each status has a text label. The build projects the classic board's canonical `STATUS_LABELS` into typed frontend data. The distribution uses one React runtime shared by two small entries. The sample has no chart dependency. A future Usage pilot must isolate its chart import and reuse the existing adapter, arithmetic and accessible data breakdown.

The local starting revision for shadcn/ui's New York v4 ports is LetThemCook `006cfc90667fea74ccd5afc2ed3c854291f3e2aa:reports/cook-report.css`. Preset settings are in `components.json`. The reference CLI for reviewed imports is `shadcn@3.6.2` (upstream tag commit `f0d147d5810e4187537e1dfcb3ca1ef8ad3cb670`). Builds consume the checked-in source and never invoke the CLI. Local adaptations use semantic HTML, native selects and buttons, roving tab focus, existing LTC colors and a text-labelled status badge. New York's MIT notice accompanies the distributed files and each report. Inter retains its OFL and the reduced marks come from this repo's light/dark brand PNGs. Upstream updates require a new source revision, license review, cold-open comparison and visual review.

## Rebuild and check

Use the exact Node version in `.node-version` and npm version in `packageManager`. From `panels/` run:

```sh
npm ci
npm run build
npm test
```

From the root, run `python3 -m unittest discover -s tests`. CI rebuilds from the lockfile, rejects changed or untracked outputs, and exercises the standalone HTTP server. Node, npm and the registry are needed to provision the build environment. The running preview uses the prebuilt files. There is no CDN, proxy, CORS, service worker, telemetry or remote embed.

Vite produces the board and usage HTML entries and the import graph in `dist/.vite/manifest.json`. The packaging step emits the SHA-256 distribution manifest (including the lockfile digest), licenses and a script-free report template generated from the same Card and token sources. Python fills an explicit set of escaped report fields in a single pass, using the classic paragraph renderer for stable line IDs. The sample embeds its styles, uses system fonts and can be saved as a standalone file. The interactive panels serve local Inter. The server validates and snapshots the entire pack at startup. Only named assets under `/assets/` get immutable caching. HTML, JSON and classic files use no-store. Serve the new manifest and all outputs as one build and restart the preview to select it.

## Routes, comparison and rollback

The preview has its own host/port and fixed data. Its `/projects/1?renderer=shared` is the opt-in board. The plain `/projects/1` and every task link call the existing Python renderer over the same SQLite fixture. The four visible lanes include six tasks, and the project total includes the seventh, cancelled task. `/samples/project.json` contains only the project ID, name, description and task IDs, titles, descriptions and status keys. `/samples/usage.json` contains synthetic model totals. `/samples/usage` exercises loading, empty, error and partially priced states. `/samples/report` serves one inert report. Legacy launchers do not inspect the preview pack.

To roll back inside the preview, clear the renderer query or follow **Open classic board**. A missing or incompatible distribution is diagnosed on stderr at startup. The opted-in board then serves the classic response with `X-LTC-Renderer: classic-fallback`. The other two sample pages return 503 with a link back. No SQLite change is required. The HTTP tests cover both recovery and deliberate selection. For the first live pilot, repeat parity and fallback checks against the real launcher, project/member boundary and API before changing any default.

After installing the build dependencies, exercise the preview using the assigned browser wrapper. This checks skip navigation, tab keys, task detail, state selection, retry, partial pricing, both color schemes, 320 px reflow, loaded fonts, external resource origins and axe findings. The script stops its own headless session on exit.

```sh
python3 panels/scripts/check_ui.py http://127.0.0.1:PORT --browser /path/to/assigned/bin/ltc-browser
```

The native select supports typeahead. The scripted scenarios start on a fresh document so consecutive single letters select independent options. On macOS headless Chrome the wrapper's Home/ArrowDown sequence left the closed native select on its initial value. Test the platform popup manually when accepting a live pilot.

With the preview running, compare cold opens on one machine.

```sh
python3 panels/scripts/cold_open.py http://127.0.0.1:PORT --browser /path/to/assigned/bin/ltc-browser
```

Each of ten alternating pairs navigates in newly named headless profiles, waits for a real task row and font readiness, reads buffered Largest Contentful Paint relative to navigation start, then closes the session. The browser and preview server startup time lie outside LCP. The script reports raw milliseconds and nearest-rank p90 and exits nonzero above classic p90 plus the larger of 10% or 100 ms. This compares the two synthetic board surfaces, not future live projection, chart or report latency.

### Foundation measurement

On macOS 27.2.1 arm64 with the final sample, sequential isolated Chrome sessions on loopback gave the following navigation-to-LCP measurements. Both arms read the same seven-task database. The preview server remained warm. No suite or build ran concurrently in this series.

| Renderer | Ten cold opens, milliseconds | p90 |
|---|---|---|
| Classic | 32, 36, 40, 36, 36, 36, 36, 32, 36, 36 | 36 ms |
| Shared sample | 56, 56, 44, 52, 52, 44, 56, 56, 56, 52 | 56 ms |

The observed increase was 20 ms against the 100 ms allowance (136 ms absolute ceiling). Re-run the comparison on the live projection and representative database sizes before any production switch.

# Static Cook report pilot

`bin/ltc-lavish report PROJECT TASK_ID --renderer shared` opts a single new review into the generated template. Pass the usual `--member` and `--report-id` when applicable. Omit the renderer flag or pass `--renderer classic` to return to the default on the next report. Both options use the existing scoped query, private artifact and feedback workflow.

## Build and distribution

The report builds on the prepared local commits for #84 (foundation), #87 (Usage) and #88 (board), through `8d48ac7`. These stages await product review. The report uses their lockfile, tokens and shared primitives. It adds a neutral Badge variant and labels Cards with their existing heading ID. The foundation preview and real reports use the same generated template. A full panel build rebuilds the dependent distributions.

Use the Node and npm versions pinned in `panels/package.json`. From `panels/` run:

```sh
npm ci
npm run build
npm test
```

React renders the static component tree during the build. The template embeds the shared CSS, report CSS and shadcn MIT notice. Distribute `reports/panel/report.template.html` and `manifest.json` together. Python checks the pack version, SHA-256 and field names on each opt-in render. It fills the escaped fields in one pass and reuses the classic UTC date, HTTP(S) link and paragraph formatting. Line IDs count from one and include blank lines in the numbering. Markdown and text resembling template fields remain literal. The standalone file uses available local fonts. Node is only needed to rebuild and run frontend checks.

## Offline acceptance

From the repository root:

```sh
python3 tests/preview_report.py .letthemcook/report-89
python3 panels/scripts/check_report.py .letthemcook/report-89 --browser bin/ltc-browser
python3 -m unittest discover -s tests
```

Open `classic.html` and `shared.html` from the printed paths with the network disconnected. Compare title, task, project/member, report/run number, date and both sections. Use Tab to focus **Open review**, change the system theme and set browser zoom to 200%. The link points to a fictional domain. Reading the report requires only its HTML file. The files stay available while the output directory exists.

The headless check opens both local files, verifies actual HTTP blocking with a temporary loopback probe, checks content reflow, visible keyboard focus and accessibility with axe, and records desktop and narrow-screen screenshots beside the files. It also exercises 200% document zoom at a 640 px viewport. The probe and named browser session stop at the end. Python tests cover field parity, absent and historical data, long lines, escaping, URL rejection, pack fallback and the saved-report annotation path on a synthetic registry.

### Review evidence for #89

The completed offline Chrome run covered both renderers at 1100 px in light mode, 320 px in dark mode, and 640 px with 200% document zoom. It found no extra resource loads, horizontal overflow or axe violations. Both links showed visible keyboard focus. Each renderer's p90 largest contentful paint was 40 ms across ten cold opens. Regenerating both HTML files on the combined #84/#87/#88 base produced byte-for-byte matches with those reviewed files.

The final change to the headless test compares each renderer's computed light and dark card colors. The earlier successful run checked the dark color against fixed RGB values. The new comparison remains unverified. Automatic permission approval for the additional Chrome run timed out before reaching a decision. The Chef directed the Cook to retain the completed run. The wrapper confirmed session shutdown, including all 20 cold-open sessions. The sandbox denied the separate process-list read, so helper PID exit could not be confirmed independently.

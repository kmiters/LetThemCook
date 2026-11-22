# Board pilot

Run the usual `bin/ltc-tasks --no-open` command for the chosen registry and project. Append `?renderer=shared` to its printed URL. The index, board and individual task links carry the choice across navigation. **Open classic view** on any pilot page returns to the same route. A plain URL opens the classic renderer. Neither choice is persisted.

Both views use the existing loopback listener, registry resolver, read-only SQLite transaction and scoped queries. The workspace board includes its registered tasks across members. The pilot labels each assigned repository by name. The total includes cancelled tasks, which retain their detail URLs and stay outside the four visible lanes.

Each document carries a non-executable JSON read model for that route. Project navigation contains IDs and names. The index adds public summaries and counts. The board adds bounded ticket excerpts and latest report summaries. Only a scoped task detail includes its brief and up to 20 reports in the existing order. Formatted fields come from the classic escaping formatter. Valid HTTP(S) review URLs are ordinary links. Registry, checkout, terminal and log locations are omitted. Text deliberately written into notes or reports remains visible.

## Distribution and rollback

The board consumes the #84 panel foundation and the PanelLayout and primitives from the #87 Usage pilot. All three builds use the lockfile in this package. Build and review from a checkout of the board commit.

Use the Node and npm versions in `panels/package.json`. From `panels/`, run `npm ci`, `npm run build` and `npm test`. The build regenerates the foundation, Usage and board distributions. The board output is in `board/panel/`. Python serves the shipped files without Node. The board server checks the pack version, exact asset list and SHA-256 contents at startup, including the existing Inter font, the light/dark marks and the visible-page refresh script. It serves the verified bytes from memory. A missing or incompatible pack gives a startup diagnostic and returns classic HTML with `X-LTC-Renderer: classic-fallback` on opt-in requests. Restore a complete pack and restart the owned listener to retry. Switching renderers requires no database change.

## Reproduce the review

From the repository root, run the following commands. The first command keeps the fixture server in the foreground. Use a second terminal for checks. Supply the assigned LTC browser wrapper when running as a Cook.

```sh
python3 tests/preview_board.py --no-open --port 30288
python3 panels/scripts/check_board.py http://127.0.0.1:30288 --browser bin/ltc-browser
python3 panels/scripts/cold_board.py http://127.0.0.1:30288 --browser bin/ltc-browser
python3 panels/scripts/cold_board.py http://127.0.0.1:30288 --browser bin/ltc-browser --view task
python3 -m unittest discover -s tests
```

The fixture includes the Atlas workspace, two member repositories, seven Atlas tasks, a saved report, another project with its own task and an empty project. Open the index, choose Atlas release, then open blocked task #18 and compare its report in both views. Cancelled task #12 can be opened directly. Requesting task #19 under Atlas returns 404. Ctrl-C stops the fixture and releases its temporary directory.

The cold-open check alternates arm order for ten pairs per route. Each navigation uses a fresh local headless profile, waits for the rendered ticket or brief and font readiness, then reads buffered Largest Contentful Paint. The loopback server stays warm. The gate is classic nearest-rank p90 plus the greater of 10% and 100 ms.

On macOS 27.2.1 arm64, with the fixture above and no concurrent #88 suite or build, the board and task p90 both increased by 12 ms.

| Route | Renderer | Ten cold LCP samples (ms) | p90 | Pilot ceiling |
| --- | --- | --- | ---: | ---: |
| Board | Classic | 40, 44, 44, 52, 52, 40, 44, 48, 48, 48 | 52 ms | |
| Board | Shared | 52, 52, 48, 60, 52, 60, 64, 52, 60, 64 | 64 ms | 152 ms |
| Task #18 | Classic | 48, 40, 52, 48, 44, 56, 44, 64, 40, 48 | 56 ms | |
| Task #18 | Shared | 68, 60, 68, 68, 44, 52, 48, 68, 40, 52 | 68 ms | 156 ms |

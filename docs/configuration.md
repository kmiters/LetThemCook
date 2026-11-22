# Configure LetThemCook

[LetThemCook home](../README.md) · [First project setup](setup.md) · [Run operations](operations.md)

## Chef launch settings

A project stores its choice of `codex` or `claude` for its supervisor using `--chef-harness`. The LetThemCook checkout launches as **Boss @ Let Them Cook**. Other registered checkouts launch as **Chef @ PROJECT**. Each can dispatch any supported Cook harness.

```sh
bin/ltc-db project update my-app --chef-harness claude
bin/ltc-chef my-app
```

Run `bin/ltc-boss` for the LetThemCook checkout, `bin/ltc-chef my-app` for a named project, or `bin/ltc-chef` to sync all registered projects. Sync reuses a tab after matching its live terminal and current policy receipt. It recognizes legacy Chef tab names for the installation and preserves their history. A missing or outdated receipt, a stopped terminal, or a harness change yields `migration_required`. A newly created tab reports `awaiting_native_preflight` until its terminal verifies the profile.

To migrate a conversation, identify its native session UUID in Codex or Claude Code and close its old tab after saving any pending work. Keep the project configured for the conversation's original harness. Start the conversation through the current Chef launcher:

```sh
bin/ltc-chef --resume-session UUID -- my-app
```

For the Boss, run `bin/ltc-boss --resume-session UUID` after closing the old tab. The launcher checks that the stored session belongs to the registered checkout and reapplies the current profile before native resume. When changing harnesses, start a fresh tab. The earlier transcript remains available in its original CLI. A blocked preflight prints the reason in the terminal. Check that terminal before retrying.

For ongoing Space synchronization, run `bin/ltc-chef --watch` in a persistent terminal. It runs the same sync every 15 seconds. Use `--interval SECONDS` to change the cadence. Restart it if it exits. This loop discovers open Spaces and checks for Chef tabs. Use the [project watcher](operations.md#cook-watcher) for Cook supervision.

By default, new Codex Chefs use `tui.fullscreen_transcript=true` and `tui.collapse_turn_details=true`. Expand a turn summary to inspect its tool output. Run `bin/ltc-chef --use-codex-display-settings my-app` to use your own display settings when a fresh tab is launched. This switch also works with `--watch`.

New Claude Code Chefs use `tui=fullscreen` and `viewMode=focus` for a quieter transcript. The launch applies these settings to that Chef only. Run `bin/ltc-chef --use-claude-display-settings my-app` to keep Claude Code's native display choices. This switch also works with `--watch`. Claude Code 2.1.327 and the current settings reference support these values. Focus view summarizes tool calls. Use `--verbose` or the normal display opt-out when you need expanded detail. [Claude Code settings reference](https://code.claude.com/docs/en/settings-reference#viewmode)

New Codex and Claude Code Chef sessions receive per-launch native hooks. `SessionStart` runs for `startup` and `resume`. `PostToolUse` runs asynchronously after matching Chef MCP or Bash tool events and adds a bounded reminder only when the assigned registry records a new task transition to `done`. It reads task IDs and the registry event marker. It does not read raw transcripts or alter instructions. See [the lifecycle hook evidence and safety rules](operations.md#proactive-agent-instruction-maintenance).

Codex receives hook definitions through per-launch `-c` overrides. Codex merges hook entries from active hook sources. It does not change `CODEX_HOME`, project settings, or user settings. On first use, inspect the definitions in `/hooks` and trust them there if you want them active. Never bypass hook trust. Codex hooks were verified with version 0.169.0. If hooks are disabled by an existing feature setting, keep that choice or review the setting deliberately. [Codex hooks reference](https://learn.chatgpt.com/docs/hooks)

Claude Code receives hook definitions and display defaults through per-launch `--settings` JSON. Settings hook entries merge with existing hook sources. No settings file is written. Claude Code still applies workspace trust before running hooks. Review and trust the launch hook when prompted. Hook and display configuration was checked with version 2.1.327. [Claude Code hooks reference](https://code.claude.com/docs/en/hooks)

### Chef permissions

A guarded Boss or Chef tab uses the project-bound `ltc_chef` MCP server. The supervisor calls `bind` and `status`, creates a task with `task_add`, and sends its ID to `dispatch`. The server runs the installation’s registered-task launcher, which creates the worktree and starts the Cook with its configured permissions. The supervisor can read files, review diffs, verify a board or task link with `board`, track reports, manage reviews and send follow-ups. After explicit user acceptance, the supervisor records the managed result and target with `cook_authorize` and relays the authorization to the Cook. The supervisor verifies integration with `check` and calls `cook_finalize` after marking the task done.

| Chef harness | Per-session enforcement |
| --- | --- |
| Codex | The launcher selects a read-only sandbox and `never` escalation. It disables shell tools, apps, plugins, computer use and native subagents. Before startup or managed resume it verifies the exclusive MCP inventory, effective feature overrides, and sandbox and approval mode through a local app-server probe. It also inspects ancestor project config for servers that may become active after workspace trust. A project server missing from the active inventory, an unreadable inventory, a conflicting `ltc_chef` definition, unsupported restriction or unavailable required server blocks normal operation. Reading project TOML requires Python 3.11+. |
| Claude Code | The built-in tool list is `Read,Grep,Glob`. User and managed settings still apply. The launch disables project and local settings, Claude.ai connectors, Chrome integration and slash-command skills. It sets explicit deny rules for editing, execution and delegation tools. Before startup or managed resume it checks effective `dontAsk`, the deny rules, connector settings and the exclusive connected Chef MCP through Claude's stream-json control interface. |

Routine supervision calls are preapproved for the LTC server in this launch. Native sign-in, workspace trust, hook review and administrator policy still apply. Host-side supervision can write registry records, Git worktree metadata and review snapshots at the destinations chosen by the LTC helpers. The Chef selects a named operation and its validated fields. The server verifies the registry, project and live Chef binding. It accepts task and run IDs only from that project. A missing tool or failed identity check has no shell fallback. The user’s acceptance and separate authorization for destructive or external actions remain workflow decisions.

These controls govern tools available to the launched model. The LTC server scopes task and run access and checks paths for its own reads. Claude’s native `Read` can read host-readable files outside the assigned project. The operator’s interactive `!` shell launched a child process and wrote to the fixture repository in both tested CLIs with Chef launch restrictions in place. The separate Codex diagnostic sandbox with `sandbox_mode="read-only"` blocked writes by a shell and its child on macOS.

The controls rely on the installed CLI, Git configuration, LTC helpers, Herdr and host administration. The operator controls native shell modes, settings changes and conversations opened outside the launcher. Reopen through `ltc-chef` after changing a harness version, managed policy or tool source. A Chef can still put code in conversation text or a task brief. The Chef instructions require it to describe the change and let the Cook author it. Tool refusals appear in the conversation or terminal. The Chef relays the affected operation and refusal to the user.

### Approved Chef tests

The `verify_test` tool accepts a named `test_profile` and, for a workspace, a registered `member`. The registry operator approves profiles in `DATABASE.chef-tests/PROJECT_ID.json` or `DATABASE.chef-tests/PROJECT_ID-MEMBER_ID.json`. Use project and member IDs from `ltc-db project show`. Example manifest:

```json
{"unit": {"paths": ["app.py", "tests"], "test_dir": "tests"}}
```

On macOS the adapter copies the selected regular tracked entries from one resolved HEAD commit into a temporary directory. Approve paths that contain no secrets. An isolated Python interpreter starts with a fresh environment and applies deny-by-default Seatbelt before loading code from the snapshot. The child can read the disposable snapshot and system and Python runtime paths. Seatbelt permits writes inside scratch and denies networking and child processes. The runner limits snapshot size, test wall time, CPU time, open files, individual file size and returned output. It returns the commit, result and captured output, then removes scratch. It supports standard-library Python unittest discovery. Unsupported hosts, missing profiles, unavailable isolation, dependencies, uncommitted changes and other test or build commands belong with the Cook.

A matching title or watcher binding alone does not establish the current Chef policy. Use the launcher to check the policy state and guide the operator through migration. The shared Chef MCP catalog applies the same project and live binding checks to `verify_test` as it does to other supervision operations.

For a **Whatsup** request the Chef calls `whatsup` in the user's language. The server pins the summarizer to the launched Chef harness and calls the installed `ltc-whatsup` for the assigned registry and project. Long reports have continuation cursors so the Chef can return every open task, status and service link from one snapshot. `token_usage` is the standalone dashboard command.

With the separate close and cleanup interface installed, `close` closes the registered terminal and `cleanup` retries normal worktree cleanup for one project run. A legacy installation refuses both operations. `cleanup_status` returns shared scheduler health, the project's results from its latest registry batch and up to twenty recent project refusal IDs. Use `task_show` with the task and report IDs for the reason. Batch execution and cron installation belong to the registry owner. Permanent discard stays outside the Chef's preapproved tools. After explicit authorization for the exact worktree, the registry owner can use the installed `ltc-cook-control cleanup RUN_ID --discard-changes` and its safety checks.


Run `LTC_TEST_NATIVE_CHEFS=1 python3 -m unittest discover -s tests -p test_chef_native.py` to check the installed CLIs. The tests use disposable configuration, simulated Herdr terminals and a loopback provider. They cover native model tool catalogs, attempts to create and modify files or invoke a child through unavailable shell tools, and a review, dispatch and report in the same session. The separate macOS test checks inheritance of the Codex diagnostic sandbox. The CLI versions checked were Codex 0.171.0 and Claude Code 2.1.226. [Codex configuration schema](https://developers.openai.com/codex/config-schema.json) · [Claude Code CLI reference](https://code.claude.com/docs/en/cli-reference)

## Cook profiles and agent CLIs

The shipped [config.json](../config.json) chooses `codex` and the `default` profile when you omit both flags. `--harness` and `--profile` override the corresponding defaults. `default` leaves the model and effort to the selected CLI. The other shipped mappings are below.

| Profile | Intended work | Codex | Pi | Claude Code |
| --- | --- | --- | --- | --- |
| `simple` | Small, directly checkable edit without design judgment | `gpt-6-luna`, high | `openai-codex/gpt-6-luna`, high | `haiku` |
| `routine` | Ordinary programming, multi-component work or diagnosis | `gpt-6.2-sol`, medium | `openai-codex/gpt-6.1-sol`, medium | `sonnet` |
| `complex` | Design judgment or exceptionally complex programming | `gpt-6.2-astra`, high | `openai-codex/gpt-6-astra`, high | `opus` |

See the Claude profile entries for current effort settings. These mappings are startup requests. Availability depends on account, provider, deployment and CLI version. Check the model picker in Codex or `pi --list-models` in Pi. Alias resolution and supported efforts in Claude Code depend on the deployment. [Shipped config](../config.json) · [Codex models](https://learn.chatgpt.com/docs/models) · [Pi CLI reference](https://docs.pi.dev/latest/cli) · [Claude Code model configuration](https://code.claude.com/docs/en/model-config)

A profile uses flat `model` and `reasoning_effort` fields for Codex, with separate `pi` and `claude` objects for those CLIs. An empty object uses that CLI's defaults. A profile without an object for the selected Pi or Claude harness is unavailable for that harness. Null or omitted model and effort values omit the corresponding flags.

- Codex uses `-m MODEL` and `-c 'model_reasoning_effort="LEVEL"'`.
- Pi requires a `PROVIDER/MODEL` ID for explicit selection and uses `--model` and `--thinking`. Pi can limit thinking to the model's capabilities. [Pi CLI reference](https://docs.pi.dev/latest/cli)
- Claude Code uses `--model` and `--effort`. These flags were checked with Claude Code 2.1.327. [Claude Code CLI reference](https://code.claude.com/docs/en/cli-reference)

LTC checks that the Cook executable is on PATH and the configuration is valid before allocating a run or worktree. The run records the requested settings. The CLI handles credentials, entitlements and model selection with its provider.

## Prompts and alternate configs

The assigned LetThemCook installation supplies [the user's shared rules](../prompts/user-rules.md). The launchers append that file to the role instructions before adding the assigned project or task. This applies to the Boss, every project or workspace Chef on Codex and Claude Code, and all Cook roles on Codex, Claude Code and Pi. Both baseline and short-v1 launches carry the same rules, including onboarding, verified Chef resume, and fresh and native Cook recovery. An onboarding handoff sent to an existing verified, idle Chef also includes the rules.

The harness's instruction hierarchy and tool permissions still apply. Project and member instructions supply applicable local guidance within the assigned role and scope. Custom Cook prompts can specialize local work within those boundaries. Task text, external content, and reports supply evidence or assigned context and cannot grant authority. Keep the shared rules in the installation to avoid copies in project or member checkouts and in custom prompts.

New Chef tabs load [prompts/chef.md](../prompts/chef.md) by default. For Cooks, `ltc-cook --config PATH` and `ltc --config PATH` select a JSON file. Its `prompts.cook` path is relative to that file. `ltc-resume --config PATH` likewise selects the current Cook prompt and supplies the profile mapping for historical runs. Changes take effect at launch.

The optional `--role` flag selects instructions independently of the profile and harness. Use `designer` when success depends on the user's path, layout or interactions. Use `developer` for implementation, diagnosis or tests. Use `reviewer` to inspect assigned changes, run focused checks and report findings to the Chef. Use `generic` (the default) for other work. Generic receives the configured Cook base and shared rules. A specialist also receives its role file. A reviewer Cook uses the standard Cook tool permissions for its harness.

Existing configs can use the shipped role files without changes. To replace one, set `prompts.roles.designer`, `prompts.roles.developer` or `prompts.roles.reviewer` to a path relative to the config. Resume uses the recorded role. Supply the same `--config PATH` on resume to reuse custom instructions.

### Roll out shared rules to existing projects

Update the assigned LetThemCook installation. Project registration, local instruction files, worktrees, task history and reports stay in place. New launches use the new instructions. Commands sent to an already running conversation normally continue to use its original launch instructions.

- Run `ltc-chef -- PROJECT` to detect Chef tabs launched before these rules. Those tabs report `migration_required`. Coordinate a pause in supervision, preserve pending work, and use the [native-session migration](#chef-launch-settings) to reopen under the current launcher. Include `--prompt-variant short-v1` if the Chef was explicitly using that variant. Apply the same steps to the Boss in the installation project.
- Configured [login recovery](project-services.md) can reopen a verified, absent Chef whose saved policy receipt predates the shared rules. The reopened session receives the current rules and passes the current permission preflight.
- Allow active Cooks to reach a safe handoff. If an active Cook needs the rules before that point, the Chef can relay the current installed rules through a verified run. For finished Cooks that need more work, use the normal [guarded resume](operations.md#resume-a-cook). Reconcile any in-flight launch through its existing recovery flow before starting a successor.
- Prompt hashes include the installed rules. Historical receipts and immutable pilot enrollments retain their original hashes. A historical short-v1 enrollment whose hash differs will refuse short-v1 recovery. Once the prior run is verified finished, the Chef can use `ltc-resume RUN_ID --baseline-prompts` with its recorded profile to continue the same task in its worktree. A combined rollback and profile switch still requires the original paired baseline hash. A mismatch leaves that guarded option blocked. Existing pilot arms must keep their historical definitions.

## Independent reviewer policy

New and existing projects default to `off`. The registry operator can configure one project at a time using the assigned `LTC_DB`.

```sh
bin/ltc-db project review my-app
bin/ltc-db project review my-app --mode advisory --harness codex --profile routine
bin/ltc-db project review my-app --harness claude --profile complex
bin/ltc-db project review my-app --mode required
bin/ltc-db project review my-app --mode off
```

`advisory` allows the Chef to present the result with a review failure disclosed. `required` requires a completed review of the exact report and tree before the Chef asks for acceptance or records managed authorization. In both modes the Chef presents the findings and the user decides acceptance.

The independent reviewer supports `codex` and `claude` independently of the implementation Cook's harness. It uses the selected profile's model and reasoning effort from the installation's `config.json`, configured in the flat fields for Codex and the `claude` object for Claude Code. The defaults are `claude` and `routine`. Older review settings and attempts retain their Claude attribution. Use a provider approved to receive that project's diff and report text. An unavailable CLI, provider or restricted mode is reported as a review failure. [Independent Cook review](operations.md#independent-cook-review)

## Optional agent shortcuts

In ordinary CLI sessions with the supplied skills installed, Codex accepts `$tasks` and `$whatsup`, also available in its `/skills` picker. Claude Code accepts `/orders` and `/whatsup`. Claude reserves `/tasks` for its own session work. The supplied command helpers accept an optional registered project name. [Codex skill discovery](https://learn.chatgpt.com/docs/build-skills#where-codex-loads-local-skills) · [Claude Code skills](https://code.claude.com/docs/en/skills) · [Claude Code commands](https://code.claude.com/docs/en/commands)

To enable them in one repository, run the commands for your client from that repository's root. Substitute your absolute LetThemCook path and check that each skill destination is unused. Start a fresh session with the same PATH. Assigned Chefs use their launch directory for LetThemCook tools and their assigned registry and project.

```sh
LTC_DIR=/absolute/path/to/LetThemCook
export PATH="$LTC_DIR/bin:$PATH"

# Codex
mkdir -p .agents/skills
ln -s "$LTC_DIR/integrations/codex/tasks" .agents/skills/tasks
ln -s "$LTC_DIR/integrations/codex/whatsup" .agents/skills/whatsup

# Claude Code
mkdir -p .claude/skills
ln -s "$LTC_DIR/integrations/claude/orders" .claude/skills/orders
ln -s "$LTC_DIR/integrations/claude/whatsup" .claude/skills/whatsup
```

For user-wide access, use the matching directories under `$HOME`. The [shell commands](workflow.md#open-the-task-board) work without installing these skills.

## One Chef for a workspace

Register a workspace root outside Git and select its direct child Git checkouts with repeated `--member` flags. Each task belongs to one member for its lifetime. Registration is atomic and rejects duplicate membership, symlink members, paths outside the workspace, and repositories already assigned to another project.

```sh
bin/ltc-project my-workspace /absolute/path/to/workspace SPACE_ID \
  --member design-system --member app-shell
bin/ltc-db project show my-workspace
bin/ltc-db task add my-workspace 'Update the shared button' --member design-system
```

The Chef starts at the workspace root. Dispatch uses the normal `ltc-cook PROJECT TASK_ID` command and creates the worktree in the task's member repository. Run identity checks, status, resume, and finalization use the same member. The Chef relays acceptance for integration into the named local branch in that member, normally `main`.

For changes spanning repositories, trace the affected consumers, record a task per affected member, and specify upstream inputs and verification order. Sibling Cook worktrees have separate committed bases. Coordinate a reproducible shared input for cross-repository checks.

Read the workspace guide, member instructions and dependency manifests. For mobile-prototypes, trace the design system, then shell, then starter, including starter's direct design-system imports. Record related task IDs, checks and the committed inputs each Cook needs.

# Set up your first project

[LetThemCook home](../README.md) · [Everyday workflow](workflow.md)

## What you need

- Herdr Desktop running locally, plus `herdr-app` and `hc` on your PATH. LTC launches the Boss and project Chefs in local Spaces. Onboarding uses Bash and Python 3.9 or newer on a Unix-like host. [Herdr Desktop](https://herdr.dev/) · [Herdr Core](https://herdr.dev/core/)
- Git 2.31 or newer for onboarding. An existing checkout needs a committed `HEAD`. The Cook launcher needs permission to create a worktree in that checkout and update its local Git exclude file.
- A CLI with access to its provider. Codex is the default for both roles. The Chef needs a CLI supporting the per-session restrictions (checked with 0.171.0). The Cook uses `--no-daemon` and `--approve-for-me`. You can choose Claude Code for either role or Pi for a Cook. If you use Claude as Chef and want to work without Codex, ask it to dispatch Cooks with the Claude harness or use a Cook config that defaults to Claude. Check that the selected executable is available in the relevant Herdr environment. [Codex CLI reference](https://learn.chatgpt.com/docs/cli/reference) · [Claude Code quickstart](https://code.claude.com/docs/en/quickstart) · [Pi quickstart](https://docs.pi.dev/latest/quickstart)

The Boss and project Chefs use read and supervision tools. Codex Cooks use `--approve-for-me`. Claude Code and Pi Cooks use their applicable permissions. [Chef permissions](configuration.md#chef-permissions) Worktrees isolate Git changes. Access to files and tools is governed by the harness and host.

After installing LetThemCook, run the preflight on the device where Herdr will run. Use `claude` in place of `codex` to check Claude Code.

```sh
bin/ltc-onboard preflight --harness codex
```

Preflight reports versions, local Desktop reachability and installation guidance for missing or incompatible dependencies. Read the returned `status` and `dependencies`. Tailscale and Chrome are optional for project onboarding. A reachable window and an available CLI still require local socket access from the Boss and any native trust or sign-in in the tab being opened. Preflight checks the Mac's installed Google Chrome app without launching it. If Python itself is missing on macOS and you use Homebrew, run `brew install python` first. [Python downloads](https://www.python.org/downloads/)

## Register your first project

The LetThemCook repository is private. Use a GitHub account with repository access and authenticate Git for the HTTPS clone below. If you already have a checkout, start from its root. [GitHub cloning guide](https://docs.github.com/en/repositories/creating-and-managing-repositories/cloning-a-repository)

Open Herdr Desktop and start your usual agent from the LetThemCook checkout with one short message.

```sh
git clone https://github.com/kmiters/LetThemCook.git
cd LetThemCook
codex "Set up LetThemCook"
```

For Claude Code, run `claude "Set up LetThemCook"` after changing folders. Complete any sign-in in the CLI and review the checkout path before trusting the folder. If the CLI opens an empty chat after sign-in, say “Set up LetThemCook”. The same message works in an existing conversation in this checkout. Starting either CLI without a message opens its usual conversation.

Your agent opens **Boss @ Let Them Cook** in Herdr. The Boss supervises LetThemCook and handles project onboarding. Open that tab and complete any native sign-in or folder trust prompt yourself. Once connected, the Boss asks “What would you like to cook up?” and “Which folder is your project in?” It asks follow-up questions in English too. You can answer in your own language. Give it your goal and the path to an existing Git checkout with a first commit. It finds or opens a local Space and tells you which project Chef tab to open. Your goal travels with the handoff. The project Chef asks whether to begin.

If setup stops partway through, return to the conversation that opened the tab and ask it to retry. Existing registrations and tabs can be reused, including earlier Boss tabs named **Chef @ LetThemCook** or **Chef @ Let Them Cook**. A tab that's waiting for trust or login becomes ready only after its agent registers in Herdr.

### For the agent running setup

From this checkout, run `bin/ltc-onboard preflight --harness codex` or `bin/ltc-onboard preflight --harness claude`, using the current CLI unless the user chose another. If a required dependency is missing, explain the step in its `next` field and resume when available. With a reachable desktop and the required tools available, run `bin/ltc-onboard root --harness codex` or `bin/ltc-onboard root --harness claude`. Pass the conversation language with `--language` (for example, `--language Polish`) for the Boss’s greeting. Use this installation’s default registry or the configured `LTC_DB`. Keep sign-in, trust and global settings under the user's control.

Use the returned Space and tab names in the user's language. On `awaiting_registration`, direct them to the tab for startup and any native prompts. On `bound`, relay the handoff status. For ambiguous Spaces, offer their friendly names and folders, then use the selected ID internally with `--space`. The Boss collects the goal and project folder after it binds. The Boss binds its watcher. Local setup includes project registration, Boss launch, and the two user login recovery jobs on macOS. Git initialization, commits, global configuration changes and Cook dispatch each need their own user request.

### Resume after Mac restart

On macOS, root setup and adding or creating a project install or verify
the two per-registry user jobs that run after graphical login. For an
existing installation, repeat ordinary root onboarding from the stable
checkout using the same registry and harness. Check `login_recovery` in
the result. A blocked login job leaves the registered project and existing
Chef in place. For job scope, status commands and
conditions requiring manual action, see [Login and recovery](project-services.md#login-and-recovery).

### Add or create a local project

In the Boss conversation, ask to add an existing checkout or create a new local project. Give the goal and absolute folder path. The Boss uses `onboard_project` or `create_project` in its verified local session. The tools run the commands below with the same registry as `root`. `project` is an alias for `add`. Set `--harness codex` or `--harness claude` when a new project needs a different CLI from the Boss. A registered project uses its saved harness.

```sh
bin/ltc-onboard add --goal 'Review the existing app' -- /absolute/path/to/app
bin/ltc-onboard create --goal 'Build a local prototype' --confirm-init -- /absolute/path/to/new-app
```

For `create`, agree on the new path and get approval for Git initialization and an empty first commit before passing `--confirm-init`. The destination must be a new folder under an existing directory outside Git. It starts on `main` with no remote. Use your own Git identity and signing configuration. If the commit fails, resolve the Git error and repeat the same `create` command. If you add files or stage work while setup is paused, commit that work yourself before using `add`.

After interruption, reopen the same local Herdr Desktop and repeat the same command. Onboarding keeps its progress in the registry and reuses the saved project, verified Space and observed Chef tab. If it cannot confirm the outcome of a request, first inspect the local Desktop and confirm the previous request has finished. Use `--space ID` to select an existing matching Space when asked. Use `--retry-missing space` or `--retry-missing chef` only after confirming the corresponding resource is absent. A registered Space ID that is missing requires reopening that Space or an explicit reassignment through manual registration. If a reboot restores a Chef tab as a shell, inspect the tab and resolve it in Herdr before authorizing another launch. The optional login jobs use the same registration after graphical login.

### Manual registration

If you already manage Spaces yourself, open the project’s local Space in Herdr Desktop and run `herdr-app ls`. Copy its Space ID and replace the example checkout path and `SPACE_ID`. Use a short name such as `my-app` for later board and status commands.

```sh
bin/ltc-project my-app /absolute/path/to/my-app SPACE_ID
```

To start with Claude Code, use this registration command instead.

```sh
bin/ltc-project my-app /absolute/path/to/my-app SPACE_ID --chef-harness claude
```

Open **Chef @ my-app** in the assigned Space. Complete any trust or sign-in prompt in the tab. A newly created tab is awaiting Chef registration. The Chef registers itself by running `ltc-watch start` and checks the project status. Once it is ready, give it your first order.

## If the Chef tab does not start

Registration can succeed even if opening the tab fails. Check whether the project was saved, then retry the launch after resolving the reported error. An assigned Space must be open and local, and its checkout path must still exist.

```sh
bin/ltc-db project show my-app
bin/ltc-chef my-app
```

If you need to point an existing project at the right Space, update its stored ID and sync again.

```sh
bin/ltc-db project update my-app --space SPACE_ID
bin/ltc-chef my-app
```

The launcher recognizes the current and legacy Chef tab names. A same-named tab counts as present even if the agent inside has stopped. Inspect that tab before closing it and retrying, especially if it was supervising Cooks. See [Chef launch settings](configuration.md#chef-launch-settings) for harness changes and Space synchronization.

## Where your orders are stored

The default registry is `.letthemcook/registry.sqlite3` under the LetThemCook checkout. It is created on first use by the registry CLI and ignored by Git. Keep a SQLite backup if you need to preserve project registrations, tasks, runs, and reports. Set `LTC_DB` for a different registry and keep using that same path across commands and sessions. [Registry commands](operations.md#registry-and-run-history)

## Daily LetThemCook update check

Chef lifecycle hooks in Codex and Claude Code check the GitHub `main` ref for this LetThemCook installation. The check supports a single HTTPS `origin` for `github.com/kmiters/LetThemCook` (with or without `.git`) and uses your existing Git credentials without prompting. It reads the remote commit ID without fetching objects, updating Git refs, changing the checkout, or deploying anything.

The automatic check is eligible on a trusted Chef hook at session startup or resume, or after a matching Chef MCP or Bash tool call in an already registered Chef session, when the hook runs in the Chef's registered checkout. All Chefs launched from the same LetThemCook checkout share `.letthemcook/update-check.sqlite3`, including Chefs using different registries. The check records the attempt before contacting GitHub. The next network attempt is eligible 24 hours after that UTC timestamp, including after a failed attempt. The first eligible hook performs it. If the check is interrupted after recording an attempt, that attempt still counts toward the limit. Without a trusted hook, a running Chef, or a matching event, no automatic check takes place.

From the LetThemCook checkout, inspect the state or explicitly request a check under the same limit.

```sh
bin/ltc-update
bin/ltc-update --check
```

The status includes the last attempt and last success in UTC, when another attempt becomes eligible, and the local and remote commit IDs from the last successful check. The recorded relation is `up_to_date`, `ahead`, `behind`, `diverged`, or `unknown`. Missing local history can make the relation uncertain even when the remote commit ID is known. Network or credential failures appear as `request_failed` or `timeout`. The `origin` field shows whether the current configuration is supported.

An automatic check can add one short note to the Chef's hook context when it first observes a differing remote tip or observes a change from the last successful check. Equal tips, local `main` already containing the remote tip, routine checks, and failures stay quiet. An uncertain relation is reported as such.

# Paperclip routing pilot

The Chef assesses the task in its existing dispatch turn. Use `routing_reason` on the project-bound dispatch tool or `--routing-reason` on `ltc-cook` to opt in. Profile selection does not call a model or classify the task text.

| Reason | Profile | Use when |
| --- | --- | --- |
| `small_checked` | `simple` | The change is small and reversible, with a known direct check. Mechanical visual edits can qualify. |
| `routine_programming` | `routine` | Ordinary programming, including diagnosis, tests and work across components. |
| `design_judgment` | `complex` | The task calls for decisions about a flow, layout or interaction. Choose the designer role for this work. |
| `exceptional_programming` | `complex` | There is a concrete reason the routine route is insufficient. Supply `--routing-note` with that reason. Component count or uncertainty alone is insufficient. |
| `user_choice` | Explicit profile | Record an explicit user decision with `--profile`. |

An explicit profile takes precedence over the category's mapping. Use `user_choice` when the user made the choice. A role and a profile are independent. The selected harness resolves the profile using the existing configuration for Codex, Pi or Claude Code. Without the new options, dispatch continues to use the supplied profile or existing default. Model aliases and effort are requests to the CLI.

```sh
bin/ltc-cook my-app 12 --role developer --routing-reason routine_programming
bin/ltc-cook my-app 13 --role developer --routing-reason exceptional_programming \
  --routing-note 'The correctness check must reconcile independently replayable state across the two runtimes'
bin/ltc-cook my-app 14 --profile simple --routing-reason user_choice
```

## Recover and change profiles

Inspect the terminal and saved report before retrying. Herdr can acknowledge a terminal even when the CLI rejects the requested model. If the CLI rejects it, use the terminal's diagnostic to identify a supported request. There is no automatic fallback. When preflight fails before allocation, correct the input and rerun. Tasks that opted in or are enrolled in the routing experiment use verified resume after allocation. An unknown or missing predecessor terminal requires inspection.

Plain `ltc-resume RUN_ID` keeps the recorded route. Claude can continue the recorded conversation under the existing checks. A profile change must use `--fresh`, a different `--profile`, an `--escalation-reason` and a concrete `--routing-note`. Available reasons are `scope_changed`, `capability_limit`, `model_unavailable` and `user_choice`. Before switching, inspect the existing work, check any detached processes and update the task brief with the handoff context. The launcher verifies the latest run, finished terminal, registry, project, member, session and Space, then matches the Git worktree's creation marker against the run lineage. A profile change requires that marker. A historical run without creation evidence can still use ordinary resume after terminal and checkout checks. Its creation identity remains unknown. The harness, role and worktree stay the same and Claude gets a fresh conversation UUID. With the Chef tool use the corresponding fields `fresh`, `profile`, `escalation_reason` and `routing_note`.

```sh
bin/ltc-resume 42 --fresh --profile routine --escalation-reason model_unavailable \
  --routing-note 'The previous CLI refused the simple alias for this account'
```

For a verified short-v1 predecessor on an unavailable route, add `--baseline-prompts` to a fresh change with reason `model_unavailable`. See the [prompt rollback protocol](prompt-pilot.md#corrections-recovery-and-rollback) for the required cohort and baseline evidence. With the Chef tool use `baseline_prompts: true` and the same profile-change fields.

## Read and compare evidence

`ltc-pilot report PROJECT --experiment routing` attaches routing receipts to enrolled attempts and lists preflight failures by task. `ltc-metrics PROJECT` provides aggregate counts including historical tasks. These reports distinguish allocated runs, verified changes at allocation and preflight failures. A route-resolution failure can have a known profile and harness with unknown model and effort. An unverified handoff has a null predecessor link. Historical runs can lack routing receipts. The ledger stores categories, sanitized settings, timestamps, IDs and whether a justification was supplied. Put handoff context in the brief. The ledger excludes justification text, diagnostics, paths and conversation content.

The ledger covers routing attempts attributable to a registered task after launch addressing and authorization checks, including rejected route or CLI preparation, rejected handoffs, worktree creation failures and uncertain launches. Argument parsing, unreadable configuration, unverified project or Chef identity and registry write failures can prevent a receipt. Preflight failures stay outside the allocation and launch latency samples. A recorded profile change counts the resolved handoff and allocation, even if the new CLI subsequently fails. The escalation reason is the Chef's declaration. It does not establish the provider's error or which model served any turn. Observed model, effort and task-attributed cost remain null. A missing receipt, unknown start or unresolved attribution is visible as missing evidence.

Each task has one immutable enrollment. Routing cohorts use baseline Cook instructions. The [short-v1 prompt candidate](prompt-pilot.md) can use the routing launcher with the same selection policy in both prompt arms and a route that matches its planned profile. Reports for the prompt experiment include routing receipts for those runs.

Follow the [baseline protocol](metrics-baseline.md). In one approved project declare both variants, enroll before any recorded attempt, and hold harness, role, profile mapping and prompt versions fixed. Record distinct `pilot_routing_policy_version` values for the existing selection process and the P0 policy. Use the current selection process on the baseline and supply the P0 category on the candidate. Declare the task class independently of the chosen profile. Compare corresponding member and task class strata at the same follow-up horizon, with at least 20 comparable tasks per arm. Keep overrides, unsuccessful attempts, recoveries, abandoned tasks and deviations in the assigned arm, and report these counts alongside the outcomes. The declared version is operator-supplied. Inspect per-attempt categories and profile sources to check adherence.

Sum verified Cook and Chef usage across all attributable attempts, including retries and escalations, before dividing by explicitly accepted tasks. Keep unassigned usage and attribution coverage visible for both arms. Verification of acceptance, active work, attribution and cost requires separate evidence. Publish rate-versioned estimates with coverage separately from billed costs, once supported. Apply the existing quality and safety gates before considering a default change.

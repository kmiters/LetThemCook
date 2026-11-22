# Paperclip pilot measurement

## Read the historical baseline

Run `bin/ltc-metrics --db DATABASE PROJECT` to read a project snapshot. The snapshot includes every task and recorded attempt in that project. It uses one read-only SQLite transaction and works with registries that predate pilot enrollment. Both measurement commands accept `LTC_DB` as the default database path.

The report provides medians, nearest-rank p90s, sample counts and missing counts. A small sample makes p90 sensitive to individual cases. Compare cohorts after giving them the same time to produce reports or finish. Open attempts remain in the denominator. A missing end event may still arrive.

| Measurement | Registry evidence |
| --- | --- |
| Registration to first allocation and first report | Task creation, first allocated run, and the earliest saved Cook report across attempts |
| Registration to first observed Herdr acknowledgment | Task creation and the earliest recorded launch acknowledgment among its attempts |
| Allocation to first report | Run creation before any worktree preparation or dispatch, and the attempt's first saved Cook report |
| Dispatch to Herdr acknowledgment | Durable timestamp just before calling `hc run` and the receipt timestamp after a response with a terminal address, for instrumented attempts |
| Herdr acknowledgment to first report | Launch receipt and the attempt's first saved Cook report, compared at second precision |
| First report to first marked done | Earliest saved Cook report and first recorded transition to `done` |
| First marked done to verified close record | First recorded transition to `done` and the saved Cook close receipt, per attempt |

Negative intervals and missing or invalid timestamps count as missing. Reports filed by cleanup are excluded. A first report may be a question or blocker. A close receipt records when the outcome was saved after terminal verification. The terminal may have exited earlier. A `done` transition records a registry action. User acceptance remains unknown.

The count of uncertain launches refers to registry launch states such as `starting` and `unknown`. Missing acknowledgment timestamps are counted separately, including for historical runs recorded as `started`. Cancelled tasks, tasks without a run, and all attempts without a report remain visible. Verified closed attempts without a report form a narrower observable subset. Multiple attempts can include legitimate recoveries.

## Declare cohorts before dispatch

Use one approved project, one harness and one Cook role per experiment. Decide task classes before dispatch and pair similar tasks by class and workspace member. Declare both variants before evaluating outcomes. Enroll each eligible `todo` task before its first recorded attempt. Specify its planned profile separately from its task class. For a prompt experiment compare tasks with the same planned profile. In a routing experiment the planned profile may be part of the intervention. Document the selection policy in advance.

For the built-in short-v1 candidate, use the same configuration with the opt-in flag and track the Chef instruction receipt separately. [Short prompt pilot](prompt-pilot.md)

For each variant compute the fingerprints from the configuration and role that will actually be supplied to the launcher. The following example uses a prompt experiment. Substitute the version and digests printed by each fingerprint command.

```sh
bin/ltc-pilot fingerprint --config baseline.json --harness codex --role generic
bin/ltc-pilot fingerprint --config candidate.json --harness codex --role generic

bin/ltc-pilot arm my-app --experiment prompt --variant baseline --harness codex --role generic \
  --fingerprint-version 2 --prompt-hash BASELINE_PROMPT_SHA256 --routing-hash FIXED_ROUTING_SHA256
bin/ltc-pilot arm my-app --experiment prompt --variant candidate --harness codex --role generic \
  --fingerprint-version 2 --prompt-hash CANDIDATE_PROMPT_SHA256 --routing-hash FIXED_ROUTING_SHA256
bin/ltc-pilot enroll my-app 12 --experiment prompt --variant baseline --class routine --profile routine
bin/ltc-cook my-app 12 --config baseline.json --harness codex --role generic --profile routine
bin/ltc-pilot report my-app --experiment prompt
```

For `--experiment routing`, hold the prompt fingerprint fixed and change the routing fingerprint. If the experiment changes how profiles are selected while retaining the existing mapping, use distinct `pilot_routing_policy_version` strings in the variant configuration files and specify the planned profile at enrollment. The version string identifies the declared selection policy. The launcher still uses the profile supplied at dispatch.

The registry supports one baseline/candidate pair per experiment type per project. The CLI checks that the two declarations differ only in the tested fingerprint. Arm declarations and task assignments are immutable. Identical retries are safe. Enrollment and first-run allocation serialize on the registry, so an intervening allocation prevents retroactive enrollment. Declarations leave the project's defaults and actual dispatch choices under operator control. Keep comparison configurations and the profile selection policy fixed for the duration of each arm.

## Read the evidence

- **Declared** fields describe the assignment and planned profile. Arm totals include all enrolled tasks. The `strata` summaries break them down by workspace member and class, plus planned profile for prompt experiments. Compare only corresponding strata, and report missing strata and deviations alongside the results.
- **Requested** fields describe launcher inputs. Fingerprint version 2 covers the selected Cook role and its composed base/role instructions, plus the harness's profile-to-model/effort mapping, configured default profile and optional declared selection policy version. The receipt also records the UTF-8 byte count of the actual prompt argument, the launch-mode request, and whether the selected route matched that mapping. The report compares those facts and the recorded profile/harness/role/member against the declaration. A native continuation can bring earlier conversation context, and the launcher records it separately from a fresh continuation. Missing or incomparable fingerprints produce an unknown match.
- **Observed** fields include launch states and saved timestamps. An acknowledgment is Herdr's response with a terminal address. `first_message_sent` is the explicit Boolean reported by Herdr, or `null` when absent. Neither establishes that the model read the full prompt or confirms which model served a turn. An independently verified live Cook can save a report through `ltc-report`. The run allocation and inputs commit together, and the acknowledgment commits with the launch-state update. Interruption after dispatch can leave a durable request without an acknowledgment.
- **Unknown** fields include the actual model, active work time, human waiting time, user acceptance and first-pass quality. The configuration fingerprint excludes the Chef prompt, CLI versions and local defaults, task briefs, member instructions and native conversation contents. Keep those factors comparable through the pilot protocol. Requested aliases or unpinned defaults may resolve differently.

The pilot tables and reports contain local identifiers, timestamps, hashes, settings and byte counts. They exclude prompt/brief text, terminal and conversation identifiers, report bodies and review URLs, and filesystem/log paths. Reading a report performs no transcript scan. The existing usage dashboard aggregates local counters independently. Task or cohort attribution needs verified turn/session linkage and a denominator that includes unassigned usage, including shared Chef work and native continuations. Fresh input, cache, output, turn counts, context reads and rate-versioned cost per task remain unavailable here. Counting prompt bytes cannot fill those gaps. Duplicates, escalations, revision rounds, abandoned attempts and acceptance-to-exit timing also need explicit evidence from the respective workflows.

## Pilot gates

Use at least 20 comparable tasks per variant. The plan targets a 15% improvement in median active work to first report or fresh input tokens per accepted task. The other measure may worsen by at most 5%, and first-pass acceptance may fall by at most five percentage points. Token attribution needs at least 90% coverage. Safety checks require zero lost work, stops of active or unrelated runs, or out-of-scope Chef writes. These thresholds require the corresponding evidence and independent verification. The rollout assessment remains unknown.

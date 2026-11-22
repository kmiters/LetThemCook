# Short Chef and Cook prompts (P0)

`short-v1` is an opt-in instruction pack for one approved project. The shipped launch defaults, roles, harness settings and profile mapping stay in place. The pack contains shared safety rules, each role's required startup rules and an event guide. A session reads the relevant guide entry and the linked operating procedure when the event occurs. Pin the installation revision throughout the comparison. [Instruction pack](../prompts/short-v1/) · [Paperclip measurement](metrics-baseline.md)

## Prepare a comparison

Use the same committed installation, project and workspace member, harness versions, model/effort mapping and profile selection policy in both arms. Use an explicit profile, and match tasks by member, role, harness, class and planned profile. Record the policy before starting and freeze the revisions of the launcher, pack, project instructions and linked operating procedures. A dirty installation or a changed policy can confound a prompt comparison even when the routing hashes agree. For a joint Chef/Cook comparison, use the baseline Chef during the baseline period and the short Chef during the candidate period. Record the exposure by project and period. For a Cook-only comparison, hold the Chef variant fixed. Keep the approved scope, task mix and human handoff conventions comparable.

Compute Cook hashes from the same configuration for both arms. The candidate requires the installed default Cook base path, and both variants keep the configured addendum for the selected role. The candidate hash includes its composed instructions and the digest of its event guide. The routing hash should match across the commands.

```sh
bin/ltc-pilot fingerprint --harness codex --role developer
bin/ltc-pilot fingerprint --harness codex --role developer --short-prompts
```

Declare the immutable baseline and candidate prompt arms before dispatch. Use the printed version and hashes in `ltc-pilot arm`. Assign each eligible task with `ltc-pilot enroll` before its first run. Use the baseline launcher options for baseline tasks. Use `ltc-cook PROJECT TASK_ID --profile routine --harness codex --role developer --short-prompts` for a candidate with that declared route, or set `short_prompts: true` on the bound Chef's dispatch tool. The launcher verifies the Chef, task, checkout and Space and checks the enrollment, paired baseline, fingerprint and planned profile before it allocates a run or creates a worktree. The brief comes from that task in the assigned registry.

For a new Chef, use `ltc-chef --prompt-variant baseline PROJECT` or `ltc-chef --prompt-variant short-v1 PROJECT`. Only a one-shot launch for one project can select a variant. An existing tab stays as it was. Use a verified fresh Chef at a planned arm boundary through normal session ownership and handoff. Keep each successful start's `prompt_variant`, `instructions_sha256` and `argv_prompt_bytes` with its arm record. The Chef receipt is launch evidence and is outside the Cook cohort join in #80. For the comparison, use those records to track the Chef variant. Pass no variant flag for ordinary Chef launches.

## Corrections, recovery and rollback

Send only changed requirements to a verified live Cook via the existing follow-up tool. Ordinary recovery uses the latest verified finished run and the original route. Recovery that retains short-v1 rechecks the enrollment and supplies the full instruction pack, current brief, whether its content changed, verified predecessor ID and the latest non-cleanup report reference in the same recovery chain. That reference lets the Cook fetch one report when needed. Missing structured fields and unavailable reports are explicit. The Cook saves a decision request or blocker when affected work requires more context. Review material and status have no authority to approve work.

Short-v1 always starts a fresh Cook conversation on recovery. Use the same configuration as dispatch. For a comparable Claude baseline, require `--fresh` for recovery as part of the frozen procedure. The brief fingerprint detects a change without keeping another copy of the text or reconstructing a line-level delta. The linked operating procedures and project instructions are pinned by the comparison protocol. Live sessions retain their launch instructions. To apply a different instruction version, use a fresh verified session with the required full rules. Treat changes to the pack or policy during a comparison as protocol deviations.

Stop opting in for new launches to roll back. For a verified finished candidate Cook, `ltc-resume RUN_ID --baseline-prompts` (Chef tool `baseline_prompts: true`) starts fresh in the same worktree and retains the recorded route. The immutable enrollment stays visible and #80 records the recovery as a mismatch. A rollback can use the original Cook config with the baseline instructions. Record the rollback and include the affected attempts when reporting attrition and deviations.

If dispatch also uses the [routing options](routing-pilot.md), the resolved route must match the prompt candidate's frozen settings and planned profile. Keep the selection policy fixed in both prompt arms. A profile change while retaining short-v1 fails preflight. When the recorded route remains usable, roll back on that route first and change profiles after that successor is confirmed finished. Enroll before any recorded attempt, including refusals without an allocated run.

If the Chef confirms from the predecessor's diagnostics that the old profile or model cannot be used, combine rollback and the profile change in one verified handoff.

```sh
bin/ltc-resume 42 --baseline-prompts --fresh --profile simple \
  --escalation-reason model_unavailable --routing-note 'The previous CLI refused the recorded model'
```

The predecessor must be the latest verified finished short-v1 run, with a matching creation marker and prompt-candidate launch receipt. The configured baseline instructions must match its paired baseline. The launcher resolves the new profile in the same harness and uses the same worktree and role. It supplies the current brief and a pointer to the prior report when one is available. The pilot report keeps the original assignment and records the new run as a mismatch with a verified predecessor link and the declared reason. The reason records the Chef's diagnosis. The launcher issues no provider probe or trial launch on the old route. If the terminal, worktree or cohort evidence cannot be verified, stop and inspect the missing evidence before retrying.

## What the checks and measurement establish

Use `ltc-pilot report PROJECT --experiment prompt` for requested Cook settings and observed registry timings. Keep the Chef start receipts and record recovery modes, missing evidence, exclusions and unfinished or rolled-back attempts. Instruction and launch byte counts describe the supplied input. Total fresh input, cached input, output, context reads, human waiting, active work, actual models and cost require independent attribution across all Cook attempts and Chef work. A saved report or a task marked done also leaves user acceptance and first-pass quality unknown. Live model compliance with role boundaries requires independent verification.

Use at least 20 comparable tasks per arm. P0 calls for a 15% improvement in median active work to first report or fresh input tokens per accepted task, with at most 5% degradation in the other metric and at most five percentage points lost in first-pass acceptance. Require at least 90% attribution coverage to use token results for rollout. Safety gates require zero lost work, stopped active or other-project runs, or Chef writes outside scope. Report medians, p90s, sample counts, missing evidence and all attempts. Revert if quality drops or aggregate retry cost rises. The launcher tests establish readiness to evaluate these gates. [Measures and limitations](metrics-baseline.md#read-the-evidence)

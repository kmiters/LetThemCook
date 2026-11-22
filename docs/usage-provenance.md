# Project usage evidence pilot

Project usage evidence is enabled by default for registered Herdr launches of Codex and Claude Code when the #97 Usage adapter is installed. Deploy both tasks together. The producer calls `ltc_usage_attribution.record_range` in the owning registry.

Use the ordinary `ltc-chef`, `ltc-cook` and `ltc-resume` commands. Codex uses its native hook trust review. Review the LetThemCook definitions in `/hooks` if Codex requests trust, then use a new registered launch so the producer can witness the session start. Chef and Cook share the same Usage hook definitions and positions for a given installation, registry and Python interpreter. Existing Codex Chef startup reminders may require a one-time review because their position changes. Set `LTC_USAGE_PROVENANCE=0` for new terminals to disable collection. A Chef started with that setting passes it to its project tools. Already running terminals keep the hooks configured at their own launch.

A Cook callback checks the current registered launch, project, member, worktree and Git identity against the live Herdr terminal. Chef callbacks check their launch terminal and require the live project binding before publishing. A harness start supplies the provider session. A new registered Cook run has its own generation and links to an observed predecessor when one is available. Native Claude resume requires both the recorded UUID and an observed predecessor for that UUID. A Codex fork requires a new thread and explicit parent metadata matching the observed previous thread. Normal Codex Cook recovery remains a fresh thread in the existing worktree. A fork or session switch outside these proven relationships has no coverage.

`ltc-chef --resume-session` reopens a checked native Chef conversation through the current policy. This preserves its history. Usage attribution still requires a proven launch and predecessor relationship. A migrated Chef conversation remains outside the pilot's attribution coverage on the new terminal.

- **Codex** matches a native `Stop.turn_id` with `token_usage_record` entries that explicitly carry the same turn and session and a response ID.
- **Claude Code** matches a native main-session `PostToolUse` or `PostToolUseFailure` ID with the tool block of one assistant message. Claude can write the transcript after the tool hook. The producer saves a hash of the tool ID and reads the transcript at `Stop` or `SessionEnd`. It uses the message ID and a uniquely observed timestamp from an entry that reports usage. Plain-text responses without a matching tool event, ambiguously timestamped streams, sidechains and native forks remain unassigned by this producer.

Each receipt covers one response at its source timestamp. The exclusive end is one microsecond later, the next representable timestamp in the adapter's parsing precision. The response ID is required at the lower bound. The adapter reconciles duplicates and leaves observations spanning multiple timestamps or intersecting conflicting receipts unassigned. The source timestamp must be at or after the observed session start. This check rejects historical copies and can reduce coverage after a wall-clock adjustment.

The pilot adds `usage_provenance_v1` and `usage_provenance_pending_v1` and writes `usage_attribution_v1` on the first eligible observation. It stores project and member references, hashed identifiers, generation state and timestamps. It uses provider-native hook metadata and a bounded read of an expected local transcript. Payload text, tool arguments, paths and raw provider IDs are excluded from the new tables and hook output. This uses the local account and registry as the trust boundary. Skipped, delayed or untrusted hooks, missing IDs, truncated files and unsupported provider formats can leave volume unassigned. Boss and other launches outside the registered Chef and Cook paths are outside this pilot.

Run the producer and aggregation scenarios from the combined checkout.

```sh
python3 -m unittest discover -s tests -p test_launch_recovery.py -k usage
```

The scenarios use synthetic Herdr and provider events, exercise normal launch and resume commands, apply the additive schema to a copied fixture registry and compare Usage partitions with global observed totals. A provider smoke should use isolated test identities and synthetic prompts and verify hook delivery, transcript flush timing, coverage and lineage on the actual installed versions before wider rollout. [Codex hooks](https://developers.openai.com/codex/hooks) · [Claude Code hooks](https://code.claude.com/docs/en/hooks)

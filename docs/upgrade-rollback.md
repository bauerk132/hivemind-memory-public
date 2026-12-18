# Upgrade and rollback procedure

Stop every writer, MCP server, client, editor and scheduled job that accesses the
home. Keep them stopped until the checks and delivery reconciliation below are
complete. Save the old application and its configuration. Create a snapshot with
the old application. Run the candidate application's offline
`hivemind doctor --restore-drill <snapshot> --json` against that snapshot; the
older application does not have this drill. Investigate a failure
before upgrading. Preserve the snapshot independently of the home. Restore a
copy to a separate home and check representative records and search as well.
Configurations omitting `[backup] enabled` or `[email] enabled` now default to
disabled; review them before upgrade. Explicit settings remain in place. Manual
`hivemind backup` still writes to selected or auto-discovered destinations;
inspect `hivemind backup --list` first.

If rollback is needed, first preserve a separate complete copy of the current
home, including the index, journals, WAL files, logs, configuration and secrets.
Do not delete a pending journal or rebuild the index until its recovery has
completed; see [interrupted write recovery](milestone-2-recovery.md). Restore
the verified pre-upgrade snapshot into a separate home and compare it with the
preserved newer home. Identify and deliberately reconcile every post-snapshot
write and external edit before replacing any active data. A snapshot rollback
alone discards those changes. Do not assume an earlier binary can safely read
newer files or state: verify the intended rollback on disposable copies first.

Before restarting delivery or scheduled jobs, compare the restored delivery and
Notion ledgers with the preserved newer state and the actual destinations.
Nightly backup precedes its sends, so even the same night's snapshot may lack
receipts for deliveries that succeeded. Resolve uncertain outcomes using the
[email delivery](delivery.md) and [Notion delivery](notion-delivery.md) guides;
do not blindly retry or copy an older ledger over newer evidence. If outcomes
cannot be established, leave delivery stopped for manual reconciliation.

Restore keeps the destination home's local secrets, while snapshots exclude
credentials and include non-secret backend and retirement markers. A forced
restore into a populated home refuses mismatching delivery, nightly, or Notion
state; reconcile explicitly while stopped. Existing destination credential
markers are retained; a missing local source marker or a fresh-home restore
uses pending markers until credentials are explicitly reset. ADK bindings are
retained and conflicting bindings are rejected. Check that
restored markers and retained credentials agree, and follow [outbound
guidance](outbound.md) if they do not; do not delete markers to bypass a failed
credential check. Preserve and verify `adk-user.sha256`, the single-user ADK
binding. Restored session cursors may replay acknowledged events; compare with
processing records before acknowledging. The index is derived, but pending
journals are recovery evidence. After recovery, reindex and verify under the
intended configuration, then audit and re-enable any key constraint as needed.

Review compatibility settings before resuming: `HIVEMIND_READ_ONLY=1` or
`serve --read-only` restricts writes; remote service defaults and explicit
write enablement are described in [outbound guidance](outbound.md).
`HIVEMIND_STRICT_EMBEDDER` causes unavailable FastEmbed initialization to fail
instead of falling back; check doctor and search with the intended setting.
Only restart clients and jobs after these checks and reconciliation succeed.

## v0.4 handoff compatibility and feedback

Stop all older writers before enabling v0.4 features. Mixed versions are not a
supported deployment. New or subsequently changed Git-aware, deadline-bearing
and recovery-managed handoffs use a versioned on-disk status that v0.3 does
not recognize for transitions. This safeguard is not a complete downgrade
protocol. In particular, development records written by earlier v0.4 builds
can contain structured fields with an unmarked status and remain unsafe for
old writers. Existing records are not silently rewritten on upgrade. Identify
and review those records before any rollback. Do not copy structured v0.4
records into a home used by v0.3 writers.

Before rollback, quiesce all writers and retain the complete newer home. Verify
a fresh newer snapshot as well as the older snapshot. The private search
feedback database lives under `index/` and is excluded from normal snapshots.
Preserve it separately using SQLite's backup API while writes are quiesced and
verify the copy's integrity and rows. Restore the older snapshot into a separate
home, then explicitly identify and reconcile every later write without exposing
v0.4 structured records to older writers. Verify document IDs, content, search
and claim ownership before resuming. Keep the preserved newer home and feedback
until reconciliation is independently checked. The status marker does not remove
the need to stop writers, preserve later work, or assess other format changes.

# HiveMind 0.3.0

This release adds key auditing and index verification, recovery drills and health
reporting, outbound delivery safeguards, and replayable session history with
explicit acknowledgement. See the README, [upgrade and rollback procedure](upgrade-rollback.md), and the recovery and delivery guides
for operation and limitations.

Before upgrading, stop writers and scheduled jobs, create a snapshot, and verify
it with a separate-home restore drill. Keep the old application and snapshot.
Restart clients on the same version. A rollback to an earlier snapshot does not
include later writes: preserve a separate copy of the newer home and reconcile
those writes before replacing data. Restoring an older snapshot can replay
previously acknowledged session events. Index constraints must be audited and
enabled again after replacing or restoring the index.

Historical events that were never recorded cannot be reconstructed. Delivery
with an uncertain outcome requires checking the destination before reconciliation;
do not blindly resend. Restore drills use offline hash embeddings and do not test
external sources, remote models, or real delivery destinations.

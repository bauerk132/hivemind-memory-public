# Interrupted write recovery

Hivemind journals file changes made with indexed writes. On startup and before a
new write, recovery holds the SQLite writer lock, checks whether the associated
index transaction committed, and rolls back uncommitted file changes. Recovery
checks every journaled file for an unexpected edit before changing any member.
It checks each file again immediately before changing it. Repeating recovery
after a process interruption is safe when the recorded file states still match.

Journal paths resolve within the configured memory, handoff, proposal, or
`.trash` roots. A direct symbolic link or a path resolving outside those roots
is rejected. Recovery does not cover arbitrary source directories, backups,
external applications, or edits that bypass Hivemind's journal.

If recovery reports **Manual recovery required**, stop other writers and editors.
Preserve copies of the affected files, the index directory (including the
`.write-journal` folder and any SQLite WAL files), and any relevant backups
before investigating. The journal contains the prior file bytes and hashes of
intended new contents; it may contain private content. Compare the affected
files with the journal and trusted backups, then decide which version to keep.
A file can be returned to its exact recorded prior state or exact intended state
before retrying recovery. Do not delete the journal simply to clear the error;
doing so can leave the files and index inconsistent. If neither exact state is
available or the correct resolution is unclear, preserve the evidence and seek
assistance before changing it.

The SQLite lock coordinates Hivemind writers, not independent editors. The
checks reduce the risk of overwriting an external edit but cannot make a
filesystem read and replacement atomic against a non-cooperating editor; an
edit in that narrow interval can still race recovery. An edit discovered after
another member has already been restored can also leave a partial rollback;
the journal remains for a later attempt. These guarantees concern process
interruptions and do not promise durability against every power loss or storage
failure.

Backups of an initialized store hold the SQLite writer lock while copying
managed files and the index. A pending journal stops the backup; run normal
recovery first instead of removing the journal. This coordinates Hivemind
writers, not manual or external editors. A folder without an index can still
be backed up, but concurrent first-time initialization is not coordinated.
The mirror and snapshot are collected separately, so each can reflect a
different committed point in time.

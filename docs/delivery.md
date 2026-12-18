# Delivery and recovery

Nightly output identifies configured Notion and email destinations and resolved backup folders locally. Backup results show each target and its outcome; rerunning a local backup refreshes the same dated snapshot. Dry runs display destinations and perform no delivery.

Email delivery records are in `log/delivery.json`. A process-held SQLite lock serializes nightly, recap sends and reconciliation; its persistent `log/nightly.lock` file is not a stale lock to delete. The operating system releases the lock when a process exits.

Before restoring or rolling back, stop all senders and scheduled jobs. A snapshot can predate an accepted email or a Notion export; its delivery records alone cannot prove what happened later. Preserve the current delivery ledger and nightly state, and compare them with destination records before enabling sends. Reconcile each uncertain date and recipient as described below, and inspect Notion for already-created pages. On a fresh machine this reconciliation is essential: the restored snapshot cannot detect later deliveries. Do not resume automatic delivery until the histories are reconciled.

Immediately before SMTP submission, the message ID and each covered date and recipient are saved as pending. After acceptance, they become sent. A crash, disconnect during submission, or partial refusal can leave pending records; no automatic resend occurs, including with `recap --force`. A QUIT failure after accepted submission is not treated as a failed send. Login and connection failures before submission can be retried.

Nightly separately records the covered pending report dates for each enabled
Notion data source and normalized set of email recipients before processing
begins. Changing destinations leaves the old destination's pending dates in
place; it does not route those pending dates to the new destination. A later run includes
pending dates in catch-up even if this was the first run and another destination
already succeeded. A successful older backfill clears only the dates it covered.
Catch-up remains limited to the most recent seven days; older pending dates stay
recorded but are not automatically sent once outside that window.
Legacy success cursors have no destination identity; on upgrade they are
associated once with the currently configured destination. Previously saved
unscoped pending dates are preserved for manual review.
The email delivery ledger still blocks automatic replay of an uncertain send.
Repeated email recipient addresses are collapsed before SMTP submission.

Check the destination and message ID before reconciling. For each affected date and recipient, run `hivemind delivery --date YYYY-MM-DD --recipient address@example.com --outcome sent` if confirmed accepted, or use `--outcome retry` only if confirmed not accepted. The command does not send mail. If recipients have differing histories, send to the remaining recipients separately after reconciliation; this prevents duplicates. Legacy date receipts lacking recipient data are treated as already sent to avoid accidental replay.

Project policy is applied before external maintainer and recap writer calls. The maintainer has broad MCP access, and recap scope can be mixed, so both are blocked if any project restricts external models; credentials are scrubbed before truncating model input. The local code-built recap remains available.

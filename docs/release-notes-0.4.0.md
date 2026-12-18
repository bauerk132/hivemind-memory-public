# Hivemind 0.4.0 release notes

Version 0.4 adds structured Git handoff context, a review inbox, stalled handoff recovery, and search feedback. Git checkout inspection is for trusted local repositories; identities are audit labels, not authentication.

The installers download dependencies and a local model, configure client integration and schedule a nightly job by default. Use `--no-schedule` on Unix or `-NoSchedule` on Windows to omit scheduling. Fresh configurations leave backup and email disabled and the Notion destination blank; review existing configurations separately.

Before upgrading, stop all writers and scheduled jobs, back up and verify the store and separate search feedback database, and test restoration in isolation. Do not run mixed old and new writers: older writers may bypass protection on records created before newer markers. Rollback may replay acknowledged events or desynchronize delivery state. Preserve and reconcile delivery ledgers and destination records before resuming jobs. See [upgrade guidance](../README.md#version-04-and-upgrade-guidance), [delivery recovery](delivery.md), and [Notion delivery](notion-delivery.md).

The public privileged operator identity is `owner`. Review client configuration, automation and audit history when migrating from a personalized build; no other privileged alias is automatically granted. The synthetic search baseline is a non-regression check, not proof of production quality; evaluate the system with your own data. Optional providers and integrations require their own verification.

# Project one reviewed general-preference item

`assistant_mesh.shared_preference_item.project_preference_item` is an offline
metadata API for the per-item preference boundary in [GOAL.md](GOAL.md).
It does not replace private Git preferences sync. It opens no history, memory,
credential, private document or network connection.

The caller binds one already authorized `bound_scope`, `item_id` and `kind`
(`preference` or `work_convention`). Up to 256 combined revisions may be
provided. Each has exactly `scope`, `item_id`, `kind`, `source_id`,
`revision_id`, `parent_revision_id` and `action` (`publish` or `revoke`).
Only a publish can begin a chain. Supply verified provenance separately as
`verified_revisions`; merely received rows belong in `observed_revisions`.
Do not pass contents, paths, credentials or a report's own attestation claim.

A single complete verified chain can expose its selected revision metadata.
A fork, missing predecessor or new unverified observation exposes no selected
revision. A verified revocation blocks that item ID even if old evidence is
replayed or a later revision tries to publish it. Preserve the returned,
independently verified `retained_revocation` with the same binding and supply
it on subsequent calls; this stateless API cannot detect omitted history or
tombstones. It does not authenticate the input, grant execution or release
rights, resolve conflicts, or claim synchronization between nodes.

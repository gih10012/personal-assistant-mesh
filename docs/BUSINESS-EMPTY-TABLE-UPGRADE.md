# Adding empty tables to an existing passive replica

An operator may explicitly use `POST /v1/business-replica/refresh-empty-tables`
with `{"prior": {"authority": "...", "incarnation": "...", "generation": 2,
"cursor": 123, "manifest_sha256": "..."}}`. Use the original receiver's
durably committed position, after installing the new declared-table policy on
the source. The operator credential is required; a replica reader cannot
change the source generation or coverage.

The prior authority, incarnation, generation, manifest hash and cursor must
exactly match the source's current generation and journal head. Only additional
empty tables are accepted. All old table descriptions, selected meta keys,
exclusions and external dependencies must be unchanged. Existing capture SQL
must still match. The source checks emptiness and replaces capture triggers
under the same SQLite writer transaction that commits the new generation and
immutable transition witness. A failed check leaves the old generation intact.
Reusing the same prior position after a lost response returns the same witness.

An authenticated reader obtains that witness through
`POST /v1/business-replica/empty-table-upgrade` with the same `prior` object.
`pull` uses it only for an immediately adjacent generation at the exact boundary.
The replica commits the new manifest and a replay receipt together, without
copying existing rows or deleting original event/snapshot receipts. Subsequent
writes, including rows inserted into the new table after the boundary, arrive
through the existing journal export. The service sends its ACK only after
durable apply and its fsynced synchronization receipt, as before.

This is an authenticated source assertion with a content digest and a durable
source record; it is not independent remote-disk attestation or writer authority.
Missing witnesses, a different receiver position, an expired retained boundary,
in-progress snapshot staging or any incompatible delta use the ordinary complete
snapshot path. The existing `refresh` endpoint still requires that path, even
for an empty table addition. Arbitrary migrations and multi-generation upgrade
chains are outside this bridge.

Targeted disposable-ledger verification: `python3 -m unittest -q
tests.test_business_empty_table_upgrade tests.test_business_replication
tests.test_business_replica_maintenance tests.test_business_blob_cache` through
Click Evidence with the absolute worktree directory.

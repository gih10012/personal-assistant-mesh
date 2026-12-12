# Read-only replication from an activated guarded ledger

An already activated writer can serve its existing business journal to scoped
`replica_reader` peers while its declared task and worker mutation guards remain
in control of writes. This is an optional mount on the existing guarded API.
It does not start `Store`, install or refresh a journal, acquire a writer grant,
acknowledge receiver progress, prune history or start a channel.

Keep the normal `activated_ledger_guard` configuration. Add the absolute path
`activated_ledger_replica` pointing to a private mode `0600` JSON file:

```json
{
  "format": "amita-business-writer-replica-policy/1",
  "startup_policy": "/private/original-startup-policy.json",
  "original_source": {
    "format": "amita-business-writer-replica-source/1",
    "activation_sha256": "<canonical-original-activation-digest>",
    "device": 0,
    "inode": 1
  }
}
```

Before enabling the mount, obtain `original_source` by calling
`assistant_mesh.business_writer_replica.capture_replica_source(startup_policy)`
on the actual activated file. Save that exact object in the private policy;
do not reconstruct an inode after a file replacement. The helper validates the
existing signed transfer and activation evidence, reads the original file and
checks the successor journal without opening a `Store` constructor or contacting
voters. The startup policy and every task/worker/intake guard must name the same
activation. Its original public-key trust, dependency/effect documents, private
file ownership and non-symlink requirements continue to apply.

Give each receiving peer its own token file and an explicit `peers` entry:

```json
{
  "role": "replica_reader",
  "node": "receiving-replica",
  "capabilities": ["business.replica.read"],
  "token_file": "/private/receiving-replica.token"
}
```

Reader nodes and tokens must be distinct. The mount admits these configured
reader peers only; an operator or worker is not a replica reader. A reader can
POST only these existing protocol routes, without query strings or fragments:

| Route | Operations |
| --- | --- |
| `/v1/business-replica/status` | Empty status request |
| `/v1/business-replica/export` | Existing bounded incremental export |
| `/v1/business-replica/snapshot` | Existing begin, page, BLOB fetch and end |

Snapshot IDs remain private to their authenticated reader node. The existing
two-snapshot limit, absolute expiry, bounded pages, reference-mode BLOB cache,
typed rows, tombstones and source incarnation/generation checks are preserved.
The normal `business_replica` CLI and passive service can bootstrap and follow
the activated generation with their existing read-only client configuration.

Status and snapshot/export pages include `replica_source_read_only=true` and the
original `writer_activation_sha256`. They omit `ack_protocol` and
`empty_table_upgrade_protocol`: passive services can sync without submitting an
ACK, and a generation change uses the normal full bootstrap. ACK, retention
configuration, refresh/suspend, schema upgrades, general business paths and all
worker paths are denied to these readers. Mutation routes remain governed by
their original guards, including the task-intake policy.

Each read validates the original device/inode, on-disk activation, successor
journal authority/incarnation/generation/start and exact original manifest.
Snapshot pages and BLOB fetches also validate the current source before using
their pinned baseline. Replacement, resealing or changed capture coverage fails
closed and releases retained snapshot readers. Snapshot expiry and server shutdown
also release readers. None of these observations claims current worker authority,
external effect closure or HA qualification.

Concurrent writes need an explicit writer decision about SQLite journal mode.
Activation publishes a standalone file in `DELETE` mode; an open snapshot in
that mode can delay writer commits. The read-only mount never changes it. When
concurrent snapshot serving and guarded writes are required, the separately
authorized writer must enable WAL before readers start and retain its normal
checkpoint lifecycle. WAL consumes space while a baseline reader is pinned;
the existing absolute snapshot expiry bounds that window. A baseline stays at
its original cursor while guarded commits proceed, and later exports deliver
those commits in journal order. Enabling WAL alone grants no mutation authority.

The mount reads only declared tables and scoped metadata already covered by the
activation. It does not copy account configuration or supply missing external
native files, workspace files, OAuth authority or channel carrier retirement.

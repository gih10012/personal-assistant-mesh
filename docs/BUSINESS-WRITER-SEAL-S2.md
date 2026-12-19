# Owner-operated SQLite writer seal

This S2 prerequisite retires the current declared SQLite business writer. It
does not activate another writer, change a Raft owner, enable an online switch,
or establish HA. Root owns use against an actual source database; this change
has only a synthetic local SQLite fixture.

Run a read-only inspection without opening `Store`, whose constructor can run
migrations and recover in-flight rows:

```sh
python3 -m assistant_mesh.business_writer_seal inspect --database /private/source.db
```

Prepare one original owner request JSON using the inspected journal identity:

```json
{
  "format": "amita-business-writer-seal-request/1",
  "operation_id": "original-transfer-operation",
  "source_holder": "source-holder",
  "authority": "source-authority",
  "incarnation": "copy-from-inspection",
  "generation": 3,
  "manifest_sha256": "copy-the-64-character-inspected-manifest-hash",
  "meta_keys": ["copy-the-complete-selected-key-list"]
}
```

`meta_keys` must exactly match the current explicit journal selection, sorted
and unique; the seal covers **every** currently declared table. Existing
exclusions remain exclusions. Missing or altered capture triggers, incomplete
coverage, a changed generation/manifest, and unsafe secondary meta uniqueness
are rejected before any seal is committed. Capture SQL is compared with the
same generator used by `Journal.install`, including existing installations.

```sh
python3 -m assistant_mesh.business_writer_seal seal \
  --database /private/source.db --request /private/original-seal-request.json
```

The command opens an existing database with `mode=rw`, requests FULL SQLite
synchronization, and enters `BEGIN IMMEDIATE`. Already admitted transactions
finish before it gets the writer lock. It then validates coverage, installs
persistent `BEFORE INSERT/UPDATE/DELETE` abort triggers, reads the final head,
and commits the original request and immutable receipt under that same lock.
The head is therefore the final committed head of the requested generation,
including writes admitted before the seal. There is no preliminary stop flag
or gap in which another writer can enter. Existing and new raw SQLite
connections are fenced, including `REPLACE` with recursive triggers disabled.
Covered meta keys are protected on both sides of key updates and against
implicit-rowid replacement; unselected keys and explicitly excluded tables
retain their original write scope.

The journal state, events and cells are also frozen so generation refresh and
history pruning cannot change the sealed checkpoint through ordinary DML.
Read/export and acknowledgements remain possible. Existing business/native
rows and unknown operations are retained byte for byte. A sealed source must
be inspected through the read-only CLI: restarting its old `Store` constructor
can correctly fail on its attempted covered writes. No process or native runner
is killed by this seal.

Re-submit only the identical original request after response loss. It returns
the same receipt; another operation or changed request is rejected. There is
no unseal operation. `inspect` uses `mode=ro`, one read transaction and no Store
constructor. A valid inspection returns `source_seal_sha256`, the SHA256 of
the canonical receipt before its `sha256` field is added. The receipt includes
the source holder, authority, incarnation, generation, manifest hash and
`sealed_journal_head`, ready to be referenced by the typed Raft checkpoint.
The typed row digest, two independent holder disk receipts, retained-effects
and external-dependency verification remain separate handoff prerequisites.

The intentional trust limit is a local SQL administrator: this is a persistent
SQL DML boundary. SQLite triggers cannot stop privileged `DROP/ALTER`,
`writable_schema`, internal-table edits, disabling triggers through a privileged
connection API, incremental BLOB/direct-file writes, database replacement, or
a bypass through another database. Inspection checks
the complete manifest, exact capture and seal trigger SQL, original receipt and
current head; missing/tampered evidence yields `valid: false` and no usable
source seal hash. A receipt is a local integrity record, not a signature or
independent attestation against that administrator. Native execution, OAuth,
channel sends and external side effects retain their existing guards; all
results keep `external_effects_fenced`, `execution_authorized` and `ha_qualified`
false.

The single focused fixture is `python3 -m unittest -q
tests.test_business_writer_seal`, submitted through Click Evidence with this
worktree as the absolute `workdir`. It uses temporary files only.

## Singapore to Tokyo recovery checkpoint

On December 1, 2026, Tokyo restored the transferred production snapshot to
`~/.local/state/amita-vps-migration/20261130/singapore-production-cold.sqlite3`.
The `amita-singapore-cold-restore-20261130.service` journal records successful
decompression and SQLite `quick_check` before publication. The 479,793,152-byte
mode-0400 file contains 281 task rows, 14 native session records, one unknown
outbox operation and zero unknown steering operations at the snapshot point.
The original compressed archive is retained. The separate passive replica passed
its own SQLite check with 41,301 replicated rows, and the pinned receiver entry
point imported successfully in `amita-passive-runtime-verify-20261130.service`.

For production promotion, use the final source journal position and reconcile
post-snapshot writes and external state. Prepare the signed transfer and the
target activation against that final position. Confirm authority for SQLite
commits, OAuth and iLink before starting the target production entry points.
The recovery copy is an offline input to that procedure. Preserve it when
preparing a writable candidate and keep unresolved operations in their original
state.

Alibaba Cloud reports that the Singapore instance expired at 23:59:59 on
November 30, 2026 (UTC+08:00). The laptop last synchronized at 00:02:50 on
December 1 and reached the observed journal head `14396895` in generation 3.
The remote endpoint then stopped accepting SSH. The laptop made a consistent
SQLite backup of that replica and transferred it to the read-only file
`~/.local/state/amita-vps-migration/20261130/singapore-latest-passive.sqlite3`
on Tokyo. The `amita-latest-passive-receipt-20261201.service` journal confirms
SQLite integrity, 85 covered tables, 282 task rows, and 15 native session rows.
The earlier production backup contains schema for all 85 tables and older
copies of the Claw cursor and owner context. The latest passive backup reaches
the last observed source head. Final source state, Claw metadata omitted from
replication, and external in-flight effects require separate evidence before
transferring production authority.

Tokyo also materialized those 85 tables into
`~/.local/state/amita-vps-migration/20261130/singapore-observed-recovery.sqlite3`
using the earlier production schema and the last observed replica data. The
`amita-observed-recovery-20261201.service` journal records the typed row digest
and successful reconstruction at head `14396895`. The read-only recovery file
contains 282 tasks, 15 native session records, 7,172 native history chunks, and
the original unknown outbox operation. The materializer verifies the rebuilt
rows against the passive replica and emits an observed checkpoint. Production
promotion uses the separately verified sealed-source checkpoint and writer grant.

On December 1, 2026, the Alibaba Cloud console allowed a free snapshot of the
expired Singapore system disk. Snapshot `AMITA-recovery-20261201` and its
Singapore custom image `AMITA-recovery-sg-20261201` were created. The console
confirmed the completed copy `AMITA-recovery-tokyo-20261201` in Alibaba Cloud's
Tokyo region, retaining the image separately from the expired Singapore instance.
This backup is separate from the running Tencent Cloud Tokyo system.

The Singapore instance's renewal console quoted ¥56 for one month with automatic
renewal off. The minimum quoted period was one month. The Alibaba Cloud source
uses a BaoTa application image, and Alibaba Cloud documents that custom images
derived from application images cannot be exported. Read the old disk through
an authorized restore or a renewed original instance. Keep the existing Tokyo
SQLite backups as recovery inputs. Recover the original Claw and gateway state
from the full disk before promoting the Tokyo authority, and reconcile each
original in-flight operation against the recovered receipts.

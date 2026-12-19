# Real Raft WASM host candidate

This isolated host runs the actual upstream raft-rs `Voter` from successful
[run 43153105993](https://github.com/gih10012/personal-assistant-mesh/actions/runs/43153105993),
source `9ed4aa8`, module SHA256
`5478f7883b27f9c1c52f060f957095193402a853cdb7c35eb5ac12484993ce50`.
The previous research branch and its native/WASM single-vote receipts remain
unchanged. No Rust rebuild, Cloudflare deployment, business ledger or model is
part of this directory. Source code and candidate files are distinct from a
qualified production quorum or business-effect fencing.

## Runtime and persistence

`driver.mjs` is the same pure ESM driver on Node and a SQLite Durable Object.
Members are exactly `[1,2,3]`. The driver uses `codec.mjs` to encode actual
upstream protobuf `MsgPropose`/normal entries, checked against the
[pinned official proto](https://github.com/tikv/raft-rs/blob/v0.7.0/proto/proto/eraftpb.proto).
The Rust RawNode performs elections, replication, term/vote rules and majority
commit. Local status exposes persisted term/commit/applied, original digest
receipts and an explicitly nonauthoritative leader hint. It issues no lease,
coordinator permission, ReadIndex guarantee or Shell/OAuth/iLink fencing grant.

Normal log entries support opaque digest receipts and controlled business
writer transfers. Existing `{format:"amita-quorum-digest/1",operation_id,digest}`
operations accept a 64-character lowercase hex digest. Repeating the original
operation and digest returns the original receipt. Conflicting committed v1
digests retain a hold. Legacy receipts confer no writer epoch.

Before calling `persisted(sequence)`, every nonempty Ready HardState/log batch
is atomically saved and synchronized. No outgoing message is sent at this point.
The matching `persisted()` output is normalized, LightReady commit-index changes
are saved back into HardState, and digest receipts, applied index, authenticated
outbox and receive deduplication are saved together before any ACK or transport.
Empty committed leader/no-op entries advance applied too. Only after this durable
barrier does `applied(index)` release RawNode's apply gate. Empty Ready storage
batches do not cause an unnecessary first save.

A failed store poisons the volatile RawNode. Reconstruction uses the original
stable JSON and first drains committed entries. An unfinished persisted Ready
retains its original input and replays that input after restore; it never claims
that an unknown response was delivered. Peer retries use the same signed sequence.
Once produced, outbox packets remain durable until an authenticated matching ACK;
network errors never silently remove them. ACK deletion for both peers is batched.
Before allocating a sequence, the driver coalesces a new `MsgHeartbeat` when
its wire bytes match the last queued packet for that recipient. The original
signed packet remains in its place until its matching ACK arrives.
Transport never holds the driver mutation queue across a reciprocal request.

Wire packets bind format, group, scope, sender, recipient, monotonically ordered
per-recipient sequence and protobuf bytes with pairwise HMAC-SHA256. ACKs are
signed too. Replay permits only the identical original packet in a bounded
64-receipt window. Messages are at most 32 KiB, HTTP bodies 48 KiB, the normal
outbox 256 packets, uncompressed log 2048 entries/1 MiB, state 4 MiB. Limits stop
the affected candidate; there is no paid fallback or business-state cleanup.

The hosted artifact requires an uncompacted store and rejects peer snapshots.
The host limits u64 values to JavaScript's exact integer range. Both artifact
paths require normal entries and the same static voter set.

## Local Node snapshot candidate

Set `snapshot_artifact_directory` in the private Node config to the absolute
directory containing the `ARTIFACTS.json` manifest and `wasm/` from the local
`f6587b3` build. Select a single artifact directory per voter. The loader pins
the source commit, generated JS, ESM package metadata and WASM independently of
the supplied manifest. An upgraded voter can receive snapshots while local
compaction is disabled. Roll one voter at a time, keep the original stores,
and verify `snapshot_capable: true` on all members through their existing
authenticated management endpoints. Set `snapshot_compaction_enabled: true`
in a private Node config only after that check. The hosted builder uses the
original `9ed4aa8` artifact.

Send an operator-authenticated `POST /raft/manage` with the member's
`{group,scope,member,action:"compact"}`. A successful response gives the applied
index, remaining suffix entry count and protobuf snapshot size. The voter
prepares a checkpoint at a newer applied index and synchronizes the snapshot
and retained suffix before acknowledging compaction to the core. A lagging
voter can receive that checkpoint on the original authenticated peer queue.
The recipient checks its applied history and synchronizes the replacement log,
FSM and applied index before advancing Ready. A second durable save finishes
the original peer operation and queues the Raft response before a transport ACK.

The checkpoint preserves original operation receipts, both writer grants and
an open replica-writer reservation. The FSM payload is limited to 24 KiB and
includes the first committed proposal for each original operation ID. If the
full history exceeds that limit, `compact` returns
`raft_voter_complete_checkpoint_exceeds_snapshot_budget`. This candidate
requires enough space for the complete receipt history at every checkpoint.

In a source checkout, point `AMITA_RAFT_SNAPSHOT_ARTIFACT` at that build and
use `node --test deploy/raft-voter/owner-smoke.mjs` in the coordinated Click
window. The fixture pauses a leader-emitted snapshot at a lagging voter,
interrupts both durable saves, and verifies the original ACK and suffix replay
after restart.

## Controlled business writer transfers

`POST /raft/manage` with `action: "propose"` accepts an
`amita-replica-writer-transfer/1` command on a voter with the optional private
`owner_command_key` configured. This bearer may submit transfers and read
status, owner and original receipts. The existing operator may manage the
voter, submit opaque digest proposals and read the same local views. Configure
a distinct 64-character lowercase hex owner key on explicitly chosen command
entrances only. All three trusted members must understand the wire format
before a holder submits the first typed entry.

The typed command contains the exact original `operation_id`, voter `group`
and `scope`, `role: "replica_writer"`, `previous: {owner,epoch,head}`,
`next_owner`, `next_epoch`, `checkpoint` and `checkpoint_sha256`. The first
explicit transfer uses `previous.owner = null`, epoch and head index zero,
and a head SHA256 of 64 zeroes. It identifies the sealed source holder in the
checkpoint. Each later command must name the current holder, epoch and head
pair and increment the epoch by exactly one. The new head binds the actual
Raft entry index and SHA256 of the complete canonical request. The Raft term
is recorded separately on the immutable receipt.

Each checkpoint binds these fields:

- `authority`, `incarnation`, `generation`, `manifest_sha256`,
  `sealed_journal_head` and `typed_rows_sha256` identify the sealed data.
- `external_dependencies_manifest_sha256`, `worker_claim_protocol`
  (`amita-worker-claim/1`) and `retained_effects_sha256` preserve evidence
  references for outstanding claims, native work, external effects and unknowns.
- `source_holder`, `source_seal_sha256` and two distinct `holder_receipts`
  identify the old writer seal and the independent disk receipts. The array
  contains exactly the source and target, sorted by ASCII holder ID, each
  with `{holder,sha256}`. Every digest uses 64 lowercase hex characters.

Hash the UTF-8 bytes of compact JSON with sorted object keys at every level
and array order preserved. The checkpoint hash covers every field, including
both receipt digests. The request hash additionally covers the format, original
operation, group, role, scope, predecessor and successor. A submission response
of `submitted_not_commit_receipt` can precede loss of the original operation.
After a lost response, read `action: "receipt"` with that `operation_id`.
A missing local receipt returns `unknown_here`. A recorded receipt identifies
the exact request hash. An eligible committed transfer returns `applied`,
and a stale predecessor returns a durable `rejected` receipt. Keep the same
operation identity for reconciliation. Previously committed IDs stay occupied
across both formats.

`action: "owner"` returns the member's locally durable applied current state
and applied index. A historical grant remains queryable after its successor.
The voter stores the current grant, receipt, applied index and peer outbox
atomically. Reconstruction replays the snapshot and applied log suffix to
verify grants, reservations and receipts. The hosted build replays the
complete applied log. A missing row requires recovery of the original store.

These commands commit control data. Assemble the proposal from signed disk
witnesses using the workflow below. A local read may lag the quorum. Business
consumers must keep their original execution guards. All status responses
continue to report `business_fencing: false` and `ha_qualified: false`.

The focused local acceptance uses `node --test owner-smoke.mjs` in the assembled
candidate. In a source checkout set `AMITA_RAFT_ARTIFACT` to the original
download directory. The test uses the pinned WASM, real local fsync/SQLite
stores, authenticated management calls and an interrupted apply boundary.

### Reserve and settle a replica writer mutation

Upgrade all voters before proposing either format with the owner command
credential. A reservation uses the original business operation ID. For example,
a reserve proposal for an existing grant has this shape (replace the digest
placeholders with 64 lowercase hexadecimal characters).

```json
{
  "format": "amita-replica-writer-reserve/1",
  "operation_id": "update-17",
  "group": "example",
  "scope": "business",
  "role": "replica_writer",
  "grant": {"owner": "laptop", "epoch": 2, "head": {"index": 12, "sha256": "<transfer-request-sha256>"}},
  "mutation_sha256": "<canonical-business-request-sha256>"
}
```

The FSM compares the complete grant and records one open reservation. Any
subsequent transfer of that role or competing reserve receives an immutable
rejection. Other roles proceed independently. The status field
`replica_writer_reservation` contains the open operation ID or null. A
reservation receipt remains historical after settlement. A writer admitting a
local mutation must independently confirm the same applied reservation
receipt, open ID and grant on a majority, then reconcile the original local
transaction before execution. The local store must serialize retries and
record the original ID and digest in the same transaction as the mutation.

Submit `amita-replica-writer-settle/1` with the original group, role, scope,
grant and mutation digest. Give the settlement its own stable `operation_id`
and set `reservation_operation_id` to the original reserve ID. Include
`outcome` (`committed` or `not_executed`) and `evidence_sha256`, the hash of
the retained durable outcome record for that exact operation. The owner
command submitter attests to this evidence. A nonexecution record must also
exclude any later local execution of that reservation. Voters verify the
matching open ID, grant and digest and retain the outcome and evidence hash
on the settlement receipt. They cannot verify an external database record.

Persist both command IDs before submission. Reconcile a missing response by
reading the original IDs and retrying the exact commands as needed. A missing
local transaction or receipt, a timeout and a restart leave an unknown
operation reserved. An exact retry returns the original durable command
receipt and never reopens a settled operation. The guarded task-pause mount
below adds SQLite execution, deduplication and settlement evidence for one
reserved operation.

Python clients can call
`assistant_mesh.business_writer_reservation.confirm_replica_mutation(transfer,
command, voters, command_member=member, owner_token_file=path)`. Supply the
original verified transfer, the persisted reserve or settlement, and the
activation voter configuration. The owner token is restricted to the selected
command entrance. The client uses the configured operator tokens to read
receipts and submit a fresh barrier after the command appears in the log.
Two voters must agree on the exact current transfer, command receipt, barrier
and open reservation. A settlement also checks the original reserve receipt.
An unconfirmed result retains the original command ID for reconciliation.
`reservation_confirmed` supplies the Raft proof for the local transaction
guard. `settlement_confirmed` reports the outcome recorded by the voters.

### Commit one reserved local task pause

An activated holder can call
`ActivatedLedger.commit_reserved_task_pause(activation, transfer, reservation,
task_id, local_holder=holder, voters=voters, command_member=member,
owner_token_file=path)` directly on the class. Supply the locally pinned
activation, original verified transfer and configured local holder identity.
The reservation's mutation hash covers canonical JSON with exactly
`{"format":"amita-business-task-pause/1","task_id":"<original task>"}`.

The helper checks the original activation on the opened ledger, successor
journal identity and capture triggers, then obtains fresh majority admission.
It appends a durable start marker under the SQLite write lock. Only the caller
that created that marker can apply the existing task-pause transition. A
second transaction commits the task row, journal changes and insert-only
outcome receipt together. Both markers use the replicated `agent_actions`
table, including on existing activated ledgers. An exact retry returns the
original receipt or a retained unknown for a started operation.

To prepare an operation that can be withdrawn, call
`business_writer_commit.capture_task_pause_source` on its original activated
ledger. Save the returned source file pin with the original intent before
dispatch. `ActivatedLedger.prevent_reserved_task_pause` uses that exact pin
and a fresh majority admission. Under the SQLite write lock it claims the
same unique key used by the start marker and records `not_executed`. A later
commit returns this terminal receipt. An existing start keeps its original
committed or unknown outcome. A replaced file cannot produce this evidence
using the saved source pin. Keep the receipt digest for the matching Raft
settlement.

Use `business_writer_commit.inspect_task_pause` to reconcile a missing response
with the same activation, transfer, reservation, task ID and local holder.
A missing commit receipt leaves the original operation unknown. Preserve its
reservation through recovery. A committed result supplies `evidence_sha256`
for the separately submitted matching settlement. A task pause updates the
local ledger. Worker observation of the new epoch and native quiescence still
require their existing runtime evidence.

### Serve the original pause over operator HTTP

Use the normal `python3 -m assistant_mesh --config /private/server.json serve`
entry point with `activated_ledger_guard` set to an absolute path in the private
server configuration. Configure the loopback `port` and an operator entry in
`peers` with its bearer token file. The guard mounts only this operation's
pause and receipt lookup. Ordinary server mode rejects canonical activated
ledger paths and files that carry the activation marker before opening `Store`.

Save the guard as mode `0600` with these fields.

```json
{
  "format": "amita-business-writer-http-pause/1",
  "startup_policy": "/private/startup-policy.json",
  "task_id": "original-task",
  "reservation": {
    "format": "amita-replica-writer-reserve/1",
    "operation_id": "original-pause",
    "role": "replica_writer",
    "group": "original-group",
    "scope": "original-scope",
    "grant": {"owner": "target-holder", "epoch": 1, "head": {"index": 1, "sha256": "<original-transfer-digest>"}},
    "mutation_sha256": "<canonical-pause-digest>"
  },
  "original_source": {
    "format": "amita-business-writer-source-file/1",
    "activation_sha256": "<original-activation-digest>",
    "reservation_sha256": "<original-reserve-digest>",
    "device": 0,
    "inode": 1
  },
  "command_member": 1,
  "owner_token_file": "/private/voter-owner.token"
}
```

Reuse the [startup policy](#preflight-the-activated-business-ledger) for the
same signed transfer and activation. Persist the exact reserve command and
copy the object returned by `capture_task_pause_source` into `original_source`
before the first dispatch. If the server configuration includes a
`database` or `node_id`, use the policy's database path and holder. Startup
checks the local evidence read-only. On execution the pause helper submits
only the persisted reservation if needed and requires a fresh matching
majority before starting a local mutation.

Send `POST /v1/task/control` with
`{"id":"original-task","command":"pause","operation_id":"original-pause"}` and
the operator bearer. Query `POST /v1/task/status` with
`{"id":"original-task","operation_id":"original-pause"}` to reconcile without
contacting voters. A terminal result returns the durable receipt and
`evidence_sha256`. `status: unknown` keeps the original operation ID and may
include a majority or ledger error reason. Keep the same reservation and source
pin across retries. Submit any matching Raft settlement separately.

Using the original private operator config and persisted IDs:

```sh
python3 -m assistant_mesh.cli --config /private/operator.json task-pause \
  --task-id original-task --operation-id original-pause
python3 -m assistant_mesh.cli --config /private/operator.json task-status \
  --task-id original-task --operation-id original-pause
```

The CLI checks the guarded status endpoint before sending a pause command. A
transient connection failure leaves the original operation unknown and returns
exit status 2. A terminal response must bind both IDs and the receipt digest.

This mount leaves the channel and general writer runtime stopped. Worker
authority and quiescence, other mutations, external dispatch and HA qualification
require their own integration.

### Admit one original operator root task

Use the same activated ledger and signed startup policy. The creation guard
uses `format: amita-business-writer-http-create/1` and replaces the pause
guard's `task_id` field with the original typed `task` object.

```json
{
  "format": "amita-business-task-create/1",
  "task_id": "original-task",
  "request_id": "original-request",
  "input": "Original operator task",
  "required": ["leader"],
  "context": {}
}
```

Set the original reserve command's `mutation_sha256` to the canonical digest
of the complete task object. Capture and persist the local source pin with
`business_writer_commit.capture_task_create_source(activation, transfer,
reservation, task, local_holder=holder)`. Install the exact task, reserve
command and source pin in the private guard. Its operator routes are
`POST /v1/tasks` with `id`, `request_id`, `operation_id`, `input`, `required`
and `context`, and `POST /v1/task/status` with the three original IDs.

The CLI payload file holds `input`, `required` and `context`.

```sh
python3 -m assistant_mesh.cli --config /private/operator.json task-create \
  --task-id original-task --request-id original-request --operation-id original-create \
  --payload-file /private/task-content.json
python3 -m assistant_mesh.cli --config /private/operator.json task-status \
  --task-id original-task --request-id original-request --operation-id original-create
```

The first SQLite transaction claims the original task and request IDs with
the durable start marker. The second transaction creates the pending root
task and commits its receipt with the journal updates. An interrupted start
retains both IDs and reports `unknown`. A committed receipt supplies
`evidence_sha256` for the separately submitted Raft settlement. Local
`inspect_task_create` and `prevent_task_create` reconcile or record terminal
nonexecution using the same activation, reservation, task object and source pin.

### Reconcile and release a guarded reservation

Call authenticated `POST /v1/task/settle` with the original identifiers used
for `/v1/task/status`. The activated guard reads the pinned SQLite record and
uses its exact evidence digest to submit the matching Raft settlement. A
confirmed response returns `settled`, the original outcome and the majority
confirmed settlement receipt. When a request or response is interrupted, the
same identifiers preserve the same settlement operation. An unknown local
outcome leaves the reservation held.

### Mount one guarded Worker report

Use guard format `amita-business-writer-http-worker-report/1`. Replace the
task field with `report`, a private `amita-business-worker-report/1` object
containing `task_id`, `update_id`, `node`, `epoch`, `checkpoint`, `result`,
`status`, and the original `notification_mode`. Hash that complete object
as the Raft mutation and pin the original writer with
`capture_worker_report_source`.

Only the configured worker identity can submit `POST /v1/task/update` with
`id`, `update_id`, `epoch`, `operation_id`, `checkpoint`, `result`, and
`status`. The worker or operator can inspect and settle with just those four
identifiers. The existing task lease and Leader epoch checks run in the
commit transaction. An unknown reply keeps the original update ID. Only a
committed or explicitly not-executed receipt can settle the reservation.
Reporting on tasks with a phone, Claw, Chat or remote delegation hook
requires its original receiver. This mount covers core task reports.

### Admit one exact Worker claim

Use a private `amita-business-writer-http-worker-claim/1` guard with the same
startup policy, original source pin, voter command member and owner token file
as the other guards. The signed business manifest must cover
`worker_claim_receipts`. Configure one `worker` bearer for the exact Worker
node in `peers`.

Save `claim` with format `amita-business-worker-claim/1` and fields `claim_id`,
`worker_node`, `task_id`, `source_epoch` and `capabilities`. Generate the
original `claim_id` with `worker_claim_receipts.exact_claim_id(task_id)` and
persist it before dispatch. Use the same claim ID for the reservation
`operation_id`, with `mutation_sha256` set to the canonical digest of `claim`.
Save the original source pin from `capture_worker_claim_source`. The claim
submission is fresh presence for the explicitly configured capabilities under
the majority-confirmed reservation. The Store verifies the exact task and
predecessor epoch and records any assignment at the next task epoch.

Submit `POST /v1/worker-claim` with the original `claim_id`, `task_id` and
`source_epoch`. Only the committing call can receive a task, and
`confirm_worker_claim` checks the original Worker, task and epoch before use.
Reconcile a missing response with `POST /v1/worker-claim/receipt` using the same
`claim_id`. Keep an unknown response on that ID. Read-back and duplicates
return receipt evidence without a task payload. `POST /v1/worker-claim/settle`
with the same `claim_id` releases only an operation with a durable activated
ledger receipt and a confirmed majority settlement. A replicated original
Worker receipt remains readable under its own ID and cannot release a new
reservation. Native execution also needs a Worker configured to use the
guarded claim and the separately guarded runtime update path.

A private receiver can load an array of paths in `activated_ledger_guard`
to mount these original operations on one listener. All entries must use the
same activated database and transfer, with distinct original operation IDs.
The receiver selects claims by `claim_id` and other mutations by
`operation_id`. Each entry still authenticates the caller and validates the
complete original request. A claimed task may report after settling its
claim reservation and obtaining the report's separate reservation.

### Accept new operator root tasks

Add an `amita-business-writer-http-task-intake/1` policy when the same
activated ledger should accept new root tasks without preparing each guard by
hand. Its fields are `format`, `startup_policy`, `command_member`,
`owner_token_file`, `intent_directory`, and `ledger_file`. The directory must
be an existing owner-only directory outside Git. The ledger file pin contains
the original activation JSON's canonical `activation_sha256` and the
activated file's `device` and `inode`. Preserve the intent directory and
ledger together when maintaining this holder.

Using the existing guarded `task-create` CLI or authenticated
`POST /v1/tasks`, supply the original task ID, request ID, operation ID,
input, requirements and context. The server persists the exact request and
writer file pin before contacting voters. After a terminal result, it tries
to settle from the saved receipt. A lost acknowledgement is reconciled with
the same IDs through `/v1/task/status` and, if settlement remains unknown,
`/v1/task/settle`. This policy creates pending roots in the activated
ledger. Workers and public entry processes need their own qualified routes.

### Enroll Workers for new claims and reports

Add a private `amita-business-writer-http-worker-intake/1` policy alongside
the operator intake. Use the same `startup_policy`, `command_member`,
`owner_token_file`, `intent_directory`, and `ledger_file` fields. Add a
`workers` object mapping each authorized node ID to its capabilities, e.g.
`{"worker-a":["compute"],"worker-b":["leader"]}`. Each node needs exactly
one `worker` bearer in the receiver's `peers`. Only configure eligible
Workers. The server takes the node from authentication and the capabilities
from this policy. The manifest must cover `worker_claim_receipts`, `nodes`,
`leader` and `outbox`. Existing operation-specific guards take precedence.

Persist the original Worker poll ID (`c1-<unix-seconds>-<32-lowercase-hex>`)
before sending `POST /v1/worker-claim` with just `claim_id`. An exact
`c2` claim also supplies `task_id` and `source_epoch` as described above.
The receiver saves the intent before reserving it. The committing transaction
selects an eligible pending core task under the usual lease and resource
checks and records the assignment or empty result. Tasks requiring the
entrance, remote delegation or phone runtime stay with their original
receiver. Only a fresh confirmed assignment can start work. Use
`worker_claim_receipts.confirm` for polls and `confirm_worker_claim` for
exact assignments. Duplicates and receipt queries return evidence only.

Use the guarded `/v1/task/update` payload above with the assigned ID and
epoch and a durable update ID and operation ID per report. The receiver
requires a matching assignment receipt and uses private notification mode.
After committing a claim or committing or rejecting a reserved report,
the receiver attempts settlement. Use the original receipt and settlement
routes to reconcile a lost reply. A claim receipt lookup accepts
`reconcile: true` to inspect whether the original lease has been fenced.
Retain missing outcomes under their original IDs. This listener still
requires a client implementing the guarded report protocol and exposes
no general Worker or external delivery routes.

### Prepare the target SQLite candidate

`CheckpointMismatch.diagnostic` can report the replica's observed head as behind
(`replica_observed_head_behind_expected`) or ahead (`replica_observed_head_ahead_of_expected`).
This is guidance only; it changes neither the witness gate nor the required proof.

On the target, use an authenticated Source witness for the sealed journal head.
Compare it with the target's passive replica witness and save the six matching
fields from `assistant_mesh.business_checkpoint.compare_checkpoints` as private
JSON. While the source is reachable, export its exact covered schema to a
private new file and bring the file and receipt to the target through an
authenticated owner route:

```sh
python3 -m assistant_mesh.business_recovery_template \
  --database /private/source.db --destination /private/empty-schema.db
```

This reads the active journal and its capture triggers in one SQLite snapshot.
The receipt identifies the authority, incarnation, generation, manifest and
schema digest. The exported database contains the covered table and index
definitions. Keep an exported template for every manifest the standby may
observe. Prepare the candidate in a private directory with a fresh file name:

```sh
python3 -m assistant_mesh.business_recovery \
  --replica passive.db --schema-template empty-schema.db \
  --checkpoint sealed-checkpoint.json --destination private/candidate.db
```

The command imports typed rows at the exact sealed position and recomputes
their digest from the new SQLite file. It publishes read-only via atomic
no-replace creation. Scoped `meta` keys, original task IDs, unknowns and
declared native history chunks keep their original values. The receipt reports
the SQL schema digest separately. Activation still requires the applied writer
grant and verification of external dependencies, runtime configuration and
retained effects. Keep this candidate outside configured authority paths.

### Bind the signed disk witnesses to the same transfer

Before preparing the plan, use the [sealed writer preservation
inventory](../../docs/BUSINESS-WRITER-INVENTORY.md) to bind original task/native,
action/claim and outbound evidence without copying its private payload. Its
compact dependency and retained-effects files supply the two existing plan
digests. They identify preservation work; external readiness and effect closure
remain unverified.

Keep a private plan JSON with the original `operation_id`, `group`, `scope`,
`source_holder`, `next_owner`, `previous`, `external_dependencies_manifest_sha256`
and `retained_effects_sha256`. Use the predecessor from the existing Raft owner
state. Bind the separately verified dependency and effect documents by digest.
Each holder signs on its own node with its pinned Ed25519 identity key. The
operator installs the public keys through the trusted node configuration.

1. Run `python3 -m assistant_mesh.business_writer_handoff source --plan plan.json
   --database old.db --private-key SOURCE_KEY > source.json`. The source reads
   the original seal and final typed rows in the same SQLite snapshot.
2. Use `source.json`'s `body.evidence.checkpoint` to prepare the target database
   as above. Run `python3 -m assistant_mesh.business_writer_handoff target
   --plan plan.json --source source.json --source-public-key SOURCE_PUB
   --replica passive.db --template empty-schema.db --candidate private/candidate.db
   --private-key TARGET_KEY > target.json`. The target verifies the source
   signature and rereads the candidate rows and schema before signing.
3. Run `python3 -m assistant_mesh.business_writer_handoff assemble --plan plan.json
   --source source.json --target target.json --source-public-key SOURCE_PUB
   --target-public-key TARGET_PUB > proposal.json`. Keep both signed envelopes
   with the original plan and proposal for later receipt reconciliation. Submit
   the proposal through the existing owner command interface.

The assembled proposal binds the two disk observations and external evidence
references. Opening the target for writes still requires verifying the current
applied Raft grant, the referenced external evidence and existing execution
guards. A successful assembly leaves both database paths as they were.

### Activate the replicated SQLite ledger

After the original proposal commits, run `python3 -m
assistant_mesh.business_writer_activation activate` on the target. Provide the
same `--plan`, `--source`, `--target`, and two public keys, the original
`--replica`, `--template`, and `--candidate`, a private `--writer-directory`, the
two original JSON files as `--dependencies` and `--retained-effects`, and a
private `--voter-config`. The config contains `voters`, a list of independently
configured members with `member`, `control_url` and `token_file`. A voter may
also use `unix_socket`. The token is the existing operator credential for the
status read and opaque barrier.

The command verifies the signed candidate and the bound external document
digests. It publishes the ledger only after two voters report the same current
grant and a fresh Raft entry ordered after it. The new file keeps the original
authority and incarnation, starts a successor journal generation at the sealed
head, and keeps the activation receipt in SQLite. `inspect --database PATH`
recovers that receipt after an interrupted command response. The original
operation's destination file is never replaced.

Activation retains inherited running and continuing attempts for review,
including attempts whose last checkpoint does not acknowledge a native effect.
It preserves their task ID, execution epoch, source identity and checkpoint
fields, and records the source checkpoint digest. A pre-existing owner pause
persists. The existing task status route reports a handoff review reason. The
original lease cannot write to the destination, and admission blocks reuse of
the held native scope while independent work can proceed. The authenticated
native review path can release a hold using original runtime closure and
history. A task lacking enough original evidence remains held.

Use this to activate the replicated ledger during a controlled handoff. It
does not verify the semantics of external records or start native work, OAuth,
channel delivery or the production service. Those runtimes need their existing
separate fences and actual dependency verification before startup.

### Preflight the activated business ledger

On the target, run the preflight as the owner of the activated SQLite file.
Assemble a private `startup-policy.json` from the original transfer documents
and the saved `activate` output. After a lost activation response, recover the
same output using `business_writer_activation inspect --database PATH` and
reconcile it with the original operation before pinning it. Use trusted local
directories and absolute, non-symlink paths for the policy and its files.
Set the policy and private inputs to mode `0600`. Public keys must be owned by
the operator and unwritable by group or other users.

```json
{
  "format": "amita-business-writer-startup-policy/1",
  "holder": "target-holder",
  "activation_sha256": "hash-of-the-original-activation-JSON",
  "sole_live_grant": {
    "owner": "target-holder",
    "epoch": 1,
    "head": {"index": 1, "sha256": "hash-of-the-original-transfer-proposal"}
  },
  "database": "/private/writer/activated-ledger.db",
  "activation": "/private/original-activation.json",
  "plan": "/private/original-plan.json",
  "source": "/private/original-source.json",
  "target": "/private/original-target.json",
  "source_public_key": "/private/trusted-source.pub",
  "target_public_key": "/private/trusted-target.pub",
  "dependencies": "/private/original-dependencies.json",
  "retained_effects": "/private/original-retained-effects.json",
  "voter_config": "/private/voters.json"
}
```

Copy `database` from the activation output and `sole_live_grant` from its
`receipt.grant`. Compute `activation_sha256` with
`assistant_mesh.business_journal.digest` on the parsed activation JSON,
including `database`. The digest covers canonical JSON, independent of file
indentation. Reuse the activation voter configuration with at least two
independently configured voters and their operator credentials.

```sh
python3 -m assistant_mesh.business_writer_startup --config /private/startup-policy.json
```

The command verifies both original Ed25519 witnesses, the bound evidence
digests, and the pinned activation proof against the on-disk successor journal.
It then submits an opaque Raft digest barrier and requires two authenticated
voters to report the exact original receipt as their current grant and the
same durable applied barrier ordered after activation. It rechecks the local
database after quorum confirmation. The command opens SQLite read-only and
does not construct `Store` or start any process that serves the ledger.

Exit code `0` returns `status: preflight_only` and the barrier evidence. Exit
code `2` returns `status: denied` with a reason. A denial after contacting the
voters can leave an opaque barrier in their log. Use this as a one-shot
operator check. General startup authorization, external execution and HA
qualification remain false. Source runtime retirement, external dependency
semantics and fencing for other mutations still require runtime integration.

### Independent OAuth writer role

`amita-oauth-writer-transfer/1` controls `oauth_writer`, with its own owner,
epoch and applied head in the same group. It binds the exact source retirement,
OAuth policy, bundle, source tree and prepared target hashes, with two
independent holder witnesses. The control envelope and authorization are the
same as for the business writer, including the separate owner command
credential and original operation IDs. An OAuth transfer does not advance
the business writer. The `owner` action accepts `role: "oauth_writer"`, and
the original receipt uses `amita-oauth-writer-receipt/1`.

Use `assistant_mesh.oauth_writer_handoff` to generate the private signed
source and inactive target witnesses and assemble the proposal. Its `confirm`
action commits a new read barrier and verifies the still-current named grant
on two voters. The target's normal [OAuth lifespan](../../docs/CHAT-GITHUB-OAUTH.md#start-the-target-with-its-current-oauth-grant)
also verifies a fresh barrier before serving. Outside dependencies still
need the original service bindings. Upgrade all voting members before
submitting the new typed command to a group.

### Commit-time fencing still required

`business_writer_activation inspect` returns the original activation receipt,
including its historical writer epoch. The startup preflight checks that grant
against a fresh majority observation. The recovery status and receipt paths
serve last-observed copies with `live: false`. They use the source journal
generation and head for provenance. The ordinary `/v1/status`,
`/v1/task/status` and `/v1/notify/status` paths use `server.API`'s incumbent
`Store`. They have no activated-ledger authority binding. Keep these contracts
while the activated ledger has no live read path. If a live path is wired in,
have it bind the requested `(role, owner, epoch, head)` and use a fresh majority
observation with the pinned ledger. An old receipt remains queryable as history.

The replica writer now has a durable reservation for one admitted mutation or
bounded batch. A majority observation alone leaves time for a successor
transfer to apply before the old writer's local commit. The reservation makes
the mutation and the transfer mutually exclusive in the same Raft state machine.

1. The voter code durably applies and replays the reservation and its
   settlement. It rejects role transfer while a reservation is open and
   preserves exact retries across restart. Consumers still need to confirm
   majority application before admitting local mutation and produce durable
   evidence of commit or nonexecution before settling. Keep unknown outcomes
   on the original operation and upgrade all voters before using these commands.
2. Inject the activated business store in `server.API` before the default
   `Store` constructor can migrate or recover rows. `Store.transaction` owns
   `BEGIN IMMEDIATE` and `db.commit()`. Keep the reservation open through that
   commit and store its receipt in the same transaction as the business rows
   and journal changes. Record it durably before settling the reservation.
   Move pure queries to separate read-only snapshots so status polling needs
   no mutation reservation. Cover constructor migrations, business journal
   maintenance and any tools opening the activated path through raw SQLite.
   Seal the old source under its existing SQLite writer lock and preserve the
   old runtime and external-effect retirement requirements.
3. For OAuth, hold the reservation across the whole stateful operation through
   `MigrationBoundary` in `oauth_state_boundary.py`. Keep the existing
   directory writer lock, `/token` serialization and tracking of provider and
   FileTreeStore work, including nested and detached SDK I/O and reads that
   initialize state. OAuth state spans multiple FileTree writes. Before
   settling across a crash, the runtime needs a durable operation record that
   establishes completion across the affected files and original response.
   A crash without that evidence holds the role until reconciliation. Keep
   using `freeze` and the durable retirement receipt for controlled handoff.

The focused pinned-WASM test covers an unresolved reservation across restart,
a rejected successor transfer, an interrupted settlement save, and the eventual
successor grant. Measure log and hosted-voter budget before choosing a
production reservation rate. The hosted artifact has a hard log capacity
limit. Native processes, upstream OAuth requests and channel effects
retain their original per-operation reconciliation rules.

## Candidate assembly

`build-candidate.mjs` takes a new absolute private destination. It copies only
the explicit host source list at its committed Git revision, the five pinned
WASM/glue/type/ESM files, original hosted manifest/recovery receipt, and public
license files allowlisted and hashed by that manifest. It never traverses or
uploads private configurations, source histories or native binaries. Its new
`CANDIDATE-MANIFEST.json` binds all copied bytes and the original hosted manifest
hash. No Rust toolchain or account access is needed.

```sh
node deploy/raft-voter/build-candidate.mjs --artifact-root /ABSOLUTE/ORIGINAL-DOWNLOADED-ARTIFACT --destination /ABSOLUTE/NEW-PRIVATE-CANDIDATE
```

`node smoke.mjs` in the assembled candidate runs one bounded actual three-voter
acceptance with in-memory authenticated transport, file fsync plus real Node
SQLite WAL/FULL stores, restart, minority isolation, two-member replacement
election and log reconciliation. It performs no network access. Run it only in
Root's coordinated Click window. It does not repeat the old single-vote CI case
and does not claim real Cloudflare or cross-host acceptance.

## Node entrance

`node node.mjs /ABSOLUTE/EXISTING_PRIVATE_CONFIG.json` requires Node with
`node:sqlite` if SQLite is selected. The configuration must be owned by the
current user, mode 600; state directory mode 700. File writes use exclusive
temporary files, fsync, atomic rename and directory fsync. SQLite uses WAL and
`synchronous=FULL`. Both use the same local Linux lock as the outbox recovery
command. The host needs util-linux `flock`, machine ID and procfs. The Node
process holds an exclusive kernel lock on `voter.lock.guard` until it closes or
exits. Keep that file and the state directory in place during operation.

The private `voter.lock` marker also excludes older executables. A new
executable can reclaim a v2 marker after acquiring the kernel lock and proving
the original process is gone from the same local storage. An ambiguous marker,
including a v1 PID-only marker, stays in place. For v1 recovery, stop the exact
service, establish that its original writer has exited and preserve the marker
before retiring it. Use the upgraded voter or outbox tool for automatic v2
orphan recovery. Running DB files are not restored/copied.

Private configuration structure (angle-bracket values are invalid placeholders,
not usable public credentials):

```json
{
  "storage": "file",
  "state_directory": "/ABSOLUTE/NEW-PRIVATE-VOTER-STATE",
  "artifact_directory": "/ABSOLUTE/CANDIDATE/artifact",
  "listen": {"host":"127.0.0.1","port":18763},
  "voter": {
    "group":"<OWNER-APPROVED-GROUP>","scope":"<EXACT-CONTROL-SCOPE>","member":1,
    "links":{"2":"<EXISTING-PAIR-1-2-HMAC-HEX>","3":"<EXISTING-PAIR-1-3-HMAC-HEX>"},
    "operator_key":"<EXISTING-NARROW-OPERATOR-HEX>",
    "peers":{"2":"https://<EXISTING-PEER-2-INGRESS>/raft/peer","3":"https://<EXISTING-PEER-3-INGRESS>/raft/peer"},
    "tick_ms":5000,"start_enabled":false
  }
}
```

Alternatively `listen` is `{"socket":"/ABSOLUTE/PRIVATE/voter.sock"}`; mode 600
UDS is not replaced if already present. HTTP binds only loopback. Root must bind
the existing authenticated HTTPS ingress to these routes before cross-host
transport works. Configurations require explicit existing pairwise secrets;
the candidate generates/copies no private credentials. `operator_key:null`
disables management. No runtime public/default token exists. Outbound HTTPS
validates normal TLS and rejects redirects. On the laptop use the owner's
command-local proxy environment (with Node's supported env-proxy mode); do not
change global Git/system proxy or forward that laptop proxy to other devices.

To race direct TLS connections for a configured Pages exchange endpoint, add
`"tls_race_hosts": ["<EXACT-PAGES-HOSTNAME>"]` to the top level of the private
Node configuration. Listed hostnames must match configured `/raft/exchange`
routes. Node uses OS DNS and tries up to two IPv4 and two IPv6 addresses at once.
The first connection to complete TLS with the configured hostname and a valid
certificate gets the original signed request. Losing sockets close before the
POST. DNS, TLS and HTTP share the usual 3-second limit and the earlier trial
deadline if configured. Other destinations use the existing fetch transport
and its configured proxy behavior.

`POST /raft/peer` accepts only the exact signed peer envelope. `POST /raft/manage`
requires `Authorization: Bearer <existing operator key>` and exact
`{group,scope,member,action}`. Use `status`, `enable` or `disable` with the
hosted build, or `compact` with the pinned snapshot build. `propose` requires
the additional `proposal` field and the credential for its schema. A proposal
ACK confirms local submission. Read the original operation's receipt in status
for actual local durable application. S2 must separately bind that
commit to its existing term, data copies, original operations and effect fences.

### Outbound-only hosted voter

The Tokyo staging topology binds member 1 to the laptop, member 2 to Tokyo
and member 3 to a Workers Free SQLite Durable Object. Both holders poll the
edge. The laptop also polls Tokyo, and Tokyo accepts that exchange. The
laptop needs no inbound listener outside loopback and can reach the edge
without Tokyo. Only Tokyo's existing HTTPS vhost exposes an additional exact
exchange path. Use [the Nginx include](tokyo-exchange.nginx.conf) and keep
`/raft/manage` private. The [systemd user unit](amita-raft-voter@.service)
loads the holder's `holder.json`, pinned package and private Node runtime in
`~/.local/state/amita-quorum-INSTANCE/`. The laptop may use `transport.env`
in that directory to route its external egress through the local proxy.

On a hosted witness with two polling holders, set `VOTER_CAMPAIGN=vote-only`.
The Durable Object durably handles votes and replication on the authenticated
exchange route. It stops scheduling election ticks, so a surviving holder can
campaign without competing with the edge. Confirm `campaign_enabled: false`
through the actual member's authenticated status response. Cloudflare can keep
a warm object on the old code during a deferred update. Choose the provider's
immediate code update option in a coordinated candidate window when the other
two voters are ready. [Durable Objects code updates](https://developers.cloudflare.com/durable-objects/deployments/durable-objects-code-updates/)

The [Pages relay](edge-pages) adds an independent HTTPS origin for the same
hosted witness. Its service binding selects the existing Worker. It forwards
only the exact `/raft/exchange` and `/raft/manage` POST paths, where the
original Worker checks peer HMACs and operator credentials. It stores no
keys or voter state and supplies no additional vote. For the laptop, set the
member 3 peer to `https://quorum-peer.example.com/raft/exchange` and use
that origin for authenticated member 3 status. Configure this service to
reach the owner's Pages origin directly while the owner's general proxy
configuration continues to serve other applications. Leave the batch map
limited to member 2. [Pages service bindings](https://developers.cloudflare.com/pages/functions/bindings/#service-bindings)

On holders 1 and 2, retain their mutual HTTPS `/raft/peer` endpoints and set
`peers["3"]` to the fixed hosted HTTPS URL ending in `/raft/exchange`. On
member 3 set `peers` to `{"1":"accept_exchange","2":"accept_exchange"}`. This
configuration has no egress URL for either private holder. Keep the original
pairwise keys, group, scope, member IDs and stored states. Exchange routes
require `start_enabled:false` for fresh stores. Existing stores retain their
durable enabled state. Disable an existing candidate before switching routes.

For a bounded trial, set the optional private integer `qualification_until_ms`
on all three voters to the same absolute Unix epoch millisecond deadline.
Deploy the stopped candidate, verify all three status responses show the
intended deadline, then enable each voter through its existing management route.
The hosted voter caps its alarm at the deadline. At expiry each voter stops
participating, preserves its queue and receipts, and rejects re-enablement.
Continue using status to inspect the result. A later trial needs an explicit
private configuration change. Keep the clocks synchronized.

Each enabled holder initiates one HTTPS POST per tick, including idle ticks.
The signed request binds its format, group, scope, sender, recipient, expiration,
one optional original outbound envelope and the signed ACK of the last durable
packet from the edge. The holder signs a 15-second validity window, capped at
its trial deadline. The edge accepts an expiry up to 30 seconds ahead of its
current time. The public verifier bounds the body and authenticates the request,
packet and ACK before invoking the one configured DO. Its response contains
the matching ACK and at most the original queued envelope at the ACK cursor's
next sequence. Receipt and queue changes share the existing durable save
barrier. Lost responses, restarts and replay reuse the original sequences.
Only a matching signed ACK retires a queued packet.

A validated exchange can read the durable state without saving when the packet
is absent or matches the retained original sequence and hash, and the ACK is
absent or its original packet is already retired. This includes a retry that
returns the same durable successor. A new packet or an ACK for the live queue
head still goes through the durable save. The check runs in the same serial
queue as writes and requires the enabled voter and a valid qualification window.

The Node voter's private `exchange_poll_batch` map sets a per-tick limit of
2–8 exchanges for explicitly listed polling peer IDs. For example,
`"exchange_poll_batch": {"2": 4}` allows up to four exchanges on voter 2's poll
route. Other polling routes keep one exchange per tick. Each exchange completes
before the next request uses its durable ACK, and an idle or failed exchange
ends that peer's batch. Leave hosted routes unlisted to retain the existing
request and write budget.

### Recover a held outbox

For `durable_outbox_budget`, keep a consistent snapshot of the original
candidate store and stop its exact user unit. Obtain authenticated exchange
from the original polling peer. Run the candidate's recovery command against
the original private Node configuration, peer number and a receipt path.

```sh
node outbox-recovery.mjs /PRIVATE/holder.json 2 /PRIVATE/original-outbox-recovery.json
```

The command owns the same private storage lock as the voter. It sends the
original signed FIFO prefix until it has enough authenticated ACKs to bring
the queue below its operating limit. It leaves inbound packets for the voter
to apply after restart. The ACK document is synchronized before the SQLite
store update. After response loss, rerun with the same receipt path and
original configuration. The command removes only the acknowledged prefix,
keeps the journal, receipts, pending input and sequence counters, and leaves
the recovered voter disabled for inspection before rejoining.

`node exchange-smoke.mjs` in the assembled candidate exercises the real pinned
WASM, a file holder and SQLite voter, the public verifier and DO handler over
in-memory HTTP. The holder and edge must commit after 320 simulated ticks with
the other holder disabled, including a lost response, a holder restart, scoped
replay and trial expiry. In a source checkout, set `AMITA_RAFT_ARTIFACT` to the
original artifact directory and `AMITA_RAFT_VOTE_ONLY=1` to run `node --test
exchange-smoke.mjs` with the hosted voter in vote-only mode.

## Cloudflare candidate and budget gate

`cloudflare-worker.mjs` imports the static compiled WASM module; only its DO
constructor calls generated `initSync`. It uses SQLite `transactionSync` and
`storage.sync()`, one serialized driver, and system alarms rather than an interval
or a resident-WebSocket trick. The public Worker authenticates signed peer packets
and checks the operator bearer before forwarding to the DO. Bodies are read
once with a fixed size limit, and invalid traffic never initializes the voter.
Worker ingress quota is still consumed by rejected external requests. Outgoing packets flush outside the mutation queue;
only one bounded packet per peer is sent per invocation. Alarm retries cannot
accelerate persisted tick time. Reconstructed RawNode legitimately returns as a
follower; in-memory candidacy/leadership is not claimed to survive DO eviction.
The remaining Node candidate can still start the actual majority election.

`wrangler.candidate.json` only defines a new SQLite class migration. It disables
workers.dev and previews and contains no account ID, route, credential or private
state. Root alone may inspect the real account, select a separate candidate
namespace, provide the existing private `VOTER_CONFIG_JSON` binding and route,
and deploy. `DEPLOYMENT_PLAN=free` is a fail-closed assertion, not evidence of
the account's plan. Do not deploy to Paid or enable credit/overage fallback.

### Isolated Cloudflare snapshot candidate

The snapshot builder uses the same `f6587b3` source and generated file pins as
the local Node snapshot candidate. It copies the allowlisted Worker source
from the committed checkout and the verified WASM, JS glue and ESM metadata.
The output manifest records the SHA256 of each copy and of the original
`ARTIFACTS.json`. The destination is a new private directory under an existing
parent. Assembly uses only local files and Git.

```sh
node deploy/raft-voter/build-snapshot-cloudflare-candidate.mjs \
  --artifact-root /ABSOLUTE/ORIGINAL-SNAPSHOT-ARTIFACT \
  --destination /ABSOLUTE/NEW-PRIVATE-CANDIDATE
```

`wrangler.snapshot-candidate.json` names `amita-raft-voter-snapshot-candidate`
and defines a separate SQLite Durable Object in vote-only mode with two
polling holders. It disables workers.dev and previews. Leave
operator-triggered compaction disabled during a rolling upgrade. The
`VOTER_ALLOW_COMPACTION=1` binding enables the operator's `compact` action after
all three voters support the snapshot protocol. The packaged configuration
omits that binding.

The following targeted check runs the candidate in local Workerd through
Miniflare 5 with synthetic voter bindings and a fresh persistent SQLite
directory. It delivers a leader snapshot over signed exchange with compaction
disabled and verifies the stored bytes. A Workerd restart restores both writer
grants, the open reservation and all original receipts, including a rejected
transfer. The restarted fixture explicitly enables compaction, commits a new
entry and checkpoints it. Cloudflare CPU and the account budget still
require live qualification.

```sh
AMITA_RAFT_SNAPSHOT_ARTIFACT=/ABSOLUTE/ORIGINAL-SNAPSHOT-ARTIFACT \
AMITA_RAFT_MINIFLARE_MODULE=/ABSOLUTE/MINIFLARE/dist/src/index.js \
click-gate verify '{"version":2,"workdir":"/ABSOLUTE/SOURCE-CHECKOUT","checks":[{"evidence_id":"workerd-snapshot","argv":["node","--test","deploy/raft-voter/snapshot-cloudflare-smoke.mjs"],"class":"targeted"}]}'
```

### Hosted resource budget

Official pages read 2026-11-12:

- [DO pricing](https://developers.cloudflare.com/durable-objects/platform/pricing/):
  Free SQLite only; 100,000 requests/day, 13,000 GB-s/day, 5 million rows read/day,
  100,000 rows written/day, 5 GB/account. Alarm invocations are requests and
  each setAlarm is one row written. The account allocation is shared.
- [Workers limits](https://developers.cloudflare.com/workers/platform/limits/):
  Free Worker HTTP CPU is 10 ms, with 100,000 requests/day and 128 MiB memory.
- [DO limits](https://developers.cloudflare.com/durable-objects/platform/limits/)
  separately lists a 30-second DO invocation default and says Worker limits
  also apply. This candidate conservatively requires actual startup/handler
  measurements against the 10 ms gate; it does not assume a free CPU exemption.
- [SQLite persistence](https://developers.cloudflare.com/durable-objects/api/sqlite-storage-api/):
  synchronous SQL transaction plus explicit sync before outgoing messages.

The pinned port hardcodes heartbeat_tick=1 and election_tick=10; it has no setter.
At 5-second ticks actual algorithm election is approximately 50–100 seconds and
leader heartbeats are 5 seconds. A 10-second heartbeat requires a future genuine
upstream artifact change to heartbeat_tick=2; the host does not pretend it changed.
With no proposal/retry/status traffic, one CF follower has about 34,560 DO
requests/day (alarm+heartbeat); a CF leader about 51,840 (alarm+two responses).
The current one-row save/ACK batching estimates 69,120/86,400 SQL row writes/day
respectively, including alarm writes. SQL save checks the actual cursor reports
exactly one written row, otherwise rolls back and closes the candidate. The
driver also counts state/alarm writes and input events and holds before its
90,000/day local allowance. These are per-candidate estimates/guards, not proof
of free account headroom, CPU, cold start or complete platform accounting.
Other account traffic, cold reconstruction, retry bursts and proposals consume
the remaining margin. Quota exhaustion holds only this candidate; never buys
capacity. Root must qualify actual CPU, row accounting and account-wide budget
before enabling continuous production ticks. The approximate two-minute Goal
remains an unfulfilled real deployment/failover requirement.

For two outbound-only holders polling every five seconds, the steady full-day
estimate is 34,560 requests across the Worker ingress and 34,560 exchange
invocations at the DO. A campaigning DO adds 17,280 alarm invocations per
day. The vote-only candidate has no recurring alarm. Every poll still uses
request capacity through the ingress and DO even when it writes no rows.
Verify Workers, Pages if used, and DO request accounting and shared account
headroom independently of the SQL write budget. Startup, status, retries,
rejected ingress, and other services also consume platform capacity.

In isolated vote-only Workerd/SQLite, 32 signed empty polls from the two holders
used 32 SQL rows and 32 durable events before the change. The same 32 polls used
zero rows and zero durable events after the change. Replaying a durable packet
and replaying an already retired ACK each used zero rows. Dequeuing the live
head used one row. An idle route polled every five seconds would avoid 17,280
SQL rows per day. Measure actual write rates with leader heartbeats, elections,
log updates and catch-up before continuous operation. The 256-packet outbox
and the one-packet default per holder poll still bound catch-up.

Status reports accepted read-only exchanges for the recorded UTC day in
`read_only_exchanges_since_start`. The 90,000-event budget checks this in-memory
count alongside the existing event count for read-only admission. Rejection at
the limit costs no SQL row, and read-only counts do not reduce the mutating
delivery allowance. Reconstruction resets that instance count. Its scope is
local to a driver, so account-level request ceilings still depend on ingress and
platform limits. This local test does not establish the deployed CPU, request
or write budget, or production failover and business-writer qualification.

The earlier digest-only laptop/VPS/Cloudflare trial observed a term-1 VPS leader
followed by a term-2 laptop leader in 96.325 seconds. The subsequent typed
trial used the same three fault domains with the updated host code. All three
applied the isolated business writer command. After stopping the exact VPS
test leader, laptop and Cloudflare applied an independent OAuth writer command
in 108.664 seconds, retaining the business writer head. These commands used
synthetic checkpoint fields. The two surviving test voters were disabled and
the VPS voter was confirmed stopped. Production routing and writer assignment,
portable snapshots/compaction and sustained Free-tier qualification remain.

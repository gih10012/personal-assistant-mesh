# Core Worker claims and reports on an activated ledger

Use this adapter with a rolling core Worker for polls, task reports and
explicitly enabled Codex session storage. The receiver needs the
[Worker intake policy](../deploy/raft-voter/README.md#enroll-workers-for-new-claims-and-reports)
and the matching activated database. The standard native Worker also needs
steering and agent coordination. Those routes are unavailable here.
The native CLI and rolling launcher reject this
mode before claiming any work. Keep native Workers on their qualified route.

## Opt in

Use the original Worker configuration with the authenticated private
`control_url`, `token_file` and `node_id`. Configure these additional values
only for the intended activated receiver.

```json
{
  "durable_worker_claims": true,
  "activated_worker": {
    "activation_sha256": "<64 lowercase hex digits from ledger_file.activation_sha256>",
    "report_directory": "/private/worker/reports"
  }
}
```

Create an owner-only mode 0700 report directory outside Git. Keep it separate
from receiver intents. Preserve the directory and the local supervisor journal
during upgrades. The original `run_worker(factory)` installs the transport
through `ClaimGate.for_worker`. Omitting `activated_worker` preserves the
existing launcher behavior. An invalid binding stops activation.

All calls use `POST /v1/activated-worker`. The envelope contains the pinned
`activation_sha256`, authenticated `worker_node`, original `route` and
`request`. The receiver checks both identities before dispatching to the
existing guards. A legacy receiver cannot consume this as an ordinary poll.
The adapter never retries through another writer.

## Execution and recovery

The supervisor records the original poll ID before submission. Only a fresh
committed assignment with a verified majority settlement and live deadline can
start work. Reading the original receipt never returns a task. A missing
receipt remains unknown. The adapter does not close an expired, missing claim.

The poll carries the enrolled node's presence. While working, each regular
checkpoint refreshes the node and any matching live Leader term inside the
fenced report transaction. The standalone heartbeat produces no lease or ACK.

Reports keep the assigned task and epoch. Supply both original `operation_id`
and `update_id` when available. For a new report without either, the adapter
creates both once. It persists the identity, original poll, node, activation
and mutation digest in a mode 0600 file named by the canonical digest of
`operation_id` before dispatch. Report files omit prompts, results and native
history. The client checks the bound receipt, outcome and majority settlement
before returning a successful ACK. A lost checkpoint ACK cannot renew local
execution from a historical read.

To reconcile one interrupted request with its original private configuration,
use the corresponding command below.

```sh
python3 -m assistant_mesh.business_writer_worker_client --config /private/worker.json --claim-id "$CLAIM_ID"
python3 -m assistant_mesh.business_writer_worker_client --config /private/worker.json --operation-id "$OPERATION_ID"
```

These commands read the original receipt and, for a terminal outcome, confirm
its original settlement. They cannot submit a new report, grant work, clear
a runner hold or restart native execution. Unconfirmed outcomes exit nonzero
and retain the original IDs. If the local commit is known but majority
settlement is still unavailable, the report file keeps its outcome and
evidence digest with overall status `unknown`. Reconcile on the same original
activation when available.

## Codex history storage

Enable storage separately on both sides. On the receiver, add
`"codex_session_workers": ["worker-a"]` to the Worker intake policy using
already enrolled node IDs. The activated database must reside outside Git
in an owner-only mode 0700 directory. Its pinned manifest must include
`native_sessions` and `session_chunks`. On the Worker, add
`"codex_sessions": true` inside `activated_worker`. The pinned receiver
checks the enrollment and private directory before accepting these polls.
The native launcher remains blocked until the required coordination routes
are available.

The ordinary `sessions.restore` and `sessions.save` calls use the guarded
client unchanged. Reads require the original live assignment, Leader fence,
claim ID and selected Codex artifact under the effective native scope.
Each upload and commit uses a separate majority reservation and settlement.
Chunks stay in the private replicated ledger. Receiver intents retain the
payload digest. The client keeps the original call identity and digests in
its private report directory.

Before saving, checkpoint the assigned Codex node, harness, thread UUID and
current turn ID. A commit needs complete contiguous gzip chunks and valid
native JSONL with the original thread, timestamp and completed turn events.
The receiver compares the full uncompressed previous history before accepting
the appended turns. It repeats the assignment and selection checks inside
the transaction that promotes the artifact and records its receipt. Missing
original artifacts, unsettled prior sessions, state-only commits and changed
prefixes leave the prior selection intact. Keep rejected or interrupted calls
and partial uploads for reconciliation.

For a session request, the caller's optional top-level `call_id` is the
operation ID. Without it the adapter derives the ID once from the original
claim, action and part. The report journal retains the corresponding
`identity.operation_id`. To inspect and settle one original call, run

```sh
python3 -m assistant_mesh.business_writer_worker_client --config /private/worker.json --call-id "$CALL_ID"
```

This reads the original status and settlement only. It cannot upload data,
replace the selected history or authorize another turn.

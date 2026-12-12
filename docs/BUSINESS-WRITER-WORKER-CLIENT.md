# Core Worker claims and reports on an activated ledger

Use this adapter with a rolling core Worker whose only authority calls are
polls and task reports. The receiver needs the
[Worker intake policy](../deploy/raft-voter/README.md#enroll-workers-for-new-claims-and-reports)
and the matching activated database. The standard native Worker also needs
session history restore and commit, steering and agent coordination. Those
routes are unavailable here. The native CLI and rolling launcher reject this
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

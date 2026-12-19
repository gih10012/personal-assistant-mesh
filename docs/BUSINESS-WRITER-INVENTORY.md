# Sealed writer preservation inventory

Before constructing a signed writer-transfer plan, inventory the original sealed
SQLite source at its exact trusted checkpoint. This identifies which original
records an agent or operator must retain and reconcile. It neither closes
business effects nor proves worker retirement or external dependency readiness.

Use the source's original seal operation and holder. The six-field checkpoint
JSON is the existing `business_writer_seal.sealed_checkpoint(database,
operation_id, source_holder)[0]` result from the trusted source chain. Retain it
alongside the original seal receipt. It contains `authority`, `incarnation`,
`generation`, `manifest_sha256`, `sealed_journal_head`, and `typed_rows_sha256`.
Do not substitute an observed passive-replica watermark for this sealed witness.

Create an empty private output directory, then run on the source:

```sh
python3 -m assistant_mesh.business_writer_inventory \
  --database /private/original-source.db \
  --checkpoint /private/original-sealed-checkpoint.json \
  --operation-id original-handoff --source-holder source-holder \
  --output-directory /private/original-inventory
```

The command opens SQLite with `mode=ro` and `query_only`, without constructing
`Store`. In one read transaction it validates the original seal and capture
triggers, matches every position field and recomputes the existing typed-row
witness. A stale head, wrong generation/incarnation/manifest, changed typed rows,
or different seal operation/holder is refused. No voters, workers, account files,
external files, channels or network APIs are contacted.

It creates three new mode `0600` artifacts, refusing existing destinations:

| Artifact | Purpose |
| --- | --- |
| `inventory.json` | Exact checkpoint, original seal hash, table counts and row roots, plus hashed evidence references and preservation reasons |
| `dependencies.json` | Four existing external dependency categories, their required follow-up, and explicit `unverified` status |
| `retained-effects.json` | Compact table roots/counts and preservation counts binding the detailed inventory digest |

The latter two documents stay within the existing 64 KiB handoff-input limit.
The CLI prints only hashes, counts and nonauthorization flags. Reports contain
no message bodies, task input/results, task checkpoint JSON, action response
bodies, native state/history, receipt payloads, account values or raw business
record identities. The original seal operation/holder and checkpoint remain in
their existing witness format. Reports remain private: even hashes and
operational counts are not publication data.

Every covered row contributes to its table root and the existing typed-row
checkpoint. Tasks, native sessions, action receipts, worker claim receipts,
outbox/steering/relay rows, and native review/guard tables additionally have
record references. Large history chunk tables have roots and counts. Each
record's `row_sha256` is the existing `digest([typed_key, typed_values])` and
`key_sha256` is `reference(table_name, typed_key)`. Correlated task, worker,
claim, native-scope and notification identities have domain-separated hashes.
An operator with authorized local access can call `reference(kind, identity)`
to find an original record without embedding its private identity in the report.

Use `preserve` reasons as a handoff work list. Unknown or submitting outbound
effects require reconciliation on their original route and identity. Native
unsettled work uses the existing `native_work_unsettled` and writer-handoff-hold
contracts. An expired worker lease or the absence of an effect marker does not
prove that an original runtime stopped. Original claim and action receipts must
survive independently of a task's current status. An unrecognized state or
unreadable checkpoint stays identified for review; it is never treated as closed.

Coverage is explicit. `missing_evidence_tables` lists known evidence tables
outside the declared manifest. Excluded application tables are bound by their
count and the hash of the manifest's exclusion policy. No omitted/excluded table
is inspected or deemed empty. Workspace files, external native history, OAuth
state/writer authority, and channel state/fenced-carrier retirement require
separate evidence at their original provider. These inventory documents always
report dependency verification, runtime retirement, effect closure and execution
authorization as false.

Copy the CLI's `external_dependencies_manifest_sha256` and
`retained_effects_sha256` into the existing private plan, then run the unchanged
signed source/target workflow. Supply these exact two JSON files to activation
and startup preflight. Both consumers verify their plan hashes and, when using
these versioned inventory formats, require the same original operation, holder,
seal, six-field checkpoint and inventory digest as the signed transfer. Existing
legacy evidence formats remain compatible.

Activation may retain original attempts for review. A valid inventory does not
release those guards, grant another writer, start a worker or channel, authorize
general production startup, or qualify HA. Keep the detailed inventory with the
original signed witnesses so the next agent can resolve each reference against
the authorized original state.

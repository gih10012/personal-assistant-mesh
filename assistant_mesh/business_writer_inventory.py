"""Read an exact sealed writer position and inventory evidence without payloads.

The inventory identifies records to preserve; it never settles an effect,
attests external dependencies, grants a writer or opens a Store constructor.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import tempfile

from .business_checkpoint import _sqlite_rows, _typed_witness
from .business_journal import DEPENDENCIES, canonical, digest, quote, uncell
from .business_recovery import CHECKPOINT_FIELDS, _checkpoint, _publish, _validate_destination
from .business_writer_handoff import _read
from .business_writer_seal import STATE, _connect, _coverage, _exists, _identifier, _read_seal
from .operation_isolation import native_work_unsettled, writer_handoff_held


FORMAT = 'amita-business-writer-inventory/1'
RETAINED = 'amita-business-retained-effects/1'
DEPENDENCY_FORMAT = 'amita-business-external-dependencies/1'
# Large history chunks and other application tables are bound by table roots,
# without adding one inventory record per chunk. New extension tables remain
# covered by the exact typed checkpoint and their table root.
RECORD_TABLES = frozenset({
    'tasks', 'sessions', 'native_sessions', 'agent_actions', 'worker_claim_receipts',
    'outbox', 'steering', 'notification_relays', 'operation_isolation_grants',
})
STATES = frozenset({
    'pending', 'running', 'continuing', 'needs_review', 'paused', 'completed', 'failed',
    'waiting_children', 'waiting_remote', 'submitting', 'submitted', 'unknown',
    'accepted', 'sent', 'delivered', 'cancelled', 'revoked', 'committed', 'not_executed',
})
DEPENDENCY_REQUIREMENTS = {
    'workspace_files': 'retain_original_workspace_and_worktree_at_provider',
    'external_native_history_files': 'retain_original_runtime_history_and_verify_runtime_closure',
    'oauth_state_and_writer': 'verify_original_oauth_state_and_separate_writer_authority',
    'channel_state_and_fenced_carrier': 'retain_original_cursors_routes_and_receipts_and_verify_carrier_retirement',
}


def reference(kind, value):
    """Resolve a private original identity to its inventory reference locally."""
    return digest([kind, value])


def _object(value):
    try:
        result = json.loads(value)
    except (TypeError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def _record(table, key, values, info):
    row = dict(zip((column['name'] for column in info['columns']), map(uncell, values)))
    record = dict(key_sha256=reference(table, key), row_sha256=digest([key, values]))
    links = {}
    for column, kind in (
            ('task_id', 'task'), ('parent_id', 'task'), ('node', 'worker'),
            ('scope', 'native_scope'), ('claim_id', 'claim'), ('request_id', 'notification')):
        if row.get(column) is not None:
            links[column] = reference(kind, row[column])
    if table in ('tasks', 'agent_actions', 'outbox'):
        links['id'] = reference({'tasks': 'task', 'agent_actions': 'action', 'outbox': 'notification'}[table], row['id'])
    if links:
        record['references'] = links
    reasons = []
    state = row.get('status', row.get('state'))
    if isinstance(state, str):
        record['state'] = state if state in STATES else 'unrecognized'
    if table == 'tasks':
        checkpoint = _object(row['checkpoint'])
        if state in ('running', 'continuing', 'needs_review') or (
                state == 'paused' and row.get('paused_status') in ('running', 'continuing', 'needs_review')):
            reasons.append('retain_original_attempt')
        if state == 'paused':
            reasons.append('preserve_owner_pause')
        if checkpoint is None:
            reasons.append('checkpoint_unreadable')
        else:
            failure = checkpoint.get('runtime_failure')
            if failure is not None and not isinstance(failure, dict):
                reasons.append('runtime_failure_unreadable')
            elif native_work_unsettled(checkpoint):
                reasons.append('native_effect_unsettled')
            if writer_handoff_held(checkpoint):
                reasons.append('preserve_writer_handoff_hold')
            for field, kind in (('thread_id', 'native_thread'), ('turn_id', 'native_turn'),
                                ('operation_id', 'operation')):
                if checkpoint.get(field) is not None:
                    record.setdefault('references', {})[field] = reference(kind, checkpoint[field])
            if checkpoint.get('thread_id') or checkpoint.get('turn_id'):
                reasons.append('retain_original_native_history')
            goal = checkpoint.get('goal')
            if isinstance(goal, dict) and goal.get('status') == 'active':
                reasons.append('preserve_active_native_goal')
        if type(row.get('epoch')) is int:
            record['epoch'] = row['epoch']
    elif table in ('sessions', 'native_sessions'):
        reasons.append('retain_original_native_history')
        if row.get('artifact') is not None:
            record.setdefault('references', {})['artifact'] = reference('artifact', row['artifact'])
        native = _object(row['state'])
        if native is None:
            reasons.append('native_state_unreadable')
        elif not isinstance(native.get('runtime_failure'), (dict, type(None))):
            reasons.append('runtime_failure_unreadable')
        elif native_work_unsettled(native):
            reasons.append('native_effect_unsettled')
    elif table == 'worker_claim_receipts':
        reasons.append('preserve_original_claim_receipt')
        if type(row.get('task_epoch')) is int:
            record['task_epoch'] = row['task_epoch']
    elif table == 'agent_actions':
        reasons.append('preserve_original_action_receipt')
        response = _object(row['response'])
        if response is None:
            reasons.append('action_response_unreadable')
        elif (response.get('status') in ('submitting', 'unknown') or response.get('outcome') == 'unknown'
              or response.get('format') == 'amita-business-writer-started/1'):
            reasons.append('reconcile_original_operation_without_replay')
    elif table in ('outbox', 'steering', 'notification_relays'):
        reasons.append('preserve_original_route_and_receipt')
        if 'delivery_route' in row:
            record['delivery_route'] = row['delivery_route'] if row['delivery_route'] in ('channel', 'private', 'relay') else 'unrecognized'
        if state in ('submitting', 'unknown') or row.get('post_attempted'):
            reasons.append('reconcile_original_operation_without_replay')
    else:
        reasons.append('preserve_original_guard_or_review')
    record['preserve'] = sorted(reasons)
    return record


def inventory(database, checkpoint, operation_id, source_holder):
    """Inspect one original seal/checkpoint in a single read-only transaction.

    Call this before constructing the signed transfer plan: the resulting two
    compact documents supply its existing dependency and retained-effects hashes.
    The checkpoint must come from the trusted source chain, never a guessed head.
    """
    position = _checkpoint(checkpoint)
    if not _identifier(operation_id) or not _identifier(source_holder):
        raise ValueError('business_writer_inventory_original_identity_required')
    db = _connect(database, readonly=True)
    try:
        db.execute('BEGIN')
        if not _exists(db, STATE):
            raise ValueError('business_writer_inventory_source_seal_required')
        coverage = _coverage(db)
        journal, state, manifest, description, _ = coverage
        request, seal = _read_seal(db, coverage)
        if request['operation_id'] != operation_id or request['source_holder'] != source_holder:
            raise ValueError('business_writer_inventory_original_operation_conflict')
        observed = dict(authority=state['authority'], incarnation=state['incarnation'],
                        generation=state['generation'], manifest_sha256=manifest['sha256'],
                        sealed_journal_head=description['head'])
        if observed != {key: checkpoint[key] for key in observed}:
            raise ValueError('business_writer_inventory_checkpoint_position_conflict')
        tables = {}

        def rows(table, info):
            hashes, records = [], []
            counts = Counter()
            detailed = table in RECORD_TABLES or table.startswith('native_') and table not in (
                'native_partial_before_chunks', 'native_partial_history_parts')
            for key, values in _sqlite_rows(db, table, info, journal._filter(table, quote(table), db, manifest['meta_keys'])):
                hashes.append(digest([key, values]))
                if detailed:
                    record = _record(table, key, values, info)
                    records.append(record)
                    counts.update(record['preserve'])
                yield key, values
            table_evidence = dict(count=len(hashes), rows_sha256=digest(sorted(hashes)))
            if detailed:
                table_evidence.update(records=sorted(records, key=lambda row: row['key_sha256']),
                                      preservation_counts=dict(sorted(counts.items())))
            tables[table] = table_evidence

        witness = _typed_witness('source', position, manifest, rows)
        if witness.fields() != checkpoint:
            raise ValueError('business_writer_inventory_typed_rows_conflict')
        result = dict(format=FORMAT, operation_id=operation_id, source_holder=source_holder,
                      checkpoint=checkpoint, source_seal_sha256=seal['sha256'], tables=tables,
                      dependencies=[dict(name=name, status='unverified', requirement=DEPENDENCY_REQUIREMENTS[name])
                                    for name in DEPENDENCIES],
                      uncovered_tables_sha256=digest(manifest['excluded']),
                      uncovered_table_count=len(manifest['excluded']),
                      missing_evidence_tables=sorted(RECORD_TABLES - set(tables)),
                      evidence_scope='declared_sqlite_rows_at_original_seal',
                      external_dependencies_verified=False, runtime_retirement_verified=False,
                      effects_closed=False, execution_authorized=False, ha_qualified=False)
        return result
    finally:
        db.close()


def binding_documents(report):
    """Compact evidence documents consumed by the unchanged writer-plan fields."""
    binding = dict(operation_id=report['operation_id'], source_holder=report['source_holder'],
                   checkpoint=report['checkpoint'], source_seal_sha256=report['source_seal_sha256'],
                   inventory_sha256=digest(report))
    dependencies = dict(format=DEPENDENCY_FORMAT, **binding, dependencies=report['dependencies'],
                        external_dependencies_verified=False, execution_authorized=False)
    retained = dict(format=RETAINED, **binding,
                    tables={table: {key: value for key, value in evidence.items() if key != 'records'}
                            for table, evidence in report['tables'].items()},
                    uncovered_tables_sha256=report['uncovered_tables_sha256'],
                    uncovered_table_count=report['uncovered_table_count'],
                    missing_evidence_tables=report['missing_evidence_tables'],
                    runtime_retirement_verified=False, effects_closed=False, execution_authorized=False)
    # These are read by the existing 64 KiB private handoff input reader.
    if any(len(canonical(document).encode('ascii')) > 65536 for document in (dependencies, retained)):
        raise ValueError('business_writer_inventory_binding_document_too_large')
    return dependencies, retained


def validate_binding_documents(dependencies, retained, transfer):
    """Reject inventory documents for another signed source; retain legacy inputs."""
    formats = tuple(document.get('format') if isinstance(document, dict) else None
                    for document in (dependencies, retained))
    if DEPENDENCY_FORMAT not in formats and RETAINED not in formats:
        return
    if formats != (DEPENDENCY_FORMAT, RETAINED):
        raise ValueError('business_writer_inventory_binding_format_conflict')
    checkpoint = transfer['checkpoint']
    expected = dict(operation_id=transfer['operation_id'], source_holder=checkpoint['source_holder'],
                    checkpoint={key: checkpoint[key] for key in CHECKPOINT_FIELDS},
                    source_seal_sha256=checkpoint['source_seal_sha256'])
    for document in (dependencies, retained):
        if any(document.get(key) != value for key, value in expected.items()):
            raise ValueError('business_writer_inventory_transfer_binding_conflict')
        if document.get('execution_authorized') is not False:
            raise ValueError('business_writer_inventory_authority_claim_denied')
    inventory_hash = dependencies.get('inventory_sha256')
    if (not isinstance(inventory_hash, str) or len(inventory_hash) != 64
            or any(char not in '0123456789abcdef' for char in inventory_hash)
            or retained.get('inventory_sha256') != inventory_hash):
        raise ValueError('business_writer_inventory_digest_conflict')
    if (dependencies.get('external_dependencies_verified') is not False
            or retained.get('runtime_retirement_verified') is not False or retained.get('effects_closed') is not False):
        raise ValueError('business_writer_inventory_authority_claim_denied')
    if dependencies.get('dependencies') != [dict(name=name, status='unverified', requirement=DEPENDENCY_REQUIREMENTS[name])
                                             for name in DEPENDENCIES]:
        raise ValueError('business_writer_inventory_dependencies_conflict')


def write_inventory(report, directory):
    """Publish new private artifacts only, leaving all source state untouched."""
    dependencies, retained = binding_documents(report)
    directory = Path(directory).absolute()
    documents = {'inventory.json': report, 'dependencies.json': dependencies, 'retained-effects.json': retained}
    for name in documents:
        _validate_destination(directory / name)
    with tempfile.TemporaryDirectory(prefix='.amita-inventory-', dir=directory) as stage:
        for name, value in documents.items():
            temporary = Path(stage) / name
            temporary.write_text(canonical(value), encoding='ascii')
            _publish(temporary, directory / name, 0o600)
    return dict(format=FORMAT, status='inventory_written', inventory_sha256=digest(report),
                external_dependencies_manifest_sha256=digest(dependencies), retained_effects_sha256=digest(retained),
                table_count=len(report['tables']), row_count=sum(table['count'] for table in report['tables'].values()),
                effects_closed=False, execution_authorized=False, ha_qualified=False)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('database', 'checkpoint', 'operation-id', 'source-holder', 'output-directory'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args(argv)
    try:
        report = inventory(args.database, _read(args.checkpoint), args.operation_id, args.source_holder)
        result = write_inventory(report, args.output_directory)
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as error:
        # SQLite/JSON exceptions can contain private table values or paths.
        reason = str(error) if str(error).startswith('business_writer_inventory_') else 'business_writer_inventory_input_or_state_unavailable'
        print(canonical(dict(format=FORMAT, status='denied', reason=reason,
                             effects_closed=False, execution_authorized=False, ha_qualified=False)))
        return 2
    print(canonical(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

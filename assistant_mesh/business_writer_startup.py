"""Inert, owner-pinned startup preflight for an activated business ledger.

Read the candidate ledger without opening Store and confirm its grant using a
fresh Raft barrier. Service startup and external execution remain disabled.
"""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import stat
from subprocess import TimeoutExpired

from .business_checkpoint import _read_snapshot
from .business_journal import digest
from .business_writer_activation import _inspect_activation
from .business_writer_grant import MEMBERS, _expected, confirm_grant
from .business_writer_handoff import _hash, assemble_transfer
from .business_writer_seal import _coverage, _identifier, _integer
from .config import private_json


FORMAT = 'amita-business-writer-startup-preflight/1'
CONFIG = 'amita-business-writer-startup-policy/1'
PATH_FIELDS = {'database', 'activation', 'plan', 'source', 'target', 'source_public_key',
               'target_public_key', 'voter_config', 'dependencies', 'retained_effects'}
FIELDS = PATH_FIELDS | {'format', 'holder', 'activation_sha256', 'sole_live_grant'}
BLOCKERS = [
    'source_runtime_retirement_unverified',
    'external_dependency_semantics_unverified',
    'runtime_commit_fencing_not_integrated',
    'production_server_startup_not_integrated',
]


def _need(condition, reason):
    if not condition:
        raise ValueError('business_writer_startup_' + reason)


def _path(value, public=False):
    _need(isinstance(value, str) and value and '\0' not in value, 'absolute_path_required')
    path = Path(value)
    _need(path.is_absolute() and '..' not in path.parts, 'absolute_path_required')
    _need(not any(part.is_symlink() for part in (path,) + tuple(path.parents)), 'symlink_denied')
    _need(path.is_file(), 'existing_owned_file_required')
    file = path.stat()
    _need(stat.S_ISREG(file.st_mode) and file.st_uid == os.getuid(), 'existing_owned_file_required')
    if public:
        _need(not file.st_mode & 0o022, 'public_key_writable_by_others')
    else:
        _need(not file.st_mode & 0o077, 'private_file_required')
    return path


def _configuration(config):
    # Reject missing/implicit admission before inspecting any database path.
    _need(isinstance(config, dict) and set(config) == FIELDS
          and config.get('format') == CONFIG and _identifier(config.get('holder'))
          and _hash(config.get('activation_sha256'))
          and isinstance(config.get('sole_live_grant'), dict), 'explicit_policy_required')
    return {name: _path(config[name], public=name.endswith('_public_key')) for name in PATH_FIELDS}


def _barrier(proposal, receipt, barrier, members, phase):
    _need(isinstance(members, list) and len(members) >= 2
          and all(type(member) is int and member in MEMBERS for member in members)
          and members == sorted(set(members)), phase + '_majority_invalid')
    _need(isinstance(barrier, dict) and set(barrier) == {'format', 'operation_id', 'digest', 'index', 'term'}
          and barrier['format'] == 'amita-quorum-digest/1' and _identifier(barrier['operation_id'])
          and barrier['operation_id'] != proposal['operation_id']
          and _integer(barrier['index'], receipt['index'] + 1)
          and _integer(barrier['term'], receipt['term'])
          and barrier['digest'] == digest([barrier['operation_id'], digest(proposal)]), phase + '_barrier_invalid')


def _proof(config, proposal, expected, observed):
    _need(digest(observed) == config['activation_sha256'] == digest(expected), 'activation_pin_conflict')
    _need(observed.get('format') == 'amita-business-writer-activation/1'
          and observed.get('scope') == 'replicated_sqlite_ledger'
          and observed.get('external_execution_authorized') is False
          and observed.get('ha_qualified') is False
          and _integer(observed.get('retained_attempts')), 'activation_invalid')
    receipt, barrier, members = (observed.get(key) for key in ('receipt', 'barrier', 'members'))
    _need(isinstance(receipt, dict) and _integer(receipt.get('index'), 1)
          and _integer(receipt.get('term'), 1), 'activation_receipt_invalid')
    _, expected_receipt = _expected(proposal, receipt)
    _need(digest(receipt) == digest(expected_receipt) and config['holder'] == proposal['next_owner']
          and digest(config['sole_live_grant']) == digest(receipt['grant']), 'sole_live_grant_conflict')
    _barrier(proposal, receipt, barrier, members, 'activation')
    original = {key: proposal['checkpoint'][key] for key in
                ('authority', 'incarnation', 'generation', 'manifest_sha256', 'sealed_journal_head', 'typed_rows_sha256')}
    _need(digest(observed.get('original_position')) == digest(original), 'original_position_conflict')


def _local(database, original):
    identity = database.stat()
    with _read_snapshot(database) as db:
        activation = _inspect_activation(db, database)
        _, state, manifest, description, _ = _coverage(db)
        _need(state['authority'] == original['authority']
              and state['incarnation'] == original['incarnation']
              and state['generation'] == original['generation'] + 1
              and state['start'] == original['sealed_journal_head']
              and _integer(description['retained_after'], state['start'])
              and description['head'] >= description['retained_after']
              and manifest['sha256'] == original['manifest_sha256'], 'ledger_identity_conflict')
        # _coverage independently checks schema/manifest/capture trigger SQL.
        position = dict(authority=state['authority'], incarnation=state['incarnation'],
                        generation=state['generation'], generation_start=state['start'],
                        manifest_sha256=manifest['sha256'], observed_head=description['head'])
    after = database.stat()
    _need((identity.st_dev, identity.st_ino) == (after.st_dev, after.st_ino), 'database_replaced')
    return activation, position, (identity.st_dev, identity.st_ino)


def _evidence(paths):
    plan, source, target = (private_json(paths[name]) for name in ('plan', 'source', 'target'))
    proposal = assemble_transfer(plan, source, target, paths['source_public_key'], paths['target_public_key'])
    checkpoint = proposal['checkpoint']
    documents = {}
    for name, key in (('dependencies', 'external_dependencies_manifest_sha256'),
                      ('retained_effects', 'retained_effects_sha256')):
        documents[name] = private_json(paths[name])
        _need(digest(documents[name]) == checkpoint[key], name + '_conflict')
    from .business_writer_inventory import validate_binding_documents
    validate_binding_documents(documents['dependencies'], documents['retained_effects'], proposal)
    expected = private_json(paths['activation'])
    original = source['body']['evidence']['checkpoint']
    return proposal, expected, original


def preflight(config):
    """Bind local activation to the signed transfer and a NEW majority barrier.

    `sole_live_grant` is an explicit owner configuration pin. It is verified
    against the current Raft owner; it does not attest runtime quiescence.
    """
    paths = _configuration(config)
    proposal, expected, original = _evidence(paths)
    observed, position, inode = _local(paths['database'], original)
    _proof(config, proposal, expected, observed)
    # This is the only control-plane mutation: the existing helper commits an
    # opaque fresh barrier. It cannot grant a writer or open the business DB.
    confirmation = confirm_grant(proposal, private_json(paths['voter_config']))
    _need(isinstance(confirmation, dict) and set(confirmation) == {'receipt', 'barrier', 'members'}
          and digest(confirmation['receipt']) == digest(observed['receipt']), 'current_grant_conflict')
    barrier = confirmation['barrier']
    _barrier(proposal, observed['receipt'], barrier, confirmation['members'], 'current')
    previous = observed['barrier']
    _need(barrier['operation_id'] != previous['operation_id'] and barrier['index'] > previous['index']
          and barrier['term'] >= previous['term'], 'current_barrier_not_fresh')
    again, final_position, final_inode = _local(_path(config['database']), original)
    _proof(config, proposal, expected, again)
    _need(inode == final_inode, 'database_replaced')
    _need(final_position['observed_head'] >= position['observed_head'], 'journal_regressed')
    return dict(format=FORMAT, status='preflight_only', operation_id=proposal['operation_id'],
                holder=config['holder'], proposal_sha256=digest(proposal),
                activation_sha256=config['activation_sha256'], sole_live_grant=config['sole_live_grant'],
                journal=final_position, current_confirmation=confirmation,
                writer_opened=False, startup_authorized=False, external_execution_authorized=False,
                ha_qualified=False, blockers=list(BLOCKERS))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, help='Private explicit startup policy JSON')
    args = parser.parse_args(argv)
    try:
        result = preflight(private_json(_path(args.config)))
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError, TimeoutExpired) as error:
        reason = str(error).partition(':')[0] if isinstance(error, ValueError) else ''
        if not reason.startswith(('business_writer_', 'business_handoff_', 'business_checkpoint_', 'business_recovery_')):
            reason = 'business_writer_startup_input_or_state_unavailable'
        print(json.dumps(dict(format=FORMAT, status='denied', reason=reason,
                              writer_opened=False, startup_authorized=False,
                              external_execution_authorized=False, ha_qualified=False)))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

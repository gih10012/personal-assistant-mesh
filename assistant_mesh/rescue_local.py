"""Local owner entry for one installed SSH action or its original receipt.

The host's existing authenticated adapter verifies shell_binding() and publishes
that path through RescuePaths. No CLI, HTTP or model argument can attest a path.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re

from .business_checkpoint import _read_snapshot
from .business_writer_http import reject_unfenced_database
from .device_query import OPERATION_ID
from .enrollment_bootstrap import _private_json
from .networking import Network, canonical, digest, identifier
from .provider import _checked_path
from .provider_runtime import _owner_bytes
from .rescue_members import RescueMembers, _BINDING
from .rescue_operations import RescueOperations
from .store import Conflict, Store


def _private_path(path):
    path = Path(_checked_path(path))
    if any((directory / '.git').exists() for directory in path.parents):
        raise ValueError('rescue_local_private_path_required')
    return path


def _installation(config_path):
    config = _private_json(_private_path(config_path))
    if (not isinstance(config, dict) or 'activated_ledger_guard' in config
            or not isinstance(config.get('rescue'), dict)
            or set(config['rescue']) != {'owner_binding', 'mesh_id'}):
        raise ValueError('rescue_local_installation_required')
    binding = dict(config['rescue'], authority_id=config.get('node_id'))
    for value in binding.values():
        identifier(value)
    database = _private_path(config['database'])
    reject_unfenced_database(database)
    return config, database, binding


def _policy(config, node, action):
    policy = config.get('rescue_shell', {}).get(identifier(node))
    if (not isinstance(policy, dict) or policy.get('enabled') is not True
            or set(policy) != {'device_id', 'generation', 'enabled', 'ssh_alias', 'ssh_config', 'commands'}
            or type(policy['generation']) is not int or policy['generation'] < 1
            or not isinstance(policy['commands'], dict)
            or not isinstance(policy['ssh_alias'], str)
            or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', policy['ssh_alias'])):
        raise PermissionError('rescue_local_policy_required')
    command = policy['commands'].get(identifier(action))
    if (not isinstance(command, dict) or set(command) != {'verification_id', 'argv'}
            or not isinstance(command['argv'], list) or not command['argv']
            or not all(isinstance(arg, str) and '\0' not in arg for arg in command['argv'])
            or not command['argv'][0] or len(canonical(command).encode()) > 65536):
        raise ValueError('rescue_local_command_required')
    ssh_config = _private_path(policy['ssh_config'])
    contents = _owner_bytes(ssh_config, 128 * 1024, 'rescue_local_ssh_config_unavailable')
    if not contents.strip():
        raise ValueError('rescue_local_ssh_config_required')
    binding = dict(node_id=node, device_id=identifier(policy['device_id']), generation=policy['generation'],
                   ssh_alias=policy['ssh_alias'], ssh_config=str(ssh_config), enabled=True,
                   commands={action: command['argv']}, verification_id=identifier(command['verification_id']))
    # A change of alias, command, enrollment or SSH configuration needs a fresh
    # observation. The path ledger never receives the private command or alias.
    binding['path_id'] = 'ssh-' + digest([config['node_id'], config['rescue'], binding,
                                          hashlib.sha256(contents).hexdigest()])
    route = config.get('rescue_routes', {}).get(node, {})
    if binding['path_id'] in route.get('paths', {}):
        raise Conflict('rescue_local_dedicated_path_required')
    return binding


def installed_shell_path(config, member, capability):
    """Return only the matching path ID to the local authority's status view."""
    try:
        policy = _policy(config, member['node_id'], capability['action'])
    except (AttributeError, ValueError, TypeError, KeyError, OSError):
        return None
    if (policy['generation'] == member['generation'] and policy['device_id'] == member['device_id']
            and policy['verification_id'] == capability['operation_id']):
        return policy['path_id']
    return None


def _authority(db, binding):
    if Store._meta(db, _BINDING) != digest(binding):
        raise Conflict('rescue_authority_mismatch')


def shell_binding(config_path, node_id, action):
    """Trusted host only. Resolve the exact binding BEFORE independently verifying it."""
    config, database, binding = _installation(config_path)
    with _read_snapshot(database) as db:
        _authority(db, binding)
    return _policy(config, node_id, action)


def _summary(record, node, operation_id):
    result = dict(node_id=node, operation_id=operation_id, state='missing', automatic_retry=False)
    if record is None:
        return result
    if record['capability_id'] != 'shell' or record['actor'] != {'role': 'operator'}:
        raise Conflict('rescue_local_receipt_mismatch')
    result.update(state=record['state'], generation=record['generation'], action=record['action'])
    if record['state'] == 'finished':
        # The original output stays in the private ledger.
        result.update(exit_code=record['result']['exit_code'], truncated=record['result']['truncated'])
    return result


def execute(config_path, node_id, operation_id, *, action=None):
    """Read-only status without an action. A named action uses the original writer."""
    node = identifier(node_id)
    if not isinstance(operation_id, str) or not OPERATION_ID.fullmatch(operation_id):
        raise ValueError('invalid_rescue_local_operation_id')
    config, database, binding = _installation(config_path)
    with _read_snapshot(database) as db:
        _authority(db, binding)
        record = RescueOperations._read(db, node, operation_id)
        if action is None:
            return _summary(record, node, operation_id)
    policy = _policy(config, node, action)
    if record:
        if (record['action'] != action or record['path_id'] != policy['path_id']
                or record['generation'] != policy['generation']):
            raise Conflict('rescue_operation_changed')
        return _summary(record, node, operation_id)

    # Do not restart the server or recover unrelated in-flight requests.
    store = Store(database, recover_inflight=False, node_id=binding['authority_id'])
    members = RescueMembers(store, **binding)
    calls = RescueOperations(Network(store, binding['authority_id']), members, config.get('rescue_routes', {}))

    def check(member, path):
        # Under the same writer lock as the operation reservation. No transport
        # I/O or private-key read is performed here.
        fresh = _private_json(_private_path(config_path))
        cap = member['capabilities'][digest(['shell', action])]
        if (member['device_id'] != policy['device_id'] or path['kind'] != 'ssh'
                or cap['operation_id'] != policy['verification_id'] or fresh != config
                or _policy(fresh, node, action) != policy):
            raise PermissionError('rescue_local_binding_changed')

    calls.shell(node, policy['generation'], policy['path_id'], operation_id, action,
                policy=policy, check_binding=check)
    return _summary(calls.operation(node, operation_id), node, operation_id)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'invalid_rescue_local_arguments\n')


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--config', required=True)
    parser.add_argument('mode', choices=('run', 'status'))
    parser.add_argument('--node-id', required=True)
    parser.add_argument('--operation-id', required=True)
    parser.add_argument('--action')
    args = parser.parse_args(argv)
    if (args.mode == 'run') != (args.action is not None):
        parser.error('action_required_for_run_only')
    try:
        result = execute(args.config, args.node_id, args.operation_id, action=args.action)
    except Exception:
        print(json.dumps({'error': 'rescue_local_unavailable', 'automatic_retry': False}))
        return 1
    print(json.dumps(result, sort_keys=True))
    if result['state'] == 'finished':
        return 0 if args.mode == 'status' or result['exit_code'] == 0 else 1
    return 3 if result['state'] == 'unknown' else 4


if __name__ == '__main__':
    raise SystemExit(main())

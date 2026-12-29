"""Check or verify a local SSH binding, run one installed action, or read its original receipt.

The host can use its existing verifier or opt into a pinned executable check.
No CLI, HTTP or model argument can attest a path.
"""
import argparse
from contextlib import nullcontext, suppress
import hashlib
import json
from pathlib import Path
import re
import secrets
import time
from types import SimpleNamespace

from .business_checkpoint import _read_snapshot
from .business_writer_http import reject_unfenced_database
from .device_query import OPERATION_ID
from .enrollment_bootstrap import _private_json
from .networking import Network, canonical, digest, identifier
from .provider import _checked_path
from .provider_runtime import _owner_bytes
from .rescue_members import RescueMembers, _BINDING
from .rescue_operations import RescueOperations
from .rescue_paths import RescuePaths
from .rescue_runtime import RescueRuntime
from .rescue_ssh import pinned_ssh, validate_pin, verify_executable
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
    if (not isinstance(command, dict) or set(command) - {'executable_sha256'} != {'verification_id', 'argv'}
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
    if 'executable_sha256' in command:
        validate_pin(command['argv'][0], command['executable_sha256'])
        try:
            transport = pinned_ssh(ssh_config, binding['ssh_alias'])
        except (ValueError, OSError):
            raise ValueError('rescue_pinned_ssh_required') from None
        binding.update(executable_sha256=command['executable_sha256'], ssh_stamp=transport['stamp'])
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


def _admission_needs(config, members, policy, action):
    """Reuse the original prepare and challenge validation. Never create an invitation."""
    node, device, op = policy['node_id'], policy['device_id'], policy['verification_id']
    runtime = RescueRuntime(members, config.get('rescue_observers', {}), config.get('rescue_enrollments', {}))
    missing = []
    if not runtime.sources:
        missing.append('observer')
    if op not in runtime.challenges:
        missing.append('owner_challenge')
    if missing:
        return missing
    try:
        tool, original = runtime._open(node, op)
        challenge = tool.config['challenge']
        if original != device or challenge['capability_id'] != 'shell' or challenge['action'] != action:
            return ['original_challenge_binding']
        observer = tool.document['join']['peer_id']
        if not any(name == observer for name, _ in runtime.sources):
            return ['observer']
        args = dict(observer_id=observer, description=device, node_id=node, operation_id=op)
        result = runtime.dispatch('prepare', args, peer={'role': 'operator'})
        return result.get('needs') or ['original_challenge_binding']
    except (ValueError, OSError):
        return ['original_challenge_binding']


def check(config_path, node_id, action):
    """One read-only owner snapshot. No transport calls, initialization or grants."""
    node, action = identifier(node_id), identifier(action)
    config, database, binding = _installation(config_path)
    with _read_snapshot(database) as db:
        _authority(db, binding)
        # All the usual membership and prepare checks run on this same read-only connection.
        snapshot = SimpleNamespace(clock=time.time, transaction=lambda: nullcontext(db), _meta=Store._meta)
        members = RescueMembers(snapshot, **binding,
                                shell_path=lambda row, cap: installed_shell_path(config, row, cap))
        view = members.overview(RescuePaths(snapshot, members.guard), node, peer={'role': 'operator'})
        state, needs = view['state'], []
        try:
            policy = _policy(config, node, action)
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            reasons = {'rescue_pinned_ssh_required': 'ssh_pin',
                       'rescue_approved_executable_required': 'approved_executable'}
            needs.append(reasons.get(str(exc), 'local_binding'))
            policy = None
        if state == 'absent' or (state == 'invited' and not view['invitation_pending']):
            if policy:
                needs.extend(_admission_needs(config, members, policy, action))
            else:
                needs.extend(view['needs'])
        elif state != 'active':
            needs.extend(view['needs'])
        elif policy:
            cap = next((c for c in view['capabilities']
                        if c['capability_id'] == 'shell' and c['action'] == action), None)
            if policy['device_id'] != view['device_id'] or policy['generation'] != view['generation']:
                needs.append('original_device_binding')
            elif not cap or cap['operation_id'] != policy['verification_id']:
                needs.append('original_challenge_binding')
            elif not cap['verified']:
                needs.append('renew_verification')
            else:
                if policy['path_id'] not in cap['verified_paths']:
                    if 'ssh_stamp' not in policy:
                        needs.append('trusted_adapter')
                    elif view['connectivity']['mode'] == 'passive':
                        needs.append('peer_return')
                    else:
                        needs.append('verify')
                if not cap['allowed']:
                    needs.append('owner_grant')
        return dict(node_id=node, action=action, member_state=state, state='blocked' if needs else 'ready',
                    needs=needs, automatic_retry=False)


def verify(config_path, node_id, action):
    """Explicit one-shot observation. No command execution or business authorization."""
    node, action = identifier(node_id), identifier(action)
    config, database, binding = _installation(config_path)
    with _read_snapshot(database) as db:
        _authority(db, binding)
    policy = _policy(config, node, action)
    if 'ssh_stamp' not in policy:
        raise PermissionError('rescue_local_trusted_adapter_required')
    gen, path = policy['generation'], policy['path_id']
    store = Store(database, recover_inflight=False, node_id=binding['authority_id'])
    members = RescueMembers(store, **binding)
    with store.transaction() as db:
        member = members.guard(db, node, gen)
        cap = member['capabilities'].get(digest(['shell', action]))
        if (member['device_id'] != policy['device_id'] or not cap
                or cap['operation_id'] != policy['verification_id'] or cap['verified_until'] <= store.clock()):
            raise PermissionError('rescue_local_binding_changed')
        deadline = min(cap['verified_until'], store.clock() + 30)

    def guard(db, target, generation):
        current = members.guard(db, target, generation)
        # Recheck the original policy and all local trust material before
        # admitting the probe and again within the path publication transaction.
        if (current['version'] != member['version'] or store.clock() >= deadline
                or _installation(config_path)[0] != config or _policy(config, node, action) != policy):
            raise PermissionError('rescue_local_binding_changed')

    paths = RescuePaths(store, guard)
    paths.discover(node, gen, path, 'ssh')
    probe = paths.claim_probe(node, gen, allowed_paths=[path])
    if probe is None:
        status = paths.status(node, gen)
        retry_at = next(p['retry_at'] for p in status['paths'] if p['path_id'] == path)
        return dict(node_id=node, action=action, state='not_due', automatic_retry=False,
                    retry_at=None if status['mode'] == 'passive' else retry_at)
    try:
        transport = pinned_ssh(policy['ssh_config'], policy['ssh_alias'])
        if transport['stamp'] != policy['ssh_stamp']:
            raise PermissionError('rescue_local_binding_changed')
        challenge = digest(['mesh-rescue-ssh/1', path, cap['revision'], deadline, secrets.token_hex(32)])
        with paths._state(node, gen) as (record, now):
            paths._check_claim(paths._path(record, path), now, probe['claim'])
        started = time.monotonic()
        verify_executable(transport, policy['ssh_alias'], policy['commands'][action][0],
                          policy['executable_sha256'], challenge)
        elapsed = (time.monotonic() - started) * 1000
        view = paths.observe(node, gen, path, claim=probe['claim'], authenticated_node=node,
                             capabilities=['shell'], ttl=deadline - store.clock(), latency_ms=elapsed)
    except BaseException:
        # A failed challenge invalidates an earlier live observation. A late
        # failure must not overwrite a replacement's claim or a retired member.
        with suppress(ValueError, OSError):
            RescuePaths(store, members.guard).failed(node, gen, path, claim=probe['claim'])
        raise
    return dict(node_id=node, action=action, state='verified', generation=gen,
                verified_until=min(deadline, view['deadline']), automatic_retry=False)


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
    parser.add_argument('mode', choices=('run', 'status', 'check', 'verify'))
    parser.add_argument('--node-id', required=True)
    parser.add_argument('--operation-id')
    parser.add_argument('--action')
    args = parser.parse_args(argv)
    if ((args.mode in ('run', 'status')) != (args.operation_id is not None)
            or (args.mode != 'status') != (args.action is not None)):
        parser.error('invalid_mode_arguments')
    try:
        if args.mode in ('check', 'verify'):
            inspect = check if args.mode == 'check' else verify
            result = inspect(args.config, args.node_id, args.action)
            print(json.dumps(result, sort_keys=True))
            return 0 if result['state'] in ('ready', 'verified') else 1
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

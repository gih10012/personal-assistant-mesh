"""Collect one scoped, private discovery snapshot on an existing observer.

The owner installation chooses all sources. A USB port and a local network
interface produce unverified hints. Only a pinned near_link ping can identify
a peer, and no observation confers a capability or permission.
"""
import argparse
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import time

from . import near_link, network_inventory
from .enrollment import _private_directory, _text, document_sha256
from .enrollment_bootstrap import _path, _private_json, _write_new_private
from .phone_owner import atomic_private
from .rescue_enrollment import _observation


_FORMAT = 'mesh-rescue-observer/1'
_SCOPE = ('mesh_id', 'authority_id', 'owner_binding', 'observer_id', 'transport')
_ALIAS = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')
_USB_PORT = re.compile(r'[1-9][0-9]{0,2}-[1-9][0-9]{0,2}(?:\.[1-9][0-9]{0,2}){0,5}')
_USB_ID = re.compile(r'[0-9a-fA-F]{4}')
_SYS = Path('/sys')


def _require(condition, code='invalid_rescue_observer_config'):
    if not condition:
        raise ValueError(code)


def snapshot_path(config_path):
    """The server installs this exact path in rescue_observers."""
    path = Path(config_path)
    return path.with_name(path.name + '.observations') / 'current.json'


def _validate_target(target, transport):
    _require(isinstance(target, dict))
    _require(_ALIAS.fullmatch(_text(target.get('path_id'), 128)))
    _text(target.get('label'), 120)
    common = {'path_id', 'label'}
    if transport == 'usb':
        _require(set(target) == common | {'usb'})
        usb = target['usb']
        _require(isinstance(usb, dict) and set(usb) in ({'port'}, {'port', 'vendor', 'product'}))
        _require(_USB_PORT.fullmatch(_text(usb['port'])))
        for key in ('vendor', 'product'):
            if key in usb:
                _require(_USB_ID.fullmatch(_text(usb[key])))
    elif 'interface' in target:
        _require(set(target) == common | {'interface'})
        _require(_ALIAS.fullmatch(_text(target['interface'], 128)))
    else:
        _require(set(target) == common | {'near', 'device_type'})
        _require(target['device_type'] in ('computer', 'tablet', 'phone', 'server', 'unknown'))
        near = target['near']
        _require(isinstance(near, dict) and set(near) == {'config', 'address', 'port', 'peer_id'})
        _path(near['config'])
        _require(_ALIAS.fullmatch(_text(near['peer_id'], 128)))
        # Enforce the same numeric, local-only endpoint policy as the transport.
        near_link._endpoint(_text(near['address']), near['port'])


def _config(path):
    config = _private_json(path)
    _require(isinstance(config, dict) and set(config) - {'ttl_seconds'} == set(_SCOPE) | {'schema', 'targets'})
    _require(type(config['schema']) is int and config['schema'] == 1)
    _require(config['transport'] in ('usb', 'lan', 'wifi'))
    for key in _SCOPE:
        _text(config[key], 200)
    ttl = config.get('ttl_seconds', 30)
    _require(type(ttl) is int and 1 <= ttl <= 300)
    targets = config['targets']
    _require(isinstance(targets, list) and 1 <= len(targets) <= 16)
    for target in targets:
        _validate_target(target, config['transport'])
    _require(len({t['path_id'] for t in targets}) == len(targets))
    return config


def _usb_hint(selector):
    """Read only two bounded numeric attributes of one Linux USB device."""
    port = selector['port']
    # Linux bus entries are kernel symlinks into /sys/devices.
    try:
        device = (_SYS / 'bus/usb/devices' / port).resolve(strict=True)
    except FileNotFoundError:
        return None
    _require(device.name == port and _SYS / 'devices' in device.parents, 'invalid_usb_binding')
    directory = os.open(str(device), os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
    try:
        values = []
        for name in ('idVendor', 'idProduct'):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                _require(stat.S_ISREG(os.fstat(fd).st_mode), 'invalid_usb_attribute')
                value = os.read(fd, 8).decode('ascii').strip().lower()
                _require(_USB_ID.fullmatch(value), 'invalid_usb_attribute')
                values.append(value)
            finally:
                os.close(fd)
    finally:
        os.close(directory)
    if 'vendor' in selector and values != [selector['vendor'].lower(), selector['product'].lower()]:
        return None
    return values


def _ping(scope, near, identities):
    path = near['config']
    if path not in identities:
        identities[path] = near_link.NearIdentity.load(path)
    identity = identities[path]
    peer = near['peer_id']
    _require(identity.mesh_id == scope['mesh_id'] and identity.node_id == scope['observer_id']
             and peer in identity.peers, 'rescue_observer_identity_mismatch')
    # exchange verifies the certificate pin, request id and full receipt envelope.
    reply = asyncio.run(near_link.exchange(identity, near['address'], peer, port=near['port']))
    _require(reply['status'] == 'pong' and reply['source_node_id'] == peer, 'rescue_observer_ping_failed')
    return peer


def _collect(scope, target, interfaces, identities):
    path = target['path_id']
    common = dict(path_id=path, label=target['label'], system='unknown', has_desktop=None,
                  permissions=[], capabilities=[])
    if 'near' in target:
        return dict(common, device_id=_ping(scope, target['near'], identities), device_type=target['device_type'],
                    connected=True, authenticated=True)
    if 'usb' in target:
        metadata = _usb_hint(target['usb'])
        if metadata is None:
            return None
        kind = 'unknown'
    else:
        interface = interfaces.get(target['interface'])
        medium = 'wifi' if scope['transport'] == 'wifi' else 'ethernet'
        if (not interface or interface['kind'] != medium or interface['link_state'] != 'up'
                or not interface['admin_up'] or not interface['carrier_present']):
            return None
        metadata, kind = medium, 'interface'
    # Hints cannot claim a member ID. Local interface activity alone cannot
    # establish a connection to a specific remote device.
    hint = document_sha256([scope, path, metadata])
    return dict(common, device_id='hint-' + hint[:24], device_type=kind,
                connected='usb' in target, authenticated=False)


@contextmanager
def _publication(path, scope):
    """Only replace our own previous snapshot under a private directory lock."""
    import fcntl
    parent = path.parent
    marker = parent / 'publisher.json'
    empty = dict(scope, observations=[])
    owner = dict(format=_FORMAT, scope=document_sha256(scope))
    created = False
    try:
        parent.mkdir(mode=0o700)
        created = True
    except FileExistsError:
        pass
    _private_directory(parent, create=False)
    fd = os.open(str(parent), os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if created:
            _write_new_private(marker, dict(owner, current=document_sha256(empty)))
        saved = _private_json(marker)
        _require(isinstance(saved, dict) and saved == dict(owner, current=saved.get('current')),
                 'rescue_observer_directory_mismatch')
        if path.exists() or path.is_symlink():
            digest = document_sha256(_private_json(path))
            _require(digest in (saved['current'], document_sha256(empty)), 'rescue_snapshot_changed')
        # Invalidate stale evidence before I/O. A failed or interrupted refresh
        # must not leave the last successful ping usable for a new enrollment.
        atomic_private(path, empty)
        rows = []
        yield rows
        snapshot = dict(scope, observations=rows)
        _require(_private_json(marker) == saved and _private_json(path) == empty, 'rescue_snapshot_changed')
        # A restart between these two atomic writes sees only the empty snapshot.
        atomic_private(marker, dict(owner, current=document_sha256(snapshot)))
        atomic_private(path, snapshot)
    finally:
        os.close(fd)


def observe(config_path):
    """Refresh once. Only aggregate counts leave the private installation."""
    config_path = Path(config_path)
    _require(not any((parent / '.git').exists() for parent in config_path.parents),
             'rescue_config_outside_worktree_required')
    config = _config(config_path)
    scope = {key: config[key] for key in _SCOPE}
    ttl = config.get('ttl_seconds', 30)
    targets = config['targets']
    unavailable = 0
    with _publication(snapshot_path(config_path), scope) as rows:
        inventory, identities = None, {}
        if any('interface' in t for t in targets):
            inventory = network_inventory.inspect_network(scope['observer_id'], freshness_seconds=ttl, environ={})
        interfaces = {i['id']: i for i in inventory['interfaces']} if inventory else {}
        for target in targets:
            started = inventory['sample_time'] if 'interface' in target else time.time()
            try:
                if 'interface' in target:
                    _require(inventory['adapter_configured'] and not any(
                        d.startswith(('links_', 'network_manager_', 'adapter_')) for d in inventory['diagnostics']),
                        'rescue_interface_unavailable')
                row = _collect(scope, target, interfaces, identities)
            except (ValueError, OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                unavailable += 1
                continue
            if row is not None:
                row.update(observed_at=started, expires_at=started + ttl)
                rows.append(row)
        _require(_config(config_path) == config, 'rescue_observer_config_changed')
        # A registry can be rotated while another endpoint is in flight.
        for path, identity in identities.items():
            _require(near_link.NearIdentity.load(path) == identity, 'rescue_observer_identity_changed')
        now = time.time()
        # A later probe may have consumed an earlier observation's entire TTL.
        for row in rows[:]:
            if not _observation(row, scope['observer_id'], scope['transport'], now)['fresh']:
                rows.remove(row)
                unavailable += 1
    return dict(format=_FORMAT, observed=len(rows), authenticated=sum(r['authenticated'] for r in rows),
                unavailable=unavailable, managed_use_authorized=False)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'invalid_rescue_observer_arguments\n')


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--config', required=True, help='Absolute path to the private observer configuration')
    args = parser.parse_args(argv)
    try:
        report = observe(args.config)
    except Exception:
        print(json.dumps({'error': 'rescue_observation_failed'}))
        return 1
    print(json.dumps(report, sort_keys=True))
    return 1 if report['unavailable'] else 0


if __name__ == '__main__':
    raise SystemExit(main())

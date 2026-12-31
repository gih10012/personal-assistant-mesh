"""Local owner fetch, resume, cancel or check a pre-authorized rescue file."""
import argparse
import hashlib
import json

from .business_checkpoint import _read_snapshot
from .device_query import OPERATION_ID
from .networking import Network, canonical, digest, identifier
from .rescue_file_rpc import CHUNK, manifest
from .rescue_file_routes import FileRoutes, installed_file_paths
from .rescue_file_sink import inbox
from .rescue_local import _authority, _installation
from .rescue_members import RescueMembers
from .rescue_operations import RescueOperations
from .rescue_paths import RescuePaths
from .store import Conflict, Store


def _key(node, op):
    return 'rescue:file:' + digest([node, op])


def _latest(node, generation):
    return 'rescue:file:latest:' + digest([node, generation])


def progress_view(db, node, generation):
    """One small view for already authorized readers. No path, aliases or content."""
    op = Store._meta(db, _latest(node, generation))
    row = Store._meta(db, _key(node, op)) if op else None
    if not row or row['generation'] != generation or row['node_id'] != node or row['operation_id'] != op:
        return None
    return {key: row[key] for key in ('operation_id', 'state', 'offset', 'size', 'selection_reason', 'updated_at')}


def _receipt(row, state):
    return dict(state=state, capability='file.read', **{key: row[key] for key in
                ('operation_id', 'node_id', 'generation', 'path_id', 'size', 'single_path', 'fingerprint')})


def _record(db, node, op):
    receipt = RescueOperations._read(db, node, op)
    row = Store._meta(db, _key(node, op))
    if not receipt and not row:
        return None
    if (not row or not receipt or receipt['capability_id'] != 'file.read'
            or receipt['actor'] != {'role': 'operator'}
            or receipt['action'] != row['file_id'] or receipt['fingerprint'] != row['fingerprint']
            or any(row[key] != receipt[key] for key in ('generation', 'node_id', 'operation_id'))
            or (receipt['state'] == 'finished') != (row['state'] in ('finished', 'cancelled'))
            or (receipt['state'] == 'finished' and
                canonical(receipt['result']) != canonical(_receipt(row, row['state'])))):
        raise Conflict('rescue_file_receipt_mismatch')
    return row


def _view(row):
    return {key: row[key] for key in ('node_id', 'operation_id', 'generation', 'file_id', 'state',
                                       'size', 'offset', 'path_id', 'selection_reason', 'updated_at')}


class _Transfer:
    def __init__(self, config_path, installation, node, op, file_id, *, only_path=None):
        config, database, binding = installation
        self.config_path, self.installation = config_path, installation
        self.node, self.op, self.only_path = node, op, only_path
        self.policy = config['rescue_files'][node][file_id]
        if not isinstance(self.policy, dict) or set(self.policy) != {'manifest', 'directory', 'routes'}:
            raise ValueError('invalid_rescue_file_policy')
        spec = self.spec = manifest(self.policy['manifest'])
        if (spec['file_id'] != file_id or spec['node_id'] != node or
                any(spec[key] != binding[key] for key in ('authority_id', 'mesh_id'))):
            raise PermissionError('rescue_file_identity_mismatch')
        self.gen = spec['generation']
        identity = ['file.read', spec, self.policy['directory']]
        if only_path is not None:
            identity.append(only_path)
        self.fingerprint = digest(identity)
        self.store = Store(database, recover_inflight=False, node_id=binding['authority_id'])
        self.members = RescueMembers(self.store, **binding)
        self.calls = RescueOperations(Network(self.store, binding['authority_id']), self.members, {})
        self.paths = RescuePaths(self.store, self._authorize)

    def _authorize(self, db, node, generation):
        if (self.node != node or self.gen != generation
                or _installation(self.config_path) != self.installation):
            raise PermissionError('rescue_file_installation_changed')
        member = self.members.require(db, node, generation, 'file.read', self.spec['file_id'])
        cap = member['capabilities'][digest(['file.read', self.spec['file_id']])]
        if (member['device_id'] != self.spec['device_id']
                or cap['operation_id'] != self.spec['verification_id']):
            raise PermissionError('rescue_file_verification_changed')
        return member

    def _check(self, db, path_id=None):
        if path_id is None:
            self._authorize(db, self.node, self.gen)
        else:
            self.paths.require(db, self.node, self.gen, path_id, 'file.read')

    def guard(self, path_id):
        with self.store.transaction() as db:
            self._check(db, path_id)

    def _save(self, db, row):
        row['updated_at'] = self.store.clock()
        self.store._set(db, _key(self.node, self.op), row)
        self.store._set(db, _latest(self.node, self.gen), self.op)

    def _start(self, path, sink):
        with self.store.transaction() as db:
            self._check(db, path['path_id'])
            self.calls._start(db, self.node, self.gen, self.op, 'file.read', self.spec['file_id'],
                              {'role': 'operator'}, path, self.fingerprint)
            row = dict(node_id=self.node, generation=self.gen, operation_id=self.op,
                       file_id=self.spec['file_id'], fingerprint=self.fingerprint,
                       state='partial', offset=0, size=self.spec['size'], inode=sink.create(),
                       prefix_sha256=hashlib.sha256(b'').hexdigest(), path_id=path['path_id'],
                       single_path=True, path_revision=path['revision'], selection_reason=path['selection_reason'],
                       only_path=self.only_path)
            self._save(db, row)
            return row

    def _finish(self, db, row, state, *, recovered=False):
        result = _receipt(row, state)
        if not recovered and state == 'finished' and row['single_path'] and row['size']:
            # A local crash after link can be reconciled after a route expires.
            # Its old observation must not become fresh proof for release.
            current = self.paths.status(self.node, self.gen, db=db)['paths']
            if any(p['path_id'] == row['path_id'] and p['revision'] == row.get('path_revision')
                   and 'file.read' in p['capabilities'] for p in current):
                self.paths.record_receipt(self.node, self.gen, row['path_id'], 'file.read', self.op,
                                          result, db=db, revision=row['path_revision'])
        self.calls.network._finish_execution(self.node, self.op, result, db=db)
        self.members.settled(db, self.node, self.op)
        row.update(state=state)
        self._save(db, row)
        return _view(row)

    def _installed(self, member):
        cap = member['capabilities'][digest(['file.read', self.spec['file_id']])]
        return installed_file_paths(self.installation[0], member, cap)

    def release(self, old, replacement, original):
        if (original['fingerprint'] != self.fingerprint or original['state'] != 'finished'
                or not original['size'] or not original['single_path'] or original['path_id'] != replacement):
            raise Conflict('rescue_file_replacement_not_verified')

        def check(db, node, generation):
            member = self._authorize(db, node, generation)
            if (not {old, replacement} <= self._installed(member)
                    or _record(db, node, self.op) != original):
                raise Conflict('rescue_file_replacement_changed')
            return member

        def read(selected, capability, operation_id):
            routes = FileRoutes(self.paths, self.policy['routes'], self.spec, self.op, self.guard)
            try:
                # Constructors reject duplicate endpoints. Revalidate the
                # replacement independently and never fall back to the old one.
                if not {old, replacement} <= routes.sources.keys():
                    raise Conflict('rescue_file_replacement_changed')
                routes.verify_replacement(selected['path_id'], self.spec)
            finally:
                routes.close()
            return dict(state='finished', operation_id=operation_id, node_id=self.node, generation=self.gen,
                        capability=capability, path_id=selected['path_id'], size=self.spec['size'],
                        single_path=True, fingerprint=self.fingerprint)

        paths = RescuePaths(self.store, check)
        retired = paths.release(self.node, self.gen, old, replacement, 'file.read', self.op, read_receipt=read)
        return {key: retired[key] for key in ('state', 'path_id', 'released_to')}

    def run(self, mode):
        with inbox(self.policy['directory'], self.spec, self.op) as sink:
            with self.store.transaction() as db:
                row = _record(db, self.node, self.op)
                if row and row['fingerprint'] != self.fingerprint:
                    raise Conflict('rescue_original_file_required')
                if row and (mode == 'fetch' or row['state'] != 'partial'):
                    return _view(row)
                if mode != 'fetch' and not row:
                    raise Conflict('rescue_file_not_started')
                if mode == 'cancel':
                    # Owner-only cleanup of this unpublished inode, even after
                    # exit. No remote I/O and no new membership or grant.
                    sink.discard(row)
                    return self._finish(db, row, 'cancelled')
                # A crash between the atomic link and the receipt commit
                # leaves a *published* file. Settle only that exact inode
                # without reviving its route or requiring a fresh grant.
                published = bool(row and row['offset'] == row['size'] and sink.published())
                if not published:
                    self._check(db)
            linked = sink.restore(row, published_only=published) if row else False
            if not row or row['offset'] < row['size']:
                row = self._copy(row, sink)
                if not row:
                    return dict(node_id=self.node, operation_id=self.op, state='not_submitted')
                if row['offset'] != row['size']:
                    return _view(row)
            verified = sink.verify(row)
            with self.store.transaction() as db:
                if linked:
                    _authority(db, self.installation[2])
                else:
                    member = self._authorize(db, self.node, self.gen)
                    if row['path_id'] not in self._installed(member):
                        raise PermissionError('rescue_file_installation_changed')
                if _record(db, self.node, self.op) != row:
                    raise Conflict('rescue_transfer_changed')
                sink.publish(verified, linked)
                return self._finish(db, row, 'finished', recovered=linked)

    def _copy(self, row, sink):
        routes = FileRoutes(self.paths, self.policy['routes'], self.spec, self.op, self.guard,
                            only_path=self.only_path)
        try:
            routes.probe()
            if not row:
                selected = routes.select(self.spec['size'])
                if not selected:
                    return None
                row = self._start(selected, sink)
            while row['offset'] < row['size']:
                remaining = row['size'] - row['offset']
                received = routes.read(row['offset'], min(CHUNK, remaining), remaining)
                if received is None:
                    break
                block, path = received
                path_id = path['path_id']
                self.guard(path_id)
                prefix = sink.append(block, row)
                with self.store.transaction() as db:
                    current = self.paths.require(db, self.node, self.gen, path_id, 'file.read')
                    if current['revision'] != path['revision'] or _record(db, self.node, self.op) != row:
                        raise Conflict('rescue_transfer_changed')
                    if row['path_id'] != path_id:
                        row.update(single_path=False, path_id=path_id, selection_reason='path_changed')
                    elif row['single_path']:
                        row['selection_reason'] = path['selection_reason']
                    row.update(offset=row['offset'] + len(block), prefix_sha256=prefix,
                               path_revision=path['revision'])
                    self._save(db, row)
            return row
        finally:
            routes.close()


def execute(config_path, mode, node_id, operation_id, *, file_id=None, path_id=None, replacement=None):
    node, op = identifier(node_id), operation_id
    if (mode not in ('fetch', 'resume', 'file-status', 'cancel', 'release')
            or (mode == 'release' and path_id is None)
            or (mode not in ('fetch', 'release') and path_id is not None)
            or (mode == 'release') != (replacement is not None)
            or not isinstance(op, str) or not OPERATION_ID.fullmatch(op)
            or (mode == 'fetch') != (file_id is not None)):
        raise ValueError('invalid_rescue_file_request')
    only_path = identifier(path_id) if mode == 'fetch' and path_id is not None else None
    installation = _installation(config_path)
    with _read_snapshot(installation[1]) as db:
        _authority(db, installation[2])
        original = _record(db, node, op)
        if original:
            if ((file_id is not None and file_id != original['file_id'])
                    or (only_path is not None and only_path != original.get('only_path'))):
                raise Conflict('rescue_original_file_required')
            only_path = original.get('only_path')
            if mode in ('file-status', 'fetch') or (mode != 'release' and original['state'] != 'partial'):
                return _view(original)
            file_id = original['file_id']
        elif mode != 'fetch':
            return dict(node_id=node, operation_id=op, state='missing')
    transfer = _Transfer(config_path, installation, node, op, identifier(file_id), only_path=only_path)
    if mode == 'release':
        return transfer.release(identifier(path_id), identifier(replacement), original)
    return transfer.run(mode)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'invalid_rescue_file_arguments\n')


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--config', required=True)
    parser.add_argument('mode', choices=('fetch', 'resume', 'file-status', 'cancel', 'release'))
    parser.add_argument('--path-id')
    parser.add_argument('--replacement')
    parser.add_argument('--node-id', required=True)
    parser.add_argument('--operation-id', required=True)
    parser.add_argument('--file-id')
    args = parser.parse_args(argv)
    if ((args.mode == 'fetch') != (args.file_id is not None)
            or (args.mode == 'release' and args.path_id is None)
            or (args.mode not in ('fetch', 'release') and args.path_id is not None)
            or (args.mode == 'release') != (args.replacement is not None)):
        parser.error('invalid_rescue_file_arguments')
    try:
        result = execute(args.config, args.mode, args.node_id, args.operation_id, file_id=args.file_id,
                         path_id=args.path_id, replacement=args.replacement)
    except Exception:
        print(json.dumps({'error': 'rescue_file_unavailable', 'automatic_retry': False}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return {'finished': 0, 'cancelled': 0, 'released': 0, 'partial': 3, 'missing': 4,
            'not_submitted': 5}[result['state']]


if __name__ == '__main__':
    raise SystemExit(main())

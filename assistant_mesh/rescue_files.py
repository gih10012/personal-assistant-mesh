"""Local owner fetch, resume, cancel or check a pre-authorized rescue file."""
import argparse
import hashlib
import json

from .business_checkpoint import _read_snapshot
from .device_query import OPERATION_ID
from .networking import Network, digest, identifier
from .rescue_file_rpc import CHUNK, manifest
from .rescue_file_routes import FileRoutes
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


def _record(db, node, op):
    receipt = RescueOperations._read(db, node, op)
    row = Store._meta(db, _key(node, op))
    if not receipt and not row:
        return None
    if (not row or not receipt or receipt['capability_id'] != 'file.read'
            or receipt['actor'] != {'role': 'operator'}
            or receipt['action'] != row['file_id'] or receipt['fingerprint'] != row['fingerprint']
            or any(row[key] != receipt[key] for key in ('generation', 'node_id', 'operation_id'))
            or (receipt['state'] == 'finished') != (row['state'] in ('finished', 'cancelled'))):
        raise Conflict('rescue_file_receipt_mismatch')
    return row


def _view(row):
    return {key: row[key] for key in ('node_id', 'operation_id', 'generation', 'file_id', 'state',
                                       'size', 'offset', 'path_id', 'selection_reason', 'updated_at')}


class _Transfer:
    def __init__(self, config_path, installation, node, op, file_id):
        config, database, binding = installation
        self.config_path, self.installation = config_path, installation
        self.node, self.op = node, op
        self.policy = config['rescue_files'][node][file_id]
        if not isinstance(self.policy, dict) or set(self.policy) != {'manifest', 'directory', 'routes'}:
            raise ValueError('invalid_rescue_file_policy')
        spec = self.spec = manifest(self.policy['manifest'])
        if (spec['file_id'] != file_id or spec['node_id'] != node or
                any(spec[key] != binding[key] for key in ('authority_id', 'mesh_id'))):
            raise PermissionError('rescue_file_identity_mismatch')
        self.gen = spec['generation']
        self.fingerprint = digest(['file.read', spec, self.policy['directory']])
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
                       single_path=True, selection_reason='verified_path')
            self._save(db, row)
            return row

    def _finish(self, db, row, state):
        result = dict(state=state, operation_id=self.op, node_id=self.node, generation=self.gen,
                      capability='file.read', path_id=row['path_id'], size=row['size'],
                      single_path=row['single_path'], fingerprint=self.fingerprint)
        self.calls.network._finish_execution(self.node, self.op, result, db=db)
        self.members.settled(db, self.node, self.op)
        row.update(state=state)
        self._save(db, row)
        return _view(row)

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
                self._check(db)
            linked = sink.restore(row) if row else False
            if not row or row['offset'] < row['size']:
                row = self._copy(row, sink)
                if not row:
                    return dict(node_id=self.node, operation_id=self.op, state='not_submitted')
                if row['offset'] != row['size']:
                    return _view(row)
            verified = sink.verify(row)
            with self.store.transaction() as db:
                self._check(db)
                if _record(db, self.node, self.op) != row:
                    raise Conflict('rescue_transfer_changed')
                sink.publish(verified, linked)
                return self._finish(db, row, 'finished')

    def _copy(self, row, sink):
        routes = FileRoutes(self.paths, self.policy['routes'], self.spec, self.op, self.guard)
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
                block, path_id = received
                self.guard(path_id)
                prefix = sink.append(block, row)
                with self.store.transaction() as db:
                    self._check(db, path_id)
                    if _record(db, self.node, self.op) != row:
                        raise Conflict('rescue_transfer_changed')
                    if row['path_id'] != path_id:
                        row.update(single_path=False, path_id=path_id, selection_reason='path_changed')
                    elif row['single_path'] and row['offset'] > 0:
                        row['selection_reason'] = 'measured_transfer'
                    row.update(offset=row['offset'] + len(block), prefix_sha256=prefix)
                    self._save(db, row)
            return row
        finally:
            routes.close()


def execute(config_path, mode, node_id, operation_id, *, file_id=None):
    node, op = identifier(node_id), operation_id
    if (mode not in ('fetch', 'resume', 'file-status', 'cancel')
            or not isinstance(op, str) or not OPERATION_ID.fullmatch(op)
            or (mode == 'fetch') != (file_id is not None)):
        raise ValueError('invalid_rescue_file_request')
    installation = _installation(config_path)
    with _read_snapshot(installation[1]) as db:
        _authority(db, installation[2])
        original = _record(db, node, op)
        if original:
            if file_id is not None and file_id != original['file_id']:
                raise Conflict('rescue_original_file_required')
            if mode in ('file-status', 'fetch') or original['state'] != 'partial':
                return _view(original)
            file_id = original['file_id']
        elif mode != 'fetch':
            return dict(node_id=node, operation_id=op, state='missing')
    return _Transfer(config_path, installation, node, op, identifier(file_id)).run(mode)


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'invalid_rescue_file_arguments\n')


def main(argv=None):
    parser = _Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--config', required=True)
    parser.add_argument('mode', choices=('fetch', 'resume', 'file-status', 'cancel'))
    parser.add_argument('--node-id', required=True)
    parser.add_argument('--operation-id', required=True)
    parser.add_argument('--file-id')
    args = parser.parse_args(argv)
    if (args.mode == 'fetch') != (args.file_id is not None):
        parser.error('file_id_required_for_fetch')
    try:
        result = execute(args.config, args.mode, args.node_id, args.operation_id, file_id=args.file_id)
    except Exception:
        print(json.dumps({'error': 'rescue_file_unavailable', 'automatic_retry': False}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return {'finished': 0, 'cancelled': 0, 'partial': 3, 'missing': 4, 'not_submitted': 5}[result['state']]


if __name__ == '__main__':
    raise SystemExit(main())

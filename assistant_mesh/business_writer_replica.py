"""Read-only replication from one explicitly pinned activated writer file."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
from urllib.parse import urlsplit

from .business_checkpoint import _read_snapshot
from .business_journal import Journal, MAX_BYTES, PREFIX, digest
from .business_replica_api import PREFIX as ROUTE
from .business_writer_activation import ledger_path
from .business_writer_commit import _identity, _pin
from .business_writer_seal import _identifier, _integer
from .business_writer_startup import _configuration, _evidence, _path, _proof
from .config import private_json


FORMAT = 'amita-business-writer-replica-policy/1'
SOURCE = 'amita-business-writer-replica-source/1'


def _binding(startup_policy):
    startup = private_json(_path(startup_policy))
    paths = _configuration(startup)
    transfer, activation, _ = _evidence(paths)
    _proof(startup, transfer, activation, activation)
    database = paths['database']
    if Path(activation['database']) != database or database != ledger_path(database.parent, transfer):
        raise ValueError('business_writer_replica_ledger_binding_conflict')
    return startup, database, activation


def _source(activation, inode):
    return dict(format=SOURCE, activation_sha256=digest(activation), device=inode[0], inode=inode[1])


def capture_replica_source(startup_policy):
    """Persist this file pin in the replica policy before mounting the reader."""
    _, path, activation = _binding(startup_policy)
    inode = _identity(path)
    with _read_snapshot(path) as db:
        _pin(db, path, activation, inode)
    return _source(activation, inode)


class _ReadOnlyLedger:
    def __init__(self, path):
        self.path = str(path)

    @contextmanager
    def transaction(self):
        # Journal's read methods can reuse this interface. No Store constructor,
        # WAL setup, schema install, ACK or journal-pruning transaction is run.
        with _read_snapshot(self.path) as db:
            yield db


class _BoundJournal(Journal):
    def __init__(self, path, activation, inode, policy):
        self.path, self.activation, self.inode = path, activation, inode
        super().__init__(_ReadOnlyLedger(path), policy)

    def _description(self, db):
        # snapshot_begin opens its own read-only connection, so binding checks
        # belong here too, inside the exact read snapshot being exported.
        db.row_factory = sqlite3.Row
        _pin(db, self.path, self.activation, self.inode)
        description = super()._description(db)
        description.pop('ack_protocol', None)
        description.pop('empty_table_upgrade_protocol', None)
        return dict(description, writer_activation_sha256=digest(self.activation),
                    replica_source_read_only=True)

    def _snapshot_owned(self, owner, snapshot_id):
        # A snapshot retains old pages while normal writes advance the head.
        # It must not outlive replacement, resealing or a changed manifest.
        with _read_snapshot(self.path) as db:
            _pin(db, self.path, self.activation, self.inode)
        value = super()._snapshot_owned(owner, snapshot_id)
        if value['db'] is not None:
            _pin(value['db'], self.path, self.activation, self.inode)
        return value


class ActivatedReplica:
    """Serve only the existing status/export/snapshot protocol to scoped peers."""

    def __init__(self, config):
        policy = private_json(_path(config['activated_ledger_replica']))
        if (not isinstance(policy, dict) or set(policy) != {'format', 'startup_policy', 'original_source'}
                or policy.get('format') != FORMAT):
            raise ValueError('business_writer_replica_explicit_policy_required')
        startup, database, activation = _binding(policy['startup_policy'])
        if (('database' in config and Path(config['database']) != database)
                or config.get('node_id', startup['holder']) != startup['holder']):
            raise ValueError('business_writer_replica_ledger_binding_conflict')
        source = policy['original_source']
        if (not isinstance(source, dict) or set(source) != {'format', 'activation_sha256', 'device', 'inode'}
                or not _integer(source.get('device')) or not _integer(source.get('inode'), 1)):
            raise ValueError('business_writer_replica_original_source_required')
        self.inode = _identity(database)
        if source != _source(activation, self.inode):
            raise ValueError('business_writer_replica_original_source_required')
        # Existing guards validate their own signed startup evidence. Require
        # this optional reader to name that same activation; no registry changes
        # are needed when a new guarded mutation type is added.
        guards = config['activated_ledger_guard']
        for path in guards if isinstance(guards, list) else [guards]:
            guard = private_json(_path(path))
            guarded = private_json(_path(guard['startup_policy']))
            if any(guarded.get(key) != startup[key] for key in
                   ('activation_sha256', 'holder', 'database', 'sole_live_grant')):
                raise ValueError('business_writer_replica_guard_binding_conflict')
        self.readers = {}
        for peer in config['peers']:
            if peer.get('role') != 'replica_reader':
                continue
            node = peer.get('node')
            if (not _identifier(node) or peer.get('capabilities') != ['business.replica.read']
                    or node in self.readers):
                raise ValueError('business_writer_replica_reader_binding_invalid')
            self.readers[node] = peer
        if not self.readers:
            raise ValueError('business_writer_replica_reader_required')
        with _read_snapshot(database) as db:
            _pin(db, database, activation, self.inode)
            row = db.execute('SELECT policy FROM ' + PREFIX + 'state WHERE singleton=1').fetchone()
            coverage = json.loads(row[0])
        self.database = database
        self.journal = _BoundJournal(database, activation, self.inode, coverage)

    def handles(self, path, peer):
        return peer.get('role') == 'replica_reader' or urlsplit(path).path.startswith(ROUTE)

    def dispatch(self, method, path, payload, peer):
        parsed = urlsplit(path)
        if (peer.get('role') != 'replica_reader' or not isinstance(peer.get('node'), str)
                or self.readers.get(peer['node']) != peer or method != 'POST'
                or parsed.query or parsed.fragment or parsed.scheme or parsed.netloc
                or not parsed.path.startswith(ROUTE) or not isinstance(payload, dict)):
            raise PermissionError('business_writer_replica_reader_route_not_authorized')
        action = parsed.path[len(ROUTE):]
        owner = ('replica_reader', peer['node'])
        try:
            if _identity(self.database) != self.inode:
                raise ValueError('business_writer_replica_original_source_required')
            result = self._read(action, payload, owner)
            if _identity(self.database) != self.inode:
                raise ValueError('business_writer_replica_original_source_required')
            return result
        except (OSError, ValueError, sqlite3.Error):
            # Release pinned readers on loss of the bound source. Ordinary bad
            # request/owner errors do not cancel another reader's snapshot.
            try:
                with _read_snapshot(self.database) as db:
                    _pin(db, self.database, self.journal.activation, self.inode)
            except (OSError, ValueError, sqlite3.Error):
                self.close()
            raise

    def _read(self, action, payload, owner):
        if action == 'status' and not payload:
            return self.journal.status()
        if action == 'export' and {'after', 'incarnation', 'generation'} <= set(payload) <= {
                'after', 'incarnation', 'generation', 'limit', 'max_bytes'}:
            return self.journal.export(payload['after'], payload['incarnation'], payload['generation'],
                                       payload.get('limit', 100), payload.get('max_bytes', MAX_BYTES))
        if action == 'snapshot':
            verb = payload.get('action')
            if verb == 'begin' and {'action'} <= set(payload) <= {'action', 'blob_mode'}:
                return self.journal.snapshot_begin(owner, payload.get('blob_mode', 'inline'))
            if verb == 'page' and {'action', 'snapshot_id', 'after'} <= set(payload) <= {
                    'action', 'snapshot_id', 'after', 'limit', 'max_bytes'}:
                return self.journal.snapshot_page(owner, payload['snapshot_id'], payload['after'],
                    payload.get('limit', 100), payload.get('max_bytes', MAX_BYTES))
            if verb == 'blob' and set(payload) == {'action', 'snapshot_id', 'sha256'}:
                return self.journal.snapshot_blob(owner, payload['snapshot_id'], payload['sha256'])
            if verb == 'end' and set(payload) == {'action', 'snapshot_id'}:
                return self.journal.snapshot_end(owner, payload['snapshot_id'])
        # ACK, refresh, retention configuration, pruning and all unrelated
        # business/worker routes require separate fenced write authority.
        raise PermissionError('business_writer_replica_reader_route_not_authorized')

    def close(self):
        self.journal.close()

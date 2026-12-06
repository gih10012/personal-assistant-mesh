"""Owner-installed file tools on the original phone allocation path."""
import base64
import hashlib
import json
from pathlib import Path

from .config import private_json
from .ingress import _identifier
from .session_nodes import arguments
from .store import Conflict


FORMAT = 'amita-phone-workspace/1'
STATUS = 'mesh_phone_workspace_status'
SUFFIX = ':workspace-files-v1'
KIND = 'device.workspace'
READ = 'file.read.workspace'
WRITE = 'file.write.workspace'
MAX_BYTES = 65536
MAX_INLINE_WRITE_BYTES = 4096
OBSERVATION = '/v1/phone/workspace/observation'
VERIFIER = 'source:phone-workspace-presence'
METRIC = 'phone.workspace.reachable'
SCHEDULED_SUFFIX = ':workspace-scheduled-v1'
SCHEDULED_PRESENCE = 'amita.phone.workspace.scheduled:'
SCHEDULED_TTL = 30
SPEC = {'contract': FORMAT, 'actions': [READ, WRITE], 'max_read_bytes': MAX_BYTES,
        'max_inline_write_bytes': MAX_INLINE_WRITE_BYTES,
        'workspace': 'app_owned', 'execution_verification': 'declared_only'}


def path_valid(value):
    if (not isinstance(value, str) or not value or len(value) > 255 or '\\' in value
            or len(json.dumps(value)) > 512
            or any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value)):
        return False
    return all(part not in ('', '.', '..') for part in value.split('/'))


class PhoneWorkspace:
    def __init__(self, authority):
        self.authority = authority
        self.path = Path(authority.config_path).absolute().with_name('workspace-owner.json')
        self.policy = self._read()

    def _read(self):
        if not self.path.exists() and not self.path.is_symlink():
            return None
        value = private_json(self.path)
        if not isinstance(value, dict) or set(value) != {'format', 'node_id', 'session_id'} or value['format'] != FORMAT:
            raise ValueError('phone_workspace_owner_policy_invalid')
        for key in ('node_id', 'session_id'):
            _identifier(value[key], 'phone_workspace_' + key)
        return value

    def matches(self, node):
        return self.policy is not None and all(self.policy[key] == node[key] for key in ('node_id', 'session_id'))

    def available(self, node):
        if not self.matches(node):
            return False
        try:
            return self._read() == self.policy
        except (OSError, ValueError):
            return False

    @staticmethod
    def identity(node):
        return node['node_id'] + SUFFIX

    def capabilities(self, node, installed=False):
        enabled = self.matches(node) if installed else self.available(node)
        return node['capabilities'] + ([self.identity(node)] if enabled else [])

    def install(self, node):
        if not self.matches(node):
            return
        store, resources = self.authority.store, self.authority.api.resources
        identity, actor = self.identity(node), 'node:' + node['node_id']
        with store.transaction() as db:
            now = store.clock()
            row = db.execute('SELECT * FROM capabilities WHERE id=?', (identity,)).fetchone()
            if row is None:
                # The frozen receiver's Registry has no advertise(health=...).
                # Use the existing owner installed-adapter insertion pattern.
                db.execute('INSERT INTO capabilities VALUES(?,?,?,?,?,?,1,?,?,0,?,?)',
                    (identity, actor, KIND, '', json.dumps(SPEC, sort_keys=True, separators=(',', ':')),
                     0, 'unavailable', now, now, now))
                resources._audit(db, actor, 'advertise', identity,
                                 {'epoch': 1, 'kind': KIND, 'installation': 'owner_workspace_declared'})
            else:
                self.validate_registry(row, node)
                db.execute("UPDATE capabilities SET health=CASE WHEN health='failed' THEN health ELSE 'unavailable' END,"
                           'deadline=?,updated=? WHERE id=? AND revoked=0', (now, now, identity))
            scheduled = self._scheduled(db, node)
            if scheduled is not None:
                scheduled.update(capabilities=[], expires=now)
                db.execute('UPDATE meta SET value=? WHERE key=?', (json.dumps(scheduled), SCHEDULED_PRESENCE + node['node_id']))

    def validate_registry(self, row, node):
        if (row['principal'] != 'node:' + node['node_id'] or row['kind'] != KIND
                or row['epoch'] != 1 or json.loads(row['spec']) != SPEC):
            raise PermissionError('phone_workspace_original_capability_required')

    def select_scheduled(self, node, session_id):
        if session_id != node['node_id'] + SCHEDULED_SUFFIX or session_id in (node['session_id'], node.get('control_session_id')):
            return None
        if not self.matches(node):
            raise PermissionError('phone_workspace_owner_binding_required')
        return dict(node, session_id=session_id, capabilities=[self.identity(node)],
                    _workspace_scheduled=True, _workspace_owner_session=node['session_id'])

    @staticmethod
    def owner_session(node):
        if not node.get('_workspace_scheduled'):
            return node
        owner = dict(node, session_id=node['_workspace_owner_session'])
        del owner['_workspace_scheduled'], owner['_workspace_owner_session']
        return owner

    def _scheduled(self, db, node):
        saved = db.execute('SELECT value FROM meta WHERE key=?', (SCHEDULED_PRESENCE + node['node_id'],)).fetchone()
        row = json.loads(saved['value']) if saved else None
        if row is None or row['owner_session'] != self.owner_session(node)['session_id']:
            return None
        return row

    def scheduled_presence(self, db, node, *, live=False, capability=None):
        row = self._scheduled(db, node)
        if row is None:
            raise PermissionError('phone_workspace_scheduled_session_not_connected')
        if live and (not self.available(self.owner_session(node)) or not row['capabilities']
                     or row['expires'] <= self.authority.store.clock()
                     or capability is not None and capability not in row['capabilities']):
            raise Conflict('phone_workspace_scheduled_window_closed')
        return row

    def scheduled_view(self, node, row):
        online = bool(row['capabilities']) and row['expires'] > self.authority.store.clock()
        return {'node_id': node['node_id'], 'session_id': node['session_id'], 'lifecycle': 'work-scheduler',
                'network': {'state': 'online' if online else 'offline', 'expires_at': row['expires'],
                            'presence_ttl_seconds': self._scheduled_ttl()},
                'managed_capabilities': row['capabilities'] if online else []}

    def _scheduled_ttl(self):
        return min(self.authority.sessions.ttl, SCHEDULED_TTL)

    def scheduled_control(self, node, action, payload):
        value = arguments(action, payload)
        expected = [self.identity(node)] if value['online'] else []
        if value['capabilities'] != expected or value['model_state'] != 'unknown' or (
                value['agent_state'] != ('ready' if expected else 'idle')):
            raise PermissionError('phone_workspace_scheduled_capability_scope_required')
        owner = self.owner_session(node)
        if value['online'] and not self.read_status(owner, {'session_id': owner['session_id']})['enabled']:
            raise PermissionError('phone_workspace_owner_binding_required')
        fingerprint = hashlib.sha256(json.dumps([action, value], sort_keys=True).encode()).hexdigest()
        receipt = 'phone-workspace:' + hashlib.sha256(
            json.dumps([node['session_id'], value['control_id']]).encode()).hexdigest()
        store = self.authority.store
        with store.transaction() as db:
            prior = db.execute('SELECT kind,fingerprint FROM interactive_controls WHERE node_id=? AND control_id=?',
                               (node['node_id'], receipt)).fetchone()
            row = self._scheduled(db, node)
            if prior and (prior['kind'] != action or prior['fingerprint'] != fingerprint):
                raise Conflict('phone_workspace_scheduled_control_identity_changed')
            if prior is None:
                now = store.clock()
                row = {'owner_session': owner['session_id'], 'capabilities': expected,
                       'sampled': now, 'expires': now + self._scheduled_ttl() if expected else now}
                db.execute('INSERT INTO interactive_controls VALUES(?,?,?,?)',
                           (node['node_id'], receipt, action, fingerprint))
                db.execute('INSERT OR REPLACE INTO meta VALUES(?,?)',
                           (SCHEDULED_PRESENCE + node['node_id'], json.dumps(row)))
            elif row is None:
                raise Conflict('phone_workspace_fresh_scheduled_control_required')
            self._renew(db, owner)
            return self.authority.sessions._base(session=self.scheduled_view(node, row),
                control_id=value['control_id'], business_task_created=False, control_retry_safe=True)

    def _available_samples(self, db, node):
        if not self.available(node):
            return []
        identity = self.identity(node)
        samples = []
        try:
            session = self.authority._presence(db, node, live=True, capability=identity)
            samples.append((session['expires'] - self.authority.sessions.ttl, session['expires']))
        except (Conflict, PermissionError):
            pass
        scheduled = self._scheduled(db, node)
        if scheduled and identity in scheduled['capabilities'] and scheduled['expires'] > self.authority.store.clock():
            samples.append((scheduled['sampled'], scheduled['expires']))
        return samples

    def _renew(self, db, node):
        identity, now = self.identity(node), self.authority.store.clock()
        row = self.authority.api.resources._find(db, identity)
        self.validate_registry(row, node)
        if row['revoked'] or row['health'] == 'failed':
            return
        expires = max((expiry for _, expiry in self._available_samples(db, node)), default=now)
        db.execute('UPDATE capabilities SET health=?,deadline=?,updated=? WHERE id=? AND revoked=0',
                   ('ready' if expires > now else 'unavailable', expires, now, identity))

    def presence(self, node):
        if not self.matches(node):
            return
        with self.authority.store.transaction() as db:
            self._renew(db, node)

    def read_status(self, node, arguments):
        if arguments != {'session_id': node['session_id']}:
            raise PermissionError('phone_workspace_original_session_required')
        enabled = self.available(node)
        if enabled:
            with self.authority.store.transaction() as db:
                row = self.authority.api.resources._find(db, self.identity(node))
                self.validate_registry(row, node)
                enabled = not row['revoked'] and row['health'] != 'failed'
        return {'format': FORMAT, 'enabled': enabled, 'capability_id': self.identity(node), 'epoch': 1}

    def validate_dispatch(self, db, node, allocation, selection):
        if not self.available(node):
            raise PermissionError('phone_workspace_owner_binding_required')
        row = self.authority.api.resources._find(db, self.identity(node))
        self.validate_registry(row, node)
        if row['revoked'] or row['health'] == 'failed' or selection['epoch'] != 1:
            raise PermissionError('phone_workspace_original_capability_required')
        workload, action = selection['workload'], selection['action']
        path = workload.get('path')
        expected = {'task_id': allocation['task_id'], 'task_epoch': allocation['task_epoch'], 'path': path}
        if not path_valid(path) or selection['scope'] != expected:
            raise ValueError('phone_workspace_exact_path_scope_required')
        if action == READ and set(workload) == {'path', 'max_bytes'}:
            if type(workload['max_bytes']) is int and 0 <= workload['max_bytes'] <= MAX_BYTES:
                return
        if action == WRITE and set(workload) == {'path', 'input'}:
            blob = workload['input']
            if (isinstance(blob, dict) and set(blob) == {'bytes', 'sha256', 'base64'}
                    and type(blob['bytes']) is int and 0 <= blob['bytes'] <= MAX_INLINE_WRITE_BYTES
                    and isinstance(blob['base64'], str) and len(blob['base64']) <= 5464):
                try:
                    raw = base64.b64decode(blob['base64'], validate=True)
                except ValueError:
                    raw = None
                if (raw is not None and len(raw) == blob['bytes'] and hashlib.sha256(raw).hexdigest() == blob['sha256']
                        and base64.b64encode(raw).decode('ascii') == blob['base64']):
                    return  # Device verifies the same bytes again before writing.
        raise ValueError('phone_workspace_workload_invalid')

    def observe(self, actor, payload):
        if (not actor.startswith('node:') or not isinstance(payload, dict)
                or set(payload) != {'task_id', 'task_epoch', 'selection'}):
            raise PermissionError('phone_workspace_original_worker_required')
        task_id, epoch, selection = payload['task_id'], payload['task_epoch'], payload['selection']
        _identifier(task_id, 'phone_workspace_task')
        if (type(epoch) is not int or epoch < 1 or not isinstance(selection, dict)
                or set(selection) != {'capability_id', 'epoch', 'action', 'scope', 'workload', 'grant_id'}
                or type(selection['epoch']) is not int or not isinstance(selection['workload'], dict)):
            raise ValueError('phone_workspace_original_selection_required')
        _identifier(selection['grant_id'], 'phone_workspace_grant')
        authority = self.authority
        cap_id = selection['capability_id']
        _identifier(cap_id, 'phone_workspace_capability')
        with authority.lock:
            nodes = authority._config()['nodes']
            node = next((entry for entry in nodes if entry['enabled'] and self.identity(entry) == cap_id
                         and entry in authority.installed['nodes']), None)
            if node is None or not self.available(node):
                raise PermissionError('phone_workspace_owner_binding_required')
            with authority.store.transaction() as db:
                registry, allocations = authority.api.resources, authority.api.allocations
                now = authority.store.clock()
                allocation = allocations._task(db, actor, task_id, epoch, now)[0]
                row = registry._find(db, cap_id)
                if not registry._live(row, now):
                    raise Conflict('phone_workspace_not_live')
                self.validate_dispatch(db, node, {'task_id': allocation['id'], 'task_epoch': allocation['epoch']}, selection)
                allocations._authorize(db, actor, row, selection, now)
                samples = self._available_samples(db, node)
                if not samples:
                    raise Conflict('phone_workspace_not_live')
                sampled = max(sample for sample, _ in samples)
            metric = registry.observe(VERIFIER, cap_id, METRIC, 1, 'observed',
                'authenticated phone workspace presence', sample_time=sampled, verification='verified', epoch=1,
                evidence={'scope': selection['scope'], 'workload': selection['workload']})
        return {'observation_id': metric['id'], 'metric': METRIC, 'unit': 'observed',
                'max_age_seconds': authority.sessions.ttl}

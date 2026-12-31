"""Phone transport over the running authority, never a second business ledger.

The owner attaches this to an already running API. No Store constructor,
recovery, task creation, enrollment challenge or network listener runs on import.
"""
import base64
import contextlib
import hashlib
import hmac
import json
import secrets
import threading
from pathlib import Path

from .enrollment import document_sha256, REGISTRATION_FORMAT
from .enrollment_bootstrap import _private_json, _write_new_private, _json as _parse_private_json
from .enrollment_relay import EnrollmentRelay
from .ingress import _identifier
from .session_nodes import FORMAT, TOOLS
from .store import Conflict
from .phone_control import PhoneControl, validate_adapter, spec as control_spec, KIND as CONTROL_KIND, PREFIX as CONTROL_PRESENCE
from .provider_runtime import _owner_bytes
from .phone_screen_share import PhoneScreenShare, ACTIONS as SCREEN_SHARE_ACTIONS


def _json(value):
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':'), allow_nan=False)


class LiveTaskGate:
    """Original Store writer lock spans validation AND journal commit.

    The journal is a separate enrollment database; holding BEGIN IMMEDIATE on
    the business Store prevents a concurrent cancel/revoke/reclaim from passing
    between the live task check and admission. Validators outside this context
    fail closed. No network or registrar hook runs while this lock is held.
    """
    def __init__(self, store):
        self.store, self.local = store, threading.local()

    @contextlib.contextmanager
    def admission(self):
        with self.store.transaction() as db:
            self.local.db = db
            try:
                yield
            finally:
                self.local.db = None

    def __call__(self, binding):
        db = getattr(self.local, 'db', None)
        if db is None:
            return False
        row = db.execute('SELECT * FROM tasks WHERE id=?', (binding['task_id'],)).fetchone()
        if row is None or not self.store._task_is_live(db, row, row['node'], binding['task_epoch']):
            return False
        entry = db.execute('SELECT request_id FROM ingress_requests WHERE task_id=?', (row['id'],)).fetchone()
        context = json.loads(row['context'])
        request = (entry['request_id'] if entry else context.get('request_id')
                   or context.get('origin', {}).get('message_id'))
        return request == binding['entry_request_id']


class RegistryEnrollment:
    """Actual Registry registrar and independent original-registration query.

    Only the separate Bootstrap oracle may verify execution. This hook checks
    that stored verification and publishes its digest as declared metadata; it
    neither fabricates a verification metric nor grants business use.
    """
    def __init__(self, registry, bootstrap):
        self.registry, self.bootstrap = registry, bootstrap

    def _receipt(self, publication, cap):
        digest = document_sha256(publication)
        if (cap['principal'] != 'node:' + publication['node_id']
                or cap['spec'].get('enrollment_publication_sha256') != digest):
            raise PermissionError('original_registry_publication_required')
        return {'format': REGISTRATION_FORMAT, 'operation_id': publication['operation_id'],
                'authority_id': publication['authority_id'], 'publication_sha256': digest,
                'registry_ref': 'capability:' + cap['id'] + ':' + str(cap['epoch'])}

    def register(self, publication):
        receipt = self.bootstrap.receipt(publication['operation_id'])
        if (receipt['status']['verification'] != 'challenge_bytes_verified'
                or receipt['verification']['result_sha256'] != publication['result_sha256']
                or receipt['challenge']['node_id'] != publication['node_id']
                or receipt['status']['request_sha256'] != publication['request_sha256']):
            raise PermissionError('independent_enrollment_verification_required')
        cap = self.registry.advertise('node:' + publication['node_id'],
            publication['capability_id'], 'compute.bytes',
            spec={'actions': [publication['action']], 'revision': publication['revision'],
                  'enrollment_publication_sha256': document_sha256(publication)},
            lease_seconds=max(1, min(86400, publication['expires_at'] - self.registry.store.clock())))
        return self._receipt(publication, cap)

    def observe(self, publication):
        return self._receipt(publication, self.registry.describe(publication['capability_id'], include_unavailable=False))


class PhoneAuthority:
    def __init__(self, api, config_path, *, relays=(), updates=None):
        self.api, self.store, self.sessions = api, api.store, api.session_nodes
        if self.sessions is None or self.sessions.store is not api.store:
            raise ValueError('phone_requires_original_session_authority')
        self.config_path, self.updates = str(config_path), updates
        self.lock = threading.RLock()
        self.relays = []
        for bootstrap, path in relays:
            gate = LiveTaskGate(self.store)
            self.relays.append((EnrollmentRelay(bootstrap, path, live_task_validator=gate,
                                                 clock=self.store.clock), gate))
        self.installed = self._config()
        from .phone_workspace import PhoneWorkspace
        self.workspace = PhoneWorkspace(self)
        from .phone_workspace_handoff import PhoneWorkspaceHandoffs
        self.workspace_handoff = PhoneWorkspaceHandoffs(self.workspace)
        self._install_bindings(self.installed)
        self.control = PhoneControl(self)
        for node in self.installed['nodes']:
            self.control.install(node)
            self.workspace.install(node)
        self.screen_share = PhoneScreenShare(self)
        from .phone_screen_probe import PhoneScreenProbe
        self.screen_probe = PhoneScreenProbe(self)
        self.store._phone_screen_probe = self.screen_probe
        from .phone_push import OwnerPush
        self.owner_push = OwnerPush(self)
        self.chat = None
        if any('phone:chat' in node['scope'] for node in self.installed['nodes']):
            from .phone_chat import PhoneChat
            self.chat = getattr(self.store, 'recovered_phone_chat', None) or PhoneChat(self.store)
        previous_request = self.sessions.request
        def session_request(*args, **kwargs):
            with self.lock:
                return previous_request(*args, **kwargs)
        self.sessions.request = session_request
        with self.store.transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS phone_result_blobs(
                operation_id TEXT NOT NULL,capability_id TEXT NOT NULL,provider TEXT NOT NULL,
                receipt_id TEXT NOT NULL,sha256 TEXT NOT NULL,body BLOB NOT NULL,
                PRIMARY KEY(operation_id,capability_id))''')
            db.execute('''CREATE TABLE IF NOT EXISTS phone_report_ids(
                node_id TEXT NOT NULL,report_id TEXT NOT NULL,fingerprint TEXT NOT NULL,
                PRIMARY KEY(node_id,report_id))''')
        self.store._phone_workspace_handoff = self.workspace_handoff

    def _config(self, value=None):
        value = _private_json(self.config_path) if value is None else value
        if (set(value) != {'format', 'enabled', 'nodes'} or value['format'] != 'mesh-phone-authority/1'
                or type(value['enabled']) is not bool or not isinstance(value['nodes'], list)
                or len(value['nodes']) > 32):
            raise ValueError('invalid_phone_authority_config')
        seen, subjects, tokens = set(), set(), set()
        fields = {'node_id', 'subject', 'session_id', 'token_sha256', 'enabled',
                  'capabilities', 'scope', 'enrollment'}
        for node in value['nodes']:
            if (not isinstance(node, dict) or not fields <= set(node)
                    or set(node) - fields - {'visible_nodes', 'maintenance', 'control_session_id', 'installed_control_adapter', 'chat_owner_ref', 'rescue_view'}
                    or type(node['enabled']) is not bool):
                raise ValueError('invalid_phone_node_config')
            for key in ('node_id', 'subject', 'session_id'):
                _identifier(node[key], 'phone_' + key)
            digest = node['token_sha256']
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(c not in '0123456789abcdef' for c in digest)
                    or node['node_id'] in seen or node['subject'] in subjects or digest in tokens
                    or not isinstance(node['capabilities'], list) or 'leader' in node['capabilities']
                    or not isinstance(node['scope'], list)
                    or set(node['scope']) - {'phone:node', 'phone:updates', 'phone:maintenance', 'phone:chat'}):
                raise ValueError('invalid_phone_node_config')
            if 'phone:chat' in node['scope']:
                expected = getattr(self.store, 'entrance_policy', {}).get('owner_ref')
                if not expected or node.get('chat_owner_ref') != expected:
                    raise ValueError('phone_chat_owner_binding_required')
            from .phone_maintenance import validate_policy
            validate_policy(node.get('maintenance'))
            validate_adapter(node)
            if 'rescue_view' in node:
                from .phone_rescue import validate_view
                validate_view(node['rescue_view'])
            for cap in node['capabilities']:
                _identifier(cap, 'phone_capability')
            seen.add(node['node_id']); subjects.add(node['subject']); tokens.add(digest)
        return value

    def validate_policy(self, subject, session_id, capabilities, visible_nodes, *, observe=False):
        for key, value in (('subject', subject), ('session_id', session_id)):
            _identifier(value, 'phone_' + key)
        if (not isinstance(capabilities, list) or len(capabilities) > 32
                or len(set(capabilities)) != len(capabilities) or 'leader' in capabilities
                or not isinstance(visible_nodes, dict) or len(visible_nodes) > 128):
            raise ValueError('invalid_phone_owner_policy')
        for cap in capabilities:
            _identifier(cap, 'phone_capability')
        with self.store.transaction() as db:
            for node_id, metadata in visible_nodes.items():
                _identifier(node_id, 'phone_visible_node')
                if not isinstance(metadata, dict) or set(metadata) != {'display_name', 'capabilities'}:
                    raise ValueError('invalid_phone_visible_metadata')
                _identifier(metadata['display_name'], 'phone_visible_label')
                caps = metadata['capabilities']
                if not isinstance(caps, list) or len(caps) > 32 or len(set(caps)) != len(caps):
                    raise ValueError('invalid_phone_visible_capabilities')
                for cap in caps:
                    _identifier(cap, 'phone_visible_capability')
                row = db.execute('SELECT capabilities FROM nodes WHERE id=?', (node_id,)).fetchone() if observe else None
                if observe and (row is None or set(caps) - set(json.loads(row['capabilities']))):
                    raise ValueError('phone_visible_metadata_not_observed')

    def prepare_bindings(self, config):
        if not hasattr(self.sessions, 'node_bindings'):
            raise ValueError('phone_session_node_binding_seam_required')
        self._config(config)
        subjects, bindings = dict(self.sessions.subjects), dict(self.sessions.node_bindings)
        old_nodes = {n['subject']: n for n in getattr(self, 'installed', {}).get('nodes', [])}
        # Initial installation cannot claim an existing non-phone subject.
        installed_before = getattr(self, '_bindings_installed', False)
        for node in config['nodes']:
            subject = node['subject']
            self.validate_policy(subject, node['session_id'], node['capabilities'], node.get('visible_nodes', {}),
                                 observe=installed_before and subject not in old_nodes)
            binding = {'session_id': node['session_id'], 'node_id': node['node_id']}
            policy = {'capabilities': sorted(set(self.workspace.capabilities(node, installed=True))),
                      'visible_nodes': {k: v['display_name'] for k, v in node.get('visible_nodes', {}).items()},
                      'execute_own_requests': False}
            if subject in subjects and (not installed_before or subject not in old_nodes or
                    subjects[subject] != policy or bindings.get(subject) != binding):
                raise ValueError('phone_subject_already_bound')
            for other, bound in bindings.items():
                if other != subject and (bound['node_id'] == node['node_id'] or bound['session_id'] == node['session_id']):
                    raise ValueError('phone_identity_already_bound')
            subjects[subject], bindings[subject] = policy, binding
        return subjects, bindings

    def _install_bindings(self, config):
        with self.lock:
            subjects, bindings = self.prepare_bindings(config)
            self.sessions.subjects, self.sessions.node_bindings = subjects, bindings
            self._bindings_installed = True

    def reload_installed(self, expected_sha256):
        """Load only the fixed owner file, without reissuing an enrolled node.

        Caller is the private operator route. Validate the complete candidate
        and original Registry identities before one short writer transaction;
        there is no task/challenge freshness dependency or operation recovery.
        """
        if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
                or any(c not in '0123456789abcdef' for c in expected_sha256)):
            raise ValueError('phone_reload_expected_sha256_required')
        with self.lock:
            raw = _owner_bytes(self.config_path, 128 * 1024, 'phone_reload_private_config_required')
            digest = hashlib.sha256(raw).hexdigest()
            if not hmac.compare_digest(digest, expected_sha256):
                raise Conflict('phone_reload_config_digest_changed')
            candidate = self._config(_parse_private_json(raw))
            old = {n['node_id']: n for n in self.installed['nodes']}
            if set(old) != {n['node_id'] for n in candidate['nodes']}:
                raise PermissionError('phone_reload_existing_members_only')
            immutable = ('node_id', 'subject', 'session_id', 'token_sha256', 'enrollment', 'capabilities')
            launch_upgrades = {}
            for node in candidate['nodes']:
                prior = old[node['node_id']]
                if any(node[k] != prior[k] for k in immutable) or node.get('visible_nodes', {}) != prior.get('visible_nodes', {}):
                    raise PermissionError('phone_reload_enrolled_identity_changed')
                installed_adapter = prior.get('installed_control_adapter')
                if installed_adapter is None:
                    continue
                adapter = node.get('installed_control_adapter')
                if adapter is None or node.get('control_session_id') != prior.get('control_session_id'):
                    raise PermissionError('phone_reload_installed_control_identity_changed')
                # Standing authorization only changes what the same phone
                # may auto-accept. It does not add actions or rotate epochs.
                standing = 'screen_share_standing_allowed'
                prior_contract = {key: v for key, v in installed_adapter.items() if key != standing}
                next_contract = {key: v for key, v in adapter.items() if key != standing}
                if (installed_adapter.get('screen_share_enabled') and not installed_adapter.get('screen_share_launch_enabled')
                        and next_contract == dict(prior_contract, screen_share_launch_enabled=True, epoch=installed_adapter['epoch'] + 1)):
                    launch_upgrades[node['node_id']] = installed_adapter
                elif (adapter.get('screen_share_launch_enabled', False) != installed_adapter.get('screen_share_launch_enabled', False)
                      or any(next_contract.get(k) != prior_contract.get(k)
                             for k in prior_contract if k not in ('enabled', 'screen_share_launch_enabled'))):
                    raise PermissionError('phone_reload_installed_control_identity_changed')
            subjects, bindings = self.prepare_bindings(candidate)
            already = candidate == self.installed
            if not already:
                with self.store.transaction() as db:
                    # First validate EVERY Registry row, then mutate. A bad
                    # later node cannot partially install an earlier adapter.
                    controls = []
                    for node in candidate['nodes']:
                        adapter = node.get('installed_control_adapter')
                        if adapter is None:
                            continue
                        row = db.execute('SELECT * FROM capabilities WHERE id=?', (adapter['capability_id'],)).fetchone()
                        previous = launch_upgrades.get(node['node_id'])
                        expected = previous or adapter
                        if row is not None and (row['principal'] != 'node:' + node['node_id']
                                or row['kind'] != CONTROL_KIND or row['epoch'] != expected['epoch']
                                or json.loads(row['spec']) != control_spec(expected)):
                            raise Conflict('phone_reload_original_control_registry_required')
                        if row is None and adapter['epoch'] != 1:
                            raise Conflict('phone_reload_original_control_epoch_required')
                        if previous:
                            if row['revoked'] or row['health'] == 'failed':
                                raise Conflict('phone_reload_original_control_registry_required')
                            outstanding = db.execute("""SELECT 1 FROM managed_dispatch WHERE capability_id=?
                                AND state IN ('accepted','running','unknown') LIMIT 1""", (adapter['capability_id'],)).fetchone()
                            if outstanding:
                                raise Conflict('phone_reload_unsettled_control_dispatch')
                        controls.append((node, adapter, row))
                    now, registry = self.store.clock(), self.api.resources
                    self.screen_probe.close_windows(db, now)
                    for node, adapter, row in controls:
                        enabled = candidate['enabled'] and node['enabled'] and adapter['enabled'] and 'phone:node' in node['scope']
                        if row is None and enabled:
                            db.execute('INSERT INTO capabilities VALUES(?,?,?,?,?,?,1,?,?,0,?,?)',
                                (adapter['capability_id'], 'node:' + node['node_id'], CONTROL_KIND, '',
                                 _json(control_spec(adapter)), 0, 'unavailable', now, now, now))
                            registry._audit(db, 'node:' + node['node_id'], 'advertise', adapter['capability_id'],
                                            {'epoch': 1, 'kind': CONTROL_KIND, 'installation': 'owner_reload_declared'})
                        if node['node_id'] in launch_upgrades:
                            db.execute("""UPDATE capabilities SET spec=?,epoch=?,health='unavailable',deadline=?,updated=?
                                WHERE id=? AND epoch=? AND revoked=0""",
                                (_json(control_spec(adapter)), adapter['epoch'], now, now, row['id'], row['epoch']))
                            db.execute('DELETE FROM meta WHERE key=?', (CONTROL_PRESENCE + node['node_id'],))
                            registry._audit(db, registry.owner_principal, 'phone_control_launch_install', row['id'],
                                            {'previous_epoch': row['epoch'], 'epoch': adapter['epoch'],
                                             'owner_config_sha256': digest, 'execution_verification': 'declared_only'})
                        previous_adapter = old[node['node_id']].get('installed_control_adapter')
                        if row is not None and (not enabled or previous_adapter is None or not previous_adapter['enabled']):
                            # Installation/re-enable is not an observed service
                            # connect. Preserve revoked/failed and require its
                            # next real control presence to renew availability.
                            db.execute("UPDATE capabilities SET deadline=?,health=CASE WHEN health='failed' THEN health ELSE 'unavailable' END,updated=? WHERE id=? AND revoked=0",
                                       (now, now, adapter['capability_id']))
                    # All writes above are still rollbackable. No request can
                    # observe the new maps before this transaction commits.
                self.sessions.subjects, self.sessions.node_bindings = subjects, bindings
                self.installed = candidate
            return {'format': 'amita-phone-owner-result/1', 'action': 'reload-installed',
                    'installed_sha256': digest, 'already_installed': already,
                    'loaded_node_ids': [n['node_id'] for n in candidate['nodes']],
                    'identity_preserved': True, 'credentials_rotated': False,
                    'task_created': False, 'unknown_settled': False}

    def principal(self, token, scope):
        with self.lock:
            return self._principal(token, scope)

    def _principal(self, token, scope):
        if not isinstance(token, str) or not 32 <= len(token) <= 4096:
            raise PermissionError('phone_authentication_required')
        current = self._config()
        # Owner may revoke/disable immediately; identity/capability widening
        # needs an explicit ready-hook reload, never a client request.
        for node in current['nodes']:
            installed = next((n for n in self.installed['nodes'] if n['node_id'] == node['node_id']), None)
            # The optional rescue allowlist is checked against the installed
            # copy only on its dedicated read route. Revoking one phone's view
            # must not interrupt ordinary calls on another phone.
            if installed is None or any(k not in installed or node[k] != installed[k] for k in node
                                        if k not in ('enabled', 'rescue_view')):
                raise PermissionError('phone_owner_binding_changed')
            if hmac.compare_digest(node['token_sha256'], hashlib.sha256(token.encode()).hexdigest()):
                if not current['enabled'] or not node['enabled'] or scope not in node['scope']:
                    break
                return node
        raise PermissionError('phone_authentication_required')

    def enrollment(self, token, envelope):
        with self.lock:
            return self._enrollment(token, envelope)

    def _enrollment(self, token, envelope):
        for relay, gate in self.relays:
            try:
                relay._principal(token)
            except PermissionError:
                continue
            with gate.admission():
                return relay.handle(token, envelope)
        raise PermissionError('enrollment_operation_credential_required')

    def _binding(self, node):
        return {'owner_id': self.sessions.owner, 'source': self.sessions.source,
                'subject': node['subject'], 'scopes': ['tasks:read', 'tasks:submit']}

    def _presence(self, db, node, *, live=False, capability=None):
        if node.get('_background_probe'):
            return self.screen_probe.presence(db, node, live=live, capability=capability)
        if node.get('_workspace_scheduled'):
            return self.workspace.scheduled_presence(db, node, live=live, capability=capability)
        if node.get('_control_service'):
            return self.control.presence(db, node, live=live, capability=capability)
        row = self.sessions._session(db, self._binding(node), node['session_id'], live=live)
        view = self.sessions._session_view(row)
        if live and (row['agent_state'] == 'waiting_model' or row['model_state'] == 'unavailable'
                     or capability is not None and capability not in view['managed_capabilities']):
            raise Conflict('phone_capability_withdrawn')
        return row

    def _presence_view(self, node, row):
        if node.get('_background_probe'):
            return {'managed_capabilities': [row['request']['selection']['capability_id']]}
        if node.get('_workspace_scheduled'):
            return self.workspace.scheduled_view(node, row)
        return self.control.view(node, row) if node.get('_control_service') else self.sessions._session_view(row)

    def node(self, token, envelope):
        with self.lock:
            return self._node(token, envelope)

    def _node(self, token, envelope):
        from . import phone_maintenance_observation
        if isinstance(envelope, dict) and envelope.get('action') == phone_maintenance_observation.ACTION:
            if set(envelope) != {'action', 'arguments'}:
                raise ValueError('invalid_phone_request')
            node = self.principal(token, 'phone:node')
            return phone_maintenance_observation.report(self, node, envelope['arguments'])
        if isinstance(envelope, dict) and envelope.get('action') in (
                'mesh_maintenance_submit', 'mesh_maintenance_status', 'mesh_maintenance_result'):
            from .phone_maintenance import PhoneMaintenance
            node = self.principal(token, 'phone:maintenance')
            return PhoneMaintenance(self).request(node, envelope)
        node = self.principal(token, 'phone:node')
        if not isinstance(envelope, dict) or set(envelope) != {'action', 'arguments'}:
            raise ValueError('invalid_phone_request')
        if envelope['action'] == 'mesh_rescue_status':
            from .phone_rescue import status
            return status(self, node, token, envelope['arguments'])
        from .phone_push import BIND as PUSH_BIND, STATUS as PUSH_STATUS
        if envelope['action'] in (PUSH_BIND, PUSH_STATUS):
            return self.owner_push.phone_request(node, envelope['action'], envelope['arguments'])
        from .phone_workspace import STATUS as WORKSPACE_STATUS
        if envelope['action'] == WORKSPACE_STATUS:
            return {'format': FORMAT, 'mesh_id': self.sessions.mesh_id,
                    'workspace': self.workspace.read_status(node, envelope['arguments'])}
        from .phone_screen_probe import PENDING_ACTION, WINDOW_ACTION
        if envelope['action'] in (PENDING_ACTION, WINDOW_ACTION):
            value = envelope['arguments']
            if not isinstance(value, dict):
                raise ValueError('invalid_phone_request')
            selected = self.control.select(node, value.get('session_id'))
            return (self.screen_probe.pending if envelope['action'] == PENDING_ACTION else self.screen_probe.window)(selected, value)
        if isinstance(envelope['action'], str) and envelope['action'].startswith('mesh_chat_'):
            from .phone_chat import PhoneChat, ACTIONS
            if envelope['action'] not in ACTIONS:
                raise ValueError('phone_chat_action_invalid')
            if 'phone:chat' not in node['scope'] or not node.get('chat_owner_ref') or (
                    node['chat_owner_ref'] != getattr(self.store, 'entrance_policy', {}).get('owner_ref')):
                raise PermissionError('phone_chat_owner_binding_required')
            if self.chat is None:
                self.chat = PhoneChat(self.store)
            args = envelope['arguments']
            if envelope['action'] == 'mesh_chat_events' and isinstance(args, dict) and 'interaction_id' in args:
                args = dict(args)
                interaction = _identifier(args.pop('interaction_id'), 'phone_foreground_interaction')
                result = self.chat.request(node, envelope['action'], args)
                self.owner_push.foreground(node, interaction)
                return result
            result = self.chat.request(node, envelope['action'], args)
            # A device can be revoked while its historical window is being read.
            if envelope['action'] == 'mesh_chat_locate' and self.principal(token, 'phone:node') != node:
                raise PermissionError('phone_chat_owner_binding_required')
            if envelope['action'] == 'mesh_chat_status':
                result['foreground_routing'] = True
            return result
        if envelope['action'] in SCREEN_SHARE_ACTIONS:
            value = envelope['arguments']
            if not isinstance(value, dict):
                raise ValueError('invalid_phone_request')
            if envelope['action'] != 'mesh_screen_share_close':
                node = self.control.select(node, value.get('session_id'))
            return self.screen_share.request(node, envelope)
        action, value = TOOLS.get(envelope['action']), envelope['arguments']
        if action is None or not isinstance(value, dict):
            raise PermissionError('phone_session_binding_required')
        provider = value.get('provider')
        reconcile = (action == 'work_report' and isinstance(provider, dict)
                     and provider.get('action') in ('inspect', 'unknown', 'result', 'settle'))
        scheduled = self.workspace.select_scheduled(node, value.get('session_id'), reconcile=reconcile)
        node = scheduled if scheduled is not None else self.control.select(node, value.get('session_id'))
        if 'background_probe' in value:
            if action not in ('work_pull', 'work_report'):
                raise PermissionError('phone_screen_probe_work_route_required')
            node = self.screen_probe.select(node, value['background_probe'])
            value = {key: item for key, item in value.items() if key != 'background_probe'}
        if scheduled is None and not node.get('_control_service'):
            original = node
            node = dict(node, capabilities=self.workspace.capabilities(original, installed=True))
            if action in ('connect', 'node_update') and set(value.get('capabilities', [])) - set(
                    self.workspace.capabilities(original)):
                raise PermissionError('phone_session_capability_scope_required')
        with self.lock:
            if action in ('connect', 'node_update', 'discover'):
                if scheduled is not None:
                    if action == 'discover':
                        raise PermissionError('phone_workspace_scheduled_route_required')
                    return self.workspace.scheduled_control(node, action, value)
                if node.get('_control_service'):
                    if action != 'discover':
                        return self.control.control(node, action, value)
                    if set(value) != {'session_id'}:
                        raise ValueError('invalid_phone_control_discover')
                    with self.store.transaction() as db:
                        view = self.control.discover(db, node)
                    return self.sessions._base(session=view, nodes=[], business_task_created=False,
                                               network={'state': 'reachable', 'control_available': True})
                if action in ('connect', 'node_update') and set(value.get('capabilities', [])) - set(node['capabilities']):
                    raise PermissionError('phone_session_capability_scope_required')
                result = self.sessions.request(self._binding(node), action, value)
                if action in ('connect', 'node_update'):
                    self._capability_presence(node)
                    self.workspace.presence(node)
                if action == 'discover':
                    visible = {self.sessions._public_node_id(k): v for k, v in node.get('visible_nodes', {}).items()}
                    for item in result['nodes']:
                        metadata = visible.get(item['node_id'])
                        if metadata is not None:
                            item['capabilities'] = sorted(set(item['capabilities']) & set(metadata['capabilities']))
                            item['roles'] = []
                            item.pop('tasks', None)  # never leak other projects' task counts
                return result
            if action == 'work_pull':
                if set(value) != {'session_id', 'pull_id'}:
                    raise ValueError('invalid_phone_pull')
                _identifier(value['pull_id'], 'phone_pull')
                with self.store.transaction() as db:
                    session = self._presence(db, node, live=True)
                    caps = self._presence_view(node, session)['managed_capabilities']
                if not node.get('_control_service') and self.workspace.identity(node) in caps:
                    self.workspace.materialize(node)
                    self.workspace_handoff.materialize(node)
                pending = self.api.allocations.pending('node:' + node['node_id'])
                eligible, rejected = [], []
                with self.store.transaction() as db:
                    session = self._presence(db, node, live=True)
                    caps = self._presence_view(node, session)['managed_capabilities']
                    for dispatch in pending['dispatch']:
                        if node.get('_background_probe') and dispatch['operation_id'] != node['_background_probe']['operation_id']:
                            continue
                        if dispatch['capability_id'] not in caps:
                            continue
                        try:
                            self._validate_installed_dispatch(db, node, dispatch['operation_id'], dispatch['capability_id'], admit=True)
                        except (ValueError, PermissionError):
                            rejected.append({'operation_id': dispatch['operation_id'],
                                             'capability_id': dispatch['capability_id'],
                                             'reason': 'installed_control_contract_required'})
                            continue
                        eligible.append(self.workspace.client_dispatch(dispatch))
                return {'format': FORMAT, 'mesh_id': self.sessions.mesh_id, 'work': None,
                        'pull_id': value['pull_id'], 'dispatch': eligible,
                        'rejected_dispatch': rejected, 'execution_authorized': False}
            if set(value) != {'session_id', 'report_id', 'provider'}:
                raise ValueError('invalid_phone_report')
            _identifier(value['report_id'], 'phone_report')
            with self.store.transaction() as db:
                if node.get('_background_probe'):
                    provider = value['provider']
                    report_args = provider.get('arguments') if isinstance(provider, dict) else None
                    if not isinstance(report_args, dict):
                        raise ValueError('invalid_phone_provider')
                    self.screen_probe.report_scope(db, node, report_args)
                elif not (node.get('_workspace_scheduled') and reconcile):
                    self._presence(db, node)
                fingerprint = hashlib.sha256(_json(value).encode()).hexdigest()
                old = db.execute('SELECT fingerprint FROM phone_report_ids WHERE node_id=? AND report_id=?',
                                 (node['node_id'], value['report_id'])).fetchone()
                if old and old[0] != fingerprint:
                    raise Conflict('phone_report_identity_changed')
                db.execute('INSERT OR IGNORE INTO phone_report_ids VALUES(?,?,?)',
                           (node['node_id'], value['report_id'], fingerprint))
            result = self._provider(node, value['provider'])
            return {'format': FORMAT, 'mesh_id': self.sessions.mesh_id, 'provider': result}

    def _capability_presence(self, node):
        """Renew only the immutable owner-approved registration and epoch.

        Enrollment expiry fences the one-time challenge, not future membership.
        Presence expiry still fences availability. Never advertise a replacement
        capability, mutate spec/grants, or resurrect a revoked/revised epoch.
        """
        receipt = node.get('enrollment', {}).get('registration_receipt', {})
        reference = receipt.get('registry_ref', '')
        if not reference.startswith('capability:'):
            return  # adjacent older installations without a registration receipt
        try:
            identity, epoch_text = reference[len('capability:'):].rsplit(':', 1)
            epoch = int(epoch_text)
        except (ValueError, AttributeError):
            raise PermissionError('phone_original_capability_reference_required') from None
        registry = self.api.resources
        with self.store.transaction() as db:
            session = self._presence(db, node)
            view = self.sessions._session_view(session)
            row = registry._find(db, identity)
            if (row['principal'] != 'node:' + node['node_id'] or row['epoch'] != epoch
                    or json.loads(row['spec']).get('enrollment_publication_sha256') != receipt.get('publication_sha256')
                    or identity not in node['capabilities'] or row['revoked']):
                return  # owner/Registry withdrawal always wins over phone presence
            available = (view['network']['state'] == 'online'
                         and identity in view['managed_capabilities']
                         and session['agent_state'] != 'waiting_model'
                         and session['model_state'] != 'unavailable'
                         and row['health'] != 'failed')
            now = self.store.clock()
            deadline = min(session['expires'], now + self.sessions.ttl) if available else now
            health = 'unknown' if available else 'failed' if row['health'] == 'failed' else 'unavailable'
            db.execute('UPDATE capabilities SET deadline=?,health=?,updated=? WHERE id=? AND epoch=? AND revoked=0',
                       (deadline, health, now, identity, epoch))
            registry._audit(db, row['principal'], 'phone_presence', identity,
                            {'epoch': epoch, 'deadline': deadline, 'available': available})

    def _validate_control_dispatch(self, db, node, operation_id, capability_id):
        allocation = self.api.allocations._allocation(db, operation_id)
        selection = next(s for s in json.loads(allocation['plan'])['selections'] if s['capability_id'] == capability_id)
        self.control.validate_selection(node, selection, db=db, actor=allocation['actor'],
                                        task_id=allocation['task_id'], task_epoch=allocation['task_epoch'])

    def _validate_installed_dispatch(self, db, node, operation_id, capability_id, *, admit=False):
        if self.screen_probe.get(db, operation_id) is not None:
            if not node.get('_background_probe'):
                raise PermissionError('phone_screen_probe_original_window_required')
            allocation = self.api.allocations._allocation(db, operation_id)
            self.screen_probe.validate_dispatch(db, node, allocation, admit=admit)
            return
        if node.get('_control_service'):
            self._validate_control_dispatch(db, node, operation_id, capability_id)
        elif capability_id == self.workspace.identity(node):
            allocation = self.api.allocations._allocation(db, operation_id)
            if self.workspace_handoff.get(db, operation_id) is not None:
                self.workspace_handoff.validate_allocation(db, node, allocation, admit=admit)
                return
            selection = next(s for s in json.loads(allocation['plan'])['selections'] if s['capability_id'] == capability_id)
            owner = self.workspace.owner_session(node)
            self.workspace.validate_dispatch(db, owner, allocation, selection)
            self.workspace.validate_assignment(db, owner, allocation, admit=admit)

    def _provider(self, node, provider):
        if not isinstance(provider, dict) or set(provider) != {'action', 'arguments'}:
            raise ValueError('invalid_phone_provider')
        action, args = provider['action'], provider['arguments']
        fields = {'inspect': {'operation_id', 'capability_id'},
                  'accept': {'operation_id', 'capability_id', 'epoch', 'receipt_id'},
                  'start': {'operation_id', 'capability_id', 'epoch', 'receipt_id'},
                  'unknown': {'operation_id', 'capability_id', 'epoch'},
                  'result': {'operation_id', 'capability_id', 'receipt_id', 'result'},
                  'settle': {'operation_id', 'capability_id', 'epoch', 'receipt_id', 'outcome', 'evidence'}}
        if action not in fields or not isinstance(args, dict) or set(args) != fields[action]:
            raise ValueError('invalid_phone_provider_action')
        actor, allocations = 'node:' + node['node_id'], self.api.allocations
        if args['capability_id'] not in node['capabilities']:
            raise PermissionError('phone_session_capability_scope_required')
        def admission(db):
            self._presence(db, node, live=True, capability=args['capability_id'])
            self._validate_installed_dispatch(db, node, args['operation_id'], args['capability_id'], admit=True)
        # An allocation may have multiple providers: never expose another
        # provider's operation through an arbitrary capability ID.
        with self.store.transaction() as db:
            allocations._dispatch(db, args['operation_id'], args['capability_id'], actor)
            if self.screen_probe.get(db, args['operation_id']) is not None:
                if not node.get('_background_probe'):
                    raise PermissionError('phone_screen_probe_original_window_required')
                self.screen_probe.report_scope(db, node, args)
                if action == 'result':
                    self.screen_probe.validate_result(args['result'])
            if action in ('accept', 'start'):
                admission(db)
            if action == 'result' and node.get('_workspace_scheduled'):
                self._validate_installed_dispatch(db, node, args['operation_id'], args['capability_id'])
        if action == 'inspect':
            result = allocations.inspect(actor, args['operation_id'])
            # An operation can include several providers/sessions. Return only
            # this installed session's dispatch and workload, never other inputs
            # or resolved grants through a same-provider allocation inspection.
            view = {key: result[key] for key in ('operation_id', 'task_id', 'task_epoch', 'state', 'deadline')}
            view.update({
                'dispatch': [d for d in result['dispatch'] if d['capability_id'] in node['capabilities']],
                'plan': {'selections': [self.workspace.client_selection(s) for s in result['plan']['selections']
                                        if s['capability_id'] in node['capabilities']]}})
            return view
        if action == 'result':
            return self._record_result(actor, args)
        if action == 'settle':
            with self.store.transaction() as db:
                blob = db.execute('SELECT * FROM phone_result_blobs WHERE operation_id=? AND capability_id=?',
                                  (args['operation_id'], args['capability_id'])).fetchone()
                evidence = args['evidence']
                if (blob is None or blob['provider'] != actor or blob['receipt_id'] != args['receipt_id']
                        or not isinstance(evidence, dict)
                        or evidence.get('result_reference') != 'phone-result:' + blob['sha256']
                        or evidence.get('sha256') != blob['sha256']
                        or evidence.get('bytes') != len(blob['body'])):
                    raise Conflict('phone_full_result_required_before_settlement')
        if action in ('accept', 'start'):
            return getattr(allocations, action)(actor, admission_check=admission, **args)
        return getattr(allocations, action)(actor, **args)

    def _record_result(self, actor, args):
        result = args['result']
        if not isinstance(result, dict) or set(result) != {'bytes', 'sha256', 'base64'}:
            raise ValueError('invalid_phone_result_blob')
        if type(result['bytes']) is not int or not 0 <= result['bytes'] <= 65536:
            raise ValueError('phone_result_too_large')
        raw = base64.b64decode(result['base64'], validate=True)
        digest = hashlib.sha256(raw).hexdigest()
        if len(raw) != result['bytes'] or digest != result['sha256']:
            raise ValueError('phone_result_hash_mismatch')
        with self.store.transaction() as db:
            dispatch = self.api.allocations._dispatch(db, args['operation_id'], args['capability_id'], actor)
            if dispatch['receipt_id'] != args['receipt_id'] or dispatch['state'] not in ('running', 'unknown', 'completed', 'stopped'):
                raise Conflict('phone_original_started_receipt_required')
            old = db.execute('SELECT * FROM phone_result_blobs WHERE operation_id=? AND capability_id=?',
                             (args['operation_id'], args['capability_id'])).fetchone()
            if old and (old['sha256'] != digest or bytes(old['body']) != raw or old['receipt_id'] != args['receipt_id']):
                raise Conflict('phone_original_result_conflict')
            db.execute('INSERT OR IGNORE INTO phone_result_blobs VALUES(?,?,?,?,?,?)',
                (args['operation_id'], args['capability_id'], actor, args['receipt_id'], digest, raw))
        return {'result_reference': 'phone-result:' + digest, 'sha256': digest, 'bytes': len(raw)}

    def read_result(self, actor, operation_id, capability_id):
        """Private caller-side read using the original allocation authority."""
        with self.store.transaction() as db:
            allocation = self.api.allocations._allocation(db, operation_id)
            if (actor not in (allocation['actor'], self.api.allocations.owner_principal)
                    and not self.workspace_handoff.result_caller(db, actor, allocation)
                    and not self.screen_probe.handoff.result_caller(db, actor, allocation)):
                raise PermissionError('phone_result_caller_required')
            row = db.execute('SELECT * FROM phone_result_blobs WHERE operation_id=? AND capability_id=?',
                             (operation_id, capability_id)).fetchone()
            if row is None:
                raise Conflict('phone_result_not_recorded')
            return {'bytes': len(row['body']), 'sha256': row['sha256'],
                    'base64': base64.b64encode(row['body']).decode('ascii')}


def issue_node(bootstrap, registry, *, subject, session_id, capabilities, resource_url,
               scope=('phone:node', 'phone:updates')):
    """Private owner call only, after real enrollment and separate registry query.

    Returns a private node config + one-time export. Caller writes node config
    atomically and installs bindings under the owner lock; no bearer is retained by this service.
    """
    from urllib.parse import urlsplit
    url = urlsplit(resource_url)
    if (url.scheme != 'https' or not url.netloc or url.path != '/phone/node'
            or url.query or url.fragment or url.username or url.password):
        raise ValueError('phone_exact_https_resource_required')
    enrollment = verified_enrollment(bootstrap, registry)
    token = secrets.token_urlsafe(48)
    config = {'node_id': enrollment['node_id'], 'subject': subject, 'session_id': session_id,
              'capabilities': list(capabilities), 'scope': list(scope), 'enabled': True,
              'token_sha256': hashlib.sha256(token.encode()).hexdigest(), 'enrollment': enrollment}
    export = {'format': 'mesh-phone-bootstrap/1',
              'config': {'format': 'mesh-phone-client/1', 'resource_url': resource_url,
                         'node_id': enrollment['node_id'], 'session_id': session_id,
                         'mesh_id': enrollment['mesh_id'], 'authority_id': enrollment['authority_id']},
              'credential': {'kind': 'bearer', 'token': token, 'scope': list(scope)},
              'enrollment': enrollment}
    return config, export


def verified_enrollment(bootstrap, registry):
    """Original oracle receipt plus independent current Registry read; no token."""
    operation = bootstrap.config['challenge']['operation_id']
    receipt = bootstrap.receipt(operation)
    status = receipt['status']
    if (not receipt['owner_enabled'] or not status['registered_candidate_fresh']
            or status['verification'] != 'challenge_bytes_verified'
            or status['registration_state'] != 'registered'):
        raise PermissionError('phone_real_registered_enrollment_required')
    journal = bootstrap._journal(readonly=True)
    with journal._transaction() as db:
        publication = journal._publication(journal._row(db, operation))
    observed = RegistryEnrollment(registry, bootstrap).observe(publication)
    if observed != receipt['registration']:
        raise PermissionError('phone_original_registration_query_mismatch')
    enrollment = {'operation_id': operation, 'request_sha256': status['request_sha256'],
                  'node_id': status['node_id'], 'mesh_id': status['mesh_id'],
                  'authority_id': publication['authority_id'], 'registration_receipt': observed}
    return enrollment

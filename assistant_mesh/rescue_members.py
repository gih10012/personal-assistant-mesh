"""Node-local rescue membership. Only a trusted enrollment registrar accepts proof.

Discovery, a network address and a successful enrollment challenge are never
execution grants. Management uses the same Store writer as operation admission.
No new replicated tables, raw credentials or background services.
"""
import json

from .enrollment import REGISTRATION_FORMAT, document_sha256
from .networking import digest, identifier
from .store import Conflict


_MEMBER = 'rescue:member:'
_DECISION = 'rescue:decision:'
_BINDING = 'rescue:authority'
_TERMINAL = ('left', 'revoked')
_CONTROLS = frozenset(('pause', 'resume', 'drain', 'leave', 'revoke', 'promote'))
_FIELDS = {
    'invite': {'request_id', 'node_id', 'version', 'device_id', 'operation_id',
               'purpose', 'capability_id', 'action', 'expires_at'},
    'grant': {'request_id', 'node_id', 'version', 'capability_id', 'action', 'expires_at'},
    'inspect': {'node_id'},
    'list': set(),
    'receipt': {'request_id', 'node_id'},
}
_FIELDS.update({name: {'request_id', 'node_id', 'version'} for name in _CONTROLS})


def _identity(value):
    if not identifier(value).strip() or not value.isprintable():
        raise ValueError('invalid_rescue_identifier')
    return value


def _deadline(value, now):
    if type(value) not in (float, int) or not now < value <= 2**53-1:
        raise ValueError('invalid_rescue_deadline')
    return value


def _member_key(node_id):
    return _MEMBER + digest(_identity(node_id))


def _operation_key(operation_id):
    return 'rescue:registration:' + digest(_identity(operation_id))


class RescueMembers:
    """Owner-installed hooks for one authority, never a replacement for Store.nodes."""
    def __init__(self, store, *, mesh_id, authority_id, owner_binding, shell_path=None, file_paths=None):
        self.store = store
        self.shell_path = shell_path
        self.file_paths = file_paths
        self.binding = dict(mesh_id=_identity(mesh_id), authority_id=_identity(authority_id),
                            owner_binding=_identity(owner_binding))
        with store.transaction() as db:
            bound = store._meta(db, _BINDING)
            if bound is None:
                store._set(db, _BINDING, digest(self.binding))
            elif bound != digest(self.binding):
                raise Conflict('rescue_authority_mismatch')

    def _get(self, db, node_id):
        row = self.store._meta(db, _member_key(node_id))
        if not row or row['node_id'] != node_id:
            raise ValueError('rescue_member_not_found')
        return row

    def _all(self, db):
        # Only our fixed local prefix. Do not enumerate unrelated owner metadata.
        return [json.loads(r[0]) for r in db.execute(
            "SELECT value FROM meta WHERE key GLOB ? ORDER BY key", (_MEMBER + '*',))]

    def identities(self):
        """For resolution only. Preserve bindings even after explicit exit."""
        with self.store.transaction() as db:
            return {m['device_id']: m['node_id'] for m in self._all(db)
                    if m.get('identity_verified', m['state'] != 'invited')}

    def guard(self, db, node_id, generation, *, settling=None):
        """Fence stale callbacks and reconnect attempts in their writer transaction."""
        row = self._get(db, node_id)
        settlement = row['state'] == 'draining' and settling in row['in_flight']
        if (type(generation) is not int or row['generation'] != generation
                or (row['state'] != 'active' and not settlement)):
            raise PermissionError('rescue_inactive_or_stale')
        return row

    def require(self, db, node_id, generation, capability_id, action, *, settling=None):
        row = self.guard(db, node_id, generation, settling=settling)
        cap = row['capabilities'].get(digest([_identity(capability_id), _identity(action)]))
        if not cap or min(cap['verified_until'], cap['granted_until']) <= self.store.clock():
            raise PermissionError('rescue_capability_not_granted')
        return row

    def _view(self, row):
        now = self.store.clock()
        caps = []
        for cap in row['capabilities'].values():
            verified = cap['verified_until'] > now
            caps.append(dict(cap, verified=verified, allowed=verified and row['state'] == 'active'
                             and cap['granted_until'] > now))
        return dict(row, capabilities=caps, accepts_work=row['state'] == 'active',
                    invitation_pending=bool(row['invitation'] and row['invitation']['expires_at'] > now))

    def inspect(self, node_id):
        with self.store.transaction() as db:
            return self._view(self._get(db, node_id))

    def _actor(self, db, peer, action, node_id, task_id, epoch):
        if peer.get('role') == 'operator' and task_id is None and epoch is None:
            return {'role': 'operator'}
        # Agent permissions come only from the authenticated private peer
        # configuration. A task lease alone cannot turn an agent into an owner.
        if (peer.get('role') != 'worker' or not peer.get('node')
                or not isinstance(peer.get('capabilities'), list)
                or 'rescue.manage' not in peer['capabilities']
                or not isinstance(peer.get('rescue_nodes'), list) or node_id not in peer['rescue_nodes']
                or action not in ('inspect', 'invite', 'pause', 'drain', 'leave', 'receipt')):
            raise PermissionError('rescue_management_not_authorized')
        task = db.execute('SELECT * FROM tasks WHERE id=?', (_identity(task_id),)).fetchone()
        if not self.store._task_is_live(db, task, peer['node'], epoch):
            raise PermissionError('rescue_original_lease_required')
        return dict(role='worker', node=peer['node'], task_id=task_id, epoch=epoch)

    def enrollment_actor(self, peer, node_id, task_id, epoch):
        """Discovery and registration share the scope of a local invitation."""
        with self.store.transaction() as db:
            return self._actor(db, peer, 'invite', node_id, task_id, epoch)

    def invitation(self, node_id, device_id, operation_id, actor):
        with self.store.transaction() as db:
            row = self.store._meta(db, _member_key(node_id))
            invite = row and row['invitation']
            if (not invite or invite['operation_id'] != operation_id or invite['device_id'] != device_id
                    or invite['expires_at'] <= self.store.clock()
                    or (actor['role'] != 'operator' and invite['actor'] != actor)):
                raise PermissionError('rescue_original_invitation_required')
            return invite

    def overview(self, paths, node_id, *, peer, task_id=None, epoch=None):
        """One authority snapshot, without a network call, grant, or device command."""
        with self.store.transaction() as db:
            self._actor(db, peer, 'inspect', node_id, task_id, epoch)
            row = self.store._meta(db, _member_key(node_id))
            if not row:
                return dict(node_id=node_id, state='absent', version=0, needs=['discovery'])
            view = self._view(row)
            # An agent can see the scoped binding, never another task's invitation details.
            view.pop('invitation')
            state = row['state']
            view['connectivity'] = None
            if state == 'active':
                file_paths = {cap['action']: self.file_paths(row, cap) if self.file_paths else set()
                              for cap in view['capabilities'] if cap['capability_id'] == 'file.read'}
                links = paths.status(node_id, row['generation'], db=db,
                                     file_paths=set().union(*file_paths.values()))
                view['connectivity'] = links
                needs = []
                if links['mode'] != 'connected':
                    needs.append('peer_return' if links['mode'] == 'passive' else 'verified_path')
                for cap in view['capabilities']:
                    eligible = links['paths']
                    if cap['capability_id'] == 'shell' and self.shell_path is not None:
                        bound = self.shell_path(row, cap)
                        if bound is None:
                            needs.append('local_binding')
                        eligible = [p for p in eligible if p['kind'] == 'ssh' and p['path_id'] == bound]
                    if cap['capability_id'] == 'file.read':
                        bound = file_paths[cap['action']]
                        if not bound:
                            needs.append('local_binding')
                        eligible = [p for p in eligible if p['path_id'] in bound]
                    cap['verified_paths'] = [p['path_id'] for p in eligible
                                             if cap['capability_id'] in p['capabilities']]
                    if not cap['verified']:
                        needs.append('renew_verification')
                    elif not cap['allowed']:
                        needs.append('owner_grant')
                    if not cap['verified_paths']:
                        needs.append('verified_path')
            elif state in _TERMINAL:
                needs = ['owner_rejoin']
            elif state == 'invited':
                needs = ['original_enrollment' if view['invitation_pending'] else 'new_challenge']
            else:
                needs = ['original_receipts' if state == 'draining' else 'resume']
            if row['in_flight'] or row.get('previous_in_flight'):
                needs.append('original_receipts')
            view['needs'] = sorted(set(needs))
            return view

    def original_join(self, request_id, fingerprint):
        """A lost join reply can only observe the original registration."""
        with self.store.transaction() as db:
            old = self.store._meta(db, _DECISION + digest(_identity(request_id)))
            if old and old.get('join_digest') != fingerprint:
                raise Conflict('rescue_request_changed')
            return old

    def dispatch(self, action, arguments, *, peer, task_id=None, epoch=None, join_binding=None):
        """Finite managed commands. No command can inject observations or proofs."""
        if (not isinstance(action, str) or action not in _FIELDS or not isinstance(arguments, dict)
                or set(arguments) != _FIELDS[action]):
            raise ValueError('invalid_rescue_command')
        join_digest = join_binding['fingerprint'] if join_binding is not None else None
        args = dict(arguments)
        for k, v in args.items():
            if k not in ('expires_at', 'version'):
                _identity(v)
        node = args.get('node_id')
        with self.store.transaction() as db:
            actor = self._actor(db, peer, action, node, task_id, epoch)
            if action == 'list':
                return {'members': [self._view(m) for m in self._all(db)]}
            if action == 'inspect':
                return self._view(self._get(db, node))
            key = _DECISION + digest(args['request_id'])
            old = self.store._meta(db, key)
            if action == 'receipt':
                if not old or old['node_id'] != node or (actor['role'] != 'operator' and old['actor'] != actor):
                    raise PermissionError('rescue_decision_not_visible')
                return old
            fingerprint = digest([action, args, actor])
            if old:
                if old['fingerprint'] != fingerprint or old.get('join_digest') != join_digest:
                    raise Conflict('rescue_request_changed')
                return old
            row = self.store._meta(db, _member_key(node))
            if type(args['version']) is not int or args['version'] != (row['version'] if row else 0):
                raise Conflict('rescue_version_changed')
            now = self.store.clock()
            if action == 'invite':
                row = self._invite(db, row, args, actor, now)
                if join_binding is not None:
                    row['invitation']['selection'] = join_binding
            elif not row:
                raise ValueError('rescue_member_not_found')
            elif action == 'grant':
                if row['state'] != 'active':
                    raise PermissionError('rescue_member_inactive')
                until = _deadline(args['expires_at'], now)
                cap = row['capabilities'].get(digest([args['capability_id'], args['action']]))
                if not cap or until > cap['verified_until']:
                    raise PermissionError('rescue_verified_capability_required')
                cap['granted_until'] = until
            else:
                self._transition(row, action)
            row['version'] += 1
            self.store._set(db, _member_key(node), row)
            receipt = dict(request_id=args['request_id'], node_id=node, action=action,
                           version=row['version'], generation=row['generation'], state=row['state'],
                           actor=actor, parameters=args, fingerprint=fingerprint, decided_at=now)
            if join_digest is not None:
                receipt['join_digest'] = join_digest
            self.store._set(db, key, receipt)
            return receipt

    def _invite(self, db, row, args, actor, now):
        _deadline(args['expires_at'], now)
        node, device = args['node_id'], args['device_id']
        if node == self.binding['authority_id']:
            raise Conflict('rescue_cannot_invite_self')
        if row and row['device_id'] != device:
            raise Conflict('rescue_device_binding_changed')
        device_key = 'rescue:device:' + digest(device)
        if self.store._meta(db, device_key, node) != node:
            raise Conflict('rescue_duplicate_device')
        operation_key = _operation_key(args['operation_id'])
        if self.store._meta(db, operation_key):
            raise Conflict('rescue_original_invitation_required')
        if not row:
            row = dict(node_id=node, device_id=device, generation=1, version=0,
                       kind='rescue', state='invited', identity_verified=False,
                       capabilities={}, in_flight=[], invitation=None)
        elif row['state'] in _TERMINAL:
            if actor['role'] != 'operator':
                raise PermissionError('rescue_owner_rejoin_required')
            # Old effects remain reconcilable but cannot block draining a
            # later generation or be retried with its fresh authority.
            previous = row.setdefault('previous_in_flight', [])
            previous.extend(row['in_flight'])
            row.update(state='invited', kind='rescue', in_flight=[])
        elif row['state'] not in ('invited', 'active'):
            raise Conflict('rescue_member_not_admitting')
        if row['invitation'] and row['invitation']['expires_at'] > now:
            raise Conflict('rescue_invitation_pending')
        row['invitation'] = dict(args, actor=actor)
        self.store._set(db, device_key, node)
        self.store._set(db, operation_key, {'state': 'invited', 'node_id': node})
        return row

    @staticmethod
    def _transition(row, action):
        state = row['state']
        if action == 'pause' and state == 'active':
            row.update(state='paused', invitation=None)
        elif action == 'resume' and state in ('paused', 'draining'):
            row['state'] = 'active'
        elif action == 'drain' and state in ('active', 'paused'):
            row.update(state='draining' if row['in_flight'] else 'paused', invitation=None)
        elif action in ('revoke', 'leave') and (state not in _TERMINAL or
                                                (state == 'left' and action == 'revoke')):
            row.update(state='revoked' if action == 'revoke' else 'left',
                       generation=row['generation'] + 1, invitation=None)
            row['capabilities'] = {}
        elif action == 'promote' and state == 'active' and row['kind'] == 'rescue':
            # This changes membership, not the host's Worker, egress or writer policy.
            row['kind'] = 'formal'
        else:
            raise Conflict('rescue_invalid_transition')

    def _match(self, db, decision):
        row = self._get(db, decision['node_id'])
        invite = row['invitation']
        if (row['state'] not in ('invited', 'active') or not invite
                or invite['expires_at'] <= self.store.clock()
                or any(decision.get(k) != v for k, v in self.binding.items())
                or decision.get('expires_at', 0) <= self.store.clock()
                or any(decision.get(k) != invite[k] for k in
                       ('node_id', 'device_id', 'operation_id', 'purpose', 'capability_id', 'action'))):
            raise PermissionError('rescue_invitation_mismatch')
        selection = invite.get('selection')
        if selection:
            candidate = document_sha256([decision.get(key) for key in
                                         ('observer_id', 'transport', 'device_id', 'path_id')])
            if (candidate != selection['candidate_id']
                    or decision.get('request_sha256') != selection['request_sha256']):
                raise PermissionError('rescue_original_selection_required')
        actor = invite['actor']
        if actor['role'] == 'worker':
            if decision.get('selection_required'):
                raise PermissionError('rescue_owner_selection_required')
            task = db.execute('SELECT * FROM tasks WHERE id=?', (actor['task_id'],)).fetchone()
            if not self.store._task_is_live(db, task, actor['node'], actor['epoch']):
                raise PermissionError('rescue_original_lease_required')
        return row

    def authorize(self, decision):
        with self.store.transaction() as db:
            self._match(db, decision)
            return True

    def register(self, publication, decision):
        """Registrar callback only for a verified, locally bound EnrollmentJournal."""
        if (publication.get('format') != 'mesh-enrollment-publication/1'
                or any(publication.get(k) != v for k, v in self.binding.items())
                or any(k not in decision or publication.get(k) != decision[k] for k in
                       ('node_id', 'operation_id', 'capability_id', 'action', 'revision', 'request_sha256'))):
            raise PermissionError('rescue_publication_mismatch')
        with self.store.transaction() as db:
            row = self._match(db, decision)
            until = min(_deadline(publication['expires_at'], self.store.clock()),
                        _deadline(decision['expires_at'], self.store.clock()))
            capability, action = decision['capability_id'], decision['action']
            row['capabilities'][digest([capability, action])] = dict(
                capability_id=capability, action=action, verified_until=until, granted_until=0,
                operation_id=decision['operation_id'], revision=decision['revision'])
            row.update(state='active', identity_verified=True, invitation=None, version=row['version'] + 1)
            self.store._set(db, _member_key(row['node_id']), row)
            ref = 'rescue:' + digest([row['node_id'], row['generation'], decision['operation_id']])
            self.store._set(db, _operation_key(decision['operation_id']), dict(
                format=REGISTRATION_FORMAT, authority_id=self.binding['authority_id'],
                operation_id=decision['operation_id'], publication_sha256=document_sha256(publication),
                registry_ref=ref))
            return ref

    def registration_receipt(self, publication):
        """Read the original outcome after a lost acknowledgement; never register again."""
        receipt = self.store.get(_operation_key(publication['operation_id']))
        if not receipt or receipt.get('publication_sha256') != document_sha256(publication):
            raise Conflict('rescue_registration_not_confirmed')
        return receipt

    def started(self, db, node_id, generation, operation_id, capability_id, action):
        """Called inside the transaction that reserves a NEW execution only."""
        row = self.require(db, node_id, generation, capability_id, action)
        if _identity(operation_id) in row['in_flight'] or operation_id in row.get('previous_in_flight', ()):
            raise Conflict('rescue_execution_already_registered')
        row['in_flight'].append(operation_id)
        self.store._set(db, _member_key(node_id), row)

    def settled(self, db, node_id, operation_id):
        """An admitted effect can settle after leave. Unknown stays in flight."""
        row = self._get(db, node_id)
        if operation_id in row.get('previous_in_flight', ()):
            row['previous_in_flight'].remove(operation_id)
        else:
            row['in_flight'].remove(operation_id)
        if row['state'] == 'draining' and not row['in_flight']:
            row.update(state='paused', version=row['version'] + 1)
        self.store._set(db, _member_key(node_id), row)

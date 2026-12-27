"""Mount existing, locally authorized observations and verified enrollment journals.

Only the private server installation supplies paths. Neither the observer snapshot
nor the caller chooses an executable. No registration code runs an adapter.
"""
from .enrollment import EnrollmentError, _text
from .enrollment_bootstrap import BootstrapError, EnrollmentBootstrap, _path, _private_json
from .networking import digest, identifier
from .rescue_enrollment import RescueEnrollment
from .rescue_paths import RescuePaths
from .store import Conflict


class RescueRuntime:
    def __init__(self, members, observers, enrollments, paths=None):
        self.paths = paths or RescuePaths(members.store, members.guard)
        self.members = members
        if not isinstance(observers, dict) or not isinstance(enrollments, dict):
            raise ValueError('invalid_rescue_installation')
        self.sources, self.challenges = {}, {}
        for observer, bindings in observers.items():
            if not isinstance(bindings, dict) or len(bindings) > 32:
                raise ValueError('invalid_rescue_observer')
            for kind, path in bindings.items():
                self.sources[identifier(observer), identifier(kind)] = _path(path)
        for operation, binding in enrollments.items():
            if not isinstance(binding, dict) or set(binding) != {'node_id', 'device_id', 'bootstrap'}:
                raise ValueError('invalid_rescue_enrollment')
            self.challenges[identifier(operation)] = dict(
                node_id=identifier(binding['node_id']), device_id=identifier(binding['device_id']),
                bootstrap=_path(binding['bootstrap']))

    def _directory(self, actor, node):
        known = self.members.identities()
        return {d: n for d, n in known.items() if actor['role'] != 'worker' or n == node}

    def _discovery(self, actor, observer, node, *, registrar=None):
        # Scope the directory and physical observations BEFORE name resolution.
        # A node invitation alone never lets a worker read an unrelated device.
        worker = actor['role'] == 'worker'

        def directory():
            return self._directory(actor, node)

        def read(kind, path):
            data = _private_json(path)
            binding = dict(self.members.binding, observer_id=observer, transport=kind)
            if (not isinstance(data, dict) or set(data) != set(binding) | {'observations'}
                    or any(data[key] != value for key, value in binding.items())
                    or not isinstance(data['observations'], list)):
                raise ValueError('rescue_observer_binding_mismatch')
            rows = data['observations']
            if worker:
                devices = set(directory())
                devices.update(c['device_id'] for c in self.challenges.values() if c['node_id'] == node)
                rows = [row for row in rows if row['device_id'] in devices]
            return rows

        sources = {(name, kind): (lambda k=kind, p=path: read(k, p))
                   for (name, kind), path in self.sources.items() if name == observer}
        return RescueEnrollment(members=directory, observers=sources,
                                authorize=self.members.authorize, can_refresh=self.members.authorize,
                                registrar=registrar or self.members.register, clock=self.members.store.clock)

    def _open(self, node, operation):
        binding = self.challenges.get(operation)
        if not binding or binding['node_id'] != node:
            raise PermissionError('rescue_original_enrollment_required')
        tool = EnrollmentBootstrap(binding['bootstrap'])
        tool._operation(operation)
        document = tool.document
        authority = self.members.binding
        if (tool.config['authority_kind'] != 'owner' or document['node_id'] != node
                or document['join']['authority_id'] != authority['authority_id']
                or any(document[k] != authority[k] for k in ('mesh_id', 'owner_binding'))):
            raise PermissionError('rescue_enrollment_authority_mismatch')
        return tool, binding['device_id']

    @staticmethod
    def _summary(status):
        # Never return private artifacts, nonces, paths, registry refs or credentials.
        return dict(node_id=status['node_id'], operation_id=status['operation_id'],
                    state=status['registration_state'], verification=status['verification'],
                    automatic_replay=False, managed_use_authorized=False)

    def _registration(self, tool, operation, status):
        if status['registration_state'] in ('attempted', 'unknown'):
            try:
                status = tool._journal().reconcile_registration(operation, self.members.registration_receipt)
            except (EnrollmentError, Conflict):
                # The original may still be executing. Never repeat its registration.
                status = tool.status(operation)
        return self._summary(status)

    def _prepare(self, args, actor, hints, caller, *, join_binding=None):
        """Resolve one existing, verified recipe without writing an invitation."""
        node = args.get('node_id')
        admission = self._discovery(actor, args['observer_id'], node)
        view = admission.discover(*hints)
        selected = args.get('candidate_id')
        if view['state'] == 'select' and (not selected or actor['role'] != 'operator'):
            return dict(view, needs=['owner_selection'])
        if view['state'] == 'member' and not selected:
            if node is not None and node != view['node_id']:
                raise Conflict('rescue_selection_changed')
            return dict(view, overview=self.members.overview(self.paths, view['node_id'], **caller))
        if view['unavailable']:
            return dict(view, needs=['observer'])
        rows = view['candidates']
        if selected is not None:
            rows = [row for row in rows if row['candidate_id'] == selected]
            if not rows:
                raise Conflict('rescue_selection_changed')
        if not rows:
            return dict(view, needs=['observation'])
        if len(rows) > 1:
            return dict(view, state='select', needs=['path_selection'])
        row = rows[0]
        if not row['fresh'] or not row['authenticated']:
            return dict(view, needs=['fresh_observation' if not row['fresh'] else 'device_authentication'])
        if row['node_id']:
            if node is not None and node != row['node_id']:
                raise Conflict('rescue_selection_changed')
            return dict(view, state='member', node_id=row['node_id'],
                        overview=self.members.overview(self.paths, row['node_id'], **caller))

        choices = [dict(node_id=b['node_id'], operation_id=op)
                   for op, b in self.challenges.items() if b['device_id'] == row['device_id']
                   and (node is None or b['node_id'] == node)
                   and ('operation_id' not in args or args['operation_id'] == op)]
        if len(choices) != 1:
            return dict(view, choices=choices, needs=['challenge_selection' if choices else 'owner_challenge'])
        node, op = choices[0]['node_id'], choices[0]['operation_id']
        overview = self.members.overview(self.paths, node, **caller)
        if overview.get('device_id', row['device_id']) != row['device_id']:
            raise Conflict('rescue_device_binding_changed')
        if overview['state'] != 'absent' and (overview['state'] != 'invited' or overview['invitation_pending']):
            return dict(view, node_id=node, overview=overview, needs=overview['needs'])
        try:
            tool, _ = self._open(node, op)
            status = tool.status(op)
            if status['registration_state'] != 'not_registered':
                return dict(self._summary(status), needs=['original_registration'])
            if not status['owner_enabled']:
                return dict(view, needs=['owner_enable'])
            decision = admission.preview(row['candidate_id'], op, tool._journal(readonly=True))
        except BootstrapError:
            return dict(view, needs=['owner_challenge'])
        except EnrollmentError:
            return dict(view, needs=['current_verified_challenge'])
        invite = {k: decision[k] for k in ('node_id', 'device_id', 'operation_id', 'capability_id',
                                           'action', 'expires_at')}
        invite['version'] = overview['version']
        # The fingerprint detects stale proposals. The original installation,
        # lease and live evidence are still checked independently on every join.
        selection = dict(node_id=node, operation_id=op, observer_id=hints[1],
                         description=hints[0], candidate_id=row['candidate_id'])
        if hints[2] is not None:
            selection['transports'] = hints[2]
        candidates = sorted(c['candidate_id'] for c in view['candidates'])
        selection['offer_id'] = digest([actor, invite, selection, candidates, decision['request_sha256']])
        if join_binding is not None:
            join_binding.update(candidate_id=row['candidate_id'], request_sha256=decision['request_sha256'])
        return dict(view, state='ready', node_id=node, invitation=invite, join_arguments=selection,
                    managed_use_authorized=False, needs=['explicit_invitation'])

    def _join(self, args, actor, hints, caller):
        """Explicit invitation and registration. A retry can only look up the original."""
        request = identifier(args['request_id'])
        fingerprint = digest([actor, args])
        if self.members.original_join(request, fingerprint):
            return self.dispatch('registration', {k: args[k] for k in ('node_id', 'operation_id')}, **caller)
        binding = dict(fingerprint=fingerprint)
        proposal = self._prepare(args, actor, hints, caller, join_binding=binding)
        if proposal['state'] != 'ready' or proposal['join_arguments']['offer_id'] != args['offer_id']:
            raise Conflict('rescue_prepare_again')
        invitation = dict(proposal['invitation'], purpose=args['purpose'], request_id=request)
        self.members.dispatch('invite', invitation, join_binding=binding, **caller)
        # Reuse the full enrollment path including its final transactional checks.
        selection = dict(proposal['join_arguments'])
        del selection['offer_id']
        return self.dispatch('enroll', selection, **caller)

    def dispatch(self, action, arguments, *, peer, task_id=None, epoch=None):
        caller = dict(peer=peer, task_id=task_id, epoch=epoch)
        if action == 'overview':
            if not isinstance(arguments, dict) or set(arguments) != {'node_id'}:
                raise ValueError('invalid_rescue_overview')
            return self.members.overview(self.paths, identifier(arguments['node_id']), **caller)
        required = {'observer_id', 'description'}
        allowed = {'transports'}
        if action == 'prepare':
            required.remove('observer_id')
            allowed.update(('candidate_id', 'operation_id', 'observer_id'))
            if peer.get('role') == 'operator':
                allowed.add('node_id')
            else:
                required.add('node_id')
        elif action == 'join':
            required.update(('node_id', 'candidate_id', 'operation_id', 'purpose', 'offer_id', 'request_id'))
        elif action == 'registration':
            required, allowed = {'node_id', 'operation_id'}, set()
        elif action == 'enroll':
            required.update(('node_id', 'candidate_id', 'operation_id'))
        elif action == 'discover' and peer.get('role') == 'operator':
            allowed.add('node_id')
        elif action == 'discover':
            required.add('node_id')
        else:
            raise ValueError('invalid_rescue_admission')
        if (not isinstance(arguments, dict) or not required <= set(arguments)
                or set(arguments) - required - allowed):
            raise ValueError('invalid_rescue_admission')
        node = identifier(arguments['node_id']) if 'node_id' in arguments else None
        actor = self.members.enrollment_actor(peer, node, task_id, epoch)
        worker = actor['role'] == 'worker'
        if action == 'prepare' and 'observer_id' not in arguments:
            description = _text(arguments['description'], 1024).strip()
            if set(arguments) <= {'description', 'node_id'}:
                # A stable identity remains useful when every observer is
                # disconnected or there is no unique physical observation scope.
                matches = {n for d, n in self._directory(actor, node).items() if description in (d, n)}
                if len(matches) == 1:
                    known = next(iter(matches))
                    if node is not None and node != known:
                        raise Conflict('rescue_selection_changed')
                    return dict(state='member', node_id=known, candidates=[], unavailable=[],
                                overview=self.members.overview(self.paths, known, **caller))
            observers = {name for name, _ in self.sources}
            if worker:
                if not isinstance(peer.get('rescue_observers'), list):
                    raise PermissionError('rescue_observer_out_of_scope')
                observers.intersection_update(peer['rescue_observers'])
            if len(observers) != 1:
                return dict(state='select' if observers else 'not_found', observers=sorted(observers),
                            needs=['observer_selection' if observers else 'observer'])
            arguments = dict(arguments, observer_id=next(iter(observers)))
        if action != 'registration':
            observer = identifier(arguments['observer_id'])
            if worker and (not isinstance(peer.get('rescue_observers'), list)
                           or observer not in peer['rescue_observers']):
                raise PermissionError('rescue_observer_out_of_scope')
            hints = (arguments['description'], observer, arguments.get('transports'))
            if action == 'discover':
                return self._discovery(actor, observer, node).discover(*hints)
            if action in ('prepare', 'join'):
                for key in ('candidate_id', 'operation_id', 'offer_id', 'purpose', 'request_id'):
                    if key in arguments:
                        identifier(arguments[key])
                if action == 'prepare':
                    return self._prepare(arguments, actor, hints, caller)
                return self._join(arguments, actor, hints, caller)

        operation = identifier(arguments['operation_id'])
        tool, device = self._open(node, operation)
        status = tool.status(operation)
        if action == 'registration':
            return self._registration(tool, operation, status)
        if status['registration_state'] != 'not_registered':
            return self._summary(status)
        tool._enabled()
        invite = self.members.invitation(node, device, operation, actor)

        def register(publication, decision):
            # Recheck owner enable and immutable bootstrap binding after local I/O.
            tool._enabled()
            return self.members.register(publication, decision)

        admission = self._discovery(actor, observer, node, registrar=register)
        view = admission.discover(*hints)
        if worker and view['state'] == 'select':
            raise PermissionError('rescue_owner_selection_required')
        candidate = identifier(arguments['candidate_id'])
        if not any(row['candidate_id'] == candidate and row['device_id'] == device
                   for row in view['candidates']):
            raise Conflict('rescue_selection_changed')
        status = admission.enroll(candidate, operation, invite['purpose'], tool._journal())
        return self._summary(status)

"""Mount existing, locally authorized observations and verified enrollment journals.

Only the private server installation supplies paths. Neither the observer snapshot
nor the caller chooses an executable. No registration code runs an adapter.
"""
from .enrollment import EnrollmentError
from .enrollment_bootstrap import EnrollmentBootstrap, _path, _private_json
from .networking import identifier
from .rescue_enrollment import RescueEnrollment
from .store import Conflict


class RescueRuntime:
    def __init__(self, members, observers, enrollments):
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

    def _discovery(self, actor, observer, node, *, registrar=None):
        # Scope the directory and physical observations BEFORE name resolution.
        # A node invitation alone never lets a worker read an unrelated device.
        worker = actor['role'] == 'worker'

        def directory():
            known = self.members.identities()
            return {d: n for d, n in known.items() if not worker or n == node}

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

    def dispatch(self, action, arguments, *, peer, task_id=None, epoch=None):
        required = {'observer_id', 'description'}
        allowed = {'transports'}
        if action == 'registration':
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
        if action != 'registration':
            observer = identifier(arguments['observer_id'])
            if worker and (not isinstance(peer.get('rescue_observers'), list)
                           or observer not in peer['rescue_observers']):
                raise PermissionError('rescue_observer_out_of_scope')
            hints = (arguments['description'], observer, arguments.get('transports'))
            if action == 'discover':
                return self._discovery(actor, observer, node).discover(*hints)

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

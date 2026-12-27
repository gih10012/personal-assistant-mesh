"""Scoped rescue discovery and admission for an existing, trusted local agent.

The host binds the member directory, permitted observer adapters, decision
authority, original EnrollmentJournal and registrar in code. Device messages
and agent arguments cannot install these hooks. Discovery never probes an
address, runs a command, allocates an identity or grants a capability.
"""
import math
import re
import time
import unicodedata

from .enrollment import (EnrollmentError, EnrollmentJournal, REGISTRATION_FORMAT,
                         _detached, _object, _text, document_sha256)


# These are search hints, not instructions to activate a radio or trust a peer.
_TRANSPORTS = {
    'usb': ('usb', '数据线'),
    'lan': ('lan', '局域网', '以太网', '网线'),
    'wifi': ('wifi', 'wi-fi', 'wi‑fi', '无线局域网'),
    'ble': ('ble', '蓝牙', 'bluetooth'),
    'ssh': ('ssh',),
    'paired': ('配对', 'paired'),
    'public': ('公网',),
    'relay': ('中继', 'relay'),
}
_TYPES = {
    'computer': ('电脑', '笔记本', '台式机', 'computer', 'laptop', 'desktop', 'pc'),
    'phone': ('手机', 'phone'),
    'tablet': ('平板', 'tablet', 'pad'),
    'server': ('服务器', 'server', 'vps'),
}
_GENERIC_NAMES = {word for group in _TYPES.values() for word in group}
_FIELDS = ('device_id', 'path_id', 'label', 'device_type', 'system', 'has_desktop',
           'observed_at', 'expires_at', 'connected', 'authenticated', 'permissions',
           'capabilities')


def _require(value, code):
    if not value:
        raise EnrollmentError(code)


def _time(value):
    _require(type(value) in (int, float) and 0 <= value <= 9007199254740991
             and math.isfinite(value), 'rescue_observation_time_invalid')
    return value


def _fold(text):
    return unicodedata.normalize('NFKC', text).casefold()


def _matches(text, hint):
    hint = _fold(hint)
    if hint.isascii():
        return re.search(r'(?<![a-z0-9])' + re.escape(hint) + r'(?![a-z0-9])', text) is not None
    return hint in text


def _target(text):
    # In "我手机 USB 连着的电脑" the phone observes, the computer is the target.
    target = re.split(r'(?:连接|接|连)(?:着|上)?的', text)[-1]
    return re.split(r'\b(?:connected|attached) to\b', target)[0]


def _observation(raw, observer, transport, now):
    row = _object(_detached(raw, 16384), _FIELDS)
    for key in ('device_id', 'path_id', 'label', 'device_type', 'system'):
        _text(row[key], 200)
    for key in ('permissions', 'capabilities'):
        names = row[key]
        _require(isinstance(names, list) and len(names) <= 64, 'rescue_observation_list_invalid')
        for name in names:
            _text(name, 200)
    desktop = row['has_desktop']
    _require((desktop is None or type(desktop) is bool)
             and type(row['authenticated']) is bool and type(row['connected']) is bool
             and (not row['authenticated'] or row['connected']), 'rescue_observation_state_invalid')
    _require(_time(row['observed_at']) < _time(row['expires_at']), 'rescue_observation_time_invalid')
    return dict(row, observer_id=observer, transport=transport,
                candidate_id=document_sha256([observer, transport, row['device_id'], row['path_id']]),
                fresh=row['observed_at'] <= now < row['expires_at'],
                computer_use='not_applicable' if desktop is False else 'unverified',
                capability_evidence='declared', managed_use_authorized=False)


class RescueEnrollment:
    """One scoped selection at a time. Use a separate instance per conversation.

    members() gives the authoritative device_id -> node_id mapping, including
    retained identities. observers[(observer_id, transport)]() returns bounded
    owner-scoped observations from an existing service. An authenticated row
    means the trusted adapter checked that exact device on that exact path.
    Install only adapters already permitted for this caller. Give each path
    a stable, owner-bound ID rather than an address or mutable display name.
    """
    def __init__(self, *, members, observers, authorize, registrar, can_refresh=None, clock=time.time):
        _require(all(callable(f) for f in (members, authorize, registrar, clock))
                 and (can_refresh is None or callable(can_refresh))
                 and isinstance(observers, dict), 'rescue_trusted_hooks_required')
        self._observers = {}
        for key, adapter in observers.items():
            _require(isinstance(key, tuple) and len(key) == 2 and callable(adapter),
                     'rescue_observer_invalid')
            self._observers[(_text(key[0], 200), _text(key[1], 64))] = adapter
        self._members, self._authorize, self._registrar = members, authorize, registrar
        self._clock, self._can_refresh = clock, can_refresh
        self._selection = {}

    def _directory(self):
        try:
            directory = self._members()
            _require(isinstance(directory, dict), 'rescue_directory_invalid')
            return {_text(device, 200): _text(node, 200) for device, node in directory.items()}
        except Exception:
            raise EnrollmentError('rescue_directory_unavailable') from None

    def _read(self, key):
        try:
            rows = self._observers[key]()
            _require(isinstance(rows, list) and len(rows) <= 256, 'rescue_observations_invalid')
            now = _time(self._clock())
            result = [_observation(row, *key, now) for row in rows]
            _require(len({r['path_id'] for r in result}) == len(rows), 'rescue_path_ambiguous')
            return result
        except Exception:
            raise EnrollmentError('rescue_observer_unavailable') from None

    def discover(self, description, observer_id, transports=None):
        """Resolve simple target/type/path hints within an installed observer.

        An explicit transport allowlist is intersected with the stated hints.
        Mixed identities are never silently resolved by preferring a member.
        """
        self._selection = {}
        description = _text(description, 1024).strip()
        _text(observer_id, 200)
        installed = {kind for observer, kind in self._observers if observer == observer_id}
        if not installed:
            raise PermissionError('rescue_observer_out_of_scope')
        if transports is not None:
            _require(isinstance(transports, (list, tuple)) and 0 < len(transports) <= 32,
                     'rescue_transport_scope_invalid')
            transports = {_text(t, 64) for t in transports}
        directory = self._directory()
        # A direct lookup does not need physical discovery or a new enrollment.
        exact = {node for device, node in directory.items() if description in (device, node)}
        if len(exact) == 1 and transports is None:
            return dict(state='member', node_id=next(iter(exact)), candidates=[], unavailable=[])
        text = _fold(description)
        links = text.replace('无线局域网', 'wifi')
        requested = {kind for kind, hints in _TRANSPORTS.items()
                     if any(_matches(links, hint) for hint in hints)}
        target = _target(text)
        kinds = {kind for kind, hints in _TYPES.items() if any(_matches(target, h) for h in hints)}
        scope = installed if transports is None else transports
        if requested:
            scope = requested if transports is None else requested & transports
        rows, unavailable = [], []
        for kind in sorted(scope):
            if kind not in installed:
                unavailable.append(kind)
                continue
            try:
                rows.extend(self._read((observer_id, kind)))
            except EnrollmentError:
                unavailable.append(kind)
        for row in rows:
            row['node_id'] = directory.get(row['device_id']) if row['authenticated'] else None
        if kinds:
            rows = [row for row in rows if row['device_type'] in kinds or row['device_type'] == 'unknown']
        named = [row for row in rows if any(
            value and _fold(value) not in _GENERIC_NAMES and _matches(target, value)
            for value in (row['label'], row['device_id'], row['node_id']))]
        if named:
            rows = named
        rows.sort(key=lambda r: (r['node_id'] is None, not r['fresh'], not r['authenticated'],
                                 r['device_id'], r['path_id']))
        targets = {(r['authenticated'], r['device_id'] if r['authenticated'] else r['candidate_id'])
                   for r in rows}
        node_id = None
        if not rows:
            state = 'not_found'
        elif len(targets) > 1 or (kinds and not named and rows[0]['device_type'] == 'unknown'):
            state = 'select'
        else:
            node_id = rows[0]['node_id']
            state = 'member' if node_id is not None else 'candidate'
        self._selection = {r['candidate_id']: (r['observer_id'], r['transport'], state == 'select')
                           for r in rows if r['fresh'] and r['authenticated']}
        return dict(state=state, node_id=node_id, candidates=rows, unavailable=unavailable)

    def _evidence(self, candidate_id, operation_id, journal):
        """Check the same current selection and journal for preview and registration."""
        _text(candidate_id, 64)
        _text(operation_id, 200)
        _require(isinstance(journal, EnrollmentJournal), 'rescue_trusted_journal_required')
        _require(candidate_id in self._selection, 'rescue_current_selection_required')
        observer, transport, select = self._selection[candidate_id]
        row = next((r for r in self._read((observer, transport))
                    if r['candidate_id'] == candidate_id), None)
        _require(row and row['fresh'] and row['authenticated'], 'rescue_live_identity_required')

        receipt = journal.receipt(operation_id)
        status, request = receipt['status'], receipt['challenge']
        document = journal.document
        _require(status['verification'] == 'challenge_bytes_verified'
                 and status['state'] == 'verified' and status['artifact_bytes'] > 0
                 and status['request_sha256'] == document_sha256(request)
                 and receipt['verification']['result_sha256'] == status['result_sha256']
                 and request['enrollment_sha256'] == document_sha256(document),
                 'rescue_verified_challenge_required')
        join = document['join']
        device, path = row['device_id'], row['path_id']
        _require(join['peer_id'] == observer, 'rescue_observer_mismatch')
        directory = self._directory()
        node = request['node_id']
        _require(directory.get(device, node) == node
                 and not any(n == node and d != device for d, n in directory.items()),
                 'rescue_existing_member_binding_conflict')
        proxy = request['proxy']
        since = max(row['observed_at'], request['created_at'])
        until = min(row['expires_at'], request['expires_at'])
        if proxy is None:
            _require(directory.get(device, device) == node and join['route_ref'] == path,
                     'rescue_device_path_mismatch')
        else:
            _require(status['source_connection_verified'] and proxy['source_device'] == device
                     and proxy['proxy_binding'] == path, 'rescue_proxy_binding_mismatch')
            connection = receipt['verification']['connection']
            since = max(since, connection['checked_at'])
            until = min(until, connection['expires_at'])
        if status['registration_state'] != 'not_registered':
            # Includes attempted/unknown. Only original-registration observation
            # via journal.reconcile_registration can recover a lost reply.
            return status, None, since
        refresh = device in directory
        _require(not refresh or self._can_refresh is not None, 'rescue_existing_member_requires_reuse')
        _require(since <= _time(self._clock()) < until, 'rescue_evidence_expired')
        decision = {k: request[k] for k in ('mesh_id', 'node_id', 'owner_binding', 'operation_id',
                                            'capability_id', 'action', 'revision')}
        decision.update(authority_id=join['authority_id'], observer_id=observer, transport=transport,
                        device_id=device, path_id=path, selection_required=select,
                        existing_identity=refresh, observed_at=row['observed_at'], expires_at=until,
                        request_sha256=status['request_sha256'])
        return status, decision, since

    def preview(self, candidate_id, operation_id, journal):
        """Internal proposal from the original evidence. No authorization or registration."""
        _, decision, _ = self._evidence(candidate_id, operation_id, journal)
        _require(decision is not None, 'rescue_original_registration_required')
        return decision

    def enroll(self, candidate_id, operation_id, purpose, journal):
        """Register the already verified original operation with a local decision.

        authorize(decision) must check an explicit owner/authorized agent
        decision, including the exact target selection where required. A prior
        identity also requires can_refresh(decision) for its current invitation.
        Conflicting bindings can never be refreshed. The local callback
        registrar(publication, decision) atomically rechecks live authority
        and unique identities when storing the member, returning its private
        registry_ref. Neither callback is selected by device or agent JSON.
        """
        _text(purpose, 512)
        status, decision, since = self._evidence(candidate_id, operation_id, journal)
        if decision is None:
            return status
        decision['purpose'] = purpose
        refresh, until = decision['existing_identity'], decision['expires_at']
        try:
            approved = self._authorize(dict(decision)) is True and (
                not refresh or self._can_refresh(dict(decision)) is True)
        except Exception:
            approved = False
        if approved is not True:
            raise PermissionError('rescue_explicit_decision_required')
        _require(since <= _time(self._clock()) < until, 'rescue_evidence_expired')

        def register(publication):
            _require(publication['request_sha256'] == decision['request_sha256']
                     and since <= _time(self._clock()) < until, 'rescue_registration_binding_changed')
            digest = document_sha256(publication)
            reference = self._registrar(publication, dict(decision))
            return dict(format=REGISTRATION_FORMAT, operation_id=operation_id,
                        authority_id=decision['authority_id'], publication_sha256=digest,
                        registry_ref=reference)

        return journal.register(operation_id, register)

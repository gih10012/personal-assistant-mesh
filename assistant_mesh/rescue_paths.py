"""Node-local rescue transports, separate from A2A peers and execution grants.

Only local adapters may supply observations, not the device or an RPC caller.
Path IDs name private bindings held by those adapters. They are not addresses.
The member authority and operation ledger remain responsible for permission and
idempotency. Transport changes never submit work.
"""
from contextlib import contextmanager, nullcontext
import math
import re

from .device_query import FORMAT, OPERATION_ID, QUERIES, query_receipt, query_request
from .networking import canonical, digest, identifier
from .store import Conflict


KINDS = frozenset(('usb', 'wifi', 'ethernet', 'lan', 'ble', 'public', 'vps',
                   'relay', 'ssh', 'paired', 'other'))
DEFAULT_PROBE_WINDOW = 2 * 60 * 60
_ALIAS = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}')


def _alias(value):
    if not isinstance(value, str) or not _ALIAS.fullmatch(value):
        raise ValueError('invalid_rescue_path_alias')
    return value


def _number(value, *, positive=False):
    if (type(value) not in (int, float) or not 0 <= value <= 2**53 - 1
            or (positive and not value)):
        raise ValueError('invalid_rescue_path_measurement')
    return value


def _receipt_digest(node_id, path_id, capability, operation_id, receipt):
    """Retain no device content. Only accept a completed, bound operation."""
    identifier(operation_id)
    if (not isinstance(receipt, dict) or receipt.get('node_id') != node_id
            or receipt.get('operation_id') != operation_id or receipt.get('state') != 'finished'):
        raise ValueError('rescue_path_receipt_unconfirmed')
    if capability == 'device.query':
        # Accept original device_query_rpc results and the worker's decorated
        # view. The adapter binds the authenticated source and physical path.
        source, name, sample = receipt.get('source_node_id'), receipt.get('query'), receipt.get('sample')
        request = query_request(identifier(source), node_id, operation_id, name, True)
        wire = {k: v for k, v in receipt.items() if k not in ('link', 'selection_reason')}
        if (not OPERATION_ID.fullmatch(operation_id) or not isinstance(name, str) or name not in QUERIES
                or wire != query_receipt(request, 'finished', sample)
                or not isinstance(sample, dict) or sample.get('format') != FORMAT
                or sample.get('node_id') != node_id or sample.get('query') != name
                or not isinstance(sample.get('value'), dict)):
            raise ValueError('rescue_device_receipt_mismatch')
        _number(sample.get('sampled_at'))
        return digest(wire)
    if capability == 'file.read':
        if (set(receipt) != {'state', 'operation_id', 'node_id', 'generation', 'capability', 'path_id',
                             'size', 'single_path', 'fingerprint'}
                or not OPERATION_ID.fullmatch(operation_id) or receipt['single_path'] is not True
                or type(receipt['size']) is not int or receipt['size'] <= 0
                or type(receipt['generation']) is not int or receipt['generation'] <= 0
                or not isinstance(receipt['fingerprint'], str)
                or not re.fullmatch('[0-9a-f]{64}', receipt['fingerprint'])):
            raise ValueError('rescue_file_receipt_mismatch')
    if receipt.get('path_id') != path_id or receipt.get('capability') != capability:
        raise ValueError('rescue_path_receipt_mismatch')
    return digest(receipt)


def _live(path, now):
    return (not path['released_to'] and path['seen_at'] is not None
            and path['seen_at'] <= now < path['deadline'])


def _recovery(record, now):
    """Derive the instant the LAST authenticated route went away, even after restart."""
    paths = [p for p in record['paths'].values() if not p['released_to']]
    if not paths:
        return 'undiscovered', None, None
    if any(_live(p, now) for p in paths):
        return 'connected', None, None
    lost_at = max((p['deadline'] for p in paths if p['seen_at'] is not None),
                  default=min(p['discovered_at'] for p in paths))
    until = lost_at + record['window']
    return 'probing' if now < until else 'passive', lost_at, until


def _view(path, now):
    live = _live(path, now)
    if path['released_to']:
        state = 'released'
    elif live:
        state = 'verified' if path['capabilities'] else 'authenticated'
    elif path['failures']:
        state = 'unreachable'
    elif path['seen_at'] is None:
        state = 'candidate'
    else:
        state = 'expired'
    result = {k: v for k, v in path.items() if k not in ('proofs', 'claim', 'capabilities', 'binding')}
    return dict(result, state=state, authenticated=live,
                capabilities=list(path['capabilities']) if live else [],
                stability=path['successes'] / path['attempts'] if path['attempts'] else None,
                receipts={k: v['operation_id'] for k, v in path['proofs'].items()} if live else {})


class RescuePaths:
    """guard(db, node_id, generation) must check current active membership or raise."""

    def __init__(self, store, guard, *, query_binding=None):
        if not callable(guard):
            raise TypeError('rescue_path_guard_required')
        self.store, self.guard = store, guard
        self.query_binding = query_binding

    def _refresh_bindings(self, node_id, generation, record, now):
        # A binding is a local fingerprint, never an address or credential.
        # A read projects stale routes as unavailable. A writer also fences
        # their pending claims and proofs in the same SQLite transaction.
        if self.query_binding is None:
            return
        for path in record['paths'].values():
            if path['released_to']:
                continue
            stamp = self.query_binding(node_id, generation, path['path_id'], path['kind'])
            if 'binding' not in path:
                if stamp is None:
                    continue  # External adapters manage their own path IDs.
                if path['seen_at'] is None and path['claim'] is None:
                    path['binding'] = stamp
                    continue
            elif stamp == path['binding']:
                continue
            # Address, endpoint identity or owner configuration changed.
            # Do not renew an all-path loss window by changing addresses.
            if path['deadline'] is not None:
                path['deadline'] = min(now, path['deadline'])
            path.update(binding=stamp, retry_at=now, successes=0, failures=0, attempts=0,
                        latency_ms=None, throughput_bps=None, capabilities=[], proofs={},
                        revision=path['revision'] + 1, claim=None)

    @contextmanager
    def _state(self, node_id, generation, *, db=None, write=False):
        if type(generation) is not int or generation < 1:
            raise ValueError('invalid_rescue_path_generation')
        # One small private metadata record per membership generation. No
        # change to the replicated business table manifest or normal peers.
        key = 'rescue_paths:' + digest([identifier(node_id), generation])
        with (self.store.transaction() if db is None else nullcontext(db)) as conn:
            if self.guard(conn, node_id, generation) is False:
                raise PermissionError('rescue_path_inactive')
            now = _number(self.store.clock())
            record = self.store._meta(conn, key, {'paths': {}, 'window': DEFAULT_PROBE_WINDOW})
            if now < record.get('updated_at', 0):
                raise Conflict('rescue_path_clock_regressed')
            before = canonical(record) if write else None
            self._refresh_bindings(node_id, generation, record, now)
            yield record, now
            if write and canonical(record) != before:
                record['updated_at'] = now
                self.store._set(conn, key, record)

    @staticmethod
    def _path(record, path_id):
        path = record['paths'].get(_alias(path_id))
        if path is None or path['released_to']:
            raise Conflict('rescue_path_not_active')
        return path

    def discover(self, node_id, generation, path_id, kind):
        """Record a scoped hint. Repeated discovery cannot renew a lease or retry window."""
        if not isinstance(kind, str) or kind not in KINDS:
            raise ValueError('unknown_rescue_path_kind')
        with self._state(node_id, generation, write=True) as (record, now):
            paths = record['paths']
            if _alias(path_id) not in paths:
                paths[path_id] = dict(
                    path_id=path_id, kind=kind, discovered_at=now, seen_at=None,
                    deadline=None, retry_at=now, failures=0, successes=0, attempts=0,
                    latency_ms=None, throughput_bps=None, capabilities=[], proofs={},
                    revision=0, claim=None, released_to=None)
            path = self._path(record, path_id)
            if path['kind'] != kind:
                raise Conflict('rescue_path_kind_changed')
            return _view(path, now)

    def set_probe_window(self, node_id, generation, seconds):
        """Owner-specified duration measured from loss, not from this change."""
        with self._state(node_id, generation, write=True) as (record, _):
            record['window'] = _number(seconds)

    def status(self, node_id, generation, *, db=None, file_paths=None):
        with self._state(node_id, generation, db=db) as (record, now):
            if file_paths is not None:
                # A token or pin rotation changes a file path's identity. Never
                # advertise the previous one merely because its TTL is live.
                for path in record['paths'].values():
                    if 'file.read' in path['capabilities'] and path['path_id'] not in file_paths:
                        path['deadline'] = min(now, path['deadline'])
            mode, lost, until = _recovery(record, now)
            return dict(node_id=node_id, generation=generation, mode=mode,
                        lost_at=lost, probe_until=until, probe_window=record['window'],
                        paths=[_view(record['paths'][k], now) for k in sorted(record['paths'])])

    @staticmethod
    def _check_claim(path, now, claim):
        if claim is not None and (type(claim) is not int or path['claim'] != claim
                                  or now >= path['retry_at']):
            raise Conflict('stale_rescue_probe')

    def observe(self, node_id, generation, path_id, *, authenticated_node,
                capabilities=(), ttl=30, latency_ms=None, throughput_bps=None, claim=None, revision=None):
        """After local transport verification. A ping alone has no capabilities."""
        if authenticated_node != node_id:
            self.failed(node_id, generation, path_id, claim=claim, revision=revision)
            raise PermissionError('rescue_peer_identity_mismatch')
        if not isinstance(capabilities, (list, tuple, set, frozenset)):
            raise ValueError('invalid_rescue_path_capabilities')
        capabilities = sorted(set(_alias(cap) for cap in capabilities))
        if latency_ms is not None:
            _number(latency_ms)
        if throughput_bps is not None:
            _number(throughput_bps, positive=True)
        with self._state(node_id, generation, write=True) as (record, now):
            path = self._path(record, path_id)
            self._check_claim(path, now, claim)
            if revision is not None and path['revision'] != revision:
                raise Conflict('rescue_path_changed')
            if not _live(path, now):
                path['proofs'].clear()
            path.update(seen_at=now, deadline=now + _number(ttl, positive=True),
                        retry_at=now + ttl / 2, failures=0, successes=path['successes'] + 1,
                        attempts=path['attempts'] + 1, revision=path['revision'] + 1, claim=None,
                        latency_ms=latency_ms, throughput_bps=throughput_bps, capabilities=capabilities,
                        proofs={k: v for k, v in path['proofs'].items() if k in capabilities})
            return _view(path, now)

    def failed(self, node_id, generation, path_id, *, claim=None, revision=None):
        """Count failures for backoff without extending the all-path loss window."""
        with self._state(node_id, generation, write=True) as (record, now):
            path = self._path(record, path_id)
            self._check_claim(path, now, claim)
            if revision is not None and path['revision'] != revision:
                raise Conflict('rescue_path_changed')
            failures = path['failures'] + 1
            jitter = int(digest([node_id, generation, path_id, failures])[:4], 16) % 1000 / 1000
            if path['deadline'] is not None:
                path['deadline'] = min(now, path['deadline'])
            path.update(failures=failures, attempts=path['attempts'] + 1, claim=None,
                        revision=path['revision'] + 1, capabilities=[], proofs={},
                        retry_at=now + 2 ** min(8, failures) + jitter)
            return _view(path, now)

    def claim_probe(self, node_id, generation, *, allowed_paths=None, returned_path=None):
        """Atomically reserve one due probe. A crash leaves a bounded retry delay."""
        with self._state(node_id, generation, write=True) as (record, now):
            mode, _, until = _recovery(record, now)
            if mode == 'undiscovered' or (mode == 'passive' and returned_path is None):
                return None
            # A trusted notice that the original peer returned permits one
            # bound status probe. It never restarts the lost-contact window.
            if returned_path is not None:
                _alias(returned_path)
                until = None
            due = [p for p in record['paths'].values()
                   if not p['released_to'] and p['retry_at'] <= now
                   and (returned_path is None or p['path_id'] == returned_path)
                   and (allowed_paths is None or p['path_id'] in allowed_paths)]
            if not due:
                return None
            path = min(due, key=lambda p: (p['retry_at'], p['path_id']))
            path['revision'] += 1
            path['claim'] = path['revision']
            path['retry_at'] = min(now + 30, until) if until is not None else now + 30
            return dict(_view(path, now), claim=path['claim'])

    def probe_once(self, node_id, generation, probe, *, allowed_paths=None, returned_path=None):
        """Supervisor tick. Resolve only approved aliases in probe(path); never dispatch tasks."""
        path = self.claim_probe(node_id, generation, allowed_paths=allowed_paths, returned_path=returned_path)
        if path is None:
            return None
        path_id, claim = path['path_id'], path['claim']
        try:
            observation = probe(path)
        except (OSError, ValueError):
            # Includes transport verification failures from near_link.exchange.
            return self.failed(node_id, generation, path_id, claim=claim)
        if (not isinstance(observation, dict) or 'authenticated_node' not in observation
                or set(observation) - {'authenticated_node', 'capabilities', 'ttl', 'latency_ms', 'throughput_bps'}):
            self.failed(node_id, generation, path_id, claim=claim)
            raise ValueError('invalid_rescue_probe')
        return self.observe(node_id, generation, path_id, claim=claim, **observation)

    def check_binding(self, node_id, generation, view, stamp):
        """Fence a stale selection after loading private config, before transport I/O."""
        with self._state(node_id, generation) as (record, now):
            path = self._path(record, view['path_id'])
            if not stamp or path.get('binding') != stamp or path['revision'] != view['revision']:
                raise Conflict('rescue_path_binding_changed')
            if 'claim' in view:
                self._check_claim(path, now, view['claim'])
            elif not _live(path, now) or 'device.query' not in path['capabilities']:
                raise PermissionError('rescue_capability_not_verified_on_path')

    def require(self, db, node_id, generation, path_id, capability):
        """For the caller's transaction that reserves an operation after its grant check."""
        with self._state(node_id, generation, db=db) as (record, now):
            path = self._path(record, path_id)
            if not _live(path, now) or _alias(capability) not in path['capabilities']:
                raise PermissionError('rescue_capability_not_verified_on_path')
            return _view(path, now)

    def select(self, node_id, generation, capability, *, db=None, bytes_to_send=0, allowed_paths=None,
               explain=False):
        """Prefer measured time for this payload, weighted by observed success rate."""
        _alias(capability)
        if type(bytes_to_send) is not int or not 0 <= bytes_to_send <= 2**63 - 1:
            raise ValueError('invalid_rescue_payload_size')

        def rank(path):
            latency, rate = path['latency_ms'], path['throughput_bps']
            cost = latency if latency is not None else math.inf
            if measured:
                cost += bytes_to_send * 8000 / rate if rate else math.inf
            return cost / path['stability'], -path['stability'], -path['seen_at'], path['path_id']

        with self._state(node_id, generation, db=db) as (record, now):
            eligible = [_view(p, now) for p in record['paths'].values()
                        if _live(p, now) and capability in p['capabilities']
                        and (allowed_paths is None or p['path_id'] in allowed_paths)]
            # A cold start has no transfer rate yet. Ranking every route at
            # infinity would accidentally prefer the most recent probe.
            measured = bool(bytes_to_send and any(p['throughput_bps'] and p['latency_ms'] is not None
                                                 for p in eligible))
            selected = min(eligible, key=rank, default=None)
            if explain and selected:
                reason = 'measured_transfer' if measured else 'measured_latency'
                selected['selection_reason'] = reason if len(eligible) > 1 else 'verified_path'
            return selected

    def record_receipt(self, node_id, generation, path_id, capability, operation_id, receipt, *,
                       revision=None, db=None):
        """Trusted adapter: call only for work actually performed on this path, never a status read."""
        proof = _receipt_digest(node_id, path_id, capability, operation_id, receipt)
        if capability == 'file.read' and receipt['generation'] != generation:
            raise ValueError('rescue_file_receipt_mismatch')
        with self._state(node_id, generation, write=True, db=db) as (record, now):
            path = self._path(record, path_id)
            if not _live(path, now) or _alias(capability) not in path['capabilities']:
                raise PermissionError('rescue_capability_not_verified_on_path')
            if revision is not None and revision != path['revision']:
                raise Conflict('rescue_path_changed')
            for other in record['paths'].values():
                previous = other['proofs'].get(capability)
                if previous and previous['operation_id'] == operation_id:
                    if other != path or previous['sha256'] != proof:
                        raise Conflict('rescue_operation_receipt_changed')
                    return
            path['proofs'][capability] = dict(operation_id=operation_id, sha256=proof)

    def release(self, node_id, generation, path_id, replacement, capability, operation_id, *, read_receipt):
        """Retire one path after independent operation + matching status-only readback.

        The adapter performs the read outside the SQLite writer transaction.
        Returning a release record does not physically disconnect a device.
        """
        if path_id == replacement:
            raise ValueError('independent_rescue_path_required')

        def check(record, now):
            old, new = self._path(record, path_id), self._path(record, replacement)
            if not _live(old, now) or _alias(capability) not in old['capabilities']:
                raise Conflict('rescue_original_capability_unconfirmed')
            proof = new['proofs'].get(capability)
            if not _live(new, now) or not proof or proof['operation_id'] != operation_id:
                raise Conflict('rescue_replacement_not_verified')
            return old, new, proof

        with self._state(node_id, generation) as (record, now):
            old, new, proof = check(record, now)
            versions = (old['revision'], new['revision'])
            selected = _view(new, now)
        result = read_receipt(selected, capability, operation_id)
        sha256 = _receipt_digest(node_id, replacement, capability, operation_id, result)
        with self._state(node_id, generation, write=True) as (record, now):
            old, new, current = check(record, now)
            if (versions != (old['revision'], new['revision']) or current != proof
                    or sha256 != proof['sha256']):
                raise Conflict('rescue_replacement_changed')
            old.update(released_to=replacement, claim=None, retry_at=None, revision=old['revision'] + 1)
            return _view(old, now)

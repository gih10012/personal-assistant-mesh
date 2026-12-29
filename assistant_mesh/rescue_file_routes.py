"""Authorized read paths for one exact manifest. No discovery or user-supplied URLs."""
import hashlib
from http.client import HTTPException
import ipaddress
import time
from urllib.error import HTTPError

from .networking import digest, identifier
from .rescue_file_rpc import CHUNK, ControlSource, manifest
from .rescue_paths import KINDS
from .store import Conflict


def path_prefix(spec):
    return 'file-' + digest([spec['file_id'], spec['verification_id']])[:20] + '-'


def installed_source(route, spec, op, guard):
    if not isinstance(route, dict) or not isinstance(route.get('kind'), str) or route['kind'] not in KINDS:
        raise ValueError('invalid_rescue_file_route')
    if set(route) == {'kind', 'control'}:
        return ControlSource(route['control'], spec, op, guard)
    if set(route) == {'kind', 'sftp'} and route['kind'] == 'ssh':
        from .rescue_sftp import SFTPSource
        return SFTPSource(route['sftp'], spec, op, guard)
    raise ValueError('invalid_rescue_file_route')


def _destination(endpoint):
    # Compare transport aliases without DNS or network access. A distinct
    # endpoint still does not prove a physically independent cable or radio.
    host, port = endpoint
    host = host.rstrip('.').lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host, port
    address = getattr(address, 'ipv4_mapped', None) or address
    return ('localhost' if address.is_loopback else str(address)), port


def installed_file_paths(config, member, capability):
    """Current opaque IDs only. Source construction is local and sends no probe."""
    try:
        node = member['node_id']
        policy = config['rescue_files'][node][capability['action']]
        spec = manifest(policy['manifest'])
        if (capability['capability_id'] != 'file.read' or spec['node_id'] != node
                or set(policy) != {'manifest', 'directory', 'routes'}
                or spec['generation'] != member['generation'] or spec['device_id'] != member['device_id']
                or spec['file_id'] != capability['action'] or spec['verification_id'] != capability['operation_id']
                or spec['authority_id'] != config['node_id'] or spec['mesh_id'] != config['rescue']['mesh_id']):
            return set()
        routes = FileRoutes(None, policy['routes'], spec, None, None)
        try:
            return set(routes.sources)
        finally:
            routes.close()
    except (AttributeError, Conflict, ImportError, KeyError, OSError, TypeError, ValueError):
        return set()


class FileRoutes:
    def __init__(self, paths, routes, spec, op, check, *, only_path=None):
        self.paths, self.node, self.gen = paths, spec['node_id'], spec['generation']
        self.sources, self.tried, self.active = {}, set(), None
        self.kinds = {}
        if not isinstance(routes, dict) or not 1 <= len(routes) <= 8:
            raise ValueError('rescue_file_routes_required')
        endpoints = set()
        for name, route in routes.items():
            source = installed_source(route, spec, op, lambda: check(self.active))
            path_id = path_prefix(spec) + digest([spec, identifier(name), route, source.stamp])
            endpoint = _destination(source.endpoint)
            if endpoint in endpoints:
                raise Conflict('rescue_duplicate_file_endpoint')
            endpoints.add(endpoint)
            self.sources[path_id] = source
            self.kinds[path_id] = route['kind']
        if only_path is not None and only_path not in self.sources:
            raise PermissionError('rescue_file_path_not_installed')
        self.allowed = {only_path} if only_path is not None else set(self.sources)

    def close(self):
        for source in self.sources.values():
            source.close()

    def _read(self, path_id, offset, count):
        try:
            data = self.sources[path_id].read(offset, count)
        except HTTPError as exc:
            if 400 <= exc.code < 500:
                raise PermissionError('rescue_file_source_denied') from None
            raise
        if not isinstance(data, bytes) or len(data) != count:
            raise ValueError('rescue_file_short_read')
        return data

    def probe(self):
        """Revalidate installed sources; a disk query can never certify file access."""
        self.active = None
        current = self.paths.status(self.node, self.gen)['paths']
        for key in self.sources:
            if key not in self.allowed or key in self.tried:
                continue
            old = next((p for p in current if p['path_id'] == key), None)
            if old and old['released_to']:
                continue
            path = self.paths.discover(self.node, self.gen, key, self.kinds[key])
            started = time.monotonic()
            try:
                self._read(key, 0, 0)
            except (PermissionError, ValueError):
                self.paths.failed(self.node, self.gen, key, revision=path['revision'])
                raise
            except (OSError, HTTPException):
                self.paths.failed(self.node, self.gen, key, revision=path['revision'])
                self.tried.add(key)
                continue
            self.paths.observe(self.node, self.gen, key, authenticated_node=self.node,
                               capabilities=['file.read'], latency_ms=(time.monotonic() - started) * 1000,
                               throughput_bps=path['throughput_bps'] if path['authenticated'] else None,
                               revision=path['revision'])

    def select(self, remaining):
        path = self.paths.select(self.node, self.gen, 'file.read', bytes_to_send=remaining, explain=True,
                                 allowed_paths=self.allowed - self.tried)
        self.active = path['path_id'] if path else None
        return path

    def read(self, offset, count, remaining):
        refreshed = False
        while True:
            path = self.select(remaining)
            if not path:
                # A long transfer may outlive the standby's original probe.
                # One status-only round can qualify it again. Never retry a
                # path that already failed during this fetch or resume.
                if not refreshed and self.allowed - self.tried:
                    refreshed = True
                    self.probe()
                    continue
                return None
            key = path['path_id']
            start = time.monotonic()
            try:
                data = self._read(key, offset, count)
            except (PermissionError, ValueError):
                self.paths.failed(self.node, self.gen, key, revision=path['revision'])
                raise
            except (OSError, HTTPException):
                self.paths.failed(self.node, self.gen, key, revision=path['revision'])
                self.tried.add(key)
                self.active = None
                continue
            elapsed = max(0.000001, time.monotonic() - start)
            rate = count * 8 / elapsed
            if path['throughput_bps']:
                # Smooth one short tail chunk or transient delay without
                # discarding current measurements for the next selection.
                rate = 0.75 * path['throughput_bps'] + 0.25 * rate
            observed = self.paths.observe(self.node, self.gen, key, authenticated_node=self.node,
                                          capabilities=['file.read'], latency_ms=path['latency_ms'],
                                          throughput_bps=rate, revision=path['revision'])
            return data, dict(observed, selection_reason=path['selection_reason'])

    def verify_replacement(self, path_id, spec):
        """A separate bounded pass on exactly one route, without touching the inbox."""
        self.active = path_id
        measured = hashlib.sha256()
        for offset in range(0, spec['size'], CHUNK):
            measured.update(self._read(path_id, offset, min(CHUNK, spec['size'] - offset)))
        if measured.hexdigest() != spec['sha256']:
            raise Conflict('rescue_file_replacement_changed')

"""Authorized read paths for one exact manifest. No discovery or user-supplied URLs."""
from http.client import HTTPException
import time
from urllib.error import HTTPError

from .networking import digest, identifier
from .rescue_file_rpc import ControlSource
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


class FileRoutes:
    def __init__(self, paths, routes, spec, op, check):
        self.paths, self.node, self.gen = paths, spec['node_id'], spec['generation']
        self.sources, self.tried, self.active = {}, set(), None
        self.kinds = {}
        if not isinstance(routes, dict) or not 1 <= len(routes) <= 8:
            raise ValueError('rescue_file_routes_required')
        endpoints = set()
        for name, route in routes.items():
            source = installed_source(route, spec, op, lambda: check(self.active))
            path_id = path_prefix(spec) + digest([spec, identifier(name), route, source.stamp])
            if source.endpoint in endpoints:
                raise Conflict('rescue_duplicate_file_endpoint')
            endpoints.add(source.endpoint)
            self.sources[path_id] = source
            self.kinds[path_id] = route['kind']

    def close(self):
        for source in self.sources.values():
            source.close()

    def _read(self, path_id, offset, count):
        try:
            return self.sources[path_id].read(offset, count)
        except HTTPError as exc:
            if 400 <= exc.code < 500:
                raise PermissionError('rescue_file_source_denied') from None
            raise

    def probe(self):
        """Revalidate installed sources; a disk query can never certify file access."""
        for key in self.sources:
            current = self.paths.status(self.node, self.gen)['paths']
            old = next((p for p in current if p['path_id'] == key), None)
            if old and old['released_to']:
                continue
            self.paths.discover(self.node, self.gen, key, self.kinds[key])
            started = time.monotonic()
            try:
                if self._read(key, 0, 0) != b'':
                    raise ValueError('invalid_rescue_file_probe')
            except PermissionError:
                raise
            except (OSError, HTTPException):
                self.paths.failed(self.node, self.gen, key)
                self.tried.add(key)
                continue
            self.paths.observe(self.node, self.gen, key, authenticated_node=self.node,
                               capabilities=['file.read'], latency_ms=(time.monotonic() - started) * 1000,
                               throughput_bps=old['throughput_bps'] if old else None)

    def select(self, remaining):
        path = self.paths.select(self.node, self.gen, 'file.read', bytes_to_send=remaining,
                                 allowed_paths=set(self.sources) - self.tried)
        self.active = path['path_id'] if path else None
        return path

    def read(self, offset, count, remaining):
        while True:
            path = self.select(remaining)
            if not path:
                return None
            key = path['path_id']
            start = time.monotonic()
            try:
                data = self._read(key, offset, count)
            except PermissionError:
                raise
            except (OSError, HTTPException):
                self.paths.failed(self.node, self.gen, key, revision=path['revision'])
                self.tried.add(key)
                self.active = None
                continue
            if not isinstance(data, bytes) or len(data) != count:
                raise ValueError('rescue_file_short_read')
            elapsed = max(0.000001, time.monotonic() - start)
            self.paths.observe(self.node, self.gen, key, authenticated_node=self.node,
                               capabilities=['file.read'], latency_ms=path['latency_ms'],
                               throughput_bps=count * 8 / elapsed)
            return data, key

"""Authenticated additive dispatch wrapper; no server/core replacement."""
from urllib.parse import urlsplit

from .business_journal import Journal, MAX_BYTES


PREFIX = '/v1/business-replica/'


def attach(api, config):
    existing = getattr(api, '_business_journal', None)
    if existing is not None:
        if existing.config != Journal(api.store, config).config:
            raise ValueError('business_replication_attachment_changed')
        return existing
    journal = Journal(api.store, config)
    journal.install()
    previous = api.dispatch

    def dispatch(method, path, payload, peer):
        parsed = urlsplit(path)
        if not parsed.path.startswith(PREFIX):
            if peer.get('role') == 'replica_reader':
                raise PermissionError('business_replication_reader_route_not_authorized')
            return previous(method, path, payload, peer)
        permitted = (peer.get('role') == 'operator' or
            (peer.get('role') in ('worker', 'agent_peer', 'replica_reader') and peer.get('node')
             and 'business.replica.read' in peer.get('capabilities', [])))
        if not permitted or method != 'POST' or parsed.query or parsed.fragment or not isinstance(payload, dict):
            raise PermissionError('business_replication_read_not_authorized')
        owner = (peer.get('role'), peer.get('node'))
        action = parsed.path[len(PREFIX):]
        if action == 'status' and not payload:
            return journal.status()
        if action == 'configure-retention':
            if peer.get('role') != 'operator':
                raise PermissionError('business_replication_retention_not_authorized')
            if {'required_peers'} <= set(payload) <= {'required_peers', 'keep_events', 'batch'}:
                return journal.configure_retention(payload['required_peers'],
                    payload.get('keep_events', 1000), payload.get('batch', 200))
            raise ValueError('business_replication_request_invalid')
        if action == 'ack':
            if peer.get('role') != 'replica_reader' or not peer.get('node'):
                raise PermissionError('business_replication_ack_not_authorized')
            # No caller-selected peer: the narrow authenticated credential owns
            # only its own progress assertion, never retention configuration.
            return journal.acknowledge(peer['node'], payload)
        if action in ('refresh', 'suspend') and not payload:
            if peer.get('role') != 'operator':
                raise PermissionError('business_replication_refresh_not_authorized')
            return journal.refresh() if action == 'refresh' else journal.suspend()
        if action == 'refresh-empty-tables':
            if peer.get('role') != 'operator':
                raise PermissionError('business_replication_refresh_not_authorized')
            if set(payload) == {'prior'}:
                return journal.refresh_empty_tables(payload['prior'])
            raise ValueError('business_replication_request_invalid')
        if action == 'empty-table-upgrade' and set(payload) == {'prior'}:
            return journal.empty_table_upgrade(payload['prior'])
        if action == 'export' and {'after', 'incarnation', 'generation'} <= set(payload) <= {'after', 'incarnation', 'generation', 'limit', 'max_bytes'}:
            return journal.export(payload['after'], payload['incarnation'], payload['generation'],
                                  payload.get('limit', 100), payload.get('max_bytes', MAX_BYTES))
        if action == 'snapshot':
            verb = payload.get('action')
            if verb == 'begin' and {'action'} <= set(payload) <= {'action', 'blob_mode'}:
                return journal.snapshot_begin(owner, payload.get('blob_mode', 'inline'))
            if verb == 'page' and {'action', 'snapshot_id', 'after'} <= set(payload) <= {'action', 'snapshot_id', 'after', 'limit', 'max_bytes'}:
                return journal.snapshot_page(owner, payload['snapshot_id'], payload['after'],
                    payload.get('limit', 100), payload.get('max_bytes', MAX_BYTES))
            if verb == 'end' and set(payload) == {'action', 'snapshot_id'}:
                return journal.snapshot_end(owner, payload['snapshot_id'])
            if verb == 'blob' and set(payload) == {'action', 'snapshot_id', 'sha256'}:
                return journal.snapshot_blob(owner, payload['snapshot_id'], payload['sha256'])
        raise ValueError('business_replication_request_invalid')

    api.dispatch = dispatch
    api._business_journal = journal
    return journal

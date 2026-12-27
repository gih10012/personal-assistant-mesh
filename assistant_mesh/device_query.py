"""Read-only device commands on the authenticated target, without a task."""
import asyncio
from functools import partial
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.error import HTTPError

from .config import private_json


ROUTE = '/v1/mesh/device-query'
FORMAT = 'amita-device-query/1'
QUERIES = frozenset(('disk', 'battery'))
OPERATION_ID = re.compile(r'[0-9a-f]{32}')


def disk_usage():
    output = subprocess.check_output(['/usr/bin/df', '-B1', '--output=size,used,avail', '--', str(Path.home())],
        env=dict(os.environ, LC_ALL='C'), timeout=3, stderr=subprocess.DEVNULL, text=True)
    if len(output) > 4096:
        raise ValueError('device_disk_response_invalid')
    rows = output.splitlines()
    if len(rows) != 2:
        raise ValueError('device_disk_response_invalid')
    columns = rows[-1].split()
    if len(columns) != 3:
        raise ValueError('device_disk_response_invalid')
    total, used, available = map(int, columns)
    if min(total, used, available) < 0 or used > total or available > total:
        raise ValueError('device_disk_response_invalid')
    return {'filesystem': 'home', 'total_bytes': total, 'used_bytes': used, 'available_bytes': available}


def batteries():
    result = []
    for path in sorted(Path('/sys/class/power_supply').glob('*')):
        try:
            if (path / 'type').read_text().strip() != 'Battery':
                continue
            present = path / 'present'
            if present.exists() and present.read_text().strip() == '0':
                continue
        except OSError:
            continue
        try:
            capacity = int((path / 'capacity').read_text())
        except (OSError, ValueError):
            capacity = -1
        try:
            status = (path / 'status').read_text().strip()
        except OSError:
            status = 'Unknown'
        result.append({'percent': capacity if 0 <= capacity <= 100 else None,
                       'state': status if status in ('Full', 'Charging', 'Discharging', 'Not charging') else 'Unknown'})
    return {'batteries': result}


def inspect_device(node_id, payload, peer):
    if ((peer.get('role') != 'operator' and not _query_peer(peer))
            or not isinstance(node_id, str) or not node_id):
        raise PermissionError('device_query_owner_capability_required')
    if (not isinstance(payload, dict) or set(payload) != {'query'}
            or not isinstance(payload['query'], str) or payload['query'] not in QUERIES):
        raise ValueError('device_query_expected_disk_or_battery')
    query = payload['query']
    try:
        value = disk_usage() if query == 'disk' else batteries()
    except (OSError, ValueError, subprocess.SubprocessError):
        raise ValueError('device_query_unavailable') from None
    return {'format': FORMAT, 'node_id': node_id, 'query': query, 'sampled_at': time.time(), 'value': value}


def _query_peer(peer):
    caps = peer.get('capabilities', [])
    return (peer.get('role') in ('worker', 'agent_peer') and peer.get('node')
            and isinstance(caps, list) and 'device.query' in caps)


def query_request(source, target, operation_id, query, status_only):
    return {'source_node_id': source, 'target_node_id': target, 'operation_id': operation_id,
            'query': query, 'status_only': status_only}


def query_receipt(request, state, sample=None):
    return {'format': FORMAT, 'node_id': request['target_node_id'],
            'source_node_id': request['source_node_id'], 'operation_id': request['operation_id'],
            'query': request['query'], 'state': state, 'sample': sample}


def device_query_rpc(network, request, peer):
    if set(request) == {'query'}:
        return inspect_device(network.node_id, request, peer)
    if (not _query_peer(peer) or request.get('source_node_id') != peer['node']
            or request.get('target_node_id') != network.node_id):
        raise PermissionError('device_query_peer_binding_required')
    if (set(request) != {'source_node_id', 'target_node_id', 'operation_id', 'query', 'status_only'}
            or not isinstance(request['operation_id'], str) or not OPERATION_ID.fullmatch(request['operation_id'])
            or not isinstance(request['query'], str) or request['query'] not in QUERIES
            or type(request['status_only']) is not bool):
        raise ValueError('invalid_device_query_operation')
    source, key, query = peer['node'], request['operation_id'], request['query']
    record = network.device_query_execution(source, key, query, reserve=not request['status_only'])
    if record['new']:
        sample = inspect_device(network.node_id, {'query': query}, peer)
        record = network.finish_device_query(source, key, sample)
    return query_receipt(request, record['state'], record.get('result'))


def near_query_handler(identity, path):
    """Build the narrow bridge from pinned sources to this node's original API."""
    from .worker import Client

    peers = private_json(path)
    if not isinstance(peers, dict) or not peers or set(peers) - set(identity.peers):
        raise ValueError('device_query_near_requires_registered_peers')
    clients = {}
    for peer, config_path in peers.items():
        if not isinstance(config_path, str) or not Path(config_path).is_absolute():
            raise ValueError('device_query_requires_absolute_client_config')
        client = Client(private_json(config_path))
        if (client.parsed_url.scheme != 'http'
                or client.parsed_url.hostname not in ('127.0.0.1', '::1')):
            raise ValueError('device_query_bridge_requires_numeric_loopback')
        clients[peer] = client

    async def query(peer, operation_id, name, status_only):
        client = clients.get(peer)
        if client is None:
            return None
        request = query_request(peer, identity.node_id, operation_id, name, status_only)
        try:
            return await asyncio.get_running_loop().run_in_executor(
                None, partial(client.request, ROUTE, request, timeout=4),
            )
        except HTTPError as error:
            if error.code in (401, 403, 409):
                return query_receipt(request, 'rejected')
            raise

    return query


def transmit_query(request, link, endpoint, *, timeout=15, check_binding=None):
    """One authenticated exchange through an owner-installed binding. No retries."""
    from .worker import Client
    if link not in ('near', 'control'):
        raise ValueError('device_query_link_not_configured')
    source, peer = request['source_node_id'], request['target_node_id']
    operation_id, query = request['operation_id'], request['query']
    status_only = request['status_only']
    if link == 'control':
        if not isinstance(endpoint, str) or not Path(endpoint).is_absolute():
            raise ValueError('device_query_requires_absolute_client_config')
        config = private_json(endpoint)
        if not isinstance(config, dict) or not isinstance(config.get('control_url'), str):
            raise ValueError('invalid_control_device_query_binding')
        client = Client(config)
        if check_binding is not None:
            check_binding(config)
        output = client.request(ROUTE, request, timeout=timeout)
    else:
        from .near_link import DEFAULT_PORT, NearIdentity, exchange
        if (not isinstance(endpoint, dict) or not {'config', 'address'} <= set(endpoint)
                or set(endpoint) - {'config', 'address', 'port'}
                or not isinstance(endpoint['config'], str) or not Path(endpoint['config']).is_absolute()
                or not isinstance(endpoint['address'], str)):
            raise ValueError('invalid_near_device_query_binding')
        identity = NearIdentity.load(endpoint['config'])
        if identity.node_id != source:
            raise ValueError('device_query_near_source_mismatch')
        if check_binding is not None:
            check_binding(identity)
        receipt = asyncio.run(exchange(
            identity, endpoint['address'], peer, port=endpoint.get('port', DEFAULT_PORT),
            request_id=operation_id, device_query=query, status_only=status_only,
        ))
        output = (receipt['result'] if receipt['status'] == 'device_query'
                  else query_receipt(request, 'unhandled'))
    state, sample = output['state'], output['sample']
    if (state not in ('finished', 'missing', 'unknown', 'unhandled', 'rejected')
            or output != query_receipt(request, state, sample)
            or (state == 'finished' and (
                not isinstance(sample, dict) or sample.get('format') != FORMAT
                or sample.get('node_id') != peer or sample.get('query') != query
                or not isinstance(sample.get('value'), dict)
                or type(sample.get('sampled_at')) not in (int, float)
                or not 0 <= sample['sampled_at'] <= 2**53 - 1))
            or (state != 'finished' and sample is not None)):
        raise ValueError('device_query_original_target_unconfirmed')
    return output

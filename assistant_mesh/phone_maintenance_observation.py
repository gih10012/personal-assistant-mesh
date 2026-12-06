"""Retain the latest authenticated report from the enrolled phone's scheduler."""

import re

from .ingress import _identifier
from .store import Conflict


ACTION = 'mesh_phone_maintenance_observe'
ROUTE = '/v1/phone/maintenance/observation'
FORMAT = 'amita-phone-maintenance-observation/1'
PREFIX = 'amita.phone.maintenance.observation:'
OUTCOMES = frozenset(('check_finished', 'pending_foreground', 'unconfirmed_old_data_retained',
                      'original_results_confirmed', 'queued_chat_confirmed',
                      'workspace_original_receipt_confirmed', 'workspace_original_outcome_unconfirmed'))
FIELDS = {'session_id', 'run_id', 'started_at_ms', 'finished_at_ms', 'native_version_code',
          'data_version', 'outcome'}
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


def report(service, node, value):
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise ValueError('phone_maintenance_observation_shape')
    if value['session_id'] != node['session_id']:
        raise PermissionError('phone_maintenance_original_session_required')
    if (not isinstance(value['run_id'], str) or UUID.fullmatch(value['run_id']) is None
            or not isinstance(value['outcome'], str) or value['outcome'] not in OUTCOMES
            or any(type(value[key]) is not int for key in ('started_at_ms', 'finished_at_ms',
                                                          'native_version_code', 'data_version'))):
        raise ValueError('phone_maintenance_observation_identity')
    if (not 0 <= value['finished_at_ms'] - value['started_at_ms'] <= 110000
            or not 0 < value['native_version_code'] <= 2147483647
            or not 0 <= value['data_version'] <= 2147483647):
        raise ValueError('phone_maintenance_observation_bounds')
    store = service.store
    with store.transaction() as db:
        key = PREFIX + node['node_id']
        old = store._meta(db, key)
        if old is not None and old['report']['run_id'] == value['run_id']:
            if old['report'] != value:
                raise Conflict('phone_maintenance_original_observation_changed')
            return old
        received = int(store.clock() * 1000)
        if not received - 3600000 <= value['finished_at_ms'] <= received + 300000:
            raise ValueError('phone_maintenance_observation_time')
        if old is not None and old['report']['finished_at_ms'] >= value['finished_at_ms']:
            raise Conflict('phone_maintenance_newer_observation_retained')
        receipt = dict(format=FORMAT, node_id=node['node_id'], report=value, observed_at_ms=received,
                       verification='authenticated_device_report', live=False)
        store._set(db, key, receipt)
        return receipt


def observe(service, value):
    if not isinstance(value, dict) or set(value) != {'node_id'}:
        raise ValueError('phone_maintenance_observation_lookup_shape')
    node_id = _identifier(value['node_id'], 'phone_node_id')
    if not any(node['node_id'] == node_id and 'phone:node' in node['scope']
               for node in service.installed['nodes']):
        raise PermissionError('phone_maintenance_observation_unknown_node')
    with service.store.transaction() as db:
        receipt = service.store._meta(db, PREFIX + node_id)
    return receipt if receipt is not None else dict(format=FORMAT, node_id=node_id, report=None, live=False)

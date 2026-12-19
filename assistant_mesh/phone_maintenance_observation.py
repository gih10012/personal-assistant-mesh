"""Authenticated scheduler diagnostics. Registration and start never renew presence."""

import re

from .ingress import _identifier
from .store import Conflict


ACTION = 'mesh_phone_maintenance_observe'
ROUTE = '/v1/phone/maintenance/observation'
FORMAT = 'amita-phone-maintenance-observation/1'
PREFIX = 'amita.phone.maintenance.observation:'
HISTORY = 'amita.phone.maintenance.history:'
OUTCOMES = frozenset(('check_finished', 'pending_foreground', 'unconfirmed_old_data_retained',
                      'original_results_confirmed', 'queued_chat_confirmed',
                      'workspace_original_receipt_confirmed', 'workspace_original_outcome_unconfirmed'))
FIELDS = {'session_id', 'run_id', 'started_at_ms', 'finished_at_ms', 'native_version_code',
          'data_version', 'outcome'}
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')
# Only these client builds encode parameter readback in a successful registration.
PARAMETER_READBACK_BUILDS = frozenset((1000021, 1000022))
PARAMETER_READBACK = {0: 'matched', -2: 'incomplete', -3: 'mismatch'}
PHASES = {
    'registration': {'registered', 'disabled', 'registration_unconfirmed'},
    'callback_start': {'started'},
    'callback_end': OUTCOMES | {'stopped', 'callback_failed'},
}


def _validate(node, value):
    if not isinstance(value, dict) or set(value) not in (FIELDS, FIELDS | {'phase', 'error_code'}):
        raise ValueError('phone_maintenance_observation_shape')
    if value['session_id'] != node['session_id']:
        raise PermissionError('phone_maintenance_original_session_required')
    phase = value.get('phase', 'callback_end')
    if (not isinstance(value['run_id'], str) or UUID.fullmatch(value['run_id']) is None
            or not isinstance(phase, str) or phase not in PHASES
            or not isinstance(value['outcome'], str) or value['outcome'] not in PHASES[phase]
            or 'phase' not in value and value['outcome'] not in OUTCOMES
            or type(value['started_at_ms']) is not int or type(value['native_version_code']) is not int
            or type(value.get('error_code', 0)) is not int):
        raise ValueError('phone_maintenance_observation_identity')
    start, end, data = value['started_at_ms'], value['finished_at_ms'], value['data_version']
    # A stop may arrive at the supervisor's 110s deadline. Allow its local
    # teardown timestamp within the system window, without extending execution.
    limit = 120000 if value['outcome'] in ('stopped', 'callback_failed') else 110000
    valid_end = end is None if phase == 'callback_start' else type(end) is int and 0 <= end - start <= limit
    valid_data = (type(data) is int and 0 <= data <= 2147483647) if value['outcome'] in OUTCOMES else data is None
    if (not 0 < value['native_version_code'] <= 2147483647 or not valid_data or not valid_end
            or not -2147483648 <= value.get('error_code', 0) <= 2147483647):
        raise ValueError('phone_maintenance_observation_bounds')
    return phase


def report(service, node, value):
    phase = _validate(node, value)
    store = service.store
    with store.transaction() as db:
        key = PREFIX + node['node_id']
        old = store._meta(db, key)
        history = store._meta(db, HISTORY + node['node_id'], [])
        for receipt in history + ([old] if old else []):
            prior = receipt['report']
            if prior['run_id'] != value['run_id']:
                continue
            prior_phase = prior.get('phase', 'callback_end')
            if prior_phase == phase:
                if prior != value:
                    raise Conflict('phone_maintenance_original_observation_changed')
                return receipt
            if ('registration' in (prior_phase, phase) or
                    any(prior[k] != value[k] for k in ('started_at_ms', 'native_version_code', 'session_id'))):
                raise Conflict('phone_maintenance_original_observation_changed')
        received = int(store.clock() * 1000)
        when = value['started_at_ms'] if phase == 'callback_start' else value['finished_at_ms']
        # New clients persist the exact payload for recovery across scheduler windows.
        age = 7 * 86400000 if 'phase' in value else 3600000
        if not received - age <= when <= received + 300000:
            raise ValueError('phone_maintenance_observation_time')
        receipt = dict(format=FORMAT, node_id=node['node_id'], report=value, observed_at_ms=received,
                       verification='authenticated_device_report', live=False)
        if phase == 'callback_end':
            if old is None or old['report']['finished_at_ms'] < when:
                store._set(db, key, receipt)
            elif 'phase' not in value:
                raise Conflict('phone_maintenance_newer_observation_retained')
        if 'phase' in value:
            # Retain recent original acknowledgements even when a delayed
            # upload cannot supersede the latest evidence for its phase.
            others = [row for row in history if row['report']['phase'] != phase]
            same = [row for row in history if row['report']['phase'] == phase]
            # Foreground registration must not age out a rare callback start.
            newest = sorted([receipt] + same, key=lambda row: row['report']['started_at_ms'], reverse=True)
            store._set(db, HISTORY + node['node_id'], others + newest[:32])
        return receipt


def observe(service, value):
    if not isinstance(value, dict) or set(value) != {'node_id'}:
        raise ValueError('phone_maintenance_observation_lookup_shape')
    node_id = _identifier(value['node_id'], 'phone_node_id')
    if not any(node['node_id'] == node_id and 'phone:node' in node['scope']
               for node in service.installed['nodes']):
        raise PermissionError('phone_maintenance_observation_unknown_node')
    with service.store.transaction() as db:
        result = service.store._meta(db, PREFIX + node_id, dict(format=FORMAT, node_id=node_id, report=None, live=False))
        history = service.store._meta(db, HISTORY + node_id, [])
    for phase in ('registration', 'callback_start'):
        matches = [row for row in history if row['report']['phase'] == phase]
        if matches:
            latest = max(matches, key=lambda row: row['report']['started_at_ms'])
            report = latest['report']
            if (phase == 'registration' and report['outcome'] == 'registered'
                    and report['native_version_code'] in PARAMETER_READBACK_BUILDS
                    and report.get('error_code') in PARAMETER_READBACK):
                latest = dict(latest, parameters_status=PARAMETER_READBACK[report['error_code']])
            result[phase] = latest
    return result

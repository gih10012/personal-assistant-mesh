"""Start a private recovery authority from the last observed business state."""

import argparse
import contextlib
import fcntl
import json
from pathlib import Path
import re
import sqlite3
import tempfile

from .business_journal import canonical, digest
from .business_recovery import _publish, _validate_destination
from .business_recovery_read import ObservedLedger
from .business_writer_activation import _retain_attempts
from .config import private_json
from . import server


_MARKER = 'amita_disaster_recovery'
_FORMAT = 'amita-business-disaster-recovery/1'


def _project_scope(scope, context):
    """Keep recovered sessions in the current recovery namespace."""
    project = context.get('project_id')
    if project is None:
        return scope
    if (not isinstance(project, str) or not project.strip() or len(project.encode()) > 256
            or any(ord(c) < 32 for c in project)):
        raise ValueError('invalid_recovery_project_id')
    origin = context.get('origin')
    # Entrance-generated labels cannot join an operator's project thread.
    source = ('entrance' if isinstance(origin, dict)
              and origin.get('kind') == 'entrance-handoff' else 'operator')
    return scope + ':project:' + digest([source, project])


def _bound_context(db, scope, task_id, context):
    prior = db.execute('SELECT scope FROM tasks WHERE id=?', (task_id,)).fetchone()
    # Keep legacy requests pinned to their original scope. The Store still
    # compares every content field on duplicate task IDs.
    selected = scope if prior and prior[0] == scope else _project_scope(scope, context)
    return dict(context, session_scope=selected, memory_scope=selected)


def _leader_tasks(db, scope):
    prefix = scope + ':project:'
    rows = db.execute('SELECT id,scope,context FROM tasks WHERE scope=? OR substr(scope,1,?)=?',
                      (scope, len(prefix), prefix))
    ids = []
    for identity, saved_scope, raw in rows:
        if saved_scope == scope:
            ids.append(identity)
            continue
        try:
            context = json.loads(raw)
            if (isinstance(context, dict) and saved_scope == context.get('session_scope')
                    == context.get('memory_scope') == _project_scope(scope, context)):
                ids.append(identity)
        except (ValueError, TypeError):
            continue
    return ids


def _position(receipt):
    position = receipt.get('observed_checkpoint', {})
    if (receipt.get('format') != 'amita-business-observed-recovery/1'
            or receipt.get('source_seal_verified') is not False
            or receipt.get('execution_authorized') is not False
            or type(position.get('observed_journal_head')) is not int
            or type(position.get('generation')) is not int):
        raise ValueError('observed_disaster_recovery_receipt_required')
    return position


def prepare(source, receipt, destination, operation_id):
    if not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', operation_id):
        raise ValueError('invalid_disaster_recovery_operation')
    position = _position(receipt)
    destination = Path(destination).absolute()
    _validate_destination(destination)
    snapshot = ObservedLedger(source)
    with tempfile.TemporaryDirectory(prefix='.amita-disaster-recovery-', dir=destination.parent) as directory:
        stage = Path(directory) / 'prepared.sqlite3'
        with snapshot.transaction() as original, contextlib.closing(sqlite3.connect(stage)) as db:
            original.backup(db)
            db.row_factory = sqlite3.Row
            with db:
                db.execute('PRAGMA synchronous=FULL')
                db.execute('BEGIN IMMEDIATE')
                old_leader = dict(db.execute('SELECT * FROM leader WHERE singleton=1').fetchone())
                held = _retain_attempts(db, operation_id)
                ambiguous = 0
                for table, column in (('outbox', 'status'), ('steering', 'state')):
                    ambiguous += db.execute(
                        "UPDATE " + table + " SET " + column + "='unknown' WHERE " + column + "='submitting'"
                    ).rowcount
                db.execute('UPDATE leader SET node=NULL, deadline=0, epoch=epoch+1 WHERE singleton=1')
                db.execute('UPDATE nodes SET seen=0')
                record = dict(format=_FORMAT, operation_id=operation_id, observed_checkpoint=position,
                              snapshot_receipt_sha256=digest(receipt), recorded_leader=old_leader,
                              original_attempts_held=held, submitting_marked_unknown=ambiguous)
                db.execute('INSERT INTO meta(key,value) VALUES(?,?)', (_MARKER, canonical(record)))
        _publish(stage, destination, 0o600)
    return record


def prepare_claw(path, options, recovery_scope):
    """Seed one original iLink subscription once, without replaying pending sends."""
    from .channel import ILink
    from .entrance import entrance_store_class
    from .store import Store

    if set(options) != {'account_file', 'cursor_snapshot'}:
        raise ValueError('disaster_recovery_claw_binding_invalid')
    transport = ILink(options['account_file'])
    snapshot = ObservedLedger(options['cursor_snapshot'])
    with snapshot.transaction() as old, contextlib.closing(sqlite3.connect(path)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        policy = Store._meta(db, 'entrance_owner_policy')
        if Store._meta(db, 'cursor') is None:
            # Compare the preserved owner and Bot identity before consuming any
            # updates. Only the original cursor/context seed the new producer.
            records = [json.loads(row[0]) for row in db.execute('SELECT body FROM inbox')]
            if not records or not all(record.get('from_user_id') == transport.account['ilink_user_id']
                    and record.get('to_user_id') == transport.account['ilink_bot_id'] for record in records):
                raise ValueError('disaster_recovery_claw_original_identity_conflict')
            if db.execute("SELECT 1 FROM outbox WHERE delivery_route='channel' AND status='pending' LIMIT 1").fetchone():
                raise ValueError('disaster_recovery_claw_original_outbound_unsettled')
            cursor = Store._meta(old, 'cursor')
            if not isinstance(cursor, str):
                raise ValueError('disaster_recovery_claw_cursor_missing')
            Store._set(db, 'cursor', cursor)
            context = Store._meta(old, 'owner_context')
            if isinstance(context, dict) and context.get('token') and context.get('version'):
                Store._set(db, 'owner_context', context)
    policy = {key: policy[key] for key in ('owner_ref', 'conversation_id', 'agent_id')}
    class RecoveryEntrance(entrance_store_class(Store, policy)):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            from .phone_chat import PhoneChat
            self.recovered_phone_chat = PhoneChat(self)

        def _create_task_in_db(self, db, text, required=None, parent_id=None, task_id=None, context=None):
            origin = context.get('origin') if isinstance(context, dict) else None
            if (isinstance(origin, dict) and origin.get('kind') == 'entrance-handoff'
                    and origin.get('conversation_id') == policy['conversation_id']):
                context = _bound_context(db, recovery_scope, task_id, context)
            return super()._create_task_in_db(db, text, required, parent_id, task_id, context)

    return RecoveryEntrance


def run(config, operation_id):
    config = dict(config)
    claw = config.pop('claw', None)
    phone = config.pop('phone', None)
    replica = config.pop('business_replication', None)
    report_peer = config.pop('a2a_report_peer', None)
    if (config.get('notification_policy') != {'mode': 'private'}
            or set(config) - {'database', 'node_id', 'port', 'peers', 'notification_policy'}
            or not config.get('peers')
            or any(peer.get('role') not in ('operator', 'viewer', 'worker', 'replica_reader', 'agent_peer')
                   for peer in config['peers'])):
        raise ValueError('disaster_recovery_requires_private_operator_runtime')
    agent_peers = [peer for peer in config['peers'] if peer.get('role') == 'agent_peer']
    if ((agent_peers or report_peer is not None) and
            (not isinstance(report_peer, str) or not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', report_peer)
             or not config.get('node_id') or len(agent_peers) != 1
             or agent_peers[0].get('node') != report_peer
             or agent_peers[0].get('capabilities') != ['a2a.report'])):
        raise ValueError('disaster_recovery_a2a_report_binding_invalid')
    if replica is None and any(peer.get('role') == 'replica_reader' for peer in config['peers']):
        raise ValueError('disaster_recovery_replica_policy_required')
    acceptance = {peer['node'] for peer in config['peers'] if peer.get('phone_acceptance') is True
                  and peer.get('role') == 'worker' and peer.get('node')
                  and peer.get('capabilities') == ['mesh.node:' + peer['node']]}
    if acceptance and phone is None:
        raise ValueError('disaster_recovery_phone_acceptance_requires_phone')
    workers = bool([peer for peer in config['peers'] if peer.get('role') == 'worker'])
    scope = 'recovery:' + operation_id
    path = Path(config['database']).absolute()
    if path.is_symlink() or not path.is_file():
        raise ValueError('disaster_recovery_prepared_database_required')
    with path.with_suffix('.owner.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
            row = db.execute('SELECT value FROM meta WHERE key=?', (_MARKER,)).fetchone()
        marker = json.loads(row[0]) if row else {}
        if marker.get('format') != _FORMAT or marker.get('operation_id') != operation_id:
            raise ValueError('disaster_recovery_original_operation_required')
        if phone is not None:
            if (claw is None or set(phone) != {'owner_config', 'origin', 'port', 'mesh_id', 'previous_subjects'}
                    or not phone['previous_subjects']):
                raise ValueError('disaster_recovery_phone_binding_required')
            with contextlib.closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
                identities = dict(db.execute('SELECT key,value FROM ingress_metadata'))
                if identities.get('authority') != config['node_id']:
                    raise ValueError('disaster_recovery_phone_authority_changed')
            config['ingress'] = {'owner_id': identities['owner'], 'session_scope': scope}
            # Keep the previously known non-phone subject names. Active
            # ingress bindings are independently configured by each entry.
            config['session_nodes'] = {'mesh_id': phone['mesh_id'], 'subjects': {
                subject: {'capabilities': [], 'visible_nodes': {}} for subject in phone['previous_subjects']}}

        def ready(_server, api, _channel):
            dispatch = api.dispatch
            routes = {('GET', '/v1/status'), ('POST', '/v1/task/status'),
                      ('POST', '/v1/notify/status'), ('POST', '/v1/tasks')}
            if claw is not None:
                routes.add(('POST', '/v1/notify'))
            if phone is not None:
                routes.update({('POST', '/v1/resource/action'), ('POST', '/v1/allocation/action')})
            worker_tasks = {'/v1/task/update': 'id', '/v1/session': 'task_id',
                            '/v1/steering': 'task_id', '/v1/agent/action': 'task_id'}

            entrance = getattr(api.store, 'entrance_policy', None)

            def entrance_peer(peer):
                return entrance is not None and entrance['capability'] in peer.get('capabilities', ())

            def eligible(db, peer):
                if peer.get('node') in acceptance:
                    required = ['mesh.node:' + peer['node']]
                    cutoff = api.store._meta(db, 'activate_after_ms') / 1000
                    return [row['id'] for row in db.execute("SELECT id,required FROM tasks WHERE "
                        "scope='manual:'||id AND id GLOB 'phone-acceptance-*' AND created>=?", (cutoff,))
                        if json.loads(row['required']) == required]
                if not entrance_peer(peer):
                    return _leader_tasks(db, scope)
                cutoff = api.store._meta(db, 'activate_after_ms') / 1000
                return [row[0] for row in db.execute('''SELECT t.id FROM tasks t
                    JOIN entrance_events e ON e.task_id=t.id
                    WHERE t.created>=? AND e.conversation_id=? AND (t.scope=? OR EXISTS (
                        SELECT 1 FROM claw_chat_branches b WHERE b.event_id=e.event_id AND b.scope=t.scope)
                      OR EXISTS (SELECT 1 FROM phone_chat_inputs p WHERE p.event_id=e.event_id AND p.history_only=0))''',
                    (cutoff, entrance['conversation_id'], entrance['scope']))]

            def observe_local_context(payload, peer):
                if 'native.wechat.refresh' not in peer.get('capabilities', ()):
                    raise PermissionError('local_claw_refresh_peer_required')
                marker = payload.get('marker')
                if (set(payload) != {'marker'} or not isinstance(marker, str)
                        or re.fullmatch(r'ClawBot 自动刷新 [a-f0-9]{32}', marker) is None):
                    raise ValueError('invalid_local_claw_refresh_marker')
                account = _channel.transport.account
                with api.store.transaction() as db:
                    rows = db.execute('SELECT body FROM inbox WHERE created>=? ORDER BY created DESC LIMIT 200',
                                      (api.store.clock() - 90,))
                    for row in rows:
                        message = json.loads(row[0])
                        item = {'type': 1, 'text_item': {'text': marker}}
                        if (message.get('from_user_id') == account['ilink_user_id']
                                and message.get('to_user_id') == account['ilink_bot_id']
                                and not message.get('group_id') and message.get('message_type') == 1
                                and message.get('context_token') and any(
                                    entry.get('type') == 1 and isinstance(entry.get('text_item'), dict)
                                    and entry['text_item'].get('text') == marker
                                    for entry in message.get('item_list', []) if isinstance(entry, dict))):
                            keys = ('message_id', 'from_user_id', 'to_user_id', 'create_time_ms',
                                    'context_token', 'message_type')
                            return {'message': dict({key: message.get(key) for key in keys}, item_list=[item])}
                return {'message': None}

            def recovery_dispatch(method, target, payload, peer):
                if peer.get('role') == 'agent_peer':
                    if peer.get('node') != report_peer:
                        raise PermissionError('disaster_recovery_a2a_report_peer_required')
                    if (method, target) == ('GET', '/v1/mesh/hello') and not payload:
                        hello = dispatch(method, target, payload, peer)
                        return dict(hello, channels=['a2a-report'], a2a_idempotent_receive=False,
                                    a2a_report_receive=True)
                    if (method, target) == ('POST', '/v1/mesh/report'):
                        return dispatch(method, target, payload, peer)
                    raise PermissionError('disaster_recovery_a2a_report_route_required')
                if peer.get('role') == 'worker' and method == 'POST':
                    if target == '/v1/heartbeat':
                        return dispatch(method, target, payload, peer)
                    if target == '/v1/recovery/claim' and claw is not None:
                        return dispatch(method, target, payload, peer)
                    if target == '/v1/recovery/local-context' and _channel is not None:
                        return observe_local_context(payload, peer)
                    if target in ('/v1/resource/action', '/v1/allocation/action'):
                        if peer.get('node') not in acceptance:
                            raise PermissionError('disaster_recovery_phone_acceptance_worker_required')
                        action, arguments = payload.get('action'), payload.get('arguments', {})
                        if not isinstance(arguments, dict):
                            raise ValueError('disaster_recovery_invalid_phone_action')
                        nodes = api.phone_authority.installed['nodes']
                        controls = {node['installed_control_adapter']['capability_id'] for node in nodes
                                    if node.get('installed_control_adapter')}
                        if target == '/v1/resource/action' and arguments.get('id') in controls:
                            if action == 'describe':
                                return dispatch(method, target, payload, peer)
                            scoped = arguments.get('scope')
                            if action == 'request_grant' and isinstance(scoped, dict):
                                with api.store.transaction() as db:
                                    allowed = scoped.get('task_id') in eligible(db, peer)
                                if allowed:
                                    return dispatch(method, target, payload, peer)
                        if target == '/v1/allocation/action':
                            if action == 'inspect':
                                return dispatch(method, target, payload, peer)
                            plan = arguments.get('plan')
                            if action == 'reserve' and isinstance(plan, dict) and plan.get('target') in controls:
                                with api.store.transaction() as db:
                                    allowed = arguments.get('task_id') in eligible(db, peer)
                                if allowed:
                                    return dispatch(method, target, payload, peer)
                        raise PermissionError('disaster_recovery_phone_acceptance_scope_required')
                    if target == '/v1/claim' and peer.get('node') and not payload:
                        api.store.elect()
                        with api.store.transaction() as db:
                            if entrance_peer(peer):
                                api.store.recovered_phone_chat.route_unclaimed_notices(
                                    db, api.store._meta(db, 'activate_after_ms') / 1000)
                            task = api.store._claim_in_db(db, peer['node'], task_ids=eligible(db, peer))
                            if task is not None and entrance_peer(peer):
                                task['context']['entrance_current'] = api.store._entrance_current(db)
                        return {'task': task}
                    field = worker_tasks.get(target)
                    if field is not None:
                        with api.store.transaction() as db:
                            allowed = payload.get(field) in eligible(db, peer)
                        if not allowed:
                            raise PermissionError('disaster_recovery_original_scope_unavailable')
                        if target == '/v1/agent/action':
                            action = payload.get('action')
                            common = {'recall', 'remember', 'children'}
                            entrance_actions = {'entrance_history', 'entrance_reply', 'entrance_silent',
                                                'entrance_status', 'entrance_handoff', 'entrance_record_failure'}
                            if action not in common and not (entrance_peer(peer) and action in entrance_actions):
                                raise PermissionError('disaster_recovery_action_requires_full_authority')
                        return dispatch(method, target, payload, peer)
                if (method, target) not in routes:
                    raise PermissionError('disaster_recovery_route_disabled')
                if target == '/v1/tasks' and (not isinstance(payload.get('id'), str)
                        or not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', payload['id'])):
                    raise ValueError('disaster_recovery_requires_original_task_id')
                if target == '/v1/tasks':
                    if payload.get('parent_id') is not None:
                        raise ValueError('disaster_recovery_requires_new_root_task')
                    context = payload.get('context') or {}
                    if not isinstance(context, dict):
                        raise ValueError('invalid_task_context')
                    manual_scope = 'manual:' + payload['id']
                    manual = (payload['id'].startswith('phone-acceptance-')
                              and context.get('session_scope') == manual_scope
                              and any(payload.get('required') == ['mesh.node:' + node] for node in acceptance))
                    if manual:
                        context = dict(context, session_scope=manual_scope, memory_scope=manual_scope)
                    else:
                        with api.store.transaction() as db:
                            context = _bound_context(db, scope, payload['id'], context)
                    payload = dict(payload, context=context)
                value = dispatch(method, target, payload, peer)
                if target == '/v1/status':
                    value['recovery'] = dict(operation_id=operation_id,
                        observed_journal_head=marker['observed_checkpoint']['observed_journal_head'],
                        source_generation=marker['observed_checkpoint']['generation'],
                        live_workers_enabled=workers, channel_enabled=_channel is not None,
                        phone_enabled=hasattr(api, 'phone_authority'),
                        replication_enabled=hasattr(api, '_business_journal'))
                return value

            api.dispatch = recovery_dispatch
            if phone is not None:
                from .worker_maintenance import attach as attach_maintenance
                from .phone_http import start as start_phone
                attach_maintenance(api)
                api.recovery_phone_server, _ = start_phone(api, phone['owner_config'],
                    origin=phone['origin'], port=phone['port'])
            if replica is not None:
                from .business_replica_api import attach as attach_replica
                attach_replica(api, private_json(replica))

        original = server.Store
        if claw is not None:
            server.Store = prepare_claw(path, claw, scope)
            config.update(ilink_account=claw['account_file'], notification_policy={'mode': 'channel'})
        if replica is not None:
            from .business_journal import hook_store_type
            hook_store_type(server.Store)
        try:
            server.serve(config, ready=ready)
        finally:
            server.Store = original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='command', required=True)
    make = actions.add_parser('prepare')
    for arg in ('snapshot', 'receipt', 'database', 'operation-id'):
        make.add_argument('--' + arg, required=True)
    start = actions.add_parser('serve')
    start.add_argument('--config', required=True)
    start.add_argument('--operation-id', required=True)
    args = parser.parse_args()
    if args.command == 'prepare':
        print(canonical(prepare(args.snapshot, private_json(args.receipt), args.database, args.operation_id)))
    else:
        run(private_json(args.config), args.operation_id)


if __name__ == '__main__':
    main()

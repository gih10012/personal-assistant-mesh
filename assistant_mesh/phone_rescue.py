"""Read-only, per-session views of the local rescue authority.

Never execute a probe, serialize a member or return a command, path, account,
task identity or result. All membership, lease and receipt reads share a single
SQLite snapshot with the phone's live interactive session.
"""
import re

from .device_query import OPERATION_ID
from .ingress import _identifier
from .networking import digest
from .rescue_files import progress_view, _key as file_key
from .rescue_members import _BINDING, _member_key
from .rescue_operations import _key as operation_key
from .rescue_paths import KINDS
from .session_nodes import FORMAT

ACTION = 'mesh_rescue_status'
CAPABILITIES = ('device.query', 'file.read', 'shell')
SELECTION = ('verified_path', 'measured_latency', 'measured_transfer', 'path_changed')


def validate_view(views):
    if not isinstance(views, dict) or len(views) > 16:
        raise ValueError('invalid_phone_rescue_view')
    seen = set()
    for target, label in views.items():
        _identifier(target, 'rescue_target')
        if (not isinstance(label, str) or not re.fullmatch(r'[A-Za-z0-9\u3400-\u9fff _-]{1,48}', label)
                or not label.strip() or label != label.strip() or label in seen):
            raise ValueError('invalid_phone_rescue_label')
        seen.add(label)


def _receipt(store, db, member, deadlines):
    """Bounded local read. Do not select result, even for a completed operation."""
    target = member['node_id']
    rows = db.execute('''SELECT request_id,state,fingerprint FROM mesh_executions WHERE peer=?
                         ORDER BY created DESC,rowid DESC LIMIT 8''', (target,))
    for row in rows:
        op = row['request_id']
        if not OPERATION_ID.fullmatch(op):
            continue
        meta = store._meta(db, operation_key(target, op))
        if (not meta or meta['node_id'] != target or meta['operation_id'] != op
                or meta['generation'] != member['generation']
                or meta['fingerprint'] != row['fingerprint']
                or meta['capability_id'] not in CAPABILITIES):
            continue
        handoff = 'none'
        actor = meta['actor']
        if actor.get('role') == 'worker':
            task = db.execute('''SELECT status,epoch,deadline,node,required,leader_epoch FROM tasks
                                 WHERE id=?''', (actor['task_id'],)).fetchone()
            handoff = 'pending'
            if task:
                if task['status'] == 'needs_review':
                    handoff = 'needs_review'
                elif task['status'] in ('completed', 'failed'):
                    handoff = task['status']
                elif store._task_is_live(db, task):
                    deadlines.append(task['deadline'])
                    handoff = 'taken_over' if task['epoch'] > actor['epoch'] else 'running'
                elif task['status'] in ('waiting_backend', 'waiting_auth', 'paused'):
                    handoff = task['status']
        return dict(operation_id=op, capability=meta['capability_id'], state=row['state'],
                    handoff=handoff), meta['path_id']
    return None, None


def _links(calls, db, member, view, deadlines, last_path):
    node, generation = member['node_id'], member['generation']
    status = calls.paths.status(node, generation, db=db)
    verified = [p for p in status['paths'] if p['authenticated'] and p['kind'] in KINDS]
    available = {}
    visible = {}
    for cap in calls.members._view(member)['capabilities']:
        key = cap['capability_id']
        if key not in CAPABILITIES:
            continue
        counts = available.setdefault(key, dict(capability=key, total=0, verified=0, granted=0, usable=0))
        counts['total'] += 1
        if not cap['verified']:
            continue
        counts['verified'] += 1
        deadlines.append(cap['verified_until'])
        if cap['allowed']:
            counts['granted'] += 1
            deadlines.append(cap['granted_until'])
        # An installed route must still match this action and this device.
        if key == 'shell':
            resolve = calls.members.shell_path
            bound = {resolve(member, cap)} if resolve else set()
        elif key == 'file.read':
            resolve = getattr(calls.members, 'file_paths', None)
            bound = resolve(member, cap) if resolve else set()
        else:
            bound = {p['path_id'] for p in verified
                     if calls._query_binding(node, generation, p['path_id'], p['kind'])}
        paths = [p for p in verified if p['path_id'] in bound and key in p['capabilities']]
        if paths and cap['allowed']:
            counts['usable'] += 1
        for path in paths:
            visible[path['path_id']] = path
    view['capabilities'] = list(available.values())
    paths = sorted(visible.values(), key=lambda p: p['path_id'] != last_path)
    for p in paths[:8]:
        deadlines.append(p['deadline'])
        view['links'].append(dict(kind=p['kind'], last_used=p['path_id'] == last_path,
                                  latency_ms=p['latency_ms'], throughput_bps=p['throughput_bps'],
                                  stability=p['stability']))
    view['connection'] = status['mode']
    if status['mode'] == 'connected' and not paths:
        view['connection'] = 'unconfirmed'
    if status['mode'] == 'probing':
        deadlines.append(status['probe_until'])


def _device(calls, db, node, label, deadlines):
    store = calls.store
    member = store._meta(db, _member_key(node))
    if not member or member['node_id'] != node:
        return None
    row = dict(label=label, kind=member['kind'], generation=member['generation'], state=member['state'],
               pending=len(member['in_flight']), previous_pending=len(member.get('previous_in_flight', ())),
               capabilities=[], links=[], connection='stopped', file=None, receipt=None)
    if member['state'] in ('left', 'revoked', 'invited'):
        return row
    row['receipt'], last_path = _receipt(store, db, member, deadlines)
    progress = progress_view(db, node, member['generation'])
    if progress and progress['selection_reason'] in SELECTION:
        row['file'] = {k: progress[k] for k in ('operation_id', 'size', 'offset', 'state', 'selection_reason')}
        if row['receipt'] and progress['operation_id'] == row['receipt']['operation_id']:
            last_path = store._meta(db, file_key(node, progress['operation_id']))['path_id']
    if member['state'] == 'active':
        _links(calls, db, member, row, deadlines, last_path)
    return row


def status(phone, node, token, arguments):
    if not isinstance(arguments, dict) or arguments != {'session_id': node['session_id']}:
        raise PermissionError('phone_rescue_session_required')
    installed = next((n for n in phone.installed['nodes'] if n['node_id'] == node['node_id']), None)
    views = node.get('rescue_view')
    calls = getattr(phone.api, 'rescue_calls', None)
    if (not views or not installed or installed.get('rescue_view') != views or calls is None
            or calls.store is not phone.store or calls.members is not phone.api.rescue
            or calls.members.binding['mesh_id'] != phone.sessions.mesh_id
            or calls.members.binding['authority_id'] != phone.sessions.ingress.authority):
        raise PermissionError('phone_rescue_access_required')
    with phone.store.transaction() as db:
        if phone.store._meta(db, _BINDING) != digest(calls.members.binding):
            raise PermissionError('phone_rescue_authority_changed')
        session = phone.sessions._session(db, phone._binding(node), node['session_id'], live=True)
        if session['node_id'] != node['node_id']:
            raise PermissionError('phone_rescue_session_required')
        deadlines = [session['expires']]
        devices = [_device(calls, db, target, label, deadlines) for target, label in views.items()]
        # A withdrawal in the private owner file takes effect even during a read.
        if phone.principal(token, 'phone:node') != node:
            raise PermissionError('phone_rescue_access_changed')
        ttl = min(15000, int((min(deadlines) - phone.store.clock()) * 1000))
        if ttl <= 0:
            raise PermissionError('phone_rescue_status_expired')
        return dict(format=FORMAT, mesh_id=phone.sessions.mesh_id, rescue=dict(
            format='amita-phone-rescue/1', authority_id=calls.network.node_id, node_id=node['node_id'],
            session_id=node['session_id'], ttl_ms=ttl, devices=[v for v in devices if v is not None]))

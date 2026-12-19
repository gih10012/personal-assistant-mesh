"""Fenced Codex artifact storage on an enrolled, activated Worker connection."""

import base64
from contextlib import nullcontext
import datetime
from functools import partial
import gzip
import json
import re
import time
import zlib

from . import native_history as history
from . import operation_isolation as isolation
from . import sessions
from .business_checkpoint import _read_snapshot
from .business_journal import digest
from .business_writer_commit import SESSION, _capture_source, _decide, _inspect, _require_core_task
from .business_writer_handoff import _hash
from .business_writer_http import ActivatedTaskMutation, REPORT_FORMAT
from .business_writer_seal import _identifier, _integer
from .business_writer_worker_claim import _pin_claim
from .store import Conflict, Store
from .worker_claim_receipts import parse_claim

ROUTE = '/v1/session'
IDENTITY = {'id', 'epoch', 'update_id', 'operation_id'}
COVERAGE = {'native_sessions', 'session_chunks', 'worker_claim_receipts', 'leader'}


def selection(scope, session):
    return digest([scope, session.get('artifact'), session['state'].get('thread_id')] if session else [scope])


def update_id(claim_id, action, payload):
    return 'codex-session-' + digest([claim_id, action, payload.get('part')])


def session_mutation(request, node):
    if set(request) - {'native_task_sha256'} != IDENTITY | {'claim_id', 'action', 'payload', 'selection_sha256', 'task_scope'}:
        raise ValueError('activated_worker_session_request_required')
    action, payload = request['action'], request['payload']
    parse_claim(request['claim_id'])
    fields = {'upload': {'part', 'data'}, 'download': {'part'}, 'commit': {'state', 'parts'}, 'guard': {'state', 'parts'}}
    if (not isinstance(payload, dict) or payload.get('harness') != 'codex' or action not in fields
            or set(payload) != fields[action] | {'harness'}
            or not _identifier(request['id']) or not _identifier(request['operation_id'])
            or not _integer(request['epoch'], 1) or not _hash(request['selection_sha256'])
            or not isinstance(request['task_scope'], str) or not 0 < len(request['task_scope']) <= 256
            or request['update_id'] != update_id(request['claim_id'], action, payload)
            or (action in ('upload', 'download') and not _integer(payload['part']))
            or (action == 'guard' and (not _hash(request.get('native_task_sha256'))
                or type(payload['parts']) is not int or payload['parts'] != 0 or not isinstance(payload['state'], dict)))
            or (action == 'commit' and (not isinstance(payload['state'], dict) or not _integer(payload['parts'], 1)))):
        raise ValueError('activated_worker_session_identity_required')
    if action == 'upload':
        data = payload['data']
        if (not isinstance(data, str) or not 0 < len(data) <= 87384
                or not 0 < len(base64.b64decode(data, validate=True)) <= 65536):
            raise ValueError('activated_worker_session_chunk_invalid')
    return dict(format=SESSION, task_id=request['id'], node=node, payload_sha256=digest(payload),
                **{k: request[k] for k in ('claim_id', 'action', 'epoch', 'update_id', 'selection_sha256',
                                          'task_scope', 'native_task_sha256') if k in request})


def _selected(db, mutation, payload):
    task_id, node, epoch = (mutation[k] for k in ('task_id', 'node', 'epoch'))
    store = Store.__new__(Store)
    store.clock = time.time
    # Reuse Store's original artifact protocol inside the caller's transaction.
    store.transaction = lambda: nullcontext(db)
    row = db.execute('SELECT * FROM tasks WHERE id=?', (task_id,)).fetchone()
    if (mutation['payload_sha256'] != digest(payload) or not store._task_is_live(db, row, node, epoch)
            or row['scope'] != mutation['task_scope'] or json.loads(row['context']).get('remote_proxy')
            or not db.execute('SELECT 1 FROM worker_claim_receipts WHERE node=? AND task_id=? '
                              'AND task_epoch=? AND claim_id=?', (node, task_id, epoch, mutation['claim_id'])).fetchone()):
        raise ValueError('activated_worker_session_assignment_required')
    _require_core_task(db, task_id)
    if 'native_task_sha256' in mutation:
        from .business_writer_worker_native import native_digest
        if native_digest(row) != mutation['native_task_sha256']:
            raise ValueError('activated_worker_native_task_binding_required')
    if 'coordination_route' in mutation:
        return store, None, None
    scope = isolation.native_scope(db, row, Conflict)
    session = db.execute("SELECT artifact,state FROM native_sessions WHERE scope=? AND harness='codex'",
                         (scope,)).fetchone()
    if session is not None:
        session = dict(artifact=session['artifact'], state=json.loads(session['state']))
        if not session['artifact'] or isolation.native_work_unsettled(session['state']):
            raise ValueError('activated_worker_session_original_artifact_required')
    if selection(scope, session) != mutation['selection_sha256']:
        raise ValueError('activated_worker_session_selection_changed')
    artifact = digest([task_id, epoch, 'codex'])
    if mutation['action'] != 'download' and db.execute(
            'SELECT 1 FROM native_sessions WHERE artifact=?', (artifact,)).fetchone():
        raise ValueError('activated_worker_session_already_promoted')
    if mutation['action'] == 'commit':
        state = payload['state']
        thread = sessions._selected_thread_id(dict(checkpoint=state))
        checkpoint = json.loads(row['checkpoint'])
        if (state.get('harness') != 'codex' or state.get('codex_node') != node
                or checkpoint.get('thread_id') != thread or checkpoint.get('harness') != 'codex'
                or checkpoint.get('codex_node') != node
                or (session and (session['state'].get('thread_id') != thread
                                 or session['state'].get('turn_id') == state.get('turn_id')))
                or not _identifier(state.get('turn_id')) or checkpoint.get('turn_id') != state['turn_id']):
            raise ValueError('activated_worker_session_original_turn_required')
    if mutation['action'] == 'guard':
        state = payload['state']
        sessions._selected_thread_id(dict(checkpoint=state))
        current = json.loads(row['checkpoint'])
        if (session or state.get('harness') != 'codex' or state.get('codex_node') != node
                or state.get('side_effect_started') is not True or state.get('turn_id')
                or current.get('side_effect_started') is not True or current.get('thread_id')
                or current.get('native_execution_intent') != state.get('native_execution_intent')
                or (current.get('native_execution_intent') or {}).get('settled') is not False):
            raise ValueError('activated_worker_initial_guard_required')
    return store, artifact, session


class _Chunks:
    """Forward-only gzip source, reading the original SQLite rows in bounded pieces."""

    def __init__(self, db, artifact, count=None):
        self.rows = iter(db.execute('SELECT part,body FROM session_chunks WHERE id=? ORDER BY part', (artifact,)))
        self.count = count
        self.next_part = 0
        self.buffer = bytearray()

    def read(self, size):
        while len(self.buffer) < size:
            row = next(self.rows, None)
            if row is None:
                if not self.next_part or (self.count is not None and self.next_part != self.count):
                    raise ValueError('activated_worker_session_incomplete')
                break
            if row['part'] != self.next_part or not 0 < len(row['body']) <= 65536:
                raise ValueError('activated_worker_session_incomplete')
            self.buffer.extend(row['body'])
            self.next_part += 1
        block = bytes(self.buffer[:size])
        del self.buffer[:size]
        return block


def _line(stream):
    line = stream.readline(history.MAX_RECORD_BYTES + 1)
    if line and (len(line) > history.MAX_RECORD_BYTES or not line.endswith(b'\n')):
        raise ValueError('activated_worker_session_record_invalid')
    return line


def _verify_history(db, artifact, previous, payload):
    state = payload['state']
    proof = (state.get('native_lifecycle') or {}).get('history_proof') or {}
    turns = history._turns(proof.get('turns_verified', [state['turn_id']]))
    if state['turn_id'] not in turns:
        raise ValueError('activated_worker_session_original_turn_required')
    with gzip.GzipFile(fileobj=_Chunks(db, artifact, payload['parts']), mode='rb') as current:
        metadata = _line(current)
        header = history._record(metadata)
        history._session_metadata(header, state['thread_id'])
        # Require a timestamp that the existing selected-only restore path
        # can publish under the original canonical Codex filename.
        stamp = header['payload'].get('timestamp')
        match = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(Z|[+-]\d\d:\d\d)',
                             stamp if isinstance(stamp, str) else '')
        if not match:
            raise ValueError('activated_worker_session_metadata_invalid')
        datetime.datetime.strptime(match[1] + match[2].replace('Z', '+0000').replace(':', ''),
                                   '%Y-%m-%dT%H:%M:%S%z').astimezone(datetime.timezone.utc)
        if previous:
            # Compression metadata may differ. Preserve every original
            # uncompressed byte before examining this turn's appended records.
            with gzip.GzipFile(fileobj=_Chunks(db, previous['artifact']), mode='rb') as original:
                if _line(original) != metadata:
                    raise ValueError('activated_worker_session_prefix_changed')
                while True:
                    block = original.read(history.CHUNK_SIZE)
                    if not block:
                        break
                    if current.read(len(block)) != block:
                        raise ValueError('activated_worker_session_prefix_changed')
        while True:
            line = _line(current)
            if not line:
                break
            value = history._record(line)
            if value['type'] == 'session_meta':
                raise ValueError('activated_worker_session_thread_changed')
            history._turn_record(value, 1, 0, turns)
    if any(not turn['completed'] for turn in turns.values()):
        raise ValueError('activated_worker_session_unsettled_turn')


def check_session(db, mutation, payload):
    _, artifact, previous = _selected(db, mutation, payload)
    if mutation['action'] == 'commit':
        try:
            _verify_history(db, artifact, previous, payload)
        except (OSError, EOFError, zlib.error, TypeError, AttributeError, OverflowError):
            raise ValueError('activated_worker_session_history_invalid') from None


def apply_session(db, mutation, payload, manifest, fresh):
    if not COVERAGE <= set(manifest['tables']):
        raise ValueError('activated_worker_session_storage_unavailable')
    store, _, _ = _selected(db, mutation, payload)
    if 'coordination_route' in mutation:
        from .business_writer_worker_native import coordinate
        fresh['coordination'] = coordinate(db, store, mutation, payload, manifest)
        return
    if mutation['action'] == 'guard':
        # session_ready must persist its native intent before turn/start. No
        # empty artifact is promoted over a previous complete conversation.
        store._update_task_in_db(db, mutation['task_id'], mutation['node'], mutation['epoch'], payload['state'])
        return
    if mutation['action'] not in ('upload', 'commit'):
        raise ValueError('activated_worker_session_storage_unavailable')
    ack = store.session_action(mutation['task_id'], mutation['node'], mutation['epoch'], mutation['action'], payload)
    expected = {'ok': True}
    if mutation['action'] == 'commit':
        expected.update(saved=True, artifact_saved=True, scope=mutation['task_scope'])
    if ack != expected:
        raise ValueError('activated_worker_session_commit_unconfirmed')


def download(admission, mutation, payload):
    with _read_snapshot(admission.database) as db:
        _pin_claim(db, admission.database, admission.authority[0], admission.inode)
        store, _, session = _selected(db, mutation, payload)
        response = store.session_action(mutation['task_id'], mutation['node'], mutation['epoch'], 'download', payload)
        if response['data'] is None and db.execute('SELECT 1 FROM session_chunks WHERE id=? AND part>?',
                                                    (session['artifact'], payload['part'])).fetchone():
            raise ValueError('activated_worker_session_incomplete')
        return dict(response, selection_sha256=mutation['selection_sha256'], update_id=mutation['update_id'])


def capture_session(activation, transfer, reservation, mutation, *, local_holder, payload):
    with _read_snapshot(activation['database']) as db:
        _selected(db, mutation, payload)
    return _capture_source(activation, transfer, reservation, mutation, local_holder)


def _inspect_session(activation, transfer, reservation, mutation, *, local_holder, original_source):
    return _inspect(activation, transfer, reservation, mutation, local_holder, original_source)


class SessionMutation(ActivatedTaskMutation):
    """Only private authenticated intake supplies a transient chunk or commit state."""

    def __init__(self, config, guard, *, authority):
        activation, transfer, holder, self.admission = authority
        intent, request = guard
        self.source = dict(local_holder=holder, original_source=intent['original_source'])
        self.format = REPORT_FORMAT
        self.worker = intent['session']['node']
        self.identity = intent['identity']
        self.payload = request
        commit = partial(_decide, execute=True, timeout=15, session_payload=request.get('payload'))
        route = intent['session'].get('coordination_route', ROUTE)
        if route == '/v1/activated-task/steer':
            self.worker = None
        self._configure(activation, transfer, intent['reservation'], intent['session'], _inspect_session, commit, route)

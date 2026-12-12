"""Thin opt-in adapter around the existing, fully composed Worker instance.

Call run_worker(lambda: OriginalComposedWorker(...)) from its original launcher.
The factory runs only after standby readiness and activation. Keep the same
config, governance, harness, sessions, observers and receiver elsewhere.
"""
import argparse
import copy
import os
import secrets
import threading
import time
import urllib.error

from .retry import BoundedBackoff
from .rolling_runtime import request
from .worker_claim_receipts import CLAIM, CLOSE, FORMAT as CLAIM_FORMAT, NEW_ID_WINDOW, RECEIPT, confirm, parse_claim


TERMINAL = ('completed', 'failed', 'needs_review', 'waiting_children',
            'continuing', 'waiting_backend', 'waiting_auth')


class RunnerSession:
    def __init__(self, socket_path=None, runner=None, token=None):
        self.socket_path = socket_path or os.environ['AMITA_RUNTIME_SOCKET']
        self.runner = runner or os.environ['AMITA_RUNNER_ID']
        self.token = token or os.environ['AMITA_RUNNER_TOKEN']
        self.state, self.busy = 'standby', False
        self.connected = False
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.quiescence_generation = 0

    def call(self, action, body=None):
        with self.lock:
            generation = self.quiescence_generation
        try:
            result = request(self.socket_path, action, body, self.runner, self.token)
        except (OSError, ValueError):
            self._observe(action, generation, None)
            raise
        self._observe(action, generation, result)
        return result

    def _observe(self, action, generation, result):
        with self.lock:
            if action == 'quiescent':
                # An in-flight heartbeat can predate the transition. Observe
                # it again before resuming from an uncertain control reply.
                self.quiescence_generation += 1
            elif generation != self.quiescence_generation:
                return
            self.connected = result is not None
            if result is not None:
                self.state = result.get('state', self.state)
                self.busy = result.get('busy', self.busy)

    def quiesce_if_idle(self):
        with self.lock:
            if not self.connected or self.state not in ('draining', 'retained') or self.busy:
                return
        try:
            self.call('quiescent')
        except (OSError, ValueError):
            pass  # A new heartbeat will show whether the transition committed.

    def start(self):
        self.call('ready')

        def heartbeat():
            backoff = BoundedBackoff(1, 5)
            while not self.stop.is_set():
                try:
                    self.call('heartbeat')
                    delay = backoff.reset()
                except (OSError, ValueError):
                    delay = backoff.failed()
                self.stop.wait(delay)
        self.thread = threading.Thread(target=heartbeat, daemon=True)
        self.thread.start()
        return self

    def wait_active(self):
        while not self.stop.wait(0.1):
            if self.connected and self.state == 'active':
                return True
            if self.connected and self.state in ('draining', 'retained', 'stopped'):
                return False
        return False

    def close(self):
        self.stop.set()
        if hasattr(self, 'thread'):
            self.thread.join(5.1)


def safe_boundary(task, update):
    """Authority ACK + original task/session seal, never first-turn heuristics."""
    if not update or update.get('status') not in TERMINAL:
        return False
    checkpoint = task.get('checkpoint', {})
    failure = (update.get('checkpoint') or {}).get('runtime_failure')
    if failure:
        # A backend preflight that never opened native work can be retained by
        # the authority and later claimed under its ORIGINAL task identity.
        return (failure.get('attempt_epoch') == task.get('epoch')
                and failure.get('native_start_attempted') is False
                and checkpoint.get('side_effect_started') is not True)
    if checkpoint.get('side_effect_started') is not False:
        return False
    lifecycle, goal = checkpoint.get('native_lifecycle'), checkpoint.get('goal')
    managed = isinstance(lifecycle, dict) and (lifecycle.get('controller_enabled') or lifecycle.get('goal_managed'))
    if managed or (isinstance(goal, dict) and goal.get('status') == 'active'):
        if (not isinstance(lifecycle, dict) or lifecycle.get('settled') is not True
                or lifecycle.get('runtime_closed') is not True
                or lifecycle.get('thread_id') != checkpoint.get('thread_id')
                or lifecycle.get('goal') != goal):
            return False
        if isinstance(goal, dict) and goal.get('status') == 'active':
            return (lifecycle.get('outcome') == 'yielded' and update['status'] == 'waiting_children'
                    and goal.get('threadId') == checkpoint.get('thread_id'))
        if lifecycle.get('outcome') != 'terminal':
            return False
    return True


class ClaimGate:
    """Original Client passthrough; only admission and receipt observation.

    No transaction/lock spans a network or native call. An ACK-lost claim or
    final update stays unknown and is NEVER sent again by this adapter.
    """
    def __init__(self, original, session, durable_claims=False):
        self.original, self.session = original, session
        self.durable_claims = durable_claims
        self.task, self.final_update = None, None
        self.unknown = False
        self.pending_checkpoint = None
        self.unsettled_claim = None
        self.observed_assignment = None
        self.claim_backoff = BoundedBackoff(2, 30)
        self.next_claim_read = 0

    @classmethod
    def for_worker(cls, worker, session):
        config = getattr(worker, 'config', {})
        client = worker.client
        if 'activated_worker' in config:
            # Session storage alone cannot provide agent coordination.
            # Native execution remains disabled before any poll.
            if callable(getattr(worker, 'open_backend', None)):
                raise ValueError('activated_worker_native_history_and_coordination_unavailable')
            from .business_writer_worker_client import ActivatedWorkerClient
            client = ActivatedWorkerClient(config, client)
        return cls(client, session, durable_claims=config.get('durable_worker_claims') is True)

    def __getattr__(self, name):
        return getattr(self.original, name)

    def _unknown(self):
        self.unknown = True
        try:
            self.session.call('unknown')
        except (OSError, ValueError):
            pass

    def reconcile_claim(self):
        """Retire a claim-only hold from its original read-back, without handing off work."""
        claim = self.unsettled_claim
        if claim is None or time.monotonic() < self.next_claim_read:
            return
        self.next_claim_read = time.monotonic() + self.claim_backoff.failed()
        try:
            observed = self.original.request(RECEIPT, {'claim_id': claim, 'reconcile': True})
            if not self._claim_status(observed, claim):
                return
            issued, _ = parse_claim(claim)
            if (observed['phase'] == 'unconfirmed' and observed['receipt'] is None
                    and self.observed_assignment is None and time.time() > issued + NEW_ID_WINDOW):
                observed = self.original.request(CLOSE, {'claim_id': claim})
                if not self._claim_status(observed, claim):
                    return
            phase, receipt = observed['phase'], observed['receipt']
            if (phase not in ('empty', 'assignment_fenced', 'admission_closed') or receipt is None
                    or (self.observed_assignment is not None and phase != 'assignment_fenced')):
                return
            response = self.session.call('claim_reconciled', {'claim': claim, 'phase': phase, 'receipt': receipt})
            if response.get('claim_reconciled') == claim:
                self.unsettled_claim = None
                self.observed_assignment = None
                self.unknown = False
                self.next_claim_read = 0
                self.claim_backoff.reset()
        except (OSError, ValueError, AttributeError, urllib.error.URLError):
            pass

    def _claim_status(self, observed, claim):
        if (not isinstance(observed, dict) or observed.get('format') != CLAIM_FORMAT
                or observed.get('claim_id') != claim or observed.get('task') is not None
                or observed.get('phase') not in ('unconfirmed', 'empty', 'assignment_fenced', 'admission_closed')
                or not {'receipt', 'task'} <= set(observed)):
            return False
        receipt = observed['receipt']
        if receipt is None:
            return observed.get('replayed') is False and observed['phase'] == 'unconfirmed'
        if (not isinstance(receipt, dict) or set(receipt) != {'claim_id', 'task_id', 'task_epoch', 'recorded_at'}
                or receipt['claim_id'] != claim or observed.get('replayed') is not True):
            return False
        if receipt['task_id'] is not None:
            if (not isinstance(receipt['task_id'], str) or not receipt['task_id']
                    or type(receipt['task_epoch']) is not int or receipt['task_epoch'] < 1):
                return False
            assignment = (receipt['task_id'], receipt['task_epoch'])
            if self.observed_assignment is not None and self.observed_assignment != assignment:
                return False
            self.observed_assignment = assignment
        return True

    def request(self, route, body=None):
        if route == '/v1/claim':
            if self.unknown or self.pending_checkpoint is not None:
                return {'task': None}
            claim = secrets.token_hex(16)
            if self.durable_claims:
                claim = 'c1-{}-{}'.format(int(time.time()), claim)
            permission = self.session.call('admit', {'claim': claim})
            if not permission.get('admitted'):
                return {'task': None}
            try:
                if self.durable_claims:
                    result = self.original.request(CLAIM, {'claim_id': claim})
                    task = confirm(result, claim)
                else:
                    result = self.original.request(route, body)
                    task = result['task']
                # The private runtime journal needs identities, not prompts,
                # native history, attachments or a second business checkpoint.
                identity = {k: task[k] for k in ('id', 'epoch')} if task else None
                self.session.call('bind', {'claim': claim, 'task': identity})
            except (OSError, ValueError, KeyError, TypeError, urllib.error.URLError):
                self._unknown()
                if self.durable_claims:
                    self.unsettled_claim = claim
                    self.reconcile_claim()
                raise
            self.task, self.final_update = copy.deepcopy(task), None
            return result
        if route == '/v1/session' and getattr(self.original, 'guarded_sessions', False) is True:
            try:
                return self.original.request(route, body)
            except (OSError, ValueError):
                if self.original.pending is not None:
                    self._unknown()
                raise
        if route != '/v1/task/update' or not self.task or body.get('id') != self.task['id']:
            return self.original.request(route, body)
        try:
            result = self.original.request(route, body)
            if not isinstance(result, dict) or result.get('ok') is not True:
                raise ValueError('runtime_task_ack_unconfirmed')
        except (OSError, ValueError, urllib.error.URLError):
            self._unknown()
            raise
        self.task.setdefault('checkpoint', {}).update(copy.deepcopy(body.get('checkpoint') or {}))
        if body.get('status') is not None:
            self.final_update = copy.deepcopy(body)
        return result

    def finish_boundary(self, worker):
        if not self.task:
            return
        if (self.unknown or worker.current is not None or worker.agent is not None
                or getattr(worker, '_native_starting', False)
                or getattr(worker, '_native_turn_live', None)
                or not safe_boundary(self.task, self.final_update)):
            self._unknown()
            return
        self.pending_checkpoint = {k: self.task[k] for k in ('id', 'epoch')}
        self.flush_checkpoint()

    def flush_checkpoint(self):
        if self.pending_checkpoint is None:
            return
        # Only the idempotent local control ACK is retried; the original
        # authority/native/session/operation is never called a second time.
        self.session.call('checkpoint', {'task': self.pending_checkpoint, 'safe': True})
        self.pending_checkpoint = None
        self.task, self.final_update = None, None


def run_worker(factory, session=None):
    """Replace ONLY the launcher's final Worker(...).run(), not its assembly.

    Active native Goals keep their original run_once running until its existing
    controller produces a sealed boundary. Draining never interrupts a turn,
    creates another turn, clears a goal, changes model/harness or sends SIGTERM.
    """
    session = session or RunnerSession()
    session.start()
    try:
        while not session.wait_active():
            session.quiesce_if_idle()
            if session.state == 'stopped' or session.stop.is_set():
                return 0
        worker = factory()
        gate = ClaimGate.for_worker(worker, session)
        worker.client = gate
        while not worker.stop.is_set():
            if session.connected and gate.unsettled_claim is not None:
                gate.reconcile_claim()
            if gate.pending_checkpoint is not None:
                try:
                    gate.flush_checkpoint()
                except (OSError, ValueError):
                    worker.stop.wait(0.2)
                    continue
            session.quiesce_if_idle()
            if session.connected and session.state == 'stopped':
                return 0
            if not session.connected or session.state != 'active' or gate.unknown or session.busy:
                worker.stop.wait(0.2)
                continue
            try:
                worker.run_once()
            except (OSError, ValueError, urllib.error.URLError):
                # Match Worker.run's retry policy for control errors. The
                # managed claim guard above prevents any uncertain task retry.
                pass
            try:
                gate.finish_boundary(worker)
            except (OSError, ValueError):
                pass  # Retry this safe control checkpoint after reconnect.
            worker.stop.wait(2)
        return 0
    finally:
        session.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True)
    args = parser.parse_args(argv)

    def factory():
        # Standby does not even import Worker/Codex or open worker/account
        # configuration. Existing owner launchers should pass their own factory.
        from .config import private_json
        from .worker import Worker
        return Worker(private_json(args.config), config_path=args.config)
    return run_worker(factory)


if __name__ == '__main__':
    raise SystemExit(main())

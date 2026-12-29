"""Opt-in, authority-side admission for an original task waiting on quota.

Only the private peer installation can enable this. A Worker can time out its
own observed account(s) on a task it holds. Other admitted accounts remain
eligible. The SQLite wait survives restarts. Brief eligibility checks are
process-local, never grants, and never cross an authority writer transaction.
"""
import json
import re
import secrets

from . import operation_isolation as isolation
from .leader_governance import metadata, text
from .model_recovery import digest, number, route_bindings, startable


PREFIX = 'amita.model-quota:'
MAX_WINDOW = 7 * 86400 + 300
CHECK_TTL = 15
MAX_CHECKS = 8
_HASH = re.compile(r'[a-f0-9]{64}')
_IDENTITY = ('route_id', 'provider', 'provider_identity', 'endpoint_id', 'model',
             'effort', 'account_id', 'egress_id', 'egress_configuration_sha256')


def _account(identity):
    # A different egress/model does not replenish the same Codex bucket.
    return digest([identity['provider_identity'], identity['account_id'], 'codex'])


def binding(governance, worker_config, scopes):
    """Owner-side peer setting. No profile files or account names travel."""
    routes = {}
    for route in governance.routes.values():
        for bound in route_bindings(worker_config, route):
            identity = bound['identity']
            routes[identity['route_key']] = _account(identity)
    return {'policy_sha256': governance.policy_hash, 'scopes': list(scopes), 'route_keys': routes}


def _hash(value):
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _validate(setting):
    if (not isinstance(setting, dict) or set(setting) != {'policy_sha256', 'scopes', 'route_keys'}
            or not _hash(setting['policy_sha256']) or not isinstance(setting['scopes'], list)
            or not setting['scopes'] or not all(text(scope, 256) for scope in setting['scopes'])
            or not isinstance(setting['route_keys'], dict) or not 1 <= len(setting['route_keys']) <= 256
            or not all(_hash(k) and _hash(v) for k, v in setting['route_keys'].items())):
        raise ValueError('invalid_model_recovery_binding')
    return json.loads(json.dumps(setting))


def _rating(value):
    # The free-form justification is not required for admission.
    return dict(metadata(value), rationale='preflight')


def _safe(checkpoint):
    return (not isolation.native_work_unsettled(checkpoint)
            and startable({'checkpoint': checkpoint}))


def _read(db, task_id):
    row = db.execute('SELECT value FROM meta WHERE key=?', (PREFIX + task_id,)).fetchone()
    return json.loads(row['value']) if row else None


def _fresh(observed, now):
    return number(observed) and 0 <= now - observed <= 300


def _evidence(row, settings, checkpoint, patch, now):
    """Only measured, current, pre-native failure with every eligible route exhausted."""
    failure = patch['runtime_failure']
    report = checkpoint['task_governance']
    if (row['scope'] not in settings['scopes'] or failure['phase'] != 'backend_preflight'
            or failure['native_start_attempted'] is not False
            or type(failure['attempt_epoch']) is not int or failure['attempt_epoch'] != row['epoch']
            or report['task_id'] != row['id'] or type(report['epoch']) is not int
            or report['epoch'] != row['epoch'] or report['status'] != 'waiting_quota'
            or report['policy_sha256'] != settings['policy_sha256']
            or report['preflight_observation_only'] is not True
            or report['native_start_attempted'] is not False or report['automatic_task_replay'] is not False
            or report['qualified_routes'] != [] or not isinstance(report['blocked_routes'], list)
            or not _fresh(report['observed_at'], now) or not _safe(json.loads(row['checkpoint']))
            or not _safe(checkpoint)):
        return None
    waits = {}
    for route in report['blocked_routes']:
        if 'category' not in route:
            # Ineligible and uninstalled variants have no retry deadline.
            if 'retry_at' in route or not route.get('reason'):
                return None
            continue
        key, retry = route['route_key'], route['retry_at']
        identity = {name: route[name] for name in _IDENTITY}
        if (route['category'] != 'quota' or route['source'] != 'codex_limits'
                or not _fresh(route['observed_at'], now) or not number(retry)
                or not now < retry <= route['observed_at'] + MAX_WINDOW
                or key != digest(identity) or settings['route_keys'].get(key) != _account(route)):
            return None
        waits[key] = max(retry, waits.get(key, retry))
    if (not waits or not number(report['next_safe_retry'])
            or report['next_safe_retry'] != min(waits.values())
            or report['next_recheck_at'] != report['next_safe_retry']):
        return None
    return waits, digest(_rating(report['rating']))


class QuotaRecovery:
    def __init__(self, peers):
        self.settings, self.probes, self.offset = {}, {}, {}
        for token, peer in peers:
            if 'model_recovery' not in peer:
                continue
            node = peer.get('node')
            if (peer.get('role') != 'worker' or not text(node, 100)
                    or sum(credential == token for credential, _ in peers) != 1
                    or sum(other.get('node') == node and other.get('role') == 'worker'
                           for _, other in peers) != 1):
                raise ValueError('ambiguous_model_recovery_worker')
            self.settings[node] = _validate(peer['model_recovery'])

    def record(self, db, row, checkpoint, patch, now):
        settings = self.settings.get(row['node'])
        if not settings:
            return None
        try:
            result = _evidence(row, settings, checkpoint, patch, now)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            return None  # Unsupported observations retain ordinary backoff.
        if not result:
            return None
        routes, rating = result
        previous = _read(db, row['id']) or {}
        entries = previous.get('nodes', {})
        old = entries.get(row['node'], {})
        if old.get('binding') == digest(settings):
            # An early retry may have been admitted on just one recovered
            # route. It must not erase a still-blocked secondary account.
            for key, retry in old['routes'].items():
                if retry > now:
                    routes[key] = max(retry, routes.get(key, retry))
        entries[row['node']] = {'routes': routes, 'binding': digest(settings)}
        wait = {'epoch': row['epoch'], 'policy_sha256': settings['policy_sha256'],
                'rating_sha256': rating, 'nodes': entries}
        db.execute('INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)',
                   (PREFIX + row['id'], json.dumps(wait)))
        return min(self._accounts(wait, now).values())

    def _accounts(self, wait, now):
        accounts = {}
        for node, entry in wait['nodes'].items():
            installed = self.settings.get(node)
            if not installed or entry['binding'] != digest(installed):
                continue
            for key, retry in entry['routes'].items():
                if retry > now:
                    account = installed['route_keys'][key]
                    accounts[account] = max(retry, accounts.get(account, retry))
        return accounts

    def held(self, db, task_id, now):
        wait = _read(db, task_id)
        return bool(wait and self._accounts(wait, now))

    def clear(self, db, task_id):
        db.execute('DELETE FROM meta WHERE key=?', (PREFIX + task_id,))

    def _check(self, db, row, node, now):
        wait = _read(db, row['id'])
        if not wait:
            return None
        accounts = self._accounts(wait, now)
        # Even after the last reset, a due route must requalify locally.
        # A generic peer with the right task capability is not sufficient.
        settings = self.settings.get(node)
        if (not settings or settings['policy_sha256'] != wait['policy_sha256']
                or row['scope'] not in settings['scopes']
                or row['status'] == 'waiting_backend' and row['epoch'] != wait['epoch']
                and row['deadline'] > now):
            return False
        free = sorted(k for k, account in settings['route_keys'].items() if account not in accounts)
        if not free:
            return False
        try:
            checkpoint = json.loads(row['checkpoint'])
            if not _safe(checkpoint):
                return False
            # Exact claim repeats native_resume_compatible with the full session.
            # Before a claim, disclose neither history, paths, nor a thread ID.
            scope = isolation.native_scope(db, row, ValueError)
            saved = db.execute("""SELECT state,node,length(artifact)>0 AS artifact
                FROM native_sessions WHERE scope=? AND harness='codex'""", (scope,)).fetchone()
            source = json.loads(saved['state']) if saved else {}
            local = checkpoint.get('codex_node') == node and checkpoint.get('harness', 'codex') == 'codex'
            if checkpoint.get('thread_id') and not local:
                if source.get('thread_id') != checkpoint['thread_id']:
                    return False
            if not local and saved and (not _safe(source) or saved['node'] != node and not saved['artifact']):
                return False
            resume = checkpoint if local else source
            restriction = {}
            if resume.get('thread_id'):
                restriction['provider'] = digest(resume.get('codex_provider_identity') or 'openai')
                if (local or not saved['artifact']) and resume.get('codex_auth_home'):
                    restriction['home'] = digest(resume['codex_auth_home'])
            context = json.loads(row['context'])
            rating = {'governance': _rating(context['governance'])} if 'governance' in context else {}
            task = {'id': row['id'], 'epoch': row['epoch'], 'status': row['status'],
                    'scope': row['scope'], 'required': json.loads(row['required']), 'context': rating}
            return {'task': task, 'policy_sha256': wait['policy_sha256'],
                    'rating_sha256': wait['rating_sha256'], 'route_keys': free, 'resume': restriction}
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            return False

    def heartbeat(self, store, node, capabilities):
        """Short-lived, scoped probes only. Revalidate under the real claim lock."""
        with store.transaction() as db:
            now = store.clock()
            leader = db.execute('SELECT * FROM leader').fetchone()
            rows = db.execute("""SELECT t.* FROM tasks t JOIN meta m ON m.key=? || t.id
                WHERE t.status IN ('pending','waiting_backend') OR
                      (t.status IN ('running','waiting_auth') AND t.deadline<=?)
                ORDER BY t.created,t.id""", (PREFIX, now)).fetchall()
            self.probes[node] = {}
            if not rows:
                return []
            start = self.offset.get(node, 0) % len(rows)
            result = []
            for index in range(start, start + len(rows)):
                row = rows[index % len(rows)]
                required = set(json.loads(row['required']))
                if (not required.issubset(capabilities)
                        or 'leader' in required and (leader['node'] != node or leader['deadline'] <= now)):
                    continue
                check = self._check(db, row, node, now)
                if not check:
                    continue
                stamp = secrets.token_hex(16)
                self.probes[node][stamp] = (now, digest(check), ())
                result.append(dict(check, stamp=stamp))
                if len(result) == MAX_CHECKS:
                    break
            self.offset[node] = index + 1
            return result

    def ready(self, store, node, answers):
        if node not in self.settings or not isinstance(answers, list) or len(answers) > MAX_CHECKS:
            raise ValueError('invalid_model_recovery_readiness')
        with store.transaction():
            probes = self.probes.get(node, {})
            for answer in answers:
                if (not isinstance(answer, dict) or set(answer) != {'stamp', 'route_keys'}
                        or not isinstance(answer['stamp'], str)
                        or not isinstance(answer['route_keys'], list) or len(answer['route_keys']) > 256
                        or not all(_hash(key) for key in answer['route_keys'])):
                    raise ValueError('invalid_model_recovery_readiness')
                if answer['stamp'] in probes:
                    observed, version, _ = probes[answer['stamp']]
                    probes[answer['stamp']] = observed, version, answer['route_keys']
            return {'ok': True}

    def admit(self, db, row, node, now):
        """None preserves legacy scheduling. False skips before consuming an epoch."""
        if row['status'] not in ('pending', 'waiting_backend', 'running', 'waiting_auth'):
            return None
        check = self._check(db, row, node, now)
        if not check:
            return check
        for observed, version, keys in self.probes.get(node, {}).values():
            if keys and 0 <= now - observed < CHECK_TTL and version == digest(check):
                routes = sorted(set(keys).intersection(check['route_keys']))
                if routes:
                    return dict(policy_sha256=check['policy_sha256'],
                                rating_sha256=check['rating_sha256'], route_keys=routes)
        return False

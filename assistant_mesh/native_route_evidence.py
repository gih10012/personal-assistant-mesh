"""Opt-in advice from one authorized native Codex subscription profile."""
import argparse
import fcntl
import json
import os
import re
import socket
import stat
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from .ai_egress import model_network_env
from .frontier_refresh import digest, encoded, identifier
from .leader_governance import quota_snapshot
from .model_frontier import MAX_BENCHMARK_AGE, _number
from .provider import _checked_path
from .provider_runtime import _fingerprint, _owner_bytes, _unique_object
from .reasoning import read_model_catalog, validate_selection


SCHEMA = 'native-codex-route/1'
NATIVE_FIELDS = {'executable', 'auth_home', 'strict_auth_home', 'egress_id', 'network_env_file'}
MAX_EVIDENCE_BYTES = 128 * 1024
SAFETY = dict(inference_started=False, live_dispatch_authorized=False, automatic_fallback_started=False)


def _private_json(path):
    return json.loads(_owner_bytes(path, MAX_EVIDENCE_BYTES, 'native_route_file_unavailable').decode('utf8'),
                      object_pairs_hook=_unique_object)


def _native_config(value):
    if (not isinstance(value, dict) or value.get('strict_auth_home') is not True
            or value.get('model_provider', 'openai') != 'openai'
            or value.get('cost_policy', 'existing_subscription') != 'existing_subscription'
            or any(value.get(key) for key in ('provider_file', 'provider_env_file'))):
        raise ValueError('native_route_official_profile_required')
    native = {key: value[key] for key in NATIVE_FIELDS if key in value}
    for key in ('executable', 'auth_home', 'network_env_file'):
        if key in ('executable', 'auth_home') or key in native:
            path = Path(native[key])
            if not path.is_absolute() or str(path.resolve(strict=True)) != str(path):
                raise ValueError('native_route_direct_path_required')
    return native


def _profile_binding(native):
    if any(name in os.environ for name in ('OPENAI_API_KEY', 'CODEX_API_KEY', 'OPENAI_BASE_URL')):
        raise ValueError('native_route_ambient_provider_override')
    root = Path(native['auth_home'])
    executable = Path(native['executable']).lstat()
    home = root.lstat()
    if (not stat.S_ISREG(executable.st_mode) or executable.st_uid not in (0, os.getuid())
            or executable.st_mode & 0o022 or not executable.st_mode & 0o111
            or not stat.S_ISDIR(home.st_mode) or home.st_uid != os.getuid() or home.st_mode & 0o022):
        raise ValueError('native_route_untrusted_profile')
    files = []
    for name in ('auth.json', 'config.toml'):
        try:
            entry = (root / name).lstat()
        except FileNotFoundError:
            if name != 'config.toml':
                raise
            continue
        unsafe_permissions = 0o077 if name == 'auth.json' else 0o022
        if (not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.getuid() or entry.st_nlink != 1
                or entry.st_mode & unsafe_permissions):
            raise ValueError('native_route_untrusted_profile')
        files.append((name, _fingerprint(entry)))  # File metadata only. Never parse credentials.
    return digest(dict(host=socket.gethostname(), native=native, files=files,
                       executable=_fingerprint(executable), home=(home.st_dev, home.st_ino),
                       egress=model_network_env(native, os.environ)))


def authority(path):
    value = _private_json(path)
    fields = {'schema', 'node_id', 'route_id', 'harness', 'native', 'account_id', 'user_id',
              'plan_type', 'allowed_scopes', 'cost_policy', 'paid_fallback', 'auto_reload', 'ttl_seconds'}
    if (not isinstance(value, dict) or set(value) != fields or value['schema'] != SCHEMA
            or value['harness'] != 'codex' or value['cost_policy'] != 'existing_subscription'
            or value['paid_fallback'] is not False or value['auto_reload'] is not False
            or type(value['ttl_seconds']) is not int or not 1 <= value['ttl_seconds'] <= 600
            or not isinstance(value['native'], dict) or set(value['native']) - NATIVE_FIELDS
            or not isinstance(value['allowed_scopes'], list) or not 1 <= len(value['allowed_scopes']) <= 16):
        raise ValueError('native_route_authority_invalid')
    for name in ('node_id', 'route_id', 'account_id', 'user_id', 'plan_type'):
        identifier(value[name])
    if value['plan_type'] in ('free', 'unknown'):
        raise ValueError('native_route_included_subscription_required')
    for scope in value['allowed_scopes']:
        identifier(scope)
    native = _native_config(value['native'])
    return value, native, _profile_binding(native)


def _account(value, settings):
    routing = value.get('workspaceRouting') or {}
    origin = urlsplit(routing.get('backendOrigin') or '')
    account = value.get('account') or {}
    return (value.get('requiresOpenaiAuth') is True
            and account.get('type') == 'chatgpt' and account.get('planType') == settings['plan_type']
            and routing.get('chatgptAccountId') == settings['account_id']
            and value.get('userId') == settings['user_id']
            and origin.scheme == 'https' and origin.netloc == 'chatgpt.com'
            and not (origin.query or origin.fragment))


def _quota(value, settings, now):
    result = quota_snapshot(value, now)
    buckets = value.get('rateLimitsByLimitId')
    general = buckets.get('codex', {}) if isinstance(buckets, dict) else value.get('rateLimits', {})
    general = general if isinstance(general, dict) else {}
    if value.get('accountId') != settings['account_id']:
        return dict(status='quota_account_unconfirmed', observed_at=now, windows=[])
    if (result['status'] == 'exhausted' or value.get('ordinaryUsageAllowed') is False
            or general.get('rateLimitReachedType') is not None or general.get('spendControlReached') is True):
        result['status'] = 'quota_exhausted'
    elif result['status'] != 'available' or value.get('ordinaryUsageAllowed') is not True:
        result['status'] = 'quota_unconfirmed'
    result['models'] = {}
    for key, row in buckets.items() if isinstance(buckets, dict) else ():
        if key == 'codex' or not isinstance(row, dict):
            continue
        model = row.get('normalModelSlug') or key
        if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', model):
            continue
        specific = quota_snapshot({'rateLimits': dict(row, limitId='codex')}, now)
        limited = (specific['status'] != 'available' or row.get('rateLimitReachedType') is not None
                   or row.get('spendControlReached') is True)
        item = result['models'].setdefault(model, dict(limited=False, windows=[]))
        item['limited'] = item['limited'] or limited
        item['windows'].extend(specific['windows'])
    return result


def _visible_variants(catalog):
    variants = {}
    for row in catalog:
        if not isinstance(row, dict) or row.get('hidden') is not False or row.get('availabilityNux') is not None:
            continue
        model = row.get('model')
        if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', model):
            continue
        try:
            selection = validate_selection(catalog, model, row.get('defaultReasoningEffort'))
        except ValueError:
            continue
        variants[model] = dict(efforts=selection['supported_reasoning_efforts'], catalog_sha256=selection['catalog_sha256'])
    if len(variants) > 256:
        raise ValueError('native_route_catalog_limit')
    return variants


def observe(settings, native, binding, *, backend=None, clock=time.time):
    if backend is None:
        from .codex import Codex
        backend = Codex
    started = clock()
    receipt = dict(SAFETY, schema=SCHEMA, node_id=settings['node_id'], route_id=settings['route_id'],
                   harness='codex', authority_sha256=digest(settings), profile_sha256=binding,
                   started_at=started, status='native_rpc_unavailable')
    try:
        agent = backend(dict(native, native_memories=False, native_plan_tool=False))
        try:
            account = agent.rpc('account/read', {'refreshToken': False})
            receipt['account'] = dict(observed_at=clock(), verified=_account(account, settings))
            if receipt['account']['verified']:
                try:
                    raw = agent.rpc('account/rateLimits/read', {'excludeResetCreditDetails': True})
                    receipt['quota'] = _quota(raw, settings, clock())
                except (OSError, ValueError, TypeError, AttributeError, KeyError):
                    receipt['quota'] = dict(status='quota_unconfirmed', observed_at=clock(), windows=[])
                variants = _visible_variants(read_model_catalog(agent.rpc))
                receipt['catalog'] = dict(observed_at=clock(), variants=variants)
                quota_status = receipt['quota']['status']
                receipt['status'] = ('included_quota_observed' if quota_status == 'available' else quota_status)
                if not variants:
                    receipt['status'] = 'catalog_no_supported_variants'
            else:
                receipt['status'] = 'account_identity_unconfirmed'
        finally:
            agent.close()
        if _profile_binding(native) != binding:
            receipt['status'] = 'profile_changed_during_observation'
    except (OSError, ValueError, TypeError, AttributeError, KeyError):
        receipt['status'] = 'native_rpc_unavailable'
    receipt['observed_at'] = clock()
    receipt['expires_at'] = min([started + settings['ttl_seconds']] + [
        row['resets_at'] for row in receipt.get('quota', {}).get('windows', []) if row.get('resets_at') is not None])
    receipt['receipt_sha256'] = digest(receipt)
    return receipt


def _verified_receipt(path):
    receipt = _private_json(path)
    recorded = receipt.pop('receipt_sha256')
    if receipt.get('schema') != SCHEMA or digest(receipt) != recorded:
        raise ValueError('native_route_receipt_invalid')
    receipt['receipt_sha256'] = recorded
    return receipt


def _worker_binding(config, settings, native):
    if 'codex' not in config and 'node_id' not in config:
        return True  # Standalone CLI uses the explicit owner manifest as its binding.
    if config.get('node_id') != settings['node_id'] or not isinstance(config.get('codex'), dict):
        return False
    base = config['codex']
    accounts = config.get('codex_accounts')
    profiles = [base] if accounts is None else [dict(base, **dict(entry, strict_auth_home=True)) for entry in accounts]
    for profile in profiles:
        try:
            if _native_config(profile) == native:
                return True
        except (OSError, KeyError, ValueError, TypeError):
            continue
    return False


def add_candidates(config, snapshot, candidates, requirements, policy, now):
    """Add exact observed native variants to the existing benchmark comparison."""
    report = dict(SAFETY, status='native_route_evidence_unavailable')
    try:
        settings, native, binding = authority(config['model_native_route_config'])
        receipt = _verified_receipt(config['model_native_route_file'])
        harness = requirements.get('required_harness', config.get('harness'))
        if harness is None and ('codex' in config or 'node_id' in config):
            return candidates, dict(report, status='harness_unconfirmed')
        if harness not in (None, 'codex') or config.get('harness', 'codex') != 'codex':
            return candidates, dict(report, status='harness_mismatch')
        if (receipt['authority_sha256'] != digest(settings) or receipt['profile_sha256'] != binding
                or not _worker_binding(config, settings, native)
                or any(receipt[key] != settings[key] for key in ('node_id', 'route_id', 'harness'))):
            return candidates, dict(report, status='native_route_binding_mismatch')
        status = receipt['status']
        report.update({key: receipt[key] for key in
                       ('node_id', 'route_id', 'harness', 'observed_at', 'expires_at', 'receipt_sha256')})
        report.update(status=status, inference_available_verified=False,
                      data_scope=requirements.get('data_scope', 'public_synthetic'))
        if not (_number(receipt['started_at']) and _number(receipt['observed_at']) and _number(receipt['expires_at'])
                and receipt['started_at'] <= receipt['observed_at'] <= now < receipt['expires_at']
                <= receipt['started_at'] + settings['ttl_seconds']):
            report['status'] = 'native_route_evidence_expired_or_inconsistent'
        catalog = receipt.get('catalog', {})
        variants = catalog.get('variants', {})
        report['matched_variants'] = 0
        if not variants:
            return candidates, report
        benchmark_at = snapshot.get('observed_at')
        max_benchmark_age = policy.get('benchmark_max_age_seconds', MAX_BENCHMARK_AGE)
        benchmark_current = _number(benchmark_at) and 0 <= now - benchmark_at < max_benchmark_age
        if report['status'] == 'included_quota_observed' and not benchmark_current:
            report['status'] = 'aa_benchmark_expired_or_unconfirmed'
        if report['status'] == 'included_quota_observed' and not (
                receipt['account']['verified'] is True
                and receipt['started_at'] <= receipt['account']['observed_at'] <= receipt['quota']['observed_at']
                <= catalog['observed_at'] <= receipt['observed_at']):
            report['status'] = 'native_route_evidence_expired_or_inconsistent'
        valid = report['status'] == 'included_quota_observed'
        model_quotas = receipt['quota'].get('models', {})
        ref = 'native-codex-route:' + receipt['receipt_sha256']
        extra, blocked_models = [], set()
        seen = {candidate['candidate_id'] for candidate in candidates}
        for point in snapshot['points']:
            measured = point['pair']
            model, effort = measured['model'], measured['reasoning_effort']
            if (measured['provider'] != 'openai' or measured['endpoint_id'] != 'aa-public-model-page'
                    or effort not in variants.get(model, {}).get('efforts', [])):
                continue
            identity = 'native-codex:{}:{}:{}'.format(settings['route_id'], model, effort)
            if identity in seen or len(candidates) + len(extra) >= 256:
                continue
            seen.add(identity)
            model_quota = model_quotas.get(model, {})
            expiry = min([receipt['expires_at']] + [row['resets_at'] for row in model_quota.get('windows', [])
                                                    if row.get('resets_at') is not None])
            if benchmark_current:
                expiry = min(expiry, benchmark_at + max_benchmark_age)
            available = valid and model_quota.get('limited') is not True and now < expiry
            if valid and not available:
                blocked_models.add(model)
            observation = dict(verified=available, evidence_ref=ref,
                               observed_at=receipt['observed_at'], expires_at=expiry)
            pair = dict(measured, provider='codex', endpoint_id=settings['route_id'])
            extra.append(dict(candidate_id=identity, benchmark_point_id=point['point_id'], pair=pair,
                equivalence=dict(state='assumed', evidence_ref=point['evidence_ref']),
                availability=dict(observation, available=available), capabilities=[],
                cost=dict(observation, policy='existing_subscription', effective_cost_usd=0,
                          authorized=available, quota_available=available, paid_fallback=False, auto_reload=False),
                privacy=dict(observation, allowed_scopes=settings['allowed_scopes'])))
        report.update(matched_variants=len(extra), models_with_limited_or_unknown_quota=sorted(blocked_models))
        if not extra and report['status'] == 'included_quota_observed':
            report['status'] = 'native_catalog_has_no_matching_aa_variants'
        return candidates + extra, report
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return candidates, dict(SAFETY, status='native_route_evidence_unavailable')


def _write_receipt(path, config_path, settings, native, binding):
    path = Path(path)
    if path == Path(config_path) or path.parent == Path(native['auth_home']) or path.suffix != '.json':
        raise ValueError('native_route_receipt_path_invalid')
    lock = _checked_path(path.with_name(path.name + '.lock'), create=True)
    with os.fdopen(os.open(lock, os.O_RDWR | os.O_NOFOLLOW), 'rb') as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.lexists(path):
            previous = _verified_receipt(path)
            if any(previous[key] != settings[key] for key in ('node_id', 'route_id', 'harness')):
                raise ValueError('native_route_receipt_binding_mismatch')
        receipt = observe(settings, native, binding)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=str(path.parent), delete=False) as output:
                temporary = output.name
                output.write(encoded(receipt))
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, str(path))
            temporary = None
            directory = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary is not None:
                os.unlink(temporary)
        return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description='Record read-only native Codex subscription advice evidence')
    parser.add_argument('--config', required=True)
    parser.add_argument('--output', required=True)
    args = parser.parse_args(argv)
    try:
        settings, native, binding = authority(args.config)
        receipt = _write_receipt(args.output, args.config, settings, native, binding)
        print(json.dumps(dict(SAFETY, status=receipt['status'], observed_at=receipt['observed_at'],
                              expires_at=receipt['expires_at'], receipt_sha256=receipt['receipt_sha256'])))
        return 0 if receipt['status'] == 'included_quota_observed' else 2
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        print(json.dumps(dict(SAFETY, status='native_route_observation_unavailable')))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())

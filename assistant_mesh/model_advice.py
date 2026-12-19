"""Optional local model advice, not dispatch or a native-feature gate.

Only a privately installed evidence file supplies benchmark and route facts.
Task arguments can express requirements, never credentials or evidence claims.
No provider is contacted and no existing operation is changed by this module.
"""
import json
import hashlib
import time

from .model_frontier import _number, _text, advise_models
from .provider_runtime import _owner_bytes, _unique_object


REQUIREMENTS = frozenset(('max_incremental_spend_usd', 'min_intelligence_score',
    'max_latency_seconds', 'min_context_tokens', 'min_task_quality',
    'required_capabilities', 'prefer', 'data_scope', 'operation_state', 'required_harness'))


def _availability_notice(evidence, now):
    if evidence is None:
        return 'not_observed'
    if (not isinstance(evidence, dict) or evidence.get('verified') is not True
            or not _text(evidence.get('evidence_ref'))
            or not _number(evidence.get('observed_at'))
            or not _number(evidence.get('expires_at'))
            or evidence['observed_at'] >= evidence['expires_at']
            or type(evidence.get('available')) is not bool):
        return 'unusable'
    if evidence['observed_at'] > now:
        return 'future_observation'
    if now >= evidence['expires_at']:
        return 'expired'
    return 'explicitly_unavailable' if evidence['available'] is False else 'unusable'


def model_advice(config, requirements=None, now=None, *, _route_notices=None):
    """Read bounded owner evidence; return fixed failures without private text.

    ``operation_state`` is an advisory claim, not an authority observation.
    Even ``new`` and a recommendation cannot authorize execution/replay. The
    existing task/provider journals remain the execution authority.
    """
    base = dict(native_features_restricted=False, live_dispatch_authorized=False,
                operation_replayed=False, automatic_fallback_started=False)
    path = config.get('model_advice_file')
    refresh_dir = config.get('model_refresh_dir')
    if path is None and refresh_dir is None:
        return dict(base, status='not_configured', recommendation=None)
    if (requirements is not None and (not isinstance(requirements, dict)
            or set(requirements) - REQUIREMENTS)):
        return dict(base, status='invalid_requirements', recommendation=None)
    try:
        refresh = None
        if refresh_dir is not None:
            # Local read only. A due/stale package never starts fetching,
            # changes a model or refreshes older cost/quality/route timestamps.
            from .frontier_refresh import latest_advice
            try:
                value, refresh = latest_advice(refresh_dir, now=now)
            except Exception:
                if path is None:
                    raise
                refresh = dict(status='unavailable', sources=[], local_metadata=[],
                               native_features_restricted=False)
        if path is not None:
            raw = _owner_bytes(path, 1024 * 1024, 'model_evidence_unavailable')
            value = json.loads(raw.decode('utf8'), object_pairs_hook=_unique_object)
        if (not isinstance(value, dict)
                or set(value) != {'schema', 'snapshot', 'candidates', 'requirements', 'policy'}
                or value['schema'] != 1 or type(value['schema']) is not int
                or not isinstance(value['snapshot'], dict)
                or not isinstance(value['snapshot'].get('points'), list)
                or len(value['snapshot']['points']) > 256
                or not isinstance(value['candidates'], list) or len(value['candidates']) > 256
                or not isinstance(value['requirements'], dict)
                or set(value['requirements']) - REQUIREMENTS):
            raise ValueError('invalid_owner_model_evidence')
        selected = dict(value['requirements'])
        selected.update(requirements or {})
        sampled = time.time() if now is None else now
        candidates = value['candidates']
        native = None
        if 'model_native_route_config' in config or 'model_native_route_file' in config:
            from .native_route_evidence import add_candidates
            candidates, native = add_candidates(config, value['snapshot'], candidates, selected, value['policy'], sampled)
        advice = advise_models(value['snapshot'], candidates, selected, value['policy'], sampled)
        if refresh is not None:
            advice['frontier_refresh'] = refresh
        if native is not None:
            advice['native_route_evidence'] = native
        if refresh is not None or native is not None:
            advice['decision_sha256_scope'] = ('model_frontier decision only; refresh metadata excluded'
                if native is None else 'model_frontier decision only; refresh and native observation metadata excluded')
            advice['advice_sha256'] = hashlib.sha256(json.dumps(advice, ensure_ascii=False,
                sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf8')).hexdigest()
        if _route_notices is not None:
            blocked = {row['candidate_id'] for row in advice['records']
                       if 'route_not_currently_available' in row['reasons']}
            _route_notices.extend(
                {'candidate_id': candidate['candidate_id'],
                 'state': _availability_notice(candidate.get('availability'), advice['observed_at'])}
                for candidate in candidates if candidate['candidate_id'] in blocked)
        return advice
    except Exception:
        # Missing/stale/unusable evidence never blocks Shell or opens a model
        # call, changes auth/provider, or exposes exception paths/source text.
        return dict(base, status='evidence_unavailable_or_invalid', recommendation=None)


def advice_summary(advice):
    """Small prompt projection; the full immutable decision remains queryable."""
    keys = ('status', 'recommendation', 'observed_at', 'source', 'cost_scenario',
            'warnings', 'decision_sha256', 'live_dispatch_authorized',
            'native_features_restricted', 'operation_replayed', 'automatic_fallback_started',
            'decision_sha256_scope', 'advice_sha256')
    summary = {key: advice[key] for key in keys if key in advice}
    records = advice.get('records', [])
    shortlist = advice.get('owner_scenario_frontier_candidate_ids', [])
    rank = {identity: index for index, identity in enumerate(shortlist)}
    ordered = sorted(records, key=lambda row: (
        row['candidate_id'] != advice.get('recommendation'),
        rank.get(row['candidate_id'], len(rank)),
        row.get('benchmark_point_id') is None, row['candidate_id']))
    summary.update(records=ordered[:8], records_total=len(records), records_truncated=len(records) > 8,
                   decision_sha256_scope=advice.get('decision_sha256_scope',
                       'complete unprojected advice; summary is not the hashed decision'))
    refresh = advice.get('frontier_refresh')
    if isinstance(refresh, dict):
        summary['frontier_refresh'] = {key: refresh[key] for key in
            ('request_id', 'status', 'observed_at', 'next_due_at', 'retry_at', 'due',
             'receipt_sha256', 'model_evidence_sha256', 'numeric_benchmark_imported', 'latest_attempt') if key in refresh}
        summary['frontier_refresh']['source_counts'] = {
            'total': len(refresh.get('sources', [])),
            'fresh': sum(source.get('fresh') is True for source in refresh.get('sources', []))}
    if 'native_route_evidence' in advice:
        summary['native_route_evidence'] = advice['native_route_evidence']
    return summary


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='Read-only local model advice; no dispatch')
    parser.add_argument('--evidence-file')
    parser.add_argument('--refresh-dir')
    parser.add_argument('--requirements-file')
    parser.add_argument('--route-evidence', action='store_true',
                        help='Wrap unchanged advice with read-only route availability notices')
    parser.add_argument('--native-route-config')
    parser.add_argument('--native-route-file')
    args = parser.parse_args(argv)
    if args.evidence_file is None and args.refresh_dir is None:
        parser.error('one of --evidence-file or --refresh-dir is required')
    if bool(args.native_route_config) != bool(args.native_route_file):
        parser.error('--native-route-config and --native-route-file are required together')
    notices = [] if args.route_evidence else None
    try:
        requirements = None
        if args.requirements_file:
            raw = _owner_bytes(args.requirements_file, 65536, 'requirements_unavailable')
            requirements = json.loads(raw.decode('utf8'), object_pairs_hook=_unique_object)
        config = {}
        if args.evidence_file is not None:
            config['model_advice_file'] = args.evidence_file
        if args.refresh_dir is not None:
            config['model_refresh_dir'] = args.refresh_dir
        if args.native_route_config is not None:
            config.update(model_native_route_config=args.native_route_config, model_native_route_file=args.native_route_file)
        output = model_advice(config, requirements, _route_notices=notices)
    except Exception:
        output = dict(status='invalid_requirements', recommendation=None,
                      native_features_restricted=False, live_dispatch_authorized=False,
                      operation_replayed=False, automatic_fallback_started=False)
    report = output if notices is None else {'decision': output, 'route_availability': notices}
    print(json.dumps(report, ensure_ascii=False, allow_nan=False))
    return 1 if output['status'] in ('invalid_requirements', 'evidence_unavailable_or_invalid') else 0


if __name__ == '__main__':
    raise SystemExit(main())

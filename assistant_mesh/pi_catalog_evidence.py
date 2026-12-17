"""Read a previously projected Pi catalog offline; never start its runtime."""
import json
import math


MAX_CATALOG_BYTES = 256 * 1024
MAX_CATALOG_ROWS = 512
_SOURCE = 'pi_configured_catalog'
_API_LABELS = frozenset(('openai-responses', 'openai-completions', 'anthropic-messages'))
_COST_FIELDS = ('input', 'output', 'cacheRead', 'cacheWrite')


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('pi_catalog_evidence_invalid')
        result[key] = value
    return result


def _nonfinite(constant):
    raise ValueError('pi_catalog_evidence_invalid')


def _row(position, value):
    if not isinstance(value, dict) or not all(isinstance(value.get(k), str) and value[k]
                                              for k in ('id', 'provider')):
        raise ValueError('pi_catalog_evidence_invalid')
    api = value.get('api')
    api = api if isinstance(api, str) and api in _API_LABELS else None
    declared = value.get('declared_cost', {})
    if not isinstance(declared, dict):
        raise ValueError('pi_catalog_evidence_invalid')
    allowed_cost = {}
    for key in _COST_FIELDS:
        if key not in declared:
            continue
        cost = declared[key]
        if type(cost) not in (int, float) or cost < 0 or (type(cost) is float and not math.isfinite(cost)):
            raise ValueError('pi_catalog_evidence_invalid')
        allowed_cost[key] = cost
    row = {
        'catalog_position': position,
        'declared_protocol': api if api is not None else 'unknown_or_redacted',
        'declared_cost_status': 'declared' if allowed_cost else 'unknown',
        'declared_cost': allowed_cost,
    }
    for key in ('contextWindow', 'maxTokens'):
        if type(value.get(key)) is int and value[key] > 0:
            row[key] = value[key]
    if type(value.get('reasoning')) is bool:
        row['reasoning_declared'] = value['reasoning']
    if isinstance(value.get('input'), list):
        row['input_declared'] = [kind for kind in ('text', 'image') if kind in value['input']]
    return row


def summarize_catalog(raw):
    """Only fixed labels and bounded numeric/boolean catalog declarations escape."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_CATALOG_BYTES:
        raise ValueError('pi_catalog_evidence_invalid')
    value = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_object, parse_constant=_nonfinite)
    if (not isinstance(value, dict) or value.get('source') != _SOURCE
            or value.get('live_auth_verified') is not False or value.get('inference_verified') is not False
            or not isinstance(value.get('models'), list) or len(value['models']) > MAX_CATALOG_ROWS):
        raise ValueError('pi_catalog_evidence_invalid')
    return {
        'status': 'ok',
        'source': _SOURCE,
        'scope': 'offline_unverified_catalog_projection',
        'freshness': 'unknown_no_trusted_capture_time',
        'observed': {
            'effective_cost': 'unknown', 'authentication': 'unknown', 'inference': 'unknown',
            'tool_round_trip': 'unknown', 'privacy': 'unknown',
        },
        'catalog_rows': [_row(i, row) for i, row in enumerate(value['models'], 1)],
    }

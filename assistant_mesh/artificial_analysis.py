"""Read published Intelligence Index chart rows from an Artificial Analysis model page."""
import json
import math
import re
from html.parser import HTMLParser

from .provider_runtime import _unique_object


class _ModelPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_script = False
        self.frames = []
        self.versions = set()

    def handle_starttag(self, tag, attrs):
        if tag == 'script':
            self.in_script = True

    def handle_endtag(self, tag):
        if tag == 'script':
            self.in_script = False

    def handle_data(self, data):
        if self.in_script:
            match = re.fullmatch(r'self\.__next_f\.push\((\[1,\s*".*"\])\)', data.strip())
            if match:
                self.frames.append(json.loads(match[1])[1])
        else:
            self.versions.update(re.findall(
                r'Artificial Analysis Intelligence Index (v\d+\.\d+(?:\.\d+)?)\b', data))


def model_rows(data, release_slug):
    """Require the version and selected release's structured rows in one page."""
    page = _ModelPage()
    page.feed(data.decode('utf8'))
    page.close()
    if len(page.versions) != 1:
        raise ValueError('aa_index_version_unavailable')
    rows = []
    for line in ''.join(page.frames).split('\n'):
        if '"initialModels"' not in line:
            continue
        _, _, payload = line.partition(':')
        pending = [json.loads(payload, object_pairs_hook=_unique_object)]
        while pending:
            node = pending.pop()
            if isinstance(node, list):
                pending.extend(node)
            elif isinstance(node, dict):
                chart = node.get('initialModels')
                if isinstance(chart, list) and 'defaultModels' in node:
                    rows.extend(row for row in chart if isinstance(row, dict)
                                and isinstance(row.get('release'), dict)
                                and row['release'].get('slug') == release_slug)
                pending.extend(node.values())
    if not rows or len(rows) > 64:
        raise ValueError('aa_model_chart_unavailable')
    points, seen = [], set()
    for row in rows:
        slug, creator = row.get('slug'), row.get('creator')
        effort = row.get('effort')
        effort = effort.get('slug') if isinstance(effort, dict) else None
        if (not isinstance(slug, str) or not re.fullmatch(r'[a-z0-9-]{1,128}', slug)
                or not isinstance(creator, dict) or not isinstance(creator.get('slug'), str)
                or not re.fullmatch(r'[a-z0-9-]{1,64}', creator['slug'])
                or (effort is not None and (not isinstance(effort, str)
                                           or not re.fullmatch(r'[a-z0-9-]{1,32}', effort)))
                or (creator['slug'], effort) in seen):
            raise ValueError('aa_model_variant_unavailable')
        seen.add((creator['slug'], effort))
        score = row.get('intelligenceIndex')
        price = row.get('intelligenceIndexCostPerTask')
        cost = (price['cost'].get('total') if isinstance(price, dict)
                and isinstance(price.get('cost'), dict) else None)
        if score is not None and (type(score) not in (int, float) or not 0 <= score <= 100):
            raise ValueError('aa_score_invalid')
        if cost is not None and (type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0):
            raise ValueError('aa_cost_invalid')
        # AA keeps some unevaluated models in the chart. Keep the unknown value.
        points.append(dict(slug=slug, creator=creator['slug'], effort=effort,
                           intelligence_score=score, reference_cost_per_task_usd=cost))
    if not any(point['intelligence_score'] is not None and point['reference_cost_per_task_usd'] is not None
               for point in points):
        raise ValueError('aa_index_measurements_unavailable')
    return dict(methodology_version='Artificial Analysis Intelligence Index ' + page.versions.pop(),
                release=release_slug, points=points)

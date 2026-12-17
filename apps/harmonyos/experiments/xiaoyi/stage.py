"""Stage a source-only API26 experiment from committed public source; never build."""
import argparse
import io
import json
from pathlib import Path
import subprocess
import tarfile

APP = 'apps/harmonyos/'
EXPERIMENT = APP + 'experiments/xiaoyi/'
AUDITED_BASE = '20d91bf068daed46e0882f3ad84317287fa62e50'
BASE = ('AppScope', 'entry', 'hvigor', 'hvigorfile.ts', 'oh-package.json5', 'build-profile.json5')
READER = ('AmitaCurrentTask.ets', 'AmitaTaskStatusAbility.ets', 'TaskStatusStore.ets', 'TaskStatusWriter.ets', 'TaskStatusGeneration.ts')
SAVE = "    this.store.putSync('snapshot', JSON.stringify(snapshot)); await this.store.flush();"


def stage(repo, destination):
    if destination.exists() or destination.is_symlink():
        raise ValueError('destination must be new')
    head = subprocess.check_output(['git', 'rev-parse', '--verify', 'HEAD^{commit}'],
                                   cwd=repo, timeout=5, text=True).strip()
    base_paths = [APP + x for x in BASE]
    subprocess.run(['git', 'diff', '--quiet', AUDITED_BASE, head, '--', *base_paths],
                   cwd=repo, timeout=10, check=True)
    items = base_paths + [EXPERIMENT + 'TaskStatusProjection.ts']
    items += [EXPERIMENT + 'reader/' + x for x in READER]
    data = subprocess.check_output(['git', 'archive', head, '--', *items], cwd=repo, timeout=20)
    files = {}
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        for member in archive:
            if member.isdir():
                continue
            if not member.isfile() or member.size > 1024 * 1024:
                raise ValueError('unexpected staged member')
            rel = Path(member.name[len(APP):])
            if rel.suffix == '.md' or rel.name.endswith('.test.mjs'):
                continue
            if (not member.name.startswith(APP) or rel.is_absolute() or '..' in rel.parts
                    or any(part.startswith('.') for part in rel.parts)
                    or rel.name != 'LICENSE' and rel.suffix not in ('.ets', '.ts', '.json', '.json5', '.svg', '.png', '.cpp', '.h', '.hpp', '.txt', '.c')):
                raise ValueError('unexpected staged path')
            files[rel.as_posix()] = archive.extractfile(member).read()

    def rewrite(path, change):
        files[path] = change(files[path].decode()).encode()

    def manifest(raw):
        value = json.loads(raw)
        module = value['module']
        if any(a['name'] == 'AmitaTaskStatusAbility' for a in module['abilities']):
            raise ValueError('intent host already exists')
        original = next(a for a in module['abilities'] if a['name'] == module['mainElement'])
        module['abilities'].append({'name': 'AmitaTaskStatusAbility',
            'srcEntry': './ets/intents/AmitaTaskStatusAbility.ets', 'exported': False,
            'startWindowIcon': original['startWindowIcon'],
            'startWindowBackground': original['startWindowBackground']})
        return json.dumps(value, indent=2) + '\n'

    def profile(raw):
        value = json.loads(raw)
        products = [p for p in value['app']['products'] if p['name'] == 'ownerIme']
        if len(products) != 1 or products[0]['compileSdkVersion'] != '26.0.0' or value['app']['signingConfigs']:
            raise ValueError('unexpected source profile')
        product = dict(products[0], name='default')
        strict = product.setdefault('buildOption', {}).setdefault('strictMode', {})
        strict['useNormalizedOHMUrl'] = True
        value['app']['products'] = [product]
        value['modules'] = [{'name': 'entry', 'srcPath': './entry',
                             'targets': [{'name': 'default', 'applyToProducts': ['default']}]}]
        return json.dumps(value, indent=2) + '\n'

    def hook(raw):
        marker = '  async save(snapshot: WorkSnapshot): Promise<void> {\n' + SAVE
        if raw.count(marker) != 1:
            raise ValueError('work journal save anchor changed')
        return ("import { publishCommittedTaskStatus } from '../intents/TaskStatusWriter';\n"
                "import { taskStatusGeneration } from '../intents/TaskStatusGeneration';\n"
                + raw.replace(marker, '  async save(snapshot: WorkSnapshot): Promise<void> {\n'
                    + '    const statusGeneration = taskStatusGeneration.begin();\n' + SAVE
                    + '\n    await publishCommittedTaskStatus(this.context, snapshot, statusGeneration);'))

    rewrite('build-profile.json5', profile)
    rewrite('entry/src/main/module.json5', manifest)
    rewrite('entry/src/main/ets/platform/WorkClient.ets', hook)
    intent = 'entry/src/main/ets/intents/'
    base = 'experiments/xiaoyi/'
    projector = files.pop(base + 'TaskStatusProjection.ts').decode()
    anchor = '../../entry/src/main/ets/core/WorkProtocol'
    if projector.count(anchor) != 1:
        raise ValueError('projector type import changed')
    files[intent + 'TaskStatusProjection.ts'] = projector.replace(anchor, '../core/WorkProtocol').encode()
    for name in READER:
        source = files.pop(base + 'reader/' + name).decode()
        source = source.replace("'../TaskStatusProjection'", "'./TaskStatusProjection'")
        source = source.replace("'../../core/WorkProtocol'", "'../core/WorkProtocol'")
        files[intent + name] = source.encode()
    insight_profile = 'entry/src/main/resources/base/profile/insight_intent.json'
    if insight_profile in files:
        raise ValueError('intent profile already exists')
    # SDK API26 discovers decorator sources through this conventional module profile.
    files[insight_profile] = (json.dumps({'insightIntentsSrcEntry': [
        {'srcEntry': './ets/intents/AmitaCurrentTask.ets'}]}, indent=2) + '\n').encode()
    destination.mkdir(mode=0o700)
    for name, content in files.items():
        out = destination / name
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open('xb') as handle:
            handle.write(content)


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('destination', type=Path)
    stage(Path(__file__).resolve().parents[4], ap.parse_args().destination)

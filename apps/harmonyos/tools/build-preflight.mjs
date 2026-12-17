// Presence/config check only: never installs SDK, signs, pairs or downloads.
import { existsSync, readFileSync } from 'node:fs';
import { delimiter, join } from 'node:path';
import { fileURLToPath } from 'node:url';
const root = fileURLToPath(new URL('../', import.meta.url));
function locate(name) {
  const candidates = (process.env.PATH ?? '').split(delimiter).map(p => join(p, name));
  return candidates.some(p => existsSync(p));
}
const project = JSON.parse(readFileSync(join(root, 'build-profile.json5'), 'utf8'));
const selected = product => project.modules.filter(module => module.targets.some(target =>
  target.applyToProducts?.includes(product)));
const portable = selected('default');
const owner = selected('ownerIme');
if (portable.length !== 1 || portable[0].name !== 'portableentry' || portable[0].srcPath !== './portableentry'
    || owner.length !== 2 || !owner.some(module => module.name === 'entry' && module.srcPath === './entry')
    || !owner.some(module => module.name === 'phoneime' && module.srcPath === './phoneime')
    || project.modules.length !== 3 || project.modules.some(module =>
      module.targets.length !== 1 || module.targets[0].name !== 'default'
      || module.targets[0].applyToProducts?.length !== 1)) {
  throw new Error('invalid_harmony_product_module_boundary');
}
const manifest = JSON.parse(readFileSync(join(root, portable[0].srcPath, 'src/main/module.json5'), 'utf8')).module;
const moduleKeys = new Set(['name', 'type', 'description', 'mainElement', 'deviceTypes',
  'deliveryWithInstall', 'installationFree', 'pages', 'abilities', 'requestPermissions']);
const abilityKeys = new Set(['name', 'srcEntry', 'description', 'icon', 'label', 'exported', 'launchType',
  'startWindowIcon', 'startWindowBackground', 'skills']);
const ability = manifest.abilities?.[0];
const permissions = manifest.requestPermissions;
if (manifest.name !== portable[0].name || manifest.type !== 'entry'
    || Object.keys(manifest).some(key => !moduleKeys.has(key))
    || manifest.mainElement !== 'EntryAbility' || manifest.abilities?.length !== 1
    || ability?.name !== 'EntryAbility' || ability.srcEntry !== './ets/entryability/EntryAbility.ets'
    || Object.keys(ability).some(key => !abilityKeys.has(key))
    || permissions?.length !== 1 || permissions[0]?.name !== 'ohos.permission.INTERNET'
    || Object.keys(permissions[0]).length !== 1) {
  throw new Error('invalid_harmony_default_manifest_boundary');
}
const tools = { hvigor: locate('hvigorw') || locate('hvigor'), ohpm: locate('ohpm'), hdc: locate('hdc') };
const sdk = process.env.DEVECO_SDK_HOME || process.env.OHOS_SDK_HOME || '';
const sdkConfigured = sdk.length > 0 && existsSync(sdk);
const report = { kind: 'harmonyos-build-preflight/1', tools, sdk_configured: sdkConfigured,
  signing_configuration_empty: project.app.signingConfigs.length === 0,
  default_module: manifest.name, only_declared_permission: permissions.map(p => p.name),
  compile_attempted: false, hap_compiled: false, device_paired_or_installed: false,
  ready_for_owner_selected_build: tools.hvigor && tools.ohpm && sdkConfigured };
process.stdout.write(JSON.stringify(report) + '\n');
if (!report.ready_for_owner_selected_build) process.exitCode = 2;

import { execFileSync } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import { dirname, isAbsolute, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { need } from './codec.mjs';
import { digest, inspectSnapshotArtifact } from './loader-node.mjs';

const args = process.argv.slice(2);
need(args.length === 4 && args[0] === '--artifact-root' && args[2] === '--destination', 'explicit_builder_arguments');
const destination = args[3];
need(isAbsolute(destination), 'absolute_new_candidate_directory');
const upstream = inspectSnapshotArtifact(args[1]);
const source = dirname(fileURLToPath(import.meta.url));
const commit = execFileSync('git', ['rev-parse', 'HEAD'], { cwd: source, encoding: 'utf8' }).trim();
const configName = 'wrangler.snapshot-candidate.json';
const hostFiles = ['cloudflare-worker.mjs', 'codec.mjs', 'driver.mjs', 'http.mjs',
  'owner-fsm.mjs', 'protocol.mjs', 'snapshot.mjs', configName];
const outputs = hostFiles.map(name => [name, execFileSync('git',
  ['show', `${commit}:deploy/raft-voter/${name}`], { cwd: source })]);
for (const [name, data] of upstream.files) outputs.push([`artifact/${name}`, data]);
need(outputs.reduce((sum, [, data]) => sum + data.length, 0) <= 2 * 1024 * 1024, 'snapshot_candidate_size_budget');

const manifest = {
  format: 'amita-raft-voter-cloudflare-snapshot-candidate/1',
  source_commit: commit,
  upstream_commit: upstream.sourceCommit,
  upstream_manifest_sha256: upstream.manifestSha256,
  wrangler_config: configName,
  wasm_loaded_from: 'artifact/wasm/amita_raft_portability_bg.wasm',
  files: outputs.map(([path, data]) => ({ path, bytes: data.length, sha256: digest(data) })),
  cloudflare_deployed: false,
};
mkdirSync(destination, { mode: 0o700 });
for (const [name, data] of outputs) {
  const path = join(destination, name);
  mkdirSync(dirname(path), { mode: 0o700, recursive: true });
  writeFileSync(path, data, { mode: 0o600, flag: 'wx' });
}
writeFileSync(join(destination, 'CANDIDATE-MANIFEST.json'), JSON.stringify(manifest, null, 2) + '\n',
  { mode: 0o600, flag: 'wx' });
console.log(JSON.stringify({ destination, source_commit: commit, upstream_commit: upstream.sourceCommit,
  files: outputs.length, deployed: false }));

import { createHash } from 'node:crypto';
import { lstatSync, readFileSync } from 'node:fs';
import { dirname, isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { need } from './codec.mjs';

export const pins = JSON.parse(readFileSync(new URL('./artifact-pins.json', import.meta.url), 'utf8'));
export function regular(path, maximum = 4 * 1024 * 1024) {
  const stat = lstatSync(path);
  need(stat.isFile() && !stat.isSymbolicLink() && stat.size <= maximum, 'regular_bounded_public_artifact');
  return readFileSync(path);
}
export function digest(value) { return createHash('sha256').update(value).digest('hex'); }
export function inspectArtifact(root) {
  root = resolve(root);
  const manifest = JSON.parse(regular(join(root, 'HOSTED-MANIFEST.json'), 256 * 1024));
  need(manifest.format === 'amita-raft-hosted-build/1' && manifest.source_commit === pins.source_commit &&
    manifest.run_id === pins.run_id && manifest.repository === 'gih10012/personal-assistant-mesh', 'pinned_hosted_provenance');
  for (const [name, expected] of Object.entries(pins.files)) {
    const data = regular(join(root, name));
    need(digest(data) === expected && manifest.files.some(row => row.path === name && row.sha256 === expected && row.bytes === data.length),
      'pinned_public_artifact_changed');
  }
  const recovery = JSON.parse(regular(join(root, 'WASM-RECOVERY.json'), 8192));
  need(recovery.status === 'passed' && recovery.wasm_sha256 === pins.files['wasm/amita_raft_portability_bg.wasm'], 'original_wasm_receipt');
  return manifest;
}
export async function loadNodeVoter(root = join(dirname(fileURLToPath(import.meta.url)), 'artifact')) {
  inspectArtifact(root);
  return loadBindings(root);
}

// Both snapshot hosts pin the executable inputs independently of the local build manifest.
export function inspectSnapshotArtifact(root) {
  need(typeof root === 'string' && isAbsolute(root), 'absolute_snapshot_artifact_directory');
  const manifestBytes = regular(join(root, 'ARTIFACTS.json'), 65536);
  const manifest = JSON.parse(manifestBytes);
  need(manifest?.source?.commit === 'f6587b3d5636dd477b72369bc1d81de6ecb28849' &&
    Array.isArray(manifest.artifacts), 'snapshot_candidate_source');
  const files = {
    'wasm/package.json': '89c47db7851f89caec72da4f215ebc21cf1e294aeef3b45d2583562d846ab035',
    'wasm/amita_raft_portability.js': '78f513598c6dbfbe7a07f81f1811d55833bc9870f6763f41bdddcd924c5e8e14',
    'wasm/amita_raft_portability_bg.wasm': '4bfcd4104341102d6b743dd2c86d312560f7e8c0ca01d87a43495708d057067b',
  };
  const verifiedFiles = Object.entries(files).map(([name, hash]) => {
    const data = regular(join(root, name));
    need(digest(data) === hash && manifest.artifacts.some(row => row.path === name &&
      row.sha256 === hash && row.bytes === data.length), 'pinned_snapshot_candidate_changed');
    return [name, data];
  });
  return { sourceCommit: manifest.source.commit, manifestSha256: digest(manifestBytes), files: verifiedFiles };
}
export async function loadSnapshotCandidate(root) {
  inspectSnapshotArtifact(root);
  return loadBindings(root);
}
async function loadBindings(root) {
  const generated = await import(pathToFileURL(join(resolve(root), 'wasm/amita_raft_portability.js')).href);
  generated.initSync({ module: new WebAssembly.Module(regular(join(root, 'wasm/amita_raft_portability_bg.wasm'))) });
  return generated.Voter;
}

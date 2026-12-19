import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtempSync, readFileSync, rmSync, unlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { FileStore, sqliteStore } from './storage-node.mjs';

process.umask(0o077);
const storeUrl = new URL('./storage-node.mjs', import.meta.url).href;
const create = (directory, storage) => storage === 'sqlite' ? sqliteStore(directory) : new FileStore(directory);
const childSource = `
import { FileStore, sqliteStore } from ${JSON.stringify(storeUrl)};
process.umask(0o077);
const [directory, storage] = process.argv.slice(1);
const store = storage === 'sqlite' ? await sqliteStore(directory) : new FileStore(directory);
await store.save({ original: storage });
console.log('ready');
setInterval(() => {}, 1000);
`;

function privateDirectory(t) {
  const directory = mkdtempSync(join(tmpdir(), 'amita-voter-lock-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  return directory;
}

for (const storage of ['file', 'sqlite']) test(`${storage} storage excludes a second writer and reopens after SIGKILL`, { timeout: 10000 }, async t => {
  const directory = privateDirectory(t);
  const marker = join(directory, 'voter.lock');
  const child = spawn(process.execPath, ['--input-type=module', '-e', childSource, directory, storage],
    { stdio: ['ignore', 'pipe', 'pipe'] });
  const stopped = once(child, 'close');
  t.after(async () => { child.kill('SIGKILL'); await stopped; });
  await Promise.race([
    once(child.stdout, 'data').then(([chunk]) => assert.equal(chunk.toString(), 'ready\n')),
    stopped.then(() => assert.fail('voter failed before holding the store')),
  ]);
  const active = readFileSync(marker, 'utf8');
  assert.equal(JSON.parse(active).format, 'amita-raft-storage-lock/2');
  assert.throws(() => new FileStore(directory), /storage_lock_busy/);
  assert.throws(() => writeFileSync(marker, '{}', { flag: 'wx' }), { code: 'EEXIST' });
  assert.equal(readFileSync(marker, 'utf8'), active);

  child.kill('SIGKILL');
  const [, signal] = await stopped;
  assert.equal(signal, 'SIGKILL');
  assert.equal(readFileSync(marker, 'utf8'), active);
  const other = privateDirectory(t);
  writeFileSync(join(other, 'voter.lock'), active);
  assert.throws(() => new FileStore(other), /storage_lock_owner_unconfirmed/);

  const owner = JSON.parse(active);
  const ownStat = readFileSync('/proc/self/stat', 'utf8');
  const ownTicks = ownStat.slice(ownStat.lastIndexOf(')') + 2).trim().split(/\s+/)[19];
  for (const suspect of [{ ...owner, boot: [owner.boot] }, { ...owner, pid: process.pid, start_ticks: ownTicks }]) {
    const original = JSON.stringify(suspect);
    writeFileSync(marker, original);
    assert.throws(() => new FileStore(directory), /storage_lock_owner_unconfirmed/);
    assert.equal(readFileSync(marker, 'utf8'), original);
  }
  writeFileSync(marker, active);

  const recovered = await create(directory, storage);
  try {
    assert.notEqual(readFileSync(marker, 'utf8'), active);
    assert.deepEqual(await recovered.read(), { original: storage });
    await assert.rejects(sqliteStore(directory), /storage_lock_busy/);
  } finally { recovered.close(); }
  await assert.rejects(recovered.save({ unexpected: true }), /storage_lock_lost/);
  writeFileSync(marker, JSON.stringify({ format: 'amita-raft-storage-lock/1', pid: process.pid }), { flag: 'wx' });
});

test('a legacy or ambiguous marker remains in place', t => {
  const directory = privateDirectory(t);
  const marker = join(directory, 'voter.lock');
  for (const value of ['', '{"format":"unknown"}', JSON.stringify({ format: 'amita-raft-storage-lock/1', pid: 2147483647 })]) {
    writeFileSync(marker, value, { flag: 'wx' });
    assert.throws(() => new FileStore(directory), /storage_lock_owner_unconfirmed/);
    assert.equal(readFileSync(marker, 'utf8'), value);
    unlinkSync(marker);
  }
});

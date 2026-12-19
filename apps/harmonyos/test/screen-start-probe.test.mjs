import assert from 'node:assert/strict';
import test from 'node:test';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { spawnSync } from 'node:child_process';

// Compile the actual native worker against the supplied public SDK declarations;
// replace only the OS boundary with deterministic state/error callbacks. No
// device, pixel buffer, audio, network, HDC or permission action is performed.
test('native state-only callback, cleanup, crash journal and cross-process fence',
  { skip: !process.env.AMITA_TEST_SDK_HEADERS }, () => {
    const build = mkdtempSync(join(tmpdir(), 'amita-screen-probe-test-'));
    const cpp = fileURLToPath(new URL('../entry/src/main/cpp/', import.meta.url));
    const fixture = fileURLToPath(new URL('./screen-start-probe-native.cpp', import.meta.url));
    try {
      const compiled = spawnSync('clang++', ['-std=c++17', '-pthread', '-Wall', '-Wextra',
        '-Wno-ignored-attributes', '-idirafter', process.env.AMITA_TEST_SDK_HEADERS, '-I', cpp,
        join(cpp, 'probe/capture_fence.cpp'), join(cpp, 'probe/screen_start_probe.cpp'), fixture,
        '-o', join(build, 'probe-test')], { encoding: 'utf8' });
      assert.equal(compiled.status, 0, compiled.stderr);
      const ran = spawnSync(join(build, 'probe-test'), [build], { encoding: 'utf8', timeout: 5000 });
      assert.equal(ran.status, 0, ran.stderr);
      const results = ran.stdout.trim().split('\n').map(line => JSON.parse(line));
      assert.deepEqual(results.map(row => row.state),
        ['started', 'canceled', 'error', 'timeout', 'stopped_before_start', 'canceled', 'error']);
      for (const result of results) {
        assert.deepEqual(Object.keys(result).sort(),
          ['format', 'state', 'start_code', 'state_code', 'stop_code', 'release_code'].sort());
        assert.equal(result.format, 'amita-phone-screen-start-probe/1');
      }
      assert.equal(results[0].state_code, 0);
      assert.equal(results[1].state_code, 1);
      assert.equal(results[1].release_code, 0);
      assert.notEqual(results[1].stop_code, 0);
      assert.equal(results[2].state_code, -777);
      assert.equal(results[3].state_code, null);
      assert.equal(results[4].start_code, null);
      assert.equal(results[4].release_code, null);
      assert.equal(results[5].state_code, null, 'local stop is not an OS CANCELED callback');
      assert.equal(results[6].start_code, -778);
      assert.equal(results[6].stop_code, null);
      assert.equal(results[6].release_code, 0);
    } finally { rmSync(build, { recursive: true, force: true }); }
  });

import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import { posix } from 'node:path';
import { before, test } from 'node:test';
import { fileURLToPath } from 'node:url';

const at = (path) => new URL(path, import.meta.url);
let files;
before(async () => {
  execFileSync(process.execPath, [fileURLToPath(at('prepare-avatar-engine.mjs'))]);
  files = Object.keys(JSON.parse(await readFile(at('../public/avatar-engine/manifest.json'), 'utf8')).files);
});

test('every module the engine imports is served with it', async () => {
  for (const file of files.filter((name) => name.startsWith('core/'))) {
    const source = await readFile(at(`../public/avatar-engine/${file}`), 'utf8');
    for (const [, target] of source.matchAll(/(?:from\s+|import\()["'](\.[^"']+)["']/g)) {
      const wanted = posix.join(posix.dirname(file), target);
      assert.ok(files.includes(wanted), `${file} imports ${wanted}`);
    }
  }
});

test('websites with the SDK can fetch every file', async () => {
  const conf = await readFile(at('../../admin/nginx/http.d/default.conf'), 'utf8');
  const rule = new RegExp(conf.match(/location ~ (\^\/static\/sdk\/engine\/\S+)/)[1]);
  const refused = files.filter((name) => !name.endsWith('/LICENSE') && !rule.test(`/static/sdk/engine/${name}`));
  assert.deepEqual(refused, []);
});

test('three.js is where the photo characters look for it', async () => {
  const [, path] = (await readFile(at('../../shared/avatar-engine/gnm/load.mjs'), 'utf8')).match(/engine\.base\}([^`]+)`/);
  assert.ok(files.includes(path), path);
});

import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { test } from 'node:test';
import { decodeGnm } from '../gnm/data.mjs';

// The backend runs the same cases (backend/tests/avatar/test_gnm_sidecar.py): what a page refuses must not
// be accepted as an upload, and the other way round. Rebuild with fixtures/make-gnm-files.mjs.
const cases = JSON.parse(await readFile(new URL('./fixtures/gnm-files.json', import.meta.url), 'utf8'));

for (const { name, accepted, gzip } of cases) {
  test(`${accepted ? 'takes' : 'refuses'} ${name}, like the backend`, async () => {
    const read = decodeGnm(new Uint8Array(Buffer.from(gzip, 'base64')));
    if (accepted) assert.equal((await read).schema, 'openvman.gnm.v1');
    else await assert.rejects(read, /照片人物資料不符/);
  });
}
test('there are cases of both kinds', () => assert.deepEqual([...new Set(cases.map(c => c.accepted))].sort(), [false, true]));

import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import test from 'node:test'

import { build } from 'esbuild'

const directory = dirname(fileURLToPath(import.meta.url))
const { outputFiles } = await build({
  entryPoints: [resolve(directory, '../selectOptions.ts')],
  bundle: true, write: false, platform: 'node', format: 'esm', logLevel: 'error',
})
const { fixedOption } = await import(
  `data:text/javascript;base64,${Buffer.from(outputFiles[0].text).toString('base64')}`
)

const only = { value: 'proj-a', label: '創造智能醫院' }

test('a single option that is already selected is shown as text', () => {
  assert.deepEqual(fixedOption([only], 'proj-a'), only)
})

test('a dropdown stays when there is a choice to make', () => {
  assert.equal(fixedOption([only, { value: 'proj-b', label: '鶴記' }], 'proj-a'), null)
  assert.equal(fixedOption([], ''), null)
})

test('a single option that is not the current value keeps the dropdown so it can be picked', () => {
  assert.equal(fixedOption([only], 'gone-project'), null)
  assert.equal(fixedOption([only], ''), null)
})

test('the select renders the fixed text branch before the dropdown', () => {
  const source = readFileSync(resolve(directory, '../CustomSelect.vue'), 'utf8')
  assert.match(source, /v-if="fixed"/)
  assert.match(source, /fixedOption\(props\.options, props\.modelValue\)/)
  assert.ok(source.indexOf('v-if="fixed"') < source.indexOf('role="combobox"'))
})

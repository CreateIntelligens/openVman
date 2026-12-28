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
const {
  canSelectOption,
  findTypeaheadOptionIndex,
  fixedOption,
  initialFocusedOptionIndex,
  nextFocusedOptionIndex,
} = await import(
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

test('disabled options are unselectable and skipped by keyboard navigation and typeahead', () => {
  const options = [
    { value: 'r2t2', label: 'Confucius4-R2T2（離線）', disabled: true },
    { value: 'breeze', label: 'Breeze-ASR-26' },
    { value: 'r2t2-dev', label: 'Confucius4-R2T2 dev', disabled: true },
    { value: 'openai', label: 'OpenAI Whisper' },
  ]

  assert.equal(canSelectOption(options[0]), false)
  assert.equal(canSelectOption(options[1]), true)
  // 若目前選取項本身已離線，開清單時聚焦跳到第一個可用選項。
  assert.equal(initialFocusedOptionIndex(options, 'r2t2'), 1)
  assert.equal(initialFocusedOptionIndex(options, 'openai'), 3)

  assert.equal(nextFocusedOptionIndex(options, 1, 'down'), 3)
  assert.equal(nextFocusedOptionIndex(options, 3, 'down'), 3)
  assert.equal(nextFocusedOptionIndex(options, 3, 'up'), 1)
  assert.equal(nextFocusedOptionIndex(options, 1, 'up'), 1)
  assert.equal(nextFocusedOptionIndex(options, 3, 'home'), 1)
  assert.equal(nextFocusedOptionIndex(options, 1, 'end'), 3)
  assert.equal(
    nextFocusedOptionIndex(
      [{ value: 'a', label: 'A', disabled: true }],
      -1,
      'down',
    ),
    -1,
  )

  // Typeahead 只匹配可選項目。
  assert.equal(findTypeaheadOptionIndex(options, 'c'), -1)
  assert.equal(findTypeaheadOptionIndex(options, 'o'), 3)

  const source = readFileSync(resolve(directory, '../CustomSelect.vue'), 'utf8')
  assert.match(source, /if \(!canSelectOption\(option\)\) return/)
  assert.match(source, /:aria-disabled="option\.disabled \? 'true' : undefined"/)
  assert.match(source, /'custom-select__option--disabled': Boolean\(option\.disabled\)/)
  assert.match(source, /@mouseenter="handleOptionHover\(option, index\)"/)
  const disabledCss = source.slice(source.indexOf('.custom-select__value--disabled'))
  assert.match(disabledCss, /var\(--ov-color-content-subtle\)/)
  assert.doesNotMatch(disabledCss, /\d+px/)
})

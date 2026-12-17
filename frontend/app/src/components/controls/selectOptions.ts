export interface SelectOption {
  value: string
  label: string
  in_project_scope?: boolean
  disabled?: boolean
}

export function canSelectOption(option: SelectOption | undefined): option is SelectOption {
  return Boolean(option && !option.disabled)
}

/** Finds the nearest enabled option index starting at *startIndex*, moving by *step*; -1 if none. */
export function findEnabledOptionIndex(
  options: readonly SelectOption[],
  startIndex: number,
  step: 1 | -1,
): number {
  for (let index = startIndex; index >= 0 && index < options.length; index += step) {
    if (canSelectOption(options[index])) return index
  }
  return -1
}

export function initialFocusedOptionIndex(
  options: readonly SelectOption[],
  modelValue: string,
): number {
  const selectedIndex = options.findIndex((o) => o.value === modelValue)
  if (selectedIndex >= 0 && canSelectOption(options[selectedIndex])) return selectedIndex
  return findEnabledOptionIndex(options, 0, 1)
}

export function nextFocusedOptionIndex(
  options: readonly SelectOption[],
  currentIndex: number,
  direction: 'down' | 'up' | 'home' | 'end',
): number {
  if (!options.length) return -1
  if (direction === 'home') return findEnabledOptionIndex(options, 0, 1)
  if (direction === 'end') return findEnabledOptionIndex(options, options.length - 1, -1)
  const step: 1 | -1 = direction === 'down' ? 1 : -1
  const start = currentIndex < 0 ? (step === 1 ? 0 : options.length - 1) : currentIndex + step
  const next = findEnabledOptionIndex(options, start, step)
  if (next >= 0) return next
  return canSelectOption(options[currentIndex]) ? currentIndex : -1
}

export function findTypeaheadOptionIndex(
  options: readonly SelectOption[],
  prefix: string,
): number {
  const lowered = prefix.toLocaleLowerCase()
  return options.findIndex(
    (o) => canSelectOption(o) && o.label.toLocaleLowerCase().startsWith(lowered),
  )
}

/**
 * The option to show as plain text instead of a dropdown, or null.
 *
 * 只有一個選項、而且目前選的就是它時，下拉選單點開也沒得選，改成一行文字
 * （例如只授權一個專案的帳號）。目前的值不在清單裡時仍要給下拉，使用者才選得回那一個。
 */
export function fixedOption(options: readonly SelectOption[], value: string): SelectOption | null {
  return options.length === 1 && options[0].value === value ? options[0] : null
}

export interface SelectOption {
  value: string
  label: string
  in_project_scope?: boolean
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

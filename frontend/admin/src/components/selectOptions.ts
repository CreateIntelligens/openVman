export interface SelectOption {
  value: string;
  label: string;
  in_project_scope?: boolean;
}

// 目前的值不在清單裡時仍要保留下拉，使用者才選得回唯一的選項。
export function fixedOption(options: readonly SelectOption[], value: string): SelectOption | null {
  return options.length === 1 && options[0].value === value ? options[0] : null;
}

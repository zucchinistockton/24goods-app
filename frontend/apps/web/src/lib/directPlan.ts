/** `gpt/credit250` (the supplier's key) reads as "250 Codex credits"; a plan stays as it is. */
export function directPlanText(plan: string, credits: (n: string) => string): string {
  const m = /^gpt\/credit(\d{1,6})$/.exec(plan)
  return m?.[1] ? credits(m[1]) : plan
}

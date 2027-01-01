/** Google's plans under their own names (product names: the same in every language). */
const GOOGLE_PLANS: Record<string, string> = {
  'gemini/ai_plus_monthly': 'Google AI Plus',
  'gemini/ai_pro_monthly': 'Google AI Pro',
}

/** `gpt/credit250` (the supplier's key) reads as "250 Codex credits"; other plans stay as they are. */
export function directPlanText(plan: string, credits: (n: string) => string, telegram?: (n: string) => string): string {
  const tg = /^telegram\/premium_(\d{1,2})m$/.exec(plan)
  if (tg?.[1] && telegram) return telegram(tg[1])
  const m = /^gpt\/credit(\d{1,6})$/.exec(plan)
  return m?.[1] ? credits(m[1]) : (GOOGLE_PLANS[plan] ?? plan)
}

/** ChatGPT's own plan keys (session: `prolite`) and the supplier's (`pro_5x`) as the names buyers know. */
const GPT_PLANS: Record<string, string> = {
  free: 'Free',
  go: 'Go',
  plus: 'Plus',
  prolite: 'Pro 5x',
  pro_5x: 'Pro 5x',
  pro: 'Pro 20x',
  pro_20x: 'Pro 20x',
  pro_50x: 'Pro 50x',
  team: 'Team',
}
export const gptPlanName = (plan: string): string => GPT_PLANS[plan.toLowerCase()] ?? plan

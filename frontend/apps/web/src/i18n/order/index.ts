/**
 * The texts of a running direct order (steps, reasons, how to start it again). They are long and only
 * the order page shows them, so they travel with that page instead of the first download of every
 * visitor (size budget, `scripts/check-size.mjs`). Importing this module is enough.
 */
import { i18n } from '../index'
import en from './en'
import zhCN from './zh-CN'

export const orderMessages = { en, 'zh-CN': zhCN }

i18n.global.mergeLocaleMessage('en', en)
i18n.global.mergeLocaleMessage('zh-CN', zhCN)

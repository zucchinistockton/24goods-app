/**
 * Crypto payment channels (owner 2026-11-21: every stablecoin network BEpusdt supports). Mirrors
 * `backend/app/modules/payments/channels.py` (`NETWORKS`, `_TRADE_TYPES`): channel id =
 * `<coin>_<network>`, e.g. `usdt_polygon`. The label helper lets any screen name a channel it has no
 * translation key for.
 */
export const CRYPTO_NETWORKS: Record<string, { en: string; zh: string }> = {
  xlayer: { en: 'X Layer', zh: 'X Layer' },
  polygon: { en: 'Polygon PoS', zh: 'Polygon PoS' },
  arbitrum: { en: 'Arbitrum One', zh: 'Arbitrum One' },
  base: { en: 'Base', zh: 'Base' },
  bep20: { en: 'BNB Chain BEP20', zh: '币安链 BEP20' },
  solana: { en: 'Solana', zh: 'Solana' },
  ton: { en: 'TON', zh: 'TON' },
  aptos: { en: 'Aptos', zh: 'Aptos' },
  plasma: { en: 'Plasma', zh: 'Plasma' },
  erc20: { en: 'Ethereum ERC20', zh: '以太坊 ERC20' },
  trc20: { en: 'TRON TRC20', zh: '波场 TRC20' },
}
const USDT_NETS = ['xlayer', 'polygon', 'arbitrum', 'bep20', 'solana', 'ton', 'aptos', 'plasma', 'erc20', 'trc20']
const USDC_NETS = ['xlayer', 'polygon', 'arbitrum', 'base', 'bep20', 'solana', 'aptos', 'erc20', 'trc20']
export const CRYPTO_CHANNEL_IDS: readonly string[] = [
  ...USDT_NETS.map((n) => `usdt_${n}`),
  ...USDC_NETS.map((n) => `usdc_${n}`),
]

export function isCryptoChannel(id: string | null | undefined): boolean {
  return !!id && /^(usdt|usdc)_[a-z0-9]+$/.test(id)
}

export interface PayChannelGroups<T> {
  /** non-crypto channels, each its own choice (today: Alipay) */
  direct: T[]
  /** every crypto channel, behind ONE choice; the network is picked after it */
  crypto: T[]
  /** what that one choice is called: `USDT`, or `USDT / USDC` when both coins are enabled */
  cryptoLabel: string
  /** how many choices the buyer sees before picking a network */
  topLevel: number
}

/**
 * Owner 2026-12-18: checkout must offer **Alipay or USDT**, nothing more, and only reveal the
 * blockchain network once USDT is chosen. With every BEpusdt network enabled the flat list was up
 * to 20 radio buttons on a 375 px screen, which is what made paying feel like work.
 *
 * Order is the server's (Alipay first, then cheap networks before expensive ones); this only groups.
 */
export function groupPayChannels<T extends { id: string }>(offered: readonly T[] | null | undefined): PayChannelGroups<T> {
  const list = offered ?? []
  const crypto = list.filter((c) => isCryptoChannel(c.id))
  const direct = list.filter((c) => !isCryptoChannel(c.id))
  const coins = [...new Set(crypto.map((c) => c.id.split('_')[0]?.toUpperCase() ?? ''))].filter(Boolean)
  return {
    direct,
    crypto,
    cryptoLabel: coins.join(' / '),
    topLevel: direct.length + (crypto.length > 0 ? 1 : 0),
  }
}

/** `usdt_polygon` -> "USDT (Polygon PoS)" / "USDT（Polygon PoS）"; `null` for a non-crypto id. */
export function cryptoChannelLabel(id: string | null | undefined, locale = 'en'): string | null {
  if (!isCryptoChannel(id)) return null
  const [coin, net] = (id as string).split('_')
  const n = CRYPTO_NETWORKS[net]
  const name = n ? (locale.startsWith('zh') ? n.zh : n.en) : net
  return locale.startsWith('zh') ? `${coin.toUpperCase()}（${name}）` : `${coin.toUpperCase()} (${name})`
}

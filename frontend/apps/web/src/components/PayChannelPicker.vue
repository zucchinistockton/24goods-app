<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { DEFAULT_PAY_CHANNEL, groupPayChannels, isCryptoChannel } from '@24goods/shared'
import { useSiteStore } from '../stores/site'

/**
 * Payment method picker. Shown only when more than one channel can be used
 * (GET /site/payment-channels, narrowed to the item's channels: `site.restrict`, ADR-063). The
 * pick only chooses which channel the server is asked to open: price, fee and amount are always
 * the server's.
 *
 * Owner 2026-12-18: the buyer chooses between **Alipay** (recommended) and **USDT** only; the
 * blockchain network appears after USDT is picked. Before that, every enabled network was its own
 * radio button — up to 20 of them — and the slowest part of checkout was reading the list.
 */
/** `noFee`: this order pays no payment fee, so no rate is shown (ADR-092). */
const props = defineProps<{ noFee?: boolean }>()
const { t } = useI18n()
const site = useSiteStore()
void site.loadChannels()
const only = computed(() => (site.offered ?? []).map((c) => c.label).join(' / '))

const g = computed(() => groupPayChannels(site.offered))
const onCrypto = computed(() => isCryptoChannel(site.channel?.id))
/** The networks are open while a crypto channel is picked, and whenever there is nothing else. */
const open = ref(false)
watch(
  [onCrypto, g],
  ([picked, groups]) => {
    if (picked || groups.direct.length === 0) open.value = true
  },
  { immediate: true },
)
/** The fee shown on the collapsed USDT row: the one the buyer would actually pay. */
const cryptoFee = computed(() => {
  const list = g.value.crypto
  const c = (onCrypto.value ? list.find((x) => x.id === site.channel?.id) : null) ?? list[0]
  return c && c.permille > 0 ? c.fee_rate : null
})
// at least two ways to pay, or one way over several networks: otherwise there is nothing to choose
const show = computed(() => g.value.topLevel > 1 || g.value.crypto.length > 1)

function pickCrypto(): void {
  open.value = true
  // selecting the group already picks a usable network (the server's first = the cheapest), so the
  // buyer can pay with one tap; the list below stays open to change it
  if (!onCrypto.value && g.value.crypto[0]) site.select(g.value.crypto[0].id)
}
function pickDirect(id: string): void {
  open.value = false
  site.select(id)
}
</script>

<template>
  <p v-if="site.restricted && site.offered?.length" class="muted small only" role="note">
    {{ t('pay.onlyThese', { methods: only }) }}
  </p>
  <p v-else-if="site.restricted" class="only warn small" role="alert">{{ t('pay.noneCommon') }}</p>
  <div v-if="show" class="pcp">
    <div class="muted small">{{ t('pay.method') }}</div>
    <div role="radiogroup" :aria-label="t('pay.method')" class="pcp-tops">
      <button
        v-for="c in g.direct"
        :key="c.id"
        type="button"
        class="opt"
        :class="{ on: site.channel?.id === c.id }"
        role="radio"
        :aria-checked="site.channel?.id === c.id"
        @click="pickDirect(c.id)"
      >
        <span class="dot" aria-hidden="true" />
        <span class="txt">
          <span class="lbl">{{ c.label }}</span>
          <span v-if="c.id === DEFAULT_PAY_CHANNEL" class="muted small">{{ t('pay.recommendedWhy') }}</span>
        </span>
        <span v-if="c.id === DEFAULT_PAY_CHANNEL" class="tag">{{ t('pay.recommended') }}</span>
        <span v-if="c.permille > 0 && !props.noFee" class="fee muted small">{{ t('pay.rate', { rate: c.fee_rate }) }}</span>
      </button>
      <button
        v-if="g.crypto.length"
        type="button"
        class="opt"
        :class="{ on: onCrypto }"
        role="radio"
        :aria-checked="onCrypto"
        :aria-expanded="open"
        @click="pickCrypto"
      >
        <span class="dot" aria-hidden="true" />
        <span class="txt">
          <span class="lbl">{{ g.cryptoLabel }}</span>
          <span class="muted small">{{ t('pay.networkHint') }}</span>
        </span>
        <span v-if="cryptoFee && !props.noFee" class="fee muted small">{{ t('pay.rate', { rate: cryptoFee }) }}</span>
      </button>
    </div>
    <div v-if="open && g.crypto.length > 1" class="pcp-nets" role="radiogroup" :aria-label="t('pay.network')">
      <div class="muted small">{{ t('pay.network') }}</div>
      <button
        v-for="c in g.crypto"
        :key="c.id"
        type="button"
        class="opt net"
        :class="{ on: site.channel?.id === c.id }"
        role="radio"
        :aria-checked="site.channel?.id === c.id"
        @click="site.select(c.id)"
      >
        <span class="dot" aria-hidden="true" />
        <span class="txt"><span class="lbl">{{ c.label }}</span></span>
        <span v-if="c.permille > 0 && !props.noFee" class="fee muted small">{{ t('pay.rate', { rate: c.fee_rate }) }}</span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.only {
  margin: 8px 0 0;
}
.warn {
  color: var(--c-danger);
}
.pcp {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin: 8px 0;
}
.pcp-tops,
.pcp-nets {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.pcp-nets {
  padding-left: 12px;
  border-left: 2px solid var(--c-line);
}
.opt {
  display: flex;
  align-items: center;
  gap: 12px;
  min-height: 52px;
  padding: 10px 14px;
  text-align: left;
  background: var(--c-surface);
  border: 1px solid var(--c-line);
  border-radius: var(--radius-s);
  color: inherit;
  cursor: pointer;
  transition: border-color 0.15s;
}
.opt.on {
  border-color: var(--c-text);
}
.opt.net {
  min-height: 44px;
}
.dot {
  flex: none;
  width: 16px;
  height: 16px;
  border: 1.5px solid var(--c-muted);
  border-radius: 50%;
}
.opt.on .dot {
  border: 5px solid var(--c-text);
}
.txt {
  display: flex;
  flex: 1;
  flex-direction: column;
  gap: 2px;
  min-width: 0;
}
.lbl {
  font-weight: 600;
  overflow-wrap: anywhere;
}
.tag {
  flex: none;
  padding: 2px 8px;
  font-size: 11px;
  line-height: 1.6;
  color: var(--c-price);
  background: var(--c-surface-2, rgb(0 0 0 / 4%));
  border-radius: 999px;
}
.fee {
  flex: none;
  font-variant-numeric: tabular-nums;
}
@media (prefers-reduced-motion: reduce) {
  .opt {
    transition: none;
  }
}
</style>

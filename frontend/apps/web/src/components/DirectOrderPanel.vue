<script setup lang="ts">
/**
 * What the buyer may see of a direct order: the masked account, the plan and where it stands.
 * When the first session expired or was refused, the buyer can supply a fresh one here.
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import '../i18n/order'
import type { DirectOrderInfo } from '@24goods/shared'
import { api } from '../api'
import DirectProgress from './DirectProgress.vue'
import { directPlanText } from '../lib/directPlan'
import { createCoalescer } from '../lib/progressUi'
import DirectSessionSheet from './DirectSessionSheet.vue'
import TelegramNameSheet from './TelegramNameSheet.vue'
import { useRealtimeStore } from '../stores/realtime'
import { showSuccessToast, toastError } from '../ui'

const props = defineProps<{
  orderId: string
  productId: string | null
  canResupply: boolean
  /** the order's version: a change (paid, delivered, refunded...) reloads the progress at once */
  version?: number
}>()
const { t, te } = useI18n()
const info = ref<DirectOrderInfo | null>(null)
const asking = ref(false)
const isTelegram = computed(() => !!info.value?.plan?.startsWith('telegram/'))
const sending = ref(false)

async function load() {
  try {
    info.value = await api.orders.direct(props.orderId)
  } catch {
    info.value = null // not a direct order for this buyer, or not available yet: show nothing
  }
}
onMounted(load)
// issue #30: the engine publishes a coarse event when the buyer's step changes; the page then
// refetches the direct info. Debounced (500 ms) and coalesced: never two loads in flight, and
// events that arrive during one cost a single extra load. Nothing polls beyond the page's sync.
const rt = useRealtimeStore()
const refetch = createCoalescer(load, 500)
const offs = [
  rt.on('order_progress', (e) => {
    if (e.order_id === props.orderId) refetch.trigger()
  }),
  // live updates paused (polling every few seconds) or back after a reconnect: catch up too, or
  // the steps would stand still until a manual reload (owner report 2026-11-18)
  rt.on('sync', () => {
    if (!info.value?.progress?.terminal) refetch.trigger()
  }),
]
watch(
  () => props.version,
  (v, old) => {
    if (v !== undefined && old !== undefined && v !== old) refetch.trigger()
  },
)
onBeforeUnmount(() => {
  offs.forEach((off) => off())
  refetch.cancel()
})
defineExpose({ load })

async function resupply(session: string, share = false) {
  asking.value = false
  if (sending.value) return
  sending.value = true
  try {
    const r = await api.orders.directSession(props.orderId, session, share)
    showSuccessToast(t(r?.started ? 'direct.retry.started' : 'direct.resupplied'))
    await load()
  } catch (e) {
    toastError(e)
    void load() // the order may have moved on meanwhile (staff, the supplier)
  } finally {
    sending.value = false
  }
}
/** the server says the order is waiting for a fresh session (coarse reason key `account`) */
const needsSession = computed(() => ['account', 'renewal_unpaid'].includes(info.value?.progress?.reason ?? ''))
/** issue #237: the buyer solves the problem and starts the order again, without staff */
const canRetry = computed(() => info.value?.can_retry === true && !needsSession.value)
const profileSteps = computed(() => canRetry.value && info.value?.progress?.reason === 'payments_profile')
const GOOGLE = {
  payments: 'https://payments.google.com',
  cards: 'https://payments.google.com/gp/w/u/0/home/paymentmethods',
  play: 'https://play.google.com',
}
const stateText = (s: string | null) => (s && te(`direct.state.${s}`) ? t(`direct.state.${s}`) : t('direct.state.working'))
</script>

<template>
  <div v-if="info" class="direct">
    <h3 class="direct-title">{{ t('direct.orderTitle') }}</h3>
    <DirectProgress v-if="info.progress" :progress="info.progress" />
    <dl class="facts">
      <div>
        <dt>{{ t('direct.account') }}</dt>
        <dd>{{ info.account ?? t('direct.accountPending') }}</dd>
      </div>
      <div v-if="info.plan">
        <dt>{{ t('direct.plan') }}</dt>
        <dd>{{ directPlanText(info.plan, (n) => t('direct.codexCredits', { n }), (n) => t('direct.telegram.plan', { n })) }}</dd>
      </div>
      <div>
        <dt>{{ t('direct.status') }}</dt>
        <dd>{{ stateText(info.waiting_for_supplier ? 'waiting_for_supplier' : info.state) }}</dd>
      </div>
    </dl>
    <template v-if="canResupply && canRetry">
      <section v-if="profileSteps" class="fix" data-testid="profile-steps">
        <h4>{{ t('direct.retry.profileTitle') }}</h4>
        <ol>
          <i18n-t keypath="direct.retry.open" tag="li" scope="global">
            <template #site><a :href="GOOGLE.payments" target="_blank" rel="noopener noreferrer" class="site-link">payments.google.com</a></template>
          </i18n-t>
          <li>{{ t('direct.retry.settings') }}</li>
          <i18n-t keypath="direct.retry.cards" tag="li" scope="global">
            <template #site><a :href="GOOGLE.cards" target="_blank" rel="noopener noreferrer" class="site-link">{{ t('direct.retry.cardsLink') }}</a></template>
          </i18n-t>
          <i18n-t keypath="direct.retry.export" tag="li" scope="global">
            <template #site><a :href="GOOGLE.play" target="_blank" rel="noopener noreferrer" class="site-link">play.google.com</a></template>
          </i18n-t>
        </ol>
        <p class="hint">{{ t('direct.retry.permanent') }}</p>
      </section>
      <van-button type="primary" round block class="again" :loading="sending" data-testid="retry" @click="asking = true">{{ t(profileSteps ? 'direct.retry.buttonDone' : 'direct.retry.button') }}</van-button>
    </template>
    <template v-else-if="canResupply && info.state === 'needs_manual'">
      <p v-if="!needsSession" class="hint">{{ t(isTelegram ? 'direct.telegram.againHint' : 'direct.resupplyHint') }}</p>
      <van-button :plain="!needsSession" type="primary" round block :loading="sending" @click="asking = true">{{ t(isTelegram ? 'direct.telegram.again' : 'direct.resupply') }}</van-button>
    </template>
    <TelegramNameSheet v-if="isTelegram" v-model:show="asking" @confirm="resupply" />
    <DirectSessionSheet v-else v-model:show="asking" :product-id="productId" @confirm="resupply" />
  </div>
</template>

<style scoped>
.direct-title {
  margin: 0 0 8px;
  font-size: 14px;
  font-weight: 600;
}
.facts {
  margin: 0;
  border-top: 1px solid var(--c-fill-strong);
}
.facts > div {
  display: flex;
  justify-content: space-between;
  gap: 16px;
  padding: 10px 0;
  border-bottom: 1px solid var(--c-fill-strong);
  font-size: 14px;
}
.facts dt {
  color: var(--c-text-2);
}
.facts dd {
  margin: 0;
  font-weight: 600;
  text-align: end;
  word-break: break-all;
}
.fix {
  margin-top: 16px;
  font-size: 14px;
  line-height: 1.55;
}
.fix h4 {
  margin: 0 0 8px;
  font-size: 14px;
  font-weight: 600;
}
.fix ol {
  margin: 0;
  padding-inline-start: 20px;
  list-style: decimal;
}
.fix li + li {
  margin-top: 6px;
}
.again {
  margin-top: 16px;
}
.hint {
  margin: 12px 0;
  font-size: 13px;
  line-height: 1.5;
  color: var(--c-muted);
}
</style>

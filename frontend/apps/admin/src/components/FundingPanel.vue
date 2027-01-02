<script setup lang="ts">
/**
 * Card funding (ADR-048, ADR-049): automatic top-ups of direct orders' funding cards from the
 * supplier wallet, automatic new cards, leftover sweeps and the wallet alert. Staff read; an administrator changes the settings with a fresh authenticator code.
 * Card ids and amounts only: no card number exists here.
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { Refresh } from '@element-plus/icons-vue'
import { isApiError } from '@24goods/shared'
import { client } from '../api'
import {
  BIN_RE,
  DIRECT_VENDOR_PRODUCTS as PRODUCT_BIN_KEYS,
  USD_RE,
  createFundingApi,
  parseRates,
  ratesText,
  type DirectVendorProduct as ProductBinKey,
  type FundingTopup,
  type FundingView,
} from '../api-procurement'
import { useAuthStore } from '../stores/auth'
import { confirmBox, toastError, toastOk } from '../ui'

const api = createFundingApi(client)
const auth = useAuthStore()
const { t, te } = useI18n()

const view = ref<FundingView | null>(null)
const loading = ref(false)
const loadError = ref(false)
const form = reactive({
  auto_recharge: false,
  auto_open_cards: true,
  sweep_leftover: true,
  upgrade_pay_difference: false,
  cancel_renewal_before_upgrade: false,
  wallet_alert_usd: '',
  zzshu_card_margin_pct: '',
  zzshu_points_alert: '',
  price_tolerance_pct: '',
  price_tolerance_usd: '',
  daily_cap_usd: '',
  per_topup_max_usd: '',
  bins: '',
  blocked: '',
  byResults: true,
  issuers: '',
  vmBins: '',
  vmReserve: '',
  reuseDays: '',
  productBins: Object.fromEntries(PRODUCT_BIN_KEYS.map((k) => [k, ''])) as Record<ProductBinKey, string>,
  rates: Object.fromEntries(PRODUCT_BIN_KEYS.map((k) => [k, ''])) as Record<ProductBinKey, string>,
})
const saving = ref(false)
const errors = reactive<Record<string, string>>({})

function fill(v: FundingView) {
  view.value = v
  Object.assign(form, {
    auto_recharge: v.settings.auto_recharge,
    auto_open_cards: v.settings.auto_open_cards,
    sweep_leftover: v.settings.sweep_leftover,
    upgrade_pay_difference: v.settings.upgrade_pay_difference ?? false,
    cancel_renewal_before_upgrade: v.settings.cancel_renewal_before_upgrade ?? false,
    wallet_alert_usd: v.settings.wallet_alert_usd,
    zzshu_card_margin_pct: v.settings.zzshu_card_margin_pct,
    zzshu_points_alert: String(v.settings.zzshu_points_alert ?? 3),
    price_tolerance_pct: v.settings.price_tolerance_pct ?? '5',
    price_tolerance_usd: v.settings.price_tolerance_usd ?? '1',
    daily_cap_usd: v.settings.daily_cap_usd,
    per_topup_max_usd: v.settings.per_topup_max_usd,
    bins: v.settings.bin_priority.join(' '),
    blocked: (v.settings.bin_blocked ?? []).join(' '),
    byResults: v.settings.bins_by_results ?? true,
    issuers: (v.settings.zzshu_card_issuers ?? ['zovocard']).join(' '),
    vmBins: (v.settings.vmcardio_bin_priority ?? []).join(' '),
    vmReserve: String(v.settings.vmcardio_reserve_slots ?? 1),
    reuseDays: String(v.settings.card_reuse_after_days ?? 40),
    productBins: Object.fromEntries(
      PRODUCT_BIN_KEYS.map((k) => [k, (v.settings.bin_priority_by_product?.[k] ?? []).join(' ')]),
    ) as Record<ProductBinKey, string>,
    rates: Object.fromEntries(PRODUCT_BIN_KEYS.map((k) => [k, ratesText(v.settings.bin_rates?.[k])])) as Record<ProductBinKey, string>,
  })
}
async function load() {
  loading.value = true
  loadError.value = false
  try {
    fill(await api.get())
  } catch (e) {
    loadError.value = true
    toastError(e)
  } finally {
    loading.value = false
  }
}
onMounted(load)

const bins = computed(() => form.bins.split(/[\s,]+/).filter(Boolean))
const blocked = computed(() => form.blocked.split(/[\s,]+/).filter(Boolean))
const issuers = computed(() => form.issuers.split(/[\s,]+/).filter(Boolean))
const vmBins = computed(() => form.vmBins.split(/[\s,]+/).filter(Boolean))
/** owner 2026-12-16: each product's own BIN order; a product left empty is not sent */
const productBins = computed(() => {
  const out: Partial<Record<ProductBinKey, string[]>> = {}
  for (const k of PRODUCT_BIN_KEYS) {
    const list = form.productBins[k].split(/[\s,]+/).filter(Boolean)
    if (list.length) out[k] = list
  }
  return out
})
function sameProductBins(a: Partial<Record<string, string[]>> | undefined, b: Partial<Record<string, string[]>>) {
  return PRODUCT_BIN_KEYS.every((k) => (a?.[k] ?? []).join(' ') === (b[k] ?? []).join(' '))
}
/** ADR-099: the published rates; a product left empty is not sent */
const rates = computed(() => {
  const out: Partial<Record<ProductBinKey, Record<string, number>>> = {}
  for (const k of PRODUCT_BIN_KEYS) {
    const table = parseRates(form.rates[k])
    if (table && Object.keys(table).length) out[k] = table
  }
  return out
})
function validate(): boolean {
  for (const k of Object.keys(errors)) delete errors[k]
  if (!USD_RE.test(form.daily_cap_usd.trim()) || Number(form.daily_cap_usd) > 10000) errors.daily_cap_usd = t('funding.err.daily')
  if (!USD_RE.test(form.per_topup_max_usd.trim()) || Number(form.per_topup_max_usd) > 5000) errors.per_topup_max_usd = t('funding.err.perTopup')
  if (!errors.daily_cap_usd && !errors.per_topup_max_usd && Number(form.per_topup_max_usd) > Number(form.daily_cap_usd))
    errors.per_topup_max_usd = t('funding.err.perOverDaily')
  if (!USD_RE.test(form.wallet_alert_usd.trim()) || Number(form.wallet_alert_usd) > 100000) errors.wallet_alert_usd = t('funding.err.alert')
  if (!/^\d{1,3}(\.\d{1,2})?$/.test(form.zzshu_card_margin_pct.trim()) || Number(form.zzshu_card_margin_pct) > 100)
    errors.zzshu_card_margin_pct = t('funding.err.zzshuMargin')
  if (!/^\d{1,4}$/.test(form.zzshu_points_alert.trim()) || Number(form.zzshu_points_alert) > 1000)
    errors.zzshu_points_alert = t('funding.err.zzshuPoints')
  for (const k of ['price_tolerance_pct', 'price_tolerance_usd'] as const)
    if (!/^\d{1,2}(\.\d{1,2})?$/.test(form[k].trim()) || Number(form[k]) > 50) errors[k] = t('funding.err.tolerance')
  if (bins.value.length > 20 || bins.value.some((b) => !BIN_RE.test(b))) errors.bins = t('funding.err.bins')
  if (blocked.value.length > 20 || blocked.value.some((b) => !BIN_RE.test(b))) errors.blocked = t('funding.err.bins')
  const options = view.value?.issuer_options ?? []
  if (
    !issuers.value.length ||
    issuers.value.length > 4 ||
    new Set(issuers.value).size !== issuers.value.length ||
    issuers.value.some((c) => !options.includes(c))
  )
    errors.issuers = t('funding.err.issuers')
  if (vmBins.value.length > 20 || vmBins.value.some((b) => !BIN_RE.test(b))) errors.vmBins = t('funding.err.vmBins')
  if (!/^\d{1,3}$/.test(form.vmReserve.trim()) || Number(form.vmReserve) > 100) errors.vmReserve = t('funding.err.vmReserve')
  const reuse = Number(form.reuseDays)
  if (!/^\d{1,3}$/.test(form.reuseDays.trim()) || (reuse !== 0 && (reuse < 30 || reuse > 365))) errors.reuseDays = t('funding.err.reuseDays')
  if (Object.values(productBins.value).some((l) => l.length > 20 || l.some((b) => !BIN_RE.test(b))))
    errors.productBins = t('funding.err.productBins')
  if (PRODUCT_BIN_KEYS.some((k) => parseRates(form.rates[k]) === null)) errors.rates = t('funding.err.rates')
  return !Object.keys(errors).length
}
const changed = computed(() => {
  const s = view.value?.settings
  if (!s) return false
  return (
    s.auto_recharge !== form.auto_recharge ||
    s.auto_open_cards !== form.auto_open_cards ||
    s.sweep_leftover !== form.sweep_leftover ||
    (s.upgrade_pay_difference ?? false) !== form.upgrade_pay_difference ||
    (s.cancel_renewal_before_upgrade ?? false) !== form.cancel_renewal_before_upgrade ||
    Number(s.wallet_alert_usd) !== Number(form.wallet_alert_usd) ||
    Number(s.zzshu_card_margin_pct) !== Number(form.zzshu_card_margin_pct) ||
    Number(s.zzshu_points_alert ?? 3) !== Number(form.zzshu_points_alert) ||
    Number(s.price_tolerance_pct ?? 5) !== Number(form.price_tolerance_pct) ||
    Number(s.price_tolerance_usd ?? 1) !== Number(form.price_tolerance_usd) ||
    Number(s.daily_cap_usd) !== Number(form.daily_cap_usd) ||
    Number(s.per_topup_max_usd) !== Number(form.per_topup_max_usd) ||
    s.bin_priority.join(' ') !== bins.value.join(' ') ||
    (s.bin_blocked ?? []).join(' ') !== blocked.value.join(' ') ||
    (s.bins_by_results ?? true) !== form.byResults ||
    (s.zzshu_card_issuers ?? []).join(' ') !== issuers.value.join(' ') ||
    (s.vmcardio_bin_priority ?? []).join(' ') !== vmBins.value.join(' ') ||
    Number(s.vmcardio_reserve_slots ?? 1) !== Number(form.vmReserve) ||
    Number(s.card_reuse_after_days ?? 40) !== Number(form.reuseDays) ||
    !sameProductBins(s.bin_priority_by_product, productBins.value) ||
    PRODUCT_BIN_KEYS.some((k) => ratesText(s.bin_rates?.[k]) !== form.rates[k].trim())
  )
})
async function save() {
  if (saving.value || !validate()) return
  if (form.auto_recharge && !view.value?.settings.auto_recharge && !(await confirmBox(t('funding.turningOn')))) return
  saving.value = true
  try {
    // the server asks for a passkey or a code; the shared client shows that dialog (ADR-084)
    fill(
      await api.save({
        auto_recharge: form.auto_recharge,
        auto_open_cards: form.auto_open_cards,
        sweep_leftover: form.sweep_leftover,
        upgrade_pay_difference: form.upgrade_pay_difference,
        cancel_renewal_before_upgrade: form.cancel_renewal_before_upgrade,
        wallet_alert_usd: form.wallet_alert_usd.trim(),
        zzshu_card_margin_pct: form.zzshu_card_margin_pct.trim(),
        zzshu_points_alert: Number(form.zzshu_points_alert),
        price_tolerance_pct: form.price_tolerance_pct.trim(),
        price_tolerance_usd: form.price_tolerance_usd.trim(),
        daily_cap_usd: form.daily_cap_usd.trim(),
        per_topup_max_usd: form.per_topup_max_usd.trim(),
        bin_priority: bins.value,
        bin_blocked: blocked.value,
        bins_by_results: form.byResults,
        zzshu_card_issuers: issuers.value,
        vmcardio_bin_priority: vmBins.value,
        vmcardio_reserve_slots: Number(form.vmReserve),
        card_reuse_after_days: Number(form.reuseDays),
        bin_priority_by_product: productBins.value,
        bin_rates: rates.value,
      }),
    )
    toastOk(t('funding.saved'))
  } catch (e) {
    if (isApiError(e) && te(`funding.err.${e.code}`)) ElMessage.error({ message: t(`funding.err.${e.code}`), grouping: true })
    else toastError(e)
  } finally {
    saving.value = false
  }
}
const stateType = (s: FundingTopup['state']) => (s === 'done' ? 'success' : s === 'failed' ? 'danger' : s === 'void' ? 'info' : 'warning')
const when = (iso: string | null) => (iso ? iso.replace('T', ' ').slice(0, 16) + ' UTC' : '—')
</script>

<template>
  <section class="funding" :aria-busy="loading">
    <div class="head">
      <h2 class="h">{{ t('funding.title') }}</h2>
      <el-button :icon="Refresh" :loading="loading" @click="load">{{ t('cardPool.refresh') }}</el-button>
    </div>
    <p class="muted small">{{ t('funding.hint') }}</p>
    <el-alert v-if="loadError" type="error" :closable="false" show-icon :title="t('cardPool.loadFailed')" role="alert" />
    <template v-if="view">
      <div class="today">
        <el-tag :type="view.settings.auto_recharge ? 'success' : 'info'" effect="plain">
          {{ view.settings.auto_recharge ? t('funding.on') : t('funding.off') }}
        </el-tag>
        <span class="small">{{ t('funding.today', { spent: view.today.spent_usd, left: view.today.left_usd }) }}</span>
      </div>
      <el-form label-position="top" class="form" :disabled="!auth.isAdmin" @submit.prevent="save">
        <el-form-item :label="t('funding.auto')">
          <el-switch v-model="form.auto_recharge" :aria-label="t('funding.auto')" />
          <div class="muted small">{{ t('funding.autoHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.open')">
          <el-switch v-model="form.auto_open_cards" :disabled="!form.auto_recharge" :aria-label="t('funding.open')" />
          <div class="muted small">{{ t('funding.openHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.sweep')">
          <el-switch v-model="form.sweep_leftover" :disabled="!form.auto_recharge" :aria-label="t('funding.sweep')" />
          <div class="muted small">{{ t('funding.sweepHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.upgradeDiff')">
          <el-switch v-model="form.upgrade_pay_difference" :aria-label="t('funding.upgradeDiff')" />
          <div class="muted small">{{ t('funding.upgradeDiffHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.cancelRenewal')">
          <el-switch v-model="form.cancel_renewal_before_upgrade" :aria-label="t('funding.cancelRenewal')" />
          <div class="muted small">{{ t('funding.cancelRenewalHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.tolerance')" :error="errors.price_tolerance_pct || errors.price_tolerance_usd">
          <div class="pair">
            <el-input v-model="form.price_tolerance_pct" inputmode="decimal" class="alert-input" :aria-label="t('funding.tolerancePct')"><template #suffix>%</template></el-input>
            <span class="muted">{{ t('funding.toleranceOr') }}</span>
            <el-input v-model="form.price_tolerance_usd" inputmode="decimal" class="alert-input" :aria-label="t('funding.toleranceUsd')"><template #suffix>USD</template></el-input>
          </div>
          <div class="muted small">{{ t('funding.toleranceHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.alert')" :error="errors.wallet_alert_usd">
          <el-input v-model="form.wallet_alert_usd" inputmode="decimal" class="alert-input"><template #suffix>USD</template></el-input>
          <div class="muted small">{{ t('funding.alertHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.zzshuMargin')" :error="errors.zzshu_card_margin_pct">
          <el-input v-model="form.zzshu_card_margin_pct" inputmode="decimal" class="alert-input"><template #suffix>%</template></el-input>
          <div class="muted small">{{ t('funding.zzshuMarginHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.zzshuPoints')" :error="errors.zzshu_points_alert">
          <el-input v-model="form.zzshu_points_alert" inputmode="numeric" class="alert-input" />
          <div class="muted small">{{ t('funding.zzshuPointsHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.reuseDays')" :error="errors.reuseDays">
          <el-input v-model="form.reuseDays" inputmode="numeric" class="alert-input" />
          <div class="muted small">{{ t('funding.reuseDaysHint') }}</div>
        </el-form-item>
        <div class="row">
          <el-form-item :label="t('funding.daily')" :error="errors.daily_cap_usd">
            <el-input v-model="form.daily_cap_usd" inputmode="decimal"><template #suffix>USD</template></el-input>
          </el-form-item>
          <el-form-item :label="t('funding.perTopup')" :error="errors.per_topup_max_usd">
            <el-input v-model="form.per_topup_max_usd" inputmode="decimal"><template #suffix>USD</template></el-input>
          </el-form-item>
        </div>
        <el-form-item :label="t('funding.bins')" :error="errors.bins">
          <el-input v-model="form.bins" class="mono" spellcheck="false" autocomplete="off" />
          <div class="muted small">{{ t('funding.binsHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.byResults')">
          <el-switch v-model="form.byResults" :aria-label="t('funding.byResults')" />
          <div class="muted small">{{ t('funding.byResultsHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.blocked')" :error="errors.blocked">
          <el-input v-model="form.blocked" class="mono blocked" spellcheck="false" autocomplete="off" />
          <div class="muted small">{{ t('funding.blockedHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.productBins')" :error="errors.productBins">
          <div class="product-bins">
            <el-input
              v-for="k in PRODUCT_BIN_KEYS"
              :key="k"
              v-model="form.productBins[k]"
              class="mono"
              spellcheck="false"
              autocomplete="off"
            >
              <template #prepend>{{ t(`funding.product.${k}`) }}</template>
            </el-input>
          </div>
          <div class="muted small">{{ t('funding.productBinsHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.rates')" :error="errors.rates">
          <div class="product-bins">
            <el-input v-for="k in PRODUCT_BIN_KEYS" :key="k" v-model="form.rates[k]" class="mono rates" spellcheck="false" autocomplete="off">
              <template #prepend>{{ t(`funding.product.${k}`) }}</template>
            </el-input>
          </div>
          <div class="muted small">{{ t('funding.ratesHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.issuers')" :error="errors.issuers">
          <el-input v-model="form.issuers" class="mono" spellcheck="false" autocomplete="off" />
          <div class="muted small">{{ t('funding.issuersHint', { options: (view.issuer_options ?? []).join(', ') || '-' }) }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.vmBins')" :error="errors.vmBins">
          <el-input v-model="form.vmBins" class="mono" spellcheck="false" autocomplete="off" />
          <div class="muted small">{{ t('funding.vmBinsHint') }}</div>
        </el-form-item>
        <el-form-item :label="t('funding.vmReserve')" :error="errors.vmReserve">
          <el-input v-model="form.vmReserve" inputmode="numeric" class="alert-input" />
          <div class="muted small">{{ t('funding.vmReserveHint') }}</div>
        </el-form-item>
        <el-button v-if="auth.isAdmin" type="primary" native-type="submit" :disabled="!changed">{{ t('funding.save') }}</el-button>
        <p v-else class="muted small">{{ t('funding.adminOnly') }}</p>
      </el-form>

      <h3 class="h3">{{ t('funding.log') }}</h3>
      <el-empty v-if="!view.topups.length" :description="t('funding.none')" :image-size="60" />
      <el-table v-else :data="view.topups" size="small" class="log">
        <el-table-column :label="t('funding.col.when')" min-width="150"><template #default="{ row }">{{ when(row.created_at) }}</template></el-table-column>
        <el-table-column :label="t('funding.col.kind')" width="110">
          <template #default="{ row }">{{ t(`funding.kind.${row.kind || 'recharge'}`) }}</template>
        </el-table-column>
        <el-table-column :label="t('funding.col.card')" width="110"><template #default="{ row }"><span class="mono">#{{ row.card_id }}</span></template></el-table-column>
        <el-table-column :label="t('funding.col.amount')" width="110"><template #default="{ row }">{{ row.amount }} {{ row.currency }}</template></el-table-column>
        <el-table-column :label="t('funding.col.state')" width="110">
          <template #default="{ row }"><el-tag :type="stateType(row.state)" size="small">{{ t(`funding.state.${row.state}`) }}</el-tag></template>
        </el-table-column>
        <el-table-column :label="t('funding.col.error')" min-width="120"><template #default="{ row }"><span class="mono small">{{ row.error || '' }}</span></template></el-table-column>
      </el-table>
    </template>
  </section>
</template>

<style scoped>
.funding { margin-bottom: 28px; }
.pair { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; width: 100%; }
.head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.h { margin: 0; font-size: 18px; }
.h3 { margin: 20px 0 8px; font-size: 15px; }
.today { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; margin: 8px 0 12px; }
.form { max-width: 640px; }
.alert-input { max-width: 200px; }
.row { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 0 16px; }
.product-bins { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 8px; width: 100%; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.muted { color: var(--el-text-color-secondary); }
.small { font-size: 13px; }
.gap { margin-bottom: 12px; }
.log { width: 100%; }
</style>

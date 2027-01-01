<script setup lang="ts">
/**
 * How an agreed price works (ADR-092), for the price of an unpaid order and for an offer in the chat:
 * the payment fee comes on top, or the amount is final; and which payment methods may be used.
 * The server decides; the figures here use the same fee rule (`buyerPriceFit`).
 */
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { buyerPriceFit, fromMinor, pricePoint, toMinor, type PaymentChannel } from '@24goods/shared'
import { apiV5 } from '../api'

const props = defineProps<{
  /** the amount typed in the form */
  amount: string
  currency: string
  /** the price without a payment fee that a final price can start from */
  list?: string | null
}>()
const emit = defineEmits<{ use: [amount: string] }>()
const final = defineModel<boolean>('final', { required: true })
const methods = defineModel<string[]>('methods', { required: true })
const { t } = useI18n()

const channels = ref<PaymentChannel[]>([])
const failed = ref(false)
onMounted(async () => {
  try {
    channels.value = await apiV5.site.paymentChannels()
  } catch {
    failed.value = true
  }
})
/** The methods the buyer can choose from, and the one with the highest fee among them. */
const usable = computed(() => channels.value.filter((c) => !methods.value.length || methods.value.includes(c.id)))
const top = computed(() => usable.value.reduce<PaymentChannel | null>((a, c) => (!a || c.permille > a.permille ? c : a), null))
const minor = (v: string | null | undefined) => (v && /^\d{1,9}(\.\d{1,2})?$/.test(v.trim()) ? toMinor(v.trim()) : null)
const left = computed(() => {
  const m = minor(props.amount)
  return final.value && top.value && m !== null ? buyerPriceFit(m, top.value.permille, top.value.fee_whole === true) : null
})
/** What the buyer pays per method when the fee comes on top. */
const totals = computed(() => {
  const m = minor(props.amount)
  if (final.value || m === null) return []
  const seen = new Map<string, string>()
  for (const c of usable.value) {
    const total = fromMinor(pricePoint(m, c.permille, c.fee_whole === true).total)
    if (!seen.has(c.fee_rate)) seen.set(c.fee_rate, total)
  }
  return [...seen].map(([rate, total]) => ({ rate, total }))
})
const withTopFee = computed(() => {
  const m = minor(props.list)
  return final.value && top.value && m !== null ? fromMinor(pricePoint(m, top.value.permille, top.value.fee_whole === true).total) : null
})
</script>

<template>
  <div class="terms">
    <el-form-item :label="t('priceTerms.mode')">
      <el-radio-group v-model="final" data-test="price-mode">
        <el-radio :value="true">{{ t('priceTerms.final') }}</el-radio>
        <el-radio :value="false">{{ t('priceTerms.plusFee') }}</el-radio>
      </el-radio-group>
      <div class="small muted hint">{{ t(final ? 'priceTerms.finalHint' : 'priceTerms.plusFeeHint') }}</div>
      <div v-if="withTopFee && withTopFee !== amount" class="small hint">
        <el-button link type="primary" size="small" @click="emit('use', withTopFee)">
          {{ t('priceTerms.useTop', { amount: withTopFee, c: currency, method: top?.label ?? '', rate: top?.fee_rate ?? '' }) }}
        </el-button>
      </div>
      <div v-if="left && top" class="small hint" role="status" data-test="price-left">
        {{ t('priceTerms.left', { amount: fromMinor(left.subtotal), fee: fromMinor(left.fee), c: currency, method: top.label, rate: top.fee_rate }) }}
      </div>
      <div v-for="x in totals" :key="x.rate" class="small hint">{{ t('priceTerms.pays', { amount: x.total, c: currency, rate: x.rate }) }}</div>
    </el-form-item>
    <el-form-item :label="t('products.form.payChannels')">
      <el-select v-model="methods" multiple clearable filterable collapse-tags collapse-tags-tooltip :placeholder="t('priceTerms.allMethods')" style="width: 100%">
        <el-option v-for="c in channels" :key="c.id" :value="c.id" :label="`${c.label} (${c.fee_rate})`" />
        <el-option v-for="id in methods.filter((m) => !channels.some((c) => c.id === m))" :key="id" :value="id" :label="id" />
      </el-select>
      <div v-if="failed" class="warn small hint" role="alert">{{ t('priceCalc.loadFailed') }}</div>
    </el-form-item>
  </div>
</template>

<style scoped>
.hint {
  width: 100%;
  line-height: 1.5;
}
.small {
  font-size: 12px;
}
</style>

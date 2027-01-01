<script setup lang="ts">
/**
 * A promo code on an order that is not paid yet (ADR-092): a buyer who forgot the code used to cancel
 * the order and place it again. The server prices the order; this only sends the code.
 */
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { cleanPromoCode, isApiError, promoErrorKey, type Order } from '@24goods/shared'
import { api } from '../api'
import { useTurnstile } from '../composables/useTurnstile'
import { useSiteStore } from '../stores/site'
import { confirm, showSuccessToast, toastError } from '../ui'
import TurnstileBox from './TurnstileBox.vue'

const props = defineProps<{ order: Order }>()
const emit = defineEmits<{ changed: [o: Order] }>()
const { t } = useI18n()
const site = useSiteStore()
const ts = useTurnstile('promo_validate')
const open = ref(false)
const input = ref('')
const busy = ref(false)
const error = ref('')
const show = computed(() => props.order.can_use_promo === true && (site.showPromo || !!props.order.promo_code))

/** A payment page opened before shows the old amount: say so before the amount changes. */
async function oldPaymentOk(): Promise<boolean> {
  return !props.order.channel || (await confirm(t('promo.newAmountTitle'), t('promo.newAmountBody')))
}
async function apply() {
  const code = cleanPromoCode(input.value)
  if (!code) {
    error.value = t(promoErrorKey('promo_invalid'))
    return
  }
  if (busy.value || !(await oldPaymentOk())) return
  busy.value = true
  error.value = ''
  try {
    emit('changed', await api.orders.applyPromo(props.order.id, code, ts.require()))
    open.value = false
    input.value = ''
    showSuccessToast(t('promo.applied', { code }))
  } catch (e) {
    if (isApiError(e) && !e.code.startsWith('promo_') && e.code !== 'turnstile_failed') toastError(e)
    else error.value = t(promoErrorKey(isApiError(e) ? e.code : null))
  } finally {
    busy.value = false
    if (ts.needed.value) ts.reset()
  }
}
async function remove() {
  if (busy.value || !(await oldPaymentOk())) return
  busy.value = true
  try {
    emit('changed', await api.orders.removePromo(props.order.id))
  } catch (e) {
    toastError(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div v-if="show" class="order-promo" data-testid="order-promo">
    <div v-if="order.promo_code" class="line">
      <span class="ok">{{ t('promo.applied', { code: order.promo_code }) }}</span>
      <button type="button" class="lnk" :disabled="busy" @click="remove">{{ t('promo.remove') }}</button>
    </div>
    <button v-else-if="!open" type="button" class="lnk" @click="open = true">{{ t('promo.haveCode') }}</button>
    <form v-else @submit.prevent="apply">
      <div class="line">
        <van-field
          v-model="input"
          class="fld"
          autocapitalize="characters"
          autocomplete="off"
          maxlength="32"
          :placeholder="t('promo.placeholder')"
          :error-message="error"
        />
        <van-button round type="primary" size="small" native-type="submit" class="btn" :loading="busy">{{ t('promo.apply') }}</van-button>
      </div>
      <TurnstileBox :ts="ts" />
    </form>
  </div>
</template>

<style scoped>
.order-promo {
  margin-top: 8px;
  font-size: 14px;
}
.line {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.ok {
  color: var(--c-success, #07a35a);
}
.lnk {
  min-height: 44px;
  padding: 0;
  border: 0;
  background: none;
  color: var(--c-link);
  font: inherit;
  cursor: pointer;
}
.fld {
  flex: 1;
  min-width: 0;
  padding-left: 0;
}
.btn {
  flex: none;
  min-width: 72px;
  min-height: 44px;
}
</style>

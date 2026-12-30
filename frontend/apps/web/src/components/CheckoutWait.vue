<script setup lang="ts">
/**
 * What the buyer sees between tapping the last checkout button and the payment code appearing
 * (owner 2026-12-18, issue #191 §UX). Until then the only feedback was a spinner inside the button,
 * which for a 16-second order create reads as "nothing is happening" — so buyers went back and
 * ordered a second time.
 *
 * It covers the whole screen on purpose: while an order is being created there is nothing else to
 * do, and the sheet behind it must not be closed and tapped again. After `SLOW_AFTER_MS` it adds
 * the one thing the buyer needs to hear — keep waiting, do not order again.
 */
import { computed, toRef } from 'vue'
import { useI18n } from 'vue-i18n'
import { APPEAR_AFTER_MS, useWaitHint } from '../lib/waitHint'

const props = withDefaults(defineProps<{ show: boolean; phase?: 'placing' | 'checking' | 'payment' }>(), {
  phase: 'placing',
})
const { t } = useI18n()
const active = toRef(props, 'show')
// a step that answers at once must not flash a full-screen card at the buyer
const visible = useWaitHint(active, APPEAR_AFTER_MS)
const slow = useWaitHint(active)
const title = computed(() => t(`wait.${props.phase}.title`))
const body = computed(() => t(`wait.${props.phase}.body`))
</script>

<template>
  <van-overlay :show="visible" class="cw" :z-index="2500">
    <div class="cw-card" role="status" aria-live="polite">
      <van-loading size="28" />
      <p class="cw-title">{{ title }}</p>
      <p class="cw-body">{{ body }}</p>
      <p v-if="slow" class="cw-slow">{{ t('wait.slow') }}</p>
    </div>
  </van-overlay>
</template>

<style scoped>
.cw {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
}
.cw-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 12px;
  width: min(320px, 100%);
  padding: 28px 20px;
  text-align: center;
  background: var(--c-surface);
  border-radius: var(--radius-s);
}
.cw-title {
  margin: 0;
  font-size: 16px;
  font-weight: 600;
}
.cw-body,
.cw-slow {
  margin: 0;
  font-size: 13px;
  line-height: 1.5;
  color: var(--c-text-2);
}
.cw-slow {
  padding-top: 12px;
  color: var(--c-price);
  border-top: 1px solid var(--c-line);
}
</style>

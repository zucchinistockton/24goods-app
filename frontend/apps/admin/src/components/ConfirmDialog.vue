<script setup lang="ts">
/**
 * Confirms one sensitive change (ADR-084). The server wrote the summary: what is shown here is what
 * will be done, even if the page behind it was tampered with on the way.
 */
import { computed, nextTick, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { errorI18nKey, passkeyCancelled, pickOtp, usePasskey, type ApiError, type Confirmation } from '@24goods/shared'
import { setConfirmHandler } from '../api'
import { toastError } from '../ui'

type Proof = Record<string, unknown> | null
const { t, te } = useI18n()
const open = ref(false)
const ask = ref<Confirmation | null>(null)
const failed = ref('')
const code = ref('')
const busy = ref(false)
const codeInput = ref<{ focus: () => void } | null>(null)
let done: ((p: Proof) => void) | null = null

const flat = (s: string) => s.replace(/\W/g, '_')
const title = computed(() => {
  const k = `confirmAction.${flat(ask.value?.action ?? '')}`
  return te(k) ? t(k) : (ask.value?.action ?? '')
})
const field = (f: string) => {
  const k = `confirmField.${flat(f)}`
  return te(k) ? t(k) : f
}
const value = (v: string | null) =>
  v === 'on' ? t('twoFactor.on') : v === 'off' ? t('twoFactor.off') : v === '' || v === null ? '—' : v

setConfirmHandler((c: Confirmation, err?: ApiError) => {
  finish(null) // a second question replaces an unanswered one
  ask.value = c
  failed.value = err ? t(errorI18nKey(err)) : ''
  code.value = ''
  open.value = true
  return new Promise<Proof>((resolve) => (done = resolve))
})
function finish(p: Proof) {
  const f = done
  done = null
  open.value = false
  f?.(p)
}
async function confirm() {
  const c = ask.value
  if (!c || busy.value) return
  if (c.method === 'totp') {
    const typed = pickOtp(code.value)
    if (!/^\d{6}$/.test(typed)) return void (failed.value = t('passkey.codeNeeded'))
    return finish({ code: typed })
  }
  busy.value = true
  failed.value = ''
  try {
    finish({ passkey: await usePasskey(c.options ?? {}) })
  } catch (e) {
    if (passkeyCancelled(e)) failed.value = t('passkey.deviceNo') // this dialog stays open
    else toastError(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <el-dialog
    v-model="open"
    :title="t('passkey.confirmTitle')"
    width="min(480px, 96vw)"
    append-to-body
    destroy-on-close
    :close-on-click-modal="false"
    data-testid="confirm-dialog"
    @opened="nextTick(() => codeInput?.focus())"
    @closed="finish(null)"
  >
    <form v-if="ask" id="confirm-form" @submit.prevent="confirm">
      <p class="what">{{ title }}</p>
      <dl v-if="ask.lines.length" class="lines">
        <div v-for="(l, i) in ask.lines" :key="i">
          <dt>{{ field(l.field) }}</dt>
          <dd>
            <template v-if="l.old !== null"><span class="old">{{ value(l.old) }}</span><span aria-hidden="true"> → </span></template>
            <strong>{{ value(l.new) }}</strong>
          </dd>
        </div>
      </dl>
      <p class="muted">{{ ask.method === 'passkey' ? t('passkey.confirmHint') : t('passkey.confirmCodeHint') }}</p>
      <el-alert v-if="failed" type="error" :closable="false" show-icon :title="failed" role="alert" class="gap" />
      <el-input v-if="ask.method === 'totp'" ref="codeInput" v-model="code" size="large" class="code" maxlength="12" inputmode="numeric" autocomplete="one-time-code" :placeholder="t('twoFactor.codeLabel')" :aria-label="t('twoFactor.codeLabel')" />
    </form>
    <template #footer>
      <el-button @click="finish(null)">{{ t('common.cancel') }}</el-button>
      <el-button type="primary" native-type="submit" form="confirm-form" :loading="busy">{{ ask?.method === 'passkey' ? t('passkey.confirmWith') : t('common.confirm') }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.what {
  margin: 0 0 12px;
  font-size: 16px;
  font-weight: 600;
}
.lines {
  margin: 0 0 12px;
  padding: 4px 12px;
  border: 1px solid var(--el-border-color);
  border-radius: 8px;
}
.lines > div {
  padding: 8px 0;
}
.lines > div + div {
  border-top: 1px solid var(--el-border-color-lighter);
}
dt {
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
dd {
  margin: 2px 0 0;
  overflow-wrap: anywhere;
}
.old {
  color: var(--el-text-color-secondary);
}
.gap {
  margin: 10px 0;
}
.code :deep(input) {
  font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  letter-spacing: 0.2em;
  text-align: center;
}
</style>

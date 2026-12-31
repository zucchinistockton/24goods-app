<script setup lang="ts">
/** ADR-089: a buyer notes what they changed on a delivered account (login, password, 2FA key, remark). */
import { computed, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import type { DeliveryInfo } from '../types'
import { buildEdit, splitCard, type AccountEdit, type RevealedCard } from '../delivery'
import { isTwoFactorField } from '../totp'

const props = defineProps<{
  card: RevealedCard
  info?: DeliveryInfo | null
  labelOf: (f: { label: string; extra: boolean; index: number }) => string
  save: (card: RevealedCard, edit: AccountEdit) => Promise<boolean>
}>()
const emit = defineEmits<{ close: [] }>()
const { t } = useI18n()

const fields = splitCard(props.card.code, props.info)
const values = ref(fields.map((f) => props.card.edit?.fields[String(f.index)] ?? f.value))
const totp = ref(props.card.edit?.totp ?? '')
const note = ref(props.card.edit?.note ?? '')
const askTotp = !fields.some((f) => isTwoFactorField(f.label, f.value, fields.length))
const edit = computed(() => buildEdit(fields, values.value, totp.value, note.value))
const busy = ref(false)

async function send(e: AccountEdit | null) {
  if (!e || busy.value) return
  busy.value = true
  try {
    if (await props.save(props.card, e)) emit('close')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <form class="de" data-test="account-edit" @submit.prevent="send(edit)">
    <p class="de-hint">{{ t('delivery.editHint') }}</p>
    <label v-for="(f, i) in fields" :key="f.index" class="de-row">
      <span class="de-label">{{ labelOf(f) }}</span>
      <input v-model="values[i]" class="de-in" maxlength="500" :placeholder="f.value" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" />
    </label>
    <label v-if="askTotp" class="de-row">
      <span class="de-label">{{ t('delivery.editTotp') }}</span>
      <input v-model="totp" class="de-in" maxlength="500" autocomplete="off" autocapitalize="off" autocorrect="off" spellcheck="false" data-test="edit-totp" />
    </label>
    <label class="de-row">
      <span class="de-label">{{ t('delivery.editNote') }}</span>
      <textarea v-model="note" class="de-in de-note" rows="2" maxlength="1000" data-test="edit-note" />
    </label>
    <p v-if="!edit" class="de-err" role="alert">{{ t('delivery.editBadTotp') }}</p>
    <div class="de-actions">
      <button type="submit" class="de-btn primary" :disabled="busy || !edit">{{ busy ? t('common.loading') : t('common.save') }}</button>
      <button type="button" class="de-btn" :disabled="busy" @click="emit('close')">{{ t('common.cancel') }}</button>
      <button v-if="card.edit" type="button" class="de-btn danger" :disabled="busy" @click="send({ fields: {}, totp: '', note: '' })">
        {{ t('delivery.editRemove') }}
      </button>
    </div>
  </form>
</template>

<style scoped>
.de {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 10px 8px 10px 0;
}
.de-hint {
  margin: 0;
  font-size: 12px;
  line-height: 18px;
  color: var(--c-muted, #6b6b6b);
}
.de-row {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.de-label {
  font-size: 12px;
  color: var(--c-muted, #6b6b6b);
}
.de-in {
  width: 100%;
  box-sizing: border-box;
  min-height: 44px;
  padding: 8px 10px;
  border: 1px solid var(--c-line, #d9d9d9);
  border-radius: 8px;
  background: var(--c-surface, #fff);
  color: inherit;
  /* 16px: iOS zooms into smaller inputs */
  font: 16px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
}
.de-note {
  font-family: inherit;
  resize: vertical;
}
.de-err {
  margin: 0;
  font-size: 12px;
  line-height: 18px;
  color: var(--c-danger, #c62828);
}
.de-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}
.de-btn {
  min-height: 44px;
  padding: 0 16px;
  border-radius: 999px;
  border: 1px solid var(--c-line, #d9d9d9);
  background: var(--c-surface, #fff);
  color: inherit;
  font: inherit;
  font-size: 13px;
  cursor: pointer;
}
.de-btn.primary {
  background: var(--c-accent, #ffd60a);
  border-color: var(--c-accent, #ffd60a);
  color: var(--c-on-accent, #1f1f1f);
  font-weight: 700;
}
.de-btn.danger {
  border-color: transparent;
  background: none;
  color: var(--c-danger, #c62828);
}
.de-btn:disabled {
  opacity: 0.6;
  cursor: default;
}
</style>

<script setup lang="ts">
/** Telegram Premium is a gift to a public user name: all we ask for, no password and no session. */
import { computed, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { telegramName } from '../lib/telegramName'

const props = defineProps<{ show: boolean }>()
const emit = defineEmits<{ 'update:show': [v: boolean]; confirm: [name: string, share: boolean] }>()
const { t } = useI18n()
const text = ref('')
const name = computed(() => telegramName(text.value))
/** typed enough to be wrong (not while the first letters are typed) */
const bad = computed(() => text.value.trim().length >= 4 && !name.value)
watch(
  () => props.show,
  (v) => {
    if (v) text.value = ''
  },
)
function confirm() {
  if (name.value) emit('confirm', name.value, false)
}
</script>

<template>
  <van-popup :show="show" position="bottom" round closeable safe-area-inset-bottom teleport="body" class="buy-sheet" @update:show="emit('update:show', $event)">
    <form class="sheet" @submit.prevent="confirm">
      <h2>{{ t('direct.telegram.title') }}</h2>
      <p class="lead">{{ t('direct.telegram.lead') }}</p>
      <label class="label" for="telegram-name">{{ t('direct.telegram.label') }}</label>
      <input
        id="telegram-name"
        v-model="text"
        class="name"
        type="text"
        maxlength="80"
        placeholder="@username"
        autocomplete="off"
        autocapitalize="none"
        autocorrect="off"
        spellcheck="false"
        aria-describedby="telegram-hint"
        :aria-invalid="bad"
        data-testid="telegram-name"
      />
      <p id="telegram-hint" class="hint" aria-live="polite">
        <span v-if="bad" class="bad" data-testid="telegram-bad">{{ t('errors.session_telegram_name') }}</span>
        <template v-else-if="name">
          {{ t('direct.telegram.check') }}
          <a :href="`https://t.me/${name}`" target="_blank" rel="noopener noreferrer" class="site-link" data-testid="telegram-link">t.me/{{ name }}</a>
        </template>
        <template v-else>{{ t('direct.telegram.find') }}</template>
      </p>
      <p class="hint">{{ t('direct.telegram.final') }}</p>
      <van-button block round type="primary" size="large" native-type="submit" class="go" :disabled="!name">{{ t('direct.continue') }}</van-button>
    </form>
  </van-popup>
</template>

<style scoped>
.sheet {
  padding: 20px 16px 16px;
}
.sheet h2 {
  margin: 0 0 8px;
  font-size: 18px;
}
.lead {
  margin: 0 0 16px;
  font-size: 14px;
  line-height: 1.6;
  color: var(--c-text-2);
}
.label {
  display: block;
  margin-bottom: 6px;
  font-size: 13px;
  font-weight: 600;
  color: var(--c-text-2);
}
.name {
  box-sizing: border-box;
  width: 100%;
  height: 48px;
  padding: 0 12px;
  border: 1px solid var(--c-fill-strong);
  border-radius: 10px;
  background: var(--c-fill);
  color: var(--c-text);
  font: inherit;
  font-size: 16px;
}
.hint {
  margin: 8px 0 0;
  font-size: 13px;
  line-height: 1.5;
  color: var(--c-text-2);
}
.bad {
  color: var(--c-bad-ink);
}
.go {
  margin-top: 16px;
}
</style>

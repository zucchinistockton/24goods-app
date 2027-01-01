<script setup lang="ts">
/** ADR-088, ADR-094: a supplier's webhook: the address to enter there, the signing secret, and what arrived. */
import { ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { copyText, formatDateTime, isApiError } from '@24goods/shared'
import { client } from '../api'
import { createSuppliersApi, WEBHOOK_SECRET_RE, type AdminSupplier, type SupplierWebhook } from '../api-suppliers'
import { secretChange, secretFromServer, type SecretField } from '../lib/secret'
import { toastError, toastOk } from '../ui'
import SecretInput from './SecretInput.vue'

const open = defineModel<boolean>({ required: true })
const props = defineProps<{ supplier: AdminSupplier | null }>()
const api = createSuppliersApi(client)
const { t, locale } = useI18n()
const info = ref<SupplierWebhook | null>(null)
const secret = ref<SecretField>(secretFromServer())
const error = ref('')
/** the texts that differ per supplier */
const own = (key: string) => t(`suppliers.webhook.${props.supplier?.adapter === 'avanfinity' ? 'avanfinity' : 'smspool'}.${key}`)
const busy = ref(false)

function show(w: SupplierWebhook) {
  info.value = w
  secret.value = secretFromServer(w.secret)
}
async function load() {
  if (!props.supplier) return
  busy.value = true
  error.value = ''
  try {
    show(await api.webhook(props.supplier.id))
  } catch (e) {
    toastError(e)
  } finally {
    busy.value = false
  }
}
watch(open, (v) => {
  info.value = null
  if (v) void load()
})
async function save() {
  const change = secretChange(secret.value)
  if (!props.supplier || !change) return
  error.value = change.value !== null && !WEBHOOK_SECRET_RE.test(change.value) ? t('suppliers.webhook.badSecret') : ''
  if (error.value) return
  busy.value = true
  try {
    show(await api.setWebhook(props.supplier.id, change.value))
    toastOk(t('common.saved'))
  } catch (e) {
    if (isApiError(e) && e.code === 'webhook_secret') error.value = t('suppliers.webhook.badSecret')
    else toastError(e)
  } finally {
    busy.value = false
  }
}
async function copy() {
  if (info.value && (await copyText(info.value.url))) toastOk(t('common.copied'))
}
const at = (v: string | null) => (v ? formatDateTime(v, locale.value) : t('suppliers.webhook.never'))
</script>

<template>
  <el-dialog v-model="open" :title="t('suppliers.webhook.title', { name: supplier?.label ?? '' })" width="min(600px, 96vw)">
    <div v-loading="busy && !info" class="box" data-test="supplier-webhook">
      <template v-if="info">
        <ol class="steps">
          <li v-for="n in 4" :key="n">{{ own(`step${n}`) }}</li>
        </ol>
        <el-form label-position="top" @submit.prevent="save">
          <el-form-item :label="own('url')">
            <el-input :model-value="info.url" readonly class="mono" data-test="webhook-url">
              <template #append><el-button @click="copy">{{ t('common.copy') }}</el-button></template>
            </el-input>
          </el-form-item>
          <SecretInput v-model="secret" :label="t('suppliers.webhook.secret')" placeholder="whsec_…" />
          <div v-if="error" class="err small">{{ error }}</div>
        </el-form>
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item :label="t('suppliers.webhook.lastTest')">
            <el-tag v-if="info.last_test_at" type="success" size="small">{{ at(info.last_test_at) }}</el-tag>
            <span v-else>{{ at(null) }}</span>
          </el-descriptions-item>
          <el-descriptions-item :label="own('lastEvent')">{{ at(info.last_event_at) }}</el-descriptions-item>
          <el-descriptions-item :label="t('suppliers.webhook.count')">{{ info.events_24h }}</el-descriptions-item>
        </el-descriptions>
        <p class="muted small">{{ own('note') }}</p>
      </template>
    </div>
    <template #footer>
      <el-button :loading="busy" @click="load">{{ t('common.refresh') }}</el-button>
      <el-button type="primary" :loading="busy" :disabled="!secretChange(secret)" @click="save">{{ t('common.save') }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.box {
  min-height: 120px;
}
.steps {
  margin: 0 0 16px;
  padding-left: 20px;
  line-height: 1.7;
}
.small {
  font-size: 12px;
}
.err {
  color: var(--el-color-danger);
  margin: -8px 0 12px;
}
</style>

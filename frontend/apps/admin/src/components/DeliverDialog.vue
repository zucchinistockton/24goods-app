<script setup lang="ts">
/**
 * Hand over a manual order, change what was handed over, or set its after-sales period (ADR-093).
 * Files: pictures and plain text of any kind (.txt, .yaml, .json …). Earlier versions are kept.
 */
import { computed, reactive, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import type { UploadRequestOptions } from 'element-plus'
import { compressImage, formatBytes, imageExtension, safeAssetUrl, type Attachment, type Order } from '@24goods/shared'
import { api } from '../api'
import { AFTER_SALES_UNITS, afterSalesFromForm, afterSalesValid, type AfterSalesUnit } from '../lib/delivery'
import { toastError, toastOk } from '../ui'

export type DeliverMode = 'deliver' | 'update' | 'period'
const props = defineProps<{ mode: DeliverMode | null; order: Order | null }>()
const emit = defineEmits<{ close: []; done: [o: Order] }>()
const { t, locale } = useI18n()

const MAX_FILES = 10
const MAX_TEXT_BYTES = 1024 * 1024
const f = reactive({ text: '', files: [] as Attachment[], unit: 'default' as AfterSalesUnit, value: 7, uploading: 0, busy: false, error: '' })
const open = computed({ get: () => props.mode !== null, set: (v: boolean) => !v && emit('close') })
const title = computed(() => t({ deliver: 'orders.deliver', update: 'custom.update', period: 'custom.period' }[props.mode ?? 'deliver']))
/** In the period dialog "as sold" makes no sense: the period is being set. */
const units = computed(() => AFTER_SALES_UNITS.filter((u) => props.mode !== 'period' || u !== 'default'))

watch(
  () => props.mode,
  (m) => {
    if (!m) return
    const d = m === 'update' ? props.order?.manual_delivery : null
    f.text = d?.text ?? ''
    f.files = [...(d?.files ?? (d?.attachment ? [d.attachment] : []))]
    f.unit = m === 'period' ? 'days' : 'default'
    f.value = 7
    f.error = ''
  },
  { immediate: true },
)

async function add(file: File) {
  if (f.files.length + f.uploading >= MAX_FILES) {
    f.error = t('custom.tooMany', { n: MAX_FILES })
    return
  }
  f.error = ''
  f.uploading++
  try {
    if (file.type.startsWith('image/')) {
      const c = await compressImage(file)
      f.files.push(await api.upload(c.blob, { kind: 'image', filename: `delivery.${imageExtension(c.blob.type || file.type)}` }))
    } else if (file.size > MAX_TEXT_BYTES) f.error = t('custom.tooBig')
    else f.files.push(await api.upload(file, { kind: 'file', filename: file.name || 'delivery.txt' }))
  } catch (e) {
    toastError(e)
  } finally {
    f.uploading--
  }
}
const upload = (o: UploadRequestOptions) => add(o.file)
function onPaste(e: ClipboardEvent) {
  const files = [...(e.clipboardData?.files ?? [])]
  if (!files.length) return
  e.preventDefault()
  files.forEach((x) => void add(x))
}

function period(): { hours: number } | { months: number } | null {
  const v = afterSalesFromForm(f.unit, f.value)
  if (v.after_sales_months != null) return { months: v.after_sales_months }
  return v.after_sales_hours != null ? { hours: v.after_sales_hours } : null
}

async function submit() {
  const o = props.order
  if (!o || f.busy || !props.mode) return
  const text = f.text.trim()
  if (props.mode !== 'period' && !text && !f.files.length) {
    f.error = t('custom.empty')
    return
  }
  if (props.mode !== 'update' && !afterSalesValid(f.unit, f.value)) {
    f.error = t(`delivery.invalid.${f.unit}`)
    return
  }
  f.busy = true
  f.error = ''
  try {
    const files = f.files.map((x) => x.id)
    const p = period()
    const out =
      props.mode === 'deliver'
        ? await api.orders.deliver(o.id, { text, attachment_ids: files, ...(p ? { after_sales: p } : {}) })
        : props.mode === 'update'
          ? await api.orders.updateDelivery(o.id, { text, attachment_ids: files })
          : await api.orders.setAfterSalesPeriod(o.id, p ?? { hours: 0 })
    toastOk(t({ deliver: 'orders.delivered', update: 'custom.updated', period: 'custom.periodSaved' }[props.mode]))
    emit('done', out)
    emit('close')
  } catch (e) {
    toastError(e)
  } finally {
    f.busy = false
  }
}
</script>

<template>
  <el-dialog v-model="open" :title="title" width="min(560px, 94vw)" append-to-body>
    <el-form label-position="top" @submit.prevent="submit" @paste="onPaste">
      <template v-if="mode !== 'period'">
        <el-alert v-if="mode === 'update'" type="info" :closable="false" show-icon :title="t('custom.updateHint')" class="gap" />
        <el-form-item :label="t('orders.deliverText')">
          <el-input v-model="f.text" type="textarea" :rows="6" :placeholder="t('orders.deliverPlaceholder')" maxlength="5000" show-word-limit />
        </el-form-item>
        <el-form-item :label="t('custom.files')">
          <el-upload multiple :show-file-list="false" :http-request="upload" accept="image/jpeg,image/png,image/webp,.txt,.yaml,.yml,.json,.toml,.ini,.conf,.cfg,.csv,.md,.log,.ovpn,text/plain">
            <el-button :loading="f.uploading > 0">{{ t('custom.addFiles') }}</el-button>
          </el-upload>
          <div class="hint muted">{{ t('custom.filesHint', { n: MAX_FILES }) }}</div>
          <ul v-if="f.files.length" class="files" data-test="deliver-files">
            <li v-for="(x, i) in f.files" :key="x.id">
              <a :href="safeAssetUrl(x.url) ?? undefined" target="_blank" rel="noopener noreferrer">{{ x.name ?? t('custom.picture', { n: i + 1 }) }}</a>
              <span class="muted small">{{ formatBytes(x.bytes, locale) }}</span>
              <el-button link type="danger" size="small" @click="f.files.splice(i, 1)">{{ t('common.delete') }}</el-button>
            </li>
          </ul>
        </el-form-item>
      </template>
      <el-form-item v-if="mode !== 'update'" :label="t('delivery.afterSales')">
        <el-select v-model="f.unit" style="width: 200px">
          <el-option v-for="u in units" :key="u" :value="u" :label="u === 'default' ? t('custom.asSold') : t(`delivery.unit.${u}`)" />
        </el-select>
        <el-input-number v-if="f.unit !== 'default'" v-model="f.value" :min="f.unit === 'months' ? 1 : f.unit === 'days' ? 1 : 0" :max="f.unit === 'hours' ? 8760 : f.unit === 'days' ? 365 : 12" class="num" />
        <div class="hint muted">{{ t('custom.periodHint') }}</div>
      </el-form-item>
      <p v-if="f.error" class="err" role="alert">{{ f.error }}</p>
    </el-form>
    <template #footer>
      <el-button @click="open = false">{{ t('common.cancel') }}</el-button>
      <el-button type="success" :loading="f.busy" :disabled="f.uploading > 0" @click="submit">{{ mode === 'deliver' ? t('orders.deliver') : t('common.save') }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.gap {
  margin-bottom: 12px;
}
.hint {
  width: 100%;
  font-size: 12px;
  line-height: 1.5;
  margin-top: 4px;
}
.files {
  width: 100%;
  margin: 8px 0 0;
  padding: 0;
  list-style: none;
}
.files li {
  display: flex;
  align-items: center;
  gap: 10px;
  overflow-wrap: anywhere;
}
.small {
  font-size: 12px;
}
.num {
  margin-left: 8px;
}
.err {
  margin: 0;
  color: var(--el-color-danger);
  font-size: 13px;
}
</style>

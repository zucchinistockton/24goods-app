<script setup lang="ts">
/**
 * Our account at card.zzshu.pro (ADR-096): points, what an order costs, past orders, recharge with a
 * bought card key, and the switch that puts ZZSHU first during a promotion. The API key is shown
 * masked only; a card key is worth money and is cleared from the form as soon as it was sent.
 */
import { computed, onMounted, reactive, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { Refresh } from '@element-plus/icons-vue'
import { isApiError } from '@24goods/shared'
import { client } from '../api'
import { CARD_KEY_RE, createFundingApi, createZzshuApi, type FundingSettings, type ZzshuAccount } from '../api-procurement'
import { useAuthStore } from '../stores/auth'
import { toastError, toastOk } from '../ui'

const MODES = ['off', 'on', 'auto'] as const
const api = createZzshuApi(client)
const funding = createFundingApi(client)
const auth = useAuthStore()
const { t, te } = useI18n()

const account = ref<ZzshuAccount | null>(null)
const settings = ref<FundingSettings | null>(null)
const loading = ref(false)
const failed = ref('')
const code = ref('')
const codeError = ref('')
const busy = ref(false)
const form = reactive<{ first: (typeof MODES)[number]; until: string }>({ first: 'off', until: '' })

function explain(e: unknown): string {
  return isApiError(e) && te(`zzshu.err.${e.code}`) ? t(`zzshu.err.${e.code}`) : ''
}
function fill(s: FundingSettings) {
  settings.value = s
  form.first = s.zzshu_first ?? 'off'
  form.until = s.zzshu_first_until ?? ''
}
async function load(page = 1) {
  loading.value = true
  failed.value = ''
  // the switch must work even while ZZSHU itself does not answer
  const [a, f] = await Promise.allSettled([api.get(page), funding.get()])
  if (a.status === 'fulfilled') account.value = a.value
  else failed.value = explain(a.reason) || t('cardPool.loadFailed')
  if (f.status === 'fulfilled') fill(f.value.settings)
  else toastError(f.reason)
  loading.value = false
}
onMounted(() => load())

const cost = computed(() => {
  const n = account.value?.last_cost
  return n === null || n === undefined ? t('zzshu.unknown') : n === 0 ? t('zzshu.free') : t('zzshu.perOrderValue', { n })
})
const changed = computed(
  () =>
    !!settings.value &&
    ((settings.value.zzshu_first ?? 'off') !== form.first || (form.first === 'on' && (settings.value.zzshu_first_until ?? '') !== (form.until || ''))),
)
async function save() {
  if (busy.value) return
  busy.value = true
  try {
    fill((await funding.save({ zzshu_first: form.first, zzshu_first_until: form.first === 'on' ? form.until || '' : '' })).settings)
    toastOk(t('zzshu.saved'))
  } catch (e) {
    toastError(e)
  } finally {
    busy.value = false
  }
}
async function recharge() {
  const value = code.value.trim()
  codeError.value = CARD_KEY_RE.test(value) ? '' : t('zzshu.err.code')
  if (codeError.value || busy.value) return
  busy.value = true
  try {
    const r = await api.recharge(value)
    code.value = ''
    toastOk(t('zzshu.recharged', { added: r.added ?? '?', points: r.points ?? '?' }))
    await load()
  } catch (e) {
    const why = explain(e)
    if (why) codeError.value = why
    else toastError(e)
  } finally {
    busy.value = false
  }
}
const statusType = (s: string | null) => (s === 'success' ? 'success' : s === 'failed' ? 'danger' : 'info')
</script>

<template>
  <section class="zzshu" :aria-busy="loading">
    <div class="head">
      <h2 class="h">{{ t('zzshu.title') }}</h2>
      <el-button :icon="Refresh" :loading="loading" @click="load(account?.page)">{{ t('cardPool.refresh') }}</el-button>
    </div>
    <p class="muted small">{{ t('zzshu.hint') }}</p>
    <el-alert v-if="failed" type="error" :closable="false" show-icon :title="failed" role="alert" />
    <dl v-if="account" class="facts">
      <div><dt>{{ t('zzshu.points') }}</dt><dd class="big">{{ account.points }}</dd></div>
      <div><dt>{{ t('zzshu.perOrder') }}</dt><dd>{{ cost }}</dd></div>
      <div><dt>{{ t('zzshu.used') }}</dt><dd>{{ account.used ?? '—' }} / {{ account.max_uses ?? '—' }}</dd></div>
      <div><dt>{{ t('zzshu.key') }}</dt><dd class="mono">{{ account.key }}</dd><dd class="muted small">{{ t('zzshu.keyHint') }}</dd></div>
    </dl>

    <div v-if="auth.isAdmin" class="forms">
      <el-form label-position="top" @submit.prevent="recharge">
        <el-form-item :label="t('zzshu.recharge')" :error="codeError">
          <el-input v-model="code" class="mono" placeholder="BIND-XXXXXXXX" autocomplete="off" spellcheck="false" maxlength="80" />
          <div class="muted small">{{ t('zzshu.rechargeHint') }}</div>
        </el-form-item>
        <el-button type="primary" native-type="submit" :disabled="!code.trim() || busy">{{ t('zzshu.rechargeDo') }}</el-button>
      </el-form>
      <el-form v-if="settings" label-position="top" @submit.prevent="save">
        <el-form-item :label="t('zzshu.first')">
          <el-radio-group v-model="form.first" :aria-label="t('zzshu.first')">
            <el-radio v-for="m in MODES" :key="m" :value="m">{{ t(`zzshu.mode.${m}`) }}</el-radio>
          </el-radio-group>
          <div class="muted small">{{ form.first === 'auto' ? t('zzshu.autoHint') : t('zzshu.firstHint') }}</div>
        </el-form-item>
        <el-form-item v-if="form.first === 'on'" :label="t('zzshu.until')">
          <el-date-picker v-model="form.until" type="date" value-format="YYYY-MM-DD" :aria-label="t('zzshu.until')" />
          <div class="muted small">{{ t('zzshu.untilHint') }}</div>
        </el-form-item>
        <el-button type="primary" native-type="submit" :disabled="!changed || busy">{{ t('zzshu.save') }}</el-button>
      </el-form>
    </div>

    <template v-if="account">
      <h3 class="h3">{{ t('zzshu.orders') }}</h3>
      <el-empty v-if="!account.orders.length" :description="t('zzshu.none')" :image-size="60" />
      <el-table v-else :data="account.orders" size="small">
        <el-table-column :label="t('zzshu.col.at')" min-width="150"><template #default="{ row }">{{ row.at ?? '—' }}</template></el-table-column>
        <el-table-column :label="t('zzshu.col.plan')" width="110"><template #default="{ row }">{{ row.plan ?? '—' }}</template></el-table-column>
        <el-table-column :label="t('zzshu.col.status')" width="120">
          <template #default="{ row }"><el-tag :type="statusType(row.status)" size="small">{{ row.status ?? '—' }}</el-tag></template>
        </el-table-column>
        <el-table-column :label="t('zzshu.col.points')" width="80"><template #default="{ row }">{{ row.points ?? '—' }}</template></el-table-column>
        <el-table-column :label="t('zzshu.col.card')" width="100"><template #default="{ row }"><span class="mono">{{ row.card ? `••${row.card}` : '—' }}</span></template></el-table-column>
        <el-table-column :label="t('zzshu.col.message')" min-width="200"><template #default="{ row }">{{ row.message ?? '' }}</template></el-table-column>
      </el-table>
      <el-pagination
        v-if="account.total > account.page_size"
        class="pager"
        layout="total, prev, pager, next"
        :total="account.total"
        :page-size="account.page_size"
        :current-page="account.page"
        @current-change="load"
      />
    </template>
  </section>
</template>

<style scoped>
.head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.h { margin: 0; font-size: 18px; }
.h3 { margin: 24px 0 8px; font-size: 15px; }
.facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(190px, 1fr)); gap: 16px; margin: 12px 0 20px; }
.facts dt { color: var(--el-text-color-secondary); font-size: 13px; }
.facts dd { margin: 2px 0 0; }
.big { font-size: 24px; font-weight: 600; font-variant-numeric: tabular-nums; }
.forms { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 340px), 1fr)); gap: 24px; max-width: 900px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.muted { color: var(--el-text-color-secondary); }
.small { font-size: 13px; line-height: 1.5; }
.pager { margin-top: 12px; }
</style>

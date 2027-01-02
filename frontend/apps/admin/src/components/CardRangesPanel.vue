<script setup lang="ts">
/**
 * Card ranges (ADR-098): how each range did with each product at ZovoCard, and what the shop does
 * with it. Read only; the lists themselves are in the card funding settings below.
 */
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { Refresh } from '@element-plus/icons-vue'
import { client } from '../api'
import { createFundingApi, rangeState, type CardRange, type CardRangesView, type RangeState } from '../api-procurement'
import { toastError } from '../ui'

const api = createFundingApi(client)
const { t } = useI18n()
const view = ref<CardRangesView | null>(null)
const loading = ref(false)
const failed = ref(false)
async function load() {
  loading.value = true
  failed.value = false
  try {
    view.value = await api.ranges()
  } catch (e) {
    failed.value = true
    toastError(e)
  } finally {
    loading.value = false
  }
}
onMounted(load)

const ORDER: RangeState[] = ['works', 'ready', 'absent', 'waits', 'blocked', 'unlisted']
const TYPE = { works: 'success', ready: 'primary', absent: 'info', waits: 'warning', blocked: 'danger', unlisted: 'info' } as const
const rows = computed(() =>
  (view.value?.ranges ?? [])
    .map((r) => ({ ...r, state: rangeState(r) }))
    .filter((r) => r.state !== 'unlisted' || r.results.length)
    .sort((a, b) => ORDER.indexOf(a.state) - ORDER.indexOf(b.state)),
)
const others = computed(() => (view.value?.ranges ?? []).filter((r) => rangeState(r) === 'unlisted' && !r.results.length).map((r) => r.range))
const product = (p: string) => (['gpt', 'claude', 'grok', 'gemini'].includes(p) ? t(`funding.product.${p}`) : p)
const until = (r: CardRange) =>
  r.results.filter((x) => x.waits_until).map((x) => `${product(x.product)}: ${x.waits_until!.slice(0, 16).replace('T', ' ')} UTC`).join(', ')
</script>

<template>
  <section class="ranges" :aria-busy="loading">
    <div class="head">
      <h2 class="h">{{ t('funding.ranges.title') }}</h2>
      <el-button :icon="Refresh" :loading="loading" @click="load">{{ t('cardPool.refresh') }}</el-button>
    </div>
    <p class="muted small">{{ view && !view.by_results ? t('funding.ranges.hintOff') : t('funding.ranges.hint') }}</p>
    <el-alert v-if="failed" type="error" :closable="false" show-icon :title="t('cardPool.loadFailed')" role="alert" />
    <template v-if="view">
      <el-table :data="rows" size="small">
        <el-table-column :label="t('funding.ranges.range')" min-width="118">
          <template #default="{ row }"><span class="mono">{{ row.range }}</span> <span class="muted">{{ row.network ?? '' }}</span></template>
        </el-table-column>
        <el-table-column :label="t('funding.ranges.state')" min-width="180">
          <template #default="{ row }">
            <el-tag :type="TYPE[row.state as RangeState]" size="small">{{ t(`funding.ranges.is.${row.state}`) }}</el-tag>
            <div v-if="row.state === 'waits'" class="muted small">{{ until(row as CardRange) }}</div>
          </template>
        </el-table-column>
        <el-table-column :label="t('funding.ranges.results')" min-width="160">
          <template #default="{ row }">
            <div v-for="x in row.results" :key="x.product">{{ t('funding.ranges.result', { product: product(x.product), ok: x.ok, all: x.ok + x.bad }) }}</div>
            <span v-if="!row.results.length" class="muted">{{ t('funding.ranges.untried') }}</span>
          </template>
        </el-table-column>
      </el-table>
      <p v-if="others.length" class="muted small">{{ t('funding.ranges.others', { list: others.join(', ') }) }}</p>
    </template>
  </section>
</template>

<style scoped>
.ranges { margin-bottom: 28px; max-width: 760px; }
.head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.h { margin: 0; font-size: 18px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.muted { color: var(--el-text-color-secondary); }
.small { font-size: 13px; }
</style>

<script setup lang="ts">
/**
 * Card ranges (ADR-098, ADR-099): the published success rate and our own results per range and
 * product at ZovoCard, and what the shop does with it. Read only; lists and rates are in the card
 * funding settings below.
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

const ORDER: RangeState[] = ['first', 'reserve', 'waits', 'blocked']
const TYPE: Partial<Record<RangeState, 'success' | 'primary' | 'warning' | 'danger'>> = { first: 'success', reserve: 'primary', waits: 'warning', blocked: 'danger' }
const all = computed(() => (view.value?.ranges ?? []).map((r) => ({ ...r, state: rangeState(r) })))
const best = (r: CardRange) => Math.max(0, ...r.products.map((x) => x.chance))
const rows = computed(() =>
  all.value.filter((r) => ORDER.includes(r.state)).sort((a, b) => ORDER.indexOf(a.state) - ORDER.indexOf(b.state) || best(b) - best(a)),
)
const names = (state: RangeState) => all.value.filter((r) => r.state === state).map((r) => r.range).join(', ')
const product = (p: string) => (['gpt', 'claude', 'grok', 'gemini'].includes(p) ? t(`funding.product.${p}`) : p)
const until = (r: CardRange) =>
  r.products.filter((x) => x.waits_until).map((x) => `${product(x.product)}: ${x.waits_until!.slice(0, 16).replace('T', ' ')} UTC`).join(', ')
const live = (r: CardRange) => view.value?.live?.gpt?.[r.range]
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
        <el-table-column :label="t('funding.ranges.state')" min-width="150">
          <template #default="{ row }">
            <el-tag :type="TYPE[row.state as RangeState]" size="small">{{ t(`funding.ranges.is.${row.state}`) }}</el-tag>
            <div v-if="row.state === 'waits'" class="muted small">{{ until(row as CardRange) }}</div>
          </template>
        </el-table-column>
        <el-table-column :label="t('funding.ranges.results')" min-width="330">
          <template #default="{ row }">
            <div v-for="x in (row as CardRange).products" :key="x.product">
              <b>{{ product(x.product) }} {{ x.chance }} %</b>{{ ' ' }}
              <span class="muted">
                {{ x.rate === null ? t('funding.ranges.noRate') : t('funding.ranges.rate', { pct: x.rate }) }},
                {{ x.ok + x.bad ? t('funding.ranges.own', { ok: x.ok, all: x.ok + x.bad }) : t('funding.ranges.untried') }}<template v-if="x.account">,
                {{ t('funding.ranges.account', { n: x.account }) }}</template>
              </span>
            </div>
            <div v-if="live(row as CardRange)" class="muted">{{ t('funding.ranges.live', { pct: live(row as CardRange)!.pct, n: live(row as CardRange)!.n }) }}</div>
            <span v-if="!row.products.length && !live(row as CardRange)" class="muted">{{ t('funding.ranges.nothing') }}</span>
          </template>
        </el-table-column>
      </el-table>
      <p v-if="names('absent')" class="muted small">{{ t('funding.ranges.absent', { list: names('absent') }) }}</p>
      <p v-if="names('unlisted')" class="muted small">{{ t('funding.ranges.others', { list: names('unlisted') }) }}</p>
    </template>
  </section>
</template>

<style scoped>
.ranges { margin-bottom: 28px; max-width: 860px; }
.head { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.h { margin: 0; font-size: 18px; }
.mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
.muted { color: var(--el-text-color-secondary); }
.small { font-size: 13px; }
</style>

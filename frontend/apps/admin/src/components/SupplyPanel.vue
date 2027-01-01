<script setup lang="ts">
/** ADR-090: who supplies what, and "make main" for one product or for all of them. */
import { computed, onMounted, ref } from 'vue'
import { useI18n } from 'vue-i18n'
import { isApiError } from '@24goods/shared'
import { client } from '../api'
import { createSupplyApi, type Supply, type SupplyItem } from '../api-supply'
import { backupOf, mainOf, movable, type Share } from '../lib/supply'
import { confirmBox, toastError, toastOk } from '../ui'

const api = createSupplyApi(client)
const { t, locale } = useI18n()
const data = ref<Supply>({ items: [], suppliers: [] })
const loading = ref(false)
const busy = ref('')
const everywhere = computed(() => movable(data.value))

async function load() {
  loading.value = true
  try {
    data.value = await api.overview()
  } catch (e) {
    toastError(e)
  } finally {
    loading.value = false
  }
}
onMounted(load)
defineExpose({ load })

const title = (i: SupplyItem) => (locale.value === 'zh-CN' && i.title_i18n['zh-CN']) || i.title_i18n.en || i.product_id
const byId = (id: string) => data.value.suppliers.find((s) => s.id === id)
const label = (id: string) => byId(id)?.label || byId(id)?.code || id
const text = (i: SupplyItem, s: Share) => (s.all ? label(s.id) : t('supply.part', { name: label(s.id), n: s.n, total: i.options }))
/** why this supplier gets no orders although it is listed */
const problem = (id: string) => (!byId(id)?.enabled ? t('supply.off') : byId(id)?.paused ? t('supply.paused') : '')

async function make(id: string, item?: SupplyItem) {
  if (busy.value) return
  const c = movable(data.value, item).find((x) => x.id === id)
  if (!c) return
  const ask = item ? t('supply.confirmOne', { name: c.label, product: title(item) }) : t('supply.confirmAll', { name: c.label, n: c.products })
  const warn = byId(id)?.paused ? ` ${t('supply.pausedWarn')}` : ''
  if (!(await confirmBox(ask + warn, t('supply.make')))) return
  busy.value = item?.product_id ?? 'all'
  try {
    const r = await api.makeMain(id, item ? [item.product_id] : undefined)
    data.value = { items: r.items, suppliers: r.suppliers }
    toastOk(t('supply.done', { name: c.label, n: r.changed }))
  } catch (e) {
    if (isApiError(e) && e.code === 'supplier_off') ElMessage.warning({ message: t('supply.offFirst'), grouping: true })
    else toastError(e)
    void load()
  } finally {
    busy.value = ''
  }
}
</script>

<template>
  <div class="panel" data-test="supply">
    <div class="head">
      <div>
        <h3>{{ t('supply.title') }}</h3>
        <p class="muted small">{{ t('supply.hint') }}</p>
      </div>
      <el-dropdown v-if="everywhere.length" trigger="click" :disabled="!!busy" @command="(id: string) => make(id)">
        <el-button :loading="busy === 'all'" data-test="supply-all">{{ t('supply.everywhere') }}</el-button>
        <template #dropdown>
          <el-dropdown-menu>
            <el-dropdown-item v-for="s in everywhere" :key="s.id" :command="s.id">{{ t('supply.option', { name: s.label, n: s.products }) }}</el-dropdown-item>
          </el-dropdown-menu>
        </template>
      </el-dropdown>
    </div>
    <el-table v-loading="loading" :data="data.items" row-key="product_id" :empty-text="t('supply.empty')">
      <el-table-column :label="t('supply.product')" min-width="220">
        <template #default="{ row }">
          {{ title(row as SupplyItem) }}
          <el-tag v-if="row.status === 'draft'" size="small" type="info">{{ t('supply.draft') }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column :label="t('supply.main')" min-width="170">
        <template #default="{ row }">
          <div v-for="s in mainOf(row as SupplyItem)" :key="s.id">
            {{ text(row as SupplyItem, s) }} <el-tag v-if="problem(s.id)" size="small" type="warning">{{ problem(s.id) }}</el-tag>
          </div>
        </template>
      </el-table-column>
      <el-table-column :label="t('supply.backup')" min-width="170">
        <template #default="{ row }">
          <div v-for="s in backupOf(row as SupplyItem)" :key="s.id">
            {{ text(row as SupplyItem, s) }} <el-tag v-if="problem(s.id)" size="small" type="warning">{{ problem(s.id) }}</el-tag>
          </div>
          <span v-if="!backupOf(row as SupplyItem).length" class="muted">{{ t('supply.none') }}</span>
        </template>
      </el-table-column>
      <el-table-column :label="t('common.actions')" min-width="170">
        <template #default="{ row }">
          <el-button
            v-for="s in movable(data, row as SupplyItem)"
            :key="s.id"
            link
            type="primary"
            :loading="busy === row.product_id"
            :disabled="!!busy && busy !== row.product_id"
            data-test="supply-make"
            @click="make(s.id, row as SupplyItem)"
            >{{ t('supply.makeMain', { name: s.label }) }}</el-button
          >
        </template>
      </el-table-column>
    </el-table>
  </div>
</template>

<style scoped>
.panel {
  margin-top: 16px;
}
.head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
  flex-wrap: wrap;
  margin-bottom: 8px;
}
h3,
p {
  margin: 0;
}
.small {
  font-size: 12px;
}
</style>

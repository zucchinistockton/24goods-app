<script setup lang="ts">
/**
 * A listing for one customer in a minute (ADR-093): staff type what it is and the final price; the
 * rest is the usual for such work (delivered by hand, in no list, one order). It is an ordinary
 * product: everything else can be changed there later.
 */
import { computed, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { copyText, isValidAmount, normalizeAmount, type Category } from '@24goods/shared'
import { apiV3 } from '../api'
import type { AdminProductV5 } from '../api-v5'
import { AFTER_SALES_UNITS, afterSalesFromForm, afterSalesValid, type AfterSalesUnit } from '../lib/delivery'
import { buyLink, customServiceInput } from '../lib/customService'
import { toastError, toastOk } from '../ui'
import PriceTerms from './PriceTerms.vue'

const props = defineProps<{ modelValue: boolean; categories: Category[] }>()
const emit = defineEmits<{ 'update:modelValue': [v: boolean]; saved: [p: AdminProductV5] }>()
const { t } = useI18n()

const blank = () => ({
  title: '',
  description: '',
  price: '',
  final: true,
  methods: [] as string[],
  category: '',
  orders: 1,
  etaHours: 24,
  unit: 'default' as AfterSalesUnit,
  value: 7,
})
const f = reactive(blank())
const busy = ref(false)
const error = ref('')
const made = ref<AdminProductV5 | null>(null)
const open = computed({ get: () => props.modelValue, set: (v: boolean) => emit('update:modelValue', v) })
watch(
  () => props.modelValue,
  (v) => {
    if (!v) return
    const keep = { category: f.category, methods: [...f.methods] } // the next one is usually alike
    Object.assign(f, blank(), keep)
    if (!props.categories.some((c) => c.key === f.category)) f.category = props.categories[0]?.key ?? ''
    made.value = null
    error.value = ''
  },
)

async function create() {
  if (busy.value) return
  if (!f.title.trim()) error.value = t('custom.titleRequired')
  else if (!isValidAmount(f.price)) error.value = t('products.v.priceInvalid')
  else if (!f.category) error.value = t('custom.categoryRequired')
  else if (!afterSalesValid(f.unit, f.value)) error.value = t(`delivery.invalid.${f.unit}`)
  else error.value = ''
  if (error.value) return
  busy.value = true
  try {
    const p = await apiV3.products.create(customServiceInput({ ...f, price: normalizeAmount(f.price)! }, afterSalesFromForm(f.unit, f.value)))
    made.value = p as AdminProductV5
    emit('saved', made.value)
    await copy()
  } catch (e) {
    toastError(e)
  } finally {
    busy.value = false
  }
}
async function copy() {
  if (made.value && (await copyText(buyLink(made.value.id)))) toastOk(t('products.linkCopied'))
}
</script>

<template>
  <el-dialog v-model="open" :title="t('custom.new')" width="min(600px, 96vw)">
    <template v-if="made">
      <el-alert type="success" :closable="false" show-icon :title="t('custom.ready')" class="gap" />
      <el-input :model-value="buyLink(made.id)" readonly data-test="custom-link">
        <template #append><el-button @click="copy">{{ t('products.copyLink') }}</el-button></template>
      </el-input>
      <p class="hint muted">{{ t('custom.readyHint') }}</p>
    </template>
    <el-form v-else label-position="top" @submit.prevent="create">
      <p class="hint muted">{{ t('custom.intro') }}</p>
      <el-form-item :label="t('custom.title')" required>
        <el-input v-model="f.title" maxlength="120" :placeholder="t('custom.titlePlaceholder')" />
      </el-form-item>
      <el-form-item :label="t('custom.description')">
        <el-input v-model="f.description" type="textarea" :rows="4" maxlength="5000" :placeholder="t('custom.descriptionPlaceholder')" />
      </el-form-item>
      <el-form-item :label="f.final ? t('priceCalc.target', { c: 'CNY' }) : t('products.form.price')" required>
        <el-input v-model="f.price" inputmode="decimal" placeholder="200.00" />
      </el-form-item>
      <PriceTerms v-model:final="f.final" v-model:methods="f.methods" :amount="f.price" currency="CNY" />
      <div class="cols">
        <el-form-item :label="t('products.form.category')" required>
          <el-select v-model="f.category" filterable style="width: 100%">
            <el-option v-for="c in categories" :key="c.key" :label="c.name" :value="c.key" />
          </el-select>
        </el-form-item>
        <el-form-item :label="t('custom.orders')">
          <el-input-number v-model="f.orders" :min="1" :max="9999" style="width: 100%" />
        </el-form-item>
        <el-form-item :label="t('custom.eta')">
          <el-input-number v-model="f.etaHours" :min="1" :max="720" style="width: 100%" />
        </el-form-item>
      </div>
      <el-form-item :label="t('delivery.afterSales')">
        <el-select v-model="f.unit" style="width: 200px">
          <el-option v-for="u in AFTER_SALES_UNITS" :key="u" :value="u" :label="t(`delivery.unit.${u}`)" />
        </el-select>
        <el-input-number v-if="f.unit !== 'default'" v-model="f.value" :min="f.unit === 'hours' ? 0 : 1" :max="f.unit === 'hours' ? 8760 : f.unit === 'days' ? 365 : 12" class="num" />
        <div class="hint muted">{{ t('custom.periodLater') }}</div>
      </el-form-item>
      <p v-if="error" class="err" role="alert">{{ error }}</p>
    </el-form>
    <template #footer>
      <el-button @click="open = false">{{ t(made ? 'common.close' : 'common.cancel') }}</el-button>
      <el-button v-if="!made" type="primary" :loading="busy" @click="create">{{ t('custom.create') }}</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.gap {
  margin-bottom: 12px;
}
.hint {
  width: 100%;
  margin: 4px 0 10px;
  font-size: 12px;
  line-height: 1.5;
}
.cols {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  gap: 0 12px;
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

<script setup lang="ts">
/** The signed-in staff member's own passkeys: add, rename, remove, and "passkey required". */
import { computed, reactive, ref, watch } from 'vue'
import { useI18n } from 'vue-i18n'
import { createPasskey, formatDateTime, passkeyCancelled, passkeysSupported, pickOtp, type Passkey, type PasskeyStatus } from '@24goods/shared'
import { api } from '../api'
import { useAuthStore } from '../stores/auth'
import { confirmBox, toastError, toastOk } from '../ui'

const open = defineModel<boolean>({ required: true })
const { t, locale } = useI18n()
const auth = useAuthStore()
const status = ref<PasskeyStatus | null>(null)
const twoFactor = ref(false)
const adding = ref(false)
const busy = ref(false)
const form = reactive({ name: '', password: '', code: '' })
const supported = passkeysSupported()
const first = computed(() => !status.value?.items.length)
const worked = computed(() => status.value?.items.filter((p) => p.last_used_at).length ?? 0)
const ready = computed(() => !!form.name.trim() && (!first.value || (!!form.password && (!twoFactor.value || form.code.trim().length >= 6))))

function clear() {
  form.name = form.password = form.code = ''
  adding.value = false
}
async function load() {
  try {
    const [s, tf] = await Promise.all([api.passkeys.status(), api.twoFactor.status()])
    status.value = s
    twoFactor.value = tf.enabled
  } catch (e) {
    toastError(e)
  }
}
watch(open, (v) => {
  status.value = null
  clear()
  if (v) void load()
})
async function run(fn: () => Promise<unknown>, ok: string) {
  if (busy.value) return
  busy.value = true
  try {
    await fn()
    toastOk(ok)
    clear()
  } catch (e) {
    if (e instanceof DOMException && e.name === 'InvalidStateError') ElMessage.warning(t('errors.passkey_exists'))
    else if (passkeyCancelled(e)) ElMessage.warning(t('passkey.deviceNo'))
    else toastError(e)
  } finally {
    form.code = ''
    busy.value = false
    await load()
  }
}
const add = (key: boolean) =>
  run(async () => {
    const proof = first.value ? { password: form.password, ...(twoFactor.value ? { code: pickOtp(form.code) || form.code.trim() } : {}) } : {}
    const o = await api.passkeys.options({ ...proof, security_key: key })
    await api.passkeys.add({ challenge_id: o.challenge_id, credential: await createPasskey(o.options), name: form.name.trim() })
  }, t('passkey.added'))
async function rename(p: Passkey) {
  const name = await ElMessageBox.prompt(t('passkey.name'), t('passkey.rename'), { inputValue: p.name, inputPattern: /\S/, confirmButtonText: t('common.save'), cancelButtonText: t('common.cancel') }).then((r) => r.value, () => null)
  if (name?.trim()) await run(() => api.passkeys.rename(p.id, name.trim().slice(0, 60)), t('passkey.renamed'))
}
async function remove(p: Passkey) {
  if (await confirmBox(t('passkey.removeAsk', { name: p.name }))) await run(() => api.passkeys.remove(p.id), t('passkey.removed'))
}
async function setRequired(on: boolean) {
  if (on && !(await confirmBox(t('passkey.requireAsk')))) return
  await run(() => api.passkeys.setRequired(on), on ? t('passkey.requiredOn') : t('passkey.requiredOff'))
}
</script>

<template>
  <el-dialog v-model="open" :title="t('passkey.title')" width="min(520px, 96vw)" destroy-on-close>
    <template v-if="status">
      <p class="lead">{{ t('passkey.about') }}</p>
      <el-alert v-if="!supported" type="warning" :closable="false" show-icon :title="t('passkey.unsupported')" class="gap" />
      <ul v-if="status.items.length" class="keys">
        <li v-for="p in status.items" :key="p.id">
          <div>
            <strong>{{ p.name }}</strong>
            <el-tag v-if="p.security_key" size="small" type="success" class="tag">{{ t('passkey.isKey') }}</el-tag>
            <el-tag v-if="p.synced" size="small" type="warning" class="tag" :title="t('passkey.syncedHint')">{{ t('passkey.synced') }}</el-tag>
            <div class="muted">{{ p.last_used_at ? t('passkey.lastUsed', { at: formatDateTime(p.last_used_at, locale), ip: p.last_used_ip ?? '—' }) : t('passkey.neverUsed') }}</div>
          </div>
          <span>
            <el-button link @click="rename(p)">{{ t('passkey.rename') }}</el-button>
            <el-button link type="danger" @click="remove(p)">{{ t('passkey.remove') }}</el-button>
          </span>
        </li>
      </ul>
      <form v-if="adding || first" @submit.prevent="add(false)">
        <el-input v-model="form.name" class="gap" maxlength="60" :placeholder="t('passkey.namePh')" :aria-label="t('passkey.name')" />
        <template v-if="first">
          <el-input v-model="form.password" class="gap" type="password" show-password autocomplete="current-password" :placeholder="t('twoFactor.password')" :aria-label="t('twoFactor.password')" />
          <el-input v-if="twoFactor" v-model="form.code" class="gap" maxlength="12" inputmode="numeric" autocomplete="one-time-code" :placeholder="t('twoFactor.codeLabel')" :aria-label="t('twoFactor.codeLabel')" />
        </template>
        <p class="muted gap">{{ t('passkey.keyHint') }}</p>
        <div class="row">
          <el-button v-if="!first" @click="clear">{{ t('common.cancel') }}</el-button>
          <el-button type="primary" plain :loading="busy" :disabled="!supported || !ready" @click="add(true)">{{ t('passkey.addKey') }}</el-button>
          <el-button type="primary" native-type="submit" :loading="busy" :disabled="!supported || !ready">{{ t('passkey.add') }}</el-button>
        </div>
      </form>
      <div v-else class="row">
        <el-button type="primary" :disabled="!supported" @click="adding = true">{{ t('passkey.addAnother') }}</el-button>
      </div>
      <div v-if="auth.isAdmin && !first" class="require">
        <div>
          <strong>{{ t('passkey.require') }}</strong>
          <div class="muted">{{ status.required || worked >= 2 ? t('passkey.requireHint') : t('passkey.requireSteps', { n: worked }) }}</div>
        </div>
        <el-switch :model-value="status.required" :loading="busy" :disabled="!status.required && worked < 2" :aria-label="t('passkey.require')" @update:model-value="(v) => setRequired(!!v)" />
      </div>
    </template>
    <div v-else v-loading="true" class="wait" />
  </el-dialog>
</template>

<style scoped>
.lead {
  margin: 0 0 14px;
  line-height: 1.6;
  color: var(--el-text-color-regular);
}
.gap {
  margin-bottom: 10px;
}
.keys {
  margin: 0 0 14px;
  padding: 0 14px;
  list-style: none;
  border: 1px solid var(--el-border-color);
  border-radius: 8px;
}
.keys li {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 10px 0;
}
.keys li + li {
  border-top: 1px solid var(--el-border-color-lighter);
}
.tag {
  margin-left: 8px;
}
.row {
  display: flex;
  flex-wrap: wrap;
  justify-content: flex-end;
  gap: 8px;
}
.require {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  margin-top: 18px;
  padding-top: 14px;
  border-top: 1px solid var(--el-border-color-lighter);
}
.wait {
  height: 120px;
}
</style>

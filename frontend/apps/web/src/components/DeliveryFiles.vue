<script setup lang="ts">
/** Files of a delivery made by hand, when it was changed, and its earlier versions (ADR-093). */
import { computed } from 'vue'
import { useI18n } from 'vue-i18n'
import { formatBytes, formatDateTime, safeAssetUrl, type Attachment, type ManualDelivery } from '@24goods/shared'
import { showImagePreview } from '../ui'

const props = defineProps<{ delivery: ManualDelivery }>()
const { t, locale } = useI18n()

type Shown = Attachment & { href: string }
const shown = (files: Attachment[]): Shown[] => files.flatMap((f) => (safeAssetUrl(f.url) ? [{ ...f, href: safeAssetUrl(f.url)! }] : []))
const versions = computed(() => {
  const d = props.delivery
  const old = (d.history ?? []).map((v) => ({ n: v.version, at: v.created_at, text: v.text, files: shown(v.files) }))
  return [{ n: 0, at: d.updated_at ?? '', text: null as string | null, files: shown(d.files ?? (d.attachment ? [d.attachment] : [])) }, ...old]
})
const preview = (url: string) => showImagePreview({ images: [url], closeable: true })
</script>

<template>
  <p v-if="delivery.updated_at" class="muted small">{{ t('order.deliveryUpdated', { at: formatDateTime(delivery.updated_at, locale) }) }}</p>
  <component :is="v.n ? 'details' : 'div'" v-for="v in versions" :key="v.n" :class="{ old: v.n }">
    <summary v-if="v.n">{{ t('order.deliveryVersion', { n: v.n, at: formatDateTime(v.at, locale) }) }}</summary>
    <p v-if="v.text" class="txt">{{ v.text }}</p>
    <ul v-if="v.files.length" class="files">
      <li v-for="f in v.files" :key="f.id">
        <button v-if="f.kind === 'image'" type="button" class="img" :aria-label="t('order.openAttachment')" @click="preview(f.href)">
          <img :src="f.href" :alt="t('order.attachment')" loading="lazy" />
        </button>
        <a v-else :href="f.href" target="_blank" rel="noopener noreferrer" :download="f.name ?? true">
          <span class="name">{{ f.name ?? t('order.openAttachment') }}</span>
          <span class="muted small">{{ formatBytes(f.bytes, locale) }}</span>
        </a>
      </li>
    </ul>
  </component>
</template>

<style scoped>
.files {
  margin: 10px 0 0;
  padding: 0;
  list-style: none;
}
.files a {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  min-height: 44px;
  padding: 0 12px;
  margin-bottom: 8px;
  border: 1px solid var(--c-line);
  border-radius: 10px;
}
.name {
  color: var(--c-link);
  overflow-wrap: anywhere;
}
.img {
  width: 120px;
  height: 120px;
  margin-bottom: 8px;
  padding: 0;
  border: 0;
  border-radius: 10px;
  overflow: hidden;
  background: none;
}
.img img {
  width: 100%;
  height: 100%;
  object-fit: cover;
  display: block;
}
.old {
  margin-top: 8px;
}
.old summary {
  min-height: 32px;
  cursor: pointer;
  font-size: 13px;
}
.txt {
  margin: 4px 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
</style>

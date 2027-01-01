<script setup lang="ts">
/** Text and files of one version of a manual delivery (ADR-093). */
import { useI18n } from 'vue-i18n'
import { safeAssetUrl, type Attachment } from '@24goods/shared'

defineProps<{ text: string | null; files: Attachment[] }>()
const { t } = useI18n()
</script>

<template>
  <div>
    <p v-if="text" class="pre">{{ text }}</p>
    <div v-for="(f, i) in files" :key="f.id">
      <el-image
        v-if="f.kind === 'image'"
        :src="safeAssetUrl(f.url) ?? undefined"
        :preview-src-list="[safeAssetUrl(f.url) ?? '']"
        fit="cover"
        class="att"
        preview-teleported
      />
      <a v-else :href="safeAssetUrl(f.url) ?? undefined" target="_blank" rel="noopener noreferrer">{{ f.name ?? t('custom.file', { n: i + 1 }) }}</a>
    </div>
  </div>
</template>

<style scoped>
.pre {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}
.att {
  width: 120px;
  height: 120px;
  margin-top: 8px;
  border-radius: 6px;
}
</style>

<script setup lang="ts">
import { accessBlock } from '@24goods/shared'
import { AccessBlockedView } from '@24goods/shared/ui'
import { elementLocale } from './locale'
import ConfirmDialog from './components/ConfirmDialog.vue'
</script>

<template>
  <el-config-provider :locale="elementLocale">
    <RouterView />
    <ConfirmDialog />
    <AccessBlockedView v-if="accessBlock" :block="accessBlock" />
  </el-config-provider>
</template>

<script setup lang="ts">
/** One of our own texts, with the websites it names as links (see `lib/siteLinks.ts`). */
import { computed } from 'vue'
import { siteParts } from '../lib/siteLinks'

const props = defineProps<{ text: string }>()
const parts = computed(() => siteParts(props.text))
</script>

<template>
  <span>
    <template v-for="(p, i) in parts" :key="i"><a v-if="p.href" :href="p.href" target="_blank" rel="noopener noreferrer" class="site-link">{{ p.text }}</a><template v-else>{{ p.text }}</template></template>
  </span>
</template>

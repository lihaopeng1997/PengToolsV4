<script setup lang="ts">
import { computed } from 'vue'

const props = withDefaults(
  defineProps<{
    name: string
    size?: number | string
    decorative?: boolean
    label?: string
  }>(),
  {
    size: 18,
    decorative: true
  }
)

const sizeStyle = computed(() => {
  return typeof props.size === 'number' ? `${props.size}px` : props.size
})

const ICON_ALIASES: Record<string, string> = {
  operations: 'operations',
  code: 'braces',
  chev: 'arrow',
}

const KNOWN_ICONS = new Set([
  'home', 'file', 'req', 'requirements', 'daily', 'daily-report', 'calendar',
  'rocket', 'release', 'check', 'plus', 'spark', 'workbench', 'refresh',
  'clock', 'activity', 'arrow', 'x', 'edit', 'folder', 'trash', 'external',
  'db', 'database', 'chat', 'api', 'api-debug', 'plug', 'logs', 'search',
  'magnifier', 'operations', 'term', 'terminal', 'crypto', 'shield-key',
  'key', 'format', 'json', 'braces', 'document-id', 'id', 'vin', 'car',
  'learning', 'book', 'settings', 'gear', 'bolt', 'layers', 'quote',
])

const iconHref = computed(() => {
  const raw = String(props.name || '').trim()
  const mapped = ICON_ALIASES[raw] || raw
  return `#i-${KNOWN_ICONS.has(mapped) ? mapped : 'spark'}`
})
</script>

<template>
  <svg
    class="prism-icon"
    :style="{ width: sizeStyle, height: sizeStyle }"
    :aria-hidden="props.decorative ? 'true' : undefined"
    :aria-label="!props.decorative ? props.label : undefined"
    role="img"
    fill="none"
    stroke="currentColor"
    stroke-width="1.6"
    stroke-linecap="round"
    stroke-linejoin="round"
  >
    <use :href="iconHref" />
  </svg>
</template>

<style scoped>
.prism-icon {
  display: inline-block;
  vertical-align: middle;
  flex-shrink: 0;
  transition: transform 0.2s ease;
}
</style>

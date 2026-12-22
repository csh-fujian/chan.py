<template>
  <span class="change-badge mono" :class="cls">
    {{ sign }}{{ Math.abs(value).toFixed(2) }}%
  </span>
</template>

<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{ value: number }>()

const cls = computed(() => {
  if (props.value > 0) return 'change-badge--up'
  if (props.value < 0) return 'change-badge--down'
  return 'change-badge--flat'
})

const sign = computed(() => (props.value > 0 ? '+' : props.value < 0 ? '-' : ''))
</script>

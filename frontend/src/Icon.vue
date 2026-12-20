<script setup lang="ts">
defineProps<{ name: string; size?: number }>()
const paths: Record<string, string> = {
  logo: 'M8 4H16L20 8V15L16 19H8L4 15V8L8 4ZM8 11.5L10.5 14L16 8.5',
  plus: 'M12 5V19M5 12H19',
  chevron: 'M9 5L16 12L9 19',
  arrow: 'M5 19L19 5M8 5H19V16',
  pulse: 'M2 12H6L9 5L13 19L16 11H22',
  history: 'M3 12A9 9 0 1 0 6 5M3 5V12H10M12 7V12L15 14',
  monitor: 'M3 5H21V16H3V5ZM12 16V20M8 20H16',
  file: 'M6 3H14L19 8V21H6V3ZM14 3V8H19M9 12H16M9 16H16',
  checks: 'M3 6H15M3 12H12M3 18H12M16 15L18 17L22 12',
  mark: 'M5 12L9 16L19 6',
  stop: 'M7 7H17V17H7Z',
  info: 'M12 10V17M12 7H12.01M22 12A10 10 0 1 1 2 12A10 10 0 0 1 22 12Z',
  lock: 'M5 11H19V21H5ZM8 11V7A4 4 0 0 1 16 7V11M12 15V17',
  box: 'M12 3L21 8V16L12 21L3 16V8L12 3ZM3 8L12 13L21 8M12 13V21',
  picture: 'M3 4H21V20H3V4ZM3 16L8 11L13 17L16 13L21 17M15 8H15.01',
  alert: 'M12 4L22 20H2L12 4ZM12 10V14M12 17H12.01',
  refresh: 'M20 8A8 8 0 0 0 6 6L3 9M3 4V9H8M4 16A8 8 0 0 0 18 18L21 15M16 15H21V20',
  download: 'M12 3V15M7 10L12 15L17 10M4 16V21H20V16',
  code: 'M8 7L3 12L8 17M16 7L21 12L16 17M14 4L10 20',
  terminal: 'M3 4H21V20H3ZM7 8L11 12L7 16M13 16H17',
  x: 'M6 6L18 18M18 6L6 18',
  play: 'M7 4L20 12L7 20V4Z',
  clock: 'M12 6V12L16 14M22 12A10 10 0 1 1 2 12A10 10 0 0 1 22 12Z',
  list: 'M7 5H21M7 12H21M7 19H21M3 5H3.01M3 12H3.01M3 19H3.01',
  target: 'M21 12A9 9 0 1 1 3 12A9 9 0 0 1 21 12ZM16 12A4 4 0 1 1 8 12A4 4 0 0 1 16 12Z',
  layers: 'M12 3L22 8L12 13L2 8L12 3ZM2 12L12 17L22 12M2 16L12 21L22 16',
  expand: 'M9 4H4V9M15 4H20V9M20 15V20H15M4 15V20H9',
}
</script>
<template>
  <svg :width="size ?? 18" :height="size ?? 18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" class="icon">
    <path :d="paths[name]" />
  </svg>
</template>

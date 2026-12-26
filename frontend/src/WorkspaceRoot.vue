<script setup lang="ts">
import { onUnmounted, ref } from 'vue'
import App from './App.vue'
import V2Workspace from './V2Workspace.vue'
const isV2=()=>new URLSearchParams(window.location.search).get('workspace')==='v2'
const upgraded=ref(isV2())
function switchWorkspace(value:boolean) {
 upgraded.value=value
 const url=new URL(window.location.href)
 if(value)url.searchParams.set('workspace','v2')
 else url.searchParams.delete('workspace')
 window.history.pushState(null,'',url)
 window.scrollTo({top:0})
}
function pop(){upgraded.value=isV2()}
window.addEventListener('popstate',pop)
onUnmounted(()=>window.removeEventListener('popstate',pop))
</script>
<template><V2Workspace v-if="upgraded" @legacy="switchWorkspace(false)"/><App v-else @upgrade="switchWorkspace(true)"/></template>

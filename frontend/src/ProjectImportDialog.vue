<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import Icon from './Icon.vue'
import htmlSample from '../../examples/offline-project/index.html?raw'
import checksSample from '../../examples/offline-project/checks.json?raw'
import { api } from './api'
import type { ImportedProject, ProjectCheck, ProjectImport } from './api'
import { readLocalText, parseManifest, HTML_MAX_BYTES, MANIFEST_MAX_BYTES, MAX_PROJECT_CHECKS, CHECK_NAMES } from './projectManifest'

const emit = defineEmits<{ imported: [project: ImportedProject] }>()
const dialog = ref<HTMLDialogElement>()
const name = ref('')
const html = ref('')
const checks = ref<ProjectCheck[]>([])
const htmlFile = ref('')
const jsonFile = ref('')
const htmlInput = ref<HTMLInputElement>()
const jsonInput = ref<HTMLInputElement>()
const htmlError = ref('')
const jsonError = ref('')
const requestError = ref('')
const htmlPending = ref(false)
const jsonPending = ref(false)
const pending = ref(false)
let generation = 0
let htmlRead = 0
let jsonRead = 0
const nameValid = computed(() => name.value.trim().length > 0 && [...name.value.trim()].length <= 100)
const ready = computed(() => nameValid.value && !!html.value && checks.value.length > 0 && !htmlPending.value && !jsonPending.value && !pending.value)
const text = (e: unknown) => e instanceof Error ? e.message : '无法读取，请重试。'

async function open() {
  ++generation; ++htmlRead; ++jsonRead
  name.value = ''; html.value = ''; checks.value = []; htmlFile.value = ''; jsonFile.value = ''
  htmlError.value = ''; jsonError.value = ''; requestError.value = ''
  htmlPending.value = false; jsonPending.value = false; pending.value = false
  await nextTick()
  if (htmlInput.value) htmlInput.value.value = ''
  if (jsonInput.value) jsonInput.value.value = ''
  dialog.value?.showModal()
}
function close() {
  if (pending.value) return
  ++generation; ++htmlRead; ++jsonRead
  dialog.value?.close()
}
function esc(event: Event) {
  event.preventDefault()
  close()
}
defineExpose({ open })

async function changeHtml(evt: Event) {
  const token = ++htmlRead
  const file = (evt.target as HTMLInputElement).files?.[0]
  html.value = ''; htmlFile.value = file?.name ?? ''; htmlError.value = ''; requestError.value = ''
  htmlPending.value = !!file
  if (!file) return
  try {
    if (!/\.html?$/i.test(file.name)) throw new Error('请选择扩展名为 .html 或 .htm 的单文件。')
    const source = await readLocalText(file, HTML_MAX_BYTES,'HTML 文件')
    if (token !== htmlRead) return
    if (!source.trim()) throw new Error('HTML 文件没有内容。')
    html.value = source
    if (!name.value.trim()) name.value = file.name.replace(/\.html?$/i,'').slice(0,100)
  } catch (error) { if (token === htmlRead) htmlError.value = text(error) }
  finally { if (token === htmlRead) htmlPending.value = false }
}
async function changeManifest(evt: Event) {
  const token = ++jsonRead
  const file = (evt.target as HTMLInputElement).files?.[0]
  jsonFile.value = file?.name ?? ''; checks.value = []; requestError.value = ''; jsonError.value = ''; jsonPending.value = !!file
  if (!file) return
  try {
    if (!/\.json$/i.test(file.name)) throw new Error('请选择扩展名为 .json 的功能清单。')
    const source = await readLocalText(file, MANIFEST_MAX_BYTES,'JSON 清单')
    if (token !== jsonRead) return
    checks.value = parseManifest(source)
  } catch (error) { if (token === jsonRead) jsonError.value = text(error) }
  finally { if (token === jsonRead) jsonPending.value = false }
}
function loadExample() {
  if (pending.value) return
  ++htmlRead; ++jsonRead
  requestError.value = ''; htmlError.value = ''; jsonError.value = ''
  htmlPending.value = false; jsonPending.value = false
  name.value = '周末出发前'
  html.value = htmlSample; htmlFile.value = '示例 / index.html'
  checks.value = parseManifest(checksSample); jsonFile.value = '示例 / checks.json'
  if (htmlInput.value) htmlInput.value.value = ''
  if (jsonInput.value) jsonInput.value.value = ''
}
function downloadExample(data: string, filename: string) {
  const url = URL.createObjectURL(new Blob([data], { type:'application/octet-stream' }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1500)
}
async function submit() {
  if (!ready.value) return
  const token = generation
  pending.value = true
  requestError.value = ''
  const payload: ProjectImport = {name: name.value.trim(), html: html.value, checks: checks.value}
  try {
    const project = await api<ImportedProject>('/api/projects', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)})
    if (generation !== token) return
    pending.value = false
    close()
    emit('imported',project)
  } catch (error) { if (generation === token) requestError.value = text(error) }
  finally { if (generation === token) pending.value = false }
}
</script>

<template>
  <dialog ref="dialog" class="dialog project-dialog" aria-labelledby="project-dialog-title" @cancel="esc">
    <form @submit.prevent="submit">
      <div class="dialog-head">
        <div><div class="eyebrow">PROJECT / IMPORT</div><h2 id="project-dialog-title">导入本地项目</h2></div>
        <button class="button icon-button" type="button" title="关闭" aria-label="关闭导入窗口" :disabled="pending" @click="close"><Icon name="x" :size="19"/></button>
      </div>
      <p class="dialog-description">提供一个你拥有或获准测试的离线网页，以及它的功能验收清单。导入只保存项目，之后再手动开始验收。</p>
      <div class="project-boundary"><Icon name="lock" :size="17"/><p>仅支持所有资源或脚本内联在同一份 UTF-8 HTML 的应用；不加载外部网站或依赖、不运行安装命令。工作台只展示截图和断言，不会预览上传的页面。</p></div>
      <label class="project-field" for="project-name"><span>项目名称</span><input id="project-name" v-model="name" type="text" maxlength="100" autocomplete="off" placeholder="例如：离线笔记" :disabled="pending" required></label>
      <div class="project-files">
        <div class="file-section">
          <label for="project-html"><Icon name="code" :size="16"/><strong>HTML 单文件</strong><small>UTF-8 · ≤ 256 KiB</small></label>
          <input id="project-html" ref="htmlInput" type="file" accept=".html,.htm,text/html" :disabled="pending" @change="changeHtml">
          <p v-if="htmlError" class="error-inline" role="alert">{{ htmlError }}</p>
          <p v-else-if="htmlPending" class="aside-empty" role="status">正在读取文件…</p>
          <p v-else-if="html" class="file-ready" role="status"><Icon name="mark" :size="13"/> {{ htmlFile }}</p>
        </div>
        <div class="file-section">
          <label for="project-manifest"><Icon name="checks" :size="16"/><strong>验收清单 JSON</strong><small>UTF-8 · 1–{{ MAX_PROJECT_CHECKS }} 项</small></label>
          <input id="project-manifest" ref="jsonInput" type="file" accept=".json,application/json" :disabled="pending" @change="changeManifest">
          <p v-if="jsonError" class="error-inline" role="alert">{{ jsonError }}</p>
          <p v-else-if="jsonPending" class="aside-empty" role="status">正在检查清单…</p>
          <p v-else-if="checks.length" class="file-ready" role="status"><Icon name="mark" :size="13"/> {{ checks.length }} 项清单已读取</p>
        </div>
      </div>
      <div v-if="checks.length" class="manifest-summary" :aria-label="'已读取 ' + checks.length + ' 项检查'">
        <span class="subtle-label">{{ jsonFile }}</span>
        <ul><li v-for="item in checks.slice(0,5)" :key="item.id"><span>{{ item.title }}</span><small>{{ CHECK_NAMES[item.type] || item.type }}</small></li></ul>
        <p v-if="checks.length > 5" class="aside-empty">还有 {{ checks.length - 5 }} 项随项目导入。</p>
      </div>
      <div class="sample-actions">
        <button class="button button-quiet" type="button" :disabled="pending" @click="loadExample"><Icon name="box" :size="14"/> 填入离线笔记示例</button>
        <button class="button button-quiet" type="button" @click="downloadExample(htmlSample, 'shipready-example.html')"><Icon name="download" :size="14"/> 示例 HTML</button>
        <button class="button button-quiet" type="button" @click="downloadExample(checksSample, 'shipready-checks.json')"><Icon name="download" :size="14"/> 示例 JSON</button>
      </div>
      <details class="manifest-example">
        <summary><Icon name="info" :size="15"/> 查看清单格式和示例</summary>
        <p>用页面的 <code>data-testid</code> 对应清单中的元素编号。<code>expected</code> 必须是要检查的真实文本，匹配区分大小写。</p>
        <pre>{{ checksSample }}</pre>
      </details>
      <p v-if="requestError" class="error-inline" role="alert">{{ requestError }}</p>
      <div class="dialog-actions">
        <button type="button" class="button button-quiet" :disabled="pending" @click="close">返回</button>
        <button type="submit" class="button button-main" :disabled="!ready"><Icon name="box" :size="15"/> {{ pending ? '正在导入…' : '导入项目' }}</button>
      </div>
    </form>
  </dialog>
</template>

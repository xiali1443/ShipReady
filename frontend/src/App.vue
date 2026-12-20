<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import RunComparison from './RunComparison.vue'
import ProjectImportDialog from './ProjectImportDialog.vue'
import { api, ApiError, artifactHref, base, isProjectFixture, projectHref, projectIdFromFixture, projectRevisionsHref, runProjectRevision } from './api'
import type { EvidenceEvent, Fixture, Health, ImportedProject, ModelMode, ProjectRevision, Run, RunFixture, VerificationCase } from './api'

const runs = ref<Run[]>([])
const projects = ref<ImportedProject[]>([])
const projectId = ref('')
const projectError = ref('')
const projectImportDialog = ref<InstanceType<typeof ProjectImportDialog>>()
const projectSubmitting = ref(false)
const projectHistory = ref<ProjectRevision[]>([])
const historyProjectId = ref('')
const historyLoading = ref(false)
const historyError = ref('')
const historyNotice = ref('')
const selectedProjectRevision = ref('')
let historyRequest = 0
let scopeChosen = false
const activeProject = computed(() => projects.value.find(item => item.id === projectId.value))
const revisions = computed(() => historyProjectId.value === projectId.value ? projectHistory.value : [])
const latestRevision = computed(() => revisions.value[0])
const chosenRevision = computed(() => revisions.value.find(item => item.revision === selectedProjectRevision.value))
const scopedRuns = computed(() => runs.value.filter(item => projectIdFromFixture(item.fixture) === projectId.value))
const run = ref<Run | null>(null)
const recordedRevision = computed(() => runProjectRevision(run.value))
const runId = ref('')
const caseId = ref('')
const comparing = ref(false)
const artifact = ref('')
const failedImage = ref('')
const feedback = ref('')
const loading = ref(true)
const connected = ref<boolean | null>(null)
const liveConfigured = ref<boolean | undefined>()
const streamState = ref<'idle' | 'connecting' | 'live' | 'polling'>('idle')
const eventBuffer = ref<EvidenceEvent[]>([])
const submitting = ref(false)
const cancelling = ref(false)
const selectedFixture = ref<Fixture>('faulty')
const modelMode = ref<ModelMode>('mock')
const dialog = ref<HTMLDialogElement>()
const lightbox = ref<HTMLDialogElement>()
const formError = ref('')
let source: EventSource | undefined
let poll: number | undefined
let revision = 0

const normalize = (s: string | undefined) => (s || '').toUpperCase().replaceAll('_', '')
const isActive = (s: string | undefined) => ['PENDING', 'QUEUED', 'RUNNING', 'RETRYING', 'WAITINGFORAPPROVAL', 'CANCELLING'].includes(normalize(s))
const labels: Record<string, string> = {
  PASS: '通过', PASSED: '通过', FAIL: '失败', FAILED: '失败', PARTIAL: '部分通过',
  BLOCKED: '受阻', UNVERIFIED: '未验证', CANCELLED: '已取消', CANCELED: '已取消',
  QUEUED: '排队中', PENDING: '待运行', RUNNING: '运行中', RETRYING: '重试中',
  CANCELLING: '正在取消', WAITINGFORAPPROVAL: '等待确认',
}
function statusLabel(status?: string) { return labels[normalize(status)] || status || '未运行' }
function tone(status?: string) {
  const value = normalize(status)
  if (['PASS', 'PASSED'].includes(value)) return 'pass'
  if (['FAIL', 'FAILED'].includes(value)) return 'fail'
  if (['BLOCKED', 'PARTIAL', 'UNVERIFIED'].includes(value)) return 'warn'
  if (isActive(value)) return 'active'
  return 'muted'
}
function errorText(err: unknown) { return err instanceof Error ? err.message : '操作未完成，请重试。' }
function fixtureName(value: RunFixture | undefined) {
  if (value === 'good') return '标准样例'
  if (value === 'faulty') return '缺陷样例'
  return value && isProjectFixture(value)
    ? projects.value.find(item => item.id === projectIdFromFixture(value))?.name || '本地项目'
    : '内置样例'
}
function runLabel(item: Run) {
  if (!isProjectFixture(item.fixture)) return fixtureName(item.fixture)
  const digest = runProjectRevision(item)
  return digest ? '版本 ' + digest.slice(0, 8) : '项目验收记录'
}
function formatDate(value: string | undefined) {
  const d = new Date(value || '')
  if (Number.isNaN(d.getTime())) return value || '—'
  return new Intl.DateTimeFormat('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false }).format(d)
}
function formatTime(value: string | undefined) {
  const d = new Date(value || '')
  if (Number.isNaN(d.getTime())) return value || '—'
  return new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false }).format(d)
}
function evidenceName(name: string) { return name.split('/').slice(-1)[0] || name }
const isImage = (filename: string) => /\.(png|jpe?g|webp|gif)$/i.test(filename)
const cases = computed(() => run.value?.cases ?? [])
const currentCase = computed(() => cases.value.find(c => c.id === caseId.value))
const currentEvidence = computed(() => currentCase.value?.evidence ?? [])
const requirement = computed(() => run.value?.metadata?.requirement_refs?.find(r => r.case_id === caseId.value))
const modelTriage = computed(() => run.value?.metadata?.model_triage)
const activeArtifactUrl = computed(() => runId.value && artifact.value ? artifactHref(runId.value, artifact.value) : '')
const viewImage = computed(() => activeArtifactUrl.value && isImage(artifact.value) && failedImage.value !== activeArtifactUrl.value ? activeArtifactUrl.value : '')
const caseCounts = computed(() => ({
  pass: cases.value.filter(c => tone(c.status) === 'pass').length,
  fail: cases.value.filter(c => tone(c.status) === 'fail').length,
  other: cases.value.filter(c => !['pass', 'fail'].includes(tone(c.status))).length,
}))
const evidenceCount = computed(() => new Set(cases.value.flatMap(c => c.evidence ?? [])).size)
const displayEvents = computed(() => eventBuffer.value.slice(-30).reverse())
const reportReady = computed(() => !!run.value && !isActive(run.value.status))
const modeText = computed(() => {
  if (!run.value) return '未选择运行'
  return isProjectFixture(run.value.fixture) ? '确定性执行' : run.value.model_mode === 'live' ? '实际模型' : '模拟模型'
})
const statusText = computed(() => connected.value === null ? '连接中' : connected.value ? '服务在线' : '服务未连接')
const selectedArtifact = computed(() => artifact.value ? evidenceName(artifact.value) : '运行证据')

function stopStream() {
  source?.close()
  source = undefined
  if (poll !== undefined) window.clearInterval(poll)
  poll = undefined
  streamState.value = 'idle'
}
function appendEvent(event: EvidenceEvent) {
  if (!event || typeof event.message !== 'string') return
  if (!eventBuffer.value.some(e => e.seq !== undefined && event.seq !== undefined ? e.seq === event.seq : e.ts === event.ts && e.type === event.type && e.message === event.message))
    eventBuffer.value = [...eventBuffer.value.slice(-999), event]
}
function pickCase(value: VerificationCase) {
  caseId.value = value.id
  artifact.value = value.evidence?.find(isImage) ?? value.evidence?.[0] ?? ''
}
function displayComparedCase(id: string) {
  const selected = cases.value.find(c => c.id === id)
  if (selected) pickCase(selected)
  else {
    caseId.value = ''
    artifact.value = ''
  }
}
function updateRun(snapshot: Run) {
  // A request issued before cancellation may resolve after the terminal snapshot.
  if (run.value?.id === snapshot.id && !isActive(run.value.status) && isActive(snapshot.status)) return
  run.value = snapshot
  const pos = runs.value.findIndex(item => item.id === snapshot.id)
  if (pos >= 0) runs.value = runs.value.map((item, i) => i === pos ? snapshot : item)
  else runs.value = [snapshot, ...runs.value]
  snapshot.events?.forEach(appendEvent)
  const old = snapshot.cases?.find(c => c.id === caseId.value)
  if (old && !artifact.value) artifact.value = old.evidence?.find(isImage) ?? old.evidence?.[0] ?? ''
  if (!old && snapshot.cases?.length) {
    pickCase(snapshot.cases.find(c => tone(c.status) === 'fail') ?? snapshot.cases[0])
  } else if (!old) {
    caseId.value = ''
    artifact.value = ''
  }
  if (!isActive(snapshot.status)) stopStream()
}

let refreshingRevision: number | undefined
async function refreshRun(id: string, token: number, quiet = false) {
  if (refreshingRevision === token) return
  refreshingRevision = token
  try {
    const item = await api<Run>(base(id))
    if (revision !== token || runId.value !== id) return
    updateRun(item)
    if (!quiet) feedback.value = ''
  } catch (error) {
    if (revision === token && runId.value === id && !quiet) feedback.value = errorText(error)
  } finally {
    if (refreshingRevision === token) refreshingRevision = undefined
  }
}
function watchStream(id: string, token: number) {
  if (source || poll !== undefined) return
  streamState.value = 'connecting'
  poll = window.setInterval(() => void refreshRun(id, token, true), 1300)
  if (typeof EventSource !== 'function') {
    streamState.value = 'polling'
    return
  }
  const current = new EventSource(base(id) + '/events')
  source = current
  current.onopen = () => {
    if (source === current) streamState.value = 'live'
  }
  current.onmessage = (message: MessageEvent<string>) => {
    if (source !== current || revision !== token) return
    try {
      const event = JSON.parse(message.data) as EvidenceEvent
      appendEvent(event)
      void refreshRun(id, token, true)
    } catch { /* A malformed live frame cannot replace persisted API evidence. */ }
  }
  current.onerror = () => {
    if (source !== current) return
    current.close()
    source = undefined
    streamState.value = 'polling'
    void refreshRun(id, token, true)
  }
}
async function selectRun(id: string, seed?: Run) {
  const token = ++revision
  stopStream()
  runId.value = id
  comparing.value = false
  run.value = null
  caseId.value = ''
  artifact.value = ''
  failedImage.value = ''
  eventBuffer.value = []
  feedback.value = ''
  const existing = seed ?? runs.value.find(item => item.id === id)
  if (existing) {
    projectId.value = projectIdFromFixture(existing.fixture)
    updateRun(existing)
    if (isActive(existing.status)) watchStream(id, token)
  }
  if (!id) return
  await refreshRun(id, token)
  if (revision === token && run.value && isActive((run.value as Run).status)) watchStream(id, token)
}
async function load() {
  loading.value = true
  feedback.value = ''
  const [health, list, knownProjects] = await Promise.allSettled([
    api<Health>('/api/health'), api<Run[]>('/api/runs'), api<ImportedProject[]>('/api/projects'),
  ])
  connected.value = health.status === 'fulfilled'
  if (health.status === 'fulfilled') liveConfigured.value = health.value.live_configured
  if (knownProjects.status === 'fulfilled') {
    projects.value = knownProjects.value
    projectError.value = ''
  } else projectError.value = '暂时无法读取本地项目。'
  if (list.status === 'fulfilled') {
    runs.value = list.value
    const wanted = runId.value && list.value.find(item => item.id === runId.value)
      || (scopeChosen ? scopedRuns.value[0] : list.value[0])
    if (wanted) {
      if (wanted.id === runId.value) await refreshRun(wanted.id, revision)
      else await selectRun(wanted.id)
    } else if (runId.value) await selectRun('')
  } else feedback.value = errorText(list.reason)
  loading.value = false
}

async function chooseProject(id: string) {
  scopeChosen = true
  if (id === projectId.value) return
  projectId.value = id
  await selectRun(scopedRuns.value[0]?.id ?? '')
}
function showProjectImport() { void projectImportDialog.value?.open() }
function showRevisionImport() {
  if (latestRevision.value) void projectImportDialog.value?.open(latestRevision.value)
}
async function loadProjectHistory(id = projectId.value, preferredRevision = '') {
  if (!id) return
  const request = ++historyRequest
  historyLoading.value = true
  historyError.value = ''
  try {
    const items = await api<ProjectRevision[]>(projectRevisionsHref(id))
    if (request !== historyRequest || projectId.value !== id) return
    if (!items.length) throw new Error('项目没有可读取的版本。')
    historyProjectId.value = id
    projectHistory.value = items
    const wanted = preferredRevision || selectedProjectRevision.value
    selectedProjectRevision.value = items.some(item => item.revision === wanted) ? wanted : items[0].revision
    projects.value = projects.value.map(project => project.id === id ? { ...project, ...items[0] } : project)
  } catch (error) {
    if (request === historyRequest && projectId.value === id) historyError.value = '暂时无法读取版本历史。' + errorText(error)
  } finally {
    if (request === historyRequest) historyLoading.value = false
  }
}
watch(projectId, id => {
  ++historyRequest
  historyProjectId.value = ''
  projectHistory.value = []
  selectedProjectRevision.value = ''
  historyLoading.value = false
  historyError.value = ''
  historyNotice.value = ''
  if (id) void loadProjectHistory(id)
})
async function projectImported(project: ImportedProject) {
  projects.value = [project, ...projects.value.filter(item => item.id !== project.id)]
  projectError.value = ''
  await chooseProject(project.id)
}
function projectRevised(item: ProjectRevision) {
  projects.value = projects.value.map(project => project.id === item.id ? { ...project, ...item } : project)
  if (projectId.value !== item.id) return
  historyProjectId.value = item.id
  projectHistory.value = [item, ...revisions.value.filter(previous => previous.revision !== item.revision)]
  selectedProjectRevision.value = item.revision
  historyNotice.value = '新版本 ' + item.revision.slice(0, 12) + ' 已保存。'
  void loadProjectHistory(item.id, item.revision)
}
async function startProject() {
  const entry = activeProject.value
  const snapshot = chosenRevision.value
  if (!entry || !snapshot || historyLoading.value || projectSubmitting.value) return
  projectSubmitting.value = true
  feedback.value = ''
  try {
    const created = await api<Run>(projectHref(entry.id) + '/runs', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ revision: snapshot.revision }),
    })
    connected.value = true
    if (projectId.value === entry.id) await selectRun(created.id, created)
    else runs.value = [created, ...runs.value.filter(item => item.id !== created.id)]
  } catch (error) {
    if (projectId.value === entry.id) {
      feedback.value = error instanceof ApiError && (error.status === 404 || error.status === 409)
        ? '无法运行所选版本，请先刷新版本历史并核对。' : errorText(error)
    }
  }
  finally { projectSubmitting.value = false }
}

async function openNew() {
  formError.value = ''
  await nextTick()
  dialog.value?.showModal()
}
async function createRun() {
  if (submitting.value) return
  submitting.value = true
  formError.value = ''
  try {
    const value = await api<Run>('/api/runs', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ fixture: selectedFixture.value, model_mode: modelMode.value }),
    })
    connected.value = true
    dialog.value?.close()
    await selectRun(value.id, value)
  } catch (error) { formError.value = errorText(error) }
  finally { submitting.value = false }
}
async function cancel() {
  if (!run.value || !isActive(run.value.status) || cancelling.value) return
  const id = run.value.id
  cancelling.value = true
  feedback.value = ''
  try {
    const snapshot = await api<Run>(base(id), { method: 'DELETE' })
    if (runId.value === id) updateRun(snapshot)
  } catch (error) { feedback.value = errorText(error) }
  finally { cancelling.value = false }
}
function expandImage() { if (viewImage.value) lightbox.value?.showModal() }

onMounted(() => void load())
onUnmounted(() => { ++revision; ++historyRequest; stopStream() })
</script>

<template>
  <div class="app-shell">
    <header class="topbar">
      <div class="brand">
        <span class="brand-logomark"><Icon name="logo" :size="24"/></span>
        <div><strong>Ship<span>Ready</span></strong><span class="brand-caption">软件交付验收</span></div>
      </div>
      <span class="header-slash" aria-hidden="true">/</span>
      <div class="workspace-title"><Icon name="layers" :size="15"/> 本地工作台</div>
      <div class="top-actions">
        <span class="scope-chip"><Icon name="lock" :size="13"/> 隔离执行</span>
        <span class="connection" :data-state="connected ? 'up' : connected === false ? 'down' : 'wait'"><i></i>{{ statusText }}</span>
        <button type="button" class="button button-quiet import-trigger" @click="showProjectImport"><Icon name="box" :size="15"/> 导入项目</button>
        <button v-if="activeProject" type="button" class="button button-main" :disabled="projectSubmitting || historyLoading || !chosenRevision" @click="startProject"><Icon name="play" :size="15"/> {{ projectSubmitting ? '正在开始…' : '运行项目' }}</button>
        <button v-else type="button" class="button button-main" @click="openNew"><Icon name="plus" :size="16"/> 新建验收</button>
      </div>
    </header>

    <div class="layout">
      <aside class="rail" aria-label="项目和验收记录">
        <div class="rail-head">
          <h2><Icon name="layers" :size="16"/> 项目</h2>
          <button type="button" class="button icon-button" title="导入本地项目" aria-label="导入本地项目" @click="showProjectImport"><Icon name="plus" :size="15"/></button>
        </div>
        <nav class="project-nav" aria-label="选择项目">
          <button type="button" class="project-row" :aria-pressed="!projectId" @click="chooseProject('')"><Icon name="box" :size="15"/><span>内置样例</span></button>
          <button v-for="project in projects" :key="project.id" type="button" class="project-row" :aria-pressed="projectId === project.id"
            :title="project.name" @click="chooseProject(project.id)"><Icon name="file" :size="15"/><span>{{ project.name }}</span><small>{{ project.checks_count }}</small></button>
        </nav>
        <p v-if="projectError" class="rail-empty">{{ projectError }}</p>
        <div class="rail-divider"></div>
        <div class="rail-head">
          <h2><Icon name="history" :size="16"/> 运行记录</h2>
          <button type="button" class="button icon-button" title="刷新运行记录" aria-label="刷新运行记录" :disabled="loading" @click="load"><Icon name="refresh" :size="15"/></button>
        </div>
        <div class="rail-section-label"><span>最近运行</span><span>{{ scopedRuns.length }}</span></div>
        <div class="run-list" v-if="scopedRuns.length">
          <button v-for="item in scopedRuns" :key="item.id" class="run-card" type="button"
            :class="{ selected: runId === item.id }" :aria-current="runId === item.id ? 'true' : undefined"
            @click="selectRun(item.id)">
            <span class="run-card-icon" :data-tone="tone(item.status)"><Icon name="box" :size="17"/></span>
            <span class="run-card-text"><strong :title="runProjectRevision(item) || undefined">{{ runLabel(item) }}</strong>
              <small>{{ formatDate(item.created_at) }}</small>
            </span>
            <span class="run-card-badge" :data-tone="tone(item.status)">{{ statusLabel(item.status) }}</span>
          </button>
        </div>
        <p v-else class="rail-empty">{{ loading ? '正在读取运行记录…' : feedback ? '暂时无法加载记录。' : '还没有运行记录。' }}</p>
        <div class="rail-foot"><Icon name="lock" :size="16"/><div><strong>仅离线功能验收</strong><p>本地 HTML 在隔离环境测试，不加载外部资源或执行安装命令。</p></div></div>
      </aside>

      <main class="workbench" aria-label="交付验收详情">
        <div v-if="feedback" class="banner" role="alert"><Icon name="alert" :size="18"/><span>{{ feedback }}</span><button type="button" class="button button-quiet" @click="load">刷新</button></div>
        <section v-if="activeProject" class="surface revision-panel" aria-labelledby="revision-title">
          <div class="surface-head">
            <div class="surface-title"><Icon name="history" :size="17"/><h2 id="revision-title">版本历史</h2></div>
            <span v-if="revisions.length" class="subtle-label">{{ revisions.length }} 个版本</span>
            <button type="button" class="button icon-button revision-refresh" aria-label="刷新版本历史" title="刷新版本历史" :disabled="historyLoading" @click="loadProjectHistory()"><Icon name="refresh" :size="15"/></button>
            <button type="button" class="button button-quiet revision-add" :disabled="historyLoading || !latestRevision" @click="showRevisionImport"><Icon name="plus" :size="15"/>添加新版本</button>
          </div>
          <div class="revision-panel-body" :aria-busy="historyLoading">
            <div v-if="revisions.length" class="revision-select-field">
              <label for="project-version">选择项目版本</label>
              <select id="project-version" v-model="selectedProjectRevision" class="compare-select" :disabled="historyLoading || projectSubmitting" aria-describedby="revision-help">
                <option v-for="(item, index) in revisions" :key="item.revision" :value="item.revision">{{ index === 0 ? '最新版本' : '历史版本' }} · {{ item.revision.slice(0, 12) }} · {{ formatDate(item.created_at) }}</option>
              </select>
            </div>
            <div v-if="chosenRevision" id="revision-help" class="revision-selection">
              <span class="badge" :data-tone="chosenRevision.revision === latestRevision?.revision ? 'pass' : 'muted'">{{ chosenRevision.revision === latestRevision?.revision ? '最新' : '历史快照' }}</span>
              <span>{{ chosenRevision.checks_count }} 项检查 · 运行将使用此快照</span>
            </div>
            <p v-if="historyError" class="error-inline revision-message" role="alert">{{ historyError }}</p>
            <p v-else-if="historyLoading && !revisions.length" class="aside-empty revision-message" role="status">正在读取版本历史…</p>
            <p v-if="historyNotice" class="file-ready revision-message" role="status">{{ historyNotice }}</p>
          </div>
        </section>
        <template v-if="run">
          <section class="run-header">
            <div class="eyebrow">VERIFICATION / 运行详情</div>
            <div class="run-heading">
              <div><h1>{{ fixtureName(run.fixture) }}</h1><p class="run-meta"><span class="mono">{{ run.id }}</span><span aria-hidden="true">·</span><span>{{ formatDate(run.created_at) }}</span></p></div>
              <span class="badge status-badge" :data-tone="tone(run.status)" aria-live="polite"><i></i>{{ statusLabel(run.status) }}</span>
            </div>
            <div v-if="recordedRevision" class="run-revision"><span>本次运行版本</span><code :title="recordedRevision">{{ recordedRevision.slice(0, 12) }}</code><span v-if="latestRevision && recordedRevision !== latestRevision.revision" class="badge">历史版本</span></div>
            <div class="mode-line"><Icon :name="run.model_mode === 'live' ? 'pulse' : 'info'" :size="15"/><strong>{{ modeText }}</strong><span>{{ isProjectFixture(run.fixture) ? '本地项目执行确定性功能检查，不调用外部模型。' : run.model_mode === 'live' ? '模型生成的内容须由运行证据验证。' : '模型推理使用模拟提供方，浏览器验收照常执行。' }}</span></div>
          </section>

          <div class="stats" aria-label="验收计数">
            <div class="stat"><span><Icon name="checks" :size="15"/>验收项</span><strong>{{ cases.length }}</strong></div>
            <div class="stat"><span><Icon name="mark" :size="15"/>通过</span><strong class="ink-pass">{{ caseCounts.pass }}</strong></div>
            <div class="stat"><span><Icon name="alert" :size="15"/>失败</span><strong class="ink-fail">{{ caseCounts.fail }}</strong></div>
            <div class="stat"><span><Icon name="picture" :size="15"/>证据文件</span><strong>{{ evidenceCount }}</strong></div>
          </div>

          <div v-if="reportReady" class="view-switch" aria-label="运行视图">
            <button type="button" :aria-pressed="!comparing" @click="comparing = false"><Icon name="file" :size="14"/>运行详情</button>
            <button type="button" :aria-pressed="comparing" @click="comparing = true"><Icon name="layers" :size="14"/>版本对比</button>
          </div>
          <RunComparison v-if="comparing && reportReady" :run="run" :runs="runs" :project-name="activeProject?.name" :project-revisions="revisions" @select-case="displayComparedCase"/>
          <template v-else>
          <section class="surface evidence-surface" aria-label="原始验收证据">
            <div class="surface-head">
              <div class="surface-title"><Icon name="monitor" :size="17"/> <h2>执行证据</h2></div>
              <span class="subtle-label" v-if="currentCase">{{ currentCase.id }}</span>
              <button v-if="viewImage" type="button" class="button icon-button expand-button" title="放大截图" aria-label="放大截图" @click="expandImage"><Icon name="expand" :size="15"/></button>
            </div>
            <div class="viewer">
              <div class="browser-bar"><span class="browser-dots" aria-hidden="true"><i></i><i></i><i></i></span><span class="mono"><Icon name="picture" :size="13"/> {{ selectedArtifact }}</span></div>
              <div class="screen-view" v-if="viewImage"><img :key="viewImage" :src="viewImage" :alt="'运行截图：' + selectedArtifact" @error="failedImage = activeArtifactUrl"></div>
              <div v-else-if="artifact" class="viewer-empty"><span class="empty-icon"><Icon name="file" :size="23"/></span><strong>{{ isImage(artifact) ? '无法加载截图预览' : '该证据没有图像预览' }}</strong><a class="text-link" :href="artifactHref(run.id, artifact)" target="_blank" rel="noopener">打开原始文件 <Icon name="arrow" :size="13"/></a></div>
              <div v-else class="viewer-empty">
                <span class="empty-icon"><Icon :name="isActive(run.status) ? 'clock' : 'picture'" :size="23"/></span>
                <strong>{{ isActive(run.status) ? '等待执行证据' : '这个验收项没有截图' }}</strong>
                <p>{{ isActive(run.status) ? '运行产生文件后会在这里显示。' : '可查看右侧断言、实际结果和事件记录。' }}</p>
              </div>
            </div>
            <div v-if="currentEvidence.length" class="evidence-list" aria-label="证据文件">
              <button v-for="item in currentEvidence" :key="item" type="button" class="evidence-pill" :aria-pressed="artifact === item" @click="artifact = item"><Icon :name="isImage(item) ? 'picture' : 'file'" :size="14"/>{{ evidenceName(item) }}</button>
            </div>
          </section>
          <section class="surface cases-surface" aria-label="验收项列表">
            <div class="surface-head"><div class="surface-title"><Icon name="list" :size="17"/> <h2>验收清单</h2></div><span class="subtle-label">{{ cases.length }} 项 <template v-if="caseCounts.other">· {{ caseCounts.other }} 项待定或受阻</template></span></div>
            <div v-if="cases.length" class="case-list">
              <button v-for="item in cases" :key="item.id" type="button" class="case-row" :class="{ selected: caseId === item.id }"
                :aria-pressed="caseId === item.id" @click="pickCase(item)">
                <span class="case-dot" :data-tone="tone(item.status)"><Icon :name="tone(item.status) === 'pass' ? 'mark' : tone(item.status) === 'fail' ? 'x' : 'clock'" :size="13"/></span>
                <span class="case-name">{{ item.title }}</span>
                <span class="badge" :data-tone="tone(item.status)">{{ statusLabel(item.status) }}</span>
                <Icon name="chevron" :size="14" class="case-chevron"/>
              </button>
            </div>
            <div v-else class="empty-inline">{{ isActive(run.status) ? '正在准备验收项…' : '本次运行没有可展示的验收项。' }}</div>
          </section>
          </template>
        </template>

        <section v-else-if="activeProject" class="home project-home">
          <div class="eyebrow">PROJECT / OFFLINE HTML</div>
          <h1>{{ activeProject.name }}</h1>
          <p>该项目还没有运行记录。选择上方的版本并开始验收，之后可查看实际断言、截图和报告。</p>
          <div class="project-home-details"><span v-if="chosenRevision"><Icon name="checks" :size="15"/> {{ chosenRevision.checks_count }} 项功能检查</span><span><Icon name="lock" :size="15"/> 不调用模型</span></div>
          <button type="button" class="button button-main" :disabled="projectSubmitting || historyLoading || !chosenRevision" @click="startProject"><Icon name="play" :size="15"/> {{ projectSubmitting ? '正在开始…' : '运行项目验收' }}</button>
        </section>
        <section v-else class="home">
          <div class="eyebrow">SHIPREADY / WORKBENCH</div>
          <h1>交付结论，要有证据。</h1>
          <p>启动一次独立验收，让运行结果、截图和问题清单留在同一份报告里。</p>
          <div class="home-actions">
            <button type="button" class="button button-main" @click="openNew"><Icon name="play" :size="16"/> {{ loading ? '新建验收' : '运行内置样例' }}</button>
            <button type="button" class="button button-quiet" @click="showProjectImport"><Icon name="box" :size="16"/> 导入离线 HTML</button>
          </div>
          <div class="guide-visual" aria-label="验收流程介绍">
            <div class="visual-header"><span><i></i> VERIFICATION FLOW</span><span>本次尚未运行</span></div>
            <ol class="workflow">
              <li><span class="workflow-icon"><Icon name="target" :size="21"/></span><small>01 / PLAN</small><strong>选择样例</strong><p>使用标准应用或含已知功能缺陷的示例。</p></li>
              <li><span class="workflow-icon"><Icon name="terminal" :size="21"/></span><small>02 / EXECUTE</small><strong>执行验收</strong><p>自动化浏览器实际操作并保留运行记录。</p></li>
              <li><span class="workflow-icon"><Icon name="checks" :size="21"/></span><small>03 / VERIFY</small><strong>检查证据</strong><p>把断言、截图和状态与最终结论连起来。</p></li>
            </ol>
          </div>
        </section>
      </main>

      <aside class="inspector" aria-label="验收详情和事件">
        <section class="inspector-section">
          <div class="aside-head"><Icon name="file" :size="17"/> <h2>断言详情</h2></div>
          <div v-if="currentCase" class="assertions">
            <strong class="assertion-title">{{ currentCase.title }}</strong>
            <dl><dt>预期结果</dt><dd>{{ currentCase.expected || '未记录' }}</dd><dt>实际结果</dt><dd>{{ currentCase.actual || '未记录' }}</dd>
              <template v-if="requirement"><dt>对应需求 · {{ requirement.requirement_id }}</dt><dd class="mono">{{ requirement.source }}:{{ requirement.start_line }}–{{ requirement.end_line }}</dd></template>
            </dl>
          </div>
          <p v-else class="aside-empty">选择一个验收项，查看预期与实际结果。</p>
          <p v-if="run?.error || run?.error_message" class="error-inline" role="status">{{ run?.error || run?.error_message }}</p>
          <p v-if="modelTriage" class="aside-empty">模型辅助诊断：{{ modelTriage.status || '未记录' }}
            <template v-if="modelTriage.calls !== undefined"> · {{ modelTriage.calls }} 次调用</template>
            <template v-if="modelTriage.input_tokens !== undefined && modelTriage.output_tokens !== undefined"> · {{ modelTriage.input_tokens + modelTriage.output_tokens }} tokens</template>
          </p>
        </section>
        <section class="inspector-section activity-section">
          <div class="aside-head"><Icon name="pulse" :size="17"/> <h2>事件流</h2>
            <span v-if="streamState === 'live'" class="live-chip"><i></i> 实时</span>
            <span v-else-if="streamState === 'polling'" class="subtle-label">轮询</span>
            <span v-else-if="streamState === 'connecting'" class="subtle-label">连接中</span>
          </div>
          <div v-if="displayEvents.length" class="event-list">
            <article v-for="(event, idx) in displayEvents" :key="event.ts + event.message + idx" class="event">
              <span class="event-point"></span><div><span class="event-type">{{ event.type }}</span><p>{{ event.message }}</p><time>{{ formatTime(event.ts) }}</time></div>
            </article>
          </div>
          <p v-else class="aside-empty">运行产生的真实事件会显示在这里。</p>
        </section>
        <section class="inspector-section reports-section">
          <div class="aside-head"><Icon name="download" :size="17"/> <h2>交付报告</h2></div>
          <div v-if="reportReady && run" class="report-buttons">
            <a class="button button-quiet" :href="base(run.id) + '/report.html'" target="_blank" rel="noopener">HTML 报告 <Icon name="arrow" :size="13"/></a>
            <a class="button button-quiet" :href="base(run.id) + '/report.pdf'" :download="'shipready-' + run.id + '.pdf'">PDF <Icon name="download" :size="13"/></a>
            <a class="button button-quiet" :href="base(run.id) + '/report.json'" :download="'shipready-' + run.id + '.json'">JSON <Icon name="download" :size="13"/></a>
            <a class="button button-quiet" :href="base(run.id) + '/FIX_TASKS.md'" :download="'shipready-' + run.id + '-FIX_TASKS.md'">修复任务 <Icon name="download" :size="13"/></a>
          </div>
          <p v-else class="aside-empty">运行结束后开放报告。</p>
          <button v-if="run && isActive(run.status)" type="button" class="button button-stop" :disabled="cancelling" @click="cancel"><Icon name="stop" :size="14"/> {{ cancelling ? '取消中…' : '取消本次运行' }}</button>
        </section>
      </aside>
    </div>

    <ProjectImportDialog ref="projectImportDialog" @imported="projectImported" @revised="projectRevised"/>
    <dialog ref="dialog" class="dialog" aria-labelledby="dialog-title">
      <form @submit.prevent="createRun">
        <div class="dialog-head">
          <div><div class="eyebrow">NEW VERIFICATION</div><h2 id="dialog-title">新建验收</h2></div>
          <button type="button" class="button icon-button" title="关闭" aria-label="关闭" @click="dialog?.close()"><Icon name="x" :size="19"/></button>
        </div>
        <p class="dialog-description">从内置的合成应用开始。不填写任何外部站点或真实账户。</p>
        <fieldset>
          <legend>选择测试样例</legend>
          <label class="option" :class="{ selected: selectedFixture === 'faulty' }">
            <input v-model="selectedFixture" value="faulty" type="radio" name="fixture">
            <span><strong>缺陷样例</strong><small>验证平台能否识别应用中预设的功能缺陷。</small></span>
          </label>
          <label class="option" :class="{ selected: selectedFixture === 'good' }">
            <input v-model="selectedFixture" value="good" type="radio" name="fixture">
            <span><strong>标准样例</strong><small>使用正常版本进行正向验收。</small></span>
          </label>
        </fieldset>
        <fieldset>
          <legend>模型模式</legend>
          <label class="option" :class="{ selected: modelMode === 'mock' }">
            <input v-model="modelMode" value="mock" type="radio" name="model-mode">
            <span><strong>模拟模型</strong><small>不联网调用模型，照常进行浏览器验收。</small></span>
          </label>
          <label class="option" :class="{ selected: modelMode === 'live' }">
            <input v-model="modelMode" value="live" type="radio" name="model-mode">
            <span><strong>实际模型</strong><small>{{ liveConfigured === false ? '服务端还未配置模型接入。' : '使用服务端配置的模型与凭据。' }}</small></span>
          </label>
        </fieldset>
        <p v-if="formError" class="error-inline" role="alert">{{ formError }}</p>
        <div class="dialog-actions">
          <button type="button" class="button button-quiet" @click="dialog?.close()">返回</button>
          <button type="submit" class="button button-main" :disabled="submitting"><Icon name="play" :size="15"/> {{ submitting ? '正在创建…' : '开始验收' }}</button>
        </div>
      </form>
    </dialog>
    <dialog ref="lightbox" class="dialog lightbox" aria-labelledby="artifact-title">
      <div class="dialog-head"><h2 id="artifact-title">{{ selectedArtifact }}</h2><button type="button" class="button icon-button" aria-label="关闭预览" @click="lightbox?.close()"><Icon name="x" :size="19"/></button></div>
      <img v-if="viewImage" :src="viewImage" :alt="'运行截图：' + selectedArtifact">
    </dialog>
  </div>
</template>

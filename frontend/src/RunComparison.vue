<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import Icon from './Icon.vue'
import { api, artifactHref, comparisonHref, isProjectFixture, runProjectRevision } from './api'
import type { ComparedCase, ComparisonCategory, ProjectRevision, Run, RunComparison } from './api'

const props = defineProps<{ run: Run; runs: Run[]; projectName?: string; projectRevisions?: ProjectRevision[] }>()
const emit = defineEmits<{ selectCase: [id: string] }>()
const baselineId = ref('')
const comparison = ref<RunComparison>()
const selected = ref('')
const filter = ref<ComparisonCategory | ''>('')
const busy = ref(false)
const error = ref('')
const broken = ref<Set<string>>(new Set())
let pending: AbortController | undefined

const categories: {id: ComparisonCategory; label: string; tone: string; icon: string}[] = [
  {id:'REGRESSION', label:'回归', tone:'fail', icon:'alert'},
  {id:'FIXED', label:'已修复', tone:'pass', icon:'mark'},
  {id:'STILL_FAILING', label:'仍失败', tone:'fail', icon:'x'},
  {id:'UNCHANGED_PASS', label:'仍通过', tone:'pass', icon:'checks'},
  {id:'INCOMPARABLE', label:'不可对比', tone:'warn', icon:'info'},
]
const categoryMap = Object.fromEntries(categories.map(c => [c.id, c])) as Record<ComparisonCategory,(typeof categories)[number]>
const verdictLabel: Record<RunComparison['status'],string> = {
  COMPARED:'已比较', PARTIAL:'部分可比', INCOMPARABLE:'不可对比',
}
const terminal = new Set(['PASS','FAIL','PARTIAL','BLOCKED','UNVERIFIED','CANCELLED'])
const statuses: Record<string,string> = {
  PASS:'通过', FAIL:'失败', PARTIAL:'部分通过', BLOCKED:'受阻', UNVERIFIED:'未验证', CANCELLED:'已取消',
}
const statusName = (v?: string | null) => v ? (statuses[v.toUpperCase()] || v) : '无记录'
const fixtureName = (id: Run['fixture']) => id === 'good' ? '标准样例' : id === 'faulty' ? '缺陷样例' : props.projectName || '本地项目'
const isImage = (name: string) => /\.(?:png|webp|jpe?g|gif)$/i.test(name)
function time(value: string) {
  const stamp = new Date(value)
  return Number.isNaN(stamp.getTime()) ? value : new Intl.DateTimeFormat('zh-CN', {
    month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false,
  }).format(stamp)
}
const options = computed(() => {
  const point = Date.parse(props.run.created_at)
  const currentIndex = props.runs.findIndex(item => item.id === props.run.id)
  return props.runs.filter((item, idx) => {
    if (item.id === props.run.id || !terminal.has(item.status.toUpperCase())) return false
    if (isProjectFixture(props.run.fixture)) return props.run.fixture === item.fixture
    if (isProjectFixture(item.fixture)) return false
    const prior = Date.parse(item.created_at)
    return Number.isFinite(point) && Number.isFinite(prior) && prior !== point
      ? prior < point
      : currentIndex >= 0 && idx > currentIndex
  })
})

const actualBaseline = computed(() => props.runs.find(item => item.id === comparison.value?.baseline_id))
const baselineRevision = computed(() => comparison.value?.metadata?.baseline_project_revision || runProjectRevision(actualBaseline.value))
const currentRevision = computed(() => comparison.value?.metadata?.current_project_revision || runProjectRevision(props.run))
const shown = computed(() => !comparison.value ? [] : comparison.value.cases.filter(c => !filter.value || c.category === filter.value))
const card = computed(() => shown.value.find(c => c.id === selected.value) ?? shown.value[0])
const summaryTone = computed(() => comparison.value?.status === 'COMPARED' ? 'pass' : 'warn')
const lanes = computed(() => {
  if (!comparison.value || !card.value) return []
  const input = [
    { title: '基准运行', id: comparison.value.baseline_id, state: card.value.baseline_status, files: card.value.baseline_evidence ?? [] },
    { title: '当前运行', id: comparison.value.current_id, state: card.value.current_status, files: card.value.current_evidence ?? [] },
  ]
  return input.map(lane => {
    const image = lane.files.find(isImage)
    return { ...lane, image, preview: image ? artifactHref(lane.id, image) : undefined }
  })
})

function reasonText(row: ComparedCase) {
  if (row.reason) return row.reason
  return row.category === 'INCOMPARABLE' ? '没有足够的同规则证据，不能判定变化。' : ''
}
function pick(row: ComparedCase) {
  selected.value = row.id
  emit('selectCase', row.id)
}
function chooseFilter(value: ComparisonCategory) {
  filter.value = filter.value === value ? '' : value
  if (card.value) pick(card.value)
}
function markBroken(url: string) { broken.value = new Set(broken.value).add(url) }

function clear() {
  pending?.abort()
  pending = undefined
  comparison.value = undefined
  busy.value = false
  error.value = ''
  filter.value = ''
  selected.value = ''
  broken.value = new Set()
}
function reset() {
  clear()
  if (!isProjectFixture(props.run.fixture)) {
    baselineId.value = options.value.find(item => item.fixture === props.run.fixture)?.id ?? options.value[0]?.id ?? ''
    return
  }
  const revision = runProjectRevision(props.run)
  const chain = props.projectRevisions ?? []
  const position = chain.findIndex(item => item.revision === revision)
  // Prefer the closest tested ancestor; a rerun of that ancestor can have a later timestamp.
  const fromAncestor = position >= 0
    ? chain.slice(position + 1).map(item => options.value.find(candidate => runProjectRevision(candidate) === item.revision)).find(Boolean)
    : undefined
  const previousSame = options.value.find(item => runProjectRevision(item) === revision
    && Date.parse(item.created_at) < Date.parse(props.run.created_at))
  baselineId.value = fromAncestor?.id ?? previousSame?.id ?? ''
}

async function compare() {
  if (!baselineId.value || busy.value) return
  clear()
  const current = props.run.id
  const reference = baselineId.value
  const request = new AbortController()
  pending = request
  busy.value = true
  try {
    const response = await api<RunComparison>(comparisonHref(current,reference), { signal: AbortSignal.any([request.signal, AbortSignal.timeout(9000)]) })
    if (pending !== request || props.run.id !== current || baselineId.value !== reference) return
    if (response.baseline_id !== reference || response.current_id !== current || !Array.isArray(response.cases))
      throw new Error('服务返回的对比结果与所选版本不一致。')
    comparison.value = response
    const priority: ComparisonCategory[] = ['REGRESSION', 'FIXED', 'STILL_FAILING', 'INCOMPARABLE', 'UNCHANGED_PASS']
    const first = response.cases.slice().sort((a,b) => priority.indexOf(a.category) - priority.indexOf(b.category))[0]
    if (first) pick(first)
  } catch (err) {
    if (pending === request && !request.signal.aborted) error.value = err instanceof Error ? err.message : '暂时无法比较，请重试。'
  } finally {
    if (pending === request) {
      pending = undefined
      busy.value = false
    }
  }
}

watch(() => props.run.id, reset, { immediate:true })
watch(options, value => {
  if (baselineId.value && value.some(item => item.id === baselineId.value)) return
  reset()
})
watch(baselineId, (value, prior) => { if (value !== prior) clear() })
onUnmounted(() => pending?.abort())
</script>

<template>
  <section class="surface comparison" aria-label="运行对比">
    <div class="surface-head">
      <div class="surface-title"><Icon name="layers" :size="17"/><h2>运行对比</h2></div>
      <template v-if="comparison">
        <span class="badge comparison-overall" :data-tone="summaryTone" role="status"><i></i>{{ verdictLabel[comparison.status] || comparison.status }}</span>
        <a class="button button-quiet compare-export" :href="comparisonHref(comparison.current_id, comparison.baseline_id, 'md')" download="ShipReady-comparison.md">
          <Icon name="download" :size="13"/> 比较报告
        </a>
      </template>
    </div>
    <div class="comparison-body">
      <form v-if="options.length" class="baseline-form" @submit.prevent="compare">
        <div>
          <label for="comparison-baseline">选择基准运行</label>
          <select id="comparison-baseline" v-model="baselineId" class="compare-select">
            <option v-if="isProjectFixture(run.fixture) && !baselineId" value="" disabled>选择同一项目的运行记录</option>
            <option v-for="item in options" :key="item.id" :value="item.id">
              {{ isProjectFixture(item.fixture) ? '版本 ' + (runProjectRevision(item).slice(0, 12) || '未记录') : fixtureName(item.fixture) }} · {{ time(item.created_at) }} · {{ statusName(item.status) }} · {{ item.id.slice(0,8) }}
            </option>
          </select>
        </div>
        <button type="submit" class="button button-quiet" :disabled="busy || !baselineId">
          <Icon name="layers" :size="14"/> {{ busy ? '比较中…' : '开始比较' }}
        </button>
      </form>
      <div v-else class="comparison-note missing"><Icon name="history" :size="17"/><span>{{ isProjectFixture(run.fixture) ? '当前项目还没有另一条已结束的运行。只能比较同一项目的历史记录。' : '还没有更早的内置样例运行。完成第二次验收后即可对比。' }}</span></div>
      <p v-if="busy" class="aside-empty" role="status">正在读取两个运行的实际记录…</p>
      <p v-else-if="error" class="error-inline" role="alert">{{ error }}</p>
      <p v-else-if="options.length && !comparison" class="aside-empty">{{ isProjectFixture(run.fixture) ? '选定一个基准运行。规则变更或证据不足的项目不会算作回归或修复。' : '选择相同样例的历史运行通常更容易复核。验收规则或证据不一致时，结果不会被算作回归或修复。' }}</p>

      <template v-if="comparison">
        <div class="comparison-meta">
          <span>基准 <strong>{{ actualBaseline ? fixtureName(actualBaseline.fixture) : '历史运行' }}</strong> <code v-if="baselineRevision" :title="baselineRevision">版本 {{ baselineRevision.slice(0,12) }} · </code><code>运行 {{ comparison.baseline_id.slice(0,8) }}</code></span>
          <Icon name="chevron" :size="14"/>
          <span>当前 <strong>{{ fixtureName(run.fixture) }}</strong> <code v-if="currentRevision" :title="currentRevision">版本 {{ currentRevision.slice(0,12) }} · </code><code>运行 {{ comparison.current_id.slice(0,8) }}</code></span>
        </div>
        <div v-if="comparison.metadata?.cross_project_revisions" class="comparison-note missing">
          <Icon name="info" :size="17"/><span>正在比较同一项目的两个快照。只有规则保持一致且证据可靠的检查，才参与回归和修复统计。</span>
        </div>
        <div v-if="comparison.metadata?.mixed_model_modes" class="comparison-note">
          <Icon name="info" :size="17"/><span>两次运行的模型模式不同。此处只比较功能验收，不对模型表现作结论。</span>
        </div>
        <div v-if="comparison.status !== 'COMPARED' || comparison.reason" class="comparison-note">
          <Icon name="info" :size="17"/>
          <span>{{ comparison.reason || '部分结果缺少同规则、可核验的证据。不可比项不会计入回归或修复。' }}</span>
        </div>
        <div class="comparison-counts" aria-label="对比结果分类">
          <button v-for="category in categories" :key="category.id" type="button" class="compare-count"
            :aria-pressed="filter === category.id" :disabled="(comparison.counts?.[category.id] ?? 0) === 0"
            @click="chooseFilter(category.id)">
            <span><Icon :name="category.icon" :size="14"/> {{ category.label }}</span>
            <strong :data-tone="category.tone">{{ comparison.counts?.[category.id] ?? 0 }}</strong>
          </button>
        </div>
        <div v-if="filter" class="comparison-filter">
          <span>正在查看 · {{ categoryMap[filter].label }}</span>
          <button type="button" class="button button-quiet" @click="filter = ''">显示全部</button>
        </div>
        <div v-if="card" class="compare-focus">
          <div class="compare-focus-head">
            <div><span class="eyebrow">CASE / {{ card.id }}</span><h3>{{ card.title }}</h3></div>
            <span class="badge" :data-tone="categoryMap[card.category]?.tone">{{ categoryMap[card.category]?.label || card.category }}</span>
          </div>
          <p v-if="reasonText(card)" class="compare-reason">{{ reasonText(card) }}</p>
          <p v-if="card.baseline_requirement_id || card.current_requirement_id" class="compare-requirement">
            需求依据：<code>{{ card.baseline_requirement_id || '无记录' }}</code> <Icon name="chevron" :size="11"/> <code>{{ card.current_requirement_id || '无记录' }}</code>
          </p>
          <div class="compare-lanes">
            <section v-for="lane in lanes" :key="lane.id" class="compare-lane" :aria-label="lane.title + '证据'">
              <div class="compare-lane-header"><strong>{{ lane.title }}</strong><span>{{ statusName(lane.state) }}</span></div>
              <a v-if="lane.preview && !broken.has(lane.preview)" class="compare-slider-image" :href="lane.preview" target="_blank" rel="noopener" :aria-label="'打开' + lane.title + '原始截图'">
                <img :src="lane.preview" :alt="lane.title + '截图：' + lane.image" @error="lane.preview && markBroken(lane.preview)">
              </a>
              <div v-else class="compare-empty"><Icon name="picture" :size="19"/>{{ lane.preview ? '截图无法预览' : '未记录截图' }}</div>
              <div v-if="lane.files.length" class="compare-links">
                <a v-for="filename in lane.files" :key="filename" :href="artifactHref(lane.id, filename)"
                  :title="filename" target="_blank" rel="noopener"><Icon :name="isImage(filename) ? 'picture' : 'file'" :size="12"/>{{ filename }}</a>
              </div>
            </section>
          </div>
        </div>
        <div v-if="shown.length" class="compare-list" aria-label="验收项变化">
          <button v-for="item in shown" :key="item.id" type="button" class="case-row compare-row" :class="{ selected: card?.id === item.id }"
            :aria-pressed="card?.id === item.id" @click="pick(item)">
            <span class="case-dot" :data-tone="categoryMap[item.category]?.tone"><Icon :name="categoryMap[item.category]?.icon || 'info'" :size="13"/></span>
            <span class="case-name">{{ item.title }}</span>
            <span class="compare-state-pair">{{ statusName(item.baseline_status) }} <Icon name="chevron" :size="10"/> {{ statusName(item.current_status) }}</span>
            <span class="badge" :data-tone="categoryMap[item.category]?.tone">{{ categoryMap[item.category]?.label || item.category }}</span>
          </button>
        </div>
        <div v-else class="empty-inline">没有可列出的对比项。</div>
      </template>
    </div>
  </section>
</template>

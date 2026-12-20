import type { Run, VerificationCase } from './api'

/** Status of the saved functional evidence, not a new browser/model verdict. */
export type FailureEvidenceState = 'confirmed' | 'partial' | 'blocked' | 'unverified' | 'pending' | 'none'

const ACTIVE = new Set(['QUEUED', 'PENDING', 'RUNNING', 'RETRYING', 'WAITINGFORAPPROVAL', 'CANCELLING'])
const CASE_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/
const DIGEST = /^[a-f0-9]{64}$/
const PRIORITIES = ['HIGH', 'MEDIUM', 'LOW'] as const
const CATEGORIES = ['PERSISTENCE', 'EXPORT', 'SEARCH', 'CALCULATION', 'LAYOUT', 'WORKFLOW', 'OTHER'] as const

export interface StoredModelAdvisory {
  priority: typeof PRIORITIES[number]
  category: typeof CATEGORIES[number]
}

const statusOf = (value: unknown) => typeof value === 'string' ? value.trim().toUpperCase().replaceAll('_', '') : ''
const hasText = (value: unknown) => typeof value === 'string' && value.trim().length > 0

function documentedProof(run: Run, testCase: VerificationCase): boolean {
  if (typeof testCase.id !== 'string' || !CASE_ID.test(testCase.id)) return false
  const evidence = testCase.evidence
  const manifest = run.metadata?.evidence_manifest
  if (!Array.isArray(evidence) || !Array.isArray(manifest)) return false
  const stem = (run.fixture.startsWith('project:') ? 'check-' : '') + testCase.id
  // These manifest entries attest to the files recorded by the server at run
  // time. The UI doesn't claim it has revalidated current artifact bytes.
  const required = [[stem + '.png', 67], [stem + '.observation.json', 1]] as const
  return required.every(([name, minimum]) => {
    if (!evidence.includes(name)) return false
    const rows = manifest.filter(entry => entry?.filename === name)
    return rows.length === 1 && Number.isSafeInteger(rows[0].bytes) && rows[0].bytes >= minimum
      && typeof rows[0].sha256 === 'string' && DIGEST.test(rows[0].sha256)
  })
}

export function assessFailureEvidence(run: Run, testCase: VerificationCase): FailureEvidenceState {
  const runStatus = statusOf(run.status)
  const caseStatus = statusOf(testCase.status)
  if (ACTIVE.has(runStatus) || ACTIVE.has(caseStatus)) return 'pending'
  if (caseStatus === 'PASS' || caseStatus === 'PASSED') return 'none'
  if (['CANCELLED', 'CANCELED'].includes(runStatus)) return 'blocked'
  if (['BLOCKED', 'CANCELLED', 'CANCELED'].includes(caseStatus)) return 'blocked'
  if (caseStatus === 'PARTIAL') return 'partial'

  const triage = run.metadata?.model_triage
  // A failed optional model request can block the overall run without
  // invalidating already-recorded deterministic browser failures.
  const advisoryBlocked = runStatus === 'BLOCKED' && run.model_mode === 'live'
    && statusOf(triage?.status) === 'BLOCKED' && ['FAIL', 'PARTIAL'].includes(statusOf(triage?.functional_status))
  if (runStatus === 'BLOCKED' && !advisoryBlocked) return 'blocked'
  if (caseStatus !== 'FAIL' && caseStatus !== 'FAILED') return 'unverified'
  if (!['FAIL', 'FAILED', 'PARTIAL'].includes(runStatus) && !advisoryBlocked) return 'unverified'
  return hasText(testCase.expected) && hasText(testCase.actual) && documentedProof(run, testCase)
    ? 'confirmed' : 'unverified'
}

// This is a static checklist for the bundled Dispatch Desk acceptance rules,
// not model output, screenshot interpretation or a diagnosis of the application.
const BUNDLED: ReadonlyMap<string, readonly string[]> = new Map([
  ['dashboard_load', [
    '把断言与浏览器观察对照，分别核对页面标题、初始订单行和保存按钮。',
    '如果是初始订单不对，检查订单数据何时加载、列表用的是哪份数据。',
  ]],
  ['save_after_reload', [
    '分别核对提交后和刷新后的同编号订单数，不只看保存成功的提示。',
    '对照保存时的写入和刷新时的读取，核对两步是否使用同一份订单数据。',
  ]],
  ['duplicate_guard', [
    '用同一订单编号提交两次，核对第二次提交后的记录数和反馈是否一致。',
    '检查写入前是否校验编号唯一性，以及重复提交是否仍会新增记录。',
  ]],
  ['search_filter', [
    '用同一查询词重跑，分别核对参与匹配的字段、筛选条件和可见的订单号。',
    '再输入一个无匹配的词，检查列表是否展示空状态，而不是保留上一轮结果。',
  ]],
  ['order_total', [
    '按列表逐项复算「数量 × 单价」，再把合计与页面显示对照。',
    '核对参与计算的数据来源、数值转换和小数保留规则。',
  ]],
  ['export_csv', [
    '核对实际下载文件的文件名、CSV 表头和每一行的数据，不只看下载是否触发。',
    '如果文件无法解析，检查编码和分隔符；如果能解析，核对导出有没有读取当前订单。',
  ]],
  ['mobile_layout', [
    '在同一 390 px 视口下，核对文档宽度以及导出按钮的左右边界。',
    '如果文档或按钮超出视口，检查固定宽度、最小宽度和工具栏能否换行。',
  ]],
])

const IMPORTED = [
  '打开该用例的验收计划和浏览器观察，核对所选项目版本、目标元素、操作顺序与预期。',
  '按原规则重跑同一个版本确认差异，改动后再用同一规则验收；修改规则本身不算修复。',
] as const
const GENERIC = [
  '对照保存的预期、实际观察与证据，按原验收步骤重跑，确认差异是否稳定。',
] as const

export function localFailureChecklist(run: Run, testCase: VerificationCase): readonly string[] {
  if (assessFailureEvidence(run, testCase) !== 'confirmed') return []
  if (run.fixture === 'good' || run.fixture === 'faulty') return BUNDLED.get(testCase.id) ?? GENERIC
  return run.fixture.startsWith('project:') ? IMPORTED : GENERIC
}

export function storedModelAdvisory(run: Run, testCase: VerificationCase): StoredModelAdvisory | undefined {
  const triage = run.metadata?.model_triage
  if ((run.fixture !== 'good' && run.fixture !== 'faulty') || run.model_mode !== 'live'
    || statusOf(triage?.status) !== 'COMPLETE' || !['FAIL', 'PARTIAL'].includes(statusOf(triage?.functional_status))
    || assessFailureEvidence(run, testCase) !== 'confirmed' || !Array.isArray(triage?.issues)) return
  const matches = triage.issues.filter(issue => issue?.case_id === testCase.id)
  if (matches.length !== 1) return
  const issue = matches[0]
  const priority = PRIORITIES.find(value => value === issue.priority)
  const category = CATEGORIES.find(value => value === issue.category)
  if (priority && category) return { priority, category }
}

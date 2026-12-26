import { api } from './api'

export const v2 = '/api/v2'
export const v2Project = (id: string) => v2 + '/projects/' + encodeURIComponent(id)
export const v2Revision = (id: string, revision: string) => v2Project(id) + '/revisions/' + encodeURIComponent(revision)
export const v2Case = (id: string) => v2 + '/cases/' + encodeURIComponent(id)
export const v2Run = (id: string) => v2 + '/runs/' + encodeURIComponent(id)
export const v2Job = (id: string) => v2 + '/analysis/' + encodeURIComponent(id)
export const query = (values: Record<string, string>) => '?' + new URLSearchParams(values).toString()
export const evidenceUrl = (run: string, id: string) => v2Run(run) + '/evidence/' + encodeURIComponent(id)
export const read = <T>(url: string) => api<T>(url)
export const write = <T>(url: string, data: unknown, method = 'POST', timeout = 30000) => api<T>(url, {
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data), signal: AbortSignal.timeout(timeout),
})

export type ProjectMode = 'source' | 'static' | 'service' | 'combined'
export type Service = { base_url: string; path_prefix: string; allowed_methods: string[]; authorized: boolean; backend_trace_authorized?:boolean }
export interface ProjectRevision {
  project_id: string
  revision: string
  parent_revision: string | null
  name: string
  mode: ProjectMode
  created_at: string
  files: { path: string; size: number; sha256: string }[]
  ignored: { path: string; reason: string }[]
  stack: string[]
  entry: string | null
  entry_url?: string
  asset_root?: string
  source_binding: 'verified' | 'unverified' | 'mismatch'
  can_run: boolean
  missing: string[]
  content_digest?: string
  service?: Service | null
  available_modes?: string[]
  artifacts?: string[]
}
export type Target = { test_id: string } | { role: string; name: string }
export interface Step {
  step_id?: string
  action: string
  target?: Target
  value?: unknown
  path?: string
  method?: string
  timeout_ms?: number
}
export interface Assertion {
  assertion_id?: string
  kind: string
  target?: Target
  expected?: unknown
  step_id?: string
  field?: string | (string | number)[]
  timeout_ms?: number
}
export interface CaseDefinition {
  project_id: string
  title: string
  requirement_refs: (string | Record<string, unknown>)[]
  preconditions: string[]
  steps: Step[]
  assertions: Assertion[]
  oracle_source: string | Record<string, unknown> | null
  cleanup?: string
  trace_policy?: unknown
}
export interface CaseVersion extends CaseDefinition {
  case_id: string
  case_version: number
  review_state: 'draft' | 'approved' | 'retired'
  rule_digest: string
  created_at?: string
  reviewed_at?: string
}
export interface Observation {
  run_id: string
  revision: string
  case_id: string
  case_version: number
  step_id?: string
  assertion_id: string
  kind: string
  target?: Target
  expected: unknown
  actual: unknown
  status: string
  evidence_ids: string[]
  trace_refs: unknown[]
  difference?: number
  limitation?: string
  recorded_status?: string
}
export interface Evidence {
  evidence_id: string
  filename: string
  kind: string
  available?: boolean
  bytes?: number
  sha256?: string
  case_id?: string
  assertion_id?: string
}
export interface RunCase {
  case_id: string; case_version: number; title: string; status?: string; rule_digest?: string
  limitation?: string; evidence_ids?: string[]; requirement_refs?: unknown[]
}
export interface RunEvent { seq: number; type: string; ts: string; message: string; status?: string }
export interface Run {
  run_id: string; project_id: string; revision: string; functional_status: string; status: string
  created_at: string; finished_at?: string | null; recorded_status?: string; source_binding?: string
  cases: RunCase[]; observations: Observation[]; evidence: Evidence[]; events: RunEvent[]; planned_cases?: RunCase[]
}
export interface SourceRef {
  ref_id: string; path: string; symbol: string; start_line: number; end_line: number
  snippet_hash: string; revision: string; reason: string; evidence_ids: string[]; case_ids?: string[]
  basis?: string; kind?: string
}
export interface SourceResult {
  run_id: string; revision: string; source_binding: string; source_refs: SourceRef[]
  limitations: string[]; indexed_symbols?: number; coverage_complete?: boolean; candidate_only: boolean
}
export interface SourceDetail extends SourceRef { snippet: string; lines: { line: number; text: string }[] }
export interface ImpactFeature {
  feature_id: string; target_id?: string; name: string; relationship?: string; basis?: string
  case_ids: string[]; path_ref_ids?: string[]; path_ids?: string[]
}
export interface Impact {
  kind: string; source_binding: string; changed_refs: SourceRef[]; related_refs?: SourceRef[]
  edges: { from_ref_id: string; to_ref_id: string; from_symbol: string; to_symbol: string; relation: string; basis: string; path?: string; line?: number }[]
  affected_features: ImpactFeature[]; recommended_case_ids: string[]; recommended_case_versions?: Record<string,number>; unknowns: string[]
  expand_regression: boolean; limitations: string[]
}
export interface Comparison {
  status: string; counts: Record<string, number>
  cases: { case_id: string; title: string; classification: string; reason: string; baseline_status?: string; current_status?: string; baseline_observations: Observation[]; current_observations: Observation[] }[]
}
export interface Auth { sol_enabled?: boolean; sol_agent_enabled?:boolean; project_id: string; authorized: boolean; allowed_fields: string[]; model: string; local_only: boolean }
export type AnalysisTask = 'T1' | 'T2' | 'T3' | 'T4' | 'T5'
export interface AnalysisRequest {
  provider?: "sol" | "local" | "sol_agent"; cloud_consent?: boolean; include_runtime_trace?:boolean
  project_id: string; revision: string; task: AnalysisTask; run_id?: string; case_id?: string
  requirements?: string; rules?: unknown[]; targets?: unknown[]; related_job_id?: string; preview_digest?: string
}
export interface AnalysisPreview { model_input?: unknown; status: string; authorized: boolean; input?: unknown; enabled?:boolean; cloud_consent?:boolean; wire_digest?:string; trace_status?:string; trace_summary?:unknown; input_bytes: number; preview_digest: string; omissions: string[]; limitations: string[]; model: string }
export interface Advice {
  job_id: string; project_id: string; revision: string; task: AnalysisTask; run_id?: string; case_id?: string
  status: string; phase: string; model: string; created_at?: string; calls: number|null; cached: boolean; provider?:string; worker_submission_received?:boolean; model_verified?:boolean; platform_model_calls?:number; duration_ms?: number | null
  facts: { text?: string; evidence_ids: string[] }[]
  hypotheses: { cause: string; evidence_ids: string[]; source_ref_ids: string[]; verify?: string }[]
  suggestions: { source_ref_id: string; evidence_ids: string[]; change: string; before?: string | null; after?: string | null; side_effects: string[]; retest_case_ids: string[] }[]
  rules: unknown[]; conflicts: unknown[]; drafts: CaseDefinition[]; questions: unknown[]; impacts: unknown[]
  limitations: string[]; expand_regression: boolean
}
export const modes: Record<string, string> = { static: '静态页面', source: '仅源码', service: '本地服务', combined: '源码 + 服务' }
export const statusLabel = (value?: string) => ({
  QUEUED: '排队中', RUNNING: '运行中', PASS: '通过', FAIL: '失败', BLOCKED: '受阻', PARTIAL: '部分通过', UNVERIFIED: '未验证', CANCELLED: '已取消', OBSERVED: '已观察',
  DRAFT: '待人工批准', APPROVED: '已批准', RETIRED: '已停用', COMPLETE: '已完成', READY: '可提交', AUTHORIZATION_REQUIRED: '需授权', CONSENT_REQUIRED:'需本次云端同意', CLAIMED:'已被领取', EXPIRED:'已过期', NOT_TESTED:'未测试', UNKNOWN:'未知',
} as Record<string,string>)[(value || '').toUpperCase()] || value || '—'
export const active = (status?: string) => ['QUEUED', 'RUNNING'].includes((status || '').toUpperCase())
export const tone = (status?: string) => active(status) ? 'active' : ['PASS','APPROVED','COMPLETE'].includes((status || '').toUpperCase()) ? 'pass' : status?.toUpperCase() === 'FAIL' ? 'fail' : ['BLOCKED','PARTIAL','UNVERIFIED','DRAFT'].includes((status || '').toUpperCase()) ? 'warn' : 'muted'
export const errorText = (error: unknown) => error instanceof Error ? error.message : '操作未完成，请重试。'
export const formatDate = (value?: string | null) => {
  const date = new Date(value || '')
  return isNaN(date.getTime()) ? '—' : new Intl.DateTimeFormat('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(date)
}
export const short = (id: string) => id.length > 22 ? id.slice(0, 12) + '…' + id.slice(-5) : id
export const showValue = (val: unknown, kind?: string) => {
  if (kind === 'money_cents' && typeof val === 'number') return '¥' + (val/100).toFixed(2) + '（' + val + ' 分）'
  if (typeof val === 'string') return val
  if (val === null || val === undefined) return '—'
  if (typeof val === 'boolean') return val ? '是 / true' : '否 / false'
  return JSON.stringify(val, null, 2)
}
export const targetLabel = (target?: Target) => !target ? '—' : 'test_id' in target ? target.test_id : target.role + ' / ' + target.name
export function parseList(text: string, label: string): unknown[] {
  try {
    const result = JSON.parse(text)
    if (!Array.isArray(result)) throw new Error()
    return result
  } catch { throw new Error(label + ' 必须是有效的 JSON 数组。') }
}

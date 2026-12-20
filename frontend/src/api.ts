export type Fixture = 'good' | 'faulty'
export type ModelMode = 'mock' | 'live'
export interface EvidenceEvent { type: string; message: string; ts: string; seq?: number }
export interface VerificationCase {
  id: string
  title: string
  status: string
  expected?: string
  actual?: string
  evidence?: string[]
}
export interface RequirementRef { case_id: string; requirement_id: string; source: string; start_line: number; end_line: number }
export interface RunMetadata {
  requirement_refs?: RequirementRef[]
  model_triage?: { status?: string; functional_status?: string; calls?: number; input_tokens?: number; output_tokens?: number }
}
export interface Run {
  id: string
  fixture: Fixture
  status: string
  model_mode: ModelMode
  created_at: string
  cases?: VerificationCase[]
  events?: EvidenceEvent[]
  error?: string
  error_message?: string
  metadata?: RunMetadata
}
export interface Health { status?: string; live_configured?: boolean }
export const base = (id: string) => '/api/runs/' + encodeURIComponent(id)
export const artifactHref = (id: string, filename: string) => base(id) + '/artifacts/' + encodeURIComponent(filename)

export async function api<T>(url: string, init?: RequestInit): Promise<T> {
  let res: Response
  try {
    res = await fetch(url, { ...init, signal: init?.signal ?? AbortSignal.timeout(9000), headers: { 'Accept': 'application/json', ...init?.headers } })
  } catch (e) {
    if (e instanceof DOMException && e.name === 'AbortError') throw e
    throw new Error('无法连接验收服务，请确认后端已启动。')
  }
  let value: unknown
  try { value = await res.json() } catch {
    throw new Error(res.ok ? '服务没有返回有效的 JSON。' : '服务未就绪（HTTP ' + res.status + '）。')
  }
  if (!res.ok) {
    const body = value as { detail?: unknown; message?: unknown } | null
    const reason = body?.detail ?? body?.message
    throw new Error(typeof reason === 'string' ? reason : '请求未成功（HTTP ' + res.status + '）。')
  }
  return value as T
}

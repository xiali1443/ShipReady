import type { ProjectCheck } from './api'

export const HTML_MAX_BYTES = 256 * 1024
export const MANIFEST_MAX_BYTES = 128 * 1024
export const MAX_PROJECT_CHECKS = 12
const CASE_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/
const RESERVED = /^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])$/i
const TEST_ID = /^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$/
const FIELDS = {
  visible: ['test_id'],
  text_contains: ['test_id', 'expected'],
  click_then_text: ['test_id', 'action_test_id', 'expected'],
  fill_click_reload_text: ['test_id', 'action_test_id', 'input_test_id', 'value', 'expected'],
  no_overflow: [],
} as const
export const CHECK_NAMES: Record<string, string> = {
  visible: '元素可见',
  text_contains: '文本校验',
  click_then_text: '点击后校验',
  fill_click_reload_text: '提交并刷新后校验',
  no_overflow: '手机宽度检查',
}
type CheckType = keyof typeof FIELDS
type UnknownObject = Record<string, unknown>
const object = (v: unknown): v is UnknownObject => typeof v === 'object' && v !== null && !Array.isArray(v)
const codeLength = (s: string) => [...s].length
const requiredText = (value: unknown, size: number): value is string =>
  typeof value === 'string' && value.trim().length > 0 && codeLength(value) <= size

export async function readLocalText(file: File, max: number, label: string) {
  if (file.size === 0) throw new Error(label + '是空文件。')
  if (file.size > max) throw new Error(label + '不能超过 ' + max / 1024 + ' KiB。')
  let source: string
  try {
    source = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer())
  } catch {
    throw new Error('无法读取' + label + '，请确认文件使用 UTF-8 编码。')
  }
  if (source.includes(String.fromCodePoint(0))) throw new Error(label + '包含空字符，不是可导入的文本。')
  return source
}

export function parseManifest(text: string): ProjectCheck[] {
  let value: unknown
  try { value = JSON.parse(text) } catch { throw new Error('清单不是有效的 JSON。请检查括号、引号和逗号。') }
  const items: unknown = Array.isArray(value) ? value : object(value) && Object.keys(value).length === 1 ? value.checks : null
  if (!Array.isArray(items) || !items.length || items.length > MAX_PROJECT_CHECKS) {
    throw new Error('清单需要包含 1–' + MAX_PROJECT_CHECKS + ' 项验收检查，格式为数组或只含 checks 数组的对象。')
  }
  const ids = new Set<string>()
  return items.map((item: unknown, idx) => {
    const at = '第 ' + (idx + 1) + ' 项'
    if (!object(item)) throw new Error(at + '必须是对象。')
    const { id, title, type } = item
    if (typeof id !== 'string' || !CASE_ID.test(id) || RESERVED.test(id)) throw new Error(at + '的 id 无效，仅允许数字、英文字母及 _ -，最长 64 字符，且不能是系统设备名。')
    if (ids.has(id.toLowerCase())) throw new Error(at + '的 id 重复：' + id)
    ids.add(id.toLowerCase())
    if (!requiredText(title, 160)) throw new Error(at + '的 title 不能为空，最多 160 字符。')
    if (typeof type !== 'string' || !Object.hasOwn(FIELDS, type)) throw new Error(at + '的 type 不受支持。')
    const required = FIELDS[type as CheckType]
    const allowed = new Set<string>(['id', 'title', 'type', ...required])
    const extra = Object.keys(item).find(key => !allowed.has(key))
    if (extra !== undefined) throw new Error(at + '包含不适用的字段：' + extra)
    for (const field of required) {
      const candidate = item[field]
      if (field === 'value') {
        if (typeof candidate !== 'string' || codeLength(candidate) > 400)
          throw new Error(at + '的 value 必须是最多 400 字符的字符串。')
      } else if (field === 'expected') {
        if (!requiredText(candidate, 400)) throw new Error(at + '的 expected 需为 1–400 字符的文本。')
      } else if (typeof candidate !== 'string' || !TEST_ID.test(candidate)) {
        throw new Error(at + '的 ' + field + ' 必须是有效的 data-testid。')
      }
    }
    return { ...item, id, title: title.trim(), type } as ProjectCheck
  })
}

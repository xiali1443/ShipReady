// Run from any directory with: node --test frontend/qa/failure_analysis.test.mjs
// Uses the checkout's installed TypeScript compiler; no live service or model.
import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { fileURLToPath, pathToFileURL } from 'node:url'

const frontend = fileURLToPath(new URL('../', import.meta.url))
const temp = mkdtempSync(join(tmpdir(), 'shipready-failure-analysis-'))
let analysis
try {
  execFileSync(process.execPath, [
    'node_modules/typescript/bin/tsc', '--target', 'ES2022', '--module', 'ES2022',
    '--moduleResolution', 'Bundler', '--strict', '--skipLibCheck', '--outDir', temp,
    'src/failureAnalysis.ts',
  ], { cwd: frontend, stdio: 'inherit' })
  writeFileSync(join(temp, 'package.json'), '{"type":"module"}')
  analysis = await import(pathToFileURL(join(temp, 'failureAnalysis.js')))
} finally {
  rmSync(temp, { recursive: true, force: true })
}
const { assessFailureEvidence, localFailureChecklist, storedModelAdvisory } = analysis

function sample(id = 'save_after_reload', fixture = 'faulty') {
  const stem = (fixture.startsWith('project:') ? 'check-' : '') + id
  const evidence = [stem + '.png', stem + '.observation.json']
  const observation = {
    id, title: id, status: 'FAIL', evidence,
    expected: 'synthetic-saved-expectation', actual: 'synthetic-saved-observation',
  }
  const run = {
    id: 'fixture-run', fixture, status: 'FAIL', model_mode: 'mock', created_at: '2026-12-20T20:00:00Z',
    cases: [observation],
    metadata: { evidence_manifest: evidence.map(filename => ({ filename, bytes: 120, sha256: 'a'.repeat(64) })) },
  }
  return { run, observation }
}

test('each bundled case has a distinct checklist, never a reformatted observation', () => {
  for (const [id, term] of Object.entries({
    dashboard_load: '初始订单', save_after_reload: '刷新', duplicate_guard: '两次',
    search_filter: '查询词', order_total: '单价', export_csv: 'CSV', mobile_layout: '390 px',
  })) {
    const { run, observation } = sample(id)
    const suggestions = localFailureChecklist(run, observation).join(' ')
    assert.equal(assessFailureEvidence(run, observation), 'confirmed', id)
    assert.ok(suggestions.includes(term), id)
    assert.ok(!suggestions.includes(observation.expected) && !suggestions.includes(observation.actual), id)
  }
})

test('partial, blocked, pending, or unsupported evidence does not get a checklist', () => {
  for (const [caseStatus, runStatus, state] of [
    ['PARTIAL', 'PARTIAL', 'partial'], ['BLOCKED', 'BLOCKED', 'blocked'],
    ['UNVERIFIED', 'FAIL', 'unverified'], ['FAIL', 'CANCELLED', 'blocked'],
    ['FAIL', 'RUNNING', 'pending'], ['FAIL', 'PASS', 'unverified'], ['PASS', 'PASS', 'none'],
  ]) {
    const { run, observation } = sample()
    observation.status = caseStatus
    run.status = runStatus
    assert.equal(assessFailureEvidence(run, observation), state)
    assert.deepEqual(localFailureChecklist(run, observation), [])
  }
})

test('a FAIL must have attested case-specific screenshot and observation metadata', () => {
  for (const invalidate of [
    (run, observation) => observation.evidence.pop(),
    (run) => run.metadata.evidence_manifest[0].filename = 'unrelated.png',
    (run) => run.metadata.evidence_manifest.push(run.metadata.evidence_manifest[1]),
    (run) => run.metadata.evidence_manifest[1].sha256 = 'not-a-digest',
    (run) => run.metadata.evidence_manifest[0].bytes = 20,
    (run, observation) => observation.actual = '   ',
  ]) {
    const { run, observation } = sample()
    invalidate(run, observation)
    assert.equal(assessFailureEvidence(run, observation), 'unverified')
    assert.deepEqual(localFailureChecklist(run, observation), [])
  }
})

test('same case ID in imported project cannot trigger a bundled-case hypothesis', () => {
  const { run, observation } = sample('save_after_reload', 'project:' + 'b'.repeat(32))
  assert.equal(assessFailureEvidence(run, observation), 'confirmed')
  assert.match(localFailureChecklist(run, observation).join(' '), /验收计划/)
  assert.doesNotMatch(localFailureChecklist(run, observation).join(' '), /订单/)
})

test('blocked Live advisory retains independently attested browser failure', () => {
  const { run, observation } = sample()
  run.status = 'BLOCKED'
  run.model_mode = 'live'
  run.metadata.model_triage = { status: 'BLOCKED', functional_status: 'FAIL' }
  assert.equal(assessFailureEvidence(run, observation), 'confirmed')
  assert.equal(storedModelAdvisory(run, observation), undefined)
  run.metadata.model_triage.functional_status = 'UNVERIFIED'
  assert.equal(assessFailureEvidence(run, observation), 'blocked')
})

test('only a valid, uniquely matched saved Live label is used', () => {
  const { run, observation } = sample()
  const known = { case_id: observation.id, priority: 'HIGH', category: 'PERSISTENCE' }
  run.metadata.model_triage = { status: 'COMPLETE', functional_status: 'FAIL', issues: [known] }
  assert.equal(storedModelAdvisory(run, observation), undefined)
  run.model_mode = 'live'
  assert.deepEqual(storedModelAdvisory(run, observation), { priority: 'HIGH', category: 'PERSISTENCE' })
  run.metadata.model_triage.issues.push({ ...known, priority: 'LOW' })
  assert.equal(storedModelAdvisory(run, observation), undefined)
  run.metadata.model_triage.issues = [{ ...known, category: 'unverified model text' }]
  assert.equal(storedModelAdvisory(run, observation), undefined)
  run.metadata.model_triage.issues = [{ ...known, case_id: 'a_different_case' }]
  assert.equal(storedModelAdvisory(run, observation), undefined)
})

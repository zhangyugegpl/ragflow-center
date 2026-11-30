import test from 'node:test'
import assert from 'node:assert/strict'
import { cronForPreset, validateCron, parseParameters, validateWorkflow, runInput, fileSelectionIssue } from '../src/workflow.mjs'

const sqlWorkflow = () => ({
  name: '增量入库', instance_id: 'ragflow-a', steps: ['download', 'upload', 'map', 'metadata', 'parse_ready'],
  source: { type: 'sql', connection_id: 'pg-a', sql: 'SELECT id, name, url, changed FROM docs', parameters: {}, mapping: { business_key: 'id', file_name: 'name', file_url: 'url', updated_at: 'changed', metadata: { 标题: 'name' } }, start_at: '2026-01-01T00:00:00.123456+08:00', timezone: 'Asia/Shanghai' },
  folder: { mode: 'existing', folder_id: 'folder-a' }, dataset_ids: ['kb-a'], schedule: { enabled: false, cron: '0 2 * * *', timezone: 'Asia/Shanghai' },
})

test('stage retries accept legacy omission and integer zero through five only', () => {
  for (const stage_retry_limit of [0, 2, 5]) assert.deepEqual(validateWorkflow({ ...sqlWorkflow(), stage_retry_limit }), [])
  assert.deepEqual(validateWorkflow(sqlWorkflow()), [])
  for (const stage_retry_limit of [-1, 6, true, '2', 1.5, null, NaN]) {
    assert.ok(validateWorkflow({ ...sqlWorkflow(), stage_retry_limit }).some(issue => issue.field === 'stage_retry_limit'))
  }
})

test('fixed workflow order and SQL prerequisites are enforced', () => {
  assert.deepEqual(validateWorkflow(sqlWorkflow()), [])
  const value = sqlWorkflow()
  value.steps = ['map', 'download']
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'steps'))
  value.steps = ['download', 'map']
  assert.ok(validateWorkflow(value).some(issue => issue.message.includes('上传')))
  value.steps = ['download', 'download']
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'steps'))
})

test('automatic SQL time parameters replace the separate legacy start without changing precision', () => {
  const value = sqlWorkflow()
  delete value.source.start_at
  value.source.time_parameter = 'last_run_time'
  value.source.parameters = { last_run_time: '2026-01-01 00:00:00.123456789+08:00', tenant: 'government' }
  assert.deepEqual(validateWorkflow(value), [])
  assert.equal(value.source.parameters.last_run_time, '2026-01-01 00:00:00.123456789+08:00')
  delete value.source.time_parameter
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'source.start_at'))
})

test('automatic SQL time parameters require a legal name and an explicit date-time initial value', () => {
  const value = sqlWorkflow()
  value.source.parameters = { last_run_time: '2026-01-01T00:00:00+08:00' }
  for (const name of ['', 'last-run-time', '1time']) {
    value.source.time_parameter = name
    assert.ok(validateWorkflow(value).some(issue => issue.field === 'source.time_parameter'), name)
  }
  value.source.time_parameter = 'last_run_time'
  for (const initial of [undefined, null, false, 'now', '2026-01-01', '2026-13-01T00:00:00', '2026-01-01T24:00:00']) {
    value.source.parameters.last_run_time = initial
    assert.ok(validateWorkflow(value).some(issue => issue.field === 'source.parameters'), String(initial))
  }
})

test('SQL download mappings require only the file name and URL, with legacy time required only for a mapped time column', () => {
  const value = sqlWorkflow()
  value.source.mapping = { file_name: 'filename', file_url: 'url', business_key: '', updated_at: '', metadata: { 标题: 'title' } }
  delete value.source.start_at
  assert.deepEqual(validateWorkflow(value), [])
  value.source.time_parameter = 'last_run_time'
  value.source.parameters = { last_run_time: '2026-01-01T00:00:00+08:00' }
  assert.deepEqual(validateWorkflow(value), [])
  delete value.source.mapping.file_name
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'source.mapping'))
  value.source.mapping.file_name = 'filename'
  delete value.source.mapping.file_url
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'source.mapping'))
  value.source.mapping.file_url = 'url'
  value.source.mapping.updated_at = 'updated_at'
  delete value.source.time_parameter
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'source.start_at'))
})

test('manual local folder upload can be empty while Cron needs saved files', () => {
  const value = { ...sqlWorkflow(), steps: ['upload', 'map'], source: { type: 'local_files', file_ids: [] } }
  assert.deepEqual(validateWorkflow(value), [])
  value.schedule.enabled = true
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'schedule'))
  value.source.file_ids = ['local-a']
  assert.deepEqual(validateWorkflow(value), [])
})

test('separate mapping accepts uploaded local files but requires explicit input', () => {
  const value = { ...sqlWorkflow(), steps: ['map'], source: { type: 'local_files', file_ids: [] } }
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'source.file_ids'))
  value.source.file_ids = ['local-a']
  assert.deepEqual(validateWorkflow(value), [])
})

test('remote workflows require mapping before readiness and a saved selection for Cron', () => {
  const value = { ...sqlWorkflow(), steps: ['map', 'parse_ready'], source: { type: 'ragflow_files', folder_id: 'folder-a', selection: 'selected', remote_file_ids: ['remote-a'] } }
  assert.deepEqual(validateWorkflow(value), [])
  value.steps = ['metadata']
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'steps'))
  value.steps = ['parse_ready']
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'steps'))
  value.steps = ['map']
  value.source.remote_file_ids = []
  value.schedule.enabled = true
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'schedule'))
})

test('file selection excludes unknown associations, remapping, and missing prerequisites', () => {
  const workflow = { instance_id: 'ragflow-a', steps: ['map'] }
  assert.equal(fileSelectionIssue({ association_verified: true, associations: [] }, workflow, 'remote'), '')
  assert.ok(fileSelectionIssue({ association_verified: false, associations: [] }, workflow, 'remote'))
  assert.ok(fileSelectionIssue({ association_verified: true, associations: [{ document_id: 'old' }] }, workflow, 'remote'))
  const file = { receive_status: 'RECEIVED', instance_id: 'ragflow-a', remote_file_id: 'remote-a', documents: [] }
  assert.equal(fileSelectionIssue(file, workflow, 'local'), '')
  assert.ok(fileSelectionIssue({ ...file, receive_status: 'RECEIVING' }, workflow, 'local'))
  assert.ok(fileSelectionIssue({ ...file, instance_id: 'ragflow-b' }, workflow, 'local'))
  assert.ok(fileSelectionIssue({ ...file, remote_file_id: null }, workflow, 'local'))
  assert.ok(fileSelectionIssue(file, { ...workflow, steps: ['metadata'] }, 'local'))
  assert.equal(fileSelectionIssue({ ...file, instance_id: 'ragflow-b' }, { ...workflow, steps: ['upload', 'map'] }, 'local'), '')
})

test('metadata sources require locators and metadata mappings; CSV cannot use Cron', () => {
  const value = { ...sqlWorkflow(), steps: ['metadata', 'parse_ready'], source: { type: 'metadata_csv', mapping: { locator: { file_name: 'name' }, metadata: { 标题: 'title' } } } }
  assert.deepEqual(validateWorkflow(value), [])
  value.source.mapping.locator = { dataset_id: 'kb' }
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'source.mapping'))
  value.source.mapping.locator = { document_id: 'id' }
  value.schedule.enabled = true
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'schedule'))
})

test('standalone parse readiness requires dataset scope', () => {
  const value = { ...sqlWorkflow(), steps: ['parse_ready'], source: { type: 'datasets' } }
  assert.deepEqual(validateWorkflow(value), [])
  value.dataset_ids = []
  assert.ok(validateWorkflow(value).some(issue => issue.field === 'dataset_ids'))
})

test('daily weekly monthly presets and valid five-field Cron', () => {
  assert.equal(cronForPreset('daily', '02:00'), '0 2 * * *')
  assert.equal(cronForPreset('weekly', '02:15', 1), '15 2 * * 1')
  assert.equal(cronForPreset('monthly', '18:30', 1), '30 18 1 * *')
  for (const cron of ['0 2 * * *', '*/10 0-23 * * 0,1', '0 2 31 * *', '0 2 * JAN MON']) assert.equal(validateCron(cron), '')
  for (const cron of ['0 2 * *', '60 2 * * *', '0 24 * * *', '*/0 2 * * *', '0 2 0 * *', '0 2 * * 8']) assert.ok(validateCron(cron))
})

test('binding parameters accept scalar/null and reject fragments in nested structures', () => {
  assert.deepEqual(parseParameters('{"after":"2026-01-01", "n":0,"active":false,"missing":null}'), { after: '2026-01-01', n: 0, active: false, missing: null })
  assert.throws(() => parseParameters('[]'))
  assert.throws(() => parseParameters('{"data": {"nested":1}}'))
})

test('SQL backfill and opaque file IDs are sent without Date conversion', () => {
  const exact = '2026-01-01 00:00:00.123456789+08:00'
  assert.deepEqual(runInput('sql', { start_at_override: exact }), { start_at_override: exact })
  assert.deepEqual(runInput('local_files', { file_ids: ['0001'] }), { file_ids: ['0001'] })
  assert.deepEqual(runInput('ragflow_files', { remote_file_ids: ['0002'] }), { remote_file_ids: ['0002'] })
  assert.deepEqual(runInput('datasets', {}), {})
})

import test from 'node:test';
import assert from 'node:assert/strict';
import { createDemoApi } from '../src/demo.js';

async function signedIn() {
  const request = createDemoApi();
  const session = await request('/auth/login', { method: 'POST', body: { username: 'demo', password: 'demo123456' } });
  return (path, options = {}) => request(path, { csrfToken: session.csrf_token, ...options });
}
const write = body => ({ method: 'POST', body, idempotencyKey: crypto.randomUUID() });
async function finish(api, id) { await api(`/runs/${id}`); return api(`/runs/${id}`); }
async function automaticWorkflow(api, changes = {}) {
  const original = await api('/workflows/wf_policy');
  const { id, cursor, identity_locked, updated_at, next_due_at, ...config } = original;
  const source = { ...config.source, time_parameter: 'last_run_time', parameters: { last_run_time: '2026-01-01T00:00:00.123456789+08:00', tenant: 'fixed' }, ...changes };
  delete source.start_at;
  return api('/workflows', write({ ...config, name: '任务开始时间增量', source, schedule: { ...config.schedule, enabled: false } }));
}

test('demo download operations expose source primary keys and leave other operations empty', async () => {
  const api = await signedIn();
  const operations = (await api('/runs/run_policy_01/operations')).items;
  const download = operations.find(op => op.step === 'download' && op.file_id === 'file_policy_01');
  assert.deepEqual(download.source_identity, { kind: 'primary_key', value: '9007199254740993' });
  assert.ok(operations.filter(op => op.step !== 'download').every(op => op.source_identity === null));

  const workflow = await automaticWorkflow(api);
  const accepted = await api(`/workflows/${workflow.id}/runs`, write({}));
  await finish(api, accepted.run_id);
  const created = (await api(`/runs/${accepted.run_id}/operations`)).items.find(op => op.step === 'download');
  assert.deepEqual(created.source_identity, { kind: 'primary_key', value: '9007199254741999' });
});

test('demo URL-only download operations expose the source URL instead of the synthetic business key', async () => {
  const api = await signedIn();
  const workflow = await automaticWorkflow(api, { mapping: { file_name: 'filename', file_url: 'url', metadata: { 标题: 'title' } } });
  const accepted = await api(`/workflows/${workflow.id}/runs`, write({}));
  await finish(api, accepted.run_id);
  const download = (await api(`/runs/${accepted.run_id}/operations`)).items.find(op => op.step === 'download');
  assert.deepEqual(download.source_identity, { kind: 'url', value: 'https://files.internal.example/docs/new.pdf' });
  const files = (await api('/files', { query: { workflow_id: workflow.id } })).items;
  assert.match(files[0].business_key, /^url_[a-f0-9]{64}$/);
  await api(`/workflows/${workflow.id}`, { method: 'PATCH', body: { name: '变更后的工作流', source: { ...workflow.source, mapping: { ...workflow.source.mapping, file_name: 'other_filename' } } } });
  const repeated = (await api(`/runs/${accepted.run_id}/operations`)).items.find(op => op.id === download.id);
  assert.deepEqual(repeated.source_identity, { kind: 'url', value: 'https://files.internal.example/docs/new.pdf' });
});

test('demo failed source scan and its retry never have a file source identity', async () => {
  const api = await signedIn();
  const connection = await api('/connections', write({ name: '源扫描失败', type: 'postgresql', config: { host: 'db.example', port: 5432, database: 'docs', username: 'reader' }, secrets: { password: 'invalid-password' } }));
  const workflow = await automaticWorkflow(api, { connection_id: connection.id });
  const accepted = await api(`/workflows/${workflow.id}/runs`, write({}));
  await finish(api, accepted.run_id);
  const scan = (await api(`/runs/${accepted.run_id}/operations`)).items.find(op => op.input_data?.source_scan);
  assert.equal(scan.source_identity, null);
  await api(`/runs/${accepted.run_id}/retry`, write({ operation_ids: [scan.id] }));
  await finish(api, accepted.run_id);
  const attempts = (await api(`/runs/${accepted.run_id}/operations`, { query: { include_history: true } })).items;
  assert.equal(attempts.length, 2);
  assert.ok(attempts.every(op => op.source_identity === null));
});

test('demo stage retry defaults and explicit recovery overrides match frozen API contracts', async () => {
  const api = await signedIn();
  const legacy = await api('/workflows/wf_policy');
  assert.equal(legacy.stage_retry_limit, 0);
  const { id, cursor, identity_locked, updated_at, next_due_at, stage_retry_limit, ...config } = legacy;
  const created = await api('/workflows', write({ ...config, name: 'retry config' }));
  assert.equal(created.stage_retry_limit, 2);
  const before = await api('/runs/run_policy_01');
  const failed = (await api('/runs/run_policy_01/operations')).items.find(op => op.status === 'FAILED');
  await api('/runs/run_policy_01/retry', write({ operation_ids: [failed.id], stage_retry_limit: 5 }));
  const after = await finish(api, 'run_policy_01');
  assert.equal(after.input_snapshot.stage_retry_limit, 5);
  assert.deepEqual(after.config_snapshot, before.config_snapshot);
  assert.equal((await api('/workflows/wf_policy')).stage_retry_limit, 0);
  assert.equal(after.operation_counts.FAILED, 0);
  assert.equal((await api('/runs/run_policy_01/operations')).items.some(op => op.id === failed.id), false);
  assert.equal((await api('/runs/run_policy_01/operations', { query: { include_history: true } })).items.some(op => op.id === failed.id), true);
});

test('demo rejects malformed recovery limits before changing the original run', async () => {
  for (const stage_retry_limit of [-1, 6, true, '2', 1.5, null]) {
    const api = await signedIn();
    const selected = (await api('/runs/run_policy_01/operations')).items.find(op => op.status === 'FAILED');
    await assert.rejects(api('/runs/run_policy_01/retry', write({ operation_ids: [selected.id], stage_retry_limit })), /阶段.*重试/);
    assert.equal((await api('/runs/run_policy_01')).status, 'PARTIAL_FAILED');
  }
});

test('demo freezes automatic SQL windows and advances only successful normal runs to their start time', async () => {
  const api = await signedIn();
  const workflow = await automaticWorkflow(api);
  const accepted = await api(`/workflows/${workflow.id}/runs`, write({}));
  const running = await api(`/runs/${accepted.run_id}`);
  assert.equal(running.status, 'RUNNING');
  assert.deepEqual(running.incremental_window, { start_at: '2026-01-01T00:00:00.123456789+08:00', end_at: running.started_at, parameter: 'last_run_time' });
  assert.equal((await api(`/workflows/${workflow.id}`)).cursor, null);
  const finished = await api(`/runs/${accepted.run_id}`);
  assert.equal(finished.status, 'SUCCEEDED');
  assert.deepEqual(finished.incremental_window, running.incremental_window);
  assert.deepEqual((await api(`/workflows/${workflow.id}`)).cursor, { last_run_at: running.started_at });
  await api(`/workflows/${workflow.id}`, { method: 'PATCH', body: { source: { ...workflow.source, parameters: { last_run_time: '2025-01-01T00:00:00+08:00', tenant: 'fixed' } } } });
  const next = await api(`/workflows/${workflow.id}/runs`, write({}));
  assert.equal((await api(`/runs/${next.run_id}`)).incremental_window.start_at, running.started_at);
  await api(`/runs/${next.run_id}`);
  const cursor = (await api(`/workflows/${workflow.id}`)).cursor;
  const backfill = await api(`/workflows/${workflow.id}/runs`, write({ start_at_override: '2025-05-01T00:00:00.987654321+08:00' }));
  const backfillRun = await finish(api, backfill.run_id);
  assert.equal(backfillRun.incremental_window.start_at, '2025-05-01T00:00:00.987654321+08:00');
  assert.deepEqual((await api(`/workflows/${workflow.id}`)).cursor, cursor);
});

test('demo backfill without an offset uses Shanghai independently of the host and preserves fractional precision', async t => {
  const previousTimezone = process.env.TZ;
  process.env.TZ = 'America/New_York';
  t.after(() => { if (previousTimezone === undefined) delete process.env.TZ; else process.env.TZ = previousTimezone; });
  const api = await signedIn();
  const workflow = await automaticWorkflow(api);
  const normal = await api(`/workflows/${workflow.id}/runs`, write({}));
  await finish(api, normal.run_id);
  const cursor = (await api(`/workflows/${workflow.id}`)).cursor;
  for (const [input, expected] of [
    ['2026-10-01 00:00:00', '2026-10-01 00:00:00+08:00'],
    ['2026-10-01T00:00:00.123456789', '2026-10-01T00:00:00.123456789+08:00'],
    ['2026-10-01 00:00:00.123456789+08:00', '2026-10-01 00:00:00.123456789+08:00'],
    ['2026-10-01T00:00:00.987654321Z', '2026-10-01T00:00:00.987654321Z'],
    ['2026-10-01T00:00:00.123456-04:00', '2026-10-01T00:00:00.123456-04:00'],
  ]) {
    const accepted = await api(`/workflows/${workflow.id}/runs`, write({ start_at_override: input }));
    const run = await finish(api, accepted.run_id);
    assert.equal(run.status, 'SUCCEEDED');
    assert.equal(run.input_snapshot.start_at_override, input);
    assert.equal(run.incremental_window.start_at, expected);
    assert.deepEqual((await api(`/workflows/${workflow.id}`)).cursor, cursor);
  }
  assert.equal((await api(`/workflows/${workflow.id}`)).source.timezone, 'Asia/Shanghai');
  for (const [timezone, expected] of [['UTC', '2026-10-01 00:00:00.123456789Z'], ['Europe/Paris', '2026-10-01 00:00:00.123456789']]) {
    const configured = await automaticWorkflow(api, { timezone });
    const accepted = await api(`/workflows/${configured.id}/runs`, write({ start_at_override: '2026-10-01 00:00:00.123456789' }));
    assert.equal((await finish(api, accepted.run_id)).incremental_window.start_at, expected);
    assert.equal((await api(`/workflows/${configured.id}`)).source.timezone, timezone);
  }
});

test('demo keeps failed source scan windows fixed during recovery and protects their incremental identity', async () => {
  const api = await signedIn();
  const connection = await api('/connections', write({ name: '失效源库', type: 'postgresql', config: { host: 'db.example', port: 5432, database: 'docs', username: 'reader' }, secrets: { password: 'invalid-password' } }));
  const workflow = await automaticWorkflow(api, { connection_id: connection.id });
  const accepted = await api(`/workflows/${workflow.id}/runs`, write({}));
  const failed = await finish(api, accepted.run_id);
  assert.equal(failed.status, 'FAILED');
  assert.equal((await api(`/workflows/${workflow.id}`)).cursor, null);
  const operations = (await api(`/runs/${accepted.run_id}/operations`)).items;
  const scan = operations.find(item => item.input_data?.source_scan);
  assert.deepEqual(scan.allowed_actions, ['retry']);
  await api(`/connections/${connection.id}`, { method: 'PATCH', body: { secrets: { password: 'valid-password' } } });
  await api(`/runs/${accepted.run_id}/retry`, write({ operation_ids: [scan.id] }));
  const recovered = await finish(api, accepted.run_id);
  assert.equal(recovered.status, 'SUCCEEDED');
  assert.deepEqual(recovered.incremental_window, failed.incremental_window);
  assert.deepEqual((await api(`/workflows/${workflow.id}`)).cursor, { last_run_at: failed.started_at });
  for (const source of [{ ...workflow.source, time_parameter: 'after' }, { ...workflow.source, timezone: 'UTC' }, { ...workflow.source, mapping: { ...workflow.source.mapping, updated_at: 'another_column' } }]) {
    await assert.rejects(api(`/workflows/${workflow.id}`, { method: 'PATCH', body: { source } }), error => error.code === 'WORKFLOW_IDENTITY_LOCKED');
  }
});

test('demo retains legacy SQL cursors and refuses silently switching a workflow with prior runs', async () => {
  const api = await signedIn();
  const original = await api('/workflows/wf_policy');
  await assert.rejects(api('/workflows/wf_policy', { method: 'PATCH', body: { source: { ...original.source, time_parameter: 'last_run_time', parameters: { last_run_time: '2026-01-01T00:00:00+08:00' } } } }), error => error.code === 'WORKFLOW_IDENTITY_LOCKED');
  const { id, cursor, identity_locked, updated_at, next_due_at, ...config } = original;
  const workflow = await api('/workflows', write({ ...config, name: '旧联合游标' }));
  const accepted = await api(`/workflows/${workflow.id}/runs`, write({}));
  const run = await finish(api, accepted.run_id);
  assert.equal(run.incremental_window ?? null, null);
  assert.equal((await api(`/workflows/${workflow.id}`)).source.start_at, original.source.start_at);
  assert.equal((await api(`/workflows/${workflow.id}`)).cursor?.last_run_at, undefined);
});

test('recovering an older automatic SQL run does not move a newer successful watermark backwards', async () => {
  const api = await signedIn();
  const connection = await api('/connections', write({ name: '恢复源库', type: 'postgresql', config: { host: 'db.example', port: 5432, database: 'docs', username: 'reader' }, secrets: { password: 'invalid-password' } }));
  const workflow = await automaticWorkflow(api, { connection_id: connection.id });
  const first = await api(`/workflows/${workflow.id}/runs`, write({}));
  const failed = await finish(api, first.run_id);
  await api(`/connections/${connection.id}`, { method: 'PATCH', body: { secrets: { password: 'valid-password' } } });
  await new Promise(resolve => setTimeout(resolve, 5));
  const second = await api(`/workflows/${workflow.id}/runs`, write({}));
  const completed = await finish(api, second.run_id);
  assert.ok(completed.started_at > failed.started_at);
  const scan = (await api(`/runs/${first.run_id}/operations`)).items.find(item => item.input_data?.source_scan);
  await api(`/runs/${first.run_id}/retry`, write({ operation_ids: [scan.id] }));
  assert.equal((await finish(api, first.run_id)).status, 'SUCCEEDED');
  assert.deepEqual((await api(`/workflows/${workflow.id}`)).cursor, { last_run_at: completed.started_at });
});

test('demo optional SQL identity mappings accept URL-only downloads and preserve time parameter semantics', async () => {
  const api = await signedIn();
  const workflow = await automaticWorkflow(api, { mapping: { file_name: 'filename', file_url: 'url', metadata: { 标题: 'title' } } });
  const preview = await api('/sql/preview', write({ ...workflow.source, purpose: 'download' }));
  assert.equal(preview.mapping_valid, true);
  assert.deepEqual(preview.issues, []);
  const first = await api(`/workflows/${workflow.id}/runs`, write({}));
  const run = await finish(api, first.run_id);
  assert.equal(run.incremental_window.upper_bound_applied, false);
  const files = (await api('/files', { query: { workflow_id: workflow.id } })).items;
  assert.equal(files.length, 1);
  assert.match(files[0].business_key, /^url_[a-f0-9]{64}$/);
  await api(`/workflows/${workflow.id}`, { method: 'PATCH', body: { source: { ...workflow.source, mapping: { ...workflow.source.mapping, file_name: 'other_filename' } } } });
  await assert.rejects(api(`/workflows/${workflow.id}`, { method: 'PATCH', body: { source: { ...workflow.source, mapping: { ...workflow.source.mapping, file_url: 'another_url' } } } }), error => error.code === 'WORKFLOW_IDENTITY_LOCKED');
  const repeated = await api(`/workflows/${workflow.id}/runs`, write({}));
  await finish(api, repeated.run_id);
  assert.equal((await api('/files', { query: { workflow_id: workflow.id } })).items.length, 1);
});

test('demo legacy SQL without a time column runs a full query and refuses a misleading backfill override', async () => {
  const api = await signedIn();
  const original = await api('/workflows/wf_policy');
  const { id, cursor, identity_locked, updated_at, next_due_at, ...config } = original;
  const source = { ...config.source, mapping: { file_name: 'filename', file_url: 'url', metadata: { 标题: 'title' } } };
  delete source.start_at;
  const workflow = await api('/workflows', write({ ...config, name: '全量去重', source }));
  await assert.rejects(api(`/workflows/${workflow.id}/runs`, write({ start_at_override: '2026-01-01T00:00:00+08:00' })), error => error.status === 422);
  const accepted = await api(`/workflows/${workflow.id}/runs`, write({}));
  assert.equal((await finish(api, accepted.run_id)).incremental_window ?? null, null);
});

test('demo deleting a workflow hides its configuration but retains successful runs and files', async () => {
  const api = await signedIn();
  const workflow = await automaticWorkflow(api);
  const accepted = await api(`/workflows/${workflow.id}/runs`, write({}));
  await assert.rejects(api(`/workflows/${workflow.id}`, { method: 'DELETE' }), error => error.status === 409 && error.code === 'WORKFLOW_BUSY');
  await finish(api, accepted.run_id);
  const beforeFiles = (await api('/files', { query: { workflow_id: workflow.id } })).items;
  assert.deepEqual(await api(`/workflows/${workflow.id}`, { method: 'DELETE' }), { id: workflow.id, deleted: true });
  assert.equal((await api('/workflows')).items.some(item => item.id === workflow.id), false);
  await assert.rejects(api(`/workflows/${workflow.id}`), error => error.status === 404);
  await assert.rejects(api(`/workflows/${workflow.id}/runs`, write({})), error => error.status === 404);
  assert.equal((await api(`/runs/${accepted.run_id}`)).status, 'SUCCEEDED');
  assert.deepEqual((await api('/files', { query: { workflow_id: workflow.id } })).items, beforeFiles);
  await assert.rejects(api('/workflows/wf_policy', { method: 'DELETE' }), error => error.status === 409);
});

test('demo deleting a parse policy preserves accepted parses and history after a completed round', async () => {
  const api = await signedIn();
  await api('/connections/conn_ragflow_b/parse-policy', { method: 'PUT', body: { dataset_ids: ['kb_archive'], enabled: true, interval_minutes: 30, running_threshold: 20, round_limit: 1 } });
  const accepted = await api('/connections/conn_ragflow_b/parse-policy/run', write());
  await assert.rejects(api('/connections/conn_ragflow_b/parse-policy', { method: 'DELETE' }), error => error.status === 409 && error.code === 'PARSE_POLICY_BUSY');
  await finish(api, accepted.run_id);
  assert.equal((await api(`/runs/${accepted.run_id}/operations`)).items[0].status, 'RUNNING');
  assert.deepEqual(await api('/connections/conn_ragflow_b/parse-policy', { method: 'DELETE' }), { id: 'conn_ragflow_b', deleted: true });
  const defaults = await api('/connections/conn_ragflow_b/parse-policy');
  assert.equal(defaults.configured, false);
  assert.equal(defaults.enabled, false);
  assert.equal(defaults.last_run_id, null);
  assert.equal((await api(`/runs/${accepted.run_id}`)).status, 'SUCCEEDED');
  await assert.rejects(api('/connections/conn_ragflow_b/parse-policy/run', write()), error => error.code === 'POLICY_NOT_CONFIGURED');
});

test('demo requires a session and isolates resources by instance', async () => {
  await assert.rejects(createDemoApi()('/connections'), error => error.status === 401);
  const api = await signedIn();
  const primary = await api('/connections/conn_ragflow_a/datasets');
  const archive = await api('/connections/conn_ragflow_b/datasets');
  assert.equal(primary.total, null);
  assert.equal(primary.items[0].id, 'kb_policy');
  assert.equal(archive.items[0].id, 'kb_archive');
  await assert.rejects(api('/connections/conn_ragflow_b/documents', { query: { dataset_id: 'kb_policy' } }), error => error.status === 404);
});

test('saved connection secrets are masked and bad keys fail a connection test', async () => {
  const api = await signedIn();
  const connection = await api('/connections', write({ name: '测试', type: 'ragflow', config: { base_url: 'https://ragflow.example' }, secrets: { api_key: 'invalid-key' } }));
  assert.equal(connection.secret_configured.api_key, true);
  assert.equal(JSON.stringify(connection).includes('invalid-key'), false);
  assert.equal((await api(`/connections/${connection.id}/test`, write())).ok, false);
  await assert.rejects(api(`/connections/${connection.id}`, { method: 'PATCH', body: { secrets: { api_key: null } } }), error => error.status === 422);
});

test('demo preserves strict legacy TLS and defaults new database connections to disabled TLS', async () => {
  const api = await signedIn();
  assert.equal((await api('/connections/conn_pg')).config.sslmode, 'verify-full');
  assert.equal((await api('/connections/conn_model')).config.verify_tls, true);
  for (const type of ['mysql', 'postgresql', 'gaussdb']) {
    const connection = await api('/connections', write({ name: type, type, config: { host: 'db.example', port: 5432, database: 'docs', username: 'reader' }, secrets: { password: 'secret' } }));
    assert.equal(connection.config.sslmode, 'disable');
    const strict = await api(`/connections/${connection.id}`, { method: 'PATCH', body: { config: { sslmode: 'verify-ca', ca_bundle_name: 'company-ca' } } });
    assert.equal(strict.config.sslmode, 'verify-ca');
    assert.equal(strict.config.ca_bundle_name, 'company-ca');
    const encrypted = await api(`/connections/${connection.id}`, { method: 'PATCH', body: { config: { sslmode: 'require' } } });
    assert.equal(encrypted.config.ca_bundle_name, null);
    await assert.rejects(api(`/connections/${connection.id}`, { method: 'PATCH', body: { config: { sslmode: 'allow' } } }), error => error.status === 422);
  }
});

test('demo validates HTTP TLS verification and ignores CA when verification is disabled', async () => {
  const api = await signedIn();
  const connection = await api('/connections', write({ name: 'HTTPS', type: 'ragflow', config: { base_url: 'https://ragflow.example' }, secrets: { api_key: 'secret' } }));
  assert.equal(connection.config.verify_tls, true);
  const relaxed = await api(`/connections/${connection.id}`, { method: 'PATCH', body: { config: { verify_tls: false, ca_bundle_name: 'company-ca' } } });
  assert.equal(relaxed.config.verify_tls, false);
  assert.equal(relaxed.config.ca_bundle_name, null);
  await assert.rejects(api(`/connections/${connection.id}`, { method: 'PATCH', body: { config: { verify_tls: 'false' } } }), error => error.status === 422);
  const plain = await api(`/connections/${connection.id}`, { method: 'PATCH', body: { config: { base_url: 'http://ragflow.example', verify_tls: true, ca_bundle_name: 'company-ca' } } });
  assert.equal(plain.config.ca_bundle_name, null);
});

test('demo deletes unused connections and protects workflow source and historical model references', async () => {
  const api = await signedIn();
  const unused = await api('/connections', write({ name: '可删除', type: 'ragflow', config: { base_url: 'http://unused.example' }, secrets: { api_key: 'secret' } }));
  await api(`/connections/${unused.id}/parse-policy`);
  assert.deepEqual(await api(`/connections/${unused.id}`, { method: 'DELETE' }), { id: unused.id, deleted: true });
  await assert.rejects(api(`/connections/${unused.id}`), error => error.status === 404);
  assert.equal((await api('/connections')).items.some(item => item.id === unused.id), false);
  for (const id of ['conn_pg', 'conn_ragflow_a', 'conn_ragflow_b']) {
    await assert.rejects(api(`/connections/${id}`, { method: 'DELETE' }), error => error.status === 409 && error.code === 'CONNECTION_IN_USE' && /引用|记录|文档|文件/.test(error.message));
  }
  await api('/analyses', write({ instance_id: 'conn_ragflow_a', model_connection_id: 'conn_model', documents: [{ dataset_id: 'kb_policy', document_id: 'doc_policy_03' }] }));
  await assert.rejects(api('/connections/conn_model', { method: 'DELETE' }), error => error.status === 409 && error.code === 'CONNECTION_IN_USE');
});

test('demo protects connection IDs saved in metadata run snapshots', async () => {
  const api = await signedIn();
  await api('/metadata/previews/sql', write({ instance_id: 'conn_ragflow_a', dataset_ids: ['kb_policy'], connection_id: 'conn_mysql', sql: 'SELECT * FROM metadata', mapping: { locator: { document_id: 'doc_id' }, metadata: { 标题: 'title' } } }));
  await assert.rejects(api('/connections/conn_mysql', { method: 'DELETE' }), error => error.status === 409 && error.code === 'CONNECTION_IN_USE');
});

test('directory import validates manifests, resumes reordered input and receives exactly once', async () => {
  const api = await signedIn();
  await assert.rejects(api('/imports', write({ workflow_id: 'wf_import', entries: [] })), error => error.code === 'EMPTY_IMPORT');
  await assert.rejects(api('/imports', write({ workflow_id: 'wf_import', entries: [{ relative_path: '../bad.pdf', size_bytes: 0, last_modified_ms: 0 }] })), error => error.code === 'INVALID_INPUT');
  const entries = [{ relative_path: '规范/年度.txt', size_bytes: 3, last_modified_ms: 1 }, { relative_path: '制度/年度.txt', size_bytes: 0, last_modified_ms: 2 }];
  const imported = await api('/imports', write({ workflow_id: 'wf_import', entries }));
  assert.equal(imported.status, 'RECEIVING');
  const files = (await api(`/imports/${imported.run_id}/files`)).items;
  assert.notEqual(files[0].upload_name, files[1].upload_name);
  await api(`/imports/${imported.run_id}/resume`, write({ entries: [...entries].reverse() }));
  await assert.rejects(api(`/imports/${imported.run_id}/resume`, write({ entries: entries.map((entry, i) => ({ ...entry, size_bytes: i ? entry.size_bytes : 4 })) })), error => error.code === 'IMPORT_MANIFEST_CHANGED');
  await assert.rejects(api(`/imports/${imported.run_id}/complete`, write()), error => error.code === 'IMPORT_INCOMPLETE');
  for (const file of files) {
    const body = new FormData(); body.append('file', new Blob([file.size_bytes ? 'abc' : '']), '年度.txt');
    await api(`/imports/${imported.run_id}/files/${file.file_id}/content`, { method: 'PUT', body });
    await api(`/imports/${imported.run_id}/files/${file.file_id}/content`, { method: 'PUT', body });
  }
  assert.equal((await api(`/imports/${imported.run_id}`)).received_bytes, 3);
  assert.equal((await api(`/imports/${imported.run_id}/complete`, write())).status, 'QUEUED');
  await assert.rejects(api(`/runs/${imported.run_id}/discard`, write()), error => error.code === 'RUN_NOT_DISCARDABLE');
});

test('metadata preview isolates bad rows and confirmation executes the frozen run', async () => {
  const api = await signedIn();
  const preview = await api('/metadata/previews/sql', write({ instance_id: 'conn_ragflow_a', dataset_ids: ['kb_policy'], connection_id: 'conn_pg', sql: 'SELECT doc_id, title FROM doc_metadata', mapping: { locator: { document_id: 'doc_id' }, metadata: { 标题: 'title' } } }));
  const run = await finish(api, preview.run_id);
  assert.equal(run.status, 'AWAITING_CONFIRMATION');
  assert.equal(run.preview_summary.rejected_rows > 0, true);
  const operations = (await api(`/runs/${preview.run_id}/operations`)).items;
  assert.equal(operations.some(op => op.result.target === null && op.error), true);
  assert.equal(operations.some(op => op.result.metadata_read_verified && op.result.changes.length), true);
  const executed = await api(`/metadata/previews/${preview.run_id}/execute`, write());
  assert.equal(executed.run_id, preview.run_id);
  assert.equal((await finish(api, preview.run_id)).status, 'PARTIAL_FAILED');
});

test('parse policies preserve defaults and accepted operations remain RUNNING', async () => {
  const api = await signedIn();
  const defaults = await api('/connections/conn_ragflow_b/parse-policy');
  assert.equal(defaults.configured, false);
  assert.equal(defaults.interval_minutes, 30);
  assert.equal(defaults.running_threshold, 20);
  assert.equal(defaults.round_limit, 60);
  await api('/connections/conn_ragflow_b/parse-policy', { method: 'PUT', body: { dataset_ids: ['kb_archive'], enabled: false, interval_minutes: 30, running_threshold: 20, round_limit: 60 } });
  const round = await api('/connections/conn_ragflow_b/parse-policy/run', write());
  const run = await finish(api, round.run_id);
  assert.equal(run.status, 'SUCCEEDED');
  assert.equal(run.round_summary.submitted_count > 0, true);
  const operation = (await api(`/runs/${round.run_id}/operations`)).items[0];
  assert.equal(operation.status, 'RUNNING');
  assert.notEqual(operation.accepted_at, null);
});

test('demo parse rounds count load only in the selected knowledge bases', async () => {
  const api = await signedIn();
  await api('/connections/conn_ragflow_b/parse-policy', { method: 'PUT', body: { dataset_ids: ['kb_archive'], enabled: false, interval_minutes: 30, running_threshold: 2, round_limit: 60 } });
  const accepted = await api('/connections/conn_ragflow_b/parse-policy/run', write());
  const run = await finish(api, accepted.run_id);
  assert.equal(run.round_summary.load_count, 1);
  assert.equal(run.round_summary.blocked_reason, null);
  assert.equal(run.round_summary.submitted_count, 5);
  assert.equal((await api(`/runs/${run.id}/operations`)).items.every(op => op.dataset_id === 'kb_archive'), true);
});

test('demo pending metadata does not block parsing in either knowledge base', async () => {
  const api = await signedIn();
  const form = new FormData();
  form.append('file', new Blob(['doc_id,title\ndoc_archive_03,更新标题'], { type: 'text/csv' }), 'metadata.csv');
  form.append('config', JSON.stringify({ instance_id: 'conn_ragflow_b', dataset_ids: ['kb_archive', 'kb_history'], mapping: { locator: { document_id: 'doc_id' }, metadata: { 标题: 'title' } } }));
  const preview = await api('/metadata/previews/csv', write(form));
  assert.equal((await finish(api, preview.run_id)).status, 'AWAITING_CONFIRMATION');
  await api(`/metadata/previews/${preview.run_id}/execute`, write());
  const metadata = (await api(`/runs/${preview.run_id}/operations`)).items[0];
  assert.equal(metadata.dataset_id, 'kb_archive');
  assert.ok(metadata.sent_at);
  for (const dataset of ['kb_history', 'kb_archive']) {
    await api('/connections/conn_ragflow_b/parse-policy', { method: 'PUT', body: { dataset_ids: [dataset], enabled: false, interval_minutes: 30, running_threshold: 20, round_limit: 60 } });
    const accepted = await api('/connections/conn_ragflow_b/parse-policy/run', write());
    const run = await finish(api, accepted.run_id);
    assert.equal(run.round_summary.blocked_reason, null);
    assert.equal(run.round_summary.submitted_count > 0, true);
  }
});

test('UNKNOWN permits only reconcile; analysis does not alter remote FAIL', async () => {
  const api = await signedIn();
  const runs = (await api('/runs')).items;
  const review = runs.find(run => run.status === 'NEEDS_REVIEW');
  const operation = (await api(`/runs/${review.id}/operations`)).items.find(op => op.status === 'UNKNOWN');
  assert.deepEqual(operation.allowed_actions, ['reconcile']);
  await assert.rejects(api(`/runs/${review.id}/resume`, write({ operation_ids: [operation.id] })), error => error.status === 409);
  const reconcile = await api(`/runs/${review.id}/reconcile`, write({ operation_ids: [operation.id] }));
  assert.notEqual(reconcile.run_id, review.id);
  const document = (await api('/connections/conn_ragflow_a/documents', { query: { dataset_id: 'kb_policy', parse_status: 'FAIL' } })).items[0];
  const analysis = await api('/analyses', write({ instance_id: 'conn_ragflow_a', model_connection_id: 'conn_model', documents: [{ dataset_id: 'kb_policy', document_id: document.document_id }] }));
  await finish(api, analysis.run_id);
  const result = (await api(`/runs/${analysis.run_id}/operations`)).items[0].result;
  assert.equal(Array.isArray(result.possible_causes), true);
  assert.equal((await api('/connections/conn_ragflow_a/documents', { query: { dataset_id: 'kb_policy', document_id: document.document_id } })).items[0].parse_status, 'FAIL');
});

test('invalid run input leaves no activity that blocks a later directory import', async () => {
  const api = await signedIn();
  await assert.rejects(api('/workflows/wf_import/runs', write({})), error => error.code === 'INVALID_INPUT');
  const run = await api('/imports', write({ workflow_id: 'wf_import', entries: [{ relative_path: '材料.txt', size_bytes: 0, last_modified_ms: 1 }] }));
  assert.equal(run.status, 'RECEIVING');
});

test('all directory files share one newly created remote folder', async () => {
  const api = await signedIn();
  const original = await api('/workflows/wf_import');
  const { id, cursor, identity_locked, updated_at, next_due_at, ...config } = original;
  const workflow = await api('/workflows', write({ ...config, name: '新目录归集', folder: { mode: 'create', name: '本次归集目录' } }));
  const run = await api('/imports', write({ workflow_id: workflow.id, entries: ['a.txt', 'b.txt'].map(relative_path => ({ relative_path, size_bytes: 0, last_modified_ms: 1 })) }));
  for (const file of (await api(`/imports/${run.run_id}/files`)).items) { const body = new FormData(); body.append('file', new Blob(['']), file.upload_name); await api(`/imports/${run.run_id}/files/${file.file_id}/content`, { method: 'PUT', body }); }
  await api(`/imports/${run.run_id}/complete`, write());
  await finish(api, run.run_id);
  const files = (await api('/files', { query: { import_run_id: run.run_id } })).items;
  assert.equal(new Set(files.map(file => file.folder_id)).size, 1);
  assert.equal((await api(`/workflows/${workflow.id}`)).identity_locked, true);
});

test('demo upload naming follows the saved target option while retaining source names', async () => {
  for (const unique of [undefined, false, true]) {
    const api = await signedIn();
    const original = await api('/workflows/wf_import');
    const { id, cursor, identity_locked, updated_at, next_due_at, ...config } = original;
    const folder = { mode: 'create', name: '文件命名验收', ...(unique === undefined ? {} : { filename_unique: unique }) };
    const workflow = await api('/workflows', write({ ...config, name: '文件命名验收', steps: ['upload'], folder }));
    assert.equal((await api(`/workflows/${workflow.id}`)).folder.filename_unique, unique);
    const accepted = await api('/imports', write({ workflow_id: workflow.id,
      entries: ['first/same.txt', 'second/same.txt'].map(relative_path => ({ relative_path, size_bytes: 0, last_modified_ms: 1 })) }));
    for (const file of (await api(`/imports/${accepted.run_id}/files`)).items) {
      const content = new FormData(); content.append('file', new Blob(['']), file.upload_name);
      await api(`/imports/${accepted.run_id}/files/${file.file_id}/content`, { method: 'PUT', body: content });
    }
    await api(`/imports/${accepted.run_id}/complete`, write());
    await finish(api, accepted.run_id);
    const files = (await api('/files', { query: { import_run_id: accepted.run_id } })).items;
    assert.equal(files.length, 2);
    assert.ok(files.every(file => file.original_name === 'same.txt'));
    if (unique) {
      assert.ok(files.every(file => /^same__.+\.txt$/.test(file.upload_name)));
      assert.equal(new Set(files.map(file => file.upload_name)).size, 2);
    } else assert.deepEqual(files.map(file => file.upload_name), ['same.txt', 'same(1).txt']);
    const uploaded = (await api(`/connections/${workflow.instance_id}/files`, { query: { folder_id: files[0].folder_id } })).items;
    for (const file of files) assert.equal(uploaded.find(remote => remote.id === file.remote_file_id).name, file.upload_name);
    const frozenNames = files.map(file => file.upload_name);
    await api(`/workflows/${workflow.id}`, { method: 'PATCH', body: { folder: { ...folder, filename_unique: !unique } } });
    assert.equal((await api(`/runs/${accepted.run_id}`)).config_snapshot.folder.filename_unique, unique);
    const repeated = await api(`/workflows/${workflow.id}/runs`, write({ file_ids: files.map(file => file.id) }));
    await finish(api, repeated.run_id);
    assert.deepEqual((await api('/files', { query: { import_run_id: accepted.run_id } })).items.map(file => file.upload_name), frozenNames);
  }
});

test('metadata preview freezes input and CSV preserves quoted values and false text', async () => {
  const api = await signedIn();
  const config = { instance_id: 'conn_ragflow_a', dataset_ids: ['kb_policy'], mapping: { locator: { document_id: 'doc_id' }, metadata: { 标题: 'title', 有效: 'active' } } };
  const body = new FormData(); body.append('file', new Blob(['\uFEFFdoc_id,title,active\r\ndoc_policy_01,"含,逗号的标题",false\r\ninvalid,坏行,true\r\n']), 'metadata.csv'); body.append('config', JSON.stringify(config));
  const preview = await api('/metadata/previews/csv', write(body));
  const run = await finish(api, preview.run_id);
  assert.equal(run.preview_summary.valid_rows, 1);
  const operation = (await api(`/runs/${preview.run_id}/operations`)).items[0];
  assert.equal(operation.result.changes.find(change => change.field === '标题').new_value, '含,逗号的标题');
  assert.equal(operation.result.changes.find(change => change.field === '有效').new_value, 'false');
  const input = { ...config, connection_id: 'conn_pg', sql: 'SELECT doc_id, title FROM doc_metadata' };
  const sql = await api('/metadata/previews/sql', write(input));
  input.dataset_ids.length = 0; input.mapping.metadata = { 修改后字段: 'missing' };
  const frozen = await finish(api, sql.run_id);
  assert.equal(frozen.preview_summary.valid_rows > 0, true);
});

test('concurrent replay returns one run and changed input conflicts for the same key', async () => {
  const api = await signedIn();
  const options = { ...write({ workflow_id: 'wf_import', entries: [{ relative_path: 'a.txt', size_bytes: 0, last_modified_ms: 1 }] }), idempotencyKey: 'fixed-import-key' };
  const [first, second] = await Promise.all([api('/imports', options), api('/imports', options)]);
  assert.equal(first.run_id, second.run_id);
  await assert.rejects(api('/imports', { ...options, body: { ...options.body, entries: [{ relative_path: 'b.txt', size_bytes: 0, last_modified_ms: 1 }] } }), error => error.code === 'IDEMPOTENCY_CONFLICT');
});

test('recovery preserves the old failed attempt and continues pending readiness after metadata', async () => {
  const api = await signedIn();
  const initial = (await api('/runs/run_policy_01/operations')).items;
  const failed = initial.find(op => op.file_id === 'file_policy_02' && op.step === 'metadata');
  const waiting = initial.find(op => op.file_id === 'file_policy_02' && op.step === 'parse_ready');
  assert.deepEqual(waiting.allowed_actions, []);
  await api('/runs/run_policy_01/resume', write({ operation_ids: [failed.id] }));
  await finish(api, 'run_policy_01');
  const file = await api('/files/file_policy_02');
  assert.equal(file.step_results.find(step => step.step === 'parse_ready').status, 'SUCCEEDED');
  assert.equal(file.documents[0].ready_to_parse, true);
  const operations = (await api('/runs/run_policy_01/operations')).items;
  assert.equal(operations.some(op => op.id === failed.id && op.status === 'FAILED'), true);
  assert.equal(operations.some(op => op.step === 'metadata' && op.file_id === 'file_policy_02' && op.attempt === 2 && op.status === 'SUCCEEDED'), true);
});

test('polling parse operations observes DONE without requiring the document screen', async () => {
  const api = await signedIn();
  await api('/connections/conn_ragflow_b/parse-policy', { method: 'PUT', body: { dataset_ids: ['kb_archive'], enabled: false, interval_minutes: 30, running_threshold: 20, round_limit: 1 } });
  const round = await api('/connections/conn_ragflow_b/parse-policy/run', write());
  await finish(api, round.run_id);
  assert.equal((await api(`/runs/${round.run_id}/operations`)).items[0].status, 'RUNNING');
  await api(`/runs/${round.run_id}/operations`);
  const observed = (await api(`/runs/${round.run_id}/operations`)).items[0];
  assert.equal(observed.status, 'SUCCEEDED');
  assert.equal((await api('/connections/conn_ragflow_b/documents', { query: { dataset_id: 'kb_archive', document_id: observed.document_id } })).items[0].parse_status, 'DONE');
});

test('preview with a saved workflow rejects a different SQL configuration', async () => {
  const api = await signedIn();
  const workflow = await api('/workflows/wf_metadata');
  await assert.rejects(api('/metadata/previews/sql', write({ instance_id: workflow.instance_id, dataset_ids: workflow.dataset_ids, mapping: workflow.source.mapping, connection_id: 'conn_pg', sql: 'SELECT * FROM different_source', parameters: {}, workflow_id: workflow.id })), error => error.code === 'INVALID_INPUT');
});

test('metadata fields named like inherited properties are writable and unchanged on repeat', async () => {
  const api = await signedIn();
  const config = { instance_id: 'conn_ragflow_a', dataset_ids: ['kb_policy'], mapping: { locator: { document_id: 'doc_id' }, metadata: Object.fromEntries([['toString', 'first'], ['constructor', 'second'], ['__proto__', 'third']]) } };
  const preview = async () => {
    const body = new FormData();
    body.append('file', new Blob(['doc_id,first,second,third\ndoc_policy_01,文本一,文本二,文本三\n']), 'metadata.csv');
    body.append('config', JSON.stringify(config));
    const run = await api('/metadata/previews/csv', write(body));
    await finish(api, run.run_id);
    return { id: run.run_id, operation: (await api(`/runs/${run.run_id}/operations`)).items[0] };
  };
  const initial = await preview();
  assert.deepEqual(initial.operation.result.changes.map(change => [change.field, change.old_value, change.new_value]), [['toString', null, '文本一'], ['constructor', null, '文本二'], ['__proto__', null, '文本三']]);
  await api(`/metadata/previews/${initial.id}/execute`, write());
  assert.equal((await finish(api, initial.id)).status, 'SUCCEEDED');
  assert.deepEqual((await preview()).operation.result.changes, []);
});

test('demo folders return opaque IDs, complete files, pagination and instance scope', async () => {
  const api = await signedIn();
  const page = await api('/local-folders', { query: { instance_id: 'conn_ragflow_a', page: 1, page_size: 20 } });
  assert.ok(page.items.length);
  assert.equal(page.items.some(folder => 'path' in folder), false);
  const folder = page.items[0];
  const files = await api(`/local-folders/${folder.id}/files`, { query: { instance_id: 'conn_ragflow_a', page: 1, page_size: 50 } });
  assert.equal(files.items.length, folder.file_count);
  assert.ok(files.items.every(file => file.receive_status === 'RECEIVED' && file.instance_id === 'conn_ragflow_a'));
  await assert.rejects(api(`/local-folders/${folder.id}/files`, { query: { instance_id: 'conn_ragflow_b' } }), error => error.status === 404);
});

test('demo retry is queued in the original run, preserves success and excludes superseded failures', async () => {
  const api = await signedIn();
  const before = await api('/runs/run_policy_01/operations');
  const succeeded = before.items.filter(op => op.status === 'SUCCEEDED').map(op => op.id);
  const failed = before.items.find(op => op.status === 'FAILED');
  const accepted = await api('/runs/run_policy_01/retry', write({ all_matching: true, filters: { status: 'FAILED' } }));
  assert.equal(accepted.run_id, 'run_policy_01');
  await finish(api, accepted.run_id);
  const after = await api('/runs/run_policy_01/operations');
  assert.equal(after.items.some(op => op.id === failed.id), false);
  const history = await api('/runs/run_policy_01/operations', { query: { include_history: true } });
  assert.equal(history.items.find(op => op.id === failed.id).status, 'FAILED');
  assert.equal(history.items.find(op => op.id === failed.id).retry_allowed, false);
  assert.ok(after.items.some(op => op.step === failed.step && op.attempt === 2 && op.status === 'SUCCEEDED'));
  assert.deepEqual(after.items.filter(op => succeeded.includes(op.id)).map(op => op.id), succeeded);
});

test('demo automatic metadata SQL executes through workflow runs while historical settings stay manual', async () => {
  const api = await signedIn();
  const old = await api('/workflows/wf_metadata');
  assert.equal(old.execution_mode, undefined);
  const config = { ...old }; delete config.id;
  const saved = await api('/workflows', write(config));
  assert.equal(saved.execution_mode, 'automatic');
  const accepted = await api(`/workflows/${saved.id}/runs`, write({}));
  const finished = await finish(api, accepted.run_id);
  assert.equal(finished.execution_mode, 'automatic');
  assert.equal(finished.status, 'PARTIAL_FAILED');
  assert.ok(finished.preview_summary.target_count > 0);
  assert.ok((await api(`/runs/${accepted.run_id}/operations`)).items.some(op => op.status === 'SUCCEEDED'));
});

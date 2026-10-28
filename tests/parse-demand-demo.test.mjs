import test from 'node:test';
import assert from 'node:assert/strict';
import { createDemoApi } from '../src/demo.js';

const write = body => ({ method: 'POST', body, idempotencyKey: crypto.randomUUID() });
async function signedIn() {
  const request = createDemoApi();
  const session = await request('/auth/login', { method: 'POST', body: { username: 'demo', password: 'demo123456' } });
  return (path, options = {}) => request(path, { csrfToken: session.csrf_token, ...options });
}
const path = '/connections/conn_ragflow_b/parse-policy';
const config = (changes = {}) => ({ dataset_ids: ['kb_archive'], enabled: false, interval_minutes: 30, running_threshold: 20, round_limit: 1, ...changes });
async function finish(api, id) { await api(`/runs/${id}`); return api(`/runs/${id}`); }
async function readyArchive(api) {
  const body = new FormData();
  body.append('file', new Blob(['doc_id,title\ndoc_archive_07,前置元数据已完成\n']), 'metadata.csv');
  body.append('config', JSON.stringify({ instance_id: 'conn_ragflow_b', dataset_ids: ['kb_archive'], mapping: { locator: { document_id: 'doc_id' }, metadata: { 标题: 'title' } } }));
  const preview = await api('/metadata/previews/csv', write(body));
  await finish(api, preview.run_id);
  await api(`/metadata/previews/${preview.run_id}/execute`, write({}));
  await finish(api, preview.run_id);
}
async function workflow(api, datasetIds) {
  return api('/workflows', write({ name: '知识库就绪触发', instance_id: 'conn_ragflow_b', steps: ['parse_ready'], source: { type: 'datasets' }, dataset_ids: datasetIds, schedule: { enabled: false, cron: '0 2 * * *', timezone: 'Asia/Shanghai' } }));
}

test('saving automatic parsing leaves the instance idle until work arrives', async () => {
  const api = await signedIn();
  const saved = await api(path, { method: 'PUT', body: config({ enabled: true }) });
  assert.equal(saved.next_due_at, null);
  assert.deepEqual(saved.sessions, []);
  assert.deepEqual((await api('/runs', { query: { kind: 'PARSE_ROUND' } })).items, []);
  assert.deepEqual((await api(path)).sessions, []);
});

test('manual parsing starts while automatic triggering is off, drains batches, then stops checking', async t => {
  const api = await signedIn();
  let clock = Date.now(); t.mock.method(Date, 'now', () => clock);
  await api(path, { method: 'PUT', body: config() });
  await readyArchive(api);
  const first = await api(`${path}/run`, write({}));
  assert.ok(first.run_id);
  const started = await api(path);
  assert.equal(started.enabled, false);
  assert.equal(started.sessions[0].status, 'ACTIVE');
  assert.equal(started.sessions[0].last_run_id, first.run_id);
  let policy;
  for (let i = 0; i < 20; i++) { clock += 30 * 60000; policy = await api(path); if (policy.sessions[0].status === 'COMPLETED') break; }
  assert.equal(policy.sessions[0].status, 'COMPLETED');
  assert.equal(policy.next_due_at, null);
  const rounds = (await api('/runs', { query: { kind: 'PARSE_ROUND' } })).items;
  assert.ok(rounds.length > 1);
  const documents = (await api('/connections/conn_ragflow_b/documents', { query: { dataset_id: 'kb_archive' } })).items;
  assert.equal(documents.some(doc => doc.parse_status === 'UNSTART' && doc.ready_to_parse !== false), false);
  clock += 60 * 60000;
  await api(path); await api(path);
  assert.equal((await api('/runs', { query: { kind: 'PARSE_ROUND' } })).items.length, rounds.length);
  const empty = await api(`${path}/run`, write({}));
  const checked = await finish(api, empty.run_id);
  assert.equal(checked.round_summary.submitted_count, 0);
  assert.equal(checked.round_summary.blocked_reason, 'NO_CANDIDATES');
  assert.equal((await api(path)).sessions[0].status, 'COMPLETED');
});

test('stopping a session prevents another batch while accepted parses still reach DONE', async t => {
  const api = await signedIn();
  let clock = Date.now(); t.mock.method(Date, 'now', () => clock);
  await api(path, { method: 'PUT', body: config() });
  const first = await api(`${path}/run`, write({}));
  await finish(api, first.run_id);
  const stopped = await api(`${path}/stop`, write({}));
  assert.equal(stopped.sessions[0].status, 'PAUSED');
  assert.equal(stopped.next_due_at, null);
  clock += 60 * 60000;
  await api(path); await api(path);
  assert.equal((await api('/runs', { query: { kind: 'PARSE_ROUND' } })).items.length, 1);
  let operations;
  for (let i = 0; i < 3; i++) operations = (await api(`/runs/${first.run_id}/operations`)).items;
  assert.equal(operations[0].status, 'SUCCEEDED');
  assert.equal((await api('/connections/conn_ragflow_b/documents', { query: { dataset_id: 'kb_archive' } })).items.some(doc => doc.parse_status === 'UNSTART' && doc.ready_to_parse), true);
});

test('ready workflows trigger their frozen knowledge bases independently of the manual scope', async () => {
  const api = await signedIn();
  await api(path, { method: 'PUT', body: config({ enabled: true }) });
  const job = await workflow(api, ['kb_history']);
  const accepted = await api(`/workflows/${job.id}/runs`, write({}));
  await api(`/workflows/${job.id}`, { method: 'PATCH', body: { dataset_ids: ['kb_archive'] } });
  await finish(api, accepted.run_id);
  const policy = await api(path);
  assert.deepEqual(policy.dataset_ids, ['kb_archive']);
  assert.deepEqual(policy.sessions.map(session => session.dataset_ids), [['kb_history']]);
  const second = await api(`${path}/run`, write({}));
  const scoped = await api(path);
  assert.equal(scoped.sessions.length, 2);
  assert.notEqual(scoped.sessions.find(session => session.dataset_ids[0] === 'kb_history').last_run_id, second.run_id);
});

test('ready work creates default automatic policy but respects an explicitly disabled policy', async () => {
  for (const disabled of [false, true]) {
    const api = await signedIn();
    if (disabled) await api(path, { method: 'PUT', body: config() });
    const job = await workflow(api, ['kb_history']);
    const accepted = await api(`/workflows/${job.id}/runs`, write({}));
    await finish(api, accepted.run_id);
    const policy = await api(path);
    assert.equal(policy.enabled, !disabled);
    assert.equal(policy.configured, true);
    assert.equal(policy.sessions.length, disabled ? 0 : 1);
    assert.equal(policy.interval_minutes, 30);
    assert.equal(policy.running_threshold, 20);
    assert.equal(policy.round_limit, disabled ? 1 : 60);
  }
});

test('each knowledge base has its own load threshold and active starts merge into the existing session', async () => {
  const api = await signedIn();
  await api(path, { method: 'PUT', body: config({ dataset_ids: ['kb_archive', 'kb_history'], running_threshold: 2 }) });
  const first = await api(`${path}/run`, write({}));
  const policy = await api(path);
  assert.equal(policy.sessions.length, 2);
  assert.equal(new Set(policy.sessions.map(session => session.last_run_id)).size, 2);
  const repeated = await api(`${path}/run`, write({}));
  assert.deepEqual(repeated.session_ids, first.session_ids);
  assert.equal(repeated.run_id, first.run_id);
  for (const session of policy.sessions) {
    const round = await finish(api, session.last_run_id);
    assert.equal(round.round_summary.load_count, 1);
    assert.equal(round.round_summary.submitted_count, 1);
    assert.equal(round.round_summary.blocked_reason, null);
    assert.deepEqual(round.config_snapshot.dataset_ids, session.dataset_ids);
  }
  assert.equal((await api('/runs', { query: { kind: 'PARSE_ROUND' } })).items.length, 2);
});

test('unknown remote states block the affected session with a concrete error and no next check', async () => {
  const api = await signedIn();
  const policyPath = '/connections/conn_ragflow_a/parse-policy';
  await api(policyPath, { method: 'PUT', body: config({ dataset_ids: ['kb_policy'] }) });
  const accepted = await api(`${policyPath}/run`, write({}));
  await finish(api, accepted.run_id);
  const policy = await api(policyPath);
  assert.equal(policy.sessions[0].status, 'BLOCKED');
  assert.equal(policy.sessions[0].error.code, 'UNKNOWN_REMOTE_STATE');
  assert.match(policy.sessions[0].error.message, /未知状态/);
  assert.equal(policy.next_due_at, null);
});

test('editing the template preserves the active session knowledge base and batching parameters', async t => {
  const api = await signedIn();
  let clock = Date.now(); t.mock.method(Date, 'now', () => clock);
  await api(path, { method: 'PUT', body: config() });
  const first = await api(`${path}/run`, write({}));
  await finish(api, first.run_id);
  await api(path, { method: 'PUT', body: config({ dataset_ids: ['kb_history'], interval_minutes: 1, running_threshold: 1, round_limit: 3 }) });
  clock += 30 * 60000;
  const resumed = await api(path);
  const session = resumed.sessions[0];
  assert.notEqual(session.last_run_id, first.run_id);
  const next = await finish(api, session.last_run_id);
  assert.deepEqual(next.config_snapshot.dataset_ids, ['kb_archive']);
  assert.equal(next.config_snapshot.interval_minutes, 30);
  assert.equal(next.config_snapshot.running_threshold, 20);
  assert.equal(next.round_summary.submitted_count, 1);
  assert.equal(Date.parse((await api(path)).sessions[0].next_due_at), clock + 30 * 60000);
});

test('an unready remainder blocks the session instead of reporting a completed empty library', async t => {
  const api = await signedIn();
  let clock = Date.now(); t.mock.method(Date, 'now', () => clock);
  await api(path, { method: 'PUT', body: config({ round_limit: 60 }) });
  const first = await api(`${path}/run`, write({}));
  await finish(api, first.run_id);
  let policy;
  for (let i = 0; i < 8; i++) { clock += 30 * 60000; policy = await api(path); }
  assert.equal(policy.sessions[0].status, 'BLOCKED');
  assert.equal(policy.sessions[0].error.code, 'LOCAL_NOT_READY');
  assert.equal(policy.next_due_at, null);
});

test('restarting a paused knowledge base reuses its session and its frozen parameters', async () => {
  const api = await signedIn();
  await api(path, { method: 'PUT', body: config() });
  const first = await api(`${path}/run`, write({}));
  await finish(api, first.run_id);
  await api(`${path}/stop`, write({}));
  await api(path, { method: 'PUT', body: config({ round_limit: 60 }) });
  const restarted = await api(`${path}/run`, write({}));
  assert.deepEqual(restarted.session_ids, first.session_ids);
  const round = await finish(api, restarted.run_id);
  assert.equal(round.round_summary.submitted_count, 1);
  assert.equal((await api(path)).sessions.length, 1);
});

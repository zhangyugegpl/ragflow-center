import test from 'node:test';
import assert from 'node:assert/strict';
import { createDemoApi } from '../src/demo.js';

async function signedIn() {
  const request = createDemoApi();
  const session = await request('/auth/login', { method: 'POST', body: { username: 'demo', password: 'demo123456' } });
  return (path, options = {}) => request(path, { csrfToken: session.csrf_token, ...options });
}
const write = body => ({ method: 'POST', body, idempotencyKey: crypto.randomUUID() });
const control = (api, id, action) => api(`/runs/${id}/control`, write({ action }));
async function queuedWorkflow(api) {
  const original = await api('/workflows/wf_policy');
  const { id, cursor, identity_locked, updated_at, next_due_at, ...config } = original;
  const workflow = await api('/workflows', write({ ...config, name: '运行控制演示', steps: ['download'], schedule: { ...config.schedule, enabled: false } }));
  return { workflow, accepted: await api(`/workflows/${workflow.id}/runs`, write({})) };
}

test('demo pause holds the original queued run until start without advancing or releasing workflow ownership', async () => {
  const api = await signedIn();
  const { workflow, accepted } = await queuedWorkflow(api);
  const queued = (await api('/runs')).items.find(run => run.id === accepted.run_id);
  assert.ok(Array.isArray(queued.control_actions), 'run lists advertise server-authorized controls');
  assert.ok(queued.control_actions.includes('pause'));
  const pausing = await control(api, accepted.run_id, 'pause');
  assert.equal(pausing.id, accepted.run_id);
  assert.equal(pausing.status, 'PAUSING');
  assert.equal(pausing.control_state, 'PAUSING');
  assert.equal(pausing.deleted_at, null);
  const paused = await api(`/runs/${accepted.run_id}`);
  assert.equal(paused.status, 'PAUSED');
  assert.deepEqual(paused.control_actions, ['start', 'stop']);
  assert.equal((await api(`/runs/${accepted.run_id}`)).status, 'PAUSED');
  await assert.rejects(api(`/workflows/${workflow.id}/runs`, write({})), error => error.code === 'WORKFLOW_BUSY');
  const started = await control(api, accepted.run_id, 'start');
  assert.equal(started.id, accepted.run_id);
  assert.equal(started.status, 'QUEUED');
  assert.equal(started.control_state, null);
  assert.equal((await api(`/runs/${accepted.run_id}`)).status, 'RUNNING');
  assert.equal((await api(`/runs/${accepted.run_id}`)).status, 'SUCCEEDED');
});

test('demo pause and start preserve successful receipts and complete only pending recovery attempts', async () => {
  const api = await signedIn();
  const before = (await api('/runs/run_policy_01/operations')).items;
  const successful = before.filter(op => op.status === 'SUCCEEDED');
  const failed = before.find(op => op.status === 'FAILED');
  await api('/runs/run_policy_01/retry', write({ operation_ids: [failed.id] }));
  assert.equal((await api('/runs/run_policy_01')).status, 'RUNNING');
  const queuedAttempts = (await api('/runs/run_policy_01/operations')).items;
  const pausing = await control(api, 'run_policy_01', 'pause');
  assert.equal(pausing.status, 'PAUSING');
  await api('/runs/run_policy_01');
  assert.deepEqual((await api('/runs/run_policy_01/operations')).items, queuedAttempts);
  await control(api, 'run_policy_01', 'start');
  await api('/runs/run_policy_01');
  await api('/runs/run_policy_01');
  const after = (await api('/runs/run_policy_01/operations')).items;
  for (const op of successful) assert.deepEqual(after.find(item => item.id === op.id), op);
  assert.equal(after.length, queuedAttempts.length);
  assert.equal(after.find(op => op.id !== failed.id && op.step === failed.step && op.file_id === failed.file_id).status, 'SUCCEEDED');
});

test('demo stop drains before terminal status and soft deletion keeps files and operation audit accessible', async () => {
  const api = await signedIn();
  const { workflow, accepted } = await queuedWorkflow(api);
  const files = await api('/files', { query: { workflow_id: workflow.id } });
  assert.equal((await api(`/runs/${accepted.run_id}`)).status, 'RUNNING');
  assert.equal((await control(api, accepted.run_id, 'stop')).status, 'STOPPING');
  const stopped = await api(`/runs/${accepted.run_id}`);
  assert.equal(stopped.status, 'STOPPED');
  assert.deepEqual(stopped.control_actions, ['delete']);
  assert.equal((await api(`/workflows/${workflow.id}`)).cursor, null);
  const deleted = await api(`/runs/${accepted.run_id}`, { method: 'DELETE', idempotencyKey: crypto.randomUUID() });
  assert.equal(deleted.status, 'DELETED');
  assert.equal(deleted.control_state, 'STOPPED');
  assert.match(deleted.deleted_at, /^\d{4}-\d{2}-\d{2}T/);
  assert.deepEqual(deleted.control_actions, []);
  assert.equal((await api('/runs')).items.some(run => run.id === accepted.run_id), false);
  assert.equal((await api('/runs', { query: { status: 'DELETED' } })).items.some(run => run.id === accepted.run_id), true);
  assert.deepEqual(await api('/files', { query: { workflow_id: workflow.id } }), files);
  assert.equal((await api(`/runs/${accepted.run_id}`)).status, 'DELETED');
  assert.deepEqual((await api(`/runs/${accepted.run_id}/operations`)).items, []);
  await assert.rejects(control(api, accepted.run_id, 'start'), error => error.code === 'RUN_CONTROL_NOT_ALLOWED');
});

test('demo controls reject unadvertised actions and deletion with uncertain remote writes', async () => {
  const api = await signedIn();
  const review = await api('/runs/run_review_01');
  assert.deepEqual(review.control_actions, []);
  await assert.rejects(api('/runs/run_review_01', { method: 'DELETE' }), error => error.code === 'RUN_NOT_DELETABLE');
  for (const action of ['pause', 'start', 'stop', 'resume']) await assert.rejects(control(api, 'run_review_01', action), error => error.code === 'RUN_CONTROL_NOT_ALLOWED' || error.code === 'INVALID_INPUT');
  const { accepted } = await queuedWorkflow(api);
  await assert.rejects(api(`/runs/${accepted.run_id}`, { method: 'DELETE' }), error => error.code === 'RUN_NOT_DELETABLE');
});

test('demo repeats control requests with the same key without applying the action twice', async () => {
  const api = await signedIn();
  const { accepted } = await queuedWorkflow(api);
  const options = write({ action: 'pause' });
  const paused = await api(`/runs/${accepted.run_id}/control`, options);
  await api(`/runs/${accepted.run_id}`);
  assert.deepEqual(await api(`/runs/${accepted.run_id}/control`, options), paused);
  assert.equal((await api(`/runs/${accepted.run_id}`)).status, 'PAUSED');
});

test('demo stopping a parse round also prevents the session from opening later rounds', async t => {
  const api = await signedIn();
  let clock = Date.now(); t.mock.method(Date, 'now', () => clock);
  const path = '/connections/conn_ragflow_b/parse-policy';
  await api(path, { method: 'PUT', body: { dataset_ids: ['kb_archive'], enabled: true, interval_minutes: 30, running_threshold: 20, round_limit: 1 } });
  const first = await api(`${path}/run`, write({}));
  await api(`/runs/${first.run_id}`);
  await control(api, first.run_id, 'stop');
  await api(`/runs/${first.run_id}`);
  clock += 60 * 60000;
  await api(path); await api(path); await api(path);
  const policy = await api(path);
  assert.equal(policy.sessions[0].status, 'PAUSED');
  assert.equal(policy.sessions[0].next_due_at, null);
  assert.equal((await api('/runs', { query: { kind: 'PARSE_ROUND' } })).items.length, 1);
});

test('demo deleting a completed run retains its successful audit and existing remote file association', async () => {
  const api = await signedIn();
  const before = await api('/runs/run_archive_01');
  const operations = (await api('/runs/run_archive_01/operations')).items;
  const file = await api('/files/file_archive_01');
  const deleted = await api('/runs/run_archive_01', { method: 'DELETE' });
  assert.equal(deleted.status, 'DELETED');
  assert.deepEqual(deleted.config_snapshot, before.config_snapshot);
  assert.deepEqual(deleted.input_snapshot, before.input_snapshot);
  assert.deepEqual((await api('/runs/run_archive_01/operations')).items, operations);
  assert.deepEqual(await api('/files/file_archive_01'), file);
  await assert.rejects(api('/runs/run_archive_01/resume', write({ operation_ids: [operations[0].id] })), error => error.code === 'RUN_CONTROL_NOT_ALLOWED');
});

test('demo list polling settles control requests but never advances a paused job', async () => {
  const api = await signedIn();
  const { accepted } = await queuedWorkflow(api);
  await control(api, accepted.run_id, 'pause');
  assert.equal((await api('/runs')).items.find(run => run.id === accepted.run_id).status, 'PAUSED');
  assert.equal((await api('/runs')).items.find(run => run.id === accepted.run_id).status, 'PAUSED');
  assert.equal((await api(`/runs/${accepted.run_id}/operations`)).items.length, 0);
  await control(api, accepted.run_id, 'stop');
  assert.equal((await api('/runs')).items.find(run => run.id === accepted.run_id).status, 'STOPPED');
});

test('demo stopped automatic runs retain only read-only reconciliation for sent unresolved operations', async () => {
  const api = await signedIn();
  const stopped = (await api('/runs', { query: { status: 'STOPPED' } })).items.find(run => run.id === 'run_stopped_review_01');
  assert.ok(stopped, 'the stopped unresolved run remains available for safety review');
  assert.deepEqual(stopped.control_actions, []);
  const before = (await api(`/runs/${stopped.id}/operations`)).items;
  const unresolved = before.filter(op => ['UNKNOWN', 'FAILED'].includes(op.status));
  assert.equal(unresolved.length, 2);
  for (const op of unresolved) {
    assert.ok(op.sent_at);
    assert.equal(op.retry_allowed, false);
    assert.deepEqual(op.allowed_actions, ['reconcile']);
  }
  assert.deepEqual(before.find(op => op.status === 'SUCCEEDED').allowed_actions, []);
  const file = await api('/files/file_policy_01');
  const checked = await api(`/runs/${stopped.id}/reconcile`, write({ operation_ids: unresolved.map(op => op.id) }));
  assert.notEqual(checked.run_id, stopped.id);
  await api(`/runs/${checked.run_id}`);
  assert.equal((await api(`/runs/${checked.run_id}`)).status, 'SUCCEEDED');
  const after = await api(`/runs/${stopped.id}`);
  assert.equal(after.status, 'STOPPED');
  assert.equal(after.notification_cycle, stopped.notification_cycle);
  assert.deepEqual(after.config_snapshot, stopped.config_snapshot);
  assert.deepEqual(after.control_actions, []);
  assert.equal((await api(`/runs/${stopped.id}/operations`)).items.length, before.length);
  assert.deepEqual(await api('/files/file_policy_01'), file);
  const results = (await api(`/runs/${checked.run_id}/operations`)).items;
  assert.ok(results.every(op => op.step === 'reconcile' && op.result.confirmed === false));
  await assert.rejects(api(`/runs/${stopped.id}`, { method: 'DELETE' }), error => error.code === 'RUN_NOT_DELETABLE');
  for (const action of ['retry', 'resume']) await assert.rejects(api(`/runs/${stopped.id}/${action}`, write({ operation_ids: [unresolved[0].id], force_metadata_overwrite: true, confirm_metadata_overwrite: true })), error => ['RUN_BUSY', 'RUN_CONTROL_NOT_ALLOWED'].includes(error.code));
  await assert.rejects(api(`/runs/${stopped.id}/reconcile`, write({ operation_ids: [before.find(op => op.status === 'SUCCEEDED').id] })), error => error.code === 'OPERATION_NOT_ALLOWED');
});

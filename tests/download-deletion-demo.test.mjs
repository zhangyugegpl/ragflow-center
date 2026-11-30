import test from 'node:test';
import assert from 'node:assert/strict';
import { createDemoApi } from '../src/demo.js';

const instanceId = 'conn_ragflow_a';
const folderId = 'local_wf_policy';
const inventoryQuery = { instance_id: instanceId, page_size: 100 };
const remove = body => ({ method: 'DELETE', body: { instance_id: instanceId, ...body } });

async function signedIn() {
  const request = createDemoApi();
  const session = await request('/auth/login', { method: 'POST', body: { username: 'demo', password: 'demo123456' } });
  return (path, options = {}) => request(path, { csrfToken: session.csrf_token, ...options });
}

test('demo selected deletion removes local inventory and preserves remote files, documents and run history', async t => {
  const previousFetch = globalThis.fetch;
  globalThis.fetch = () => { throw new Error('Demo deletion must not access the network'); };
  t.after(() => { globalThis.fetch = previousFetch; });
  const api = await signedIn();
  const beforeFile = await api('/files/file_policy_01');
  const beforeRemote = await api(`/connections/${instanceId}/files`, { query: { folder_id: 'folder_policy' } });
  const beforeDocument = await api(`/connections/${instanceId}/documents`, { query: { dataset_id: 'kb_policy', document_id: 'doc_policy_01' } });
  const beforeRun = await api('/runs/run_policy_01');
  const beforeOperations = await api('/runs/run_policy_01/operations', { query: { page_size: 100 } });

  const result = await api(`/downloads/folders/${folderId}`, remove({ file_ids: ['file_policy_01'] }));
  assert.deepEqual(result, { folder_id: folderId, deleted_file_ids: ['file_policy_01'], deleted_count: 1, deleted_bytes: 537859, folder_deleted: false });
  const remaining = await api(`/downloads/folders/${folderId}/files`, { query: inventoryQuery });
  assert.deepEqual(remaining.items.map(file => file.id), ['file_policy_02', 'file_upload_unknown']);
  const folder = (await api('/downloads/folders', { query: inventoryQuery })).items[0];
  assert.equal(folder.file_count, 2);
  assert.equal(folder.total_bytes, 2150857);
  assert.deepEqual((await api(`/local-folders/${folderId}/files`, { query: inventoryQuery })).items.map(file => file.id), ['file_policy_02', 'file_upload_unknown']);
  const retained = await api('/files/file_policy_01');
  assert.equal(retained.receive_status, 'DELETED');
  assert.deepEqual(retained.step_results, beforeFile.step_results);
  assert.deepEqual(retained.documents, beforeFile.documents);
  assert.equal(retained.remote_file_id, beforeFile.remote_file_id);
  assert.equal(retained.original_name, beforeFile.original_name);
  assert.deepEqual(await api(`/connections/${instanceId}/files`, { query: { folder_id: 'folder_policy' } }), beforeRemote);
  assert.deepEqual(await api(`/connections/${instanceId}/documents`, { query: { dataset_id: 'kb_policy', document_id: 'doc_policy_01' } }), beforeDocument);
  assert.deepEqual(await api('/runs/run_policy_01'), beforeRun);
  assert.deepEqual(await api('/runs/run_policy_01/operations', { query: { page_size: 100 } }), beforeOperations);
  await assert.rejects(api('/downloads/files/file_policy_01/content', { query: inventoryQuery }), error => error.code === 'NOT_FOUND');
  await assert.rejects(api(`/downloads/folders/${folderId}/archive`, { method: 'POST', body: { instance_id: instanceId, file_ids: ['file_policy_01'] } }), error => error.code === 'NOT_FOUND');
});

test('demo whole-batch deletion ignores search and removes empty local inventory only in its instance', async () => {
  const api = await signedIn();
  assert.equal((await api(`/downloads/folders/${folderId}/files`, { query: { ...inventoryQuery, name: '政务公开' } })).total, 1);
  const result = await api(`/downloads/folders/${folderId}`, { ...remove({ all: true }), query: { name: '政务公开', page_size: 1 } });
  assert.deepEqual(result, { folder_id: folderId, deleted_file_ids: ['file_policy_01', 'file_policy_02', 'file_upload_unknown'], deleted_count: 3, deleted_bytes: 2688716, folder_deleted: true });
  assert.equal((await api('/downloads/folders', { query: inventoryQuery })).total, 0);
  assert.equal((await api('/local-folders', { query: inventoryQuery })).total, 0);
  await assert.rejects(api(`/downloads/folders/${folderId}/files`, { query: inventoryQuery }), error => error.code === 'NOT_FOUND');
  assert.equal((await api('/files', { query: inventoryQuery })).total, 3);
  assert.equal((await api('/files/file_archive_01')).receive_status, 'RECEIVED');
  assert.equal((await api('/local-folders', { query: { instance_id: 'conn_ragflow_b' } })).items[0].file_count, 1);
});

test('demo validates the complete selection and instance before changing any local inventory', async () => {
  const api = await signedIn();
  const started = await api('/workflows/wf_policy/runs', { method: 'POST', body: {} });
  await api(`/runs/${started.run_id}`);
  await api(`/runs/${started.run_id}`);
  const otherFolder = (await api('/downloads/folders', { query: inventoryQuery })).items.find(folder => folder.id !== folderId);
  const otherFile = (await api(`/downloads/folders/${otherFolder.id}/files`, { query: inventoryQuery })).items[0];
  const before = await api(`/downloads/folders/${folderId}/files`, { query: inventoryQuery });
  for (const [body, code] of [
    [{}, 'INVALID_INPUT'], [{ file_ids: [] }, 'INVALID_INPUT'], [{ file_ids: 'file_policy_01' }, 'INVALID_INPUT'], [{ file_ids: [''] }, 'INVALID_INPUT'],
    [{ file_ids: ['file_policy_01', 'file_policy_01'] }, 'INVALID_INPUT'],
    [{ file_ids: ['file_policy_01', 'missing'] }, 'NOT_FOUND'],
    [{ file_ids: ['file_policy_01', 'file_archive_01'] }, 'NOT_FOUND'],
    [{ file_ids: ['file_policy_01', otherFile.id] }, 'NOT_FOUND'],
    [{ all: true, file_ids: ['file_policy_01'] }, 'INVALID_INPUT'], [{ all: true, file_ids: [] }, 'INVALID_INPUT'],
    [{ instance_id: 'conn_ragflow_b', file_ids: ['file_policy_01'] }, 'NOT_FOUND'],
  ]) {
    await assert.rejects(api(`/downloads/folders/${folderId}`, remove(body)), error => error.code === code);
    assert.deepEqual(await api(`/downloads/folders/${folderId}/files`, { query: inventoryQuery }), before);
  }
  await assert.rejects(api(`/downloads/folders/${folderId}`, { ...remove({ file_ids: ['file_policy_01'] }), csrfToken: 'invalid' }), error => error.code === 'CSRF_FAILED' && error.status === 403);
  await assert.rejects(api(`/downloads/folders/${folderId}`, { method: 'DELETE', body: { all: true }, query: inventoryQuery }), error => error.code === 'NOT_FOUND');
  await assert.rejects(api(`/downloads/folders/${folderId}`, { ...remove({ instance_id: 'conn_ragflow_b', all: true }), query: inventoryQuery }), error => error.code === 'NOT_FOUND');
  assert.deepEqual(await api(`/downloads/folders/${folderId}/files`, { query: inventoryQuery }), before);
  assert.equal((await api(`/downloads/folders/${otherFolder.id}/files`, { query: inventoryQuery })).items[0].id, otherFile.id);
});

test('demo deleting the last selected files removes the batch and rejects stale selections', async () => {
  const api = await signedIn();
  await api(`/downloads/folders/${folderId}`, remove({ file_ids: ['file_policy_01', 'file_policy_02'] }));
  await assert.rejects(api(`/downloads/folders/${folderId}`, remove({ file_ids: ['file_upload_unknown', 'file_policy_01'] })), error => error.code === 'NOT_FOUND');
  assert.equal((await api(`/downloads/folders/${folderId}/files`, { query: inventoryQuery })).total, 1);
  const result = await api(`/downloads/folders/${folderId}`, remove({ file_ids: ['file_upload_unknown'] }));
  assert.deepEqual(result, { folder_id: folderId, deleted_file_ids: ['file_upload_unknown'], deleted_count: 1, deleted_bytes: 870321, folder_deleted: true });
  assert.equal((await api('/downloads/folders', { query: inventoryQuery })).total, 0);
});

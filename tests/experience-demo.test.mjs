import test from 'node:test';
import assert from 'node:assert/strict';
import { createDemoApi } from '../src/demo.js';

async function signedIn() {
  const request = createDemoApi();
  const session = await request('/auth/login', { method: 'POST', body: { username: 'demo', password: 'demo123456' } });
  return (path, options = {}) => request(path, { ...options, csrfToken: session.csrf_token });
}

test('demo setting one default instance clears the other and validates its type', async () => {
  const api = await signedIn();
  await api('/connections/conn_ragflow_a', { method: 'PATCH', body: { config: { is_default: true } } });
  await api('/connections/conn_ragflow_b', { method: 'PATCH', body: { config: { is_default: true } } });
  const rows = (await api('/connections')).items;
  assert.deepEqual(rows.filter(row => row.config.is_default).map(row => row.id), ['conn_ragflow_b']);
  await assert.rejects(api('/connections/conn_ragflow_a', { method: 'PATCH', body: { config: { is_default: 'true' } } }));
  await assert.rejects(api('/connections/conn_model', { method: 'PATCH', body: { config: { is_default: true } } }));
});

test('demo downloads group tracked downloads and exclude directory uploads', async () => {
  const api = await signedIn();
  const folders = await api('/downloads/folders', { query: { instance_id: 'conn_ragflow_a' } });
  assert.equal(folders.total, 1);
  assert.equal(folders.items[0].file_count, 3);
  const files = await api(`/downloads/folders/${folders.items[0].id}/files`, { query: { instance_id: 'conn_ragflow_a' } });
  assert.equal(files.total, 3);
  assert.ok(files.items.every(file => file.available && file.local_path.startsWith('downloads/')));
  assert.equal((await api('/downloads/folders', { query: { instance_id: 'conn_ragflow_b' } })).total, 0);
  await assert.rejects(api(`/downloads/folders/${folders.items[0].id}/files`, { query: { instance_id: 'conn_ragflow_b' } }));
});

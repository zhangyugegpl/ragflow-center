import test from 'node:test';
import assert from 'node:assert/strict';
import { api, setCsrfToken } from '../src/api.js';

test('binary exports keep the authenticated request and decode the attachment name', async () => {
  const previous = globalThis.fetch;
  let request;
  globalThis.fetch = async (url, init) => {
    request = { url, init };
    return new Response(new Uint8Array([80, 75, 3, 4]), { headers: {
      'Content-Type': 'application/zip',
      'Content-Disposition': "attachment; filename*=utf-8''%E6%96%87%E4%BB%B6.zip",
    } });
  };
  try {
    setCsrfToken('test-session');
    const result = await api('/downloads/folders/batch/archive', { method: 'POST', responseType: 'blob', body: { instance_id: 'one', file_ids: ['a'] } });
    assert.equal(result.filename, '文件.zip');
    assert.deepEqual([...new Uint8Array(await result.blob.arrayBuffer())], [80, 75, 3, 4]);
    assert.equal(request.url, '/ops/api/v1/downloads/folders/batch/archive');
    assert.equal(request.init.credentials, 'include');
    assert.equal(request.init.headers['X-CSRF-Token'], 'test-session');
    assert.deepEqual(JSON.parse(request.init.body), { instance_id: 'one', file_ids: ['a'] });
  } finally { globalThis.fetch = previous; }
});

test('a JSON download failure stays an actionable API error', async () => {
  const previous = globalThis.fetch;
  globalThis.fetch = async () => new Response(JSON.stringify({ error: { code: 'FILE_UNAVAILABLE', message: '文件已缺失，请重新下载', fields: [] } }), { status: 409, headers: { 'Content-Type': 'application/json' } });
  try { await assert.rejects(api('/downloads/files/a/content', { responseType: 'blob' }), error => error.code === 'FILE_UNAVAILABLE' && error.message === '文件已缺失，请重新下载'); }
  finally { globalThis.fetch = previous; }
});

test('an HTML proxy page is not downloaded as a successful file', async () => {
  const previous = globalThis.fetch;
  globalThis.fetch = async () => new Response('<html>proxy</html>', { headers: { 'Content-Type': 'text/html' } });
  try { await assert.rejects(api('/downloads/files/a/content', { responseType: 'blob' }), error => error.code === 'INVALID_RESPONSE'); }
  finally { globalThis.fetch = previous; }
});

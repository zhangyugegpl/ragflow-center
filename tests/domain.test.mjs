import test from 'node:test';
import assert from 'node:assert/strict';
import { buildRequest, paginate, requestFingerprint } from '../src/domain.mjs';

test('JSON writes carry session cookies and CSRF, login does not carry CSRF', () => {
  const { url, init } = buildRequest('/runs/r1/resume', { method: 'POST', body: { operation_ids: ['op1'] } }, 'csrf', 'key-1');
  assert.equal(url, '/ops/api/v1/runs/r1/resume');
  assert.equal(init.credentials, 'include');
  assert.equal(init.headers['X-CSRF-Token'], 'csrf');
  assert.equal(init.headers['Idempotency-Key'], 'key-1');
  assert.equal(init.body, '{"operation_ids":["op1"]}');
  assert.equal(buildRequest('/auth/login', { method: 'POST', body: { username: 'demo', password: 'pw' } }, 'old').init.headers['X-CSRF-Token'], undefined);
});

test('multipart keeps the browser boundary and receives CSRF', () => {
  const body = new FormData();
  body.append('file', new Blob(['中文']), '政策.txt');
  const { init } = buildRequest('/imports/r1/files/f1/content', { method: 'PUT', body }, 'csrf');
  assert.equal(init.body, body);
  assert.equal(init.headers['Content-Type'], undefined);
  assert.equal(init.headers['X-CSRF-Token'], 'csrf');
});

test('queries preserve false, page numbers and opaque IDs without duplicate prefix', () => {
  const { url, init } = buildRequest('/ops/api/v1/files', { query: { page: 2, page_size: 20, instance_id: 'a/b', enabled: false, empty: null } }, 'csrf');
  assert.equal(url, '/ops/api/v1/files?page=2&page_size=20&instance_id=a%2Fb&enabled=false');
  assert.equal(init.headers['X-CSRF-Token'], undefined);
});

test('unknown totals still expose the next page through has_more', () => {
  const first = paginate(['a', 'b', 'c'], { page: 1, page_size: 2 }, true);
  assert.deepEqual(first, { items: ['a', 'b'], page: 1, page_size: 2, total: null, has_more: true });
  assert.equal(paginate(['a', 'b', 'c'], { page: 2, page_size: 2 }, true).has_more, false);
  assert.equal(paginate(['a'], { page: 1, page_size: 500 }).page_size, 100);
});

test('retry fingerprint is stable for equivalent inputs and distinguishes new input', () => {
  assert.equal(requestFingerprint('/runs/r1/resume', { method: 'POST', body: { a: 1, b: 2 } }), requestFingerprint('/runs/r1/resume', { method: 'POST', body: { b: 2, a: 1 } }));
  assert.notEqual(requestFingerprint('/runs/r1/resume', { method: 'POST', body: { a: 1 } }), requestFingerprint('/runs/r1/resume', { method: 'POST', body: { a: 2 } }));
});

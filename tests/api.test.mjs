import test from 'node:test';
import assert from 'node:assert/strict';
import { api, setCsrfToken } from '../src/api.js';

test('uncertain writes retain the key for a user retry and never auto-resend', async () => {
  const previousFetch = globalThis.fetch;
  const requests = [];
  globalThis.fetch = async (url, init) => {
    requests.push({ url, init });
    if (requests.length === 1) throw new TypeError('offline');
    return new Response('{"run_id":"run1","status":"QUEUED"}', { status: 202, headers: { 'Content-Type': 'application/json' } });
  };
  try {
    setCsrfToken('session-token');
    const options = { method: 'POST', body: { operation_ids: ['op1'] }, idempotent: true };
    await assert.rejects(api('/runs/r1/resume', options), error => error.code === 'NETWORK_ERROR');
    assert.equal(requests.length, 1);
    assert.deepEqual(await api('/runs/r1/resume', options), { run_id: 'run1', status: 'QUEUED' });
    assert.equal(requests[0].init.headers['Idempotency-Key'], requests[1].init.headers['Idempotency-Key']);
    await api('/runs/r1/resume', options);
    assert.notEqual(requests[1].init.headers['Idempotency-Key'], requests[2].init.headers['Idempotency-Key']);
    assert.equal(requests[2].init.headers['X-CSRF-Token'], 'session-token');
  } finally { globalThis.fetch = previousFetch; }
});

test('API errors preserve codes, validation fields and Chinese messages', async () => {
  const previousFetch = globalThis.fetch;
  globalThis.fetch = async () => new Response('{"error":{"code":"INVALID_INPUT","message":"缺少知识库","fields":[{"field":"dataset_ids","message":"必填"}]}}', { status: 422 });
  try {
    await assert.rejects(api('/workflows', { method: 'POST', body: {} }), error => error.code === 'INVALID_INPUT' && error.message === '缺少知识库' && error.fields[0].field === 'dataset_ids');
  } finally { globalThis.fetch = previousFetch; }
});

test('an unreadable successful response leaves the action uncertain and preserves its key', async () => {
  const previousFetch = globalThis.fetch; const keys = [];
  globalThis.fetch = async (_url, init) => { keys.push(init.headers['Idempotency-Key']); return keys.length === 1 ? new Response('<html>proxy error</html>', { status: 200 }) : new Response('{"run_id":"run2","status":"QUEUED"}', { status: 202 }); };
  try {
    await assert.rejects(api('/analyses', { method: 'POST', body: { documents: ['test-unreadable'] } }), error => error.code === 'INVALID_RESPONSE');
    await api('/analyses', { method: 'POST', body: { documents: ['test-unreadable'] } });
    assert.equal(keys[0], keys[1]);
  } finally { globalThis.fetch = previousFetch; }
});

test('server timeout preserves the key and session expiration dispatches except during restore', async () => {
  const previousFetch = globalThis.fetch, previousWindow = globalThis.window, previousCustomEvent = globalThis.CustomEvent;
  const keys = [], events = [];
  globalThis.window = { dispatchEvent: event => events.push(event.type) };
  globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
  globalThis.fetch = async (_url, init) => { keys.push(init.headers['Idempotency-Key']); return new Response('{"error":{"code":"UPSTREAM_TIMEOUT","message":"远端超时","fields":[]}}', { status: 504 }); };
  try {
    const options = { method: 'POST', body: { operation_ids: ['test-504'] } };
    await assert.rejects(api('/runs/timeout/reconcile', options));
    await assert.rejects(api('/runs/timeout/reconcile', options));
    assert.equal(keys[0], keys[1]);
    globalThis.fetch = async () => new Response('{"error":{"code":"SESSION_EXPIRED","message":"会话失效","fields":[]}}', { status: 401 });
    await assert.rejects(api('/auth/session')); assert.deepEqual(events, []);
    await assert.rejects(api('/runs')); assert.deepEqual(events, ['ops-session-expired']);
  } finally { globalThis.fetch = previousFetch; globalThis.window = previousWindow; globalThis.CustomEvent = previousCustomEvent; }
});

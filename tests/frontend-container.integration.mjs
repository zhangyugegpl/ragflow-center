// Explicit Docker integration suite; never connects to the real application or data volumes.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { setTimeout as delay } from 'node:timers/promises';

function docker(...args) {
  return execFileSync('docker', args, { encoding: 'utf8', timeout: 30000, stdio: ['ignore', 'pipe', 'pipe'] }).trim();
}

test('production frontend preserves the existing API and file transport contract', { timeout: 120000 }, async t => {
  const dockerfile = readFileSync(new URL('../deploy/frontend/Dockerfile', import.meta.url), 'utf8');
  const nodeImage = dockerfile.match(/^FROM\s+(\S+)/m)?.[1];
  assert.ok(nodeImage?.startsWith('node:'), 'The build stage must use the Node image');
  const image = process.env.OPS_FRONTEND_IMAGE || 'ragflow-center-frontend:0.1.0';
  const prefix = `ragflow-frontend-test-${process.pid}-${Date.now()}`;
  const network = `${prefix}-net`, api = `${prefix}-api`, frontend = `${prefix}-web`;
  const fixture = fileURLToPath(new URL('./fixtures/frontend-proxy-api.mjs', import.meta.url));
  const startApi = () => docker('run', '-d', '--pull', 'never', '--name', api,
    '--network', network, '--network-alias', 'api', '--mount', `type=bind,source=${fixture},target=/fixture.mjs,readonly`,
    nodeImage, 'node', '/fixture.mjs');
  let base;
  async function awaitApi(timeoutMs = 15000) {
    let error;
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      try {
        const response = await fetch(`${base}/ops/api/v1/echo`, { signal: AbortSignal.timeout(Math.min(2000, deadline - Date.now()) || 1) });
        if (response.ok) return;
        error = new Error(`API status ${response.status}`);
      } catch (failure) { error = failure; }
      await delay(250);
    }
    throw error;
  }
  try {
    docker('network', 'create', network);
    startApi();
    docker('run', '-d', '--pull', 'never', '--name', frontend, '--network', network,
      '--publish', '127.0.0.1::80', image);
    const binding = docker('port', frontend, '80/tcp');
    assert.match(binding, /^127\.0\.0\.1:\d+$/);
    base = `http://${binding}`;
    await awaitApi();

    await t.test('serves the production page and immutable assets', async () => {
      const response = await fetch(base);
      assert.equal(response.status, 200);
      assert.match(response.headers.get('cache-control'), /no-store/);
      const html = await response.text();
      assert.match(html, /<div id="app"><\/div>/);
      assert.doesNotMatch(html, /@vite\/client|\/src\/main\.js/);
      const asset = html.match(/src="(\/assets\/[^\"]+\.js)"/)?.[1];
      assert.ok(asset, 'Built JS entry is present');
      const script = await fetch(`${base}${asset}`);
      assert.equal(script.status, 200);
      assert.match(script.headers.get('cache-control'), /immutable/);
      assert.equal((await fetch(`${base}/assets/missing.js`)).status, 404);
    });

    await t.test('preserves full URI, browser headers, and session cookies', async () => {
      const origin = 'http://localhost:15173';
      const path = '/ops/api/v1/echo?name=a%20b&count=2';
      const response = await fetch(`${base}${path}`, { method: 'POST', body: '{}', headers: {
        Origin: origin, Cookie: 'ops_session=existing-session', 'X-CSRF-Token': 'csrf-test',
        'Idempotency-Key': 'same-operation', 'Content-Type': 'application/json',
      } });
      const result = await response.json();
      assert.equal(result.method, 'POST');
      assert.equal(result.url, path);
      assert.equal(result.headers.host, new URL(base).host);
      assert.equal(result.headers.origin, origin);
      assert.equal(result.headers.cookie, 'ops_session=existing-session');
      assert.equal(result.headers['x-csrf-token'], 'csrf-test');
      assert.equal(result.headers['idempotency-key'], 'same-operation');
      assert.match(response.headers.get('set-cookie'), /ops_session=synthetic-test; HttpOnly; SameSite=Lax/);
    });

    await t.test('streams multipart uploads larger than the Nginx default limit', async () => {
      const body = Buffer.concat([Buffer.from('--boundary\r\nContent-Disposition: form-data; name="file"; filename="large.bin"\r\n\r\n'),
        Buffer.alloc(2 * 1024 * 1024, 0xa5), Buffer.from('\r\n--boundary--\r\n')]);
      let finishUpload;
      const stream = new ReadableStream({ start(controller) {
        controller.enqueue(body.subarray(0, 65536));
        finishUpload = () => { controller.enqueue(body.subarray(65536)); controller.close(); };
      } });
      const uploading = fetch(`${base}/ops/api/v1/imports/run/files/file/content`, {
        method: 'PUT', body: stream, duplex: 'half', headers: { 'Content-Type': 'multipart/form-data; boundary=boundary' },
      });
      uploading.catch(() => {});
      try {
        const deadline = Date.now() + 3000;
        let progress;
        do {
          progress = await (await fetch(`${base}/ops/api/v1/progress`, { signal: AbortSignal.timeout(1000) })).json();
          if (progress.receivedBytes > 0) break;
          await delay(50);
        } while (Date.now() < deadline);
        assert.ok(progress.receivedBytes > 0, 'Backend must receive data before the browser finishes uploading');
      } finally { finishUpload(); }
      const response = await uploading;
      assert.equal(response.status, 200);
      const result = await response.json();
      assert.equal(result.method, 'PUT');
      assert.equal(result.bytes, body.length);
      assert.equal(result.sha256, createHash('sha256').update(body).digest('hex'));
    });

    await t.test('preserves binary attachments and JSON API errors', async () => {
      const response = await fetch(`${base}/ops/api/v1/download`);
      assert.equal(response.headers.get('content-disposition'), 'attachment; filename="files.zip"');
      assert.equal(Buffer.from(await response.arrayBuffer()).toString('hex'), '504b03040001020300ff80');
      const missing = await fetch(`${base}/ops/api/v1/missing`);
      assert.equal(missing.status, 404);
      assert.deepEqual(await missing.json(), { error: { code: 'NOT_FOUND' } });
      const busy = await fetch(`${base}/ops/api/v1/write-error`, { method: 'POST', body: '{}' });
      assert.equal(busy.status, 503);
      assert.deepEqual(await busy.json(), { error: { code: 'UPSTREAM_BUSY' }, writes: 1 });
      const result = await (await fetch(`${base}/ops/api/v1/echo`)).json();
      assert.equal(result.writes, 1);
    });

    await t.test('recovers backend DNS after the API container is recreated', async () => {
      const oldAddress = docker('inspect', '--format', '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}', api);
      docker('rm', '-f', api);
      // Reserve the old address so this exercises an actual address change.
      docker('run', '-d', '--pull', 'never', '--name', `${prefix}-reserve`, '--network', network,
        '--ip', oldAddress, nodeImage, 'node', '-e', 'setInterval(() => {}, 1000)');
      startApi();
      const newAddress = docker('inspect', '--format', '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}', api);
      assert.notEqual(oldAddress, newAddress);
      await awaitApi();
    });
  } finally {
    for (const name of [frontend, api, `${prefix}-reserve`]) {
      try { docker('rm', '-f', name); } catch { /* Only this suite's temporary containers. */ }
    }
    try { docker('network', 'rm', network); } catch { /* Network may not have been created. */ }
  }
});

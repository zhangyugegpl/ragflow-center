import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, reactive, ref, watch } from 'vue';

const source = (await readFile(new URL('../src/pages/ConnectionsPage.vue', import.meta.url), 'utf8')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');

function page(t, { request = async () => ({ items: [], total: 0, has_more: false }), confirm = async () => 'confirm' } = {}) {
  const calls = [], errors = [], events = [], confirmations = [];
  const bindings = { computed, reactive, ref, watch, onMounted() {}, onUnmounted() {}, defineProps: () => ({ instanceId: '', connections: [] }), defineEmits: () => event => events.push(event), api: async (path, options) => { calls.push({ path, options }); return request(path, options); }, ElMessage: { success() {} }, ElMessageBox: { confirm: async (...args) => { confirmations.push(args); return confirm(...args); } }, notifyError: error => errors.push(error) };
  const scope = effectScope();
  t.after(() => scope.stop());
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { open, form, formRef, save, page, list, ...(typeof removeConnection === 'function' ? { removeConnection } : {}), ...(typeof tlsLabel === 'function' ? { tlsLabel } : {}) }`)(...Object.values(bindings)));
  ui.formRef.value = { validate: async () => true };
  return { ...ui, calls, errors, events, confirmations };
}

test('new database form saves disabled TLS and removes an inactive CA', async t => {
  const ui = page(t);
  ui.open();
  Object.assign(ui.form, { type: 'mysql', name: '数据源', host: 'db.example', port: 3306, database: 'docs', username: 'reader', secret: 'secret', ca_bundle_name: 'hidden-ca' });
  await ui.save();
  assert.equal(ui.calls[0].options.body.config.sslmode, 'disable');
  assert.equal(ui.calls[0].options.body.config.ca_bundle_name, null);
});

test('RAGFlow forms explicitly save the default flag and legacy connections start unchecked', async t => {
  const ui = page(t);
  ui.open({ id: 'legacy', name: '旧实例', type: 'ragflow', config: { base_url: 'https://legacy.example' } });
  assert.equal(ui.form.is_default, false);
  ui.form.is_default = true;
  await ui.save();
  assert.equal(ui.calls[0].options.body.config.is_default, true);
  ui.open();
  assert.equal(ui.form.is_default, false);
  Object.assign(ui.form, { name: '新实例', base_url: 'https://new.example', secret: 'secret' });
  await ui.save();
  assert.equal(ui.calls[2].options.body.config.is_default, false);
});

test('editing a default RAGFlow preserves its flag while other connection types omit it', async t => {
  const ui = page(t);
  ui.open({ id: 'default', name: '默认实例', type: 'ragflow', config: { base_url: 'https://ragflow.example', is_default: true } });
  await ui.save();
  assert.equal(ui.calls[0].options.body.config.is_default, true);
  ui.open();
  Object.assign(ui.form, { type: 'model', name: '模型', base_url: 'https://model.example', model: 'model', is_default: true, secret: 'secret' });
  await ui.save();
  assert.equal(Object.hasOwn(ui.calls[2].options.body.config, 'is_default'), false);
});

test('legacy database editing preserves strict TLS and explicit modes keep their CA', async t => {
  const ui = page(t);
  ui.open({ id: 'legacy', name: '旧连接', type: 'postgresql', config: { host: 'db.example', port: 5432, database: 'docs', username: 'reader', ca_bundle_name: 'company-ca' } });
  await ui.save();
  assert.equal(ui.calls[0].options.body.config.sslmode, 'verify-full');
  assert.equal(ui.calls[0].options.body.config.ca_bundle_name, 'company-ca');
  ui.form.sslmode = 'verify-ca';
  await ui.save();
  assert.equal(ui.calls[2].options.body.config.sslmode, 'verify-ca');
});

test('HTTP connections default to verification and only send CA for verified HTTPS', async t => {
  const ui = page(t);
  ui.open();
  Object.assign(ui.form, { name: '知识库', base_url: 'https://ragflow.example', secret: 'secret', ca_bundle_name: 'company-ca' });
  await ui.save();
  assert.equal(ui.calls[0].options.body.config.verify_tls, true);
  assert.equal(ui.calls[0].options.body.config.ca_bundle_name, 'company-ca');
  ui.form.verify_tls = false;
  await ui.save();
  assert.equal(ui.calls[2].options.body.config.ca_bundle_name, null);
  ui.form.verify_tls = true;
  ui.form.base_url = 'http://ragflow.example';
  await ui.save();
  assert.equal(ui.calls[4].options.body.config.ca_bundle_name, null);
});

test('connection list describes the effective database and HTTP TLS modes', t => {
  const ui = page(t);
  assert.equal(ui.tlsLabel?.({ type: 'mysql', config: { sslmode: 'require' } }), '仅加密，不校验证书');
  assert.equal(ui.tlsLabel?.({ type: 'postgresql', config: {} }), '加密并验证 CA 和主机名');
  assert.equal(ui.tlsLabel?.({ type: 'ragflow', config: { base_url: 'http://ragflow.example', verify_tls: true } }), '未启用 TLS/SSL（HTTP）');
  assert.equal(ui.tlsLabel?.({ type: 'model', config: { base_url: 'https://model.example', verify_tls: false } }), '仅加密，不校验证书');
});

test('deleting the last connection on a page confirms its name and reloads the previous page', async t => {
  const row = { id: 'empty/instance', name: '测试实例' };
  const ui = page(t);
  ui.page.value = 2;
  ui.list.value = { items: [row], total: 21, has_more: false };
  await ui.removeConnection?.(row);
  assert.equal(ui.calls[0]?.path, '/connections/empty%2Finstance');
  assert.equal(ui.calls[0]?.options.method, 'DELETE');
  assert.match(ui.confirmations[0][0], /测试实例/);
  assert.equal(ui.calls[1].options.query.page, 1);
  assert.equal(ui.page.value, 1);
  assert.deepEqual(ui.events, ['connections-changed']);
});

test('canceling connection deletion leaves the list intact without errors', async t => {
  for (const action of ['cancel', 'close']) {
    const ui = page(t, { confirm: async () => { throw action; } });
    await ui.removeConnection?.({ id: 'kept', name: '保留连接' });
    assert.equal(ui.confirmations.length, 1);
    assert.deepEqual(ui.calls, []);
    assert.deepEqual(ui.errors, []);
    assert.deepEqual(ui.events, []);
  }
});

test('connection deletion reports reference conflicts without changing the page or list', async t => {
  const conflict = Object.assign(new Error('连接仍被工作流引用'), { status: 409, code: 'CONNECTION_IN_USE' });
  const ui = page(t, { request: async () => { throw conflict; } });
  ui.page.value = 2;
  await ui.removeConnection?.({ id: 'used', name: '在用连接' });
  assert.equal(ui.errors[0], conflict);
  assert.equal(ui.page.value, 2);
  assert.equal(ui.calls.length, 1);
  assert.deepEqual(ui.events, []);
});

import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, nextTick, reactive, ref, watch } from 'vue';

const source = (await readFile(new URL('../src/App.vue', import.meta.url), 'utf8')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
function shell(t, responses, hash = '') {
  const bindings = { computed, nextTick, reactive, ref, watch, defineAsyncComponent: fn => fn, onMounted() {}, onUnmounted() {}, location: { hash }, isDemo: false, zhCn: {}, readAppearance: () => 'light', setAppearance: value => value, api: async () => ({}), setCsrfToken() {}, notifyError: error => { throw error; }, allPages: async () => responses.shift() };
  for (const icon of ['Connection', 'SetUp', 'Files', 'DocumentChecked', 'SwitchButton', 'Menu', 'Grid', 'DataAnalysis', 'Download', 'Setting', 'Sunny', 'Moon', 'Bell']) bindings[icon] = icon;
  const scope = effectScope();
  t.after(() => scope.stop());
  return scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { connections, instanceId, loadConnections, pageEvents, pageProps, current, pages, nav, openRunId, onHash, location, restoreTarget: typeof restoreTarget === 'function' ? restoreTarget : undefined }`)(...Object.values(bindings)));
}
const a = { id: 'a', type: 'ragflow', config: {} };
const b = { id: 'b', type: 'ragflow', config: { is_default: true } };

test('session restoration selects the saved default before list order and ignores other service types', async t => {
  const ui = shell(t, [[{ id: 'model', type: 'model', config: { is_default: true } }, a, b]]);
  await ui.loadConnections();
  assert.equal(ui.instanceId.value, 'b');
});

test('refresh keeps a manual instance selection and uses the default if that instance disappears', async t => {
  const ui = shell(t, [[a, b], [a, b], [b]]);
  await ui.loadConnections();
  ui.instanceId.value = 'a';
  await ui.loadConnections();
  assert.equal(ui.instanceId.value, 'a');
  await ui.loadConnections();
  assert.equal(ui.instanceId.value, 'b');
});

test('saving a changed default switches to it while unrelated saves preserve a manual selection', async t => {
  const ui = shell(t, [[a, b], [a, b], [{ ...a, config: { is_default: true } }, { ...b, config: { is_default: false } }]]);
  await ui.loadConnections();
  ui.instanceId.value = 'a';
  await ui.pageEvents.value['connections-changed']();
  assert.equal(ui.instanceId.value, 'a');
  ui.instanceId.value = 'b';
  await ui.pageEvents.value['connections-changed']();
  assert.equal(ui.instanceId.value, 'a');
});

test('a legacy instance list without a default keeps the first usable RAGFlow instance', async t => {
  const ui = shell(t, [[{ id: 'model', type: 'model', config: {} }, a]]);
  await ui.loadConnections();
  assert.equal(ui.instanceId.value, 'a');
});

test('analysis, downloads and notifications receive the shared instance context', t => {
  const ui = shell(t, []);
  assert.deepEqual(ui.nav.map(item => item.id), ['connections', 'workflows', 'parsing', 'runs', 'analysis', 'downloads', 'notifications']);
  assert.equal(typeof ui.pages.analysis, 'function');
  assert.equal(typeof ui.pages.downloads, 'function');
  ui.instanceId.value = 'a';
  ui.connections.value = [a];
  for (const page of ['analysis', 'downloads', 'notifications']) {
    ui.current.value = page;
    assert.deepEqual(ui.pageProps.value, { instanceId: 'a', connections: [a] });
    if (page !== 'downloads') assert.equal(typeof ui.pageEvents.value.run, 'function');
    else assert.deepEqual(ui.pageEvents.value, {}, 'the read-only download page does not emit workflow run events');
  }
});

test('notification deep links survive login loading and open the run in its original instance', async t => {
  const ui = shell(t, [[a, b]], '#runs?run_id=run%2F42&instance_id=a');
  assert.equal(ui.current.value, 'runs'); await ui.loadConnections();
  assert.equal(typeof ui.restoreTarget, 'function'); await ui.restoreTarget(); await nextTick();
  assert.equal(ui.instanceId.value, 'a'); assert.equal(ui.openRunId.value, 'run/42');
});

test('legacy page hashes still navigate without a run target', t => {
  const ui = shell(t, [], '#parsing'); assert.equal(ui.current.value, 'parsing'); assert.equal(ui.openRunId.value, '');
});

test('the skip-to-content fragment keeps the current page', t => {
  const ui = shell(t, [], '#parsing'); ui.location.hash = '#main-content'; ui.onHash(); assert.equal(ui.current.value, 'parsing');
});

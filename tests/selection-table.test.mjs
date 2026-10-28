import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, reactive, ref, watch } from 'vue';
import { retryBody, rowIdentity, uniqueRows } from '../src/selection.mjs';

const source = (await readFile(new URL('../src/components/SelectionTable.vue', import.meta.url), 'utf8')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
function table(t, initial = {}) {
  const props = reactive({ data: [], scope: 'first', selected: null, allMatching: false, serverSelection: false, selectable: () => true, rowKey: rowIdentity, paginate: false, ...initial });
  const errors = [], events = [];
  const bindings = { computed, ref, watch, rowIdentity, uniqueRows, notifyError: error => errors.push(error), defineOptions() {}, defineExpose() {}, defineProps: () => props, defineEmits: () => (event, value) => { events.push([event, value]); if (event === 'update:allMatching') props.allMatching = value; } };
  const scope = effectScope(); t.after(() => scope.stop());
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { clear, selectAll, toggle, togglePage, chosen, checked, page, pageSize, visible, selecting }`)(...Object.values(bindings)));
  return { ...ui, props, errors, events };
}

test('selection persists across pages and the current-page checkbox never clears other pages', t => {
  const first = { id: 'first' }, second = { id: 'second' };
  const ui = table(t, { data: [first] });
  ui.togglePage(true);
  ui.props.data = [second]; ui.togglePage(true);
  assert.deepEqual(ui.chosen.value.map(row => row.id), ['first', 'second']);
  ui.togglePage(false);
  assert.deepEqual(ui.chosen.value.map(row => row.id), ['first']);
  ui.props.data = [first]; assert.equal(ui.checked(ui.props.data[0]), true);
});

test('select all includes more than 1000 rows, applies eligibility, and clears on a new filter', async t => {
  const rows = Array.from({ length: 1507 }, (_, id) => ({ id, eligible: id % 2 === 0 }));
  const ui = table(t, { data: rows.slice(0, 20), loadAll: async () => rows, selectable: row => row.eligible });
  await ui.selectAll();
  assert.equal(ui.chosen.value.length, 754);
  assert.equal(ui.chosen.value.at(-1).id, 1506);
  ui.props.scope = 'other filter';
  assert.equal(ui.chosen.value.length, 0);
});

test('a late select-all result cannot restore selection after its context changes', async t => {
  let resolve;
  const ui = table(t, { loadAll: () => new Promise(done => { resolve = done; }) });
  const pending = ui.selectAll(); ui.props.scope = 'different instance';
  resolve([{ id: 'stale' }]); await pending;
  assert.deepEqual(ui.chosen.value, []);
  assert.equal(ui.selecting.value, false);
});

test('operation all-matching selection stays on the server and sends only active filters', async t => {
  let fetched = false;
  const ui = table(t, { serverSelection: true, loadAll: async () => { fetched = true; return []; } });
  await ui.selectAll();
  assert.equal(fetched, false);
  assert.equal(ui.props.allMatching, true);
  assert.deepEqual(retryBody([], true, { step: 'upload', status: 'FAILED', file_id: '', document_id: null }), { all_matching: true, filters: { step: 'upload', status: 'FAILED' } });
  ui.clear(); assert.equal(ui.props.allMatching, false);
  assert.deepEqual(retryBody([{ id: 'operation' }], false, {}), { operation_ids: ['operation'] });
});

test('local previews paginate at 20, 50 and 100 without changing selection', t => {
  const data = Array.from({ length: 105 }, (_, id) => ({ id }));
  const ui = table(t, { data, paginate: true });
  assert.equal(ui.visible.value.length, 20);
  ui.toggle(ui.visible.value[0], true); ui.pageSize.value = 50;
  assert.equal(ui.visible.value.length, 50);
  ui.pageSize.value = 100; ui.page.value = 2;
  assert.equal(ui.visible.value.length, 5);
  assert.equal(ui.chosen.value.length, 1);
});

test('row identity keeps equal-name documents in different datasets distinct and handles editable previews', () => {
  assert.notEqual(rowIdentity({ dataset_id: 'one', document_id: 'doc' }), rowIdentity({ dataset_id: 'two', document_id: 'doc' }));
  const preview = { field: 'before' }; const key = rowIdentity(preview);
  preview.field = 'after'; assert.equal(rowIdentity(preview), key);
  assert.equal(uniqueRows([preview, preview, { field: 'after' }]).length, 2);
});
test('controlled current-page selection emits one full update before its parent applies v-model', t => {
  const rows = [{ id: 'first' }, { id: 'second' }, { id: 'third' }];
  const ui = table(t, { data: rows, selected: [{ id: 'previous page' }] });
  ui.togglePage(true);
  const updates = ui.events.filter(([event]) => event === 'update:selected');
  assert.equal(updates.length, 1);
  assert.deepEqual(updates[0][1].map(row => row.id), ['previous page', 'first', 'second', 'third']);
  ui.props.selected = updates[0][1]; ui.togglePage(false);
  assert.deepEqual(ui.events.at(-1)[1].map(row => row.id), ['previous page']);
});

test('server all-matching only marks eligible rows, preserving successful operations unchecked', async t => {
  const failed = { id: 'failed', retry_allowed: true }, success = { id: 'success', retry_allowed: false };
  const ui = table(t, { data: [failed, success], serverSelection: true, selectable: row => row.retry_allowed });
  await ui.selectAll();
  assert.equal(ui.checked(failed), true);
  assert.equal(ui.checked(success), false);
});
test('compiled Vue component resolves its default rowKey as a function and selects distinct real row IDs', async () => {
  const { parse, compileScript } = await import('@vue/compiler-sfc');
  const { createSSRApp, h } = await import('vue');
  const { renderToString } = await import('vue/server-renderer');
  const descriptor = parse(await readFile(new URL('../src/components/SelectionTable.vue', import.meta.url), 'utf8')).descriptor;
  const compiled = compileScript(descriptor, { id: 'selection-props-regression' }).content.replace(/^import .+$/gm, '').replace('export default', 'return');
  const bindings = { computed, ref, watch, notifyError() {}, rowIdentity, uniqueRows, Pager: {} };
  const component = Function(...Object.keys(bindings), compiled)(...Object.values(bindings));
  let state, actualKey;
  const originalSetup = component.setup;
  component.setup = (props, context) => { actualKey = props.rowKey; state = originalSetup(props, context); return () => h('div', 'selection'); };
  const rows = Array.from({ length: 20 }, (_, id) => ({ id: `workflow-${id}` }));
  await renderToString(createSSRApp(component, { data: rows }));
  assert.equal(typeof actualKey, 'function');
  assert.equal(state.key(rows[0]), 'workflow-0');
  assert.equal(state.key(rows[19]), 'workflow-19');
  state.togglePage(true);
  assert.equal(state.chosen.value.length, 20);
  assert.equal(state.checked({ id: 'next-page-workflow' }), false);
});
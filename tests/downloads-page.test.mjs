import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, ref, watch } from 'vue';

const source = (await readFile(new URL('../src/pages/DownloadsPage.vue', import.meta.url), 'utf8').catch(() => '<script setup></script>')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
function page(t, request) {
  const props = { instanceId: '' }, calls = [], saved = [], errors = [];
  const scope = effectScope(); t.after(() => scope.stop());
  const bindings = { ref, computed, watch, onUnmounted() {}, defineProps: () => props, api: async (path, options) => { calls.push({ path, options }); return request(path, options); }, allPages: async () => [], notifyError: e => errors.push(e), formatBytes: x => x, formatTime: x => x, ElMessage: { success() {}, warning() {} }, URL: { createObjectURL: () => 'blob:qa', revokeObjectURL() {} }, document: { createElement: () => ({ style: {}, click() { saved.push(this.download); }, remove() {} }), body: { appendChild() {} } }, setTimeout: () => 0, AbortController };
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { ${['loadFolders','selectFolder','exportSelection','exportAll','downloadOne','searchFiles'].map(name => `${name}: typeof ${name} === 'function' ? ${name} : undefined`).join(',')}, ...(typeof selected !== 'undefined' ? { selected, folderId, files, fileSearch } : {}) }`)(...Object.values(bindings)));
  props.instanceId = 'one';
  return { ...ui, calls, saved, errors };
}
const result = items => ({ items, total: items.length, has_more: false, page: 1, page_size: 20 });

test('download selection exports exactly the selected file IDs in the active batch', async t => {
  const ui = page(t, async path => path.endsWith('/archive') ? { blob: new Blob(['zip']), filename: '批次.zip' } : result([]));
  assert.equal(typeof ui.selectFolder, 'function');
  await ui.selectFolder({ id: 'batch', name: 'batch' });
  ui.selected.value = [{ id: 'from-page-1' }, { id: 'from-page-3' }];
  await ui.exportSelection();
  const request = ui.calls.find(call => call.path.endsWith('/archive'));
  assert.deepEqual(request.options.body, { instance_id: 'one', file_ids: ['from-page-1', 'from-page-3'] });
  assert.deepEqual(ui.saved, ['批次.zip']);
});

test('whole-batch download uses server selection and retains JSON errors', async t => {
  const failure = Object.assign(new Error('文件缺失'), { code: 'FILE_UNAVAILABLE' });
  const ui = page(t, async path => { if (path.endsWith('/archive')) throw failure; return result([]); });
  assert.equal(typeof ui.exportAll, 'function');
  await ui.selectFolder({ id: 'batch', name: 'batch' });
  await ui.exportAll();
  assert.deepEqual(ui.calls.find(call => call.path.endsWith('/archive')).options.body, { instance_id: 'one', all: true });
  assert.deepEqual(ui.errors, [failure]);
  assert.deepEqual(ui.saved, []);
});

test('changing batch invalidates the previous file response and clears cross-page selection', async t => {
  let finishFirst;
  const ui = page(t, path => path.includes('/first/') ? new Promise(resolve => { finishFirst = resolve; }) : Promise.resolve(result([{ id: 'second-file' }])));
  assert.equal(typeof ui.selectFolder, 'function');
  const old = ui.selectFolder({ id: 'first', name: 'first' });
  ui.selected.value = [{ id: 'old-selection' }];
  await ui.selectFolder({ id: 'second', name: 'second' });
  finishFirst(result([{ id: 'first-file' }])); await old;
  assert.equal(ui.folderId.value, 'second');
  assert.deepEqual(ui.selected.value, []);
  assert.deepEqual(ui.files.value.items.map(item => item.id), ['second-file']);
});

test('a batch change aborts its pending export instead of saving it into the new scope', async t => {
  let finishExport, signal;
  const ui = page(t, (path, options) => path.endsWith('/archive') ? new Promise(resolve => { finishExport = resolve; signal = options.signal; }) : Promise.resolve(result([])));
  await ui.selectFolder({ id: 'first', name: 'first' });
  const exporting = ui.exportAll();
  await ui.selectFolder({ id: 'second', name: 'second' });
  assert.equal(signal.aborted, true);
  finishExport({ blob: new Blob(['zip']), filename: 'old.zip' }); await exporting;
  assert.deepEqual(ui.saved, []);
});

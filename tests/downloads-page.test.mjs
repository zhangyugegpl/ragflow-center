import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, ref, watch } from 'vue';

const source = (await readFile(new URL('../src/pages/DownloadsPage.vue', import.meta.url), 'utf8').catch(() => '<script setup></script>')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
function page(t, request, confirm = async () => 'confirm') {
  const props = { instanceId: '' }, calls = [], saved = [], errors = [], confirmations = [];
  const scope = effectScope(); t.after(() => scope.stop());
  const bindings = { ref, computed, watch, onUnmounted() {}, defineProps: () => props, api: async (path, options) => { calls.push({ path, options }); return request(path, options); }, allPages: async () => [], notifyError: e => errors.push(e), formatBytes: x => x, formatTime: x => x, ElMessage: { success() {}, warning() {} }, ElMessageBox: { confirm: async (...args) => { confirmations.push(args); return confirm(...args); } }, URL: { createObjectURL: () => 'blob:qa', revokeObjectURL() {} }, document: { createElement: () => ({ style: {}, click() { saved.push(this.download); }, remove() {} }), body: { appendChild() {} } }, setTimeout: () => 0, AbortController };
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { ${['loadFolders','selectFolder','exportSelection','exportAll','downloadOne','searchFiles','deleteBatch','deleteSelection','deleteOne'].map(name => `${name}: typeof ${name} === 'function' ? ${name} : undefined`).join(',')}, ...(typeof selected !== 'undefined' ? { selected, folderId, files, fileSearch, folderPage, filePage } : {}), ...(typeof deleting !== 'undefined' ? { deleting } : {}) }`)(...Object.values(bindings)));
  props.instanceId = 'one';
  return { ...ui, props, calls, saved, errors, confirmations };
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

test('deleting selected files confirms the batch and sends exactly the cross-page selection', async t => {
  const ui = page(t, async (_path, options) => options?.method === 'DELETE'
    ? { deleted_file_ids: ['page-1', 'page-3'], deleted_count: 2, folder_deleted: false } : result([]));
  assert.equal(typeof ui.deleteSelection, 'function');
  await ui.selectFolder({ id: 'batch/id', name: '月度报告' });
  ui.selected.value = [{ id: 'page-1' }, { id: 'page-3' }];
  await ui.deleteSelection();
  const request = ui.calls.find(call => call.options?.method === 'DELETE');
  assert.deepEqual(request, { path: '/downloads/folders/batch%2Fid', options: { method: 'DELETE', body: { instance_id: 'one', file_ids: ['page-1', 'page-3'] } } });
  assert.match(ui.confirmations[0][0], /月度报告/);
  assert.match(ui.confirmations[0][0], /2/);
  assert.match(ui.confirmations[0][0], /RAGFlow/);
  assert.deepEqual(ui.selected.value, []);
  assert.deepEqual(ui.errors, []);
});

test('whole-batch deletion always uses all=true rather than the current filename filter', async t => {
  const ui = page(t, async (_path, options) => options?.method === 'DELETE'
    ? { deleted_file_ids: ['one'], deleted_count: 1, folder_deleted: true } : result([]));
  assert.equal(typeof ui.deleteBatch, 'function');
  await ui.selectFolder({ id: 'batch', name: '整批目录', file_count: 51 });
  ui.fileSearch.value = 'only-one-name';
  await ui.deleteBatch();
  const request = ui.calls.find(call => call.options?.method === 'DELETE');
  assert.deepEqual(request.options.body, { instance_id: 'one', all: true });
  assert.match(ui.confirmations[0][0], /51/);
});

test('canceling deletion keeps the inventory and selected files unchanged', async t => {
  const ui = page(t, async () => result([]), async () => { throw 'cancel'; });
  assert.equal(typeof ui.deleteSelection, 'function');
  await ui.selectFolder({ id: 'batch', name: '保留目录' });
  ui.selected.value = [{ id: 'keep' }];
  await ui.deleteSelection();
  assert.equal(ui.calls.some(call => call.options?.method === 'DELETE'), false);
  assert.deepEqual(ui.selected.value, [{ id: 'keep' }]);
  assert.deepEqual(ui.errors, []);
  assert.equal(ui.deleting.value, '');
});

test('a missing file can be deleted while deletion errors preserve the selection', async t => {
  const error = new Error('文件仍被活动任务使用');
  const ui = page(t, async (_path, options) => { if (options?.method === 'DELETE') throw error; return result([]); });
  assert.equal(typeof ui.deleteOne, 'function');
  await ui.selectFolder({ id: 'batch', name: '目录' });
  ui.selected.value = [{ id: 'missing', available: false }];
  await ui.deleteOne(ui.selected.value[0]);
  assert.deepEqual(ui.calls.find(call => call.options?.method === 'DELETE').options.body.file_ids, ['missing']);
  assert.deepEqual(ui.selected.value, [{ id: 'missing', available: false }]);
  assert.deepEqual(ui.errors, [error]);
});

test('changing instance while the delete confirmation is open cannot delete in the new scope', async t => {
  let finish;
  const ui = page(t, async () => result([]), () => new Promise(resolve => { finish = resolve; }));
  assert.equal(typeof ui.deleteBatch, 'function');
  await ui.selectFolder({ id: 'old-batch', name: '旧目录' });
  const removing = ui.deleteBatch();
  ui.props.instanceId = 'two';
  finish('confirm');
  await removing;
  assert.equal(ui.calls.some(call => call.options?.method === 'DELETE'), false);
});

test('a pending deletion prevents duplicate requests and clears its busy state after completion', async t => {
  let finish;
  const ui = page(t, async (_path, options) => options?.method === 'DELETE'
    ? new Promise(resolve => { finish = resolve; }) : result([]));
  assert.equal(typeof ui.deleteSelection, 'function');
  await ui.selectFolder({ id: 'batch', name: '目录' });
  ui.selected.value = [{ id: 'one' }];
  const first = ui.deleteSelection();
  await new Promise(resolve => setImmediate(resolve));
  await ui.deleteSelection();
  assert.equal(ui.calls.filter(call => call.options?.method === 'DELETE').length, 1);
  finish({ deleted_file_ids: ['one'], deleted_count: 1, folder_deleted: true });
  await first;
  assert.equal(ui.deleting.value, '');
});

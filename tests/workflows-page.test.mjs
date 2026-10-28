import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, nextTick, ref, watch } from 'vue';
import * as workflow from '../src/workflow.mjs';

const source = (await readFile(new URL('../src/pages/WorkflowsPage.vue', import.meta.url), 'utf8')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
function editor(t, request = async () => ({ items: [], total: 0, has_more: false }), confirm = async () => 'confirm') {
  const requests = [], errors = [], confirmations = [], events = [], props = { instanceId: '', connections: [] };
  const bindings = { ...workflow, computed, nextTick, ref, watch, onBeforeUnmount() {}, defineProps: () => props, defineEmits: () => (...args) => events.push(args), allPages: async (path, query) => { const result = []; for (let page = 1; ; page++) { const options = { query: { ...query, page, page_size: 100 } }; requests.push({ path, options }); const value = await request(path, options); result.push(...value.items); if (!value.has_more) return result; } }, api: async (path, options) => { requests.push({ path, options }); return request(path, options); }, ElMessage: { success() {}, warning() {} }, ElMessageBox: { confirm: async (...args) => { confirmations.push(args); return confirm(...args); } }, notifyError: error => errors.push(error) };
  const scope = effectScope();
  t.after(() => scope.stop());
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { blankWorkflow, form, editing, parametersText, payload, previewSQL, preview, previewBusy, rows, page, pickerKind, pickerOpen, pickerSelected, pickerRows, pickerPage, pickerSize, pickerSearch, localFolders, localFolderId, loadLocalFolders, changeLocalFolder, loadPicker, selectAllPicker, applyPicker, runWorkflow, runValues, openRun, startRun, ...(typeof removeWorkflow === 'function' ? { removeWorkflow } : {}), ...(typeof changeIncrementalMode === 'function' ? { changeIncrementalMode } : {}) }`)(...Object.values(bindings)));
  return { ...ui, requests, errors, confirmations, events, props };
}

test('new SQL editors default to an explicit automatic time parameter without inventing an initial date', t => {
  const ui = editor(t);
  assert.equal(ui.form.value.source.time_parameter, 'last_run_time');
  assert.deepEqual(ui.form.value.source.parameters, {});
  ui.parametersText.value = '{"last_run_time":"2026-01-01 00:00:00.123456789+08:00","tenant":42}';
  const value = ui.payload();
  assert.equal(value.source.start_at, undefined);
  assert.equal(value.source.parameters.last_run_time, '2026-01-01 00:00:00.123456789+08:00');
  assert.equal(value.source.parameters.tenant, 42);
});

test('automatic SQL previews carry the time parameter and source timezone without changing the initial value', async t => {
  const ui = editor(t);
  Object.assign(ui.form.value.source, { connection_id: 'conn_pg', sql: 'SELECT id FROM source_docs WHERE updated_at >= :last_run_time' });
  ui.parametersText.value = '{"last_run_time":"2026-01-01 00:00:00.123456789","tenant":42}';
  await ui.previewSQL();
  assert.equal(ui.requests[0].options.body.time_parameter, 'last_run_time');
  assert.equal(ui.requests[0].options.body.timezone, 'Asia/Shanghai');
  assert.equal(ui.requests[0].options.body.parameters.last_run_time, '2026-01-01 00:00:00.123456789');
  ui.changeIncrementalMode(false);
  await ui.previewSQL();
  assert.equal(ui.requests[1].options.body.time_parameter, undefined);
});

test('SQL backfill accepts a datetime without an offset and submits every fractional digit unchanged', async t => {
  const ui = editor(t, async () => ({ run_id: 'backfill-run' }));
  ui.runWorkflow.value = { id: 'sql', source: { type: 'sql', time_parameter: 'last_run_time', timezone: 'UTC' } };
  for (const value of ['2026-10-01 00:00:00', '2026-10-01 00:00:00.123456789', '2026-10-01T00:00:00.123456+08:00']) {
    ui.runValues.value.start_at_override = value;
    await ui.startRun();
    assert.deepEqual(ui.requests.at(-1), { path: '/workflows/sql/runs', options: { method: 'POST', body: { start_at_override: value }, idempotent: true } });
  }
  assert.deepEqual(ui.errors, []);
  assert.equal(ui.runWorkflow.value.source.timezone, 'UTC');
});

test('legacy editors switch incremental mode only through the explicit action and keep locked identities', t => {
  const ui = editor(t);
  delete ui.form.value.source.time_parameter;
  ui.form.value.source.mapping.updated_at = 'updated_at';
  ui.form.value.source.start_at = '2026-01-01T00:00:00.123456+08:00';
  assert.equal(ui.payload().source.time_parameter, undefined);
  assert.equal(ui.payload().source.start_at, '2026-01-01T00:00:00.123456+08:00');
  ui.changeIncrementalMode?.(true);
  assert.equal(ui.payload().source.time_parameter, 'last_run_time');
  assert.equal(ui.payload().source.start_at, undefined);
  ui.editing.value = { identity_locked: true };
  ui.changeIncrementalMode?.(false);
  assert.equal(ui.payload().source.time_parameter, 'last_run_time');
  ui.editing.value = null;
  ui.changeIncrementalMode?.(false);
  assert.equal(ui.payload().source.time_parameter, undefined);
});

const changeTimeSettings = [
  ui => { ui.form.value.source.time_parameter = 'after_time'; },
  ui => { ui.form.value.source.timezone = 'UTC'; },
  ui => ui.changeIncrementalMode(false),
];
const previewResult = { columns: [{ name: 'id' }], rows: [{ id: 1 }], mapping_valid: true, issues: [], truncated: false };

test('changing automatic time settings invalidates a completed SQL preview', async t => {
  for (const change of changeTimeSettings) {
    const ui = editor(t, async () => previewResult);
    Object.assign(ui.form.value.source, { connection_id: 'conn_pg', sql: 'SELECT id FROM source_docs WHERE updated_at >= :last_run_time' });
    await nextTick();
    await ui.previewSQL();
    assert.equal(ui.preview.value.mapping_valid, true);
    change(ui);
    await nextTick();
    assert.equal(ui.preview.value, null);
  }
});

test('changing automatic time settings prevents an in-flight SQL preview from restoring stale results', async t => {
  for (const change of changeTimeSettings) {
    let respond;
    const ui = editor(t, () => new Promise(resolve => { respond = resolve; }));
    Object.assign(ui.form.value.source, { connection_id: 'conn_pg', sql: 'SELECT id FROM source_docs WHERE updated_at >= :last_run_time' });
    await nextTick();
    const pending = ui.previewSQL();
    assert.equal(ui.previewBusy.value, true);
    change(ui);
    await nextTick();
    const busyAfterChange = ui.previewBusy.value;
    respond(previewResult);
    await pending;
    assert.equal(busyAfterChange, false);
    assert.equal(ui.preview.value, null);
  }
});

test('workflow deletion confirms its name, reloads and moves back from an empty final page', async t => {
  const ui = editor(t);
  ui.props.instanceId = 'instance';
  ui.page.value = 2;
  ui.rows.value = [{ id: 'workflow/id', name: '目录归集' }];
  await ui.removeWorkflow?.(ui.rows.value[0]);
  assert.equal(ui.requests[0]?.options.method, 'DELETE');
  assert.equal(ui.requests[0].path, '/workflows/workflow%2Fid');
  assert.match(ui.confirmations[0][0], /目录归集/);
  assert.match(ui.confirmations[0][0], /保留/);
  assert.equal(ui.page.value, 1);
  assert.equal(ui.requests[1].path, '/workflows');
});

test('workflow deletion cancellation and reference conflicts leave configuration intact', async t => {
  const canceled = editor(t, undefined, async () => { throw 'cancel'; });
  await canceled.removeWorkflow?.({ id: 'kept', name: '保留任务' });
  assert.equal(canceled.confirmations.length, 1);
  assert.deepEqual(canceled.requests, []);
  assert.deepEqual(canceled.errors, []);
  const conflict = Object.assign(new Error('仍有活动运行'), { status: 409 });
  const busy = editor(t, async () => { throw conflict; });
  busy.props.instanceId = 'instance';
  busy.page.value = 2;
  await busy.removeWorkflow?.({ id: 'busy', name: '运行中任务' });
  assert.equal(busy.errors[0], conflict);
  assert.equal(busy.page.value, 2);
  assert.equal(busy.requests.length, 1);
});

test('local folder selection fetches every page and selected IDs drive the current run without changing saved input', async t => {
  const files = Array.from({ length: 1205 }, (_, i) => ({ id: `file-${i}`, instance_id: 'instance', receive_status: 'RECEIVED' }));
  const ui = editor(t, async (path, { query = {}, body } = {}) => {
    if (path === '/local-folders') return { items: [{ id: 'opaque-folder', name: 'downloaded folder', file_count: files.length }], page: query.page, total: 1, has_more: false };
    if (path === '/local-folders/opaque-folder/files') { const offset = (query.page - 1) * query.page_size; return { items: files.slice(offset, offset + query.page_size), page: query.page, total: files.length, has_more: offset + query.page_size < files.length }; }
    if (path === '/workflows/local/runs') return { run_id: 'same-accepted-run' };
    return { items: [], total: 0, has_more: false };
  });
  ui.runWorkflow.value = { id: 'local', instance_id: 'instance', steps: ['upload'], source: { type: 'local_files', file_ids: ['saved-file'] } };
  ui.runValues.value = { file_ids: ['saved-file'], remote_file_ids: [], start_at_override: '' };
  ui.pickerKind.value = 'local-run'; ui.pickerOpen.value = true;
  await ui.loadLocalFolders();
  assert.equal(ui.localFolderId.value, 'opaque-folder');
  assert.equal(ui.requests[0].options.query.instance_id, 'instance');
  assert.equal(ui.requests[1].options.query.page_size, 20);
  await ui.selectAllPicker();
  assert.equal(ui.pickerSelected.value.length, 1205);
  assert.equal(ui.pickerSelected.value.at(-1), 'file-1204');
  ui.applyPicker(); await ui.startRun();
  const sent = ui.requests.find(item => item.path === '/workflows/local/runs');
  assert.equal(sent.options.body.file_ids.length, 1205);
  assert.deepEqual(ui.runWorkflow.value.source.file_ids, ['saved-file']);
  assert.deepEqual(ui.events.at(-1), ['run', 'same-accepted-run']);
});

test('changing local folders clears selections before loading another folder', async t => {
  const ui = editor(t);
  ui.pickerKind.value = 'local-config'; ui.localFolderId.value = 'other-folder'; ui.pickerSelected.value = ['hidden-file'];
  ui.changeLocalFolder();
  assert.deepEqual(ui.pickerSelected.value, []);
  assert.equal(ui.requests[0].path, '/local-folders/other-folder/files');
});

test('automatic metadata SQL uses the workflow run endpoint while legacy SQL retains its preview entry', async t => {
  const workflow = { id: 'metadata', source: { type: 'metadata_sql' }, execution_mode: 'automatic', instance_id: 'instance' };
  const ui = editor(t, async path => path === '/workflows/metadata' ? workflow : { run_id: 'auto-run' });
  await ui.openRun(workflow); await ui.startRun();
  assert.equal(ui.requests[1].path, '/workflows/metadata/runs');
  assert.deepEqual(ui.events.at(-1), ['run', 'auto-run']);
  delete workflow.execution_mode;
  await ui.openRun(workflow);
  assert.equal(ui.events.at(-1)[0], 'metadata');
});
test('changing the local folder page invalidates all-select before the new folder response arrives', async t => {
  let finishFiles, finishFolders;
  const ui = editor(t, (path) => {
    if (path === '/local-folders/old/files') return new Promise(resolve => { finishFiles = resolve; });
    if (path === '/local-folders') return new Promise(resolve => { finishFolders = resolve; });
    return Promise.resolve({ items: [], page: 1, total: 0, has_more: false });
  });
  ui.form.value.steps = ['upload']; ui.form.value.source = { type: 'local_files', file_ids: [] };
  ui.pickerKind.value = 'local-config'; ui.pickerOpen.value = true; ui.localFolderId.value = 'old';
  const selecting = ui.selectAllPicker();
  const changing = ui.loadLocalFolders(2);
  finishFiles({ items: [{ id: 'old-file', receive_status: 'RECEIVED' }], has_more: false });
  await selecting;
  assert.deepEqual(ui.pickerSelected.value, []);
  finishFolders({ items: [{ id: 'new', name: 'new folder', file_count: 0 }], page: 2, total: 21, has_more: false });
  await changing;
  assert.equal(ui.localFolderId.value, 'new');
  assert.deepEqual(ui.pickerSelected.value, []);
});

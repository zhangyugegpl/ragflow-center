import test from 'node:test';
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { computed, effectScope, reactive, ref, watch } from 'vue';
import { retryBody } from '../src/selection.mjs';

const source = (await readFile(new URL('../src/components/RunDetail.vue', import.meta.url), 'utf8')).match(/<script setup>([\s\S]*?)<\/script>/)[1].replace(/^import .+$/gm, '');
function detail(t, { confirm = async () => true, request } = {}) {
  const props = { runId: '' }, calls = [], events = [], errors = [], confirmations = [];
  const current = { id: 'run/one', workflow_id: 'workflow', kind: 'WORKFLOW', execution_mode: 'automatic', status: 'PARTIAL_FAILED', operation_counts: {} };
  const bindings = { computed, reactive, ref, watch, retryBody, onUnmounted() {}, setTimeout() { return 1; }, clearTimeout() {}, defineProps: () => props, defineEmits: () => (...args) => events.push(args), ElMessageBox: { confirm: async (...args) => { confirmations.push(args); return confirm(...args); } }, allPages: async () => [], notifyError: error => errors.push(error), api: async (path, options) => { calls.push({ path, options }); return request ? request(path, options, current) : options?.method === 'POST' ? { run_id: current.id, status: 'QUEUED' } : path.endsWith('/operations') ? { items: [], page: options.query.page, total: 0, has_more: false } : current; } };
  const scope = effectScope(); t.after(() => scope.stop());
  const ui = scope.run(() => Function(...Object.keys(bindings), `${source}\nreturn { run, action, automatic, selected, allMatching, filters, pageSize, recover, allowed, canSendSelection, load, operations, error, operationFilters, metadataNeedsReview, metadataOldValue, refreshedAt, nextAction, applyFilters: typeof applyFilters === 'function' ? applyFilters : () => load(1), ...(typeof filtersPending !== 'undefined' ? { filtersPending, selectionDisabled } : {}) }`)(...Object.values(bindings)));
  props.runId = current.id; ui.run.value = current;
  return { ...ui, calls, events, errors, confirmations, current, props };
}
const forceAction = 'force_metadata_overwrite';
const unverified = { id: 'metadata_failed', step: 'metadata', status: 'FAILED', error: { code: 'METADATA_UNVERIFIED' }, retry_allowed: false, allowed_actions: [forceAction] };
async function forceMode(ui) { ui.action.value = forceAction; await ui.applyFilters(); ui.calls.length = 0; }

test('automatic selected failures retry inside the original run with no reconcile request', async t => {
  const ui = detail(t);
  ui.selected.value = [{ id: 'failed', status: 'FAILED', retry_allowed: true }];
  assert.equal(ui.automatic.value, true); assert.equal(ui.canSendSelection.value, true);
  await ui.recover();
  assert.equal(ui.calls[0].path, '/runs/run%2Fone/retry');
  assert.deepEqual(ui.calls[0].options.body, { operation_ids: ['failed'] });
  assert.deepEqual(ui.events, [['run', 'run/one']]);
  assert.equal(ui.calls.some(call => /reconcile/.test(call.path)), false);
});

test('filtered all-matching retry reaches the server without loading operation IDs', async t => {
  const ui = detail(t);
  Object.assign(ui.filters, { step: 'metadata', status: 'FAILED' }); await ui.applyFilters(); ui.calls.length = 0; ui.allMatching.value = true;
  await ui.recover();
  assert.deepEqual(ui.calls[0].options.body, { all_matching: true, filters: { step: 'metadata', status: 'FAILED' } });
  assert.equal(ui.allMatching.value, false);
  assert.deepEqual(ui.errors, []);
});

test('operation filters clear selection and active runs cannot start a second retry', t => {
  const ui = detail(t);
  ui.selected.value = [{ id: 'old', retry_allowed: true }];
  ui.filters.file_id = 'different-file'; assert.deepEqual(ui.selected.value, []);
  ui.allMatching.value = true; ui.run.value = { ...ui.current, status: 'RUNNING' };
  assert.equal(ui.canSendSelection.value, false);
});

test('force metadata mode limits queries and selection to allowed metadata operations and clears on action changes', async t => {
  const ui = detail(t);
  ui.selected.value = [{ id: 'old', retry_allowed: true }];
  ui.action.value = forceAction;
  assert.equal(ui.filters.step, 'metadata');
  assert.deepEqual(ui.selected.value, []);
  await ui.load();
  assert.equal(ui.calls.find(call => call.path.endsWith('/operations')).options.query.step, 'metadata');
  assert.equal(ui.allowed(unverified, forceAction), true);
  assert.equal(ui.allowed({ ...unverified, status: 'UNKNOWN' }, forceAction), true);
  assert.equal(ui.allowed({ ...unverified, step: 'upload' }, forceAction), false);
  assert.equal(ui.allowed({ ...unverified, allowed_actions: [] }, forceAction), false);
  ui.selected.value = [unverified]; ui.allMatching.value = true;
  ui.action.value = 'retry';
  assert.deepEqual(ui.selected.value, []);
  assert.equal(ui.allMatching.value, false);
});

test('force metadata overwrite confirms the named run and then retries selected metadata in the same run', async t => {
  const ui = detail(t);
  await forceMode(ui);
  ui.selected.value = [unverified, { ...unverified, id: 'metadata_unknown', status: 'UNKNOWN' }];
  await ui.recover();
  assert.equal(ui.confirmations.length, 1);
  assert.match(ui.confirmations[0][0], /run\/one/);
  assert.match(ui.confirmations[0][0], /2/);
  assert.match(ui.confirmations[0][0], /冻结 SQL\/CSV 映射字段并覆盖同名旧值/);
  assert.match(ui.confirmations[0][0], /未映射.*旧字段.*保留或删除/);
  assert.equal(ui.calls[0].path, '/runs/run%2Fone/retry');
  assert.deepEqual(ui.calls[0].options.body, { operation_ids: ['metadata_failed', 'metadata_unknown'], force_metadata_overwrite: true, confirm_metadata_overwrite: true });
  assert.deepEqual(ui.events, [['run', 'run/one']]);
  assert.equal(ui.calls.some(call => call.path.endsWith('/operations')), true);
});

test('cross-page force metadata selection sends current metadata filters and the explicit confirmation flags', async t => {
  const ui = detail(t);
  await forceMode(ui);
  Object.assign(ui.filters, { status: 'UNKNOWN', file_id: 'file_one' });
  await ui.applyFilters(); ui.calls.length = 0;
  ui.allMatching.value = true;
  await ui.recover();
  assert.match(ui.confirmations[0]?.[0] || '', /跨页/);
  assert.deepEqual(ui.calls[0].options.body, { all_matching: true, filters: { step: 'metadata', status: 'UNKNOWN', file_id: 'file_one' }, force_metadata_overwrite: true, confirm_metadata_overwrite: true });
  assert.equal(ui.allMatching.value, false);
});

test('canceling or closing force overwrite confirmation sends no requests and preserves selected metadata', async t => {
  for (const action of ['cancel', 'close']) {
    const ui = detail(t, { confirm: async () => { throw action; } });
    await forceMode(ui);
    ui.selected.value = [unverified];
    await ui.recover();
    assert.equal(ui.confirmations.length, 1);
    assert.deepEqual(ui.calls, []);
    assert.deepEqual(ui.errors, []);
    assert.deepEqual(ui.selected.value.map(item => item.id), ['metadata_failed']);
  }
});

test('a changed selection scope while force confirmation is open cannot authorize a different target set', async t => {
  let finishConfirmation;
  const ui = detail(t, { confirm: () => new Promise(resolve => { finishConfirmation = resolve; }) });
  await forceMode(ui);
  ui.selected.value = [unverified];
  const pending = ui.recover();
  assert.equal(ui.calls.length, 0);
  ui.filters.document_id = 'another_document';
  finishConfirmation(true);
  await pending;
  assert.deepEqual(ui.calls, []);
  assert.deepEqual(ui.errors, []);
});

test('unverified metadata renders an unknown old value while retaining actual operation statuses', t => {
  const ui = detail(t);
  for (const operation of [
    { step: 'metadata', status: 'UNKNOWN', result: { metadata_read_verified: false } },
    { step: 'metadata', status: 'UNKNOWN', result: { requires_metadata_overwrite: true } },
    { step: 'metadata', status: 'FAILED', error: { code: 'METADATA_UNVERIFIED' } },
    { step: 'metadata', status: 'FAILED', result: { error: { code: 'METADATA_UNVERIFIED' } } },
  ]) {
    const status = operation.status;
    assert.equal(ui.metadataOldValue?.(operation, null), '未知 / 待核对');
    assert.equal(operation.status, status);
  }
  assert.equal(ui.metadataOldValue?.({ step: 'metadata', result: { metadata_read_verified: true } }, null), 'null');
  assert.equal(ui.metadataOldValue?.({ step: 'metadata', result: { metadata_read_verified: true } }, false), 'false');
});

test('successful metadata no longer prompts review from stale read verification or errors', t => {
  const ui = detail(t);
  for (const result of [
    { metadata_read_verified: false },
    { requires_metadata_overwrite: true },
    { error: { code: 'METADATA_UNVERIFIED' } },
  ]) {
    const operation = { ...unverified, status: 'SUCCEEDED', result };
    assert.equal(ui.metadataNeedsReview(operation), false);
    assert.equal(ui.metadataOldValue(operation, null), 'null');
  }
});

test('superseded metadata attempts no longer prompt review while another target still does', t => {
  const ui = detail(t);
  for (const status of ['FAILED', 'UNKNOWN']) {
    const oldAttempt = { ...unverified, status, document_id: 'resolved_document', result: { metadata_read_verified: false, superseded_by: 'successful_retry' } };
    const otherTarget = { ...unverified, status, document_id: 'other_document', result: { metadata_read_verified: false } };
    assert.equal(ui.metadataNeedsReview(oldAttempt), false);
    assert.equal(ui.metadataOldValue(oldAttempt, null), 'null');
    assert.equal(ui.metadataNeedsReview(otherTarget), true);
    assert.equal(ui.metadataOldValue(otherTarget, null), '未知 / 待核对');
  }
});

test('pending and running metadata are not presented as unresolved review items', t => {
  const ui = detail(t);
  for (const status of ['PENDING', 'RUNNING']) {
    assert.equal(ui.metadataNeedsReview({ ...unverified, status, result: { metadata_read_verified: false } }), false);
  }
});

test('unapplied filter edits disable selection and cannot submit a cross-page action', async t => {
  const ui = detail(t);
  ui.selected.value = [{ id: 'old', retry_allowed: true }];
  ui.filters.status = 'UNKNOWN';
  assert.equal(ui.filtersPending?.value, true);
  assert.equal(ui.selectionDisabled?.value, true);
  assert.deepEqual(ui.selected.value, []);
  ui.allMatching.value = true;
  assert.equal(ui.canSendSelection.value, false);
  await ui.recover();
  assert.deepEqual(ui.calls, []);
});

test('pagination and quiet refresh retain the applied filters while the draft changes', async t => {
  const ui = detail(t);
  Object.assign(ui.filters, { step: 'upload', status: 'FAILED', document_id: 'applied-doc' });
  await ui.applyFilters(); ui.calls.length = 0;
  Object.assign(ui.filters, { step: 'map', status: 'UNKNOWN', document_id: 'draft-doc' });
  ui.pageSize.value = 50;
  await ui.load(3);
  await ui.load(3, true);
  const queries = ui.calls.filter(call => call.path.endsWith('/operations')).map(call => call.options.query);
  assert.deepEqual(queries, [
    { page: 3, page_size: 50, step: 'upload', status: 'FAILED', file_id: '', document_id: 'applied-doc' },
    { page: 3, page_size: 50, step: 'upload', status: 'FAILED', file_id: '', document_id: 'applied-doc' },
  ]);
});

test('a successful query applies its requested snapshot and keeps a later draft pending', async t => {
  let finish;
  const ui = detail(t, { request: async (path, options, current) => path.endsWith('/operations') ? new Promise(resolve => { finish = resolve; }) : current });
  ui.filters.status = 'FAILED';
  const pending = ui.applyFilters();
  assert.equal(ui.operationFilters.value.status, '');
  assert.equal(ui.selectionDisabled?.value, true);
  ui.filters.status = 'UNKNOWN';
  finish({ items: [{ id: 'failed-result', status: 'FAILED' }], page: 1, total: 1, has_more: false });
  await pending;
  assert.equal(ui.operationFilters.value.status, 'FAILED');
  assert.equal(ui.operations.value.items[0].id, 'failed-result');
  assert.equal(ui.filtersPending?.value, true);
  assert.deepEqual(ui.selected.value, []);
});

test('failed queries preserve the old applied list and require a successful refresh before selecting', async t => {
  const previous = { items: [{ id: 'old-failure', retry_allowed: true }], page: 1, total: 1, has_more: false };
  const ui = detail(t, { request: async (path, options, current) => path.endsWith('/operations') ? options.query.status === 'UNKNOWN' ? Promise.reject(new Error('读取失败')) : previous : current });
  ui.filters.status = 'FAILED'; await ui.applyFilters();
  ui.selected.value = [previous.items[0]];
  ui.filters.status = 'UNKNOWN'; await ui.applyFilters();
  assert.equal(ui.operationFilters.value.status, 'FAILED');
  assert.equal(ui.operations.value.items[0].id, 'old-failure');
  assert.equal(ui.error.value, '读取失败');
  assert.equal(ui.selectionDisabled?.value, true);
  ui.filters.status = 'FAILED';
  assert.equal(ui.filtersPending.value, false);
  assert.equal(ui.selectionDisabled.value, true);
  await ui.load();
  assert.equal(ui.selectionDisabled.value, false);
  assert.deepEqual(ui.selected.value, []);
});

test('a late earlier query cannot replace a newer applied range', async t => {
  const finishes = new Map();
  const ui = detail(t, { request: async (path, options, current) => path.endsWith('/operations') ? new Promise(resolve => finishes.set(options.query.status, resolve)) : current });
  ui.filters.status = 'FAILED'; const first = ui.applyFilters();
  ui.filters.status = 'UNKNOWN'; const second = ui.applyFilters();
  finishes.get('UNKNOWN')({ items: [{ id: 'latest' }], page: 1, total: 1, has_more: false }); await second;
  finishes.get('FAILED')({ items: [{ id: 'stale' }], page: 1, total: 1, has_more: false }); await first;
  assert.equal(ui.operationFilters.value.status, 'UNKNOWN');
  assert.equal(ui.operations.value.items[0].id, 'latest');
  assert.equal(ui.filtersPending?.value, false);
});

test('reverting draft edits clears the pending state without restoring discarded selection', async t => {
  const ui = detail(t);
  ui.selected.value = [{ id: 'old', retry_allowed: true }];
  ui.filters.document_id = 'other';
  assert.equal(ui.filtersPending?.value, true);
  ui.filters.document_id = '';
  assert.equal(ui.filtersPending?.value, false);
  assert.deepEqual(ui.selected.value, []);
  assert.equal(ui.canSendSelection.value, false);
});

test('a quiet refresh makes no requests while operations are selected', async t => {
  const ui = detail(t);
  ui.run.value = { ...ui.current, status: 'RUNNING' };
  ui.selected.value = [{ id: 'selected', retry_allowed: true }];
  await ui.load(2, true);
  assert.deepEqual(ui.calls, []);
});

test('the page refresh time only advances after a complete successful latest response', async t => {
  let fail = false;
  const ui = detail(t, { request: async (path, options, current) => {
    if (!path.endsWith('/operations')) return current;
    if (fail) throw new Error('读取失败');
    return { items: [], page: 1, total: 0, has_more: false };
  } });
  assert.equal(ui.refreshedAt.value, '');
  await ui.load();
  assert.match(ui.refreshedAt.value, /^\d{4}-\d{2}-\d{2}T/);
  const successful = ui.refreshedAt.value;
  fail = true;
  await ui.load();
  assert.equal(ui.refreshedAt.value, successful);
  assert.equal(ui.error.value, '读取失败');
});

test('a stale response cannot advance the page refresh time', async t => {
  const finishes = [];
  const ui = detail(t, { request: async (path, options, current) => path.endsWith('/operations') ? new Promise(resolve => finishes.push(resolve)) : current });
  const first = ui.load(), second = ui.load();
  finishes[1]({ items: [], page: 1, total: 0, has_more: false }); await second;
  ui.refreshedAt.value = 'latest-success-marker';
  finishes[0]({ items: [], page: 1, total: 0, has_more: false }); await first;
  assert.equal(ui.refreshedAt.value, 'latest-success-marker');
});

test('overview diagnostic entry applies its visible scope without retrying or overwriting', async t => {
  const ui = detail(t);
  await forceMode(ui);
  ui.selected.value = [unverified];
  await ui.nextAction({ target: 'operations', status: 'FAILED' });
  assert.equal(ui.action.value, 'retry');
  assert.equal(ui.operationFilters.value.status, 'FAILED');
  assert.equal(ui.operationFilters.value.step, '');
  assert.deepEqual(ui.selected.value, []);
  assert.equal(ui.calls.every(call => !call.options?.method), true);
  assert.equal(ui.confirmations.length, 0);
});

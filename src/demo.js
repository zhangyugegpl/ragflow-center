import { paginate, isActiveRun, requestFingerprint } from './domain.mjs';
import { validateWorkflow } from './workflow.mjs';
import { createNotificationDemo } from './notifications-demo.mjs';

const now = () => new Date().toISOString();
const clone = value => structuredClone(value);
const limits = { max_file_bytes: 100 * 1024 * 1024, max_request_bytes: 110 * 1024 * 1024, max_manifest_entries: 10000, max_parallel_receives: 3 };
const fail = (code, message, status = 422, fields = []) => { throw Object.assign(new Error(message), { code, message, status, fields }); };
const required = (condition, message, field = '') => { if (!condition) fail('INVALID_INPUT', message, 422, field ? [{ field, message }] : []); };
const find = (items, id) => items.find(item => item.id === id) || fail('NOT_FOUND', '该资源不存在或不属于当前实例', 404);
const fileDocument = doc => ({ dataset_id: doc.dataset_id, document_id: doc.document_id, mapping_status: 'SUCCEEDED', metadata_status: 'SUCCEEDED', ready_to_parse: doc.ready_to_parse, parse_status: doc.parse_status });
const publicSnapshot = value => {
  if (Array.isArray(value)) return value.map(publicSnapshot);
  if (value && typeof value === 'object') return Object.fromEntries(Object.entries(value).filter(([key]) => !/secret|password|api_key|csrf_token/i.test(key)).map(([key, item]) => [key, publicSnapshot(item)]));
  if (typeof value === 'string' && /^https?:\/\//.test(value)) { const url = new URL(value); url.search = ''; return url.href; }
  return value;
};
function connectionConfig(type, value, existing = false) {
  const config = { ...value };
  if (type === 'ragflow' && config.is_default === undefined) config.is_default = false;
  if (['mysql', 'postgresql', 'gaussdb'].includes(type)) {
    if (config.sslmode === undefined) config.sslmode = existing ? 'verify-full' : 'disable';
    if (!['verify-ca', 'verify-full'].includes(config.sslmode)) config.ca_bundle_name = null;
  } else {
    if (config.verify_tls === undefined) config.verify_tls = true;
    if (!config.verify_tls || !/^https:\/\//i.test(config.base_url || '')) config.ca_bundle_name = null;
  }
  return config;
}
function referencesConnection(value, connectionId) {
  return value && typeof value === 'object' && Object.entries(value).some(([key, item]) => (['instance_id', 'connection_id', 'model_connection_id'].includes(key) && item === connectionId) || referencesConnection(item, connectionId));
}

function fixtures() {
  const connections = [
    { id: 'conn_ragflow_a', name: '政务知识库 · 主实例', type: 'ragflow', config: { base_url: 'https://ragflow.internal.example', ca_bundle_name: 'internal-ca' }, secret_configured: { api_key: true } },
    { id: 'conn_ragflow_b', name: '档案知识库 · 独立实例', type: 'ragflow', config: { base_url: 'https://archive.internal.example', ca_bundle_name: 'internal-ca' }, secret_configured: { api_key: true } },
    { id: 'conn_pg', name: '公文来源 · PostgreSQL', type: 'postgresql', config: { host: 'pg.internal.example', port: 5432, database: 'gov_docs', username: 'docs_readonly', ca_bundle_name: 'internal-ca' }, secret_configured: { password: true } },
    { id: 'conn_mysql', name: '业务台账 · MySQL', type: 'mysql', config: { host: 'mysql.internal.example', port: 3306, database: 'business', username: 'ops_readonly' }, secret_configured: { password: true } },
    { id: 'conn_gaussdb', name: '档案来源 · GaussDB', type: 'gaussdb', config: { host: 'gauss.internal.example', port: 8000, database: 'archives', username: 'archive_readonly' }, secret_configured: { password: true } },
    { id: 'conn_model', name: '内网分析模型', type: 'model', config: { base_url: 'https://model.internal.example/v1', model: 'Qwen3-32B', timeout_seconds: 60, ca_bundle_name: 'internal-ca' }, secret_configured: { api_key: true } },
  ].map(connection => ({ ...connection, config: connectionConfig(connection.type, connection.config, true), updated_at: '2026-10-08T09:30:00+08:00' }));
  const datasets = {
    conn_ragflow_a: [{ id: 'kb_policy', name: '政策法规' }, { id: 'kb_hr', name: '组织与人事' }, { id: 'kb_service', name: '办事指引' }],
    conn_ragflow_b: [{ id: 'kb_archive', name: '年度档案' }, { id: 'kb_history', name: '历史汇编' }],
  };
  const folders = {
    conn_ragflow_a: [{ id: 'folder_root_a', name: '根目录', parent_id: null }, { id: 'folder_policy', name: '2026 · 政策增量', parent_id: 'folder_root_a' }, { id: 'folder_import', name: '运营人员导入', parent_id: 'folder_root_a' }],
    conn_ragflow_b: [{ id: 'folder_root_b', name: '根目录', parent_id: null }, { id: 'folder_archive', name: '2026 · 档案归集', parent_id: 'folder_root_b' }],
  };
  const documents = [];
  for (const [instance_id, sets] of Object.entries(datasets)) for (const dataset of sets) {
    const count = dataset.id === 'kb_policy' ? 26 : 8;
    for (let i = 1; i <= count; i++) {
      const parse_status = instance_id === 'conn_ragflow_a' && i === 3 ? 'FAIL' : instance_id === 'conn_ragflow_a' && i === 8 ? 'UNKNOWN' : i <= 2 ? 'DONE' : i === 4 ? 'RUNNING' : 'UNSTART';
      const index = String(i).padStart(2, '0');
      documents.push({ instance_id, dataset_id: dataset.id, document_id: `doc_${dataset.id.replace('kb_', '')}_${index}`, name: dataset.id === 'kb_policy' ? (i === 1 ? '2026年政务公开工作要点.pdf' : i === 2 ? '行政规范性文件管理办法.pdf' : i === 3 ? '扫描版历史公文.pdf' : [5, 6].includes(i) ? '会议纪要.pdf' : `${dataset.name}材料_${index}.pdf`) : `${dataset.name}材料_${index}.pdf`, size_bytes: 524288 + i * 13571, parse_status, raw_parse_status: parse_status === 'UNKNOWN' ? 'unrecognized_7' : parse_status, progress: parse_status === 'DONE' ? 1 : parse_status === 'RUNNING' ? 0.42 : null, progress_msg: parse_status === 'FAIL' ? 'PDF 页面图像无法识别：请检查扫描清晰度及 OCR 解析器配置' : parse_status === 'UNKNOWN' ? '远端返回未识别状态，已停止新增解析提交' : '', observed_at: '2026-10-09T09:40:00+08:00', ready_to_parse: i === 7 ? false : i <= 4 ? null : true });
    }
  }
  const workflows = [
    { id: 'wf_policy', name: '公文增量入库', instance_id: 'conn_ragflow_a', steps: ['download', 'upload', 'map', 'metadata', 'parse_ready'], source: { type: 'sql', connection_id: 'conn_pg', sql: 'SELECT id, filename, url, updated_at, title, publisher FROM source_docs', parameters: {}, mapping: { business_key: 'id', file_name: 'filename', file_url: 'url', updated_at: 'updated_at', metadata: { 标题: 'title', 发文单位: 'publisher' } }, start_at: '2026-01-01T00:00:00.000000+08:00', timezone: 'Asia/Shanghai' }, folder: { mode: 'existing', folder_id: 'folder_policy' }, dataset_ids: ['kb_policy', 'kb_hr'], schedule: { enabled: true, cron: '0 2 * * *', timezone: 'Asia/Shanghai' }, next_due_at: '2026-10-10T02:00:00+08:00', cursor: { updated_at: '2026-10-09T08:00:00.123456+08:00', business_key: '9007199254740993' }, identity_locked: true },
    { id: 'wf_import', name: '本地目录归集', instance_id: 'conn_ragflow_a', steps: ['upload', 'map', 'parse_ready'], source: { type: 'local_files', file_ids: [] }, folder: { mode: 'existing', folder_id: 'folder_import' }, dataset_ids: ['kb_policy'], schedule: { enabled: false, cron: '0 2 * * *', timezone: 'Asia/Shanghai' }, next_due_at: null, cursor: null, identity_locked: false },
    { id: 'wf_metadata', name: '历史公文元数据维护', instance_id: 'conn_ragflow_a', steps: ['metadata', 'parse_ready'], source: { type: 'metadata_sql', connection_id: 'conn_pg', sql: 'SELECT doc_id, filename, title, publisher, active FROM doc_metadata', parameters: {}, mapping: { locator: { document_id: 'doc_id', file_name: 'filename' }, metadata: { 标题: 'title', 发文单位: 'publisher', 有效: 'active' } } }, dataset_ids: ['kb_policy'], schedule: { enabled: false, cron: '0 2 * * 1', timezone: 'Asia/Shanghai' }, next_due_at: null, cursor: null, identity_locked: true },
  ].map(workflow => ({ ...workflow, updated_at: '2026-10-09T08:30:00+08:00' }));
  const files = [
    { id: 'file_policy_01', instance_id: 'conn_ragflow_a', workflow_id: 'wf_policy', import_run_id: null, business_key: '9007199254740993', relative_path: null, original_name: documents[0].name, upload_name: documents[0].name, size_bytes: documents[0].size_bytes, receive_status: 'RECEIVED', folder_id: 'folder_policy', remote_file_id: 'rf_policy_01', step_results: ['download', 'upload', 'map', 'metadata', 'parse_ready'].map(step => ({ step, status: 'SUCCEEDED', error: null })), documents: [fileDocument(documents[0]), fileDocument(documents.find(doc => doc.dataset_id === 'kb_hr'))] },
    { id: 'file_policy_02', instance_id: 'conn_ragflow_a', workflow_id: 'wf_policy', import_run_id: null, business_key: '9007199254740994', relative_path: null, original_name: '行政规范性文件管理办法.pdf', upload_name: '行政规范性文件管理办法.pdf', size_bytes: 1280536, receive_status: 'RECEIVED', folder_id: 'folder_policy', remote_file_id: 'rf_policy_02', step_results: ['download', 'upload', 'map'].map(step => ({ step, status: 'SUCCEEDED', error: null })).concat([{ step: 'metadata', status: 'FAILED', error: { code: 'METADATA_UNVERIFIED', message: '旧元数据未能完整读取，已阻止写入' } }, { step: 'parse_ready', status: 'PENDING', error: null }]), documents: [{ dataset_id: 'kb_policy', document_id: 'doc_policy_07', mapping_status: 'SUCCEEDED', metadata_status: 'FAILED', ready_to_parse: false, parse_status: 'UNSTART' }] },
    { id: 'file_upload_unknown', instance_id: 'conn_ragflow_a', workflow_id: 'wf_policy', import_run_id: null, business_key: '9007199254740995', relative_path: null, original_name: '年度重点工作清单.pdf', upload_name: '年度重点工作清单.pdf', size_bytes: 870321, receive_status: 'RECEIVED', folder_id: 'folder_policy', remote_file_id: null, step_results: [{ step: 'download', status: 'SUCCEEDED', error: null }, { step: 'upload', status: 'UNKNOWN', error: { code: 'UPSTREAM_TIMEOUT', message: '上传响应超时，远端结果待核对；不可直接重传' } }], documents: [] },
    { id: 'file_archive_01', instance_id: 'conn_ragflow_b', workflow_id: null, import_run_id: null, business_key: '2026-archive-001', relative_path: '2026/年度汇编.pdf', original_name: '年度汇编.pdf', upload_name: '年度汇编.pdf', size_bytes: 2401038, receive_status: 'RECEIVED', folder_id: 'folder_archive', remote_file_id: 'rf_archive_01', step_results: [{ step: 'upload', status: 'SUCCEEDED', error: null }, { step: 'map', status: 'SUCCEEDED', error: null }], documents: [fileDocument(documents.find(doc => doc.dataset_id === 'kb_archive'))] },
  ];
  const remoteFiles = Object.fromEntries(Object.entries(folders).map(([instance_id, list]) => [instance_id, list.flatMap(folder => files.filter(file => file.instance_id === instance_id && file.folder_id === folder.id && file.remote_file_id).map(file => ({ id: file.remote_file_id, name: file.upload_name, size_bytes: file.size_bytes, associations: file.documents.map(doc => ({ dataset_id: doc.dataset_id, document_id: doc.document_id })), association_verified: true, folder_id: folder.id })))]));
  remoteFiles.conn_ragflow_a.push({ id: 'rf_unmapped_01', name: '待归集办事指南.pdf', size_bytes: 641238, associations: [], association_verified: true, folder_id: 'folder_import' }, { id: 'rf_unverified_01', name: '关联待核实材料.pdf', size_bytes: 921311, associations: [], association_verified: false, folder_id: 'folder_import' });
  return { connections, datasets, folders, documents, workflows, files, remoteFiles };
}

// shortcut: 演示运行由读取详情推进，接入后端后由真实 Worker 执行并持久化。
export function createDemoApi() {
  const data = fixtures();
  const runs = [], operations = [], imports = new Map(), policies = new Map(), jobs = new Map(), metadata = new Map(), keys = new Map(), badConnections = new Set(), parseReads = new Map();
  const incrementalInputs = new Map(), workflowInputs = new Map(), parseSessionConfigs = new Map();
  let session = null, sequence = 0;
  const id = prefix => `${prefix}_demo_${++sequence}`;
  const notifications = createNotificationDemo({ data, runs, operations, id, now, fail, required });
  const instance = value => { const connection = find(data.connections, value); required(connection.type === 'ragflow', '请选择 RAGFlow 实例', 'instance_id'); return connection; };
  const scope = (instanceId, datasetIds) => { instance(instanceId); required(Array.isArray(datasetIds) && datasetIds.length > 0, '至少选择一个知识库', 'dataset_ids'); datasetIds.forEach(dataset => find(data.datasets[instanceId] || [], dataset)); };
  const document = (instanceId, datasetId, documentId) => data.documents.find(doc => doc.instance_id === instanceId && doc.dataset_id === datasetId && doc.document_id === documentId) || fail('NOT_FOUND', '文档不属于当前实例和知识库范围', 404);
  const busy = workflowId => { if (workflowId && runs.some(run => run.workflow_id === workflowId && isActiveRun(run.status))) fail('WORKFLOW_BUSY', '该工作流已有活动运行，请完成或放弃当前输入', 409); };
  const preventsDeletion = run => isActiveRun(run.status) || run.status === 'NEEDS_REVIEW';
  const savedWorkflow = workflowId => find(data.workflows.filter(workflow => !workflow.deleted_at), workflowId);
  const docKey = doc => `${doc.instance_id}/${doc.dataset_id}/${doc.document_id}`;
  data.documents.forEach(doc => metadata.set(docKey(doc), doc.document_id === 'doc_policy_09' ? { 历史标签: ['保留', '归档'] } : { 标题: doc.name.replace('.pdf', ''), 发文单位: '综合办公室', 来源系统: '公文归档系统', 有效: true }));

  function makeRun(kind, instanceId, workflowId = null, config = {}, input = {}, status = 'QUEUED') {
    const run = { id: id('run'), kind, instance_id: instanceId, workflow_id: workflowId, status, control_state: null, deleted_at: null, trigger: 'MANUAL', current_step: null, created_at: now(), started_at: null, finished_at: null, folder_id: null, error: null, config_snapshot: publicSnapshot(config), input_snapshot: publicSnapshot(input), preview_summary: null, round_summary: null };
    if (kind === 'WORKFLOW' && config.source?.type === 'sql' && Object.hasOwn(config.source, 'time_parameter')) {
      let backfill = input.start_at_override;
      // shortcut: 演示只为上海和 UTC 补齐偏移，其他源时区保留输入，由真实后端解析。
      if (backfill && /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?$/.test(backfill)) backfill += !config.source.timezone || config.source.timezone === 'Asia/Shanghai' ? '+08:00' : config.source.timezone === 'UTC' ? 'Z' : '';
      incrementalInputs.set(run.id, { start_at: backfill || config.cursor?.last_run_at || config.source.parameters[config.source.time_parameter], parameter: config.source.time_parameter, ...(!config.source.mapping?.updated_at?.trim() ? { upper_bound_applied: false } : {}) });
    }
    const saved = data.workflows.find(item => item.id === workflowId); if (saved) saved.identity_locked = true;
    run.notification_cycle = 1; runs.unshift(run); notifications.record(run); return run;
  }
  function makeOp(run, fields = {}) {
    const operation = { id: id('op'), run_id: run.id, file_id: null, dataset_id: null, document_id: null, step: 'upload', status: 'PENDING', attempt: 1, sent_at: null, accepted_at: null, confirmed_at: null, error: null, result: null, allowed_actions: [], source_identity: null, ...fields };
    if (operation.step === 'download' && operation.file_id && !operation.input_data?.source_scan && !Object.hasOwn(fields, 'source_identity')) {
      const file = data.files.find(item => item.id === operation.file_id);
      if (run.config_snapshot.source?.mapping?.business_key?.trim() && file?.business_key != null) operation.source_identity = { kind: 'primary_key', value: String(file.business_key) };
      else if (file?.source_url) {
        const url = new URL(file.source_url); url.username = ''; url.password = ''; url.search = ''; url.hash = '';
        operation.source_identity = { kind: 'url', value: url.href };
      }
    }
    operations.push(operation); return operation;
  }
  function detail(run) {
    const operation_counts = Object.fromEntries(['PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'UNKNOWN'].map(status => [status, operations.filter(op => op.run_id === run.id && !op.superseded_by && !op.result?.superseded_by && op.step !== '_request' && op.status === status).length]));
    return { ...run, status: run.deleted_at ? 'DELETED' : run.control_state || run.status, control_actions: controlActions(run), execution_mode: run.config_snapshot.execution_mode || 'manual', operation_counts };
  }
  function controlActions(run) {
    if (run.deleted_at || ['PAUSING', 'STOPPING'].includes(run.control_state)) return [];
    if (run.control_state === 'PAUSED') return ['start', 'stop'];
    if (run.status === 'QUEUED') return ['pause', 'start', 'stop'];
    if (run.status === 'RUNNING') return ['pause', 'stop'];
    const uncertain = operations.some(op => op.run_id === run.id && !op.superseded_by && !op.result?.superseded_by && (op.status === 'UNKNOWN' || ['PENDING', 'RUNNING'].includes(op.status) && op.sent_at || op.result?.write_uncertain && !op.confirmed_at));
    return !preventsDeletion(run) && !uncertain ? ['delete'] : [];
  }
  function retryAllowed(run, op) {
    return !run.deleted_at && !run.control_state && !!run.workflow_id && ['WORKFLOW', 'IMPORT', 'METADATA'].includes(run.kind) && !isActiveRun(run.status) && !op.superseded_by && ['FAILED', 'UNKNOWN', 'PENDING'].includes(op.status);
  }
  function stoppedReconcileAllowed(run, op) {
    return !run.deleted_at && run.control_state === 'STOPPED' && !!op.sent_at && !op.superseded_by && !op.result?.superseded_by && op.step !== '_request' && ['UNKNOWN', 'FAILED', 'PENDING', 'RUNNING'].includes(op.status) && (op.status === 'UNKNOWN' || op.result?.write_uncertain === true);
  }
  function localFolder(file) {
    if (file.download_folder) return file.download_folder;
    const key = file.import_run_id || file.workflow_id || file.instance_id;
    const workflow = data.workflows.find(item => item.id === file.workflow_id);
    return { id: `local_${key}`, name: file.import_run_id ? file.relative_path?.split('/')[0] || '导入目录' : workflow?.name || '历史落盘文件' };
  }
  function finishRun(run, status) {
    run.status = status; run.finished_at = isActiveRun(status) ? null : now(); if (!isActiveRun(status)) run.current_step = null;
    if (status === 'SUCCEEDED' && run.incremental_window && !run.input_snapshot.start_at_override) {
      const saved = data.workflows.find(item => item.id === run.workflow_id);
      if (saved && (!saved.cursor?.last_run_at || saved.cursor.last_run_at < run.incremental_window.end_at)) saved.cursor = { last_run_at: run.incremental_window.end_at };
    }
    if (['SUCCEEDED', 'PARTIAL_FAILED'].includes(status) && run.config_snapshot.steps?.includes('parse_ready')) {
      const ready = operations.filter(op => op.run_id === run.id && ['parse_ready', 'metadata'].includes(op.step) && op.status === 'SUCCEEDED' && op.dataset_id);
      if (ready.length) wakeParsing(run.instance_id, run.config_snapshot.dataset_ids);
    }
    notifications.record(run);
  }
  function enqueue(run, complete) { run.status = 'QUEUED'; run.finished_at = null; jobs.set(run.id, complete); }
  function advance(run) {
    if (run.deleted_at) return;
    if (run.control_state === 'PAUSING') { run.control_state = 'PAUSED'; return; }
    if (run.control_state === 'STOPPING') { run.control_state = 'STOPPED'; jobs.delete(run.id); finishRun(run, 'STOPPED'); return; }
    if (run.control_state) return;
    if (!jobs.has(run.id)) return;
    if (run.status === 'QUEUED') { run.status = 'RUNNING'; run.started_at ||= now(); const window = incrementalInputs.get(run.id); if (window && !run.incremental_window) run.incremental_window = { ...window, end_at: run.started_at }; notifications.record(run); return; }
    if (run.status === 'RUNNING') { const complete = jobs.get(run.id); jobs.delete(run.id); complete(); }
  }
  const accepted = run => ({ run_id: run.id, status: run.status });
  const completeOp = (op, result = op.result) => Object.assign(op, { status: 'SUCCEEDED', result, error: null, sent_at: op.sent_at || now(), confirmed_at: now(), allowed_actions: [] });

  const recent = makeRun('WORKFLOW', 'conn_ragflow_a', 'wf_policy', data.workflows[0], { start_at: '2026-10-09T00:00:00.000000+08:00' }, 'PARTIAL_FAILED');
  Object.assign(recent, { id: 'run_policy_01', created_at: '2026-10-09T02:00:00+08:00', started_at: '2026-10-09T02:00:03+08:00', finished_at: '2026-10-09T02:07:21+08:00', trigger: 'CRON', folder_id: 'folder_policy', error: { code: 'PARTIAL_FAILED', message: '1 份文件元数据校验失败，成功项已继续；失败文档未进入解析候选' } });
  for (const file of data.files.slice(0, 2)) for (const result of file.step_results) makeOp(recent, { file_id: file.id, dataset_id: result.step === 'metadata' ? 'kb_policy' : null, document_id: result.step === 'metadata' ? file.documents[0]?.document_id : null, step: result.step, status: result.status, error: result.error, sent_at: result.status === 'PENDING' ? null : '2026-10-09T02:04:00+08:00', confirmed_at: result.status === 'SUCCEEDED' ? '2026-10-09T02:04:02+08:00' : null, allowed_actions: result.status === 'FAILED' ? ['resume'] : [], result: result.status === 'SUCCEEDED' ? { message: '已回读确认' } : null });
  const review = makeRun('WORKFLOW', 'conn_ragflow_a', 'wf_policy', data.workflows[0], {}, 'NEEDS_REVIEW');
  Object.assign(review, { id: 'run_review_01', created_at: '2026-10-09T08:12:00+08:00', started_at: '2026-10-09T08:12:02+08:00', finished_at: '2026-10-09T08:13:04+08:00', folder_id: 'folder_policy', error: { code: 'UPSTREAM_TIMEOUT', message: '上传结果不明，请先只读核对远端结果' } });
  makeOp(review, { id: 'op_upload_unknown', file_id: 'file_upload_unknown', step: 'upload', status: 'UNKNOWN', sent_at: '2026-10-09T08:12:04+08:00', error: review.error, allowed_actions: ['reconcile'] });
  const archived = makeRun('WORKFLOW', 'conn_ragflow_b', null, {}, {}, 'SUCCEEDED');
  Object.assign(archived, { id: 'run_archive_01', created_at: '2026-10-08T16:20:00+08:00', started_at: '2026-10-08T16:20:03+08:00', finished_at: '2026-10-08T16:24:40+08:00', folder_id: 'folder_archive' });
  makeOp(archived, { file_id: 'file_archive_01', step: 'map', status: 'SUCCEEDED', dataset_id: 'kb_archive', document_id: 'doc_archive_01', confirmed_at: archived.finished_at });
  const stoppedReview = makeRun('WORKFLOW', 'conn_ragflow_a', null, { name: '已停止运行的未决结果核实', execution_mode: 'automatic', dataset_ids: ['kb_policy'] }, {}, 'STOPPED');
  Object.assign(stoppedReview, { id: 'run_stopped_review_01', control_state: 'STOPPED', finished_at: now() });
  makeOp(stoppedReview, { id: 'op_stopped_unknown', file_id: 'file_policy_01', dataset_id: 'kb_policy', document_id: 'doc_policy_01', step: 'upload', status: 'UNKNOWN', sent_at: now(), error: { code: 'WRITE_RESULT_UNCONFIRMED', message: '停止前已发送上传意图，结果仍待只读核实' } });
  makeOp(stoppedReview, { id: 'op_stopped_write_uncertain', file_id: 'file_policy_01', dataset_id: 'kb_policy', document_id: 'doc_policy_01', step: 'metadata', status: 'FAILED', sent_at: now(), result: { write_uncertain: true }, error: { code: 'WRITE_RESULT_UNCONFIRMED', message: '停止前元数据写入结果尚未确认' } });
  makeOp(stoppedReview, { id: 'op_stopped_succeeded', file_id: 'file_policy_01', step: 'download', status: 'SUCCEEDED', sent_at: now(), confirmed_at: now() });

  function validateConnection(value, existing) {
    required(value.name?.trim(), '请填写连接名称', 'name');
    required(['ragflow', 'mysql', 'postgresql', 'gaussdb', 'model'].includes(value.type), '请选择连接类型', 'type');
    if (existing && value.type !== existing.type) fail('INVALID_INPUT', '连接类型创建后不能修改');
    const config = value.config = connectionConfig(value.type, value.config || {}, !!existing);
    required(value.type === 'ragflow' ? typeof config.is_default === 'boolean' : config.is_default === undefined, '只有 RAGFlow 连接可以设置布尔类型的默认实例', 'config.is_default');
    if (['ragflow', 'model'].includes(value.type)) {
      let url; try { url = new URL(config.base_url); } catch { fail('INVALID_INPUT', '服务根地址须为完整 HTTP/HTTPS URL', 422, [{ field: 'config.base_url', message: '请输入完整 URL' }]); }
      required(['http:', 'https:'].includes(url.protocol) && !url.username && !url.password, 'URL 不能包含用户名密码，且只支持 HTTP/HTTPS', 'config.base_url');
      required(typeof config.verify_tls === 'boolean', 'TLS 证书验证必须为布尔值', 'config.verify_tls');
      if (value.type === 'model') { required(config.model?.trim(), '请填写模型名称', 'config.model'); required(Number.isInteger(config.timeout_seconds ?? 60) && (config.timeout_seconds ?? 60) > 0, '超时必须为正整数', 'config.timeout_seconds'); }
    } else { for (const key of ['host', 'database', 'username']) required(config[key]?.trim(), '请完整填写数据库连接参数', `config.${key}`); required(Number.isInteger(config.port) && config.port > 0 && config.port <= 65535, '端口须在 1～65535 之间', 'config.port'); required(['disable', 'require', 'verify-ca', 'verify-full'].includes(config.sslmode), '请选择有效的 TLS/SSL 模式', 'config.sslmode'); }
    required(config.ca_bundle_name === undefined || config.ca_bundle_name === null || (typeof config.ca_bundle_name === 'string' && !/[\\/]/.test(config.ca_bundle_name)), 'CA 只接受预先挂载名称，不能填写文件路径', 'config.ca_bundle_name');
    const secretKey = ['ragflow', 'model'].includes(value.type) ? 'api_key' : 'password';
    for (const secret of Object.values(value.secrets || {})) required(typeof secret === 'string', '密钥不能为空值 null', 'secrets');
    if (!existing) required(value.secrets?.[secretKey]?.trim(), '创建连接时须填写凭据', `secrets.${secretKey}`);
  }
  function sqlCheck(body) {
    const connection = find(data.connections, body.connection_id);
    required(['mysql', 'postgresql', 'gaussdb'].includes(connection.type), 'SQL 需要数据库连接', 'connection_id');
    required(typeof body.sql === 'string' && /^\s*(SELECT|WITH)\b/i.test(body.sql) && !/\b(INSERT|UPDATE|DELETE|DROP|TRUNCATE|ALTER|CALL|INTO|FOR\s+UPDATE)\b/i.test(body.sql) && !/;\s*\S/.test(body.sql), '仅支持单条只读 SELECT / WITH，禁止写入和锁定读', 'sql');
    required(!Object.values(body.parameters || {}).some(value => value !== null && !['string', 'number', 'boolean'].includes(typeof value)), '绑定参数只能使用标量或 null', 'parameters');
  }
  function validateSavedWorkflow(value) {
    const issues = validateWorkflow(value); if (issues.length) fail('INVALID_STEP_INPUT', issues[0].message, 422, issues);
    instance(value.instance_id);
    if (value.dataset_ids?.length) scope(value.instance_id, value.dataset_ids);
    if (value.folder?.mode === 'existing') find(data.folders[value.instance_id], value.folder.folder_id);
    if (value.source.folder_id) find(data.folders[value.instance_id], value.source.folder_id);
    if (['sql', 'metadata_sql'].includes(value.source.type)) sqlCheck(value.source);
    if (value.source.type === 'local_files' && value.steps.includes('metadata')) required(value.source.file_ids?.length && value.source.file_ids.every(fileId => find(data.files, fileId).documents.length), '目录导入没有源元数据，不能勾选元数据步骤', 'steps');
  }
  function prepareFile(file, workflow, run) {
    let folder = workflow.folder?.mode === 'existing' ? find(data.folders[workflow.instance_id], workflow.folder.folder_id) : null;
    if (workflow.folder?.mode === 'create') {
      if (run.folder_id) folder = find(data.folders[workflow.instance_id], run.folder_id);
      else { folder = { id: id('folder'), name: workflow.folder.name, parent_id: data.folders[workflow.instance_id][0]?.id || null }; data.folders[workflow.instance_id].push(folder); run.folder_id = folder.id; }
    }
    run.folder_id = folder?.id || file.folder_id;
    if (workflow.steps.includes('upload')) {
      if (!file.remote_file_id) {
        const original = file.original_name.normalize('NFC').replace(/\\/g, '/').split('/').pop().replace(/[\x00-\x1f\x7f<>:"|?*]/g, '_').replace(/^[ .]+|[ .]+$/g, '') || 'file';
        const dot = original.lastIndexOf('.'), stem = dot > 0 ? original.slice(0, dot) : original, suffix = dot > 0 ? original.slice(dot) : '';
        const base = workflow.folder?.filename_unique ? `${stem}__${file.id}` : stem;
        let name = base + suffix, count = 0;
        while (data.remoteFiles[workflow.instance_id].some(remote => remote.folder_id === folder.id && remote.name === name)) name = `${base}(${++count})${suffix}`;
        file.upload_name = name;
      }
      file.folder_id = folder.id; file.remote_file_id ||= id('rf');
      if (!data.remoteFiles[workflow.instance_id].some(remote => remote.id === file.remote_file_id)) data.remoteFiles[workflow.instance_id].push({ id: file.remote_file_id, name: file.upload_name, size_bytes: file.size_bytes, associations: [], association_verified: true, folder_id: folder.id });
    }
    if (workflow.steps.includes('map') && !file.documents.length) {
      const remote = data.remoteFiles[workflow.instance_id].find(item => item.id === file.remote_file_id);
      if (!remote?.association_verified) return fail('INVALID_STEP_INPUT', '远端文件关联尚未核实，不能首次映射');
      if (remote.associations.length) file.documents = remote.associations.map(target => fileDocument(document(workflow.instance_id, target.dataset_id, target.document_id)));
      else for (const dataset_id of workflow.dataset_ids) {
        const doc = { instance_id: workflow.instance_id, dataset_id, document_id: id('doc'), name: file.upload_name, size_bytes: file.size_bytes, parse_status: 'UNSTART', raw_parse_status: 'UNSTART', progress: null, progress_msg: '', observed_at: now(), ready_to_parse: workflow.steps.includes('parse_ready') };
        data.documents.push(doc); metadata.set(docKey(doc), { 来源系统: '运营中心', 标题: file.original_name.replace(/\.[^.]+$/, '') });
        remote.associations.push({ dataset_id, document_id: doc.document_id }); file.documents.push(fileDocument(doc));
      }
    }
    if (workflow.steps.includes('parse_ready')) for (const target of file.documents) { target.ready_to_parse = true; document(workflow.instance_id, target.dataset_id, target.document_id).ready_to_parse = true; }
    file.step_results = workflow.steps.map(step => ({ step, status: 'SUCCEEDED', error: null }));
    for (const step of workflow.steps) {
      const targets = ['map', 'metadata', 'parse_ready'].includes(step) && file.documents.length ? file.documents : [null];
      for (const target of targets) makeOp(run, { file_id: file.id, dataset_id: target?.dataset_id || null, document_id: target?.document_id || null, step, status: 'SUCCEEDED', sent_at: now(), confirmed_at: now(), result: { message: step === 'parse_ready' ? '已准备解析候选，尚未提交解析' : '演示步骤已完成并核对' } });
    }
  }
  function workflowJob(run, workflow, inputFiles, scanAttempt = null) {
    workflowInputs.set(run.id, { workflow, inputFiles });
    run.current_step = workflow.steps[0];
    enqueue(run, () => {
      if (workflow.source.type === 'sql' && badConnections.has(workflow.source.connection_id)) {
        const error = { code: 'UPSTREAM_AUTH_FAILED', message: '演示源数据库凭据无效，源扫描未完成；修复连接后可恢复同一范围' };
        if (scanAttempt) Object.assign(scanAttempt, { status: 'FAILED', error, allowed_actions: ['resume'] });
        else makeOp(run, { step: 'download', status: 'FAILED', input_data: { source_scan: true }, error, allowed_actions: ['resume'] });
        run.error = error; finishRun(run, 'FAILED'); return;
      }
      if (scanAttempt) completeOp(scanAttempt, { message: '演示源扫描已恢复，沿用冻结时间范围' });
      run.error = null;
      let failed = 0;
      for (const file of inputFiles) {
        try { prepareFile(file, workflow, run); }
        catch (error) { failed++; makeOp(run, { file_id: file.id, step: 'map', status: 'FAILED', error: { code: error.code, message: error.message }, allowed_actions: [] }); }
      }
      const saved = data.workflows.find(item => item.id === workflow.id); if (saved) saved.identity_locked = true;
      finishRun(run, failed ? failed === inputFiles.length ? 'FAILED' : 'PARTIAL_FAILED' : 'SUCCEEDED');
    });
  }
  function manifest(entries) {
    if (!Array.isArray(entries) || !entries.length) fail('EMPTY_IMPORT', '所选目录没有文件，未创建导入运行');
    if (entries.length > limits.max_manifest_entries) fail('INPUT_TOO_LARGE', '目录清单超过部署限额', 413);
    const paths = new Set();
    for (const entry of entries) {
      required(typeof entry.relative_path === 'string' && entry.relative_path.length > 0 && !/^[\\/]|^[A-Za-z]:|[\\\x00]/.test(entry.relative_path) && !entry.relative_path.split('/').some(part => ['', '.', '..'].includes(part)) && !paths.has(entry.relative_path), '目录路径非法或重复', 'entries');
      required(Number.isSafeInteger(entry.size_bytes) && entry.size_bytes >= 0 && Number.isSafeInteger(entry.last_modified_ms) && entry.last_modified_ms >= 0, '文件大小和修改时间须为非负整数', 'entries');
      if (entry.size_bytes > limits.max_file_bytes) fail('INPUT_TOO_LARGE', '单个文件超过部署限额', 413);
      paths.add(entry.relative_path);
    }
    return entries.map(entry => ({ relative_path: entry.relative_path, size_bytes: entry.size_bytes, last_modified_ms: entry.last_modified_ms })).sort((a, b) => a.relative_path.localeCompare(b.relative_path));
  }
  function importSummary(run, receive) { return { run_id: run.id, status: run.status, file_count: receive.files.length, received_count: receive.files.filter(file => file.receive_status === 'RECEIVED').length, total_bytes: receive.files.reduce((sum, file) => sum + file.size_bytes, 0), received_bytes: receive.files.reduce((sum, file) => sum + file.received_bytes, 0), limits }; }
  function parseCsv(text) {
    const rows = []; let row = [], value = '', quoted = false;
    for (let i = 0; i < text.length; i++) {
      const char = text[i];
      if (char === '"') { if (quoted && text[i + 1] === '"') { value += '"'; i++; } else quoted = !quoted; }
      else if (!quoted && (char === ',' || char === '\n')) { row.push(value.replace(/\r$/, '')); value = ''; if (char === '\n') { rows.push(row); row = []; } }
      else value += char;
    }
    required(!quoted, 'CSV 引号未闭合，请检查输入文件', 'file');
    if (value || row.length) { row.push(value.replace(/\r$/, '')); rows.push(row); }
    const header = (rows.shift() || []).map(name => name.replace(/^\uFEFF/, ''));
    required(header.length && header.every(Boolean) && new Set(header).size === header.length, 'CSV 须包含非空且不重复的表头', 'file');
    return rows.filter(values => values.some(value => value.trim())).map(values => ({ values: Object.fromEntries(header.map((key, index) => [key, values[index] ?? ''])), malformed: values.length !== header.length }));
  }
  function locate(body, values) {
    const locator = body.mapping.locator;
    const datasetId = locator.dataset_id && values[locator.dataset_id];
    if (datasetId && !body.dataset_ids.includes(String(datasetId))) fail('INVALID_DOCUMENT_ID', '源行知识库不在本次选定范围');
    const candidates = data.documents.filter(doc => doc.instance_id === body.instance_id && body.dataset_ids.includes(doc.dataset_id) && (!datasetId || doc.dataset_id === String(datasetId)));
    let targets;
    if (locator.document_id && values[locator.document_id] !== undefined && String(values[locator.document_id]).trim()) {
      targets = candidates.filter(doc => doc.document_id === String(values[locator.document_id]));
      if (!targets.length) fail('INVALID_DOCUMENT_ID', '显式文档 ID 无效，不降级猜测文件名');
    } else if (locator.local_file_id && String(values[locator.local_file_id] || '').trim()) {
      const file = data.files.find(item => item.id === String(values[locator.local_file_id]) && item.instance_id === body.instance_id);
      targets = file?.documents.flatMap(target => candidates.filter(doc => doc.document_id === target.document_id && doc.dataset_id === target.dataset_id)) || [];
      if (!targets.length) fail('TARGET_NOT_FOUND', '本地文件没有本次范围内有效的文档关联');
    } else {
      const name = locator.file_name && values[locator.file_name];
      targets = candidates.filter(doc => doc.name === name);
      if (!targets.length) fail('TARGET_NOT_FOUND', '没有唯一精确匹配的完整文件名');
    }
    if (targets.length !== 1) fail('AMBIGUOUS_NAME', '该行对应多个文档，请提供明确文档和知识库 ID');
    return targets[0];
  }
  function metadataPreview(body, rows) {
    body = clone(body); rows = clone(rows);
    scope(body.instance_id, body.dataset_ids);
    required(body.mapping?.locator && ['document_id', 'local_file_id', 'file_name'].some(key => body.mapping.locator[key]), '至少配置一个目标定位字段', 'mapping.locator');
    required(Object.keys(body.mapping.metadata || {}).length, '至少配置一个元数据字段', 'mapping.metadata');
    let workflow;
    if (body.workflow_id) {
      workflow = savedWorkflow(body.workflow_id); busy(workflow.id);
      required(workflow.instance_id === body.instance_id && JSON.stringify([...workflow.dataset_ids].sort()) === JSON.stringify([...body.dataset_ids].sort()) && requestFingerprint('', { body: workflow.source.mapping }) === requestFingerprint('', { body: body.mapping }), '预览配置与已保存工作流不一致', 'workflow_id');
      required(workflow.source.type === (body.connection_id ? 'metadata_sql' : 'metadata_csv') && (!body.connection_id || (workflow.source.connection_id === body.connection_id && workflow.source.sql === body.sql && requestFingerprint('', { body: workflow.source.parameters || {} }) === requestFingerprint('', { body: body.parameters || {} }))), 'SQL 来源与已保存工作流不一致', 'workflow_id');
    }
    const run = makeRun('METADATA', body.instance_id, body.workflow_id || null, workflow || body, publicSnapshot(body));
    run.current_step = 'metadata';
    enqueue(run, () => {
      const previewOps = [];
      rows.forEach((row, index) => {
        const result = { row_number: index + 1, source_values: publicSnapshot(row.values), target: null, changes: [], metadata_read_verified: false, error: null };
        let error = null;
        try {
          required(!row.malformed, 'CSV 行列数与表头不一致');
          const target = locate(body, row.values); result.target = { dataset_id: target.dataset_id, document_id: target.document_id };
          if (target.document_id === 'doc_policy_10') fail('METADATA_UNVERIFIED', '无法确认旧元数据已完整读取，禁止写入');
          const old = metadata.get(docKey(target)) || {};
          if (Object.values(old).some(value => value && typeof value === 'object')) fail('UNSAFE_OLD_METADATA', '旧元数据包含不能保真往返的值，禁止写入');
          result.metadata_read_verified = true;
          for (const [field, column] of Object.entries(body.mapping.metadata)) {
            const value = row.values[column];
            if (value === null || value === undefined || (typeof value === 'string' && !value.trim())) continue;
            if (!['string', 'number', 'boolean'].includes(typeof value) || (typeof value === 'number' && (!Number.isFinite(value) || (Number.isInteger(value) && !Number.isSafeInteger(value))))) fail('MAPPING_CONFLICT', '新元数据只支持可保真的平铺标量');
            const oldValue = Object.hasOwn(old, field) ? old[field] : null;
            if (oldValue !== value) result.changes.push({ field, old_value: oldValue, new_value: value });
          }
        } catch (caught) { error = { code: caught.code, message: caught.message }; result.error = error; }
        previewOps.push(makeOp(run, { dataset_id: result.target?.dataset_id || null, document_id: result.target?.document_id || null, step: 'metadata', status: error ? 'FAILED' : 'PENDING', error, result }));
      });
      const groups = new Map();
      for (const op of previewOps.filter(op => !op.error)) { const key = `${op.dataset_id}/${op.document_id}`; const group = groups.get(key) || []; group.push(op); groups.set(key, group); }
      for (const group of groups.values()) if (new Set(group.map(op => JSON.stringify(op.result.changes))).size > 1) for (const op of group) { op.error = { code: 'DUPLICATE_TARGET_CONFLICT', message: '同一目标的多行内容冲突，全部拒绝写入' }; op.result.error = op.error; op.status = 'FAILED'; }
      const valid = previewOps.filter(op => !op.error);
      run.preview_summary = { total_rows: previewOps.length, valid_rows: valid.length, target_count: new Set(valid.map(op => `${op.dataset_id}/${op.document_id}`)).size, rejected_rows: previewOps.length - valid.length, unchanged_rows: valid.filter(op => !op.result.changes.length).length };
      if (workflow?.execution_mode === 'automatic') {
        for (const op of valid) {
          const target = document(run.instance_id, op.dataset_id, op.document_id), old = metadata.get(docKey(target));
          for (const change of op.result.changes) Object.defineProperty(old, change.field, { value: change.new_value, enumerable: true, writable: true, configurable: true });
          target.ready_to_parse = true; completeOp(op);
        }
        finishRun(run, previewOps.some(op => op.error) ? 'PARTIAL_FAILED' : 'SUCCEEDED');
      } else finishRun(run, 'AWAITING_CONFIRMATION');
    });
    return accepted(run);
  }

  function observeParsing(documents) {
    for (const doc of documents) if (parseReads.has(docKey(doc))) {
      const reads = parseReads.get(docKey(doc)) + 1; parseReads.set(docKey(doc), reads);
      if (reads >= 3) {
        Object.assign(doc, { parse_status: 'DONE', raw_parse_status: 'DONE', progress: 1, progress_msg: '', observed_at: now() });
        operations.filter(op => op.step === 'parse' && op.document_id === doc.document_id && op.dataset_id === doc.dataset_id && op.status === 'RUNNING' && find(runs, op.run_id).instance_id === doc.instance_id).forEach(op => completeOp(op));
        parseReads.delete(docKey(doc));
      }
    }
  }
  const defaultPolicy = instanceId => ({ instance_id: instanceId, configured: false, dataset_ids: [], enabled: false, interval_minutes: 30, running_threshold: 20, round_limit: 60, parse_retry_limit: 2, next_due_at: null, last_run_id: null, sessions: [] });
  const activeSession = session => ['ACTIVE', 'DRAINING'].includes(session.status);
  function updateDue(policy) {
    policy.next_due_at = policy.sessions.filter(activeSession).map(session => session.next_due_at).filter(Boolean).sort()[0] || null;
    return policy;
  }
  function settleParsing(session, visible) {
    const unstarted = visible.filter(doc => doc.parse_status === 'UNSTART');
    session.status = unstarted.length ? 'ACTIVE' : visible.some(doc => ['RUNNING', 'SCHEDULE'].includes(doc.parse_status)) ? 'DRAINING' : visible.some(doc => doc.parse_status === 'FAIL') ? 'COMPLETED_WITH_ERRORS' : 'COMPLETED';
    session.error = session.status === 'COMPLETED_WITH_ERRORS' ? { code: 'PARSE_FAILED', message: '知识库存在解析失败文档，请查看文档状态和最后轮次' } : null;
    if (!activeSession(session)) session.next_due_at = null;
  }
  function parseRound(policy, session) {
    const config = parseSessionConfigs.get(session.id);
    const run = makeRun('PARSE_ROUND', policy.instance_id, null, { ...config, dataset_ids: [...session.dataset_ids] });
    run.current_step = 'parse'; policy.last_run_id = session.last_run_id = run.id;
    session.next_due_at = new Date(Date.now()).toISOString();
    enqueue(run, () => {
      const selected = new Set(session.dataset_ids);
      const visible = data.documents.filter(doc => doc.instance_id === policy.instance_id && selected.has(doc.dataset_id));
      const scopedOperations = operations.filter(op => { const source = find(runs, op.run_id); return source.instance_id === policy.instance_id && (op.dataset_id ? selected.has(op.dataset_id) : source.config_snapshot.dataset_ids?.some(dataset => selected.has(dataset))); });
      const load_count = visible.filter(doc => ['RUNNING', 'SCHEDULE'].includes(doc.parse_status)).length;
      const candidates = visible.filter(doc => doc.parse_status === 'UNSTART' && !scopedOperations.some(op => op.step === 'parse' && op.document_id === doc.document_id && op.dataset_id === doc.dataset_id && ['PENDING', 'RUNNING', 'UNKNOWN'].includes(op.status)));
      const blocked_reason = load_count >= config.running_threshold ? 'THRESHOLD_REACHED' : !candidates.length ? 'NO_CANDIDATES' : null;
      const chosen = blocked_reason ? [] : candidates.slice(0, config.round_limit);
      run.round_summary = { load_count, candidate_count: candidates.length, submitted_count: chosen.length, blocked_reason, observed_at: now() };
      for (const doc of chosen) { makeOp(run, { dataset_id: doc.dataset_id, document_id: doc.document_id, step: 'parse', status: 'RUNNING', sent_at: now(), accepted_at: now(), input_data: { parse_retry: { limit: config.parse_retry_limit, used: 0, root_operation_id: id('parse_root') } }, result: { submitted: true, message: '远端已受理，等待最终解析状态' } }); Object.assign(doc, { parse_status: 'RUNNING', raw_parse_status: 'RUNNING', progress: 0, observed_at: now() }); parseReads.set(docKey(doc), 0); }
      if (blocked_reason) run.error = { code: blocked_reason, message: { THRESHOLD_REACHED: '所选知识库负载已达到触发阈值，本轮不新增提交', NO_CANDIDATES: '本次范围没有可提交的未解析文档' }[blocked_reason] };
      finishRun(run, blocked_reason ? 'SKIPPED' : 'SUCCEEDED');
      const blocked = blocked_reason && !['THRESHOLD_REACHED', 'NO_CANDIDATES'].includes(blocked_reason);
      if (blocked) { session.status = 'BLOCKED'; session.error = run.error; }
      else settleParsing(session, visible);
      session.next_due_at = activeSession(session) ? new Date(Date.now() + config.interval_minutes * 60000).toISOString() : null;
      updateDue(policy);
    });
    updateDue(policy); return run;
  }
  function wakeParsing(instanceId, datasetIds, manual = false) {
    let policy = policies.get(instanceId);
    if (!policy) { policy = { ...defaultPolicy(instanceId), configured: true, enabled: true, dataset_ids: [...datasetIds] }; policies.set(instanceId, policy); }
    if (!manual && !policy.enabled) return [];
    return datasetIds.map(datasetId => {
      let session = policy.sessions.find(session => ['ACTIVE', 'DRAINING', 'PAUSED', 'BLOCKED'].includes(session.status) && session.dataset_ids.includes(datasetId));
      if (!session) {
        session = { id: id('parse_session'), dataset_ids: [datasetId], status: 'ACTIVE', next_due_at: null, last_run_id: null, error: null };
        policy.sessions.unshift(session);
        parseSessionConfigs.set(session.id, { interval_minutes: policy.interval_minutes, running_threshold: policy.running_threshold, round_limit: policy.round_limit, parse_retry_limit: policy.parse_retry_limit });
        data.documents.filter(doc => doc.instance_id === instanceId && doc.dataset_id === datasetId && ['RUNNING', 'SCHEDULE'].includes(doc.parse_status)).forEach(doc => { if (!parseReads.has(docKey(doc))) parseReads.set(docKey(doc), 0); });
        parseRound(policy, session);
      } else {
        session.status = 'ACTIVE'; session.error = null; session.next_due_at = new Date(Date.now()).toISOString();
        const last = runs.find(run => run.id === session.last_run_id);
        if (!last || !isActiveRun(last.status)) parseRound(policy, session);
      }
      updateDue(policy); return session;
    });
  }
  function refreshParsing(policy) {
    for (const session of policy.sessions.filter(activeSession)) {
      const visible = data.documents.filter(doc => doc.instance_id === policy.instance_id && session.dataset_ids.includes(doc.dataset_id));
      observeParsing(visible);
      const last = runs.find(run => run.id === session.last_run_id);
      if (last && isActiveRun(last.status)) { advance(last); continue; }
      if (session.status === 'DRAINING' && !visible.some(doc => ['RUNNING', 'SCHEDULE'].includes(doc.parse_status))) {
        settleParsing(session, visible);
      } else if (session.status === 'ACTIVE' && (!session.next_due_at || Date.parse(session.next_due_at) <= Date.now())) parseRound(policy, session);
    }
    return updateDue(policy);
  }
  async function route(path, { method = 'GET', body, query = {}, csrfToken = '', signal } = {}) {
    if (signal?.aborted) throw new DOMException('已暂停', 'AbortError');
    if (path === '/auth/login' && method === 'POST') {
      if (body?.username !== 'demo' || body?.password !== 'demo123456') fail('INVALID_CREDENTIALS', '演示账号或密码错误', 401);
      session = { username: 'demo', csrf_token: crypto.randomUUID(), expires_at: new Date(Date.now() + 8 * 3600000).toISOString() }; keys.clear(); return session;
    }
    if (!session) fail('SESSION_EXPIRED', '请先登录运营中心', 401);
    if (method !== 'GET' && csrfToken !== session.csrf_token) fail('CSRF_FAILED', '会话校验失败，请重新登录', 403);
    if (path === '/auth/session' && method === 'GET') return session;
    if (path === '/auth/logout' && method === 'POST') { session = null; keys.clear(); return { logged_out: true }; }
    const parts = path.split('/').filter(Boolean), resource = parts[0], resourceId = parts[1], action = parts[2];
    if (resource === 'notifications') return notifications.route(path, { method, body, query });

    if (resource === 'connections') {
      if (!resourceId && method === 'GET') return paginate(data.connections.filter(item => !query.type || item.type === query.type), query);
      if (!resourceId && method === 'POST') {
        validateConnection(body); const secretKey = ['ragflow', 'model'].includes(body.type) ? 'api_key' : 'password';
        const connection = { id: id('conn'), name: body.name, type: body.type, config: { ...body.config }, secret_configured: { [secretKey]: true }, updated_at: now() };
        if (body.type === 'model') connection.config.timeout_seconds ??= 60;
        if (Object.values(body.secrets).some(value => /^(invalid|bad|wrong)/i.test(value))) badConnections.add(connection.id);
        data.connections.push(connection);
        if (connection.type === 'ragflow' && connection.config.is_default) for (const other of data.connections) if (other.id !== connection.id && other.type === 'ragflow') other.config.is_default = false;
        if (body.type === 'ragflow') { data.datasets[connection.id] = []; data.folders[connection.id] = [{ id: id('folder'), name: '根目录', parent_id: null }]; data.remoteFiles[connection.id] = []; }
        return connection;
      }
      const connection = find(data.connections, resourceId);
      if (!action && method === 'GET') return connection;
      if (!action && method === 'DELETE') {
        for (const [label, records] of [['工作流', data.workflows], ['运行记录', runs], ['文件记录', data.files], ['文档记录', data.documents], ['解析策略', [...policies.values()]], ['操作记录', operations]]) {
          if (referencesConnection(records, resourceId)) fail('CONNECTION_IN_USE', `该连接仍被${label}引用，不能删除`, 409);
        }
        data.connections.splice(data.connections.indexOf(connection), 1);
        for (const collection of [data.datasets, data.folders, data.remoteFiles]) delete collection[resourceId];
        badConnections.delete(resourceId);
        return { id: resourceId, deleted: true };
      }
      if (!action && method === 'PATCH') {
        const value = { ...connection, ...body, config: { ...connection.config, ...body.config } }; validateConnection(value, connection);
        if (body.config?.base_url && body.config.base_url !== connection.config.base_url && data.files.some(file => file.instance_id === connection.id)) fail('CONNECTION_IDENTITY_LOCKED', '已有处理记录的实例不能改指向另一服务，请另建连接', 409);
        if (Object.values(body.secrets || {}).some(value => value.trim())) { if (Object.values(body.secrets).some(value => /^(invalid|bad|wrong)/i.test(value))) badConnections.add(connection.id); else badConnections.delete(connection.id); }
        Object.assign(connection, { name: value.name, config: value.config, updated_at: now() });
        if (connection.type === 'ragflow' && connection.config.is_default) for (const other of data.connections) if (other.id !== connection.id && other.type === 'ragflow') other.config.is_default = false;
        return connection;
      }
      if (action === 'test' && method === 'POST') {
        const ok = !badConnections.has(connection.id);
        return { ok, checks: [{ name: connection.type === 'ragflow' ? '鉴权' : connection.type === 'model' ? '模型请求' : '只读连接', ok }, ...(connection.type === 'ragflow' ? [{ name: '知识库读取', ok }] : [])], error: ok ? null : { code: 'UPSTREAM_AUTH_FAILED', message: '演示凭据验证失败，请修改后测试' }, checked_at: now() };
      }
      instance(resourceId);
      if (action === 'datasets' && method === 'GET') return paginate(data.datasets[resourceId].filter(item => !query.name || item.name.includes(query.name)), query, true);
      if (action === 'folders' && method === 'GET') {
        const parent_id = query.parent_id || null; if (parent_id) find(data.folders[resourceId], parent_id);
        return { ...paginate(data.folders[resourceId].filter(folder => folder.parent_id === parent_id), query, true), parent_id };
      }
      if (action === 'files' && method === 'GET') { required(query.folder_id, '请选择文件夹', 'folder_id'); find(data.folders[resourceId], query.folder_id); return paginate(data.remoteFiles[resourceId].filter(file => file.folder_id === query.folder_id && (!query.name || file.name.includes(query.name))).map(({ folder_id, ...file }) => file), query, true); }
      if (action === 'documents' && method === 'GET') {
        required(query.dataset_id, '请选择知识库', 'dataset_id'); find(data.datasets[resourceId], query.dataset_id);
        const all = data.documents.filter(doc => doc.instance_id === resourceId && doc.dataset_id === query.dataset_id);
        observeParsing(all);
        return paginate(all.filter(doc => (!query.document_id || doc.document_id === query.document_id) && (!query.name || doc.name.includes(query.name)) && (!query.parse_status || doc.parse_status === query.parse_status)), query, true);
      }
      if (action === 'parse-policy') {
        const policy = policies.get(resourceId) || defaultPolicy(resourceId);
        if (method === 'DELETE' && !parts[3]) {
          if (!policy.configured) fail('NOT_FOUND', '该实例尚未保存解析策略', 404);
          if (runs.some(run => run.kind === 'PARSE_ROUND' && run.instance_id === resourceId && preventsDeletion(run))) fail('PARSE_POLICY_BUSY', '该实例仍有活动或待核对解析轮次，不能删除策略', 409);
          policies.delete(resourceId); return { id: resourceId, deleted: true };
        }
        if (method === 'GET') return refreshParsing(policy);
        if (method === 'PUT') { scope(resourceId, body.dataset_ids); for (const key of ['interval_minutes', 'running_threshold', 'round_limit']) required(Number.isInteger(body[key]) && body[key] > 0 && body[key] <= (key === 'interval_minutes' ? 10080 : 1000), '策略参数须为部署限额内的正整数', key); const retry = body.parse_retry_limit ?? 2; required(Number.isInteger(retry) && retry >= 0 && retry <= 5, '解析自动重试次数须为 0～5', 'parse_retry_limit'); required(typeof body.enabled === 'boolean', '启用参数必须为布尔值', 'enabled'); Object.assign(policy, { dataset_ids: [...body.dataset_ids], enabled: body.enabled, interval_minutes: body.interval_minutes, running_threshold: body.running_threshold, round_limit: body.round_limit, parse_retry_limit: retry, configured: true }); policies.set(resourceId, policy); return updateDue(policy); }
        if (method === 'POST' && parts[3] === 'stop') {
          if (!policy.configured) fail('POLICY_NOT_CONFIGURED', '请先保存该实例解析策略', 409);
          for (const session of policy.sessions.filter(activeSession)) {
            session.status = 'PAUSED'; session.next_due_at = null;
            const last = runs.find(run => run.id === session.last_run_id);
            if (last && isActiveRun(last.status)) { jobs.delete(last.id); finishRun(last, 'SKIPPED'); }
          }
          return updateDue(policy);
        }
        if (method === 'POST' && parts[3] === 'run') {
          if (!policy.configured) fail('POLICY_NOT_CONFIGURED', '请先保存该实例解析策略', 409);
          const sessions = wakeParsing(resourceId, policy.dataset_ids, true);
          return { ...accepted(find(runs, sessions[0].last_run_id)), session_ids: sessions.map(session => session.id) };
        }
      }
    }

    if (resource === 'sql' && resourceId === 'preview' && method === 'POST') {
      sqlCheck(body); required(['download', 'metadata'].includes(body.purpose), '请选择预览用途', 'purpose');
      const rows = [{ id: '9007199254740993', filename: '2026年政务公开工作要点.pdf', url: 'https://files.internal.example/docs/2026/001.pdf', updated_at: '2026-10-09T08:00:00.123456+08:00', title: '2026年政务公开工作要点', publisher: '综合办公室', active: false }, { id: '9007199254740994', filename: '行政规范性文件管理办法.pdf', url: 'https://files.internal.example/docs/2026/002.pdf', updated_at: '2026-10-09T08:00:00.123456+08:00', title: '行政规范性文件管理办法', publisher: '政策法规处', active: true }];
      const names = Object.keys(rows[0]); const issues = [];
      if (body.purpose === 'download') for (const field of ['business_key', 'file_name', 'file_url', 'updated_at']) if ((['file_name', 'file_url'].includes(field) || body.mapping?.[field]?.trim()) && !names.includes(body.mapping?.[field])) issues.push({ field, message: '请选择预览中存在的源列' });
      return { columns: names.map(name => ({ name, type: name === 'id' ? 'bigint（文本展示）' : name === 'active' ? 'boolean' : 'text' })), rows: rows.slice(0, Math.max(1, Math.min(100, body.limit || 100))), mapping_valid: !issues.length, issues, truncated: (body.limit || 100) < rows.length };
    }

    if (resource === 'workflows') {
      if (!resourceId && method === 'GET') return paginate(data.workflows.filter(workflow => !workflow.deleted_at && (!query.instance_id || workflow.instance_id === query.instance_id)).map(workflow => ({ ...workflow, stage_retry_limit: workflow.stage_retry_limit ?? 0 })), query);
      if (!resourceId && method === 'POST') { validateSavedWorkflow(body); const workflow = { stage_retry_limit: 2, ...clone(body), execution_mode: 'automatic', id: id('wf'), next_due_at: body.schedule?.enabled ? '2026-10-10T02:00:00+08:00' : null, cursor: null, identity_locked: false, updated_at: now() }; data.workflows.push(workflow); return workflow; }
      const workflow = savedWorkflow(resourceId);
      if (!action && method === 'GET') return { ...workflow, stage_retry_limit: workflow.stage_retry_limit ?? 0 };
      if (!action && method === 'DELETE') {
        if (runs.some(run => run.workflow_id === workflow.id && preventsDeletion(run))) fail('WORKFLOW_BUSY', '该工作流仍有活动或待核对运行，不能删除', 409);
        Object.assign(workflow, { deleted_at: now(), next_due_at: null, schedule: { ...workflow.schedule, enabled: false } });
        return { id: workflow.id, deleted: true };
      }
      if (!action && method === 'PATCH') {
        const value = { ...workflow, ...body };
        if (workflow.identity_locked || runs.some(run => run.workflow_id === workflow.id)) {
          const source = workflow.source, next = value.source;
          const key = source.mapping?.business_key?.trim() || null, nextKey = next.mapping?.business_key?.trim() || null;
          const timeColumn = source.mapping?.updated_at?.trim() || null, nextTimeColumn = next.mapping?.updated_at?.trim() || null;
          if (value.instance_id !== workflow.instance_id || next.type !== source.type || next.connection_id !== source.connection_id || nextKey !== key || (source.type === 'sql' && (next.time_parameter !== source.time_parameter || nextTimeColumn !== timeColumn || (!key && next.mapping?.file_url !== source.mapping?.file_url) || (source.time_parameter && next.timezone !== source.timezone)))) fail('WORKFLOW_IDENTITY_LOCKED', '已有运行记录后不能更换实例、来源、文件标识、时间列或增量方式；按任务时间推进时也不能更换自动参数和源时区，请新建工作流', 409);
        }
        validateSavedWorkflow(value); Object.assign(workflow, clone(value), { updated_at: now(), next_due_at: value.schedule?.enabled ? '2026-10-10T02:00:00+08:00' : null }); return workflow;
      }
      if (action === 'runs' && method === 'POST') {
        if (workflow.source.type === 'metadata_sql' && workflow.execution_mode === 'automatic') return route('/metadata/previews/sql', { method: 'POST', body: { ...workflow.source, workflow_id: workflow.id, instance_id: workflow.instance_id, dataset_ids: workflow.dataset_ids }, csrfToken });
        if (['metadata_sql', 'metadata_csv'].includes(workflow.source.type)) fail('METADATA_PREVIEW_REQUIRED', '元数据工作流须先预览目标，再确认执行');
        if (workflow.source.type === 'sql' && body?.start_at_override && !workflow.source.time_parameter && !workflow.source.mapping?.updated_at?.trim()) fail('INVALID_INPUT', '未配置时间参数或更新时间列，不能应用本次补数起点', 422);
        busy(workflow.id);
        let inputFiles = [];
        if (workflow.source.type === 'local_files') { const fileIds = body?.file_ids || workflow.source.file_ids || []; required(fileIds.length, '请选择已落盘文件，或通过目录导入上传本次输入', 'file_ids'); inputFiles = fileIds.map(fileId => { const file = find(data.files, fileId); required(file.receive_status === 'RECEIVED', '文件尚未完成接收'); if (file.instance_id === workflow.instance_id) return file; const copy = { ...clone(file), id: id('file'), instance_id: workflow.instance_id, workflow_id: workflow.id, folder_id: null, remote_file_id: null, documents: [], step_results: [] }; data.files.push(copy); return copy; }); }
        else if (workflow.source.type === 'ragflow_files') {
          const candidates = data.remoteFiles[workflow.instance_id].filter(file => file.folder_id === workflow.source.folder_id);
          const chosen = workflow.source.selection === 'unmapped_in_folder' ? candidates.filter(file => file.association_verified && !file.associations.length) : (body?.remote_file_ids || workflow.source.remote_file_ids || []).map(fileId => find(candidates, fileId));
          required(chosen.length, '没有可执行首次映射的远端文件', 'remote_file_ids');
          inputFiles = chosen.map(remote => { required(remote.association_verified, '远端关联未完整核实，不允许首次映射'); const file = { id: id('file'), instance_id: workflow.instance_id, workflow_id: workflow.id, import_run_id: null, business_key: null, relative_path: null, original_name: remote.name, upload_name: remote.name, size_bytes: remote.size_bytes, receive_status: 'RECEIVED', folder_id: remote.folder_id, remote_file_id: remote.id, step_results: [], documents: remote.associations.map(target => fileDocument(document(workflow.instance_id, target.dataset_id, target.document_id))) }; data.files.push(file); return file; });
        } else if (workflow.source.type === 'sql') {
          const sourceUrl = 'https://files.internal.example/docs/new.pdf';
          const businessKey = workflow.source.mapping?.business_key?.trim() ? '9007199254741999' : `url_${Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(sourceUrl))), byte => byte.toString(16).padStart(2, '0')).join('')}`;
          let file = data.files.find(item => item.workflow_id === workflow.id && item.business_key === businessKey);
          if (!file) { file = { id: id('file'), instance_id: workflow.instance_id, workflow_id: workflow.id, import_run_id: null, business_key: businessKey, source_url: sourceUrl, relative_path: null, original_name: '新增政务服务办理规范.pdf', upload_name: '新增政务服务办理规范.pdf', size_bytes: 725321, receive_status: 'RECEIVED', folder_id: null, remote_file_id: null, step_results: [], documents: [] }; data.files.push(file); }
          inputFiles = file.step_results.length && file.step_results.every(step => step.status === 'SUCCEEDED') ? [] : [file];
        }
        const run = makeRun('WORKFLOW', workflow.instance_id, workflow.id, workflow, body || {});
        if (workflow.source.type === 'sql') {
          run.download_folder = { id: `local_${run.id}`, name: `${workflow.name}_${run.id}` };
          inputFiles.forEach(file => { file.download_folder = run.download_folder; });
        }
        if (workflow.source.type === 'datasets') enqueue(run, () => { data.documents.filter(doc => doc.instance_id === run.instance_id && run.config_snapshot.dataset_ids.includes(doc.dataset_id) && doc.parse_status === 'UNSTART').forEach(doc => { if (doc.ready_to_parse !== false) makeOp(run, { dataset_id: doc.dataset_id, document_id: doc.document_id, step: 'parse_ready', status: 'SUCCEEDED', confirmed_at: now(), result: { message: '已准备候选，实际解析由实例策略执行' } }); }); finishRun(run, 'SUCCEEDED'); });
        else workflowJob(run, clone(workflow), inputFiles);
        return accepted(run);
      }
    }

    if (resource === 'imports') {
      if (!resourceId && method === 'POST') {
        const entries = manifest(body?.entries), workflow = savedWorkflow(body.workflow_id);
        required(workflow.source.type === 'local_files' && workflow.steps[0] === 'upload', '目录导入须选择以上传开头的本地文件工作流', 'workflow_id'); busy(workflow.id);
        const run = makeRun('IMPORT', workflow.instance_id, workflow.id, workflow, { entries }, 'RECEIVING'); run.current_step = 'upload';
        const usedNames = new Set();
        const files = entries.map(entry => { const file_id = id('file'); const original = entry.relative_path.split('/').pop().replace(/[<>:"|?*]/g, '_'); let upload_name = original; if (usedNames.has(upload_name)) { const dot = original.lastIndexOf('.'); upload_name = dot < 0 ? `${original}_${file_id}` : `${original.slice(0, dot)}_${file_id}${original.slice(dot)}`; } usedNames.add(upload_name); const item = { file_id, ...entry, upload_name, receive_status: 'PENDING', received_bytes: 0, error: null }; data.files.push({ id: file_id, instance_id: run.instance_id, workflow_id: workflow.id, import_run_id: run.id, business_key: null, relative_path: entry.relative_path, original_name: entry.relative_path.split('/').pop(), upload_name, size_bytes: entry.size_bytes, receive_status: 'PENDING', folder_id: null, remote_file_id: null, step_results: [], documents: [] }); return item; });
        imports.set(run.id, { entries, files }); const summary = importSummary(run, imports.get(run.id)); const { received_count, received_bytes, ...created } = summary; return created;
      }
      const run = find(runs, resourceId), receive = imports.get(resourceId) || fail('NOT_FOUND', '该运行不是目录导入', 404);
      if (!action && method === 'GET') return importSummary(run, receive);
      if (action === 'files' && method === 'GET') return paginate(receive.files.filter(file => !query.receive_status || file.receive_status === query.receive_status), query);
      if (action === 'resume' && method === 'POST') { if (run.status !== 'RECEIVING') fail('RUN_STATE_INVALID', '该导入已结束接收或已放弃，不能继续传输', 409); if (JSON.stringify(manifest(body.entries)) !== JSON.stringify(receive.entries)) fail('IMPORT_MANIFEST_CHANGED', '目录路径、大小或修改时间已改变，请另建导入', 409); return importSummary(run, receive); }
      if (action === 'files' && parts[4] === 'content' && method === 'PUT') {
        const file = receive.files.find(item => item.file_id === parts[3]) || fail('NOT_FOUND', '文件不属于该导入清单', 404);
        if (file.receive_status === 'RECEIVED') return { file_id: file.file_id, receive_status: file.receive_status, received_bytes: file.received_bytes };
        if (run.status !== 'RECEIVING') fail('RUN_STATE_INVALID', '该导入不再接收文件', 409);
        const upload = body instanceof FormData && body.get('file'); required(upload && typeof upload.size === 'number', '请选择一个文件', 'file');
        if (upload.size !== file.size_bytes) { Object.assign(file, { receive_status: 'FAILED', error: { code: 'FILE_SIZE_MISMATCH', message: '文件长度与登记清单不一致，未完成接收' } }); fail('FILE_SIZE_MISMATCH', file.error.message, 409); }
        Object.assign(file, { receive_status: 'RECEIVED', received_bytes: upload.size, error: null }); find(data.files, file.file_id).receive_status = 'RECEIVED';
        return { file_id: file.file_id, receive_status: file.receive_status, received_bytes: file.received_bytes };
      }
      if (action === 'complete' && method === 'POST') {
        if (run.status !== 'RECEIVING') { if (run.status === 'SKIPPED') fail('RUN_STATE_INVALID', '已放弃输入不能启动', 409); return accepted(run); }
        if (receive.files.some(file => file.receive_status !== 'RECEIVED')) fail('IMPORT_INCOMPLETE', '还有文件未完成接收，请补传后启动后台步骤', 409);
        const workflow = run.config_snapshot; workflowJob(run, workflow, receive.files.map(file => find(data.files, file.file_id))); return accepted(run);
      }
    }

    if (resource === 'metadata' && resourceId === 'previews' && method === 'POST') {
      if (action === 'sql') {
        sqlCheck(body); const locator = body.mapping?.locator || {}, mapping = body.mapping?.metadata || {};
        const rows = ['doc_policy_01', 'document_missing', 'doc_policy_09', 'doc_policy_02', 'doc_policy_10'].map((documentId, index) => { const values = {}; if (locator.document_id) values[locator.document_id] = documentId; if (locator.file_name) values[locator.file_name] = index === 0 ? '2026年政务公开工作要点.pdf' : index === 3 ? '行政规范性文件管理办法.pdf' : '不存在的文档.pdf'; if (locator.dataset_id) values[locator.dataset_id] = body.dataset_ids?.[0]; if (locator.local_file_id) values[locator.local_file_id] = index === 0 ? 'file_policy_01' : 'file_missing'; for (const [field, column] of Object.entries(mapping)) values[column] = /有效|active/i.test(field + column) ? false : /金额|数量|count/i.test(field + column) ? 0 : /单位|publisher/i.test(field + column) ? '政策法规处' : `2026 · ${index === 0 ? '政务公开工作要点' : '行政规范性文件管理办法'}`; return { values }; });
        return metadataPreview(body, rows);
      }
      if (action === 'csv') {
        required(body instanceof FormData, 'CSV 预览须使用文件表单', 'file'); const file = body.get('file'); required(file && typeof file.arrayBuffer === 'function', '请选择 CSV 文件', 'file');
        if (file.size > 20 * 1024 * 1024) fail('INPUT_TOO_LARGE', 'CSV 超过 20 MiB，请拆分后预览', 413);
        let config, text; try { config = JSON.parse(body.get('config')); text = new TextDecoder('utf-8', { fatal: true }).decode(await file.arrayBuffer()); } catch { fail('INVALID_INPUT', 'CSV 必须为 UTF-8，且 config 须为合法 JSON'); }
        return metadataPreview(config, parseCsv(text));
      }
      if (parts[3] === 'execute') {
        const run = find(runs, action); if (run.kind !== 'METADATA') fail('RUN_STATE_INVALID', '该运行不是元数据预览', 409);
        if (body && Object.keys(body).length) fail('INVALID_INPUT', '确认时不能重新提交 SQL、CSV 或映射');
        if (run.status !== 'AWAITING_CONFIRMATION') { if (jobs.has(run.id)) return accepted(run); fail('RUN_STATE_INVALID', '请等待预览完成后确认', 409); }
        const valid = operations.filter(op => op.run_id === run.id && !op.error);
        if (!valid.length) fail('NO_VALID_TARGETS', '该预览没有有效目标，请修改输入后重新预览', 409);
        for (const op of valid) { op.sent_at = now(); const doc = document(run.instance_id, op.dataset_id, op.document_id); doc.ready_to_parse = false; }
        enqueue(run, () => { for (const op of valid) { const doc = document(run.instance_id, op.dataset_id, op.document_id); const old = metadata.get(docKey(doc)); for (const change of op.result.changes) Object.defineProperty(old, change.field, { value: change.new_value, enumerable: true, writable: true, configurable: true }); doc.ready_to_parse = true; completeOp(op, { ...op.result, ...(op.result.changes.length ? {} : { skipped: true, reason: '元数据没有变化' }) }); for (const file of data.files) for (const target of file.documents) if (file.instance_id === run.instance_id && target.document_id === doc.document_id && target.dataset_id === doc.dataset_id) { target.metadata_status = 'SUCCEEDED'; target.ready_to_parse = true; } } finishRun(run, operations.some(op => op.run_id === run.id && op.error) ? 'PARTIAL_FAILED' : 'SUCCEEDED'); });
        return accepted(run);
      }
    }

    if (resource === 'runs') {
      if (!resourceId && method === 'GET') {
        runs.filter(run => ['PAUSING', 'STOPPING'].includes(run.control_state)).forEach(advance);
        return paginate(runs.map(detail).filter(run => (query.status === 'DELETED' || !run.deleted_at) && ['instance_id', 'workflow_id', 'kind', 'status'].every(key => !query[key] || run[key] === query[key])), query);
      }
      const run = find(runs, resourceId);
      if (!action && method === 'GET') { advance(run); return detail(run); }
      if (!action && method === 'DELETE') {
        if (run.deleted_at) return detail(run);
        if (!controlActions(run).includes('delete')) fail('RUN_NOT_DELETABLE', '请先停止运行并核对未决远端结果，再删除记录', 409);
        run.deleted_at = now(); return detail(run);
      }
      if (run.deleted_at && method !== 'GET') fail('RUN_CONTROL_NOT_ALLOWED', '已删除的运行仅保留只读审计', 409);
      if (action === 'control' && method === 'POST') {
        required(['pause', 'start', 'stop'].includes(body?.action), '请选择暂停、启动或停止动作', 'action');
        if (!controlActions(run).includes(body.action)) fail('RUN_CONTROL_NOT_ALLOWED', '当前运行状态不允许此动作，请刷新后重试', 409);
        if (body.action === 'start') run.control_state = null;
        else run.control_state = body.action === 'pause' ? 'PAUSING' : 'STOPPING';
        if (run.kind === 'PARSE_ROUND') {
          const policy = policies.get(run.instance_id), parseSession = policy?.sessions.find(session => session.last_run_id === run.id);
          if (parseSession) { parseSession.status = body.action === 'start' ? 'ACTIVE' : 'PAUSED'; parseSession.next_due_at = body.action === 'start' ? now() : null; updateDue(policy); }
        }
        return detail(run);
      }
      if (action === 'operations' && method === 'GET') {
        observeParsing(data.documents.filter(doc => doc.instance_id === run.instance_id && operations.some(op => op.run_id === run.id && op.step === 'parse' && op.dataset_id === doc.dataset_id && op.document_id === doc.document_id)));
        return paginate(operations.filter(op => op.run_id === run.id && (query.include_history || !op.superseded_by && !op.result?.superseded_by) && ['step', 'status', 'file_id', 'document_id'].every(key => !query[key] || op[key] === query[key])).map(op => {
          const retry_allowed = retryAllowed(run, op);
          return { ...op, retry_allowed, allowed_actions: stoppedReconcileAllowed(run, op) ? ['reconcile'] : run.deleted_at || run.control_state ? [] : run.config_snapshot.execution_mode === 'automatic' ? (retry_allowed ? ['retry'] : []) : op.allowed_actions };
        }), query);
      }
      if (action === 'discard' && method === 'POST') { if (run.status === 'SKIPPED' && run.error?.code === 'INPUT_DISCARDED') return accepted(run); if (!['RECEIVING', 'AWAITING_CONFIRMATION'].includes(run.status) || operations.some(op => op.run_id === run.id && op.sent_at)) fail('RUN_NOT_DISCARDABLE', '仅尚未发送远端请求的目录输入或元数据预览允许放弃', 409); jobs.delete(run.id); run.error = { code: 'INPUT_DISCARDED', message: '运营人员放弃了尚未执行的输入，记录和已接收文件保留' }; finishRun(run, 'SKIPPED'); return accepted(run); }
      if (action === 'retry' && method === 'POST') {
        if (Object.hasOwn(body || {}, 'stage_retry_limit')) required(Number.isInteger(body.stage_retry_limit) && body.stage_retry_limit >= 0 && body.stage_retry_limit <= 5, '阶段自动重试次数须为 0 至 5 的整数', 'stage_retry_limit');
        if (isActiveRun(run.status) || run.control_state) fail('RUN_BUSY', '该运行仍在执行或已受运行控制，不能重复启动', 409);
        required((body?.all_matching === true) !== (Array.isArray(body?.operation_ids) && body.operation_ids.length > 0), '请选择明确操作或当前筛选全部操作');
        const matching = operations.filter(op => op.run_id === run.id && retryAllowed(run, op));
        const selected = body.all_matching ? matching.filter(op => ['step', 'status', 'file_id', 'document_id'].every(key => !body.filters?.[key] || op[key] === body.filters[key])) : [...new Set(body.operation_ids)].map(operationId => matching.find(op => op.id === operationId) || fail('OPERATION_NOT_ALLOWED', '所选操作不属于当前可重试范围', 409));
        required(selected.length, '当前范围没有可重试操作'); busy(run.workflow_id);
        delete run.input_snapshot.stage_retry_limit;
        if (Object.hasOwn(body, 'stage_retry_limit')) run.input_snapshot.stage_retry_limit = body.stage_retry_limit;
        run.notification_cycle = (run.notification_cycle || 1) + 1;
        const attempts = selected.map(original => { const attempt = makeOp(run, { file_id: original.file_id, dataset_id: original.dataset_id, document_id: original.document_id, step: original.step, attempt: original.attempt + 1, input_data: original.input_data, source_identity: clone(original.source_identity) }); original.superseded_by = attempt.id; original.allowed_actions = []; return attempt; });
        if (selected.some(op => op.input_data?.source_scan)) {
          const frozen = workflowInputs.get(run.id); workflowJob(run, frozen.workflow, frozen.inputFiles, attempts.find(op => op.input_data?.source_scan));
        } else enqueue(run, () => {
          for (const op of attempts) {
            completeOp(op, { message: '演示自动核实并在原运行完成重试' });
            if (op.file_id) {
              const file = find(data.files, op.file_id), step = file.step_results.find(item => item.step === op.step);
              if (step) Object.assign(step, { status: 'SUCCEEDED', error: null });
              if (op.step === 'metadata') operations.filter(item => item.run_id === run.id && item.file_id === op.file_id && item.step === 'parse_ready' && item.status === 'PENDING' && !item.superseded_by).forEach(item => completeOp(item));
            }
          }
          const remaining = operations.filter(op => op.run_id === run.id && !op.superseded_by && ['FAILED', 'UNKNOWN'].includes(op.status));
          run.error = remaining[0]?.error || null; finishRun(run, remaining.length ? 'PARTIAL_FAILED' : 'SUCCEEDED');
        });
        return accepted(run);
      }
      if (['resume', 'reconcile'].includes(action) && method === 'POST') {
        if (run.control_state && !(run.control_state === 'STOPPED' && action === 'reconcile')) fail('RUN_CONTROL_NOT_ALLOWED', '请先按运行控制状态处理本轮任务', 409);
        required(Array.isArray(body?.operation_ids) && body.operation_ids.length > 0, '至少选择一个操作', 'operation_ids');
        const selected = [...new Set(body.operation_ids)].map(operationId => operations.find(op => op.run_id === run.id && op.id === operationId) || fail('NOT_FOUND', '操作不属于该运行', 404));
        if (selected.some(op => run.control_state === 'STOPPED' ? !stoppedReconcileAllowed(run, op) : !op.allowed_actions.includes(action))) fail('OPERATION_NOT_ALLOWED', action === 'resume' ? '所选操作不能安全恢复；不明结果必须先核对' : '所选操作不允许核对', 409);
        if (action === 'resume') {
          run.notification_cycle = (run.notification_cycle || 1) + 1;
          if (run.workflow_id) busy(run.workflow_id);
          if (selected.some(op => op.input_data?.source_scan)) {
            required(selected.length === 1, '源扫描须单独恢复', 'operation_ids');
            const original = selected[0], frozen = workflowInputs.get(run.id); original.allowed_actions = [];
            const attempt = makeOp(run, { step: 'download', attempt: original.attempt + 1, input_data: { source_scan: true } });
            workflowJob(run, frozen.workflow, frozen.inputFiles, attempt); return accepted(run);
          }
          const attempts = selected.map(op => { op.allowed_actions = []; return makeOp(run, { file_id: op.file_id, dataset_id: op.dataset_id, document_id: op.document_id, step: op.step, attempt: op.attempt + 1, source_identity: clone(op.source_identity) }); });
          enqueue(run, () => {
            attempts.forEach(op => {
              completeOp(op, { message: '演示恢复已完成，保留原尝试结果' });
              if (op.document_id) document(run.instance_id, op.dataset_id, op.document_id).ready_to_parse = true;
              if (op.file_id) {
                const file = find(data.files, op.file_id), step = file.step_results.find(result => result.step === op.step);
                if (step) Object.assign(step, { status: 'SUCCEEDED', error: null });
                file.documents.forEach(target => { if (!op.document_id || target.document_id === op.document_id) { target.metadata_status = 'SUCCEEDED'; target.ready_to_parse = true; } });
                if (op.step === 'metadata') {
                  const next = file.step_results.find(result => result.step === 'parse_ready' && result.status === 'PENDING');
                  if (next) { next.status = 'SUCCEEDED'; operations.filter(pending => pending.run_id === run.id && pending.file_id === file.id && pending.step === 'parse_ready' && pending.status === 'PENDING').forEach(pending => completeOp(pending, { message: '恢复前置元数据后，已继续准备解析候选' })); }
                }
              }
            });
            finishRun(run, operations.some(op => op.run_id === run.id && op.status === 'UNKNOWN') ? 'NEEDS_REVIEW' : operations.some(op => op.run_id === run.id && op.allowed_actions.includes('resume')) ? 'PARTIAL_FAILED' : 'SUCCEEDED');
          }); return accepted(run);
        }
        const check = makeRun('RECONCILE', run.instance_id, null, {}, { run_id: run.id, operation_ids: body.operation_ids });
        const checks = selected.map(original => makeOp(check, { file_id: original.file_id, dataset_id: original.dataset_id, document_id: original.document_id, step: 'reconcile', result: { source_run_id: run.id, source_operation_id: original.id } }));
        enqueue(check, () => { checks.forEach((op, index) => { const original = selected[index]; original.status = 'UNKNOWN'; original.allowed_actions = ['reconcile']; original.error = { code: 'EVIDENCE_INSUFFICIENT', message: '只读查询仍无法唯一确认结果，请在 RAGFlow 界面核实；未发送重试写请求' }; completeOp(op, { ...op.result, confirmed: false, remote_status: 'UNKNOWN', message: original.error.message }); }); finishRun(check, 'SUCCEEDED'); }); return accepted(check);
      }
    }
    if (resource === 'downloads') {
      const instanceId = method === 'DELETE' ? body?.instance_id : query.instance_id || body?.instance_id;
      instance(instanceId);
      const downloaded = data.files.filter(file => file.instance_id === instanceId && !file.import_run_id && !file.local_deleted && file.receive_status === 'RECEIVED' && file.step_results?.some(step => step.step === 'download' && step.status === 'SUCCEEDED'));
      const batches = new Map();
      for (const file of downloaded) {
        const folder = localFolder(file), workflow = data.workflows.find(item => item.id === file.workflow_id);
        if (!batches.has(folder.id)) batches.set(folder.id, { ...folder, instance_id: instanceId, path: `downloads/${folder.name}`, workflow_name: workflow?.name || folder.name, run_id: null, created_at: file.created_at || '2026-10-09T08:00:00+08:00', file_count: 0, total_bytes: 0, files: [] });
        const batch = batches.get(folder.id); batch.file_count++; batch.total_bytes += file.size_bytes;
        batch.files.push({ ...file, available: true, extension: file.original_name.match(/\.[^.]+$/)?.[0]?.toLowerCase() || '', created_at: batch.created_at, local_path: `${batch.path}/${file.upload_name}` });
      }
      if (resourceId === 'folders' && !action && method === 'GET') return paginate([...batches.values()].filter(batch => !query.name || batch.name.toLowerCase().includes(query.name.toLowerCase())).map(({ files, ...folder }) => folder), query);
      if (resourceId === 'folders') {
        const batch = find([...batches.values()], action);
        if (!parts[3] && method === 'DELETE') {
          required(body.all === true && body.file_ids === undefined || (body.all === undefined || body.all === false) && Array.isArray(body.file_ids) && body.file_ids.length > 0, '请选择整批或文件列表');
          if (body.file_ids) required(body.file_ids.every(identifier => typeof identifier === 'string' && identifier.trim()) && new Set(body.file_ids).size === body.file_ids.length, '文件列表不能包含空值或重复文件', 'file_ids');
          const selected = body.all === true ? batch.files : body.file_ids.map(identifier => find(batch.files, identifier));
          for (const file of selected) Object.assign(find(data.files, file.id), { local_deleted: true, receive_status: 'DELETED' });
          return { folder_id: batch.id, deleted_file_ids: selected.map(file => file.id), deleted_count: selected.length, deleted_bytes: selected.reduce((total, file) => total + file.size_bytes, 0), folder_deleted: selected.length === batch.file_count };
        }
        if (parts[3] === 'files' && method === 'GET') return paginate(batch.files.filter(file => !query.name || file.original_name.toLowerCase().includes(query.name.toLowerCase())), query);
        if (parts[3] === 'archive' && method === 'POST') {
          required(body.all === true && body.file_ids === undefined || body.all !== true && Array.isArray(body.file_ids) && body.file_ids.length, '请选择整批或文件列表');
          if (body.file_ids) for (const identifier of body.file_ids) find(batch.files, identifier);
        } else fail('NOT_FOUND', '演示接口不存在', 404);
      } else if (resourceId === 'files' && parts[3] === 'content' && method === 'GET') find(downloaded, action);
      else fail('NOT_FOUND', '演示接口不存在', 404);
      // shortcut: demo inventory has no file bodies; binary exports require the real backend.
      fail('DEMO_DOWNLOAD_UNAVAILABLE', '演示模式没有真实文件内容，请连接实际后端下载', 409);
    }
    if (resource === 'local-folders' && method === 'GET') {
      const files = data.files.filter(file => !file.local_deleted && file.receive_status === 'RECEIVED' && (!query.instance_id || file.instance_id === query.instance_id));
      const folders = new Map();
      for (const file of files) { const folder = localFolder(file); const existing = folders.get(folder.id); if (existing) existing.file_count++; else folders.set(folder.id, { ...folder, file_count: 1, created_at: file.created_at || '2026-10-09T08:00:00+08:00' }); }
      if (!resourceId) return paginate([...folders.values()], query);
      find([...folders.values()], resourceId);
      if (action === 'files') return paginate(files.filter(file => localFolder(file).id === resourceId).map(file => ({ ...file, download_folder: localFolder(file) })), query);
    }
    if (resource === 'files') {
      if (!resourceId && method === 'GET') return paginate(data.files.filter(file => ['instance_id', 'workflow_id', 'import_run_id', 'receive_status'].every(key => !query[key] || file[key] === query[key])), query);
      if (resourceId && method === 'GET') return find(data.files, resourceId);
    }
    if (resource === 'analyses' && method === 'POST') {
      instance(body?.instance_id); const model = find(data.connections, body.model_connection_id); required(model.type === 'model', '请选择模型连接', 'model_connection_id'); required(Array.isArray(body.documents) && body.documents.length, '请选择解析失败的文档', 'documents');
      const docs = body.documents.map(target => { const doc = document(body.instance_id, target.dataset_id, target.document_id); required(doc.parse_status === 'FAIL', '只接受当前确认处于 FAIL 的文档', 'documents'); return doc; });
      const run = makeRun('ANALYSIS', body.instance_id, null, { model_connection_id: model.id }, body); run.current_step = 'analyze'; const ops = docs.map(doc => makeOp(run, { dataset_id: doc.dataset_id, document_id: doc.document_id, step: 'analyze' }));
      enqueue(run, () => { for (const op of ops) { if (badConnections.has(model.id)) Object.assign(op, { status: 'FAILED', error: { code: 'MODEL_UNAVAILABLE', message: '分析模型不可用，原文档解析状态保持不变' } }); else completeOp(op, { possible_causes: ['扫描页图像清晰度不足，OCR 无法识别有效文本', '当前 PDF 解析器配置与文档格式不匹配'], suggested_steps: ['在 RAGFlow 中检查文件完整性与扫描清晰度', '核实 OCR 和 PDF 解析器配置，修复后在 RAGFlow 原界面重新解析'], retry_after_fix: true }); } finishRun(run, badConnections.has(model.id) ? 'FAILED' : 'SUCCEEDED'); }); return accepted(run);
    }
    fail('NOT_FOUND', '演示接口不存在', 404);
  }

  return async (path, options = {}) => {
    const method = (options.method || 'GET').toUpperCase();
    const key = options.idempotencyKey;
    const fingerprint = requestFingerprint(path, { ...options, method });
    const identity = key ? `${session?.csrf_token || 'signed-out'}:${method}:${path}:${key}` : null;
    if (identity && keys.has(identity)) {
      if (!session) fail('SESSION_EXPIRED', '请先登录运营中心', 401);
      if (method !== 'GET' && options.csrfToken !== session.csrf_token) fail('CSRF_FAILED', '会话校验失败，请重新登录', 403);
      const prior = keys.get(identity); if (prior.fingerprint !== fingerprint) fail('IDEMPOTENCY_CONFLICT', '同一幂等键不能用于不同输入', 409); return clone(await prior.promise);
    }
    const promise = route(path, { ...options, method });
    if (identity) keys.set(identity, { fingerprint, promise });
    try { return clone(await promise); }
    catch (error) { if (identity) keys.delete(identity); throw error; }
  };
}

export const demoApi = createDemoApi();

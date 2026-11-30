import test from 'node:test';
import assert from 'node:assert/strict';
import { summarizeRun } from '../src/run-overview.mjs';
import { statusNames } from '../src/status.mjs';

const counts = { PENDING: 0, RUNNING: 0, SUCCEEDED: 12, FAILED: 0, UNKNOWN: 0 };
const workflow = { kind: 'WORKFLOW', status: 'SUCCEEDED', current_step: 'parse_ready', config_snapshot: { steps: ['download', 'upload', 'map', 'metadata', 'parse_ready'] }, operation_counts: counts };

test('run control states outrank failures and explain safe completion without relabeling them as failure', () => {
  for (const [status, label] of [['PAUSING', '暂停中'], ['PAUSED', '已暂停'], ['STOPPING', '停止中'], ['STOPPED', '已停止'], ['DELETED', '已删除']]) {
    const view = summarizeRun({ ...workflow, status, operation_counts: { FAILED: 2, UNKNOWN: 1 } });
    assert.equal(statusNames[status], label);
    assert.match(view.stage, new RegExp(label));
    assert.doesNotMatch(view.stage, /失败|待核对/);
    if (['PAUSING', 'STOPPING'].includes(status)) assert.match(view.message, /在途请求.*安全收尾/);
    if (status === 'PAUSED') assert.match(view.message, /原运行.*成功项/);
    if (status === 'DELETED') assert.match(view.message, /保留.*文件.*元数据.*审计/);
  }
});

test('parse controls explain that accepted remote parsing continues', () => {
  for (const status of ['PAUSING', 'PAUSED', 'STOPPING', 'STOPPED']) {
    const view = summarizeRun({ kind: 'PARSE_ROUND', status, operation_counts: { RUNNING: 2 } });
    assert.match(view.message, /远端已受理.*解析.*继续/);
  }
});

test('stage retry progress uses extra rounds and separates confirming from manual decisions', () => {
  const view = summarizeRun({ ...workflow, status: 'RUNNING', current_step: 'upload',
    stage_retry: { stage: 'upload', round: 1, limit: 2, recovered: 8, failed: 1, confirming: 2, manual_review: 3 } });
  assert.match(view.stage, /上传.*第1\/2轮/);
  assert.match(view.message, /已恢复8/);
  assert.match(view.message, /失败1/);
  assert.match(view.message, /结果确认中2/);
  assert.match(view.message, /需人工处理3/);
  assert.doesNotMatch(JSON.stringify(view), /百分|%/);
});

test('ready workflow completion does not claim remote parsing has completed', () => {
  const view = summarizeRun(workflow);
  assert.equal(view.stage, '工作流步骤已完成');
  assert.match(view.message, /候选就绪不代表.*解析成功/);
  assert.equal(view.next.target, 'parsing');
  assert.doesNotMatch(JSON.stringify(view), /100%|全部文件.*解析成功/);
});

test('a finished run shows the last step as history rather than still uploading', () => {
  const view = summarizeRun({ ...workflow, current_step: 'upload', config_snapshot: { steps: ['download', 'upload'] } });
  assert.equal(view.stage, '工作流步骤已完成');
  assert.doesNotMatch(view.stage, /正在/);
  assert.equal(view.next.target, 'operations');
});

test('an active workflow names its current stage without guessing a percentage', () => {
  const view = summarizeRun({ ...workflow, status: 'RUNNING', current_step: 'upload' });
  assert.equal(view.stage, '正在上传');
  assert.equal(view.next.step, 'upload');
  assert.doesNotMatch(JSON.stringify(view), /%/);
});

test('a successful parse submission still waiting for remote results is clearly distinguished', () => {
  const view = summarizeRun({ kind: 'PARSE_ROUND', status: 'SUCCEEDED', operation_counts: { ...counts, RUNNING: 8, FAILED: 2 } });
  assert.equal(view.stage, '等待远端解析结果');
  assert.match(view.message, /8 项解析操作.*远端终态/);
  assert.match(view.message, /2 项失败/);
  assert.deepEqual(view.next, { target: 'operations', label: '查看失败操作', status: 'FAILED' });
});

test('parse failures discovered after run completion stay visible', () => {
  const view = summarizeRun({ kind: 'PARSE_ROUND', status: 'SUCCEEDED', operation_counts: { ...counts, FAILED: 3 } });
  assert.equal(view.stage, '部分解析操作失败');
  assert.equal(view.next.status, 'FAILED');
});

test('uncertain parse results are internally confirmed without a manual-review prompt', () => {
  const view = summarizeRun({ kind: 'PARSE_ROUND', status: 'SUCCEEDED', operation_counts: { ...counts, UNKNOWN: 3 } });
  assert.equal(view.stage, '解析结果确认中');
  assert.match(view.message, /后台只读核实/);
  assert.match(view.message, /不需要人工核对/);
  assert.equal(view.next.target, 'parsing');
  assert.doesNotMatch(JSON.stringify(view), /待核对操作|reconcile/);
});

test('unknown outcomes do not automatically authorize metadata overwrite', () => {
  const view = summarizeRun({ ...workflow, status: 'NEEDS_REVIEW', operation_counts: { ...counts, UNKNOWN: 4, FAILED: 1 } });
  assert.equal(view.stage, '存在结果待核对的操作');
  assert.equal(view.next.status, 'UNKNOWN');
  assert.doesNotMatch(JSON.stringify(view), /强制覆盖|metadata/);
});

test('no candidate and threshold skips explain the reason without claiming the library is parsed', () => {
  for (const [reason, expected] of [['NO_CANDIDATES', /暂无可提交/], ['THRESHOLD_REACHED', /阈值/]]) {
    const view = summarizeRun({ kind: 'PARSE_ROUND', status: 'SKIPPED', round_summary: { blocked_reason: reason, submitted_count: 0 } });
    assert.equal(view.stage, '本轮未新增提交');
    assert.match(view.message, expected);
    assert.equal(view.next.target, 'parsing');
    assert.doesNotMatch(view.message, /全部.*解析完成/);
  }
});

test('a completed parse round with missing counts does not invent success totals', () => {
  const view = summarizeRun({ kind: 'PARSE_ROUND', status: 'SUCCEEDED' });
  assert.equal(view.stage, '本轮检查和提交已结束');
  assert.match(view.message, /解析管理/);
  assert.doesNotMatch(view.message, /成功 0|全部.*完成/);
});

test('a paused round retains already accepted submissions after their remote operations finish', () => {
  const view = summarizeRun({ kind: 'PARSE_ROUND', status: 'SKIPPED', operation_counts: counts, round_summary: { submitted_count: 10, blocked_reason: 'PARSE_SESSION_PAUSED' } });
  assert.equal(view.stage, '本轮已停止继续提交');
  assert.match(view.message, /已受理 10 项/);
  assert.match(view.message, /暂停/);
  assert.doesNotMatch(view.message, /没有新增执行/);
});

test('a skipped legacy round without submission counts does not invent a zero count', () => {
  const view = summarizeRun({ kind: 'PARSE_ROUND', status: 'SKIPPED' });
  assert.equal(view.stage, '本轮未继续执行');
  assert.doesNotMatch(view.message, /没有新增执行|未新增提交/);
});

test('queued and receiving inputs point to existing refresh or resume actions', () => {
  assert.deepEqual(summarizeRun({ status: 'QUEUED' }).next, { target: 'refresh', label: '刷新运行' });
  assert.deepEqual(summarizeRun({ status: 'RECEIVING' }).next, { target: 'import', label: '继续目录上传' });
  assert.deepEqual(summarizeRun({ status: 'AWAITING_CONFIRMATION' }).next, { target: 'preview', label: '查看冻结预览' });
});

test('a run-level failure with no failed operation count retains an unfiltered diagnostic entry', () => {
  const view = summarizeRun({ ...workflow, status: 'FAILED', operation_counts: counts, error: { message: '读取来源失败' } });
  assert.equal(view.stage, '本次运行失败');
  assert.equal(view.next.target, 'operations');
  assert.equal(view.next.status, undefined);
});

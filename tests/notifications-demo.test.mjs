import test from 'node:test';
import assert from 'node:assert/strict';
import { createDemoApi } from '../src/demo.js';
import { createNotificationDemo } from '../src/notifications-demo.mjs';

async function signedIn() { const request = createDemoApi(), session = await request('/auth/login', { method:'POST', body: { username:'demo', password:'demo123456' } }); return (path, options = {}) => request(path, { ...options, csrfToken:session.csrf_token }); }
const channel = { name:'验收群', type:'wecom', enabled:true, config:{verify_tls:true,timeout_seconds:10}, secrets:{webhook_url:'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-secret'} };
const task = { name:'结束通知', enabled:true, instance_ids:['conn_ragflow_a'], channel_ids:[], workflow_ids:[], kinds:['WORKFLOW'], statuses:['SUCCEEDED','PARTIAL_FAILED','FAILED','NEEDS_REVIEW'], child_anomalies:true, parse_mode:'final', template:{title:'{{instance_name}}｜{{run_name}}',body:'原因：{{event_name}}',fields:['time','error','link']},base_url:'' };

test('demo channels hide Webhooks, reject referenced deletion, and test only in memory', async t => {
  let network = 0; const oldFetch = globalThis.fetch; globalThis.fetch = () => { network++; throw new Error('network forbidden'); }; t.after(() => { globalThis.fetch = oldFetch; });
  const api = await signedIn(), saved = await api('/notifications/channels',{method:'POST',body:channel});
  assert.equal(saved.secret_configured,true); assert.equal(JSON.stringify(saved).includes('test-secret'),false);
  await api('/notifications/tasks',{method:'POST',body:{...task,channel_ids:[saved.id]}});
  await assert.rejects(api(`/notifications/channels/${saved.id}`,{method:'DELETE'}), /引用/);
  await api(`/notifications/channels/${saved.id}`,{method:'PATCH',body:{enabled:false}});
  const queued = await api(`/notifications/channels/${saved.id}/test`,{method:'POST'}); assert.equal(queued.status,'PENDING');
  const delivered = await api(`/notifications/deliveries/${queued.delivery_id}`); assert.equal(delivered.status,'SUCCEEDED'); assert.match(delivered.content,/演示/); assert.equal(network,0);
});

test('demo accepts an internal proxy Webhook endpoint', async () => {
  const api = await signedIn();
  const saved = await api('/notifications/channels',{method:'POST',body:{...channel,name:'代理群',
    secrets:{webhook_url:'http://192.0.2.10:8080/custom/webhook?key=proxy-secret'}}});
  assert.equal(saved.secret_configured,true);
  assert.equal(JSON.stringify(saved).includes('proxy-secret'),false);
});

test('demo preview creates no delivery while task filters and bulk actions share the server scope', async () => {
  const api = await signedIn(), saved = await api('/notifications/channels',{method:'POST',body:channel});
  const config = {...task,channel_ids:[saved.id]}; await api('/notifications/tasks',{method:'POST',body:config});
  const before = await api('/notifications/deliveries'); const preview = await api('/notifications/preview',{method:'POST',body:{task:config}});
  assert.match(preview.content,/已完成/); assert.equal(preview.sample,true); assert.equal((await api('/notifications/deliveries')).total,before.total);
  const disabled = await api('/notifications/tasks/bulk',{method:'POST',body:{action:'disable',all_matching:true,filters:{name:'结束',enabled:true}}}); assert.equal(disabled.updated_count,1);
  assert.equal((await api('/notifications/tasks',{query:{enabled:false}})).total,1);
});

test('demo workflow notifications retain frozen content and retry the same delivery ID', async () => {
  const api=await signedIn(), c=await api('/notifications/channels',{method:'POST',body:channel});
  await api('/notifications/tasks',{method:'POST',body:{...task,channel_ids:[c.id]}});
  const started=await api('/workflows/wf_policy/runs',{method:'POST',body:{}}); await api(`/runs/${started.run_id}`); await api(`/runs/${started.run_id}`);
  const result=await api('/notifications/deliveries',{query:{run_id:started.run_id}}); assert.equal(result.total,1);
  const d=await api(`/notifications/deliveries/${result.items[0].id}`), frozen=d.content;
  await api('/notifications/deliveries/retry',{method:'POST',body:{delivery_ids:[d.id]}});
  const retried=await api(`/notifications/deliveries/${d.id}`); assert.equal(retried.content,frozen); assert.equal(retried.id,d.id); assert.equal(retried.attempt_log.length,2);
});

test('demo preview expands trigger, current step and elapsed duration as readable values', async () => {
  const api = await signedIn(), c = await api('/notifications/channels',{method:'POST',body:channel});
  const preview = await api('/notifications/preview',{method:'POST',body:{task:{...task,channel_ids:[c.id],template:{title:'运行信息',body:'{{trigger}} | {{current_step}} | {{duration}}',fields:['time']}},run_id:'run_policy_01'}});
  assert.match(preview.content,/定时触发 \| — \| 7分18秒/);
  assert.match(preview.content,/耗时：7分18秒/);
});

function previewTemplate(template, { runName = 'work_flow', error = '', baseUrl = '' } = {}) {
  const run = { id: 'run_demo_1', instance_id: 'instance_demo_1', workflow_id: 'workflow_demo_1', kind: 'WORKFLOW', status: 'PARTIAL_FAILED', error: { message: error } };
  const notifications = createNotificationDemo({
    data: { connections: [{ id: run.instance_id, name: '演示实例' }], workflows: [{ id: run.workflow_id, name: runName }] },
    runs: [run], operations: [{ run_id: run.id, status: 'SUCCEEDED' }, { run_id: run.id, status: 'FAILED' }],
    id: () => 'notification_demo_1', now: () => '2026-10-29T12:00:00+08:00',
    fail: (code, message) => { throw new Error(message); }, required: (condition, message) => assert.ok(condition, message),
  });
  return notifications.route('/notifications/preview', { method: 'POST', body: { task: { template, base_url: baseUrl }, run_id: run.id }, query: {} });
}

test('demo everyone reminders keep one marker first and plain text links', () => {
  const preview = previewTemplate({ title: '<@all> {{run_name}}', body: '通知<@all>\n{{event_name}}', fields: ['link'] }, { baseUrl: 'https://ops.example.com' });
  assert.ok(preview.content.startsWith('<@all>\n【work_flow】'));
  assert.equal(preview.content.match(/<@all>/g)?.length, 1);
  assert.doesNotMatch(preview.title, /<@all>/);
  assert.match(preview.content, /查看运行详情：https:\/\/ops\.example\.com\/#runs\?/);
  assert.doesNotMatch(preview.content, /\[查看运行详情\]/);
  assert.match(preview.content, /已完成1｜失败1/);
  assert.deepEqual(preview.warnings, []);
});

test('demo long everyone reminders retain run totals and marker while truncating optional UTF-8 text', () => {
  const preview = previewTemplate({ title: '运行结果', body: '文😀'.repeat(500) + '<@all>', fields: [] });
  assert.ok(preview.content.startsWith('<@all>\n'));
  assert.equal(preview.content.match(/<@all>/g)?.length, 1);
  assert.ok(new TextEncoder().encode(preview.content).length <= 2048);
  assert.match(preview.content, /run_demo_1/);
  assert.match(preview.content, /部分失败/);
  assert.match(preview.content, /已完成1｜失败1/);
  assert.ok(preview.content.endsWith('…（已截短）'));
  assert.doesNotMatch(preview.content, /\uFFFD/);
  assert.deepEqual(preview.warnings, ['可选消息内容过长，已截短']);
});

test('demo dynamic values cannot add an everyone marker in either message mode', () => {
  for (const marker of ['', '<@all>\n']) {
    const preview = previewTemplate({ title: '{{run_name}}', body: marker + '{{error}}', fields: ['error'] }, { runName: '<@all> work_flow', error: '<@all> <@someone>' });
    assert.equal(preview.content.match(/<@all>/g)?.length || 0, marker ? 1 : 0);
    assert.match(preview.content, /＜@all＞/);
    assert.doesNotMatch(preview.content, /<@someone>/);
  }
});

test('demo messages without the explicit marker retain the Markdown 4096-byte allowance', () => {
  const preview = previewTemplate({ title: '**运行结果**', body: '@all\n' + '文'.repeat(750), fields: ['link'] }, { baseUrl: 'https://ops.example.com' });
  assert.doesNotMatch(preview.content, /<@all>/);
  assert.match(preview.content, /\[查看运行详情\]\(https:\/\/ops\.example\.com/);
  assert.ok(new TextEncoder().encode(preview.content).length > 2048);
  assert.ok(new TextEncoder().encode(preview.content).length <= 4096);
  assert.deepEqual(preview.warnings, []);
});

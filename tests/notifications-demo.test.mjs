import test from 'node:test';
import assert from 'node:assert/strict';
import { createDemoApi } from '../src/demo.js';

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

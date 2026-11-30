import { paginate } from './domain.mjs';

function truncateBytes(text, budget) {
  const encoder = new TextEncoder(), raw = encoder.encode(text), suffix = '…（已截短）';
  if (raw.length <= budget) return text;
  return new TextDecoder().decode(raw.slice(0, Math.max(0, budget - encoder.encode(suffix).length)), { stream: true }) + suffix;
}

// 演示通知只保存在内存中，读取排队记录时模拟送达；从不调用网络。
export function createNotificationDemo({ data, runs, operations, id, now, fail, required }) {
  const channels = [], tasks = [], deliveries = [], eventKeys = new Set();
  const states = { SUCCEEDED:'已完成', PARTIAL_FAILED:'部分失败', FAILED:'失败', NEEDS_REVIEW:'待核对', SKIPPED:'跳过', QUEUED:'排队', RUNNING:'进行中', RECEIVING:'接收中', AWAITING_CONFIRMATION:'待确认' };
  const triggers = { MANUAL:'手动触发', CRON:'定时触发', SCHEDULE:'定时触发', POLL:'自动检查', WORKFLOW:'工作流触发' };
  const steps = { download:'下载', upload:'上传', map:'首次映射', metadata:'元数据', parse_ready:'解析候选就绪', parse:'解析', analyze:'错误分析', reconcile:'核对' };
  const terminal = row => ['SUCCEEDED','FAILED','UNKNOWN','CANCELLED'].includes(row.status);
  const find = (rows, value) => rows.find(row => row.id === value) || fail('NOT_FOUND','通知记录不存在',404);
  const matches = (row, filters = {}) => Object.entries(filters).every(([key,value]) => value === '' || value == null || (key === 'name' ? row.name.toLowerCase().includes(String(value).toLowerCase()) : key === 'enabled' ? row.enabled === (value === true || value === 'true') : key === 'instance_id' && row.instance_ids ? row.instance_ids.includes(value) : String(row[key]) === String(value)));
  const filtered = (rows, query) => rows.filter(row => matches(row, Object.fromEntries(Object.entries(query).filter(([key]) => !['page','page_size'].includes(key)))));
  function taskConfig(value) {
    return Object.fromEntries(['name','enabled','channel_ids','instance_ids','workflow_ids','kinds','statuses','child_anomalies','parse_mode','template','base_url'].map(key => [key,value[key]]));
  }
  function validateTask(value) {
    required(value.name?.trim(),'请填写通知任务名称');
    for (const key of ['channel_ids','instance_ids','kinds']) required(Array.isArray(value[key]) && value[key].length, '请选择接收群、实例及运行种类',key);
    value.channel_ids.forEach(value => find(channels,value));
    value.instance_ids.forEach(value => required(data.connections.some(c => c.id === value && c.type === 'ragflow'),'实例不存在'));
    required(value.statuses?.length || value.child_anomalies,'至少选择一种触发条件');
    required(['final','submission','both'].includes(value.parse_mode),'解析通知模式无效');
    render(value);
  }
  function snapshot(run = null) {
    const counts = { SUCCEEDED:run ? 0 : 12, FAILED:0, RUNNING:0, PENDING:0, UNKNOWN:0 };
    if (run) for (const op of operations.filter(op => op.run_id === run.id && !op.superseded_by)) if (Object.hasOwn(counts,op.status)) counts[op.status]++;
    const eventAt=now(), seconds=run ? run.started_at ? Math.max(0,Math.floor((Date.parse(run.finished_at || eventAt)-Date.parse(run.started_at))/1000)) : null : 3600;
    const duration=seconds===null || !Number.isFinite(seconds) ? '—' : `${seconds>=3600 ? `${Math.floor(seconds/3600)}小时` : ''}${seconds%3600>=60 ? `${Math.floor(seconds%3600/60)}分` : ''}${seconds%60 || seconds===0 ? `${seconds%60}秒` : ''}`;
    return { run_id:run?.id || '示例运行ID', instance_id:run?.instance_id || '', instance_name:data.connections.find(c => c.id === run?.instance_id)?.name || '示例实例', run_name:data.workflows.find(w => w.id === run?.workflow_id)?.name || (run?.kind === 'PARSE_ROUND' ? '解析轮次' : '示例工作流'), status:run?.status || 'SUCCEEDED', cycle:run?.notification_cycle || 1, trigger:run ? triggers[run.trigger] || run.trigger || '—' : '手动触发', current_step:run ? steps[run.current_step] || run.current_step || '—' : '元数据', duration, event_name:'本轮运行结果', event_at:eventAt, started_at:run?.started_at || '2026-10-27T11:00:00+08:00', finished_at:run?.finished_at || '2026-10-27T12:00:00+08:00', counts, error:run?.error?.message || '' };
  }
  function render(config, run = null) {
    const snap=snapshot(run), warnings=[], template=config.template || {title:'{{instance_name}}｜{{run_name}}',body:'通知原因：{{event_name}}',fields:['error','time','link']};
    const mentionAll=['title','body'].some(key => String(template[key] || '').includes('<@all>'));
    const display=value => String(value ?? '').replaceAll('<','＜').replaceAll('>','＞');
    const values={...snap,status:states[snap.status] || snap.status,succeeded:snap.counts.SUCCEEDED,failed:snap.counts.FAILED,running:snap.counts.RUNNING,pending:snap.counts.PENDING,unknown:snap.counts.UNKNOWN,link:config.base_url ? `${config.base_url.replace(/\/$/,'')}/#runs?${new URLSearchParams({run_id:snap.run_id,instance_id:snap.instance_id})}` : ''};
    const expand=text => (mentionAll ? String(text || '').replaceAll('<@all>','').trim() : String(text || '')).replace(/\{\{\s*(\w+)\s*\}\}/g,(_,key) => { required(Object.hasOwn(values,key),`不支持的模板变量：${key}`); return display(values[key]); });
    const title=mentionAll ? truncateBytes(expand(template.title),500) : expand(template.title), body=expand(template.body), extra=[];
    if (template.fields?.includes('error') && snap.error) extra.push(`错误摘要：${display(snap.error)}`);
    if (template.fields?.includes('time')) extra.push(`开始时间：${snap.started_at || '—'}\n结束时间：${snap.finished_at || '—'}\n耗时：${snap.duration}`);
    if (template.fields?.includes('link') && values.link) extra.push(mentionAll ? `查看运行详情：${values.link}` : `[查看运行详情](${values.link})`);
    const identity=`运行：${display(snap.run_name)} · ${display(snap.run_id)} · 第${snap.cycle}轮\n真实运行状态：${values.status}\n子任务（操作项）：已完成${values.succeeded}｜失败${values.failed}｜进行中${values.running}｜待处理${values.pending}｜待核对${values.unknown}`;
    let content=`【${title}】\n${body}\n${identity}\n${extra.join('\n')}`;
    if (mentionAll) {
      const core=`<@all>\n【${title}】\n${identity}`, optional=[body,...extra].join('\n'), encoder=new TextEncoder();
      content=core + (optional ? '\n'+optional : '');
      if (encoder.encode(content).length>2048) {
        content=core+'\n'+truncateBytes(optional,2048-encoder.encode(core).length-1);
        warnings.push('可选消息内容过长，已截短');
      }
    } else required(new TextEncoder().encode(content).length<=4096,'消息超过4096 UTF-8字节，请缩短模板');
    return {content,title,sample:!run,warnings,snapshot:snap};
  }
  function createDelivery(channel, task, run, rendered, event='TEST') {
    const row={ id:id('notification'),task_id:task?.id || null,task_name:task?.name || '',channel_id:channel.id,channel_name:channel.name,run_id:run?.id || null,instance_id:run?.instance_id || null,run_name:rendered.snapshot?.run_name || '',notification_cycle:run?.notification_cycle || 1,event_type:event,event_at:now(),created_at:now(),sent_at:null,status:'PENDING',attempt_count:0,attempt_log:[],error:null,...rendered };
    deliveries.unshift(row); return row;
  }
  function settle(row) {
    if (row.status==='PENDING') { row.status='SUCCEEDED'; row.sent_at=now(); row.attempt_count++; row.attempt_log.push({attempt:row.attempt_count,status:'SUCCEEDED',started_at:row.sent_at,error:null}); const channel=channels.find(c=>c.id===row.channel_id); if(channel && row.event_type==='TEST') channel.last_test_at=row.sent_at; }
    return row;
  }
  function record(run) {
    const snap=snapshot(run);
    for(const task of tasks) {
      if(!task.enabled || !task.instance_ids.includes(run.instance_id) || !task.kinds.includes(run.kind) || task.workflow_ids?.length && !task.workflow_ids.includes(run.workflow_id)) continue;
      if(!task.statuses.includes(run.status) && !(task.child_anomalies && (snap.counts.FAILED || snap.counts.UNKNOWN))) continue;
      if(run.kind==='PARSE_ROUND' && task.parse_mode==='final' && operations.some(op=>op.run_id===run.id && op.step==='parse' && ['PENDING','RUNNING'].includes(op.status))) continue;
      for(const channel of channels.filter(c=>c.enabled && task.channel_ids.includes(c.id))) {
        const key=`${task.id}:${channel.id}:${run.id}:${run.notification_cycle || 1}:${run.status}`;
        if(eventKeys.has(key)) continue; eventKeys.add(key);
        createDelivery(channel,task,run,render(task,run),run.kind==='PARSE_ROUND' ? task.parse_mode==='submission' ? 'parse_submission' : 'parse_final' : `status:${run.status}`);
      }
    }
  }
  function cancel(taskId) { for(const row of deliveries) if(row.task_id===taskId && row.status==='PENDING') { row.status='CANCELLED'; row.error='通知任务已停用或删除'; } }
  function bulkSelected(rows,body,key) { required((body.all_matching===true)!==(Array.isArray(body[key]) && body[key].length>0),'请选择明确记录或已查询的全部范围'); return body.all_matching ? filtered(rows,body.filters || {}) : [...new Set(body[key])].map(value=>find(rows,value)); }
  function taskAction(row,action) { if(action==='delete') { cancel(row.id); tasks.splice(tasks.indexOf(row),1); } else { row.enabled=action==='enable'; row.enabled_since=row.enabled ? now() : null; row.updated_at=now(); if(!row.enabled) cancel(row.id); } }
  function route(path,{method,body,query}) {
    const [,resource,value,action]=path.split('/').filter(Boolean).map(decodeURIComponent);
    if(resource==='preview' && method==='POST') { const run=body.run_id ? find(runs,body.run_id) : null; const {snapshot,...result}=render(body.task,run); return result; }
    if(resource==='channels') {
      if(!value && method==='GET') return paginate(filtered(channels,query),query);
      if(!value && method==='POST') {
        required(body.name?.trim(),'请填写渠道名称'); required(body.type==='wecom','首期仅支持企业微信'); required(body.secrets?.webhook_url,'请填写Webhook');
        let url; try{url=new URL(body.secrets.webhook_url);}catch{fail('INVALID_INPUT','Webhook地址无效');}
        required(['http:','https:'].includes(url.protocol) && url.hostname && !url.username && !url.password && !url.hash
          && [...url.searchParams.keys()].length===1 && url.searchParams.getAll('key').length===1
          && /^[A-Za-z0-9_-]{1,512}$/.test(url.searchParams.get('key')),
          'Webhook 必须为有效的 HTTP/HTTPS 地址并且仅含一个有效 key');
        const row={id:id('channel'),name:body.name,type:'wecom',enabled:body.enabled??true,config:{verify_tls:true,timeout_seconds:10,...body.config},secret_configured:true,created_at:now(),updated_at:now()}; channels.push(row); return row;
      }
      const row=find(channels,value);
      if(action==='test' && method==='POST') { const d=createDelivery(row,null,null,{content:'【演示测试消息】\n此投递仅在浏览器内存中模拟，没有向企业微信群发送。',title:'演示测试消息',snapshot:{}}); return {delivery_id:d.id,status:d.status}; }
      if(method==='PATCH') { if(body.name!==undefined) row.name=body.name; if(body.enabled!==undefined) row.enabled=body.enabled; if(body.config) row.config={...row.config,...body.config}; row.updated_at=now(); return row; }
      if(method==='DELETE') { required(!tasks.some(task=>task.channel_ids.includes(row.id)),'渠道仍被通知任务引用，请先调整引用'); channels.splice(channels.indexOf(row),1); return {deleted:true}; }
    }
    if(resource==='tasks') {
      if(!value && method==='GET') return paginate(filtered(tasks,query),query);
      if(!value && method==='POST') { validateTask(body); const row={...taskConfig(body),id:id('notification_task'),enabled_since:body.enabled?now():null,created_at:now(),updated_at:now()}; tasks.push(row); return row; }
      if(value==='bulk' && method==='POST') { required(['enable','disable','delete'].includes(body.action),'批量操作无效'); const selected=bulkSelected(tasks,body,'task_ids'); selected.forEach(row=>taskAction(row,body.action)); return {updated_count:selected.length,skipped_count:0}; }
      const row=find(tasks,value);
      if(method==='PATCH') { const next={...row,...body}; validateTask(next); Object.assign(row,taskConfig(next),{updated_at:now()}); if(body.enabled!==undefined) taskAction(row,body.enabled?'enable':'disable'); return row; }
      if(method==='DELETE') { taskAction(row,'delete'); return {deleted:true}; }
    }
    if(resource==='deliveries') {
      if(!value && method==='GET') return paginate(filtered(deliveries,query).map(settle),query);
      if(value==='retry' && method==='POST') { const selected=bulkSelected(deliveries,body,'delivery_ids'); let updated=0; for(const row of selected) if(terminal(row) && channels.some(c=>c.id===row.channel_id && c.enabled) && (!row.task_id || tasks.some(t=>t.id===row.task_id && t.enabled))) { row.status='PENDING'; row.error=null; updated++; } return {updated_count:updated,skipped_count:selected.length-updated}; }
      if(method==='GET') return settle(find(deliveries,value));
    }
    fail('NOT_FOUND','演示通知接口不存在',404);
  }
  return {route,record};
}

const steps = { source_scan: '读取来源', download: '下载', upload: '上传', map: '首次映射', metadata: '元数据', parse_ready: '准备解析候选', parse: '解析', analyze: '错误分析', reconcile: '核对' }
const reasons = { NO_CANDIDATES: '所选范围暂无可提交的未解析文档。', THRESHOLD_REACHED: '所选范围已达到提交阈值，暂不继续提交。', STATE_QUERY_INCOMPLETE: '远端状态尚未完整读取，无法安全提交。', PARSE_SESSION_PAUSED: '本次解析会话已暂停。', INSTANCE_BUSY: '实例正在处理另一轮操作。' }

export function summarizeRun(run = {}) {
  const counts = run.operation_counts || {}, running = counts.RUNNING || 0, failed = counts.FAILED || 0
  const parseUnknown = run.kind === 'PARSE_ROUND' ? counts.UNKNOWN || 0 : 0, unknown = (counts.UNKNOWN || 0) - parseUnknown
  const exceptions = [failed ? `${failed} 项失败` : '', unknown ? `${unknown} 项结果待核对` : '',
    parseUnknown ? `${parseUnknown} 项解析结果确认中` : ''].filter(Boolean).join('，')
  const problemNext = unknown ? { target: 'operations', label: '查看待核对操作', status: 'UNKNOWN' } : failed ? { target: 'operations', label: '查看失败操作', status: 'FAILED' } : null
  const operations = { target: 'operations', label: '查看逐项结果' }, parsing = { target: 'parsing', label: '查看解析管理' }
  const remoteParsing = run.kind === 'PARSE_ROUND' ? '远端已受理的解析仍会继续，可在解析管理查看结果。' : ''
  if (run.status === 'PAUSING') return { stage: '暂停中 · 等待安全收尾', message: `不再领取新操作，等待在途请求安全收尾并保存结果后暂停。${remoteParsing}`, next: { target: 'refresh', label: '刷新运行' } }
  if (run.status === 'PAUSED') return { stage: '本次运行已暂停', message: `使用“继续”在原运行中接着执行，已成功项保留。${remoteParsing}`, next: operations }
  if (run.status === 'STOPPING') return { stage: '停止中 · 等待安全收尾', message: `不再领取新操作，等待在途请求安全收尾并保存结果后结束本轮。${remoteParsing}`, next: { target: 'refresh', label: '刷新运行' } }
  if (run.status === 'STOPPED') return { stage: '本次运行已停止', message: `本轮已结束，已有结果和文件保留，正常成功水位不会推进。${remoteParsing}`, next: operations }
  if (run.status === 'DELETED') return { stage: '本次运行已删除', message: '此记录已从默认列表隐藏；保留已有文件、元数据和审计记录。', next: operations }
  if (run.status === 'RECEIVING') return { stage: '等待目录接收完成', message: '目录内文件接收完成后，才会继续配置的后台步骤。', next: { target: 'import', label: '继续目录上传' } }
  if (run.status === 'AWAITING_CONFIRMATION') return { stage: '等待确认元数据预览', message: '查看本次冻结的目标和字段变更，再使用原有确认入口执行。', next: { target: 'preview', label: '查看冻结预览' } }
  if (run.status === 'QUEUED') return { stage: '等待后台执行', message: '本次运行已进入队列，可刷新查看最新阶段。', next: { target: 'refresh', label: '刷新运行' } }
  if (run.kind === 'PARSE_ROUND' && running > 0) return { stage: '等待远端解析结果', message: `${running} 项解析操作仍在等待远端终态。${exceptions ? `另有 ${exceptions}。` : ''}运行记录的完成状态不代表文档解析成功。`, next: problemNext || parsing }
  if (run.kind === 'PARSE_ROUND' && parseUnknown > 0) return { stage: '解析结果确认中', message: `${parseUnknown} 项解析请求的结果仍在后台只读核实，不需要人工核对。${failed ? `另有 ${failed} 项已失败。` : ''}`, next: failed ? { target: 'operations', label: '查看失败操作', status: 'FAILED' } : parsing }
  if (run.status === 'RUNNING' && run.stage_retry) {
    const retry = run.stage_retry, stage = steps[retry.stage] || '当前阶段'
    return { stage: retry.round > 0 ? `${stage} · 自动重试第${retry.round}/${retry.limit}轮` : `正在${stage}`,
      message: `${retry.round > 0 ? '仅恢复本阶段失败项，成功项保留。' : '首次执行本阶段。'}已恢复${retry.recovered || 0}｜失败${retry.failed || 0}｜结果确认中${retry.confirming || 0}｜需人工处理${retry.manual_review || 0}。${retry.next_attempt_at ? '等待下一次自动重试。' : ''}`,
      next: { ...operations, label: '查看当前阶段', step: retry.stage || run.current_step } }
  }
  if (run.status === 'RUNNING') return { stage: steps[run.current_step] ? `正在${steps[run.current_step]}` : '正在执行配置步骤', message: run.current_step === 'parse_ready' ? '此阶段准备解析候选，实际解析进度请查看解析管理。' : `后台正在处理本次运行。${exceptions ? `当前有 ${exceptions}。` : '下方数量按操作项统计。'}`, next: problemNext || { ...operations, label: '查看当前步骤', ...(run.current_step ? { step: run.current_step } : {}) } }
  if (unknown > 0 || run.status === 'NEEDS_REVIEW') return { stage: '存在结果待核对的操作', message: `${unknown ? `${unknown} 项操作结果尚不明确。` : '本次运行存在结果尚不明确的操作。'}请查看具体原因和可用动作，不代表所有项目都是元数据问题。`, next: problemNext || operations }
  if (run.status === 'FAILED') return { stage: '本次运行失败', message: run.error?.message || '请查看逐项结果和异常信息，确认可重试范围。', next: problemNext || operations }
  if (failed > 0 || run.status === 'PARTIAL_FAILED') return { stage: run.kind === 'PARSE_ROUND' ? '部分解析操作失败' : '部分操作失败', message: `${failed ? `${failed} 项操作失败。` : '部分步骤未成功。'}成功记录保留，可在当前运行中查看可重试项。`, next: problemNext || operations }
  if (run.status === 'SKIPPED') {
    const reason = run.round_summary?.blocked_reason || run.error?.code, submitted = run.round_summary?.submitted_count
    const stage = submitted > 0 ? '本轮已停止继续提交' : submitted === 0 ? '本轮未新增提交' : '本轮未继续执行'
    return { stage: run.kind === 'PARSE_ROUND' ? stage : '本次运行已跳过', message: `${reasons[reason] || run.error?.message || '请查看本轮范围和逐项结果了解原因。'}${submitted > 0 ? `此前已受理 ${submitted} 项；受理后仍按远端终态确认结果。` : ''}`, next: run.kind === 'PARSE_ROUND' ? parsing : operations }
  }
  if (run.kind === 'PARSE_ROUND' && run.status === 'SUCCEEDED') return { stage: '本轮检查和提交已结束', message: '本轮记录已结束；知识库当前待解析、进行中和解析失败的情况请查看解析管理。', next: parsing }
  if (run.status === 'SUCCEEDED') {
    const ready = run.config_snapshot?.steps?.includes('parse_ready')
    return { stage: run.kind === 'WORKFLOW' ? '工作流步骤已完成' : '本次配置步骤已完成', message: ready ? '本次配置步骤已完成；解析候选就绪不代表文档解析成功，请继续查看解析管理。' : '本次配置步骤已完成，下方按步骤展示各项操作结果。', next: ready ? parsing : operations }
  }
  return { stage: '等待更新运行状态', message: '刷新后查看本次运行的最新状态和操作记录。', next: { target: 'refresh', label: '刷新运行' } }
}

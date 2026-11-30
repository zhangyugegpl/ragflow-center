export const steps = [
  { value: 'download', label: '下载' }, { value: 'upload', label: '上传' },
  { value: 'map', label: '首次映射' }, { value: 'metadata', label: '元数据' },
  { value: 'parse_ready', label: '解析候选就绪' },
]

export const sourceOptions = [
  { value: 'sql', label: 'SQL 增量下载' }, { value: 'local_files', label: '已落盘文件 / 目录导入' },
  { value: 'ragflow_files', label: 'RAGFlow 未关联文件' }, { value: 'metadata_sql', label: 'SQL 元数据维护' },
  { value: 'metadata_csv', label: 'CSV 元数据维护' }, { value: 'datasets', label: '知识库解析候选' },
]

export const sourceSteps = {
  sql: ['download', 'upload', 'map', 'metadata', 'parse_ready'],
  local_files: ['upload', 'map', 'metadata', 'parse_ready'],
  ragflow_files: ['map', 'parse_ready'], metadata_sql: ['metadata', 'parse_ready'],
  metadata_csv: ['metadata', 'parse_ready'], datasets: ['parse_ready'],
}

export function cronForPreset(preset, time = '02:00', day = 1) {
  const [hour, minute] = time.split(':').map(Number)
  return `${minute} ${hour} ${preset === 'monthly' ? day : '*'} * ${preset === 'weekly' ? day : '*'}`
}

export function validateCron(cron) {
  const fields = String(cron || '').trim().split(/\s+/)
  if (fields.length !== 5) return 'Cron 必须由分钟、小时、日、月、星期五段组成。'
  const bounds = [[0, 59], [0, 23], [1, 31], [1, 12], [0, 7]]
  const names = [{}, {}, {}, { JAN: 1, FEB: 2, MAR: 3, APR: 4, MAY: 5, JUN: 6, JUL: 7, AUG: 8, SEP: 9, OCT: 10, NOV: 11, DEC: 12 }, { SUN: 0, MON: 1, TUE: 2, WED: 3, THU: 4, FRI: 5, SAT: 6 }]
  for (let index = 0; index < fields.length; index++) {
    const value = fields[index].toUpperCase().replace(/[A-Z]+/g, name => names[index][name] ?? name)
    for (const piece of value.split(',')) {
      if (!/^(\*|\d+(-\d+)?)(\/\d+)?$/.test(piece)) return 'Cron 各段支持数字、*、范围、列表和步长。'
      const [base, interval] = piece.split('/')
      if (interval !== undefined && Number(interval) < 1) return 'Cron 步长必须大于 0。'
      if (base === '*') continue
      const range = base.split('-').map(Number)
      if (range.some(number => number < bounds[index][0] || number > bounds[index][1]) || (range.length === 2 && range[0] > range[1])) return 'Cron 字段超出允许范围，或范围起止顺序有误。'
    }
  }
  return ''
}

export function parseParameters(value) {
  const parameters = JSON.parse(value || '{}')
  if (!parameters || typeof parameters !== 'object' || Array.isArray(parameters) || Object.values(parameters).some(item => item !== null && !['string', 'number', 'boolean'].includes(typeof item))) throw new Error('绑定参数须为 JSON 对象，值只能是字符串、数值、布尔或 null。')
  return parameters
}

export function validateWorkflow(value) {
  const issues = []
  const add = (field, message) => issues.push({ field, message })
  const selected = value.steps || []
  const has = step => selected.includes(step)
  const source = value.source || {}
  const allowed = sourceSteps[source.type] || []
  if (!value.name?.trim()) add('name', '请填写工作流名称。')
  if (!value.instance_id) add('instance_id', '请选择目标 RAGFlow 实例。')
  if (value.stage_retry_limit !== undefined && (!Number.isInteger(value.stage_retry_limit) || value.stage_retry_limit < 0 || value.stage_retry_limit > 5)) add('stage_retry_limit', '阶段自动重试次数须为 0 至 5 的整数。')
  if (!allowed.length) add('source.type', '请选择输入来源。')
  const indexes = selected.map(step => steps.findIndex(item => item.value === step))
  if (!selected.length || indexes.some((index, position) => index < 0 || (position > 0 && index <= indexes[position - 1])) || selected.some(step => !allowed.includes(step))) add('steps', '请选择当前来源支持的步骤，且保持固定依赖顺序。')
  if (source.type === 'sql') {
    if (!has('download')) add('steps', 'SQL 来源须从下载步骤开始。')
    if (has('map') && !has('upload')) add('steps', 'SQL 首次映射前须启用上传。')
    if ((has('metadata') || has('parse_ready')) && !has('map')) add('steps', 'SQL 元数据或解析候选步骤前须启用首次映射。')
    if (Object.hasOwn(source, 'time_parameter')) {
      const name = source.time_parameter
      if (typeof name !== 'string' || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) add('source.time_parameter', '自动时间参数名须以字母或下划线开头，且只含字母、数字或下划线。')
      const initial = source.parameters?.[name]
      if (typeof initial !== 'string' || !/^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])[T ]([01]\d|2[0-3]):[0-5]\d:[0-5]\d(\.\d+)?(Z|[+-]([01]\d|2[0-3]):[0-5]\d)?$/.test(initial)) add('source.parameters', '请在绑定参数 JSON 中为自动时间参数填写日期时间初值，例如 2026-01-01T00:00:00.123456+08:00。')
    } else if (source.mapping?.updated_at?.trim() && !source.start_at?.trim()) add('source.start_at', '请填写保留源精度的初始时间字符串。')
    if (!source.timezone?.trim()) add('source.timezone', '请填写源时间时区。')
    if (['file_name', 'file_url'].some(field => !source.mapping?.[field]?.trim())) add('source.mapping', '请完成文件名和文件 URL 两项必填映射。')
  }
  if (['sql', 'metadata_sql'].includes(source.type)) {
    if (!source.connection_id) add('source.connection_id', '请选择只读源数据库连接。')
    if (!source.sql?.trim()) add('source.sql', '请填写单条只读 SQL。')
    else if (!/^\s*(SELECT|WITH)\b/i.test(source.sql)) add('source.sql', '仅支持单条只读 SELECT / WITH 查询。')
    try { parseParameters(JSON.stringify(source.parameters ?? {})) } catch (error) { add('source.parameters', error.message) }
  }
  if (source.type === 'local_files' && !has('upload') && !source.file_ids?.length) add('source.file_ids', '省略上传步骤时，请选择已有远端文件或文档关联的落盘文件。')
  if (source.type === 'ragflow_files') {
    if (!source.folder_id) add('source.folder_id', '请选择输入文件夹。')
    if (!['selected', 'unmapped_in_folder'].includes(source.selection)) add('source.selection', '请选择明确文件集合或文件夹未关联文件。')
    if (!has('map')) add('steps', '远端未关联文件须先执行首次映射。')
  }
  if (['metadata_sql', 'metadata_csv'].includes(source.type)) {
    if (!has('metadata')) add('steps', '元数据来源须启用元数据步骤。')
    const locator = source.mapping?.locator || {}
    if (!['document_id', 'local_file_id', 'file_name'].some(field => locator[field]?.trim())) add('source.mapping', '至少映射 document_id、本地文件 ID 或完整文件名之一。')
    if (!Object.keys(source.mapping?.metadata || {}).length) add('source.mapping', '至少添加一个元数据字段映射。')
  }
  if (has('metadata') && source.type === 'sql' && !Object.keys(source.mapping?.metadata || {}).length) add('source.mapping', '元数据步骤至少需要一个元数据字段映射。')
  if (has('upload') && (!value.folder || (value.folder.mode === 'existing' ? !value.folder.folder_id : value.folder.mode !== 'create' || !value.folder.name?.trim()))) add('folder', '上传步骤须选择已有目标文件夹或填写新文件夹名称。')
  if ((has('map') || source.type === 'datasets' || ['metadata_sql', 'metadata_csv'].includes(source.type)) && !value.dataset_ids?.length) add('dataset_ids', '请选择至少一个目标知识库。')
  if (value.schedule) {
    const cronError = validateCron(value.schedule.cron)
    if (cronError) add('schedule', cronError)
    if (!value.schedule.timezone?.trim()) add('schedule', '请填写调度时区。')
    if (value.schedule.enabled && source.type === 'metadata_csv') add('schedule', 'CSV 需现场上传并预览，不支持 Cron。')
    if (value.schedule.enabled && source.type === 'local_files' && !source.file_ids?.length) add('schedule', '定时上传须保存非空的已落盘文件集合。')
    if (value.schedule.enabled && source.type === 'ragflow_files' && source.selection === 'selected' && !source.remote_file_ids?.length) add('schedule', '定时映射须保存明确的远端文件集合。')
  }
  return issues
}

export function runInput(type, input) {
  if (type === 'sql' && input.start_at_override?.trim()) return { start_at_override: input.start_at_override }
  if (type === 'local_files' && input.file_ids?.length) return { file_ids: [...input.file_ids] }
  if (type === 'ragflow_files' && input.remote_file_ids?.length) return { remote_file_ids: [...input.remote_file_ids] }
  return {}
}

export function fileSelectionIssue(file, workflow, kind) {
  if (kind === 'remote') return !file.association_verified ? '关联状态尚未核实' : file.associations?.length ? '已有知识库关联，禁止重映射' : ''
  if (file.receive_status !== 'RECEIVED') return '尚未完整落盘'
  if (!workflow.steps.includes('upload') && file.instance_id !== workflow.instance_id) return '跨实例复用需先上传'
  if (workflow.steps.includes('map') && !workflow.steps.includes('upload') && !file.remote_file_id) return '缺少已上传远端文件 ID'
  if ((workflow.steps.includes('metadata') || workflow.steps.includes('parse_ready')) && !workflow.steps.includes('map') && !file.documents?.length) return '缺少已保存文档关联'
  return ''
}

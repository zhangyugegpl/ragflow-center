<script setup>
import { computed, ref, toRaw, watch } from 'vue'
import SelectionTable from './SelectionTable.vue'
import HelpTip from './HelpTip.vue'

const props = defineProps({
  modelValue: { type: Object, default: () => ({}) }, mode: { type: String, default: 'download' },
  columns: { type: Array, default: () => [] }, disabled: Boolean, lockBusinessKey: Boolean, lockUpdatedAt: Boolean, lockFileUrl: Boolean,
})
const emit = defineEmits(['update:modelValue', 'validation'])
const metadataRows = ref([])
const selectedMappings = ref([])
let lastEmitted
watch(() => props.modelValue, value => {
  if (toRaw(value) === lastEmitted) return
  selectedMappings.value = []
  metadataRows.value = Object.entries(value?.metadata || {}).map(([field, column]) => ({ field, column }))
}, { immediate: true })
const columnNames = computed(() => props.columns.map(item => typeof item === 'string' ? item : item.name))
const basicFields = computed(() => props.mode === 'metadata'
  ? [{ key: 'document_id', label: '文档 ID' }, { key: 'dataset_id', label: '知识库 ID' }, { key: 'local_file_id', label: '本地文件 ID' }, { key: 'file_name', label: '完整文件名' }]
  : [{ key: 'business_key', label: '业务主键（可选）' }, { key: 'file_name', label: '文件名（必填）' }, { key: 'file_url', label: '文件 URL（必填）' }, { key: 'updated_at', label: '更新时间（可选）' }])
const errors = computed(() => {
  const result = []
  const keys = new Set()
  for (const row of metadataRows.value) {
    if (!row.field.trim() || !row.column.trim()) result.push('元数据映射的目标字段和源列名都须填写。')
    else if (keys.has(row.field.trim())) result.push(`元数据目标字段「${row.field.trim()}」重复。`)
    keys.add(row.field.trim())
  }
  return [...new Set(result)]
})
watch(errors, value => emit('validation', value), { immediate: true })
function updateBasic(key, value) {
  const next = props.mode === 'metadata' ? { ...props.modelValue, locator: { ...props.modelValue.locator, [key]: value } } : { ...props.modelValue, [key]: value }
  if (!value && props.mode === 'metadata') delete next.locator[key]
  send(next)
}
function send(value) { lastEmitted = value; emit('update:modelValue', value) }
function updateMetadata() {
  const entries = metadataRows.value.filter(row => row.field.trim() && row.column.trim()).map(row => [row.field.trim(), row.column])
  send({ ...props.modelValue, metadata: Object.fromEntries(entries) })
}
function addRow() { metadataRows.value.push({ field: '', column: '' }); updateMetadata() }
function removeRow(index) { selectedMappings.value = selectedMappings.value.filter(row => row !== metadataRows.value[index]); metadataRows.value.splice(index, 1); updateMetadata() }
function removeSelected() { metadataRows.value = metadataRows.value.filter(row => !selectedMappings.value.includes(row)); selectedMappings.value = []; updateMetadata() }
defineExpose({ validate: () => {
  const result = [...errors.value]
  if (props.mode === 'metadata') {
    if (!['document_id', 'local_file_id', 'file_name'].some(key => props.modelValue.locator?.[key])) result.push('至少映射文档 ID、本地文件 ID 或完整文件名之一。')
    if (!metadataRows.value.length) result.push('至少添加一个元数据字段映射。')
  } else if (['file_name', 'file_url'].some(key => !props.modelValue[key]?.trim())) result.push('请完成文件名和文件 URL 两项必填映射。')
  return result
} })
</script>

<template>
  <div class="field-mapping">
    <div class="section-title">基础字段映射<HelpTip label="基础字段映射" :content="mode === 'metadata' ? '文档 ID、本地文件 ID、完整文件名至少配置一个。文件名须含扩展名且在所选范围唯一；无效 ID 不降级猜测名称。' : '业务主键留空时用文件 URL 识别同一文件；更新时间留空时由 SQL 自行控制查询范围，按文件标识去重。'" /></div>
    <div class="form-grid">
      <el-form-item v-for="field in basicFields" :key="field.key" :label="`${field.label} ← 源列`">
        <el-select :model-value="mode === 'metadata' ? modelValue.locator?.[field.key] : modelValue[field.key]" filterable allow-create default-first-option clearable :disabled="disabled || (lockBusinessKey && field.key === 'business_key') || (lockUpdatedAt && field.key === 'updated_at') || (lockFileUrl && field.key === 'file_url')" placeholder="选择或输入源列名" @update:model-value="updateBasic(field.key, $event)">
          <el-option v-for="column in columnNames" :key="column" :label="column" :value="column" />
        </el-select>
      </el-form-item>
    </div>
    <div class="mapping-title"><span class="section-title">元数据字段映射<HelpTip label="元数据字段映射" content="只写入平铺标量；空值默认跳过，0 和 false 有效。旧字段由 RAGFlow 处理，可能保留或删除。" /></span><el-button size="small" :disabled="disabled" @click="addRow">添加字段</el-button></div>
    <SelectionTable v-if="metadataRows.length" v-model:selected="selectedMappings" :data="metadataRows" :disabled="disabled" paginate>
      <el-table-column label="元数据目标字段" min-width="180"><template #default="{ row }"><el-input v-model="row.field" aria-label="元数据目标字段" :disabled="disabled" placeholder="目标字段，如 标题" @input="updateMetadata" /></template></el-table-column>
      <el-table-column label="源列" min-width="180"><template #default="{ row }"><el-select v-model="row.column" aria-label="元数据源列" filterable allow-create default-first-option :disabled="disabled" placeholder="源列名" @change="updateMetadata"><el-option v-for="column in columnNames" :key="column" :label="column" :value="column" /></el-select></template></el-table-column>
      <el-table-column label="操作" width="80"><template #default="{ row }"><el-button :disabled="disabled" @click="removeRow(metadataRows.indexOf(row))">删除</el-button></template></el-table-column>
    </SelectionTable>
    <el-button v-if="selectedMappings.length" :disabled="disabled" @click="removeSelected">删除所选 {{ selectedMappings.length }} 个字段</el-button>
    <p v-if="!metadataRows.length" class="hint">尚未映射元数据；启用元数据步骤时至少添加一行。</p>
    <el-alert v-for="error in errors" :key="error" :title="error" type="error" :closable="false" class="mapping-error" />
  </div>
</template>

<style scoped>
.mapping-title{display:flex;justify-content:space-between;align-items:center;margin:8px 0 12px;gap:12px}.metadata-row{display:grid;grid-template-columns:minmax(0,1fr) 16px minmax(0,1fr) auto;align-items:center;gap:8px;margin-bottom:10px}.mapping-error{margin-top:8px}.field-mapping :deep(.el-select){width:100%}@media(max-width:600px){.metadata-row{grid-template-columns:minmax(0,1fr) auto}.metadata-row>span{display:none}.metadata-row .el-select{grid-column:1}.metadata-row .el-button{grid-column:2;grid-row:1 / 3}}
</style>

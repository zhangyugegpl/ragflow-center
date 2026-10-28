<script setup>
import { computed, ref, watch } from 'vue'
import { notifyError } from '../utils.js'
import { rowIdentity, uniqueRows } from '../selection.mjs'
import Pager from './Pager.vue'

defineOptions({ inheritAttrs: false })
const props = defineProps({
  data: { type: Array, default: () => [] }, scope: { type: [String, Number], default: '' },
  selected: { type: Array, default: null }, allMatching: Boolean, serverSelection: Boolean,
  loadAll: Function, selectable: { type: Function, default: () => true },
  rowKey: { type: [String, Function], default: () => rowIdentity }, paginate: Boolean, disabled: Boolean,
})
const emit = defineEmits(['update:selected', 'update:allMatching'])
const ownSelection = ref([]), selecting = ref(false), page = ref(1), pageSize = ref(20)
let generation = 0
const chosen = computed(() => props.selected ?? ownSelection.value)
const key = (row, index) => typeof props.rowKey === 'function' ? props.rowKey(row, index) : row[props.rowKey]
const selectedKeys = computed(() => new Set(chosen.value.map(key)))
const visible = computed(() => props.paginate ? props.data.slice((page.value - 1) * pageSize.value, page.value * pageSize.value) : props.data)
const available = computed(() => visible.value.filter(props.selectable))
const checked = row => props.selectable(row) && (props.allMatching || selectedKeys.value.has(key(row, props.data.indexOf(row))))
const pageChecked = computed(() => available.value.length > 0 && available.value.every(checked))
const pageMixed = computed(() => !pageChecked.value && available.value.some(checked))
function setSelection(rows) { ownSelection.value = rows; emit('update:selected', rows) }
function clear() { generation++; selecting.value = false; setSelection([]); emit('update:allMatching', false) }
function toggle(row, value) {
  const id = key(row, props.data.indexOf(row))
  setSelection(value ? uniqueRows([...chosen.value, row], key) : chosen.value.filter(item => key(item, props.data.indexOf(item)) !== id))
}
function togglePage(value) {
  const pageKeys = new Set(available.value.map(key))
  setSelection(value ? uniqueRows([...chosen.value, ...available.value], key) : chosen.value.filter(row => !pageKeys.has(key(row))))
}
async function selectAll() {
  if (props.serverSelection) { setSelection([]); emit('update:allMatching', true); return }
  const token = ++generation; selecting.value = true
  try {
    const rows = props.loadAll ? await props.loadAll() : props.data
    if (token === generation) setSelection(uniqueRows(rows.filter(props.selectable), key))
  } catch (error) { if (token === generation) notifyError(error) }
  finally { if (token === generation) selecting.value = false }
}
watch(() => props.scope, () => { clear(); page.value = 1 }, { flush: 'sync' })
watch(() => props.data.length, () => { if (props.paginate && (page.value - 1) * pageSize.value >= props.data.length) page.value = 1 })
defineExpose({ clear, selectAll })
</script>

<template>
  <div class="selection-table">
    <div class="toolbar selection-tools">
      <el-button :loading="selecting" :disabled="disabled || (!data.length && !loadAll)" @click="selectAll">全选所有</el-button>
      <el-button :disabled="disabled || (!chosen.length && !allMatching)" @click="clear">清空选择</el-button>
      <span class="hint" aria-live="polite">{{ allMatching ? '已选择当前筛选中所有可操作项（跨页）' : `已选择 ${chosen.length} 项（跨页）` }}</span>
      <span v-if="allMatching" class="hint">清空选择后可单独勾选。</span>
    </div>
    <el-table v-bind="$attrs" :data="visible" :row-key="key">
      <el-table-column width="48">
        <template #header><el-checkbox :model-value="pageChecked" :indeterminate="pageMixed" :disabled="disabled || allMatching || !available.length" aria-label="选择当前页" @update:model-value="togglePage" /></template>
        <template #default="{ row }"><el-checkbox :model-value="checked(row)" :disabled="disabled || allMatching || !selectable(row)" :aria-label="`选择 ${row.name || row.original_name || row.relative_path || row.document_id || row.id || '行'}`" @update:model-value="toggle(row, $event)" /></template>
      </el-table-column>
      <slot />
    </el-table>
    <Pager v-if="paginate" :page="page" :page-size="pageSize" :total="data.length" @change="page = $event" @size-change="pageSize = $event; page = 1" />
  </div>
</template>

<style scoped>
.selection-tools { margin: 12px 0; flex-wrap: wrap; }
</style>

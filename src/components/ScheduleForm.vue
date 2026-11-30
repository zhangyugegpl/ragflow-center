<script setup>
import { computed, ref, watch } from 'vue'
import { cronForPreset, validateCron } from '../workflow.mjs'
import HelpTip from './HelpTip.vue'
const props = defineProps({ modelValue: { type: Object, default: () => ({ enabled: false, cron: '0 2 * * *', timezone: 'Asia/Shanghai' }) }, disabled: Boolean, disabledReason: { type: String, default: '' } })
const emit = defineEmits(['update:modelValue', 'validation'])
const preset = ref('custom')
const time = ref('02:00')
const day = ref(1)
watch(() => props.modelValue.cron, cron => {
  const match = /^(\d+) (\d+) (\*|\d+) \* (\*|\d+)$/.exec(cron || '')
  if (!match) { preset.value = 'custom'; return }
  time.value = `${match[2].padStart(2, '0')}:${match[1].padStart(2, '0')}`
  preset.value = match[3] !== '*' ? 'monthly' : match[4] !== '*' ? 'weekly' : 'daily'
  day.value = Number(preset.value === 'monthly' ? match[3] : preset.value === 'weekly' ? match[4] : 1)
  if (preset.value === 'weekly' && day.value === 7) day.value = 0
}, { immediate: true })
const error = computed(() => validateCron(props.modelValue.cron))
watch(error, value => emit('validation', value), { immediate: true })
function update(field, value) { emit('update:modelValue', { ...props.modelValue, [field]: value }) }
function changePreset(value) { preset.value = value; day.value = 1; generate() }
function generate() { if (preset.value !== 'custom' && time.value) update('cron', cronForPreset(preset.value, time.value, day.value)) }
defineExpose({ validate: () => error.value })
</script>

<template>
  <div class="schedule-form">
    <el-form-item label="定时调度">
      <el-switch :model-value="modelValue.enabled" :disabled="disabled || (!!disabledReason && !modelValue.enabled)" active-text="启用" inactive-text="暂停" @update:model-value="update('enabled', $event)" />
    </el-form-item>
    <el-alert v-if="disabledReason" :title="disabledReason" type="info" :closable="false" />
    <div class="form-grid">
      <el-form-item label="重复周期"><el-select :model-value="preset" :disabled="disabled" @change="changePreset"><el-option label="每天" value="daily" /><el-option label="每周" value="weekly" /><el-option label="每月" value="monthly" /><el-option label="自定义 Cron" value="custom" /></el-select></el-form-item>
      <el-form-item v-if="preset !== 'custom'" label="执行时间"><el-time-picker v-model="time" :disabled="disabled" :clearable="false" format="HH:mm" value-format="HH:mm" placeholder="选择时间" @change="generate" /></el-form-item>
      <el-form-item v-if="preset === 'weekly'" label="每周"><el-select v-model="day" :disabled="disabled" @change="generate"><el-option v-for="(label, value) in ['周日','周一','周二','周三','周四','周五','周六']" :key="value" :label="label" :value="value" /></el-select></el-form-item>
      <el-form-item v-if="preset === 'monthly'" label="每月日期"><el-input-number v-model="day" :disabled="disabled" :min="1" :max="31" @change="generate" /></el-form-item>
      <el-form-item label="调度时区"><el-input :model-value="modelValue.timezone" :disabled="disabled" placeholder="Asia/Shanghai" @update:model-value="update('timezone', $event)" /></el-form-item>
    </div>
    <el-form-item :error="error"><template #label><span class="schedule-label">五段 Cron<HelpTip label="五段 Cron" content="星期 0 为周日。每月不存在的日期不触发；停机错过不逐次补跑。同工作流不重叠，暂停只停止后续触发。" /></span></template><el-input :model-value="modelValue.cron" :disabled="disabled" class="code" placeholder="0 2 * * *" @update:model-value="update('cron', $event)" /></el-form-item>
  </div>
</template>

<style scoped>
.schedule-form :deep(.el-select),.schedule-form :deep(.el-time-select){width:100%}.schedule-form>.el-alert{margin-bottom:16px}.schedule-label{display:inline-flex;align-items:center}
</style>

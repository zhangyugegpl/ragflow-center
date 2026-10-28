<script setup>
defineProps({ page: { type: Number, default: 1 }, pageSize: { type: Number, default: 20 }, total: { type: Number, default: null }, hasMore: Boolean })
defineEmits(['change', 'size-change'])
</script>
<template>
  <div class="pager">
    <span class="muted">{{ total == null ? '总数由远端分页提供' : `共 ${total} 项` }}</span>
    <el-select :model-value="pageSize" aria-label="每页条数" style="width:110px" @update:model-value="$emit('size-change', $event)"><el-option v-for="size in [20, 50, 100]" :key="size" :label="`${size} 条 / 页`" :value="size" /></el-select>
    <el-pagination v-if="total != null" :current-page="page" :total="total" :page-size="pageSize" layout="prev, pager, next" @current-change="$emit('change', $event)" />
    <div v-else class="toolbar"><el-button :disabled="page <= 1" @click="$emit('change', page - 1)">上一页</el-button><span>第 {{ page }} 页</span><el-button :disabled="!hasMore" @click="$emit('change', page + 1)">下一页</el-button></div>
  </div>
</template>

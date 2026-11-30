<script setup>
import { computed } from 'vue'
import { statusNames as names } from '../status.mjs'
const props = defineProps({ status: String, label: String })
const type = computed(() => ['SUCCEEDED','RECEIVED','DONE'].includes(props.status) ? 'success' : ['FAILED','FAIL','PARTIAL_FAILED'].includes(props.status) ? 'danger' : ['UNKNOWN','NEEDS_REVIEW','AWAITING_CONFIRMATION'].includes(props.status) ? 'warning' : ['RUNNING','RECEIVING','QUEUED','SCHEDULE'].includes(props.status) ? 'primary' : 'info')
</script>
<template><el-tag :type="type" effect="light" round>{{ label || names[status] || status || '未知' }}</el-tag></template>

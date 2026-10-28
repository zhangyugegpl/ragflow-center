export function buildManifest(files) {
  if (!files.length) throw new Error('空文件夹不能创建导入，请选择包含文件的目录。')
  const paths = new Set()
  return Array.from(files, file => {
    const path = file.webkitRelativePath
    if (!path || path.startsWith('/') || path.includes('\\') || path.split('/').some(part => !part || part === '..' || part === '.') || /^[a-z]:/i.test(path)) {
      throw new Error('目录文件路径无效，请重新选择完整目录。')
    }
    if (paths.has(path)) throw new Error(`重复文件路径：${path}`)
    paths.add(path)
    return { relative_path: path, size_bytes: file.size, last_modified_ms: file.lastModified }
  })
}

export function validateLimits(entries, limits) {
  if (['max_file_bytes', 'max_request_bytes', 'max_manifest_entries', 'max_parallel_receives'].some(key => !Number.isFinite(limits?.[key]) || limits[key] <= 0)) {
    throw new Error('服务端未返回有效接收限额，已停止浏览器传输。')
  }
  if (entries.length > limits.max_manifest_entries) throw new Error(`文件数量超限：最多 ${limits.max_manifest_entries} 份。`)
  for (const entry of entries) {
    if (entry.size_bytes > limits.max_file_bytes) throw new Error(`文件大小超限：${entry.relative_path}`)
    if (entry.size_bytes > limits.max_request_bytes) throw new Error(`单次请求大小超限：${entry.relative_path}`)
  }
}

export async function readManifest(fetchPage) {
  const items = []
  for (let page = 1; ; page++) {
    const result = await fetchPage(page)
    items.push(...result.items)
    if (!result.has_more) return items
  }
}

export function pendingFiles(items, files) {
  const byPath = new Map(Array.from(files, file => [file.webkitRelativePath, file]))
  if (items.length !== byPath.size) throw new Error('目录清单已变化，请放弃旧导入后创建新输入。')
  return items.flatMap(item => {
    const file = byPath.get(item.relative_path)
    if (!file || file.size !== item.size_bytes || file.lastModified !== item.last_modified_ms) {
      throw new Error('目录路径、大小或修改时间已变化，请放弃旧导入后创建新输入。')
    }
    return item.receive_status === 'RECEIVED' ? [] : [{ item, file }]
  })
}

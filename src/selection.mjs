const identities = new WeakMap()
let nextIdentity = 0
export function rowIdentity(row) {
  if (!identities.has(row)) identities.set(row, `row-${++nextIdentity}`)
  return row.id ?? (row.document_id ? `${row.dataset_id || ''}:${row.document_id}` : row.file_id ?? row.relative_path ?? identities.get(row))
}

export function uniqueRows(rows, key = rowIdentity) {
  return [...new Map(rows.map((row, index) => [key(row, index), row])).values()]
}

export function retryBody(selected, allMatching, filters) {
  return allMatching
    ? { all_matching: true, filters: Object.fromEntries(Object.entries(filters).filter(([, value]) => value !== '' && value != null)) }
    : { operation_ids: selected.map(row => row.id) }
}

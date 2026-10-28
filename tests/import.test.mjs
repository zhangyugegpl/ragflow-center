import test from 'node:test'
import assert from 'node:assert/strict'
import { buildManifest, validateLimits, readManifest, pendingFiles } from '../src/import.mjs'

const file = (path, size = 10, modified = 123) => ({ webkitRelativePath: path, name: path.split('/').at(-1), size, lastModified: modified })

test('empty directory is rejected before creating a run', () => {
  assert.throws(() => buildManifest([]), /空/)
})

test('subdirectories and same names keep distinct original relative paths', () => {
  assert.deepEqual(buildManifest([file('root/a/report.pdf'), file('root/b/report.pdf', 20)]), [
    { relative_path: 'root/a/report.pdf', size_bytes: 10, last_modified_ms: 123 },
    { relative_path: 'root/b/report.pdf', size_bytes: 20, last_modified_ms: 123 },
  ])
  assert.throws(() => buildManifest([file('../secret')]), /路径/)
  assert.throws(() => buildManifest([file('root/a'), file('root/a')]), /重复/)
})

test('server manifest and request limits are respected', () => {
  const entries = buildManifest([file('root/a', 11)])
  const limits = { max_file_bytes: 12, max_request_bytes: 20, max_manifest_entries: 2, max_parallel_receives: 1 }
  assert.doesNotThrow(() => validateLimits(entries, limits))
  assert.throws(() => validateLimits(entries, { ...limits, max_file_bytes: 10 }), /大小/)
  assert.throws(() => validateLimits(entries, { ...limits, max_request_bytes: 10 }), /请求/)
  assert.throws(() => validateLimits([...entries, ...entries, ...entries], limits), /数量/)
  assert.throws(() => validateLimits(entries, {}), /限额/)
})

test('manifest pagination follows has_more even if a page is empty', async () => {
  const pages = [[], [{ file_id: 'f1' }], [{ file_id: 'f2' }]]
  const requested = []
  const items = await readManifest(async page => {
    requested.push(page)
    return { items: pages[page - 1], has_more: page < 3 }
  })
  assert.deepEqual(requested, [1, 2, 3])
  assert.deepEqual(items.map(x => x.file_id), ['f1', 'f2'])
})

test('resume skips received content and rejects changed directory attributes', () => {
  const files = [file('root/a'), file('root/b', 20)]
  const items = buildManifest(files).map((entry, i) => ({ ...entry, file_id: `f${i}`, receive_status: i === 0 ? 'RECEIVED' : 'FAILED' }))
  assert.deepEqual(pendingFiles(items, files).map(x => x.item.file_id), ['f1'])
  assert.throws(() => pendingFiles(items, [file('root/a'), file('root/b', 30)]), /变化/)
})

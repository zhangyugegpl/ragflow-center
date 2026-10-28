const prefix = '/ops/api/v1';

export const activeRunStates = ['RECEIVING', 'AWAITING_CONFIRMATION', 'QUEUED', 'RUNNING'];
export const terminalRunStates = ['SUCCEEDED', 'PARTIAL_FAILED', 'FAILED', 'NEEDS_REVIEW', 'SKIPPED'];
export const isActiveRun = status => activeRunStates.includes(status);

export function buildRequest(path, { method = 'GET', body, query, signal } = {}, csrfToken = '', idempotencyKey = '') {
  method = method.toUpperCase();
  const parameters = new URLSearchParams();
  for (const [key, value] of Object.entries(query || {})) {
    if (value !== undefined && value !== null && value !== '') parameters.set(key, String(value));
  }
  const url = (path.startsWith(prefix) ? path : prefix + path) + (parameters.size ? `?${parameters}` : '');
  const headers = { Accept: 'application/json' };
  if (!['GET', 'HEAD'].includes(method) && path.replace(prefix, '') !== '/auth/login') headers['X-CSRF-Token'] = csrfToken;
  if (idempotencyKey) headers['Idempotency-Key'] = idempotencyKey;
  const init = { method, headers, credentials: 'include', signal };
  if (body !== undefined) {
    if (body instanceof FormData) init.body = body;
    else {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
  }
  return { url, init };
}

export function paginate(items, query = {}, unknownTotal = false) {
  const page = Math.max(1, Math.trunc(Number(query.page)) || 1);
  const page_size = Math.min(100, Math.max(1, Math.trunc(Number(query.page_size)) || 20));
  const offset = (page - 1) * page_size;
  return { items: items.slice(offset, offset + page_size), page, page_size, total: unknownTotal ? null : items.length, has_more: offset + page_size < items.length };
}

function ordered(value) {
  if (Array.isArray(value)) return value.map(ordered);
  if (value && typeof value === 'object') return Object.fromEntries(Object.keys(value).sort().map(key => [key, ordered(value[key])]));
  return value;
}

export function requestFingerprint(path, { method = 'GET', body, query } = {}) {
  const input = body instanceof FormData
    ? [...body.entries()].map(([key, value]) => [key, typeof value === 'string' ? value : { name: value.name, size: value.size, last_modified: value.lastModified }])
    : body;
  return JSON.stringify(ordered({ path, method: method.toUpperCase(), query, body: input }));
}

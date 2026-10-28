import { buildRequest, requestFingerprint } from './domain.mjs';

export const isDemo = import.meta.env?.VITE_DEMO_MODE === 'true';
let csrfToken = '';
const unresolvedKeys = new Map();
export function setCsrfToken(token) { csrfToken = token || ''; }

function attachmentName(header, fallback = 'download') {
  const encoded = header.match(/filename\*=(?:UTF-8|utf-8)''([^;]+)/i)?.[1];
  let name = header.match(/filename=(?:"([^"]+)"|([^;]+))/i)?.slice(1).find(Boolean) || fallback;
  if (encoded) { try { name = decodeURIComponent(encoded); } catch { /* Use the plain filename when its encoded alternative is malformed. */ } }
  return name.trim().split(/[\\/]/).pop().replace(/[\u0000-\u001f\u007f]/g, '_') || fallback;
}

export async function api(path, options = {}) {
  const method = (options.method || 'GET').toUpperCase();
  const actionPath = path.replace('/ops/api/v1', '');
  const needsKey = options.idempotent || (method === 'POST' && /^\/(imports(?:\/[^/]+\/(?:resume|complete))?|workflows\/[^/]+\/runs|metadata\/previews\/(?:sql|csv|[^/]+\/execute)|runs\/[^/]+\/(?:resume|reconcile)|connections\/[^/]+\/parse-policy\/run|analyses)$/.test(actionPath));
  const fingerprint = needsKey ? requestFingerprint(actionPath, options) : '';
  const key = needsKey ? (unresolvedKeys.get(fingerprint) || crypto.randomUUID()) : '';
  if (needsKey) unresolvedKeys.set(fingerprint, key);
  const { url, init } = buildRequest(path, options, csrfToken, key);
  try {
    let payload;
    if (isDemo) payload = await (await import('./demo.js')).demoApi(actionPath, { ...options, method, idempotencyKey: key, csrfToken });
    else {
      const response = await fetch(url, init);
      if (response.ok && options.responseType === 'blob') {
        const disposition = response.headers.get('Content-Disposition') || '';
        if (!/^attachment(?:;|$)/i.test(disposition)) throw Object.assign(new Error('下载响应无效，请重试'), { code: 'INVALID_RESPONSE', fields: [], status: response.status });
        payload = { blob: await response.blob(), filename: attachmentName(disposition, options.filename) };
      } else {
        try { payload = await response.json(); }
        catch { throw Object.assign(new Error('服务返回了无法读取的响应，请核对运行结果后重试'), { code: 'INVALID_RESPONSE', fields: [], status: response.status }); }
      }
      if (!response.ok) throw Object.assign(new Error(payload.error?.message || `请求失败（${response.status}）`), { code: payload.error?.code || 'HTTP_ERROR', fields: payload.error?.fields || [], status: response.status });
    }
    unresolvedKeys.delete(fingerprint);
    if (payload?.csrf_token) setCsrfToken(payload.csrf_token);
    if (actionPath === '/auth/logout') { setCsrfToken(''); unresolvedKeys.clear(); }
    return payload;
  } catch (error) {
    if (error.status && error.code !== 'INVALID_RESPONSE' && ![408, 502, 504].includes(error.status)) unresolvedKeys.delete(fingerprint);
    if (error.status === 401 && !['/auth/login', '/auth/session'].includes(actionPath)) {
      setCsrfToken('');
      unresolvedKeys.clear();
      if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('ops-session-expired'));
    }
    if (!error.code) {
      error.code = error.name === 'AbortError' ? 'REQUEST_ABORTED' : 'NETWORK_ERROR';
      error.message = error.name === 'AbortError' ? '传输已暂停，重新选择目录后可继续' : '网络连接中断，请重试同一操作；后台动作请先核对运行结果';
    }
    error.fields ||= [];
    throw error;
  }
}

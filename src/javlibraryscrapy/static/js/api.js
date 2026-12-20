// api.js —— 请求层公共 helper（wanted.js 等页面模块共用，叶子模块，无 DOM 依赖）。
//
// 只做三件事：
//   1. apiError(res, data)：统一错误文案取值规则
//        `data.detail || data.error || res.statusText`
//      FastAPI 的 HTTPException 用 `detail`，旧接口（/api/scrape 等）用 `error`；
//      HTTP/2 下 `statusText` 可能是空串，再兜底 `HTTP <status>`。
//      FastAPI 422 的 `detail` 是 [{loc, msg, type}, ...]，拼成一行可读文案。
//   2. fetchJson(url, options)：fetch + 读文本 + JSON 解析；非 2xx 抛 Error(apiError)。
//      响应体不是 JSON（反代 502 页等）时 data=null，文案退到 statusText。
//   3. postJson(url, body, options)：fetchJson 的 POST 包装（body 为空时不带 Content-Type）。
//
// 页面模块里的所有 fetch 错误处理都应走这里，避免各处手写 `data.error || res.statusText`
// 漏掉 FastAPI 的 `detail`（见 docs/architecture-ux-review.md P1·R05）。

export function apiError(res, data) {
  const d = data || {};
  let msg = d.detail || d.error || res.statusText;
  if (Array.isArray(msg)) {
    msg = msg
      .map((x) => (x && typeof x === 'object' ? (x.msg || JSON.stringify(x)) : String(x)))
      .join('；');
  }
  if (msg == null || msg === '') msg = `HTTP ${res.status}`;
  return typeof msg === 'string' ? msg : JSON.stringify(msg);
}

export async function fetchJson(url, options) {
  const res = await fetch(url, options);
  const text = await res.text();
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch { data = null; }
  }
  if (!res.ok) {
    const err = new Error(apiError(res, data));
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

export function postJson(url, body, options) {
  const opts = { ...(options || {}), method: 'POST' };
  if (body !== undefined) {
    opts.headers = { 'Content-Type': 'application/json', ...(opts.headers || {}) };
    opts.body = JSON.stringify(body);
  }
  return fetchJson(url, opts);
}

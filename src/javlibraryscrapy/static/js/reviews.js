// reviews.js —— JAVLibrary 影片评论弹窗（wanted / library 页面共用）。
//
// 数据来自 GET /api/reviews/{carid}：服务端已合并「使用者评论 + 使用者文章」，
// 过滤掉明显广告 / 纯链接评论，并按点赞数从高到低排序。前端只负责展示，
// 所有用户内容都经过 esc() 转义后插入，避免评论正文里的 HTML 被执行。

import { $, esc } from './utils.js';

let initialized = false;
let currentCode = '';
let currentTitle = '';
let currentController = null;
let lastFocus = null;

function stripCodePrefix(title, code) {
  const text = String(title || '');
  const codeText = String(code || '');
  if (!codeText) return text;
  const escaped = codeText.replace(/[-[\]{}()*+?.,\\^$|#\s]/g, '\\$&');
  return text.replace(new RegExp('^' + escaped + '\\s*', 'i'), '') || text;
}

function isOpen() {
  const modal = $('reviews-modal');
  return !!(modal && !modal.hidden && modal.classList.contains('show'));
}

function typeLabel(kind) {
  return kind === 'review' ? '⭐ 评分评论' : '💬 讨论';
}

function filteredText(filtered) {
  const ads = (filtered && filtered.ads) | 0;
  const linkOnly = (filtered && filtered.link_only) | 0;
  const empty = (filtered && filtered.empty) | 0;
  return { ads, linkOnly, empty, total: ads + linkOnly + empty };
}

function renderSummary(data) {
  const parts = [];
  const counts = data.counts || {};
  const filtered = filteredText(data.filtered);
  const rawTotal = data.raw_total | 0;
  const total = data.total | 0;
  const pages = data.pages || {};
  const commentsPage = pages.comments || null;
  const reviewsPage = pages.reviews || null;

  parts.push('<span class="rv-pill">👍 按点赞数从高到低</span>');
  parts.push(`<span>显示 <b>${total}</b> / ${rawTotal} 条</span>`);

  if (filtered.total > 0) {
    const detail = [
      `广告 ${filtered.ads}`,
      `纯链接 ${filtered.linkOnly}`,
      filtered.empty ? `空评论 ${filtered.empty}` : '',
    ].filter(Boolean).join(' / ');
    parts.push(
      `<span title="${esc(detail)}">已过滤 <b>${filtered.total}</b> 条（广告/纯链接）</span>`
    );
  }

  if ((counts.review | 0) + (counts.comment | 0) > 0) {
    parts.push(
      `<span class="rv-muted">评分评论 ${counts.review | 0} · 讨论 ${counts.comment | 0}</span>`
    );
  }

  const pageBits = [];
  if (reviewsPage && (reviewsPage.total | 0) > 1) {
    pageBits.push(`评论 ${reviewsPage.fetched | 0}/${reviewsPage.total | 0} 页`);
  }
  if (commentsPage && (commentsPage.total | 0) > 1) {
    pageBits.push(`文章 ${commentsPage.fetched | 0}/${commentsPage.total | 0} 页`);
  }
  if (reviewsPage && reviewsPage.truncated || commentsPage && commentsPage.truncated) {
    pageBits.push('部分分页未抓取');
  }
  if (pageBits.length) {
    parts.push(`<span class="rv-muted">${pageBits.join(' · ')}</span>`);
  }

  if (data.fetched_at) {
    parts.push(
      `<span class="rv-muted">${data.cached ? '缓存' : '抓取'}于 ${esc(
        String(data.fetched_at).replace('T', ' ')
      )}</span>`
    );
  }

  const sources = data.source_urls || {};
  if (sources.reviews) {
    parts.push(
      `<a class="rv-source" href="${esc(sources.reviews)}" target="_blank" rel="noreferrer">评论页 ↗</a>`
    );
  }
  if (sources.comments) {
    parts.push(
      `<a class="rv-source" href="${esc(sources.comments)}" target="_blank" rel="noreferrer">文章页 ↗</a>`
    );
  }

  if (Array.isArray(data.errors) && data.errors.length) {
    parts.push(
      `<span class="rv-warn" title="${esc(data.errors.join('；'))}">部分页面抓取失败</span>`
    );
  }

  $('reviews-summary').innerHTML = parts.join('');
}

function renderItem(item) {
  const kind = item.kind === 'review' ? 'review' : 'comment';
  const rating = item.rating == null
    ? ''
    : `<span>评分 ${Number(item.rating).toFixed(1)}/10</span>`;
  const source = item.source_url
    ? `<a href="${esc(item.source_url)}" target="_blank" rel="noreferrer">原帖 #${esc(item.id)} ↗</a>`
    : '';
  const authorTitle = item.author_posts
    ? ` title="作者文章数：${esc(item.author_posts)}"`
    : '';
  return `
    <article class="rv-item ${kind}">
      <div class="rv-meta">
        <span class="rv-type ${kind}">${typeLabel(kind)}</span>
        <span class="rv-author"${authorTitle}>${esc(item.author || '匿名')}</span>
        ${item.country ? `<span class="rv-country">🌐 ${esc(item.country)}</span>` : ''}
        ${item.date ? `<span class="rv-date">${esc(item.date)}</span>` : ''}
        <span class="rv-likes" title="点赞数">👍 ${item.likes | 0}</span>
      </div>
      <div class="rv-text">${esc(item.text)}</div>
      <div class="rv-foot">
        ${rating}
        <span title="点踩数">👎 ${item.dislikes | 0}</span>
        ${source}
      </div>
    </article>`;
}

function renderEmpty(data) {
  const filtered = filteredText(data.filtered);
  if ((data.raw_total | 0) === 0) {
    return '<div class="rv-empty">这部影片还没有评论。</div>';
  }
  if (filtered.total > 0) {
    return `<div class="rv-empty">没有可显示的评论：已过滤 ${filtered.total} 条广告 / 纯链接评论。</div>`;
  }
  return '<div class="rv-empty">没有可显示的评论。</div>';
}

function renderData(data) {
  const code = data.code || currentCode;
  const title = stripCodePrefix(data.movie_title || currentTitle, code);
  $('reviews-subtitle').textContent = [
    code,
    title,
  ].filter(Boolean).join(' · ');
  renderSummary(data);
  const list = $('reviews-list');
  const items = Array.isArray(data.items) ? data.items : [];
  if (!items.length) {
    list.innerHTML = renderEmpty(data);
    return;
  }
  list.innerHTML = items.map(renderItem).join('');
}

async function loadReviews(code, refresh) {
  const modal = $('reviews-modal');
  if (!modal) return;
  const list = $('reviews-list');
  const refreshBtn = $('reviews-refresh');

  if (currentController) {
    currentController.abort();
  }
  const controller = new AbortController();
  currentController = controller;

  refreshBtn.disabled = true;
  $('reviews-summary').innerHTML = '<span class="rv-muted">正在抓取 JAVLibrary…</span>';
  list.innerHTML = '<div class="rv-loading">⏳ 正在抓取评论 / 文章…</div>';

  const qs = refresh ? '?refresh=true' : '';
  try {
    const res = await fetch(`/api/reviews/${encodeURIComponent(code)}${qs}`, {
      signal: controller.signal,
    });
    const text = await res.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch { /* 保留空对象 */ }
    if (!res.ok) {
      throw new Error(data.detail || data.error || res.statusText || `HTTP ${res.status}`);
    }
    if (controller.signal.aborted) return;
    renderData(data);
  } catch (e) {
    if (e && (e.name === 'AbortError' || controller.signal.aborted)) return;
    $('reviews-summary').innerHTML = '';
    list.innerHTML = `<div class="rv-error">抓取失败：${esc(e.message || '未知错误')}</div>`;
  } finally {
    if (currentController === controller) {
      refreshBtn.disabled = false;
    }
  }
}

export function initReviews() {
  if (initialized) return;
  const modal = $('reviews-modal');
  if (!modal) return;
  initialized = true;

  $('reviews-close')?.addEventListener('click', closeReviews);
  $('reviews-refresh')?.addEventListener('click', () => {
    if (!currentCode) return;
    loadReviews(currentCode, true);
  });
  modal.addEventListener('click', (e) => {
    if (e.target === modal) closeReviews();
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && isOpen()) {
      e.preventDefault();
      closeReviews();
    }
  });
}

export function openReviews(code, title) {
  const modal = $('reviews-modal');
  if (!modal || !code) return;
  initReviews();
  lastFocus = document.activeElement;
  currentCode = code;
  currentTitle = title || '';
  $('reviews-subtitle').textContent = [
    code,
    stripCodePrefix(currentTitle, code),
  ].filter(Boolean).join(' · ');
  modal.hidden = false;
  modal.classList.add('show');
  document.body.classList.add('reviews-open');
  loadReviews(code, false);
  $('reviews-close')?.focus();
}

export function closeReviews() {
  const modal = $('reviews-modal');
  if (!modal || !isOpen()) return;
  if (currentController) {
    currentController.abort();
    currentController = null;
  }
  modal.classList.remove('show');
  modal.hidden = true;
  document.body.classList.remove('reviews-open');
  if (lastFocus && typeof lastFocus.focus === 'function') {
    try { lastFocus.focus(); } catch { /* 元素已移除则忽略 */ }
  }
  lastFocus = null;
}

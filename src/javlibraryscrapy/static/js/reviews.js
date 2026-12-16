// reviews.js —— JAVLibrary 影片评论弹窗（wanted / library 页面共用）。
//
// 数据来自 GET /api/reviews/{carid}：服务端已合并「使用者评论 + 使用者文章」，
// 过滤掉明显广告 / 纯链接评论，并按点赞数从高到低排序。前端只负责展示；
// 所有用户内容都通过 createElement / textContent 写入 DOM，不使用 innerHTML，
// 避免评论正文里的 HTML 被执行。

import { $ } from './utils.js';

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

function makeElement(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = String(text);
  return node;
}

function makeCount(prefix, count, suffix) {
  const span = makeElement('span');
  span.append(prefix, makeElement('b', '', count), suffix);
  return span;
}

function makeSafeLink(url, text, className) {
  let parsed;
  try {
    parsed = new URL(String(url), window.location.href);
  } catch {
    return null;
  }
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return null;
  const a = makeElement('a', className, text);
  a.href = parsed.href;
  a.target = '_blank';
  a.rel = 'noreferrer';
  return a;
}

function filteredText(filtered) {
  const ads = (filtered && filtered.ads) | 0;
  const linkOnly = (filtered && filtered.link_only) | 0;
  const empty = (filtered && filtered.empty) | 0;
  return { ads, linkOnly, empty, total: ads + linkOnly + empty };
}

function renderSummary(data) {
  const summary = $('reviews-summary');
  if (!summary) return;
  summary.replaceChildren();

  const counts = data.counts || {};
  const filtered = filteredText(data.filtered);
  const rawTotal = data.raw_total | 0;
  const total = data.total | 0;
  const pages = data.pages || {};
  const commentsPage = pages.comments || null;
  const reviewsPage = pages.reviews || null;

  summary.append(makeElement('span', 'rv-pill', '👍 按点赞数从高到低'));
  summary.append(makeCount('显示 ', total, ` / ${rawTotal} 条`));

  if (filtered.total > 0) {
    const detail = [
      `广告 ${filtered.ads}`,
      `纯链接 ${filtered.linkOnly}`,
      filtered.empty ? `空评论 ${filtered.empty}` : '',
    ].filter(Boolean).join(' / ');
    const filteredNode = makeCount('已过滤 ', filtered.total, ' 条（广告/纯链接）');
    filteredNode.title = detail;
    summary.append(filteredNode);
  }

  if ((counts.review | 0) + (counts.comment | 0) > 0) {
    summary.append(makeElement(
      'span',
      'rv-muted',
      `评分评论 ${counts.review | 0} · 讨论 ${counts.comment | 0}`
    ));
  }

  const pageBits = [];
  if (reviewsPage && (reviewsPage.total | 0) > 1) {
    pageBits.push(`评论 ${reviewsPage.fetched | 0}/${reviewsPage.total | 0} 页`);
  }
  if (commentsPage && (commentsPage.total | 0) > 1) {
    pageBits.push(`文章 ${commentsPage.fetched | 0}/${commentsPage.total | 0} 页`);
  }
  if ((reviewsPage && reviewsPage.truncated) || (commentsPage && commentsPage.truncated)) {
    pageBits.push('部分分页未抓取');
  }
  if (pageBits.length) {
    summary.append(makeElement('span', 'rv-muted', pageBits.join(' · ')));
  }

  if (data.fetched_at) {
    const when = String(data.fetched_at).replace('T', ' ');
    summary.append(makeElement(
      'span',
      'rv-muted',
      `${data.cached ? '缓存' : '抓取'}于 ${when}`
    ));
  }

  const sources = data.source_urls || {};
  const reviewsLink = sources.reviews
    ? makeSafeLink(sources.reviews, '评论页 ↗', 'rv-source')
    : null;
  if (reviewsLink) summary.append(reviewsLink);
  const commentsLink = sources.comments
    ? makeSafeLink(sources.comments, '文章页 ↗', 'rv-source')
    : null;
  if (commentsLink) summary.append(commentsLink);

  if (Array.isArray(data.errors) && data.errors.length) {
    const warn = makeElement('span', 'rv-warn', '部分页面抓取失败');
    warn.title = data.errors.join('；');
    summary.append(warn);
  }
}

function renderItem(item) {
  const kind = item.kind === 'review' ? 'review' : 'comment';
  const article = makeElement('article', `rv-item ${kind}`);
  const meta = makeElement('div', 'rv-meta');

  meta.append(makeElement('span', `rv-type ${kind}`, typeLabel(kind)));

  const author = makeElement('span', 'rv-author', item.author || '匿名');
  if (item.author_posts) author.title = `作者文章数：${item.author_posts}`;
  meta.append(author);

  if (item.country) meta.append(makeElement('span', 'rv-country', `🌐 ${item.country}`));
  if (item.date) meta.append(makeElement('span', 'rv-date', item.date));

  const likes = makeElement('span', 'rv-likes', `👍 ${item.likes | 0}`);
  likes.title = '点赞数';
  meta.append(likes);

  const text = makeElement('div', 'rv-text', item.text || '');
  const foot = makeElement('div', 'rv-foot');

  if (item.rating != null) {
    foot.append(makeElement('span', '', `评分 ${Number(item.rating).toFixed(1)}/10`));
  }
  const dislikes = makeElement('span', '', `👎 ${item.dislikes | 0}`);
  dislikes.title = '点踩数';
  foot.append(dislikes);

  if (item.source_url) {
    const source = makeSafeLink(item.source_url, `原帖 #${item.id} ↗`);
    if (source) foot.append(source);
  }

  article.append(meta, text, foot);
  return article;
}

function emptyMessage(data) {
  const filtered = filteredText(data.filtered);
  if ((data.raw_total | 0) === 0) {
    return '这部影片还没有评论。';
  }
  if (filtered.total > 0) {
    return `没有可显示的评论：已过滤 ${filtered.total} 条广告 / 纯链接评论。`;
  }
  return '没有可显示的评论。';
}

function renderData(data) {
  const code = data.code || currentCode;
  const title = stripCodePrefix(data.movie_title || currentTitle, code);
  const subtitle = $('reviews-subtitle');
  if (subtitle) {
    subtitle.textContent = [code, title].filter(Boolean).join(' · ');
  }
  renderSummary(data);

  const list = $('reviews-list');
  if (!list) return;
  const items = Array.isArray(data.items) ? data.items : [];
  if (!items.length) {
    list.replaceChildren(makeElement('div', 'rv-empty', emptyMessage(data)));
    return;
  }
  list.replaceChildren(...items.map(renderItem));
}

async function loadReviews(code, refresh) {
  const modal = $('reviews-modal');
  if (!modal) return;
  const list = $('reviews-list');
  const refreshBtn = $('reviews-refresh');
  const summary = $('reviews-summary');
  if (!list) return;

  if (currentController) {
    currentController.abort();
  }
  const controller = new AbortController();
  currentController = controller;

  if (refreshBtn) refreshBtn.disabled = true;
  if (summary) summary.replaceChildren(makeElement('span', 'rv-muted', '正在抓取 JAVLibrary…'));
  list.replaceChildren(makeElement('div', 'rv-loading', '⏳ 正在抓取评论 / 文章…'));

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
    if (summary) summary.replaceChildren();
    list.replaceChildren(makeElement('div', 'rv-error', `抓取失败：${e.message || '未知错误'}`));
  } finally {
    if (currentController === controller && refreshBtn) {
      refreshBtn.disabled = false;
    }
  }
}

// wanted / library 卡片共用：命中评论按钮时打开弹窗并吞掉事件。
export function handleReviewsClick(e) {
  const target = e.target instanceof Element ? e.target : e.target?.parentElement;
  const reviewsBtn = target?.closest('.reviews-btn');
  if (!reviewsBtn) return false;
  e.stopPropagation();
  e.preventDefault();
  const card = reviewsBtn.closest('.card');
  const title = reviewsBtn.dataset.title || card?.querySelector('.name')?.textContent || '';
  openReviews(reviewsBtn.dataset.code || card?.dataset.code || '', title);
  return true;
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
  const subtitle = $('reviews-subtitle');
  if (subtitle) {
    subtitle.textContent = [code, stripCodePrefix(currentTitle, code)]
      .filter(Boolean)
      .join(' · ');
  }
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

// wanted.js —— /wanted 页面初始化（Most Wanted 列表 + 抓取 + zspace 集成）。
//
// 模块结构（保持 initWanted 单函数内闭包，避免污染全局）：
//   1. 状态/URL/分页
//   2. 选择（多选 + localStorage 持久化）
//   3. 月份选择器（setupMonthPicker）
//   4. 卡片 HTML 模板（displayTitle / statusBadge /
//      refetchBtnHtml / nasBadgeHtml / cardHtml）
//   5. 渲染（render / applyLocalFilter / renderCardInPlace / cssEscape）
//   6. 刷新状态（updateLastRefresh / phaseLabel）
//   7. 数据加载（load / loadMonthsOnly / startRefresh；轮询交给 poller.js）
//   8. 抓取面板（openPanel / closePanel / renderJob / watchJob / startScrape /
//      retrySave；分类汇总与重试集合来自 job-model.js，轮询来自 poller.js）
//   9. 单部 JavBus 重抓（refetch 按钮 + visibilitychange + pagehide 防御）
//  10. badge hover → tooltip
//  11. 极空间 NAS 集成（loadZspaceStatus / sendToZspace / zspace 配置 modal）
//  12. 事件绑定 + 启动
//
// 依赖 utils.js / api.js / poller.js / job-model.js / organize-confirm.js /
//      month-picker.js / tooltip.js / lightbox.js / reviews.js。
//
// 任务观察器：榜单刷新（refreshPoller）与磁力抓取（jobPoller）各自独立，
// 互不清理对方的句柄（检视报告 P1·R06）。

import { $, esc, toast, copyText, download, cssEscape } from './utils.js';
import { fetchJson, postJson } from './api.js';
import { createPoller } from './poller.js';
import { isJobActive, retryCodes, summarizeJob, formatSummary } from './job-model.js';
import { createOrganizeConfirm } from './organize-confirm.js';
import { setupMonthPicker } from './month-picker.js';
import { fetchLibraryEntry, showTooltip, hideTooltip, renderLocalTooltip } from './tooltip.js';
import { openGalleryLb } from './lightbox.js';
import { handleReviewsClick } from './reviews.js';

export async function initWanted() {
  $('source').textContent = 'JAVLibrary + JavBus';
  $('toolbar-wanted').style.display = 'flex';
  $('toolbar-library').style.display = 'none';
  $('active-filters').style.display = 'none';
  const STORE_KEY = 'jav-gallery-selection';
  const STATUS_TEXT = {
    pending: '等待中', ok: '成功', no_magnet: '无磁力', failed: '失败',
    local_skip: '本地已有',
  };

  let movies = [];
  let months = [];
  let missingCount = 0;
  let total = 0;       // 服务端返回的全集总数（受 month/q 过滤）
  let pages = 1;       // ceil(total / size)，用于分页按钮 disabled 控制
  let selected = new Set();
  let jobId = null;
  let scrapeInProgress = false;
  let saveFailed = false;        // 最近一次任务快照 save_failed（结果文件写盘失败）
  let submittedSkipped = [];     // 最近一次 POST /api/scrape 返回的 skipped（本地已存在）
  let listLoading = false;
  let listRequest = 0;
  let lastItems = [];
  // NAS 下载代码集（downloading / completed）；30s 服务端缓存，wanted load 时拉一次
  let nasDownloading = new Set();
  let nasCompleted = new Set();
  // NAS 上能识别但状态字段缺失/无法判断的车（跨设备任务、paused/error 等）——
  // 用于显示"📡 在 NAS（其他设备）"徽章；用户重复提交时给友好提示
  let nasUnknownStatus = new Set();
  // 用户本次会话成功提交 / 看到 N201000 "已在 NAS" 错误的 code → 客户端"软记忆"，
  // 即使下次拉 NAS codes 缓存里没这个 code，也能给卡片显示徽章（避免用户重启后
  // 又看到"NAS 上没任务"误判）。key = carid，value = {ts, source: 'submit' | 'N201000'}。
  // 不持久化（localStorage）：刷新页面后仍走服务端权威数据。
  let nasSeenLocal = new Map();
  let nasConfigured = false;

  // ---- URL 状态：month / page / q / status ----
  const params = new URLSearchParams(location.search);
  let month = params.get('month') || '';
  let status = params.get('status') || '';
  let page = Math.max(1, parseInt(params.get('page') || '1', 10) || 1);
  const size = 60;
  let q = '';  // 本地搜索（不写 URL，避免 URL 混乱）

  function updateUrl() {
    const p = new URLSearchParams();
    if (month) p.set('month', month);
    if (status) p.set('status', status);
    if (page > 1) p.set('page', page);
    const qs = p.toString();
    history.replaceState(null, '', qs ? `?${qs}` : location.pathname);
  }

  // 状态筛选 chips：与 /library 的月份选择器同模式（toggle button group）
  // - 点击切换 active，重置 page=1，调 load()
  // - 后端 response.status_counts 写入每个 chip 的 count
  function renderStatusFilter() {
    document.querySelectorAll('#w-status-filter .chip-btn').forEach((btn) => {
      const sv = btn.getAttribute('data-status') || '';
      btn.classList.toggle('active', sv === status);
      btn.setAttribute('aria-pressed', String(sv === status));
    });
  }

  function updateStatusCounts(counts) {
    // counts: { none, downloading, downloaded, organized } 或 undefined（NAS 未配置时）
    const total = counts
      ? (counts.none|0) + (counts.downloading|0) + (counts.downloaded|0) + (counts.organized|0)
      : null;
    document.querySelectorAll('#w-status-filter .chip-btn').forEach((btn) => {
      const sv = btn.getAttribute('data-status') || '';
      const cell = btn.querySelector('[data-status-count]');
      if (!cell) return;
      let val;
      if (sv === '') {
        // 「全部」chip 用全集 total，不分状态
        val = total;
      } else {
        val = counts ? (counts[sv] ?? 0) : null;
      }
      cell.textContent = val == null ? '—' : String(val);
    });
  }

  document.querySelectorAll('#w-status-filter .chip-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      const sv = btn.getAttribute('data-status') || '';
      if (sv === status) return;  // 没变就不动
      status = sv;
      page = 1;
      renderStatusFilter();
      updateUrl();
      load();
    });
  });

  function loadSelection() {
    try {
      const saved = JSON.parse(localStorage.getItem(STORE_KEY) || '[]');
      if (Array.isArray(saved)) selected = new Set(saved);
    } catch { /* 忽略 */ }
  }
  function saveSelection() {
    try { localStorage.setItem(STORE_KEY, JSON.stringify([...selected])); } catch { /* 忽略 */ }
  }
  function setSelected(code, on) {
    on ? selected.add(code) : selected.delete(code);
    const card = document.querySelector(`.card[data-code="${cssEscape(code)}"]`);
    if (card) {
      card.classList.toggle('selected', on);
      card.querySelector('input').checked = on;
    }
  }
  function selectedOnPage() {
    return movies.filter(movie => selected.has(movie.code)).map(movie => movie.code);
  }
  function refreshCount() {
    const pageCount = listLoading ? null : selectedOnPage().length;
    $('page-sel-count').textContent = pageCount ?? '…';
    const all = selected.size;
    $('sel-count').textContent = all;
    // 跨页 / 跨筛选保留的选中数 > 0 时提示：导出 / 抓取只看本页
    $('sel-scope-hint').hidden = !(pageCount !== null && all > pageCount);
    const clearAll = $('btn-none-all');
    clearAll.textContent = `清全部 (${all})`;
    clearAll.disabled = all === 0;
    const hasPageSelection = pageCount !== null && pageCount > 0;
    $('btn-export').disabled = !hasPageSelection;
    $('btn-scrape').disabled = !hasPageSelection || scrapeInProgress;
    $('btn-scrape').textContent = scrapeInProgress ? '抓取中…' : '抓取本页选中项';
    $('btn-scrape').title = hasPageSelection ? '抓取本页选中影片的磁力' : '本页没有选中影片';
    document.body.classList.toggle('has-selection', selected.size > 0);
    saveSelection();
  }

  // 月份选择器：与 /library 共用 setupMonthPicker，id 用 w- 前缀避免冲突
  const monthPicker = setupMonthPicker({
    triggerId: 'btn-w-month',
    popupId: 'w-month-popup',
    yearPrevId: 'w-year-prev',
    yearNextId: 'w-year-next',
    yearDisplayId: 'w-year-display',
    gridId: 'w-month-grid',
    unknownId: 'w-month-unknown',
    clearId: 'w-month-clear',
    triggerLabelId: 'w-month-trigger-label',
    getMonths: () => months,
    getMonth: () => month,
    setMonth: (v) => { month = v; },
    onChange: () => { page = 1; updateUrl(); load(); },
  });

  function displayTitle(m) {
    const t = m.title || '';
    const stripped = t.replace(new RegExp('^' + m.code.replace(/[-[\]{}()*+?.,\\^$|#\s]/g, '\\$&') + '\\s*', 'i'), '');
    return stripped || t || '(无标题)';
  }

  function localBadgeHtml(m) {
    if (!m.local_exists) return '';
    const cls = 'local-badge';
    return `<div class="${cls}" data-code="${esc(m.code)}" title="本地库已收录">本地已有</div>`;
  }

  // 「📄 仅资料」次级徽章：本地库只有该车牌的元数据（nfo / 海报），没有正片。
  // local_exists 现在严格表示「库里有正片」，所以只在 local_exists=false 时显示；
  // 不可点击（hover 走 .local-badge 的 library tooltip）。
  function metaOnlyBadgeHtml(m) {
    if (!m.local_meta_only || m.local_exists) return '';
    return `<div class="local-badge meta-only" data-code="${esc(m.code)}"
      title="本地库只有元数据，未找到正片">📄 仅资料</div>`;
  }

  // NAS / 本地库状态徽章：放在卡片左下角（与右下角的 sample-badge 对称）。
  // 优先级：下载中 > 已整理 > 已下载（可整理） > 无徽章。
  // 三个状态语义：
  //   - 「⬇ 下载中」     NAS 报告 active（附带进度条 %）
  //   - 「✅ 已下载 · 整理」 NAS 报告 completed，但 library scanner 还没扫到盘
  //                     （文件可能还在 NAS 下载目录，可点击触发「整理」搬到本地库）
  //   - 「📁 已整理」    本地库已收录（library scanner 检测到 m.local_exists=true）
  //                     右上角的「本地已有」也是这个语义（绿色徽章）
  //   - 「📡 在 NAS」    NAS 上有该任务但本设备看不见（跨设备提交 / paused / 状态字段缺失）——
  //                     来自 nasUnknownStatus 或本次会话的 nasSeenLocal。
  //                     用户重复提交会被 NAS 业务码 N201000 拒收：不报错，
  //                     提示「已在 NAS（其他设备）」即可。
  function nasBadgeHtml(m) {
    const code = (m.code || '').toUpperCase();
    if (nasDownloading.has(code)) {
      // 后端 nas_progress 0-100 浮点；缺省 / 未知 → 0（画进度条但不显示百分比）
      const pct = Math.max(0, Math.min(100, Number(m.nas_progress) || 0));
      const pctText = pct > 0 ? ` ${Math.round(pct)}%` : '';
      return `<div class="nas-badge downloading" data-code="${esc(m.code)}" title="NAS 正在下载${pctText ? '：' + Math.round(pct) + '%' : ''}">
        <span class="nas-badge-label">⬇ 下载中${pctText}</span>
        <span class="nas-badge-bar"><i style="width:${pct.toFixed(1)}%"></i></span>
      </div>`;
    }
    if (m.local_exists) {
      return `<div class="nas-badge organized" data-code="${esc(m.code)}" title="本地库已收录（library scanner 检测到）">📁 已整理</div>`;
    }
    if (nasCompleted.has(code)) {
      // 已下载但未整理 → 整个徽章是按钮（可聚焦），点一下先预演再确认
      // （organize-confirm.js：dry_run → 确认 → 执行）
      return `<button type="button" class="nas-badge ok clickable" data-code="${esc(m.code)}"
        aria-label="预览整理 ${esc(code)}"
        title="预览整理：把 wanted 元数据 + NAS 下载视频搬到本地库">✅ 已下载 · 整理</button>`;
    }
    // 跨设备 / 状态字段缺失 → 显示"在 NAS（其他设备）"提示，避免重复提交
    if (nasUnknownStatus.has(code) || nasSeenLocal.has(code)) {
      const source = nasSeenLocal.get(code)?.source;
      const tip = source === 'N201000'
        ? 'NAS 业务码 N201000：任务已添加或设备其他账号正在下载（点击重新提交会再次被拒）'
        : 'NAS 上存在但本设备列表看不见（跨设备任务 / paused）';
      return `<div class="nas-badge remote" data-code="${esc(m.code)}" title="${esc(tip)}">📡 在 NAS</div>`;
    }
    return '';
  }

  function statusBadge(m) {
    if (m.missing_in_remote) {
      return '<div class="local-badge warn" title="远端 Most Wanted 已找不到">远端缺</div>';
    }
    if (!m.release_date) {
      return m._status === 'failed'
        ? '<div class="local-badge warn" title="JavBus 抓取失败">抓取失败</div>'
        : '<div class="local-badge warn" title="等待 JavBus 详情">无日期</div>';
    }
    return '';
  }

  // 单部 JavBus 重抓按钮：
  //   - 无 release_date（failed / 无日期）→ 必显示（获取日期）
  //   - 有 release_date 但本地样品图为 0 → 也显示（重下 cover + samples）
  //   - _status="deleted" → 不显示（已删除的车不需要再抓 JavBus）
  function refetchBtnHtml(m) {
    if (m._status === 'deleted') return '';
    const noDate = !m.release_date;
    const noSamples = !((m.local_samples|0) > 0);
    if (!noDate && !noSamples) return '';
    const title = noDate
      ? (m._status === 'failed' ? '上次 JavBus 抓取失败，点此重试' : '手动重抓 JavBus 详情（获取 release_date）')
      : '本地无样品图，点此重抓 JavBus（重下 cover + samples）';
    return `<button class="refetch-btn" data-code="${esc(m.code)}" title="${esc(title)}">↻</button>`;
  }

  // 删除按钮（已删除状态不显示，避免重复删除误操作）
  function deleteBtnHtml(m) {
    if (m._status === 'deleted') return '';
    const title = m.local_exists
      ? '删除本地库 + 在 wanted 标记为已删除（不可撤销）'
      : '删除 wanted 中的本地文件夹（如有）+ 标记为已删除';
    return `<button class="delete-btn" data-code="${esc(m.code)}" title="${esc(title)}">🗑️</button>`;
  }

  // 已删除状态徽章（在卡片顶部显示，对应 statusBadge 分支）
  // 单独抽出方便将来调整位置 / 样式
  function deletedBadge(m) {
    if (m._status !== 'deleted') return '';
    const deletedAt = m._deleted_at || '';
    const folder = m._deleted_folder || '';
    const tip = folder
      ? `本地文件夹已删除：${folder}${deletedAt ? '（' + deletedAt + '）' : ''}`
      : (deletedAt ? `已删除（${deletedAt}）` : '已删除');
    return `<div class="local-badge warn" data-code="${esc(m.code)}" title="${esc(tip)}">🗑️ 已删除</div>`;
  }

  // 单卡片 HTML —— 提取出来供 render() 和 in-place 更新共用。
  function cardHtml(m) {
    return `
      <div class="card${selected.has(m.code) ? ' selected' : ''}${m.local_exists ? ' local-exists' : ''}${m._status === 'deleted' ? ' is-deleted' : ''}"
           data-code="${esc(m.code)}"
           data-search="${esc((m.code + ' ' + (m.title || '') + ' ' + (m.actors || '')).toLowerCase())}">
        <input type="checkbox" aria-label="选择 ${esc(m.code)}" ${selected.has(m.code) ? 'checked' : ''}>
        <div class="cover-frame">${(m.cover || m.cover_url)
          ? `<img class="cover" src="${esc(m.cover || m.cover_url)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.classList.add('broken')">`
          : ''}</div>
        <div class="body">
          <div class="code">${esc(m.code)}</div>
          <div class="name">${esc(displayTitle(m))}</div>
          ${m.release_date ? `<div class="meta-line"><span class="icon">📅 ${esc(m.release_date)}</span></div>` : ''}
          ${m.actors ? `<div class="meta-line"><span class="icon">👤 ${esc(m.actors.split(' / ').slice(0, 3).join(' · '))}</span></div>` : ''}
          <div class="card-badges">${deletedBadge(m)}${statusBadge(m)}${nasBadgeHtml(m)}${metaOnlyBadgeHtml(m)}${(m.local_samples|0) > 0 ? `<div class="sample-badge" title="本地已下载的 sample 圖片數量">${esc(m.local_samples)} 張樣品</div>` : ''}</div>
        </div>
        <div class="card-footer">
          <div class="card-links">
            <button class="reviews-btn" type="button" data-code="${esc(m.code)}" data-title="${esc(displayTitle(m))}" title="查看 JAVLibrary 评论（按点赞排序，已过滤广告/纯链接）">💬 评论</button>
            ${m.javbus_url ? `<a href="${esc(m.javbus_url)}" target="_blank" rel="noreferrer">JavBus ↗</a>` : ''}
          </div>
          ${m.magnet ? `<div class="card-magnet"><button class="r-copy" data-magnet="${esc(m.magnet)}" title="复制磁力链接（wanted refresh 时一并保存，无需再点抓磁力）"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 15-4-4 6.75-6.77a7.59 7.59 0 0 1 11 11L13 22l-4-4 6.39-6.36a2.14 2.14 0 0 0-3-3L6 15"/><path d="m5 8 4 4"/><path d="m12 15 4 4"/></svg>复制</button><button class="r-nas" data-code="${esc(m.code)}" data-magnet="${esc(m.magnet)}" title="直接推送到极空间 NAS（使用 .env 中的 ZSPACE_DOWNLOAD_PATH）"><svg class="ico" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>NAS</button></div>` : ''}
          <div class="card-actions">${refetchBtnHtml(m)}${deleteBtnHtml(m)}</div>
        </div>
      </div>`;
  }

  function render() {
    const grid = $('grid');
    if (!movies.length) {
      const emptyMsg = (month || q || status)
        ? '没有符合当前筛选条件的影片。'
        : '没有影片数据。打开「操作」并选择「手动刷新」。';
      grid.innerHTML = `<div class="empty">${emptyMsg}</div>`;
      refreshCount();
      return;
    }
    grid.innerHTML = movies.map(cardHtml).join('');
    // 分页：显示真实 total（受 month/q 过滤的全集总数），下一页在最后一页禁用
    grid.innerHTML += `
      <div class="pagination">
        <button id="pg-prev" ${page <= 1 ? 'disabled' : ''}>上一页</button>
        <span class="info">第 ${page} / ${pages} 页 · 共 ${total} 部</span>
        <button id="pg-next" ${page >= pages ? 'disabled' : ''}>下一页</button>
      </div>`;
    $('pg-prev')?.addEventListener('click', () => { if (page > 1) { page--; load(); } });
    $('pg-next')?.addEventListener('click', () => { if (page < pages) { page++; load(); } });
    refreshCount();
    applyLocalFilter();
  }

  function applyLocalFilter() {
    const term = q.trim().toLowerCase();
    document.querySelectorAll('.card').forEach((card) => {
      card.classList.toggle('hidden', term !== '' && !card.dataset.search.includes(term));
    });
  }

  // 单卡片 in-place 更新：把 movies 数组里对应 code 的条目替换，
  // 并用 cardHtml(m) 重渲该 .card 节点。不动其它卡片（灯箱打开时不会闪）。
  function renderCardInPlace(code) {
    const m = movies.find((x) => x.code === code);
    if (!m) return false;
    const el = document.querySelector(`.card[data-code="${cssEscape(code)}"]`);
    if (!el) return false;
    const tmp = document.createElement('div');
    tmp.innerHTML = cardHtml(m).trim();
    const fresh = tmp.firstElementChild;
    el.replaceWith(fresh);
    applyLocalFilter();  // 重新过滤（data-search 可能变化了）
    return true;
  }

  function updateLastRefresh(snapshot) {
    const el = $('last-refresh');
    if (!snapshot) {
      el.textContent = '';
      el.classList.remove('has-fresh', 'is-stale', 'is-running');
      return;
    }
    const updated = snapshot.javbus_done + '/' + snapshot.javbus_total;
    const queue = snapshot.queue_length != null ? snapshot.queue_length
                   : Math.max(0, (snapshot.javbus_total|0) - (snapshot.javbus_done|0));
    const phase = snapshot.phase;
    const isRun = snapshot.status === 'running';
    el.classList.toggle('has-fresh', !isRun && phase === 'done');
    el.classList.toggle('is-stale', !isRun && phase === 'error');
    el.classList.toggle('is-running', isRun);
    let label;
    if (isRun) {
      // 抓取中：显示当前车牌 + 进度 + 队列剩余（含当前）
      // 例：🔄 抓 JavBus 详情 · IPZZ-907 · 5/30 · 队列25
      const cur = snapshot.current_code ? ` · ${snapshot.current_code}` : '';
      const qLabel = queue > 0 ? ` · 队列${queue}` : '';
      label = `🔄 ${phaseLabel(phase)}${cur} · ${updated}${qLabel}`;
    } else {
      label = `上次刷新：${phaseLabel(phase)} · +${snapshot.wanted_added} / 更新 ${snapshot.wanted_updated}`;
    }
    el.textContent = label;
  }

  function phaseLabel(phase) {
    return ({
      fetch_wanted: '抓取 Most Wanted',
      merge: '合并本地',
      fetch_javbus: '抓 JavBus 详情',
      save: '保存',
      done: '完成',
      error: '出错',
      idle: '空闲',
    })[phase] || phase;
  }

  /* ---------- 数据加载 ---------- */
  async function load() {
    const request = ++listRequest;
    const grid = $('grid');
    listLoading = true;
    grid.setAttribute('aria-busy', 'true');
    refreshCount();
    updateUrl();
    const qs = new URLSearchParams({ page, size });
    if (month) qs.set('month', month);
    if (status) qs.set('status', status);
    if (q) qs.set('q', q);  // 搜索关键字由服务端过滤（搜全部 129 部，不止当前页 60 部）
    // wanted 列表 + NAS 下载代码集 并行拉（NAS 端走 30s 服务端缓存，快）
    const moviesPromise = (async () => {
      try {
        return await fetchJson(`/api/wanted?${qs}`);
      } catch (e) {
        throw e;
      }
    })();
    const nasPromise = loadNasCodes().catch(() => null);  // NAS 失败不阻塞列表渲染
    try {
      const data = await moviesPromise;
      if (request !== listRequest) return;
      if (!data || !Array.isArray(data.items)) throw new Error('列表响应格式异常');
      listLoading = false;
      grid.removeAttribute('aria-busy');
      movies = data.items || [];
      months = data.months || [];
      missingCount = data.missing_in_remote_count || 0;
      total = data.total || 0;
      pages = Math.max(1, Math.ceil(total / size));
      // NAS 来源状态：unavailable → 常驻提示条（可关闭，每次 load 重新判定）
      updateNasNotice(data.nas_status);
      monthPicker.render();
      renderStatusFilter();
      updateStatusCounts(data.status_counts);
      render();
    } catch (e) {
      if (request !== listRequest) return;
      listLoading = false;
      grid.removeAttribute('aria-busy');
      movies = [];
      grid.innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`;
      refreshCount();
    }
    await nasPromise;  // 等 NAS 拉完 → nasBadgeHtml() 才有数据
    // NAS codes 是异步的（虽然和 movies 并行），重新渲一次让徽章出现
    if (request === listRequest && movies.length && nasConfigured) {
      // 只重渲有 NAS 徽章的卡片（避免无谓的全表重绘）
      document.querySelectorAll('.card').forEach((el) => {
        const code = (el.dataset.code || '').toUpperCase();
        if (nasDownloading.has(code) || nasCompleted.has(code)) {
          const m = movies.find((x) => (x.code || '').toUpperCase() === code);
          if (m) {
            const tmp = document.createElement('div');
            tmp.innerHTML = cardHtml(m).trim();
            el.replaceWith(tmp.firstElementChild);
          }
        }
      });
    }
  }

  // 拉 NAS 下载代码集（downloading + completed）。
  // 后端 30s 缓存，不会频繁摸 NAS。失败时静默降级（nasConfigured=false → 不画徽章）。
  async function loadNasCodes() {
    try {
      const data = await fetchJson('/api/zspace/codes');
      nasConfigured = !!data.configured;
      nasDownloading = new Set((data.downloading || []).map((c) => c.toUpperCase()));
      nasCompleted = new Set((data.completed || []).map((c) => c.toUpperCase()));
      // unknown_status_codes：NAS 上能识别但状态字段缺失/无法判断的车
      // （跨设备任务：手机 app 提交但当前 device_id 看不见；submit 时会被
      //  NAS 业务码 N201000 拒收）
      nasUnknownStatus = new Set((data.unknown_status_codes || []).map((c) => c.toUpperCase()));
    } catch {
      nasConfigured = false;
      nasDownloading = new Set();
      nasCompleted = new Set();
      nasUnknownStatus = new Set();
    }
  }

  // NAS 状态提示条：/api/wanted 的 nas_status（ok | unavailable | not_configured）。
  // unavailable = 拉取 NAS 任务列表失败，「下载中 / 已下载」标记可能不准。
  // 用户关闭只对本次有效，下次 load() 重新判定。
  function updateNasNotice(nasStatus) {
    const el = $('nas-notice');
    if (!el) return;
    el.hidden = nasStatus !== 'unavailable';
  }

  // 只刷新月份桶摘要（不动 grid）。
  // 用于：单车抓取后该卡片的 _bucket 跨桶迁移（比如 unknown → 2026-08），
  // 这时 month chip 上的 count 数字不准，需要重算但不重渲 grid。
  async function loadMonthsOnly() {
    try {
      const data = await fetchJson('/api/wanted/months');
      months = data.months || [];
      missingCount = data.missing_in_remote_count || missingCount;
      monthPicker.render();
    } catch (e) {
      // 静默失败：不阻塞用户操作
      console.warn('loadMonthsOnly failed:', e);
    }
  }

  // 只刷新状态 chips 的 count（不动 grid）。
  // 用于：单车 JavBus 重抓成功后，status 可能从 none → (still none，看是否有 NAS 标记)
  // 或 organize 成功后从 downloaded → organized。轻量拉 size=1 主列表复用 status_counts。
  async function loadStatusCountsOnly() {
    try {
      // 复用主列表的 status_counts（全局字段，不受 filter 影响）
      const data = await fetchJson('/api/wanted?size=1');
      if (!data) return;
      updateStatusCounts(data.status_counts);
    } catch {
      // 静默失败
    }
  }

  /* ---------- 手动刷新 ---------- */
  // 榜单刷新轮询：独立于磁力任务轮询（jobPoller）的观察器。
  // 单次失败不放弃（1s 后重试），连续失败 ≥10 次才停止并把「手动刷新」复位。
  const refreshPoller = createPoller({
    intervalMs: 1500,
    retryDelayMs: 1000,
    maxFailures: 10,
    fetchSnap: () => fetchJson('/api/wanted/refresh-status'),
    onUpdate: (snap) => {
      if (!snap || snap.status === 'idle') {
        $('btn-refresh').disabled = false;
        load();
        return false;
      }
      updateLastRefresh(snap);
      if (snap.status !== 'running') {
        $('btn-refresh').disabled = false;
        toast(
          snap.phase === 'error'
            ? '刷新失败：' + (snap.error || '未知错误')
            : `刷新完成：+${snap.wanted_added} 新增 / 更新 ${snap.wanted_updated} / JavBus ${snap.javbus_done} (${snap.javbus_failed} 失败)`
        );
        load();
        return false;
      }
      return true;
    },
    // 连续失败：不要静默，告诉用户状态未知、正在重连（下次成功会覆盖文案）
    onReconnect: () => {
      const el = $('last-refresh');
      el.textContent = '状态未知，重连中…';
      el.classList.remove('has-fresh', 'is-running');
      el.classList.add('is-stale');
    },
    onError: (err) => {
      $('btn-refresh').disabled = false;
      const el = $('last-refresh');
      el.textContent = '状态未知（已停止重连），请刷新页面或重新「手动刷新」';
      el.classList.remove('has-fresh', 'is-running');
      el.classList.add('is-stale');
      toast('获取刷新状态失败：' + err.message);
    },
  });

  async function startRefresh() {
    $('btn-refresh').disabled = true;
    $('last-refresh').textContent = '正在触发…';
    try {
      const data = await postJson('/api/wanted/refresh');
      if (data && data.is_already_running) {
        toast('已有刷新任务在跑，继续轮询进度');
      } else {
        toast('刷新任务已启动');
      }
      pollRefreshStatus();
    } catch (e) {
      toast('触发刷新失败：' + e.message);
      $('btn-refresh').disabled = false;
      $('last-refresh').textContent = '';
    }
  }
  function pollRefreshStatus() {
    // 立即发第一次请求；已在轮询则忽略（start() 幂等）
    refreshPoller.start();
  }

  /* ---------- 抓取面板（保持兼容）---------- */
  function openPanel() {
    const panel = $('panel');
    panel.inert = false;
    panel.classList.add('open');
    $('btn-scrape').setAttribute('aria-expanded', 'true');
    $('btn-close').focus({ preventScroll: true });
  }
  function closePanel() {
    const panel = $('panel');
    if (!panel.classList.contains('open')) return;
    if (panel.contains(document.activeElement)) {
      const scrapeButton = $('btn-scrape');
      const focusTarget = scrapeButton.disabled
        ? $('btn-all').closest('details').querySelector('summary')
        : scrapeButton;
      focusTarget.focus({ preventScroll: true });
    }
    panel.inert = true;
    panel.classList.remove('open');
    $('btn-scrape').setAttribute('aria-expanded', 'false');
  }

  // 把任务快照画到面板。返回任务是否仍在进行（running / saving）。
  // saving 视为进行中：继续轮询、按钮保持禁用、文案「正在保存结果…」；
  // save_failed=true：任务已结束但结果文件写盘失败 → 醒目提示 + 重试保存，
  // items 里的磁力仍可复制，「发送到 NAS」禁用（结果未落盘，发出去会丢）。
  function renderJob(job) {
    lastItems = job.items || [];
    const total = job.total || lastItems.length;
    const pct = total ? Math.round((job.finished / total) * 100) : 0;
    $('prog-bar').style.width = pct + '%';
    $('prog-count').textContent = `${job.finished} / ${total}`;

    const active = isJobActive(job.status);
    saveFailed = !!job.save_failed;
    const summary = summarizeJob(job, submittedSkipped);
    const skippedNote = summary.local_skip > 0 ? `（已跳过本地 ${summary.local_skip}）` : '';

    if (job.status === 'running') {
      $('prog-label').textContent = job.current ? `正在抓取 ${job.current}…` : '抓取中…';
    } else if (job.status === 'saving') {
      $('prog-label').textContent = '正在保存结果…';
    } else if (job.status === 'error') {
      $('prog-label').textContent = `任务出错：${job.error || '未知错误'}`;
    } else {
      $('prog-label').textContent = `完成：成功 ${job.succeeded} / ${total}${skippedNote}`;
    }

    // 任务结束后常驻一行分类汇总（下一次提交新任务时隐藏）
    const summaryEl = $('job-summary');
    summaryEl.hidden = active;
    if (!active) summaryEl.textContent = formatSummary(summary);

    // 结果保存失败：醒目提示 + 「重试保存」
    const alertEl = $('job-alert');
    alertEl.hidden = !saveFailed;
    if (saveFailed) {
      $('job-alert-text').textContent = `结果保存失败：${job.error || '未知错误'}`;
      $('btn-save-retry').hidden = false;
    }

    $('results').innerHTML = lastItems.map((it) => `
      <div class="result">
        <span class="r-code">${esc(it.code)}</span>
        <span class="chip ${esc(it.status)}">${esc(STATUS_TEXT[it.status] || it.status)}</span>
        <span class="r-magnet" title="${esc(it.magnet || '')}">${esc(it.magnet || it.title || '')}</span>
        ${it.magnet ? `<button class="r-copy" data-magnet="${esc(it.magnet)}">复制</button>` : ''}
      </div>`).join('');

    const log = $('log');
    const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 24;
    log.textContent = (job.logs || []).join('\n');
    if (atBottom) log.scrollTop = log.scrollHeight;

    // 计数与点击提交共用 retryCodes()（failed / no_magnet，不含 local_skip）
    const retry = retryCodes(lastItems);
    $('btn-retry').disabled = active || retry.length === 0;
    $('btn-retry').textContent = retry.length ? `重试失败项 (${retry.length})` : '重试失败项';

    if (job.outputs && job.outputs.json) {
      $('outputs').innerHTML = `已写入：<code>${esc(job.outputs.json)}</code><br>磁力列表：<code>${esc(job.outputs.links)}</code>`;
    }

    if (active !== scrapeInProgress) {
      scrapeInProgress = active;
      refreshCount();
    }
    // Scrape 进行中禁用「📥 发送到NAS」：避免把上一次 job 的 lastItems 误当作新结果提交；
    // save_failed 时也禁用：结果未落盘，发出去的磁力没有留痕
    $('btn-send-zspace').disabled = active || saveFailed || !zspaceStatus || !zspaceStatus.configured;
    return active;
  }

  // 磁力任务轮询：独立于榜单刷新轮询（refreshPoller）。
  // 单次 GET /api/job 失败不放弃（1s 后重试），连续失败 ≥10 次才停止并复位按钮。
  const jobPoller = createPoller({
    intervalMs: 1000,
    retryDelayMs: 1000,
    maxFailures: 10,
    fetchSnap: () => fetchJson(`/api/job/${jobId}`),
    onUpdate: (job) => {
      const active = renderJob(job);
      if (!active) {
        toast(job.status === 'error' ? '抓取任务出错' : `抓取完成，成功 ${job.succeeded} / ${job.total}`);
      }
      return active;
    },
    onError: (err) => {
      scrapeInProgress = false;
      refreshCount();
      toast('获取任务状态失败：' + err.message);
    },
  });
  function watchJob(id) {
    jobId = id; openPanel();
    // 新任务：先停旧观察器（作废在途回调）再启动；立即发第一次请求
    jobPoller.stop();
    jobPoller.start();
  }

  async function startScrape(codes) {
    if (!codes.length || scrapeInProgress) return;
    scrapeInProgress = true;
    refreshCount();
    try {
      const data = await postJson('/api/scrape', { codes });
      if (!data || !data.job_id) {
        // outcome=no_work：全部车牌本地已存在、没有任务。不能启动轮询（没有 id），
        // 不提示「已提交」，必须把 busy 态复位（否则页面卡死在「抓取中…」）。
        scrapeInProgress = false;
        refreshCount();
        toast((data && (data.error || data.detail)) || '全部车牌本地已存在，无需抓取');
        return;
      }
      $('results').innerHTML = ''; $('log').textContent = ''; $('outputs').innerHTML = '';
      $('job-summary').hidden = true;
      $('job-alert').hidden = true;
      saveFailed = false;
      submittedSkipped = Array.isArray(data.skipped) ? data.skipped : [];
      const skipMsg = submittedSkipped.length ? `，跳过本地 ${submittedSkipped.length}` : '';
      toast(`已提交 ${data.total} 个车牌${skipMsg}`);
      watchJob(data.job_id);
    } catch (e) {
      scrapeInProgress = false;
      refreshCount();
      toast('提交失败：' + e.message);
    }
  }

  // 「重试保存」：save_failed 的任务重新写结果文件。200 → {ok, job: 最新快照}，
  // 用返回的 job 重新 renderJob；失败 toast data.detail（api.js 已统一解析）。
  async function retrySave() {
    if (!jobId) return;
    const btn = $('btn-save-retry');
    if (btn.disabled) return;
    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = '⏳ 保存中…';
    try {
      const data = await postJson(`/api/job/${jobId}/save`);
      if (data && data.job) {
        renderJob(data.job);
        toast(data.job.save_failed ? '保存仍未成功' : '结果已重新保存');
      } else {
        toast('重试保存：服务端未返回任务快照');
      }
    } catch (e) {
      toast('重试保存失败：' + e.message);
    } finally {
      btn.disabled = false;
      btn.textContent = orig;
    }
  }
  $('btn-save-retry').addEventListener('click', retrySave);

  /* ---------- 事件 ---------- */
  $('grid').addEventListener('click', (e) => {
    if (e.target.closest('a')) return;
    if (e.target.closest('.local-badge')) return;  // badge自己处理
    // 点击评论按钮 → 弹窗看 JAVLibrary 评论（不触发卡片选中）
    if (handleReviewsClick(e)) return;
    // 点击卡片里的「复制」按钮 → 复制磁力链接，不触发卡片选中
    const copyBtn = e.target.closest('.r-copy');
    if (copyBtn) {
      e.stopPropagation();
      e.preventDefault();
      copyText(copyBtn.dataset.magnet, '已复制磁力链接');
      return;
    }
    // 点击卡片里的「📥 NAS」按钮 → 推送单条磁力到 NAS（不弹路径框，走 .env 配置）
    const nasBtn = e.target.closest('.r-nas');
    if (nasBtn) {
      e.stopPropagation();
      e.preventDefault();
      sendOneToZspace(nasBtn);
      return;
    }
    // 点击「✅ 已下载 · 整理」徽章 → 先预演（dry_run）再确认，确认后才真正整理
    const organizeBtn = e.target.closest('.nas-badge.clickable');
    if (organizeBtn) {
      e.stopPropagation();
      e.preventDefault();
      organizeConfirm.run(organizeBtn.dataset.code || '', organizeBtn);
      return;
    }
    // 点击单部 JavBus 重抓按钮 → 调 /api/wanted/{code}/javbus，成功后刷新当前页
    const refetchBtn = e.target.closest('.refetch-btn');
    if (refetchBtn) {
      e.stopPropagation();
      e.preventDefault();
      refetchOneJavbus(refetchBtn);
      return;
    }
    // 点击单部删除按钮 → window.confirm → 调 /api/wanted/{code}/delete?confirm=true
    const deleteBtn = e.target.closest('.delete-btn');
    if (deleteBtn) {
      e.stopPropagation();
      e.preventDefault();
      deleteOneMovie(deleteBtn);
      return;
    }
    // 点击封面 → 多图灯箱（wanted 页面：cover + 樣品）
    const cover = e.target.closest('.cover');
    if (cover && cover.src && !cover.classList.contains('broken')) {
      e.stopPropagation();
      e.preventDefault();
      const card = cover.closest('.card');
      const code = card?.dataset.code || '';
      const title = card?.dataset.title || card?.querySelector('.name')?.textContent || '';
      // 乐观打开：把卡片上的 cover URL 直接当首图（浏览器大概率已缓存这张图）
      openGalleryLb(code, title, { coverHint: cover.src });
      return;
    }
    const card = e.target.closest('.card');
    if (!card) return;
    const code = card.dataset.code;
    const willSelect = e.target.matches('input[type="checkbox"]')
      ? e.target.checked : !selected.has(code);
    setSelected(code, willSelect); refreshCount();
  });

  // 单部 JavBus 重抓：阻塞同步调用（5-45 秒），完成后 in-place 更新该卡片，
  // 不重渲整个网格 —— 灯箱打开时不会闪到背后卡片。
  // 服务器响应里 data.movie 是更新后的完整条目（成功或失败但已存在）。
  //   - 成功：release_date/bucket/_status 全部刷新；按钮变 "✓ 已抓取" 后消失（如果不再需要）
  //   - 失败：仅 _status 变 failed；按钮短暂显示 ✗ 再回到 ↻
  //   - 异常（response 没 movie 字段）：fallback 到 load() 全表刷新
  //
  // 移动端坑：
  //   - 单次 fetch 可能 30-60s 没响应，浏览器/网络可能 timeout 后静默杀掉；
  //   - 后台标签页会被暂停，恢复后状态可能错位；
  //   - 用户切走再回来时按钮可能仍卡在 "⏳ 抓取…"。
  // 因此：
  //   1) 按钮文字每秒刷新一次显示已等待时间（"⏳ 抓取 30s"）；
  //   2) AbortController 5 分钟硬超时，到时间客户端主动放弃并标记失败；
  //   3) visibilitychange 切回前台时检查所有 running 按钮，超过 90s 的强制标记失败并刷新；
  //   4) pagehide 时 abort 所有 in-flight，避免后台挂着空 fetch。
  const REFETCH_TIMEOUT_MS = 5 * 60 * 1000;   // 5 分钟硬超时
  const REFETCH_STUCK_MS    = 90 * 1000;      // > 90s 仍 running 视为卡住
  const refetchControllers = new Map();        // code -> AbortController（支持取消）

  function resetRefetchBtn(btn, status /* 'failed'|'done'|... */) {
    const code = btn.dataset.code || '';
    refetchControllers.delete(code);
    // 注意：renderCardInPlace 已经把 btn 节点从 DOM 替换掉了，
    // 这里直接操作的 btn 可能已经 detached。需要找到新卡片上的按钮（如果还在）。
    const liveBtn = document.querySelector(`.refetch-btn[data-code="${cssEscape(code)}"]`) || btn;
    liveBtn.disabled = false;
    liveBtn.classList.remove('running', 'done', 'failed');
    delete liveBtn.dataset.startedAt;
    if (status === 'failed') {
      liveBtn.classList.add('failed');
      liveBtn.textContent = '✗';
      setTimeout(() => {
        if (liveBtn.classList.contains('failed')) {
          liveBtn.classList.remove('failed');
          liveBtn.textContent = '↻';
        }
      }, 3000);
    } else {
      liveBtn.textContent = '↻';
    }
  }

  // 启动一个超时监控定时器：到 REFETCH_TIMEOUT_MS 主动 abort + 标记失败。
  // 按钮只显示图标（↻），无文字 —— running 状态由 .refetch-btn.running 的
  // pulse CSS 动画表达。title tooltip 由 refetchBtnHtml 根据状态更新。
  function startRefetchTick(btn, controller, startedAt) {
    const tick = setInterval(() => {
      if (controller.signal.aborted) { clearInterval(tick); return; }
      if (Date.now() - startedAt > REFETCH_TIMEOUT_MS) {
        controller.abort(new Error('timeout'));
      }
    }, 1000);
    controller.signal.addEventListener('abort', () => clearInterval(tick), { once: true });
  }

  async function refetchOneJavbus(btn) {
    const code = btn.dataset.code || '';
    if (!code) return;
    if (btn.disabled) return;  // 已经在跑
    btn.disabled = true;
    btn.classList.remove('done', 'failed');
    btn.classList.add('running');
    const startedAt = Date.now();
    btn.dataset.startedAt = String(startedAt);
    // 保持 ↻ 图标（pulse 动画表达"抓取中"），不显示文字
    btn.textContent = '↻';

    const controller = new AbortController();
    refetchControllers.set(code, controller);
    startRefetchTick(btn, controller, startedAt);

    try {
      const data = await postJson(`/api/wanted/${encodeURIComponent(code)}/javbus`, {}, {
        signal: controller.signal,
      });
      if (data.ok) {
        toast(`${code} → ${data.bucket}（${data.release_date || ''}）`);
        if (data.movie) {
          // 抓取成功 → 本地刚落了 cover + samples，
          // 必须重新读磁盘才能拿到最新的 local_samples 计数（data.movie 没有这个字段）。
          // 不更新的话：卡片 sample-badge 不显示，"↻"按钮也会残留
          // （refetchBtnHtml 判断 !noSamples 才隐藏按钮）。
          // gallery-images 走 NFS thread pool 读盘，单次 < 50ms，不阻塞 UI。
          try {
            const gd = await fetchJson(`/api/wanted/${encodeURIComponent(code)}/gallery-images`);
            if (gd) data.movie.local_samples = (gd.samples || []).length;
          } catch (e) {
            // 拿不到就保持 data.movie.local_samples=0/旧值，至少不影响主流程
            console.warn(`refresh local_samples failed for ${code}:`, e);
          }
          const oldBucket = (movies.find((x) => x.code === code) || {})._bucket;
          const i = movies.findIndex((x) => x.code === code);
          if (i >= 0) movies[i] = data.movie;
          if (oldBucket !== data.movie._bucket) {
            // bucket 跨月迁移 → 更新月份 chip 数 + 重渲该卡片（release_date /
            // sample-badge / refetch-btn 全部依赖新 movies[i] 数据，不重渲就过期）
            await loadMonthsOnly();
            renderCardInPlace(code);
          } else {
            renderCardInPlace(code);
          }
        } else {
          await load();
        }
        // 成功后：按钮瞬时变绿再消失（如果 refetchBtnHtml 返回 ''）。
        // refetchBtnHtml 的判断已通过 renderCardInPlace 反映到新 DOM。
        // 当前 btn 节点已被 replaceWith 替换掉，无需再 reset。
        refetchControllers.delete(code);
      } else {
        toast(`${code} 抓取失败：${data.error || '未知错误'}`, true);
        if (data.movie) {
          // 服务端返回了 entry（已存在的车牌失败 / 创建+失败但保留）→ 更新内存 + 重渲卡片
          const i = movies.findIndex((x) => x.code === code);
          if (i >= 0) movies[i] = data.movie;
          renderCardInPlace(code);
        } else {
          // 服务端没返回 entry（创建+失败且已回滚）→ 卡片本就不该存在，从 DOM 移除
          const i = movies.findIndex((x) => x.code === code);
          if (i >= 0) movies.splice(i, 1);
          const el = document.querySelector(`.card[data-code="${cssEscape(code)}"]`);
          if (el) el.remove();
        }
        resetRefetchBtn(btn, 'failed');
      }
    } catch (e) {
      // abort / 网络失败 / 超时都走这里 —— 卡片内容保持原样，只更新按钮状态
      const isAbort = e && (e.name === 'AbortError' || controller.signal.aborted);
      if (isAbort && e.message && e.message !== 'timeout') {
        // 用户主动切换页面（pagehide）触发的 abort，不算失败
        // 但要把按钮状态收尾，否则下次回来还是 "running"
        btn.classList.remove('running', 'done', 'failed');
        btn.textContent = '↻';
        btn.disabled = false;
        refetchControllers.delete(code);
      } else {
        toast(`${code} ${isAbort ? '抓取超时（>5min）' : '请求失败：' + e.message}`, true);
        resetRefetchBtn(btn, 'failed');
      }
    }
  }

  // 删除 wanted 单部：window.confirm → POST /api/wanted/{carid}/delete?confirm=true
  //
  // 行为：
  //   - 浏览器原生 confirm（桌面 / 移动都支持；简单可靠）
  //   - 提示文案带 carid + title，让用户明确知道删的是哪部
  //   - 成功后服务端返回 data.movie，in-place 更新卡片：状态变"已删除"，
  //     ↻ 按钮消失，🗑️ 删除按钮消失，出现"🗑️ 已删除"徽章
  //   - 失败：toast 错误（folder 没找到也会成功，UI 状态正确反映）
  async function deleteOneMovie(btn) {
    const code = btn.dataset.code || '';
    if (!code) return;
    if (btn.disabled) return;

    // 取 title 给确认框用
    const card = btn.closest('.card');
    const title = card?.querySelector('.name')?.textContent || '';
    const ok = window.confirm(
      `确认删除 ${code} 的本地文件夹？\n\n` +
        `操作：递归删除 <${title || code}> 下所有文件\n` +
        `     + 在 wanted 列表标记为「已删除」\n\n` +
        `⚠ 此操作不可撤销！\n\n` +
        `（NAS 上的原始下载不会被触碰；只是 wanted 库里的副本）`
    );
    if (!ok) return;

    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = '⏳';
    try {
      const data = await postJson(
        `/api/wanted/${encodeURIComponent(code)}/delete?confirm=true`
      ) || {};

      // 成功：服务端返回了完整 entry（带 _status="deleted"）
      if (data.movie) {
        const i = movies.findIndex((x) => x.code === code);
        if (i >= 0) movies[i] = data.movie;
        // 刷新该卡片（status_counts / months 也可能变）
        renderCardInPlace(code);
        await loadStatusCountsOnly();
        await loadMonthsOnly();
        // 提示用户：folder 是否真的删了？没删的话告知磁盘上还有
        if (data.folder_deleted) {
          toast(`🗑️ ${code} 已删除（${data.deleted_at || ''}）`);
        } else {
          toast(
            `${code} 已标记为已删除，但本地文件夹删除失败：` +
              (data.error || '未知错误'),
            true
          );
        }
      } else {
        // 防御：理论上服务端总会返回 movie
        await load();
        toast(`${code} 已标记为已删除`);
      }
    } catch (e) {
      toast(`删除 ${code} 失败：${e.message}`, true);
    } finally {
      // renderCardInPlace 已经把 btn 节点替换掉了；这里用新卡片上的 btn 兜底
      const liveBtn = document.querySelector(
        `.delete-btn[data-code="${cssEscape(code)}"]`
      );
      if (liveBtn) {
        liveBtn.textContent = orig;
        liveBtn.disabled = false;
      }
    }
  }

  // ---------- 移动端防御：切走/切回/卸载 ----------
  // 切走（后台标签/锁屏）：abort 所有 in-flight，避免浏览器静默杀掉后 fetch 永远不返回
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) return;
    // 回到前台：检查是否有按钮卡在 running 超过 90s，是的话强制 abort + 触发 reload 对齐服务端
    let hasStuck = false;
    for (const [code, ctrl] of refetchControllers.entries()) {
      const btn = document.querySelector(`.refetch-btn[data-code="${cssEscape(code)}"]`);
      if (!btn || !btn.classList.contains('running')) {
        refetchControllers.delete(code);
        continue;
      }
      const sinceMs = Date.now() - Number(btn.dataset.startedAt || Date.now());
      if (sinceMs > REFETCH_STUCK_MS) {
        ctrl.abort(new Error('stuck-on-resume'));
        resetRefetchBtn(btn, 'failed');
        hasStuck = true;
      }
    }
    if (hasStuck) load();  // 对齐服务端真实状态
  });

  window.addEventListener('pagehide', () => {
    for (const ctrl of refetchControllers.values()) {
      try { ctrl.abort(new Error('pagehide')); } catch {}
    }
    refetchControllers.clear();
  });

  /* ---------- badge hover → tooltip ---------- */
  $('grid').addEventListener('mouseover', async (e) => {
    const badge = e.target.closest('.local-badge');
    if (!badge) return;
    const code = badge.dataset.code;
    const entry = await fetchLibraryEntry(code);
    if (entry) showTooltip(badge, renderLocalTooltip(entry));
  });
  $('grid').addEventListener('mouseout', (e) => {
    if (e.target.closest('.local-badge')) hideTooltip();
  });

  // 搜索框 debounce：服务端过滤（搜全部 129 部），停止输入 250ms 后再重拉，
// 避免每打一个字就发请求。回车 / clear 立即触发（不等 debounce）。
  let searchDebounce = null;
  $('search').addEventListener('input', (e) => {
    q = e.target.value;
    page = 1;  // 搜索条件变了 → 跳回第一页
    clearTimeout(searchDebounce);
    searchDebounce = setTimeout(() => load(), 250);
  });
  $('search').addEventListener('keydown', (e) => {
    if (e.key === 'Enter') {
      e.preventDefault();
      clearTimeout(searchDebounce);
      page = 1;
      load();
    }
  });
  $('btn-all').addEventListener('click', () => { visibleCards().forEach((c) => setSelected(c.dataset.code, true)); refreshCount(); });
  // 「清本页」只清当前页可见卡片；跨页 / 跨筛选保留的选中不动（用「清全部」）
  $('btn-none').addEventListener('click', () => {
    visibleCards().forEach((c) => setSelected(c.dataset.code, false));
    refreshCount();
  });
  // 「清全部 (N)」：清空跨页集合（N 为当前 selected.size，refreshCount 动态更新；N=0 禁用）
  $('btn-none-all').addEventListener('click', () => {
    selected.clear();
    document.querySelectorAll('.card').forEach((c) => {
      c.classList.remove('selected');
      const input = c.querySelector('input');
      if (input) input.checked = false;
    });
    refreshCount();
  });
  $('btn-invert').addEventListener('click', () => { visibleCards().forEach((c) => setSelected(c.dataset.code, !selected.has(c.dataset.code))); refreshCount(); });
  $('btn-export').addEventListener('click', () => {
    const codes = selectedOnPage();
    if (!codes.length) return;
    download('selected_codes.txt', codes.join('\n') + '\n');
    toast(`已导出 ${codes.length} 个车牌`);
  });
  $('btn-scrape').addEventListener('click', () => {
    startScrape(selectedOnPage());
  });
  $('btn-retry').addEventListener('click', () => {
    const codes = lastItems
      .filter((it) => it.status !== 'ok' && it.status !== 'local_skip')
      .map((it) => it.code);
    startScrape(codes);
  });
  $('btn-copy-all').addEventListener('click', () => {
    const links = lastItems.filter((it) => it.magnet).map((it) => it.magnet);
    if (!links.length) return toast('暂无磁力链接');
    copyText(links.join('\n'), `已复制 ${links.length} 条磁力链接`);
  });

  /* ---------- 极空间 NAS 集成 ----------
   * 拉取 /api/zspace/status 决定按钮是否启用；点击后弹路径输入（默认 = status.default_download_path），
   * POST lastItems 里的 magnet 到 /api/zspace/submit，结果以 toast + 控制台 warn 给出。 */
  let zspaceStatus = null;
  async function loadZspaceStatus() {
    try {
      zspaceStatus = await fetchJson('/api/zspace/status');
    } catch {
      zspaceStatus = { configured: false };
    }
    if (!zspaceStatus) zspaceStatus = { configured: false };
    const btn = $('btn-send-zspace');
    btn.disabled = !zspaceStatus.configured;
    btn.title = zspaceStatus.configured
      ? `发送到极空间 ${zspaceStatus.host || ''}（默认 ${zspaceStatus.default_download_path}）`
      : '极空间未配置（.env 需 ZSPACE_ENABLED + ZSPACE_HOST/USER/PASSWORD）';
    // 同步禁用卡片里的「📥 NAS」按钮
    document.querySelectorAll('.r-nas').forEach((b) => {
      b.disabled = !zspaceStatus.configured;
      if (!zspaceStatus.configured) {
        b.title = '极空间未配置（.env 需 ZSPACE_ENABLED + ZSPACE_HOST/USER/PASSWORD）';
      }
    });
  }
  // 单卡片 NAS 推送：直接调 /api/zspace/submit（items 长度=1），不弹路径框，
  // 路径走 zspaceStatus.default_download_path。按钮状态：sending 时禁用 + 改文案，
  // 完成后短暂变 ✓/✗ 再恢复。
  async function sendOneToZspace(btn) {
    if (!zspaceStatus || !zspaceStatus.configured) return toast('极空间未配置');
    const code = btn.dataset.code || '';
    const magnet = btn.dataset.magnet || '';
    if (!magnet) return toast('该卡片没有磁力链接');
    if (btn.disabled) return;

    const path = (zspaceStatus.default_download_path || '').trim();
    if (!path) return toast('ZSPACE_DOWNLOAD_PATH 未配置（请在 .env 设置）');

    btn.disabled = true;
    const orig = btn.textContent;
    btn.textContent = '📥 推送中…';
    try {
      const data = await postJson('/api/zspace/submit', {
        items: [{ code, magnet }],
        download_path: path,
      });
      const results = (data && data.results) || [];
      const r = results[0] || {};
      if (r.ok) {
        btn.textContent = '✓ 已推送';
        btn.classList.add('r-nas-ok');
        toast(`${code} 已推送到 NAS`);
        // 把 code 加入"已在 NAS"软记忆（即使下次拉 NAS codes 不见它，也能显示徽章）
        nasSeenLocal.set(code, { ts: Date.now(), source: 'submit' });
        setTimeout(() => {
          btn.textContent = orig;
          btn.classList.remove('r-nas-ok');
          btn.disabled = false;
        }, 2500);
      } else {
        const sc = r.status_code || '';
        const msg = r.msg || r.error || '未知错误';
        // 极空间业务码 N201000：「任务已添加或是设备其他账号正在下载」
        // 不是错误：磁链已经在 NAS 上有下载任务了（可能其他设备提交的）
        // → 显示 "📡 已在 NAS" + info toast，不报错
        if (sc === 'N201000') {
          btn.textContent = '✓ 已在 NAS';
          btn.classList.add('r-nas-ok');
          toast(`${code} 已在 NAS 下载中（其他设备）`);
          nasSeenLocal.set(code, { ts: Date.now(), source: 'N201000' });
          // 让卡片立刻刷新徽章（显示"📡 在 NAS"），不等 30s 缓存过期
          await refreshSingleCardBadge(code);
          setTimeout(() => {
            btn.textContent = orig;
            btn.classList.remove('r-nas-ok');
            btn.disabled = false;
          }, 2500);
          return;
        }
        // 其他错误：原有 toast
        const code2 = sc ? ` [${sc}]` : '';
        btn.textContent = '✗ 失败';
        btn.classList.add('r-nas-fail');
        toast(`${code} NAS 推送失败${code2}：${msg}`, true);
        setTimeout(() => {
          btn.textContent = orig;
          btn.classList.remove('r-nas-fail');
          btn.disabled = false;
        }, 3000);
      }
    } catch (e) {
      btn.textContent = '✗ 失败';
      btn.classList.add('r-nas-fail');
      toast(`NAS 推送失败：${e.message}`, true);
      setTimeout(() => {
        btn.textContent = orig;
        btn.classList.remove('r-nas-fail');
        btn.disabled = false;
      }, 3000);
    }
  }

  // NAS 提交成功后（N201000 / submit ok），刷新单张卡的徽章显示：
  // 直接重渲该卡片 DOM（用最新 nasSeenLocal / nasUnknownStatus 数据），
  // 不需要重拉整个 /api/zspace/codes 或重新 load()。
  async function refreshSingleCardBadge(code) {
    const card = document.querySelector(`.card[data-code="${cssEscape(code)}"]`);
    if (!card) return;
    // 从 movies 数组里找到当前 entry
    const m = movies.find((x) => x.code === code);
    if (!m) return;
    // 用最新的 nasBadgeHtml 重渲 nas-badge 部分（最小化 DOM 变更）
    const tmp = document.createElement('div');
    tmp.innerHTML = cardHtml(m).trim();
    const fresh = tmp.firstElementChild;
    if (fresh) card.replaceWith(fresh);
    // 重新挂 lightbox 等不需要（replaceWith 保留同名 attr；监听器在 grid 上）
  }

  async function sendToZspace() {
    const items = lastItems
      .filter((it) => it.magnet)
      .map((it) => ({ code: it.code, magnet: it.magnet }));
    if (!items.length) return toast('暂无磁力链接可发送');
    if (!zspaceStatus || !zspaceStatus.configured) return toast('极空间未配置');
    // save_failed：结果文件没写盘，发出去的磁力没有留痕 —— 先「重试保存」
    if (saveFailed) return toast('结果保存失败，请先在任务面板「重试保存」再发送');
    // prompt 在桌面 + 移动浏览器都可用，路径对话框比自定义 overlay 更稳。
    const path = window.prompt(
      `极空间下载目录（/pool/my/data/.../）`,
      zspaceStatus.default_download_path || ''
    );
    if (path === null) return;  // 用户取消
    const download_path = path.trim();
    if (!download_path) return toast('下载目录不能为空');

    const btn = $('btn-send-zspace');
    btn.disabled = true;
    btn.textContent = '📥 发送中…';
    try {
      const data = await postJson('/api/zspace/submit', { items, download_path });
      const failed = ((data && data.results) || []).filter((r) => !r.ok);
      if (failed.length) {
        console.warn('zspace 部分提交失败：', failed);
        // 把 NAS 业务码 + msg 直接显示在 toast（最多 3 条避免截屏塞爆），用户不用开 console 也能定位字段名问题
        const sample = failed.slice(0, 3).map((r) => {
          const code = r.status_code ? ` [${r.status_code}]` : '';
          const msg = r.msg ? `: ${r.msg}` : (r.error ? `: ${r.error}` : '');
          return `${r.code}${code}${msg}`;
        }).join('；');
        const more = failed.length > 3 ? `；…还有 ${failed.length - 3} 条` : '';
        toast(`提交 ${data.total} 条，成功 ${data.ok_count}，失败 ${failed.length}：${sample}${more}`, true);
      } else {
        toast(`已提交 ${(data && data.total) || items.length} 条磁力到 ${(data && data.download_path) || download_path}`);
      }
    } catch (e) {
      toast('发送失败：' + e.message, true);
    } finally {
      btn.textContent = '📥 发送到NAS';
      btn.disabled = scrapeInProgress || saveFailed || !zspaceStatus || !zspaceStatus.configured;
    }
  }
  $('btn-send-zspace').addEventListener('click', sendToZspace);

  // 单卡片「整理」：把 wanted 元数据 + NAS 视频搬到本地库。
  // 流程（预演 → 确认 → 执行）在 organize-confirm.js；这里只负责解释结果并更新卡片：
  //   - already_organized：toast，并把本地状态对齐（卡片显示「已整理」）
  //   - ok=false：没搬任何视频（只有其它车牌 / 只有广告或未下完 / 目录读不了），
  //     不能当作整理成功，否则卡片会错误显示「已整理」并隐藏整理入口
  //   - warning：元数据复制了但没找到 NAS 视频 → 部分成功
  //   - 成功：关键：只有真的搬了视频（videos_moved > 0）才标记 local_exists
  // 后端整理成功后会触发 library scanner 更新索引。
  function applyOrganizeOutcome(code, data) {
    const d = data || {};
    if (d.skipped === 'already_organized') {
      toast(`${code} 已整理过（${d.dest_folder ? d.dest_folder.split(/[\\/]/).pop() : ''}）`);
      // 仍然更新一次本地状态，避免卡片显示与实际不符
      const i = movies.findIndex((x) => x.code === code);
      if (i >= 0) movies[i].local_exists = true;
      renderCardInPlace(code);
      loadStatusCountsOnly();
      return;
    }

    if (d.ok === false) {
      toast(`${code} 未整理：${d.warning || d.error || '未找到可用视频'}`, true);
      loadStatusCountsOnly();
      return;
    }

    if (d.warning) {
      const videoNote = (d.videos_moved || 0) > 0 ? `，已移 ${d.videos_moved} 个视频` : '';
      const otherNote = (d.other_codes && d.other_codes.length)
        ? `，下载项里还有其它车牌 ${d.other_codes.join('、')}`
        : '';
      toast(`${code} 部分完成：复制 ${d.files_copied} 个文件${videoNote}${otherNote}（${d.warning}）`);
    } else {
      const parts = [];
      if (d.files_copied > 0) parts.push(`复制 ${d.files_copied} 个文件`);
      if (d.videos_moved > 0) parts.push(`移 ${d.videos_moved} 个视频`);
      if (d.other_codes && d.other_codes.length) {
        parts.push(`其它车牌 ${d.other_codes.join('、')} 未搬`);
      }
      if (d.nas_source_removed) parts.push('清理源文件夹');
      toast(`${code} 整理完成（${parts.join('，') || '0 变更'}）`);
    }

    const i = movies.findIndex((x) => x.code === code);
    if (i >= 0 && Number(d.videos_moved || 0) > 0) movies[i].local_exists = true;
    renderCardInPlace(code);
    // 整理成功 → 该车从「已下载」转到「已整理」，刷新 status chips 的 count
    loadStatusCountsOnly();
  }
  const organizeConfirm = createOrganizeConfirm({ onResult: applyOrganizeOutcome });

  $('btn-refresh').addEventListener('click', startRefresh);

  // 从用户输入里提取所有车牌子串（支持任意分隔符：空格 / 逗号 / 点 /
//   中文逗号 / 换行 / 自带 - _ 等）。
//
// 规则：
//   - 整体大写化
//   - 单正则 ``\b[A-Z]{2,}\s*[-_]?\s*\d{2,}\b`` 全文扫描
//     （``\b`` 处理首尾边界；``\s*`` 让字母 / 数字之间的空格也能匹配）
//   - 至少 2 字母 + 2 数字（避免误匹配 "AB" / "123" 这类无车牌义的段）
//   - 拆分字母/数字边界，统一成 ``AA-123`` 格式
//   - 去重（保留首次出现顺序）
//
// 例：
//   "-START-048 , SSIS-308. TEK-071" → [START-048, SSIS-308, TEK-071]
//   "start-048 ssis308 tek_071"      → [START-048, SSIS-308, TEK-071]
//   "想抓 IPZZ907 / abc-123 / MIX-44" → [IPZZ-907, ABC-123, MIX-44]
//   "ABC 123"                        → [ABC-123]  （空格也能匹配）
//
// ``STRICT_CARID_RE`` 服务端最终把关（``[A-Z]+-[0-9]+``）—— 客户端能
// 提取但服务端 normalize 失败的，调用时会返回 400，弹 toast 告知。
  function extractCarids(input) {
    if (!input) return [];
    const upper = String(input).toUpperCase();
    // 单正则一次扫描：字母段 + 可选空白 + 可选 -/_ + 可选空白 + 数字段。
    // 不用 split 是因为 "-START-048" / "ABC 123" 这类边界会把字母数字
    // 切成两段后丢失语义。\b 处理首尾的 word boundary，让 "12345AB-678"
    // 这种前缀数字 / 后缀字母的边界也能正确停下。
    const re = /\b([A-Z]{2,})\s*[-_]?\s*(\d{2,})\b/g;
    const seen = new Set();
    const out = [];
    let m;
    while ((m = re.exec(upper)) !== null) {
      const code = `${m[1]}-${m[2]}`;
      if (seen.has(code)) continue;
      seen.add(code);
      out.push(code);
    }
    return out;
  }

  async function addCodes(codes) {
    const btn = $('btn-add-code');
    const orig = btn.textContent;
    // 进度同时写到工具栏的 #last-refresh：提交对话框后「操作」菜单已经收起，
    // 只改按钮文字的话，用户看不到抓取正在进行。
    const statusEl = $('last-refresh');
    const progressText = `🔍 抓取中… (${codes.length} 部)`;
    btn.disabled = true;
    btn.textContent = progressText;
    statusEl.textContent = progressText;
    statusEl.classList.add('is-running');

    try {
      const data = await postJson('/api/wanted/batch-add', { codes });
      if (!data || !Array.isArray(data.results)) throw new Error('未收到添加结果');
      const successful = new Set(data.results.filter(item => item.ok).map(item => item.code));
      const pending = codes.filter(code => !successful.has(code));
      const added = codes.length - pending.length;
      // 仅移除服务端确认成功的编号。全部失败时保留输入格式。
      if (added) addCodeInput.value = pending.join('\n');
      if (pending.length) {
        const reason = data.results.find(item => !item.ok && item.error)?.error;
        toast(`成功 ${added}/${codes.length}，${pending.length} 部待重试。重新打开「添加车牌」可重试。${reason || ''}`, true);
      } else {
        toast(`成功添加 ${added} 部影片`);
      }
      if (added) {
        await load();
        await loadMonthsOnly();
        await loadStatusCountsOnly();
      }
    } catch (e) {
      toast(`批量添加失败：${e.message}`, true);
    } finally {
      btn.textContent = orig;
      btn.disabled = false;
      // 文案已被别的状态（如手动刷新）覆盖时不要清掉它。
      if (statusEl.textContent === progressText) {
        statusEl.textContent = '';
        statusEl.classList.remove('is-running');
      }
    }
  }
  const addCodeDialog = $('add-code-dialog');
  const addCodeInput = $('add-code-input');
  const addCodeError = $('add-code-error');
  $('btn-add-code').addEventListener('click', () => {
    addCodeError.hidden = true;
    addCodeInput.removeAttribute('aria-invalid');
    addCodeDialog.showModal();
  });
  $('add-code-cancel').addEventListener('click', () => addCodeDialog.close());
  addCodeDialog.addEventListener('close', () => {
    $('btn-add-code').closest('details').querySelector('summary').focus();
  });
  $('add-code-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const codes = extractCarids(addCodeInput.value);
    if (!codes.length || codes.length > 20) {
      addCodeError.textContent = codes.length
        ? `已识别 ${codes.length} 部，每次最多添加 20 部。`
        : '请输入至少一个有效车牌，例如 ABC-123。';
      addCodeError.hidden = false;
      addCodeInput.setAttribute('aria-invalid', 'true');
      addCodeInput.focus();
      return;
    }
    addCodeDialog.close();
    addCodes(codes);
  });

  $('results').addEventListener('click', (e) => {
    const btn = e.target.closest('.r-copy');
    if (btn) copyText(btn.dataset.magnet, '已复制磁力链接');
  });
  $('btn-close').addEventListener('click', closePanel);
  // Esc 关面板；但有原生 <dialog> 打开时（添加车牌 / 整理预览）Esc 归对话框，不动面板
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (document.querySelector('dialog[open]')) return;
    closePanel();
  });
  $('nas-notice-close')?.addEventListener('click', () => { $('nas-notice').hidden = true; });

  // visibleCards：当前可见（未被本地搜索隐藏）的卡片，供全选/反选用
  function visibleCards() {
    return [...document.querySelectorAll('.card:not(.hidden)')];
  }

  /* ---------- 启动 ---------- */
  loadSelection();
  await load();
  // 拉极空间配置状态（决定「📥 发送到NAS」按钮是否启用）
  await loadZspaceStatus();
  // 启动时轮询一次刷新状态（如果后台正在跑）
  try {
    const s = await fetchJson('/api/wanted/refresh-status');
    if (s && s.status === 'running') {
      updateLastRefresh(s);
      pollRefreshStatus();
      $('btn-refresh').disabled = true;
    }
  } catch { /* 静默 */ }
}

// organize-confirm.js —— 「整理到本地库」的两步交互：预演（dry_run）→ 确认 → 执行。
//
// 交互契约（docs/architecture-ux-review.md 三.1「先把文件操作从徽章移出来」）：
//   1. POST /api/wanted/{code}/organize?dry_run=true 拿计划（不写盘、不移动）
//   2. skipped === 'already_organized' 或 ok === false 且没有 plan → 不弹窗，
//      直接 onResult(code, data, 'preview')（调用方沿用「已整理过 / 未整理」的 toast）
//   3. 否则 <dialog id="organize-confirm">（index.html）展示：
//        标题「预览整理 · <code>」；预计移动 N 个正片到 <dest_folder 末两级>、
//        复制 N 个资料文件；warning（若有，醒目）；other_codes 提示；
//        plan 列表（可滚动 <ol>，最多前 30 条，多余显示「…还有 N 条」）
//      按钮：取消（打开时聚焦；Esc = 取消）/ 确认整理
//   4. 确认 → POST（不带 dry_run）→ onResult(code, data, 'applied')
//   5. 关闭后焦点回到触发按钮（卡片被重渲时退回该卡片的复选框）
//
// 触发按钮（卡片上的 .nas-badge.clickable）在请求期间 disabled 并显示
// 「⏳ 预览中…」/「⏳ 整理中…」；失败 / 取消恢复原文。
// 执行阶段（已发真实请求）不允许 Esc 关闭：服务端无法取消，关掉只会让用户
// 看不到结果；按钮此时全部 disabled，请求返回后自动关闭。

import { $, esc, toast, cssEscape } from './utils.js';
import { postJson } from './api.js';

const PLAN_PREVIEW_LIMIT = 30;

/** 目标目录只展示末两级（完整路径放 title），避免对话框被长路径撑爆。 */
export function destFolderTail(folder) {
  const parts = String(folder || '').split(/[\\/]+/).filter(Boolean);
  return parts.slice(-2).join('/') || String(folder || '') || '(未知)';
}

/** 对话框正文（纯函数，便于单测）。 */
export function renderOrganizeBody(data) {
  const d = data || {};
  const plan = Array.isArray(d.plan) ? d.plan : [];
  const shown = plan.slice(0, PLAN_PREVIEW_LIMIT);
  const more = plan.length - shown.length;
  const videos = Number(d.videos_moved) || 0;
  const files = Number(d.files_copied) || 0;
  const others = Array.isArray(d.other_codes) ? d.other_codes.filter(Boolean) : [];
  return `
    <p class="organize-lead">预计移动 <b>${videos}</b> 个正片到
      <code title="${esc(d.dest_folder || '')}">${esc(destFolderTail(d.dest_folder))}</code>，
      复制 <b>${files}</b> 个资料文件。</p>
    ${d.warning ? `<p class="organize-warn" role="alert">⚠ ${esc(d.warning)}</p>` : ''}
    ${others.length ? `<p class="organize-note">下载项里还有其它车牌 ${esc(others.join('、'))}，将保留在下载目录、不会被搬动。</p>` : ''}
    ${plan.length ? `<ol class="organize-plan" aria-label="整理计划">${shown.map((p) => `<li>${esc(p)}</li>`).join('')}</ol>` : ''}
    ${more > 0 ? `<p class="organize-more">…还有 ${more} 条</p>` : ''}`;
}

/** 判断预演结果是否需要弹确认框。 */
export function needsConfirm(data) {
  if (!data) return false;
  if (data.skipped === 'already_organized') return false;
  const plan = Array.isArray(data.plan) ? data.plan : [];
  if (data.ok === false && plan.length === 0) return false;
  return true;
}

/**
 * 绑定 #organize-confirm，返回 { run(code, trigger) }。
 *
 * @param {(code: string, data: object, phase: 'preview'|'applied') => void} onResult
 *   preview：预演结果无需确认时（已整理过 / 无计划）回调；
 *   applied：用户确认并执行完成后回调（ok=false、warning、成功分支都由调用方处理）。
 */
export function createOrganizeConfirm({ onResult }) {
  const dialog = $('organize-confirm');
  const titleEl = $('organize-title');
  const bodyEl = $('organize-body');
  const cancelBtn = $('organize-cancel');
  const okBtn = $('organize-ok');
  let resolveDecision = null;   // 等待用户决定的 Promise resolver
  let triggerEl = null;         // 本次触发的按钮（焦点恢复用）
  let triggerCode = '';
  let triggerOrigText = '';     // 触发按钮的原文案（关闭时恢复）
  let busy = false;             // 执行阶段（真实请求在途）

  function setDialogBusy(flag) {
    busy = flag;
    okBtn.disabled = flag;
    cancelBtn.disabled = flag;
    okBtn.textContent = flag ? '⏳ 整理中…' : '确认整理';
  }

  function liveTrigger() {
    return triggerEl && triggerEl.isConnected ? triggerEl : null;
  }

  function setTriggerBusy(flag, text) {
    const btn = liveTrigger();
    if (!btn) return;
    btn.disabled = flag;
    if (text != null) btn.textContent = text;
  }

  function restoreFocus() {
    const el = triggerEl;
    triggerEl = null;
    let target = el && el.isConnected ? el : null;
    if (target) {
      // 触发按钮在对话框打开期间是 disabled 的；disabled 元素无法获得焦点，
      // 必须先恢复可用再 focus（浏览器自己的焦点还原也会因为 disabled 落空）。
      target.disabled = false;
      target.textContent = triggerOrigText;
    }
    if (!target && triggerCode) {
      // 卡片已被 in-place 重渲（整理成功后徽章消失）→ 退回该卡片的复选框，焦点不丢
      target = document.querySelector(
        `.card[data-code="${cssEscape(triggerCode)}"] input[type="checkbox"]`
      );
    }
    if (target && typeof target.focus === 'function') {
      try { target.focus({ preventScroll: true }); } catch { /* 元素已移除则忽略 */ }
    }
  }

  cancelBtn.addEventListener('click', () => { if (!busy) dialog.close('cancel'); });
  okBtn.addEventListener('click', () => {
    if (busy) return;
    const resolve = resolveDecision;
    resolveDecision = null;
    if (resolve) resolve('ok');
  });
  // Esc：预览阶段 = 取消；执行阶段服务端无法取消，拦住让用户看到结果
  dialog.addEventListener('cancel', (e) => { if (busy) e.preventDefault(); });
  dialog.addEventListener('close', () => {
    const resolve = resolveDecision;
    resolveDecision = null;
    if (resolve) resolve('cancel');
    setDialogBusy(false);
    restoreFocus();
  });

  async function run(code, trigger) {
    if (!code) return;
    triggerEl = trigger || null;
    triggerCode = code;
    const origText = trigger ? trigger.textContent : '';
    triggerOrigText = origText;
    const url = `/api/wanted/${encodeURIComponent(code)}/organize`;
    setTriggerBusy(true, '⏳ 预览中…');
    try {
      let data;
      try {
        data = await postJson(`${url}?dry_run=true`);
      } catch (e) {
        toast(`${code} 预览失败：${e.message}`, true);
        return;
      }
      if (!needsConfirm(data)) {
        onResult(code, data, 'preview');
        return;
      }

      titleEl.textContent = `预览整理 · ${code}`;
      bodyEl.innerHTML = renderOrganizeBody(data);
      setDialogBusy(false);
      setTriggerBusy(true, origText);   // 对话框打开期间保持禁用，但恢复原文
      const decision = await new Promise((resolve) => {
        resolveDecision = resolve;
        dialog.showModal();
        cancelBtn.focus({ preventScroll: true });   // 打开即聚焦「取消」
      });
      if (decision !== 'ok') return;  // close 事件已恢复焦点

      setDialogBusy(true);
      setTriggerBusy(true, '⏳ 整理中…');
      try {
        data = await postJson(url);
      } catch (e) {
        dialog.close('error');
        toast(`${code} 整理失败：${e.message}`, true);
        return;
      }
      onResult(code, data, 'applied');
      dialog.close('ok');
    } finally {
      // 成功分支通常已把卡片重渲（trigger 已脱离文档），此时无需恢复；
      // 取消 / 失败分支要把徽章恢复可点（close 事件已把 triggerEl 清空，故用局部引用）
      if (trigger && trigger.isConnected) {
        trigger.disabled = false;
        trigger.textContent = origText;
      }
      triggerEl = null;
    }
  }

  return { run };
}

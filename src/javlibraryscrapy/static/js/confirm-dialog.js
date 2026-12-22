// confirm-dialog.js —— 原生 <dialog> 两步确认的通用管线（叶子模块）。
//
// organize-confirm.js（整理前预览）和 delete-confirm.js（删除候选）共用。只负责
// 与业务无关的那部分：
//   - 打开 / 关闭、等用户做决定（Promise）；请求在途时锁住两个按钮并拦住 Esc
//   - 触发按钮在请求期间 disabled 并改文案；关闭后恢复可用，并把焦点还回去
//     （触发按钮被 in-place 重渲掉时，退回该卡片的复选框，焦点不丢）
// 业务模块只管：渲染正文（纯函数）、发请求、解释结果。
//
// 触发按钮在对话框打开期间是 disabled 的；disabled 元素无法获得焦点（浏览器自己的
// 焦点还原也会落空），所以 close 事件里先恢复可用与文案，再 focus。

import { cssEscape } from './utils.js';

function cardCheckbox(code) {
  return document.querySelector(
    `.card[data-code="${cssEscape(code)}"] input[type="checkbox"]`
  );
}

/**
 * @param {object} parts
 * @param {HTMLDialogElement} parts.dialog
 * @param {HTMLElement} parts.title       标题元素
 * @param {HTMLElement} parts.body        正文容器（innerHTML 由业务模块渲染）
 * @param {HTMLButtonElement} parts.okButton
 * @param {HTMLButtonElement} parts.cancelButton
 * @param {string} parts.okLabel          空闲时确认按钮的文案
 * @param {(code: string) => Element|null} [parts.fallbackFocus]
 *        触发按钮已不在文档里时，焦点落到哪；默认是该卡片的复选框
 */
export function createConfirmDialog(parts) {
  const { dialog, title, body, okButton, cancelButton, okLabel } = parts;
  const fallbackFocus = parts.fallbackFocus || cardCheckbox;
  let resolveDecision = null;   // 等待用户决定的 Promise resolver
  let triggerEl = null;         // 本次触发的按钮（焦点恢复用）
  let triggerCode = '';
  let armedTrigger = null;      // arm() 时的按钮引用（close 事件会清掉 triggerEl）
  let triggerOrigText = '';     // 触发按钮的原文案（关闭时恢复）
  let busy = false;             // 请求在途：不允许关闭

  /** 请求在途：两个按钮都禁用，确认按钮换成说明文案；Esc 归对话框且被拦住。 */
  function setBusy(flag, label) {
    busy = flag;
    okButton.disabled = flag;
    cancelButton.disabled = flag;
    okButton.textContent = flag ? `⏳ ${label || '处理中'}…` : okLabel;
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
      target.disabled = false;
      target.textContent = triggerOrigText;
    }
    if (!target && triggerCode) {
      // 卡片已被 in-place 重渲（操作成功后触发按钮消失）→ 退回该卡片的复选框
      target = fallbackFocus(triggerCode);
    }
    if (target && typeof target.focus === 'function') {
      try { target.focus({ preventScroll: true }); } catch { /* 元素已移除则忽略 */ }
    }
  }

  cancelButton.addEventListener('click', () => { if (!busy) dialog.close('cancel'); });
  okButton.addEventListener('click', () => {
    if (busy) return;
    const resolve = resolveDecision;
    resolveDecision = null;
    if (resolve) resolve('ok');
  });
  // Esc：等待决定时 = 取消；请求在途时无法取消，拦住让用户看到结果
  dialog.addEventListener('cancel', (e) => { if (busy) e.preventDefault(); });
  dialog.addEventListener('close', () => {
    const resolve = resolveDecision;
    resolveDecision = null;
    if (resolve) resolve('cancel');
    setBusy(false);
    restoreFocus();
  });

  return {
    /** 记下本次的触发按钮：请求期间禁用它，关闭后把焦点还给它。 */
    arm(trigger, code) {
      triggerEl = trigger || null;
      armedTrigger = trigger || null;
      triggerCode = code || '';
      triggerOrigText = trigger ? trigger.textContent : '';
    },
    /** 触发按钮的原文案（对话框打开期间保持禁用，但要显示原文）。 */
    triggerText() {
      return triggerOrigText;
    },
    setTriggerBusy,
    setBusy,
    isBusy() { return busy; },
    /**
     * 渲染并打开对话框，等用户决定；resolve 'ok'（点了确认）或 'cancel'（取消 / Esc /
     * 被关闭）。对话框打开期间触发按钮保持禁用、显示原文。
     */
    open({ heading, html, triggerText = triggerOrigText }) {
      title.textContent = heading;
      body.innerHTML = html;
      setBusy(false);
      setTriggerBusy(true, triggerText);
      return new Promise((resolve) => {
        resolveDecision = resolve;
        dialog.showModal();
        cancelButton.focus({ preventScroll: true });   // 打开即聚焦「取消」
      });
    },
    close(value) {
      if (dialog.open) dialog.close(value);
    },
    /**
     * run() 的 finally 里调用：无论从哪条路径退出，只要触发按钮还在文档里，
     * 就确保它恢复可用与原文（对话框没打开过的路径不会有 close 事件）。
     */
    release() {
      if (armedTrigger && armedTrigger.isConnected) {
        armedTrigger.disabled = false;
        armedTrigger.textContent = triggerOrigText;
      }
      triggerEl = null;
    },
  };
}

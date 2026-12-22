// organize-confirm.js —— 「整理到本地库」的两步交互：预演（dry_run）→ 确认 → 复核 → 执行。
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
//   4. 确认后**先复核**：再预演一次，和用户看到的计划（planSignature）不一致就不执行，
//      把最新计划展示出来要求重新确认（三.1「执行前复核变化；目标变化则要求重新预览」）
//   5. 复核一致 → POST（不带 dry_run）→ onResult(code, data, 'applied')
//   6. 关闭后焦点回到触发按钮（卡片被重渲时退回该卡片的复选框）
//
// 触发按钮（卡片上的 .nas-badge.clickable）在请求期间 disabled 并显示
// 「⏳ 预览中…」/「⏳ 复核中…」/「⏳ 整理中…」；失败 / 取消恢复原文。
// 复核与执行阶段（已发真实请求）不允许 Esc 关闭：服务端无法取消，关掉只会让用户
// 看不到结果；按钮此时全部 disabled，请求返回后自动关闭。
// 对话框本身的打开 / 关闭 / 焦点管理在 confirm-dialog.js。

import { $, esc, toast } from './utils.js';
import { postJson } from './api.js';
import { createConfirmDialog } from './confirm-dialog.js';

const PLAN_PREVIEW_LIMIT = 30;

/** 目标目录只展示末两级（完整路径放 title），避免对话框被长路径撑爆。 */
export function destFolderTail(folder) {
  const parts = String(folder || '').split(/[\\/]+/).filter(Boolean);
  return parts.slice(-2).join('/') || String(folder || '') || '(未知)';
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
 * 计划的「指纹」：执行前复核用它比较「用户看到的计划」和「此刻的计划」。
 * 只含会影响用户决定的字段（目标、数量、保留项、警告、计划清单）。
 */
export function planSignature(data) {
  const d = data || {};
  return JSON.stringify([
    d.dest_folder || '',
    Number(d.videos_moved) || 0,
    Number(d.videos_skipped) || 0,
    Number(d.files_copied) || 0,
    Array.isArray(d.other_codes) ? d.other_codes : [],
    d.warning || '',
    Array.isArray(d.plan) ? d.plan : [],
  ]);
}

/** 对话框正文（纯函数，便于单测）。`changed`：复核发现计划有变化时置顶提示。 */
export function renderOrganizeBody(data, { changed = false } = {}) {
  const d = data || {};
  const plan = Array.isArray(d.plan) ? d.plan : [];
  const shown = plan.slice(0, PLAN_PREVIEW_LIMIT);
  const more = plan.length - shown.length;
  const videos = Number(d.videos_moved) || 0;
  const files = Number(d.files_copied) || 0;
  const others = Array.isArray(d.other_codes) ? d.other_codes.filter(Boolean) : [];
  return `
    ${changed ? '<p class="organize-warn" role="alert">计划有变化，已按最新情况更新，请重新确认。</p>' : ''}
    <p class="organize-lead">预计移动 <b>${videos}</b> 个正片到
      <code title="${esc(d.dest_folder || '')}">${esc(destFolderTail(d.dest_folder))}</code>，
      复制 <b>${files}</b> 个资料文件。</p>
    ${d.warning ? `<p class="organize-warn" role="alert">⚠ ${esc(d.warning)}</p>` : ''}
    ${others.length ? `<p class="organize-note">下载项里还有其它车牌 ${esc(others.join('、'))}，将保留在下载目录、不会被搬动。</p>` : ''}
    ${plan.length ? `<ol class="organize-plan" aria-label="整理计划">${shown.map((p) => `<li>${esc(p)}</li>`).join('')}</ol>` : ''}
    ${more > 0 ? `<p class="organize-more">…还有 ${more} 条</p>` : ''}`;
}

/**
 * 绑定 #organize-confirm，返回 { run(code, trigger) }。
 *
 * @param {(code: string, data: object, phase: 'preview'|'applied') => void} onResult
 *   preview：预演结果无需确认时（已整理过 / 无计划 / 复核时发现已不需要）回调；
 *   applied：复核一致、用户确认并执行完成后回调（ok=false、warning、成功分支都由调用方处理）。
 */
export function createOrganizeConfirm({ onResult }) {
  const ui = createConfirmDialog({
    dialog: $('organize-confirm'),
    title: $('organize-title'),
    body: $('organize-body'),
    okButton: $('organize-ok'),
    cancelButton: $('organize-cancel'),
    okLabel: '确认整理',
  });

  async function run(code, trigger) {
    if (!code) return;
    ui.arm(trigger, code);
    const url = `/api/wanted/${encodeURIComponent(code)}/organize`;

    // 预演与复核共用：发一次 dry_run 请求；失败时 toast 并返回 null
    const dryRun = async (buttonText, noun) => {
      ui.setTriggerBusy(true, buttonText);
      try {
        return await postJson(`${url}?dry_run=true`);
      } catch (e) {
        toast(`${code} ${noun}失败：${e.message}`, true);
        return null;
      }
    };

    try {
      let data = await dryRun('⏳ 预览中…', '预览');
      if (data == null) return;
      if (!needsConfirm(data)) {
        onResult(code, data, 'preview');
        return;
      }

      let changed = false;
      for (;;) {
        // 等用户决定；取消按钮、Esc、被关闭都归到 'cancel'（close 事件已恢复焦点）
        const decision = await ui.open({
          heading: `预览整理 · ${code}`,
          html: renderOrganizeBody(data, { changed }),
        });
        if (decision !== 'ok') return;

        // 执行前复核：再预演一次，和用户看到的计划不一致就不执行
        ui.setBusy(true, '复核中');
        const latest = await dryRun('⏳ 复核中…', '复核');
        if (latest == null) {
          ui.close('error');
          return;
        }
        if (planSignature(latest) === planSignature(data)) {
          data = latest;
          break;
        }
        if (!needsConfirm(latest)) {
          // 比如另一端刚把它整理好了：不再执行，按「无需确认」的预演结果交给调用方。
          // 先 onResult 再 close：卡片重渲后触发按钮没了，焦点会退回卡片复选框。
          onResult(code, latest, 'preview');
          ui.close('changed');
          return;
        }
        data = latest;
        changed = true;
      }

      ui.setBusy(true, '整理中');
      ui.setTriggerBusy(true, '⏳ 整理中…');
      let applied;
      try {
        applied = await postJson(url);
      } catch (e) {
        ui.close('error');
        toast(`${code} 整理失败：${e.message}`, true);
        return;
      }
      onResult(code, applied, 'applied');
      ui.close('ok');
    } finally {
      // 成功分支通常已把卡片重渲（触发按钮已脱离文档），此时无需恢复；
      // 取消 / 失败 / 预览没弹窗的分支要由这里保证触发按钮恢复可点
      ui.release();
    }
  }

  return { run };
}

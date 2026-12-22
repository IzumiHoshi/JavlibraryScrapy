// delete-confirm.js —— 「删除候选」的确认框：只读预演 → （可选）勾选清素材 → 确认 → 执行。
//
// 交互契约（docs/architecture-ux-review.md P0-2 改法；§6③「默认只移出候选，清素材另确认」）：
//   1. GET /api/wanted/{code}/delete-preview 拿「会标记哪条 / 素材目录在哪 / 能不能删」
//   2. <dialog id="delete-confirm">（index.html）展示目标目录与文件数；
//      「同时删除素材目录」默认不勾选；不能删时（歧义 / 含视频 / 未配置根目录）显示原因
//   3. 确认 → POST /api/wanted/{code}/delete?confirm=true（勾选了才带 &remove_assets=true）；
//      服务端提交时还会按此刻的磁盘状态再判一次
//   4. 关闭后焦点回到触发按钮（卡片被重渲时退回该卡片的复选框）
//
// 触发按钮（卡片上的 .delete-btn）在请求期间 disabled 并显示 ⏳；失败 / 取消恢复原文。
// 对话框本身的打开 / 关闭 / 焦点管理在 confirm-dialog.js。

import { $, esc, toast } from './utils.js';
import { fetchJson, postJson } from './api.js';
import { createConfirmDialog } from './confirm-dialog.js';
import { destFolderTail } from './organize-confirm.js';

/** 对话框正文（纯函数，便于单测）。 */
export function renderDeleteBody(data) {
  const d = data || {};
  const name = d.title ? `${d.code} ${d.title}` : (d.code || '');
  const out = [
    `<p class="organize-lead">将把 <b>${esc(name)}</b> 从候选中移出，标记为「已删除」。` +
    'NAS 上的原始下载不受影响。</p>',
  ];
  if (d.already_deleted) {
    out.push('<p class="organize-note">这条记录已经是「已删除」，再确认一次只会更新标记。</p>');
  }
  if (d.can_remove_assets) {
    const count = Number.isFinite(Number(d.file_count)) ? `${Number(d.file_count)} 个文件` : '文件数未知';
    out.push(
      '<label class="organize-option"><input type="checkbox" id="delete-remove-assets">' +
      `同时删除素材目录 <code title="${esc(d.folder || '')}">${esc(destFolderTail(d.folder))}</code>（${count}）</label>`
    );
  } else if (d.reason) {
    out.push(`<p class="organize-note">${esc(d.reason)}</p>`);
  }
  return out.join('');
}

/**
 * 绑定 #delete-confirm，返回 { run(code, trigger) }。
 *
 * @param {(code: string, data: object, opts: {removeAssets: boolean}) => void} onResult
 *   执行完成后回调（成功、标记成功但素材没删成都由调用方解释）。
 */
export function createDeleteConfirm({ onResult }) {
  const ui = createConfirmDialog({
    dialog: $('delete-confirm'),
    title: $('delete-title'),
    body: $('delete-body'),
    okButton: $('delete-ok'),
    cancelButton: $('delete-cancel'),
    okLabel: '确认删除',
  });

  async function run(code, trigger) {
    if (!code) return;
    ui.arm(trigger, code);

    try {
      ui.setTriggerBusy(true, '⏳');
      let preview;
      try {
        preview = await fetchJson(`/api/wanted/${encodeURIComponent(code)}/delete-preview`);
      } catch (e) {
        toast(`${code} 无法获取删除预览：${e.message}`, true);
        return;
      }

      const decision = await ui.open({
        heading: `删除候选 · ${code}`,
        html: renderDeleteBody(preview),
      });
      if (decision !== 'ok') return;

      const removeAssets = $('delete-remove-assets')?.checked === true;
      ui.setBusy(true, '删除中');
      ui.setTriggerBusy(true, '⏳ 删除中…');
      let result;
      try {
        result = await postJson(
          `/api/wanted/${encodeURIComponent(code)}/delete?confirm=true` +
          (removeAssets ? '&remove_assets=true' : '')
        );
      } catch (e) {
        ui.close('error');
        toast(`删除 ${code} 失败：${e.message}`, true);
        return;
      }
      onResult(code, result || {}, { removeAssets });
      ui.close('ok');
    } finally {
      ui.release();
    }
  }

  return { run };
}

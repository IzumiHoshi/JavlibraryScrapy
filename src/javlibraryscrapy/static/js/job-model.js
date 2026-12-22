// job-model.js —— 磁力抓取任务快照（GET /api/job/{id}）的纯函数：无 DOM 依赖。
//
// 快照字段：id, status, error, started_at, total, finished, current, succeeded,
//           items, logs, outputs, save_failed
//   - status: running | saving | done | error（saving 视为进行中，继续轮询）
//   - save_failed: true → 抓取完成但结果文件写盘失败（items 仍可用，可「重试保存」）
//   - items[]: {code, status: pending|ok|no_magnet|failed|local_skip, magnet, cached?}

export const JOB_ACTIVE_STATUS = Object.freeze(['running', 'saving']);

/** 任务是否仍在进行（running / saving 都算）。 */
export function isJobActive(status) {
  return JOB_ACTIVE_STATUS.indexOf(status) !== -1;
}

/**
 * 需要重试的 code 列表 = items 中 status 为 failed 或 no_magnet 的项（不含 local_skip）。
 *
 * 「重试失败项」按钮的计数与点击时实际提交的列表必须共用这一个函数
 * （旧实现计数把 local_skip 算进去、提交时又排除，数字与行为不一致）。
 */
export function retryCodes(items) {
  return (items || [])
    .filter((it) => it && (it.status === 'failed' || it.status === 'no_magnet'))
    .map((it) => it.code);
}

/**
 * 任务结束后的分类汇总：选中 N · 本地跳过 a · 缓存 b · 成功 c · 无磁力 d · 失败 e
 *
 * @param {object} job          任务快照
 * @param {string[]} [submittedSkipped]  POST /api/scrape 响应里的 skipped（本地已存在的车牌）。
 *   新快照把 local_skip 项放进 items；旧快照不放，这时用提交时的清单补齐，
 *   避免汇总里「本地跳过」恒为 0。
 * @returns {{selected:number, local_skip:number, cached:number, ok:number,
 *            no_magnet:number, failed:number, pending:number}}
 */
export function summarizeJob(job, submittedSkipped) {
  const items = (job && Array.isArray(job.items)) ? job.items : [];
  const s = { selected: 0, local_skip: 0, cached: 0, ok: 0, no_magnet: 0, failed: 0, pending: 0 };
  for (const it of items) {
    if (!it) continue;
    if (it.status === 'local_skip') s.local_skip += 1;
    else if (it.status === 'ok') {
      // 来自 wanted 缓存（没跑 JavBus）的项带 cached=true；旧快照没这个字段 → 并入「成功」
      if (it.cached === true) s.cached += 1;
      else s.ok += 1;
    } else if (it.status === 'no_magnet') s.no_magnet += 1;
    else if (it.status === 'failed') s.failed += 1;
    else s.pending += 1;
  }
  // 旧快照兜底：items 里没有 local_skip 项时，用提交时返回的 skipped 清单 /
  // outputs.skipped_count 补上
  let extra = 0;
  if (s.local_skip === 0) {
    if (Array.isArray(submittedSkipped)) extra = submittedSkipped.length;
    else if (job && job.outputs && Number(job.outputs.skipped_count) > 0) {
      extra = Number(job.outputs.skipped_count);
    }
  }
  s.local_skip += extra;
  const total = job && Number(job.total) > 0 ? Number(job.total) : 0;
  s.selected = Math.max(items.length + extra, total);
  return s;
}

/** 汇总文案：`选中 N · 本地跳过 a · 缓存 b · 成功 c · 无磁力 d · 失败 e` */
export function formatSummary(s) {
  return `选中 ${s.selected} · 本地跳过 ${s.local_skip} · 缓存 ${s.cached}`
    + ` · 成功 ${s.ok} · 无磁力 ${s.no_magnet} · 失败 ${s.failed}`;
}

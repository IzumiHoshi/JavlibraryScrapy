// poller.js —— 通用「轮询 + 重试」观察器（榜单刷新 / 磁力抓取任务各建一个独立实例）。
//
// 为什么不用 setInterval：
//   - setInterval 不等上一次请求返回就发下一次，网络慢时会堆请求、乱序；
//   - 两个任务共用同一个 timer 句柄会互相 clearInterval
//     （docs/architecture-ux-review.md P1·R06：后启动者把前一个任务的轮询清掉）。
//
// 这里改成「上一次请求返回后再排下一次」的 setTimeout 自调度循环；
// 每个实例只持有自己的句柄、只清理自己。
//
// 失败策略：单次 fetch 失败不放弃，retryDelayMs 后重试；连续失败达到
// maxFailures 次才停止并回调 onError（页面据此复位按钮 / toast）。
// 成功一次后失败计数归零。
//
// 用法：
//   const p = createPoller({
//     fetchSnap: () => fetchJson('/api/job/' + id),  // 抛错 = 本次失败
//     onUpdate: (snap) => { render(snap); return stillRunning; }, // 返回 false = 任务结束
//     onReconnect: (failures) => showReconnecting(),
//     onError: (err) => resetButtons(),
//     intervalMs: 1000, retryDelayMs: 1000, maxFailures: 10,
//   });
//   p.start();   // 立即发第一次请求；已在跑则忽略
//   p.stop();    // 停止并作废在途请求的回调
//
// 无 DOM 依赖，可在 Node 下单测。

export function createPoller(opts) {
  const {
    fetchSnap,
    onUpdate,
    onReconnect,
    onError,
    intervalMs = 1000,
    retryDelayMs = 1000,
    maxFailures = 10,
  } = opts;
  let timer = null;
  let running = false;
  let failures = 0;
  // 代数：stop()/start() 都会 +1，在途请求返回时若代数不匹配则丢弃结果，
  // 避免「停止后立刻重启」时旧请求的回调把新任务的轮询搅乱（双循环）。
  let generation = 0;

  function clearTimer() {
    if (timer != null) {
      clearTimeout(timer);
      timer = null;
    }
  }

  async function tick(gen) {
    timer = null;
    if (!running || gen !== generation) return;
    let next = intervalMs;
    try {
      const snap = await fetchSnap();
      if (!running || gen !== generation) return;
      failures = 0;
      const keepGoing = onUpdate(snap);
      if (keepGoing === false) {
        stop();
        return;
      }
    } catch (err) {
      if (!running || gen !== generation) return;
      failures += 1;
      if (failures >= maxFailures) {
        stop();
        if (onError) onError(err, failures);
        return;
      }
      if (onReconnect) onReconnect(failures, err);
      next = retryDelayMs;
    }
    if (running && gen === generation) {
      timer = setTimeout(() => tick(gen), next);
    }
  }

  function start() {
    if (running) return;
    running = true;
    failures = 0;
    generation += 1;
    tick(generation);
  }

  function stop() {
    running = false;
    generation += 1;  // 作废在途请求的回调
    clearTimer();
  }

  return {
    start,
    stop,
    get active() { return running; },
  };
}

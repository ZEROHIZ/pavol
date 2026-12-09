/*
 * Pavo2API 队列任务监控与管理页面模块 (window.PavoPages.queue)
 * 核心职责：
 * 1. 展示 4 项队列 KPI（排队待执行、正在执行中、并发槽位上限、累计完成/已取消）；
 * 2. 支持激活 Tab 时每 3 秒自动刷新、手动刷新、取消全部待执行与清理历史记录；
 * 3. 展示任务队列明细与实时进度/心跳数，支持单条取消排队中任务及查看已完成结果。
 */
(function (global) {
  'use strict';

  const {
    request,
    toast,
    formatTime,
    formatDuration,
    escapeHtml,
    copyText,
    openModal,
    confirmDialog,
  } = global.PavoAPI;

  const POLL_INTERVAL_MS = 3000;

  let containerEl = null;
  let pollTimer = null;
  let inFlightFetch = false;

  let state = {
    autoRefresh: true,
    loading: false,
    overview: {
      total_slots: 0,
      active_tasks: 0,
      queued_tasks: 0,
      completed_tasks: 0,
      tasks: [],
    },
  };

  function isSafeMediaUrl(url) {
    if (typeof url !== 'string') return false;
    const trimmed = url.trim();
    return /^https?:\/\//i.test(trimmed) || /^data:(image|video|audio)\//i.test(trimmed);
  }

  function stopPolling() {
    if (pollTimer !== null) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function startPolling() {
    stopPolling();
    if (!containerEl || !state.autoRefresh) return;
    pollTimer = setInterval(() => {
      if (!containerEl || !state.autoRefresh || inFlightFetch) return;
      loadQueue(true);
    }, POLL_INTERVAL_MS);
  }

  async function loadQueue(silent = false) {
    if (!containerEl || inFlightFetch) return;
    inFlightFetch = true;

    if (!silent) {
      state.loading = true;
      renderView();
    }

    try {
      const data = await request('/api/admin/queue');
      if (!containerEl) return;
      state.overview = {
        total_slots: Number(data?.total_slots ?? 0),
        active_tasks: Number(data?.active_tasks ?? 0),
        queued_tasks: Number(data?.queued_tasks ?? 0),
        completed_tasks: Number(data?.completed_tasks ?? 0),
        tasks: Array.isArray(data?.tasks) ? data.tasks : [],
      };
    } catch (err) {
      if (err && err.status === 401) return;
      if (!silent) {
        toast(err.message || '加载队列数据失败', 'error');
      }
    } finally {
      inFlightFetch = false;
      if (containerEl) {
        state.loading = false;
        renderView();
      }
    }
  }

  function getStatusBadge(status) {
    switch (status) {
      case 'queued':
        return '<span class="badge badge-orange">排队中</span>';
      case 'running':
        return '<span class="badge badge-blue">执行中</span>';
      case 'completed':
        return '<span class="badge badge-green">已完成</span>';
      case 'failed':
        return '<span class="badge badge-red">失败</span>';
      case 'cancelled':
        return '<span class="badge badge-gray">已取消</span>';
      default:
        return `<span class="badge badge-gray">${escapeHtml(status || '-')}</span>`;
    }
  }

  function getStageLabel(stage) {
    const map = {
      queued: '等待槽位',
      uploading: '上传参考媒体',
      creating_conversation: '创建会话',
      generating: '上游生成中',
      finalizing: '整理结果',
      retrying: '故障切换重试',
      cooldown_wait: '等待上游队列冷却',
      completed: '已完成',
      failed: '执行失败',
      cancelled: '已取消',
    };
    return map[stage] || stage || '-';
  }

  function getOpBadge(opType) {
    if (opType === 'video' || opType === 'omni_to_video' || opType === 'frames_to_video') {
      return '<span class="badge badge-purple">视频</span>';
    }
    return '<span class="badge badge-blue">图片</span>';
  }

  function renderKpis() {
    const ov = state.overview;
    const tasks = ov.tasks || [];
    const completedCount = tasks.filter((t) => t.status === 'completed').length;
    const cancelledCount = tasks.filter((t) => t.status === 'cancelled').length;
    const failedCount = tasks.filter((t) => t.status === 'failed').length;

    return `
      <div class="kpi-grid kpi-grid-4">
        <div class="kpi-card">
          <div class="kpi-label">排队待执行</div>
          <div class="kpi-value text-orange">${ov.queued_tasks}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">正在执行中</div>
          <div class="kpi-value text-blue">${ov.active_tasks}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">并发槽位上限</div>
          <div class="kpi-value">
            <span>${ov.total_slots}</span>
            <span class="kpi-sub">活跃账号汇总</span>
          </div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">累计完成 / 已取消</div>
          <div class="kpi-value text-green">
            <span>${completedCount}</span>
            <span class="kpi-sub">/ ${cancelledCount}${failedCount > 0 ? ` · 失败 ${failedCount}` : ''}</span>
          </div>
        </div>
      </div>
    `;
  }

  function openTaskResultModal(task) {
    const res = task.result || {};
    const videoUrls = Array.isArray(res.video_urls) ? res.video_urls.filter(isSafeMediaUrl) : [];
    const imageUrls = Array.isArray(res.image_urls) ? res.image_urls.filter(isSafeMediaUrl) : [];
    const fallbackUrls = Array.isArray(res.urls) ? res.urls.filter(isSafeMediaUrl) : [];

    const videos = videoUrls.length
      ? videoUrls
      : task.operation_type === 'video'
        ? fallbackUrls
        : [];
    const images = imageUrls.length
      ? imageUrls
      : task.operation_type !== 'video'
        ? fallbackUrls
        : [];

    const mediaBlocks = [
      ...videos.map(
        (u, idx) => `
          <div class="media-preview-box" style="margin-bottom: 12px;">
            <video controls src="${escapeHtml(u)}"></video>
            <div class="btn-group">
              <button type="button" class="btn btn-secondary btn-xs" data-copy-url="${escapeHtml(u)}">复制视频链接 #${idx + 1}</button>
              <a class="btn btn-secondary btn-xs" href="${escapeHtml(u)}" target="_blank" rel="noopener noreferrer">新窗口打开</a>
            </div>
          </div>
        `
      ),
      ...images.map(
        (u, idx) => `
          <div class="media-preview-box" style="margin-bottom: 12px;">
            <img src="${escapeHtml(u)}" alt="生成图片 ${idx + 1}" />
            <div class="btn-group">
              <button type="button" class="btn btn-secondary btn-xs" data-copy-url="${escapeHtml(u)}">复制图片链接 #${idx + 1}</button>
              <a class="btn btn-secondary btn-xs" href="${escapeHtml(u)}" target="_blank" rel="noopener noreferrer">新窗口打开</a>
            </div>
          </div>
        `
      ),
    ].join('');

    const jsonText = JSON.stringify(task, null, 2);
    const errBox = task.error
      ? `<div class="alert-box alert-error-box"><strong>错误信息：</strong>${escapeHtml(task.error)}</div>`
      : '';

    openModal({
      title: `任务结果 (${task.task_id})`,
      size: 'lg',
      bodyHtml: `
        ${errBox}
        <div class="detail-grid">
          <div class="detail-item">
            <div class="detail-label">状态 / 阶段</div>
            <div class="detail-value">${getStatusBadge(task.status)} <span class="text-muted" style="margin-left: 6px;">${escapeHtml(getStageLabel(task.stage))}</span></div>
          </div>
          <div class="detail-item">
            <div class="detail-label">分配账号 / 心跳</div>
            <div class="detail-value">${escapeHtml(task.account_name || '-')} <span class="text-muted mono">(心跳 ${task.heartbeats ?? 0})</span></div>
          </div>
          <div class="detail-item">
            <div class="detail-label">耗时</div>
            <div class="detail-value mono">${escapeHtml(formatDuration(task.elapsed_seconds))} (${Number(task.elapsed_seconds || 0).toFixed(2)}s)</div>
          </div>
          <div class="detail-item">
            <div class="detail-label">会话 ID</div>
            <div class="detail-value mono">${escapeHtml(task.conversation_id || '-')}</div>
          </div>
        </div>
        ${mediaBlocks}
        <div class="code-block">
          <div class="code-header">
            <span class="cell-primary" style="font-size: 12.5px;">任务详情 (JSON)</span>
            <button type="button" class="btn btn-secondary btn-xs" id="queue-copy-json">复制 JSON</button>
          </div>
          <pre class="code-pre">${escapeHtml(jsonText)}</pre>
        </div>
      `,
      footerHtml: `<button type="button" class="btn btn-secondary btn-sm" id="queue-modal-close">关闭</button>`,
      onMount(modal) {
        modal.querySelector('#queue-modal-close')?.addEventListener('click', () => global.PavoAPI.closeModal());
        modal.querySelector('#queue-copy-json')?.addEventListener('click', () => copyText(jsonText, '已复制任务 JSON'));
        modal.querySelectorAll('[data-copy-url]').forEach((btn) => {
          btn.addEventListener('click', () => copyText(btn.getAttribute('data-copy-url') || '', '已复制结果链接'));
        });
      },
    });
  }

  async function handleCancelTask(taskId) {
    try {
      const res = await request(`/api/admin/queue/${encodeURIComponent(taskId)}/cancel`, {
        method: 'POST',
      });
      toast(res?.message || '任务已取消', 'success');
      await loadQueue(true);
    } catch (err) {
      if (err && err.status === 401) return;
      toast(err.message || '取消任务失败', 'error');
    }
  }

  async function handleCancelAll() {
    const ok = await confirmDialog({
      title: '取消全部待执行任务',
      message: '确定要取消当前所有处于排队状态的任务吗？正在执行中的任务不受影响。',
      confirmText: '确认取消全部',
      danger: true,
    });
    if (!ok) return;

    try {
      const res = await request('/api/admin/queue/cancel-all', { method: 'POST' });
      toast(res?.message || '已取消全部排队任务', 'success');
      await loadQueue(true);
    } catch (err) {
      if (err && err.status === 401) return;
      toast(err.message || '取消全部失败', 'error');
    }
  }

  async function handleClearHistory() {
    const ok = await confirmDialog({
      title: '清理历史队列记录',
      message: '确定要清理内存中已结束（已完成 / 失败 / 已取消）的任务记录吗？请求日志表中的持久化记录不会被删除。',
      confirmText: '确认清理',
      danger: false,
    });
    if (!ok) return;

    try {
      const res = await request('/api/admin/queue/clear-history', { method: 'POST' });
      toast(res?.message || '历史记录已清理', 'success');
      await loadQueue(true);
    } catch (err) {
      if (err && err.status === 401) return;
      toast(err.message || '清理历史记录失败', 'error');
    }
  }

  function renderRows() {
    const tasks = state.overview.tasks || [];
    if (!tasks.length) {
      return `
        <tr>
          <td colspan="8">
            <div class="empty-state">
              <div class="empty-state-title">队列当前为空</div>
              <div class="empty-state-desc">当有生图或视频任务排队/执行时，将在此实时显示进度与心跳状态。</div>
            </div>
          </td>
        </tr>
      `;
    }

    return tasks
      .map((t) => {
        const progress = Math.max(0, Math.min(100, Number(t.progress ?? 0)));
        const stageText = getStageLabel(t.stage);
        const failovers = Number(t.token_failovers || 0);
        const retries = Number(t.retries || 0);
        const retryMeta =
          retries > 0 || failovers > 0
            ? ` · 重试 ${retries}${failovers > 0 ? `/切换 ${failovers}` : ''}`
            : '';

        let actionHtml = '<span class="text-faint">-</span>';
        if (t.status === 'queued' || t.status === 'running') {
          actionHtml = `<button type="button" class="btn btn-danger btn-xs" data-action="cancel" data-id="${escapeHtml(t.task_id)}">取消</button>`;
        } else if (t.status === 'completed') {
          actionHtml = `<button type="button" class="btn btn-secondary btn-xs" data-action="result" data-id="${escapeHtml(t.task_id)}">查看结果</button>`;
        } else if (t.status === 'failed' || t.status === 'cancelled') {
          actionHtml = `<button type="button" class="btn btn-secondary btn-xs" data-action="result" data-id="${escapeHtml(t.task_id)}">详情</button>`;
        }

        return `
          <tr data-task-id="${escapeHtml(t.task_id)}">
            <td>${getStatusBadge(t.status)}</td>
            <td>
              <div style="display: flex; align-items: center; gap: 6px;">
                ${getOpBadge(t.operation_type)}
                <span class="mono" style="font-size: 12px;">${escapeHtml(t.model || '-')}</span>
              </div>
              <div class="cell-sub mono">${escapeHtml(t.task_id)}</div>
            </td>
            <td>
              <div class="truncate" title="${escapeHtml(t.prompt || '')}">${escapeHtml(t.prompt || '(无文本提示词)')}</div>
            </td>
            <td style="min-width: 170px;">
              <div style="display: flex; align-items: center; justify-content: space-between; font-size: 12px; margin-bottom: 4px;">
                <span>${escapeHtml(stageText)}</span>
                <span class="mono">${progress}%</span>
              </div>
              <div class="progress-bar">
                <div class="progress-fill" style="width: ${progress}%;"></div>
              </div>
              <div class="cell-sub mono">心跳 ${t.heartbeats ?? 0}${escapeHtml(retryMeta)}</div>
              ${t.status === 'failed' && t.error ? `<div class="cell-sub text-red truncate" title="${escapeHtml(t.error)}">${escapeHtml(t.error)}</div>` : ''}
            </td>
            <td>${escapeHtml(t.account_name || (t.account_id ? `账号 #${t.account_id}` : '待分配'))}</td>
            <td class="mono">
              <div>${escapeHtml(formatDuration(t.elapsed_seconds))}</div>
              <div class="cell-sub">${Number(t.elapsed_seconds || 0).toFixed(1)}s</div>
            </td>
            <td class="mono" style="white-space: nowrap;">${escapeHtml(formatTime(t.created_at))}</td>
            <td>${actionHtml}</td>
          </tr>
        `;
      })
      .join('');
  }

  function renderView() {
    if (!containerEl) return;

    containerEl.innerHTML = `
      ${renderKpis()}
      <div class="toolbar">
        <div class="toolbar-left">
          <h2 class="section-title">任务队列列表</h2>
          <label class="checkbox-row" style="margin-left: 8px; font-size: 13px; color: var(--text-secondary);">
            <input type="checkbox" id="queue-auto-refresh" ${state.autoRefresh ? 'checked' : ''} />
            <span>自动刷新 (3s)</span>
          </label>
        </div>
        <div class="toolbar-right">
          <button type="button" class="btn btn-secondary btn-sm" id="queue-refresh-btn">手动刷新</button>
          <button type="button" class="btn btn-danger btn-sm" id="queue-cancel-all-btn">取消全部待执行</button>
          <button type="button" class="btn btn-secondary btn-sm" id="queue-clear-history-btn">清理历史记录</button>
        </div>
      </div>

      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>队列状态</th>
              <th>类型 / 模型</th>
              <th>提示词</th>
              <th>执行阶段 / 进度</th>
              <th>分配账号</th>
              <th>排队/执行耗时</th>
              <th>创建时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="queue-tbody">
            ${
              state.loading && !(state.overview.tasks || []).length
                ? '<tr><td colspan="8" class="empty-state">加载队列数据中...</td></tr>'
                : renderRows()
            }
          </tbody>
        </table>
      </div>
    `;

    bindEvents();
  }

  function bindEvents() {
    if (!containerEl) return;

    containerEl.querySelector('#queue-auto-refresh')?.addEventListener('change', (e) => {
      state.autoRefresh = Boolean(e.target.checked);
      if (state.autoRefresh) {
        startPolling();
      } else {
        stopPolling();
      }
    });

    containerEl.querySelector('#queue-refresh-btn')?.addEventListener('click', () => loadQueue(false));
    containerEl.querySelector('#queue-cancel-all-btn')?.addEventListener('click', handleCancelAll);
    containerEl.querySelector('#queue-clear-history-btn')?.addEventListener('click', handleClearHistory);

    containerEl.querySelector('#queue-tbody')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-action]');
      if (!btn) return;
      const action = btn.getAttribute('data-action');
      const taskId = btn.getAttribute('data-id');
      if (!taskId) return;

      if (action === 'cancel') {
        handleCancelTask(taskId);
      } else if (action === 'result') {
        const task = (state.overview.tasks || []).find((t) => t.task_id === taskId);
        if (task) openTaskResultModal(task);
      }
    });
  }

  global.PavoPages = global.PavoPages || {};
  global.PavoPages.queue = {
    render(container) {
      containerEl = container;
      loadQueue(false);
      startPolling();
    },
    unmount() {
      stopPolling();
      containerEl = null;
    },
  };
})(window);

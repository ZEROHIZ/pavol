/*
 * Pavo2API 请求日志页面模块 (window.PavoPages.logs)
 * 核心职责：
 * 1. 展示请求执行日志列表，支持按状态、操作类型及关键字筛选，以及分页与清空日志；
 * 2. 提供日志详情弹窗：基本信息网格、错误原因红框、请求/响应 JSON 代码块、结果媒体预览与复制链接。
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

  const PAGE_LIMIT = 50;

  let containerEl = null;
  let state = {
    items: [],
    total: 0,
    limit: PAGE_LIMIT,
    offset: 0,
    statusFilter: '',
    opFilter: '',
    search: '',
    loading: false,
  };

  function isSafeMediaUrl(url) {
    if (typeof url !== 'string') return false;
    const trimmed = url.trim();
    return /^https?:\/\//i.test(trimmed) || /^data:(image|video|audio)\//i.test(trimmed);
  }

  function safeParseJson(raw) {
    if (raw == null || raw === '') return null;
    if (typeof raw === 'object') return raw;
    try {
      return JSON.parse(raw);
    } catch (_) {
      return raw;
    }
  }

  function formatPrettyJson(raw) {
    const parsed = safeParseJson(raw);
    if (parsed == null || parsed === '') return '{}';
    if (typeof parsed === 'string') return parsed;
    try {
      return JSON.stringify(parsed, null, 2);
    } catch (_) {
      return String(raw);
    }
  }

  function getOperationBadge(opType) {
    if (opType === 'video' || opType === 'omni_to_video' || opType === 'frames_to_video') {
      return '<span class="badge badge-purple">生成视频</span>';
    }
    return '<span class="badge badge-blue">生成图片</span>';
  }

  function getStatusBadge(status) {
    switch (status) {
      case 'completed':
        return '<span class="badge badge-green">已完成</span>';
      case 'failed':
        return '<span class="badge badge-red">失败</span>';
      case 'cancelled':
        return '<span class="badge badge-gray">已取消</span>';
      case 'running':
        return '<span class="badge badge-blue">执行中</span>';
      case 'queued':
        return '<span class="badge badge-orange">排队中</span>';
      default:
        return `<span class="badge badge-gray">${escapeHtml(status || '-')}</span>`;
    }
  }

  function getStatusCodeClass(code) {
    const n = Number(code);
    if (n >= 200 && n < 300) return 'text-green';
    if (n >= 500) return 'text-red';
    if (n >= 400) return 'text-orange';
    return 'text-muted';
  }

  function extractMediaUrls(respObj) {
    if (!respObj || typeof respObj !== 'object') return [];
    const media = [];
    const seen = new Set();

    const add = (url, kind) => {
      if (!isSafeMediaUrl(url)) return;
      const u = url.trim();
      if (seen.has(u)) return;
      seen.add(u);
      media.push({ url: u, kind });
    };

    const videoUrls = Array.isArray(respObj.video_urls) ? respObj.video_urls : [];
    const imageUrls = Array.isArray(respObj.image_urls) ? respObj.image_urls : [];
    const thumbUrls = Array.isArray(respObj.thumbnail_urls) ? respObj.thumbnail_urls : [];
    const allUrls = Array.isArray(respObj.urls) ? respObj.urls : [];

    videoUrls.forEach((u) => add(u, 'video'));
    imageUrls.forEach((u) => add(u, 'image'));

    if (Array.isArray(respObj.results)) {
      respObj.results.forEach((item) => {
        if (!item || typeof item !== 'object') return;
        if (item.video_url) add(item.video_url, 'video');
        if (item.url) {
          const guessVideo = /\.(mp4|webm|mov)(\?|$)/i.test(item.url) || videoUrls.includes(item.url);
          add(item.url, guessVideo ? 'video' : 'image');
        }
        if (item.thumbnail_url) add(item.thumbnail_url, 'thumbnail');
      });
    }

    allUrls.forEach((u) => {
      const guessVideo = /\.(mp4|webm|mov)(\?|$)/i.test(String(u));
      add(u, guessVideo ? 'video' : 'image');
    });
    thumbUrls.forEach((u) => add(u, 'thumbnail'));

    return media;
  }

  async function loadLogs(resetOffset = false) {
    if (!containerEl) return;
    if (resetOffset) state.offset = 0;

    state.loading = true;
    renderView();

    const params = new URLSearchParams();
    params.set('limit', String(state.limit));
    params.set('offset', String(state.offset));
    if (state.statusFilter) params.set('status', state.statusFilter);
    if (state.opFilter) params.set('operation_type', state.opFilter);
    if (state.search.trim()) params.set('search', state.search.trim());

    try {
      const res = await request(`/api/admin/logs?${params.toString()}`);
      if (!containerEl) return;
      state.items = Array.isArray(res?.items) ? res.items : [];
      state.total = Number(res?.total ?? state.items.length);
    } catch (err) {
      if (err && err.status === 401) return;
      toast(err.message || '加载请求日志失败', 'error');
    } finally {
      if (containerEl) {
        state.loading = false;
        renderView();
      }
    }
  }

  async function openDetailModal(logId) {
    let log = state.items.find((item) => Number(item.id) === Number(logId)) || null;
    try {
      const fresh = await request(`/api/admin/logs/${encodeURIComponent(logId)}`);
      if (fresh) log = fresh;
    } catch (err) {
      if (err && err.status === 401) return;
      if (!log) {
        toast(err.message || '获取日志详情失败', 'error');
        return;
      }
    }
    if (!log) return;

    const reqText = formatPrettyJson(log.request_json);
    const respParsed = safeParseJson(log.response_json);
    const respText = formatPrettyJson(log.response_json);
    const mediaList = extractMediaUrls(respParsed);

    const mediaHtml = mediaList.length
      ? `
        <div class="form-group">
          <div class="form-label">生成结果预览 (${mediaList.length})</div>
          <div style="display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 12px;">
            ${mediaList
              .map((m, idx) => {
                const label =
                  m.kind === 'video' ? `视频 #${idx + 1}` : m.kind === 'thumbnail' ? `封面 #${idx + 1}` : `图片 #${idx + 1}`;
                const preview =
                  m.kind === 'video'
                    ? `<video controls src="${escapeHtml(m.url)}" style="width: 100%; max-height: 180px; border-radius: 6px; background: #000;"></video>`
                    : `<a href="${escapeHtml(m.url)}" target="_blank" rel="noopener noreferrer"><img class="media-thumb" src="${escapeHtml(m.url)}" alt="${escapeHtml(label)}" style="width: 100%; height: 140px; object-fit: cover;" /></a>`;
                return `
                  <div class="media-preview-box" style="align-items: stretch; padding: 10px;">
                    ${preview}
                    <div style="display: flex; align-items: center; justify-content: space-between; gap: 6px;">
                      <span class="cell-sub" style="margin: 0;">${escapeHtml(label)}</span>
                      <div class="btn-group">
                        <button type="button" class="btn btn-secondary btn-xs" data-copy-url="${escapeHtml(m.url)}">复制链接</button>
                        <a class="btn btn-secondary btn-xs" href="${escapeHtml(m.url)}" target="_blank" rel="noopener noreferrer">打开</a>
                      </div>
                    </div>
                  </div>
                `;
              })
              .join('')}
          </div>
        </div>
      `
      : '';

    const errorHtml = log.error_message
      ? `
        <div class="alert-box alert-error-box">
          <div style="font-weight: 600; margin-bottom: 4px;">错误原因</div>
          <div class="mono" style="white-space: pre-wrap; word-break: break-word;">${escapeHtml(log.error_message)}</div>
        </div>
      `
      : '';

    const opLabel =
      log.operation_type === 'video' || log.operation_type === 'omni_to_video' || log.operation_type === 'frames_to_video'
        ? '生成视频'
        : '生成图片';

    const bodyHtml = `
      ${errorHtml}
      <div class="detail-grid">
        <div class="detail-item">
          <div class="detail-label">操作类型 / 模型</div>
          <div class="detail-value">${escapeHtml(opLabel)} <span class="text-muted mono">(${escapeHtml(log.model || '-')})</span></div>
        </div>
        <div class="detail-item">
          <div class="detail-label">执行状态</div>
          <div class="detail-value">${getStatusBadge(log.status)} <span class="text-muted mono" style="margin-left: 6px;">${Number(log.progress ?? 0)}%</span></div>
        </div>
        <div class="detail-item">
          <div class="detail-label">状态码</div>
          <div class="detail-value mono ${getStatusCodeClass(log.status_code)}">${escapeHtml(log.status_code ?? '-')}</div>
        </div>
        <div class="detail-item">
          <div class="detail-label">耗时</div>
          <div class="detail-value mono">${escapeHtml(formatDuration(log.elapsed_seconds))} (${Number(log.elapsed_seconds || 0).toFixed(2)}s)</div>
        </div>
        <div class="detail-item">
          <div class="detail-label">时间</div>
          <div class="detail-value mono">${escapeHtml(formatTime(log.created_at))}</div>
        </div>
        <div class="detail-item">
          <div class="detail-label">使用账号</div>
          <div class="detail-value">${escapeHtml(log.account_name || (log.account_id ? `账号 #${log.account_id}` : '-'))}</div>
        </div>
        <div class="detail-item">
          <div class="detail-label">会话 ID (conversation_id)</div>
          <div class="detail-value mono">${escapeHtml(log.conversation_id || '-')}</div>
        </div>
        <div class="detail-item">
          <div class="detail-label">心跳次数</div>
          <div class="detail-value mono">${escapeHtml(log.heartbeats ?? 0)}</div>
        </div>
      </div>

      ${mediaHtml}

      <div class="form-group">
        <div class="code-block">
          <div class="code-header">
            <span class="cell-primary" style="font-size: 12.5px;">请求数据 (JSON)</span>
            <button type="button" class="btn btn-secondary btn-xs" id="log-copy-req">复制 JSON</button>
          </div>
          <pre class="code-pre">${escapeHtml(reqText)}</pre>
        </div>
      </div>

      <div class="form-group">
        <div class="code-block">
          <div class="code-header">
            <span class="cell-primary" style="font-size: 12.5px;">响应详情 (JSON)</span>
            <button type="button" class="btn btn-secondary btn-xs" id="log-copy-resp">复制 JSON</button>
          </div>
          <pre class="code-pre">${escapeHtml(respText)}</pre>
        </div>
      </div>
    `;

    openModal({
      title: `请求日志详情 #${log.id} (${log.task_id || '-'})`,
      size: 'lg',
      bodyHtml,
      footerHtml: `<button type="button" class="btn btn-secondary btn-sm" id="log-modal-close-btn">关闭</button>`,
      onMount(modal) {
        modal.querySelector('#log-modal-close-btn')?.addEventListener('click', () => global.PavoAPI.closeModal());
        modal.querySelector('#log-copy-req')?.addEventListener('click', () => copyText(reqText, '已复制请求 JSON'));
        modal.querySelector('#log-copy-resp')?.addEventListener('click', () => copyText(respText, '已复制响应 JSON'));
        modal.querySelectorAll('[data-copy-url]').forEach((btn) => {
          btn.addEventListener('click', () => copyText(btn.getAttribute('data-copy-url') || '', '已复制结果链接'));
        });
      },
    });
  }

  async function handleClearLogs() {
    const ok = await confirmDialog({
      title: '清空请求日志',
      message: '确定要清空所有历史请求日志吗？清空后无法恢复。',
      confirmText: '确认清空',
      danger: true,
    });
    if (!ok) return;

    try {
      const res = await request('/api/admin/logs', { method: 'DELETE' });
      toast(res?.message || '日志已清空', 'success');
      await loadLogs(true);
    } catch (err) {
      if (err && err.status === 401) return;
      toast(err.message || '清空日志失败', 'error');
    }
  }

  function renderRows() {
    if (!state.items.length) {
      return `
        <tr>
          <td colspan="9">
            <div class="empty-state">
              <div class="empty-state-title">暂无请求日志</div>
              <div class="empty-state-desc">发起生图/视频 API 调用或在「测试页面」运行一次任务后，日志将在此展示。</div>
            </div>
          </td>
        </tr>
      `;
    }

    return state.items
      .map((item) => {
        const accountDisplay = item.account_name || (item.account_id ? `账号 #${item.account_id}` : '-');
        const summaryText = item.error_message && !item.summary ? item.error_message : item.summary || '-';
        const elapsedText = item.elapsed_seconds != null ? `${Number(item.elapsed_seconds).toFixed(2)}s` : '-';

        return `
          <tr data-log-id="${item.id}">
            <td>
              <div>${getOperationBadge(item.operation_type)}</div>
              <div class="cell-sub mono">${escapeHtml(item.model || '-')}</div>
            </td>
            <td>
              <div class="cell-primary">${escapeHtml(accountDisplay)}</div>
              <div class="cell-sub mono">${escapeHtml(item.task_id || '')}</div>
            </td>
            <td>${getStatusBadge(item.status)}</td>
            <td class="mono">${Number(item.progress ?? 0)}%</td>
            <td class="mono ${getStatusCodeClass(item.status_code)}">${escapeHtml(item.status_code ?? '-')}</td>
            <td>
              <div class="truncate" title="${escapeHtml(summaryText)}">${escapeHtml(summaryText)}</div>
              ${item.error_message ? `<div class="cell-sub text-red truncate" title="${escapeHtml(item.error_message)}">${escapeHtml(item.error_message)}</div>` : ''}
            </td>
            <td class="mono">${escapeHtml(elapsedText)}</td>
            <td class="mono" style="white-space: nowrap;">${escapeHtml(formatTime(item.created_at))}</td>
            <td>
              <button type="button" class="btn btn-secondary btn-xs" data-action="detail" data-id="${item.id}">详情</button>
            </td>
          </tr>
        `;
      })
      .join('');
  }

  function renderPagination() {
    if (state.total <= state.limit && state.offset === 0) return '';
    const currentPage = Math.floor(state.offset / state.limit) + 1;
    const totalPages = Math.max(1, Math.ceil(state.total / state.limit));
    const hasPrev = state.offset > 0;
    const hasNext = state.offset + state.limit < state.total;

    return `
      <div class="toolbar" style="margin-top: 14px; margin-bottom: 0;">
        <div class="toolbar-left">
          <span class="cell-sub" style="margin: 0;">共 ${state.total} 条记录 · 第 ${currentPage} / ${totalPages} 页</span>
        </div>
        <div class="toolbar-right">
          <button type="button" class="btn btn-secondary btn-sm" id="logs-prev-btn" ${hasPrev ? '' : 'disabled'}>上一页</button>
          <button type="button" class="btn btn-secondary btn-sm" id="logs-next-btn" ${hasNext ? '' : 'disabled'}>下一页</button>
        </div>
      </div>
    `;
  }

  function renderView() {
    if (!containerEl) return;

    containerEl.innerHTML = `
      <div class="toolbar">
        <div class="toolbar-left">
          <select id="logs-status-filter" class="form-select form-select-sm" style="width: auto; min-width: 120px;">
            <option value="" ${state.statusFilter === '' ? 'selected' : ''}>状态：全部</option>
            <option value="completed" ${state.statusFilter === 'completed' ? 'selected' : ''}>已完成</option>
            <option value="failed" ${state.statusFilter === 'failed' ? 'selected' : ''}>失败</option>
            <option value="cancelled" ${state.statusFilter === 'cancelled' ? 'selected' : ''}>已取消</option>
          </select>
          <select id="logs-op-filter" class="form-select form-select-sm" style="width: auto; min-width: 136px;">
            <option value="" ${state.opFilter === '' ? 'selected' : ''}>操作类型：全部</option>
            <option value="image" ${state.opFilter === 'image' ? 'selected' : ''}>生成图片</option>
            <option value="video" ${state.opFilter === 'video' ? 'selected' : ''}>生成视频</option>
          </select>
          <input
            id="logs-search-input"
            type="text"
            class="form-control form-control-sm"
            style="width: 210px;"
            placeholder="搜索任务 ID / 摘要 / 账号..."
            value="${escapeHtml(state.search)}"
          />
        </div>
        <div class="toolbar-right">
          <button type="button" class="btn btn-danger btn-sm" id="logs-clear-btn">清空日志</button>
          <button type="button" class="btn btn-secondary btn-sm" id="logs-refresh-btn">刷新</button>
        </div>
      </div>

      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>操作类型</th>
              <th>使用账号</th>
              <th>状态</th>
              <th>进度</th>
              <th>状态码</th>
              <th>结果摘要</th>
              <th>耗时(秒)</th>
              <th>时间</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="logs-tbody">
            ${
              state.loading && !state.items.length
                ? '<tr><td colspan="9" class="empty-state">加载日志中...</td></tr>'
                : renderRows()
            }
          </tbody>
        </table>
      </div>

      ${renderPagination()}
    `;

    bindEvents();
  }

  function bindEvents() {
    if (!containerEl) return;

    containerEl.querySelector('#logs-status-filter')?.addEventListener('change', (e) => {
      state.statusFilter = e.target.value;
      loadLogs(true);
    });

    containerEl.querySelector('#logs-op-filter')?.addEventListener('change', (e) => {
      state.opFilter = e.target.value;
      loadLogs(true);
    });

    const searchInput = containerEl.querySelector('#logs-search-input');
    searchInput?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        state.search = searchInput.value;
        loadLogs(true);
      }
    });
    searchInput?.addEventListener('change', () => {
      state.search = searchInput.value;
    });

    containerEl.querySelector('#logs-refresh-btn')?.addEventListener('click', () => {
      if (searchInput) state.search = searchInput.value;
      loadLogs(false);
    });

    containerEl.querySelector('#logs-clear-btn')?.addEventListener('click', handleClearLogs);

    containerEl.querySelector('#logs-prev-btn')?.addEventListener('click', () => {
      state.offset = Math.max(0, state.offset - state.limit);
      loadLogs(false);
    });

    containerEl.querySelector('#logs-next-btn')?.addEventListener('click', () => {
      if (state.offset + state.limit < state.total) {
        state.offset += state.limit;
        loadLogs(false);
      }
    });

    containerEl.querySelector('#logs-tbody')?.addEventListener('click', (e) => {
      const btn = e.target.closest('button[data-action="detail"]');
      if (!btn) return;
      const logId = btn.getAttribute('data-id');
      if (logId) openDetailModal(logId);
    });
  }

  global.PavoPages = global.PavoPages || {};
  global.PavoPages.logs = {
    render(container) {
      containerEl = container;
      loadLogs(true);
    },
    unmount() {
      containerEl = null;
    },
  };
})(window);

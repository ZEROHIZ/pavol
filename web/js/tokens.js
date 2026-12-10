/* Pavo2API Token 管理页面模块 (window.PavoPages.tokens) */
(function (global) {
  'use strict';

  const {
    request,
    toast,
    formatRemainingTime,
    escapeHtml,
    copyText,
    openModal,
    closeModal,
    confirmDialog,
  } = global.PavoAPI;

  let containerEl = null;
  let state = {
    stats: null,
    tokens: [],
    generationEngine: 'canvas',
    defaultConcurrency: 3,
    conversationMaxUses: 30,
    loading: false,
  };

  function getTokenStatus(acc) {
    const rem = formatRemainingTime(acc.jwt_exp);
    if (rem.expired || acc.is_expired) {
      return { text: '已过期', badge: 'badge-orange', rem };
    }
    if (acc.enabled) {
      return { text: '已启用', badge: 'badge-green', rem };
    }
    return { text: '已禁用', badge: 'badge-gray', rem };
  }

  async function loadData(silent = false) {
    if (!containerEl) return;
    if (!silent) {
      state.loading = true;
      renderView();
    }
    try {
      const [statsRes, tokensRes, settingsRes] = await Promise.all([
        request('/api/admin/stats'),
        request('/api/admin/tokens'),
        request('/api/admin/settings').catch(() => null),
      ]);
      state.stats = statsRes || {};
      state.tokens = Array.isArray(tokensRes) ? tokensRes : (tokensRes?.items || tokensRes?.tokens || []);
      if (settingsRes) {
        if (settingsRes.generation_engine) {
          state.generationEngine = settingsRes.generation_engine === 'chat' ? 'chat' : 'canvas';
        }
        if (settingsRes.default_account_concurrency != null) {
          state.defaultConcurrency = Number(settingsRes.default_account_concurrency) || 3;
        }
        if (settingsRes.conversation_max_uses != null) {
          state.conversationMaxUses = Number(settingsRes.conversation_max_uses);
        }
      }
    } catch (err) {
      if (err && err.status === 401) return;
      toast(err.message || '加载 Token 数据失败', 'error');
    } finally {
      state.loading = false;
      renderView();
    }
  }

  function renderKpis() {
    const s = state.stats || {};
    const totalTokens = s.total_tokens ?? state.tokens.length;
    const activeTokens =
      s.active_tokens ??
      state.tokens.filter((t) => t.enabled && !formatRemainingTime(t.jwt_exp).expired).length;

    const todayImg = s.today_images ?? 0;
    const totalImg = s.total_images ?? 0;
    const todayVid = s.today_videos ?? 0;
    const totalVid = s.total_videos ?? 0;
    const todayErr = s.today_errors ?? 0;
    const totalErr = s.total_errors ?? 0;

    return `
      <div class="kpi-grid kpi-grid-5">
        <div class="kpi-card">
          <div class="kpi-label">Token 总数</div>
          <div class="kpi-value">${totalTokens}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">活跃 Token</div>
          <div class="kpi-value text-green">${activeTokens}</div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">今日图片 / 总图片</div>
          <div class="kpi-value text-blue">
            <span>${todayImg}</span>
            <span class="kpi-sub">/ ${totalImg}</span>
          </div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">今日视频 / 总视频</div>
          <div class="kpi-value text-purple">
            <span>${todayVid}</span>
            <span class="kpi-sub">/ ${totalVid}</span>
          </div>
        </div>
        <div class="kpi-card">
          <div class="kpi-label">今日错误 / 总错误</div>
          <div class="kpi-value text-red">
            <span>${todayErr}</span>
            <span class="kpi-sub">/ ${totalErr}</span>
          </div>
        </div>
      </div>
    `;
  }

  function renderRows() {
    if (!state.tokens.length) {
      return `
        <tr>
          <td colspan="9">
            <div class="empty-state">
              <div class="empty-state-title">暂无 Token 账号</div>
              <div class="empty-state-desc">点击右上角「+ 新增」或「批量导入」添加 Pavo JWT Token。</div>
            </div>
          </td>
        </tr>
      `;
    }

    return state.tokens
      .map((acc) => {
        const { text: statusText, badge: badgeCls, rem } = getTokenStatus(acc);
        const effConcurrency = acc.effective_concurrency ?? acc.max_concurrency ?? state.defaultConcurrency;
        const activeConc = acc.active_concurrency ?? acc.running_tasks ?? 0;
        const consecErr = Number(acc.consecutive_errors || 0);
        const errTitle = acc.last_error ? `title="${escapeHtml(acc.last_error)}"` : '';
        const canvasId = String(acc.canvas_project_id || '');
        const canvasUses = Number(acc.canvas_use_count || 0);
        const canvasLimitText = state.conversationMaxUses > 0 ? `已用 ${canvasUses} / ${state.conversationMaxUses} 次` : `已用 ${canvasUses} 次`;
        const convHtml =
          state.generationEngine === 'chat'
            ? '<span class="text-faint" style="font-size: 12px;">会话模式 (每次新建)</span>'
            : canvasId
              ? `
                <button type="button" class="badge badge-blue mono" style="cursor: pointer;" data-copy-conv="${escapeHtml(canvasId)}" title="点击复制完整画布项目 ID: ${escapeHtml(canvasId)}">${escapeHtml(canvasId.length > 14 ? `${canvasId.slice(0, 12)}...` : canvasId)}</button>
                <div class="cell-sub mono">${escapeHtml(canvasLimitText)}</div>
              `
              : '<span class="text-faint" style="font-size: 12px;">首次自动创建</span>';

        const regionBadge = acc.region === 'cn'
          ? '<span class="badge badge-orange" style="margin-left: 6px; font-size: 11px;">国内版</span>'
          : '<span class="badge badge-gray" style="margin-left: 6px; font-size: 11px;">国际版</span>';

        return `
          <tr data-id="${acc.id}">
            <td>
              <div class="cell-primary">${escapeHtml(acc.name || `账号 #${acc.id}`)}${regionBadge}</div>
              <div class="cell-sub mono">${escapeHtml(acc.jwt_sub || '-')}</div>
            </td>
            <td><span class="badge ${badgeCls}">${statusText}</span></td>
            <td>${convHtml}</td>
            <td class="${rem.expired ? 'text-red' : ''}">${escapeHtml(rem.text)}</td>
            <td class="mono">${activeConc} / ${effConcurrency}</td>
            <td>${acc.image_count ?? 0}</td>
            <td>${acc.video_count ?? 0}</td>
            <td ${errTitle}>
              <span>${acc.error_count ?? 0}</span>
              ${consecErr > 0 ? `<span class="text-red" style="font-size: 12px; margin-left: 4px;">(连续 ${consecErr})</span>` : ''}
            </td>
            <td>
              <div class="btn-group">
                <button type="button" class="btn btn-secondary btn-xs" data-action="test" data-id="${acc.id}">检测</button>
                <button type="button" class="btn btn-secondary btn-xs" data-action="edit" data-id="${acc.id}">编辑</button>
                <button type="button" class="btn btn-secondary btn-xs" data-action="toggle" data-id="${acc.id}">${acc.enabled ? '禁用' : '启用'}</button>
                <button type="button" class="btn btn-danger btn-xs" data-action="delete" data-id="${acc.id}">删除</button>
              </div>
            </td>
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
          <h2 class="section-title">账号 Token 列表</h2>
        </div>
        <div class="toolbar-right">
          <button type="button" class="btn btn-secondary btn-sm" id="tokens-refresh-btn">刷新</button>
          <button type="button" class="btn btn-secondary btn-sm" id="tokens-export-btn">导出 JSON</button>
          <button type="button" class="btn btn-secondary btn-sm" id="tokens-import-btn">批量导入</button>
          <button type="button" class="btn btn-primary btn-sm" id="tokens-add-btn">+ 新增</button>
        </div>
      </div>
      <div class="table-wrap">
        <table class="data-table">
          <thead>
            <tr>
              <th>备注 / UserID</th>
              <th>状态</th>
              <th>画布 ID</th>
              <th>剩余有效期</th>
              <th>并发</th>
              <th>图片</th>
              <th>视频</th>
              <th>错误</th>
              <th>操作</th>
            </tr>
          </thead>
          <tbody id="tokens-tbody">
            ${
              state.loading && !state.tokens.length
                ? '<tr><td colspan="9" class="empty-state">加载中...</td></tr>'
                : renderRows()
            }
          </tbody>
        </table>
      </div>
    `;

    bindEvents();
  }

  function openTokenModal(acc = null) {
    const isEdit = Boolean(acc);
    openModal({
      title: isEdit ? '编辑 Token 账号' : '新增 Token 账号',
      bodyHtml: `
        <form id="token-modal-form">
          <div class="form-row">
            <div class="form-group">
              <label class="form-label" for="tm-name">名称备注</label>
              <input id="tm-name" type="text" class="form-control" placeholder="例如：主力账号-1" value="${escapeHtml(acc?.name || '')}" />
            </div>
            <div class="form-group">
              <label class="form-label" for="tm-region">站点区域</label>
              <select id="tm-region" class="form-select">
                <option value="global" ${acc?.region !== 'cn' ? 'selected' : ''}>国际版 (app.pavo-ai.work)</option>
                <option value="cn" ${acc?.region === 'cn' ? 'selected' : ''}>国内版 (app.pavo-ai.cn)</option>
              </select>
            </div>
          </div>
          <div class="form-group">
            <label class="form-label" for="tm-token">JWT Token ${isEdit ? '(留空表示不修改)' : '*'}</label>
            <textarea id="tm-token" class="form-textarea mono" placeholder="粘贴 eyJ... 开头的 JWT Token（支持带 Bearer 前缀）" ${isEdit ? '' : 'required'}></textarea>
          </div>
          <div class="form-row">
            <div class="form-group">
              <label class="form-label" for="tm-concurrency">单账号并发上限 (选填)</label>
              <input id="tm-concurrency" type="number" min="1" max="100" class="form-control" placeholder="留空默认继承全局 ${state.defaultConcurrency}" value="${acc?.max_concurrency != null ? escapeHtml(acc.max_concurrency) : ''}" />
            </div>
            <div class="form-group">
              <label class="form-label" for="tm-proxy">专属代理 (选填)</label>
              <input id="tm-proxy" type="text" class="form-control" placeholder="http://127.0.0.1:7890" value="${escapeHtml(acc?.proxy_url || '')}" />
            </div>
          </div>
          <div class="form-group">
            <label class="form-label" for="tm-conv-id">无限画布项目 ID (canvas_project_id，选填)</label>
            <input id="tm-conv-id" type="text" class="form-control mono" placeholder="留空则首次生成时自动创建并沿用；清空保存可重置画布" value="${escapeHtml(acc?.canvas_project_id || '')}" />
          </div>
          <div class="form-group" style="margin-top: 6px;">
            <label class="checkbox-row">
              <input id="tm-enabled" type="checkbox" ${!isEdit || acc.enabled ? 'checked' : ''} />
              <span>启用此账号</span>
            </label>
          </div>
        </form>
      `,
      footerHtml: `
        <button type="button" class="btn btn-secondary" id="tm-cancel">取消</button>
        <button type="button" class="btn btn-primary" id="tm-submit">${isEdit ? '保存修改' : '确认添加'}</button>
      `,
      onMount(modal) {
        modal.querySelector('#tm-cancel')?.addEventListener('click', closeModal);
        const submitBtn = modal.querySelector('#tm-submit');
        submitBtn?.addEventListener('click', async () => {
          const name = modal.querySelector('#tm-name').value.trim();
          const region = modal.querySelector('#tm-region').value || 'global';
          const token = modal.querySelector('#tm-token').value.trim();
          const concRaw = modal.querySelector('#tm-concurrency').value.trim();
          const proxyUrl = modal.querySelector('#tm-proxy').value.trim();
          const convId = modal.querySelector('#tm-conv-id').value.trim();
          const enabled = modal.querySelector('#tm-enabled').checked;

          if (!isEdit && !token) {
            toast('请输入 JWT Token', 'warning');
            return;
          }
          if (token && token.length < 10) {
            toast('JWT Token 长度无效', 'warning');
            return;
          }

          const concNum = concRaw ? Number(concRaw) : null;
          if (concNum !== null && (Number.isNaN(concNum) || concNum < 1 || concNum > 100)) {
            toast('单账号并发上限需在 1 ~ 100 之间', 'warning');
            return;
          }

          const payload = {
            name: name || (isEdit ? acc.name : ''),
            region,
            proxy_url: proxyUrl || '',
            enabled,
          };
          if (isEdit) {
            payload.max_concurrency = concNum !== null ? concNum : 0;
            payload.canvas_project_id = convId;
          } else {
            if (concNum !== null) payload.max_concurrency = concNum;
            if (convId) payload.conversation_id = convId;
          }
          if (token) payload.token = token;

          submitBtn.disabled = true;
          try {
            if (isEdit) {
              await request(`/api/admin/tokens/${acc.id}`, { method: 'PUT', body: payload });
              toast('账号已更新', 'success');
            } else {
              await request('/api/admin/tokens', { method: 'POST', body: payload });
              toast('账号添加成功', 'success');
            }
            closeModal();
            await loadData(true);
          } catch (err) {
            toast(err.message || '保存失败', 'error');
          } finally {
            submitBtn.disabled = false;
          }
        });
      },
    });
  }

  function openImportModal() {
    openModal({
      title: '批量导入 Token',
      size: 'lg',
      bodyHtml: `
        <div class="form-group">
          <label class="form-label" for="import-text">粘贴 JSON 数组或逐行 JWT Token</label>
          <textarea
            id="import-text"
            class="form-textarea mono"
            style="min-height: 200px;"
            placeholder='支持两种格式：\n1) JSON 数组: [{"name": "账号1", "token": "eyJ...", "region": "global", "max_concurrency": 3}]\n2) 每行一个 JWT Token（或 "备注|eyJ..."）'
          ></textarea>
          <div class="form-hint">系统会自动解析 JWT 中的 UserID 与过期时间，重复 Token 将被自动跳过或更新。</div>
        </div>
      `,
      footerHtml: `
        <button type="button" class="btn btn-secondary" id="im-cancel">取消</button>
        <button type="button" class="btn btn-primary" id="im-submit">开始导入</button>
      `,
      onMount(modal) {
        modal.querySelector('#im-cancel')?.addEventListener('click', closeModal);
        const submitBtn = modal.querySelector('#im-submit');
        submitBtn?.addEventListener('click', async () => {
          const raw = modal.querySelector('#import-text').value.trim();
          if (!raw) {
            toast('请先粘贴要导入的内容', 'warning');
            return;
          }

          let items = [];
          if (raw.startsWith('[') || raw.startsWith('{')) {
            try {
              const parsed = JSON.parse(raw);
              items = Array.isArray(parsed) ? parsed : (parsed.accounts || parsed.tokens || [parsed]);
            } catch (e) {
              toast('JSON 格式解析失败: ' + e.message, 'error');
              return;
            }
          } else {
            items = raw
              .split(/\r?\n/)
              .map((line) => line.trim())
              .filter(Boolean)
              .map((line, idx) => {
                if (line.includes('|')) {
                  const [name, token] = line.split('|', 2);
                  return { name: name.trim(), token: token.trim() };
                }
                return { name: `导入账号-${idx + 1}`, token: line };
              });
          }

          if (!items.length) {
            toast('未识别到有效的 Token 条目', 'warning');
            return;
          }

          submitBtn.disabled = true;
          try {
            const res = await request('/api/admin/tokens/import', {
              method: 'POST',
              body: { items },
            });
            const added = res?.created ?? res?.imported ?? res?.added ?? 0;
            const skipped = res?.skipped ?? 0;
            const errCount = Array.isArray(res?.errors) ? res.errors.length : 0;
            toast(
              `导入完成：新增 ${added} 条${skipped ? `，跳过 ${skipped} 条` : ''}${errCount ? `，失败 ${errCount} 条` : ''}`,
              errCount && !added ? 'warning' : 'success'
            );
            closeModal();
            await loadData(true);
          } catch (err) {
            toast(err.message || '批量导入失败', 'error');
          } finally {
            submitBtn.disabled = false;
          }
        });
      },
    });
  }

  async function handleExport() {
    try {
      const data = await request('/api/admin/tokens/export');
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `pavo-tokens-${new Date().toISOString().slice(0, 10)}.json`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      toast('已导出 JSON', 'success');
    } catch (err) {
      toast(err.message || '导出失败', 'error');
    }
  }

  function bindEvents() {
    containerEl.querySelector('#tokens-refresh-btn')?.addEventListener('click', () => loadData());
    containerEl.querySelector('#tokens-export-btn')?.addEventListener('click', handleExport);
    containerEl.querySelector('#tokens-import-btn')?.addEventListener('click', openImportModal);
    containerEl.querySelector('#tokens-add-btn')?.addEventListener('click', () => openTokenModal(null));

    containerEl.querySelector('#tokens-tbody')?.addEventListener('click', async (e) => {
      const copyBtn = e.target.closest('button[data-copy-conv]');
      if (copyBtn) {
        copyText(copyBtn.getAttribute('data-copy-conv') || '', '画布 ID 已复制');
        return;
      }
      const btn = e.target.closest('button[data-action]');
      if (!btn) return;
      const action = btn.dataset.action;
      const id = Number(btn.dataset.id);
      const acc = state.tokens.find((t) => Number(t.id) === id);
      if (!acc) return;

      if (action === 'edit') {
        openTokenModal(acc);
        return;
      }

      if (action === 'test') {
        btn.disabled = true;
        const orig = btn.textContent;
        btn.textContent = '检测中';
        try {
          const res = await request(`/api/admin/tokens/${id}/test`, { method: 'POST' });
          if (res?.ok || res?.valid) {
            const ms = res.latency_ms ? ` (${Math.round(res.latency_ms)}ms)` : '';
            toast(res.message || `Token 检测有效${ms}`, 'success');
          } else {
            toast(res?.error || res?.message || 'Token 检测失败', 'error');
          }
          await loadData(true);
        } catch (err) {
          toast(err.message || '检测失败', 'error');
        } finally {
          btn.disabled = false;
          btn.textContent = orig;
        }
        return;
      }

      if (action === 'toggle') {
        btn.disabled = true;
        try {
          await request(`/api/admin/tokens/${id}/toggle`, { method: 'POST' });
          toast(acc.enabled ? '账号已禁用' : '账号已启用', 'success');
          await loadData(true);
        } catch (err) {
          toast(err.message || '切换状态失败', 'error');
          btn.disabled = false;
        }
        return;
      }

      if (action === 'delete') {
        const confirmed = await confirmDialog({
          title: '删除 Token 账号',
          message: `确定要删除账号「${acc.name || `#${acc.id}`}」吗？删除后无法恢复。`,
          confirmText: '确认删除',
          danger: true,
        });
        if (!confirmed) return;
        try {
          await request(`/api/admin/tokens/${id}`, { method: 'DELETE' });
          toast('账号已删除', 'success');
          await loadData(true);
        } catch (err) {
          toast(err.message || '删除失败', 'error');
        }
      }
    });
  }

  global.PavoPages.tokens = {
    render(container) {
      containerEl = container;
      loadData();
    },
    unmount() {
      containerEl = null;
    },
  };
})(window);

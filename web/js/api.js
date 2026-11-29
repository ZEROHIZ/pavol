/* Pavo2API 前端公共工具与 API 请求封装 (window.PavoAPI) */
(function (global) {
  'use strict';

  global.PavoPages = global.PavoPages || {};

  function ensureToastRoot() {
    let root = document.getElementById('toast-root');
    if (!root) {
      root = document.createElement('div');
      root.id = 'toast-root';
      root.className = 'toast-container';
      document.body.appendChild(root);
    }
    return root;
  }

  function toast(msg, type = 'info', duration = 3200) {
    const root = ensureToastRoot();
    const el = document.createElement('div');
    el.className = `toast toast-${type}`;
    el.textContent = String(msg == null ? '' : msg);
    root.appendChild(el);

    setTimeout(() => {
      el.style.opacity = '0';
      el.style.transform = 'translateY(-6px)';
      el.style.transition = 'opacity 0.18s ease, transform 0.18s ease';
      setTimeout(() => el.remove(), 200);
    }, duration);
  }

  async function request(url, options = {}) {
    const opts = { ...options };
    const headers = new Headers(opts.headers || {});
    opts.credentials = opts.credentials || 'same-origin';

    const body = opts.body;
    const isPlainObject =
      body !== null &&
      typeof body === 'object' &&
      !(body instanceof FormData) &&
      !(body instanceof Blob) &&
      !(body instanceof ArrayBuffer) &&
      !(body instanceof URLSearchParams);

    if (isPlainObject) {
      if (!headers.has('Content-Type')) {
        headers.set('Content-Type', 'application/json');
      }
      opts.body = JSON.stringify(body);
    }

    opts.headers = headers;

    const res = await fetch(url, opts);

    if (res.status === 401 && !opts.skipAuthRedirect) {
      window.location.href = '/login';
      const err = new Error('未登录或会话已过期');
      err.status = 401;
      throw err;
    }

    const contentType = res.headers.get('content-type') || '';
    let data;
    if (contentType.includes('application/json')) {
      try {
        data = await res.json();
      } catch (_) {
        data = null;
      }
    } else {
      data = await res.text();
    }

    if (!res.ok) {
      let msg = res.statusText || '请求失败';
      if (data && typeof data === 'object') {
        msg = data.detail || data.message || data.error || msg;
        if (typeof msg !== 'string') {
          msg = JSON.stringify(msg);
        }
      } else if (typeof data === 'string' && data.trim()) {
        msg = data.trim();
      }
      const err = new Error(msg);
      err.status = res.status;
      err.data = data;
      throw err;
    }

    return data;
  }

  function escapeHtml(str) {
    if (str == null) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function formatTime(val) {
    if (val == null || val === '') return '-';
    let d;
    if (typeof val === 'number') {
      d = new Date(val < 1e12 ? val * 1000 : val);
    } else if (/^\d+(\.\d+)?$/.test(String(val).trim())) {
      const n = Number(val);
      d = new Date(n < 1e12 ? n * 1000 : n);
    } else {
      d = new Date(val);
    }
    if (Number.isNaN(d.getTime())) return String(val);

    const pad = (n) => String(n).padStart(2, '0');
    return (
      `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
      `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
    );
  }

  function formatDuration(seconds) {
    if (seconds == null || seconds === '' || Number.isNaN(Number(seconds))) return '-';
    const s = Math.max(0, Number(seconds));
    if (s < 60) {
      return s < 10 && !Number.isInteger(s) ? `${s.toFixed(1)}s` : `${Math.round(s)}s`;
    }
    const mins = Math.floor(s / 60);
    const remS = Math.round(s % 60);
    if (mins < 60) {
      return remS > 0 ? `${mins}m ${remS}s` : `${mins}m`;
    }
    const hours = Math.floor(mins / 60);
    const remM = mins % 60;
    return remM > 0 ? `${hours}h ${remM}m` : `${hours}h`;
  }

  function formatRemainingTime(expTs) {
    if (expTs == null || expTs === '' || Number(expTs) <= 0) {
      return { text: '-', expired: false };
    }
    const expMs = Number(expTs) < 1e12 ? Number(expTs) * 1000 : Number(expTs);
    const diffMs = expMs - Date.now();
    if (diffMs <= 0) {
      return { text: '已过期', expired: true };
    }
    const totalMinutes = Math.floor(diffMs / 60000);
    const days = Math.floor(totalMinutes / (60 * 24));
    const hours = Math.floor((totalMinutes % (60 * 24)) / 60);
    const mins = totalMinutes % 60;
    if (days > 0) {
      return { text: `${days}天 ${hours}小时`, expired: false };
    }
    if (hours > 0) {
      return { text: `${hours}小时 ${mins}分`, expired: false };
    }
    return { text: `${Math.max(1, mins)}分钟`, expired: false };
  }

  async function copyText(text, successMsg = '已复制到剪贴板') {
    const value = String(text == null ? '' : text);
    if (!value) {
      toast('没有可复制的内容', 'warning');
      return false;
    }
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(value);
      } else {
        const ta = document.createElement('textarea');
        ta.value = value;
        ta.style.position = 'fixed';
        ta.style.left = '-9999px';
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
      }
      toast(successMsg, 'success');
      return true;
    } catch (err) {
      toast('复制失败，请手动复制', 'error');
      return false;
    }
  }

  function closeModal() {
    const root = document.getElementById('modal-root');
    if (root) root.innerHTML = '';
    document.removeEventListener('keydown', onModalEsc);
  }

  function onModalEsc(e) {
    if (e.key === 'Escape') closeModal();
  }

  function openModal({ title = '', bodyHtml = '', footerHtml = '', size = 'md', onMount = null }) {
    let root = document.getElementById('modal-root');
    if (!root) {
      root = document.createElement('div');
      root.id = 'modal-root';
      document.body.appendChild(root);
    }

    const sizeClass = size === 'lg' ? 'modal-lg' : '';
    root.innerHTML = `
      <div class="modal-backdrop" id="pavo-modal-backdrop">
        <div class="modal ${sizeClass}" role="dialog" aria-modal="true">
          <div class="modal-header">
            <h3 class="modal-title">${escapeHtml(title)}</h3>
            <button type="button" class="modal-close" id="pavo-modal-close" aria-label="关闭">&times;</button>
          </div>
          <div class="modal-body" id="pavo-modal-body">${bodyHtml}</div>
          ${footerHtml ? `<div class="modal-footer" id="pavo-modal-footer">${footerHtml}</div>` : ''}
        </div>
      </div>
    `;

    const backdrop = document.getElementById('pavo-modal-backdrop');
    const closeBtn = document.getElementById('pavo-modal-close');
    closeBtn?.addEventListener('click', closeModal);
    backdrop?.addEventListener('click', (e) => {
      if (e.target === backdrop) closeModal();
    });
    document.addEventListener('keydown', onModalEsc);

    if (typeof onMount === 'function') {
      onMount(root.querySelector('.modal'));
    }
  }

  function confirmDialog({ title = '确认操作', message = '确定执行此操作吗？', confirmText = '确认', danger = false }) {
    return new Promise((resolve) => {
      let settled = false;
      const finish = (val) => {
        if (settled) return;
        settled = true;
        closeModal();
        resolve(val);
      };

      openModal({
        title,
        bodyHtml: `<p style="margin: 0; color: var(--text-secondary);">${escapeHtml(message)}</p>`,
        footerHtml: `
          <button type="button" class="btn btn-secondary" id="confirm-cancel-btn">取消</button>
          <button type="button" class="btn ${danger ? 'btn-danger-solid' : 'btn-primary'}" id="confirm-ok-btn">${escapeHtml(confirmText)}</button>
        `,
        onMount(modal) {
          modal.querySelector('#confirm-cancel-btn')?.addEventListener('click', () => finish(false));
          modal.querySelector('#confirm-ok-btn')?.addEventListener('click', () => finish(true));
        },
      });
    });
  }

  global.PavoAPI = {
    request,
    toast,
    formatTime,
    formatDuration,
    formatRemainingTime,
    escapeHtml,
    copyText,
    openModal,
    closeModal,
    confirmDialog,
  };
})(window);

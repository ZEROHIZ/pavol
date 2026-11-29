/* Pavo2API 前端主框架与 Tab 路由管理 (window.PavoApp / window.PavoPages) */
(function (global) {
  'use strict';

  const VALID_TABS = ['tokens', 'settings', 'logs', 'queue', 'playground', 'docs'];
  let activeTab = null;
  let currentUser = { username: 'admin' };

  function getTabFromLocation() {
    const hash = (window.location.hash || '').replace(/^#/, '').trim();
    if (VALID_TABS.includes(hash)) return hash;
    const saved = localStorage.getItem('pavo_active_tab');
    if (saved && VALID_TABS.includes(saved)) return saved;
    return 'tokens';
  }

  function updateTabButtons(tabName) {
    document.querySelectorAll('#tab-nav .tab-btn').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.tab === tabName);
    });
  }

  function switchTab(tabName) {
    const target = VALID_TABS.includes(tabName) ? tabName : 'tokens';
    const container = document.getElementById('app-content');
    if (!container) return;

    if (activeTab && activeTab !== target) {
      const prevMod = global.PavoPages?.[activeTab];
      if (prevMod) {
        if (typeof prevMod.unmount === 'function') prevMod.unmount();
        else if (typeof prevMod.destroy === 'function') prevMod.destroy();
      }
    }

    activeTab = target;
    localStorage.setItem('pavo_active_tab', target);
    if (window.location.hash !== `#${target}`) {
      history.replaceState(null, '', `#${target}`);
    }
    updateTabButtons(target);

    global.PavoAPI.closeModal();
    container.innerHTML = '';

    const pageMod = global.PavoPages?.[target];
    if (pageMod && typeof pageMod.render === 'function') {
      pageMod.render(container);
    } else if (pageMod && typeof pageMod.mount === 'function') {
      pageMod.mount(container);
    } else {
      container.innerHTML = `
        <div class="card">
          <div class="empty-state">
            <div class="empty-state-title">页面模块加载中或未注册 (${global.PavoAPI.escapeHtml(target)})</div>
            <div class="empty-state-desc">请检查对应脚本是否已在 window.PavoPages.${global.PavoAPI.escapeHtml(target)} 注册。</div>
          </div>
        </div>
      `;
    }
  }

  async function init() {
    try {
      const me = await global.PavoAPI.request('/api/admin/me');
      if (me && me.username) {
        currentUser = me;
        const userEl = document.getElementById('current-username');
        if (userEl) userEl.textContent = me.username;
      }
    } catch (err) {
      if (err && err.status === 401) return;
    }

    document.querySelectorAll('#tab-nav .tab-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const tab = btn.dataset.tab;
        if (tab) switchTab(tab);
      });
    });

    window.addEventListener('hashchange', () => {
      const hashTab = (window.location.hash || '').replace(/^#/, '').trim();
      if (VALID_TABS.includes(hashTab) && hashTab !== activeTab) {
        switchTab(hashTab);
      }
    });

    const logoutBtn = document.getElementById('logout-btn');
    logoutBtn?.addEventListener('click', async () => {
      logoutBtn.disabled = true;
      try {
        await global.PavoAPI.request('/api/admin/logout', {
          method: 'POST',
          skipAuthRedirect: true,
        });
      } catch (_) {
        // 忽略退出异常直接跳转登录页
      } finally {
        window.location.href = '/login';
      }
    });

    switchTab(getTabFromLocation());
  }

  global.PavoApp = {
    switchTab,
    getCurrentUser: () => currentUser,
    getActiveTab: () => activeTab,
  };

  document.addEventListener('DOMContentLoaded', init);
})(window);

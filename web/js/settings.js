/* Pavo2API 系统配置页面模块 (window.PavoPages.settings) */
(function (global) {
  'use strict';

  const { request, toast, escapeHtml, copyText } = global.PavoAPI;

  let containerEl = null;
  let settingsData = {};
  let apiKeyVisible = false;

  async function loadSettings() {
    if (!containerEl) return;
    containerEl.innerHTML = '<div class="card"><div class="empty-state">加载配置中...</div></div>';
    try {
      settingsData = (await request('/api/admin/settings')) || {};
      renderView();
    } catch (err) {
      if (err && err.status === 401) return;
      toast(err.message || '加载系统配置失败', 'error');
      containerEl.innerHTML = `<div class="alert-box alert-error-box">${escapeHtml(err.message || '加载失败')}</div>`;
    }
  }

  function renderView() {
    if (!containerEl) return;
    const s = settingsData;
    const currentApiKey = s.api_key || '';

    containerEl.innerHTML = `
      <div class="cards-grid-2">
        <!-- 1. 安全配置 -->
        <section class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">安全配置</h3>
              <p class="card-desc">修改管理员控制台登录密码</p>
            </div>
          </div>
          <div class="card-body">
            <div class="form-group">
              <label class="form-label" for="set-admin-user">管理员用户名</label>
              <input id="set-admin-user" type="text" class="form-control" value="${escapeHtml(s.admin_username || 'admin')}" readonly />
            </div>
            <div class="form-group">
              <label class="form-label" for="set-old-pass">旧密码</label>
              <input id="set-old-pass" type="password" class="form-control" placeholder="请输入当前密码" autocomplete="current-password" />
            </div>
            <div class="form-group">
              <label class="form-label" for="set-new-pass">新密码</label>
              <input id="set-new-pass" type="password" class="form-control" placeholder="请输入新密码（至少 4 位）" autocomplete="new-password" />
            </div>
          </div>
          <div class="card-footer">
            <button type="button" class="btn btn-primary btn-sm" id="btn-save-password">修改密码</button>
          </div>
        </section>

        <!-- 2. API 密钥配置 -->
        <section class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">API 密钥配置</h3>
              <p class="card-desc">用于调用 /v1/* 公开接口与 OpenAI 兼容接口</p>
            </div>
          </div>
          <div class="card-body">
            <div class="form-group">
              <label class="form-label" for="set-current-apikey">当前 API Key</label>
              <div class="input-with-action">
                <input
                  id="set-current-apikey"
                  type="${apiKeyVisible ? 'text' : 'password'}"
                  class="form-control mono"
                  value="${escapeHtml(currentApiKey)}"
                  readonly
                />
                <button type="button" class="btn btn-secondary btn-sm" id="btn-toggle-apikey">${apiKeyVisible ? '隐藏' : '显示'}</button>
                <button type="button" class="btn btn-secondary btn-sm" id="btn-copy-apikey">复制</button>
              </div>
            </div>
            <div class="form-group">
              <label class="form-label" for="set-new-apikey">新 API Key</label>
              <div class="input-with-action">
                <input id="set-new-apikey" type="text" class="form-control mono" placeholder="输入新的 API Key（如 pavo-...）" />
                <button type="button" class="btn btn-secondary btn-sm" id="btn-gen-apikey">随机生成</button>
              </div>
              <div class="form-hint">更新后旧密钥立即失效，请同步更新客户端配置。</div>
            </div>
          </div>
          <div class="card-footer">
            <button type="button" class="btn btn-primary btn-sm" id="btn-save-apikey">更新 API Key</button>
          </div>
        </section>

        <!-- 3. 代理配置 -->
        <section class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">代理配置</h3>
              <p class="card-desc">配置全局出站代理与媒体上传下载代理策略</p>
            </div>
          </div>
          <div class="card-body">
            <div class="form-group">
              <label class="checkbox-row">
                <input id="set-proxy-enabled" type="checkbox" ${s.proxy_enabled === true || s.proxy_enabled === 'true' ? 'checked' : ''} />
                <span>启用请求代理</span>
              </label>
            </div>
            <div class="form-group">
              <label class="form-label" for="set-proxy-url">代理地址</label>
              <input id="set-proxy-url" type="text" class="form-control mono" placeholder="http://127.0.0.1:7890" value="${escapeHtml(s.proxy_url || '')}" />
              <div class="form-hint">Docker 下宿主机代理请填写 <code class="mono">http://host.docker.internal:端口</code>（支持 http / https / socks5）。</div>
            </div>
            <div class="form-group">
              <label class="checkbox-row">
                <input id="set-media-proxy-enabled" type="checkbox" ${s.media_proxy_enabled === true || s.media_proxy_enabled === 'true' ? 'checked' : ''} />
                <span>媒体上传下载走代理</span>
              </label>
            </div>
          </div>
          <div class="card-footer">
            <button type="button" class="btn btn-secondary btn-sm" id="btn-test-proxy">测试代理</button>
            <button type="button" class="btn btn-primary btn-sm" id="btn-save-proxy">保存配置</button>
          </div>
        </section>

        <!-- 4. 生成与并发配置 -->
        <section class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">生成与并发配置</h3>
              <p class="card-desc">切换生成引擎模式，控制单账号默认并发、超时与重试次数</p>
            </div>
          </div>
          <div class="card-body">
            <div class="form-group" style="margin-bottom: 12px;">
              <label class="form-label" for="set-generation-engine">生成引擎模式</label>
              <select id="set-generation-engine" class="form-select">
                <option value="canvas" ${(s.generation_engine || 'canvas') === 'canvas' ? 'selected' : ''}>无限画布模式 (canvas · 推荐，短轮询真并发)</option>
                <option value="chat" ${s.generation_engine === 'chat' ? 'selected' : ''}>会话模式 (chat · 每次独立新建会话)</option>
              </select>
            </div>
            <div class="form-row">
              <div class="form-group">
                <label class="form-label" for="set-default-conc">单账号默认并发上限</label>
                <input id="set-default-conc" type="number" min="1" max="50" class="form-control" value="${escapeHtml(s.default_account_concurrency ?? 3)}" />
              </div>
              <div class="form-group">
                <label class="form-label" for="set-max-retries">最大重试次数</label>
                <input id="set-max-retries" type="number" min="0" max="10" class="form-control" value="${escapeHtml(s.max_retries ?? 3)}" />
              </div>
            </div>
            <div class="form-row" style="margin-top: 12px;">
              <div class="form-group">
                <label class="form-label" for="set-image-timeout">图片生成超时 (秒)</label>
                <input id="set-image-timeout" type="number" min="10" class="form-control" value="${escapeHtml(s.image_timeout ?? 300)}" />
              </div>
              <div class="form-group">
                <label class="form-label" for="set-video-timeout">视频生成超时 (秒)</label>
                <input id="set-video-timeout" type="number" min="30" class="form-control" value="${escapeHtml(s.video_timeout ?? 1500)}" />
              </div>
            </div>
            <div class="form-row" style="margin-top: 12px;">
              <div class="form-group">
                <label class="form-label" for="set-queue-timeout">队列等待超时 (秒)</label>
                <input id="set-queue-timeout" type="number" min="10" class="form-control" value="${escapeHtml(s.queue_timeout ?? 1800)}" />
              </div>
              <div class="form-group">
                <label class="form-label" for="set-conv-max-uses">单画布最大复用次数</label>
                <input
                  id="set-conv-max-uses"
                  type="number"
                  min="0"
                  max="10000"
                  class="form-control"
                  value="${escapeHtml(s.generation_engine === 'chat' ? 1 : (s.conversation_max_uses ?? 30))}"
                  ${s.generation_engine === 'chat' ? 'disabled' : ''}
                />
                <div class="form-hint" id="set-conv-max-uses-hint">
                  ${
                    s.generation_engine === 'chat'
                      ? '会话模式下每次请求固定新建独立会话（默认 1）。'
                      : '无限画布模式下达到此次数后自动新建画布（默认 30，填 0 为永久沿用）。'
                  }
                </div>
              </div>
            </div>
          </div>
          <div class="card-footer">
            <button type="button" class="btn btn-primary btn-sm" id="btn-save-generation">保存配置</button>
          </div>
        </section>

        <!-- 5. Token 轮询配置 -->
        <section class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">Token 轮询配置</h3>
              <p class="card-desc">多账号启用时的调度分配策略</p>
            </div>
          </div>
          <div class="card-body">
            <div class="form-group">
              <label class="form-label" for="set-rotation-mode">轮询模式</label>
              <select id="set-rotation-mode" class="form-select">
                <option value="least_loaded" ${s.rotation_mode === 'least_loaded' ? 'selected' : ''}>负载优先 (least_loaded)</option>
                <option value="random" ${s.rotation_mode === 'random' ? 'selected' : ''}>随机轮询 (random)</option>
                <option value="round_robin" ${s.rotation_mode === 'round_robin' ? 'selected' : ''}>顺序轮询 (round_robin)</option>
              </select>
              <div class="form-hint">
                <strong>负载优先</strong>：优先选择当前活跃并发数最低的可用账号；<br />
                <strong>随机轮询</strong>：在可用并发槽位内随机选取账号；<br />
                <strong>顺序轮询</strong>：按账号列表顺序依次轮流分配请求。
              </div>
            </div>
          </div>
          <div class="card-footer">
            <button type="button" class="btn btn-primary btn-sm" id="btn-save-rotation">保存配置</button>
          </div>
        </section>

        <!-- 6. 错误处理配置 -->
        <section class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">错误处理配置</h3>
              <p class="card-desc">异常账号自动熔断保护机制</p>
            </div>
          </div>
          <div class="card-body">
            <div class="form-group">
              <label class="form-label" for="set-error-ban">错误封禁阈值</label>
              <input id="set-error-ban" type="number" min="0" max="100" class="form-control" value="${escapeHtml(s.error_ban_threshold ?? 3)}" />
              <div class="form-hint">
                当单个账号连续请求失败次数达到该阈值时，系统将自动禁用该账号以防止持续报错，需要人工在「Token 管理」中检测并重新启用（设为 0 表示不自动封禁）。
              </div>
            </div>
          </div>
          <div class="card-footer">
            <button type="button" class="btn btn-primary btn-sm" id="btn-save-errors">保存配置</button>
          </div>
        </section>
      </div>
    `;

    bindEvents();
  }

  function generateRandomApiKey() {
    const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
    let suffix = '';
    const bytes = new Uint8Array(32);
    if (window.crypto && window.crypto.getRandomValues) {
      window.crypto.getRandomValues(bytes);
      for (let i = 0; i < bytes.length; i++) suffix += chars[bytes[i] % chars.length];
    } else {
      for (let i = 0; i < 32; i++) suffix += chars[Math.floor(Math.random() * chars.length)];
    }
    return `pavo-${suffix}`;
  }

  function bindEvents() {
    containerEl.querySelector('#btn-toggle-apikey')?.addEventListener('click', () => {
      apiKeyVisible = !apiKeyVisible;
      const input = containerEl.querySelector('#set-current-apikey');
      const btn = containerEl.querySelector('#btn-toggle-apikey');
      if (input) input.type = apiKeyVisible ? 'text' : 'password';
      if (btn) btn.textContent = apiKeyVisible ? '隐藏' : '显示';
    });

    containerEl.querySelector('#btn-copy-apikey')?.addEventListener('click', () => {
      copyText(settingsData.api_key || '', 'API Key 已复制');
    });

    containerEl.querySelector('#btn-gen-apikey')?.addEventListener('click', () => {
      const input = containerEl.querySelector('#set-new-apikey');
      if (input) input.value = generateRandomApiKey();
    });

    containerEl.querySelector('#btn-save-password')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const oldPassword = containerEl.querySelector('#set-old-pass').value;
      const newPassword = containerEl.querySelector('#set-new-pass').value;
      if (!oldPassword || !newPassword) {
        toast('请输入旧密码和新密码', 'warning');
        return;
      }
      if (newPassword.length < 4) {
        toast('新密码长度至少为 4 位', 'warning');
        return;
      }
      btn.disabled = true;
      try {
        await request('/api/admin/settings/password', {
          method: 'PUT',
          body: { old_password: oldPassword, new_password: newPassword },
        });
        toast('密码修改成功', 'success');
        containerEl.querySelector('#set-old-pass').value = '';
        containerEl.querySelector('#set-new-pass').value = '';
      } catch (err) {
        toast(err.message || '修改密码失败', 'error');
      } finally {
        btn.disabled = false;
      }
    });

    containerEl.querySelector('#btn-save-apikey')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const newKey = containerEl.querySelector('#set-new-apikey').value.trim();
      if (!newKey) {
        toast('请输入新的 API Key', 'warning');
        return;
      }
      if (newKey.length < 6) {
        toast('API Key 长度至少为 6 位', 'warning');
        return;
      }
      btn.disabled = true;
      try {
        const res = await request('/api/admin/settings/api-key', {
          method: 'PUT',
          body: { api_key: newKey },
        });
        settingsData.api_key = res?.api_key || newKey;
        toast('API Key 已更新', 'success');
        renderView();
      } catch (err) {
        toast(err.message || '更新 API Key 失败', 'error');
      } finally {
        btn.disabled = false;
      }
    });

    containerEl.querySelector('#btn-test-proxy')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const proxyUrl = containerEl.querySelector('#set-proxy-url').value.trim();
      if (!proxyUrl) {
        toast('请先填写代理地址后再测试', 'warning');
        return;
      }
      btn.disabled = true;
      btn.textContent = '测试中...';
      try {
        const res = await request('/api/admin/settings/proxy/test', {
          method: 'POST',
          body: { proxy_url: proxyUrl },
        });
        if (res?.ok) {
          const ms = res.latency_ms ? ` (${Math.round(res.latency_ms)}ms)` : '';
          toast(`${res.message || '代理连通性测试成功'}${ms}`, 'success');
        } else {
          toast(res?.message || '代理测试失败', 'error');
        }
      } catch (err) {
        toast(err.message || '代理测试失败', 'error');
      } finally {
        btn.disabled = false;
        btn.textContent = '测试代理';
      }
    });

    containerEl.querySelector('#btn-save-proxy')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const payload = {
        proxy_enabled: containerEl.querySelector('#set-proxy-enabled').checked,
        proxy_url: containerEl.querySelector('#set-proxy-url').value.trim(),
        media_proxy_enabled: containerEl.querySelector('#set-media-proxy-enabled').checked,
      };
      btn.disabled = true;
      try {
        await request('/api/admin/settings/proxy', { method: 'PUT', body: payload });
        Object.assign(settingsData, payload);
        toast('代理配置已保存', 'success');
      } catch (err) {
        toast(err.message || '保存代理配置失败', 'error');
      } finally {
        btn.disabled = false;
      }
    });

    containerEl.querySelector('#set-generation-engine')?.addEventListener('change', (e) => {
      const engine = e.target.value === 'chat' ? 'chat' : 'canvas';
      const maxInput = containerEl.querySelector('#set-conv-max-uses');
      const hintEl = containerEl.querySelector('#set-conv-max-uses-hint');
      if (maxInput) {
        if (engine === 'chat') {
          maxInput.value = '1';
          maxInput.disabled = true;
        } else {
          maxInput.disabled = false;
          maxInput.value = String(settingsData.conversation_max_uses ?? 30);
        }
      }
      if (hintEl) {
        hintEl.textContent =
          engine === 'chat'
            ? '会话模式下每次请求固定新建独立会话（默认 1）。'
            : '无限画布模式下达到此次数后自动新建画布（默认 30，填 0 为永久沿用）。';
      }
    });

    containerEl.querySelector('#btn-save-generation')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const engine = containerEl.querySelector('#set-generation-engine')?.value === 'chat' ? 'chat' : 'canvas';
      let convMaxUses = Number(settingsData.conversation_max_uses ?? 30);
      if (engine === 'canvas') {
        const convMaxRaw = containerEl.querySelector('#set-conv-max-uses').value.trim();
        convMaxUses = convMaxRaw === '' ? 30 : Number(convMaxRaw);
        if (Number.isNaN(convMaxUses) || convMaxUses < 0 || convMaxUses > 10000) {
          toast('单画布最大复用次数需在 0 ~ 10000 之间', 'warning');
          return;
        }
      }
      const payload = {
        generation_engine: engine,
        default_account_concurrency: Number(containerEl.querySelector('#set-default-conc').value) || 3,
        conversation_max_uses: convMaxUses,
        image_timeout: Number(containerEl.querySelector('#set-image-timeout').value) || 300,
        video_timeout: Number(containerEl.querySelector('#set-video-timeout').value) || 1500,
        queue_timeout: Number(containerEl.querySelector('#set-queue-timeout').value) || 1800,
        max_retries: Number(containerEl.querySelector('#set-max-retries').value ?? 3),
      };
      btn.disabled = true;
      try {
        await request('/api/admin/settings/generation', { method: 'PUT', body: payload });
        Object.assign(settingsData, payload);
        toast('生成与并发配置已保存', 'success');
      } catch (err) {
        toast(err.message || '保存失败', 'error');
      } finally {
        btn.disabled = false;
      }
    });

    containerEl.querySelector('#btn-save-rotation')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const payload = {
        rotation_mode: containerEl.querySelector('#set-rotation-mode').value,
      };
      btn.disabled = true;
      try {
        await request('/api/admin/settings/rotation', { method: 'PUT', body: payload });
        Object.assign(settingsData, payload);
        toast('轮询配置已保存', 'success');
      } catch (err) {
        toast(err.message || '保存失败', 'error');
      } finally {
        btn.disabled = false;
      }
    });

    containerEl.querySelector('#btn-save-errors')?.addEventListener('click', async (e) => {
      const btn = e.currentTarget;
      const payload = {
        error_ban_threshold: Number(containerEl.querySelector('#set-error-ban').value ?? 3),
      };
      btn.disabled = true;
      try {
        await request('/api/admin/settings/errors', { method: 'PUT', body: payload });
        Object.assign(settingsData, payload);
        toast('错误处理配置已保存', 'success');
      } catch (err) {
        toast(err.message || '保存失败', 'error');
      } finally {
        btn.disabled = false;
      }
    });
  }

  global.PavoPages.settings = {
    render(container) {
      containerEl = container;
      loadSettings();
    },
    unmount() {
      containerEl = null;
    },
  };
})(window);

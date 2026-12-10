/*
 * Pavo2API 在线测试页面模块 (window.PavoPages.playground)
 * 核心职责：
 * 1. 支持生图 (generate_image)、文生/全能参考视频 (omni_to_video) 与首尾帧视频 (frames_to_video) 模式切换；
 * 2. 支持本地文件直传 (/api/admin/playground/upload) 与 URL 粘贴，首尾帧模式明确区分首帧与尾帧；
 * 3. 通过 fetch 读取 /api/admin/playground/generate SSE 流，实时展示阶段进度、心跳日志与最终媒体预览/下载；
 * 4. 切换 Tab 时保持后台 SSE 连接不断开，支持断流后自动对账/续订（/api/admin/queue/{task_id} 与 /stream）及刷新恢复。
 */
(function (global) {
  'use strict';

  const { request, toast, escapeHtml, copyText } = global.PavoAPI;

  const RATIOS = ['auto', '9:16', '2:3', '3:4', '1:1', '4:3', '3:2', '16:9', '21:9'];
  const STORAGE_KEY = 'pavo_playground_task_id';

  let containerEl = null;
  let activeAbortCtrl = null;
  let reconcileInFlight = false;

  let state = {
    mode: 'generate_image', // generate_image | omni_to_video | frames_to_video
    prompt: '',
    ratio: '9:16',
    resolution: 'hd',
    duration: 4,
    sound: true,
    accountId: '',
    accounts: [],
    // 用于 generate_image 和 omni_to_video 的参考图/音频列表
    refImages: [], // [{ url, meta_data?, name? }]
    refAudios: [], // [{ url, meta_data?, name? }]
    // 用于 frames_to_video 的首帧 / 尾帧
    firstFrame: null, // { url, meta_data?, name? } | null
    lastFrame: null, // { url, meta_data?, name? } | null
    uploadingSlot: '',
    running: false,
    userCancelled: false,
    processedEventCount: 0,
    currentTaskId: '',
    progress: 0,
    stageText: '等待开始',
    heartbeats: 0,
    logs: [],
    result: null,
    errorMsg: '',
  };

  function isSafeMediaUrl(url) {
    if (typeof url !== 'string') return false;
    const trimmed = url.trim();
    return /^https?:\/\//i.test(trimmed) || /^data:(image|video|audio)\//i.test(trimmed);
  }

  function nowClock() {
    const d = new Date();
    const pad = (n) => String(n).padStart(2, '0');
    return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function pushLog(msg) {
    state.logs.push(`[${nowClock()}] ${msg}`);
    if (state.logs.length > 200) {
      state.logs = state.logs.slice(-150);
    }
    const streamEl = containerEl?.querySelector('#pg-log-stream');
    if (streamEl) {
      streamEl.innerHTML = state.logs.map((line) => `<div class="log-line">${escapeHtml(line)}</div>`).join('');
      streamEl.scrollTop = streamEl.scrollHeight;
    }
  }

  function updateProgressUI() {
    if (!containerEl) return;
    const bar = containerEl.querySelector('#pg-progress-fill');
    const stageEl = containerEl.querySelector('#pg-stage-text');
    const pctEl = containerEl.querySelector('#pg-progress-pct');
    const hbEl = containerEl.querySelector('#pg-hb-count');
    if (bar) bar.style.width = `${state.progress}%`;
    if (stageEl) stageEl.textContent = state.stageText;
    if (pctEl) pctEl.textContent = `${state.progress}%`;
    if (hbEl) hbEl.textContent = `心跳 ${state.heartbeats}`;
  }

  async function loadAccounts() {
    try {
      const list = await request('/api/admin/tokens');
      if (!containerEl) return;
      syncFormValuesFromDom();
      state.accounts = Array.isArray(list) ? list : list?.items || [];
      renderView();
    } catch (err) {
      if (err && err.status === 401) return;
      // 加载账号下拉失败不阻断测试页基本渲染
    }
  }

  async function uploadMediaFile(file) {
    const fd = new FormData();
    fd.append('file', file);
    if (state.accountId) {
      fd.append('account_id', String(state.accountId));
    }
    const res = await request('/api/admin/playground/upload', {
      method: 'POST',
      body: fd,
    });
    return {
      url: res.url,
      meta_data: res.meta_data || {},
      name: file.name,
    };
  }

  function serializeMediaItem(item) {
    if (!item) return null;
    if (item.meta_data && Object.keys(item.meta_data).length > 0) {
      return { url: item.url, meta_data: item.meta_data };
    }
    return item.url;
  }

  function syncFormValuesFromDom() {
    if (!containerEl) return;
    const promptEl = containerEl.querySelector('#pg-prompt');
    const ratioEl = containerEl.querySelector('#pg-ratio');
    const resEl = containerEl.querySelector('#pg-resolution');
    const durEl = containerEl.querySelector('#pg-duration');
    const soundEl = containerEl.querySelector('#pg-sound');
    const accEl = containerEl.querySelector('#pg-account');

    if (promptEl) state.prompt = promptEl.value;
    if (ratioEl) state.ratio = ratioEl.value;
    if (resEl && state.mode === 'generate_image') state.resolution = resEl.value;
    if (durEl) state.duration = Number(durEl.value) || 4;
    if (soundEl) state.sound = Boolean(soundEl.checked);
    if (accEl) state.accountId = accEl.value;
  }

  function handleModeSwitch(nextMode) {
    syncFormValuesFromDom();
    state.mode = nextMode;
    if (nextMode === 'generate_image' && state.ratio === 'auto') {
      state.ratio = '9:16';
    } else if (nextMode !== 'generate_image' && state.ratio === '9:16') {
      state.ratio = 'auto';
    }
    renderView();
  }

  async function handleFileSelection(slot, fileList) {
    const files = Array.from(fileList || []);
    if (!files.length) return;

    syncFormValuesFromDom();
    state.uploadingSlot = slot;
    renderView();

    try {
      for (const f of files) {
        const uploaded = await uploadMediaFile(f);
        if (slot === 'first') {
          state.firstFrame = uploaded;
        } else if (slot === 'last') {
          state.lastFrame = uploaded;
        } else if (slot === 'audio') {
          state.refAudios.push(uploaded);
        } else {
          state.refImages.push(uploaded);
        }
      }
      toast('媒体上传成功', 'success');
    } catch (err) {
      if (err && err.status === 401) return;
      toast(err.message || '媒体上传失败', 'error');
    } finally {
      state.uploadingSlot = '';
      renderView();
    }
  }

  function handleAddUrl(slot, rawUrl) {
    const u = (rawUrl || '').trim();
    if (!u) return;
    if (!/^https?:\/\//i.test(u) && !/^data:/i.test(u)) {
      toast('请输入有效的 http(s):// 或 data: 媒体地址', 'warning');
      return;
    }
    syncFormValuesFromDom();
    const item = { url: u, name: u };
    if (slot === 'first') {
      state.firstFrame = item;
    } else if (slot === 'last') {
      state.lastFrame = item;
    } else if (slot === 'audio') {
      state.refAudios.push(item);
    } else {
      state.refImages.push(item);
    }
    renderView();
  }

  async function handleCancelCurrent() {
    const taskId = state.currentTaskId;
    state.userCancelled = true;
    try {
      sessionStorage.removeItem(STORAGE_KEY);
    } catch (_) {
      // 忽略存储异常
    }
    if (activeAbortCtrl) {
      activeAbortCtrl.abort();
      activeAbortCtrl = null;
    }
    if (taskId) {
      try {
        await request(`/api/admin/queue/${encodeURIComponent(taskId)}/cancel`, { method: 'POST' });
      } catch (_) {
        // 忽略取消异常
      }
    }
    state.running = false;
    state.stageText = '已取消';
    state.errorMsg = '任务已取消';
    pushLog('任务已取消');
    if (containerEl) renderView();
  }

  function persistTaskId(taskId) {
    if (!taskId) return;
    state.currentTaskId = taskId;
    try {
      sessionStorage.setItem(STORAGE_KEY, taskId);
    } catch (_) {
      // 忽略存储异常
    }
  }

  function handleSseFrame(eventName, data, silent = false) {
    const type = eventName || data.type || 'message';
    if (data.task_id) {
      persistTaskId(data.task_id);
    }
    if (typeof data.progress === 'number') {
      state.progress = Math.max(0, Math.min(100, data.progress));
    }
    if (typeof data.heartbeats === 'number') {
      state.heartbeats = data.heartbeats;
    }

    let isTerminal = false;

    switch (type) {
      case 'queued':
        state.stageText = `排队中 (位置 #${data.queue_position ?? '-'})`;
        if (!silent) pushLog(`任务已入队 task_id=${data.task_id || '-'}，队列位置 #${data.queue_position ?? '-'}`);
        break;
      case 'status': {
        const stageMap = {
          uploading: '正在上传参考媒体...',
          creating_conversation: '正在创建会话...',
          generating: '正在生成中...',
        };
        state.stageText = stageMap[data.stage] || `执行阶段: ${data.stage || '-'}`;
        if (!silent) pushLog(`[${data.account_name || '调度器'}] ${state.stageText}`);
        break;
      }
      case 'generationstart':
        state.stageText = '上游已开始生成';
        if (!silent) pushLog('上游事件 GenerationStart');
        break;
      case 'heartbeat':
        state.stageText = `生成中 (心跳 #${state.heartbeats})`;
        if (!silent) pushLog(`上游心跳 #${state.heartbeats} · 已耗时 ${data.elapsed ?? '-'}s`);
        break;
      case 'message':
        if (data.content && !silent) {
          pushLog(`文本消息: ${data.content}`);
        }
        break;
      case 'generation_success':
        state.stageText = '媒体已生成，收尾中...';
        if (!silent) pushLog(`GenerationSuccess 收到 ${(data.urls || []).length} 个结果`);
        break;
      case 'retry':
        state.stageText = `失败切换重试 (#${data.retries ?? 1})`;
        if (!silent) pushLog(`账号执行异常，准备切换重试: ${data.error || ''}`);
        break;
      case 'completed':
        isTerminal = true;
        state.progress = 100;
        state.stageText = '生成完成';
        state.result = data.result || {};
        state.errorMsg = '';
        state.running = false;
        if (!silent) pushLog(`生成完成，总耗时 ${data.elapsed_seconds ?? data.result?.elapsed ?? '-'}s`);
        break;
      case 'cancelled':
        isTerminal = true;
        state.stageText = '任务已取消';
        state.errorMsg = data.error || '任务已取消';
        state.running = false;
        if (!silent) pushLog(`任务已取消: ${state.errorMsg}`);
        break;
      case 'error':
        isTerminal = true;
        state.stageText = '生成失败';
        state.errorMsg = data.error || '未知错误';
        state.running = false;
        if (!silent) pushLog(`错误: ${state.errorMsg}`);
        break;
      default:
        break;
    }

    if (isTerminal) {
      if (containerEl) renderView();
    } else {
      updateProgressUI();
    }
    return isTerminal;
  }

  async function consumeSseStream(resp, { skipCount = 0 } = {}) {
    if (!resp.body) {
      throw new Error('浏览器不支持流式响应读取');
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';
    let receivedTerminal = false;
    let streamIdx = 0;

    function processBlock(rawBlock) {
      if (!rawBlock.trim()) return;
      const lines = rawBlock.split('\n');
      let eventName = '';
      const dataLines = [];
      let isCommentPing = false;

      for (const line of lines) {
        if (line.startsWith(':')) {
          isCommentPing = true;
          continue;
        }
        if (line.startsWith('event:')) {
          eventName = line.slice(6).trim();
        } else if (line.startsWith('data:')) {
          dataLines.push(line.slice(5).trim());
        }
      }

      if (isCommentPing && !dataLines.length) {
        if (skipCount === 0) {
          pushLog('SSE 保活 (: ping)');
        }
        return;
      }

      if (dataLines.length) {
        const rawData = dataLines.join('\n');
        try {
          const parsed = JSON.parse(rawData);
          const isReplaySkip = streamIdx < skipCount;
          streamIdx += 1;
          state.processedEventCount = Math.max(state.processedEventCount, streamIdx);
          if (handleSseFrame(eventName, parsed, isReplaySkip)) {
            receivedTerminal = true;
          }
        } catch (_) {
          if (skipCount === 0) {
            pushLog(`收到原始数据: ${rawData}`);
          }
        }
      }
    }

    while (true) {
      const { done, value } = await reader.read();
      if (value) {
        buffer += decoder.decode(value, { stream: true });
      }
      if (done) {
        buffer += decoder.decode();
      }
      buffer = buffer.replace(/\r\n/g, '\n');

      let idx;
      while ((idx = buffer.indexOf('\n\n')) !== -1) {
        const rawBlock = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        processBlock(rawBlock);
      }

      if (done) {
        if (buffer.trim()) {
          processBlock(buffer);
          buffer = '';
        }
        break;
      }
    }

    return { receivedTerminal };
  }

  function applyTerminalTaskSnapshot(task) {
    if (!task) return;
    persistTaskId(task.task_id);
    if (task.operation_type === 'video' && state.mode === 'generate_image') {
      state.mode = task.result?.mode || 'omni_to_video';
    }
    if (task.prompt && !state.prompt) {
      state.prompt = task.prompt;
    }
    state.heartbeats = Number(task.heartbeats || state.heartbeats || 0);
    state.running = false;

    if (task.status === 'completed') {
      state.progress = 100;
      state.stageText = '生成完成';
      state.result = task.result || {};
      state.errorMsg = '';
      pushLog(`已同步完成结果，总耗时 ${task.elapsed_seconds ?? task.result?.elapsed ?? '-'}s`);
    } else if (task.status === 'cancelled') {
      state.progress = Number(task.progress || state.progress || 0);
      state.stageText = '任务已取消';
      state.errorMsg = task.error || '任务已取消';
      pushLog(`任务已取消: ${state.errorMsg}`);
    } else {
      state.progress = Number(task.progress || state.progress || 0);
      state.stageText = '生成失败';
      state.errorMsg = task.error || '任务执行失败';
      pushLog(`任务失败: ${state.errorMsg}`);
    }
    if (containerEl) renderView();
  }

  async function reconcileOrResumeTask(taskId, depth = 0) {
    if (!taskId || state.userCancelled || reconcileInFlight) return;
    reconcileInFlight = true;
    try {
      let task = null;
      try {
        task = await request(`/api/admin/queue/${encodeURIComponent(taskId)}`, {
          skipAuthRedirect: true,
        });
      } catch (err) {
        if (err && err.status === 404) {
          try {
            sessionStorage.removeItem(STORAGE_KEY);
          } catch (_) {
            // 忽略存储异常
          }
          state.running = false;
          if (containerEl) renderView();
          return;
        }
        throw err;
      }

      if (!task) return;
      if (task.status === 'completed' || task.status === 'failed' || task.status === 'cancelled') {
        applyTerminalTaskSnapshot(task);
        return;
      }

      // 任务仍在排队或执行中：更新状态并续订 SSE 流
      persistTaskId(task.task_id);
      if (task.operation_type === 'video' && state.mode === 'generate_image') {
        state.mode = task.result?.mode || 'omni_to_video';
      }
      if (task.prompt && !state.prompt) {
        state.prompt = task.prompt;
      }
      state.running = true;
      state.progress = Math.max(state.progress, Number(task.progress || 0));
      state.heartbeats = Math.max(state.heartbeats, Number(task.heartbeats || 0));
      state.stageText = task.status === 'queued' ? '排队中...' : `后台执行中 (${task.stage || 'generating'})`;
      if (containerEl) renderView();

      let receivedTerminal = false;
      if (depth < 3) {
        activeAbortCtrl = new AbortController();
        try {
          const resp = await fetch(`/api/admin/queue/${encodeURIComponent(taskId)}/stream`, {
            method: 'GET',
            credentials: 'same-origin',
            signal: activeAbortCtrl.signal,
          });
          if (resp.status === 401) {
            window.location.href = '/login';
            return;
          }
          if (resp.ok) {
            const res = await consumeSseStream(resp, { skipCount: state.processedEventCount });
            receivedTerminal = res.receivedTerminal;
          }
        } catch (streamErr) {
          if (streamErr && streamErr.name === 'AbortError' && state.userCancelled) {
            return;
          }
        } finally {
          activeAbortCtrl = null;
        }
      }

      if (!receivedTerminal && !state.userCancelled) {
        reconcileInFlight = false;
        await new Promise((r) => setTimeout(r, depth < 3 ? 1000 : 2000));
        if (depth < 600) {
          await reconcileOrResumeTask(taskId, depth + 1);
        } else {
          state.running = false;
          if (containerEl) renderView();
        }
      }
    } catch (err) {
      if (err && err.status === 401) {
        window.location.href = '/login';
        return;
      }
      state.running = false;
      state.stageText = '状态同步失败';
      state.errorMsg = err?.message || '无法同步任务状态';
      pushLog(`状态同步异常: ${state.errorMsg}`);
      if (containerEl) renderView();
    } finally {
      reconcileInFlight = false;
    }
  }

  async function handleGenerate() {
    if (state.running) return;
    syncFormValuesFromDom();

    const isVideo = state.mode !== 'generate_image';
    if (!isVideo && !state.prompt.trim()) {
      toast('生图模式下提示词不能为空', 'warning');
      return;
    }
    if (state.mode === 'frames_to_video' && !state.firstFrame) {
      toast('首尾帧视频模式请至少提供「首帧」图片', 'warning');
      return;
    }
    if (state.mode === 'omni_to_video' && !state.prompt.trim() && !state.refImages.length) {
      toast('请输入视频提示词或添加参考图片', 'warning');
      return;
    }

    let imagesPayload = null;
    let audiosPayload = null;

    if (state.mode === 'frames_to_video') {
      const frames = [state.firstFrame, state.lastFrame].filter(Boolean).map(serializeMediaItem);
      imagesPayload = frames.length ? frames : null;
    } else {
      const imgs = state.refImages.map(serializeMediaItem).filter(Boolean);
      imagesPayload = imgs.length ? imgs : null;
      if (state.mode === 'omni_to_video') {
        const auds = state.refAudios.map(serializeMediaItem).filter(Boolean);
        audiosPayload = auds.length ? auds : null;
      }
    }

    const body = {
      operation_type: isVideo ? 'video' : 'image',
      prompt: state.prompt,
      mode: isVideo ? state.mode : 'generate_image',
      ratio: state.ratio,
      resolution: isVideo ? 'hd' : state.resolution,
      duration: state.duration,
      sound: state.sound,
      images: imagesPayload,
      audios: audiosPayload,
      account_id: state.accountId ? Number(state.accountId) : null,
    };

    state.running = true;
    state.userCancelled = false;
    state.processedEventCount = 0;
    state.currentTaskId = '';
    state.progress = 2;
    state.stageText = '提交任务中...';
    state.heartbeats = 0;
    state.logs = [];
    state.result = null;
    state.errorMsg = '';
    try {
      sessionStorage.removeItem(STORAGE_KEY);
    } catch (_) {
      // 忽略存储异常
    }
    renderView();
    pushLog(`提交任务: operation=${body.operation_type}, mode=${body.mode}, ratio=${body.ratio}, resolution=${body.resolution}`);

    activeAbortCtrl = new AbortController();
    let receivedTerminal = false;

    try {
      const resp = await fetch('/api/admin/playground/generate', {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: activeAbortCtrl.signal,
      });

      if (resp.status === 401) {
        window.location.href = '/login';
        return;
      }

      if (!resp.ok) {
        let errText = `HTTP ${resp.status}`;
        try {
          const errJson = await resp.json();
          errText = errJson.detail || errJson.message || errText;
        } catch (_) {
          const txt = await resp.text().catch(() => '');
          if (txt) errText = txt;
        }
        throw new Error(errText);
      }

      const streamRes = await consumeSseStream(resp, { skipCount: 0 });
      receivedTerminal = streamRes.receivedTerminal;
    } catch (err) {
      if (err && err.name === 'AbortError' && state.userCancelled) {
        return;
      }
      if (state.currentTaskId && !state.userCancelled) {
        pushLog(`SSE 流提前中断 (${err?.message || '网络中断'})，正在向后端同步任务状态...`);
      } else {
        state.errorMsg = err?.message || '生成请求失败';
        state.stageText = '请求失败';
        pushLog(`异常: ${state.errorMsg}`);
        toast(state.errorMsg, 'error');
      }
    } finally {
      activeAbortCtrl = null;
    }

    if (!receivedTerminal && state.currentTaskId && !state.userCancelled) {
      await reconcileOrResumeTask(state.currentTaskId, 0);
    } else {
      state.running = false;
      if (containerEl) renderView();
    }
  }

  function renderFramePicker(slot, title, requiredHint, item) {
    const inputId = `pg-file-${slot}`;
    const urlInputId = `pg-url-${slot}`;
    const isUploading = state.uploadingSlot === slot;

    return `
      <div style="border: 1px solid var(--border); border-radius: var(--radius); padding: 12px; background: var(--surface-subtle);">
        <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 8px;">
          <span style="font-weight: 600; font-size: 13px;">${escapeHtml(title)} <span class="text-muted" style="font-weight: 400;">(${escapeHtml(requiredHint)})</span></span>
          ${item ? `<button type="button" class="btn btn-ghost btn-xs text-red" data-clear-slot="${slot}">清除</button>` : ''}
        </div>
        ${
          item && isSafeMediaUrl(item.url)
            ? `
              <div style="display: flex; align-items: center; gap: 10px; margin-bottom: 8px;">
                <img class="media-thumb" src="${escapeHtml(item.url)}" alt="${escapeHtml(title)}" />
                <div class="truncate cell-sub mono" style="flex: 1; margin: 0;" title="${escapeHtml(item.url)}">${escapeHtml(item.name || item.url)}</div>
              </div>
            `
            : ''
        }
        <div class="input-with-action" style="margin-bottom: 8px;">
          <input id="${urlInputId}" type="text" class="form-control form-control-sm" placeholder="粘贴图片 URL..." />
          <button type="button" class="btn btn-secondary btn-sm" data-add-url-slot="${slot}">使用 URL</button>
        </div>
        <div>
          <label class="btn btn-secondary btn-sm" for="${inputId}" style="cursor: pointer;">
            ${isUploading ? '上传中...' : '本地上传图片'}
          </label>
          <input id="${inputId}" type="file" accept="image/*" style="display: none;" data-upload-slot="${slot}" ${isUploading ? 'disabled' : ''} />
        </div>
      </div>
    `;
  }

  function renderMediaSection() {
    if (state.mode === 'frames_to_video') {
      return `
        <div class="form-group">
          <label class="form-label">首尾帧图片</label>
          <div class="form-row">
            ${renderFramePicker('first', '首帧', '必填', state.firstFrame)}
            ${renderFramePicker('last', '尾帧', '可选', state.lastFrame)}
          </div>
        </div>
      `;
    }

    const isVideo = state.mode === 'omni_to_video';
    const uploadingImg = state.uploadingSlot === 'ref_image';
    const uploadingAud = state.uploadingSlot === 'audio';

    return `
      <div class="form-group">
        <label class="form-label">参考图片 (可选)</label>
        <div class="input-with-action" style="margin-bottom: 8px;">
          <input id="pg-url-ref_image" type="text" class="form-control form-control-sm" placeholder="粘贴参考图 URL 后点击添加..." />
          <button type="button" class="btn btn-secondary btn-sm" data-add-url-slot="ref_image">添加 URL</button>
          <label class="btn btn-secondary btn-sm" for="pg-file-ref_image" style="cursor: pointer;">
            ${uploadingImg ? '上传中...' : '本地上传'}
          </label>
          <input id="pg-file-ref_image" type="file" accept="image/*" multiple style="display: none;" data-upload-slot="ref_image" ${uploadingImg ? 'disabled' : ''} />
        </div>
        ${
          state.refImages.length
            ? `
              <div style="display: flex; flex-wrap: wrap; gap: 8px;">
                ${state.refImages
                  .map(
                    (img, idx) => `
                    <div style="position: relative; border: 1px solid var(--border); border-radius: 6px; padding: 4px; background: var(--surface);">
                      ${
                        isSafeMediaUrl(img.url)
                          ? `<img class="media-thumb" src="${escapeHtml(img.url)}" alt="参考图 ${idx + 1}" />`
                          : `<div class="media-thumb" style="display:flex;align-items:center;justify-content:center;font-size:11px;">图片</div>`
                      }
                      <button type="button" class="btn btn-danger btn-xs" style="position: absolute; top: 2px; right: 2px; height: 20px; padding: 0 5px;" data-remove-img="${idx}">&times;</button>
                    </div>
                  `
                  )
                  .join('')}
              </div>
            `
            : '<div class="form-hint">支持上传本地图片或粘贴网络 URL 作为图生图/全能参考图。</div>'
        }
      </div>
      ${
        isVideo
          ? `
            <div class="form-group">
              <label class="form-label">参考音频 (可选，omni_to_video 支持)</label>
              <div class="input-with-action" style="margin-bottom: 6px;">
                <input id="pg-url-audio" type="text" class="form-control form-control-sm" placeholder="粘贴音频 URL..." />
                <button type="button" class="btn btn-secondary btn-sm" data-add-url-slot="audio">添加 URL</button>
                <label class="btn btn-secondary btn-sm" for="pg-file-audio" style="cursor: pointer;">
                  ${uploadingAud ? '上传中...' : '上传音频'}
                </label>
                <input id="pg-file-audio" type="file" accept="audio/*" style="display: none;" data-upload-slot="audio" ${uploadingAud ? 'disabled' : ''} />
              </div>
              ${
                state.refAudios.length
                  ? state.refAudios
                      .map(
                        (a, idx) => `
                        <div style="display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 6px 10px; border: 1px solid var(--border); border-radius: 6px; margin-top: 6px;">
                          <span class="mono truncate" style="font-size: 12px;">${escapeHtml(a.name || a.url)}</span>
                          <button type="button" class="btn btn-danger btn-xs" data-remove-audio="${idx}">移除</button>
                        </div>
                      `
                      )
                      .join('')
                  : ''
              }
            </div>
          `
          : ''
      }
    `;
  }

  function renderResultPreview() {
    if (state.errorMsg) {
      return `
        <div class="alert-box alert-error-box">
          <strong>执行异常：</strong>${escapeHtml(state.errorMsg)}
        </div>
      `;
    }

    if (!state.result) {
      return `
        <div class="empty-state" style="padding: 36px 16px;">
          <div class="empty-state-title">${state.running ? '正在生成中，请稍候...' : '尚无生成结果'}</div>
          <div class="empty-state-desc">在左侧填写参数并点击「开始生成」，SSE 实时进度与成品将显示于此。</div>
        </div>
      `;
    }

    const r = state.result;
    const isVideo = state.mode !== 'generate_image';
    const videoUrls = (Array.isArray(r.video_urls) && r.video_urls.length ? r.video_urls : isVideo ? r.urls || [] : []).filter(
      isSafeMediaUrl
    );
    const imageUrls = (Array.isArray(r.image_urls) && r.image_urls.length ? r.image_urls : !isVideo ? r.urls || [] : []).filter(
      isSafeMediaUrl
    );
    const thumbs = (Array.isArray(r.thumbnail_urls) ? r.thumbnail_urls : []).filter(isSafeMediaUrl);

    const blocks = [
      ...videoUrls.map(
        (u, idx) => `
          <div class="media-preview-box" style="margin-bottom: 14px;">
            <video controls autoplay loop playsinline ${thumbs[idx] ? `poster="${escapeHtml(thumbs[idx])}"` : ''} src="${escapeHtml(u)}"></video>
            <div class="btn-group">
              <a class="btn btn-primary btn-sm" href="${escapeHtml(u)}" download="pavo-video-${idx + 1}.mp4" target="_blank" rel="noopener noreferrer">下载视频</a>
              <button type="button" class="btn btn-secondary btn-sm" data-copy-result-url="${escapeHtml(u)}">复制链接</button>
            </div>
          </div>
        `
      ),
      ...imageUrls.map(
        (u, idx) => `
          <div class="media-preview-box" style="margin-bottom: 14px;">
            <img src="${escapeHtml(u)}" alt="生成图片 ${idx + 1}" />
            <div class="btn-group">
              <a class="btn btn-primary btn-sm" href="${escapeHtml(u)}" download="pavo-image-${idx + 1}.png" target="_blank" rel="noopener noreferrer">下载图片</a>
              <button type="button" class="btn btn-secondary btn-sm" data-copy-result-url="${escapeHtml(u)}">复制链接</button>
            </div>
          </div>
        `
      ),
    ].join('');

    const textBlock = r.text
      ? `<div class="alert-box alert-info-box" style="white-space: pre-wrap;">${escapeHtml(r.text)}</div>`
      : '';

    return `${blocks}${textBlock || (!blocks ? '<div class="empty-state">生成完成，但未返回媒体链接。</div>' : '')}`;
  }

  function renderView() {
    if (!containerEl) return;
    const isVideo = state.mode !== 'generate_image';

    const eligibleAccounts = state.accounts.filter((a) => a.enabled && !a.is_expired);

    containerEl.innerHTML = `
      <div class="split-layout">
        <!-- 左侧参数配置面板 -->
        <section class="card">
          <div class="card-header">
            <div>
              <h3 class="card-title">在线生成测试</h3>
              <p class="card-desc">直连调度器 SSE 流，验证账号池与媒体生成链路</p>
            </div>
          </div>
          <div class="card-body">
            <div class="form-group">
              <label class="form-label">生成模式</label>
              <div class="segmented-control" style="width: 100%; display: grid; grid-template-columns: repeat(3, 1fr);">
                <button type="button" class="seg-btn ${state.mode === 'generate_image' ? 'active' : ''}" data-mode="generate_image">生成图片</button>
                <button type="button" class="seg-btn ${state.mode === 'omni_to_video' ? 'active' : ''}" data-mode="omni_to_video">全能参考视频</button>
                <button type="button" class="seg-btn ${state.mode === 'frames_to_video' ? 'active' : ''}" data-mode="frames_to_video">首尾帧视频</button>
              </div>
            </div>

            <div class="form-group">
              <label class="form-label" for="pg-prompt">
                提示词 ${state.mode === 'frames_to_video' ? '<span class="text-muted">(可选)</span>' : '<span class="text-red">*</span>'}
              </label>
              <textarea
                id="pg-prompt"
                class="form-textarea"
                placeholder="${isVideo ? '描述视频镜头、动作与氛围...' : '描述你想要生成的画面内容...'}"
              >${escapeHtml(state.prompt)}</textarea>
            </div>

            <div class="form-row" style="margin-bottom: 14px;">
              <div class="form-group">
                <label class="form-label" for="pg-ratio">画幅比例 (ratio)</label>
                <select id="pg-ratio" class="form-select">
                  ${RATIOS.map((r) => `<option value="${r}" ${state.ratio === r ? 'selected' : ''}>${r}</option>`).join('')}
                </select>
              </div>
              <div class="form-group">
                <label class="form-label" for="pg-resolution">分辨率 (resolution)</label>
                ${
                  isVideo
                    ? `<select id="pg-resolution" class="form-select" disabled>
                        <option value="hd" selected>默认 (720P，视频不可调)</option>
                      </select>`
                    : `<select id="pg-resolution" class="form-select">
                        <option value="sd" ${state.resolution === 'sd' ? 'selected' : ''}>sd (1K)</option>
                        <option value="hd" ${state.resolution === 'hd' ? 'selected' : ''}>hd (2K)</option>
                        <option value="uhd" ${state.resolution === 'uhd' ? 'selected' : ''}>uhd (4K)</option>
                      </select>`
                }
              </div>
            </div>

            ${
              isVideo
                ? `
                  <div class="form-row" style="margin-bottom: 14px;">
                    <div class="form-group">
                      <label class="form-label" for="pg-duration">视频时长 (秒)</label>
                      <select id="pg-duration" class="form-select">
                        ${[4, 5, 8, 10].map((sec) => `<option value="${sec}" ${Number(state.duration) === sec ? 'selected' : ''}>${sec} 秒</option>`).join('')}
                      </select>
                    </div>
                    <div class="form-group" style="display: flex; align-items: flex-end; padding-bottom: 6px;">
                      <label class="checkbox-row">
                        <input id="pg-sound" type="checkbox" ${state.sound ? 'checked' : ''} />
                        <span>生成视频音频 (sound)</span>
                      </label>
                    </div>
                  </div>
                `
                : ''
            }

            <div class="form-group">
              <label class="form-label" for="pg-account">指定账号</label>
              <select id="pg-account" class="form-select">
                <option value="" ${state.accountId === '' ? 'selected' : ''}>自动轮询分配 (默认)</option>
                ${eligibleAccounts
                  .map(
                    (acc) =>
                      `<option value="${acc.id}" ${String(state.accountId) === String(acc.id) ? 'selected' : ''}>${escapeHtml(acc.name || `账号 #${acc.id}`)} (${escapeHtml(acc.jwt_sub || '-')})</option>`
                  )
                  .join('')}
              </select>
            </div>

            ${renderMediaSection()}
          </div>
          <div class="card-footer">
            ${
              state.running
                ? `<button type="button" class="btn btn-danger-solid" id="pg-cancel-btn">取消任务</button>`
                : ''
            }
            <button type="button" class="btn btn-primary" id="pg-run-btn" ${state.running ? 'disabled' : ''}>
              ${state.running ? '生成中...' : '开始生成'}
            </button>
          </div>
        </section>

        <!-- 右侧实时预览与 SSE 日志 -->
        <div style="display: flex; flex-direction: column; gap: 20px;">
          <section class="card">
            <div class="card-header">
              <div>
                <h3 class="card-title">生成结果与实时进度</h3>
                <p class="card-desc" id="pg-stage-text">${escapeHtml(state.stageText)}</p>
              </div>
              <div style="display: flex; align-items: center; gap: 10px;">
                <span class="badge badge-gray mono" id="pg-hb-count">心跳 ${state.heartbeats}</span>
                <span class="mono" style="font-weight: 600;" id="pg-progress-pct">${state.progress}%</span>
              </div>
            </div>
            <div class="card-body">
              <div class="progress-bar" style="margin-bottom: 18px;">
                <div class="progress-fill" id="pg-progress-fill" style="width: ${state.progress}%;"></div>
              </div>
              ${renderResultPreview()}
            </div>
          </section>

          <section class="card">
            <div class="card-header">
              <h3 class="card-title">SSE 实时事件日志</h3>
              <button type="button" class="btn btn-secondary btn-xs" id="pg-clear-logs-btn">清空</button>
            </div>
            <div class="card-body">
              <div class="log-stream" id="pg-log-stream">
                ${
                  state.logs.length
                    ? state.logs.map((line) => `<div class="log-line">${escapeHtml(line)}</div>`).join('')
                    : '<div class="log-line text-faint">等待发起测试请求...</div>'
                }
              </div>
            </div>
          </section>
        </div>
      </div>
    `;

    bindEvents();
  }

  function bindEvents() {
    if (!containerEl) return;

    containerEl.querySelectorAll('[data-mode]').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (state.running) return;
        const m = btn.getAttribute('data-mode');
        if (m && m !== state.mode) handleModeSwitch(m);
      });
    });

    containerEl.querySelectorAll('input[data-upload-slot]').forEach((input) => {
      input.addEventListener('change', (e) => {
        const slot = input.getAttribute('data-upload-slot');
        handleFileSelection(slot, e.target.files);
      });
    });

    containerEl.querySelectorAll('button[data-add-url-slot]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const slot = btn.getAttribute('data-add-url-slot');
        const urlInput = containerEl.querySelector(`#pg-url-${slot}`);
        if (urlInput) {
          handleAddUrl(slot, urlInput.value);
        }
      });
    });

    containerEl.querySelectorAll('button[data-clear-slot]').forEach((btn) => {
      btn.addEventListener('click', () => {
        syncFormValuesFromDom();
        const slot = btn.getAttribute('data-clear-slot');
        if (slot === 'first') state.firstFrame = null;
        if (slot === 'last') state.lastFrame = null;
        renderView();
      });
    });

    containerEl.querySelectorAll('button[data-remove-img]').forEach((btn) => {
      btn.addEventListener('click', () => {
        syncFormValuesFromDom();
        const idx = Number(btn.getAttribute('data-remove-img'));
        state.refImages.splice(idx, 1);
        renderView();
      });
    });

    containerEl.querySelectorAll('button[data-remove-audio]').forEach((btn) => {
      btn.addEventListener('click', () => {
        syncFormValuesFromDom();
        const idx = Number(btn.getAttribute('data-remove-audio'));
        state.refAudios.splice(idx, 1);
        renderView();
      });
    });

    containerEl.querySelector('#pg-run-btn')?.addEventListener('click', handleGenerate);
    containerEl.querySelector('#pg-cancel-btn')?.addEventListener('click', handleCancelCurrent);

    containerEl.querySelector('#pg-clear-logs-btn')?.addEventListener('click', () => {
      state.logs = [];
      const streamEl = containerEl.querySelector('#pg-log-stream');
      if (streamEl) streamEl.innerHTML = '<div class="log-line text-faint">日志已清空</div>';
    });

    containerEl.querySelectorAll('[data-copy-result-url]').forEach((btn) => {
      btn.addEventListener('click', () => {
        copyText(btn.getAttribute('data-copy-result-url') || '', '已复制结果链接');
      });
    });
  }

  global.PavoPages = global.PavoPages || {};
  global.PavoPages.playground = {
    render(container) {
      containerEl = container;
      renderView();
      loadAccounts();
      if (!state.running && !activeAbortCtrl && !state.result && !state.errorMsg) {
        try {
          const savedTaskId = sessionStorage.getItem(STORAGE_KEY);
          if (savedTaskId) {
            reconcileOrResumeTask(savedTaskId, 0);
          }
        } catch (_) {
          // 忽略存储异常
        }
      }
    },
    unmount() {
      // 切出 Tab 仅解绑当前容器引用，保持后台 SSE 消费与状态同步不断流
      containerEl = null;
    },
  };
})(window);

/*
 * Show real automation conversation history in a page-level drawer so long logs do not
 * expand grid cards. Load after panels-schedules.js and reuse its state/cache.
 */

function _schConversationRunState(run) {
  const receipt = run.receipt || {};
  if (receipt.executionMode === 'soduwork.automation-conversation/v1' &&
      ['starting', 'running', 'waiting'].includes(run.state) &&
      (receipt.phase === 'device' || (run.state === 'waiting' && !_schRunChatId(run)))) {
    return SCH_RUN_STATE.starting || ['待执行', 'starting'];
  }
  return SCH_RUN_STATE[run.state] || ['待执行', 'starting'];
}

function _schRunChatId(run) {
  const receipt = run && run.receipt || {};
  return [run && run.conversationId, receipt.conversationId]
    .find(value => typeof value === 'string' && value.trim())?.trim() || '';
}

function _schCanOpenRunConversation(run) {
  return Boolean(run && (!run.state || ['starting', 'running', 'waiting', 'succeeded'].includes(run.state)) &&
    _schRunChatId(run));
}

function _schOpenCachedRunConversation(sid, runId, chatId, scope) {
  if (scope !== _schScope || _schRunOpen !== sid) return false;
  // Re-read the authoritative cache: a visible button may outlive its receipt.
  const row = (_schRunRows[sid] || []).find(item => runId
    ? String(item.id || '') === runId : _schRunChatId(item) === chatId);
  return _schOpenRunEntryConversation(row);
}

async function _schResolvePersonalPlugin(input) {
  const spec = input && input.personalPlugin || {};
  const key = String(spec.key || '').trim();
  if (!key) return null;
  const bridge = globalThis.soduWorkAPI && globalThis.soduWorkAPI.personalPlugins;
  if (!bridge || typeof bridge.list !== 'function') {
    throw new Error('当前客户端不支持自动化插件，请升级后重试');
  }
  const result = await bridge.list();
  const plugin = ((result && result.items) || []).find(item =>
    item && item.key === key && item.enabled !== false && item.entrypoints?.automation);
  if (!plugin) throw new Error('个人插件「' + key + '」未安装、已停用或不支持自动化');
  if (spec.versionPolicy === 'pinned' &&
      (String(plugin.version || '') !== String(spec.version || '') ||
       String(plugin.checksum || '') !== String(spec.checksum || ''))) {
    throw new Error('个人插件版本与自动化锁定版本不一致，请重新选择插件');
  }
  const pluginId = String(plugin.pluginId || '').trim();
  if (!pluginId) throw new Error('个人插件缺少本机标识，请重新安装后重试');
  return { pluginId, version: String(plugin.version || ''), checksum: String(plugin.checksum || '') };
}

async function _schOpenRunEntryConversation(run) {
  if (!_schCanOpenRunConversation(run)) return false;
  const chatId = _schRunChatId(run);
  const sessionTitle = String(run && (run.conversationTitle || run.automationTitle) || '');
  if (globalThis.WorkspaceHost && typeof globalThis.WorkspaceHost.open === 'function') {
    if (typeof closeSchedulePanel === 'function') closeSchedulePanel();
    return globalThis.WorkspaceHost.open('create', {
      tab: 'chat', chatId, chatTitle: sessionTitle || '自动化执行', source: 'schedule-run',
      ...(sessionTitle ? { sessionTitle } : {}),
    });
  }
  // Older standalone windows do not expose WorkspaceHost, but the shared
  // bridge still knows how to route an existing chat into the workspace.
  if (typeof globalThis.openPiChatEntry === 'function') {
    if (typeof closeSchedulePanel === 'function') closeSchedulePanel();
    globalThis.openPiChatEntry(chatId);
    return true;
  }
  return false;
}

async function _schLaunchDirectConversation(launched, scope) {
  if (scope !== _schScope) return false;
  const input = launched && launched.conversationInput || {};
  const bridge = globalThis.soduWorkAPI &&
    (globalThis.soduWorkAPI.conversationSession || globalThis.soduWorkAPI.piSession);
  if (!bridge || typeof bridge.open !== 'function' || typeof bridge.send !== 'function' ||
      !String(input.text || '').trim()) return false;
  const runId = String(launched && launched.scheduleRunId || '');
  const instanceId = String(launched && launched.instanceId || '');
  const keyed = Boolean(launched.submissionId);
  if (keyed && (launched.replayed || !runId || !instanceId || input.runId !== runId)) return false;
  const conversationTitle = String(input.conversationTitle || launched.conversationTitle || '自动化执行');
  let pluginLock;
  try { pluginLock = await _schResolvePersonalPlugin(input); }
  catch (error) {
    if (scope === _schScope && runId && instanceId && typeof SoduWorkAPI.acknowledgeScheduleRun === 'function') {
      await SoduWorkAPI.acknowledgeScheduleRun(runId, {
        instanceId, conversationId: '', state: 'failed', error: String(error.message || error).slice(0, 300),
      }).catch(() => {});
    }
    return false;
  }
  if (scope !== _schScope) return false;
  const options = {
    adapterId: String(input.adapterId || 'pi'), modelName: String(input.modelName || ''),
    cwd: String(input.cwd || ''), intent: 'chat', sessionTitle: conversationTitle,
    ...(input.projectId ? { projectId: String(input.projectId).trim() } : {}),
    ...(input.repoId ? { repoId: String(input.repoId).trim() } : {}),
    capabilities: Array.isArray(input.capabilities) ? input.capabilities : [],
    skills: Array.isArray(input.skills) ? input.skills : [],
    ...(pluginLock ? { pluginLock } : {}),
  };
  let opened;
  try {
    // Keep the automation identity in the main process so pinned personal
    // plugins are validated against the same local version before the first
    // turn. Older clients fall back to the ordinary bridge for compatibility.
    const open = typeof bridge.openAutomation === 'function' ? bridge.openAutomation : bridge.open;
    opened = await open(options);
  }
  catch (_) { return false; }
  if (scope !== _schScope || !opened || opened.ok === false || !opened.ref) return false;
  const chatId = String(opened.sessionId || opened.conversationId || '');
  if (keyed && !chatId.trim()) return false;
  let settled = false;
  let off = null;
  let renewTimer = null;
  let onScopeChange = null;
  const stopRenewal = () => {
    if (renewTimer !== null) clearTimeout(renewTimer);
    renewTimer = null;
    if (typeof off === 'function') off();
    off = null;
    if (onScopeChange && typeof globalThis.removeEventListener === 'function') {
      globalThis.removeEventListener('soduwork-data-scope-changed', onScopeChange);
    }
    onScopeChange = null;
  };
  const sendReceipt = (state, error = '') => {
    if (scope !== _schScope || !runId || !instanceId ||
        typeof SoduWorkAPI.acknowledgeScheduleRun !== 'function' ||
        (settled && ['starting', 'running'].includes(state))) return Promise.resolve();
    return SoduWorkAPI.acknowledgeScheduleRun(runId, {
      instanceId, conversationId: chatId, state, error,
    }, keyed && state === 'starting');
  };
  const acknowledge = (state, error) => sendReceipt(state, error).catch(() => {});
  const acceptReceipt = receipt => {
    if (receipt && ['succeeded', 'failed', 'cancelled'].includes(receipt.state)) {
      settled = true; stopRenewal();
    }
  };
  const renew = () => {
    if (settled || typeof off !== 'function' || !runId || !instanceId ||
        typeof SoduWorkAPI.acknowledgeScheduleRun !== 'function') return;
    if (scope !== _schScope) { settled = true; stopRenewal(); return; }
    // Only this renderer owns the live send below. Renew serially, and stop
    // with that send's terminal event or when its account scope is replaced.
    renewTimer = setTimeout(async () => {
      renewTimer = null;
      if (settled || scope !== _schScope) { settled = true; stopRenewal(); return; }
      acceptReceipt(await acknowledge('running'));
      renew();
    }, 60000);
  };
  if (typeof globalThis.addEventListener === 'function') {
    onScopeChange = () => { settled = true; stopRenewal(); };
    globalThis.addEventListener('soduwork-data-scope-changed', onScopeChange);
  }
  // Only the Hub can fence the inbox worker against opening another chat for this run.
  if (keyed) {
    if (!await globalThis.SoduWorkManualSubmissions.confirmStarting(() => sendReceipt('starting'), runId, instanceId, chatId)) {
      stopRenewal(); return false;
    }
  } else acceptReceipt(await acknowledge('starting'));
  if (settled || scope !== _schScope) { settled = true; stopRenewal(); return false; }
  // Navigate as soon as the ordinary chat exists. Sending the first prompt
  // continues through the same native bridge after the user sees the chat.
  if (chatId) await _schOpenRunEntryConversation({conversationId: chatId, conversationTitle});
  if (settled || scope !== _schScope) { settled = true; stopRenewal(); return false; }
  const finish = (state, error = '') => {
    if (settled) return;
    settled = true;
    stopRenewal();
    void acknowledge(state, error);
  };
  off = typeof bridge.onEvent === 'function' ? bridge.onEvent(event => {
    if (String(event && event.ref || '') !== String(opened.ref)) return;
    if (event.kind === 'error') finish('failed', String(event.reason || '本轮执行失败').slice(0, 300));
    else if (event.kind === 'settled') finish('succeeded');
  }) : null;
  try {
    const sent = await bridge.send(opened.ref, String(input.text || ''), input.attachments || [], {
      source: 'automation', submissionId: runId ? 'automation-' + runId : undefined,
      ...(input.projectId ? { projectId: String(input.projectId).trim() } : {}),
      ...(input.repoId ? { repoId: String(input.repoId).trim() } : {}),
      plugins: pluginLock ? [{ pluginId: pluginLock.pluginId }] : [],
    });
    if (!sent || sent.ok === false) {
      finish('failed', String(sent && sent.reason || '自动化消息未被接收').slice(0, 300));
      return false;
    }
    acceptReceipt(await acknowledge('running'));
    renew();
    return true;
  } catch (error) {
    finish('failed', String(error && error.message || '自动化消息未被接收').slice(0, 300));
    return false;
  }
}

async function _schLaunchRunConversation(sid, launched, scope) {
  if (scope !== _schScope || ['failed', 'cancelled'].includes(launched && launched.state)) return false;
  if (launched && launched.conversationInput &&
      await _schLaunchDirectConversation(launched, scope)) return true;
  if (scope !== _schScope) return false;
  if (await _schOpenRunEntryConversation(launched || {})) return true;
  const runId = String(launched && launched.scheduleRunId || '');
  if (!runId) return false;
  // The local automation worker publishes the chat id immediately after the
  // session is created. Probe quickly during that handshake, then back off so
  // a slow model startup does not create a request storm.
  for (let attempt = 0; attempt < 30; attempt++) {
    const delay = attempt < 8 ? 120 : 300;
    await new Promise(resolve => setTimeout(resolve, delay));
    if (scope !== _schScope) return false;
    let rows;
    try { rows = await SoduWorkAPI.listScheduleRuns(sid, 20); } catch (_) { continue; }
    if (scope !== _schScope) return false;
    _schRunRows[sid] = rows;
    const row = (rows || []).find(item => String(item.id) === runId);
    if (row && ['failed', 'cancelled'].includes(row.state)) return false;
    if (row && await _schOpenRunEntryConversation(row)) return true;
  }
  return false;
}

function _schRunRowsHtml(sid) {
  const hasRows = Object.prototype.hasOwnProperty.call(_schRunRows, sid);
  const rows = _schRunRows[sid] || [];
  if (_schRunLoading[sid] && !hasRows) {
    return '<div class="sch-runs-load" role="status"><i></i><span><b>正在读取执行记录</b>' +
      '<small>正在同步对话状态与结果…</small></span></div>';
  }
  const errorHtml = _schRunErrors[sid]
    ? '<div class="sch-runs-empty is-error"><span><b>记录暂时没有加载成功</b><small>' +
      esc(_schRunErrors[sid]) + '</small></span><button class="btn-mini" data-run-retry>重试</button></div>'
    : '';
  if (_schRunErrors[sid] && !rows.length) return errorHtml;
  if (!rows.length) {
    return '<div class="sch-runs-empty"><span class="sch-runs-empty-icon" aria-hidden="true">' +
      '<svg viewBox="0 0 24 24"><path d="M8 5h8M8 9h8M8 13h5"/><path d="M6 3h12v18H6z"/></svg></span>' +
      '<span><b>还没有执行记录</b><small>自动化触发后，这里会记录状态；开始执行后可查看对应会话。</small></span></div>';
  }
  return errorHtml + '<div class="sch-run-list" aria-label="最近执行记录">' + rows.map(run => {
    const state = _schConversationRunState(run);
    const duration = _schRunDuration(run.durationSeconds);
    const chatId = _schRunChatId(run);
    const title = run.conversationTitle || '自动化执行';
    return '<article class="sch-run ' + state[1] + '">' +
      '<span class="sch-run-rail" aria-hidden="true"><i></i></span>' +
      '<span class="sch-run-main"><span class="sch-run-title"><b>' + esc(title) + '</b></span><i>' +
      esc((SCH_RUN_TRIGGER[run.trigger] || run.trigger || '触发') + ' · ' +
        _schLocal(run.startedAt) + (duration ? ' · ' + duration : '')) + '</i>' +
      (run.error ? '<em class="sch-run-error" title="' + esc(run.error) + '">' + esc(run.error) + '</em>' : '') + '</span>' +
      '<span class="sch-run-side"><em class="sch-run-state"><i></i>' + esc(state[0]) + '</em>' +
      (_schCanOpenRunConversation(run) ? '<button class="btn-mini" data-run-chat="' + esc(chatId) +
        '" data-run-id="' + esc(run.id || '') + '">打开会话</button>' : '') +
      '</span></article>';
  }).join('') + '</div>';
}

function _schRunDrawerHtml(sid) {
  const schedule = (_schRows || []).find(item => item.id === sid) || {};
  const rows = _schRunRows[sid] || [];
  const latest = rows[0] || {};
  const latestState = rows.length ? _schConversationRunState(latest) : ['待执行', 'starting'];
  const succeeded = rows.filter(run => run.state === 'succeeded').length;
  const attention = rows.filter(run => run.state === 'failed' || run.state === 'cancelled').length;
  const submission = _schSubmission(sid);
  const reviewed = (submission?.legacy || submission?.runId) && submission.submissionId === _schReviewedHistoryId;
  let previous = [];
  try { previous = window.SoduWorkAPI?.reviewedManualScheduleSubmissions?.(sid) || []; } catch (_) {}
  return '<div class="sch-run-drawer-head"><div class="sch-run-drawer-title">' +
    "<span>执行记录</span><h2 id=\"schRunTitle\"" + (schedule.title ? ' data-user-content' : '') + '>' + esc(schedule.title || '自动化会话') + '</h2>' +
    '<p>' + esc(schedule.id ? _schRhythm(schedule) : '自动化会话') + ' · 展示最近 20 次触发与执行记录</p></div>' +
    '<div class="sch-run-drawer-actions"><button class="btn-mini" data-run-refresh' +
    (_schRunLoading[sid] ? ' disabled' : '') + '>刷新</button>' +
    '<button class="sch-run-close" data-run-close aria-label="关闭执行记录">' +
    '<svg viewBox="0 0 24 24"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div></div>' +
    '<div class="sch-run-overview"><span class="sch-run-latest ' + latestState[1] + '"><small>最近状态</small>' +
    '<b><i></i>' + esc(latestState[0]) + '</b></span><span><small>最近记录</small><b>' + rows.length + '</b></span>' +
    '<span><small>已完成</small><b>' + succeeded + '</b></span><span><small>需关注</small><b>' + attention + '</b></span></div>' +
    '<div class="sch-run-drawer-note"><i></i><span><b>触发不代表已开始执行</b>' +
    '<small>客户端接收任务后才会创建会话；失败或取消的记录请查看原因。</small></span></div>' +
    (reviewed && !_schRunLoading[sid] && !_schRunErrors[sid] ? '<div class="sch-run-drawer-note"><span>' +
      (submission.runId ? '<b>' + esc(_schTx('原运行仍可能执行。')) + '</b><small>' + esc(submission.runId) + '</small>' : '') +
      '<button class="btn-mini" data-submission-reviewed="' + esc(submission.submissionId) + '">' +
      esc(_schTx('已核对记录，允许新运行')) + '</button></span></div>' : '') +
    previous.map(row => '<button class="btn-mini" data-reviewed-receipt="' + esc(row.submissionId) + '">' +
      esc(_schTx('查询原运行')) + ' · ' + esc(row.runId) + '</button>').join('') +
    '<div class="sch-run-drawer-body"' + (_schRunLoading[sid] ? ' aria-busy="true"' : '') + '>' +
    _schRunRowsHtml(sid) + '</div>';
}

function _schRenderRunDrawer(focusDrawer) {
  const layer = document.getElementById('schRunLayer');
  const content = document.getElementById('schRunContent');
  if (!layer || !content) return;
  document.querySelectorAll('.sch-item [data-act="runs"]').forEach(button => {
    const card = button.closest('.sch-item');
    button.setAttribute('aria-expanded', String(Boolean(card && card.getAttribute('data-sid') === _schRunOpen)));
  });
  if (!_schRunOpen) {
    layer.classList.remove('show'); layer.setAttribute('aria-hidden', 'true'); content.innerHTML = '';
    return;
  }
  const sid = _schRunOpen;
  const scope = _schScope;
  content.innerHTML = _schRunDrawerHtml(sid);
  layer.classList.add('show'); layer.setAttribute('aria-hidden', 'false');
  content.querySelectorAll('[data-run-close]').forEach(button =>
    button.addEventListener('click', () => _schCloseRuns(true)));
  const retry = content.querySelector('[data-run-retry]');
  if (retry) retry.addEventListener('click', () => _schToggleRuns(sid, true));
  const refresh = content.querySelector('[data-run-refresh]');
  if (refresh) refresh.addEventListener('click', () => _schToggleRuns(sid, true));
  const reviewed = content.querySelector('[data-submission-reviewed]');
  if (reviewed) reviewed.addEventListener('click', async () => {
    const title = _schTx('允许再次独立运行？');
    const record = _schSubmission(sid);
    const message = record?.legacy ? _schTx('旧版服务无法确认上次提交。下次运行可能重复执行相同工作。')
      : _schTx('原运行仍可能执行。下次运行将独立提交，可能重复执行相同工作。') + ' ' + (record?.runId || '');
    const confirmed = window.SoduWorkConfirmDialog?.open
      ? await window.SoduWorkConfirmDialog.open({ title, message, confirm: _schTx('允许新运行'), cancel: _schTx('取消') })
      : window.confirm(message);
    if (!confirmed || scope !== _schScope || _schRunOpen !== sid) return;
    try {
      await SoduWorkAPI.allowNewManualSubmission(sid, reviewed.getAttribute('data-submission-reviewed'));
      if (scope === _schScope) _renderSchPanel();
    } catch (error) { if (scope === _schScope && typeof petSay === 'function') petSay(_schTx(error.message)); }
  });
  content.querySelectorAll('[data-reviewed-receipt]').forEach(button => button.addEventListener('click', async () => {
    try {
      const receipt = await SoduWorkAPI.readReviewedManualSubmission(sid, button.getAttribute('data-reviewed-receipt'));
      if (scope !== _schScope || _schRunOpen !== sid) return;
      const label = { pending: '正在处理这次提交，请稍后查看。', accepted: '已找到上次提交的执行记录。', failed: '上次执行失败。' };
      if (typeof petSay === 'function') petSay(_schTx(label[receipt.submissionState]) + ' ' + (receipt.error || receipt.scheduleRunId));
    } catch (error) { if (scope === _schScope && typeof petSay === 'function') petSay(_schTx(error.message)); }
  }));
  content.querySelectorAll('[data-run-chat]').forEach(button => button.addEventListener('click', () => {
    void _schOpenCachedRunConversation(sid, button.getAttribute('data-run-id'),
      button.getAttribute('data-run-chat'), scope);
  }));
  if (focusDrawer) requestAnimationFrame(() => {
    const drawer = layer.querySelector('.sch-run-drawer');
    if (drawer) drawer.focus({ preventScroll: true });
  });
}

function _schCloseRuns(restoreFocus) {
  const returnFocus = _schRunReturnFocus;
  _schRunOpen = ''; _schRunReturnFocus = null;
  clearTimeout(_schRunRefreshTimer);
  _schRenderRunDrawer(false);
  if (restoreFocus && returnFocus && returnFocus.isConnected) {
    requestAnimationFrame(() => returnFocus.focus({ preventScroll: true }));
  }
}

async function _schToggleRuns(sid, force, source) {
  const scope = _schScope;
  if (!force && _schRunOpen === sid) { _schCloseRuns(true); return; }
  if (source) _schRunReturnFocus = source;
  _schRunOpen = sid;
  _schRenderRunDrawer(Boolean(source));
  if (_schRunLoading[sid]) return;
  // Cached rows make reopening immediate, but the chat may have settled while
  // this drawer was closed. Refresh its receipt and resume pending-run polling.
  const hasRows = Object.prototype.hasOwnProperty.call(_schRunRows, sid);
  _schRunLoading[sid] = true; delete _schRunErrors[sid];
  const submission = _schSubmission(sid);
  if (!hasRows) _schRenderRunDrawer(false);
  try {
    const rows = await SoduWorkAPI.listScheduleRuns(sid, 20);
    if (scope === _schScope) {
      _schRunRows[sid] = rows;
      if (submission?.legacy || submission?.runId) _schReviewedHistoryId = submission.submissionId;
    }
  } catch (error) {
    if (scope === _schScope) _schRunErrors[sid] = _schErrorText(error);
  } finally {
    if (scope === _schScope) {
      delete _schRunLoading[sid]; _schRenderRunDrawer(false);
      // Ordinary chats emit no task-change event. Refresh only the open run
      // history while a conversation receipt is pending.
      if (_schRunOpen === sid && (_schRunRows[sid] || []).some(run =>
        (run.receipt || {}).executionMode === 'soduwork.automation-conversation/v1' &&
        ['starting', 'running', 'waiting'].includes(run.state))) {
        clearTimeout(_schRunRefreshTimer);
        _schRunRefreshTimer = setTimeout(() => {
          if (_schRunOpen === sid) _schToggleRuns(sid, true);
        }, 5000);
      }
    }
  }
}

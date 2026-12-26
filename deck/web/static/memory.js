/* 我的记忆：手机端开关 + 列表管理。
 *
 * 只跟 /api/memory 这套 REST 打交道，不依赖 app.js 的全局；每次打开弹窗都重新拉
 * 一次快照，所以换了账号再打开绝不会看到上一个账号留下的内容（旧请求的响应也会
 * 因为「代次」对不上被丢掉）。所有写请求都带 X-Memory-Action: 1，并共用一把 busy
 * 锁：请求没回来之前重复点击直接忽略，避免连点写出两次。
 *
 * 登录会话绑定：打开 / GET 时从响应头取 X-Memory-Scope，之后所有写都原样带回去。
 * 服务端发现 scope 跟当前登录会话对不上（换账号、另一个标签页换了登录）会回 412；
 * 遇到 412 / 401 就清掉本地旧内容、关掉弹窗并提示（只认当前这次打开的响应，
 * 旧代次迟到的 412 不能误关新弹窗）。切到后台 / 切标签页（visibilitychange hidden）
 * 或离开页面（pagehide）时也主动清空并关闭，不让上一个账号的内容留在界面上。
 * 二次确认一律用浏览器原生 confirm，不自己造对话框，也不把 confirm 引起的失焦
 * 当作换账号。
 *
 * 关停状态下只开放查看 / 删除 / 清空，编辑按钮不渲染（服务端也会 409 拒绝）。
 */
(function () {
  'use strict';

  const MAX_TEXT = 160;
  const MAX_ITEMS = 200;
  const ACTION_HEADER = 'X-Memory-Action';
  const SCOPE_HEADER = 'X-Memory-Scope';   // 登录会话摘要：GET 下发、写请求带回

  const dialog = document.getElementById('memory-dialog');
  const opener = document.getElementById('side-memory');
  if (!dialog || !opener) return;

  const closeBtn = document.getElementById('memory-close');
  const toggleBtn = document.getElementById('memory-toggle');
  const toggleText = document.getElementById('memory-toggle-text');
  const listEl = document.getElementById('memory-list');
  const emptyEl = document.getElementById('memory-empty');
  const clearBtn = document.getElementById('memory-clear');
  const countEl = document.getElementById('memory-count');
  const statusEl = document.getElementById('memory-status');
  const nav = dialog.querySelectorAll('[data-view]');
  const review = document.getElementById('memory-review');
  const refresh = document.getElementById('memory-refresh');
  const days = document.getElementById('memory-days');
  const progress = document.getElementById('memory-progress');
  const notice = document.getElementById('memory-notice');
  const confirmRow = document.getElementById('memory-confirm-row');
  const oceanBtn = document.getElementById('memory-ocean');
  oceanBtn.addEventListener('click', function () {
    if (snapshot && growth && !busy) window.Tides?.ocean(snapshot, growth);
  });
  const confirmAll = document.getElementById('memory-confirm-all');
  const inferredCount = document.getElementById('memory-inferred-count');
  const settings = document.getElementById('memory-settings');
  const growthPath = '/api/memory/growth';
  let growth = null;
  let view = 'long';

  let snapshot = null;        // 服务端最近一次快照 {enabled, revision, items}
  let editingId = null;       // 正在编辑的条目 id
  let busy = false;           // 有写请求在飞：忽略重复点击
  let generation = 0;         // 打开代次：重新打开 / 换账号后旧响应一律作废
  let scope = null;           // 本次打开 GET 响应头里的会话 scope，写请求要带回

  function setStatus(message, kind) {
    statusEl.textContent = message || '';
    if (kind) statusEl.dataset.kind = kind;
    else delete statusEl.dataset.kind;
    statusEl.hidden = !message;
  }

  function api(path, options) {
    const init = Object.assign({ credentials: 'same-origin', cache: 'no-store' }, options || {});
    const method = String(init.method || 'GET').toUpperCase();
    init.headers = Object.assign({}, init.headers || {});
    if (method !== 'GET') {
      init.headers[ACTION_HEADER] = '1';
      if (scope) init.headers[SCOPE_HEADER] = scope;   // 只在打开时 GET 拿到，之后所有写共用
    }
    if (init.body) init.headers['Content-Type'] = 'application/json';
    return fetch(path, init).then(function (resp) {
      // 只有当前这次打开（代次对得上）的 GET 响应才有资格更新 scope；旧响应一律作废
      const responseScope = resp.headers.get(SCOPE_HEADER) || '';
      return resp.text().then(function (raw) {
        let data = null;
        try {
          data = raw ? JSON.parse(raw) : null;
        } catch (err) {
          data = null;
        }
        if (!resp.ok) {
          const detail = data && data.detail ? String(data.detail) : '';
          const error = new Error(detail || '请求失败（' + resp.status + '）');
          error.status = resp.status;
          throw error;
        }
        return { data: data, scope: responseScope };
      });
    });
  }

  function button(label, className, onClick) {
    const node = document.createElement('button');
    node.type = 'button';
    node.className = className;
    node.textContent = label;
    node.addEventListener('click', onClick);
    return node;
  }

  function renderItem(item, enabled) {
    const row = document.createElement('div');
    row.className = 'memory-item';
    row.dataset.id = String(item.id);
    const key = (item.kind || 'old') + item.id;
    if (item.kind) {
      const label = document.createElement('small');
      const type = { task:'跟进事项', profile:'偏好与习惯', fact:'事实', diary:'日记' }[item.kind];
      const basis = { explicit:'你的原话', inferred:'鱼鱼推断，待确认', confirmed:'本人已确认', edited:'你已修订', summary:'自动整理' }[item.basis];
      label.textContent = item.day + ' · ' + type + ' · ' + basis;
      row.dataset.kind = item.kind;
      row.appendChild(label);
    }

    if (editingId === key && enabled) {
      const input = document.createElement('textarea');
      input.className = 'memory-edit';
      input.maxLength = item.kind === 'diary' ? 600 : MAX_TEXT;
      input.rows = item.kind === 'diary' ? 6 : 2;
      input.value = item.text || '';
      input.setAttribute('aria-label', '修改这条记忆');
      const actions = document.createElement('div');
      actions.className = 'memory-actions';
      actions.appendChild(button('保存', '', function () {
        saveEdit(item, input.value);
      }));
      actions.appendChild(button('取消', '', function () {
        editingId = null;
        setStatus('');
        render();
      }));
      row.appendChild(input);
      row.appendChild(actions);
      // 只有这次打开还作数时才聚焦：旧响应 / 换账号后别去抢焦点
      setTimeout(function () {
        if (dialog.open && editingId === key) input.focus();
      }, 0);
      return row;
    }

    const text = document.createElement('p');
    text.className = 'memory-text';
    text.textContent = item.text == null ? '' : String(item.text);
    row.appendChild(text);

    const actions = document.createElement('div');
    actions.className = 'memory-actions';
    if (enabled) {
      if (item.basis === 'inferred' && editingId === null) {
        actions.appendChild(button('确认', 'memory-confirm', function () {
          writeGrowth('confirm', 'POST', {ids:[item.id]}, '已确认这条记忆');
        }));
      }
      actions.appendChild(button('编辑', '', function () {
        if (busy) return;
        editingId = key;
        setStatus('');
        render();
      }));
    }
    actions.appendChild(button('删除', '', function () {
      removeItem(item);
    }));
    row.appendChild(actions);
    return row;
  }

  function render() {
    const enabled = !!(snapshot && snapshot.enabled);
    const items = snapshot && Array.isArray(snapshot.items) ? snapshot.items : [];

    toggleBtn.setAttribute('aria-checked', enabled ? 'true' : 'false');
    toggleText.textContent = enabled ? '已开启' : '已关闭';
    toggleBtn.disabled = !snapshot || !scope;
    oceanBtn.disabled = !growth;
    const extra = growth ? growth.entries : [];
    const shown = extra.filter(e => view === 'long' ? ['fact','task'].includes(e.kind) : e.kind === view);
    const linked = new Set(growth && growth.profile_ids || []);
    if (view === 'long') shown.push(...items.filter(e => !linked.has(e.id)));
    if (view === 'profile') shown.push(...items.filter(e => linked.has(e.id)));
    if (view === 'diary') shown.sort((a,b) => b.day.localeCompare(a.day));
    const ids = shown.filter(e => e.basis === 'inferred').map(e => e.id);
    confirmRow.hidden = !enabled || ids.length < 2 || editingId !== null;
    inferredCount.textContent = ids.length + ' 条待确认';
    confirmAll.onclick = function () {
      if (busy || confirmRow.hidden) return;
      const area = view === 'profile' ? '用户画像' : '长期记忆';
      if (window.confirm(`确认「${area}」中这 ${ids.length} 条推断都准确吗？其他分类不会改变。`)) {
        writeGrowth('confirm','POST',{ids},`已确认 ${ids.length} 条记忆`);
      }
    };
    countEl.textContent = growth ? (items.length + extra.length) + ' 条记录' : items.length + ' / ' + MAX_ITEMS;
    clearBtn.hidden = !(items.length || extra.length || (growth && (growth.pending || growth.failed || growth.drafts)));
    clearBtn.disabled = clearBtn.hidden;
    settings.hidden = view !== 'settings';
    emptyEl.hidden = shown.length > 0 || !settings.hidden;
    emptyEl.textContent = !enabled ? '开启后，鱼鱼会从新对话里整理记忆。' : ({
      profile:'还没有画像。你可以告诉鱼鱼喜欢怎样的回答。',
      diary:'有值得记录的对话后，第二天凌晨 3 点整理日记。',
      long:'还没有长期记忆。想整理以前的对话？去设置里选择回顾范围。'
    }[view] || '');
    nav.forEach(btn => btn.setAttribute('aria-pressed', String(btn.dataset.view === view)));
    review.disabled = !enabled || !growth || !growth.available || growth.review === 'running';
    days.disabled = review.disabled;
    notice.hidden = !!growth && !growth.drafts;
    notice.textContent = growth ? (growth.drafts ? growth.drafts + ' 条素材待整理成日记' : '') : '新记忆暂时无法加载，可刷新状态重试。';
    const state = {idle:'未发起回顾',running:'回顾中',done:'历史提取完成',failed:'回顾失败'};
    progress.textContent = !growth ? '' : [!growth.available ? '分析模型暂不可用' : state[growth.review],
      growth.pending ? growth.pending + ' 项待处理' : '', growth.failed ? growth.failed + ' 项失败' : ''].filter(Boolean).join(' · ');

    listEl.textContent = '';   // 整表重画：文本只走 textContent，不拼 HTML
    shown.forEach(function (item) {
      listEl.appendChild(renderItem(item, enabled));
    });
  }

  function apply(data) {
    if (!data || typeof data !== 'object') return;
    snapshot = data;
    editingId = null;
    render();
  }

  function clearLocalState() {
    oceanBtn.disabled = true;
    window.Tides?.clearOcean();
    confirmRow.hidden = true;
    confirmAll.onclick = null;
    inferredCount.textContent = '';
    growth = null;
    view = 'long';
    days.value = '7';
    review.disabled = toggleBtn.disabled = true;
    progress.textContent = notice.textContent = emptyEl.textContent = '';
    settings.hidden = true;
    snapshot = null;
    editingId = null;
    busy = false;
    scope = null;
    listEl.textContent = '';
    emptyEl.hidden = true;
    countEl.textContent = '0 / ' + MAX_ITEMS;
    toggleBtn.setAttribute('aria-checked', 'false');
    toggleBtn.setAttribute('aria-busy', 'false');
    toggleText.textContent = '已关闭';
    clearBtn.hidden = true;
    clearBtn.disabled = true;
    setStatus('');
    dialog.dataset.state = 'closed';
  }

  // 旧内容一个字段都不留：换账号 / 失焦 / 卸载时都走这里
  function dropSession() {
    generation += 1;      // 作废还在飞的旧响应，别让它们把内容又画回来
    clearLocalState();
    if (dialog.open) dialog.close();
  }

  function isSessionError(error) {
    return !!error && (error.status === 401 || error.status === 412);
  }

  function sessionExpired(error) {
    dropSession();
    window.alert(
      error && error.status === 412
        ? '登录账号已变化，已关闭「我的记忆」并清除旧内容。请重新打开。'
        : '登录状态已失效，已关闭「我的记忆」。请重新登录后再打开。'
    );
  }

  function onVisibilityChange() {
    if (document.visibilityState === 'hidden') {
      dropSession();
    }
  }

  function onPageHide() {
    dropSession();
  }

  function load(gen, showOcean = false) {
    dialog.dataset.state = 'loading';
    Promise.all([api('/api/memory'), api(growthPath).catch(function (err) {
      if (isSessionError(err)) throw err;
      return null;
    })]).then(function ([result, more]) {
      if (gen !== generation) return;        // 旧一次打开 / 旧账号的响应，丢掉
      if ((scope && scope !== result.scope) || (more && more.scope && more.scope !== result.scope)) {
        sessionExpired({ status:412 });
        return;
      }
      growth = more && more.scope && more.data && Array.isArray(more.data.entries) ? more.data : null;
      if (result.scope) scope = result.scope;   // 本次打开的 scope，后面所有写都用它
      apply(result.data);
      setStatus('');
      dialog.dataset.state = 'ready';
      if (showOcean && dialog.open && growth) oceanBtn.click();
    }).catch(function (err) {
      if (gen !== generation) return;
      if (isSessionError(err)) {
        sessionExpired(err);
        return;
      }
      dialog.dataset.state = 'error';
      setStatus('加载失败：' + err.message + '，关掉再点「我的记忆」可以重试', 'error');
    });
  }

  function open() {
    generation += 1;   // 新一代：上一次打开（可能还是别的账号）的响应全部作废
    clearLocalState();
    if (!dialog.open) dialog.showModal();
    load(generation);
  }

  function toggle() {
    // 快照还没到（首屏加载中 / 加载失败）就先不写：避免拿着「猜的」开关状态去 PUT
    if (busy || !snapshot) return;
    const gen = generation;
    const next = !snapshot.enabled;
    busy = true;
    toggleBtn.setAttribute('aria-busy', 'true');
    dialog.dataset.state = 'saving';
    setStatus('保存中…');
    api('/api/memory', {
      method: 'PUT',
      body: JSON.stringify({ enabled: next }),
    }).then(function (result) {
      if (gen !== generation) return;
      if (growth && !next) Object.assign(growth, {review:'idle', pending:0, failed:0, drafts:0});
      apply(result.data);
      setStatus(next ? '已开启：之后新发的偏好和事实才会被记下来' : '已关闭：记忆保留，但不再用于对话', 'ok');
      dialog.dataset.state = 'ready';
    }).catch(function (err) {
      if (gen !== generation) return;
      if (isSessionError(err)) {
        sessionExpired(err);
        return;
      }
      setStatus('保存失败：' + err.message + '，可以再点一次重试', 'error');
      dialog.dataset.state = 'ready';
    }).finally(function () {
      if (gen !== generation) return;
      busy = false;
      toggleBtn.setAttribute('aria-busy', 'false');
    });
  }

  function saveEdit(item, rawText) {
    if (busy) return;
    const text = String(rawText || '').trim();
    if (!text) {
      setStatus('记忆内容不能为空', 'error');
      return;
    }
    const limit = item.kind === 'diary' ? 600 : MAX_TEXT;
    if (text.length > limit) {
      setStatus('一条记忆最多 ' + limit + ' 字', 'error');
      return;
    }
    if (!window.confirm('保存这条修改？为避免旧内容写回，将取消正在排队的记忆提取和历史回顾。')) return;
    if (item.kind) return writeGrowth(item.id, 'PATCH', { text }, '已保存');
    const itemId = item.id;
    const gen = generation;
    busy = true;
    dialog.dataset.state = 'saving';
    setStatus('保存中…');
    api('/api/memory/' + encodeURIComponent(itemId), {
      method: 'PATCH',
      body: JSON.stringify({ text: text }),
    }).then(function (result) {
      if (gen !== generation) return;
      apply(result.data);
      setStatus('已保存', 'ok');
      dialog.dataset.state = 'ready';
    }).catch(function (err) {
      if (gen !== generation) return;
      if (isSessionError(err)) {
        sessionExpired(err);
        return;
      }
      // 输入框还在原地，用户点「保存」就能重试
      setStatus('保存失败：' + err.message + '，可以再点一次重试', 'error');
      dialog.dataset.state = 'ready';
    }).finally(function () {
      if (gen !== generation) return;
      busy = false;
    });
  }

  function removeItem(item) {
    if (busy) return;
    if (!window.confirm('删除这条记忆？此操作不可撤销，将取消正在排队的记忆提取和历史回顾。')) return;
    if (item.kind) return writeGrowth(item.id, 'DELETE', undefined, '已删除');
    const itemId = item.id;
    const gen = generation;
    busy = true;
    dialog.dataset.state = 'saving';
    setStatus('删除中…');
    api('/api/memory/' + encodeURIComponent(itemId), {
      method: 'DELETE',
    }).then(function (result) {
      if (gen !== generation) return;
      apply(result.data);
      setStatus('已删除', 'ok');
      dialog.dataset.state = 'ready';
    }).catch(function (err) {
      if (gen !== generation) return;
      if (isSessionError(err)) {
        sessionExpired(err);
        return;
      }
      setStatus('删除失败：' + err.message + '，可以再点一次重试', 'error');
      dialog.dataset.state = 'ready';
    }).finally(function () {
      if (gen !== generation) return;
      busy = false;
    });
  }

  function clearAll() {
    if (busy) return;
    if (!window.confirm('清空全部记忆、画像和日记，并取消待处理任务？删除后不能恢复，开关状态会保留。')) return;
    const gen = generation;
    busy = true;
    dialog.dataset.state = 'saving';
    setStatus('清空中…');
    api('/api/memory', {
      method: 'DELETE',
    }).then(function (result) {
      if (gen !== generation) return;
      if (growth) Object.assign(growth, {entries:[], profile_ids:[], review:'idle', pending:0, failed:0, drafts:0});
      apply(result.data);
      setStatus('已清空全部记忆', 'ok');
      dialog.dataset.state = 'ready';
    }).catch(function (err) {
      if (gen !== generation) return;
      if (isSessionError(err)) {
        sessionExpired(err);
        return;
      }
      setStatus('清空失败：' + err.message + '，可以再点一次重试', 'error');
      dialog.dataset.state = 'ready';
    }).finally(function () {
      if (gen !== generation) return;
      busy = false;
    });
  }

  async function writeGrowth(id, method, body, ok) {
    if (busy || !scope || !growth) return;
    const gen = generation;
    busy = true;
    dialog.dataset.state = 'saving';
    setStatus('提交中…');
    try {
      const result = await api(growthPath + '/' + encodeURIComponent(id), {method,body:JSON.stringify(body)});
      if (gen !== generation) return;
      if (result.scope !== scope) return sessionExpired({status:412});
      growth = result.data;
      snapshot.enabled = growth.enabled;
      editingId = null;
      render();
      setStatus(ok, 'ok');
    } catch (err) {
      if (gen !== generation) return;
      if (isSessionError(err)) return sessionExpired(err);
      setStatus(err.message + '，刷新状态后重试', 'error');
    } finally {
      if (gen === generation) { busy = false; dialog.dataset.state = 'ready'; }
    }
  }
  nav.forEach(btn => btn.addEventListener('click', function () {
    if (!snapshot || busy) return;
    view = btn.dataset.view;
    editingId = null;
    setStatus('');
    render();
  }));
  review.addEventListener('click', function () {
    if (busy || review.disabled) return;
    const range = days.selectedOptions[0].textContent;
    if (window.confirm('回顾' + range + '？将把筛选后的历史用户文字发给独立模型整理，不含附件和工具内容。可能耗时并产生费用，也可能重新记住之前删除的内容。')) {
      writeGrowth('review','POST',{ days:Number(days.value) },'已提交回顾，可稍后刷新状态。');
    }
  });
  refresh.addEventListener('click', function () {
    if (busy || dialog.dataset.state === 'loading') return;
    snapshot = null;
    growth = null;
    listEl.textContent = '';
    toggleBtn.disabled = review.disabled = true;
    clearBtn.hidden = true;
    setStatus('刷新中…');
    oceanBtn.disabled = true;
    confirmRow.hidden = true;
    load(++generation);
  });
  dialog.addEventListener('close', function () { if (!dialog.open) dropSession(); });
  opener.addEventListener('click', open);
  document.getElementById('star-history').addEventListener('click', function () {
    clearLocalState();
    if (!dialog.open) dialog.showModal();
    load(++generation, true);
  });
  closeBtn.addEventListener('click', function () { dialog.close(); });
  toggleBtn.addEventListener('click', toggle);
  clearBtn.addEventListener('click', clearAll);
  // 点弹窗外面的遮罩也关掉
  dialog.addEventListener('click', function (event) {
    if (event.target === dialog) dialog.close();
  });
  // 切标签页 / 切后台 / 离开页面：旧账号的内容一律不留在界面上
  window.addEventListener('pagehide', onPageHide);
  document.addEventListener('visibilitychange', onVisibilityChange);
})();

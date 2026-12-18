/* 我的记忆：手机端开关 + 列表管理。
 *
 * 只跟 /api/memory 这套 REST 打交道，不依赖 app.js 的全局；每次打开弹窗都重新拉
 * 一次快照，所以换了账号再打开绝不会看到上一个账号留下的内容（旧请求的响应也会
 * 因为「代次」对不上被丢掉）。所有写请求都带 X-Memory-Action: 1，并共用一把 busy
 * 锁：请求没回来之前重复点击直接忽略，避免连点写出两次。
 *
 * 关停状态下只开放查看 / 删除 / 清空，编辑按钮不渲染（服务端也会 409 拒绝）。
 */
(function () {
  'use strict';

  const MAX_TEXT = 160;
  const MAX_ITEMS = 200;
  const ACTION_HEADER = 'X-Memory-Action';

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

  let snapshot = null;   // 服务端最近一次快照 {enabled, revision, items}
  let editingId = null;  // 正在编辑的条目 id
  let busy = false;      // 有写请求在飞：忽略重复点击
  let generation = 0;    // 打开代次：重新打开 / 换账号后旧响应一律作废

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
    if (method !== 'GET') init.headers[ACTION_HEADER] = '1';
    if (init.body) init.headers['Content-Type'] = 'application/json';
    return fetch(path, init).then(function (resp) {
      return resp.text().then(function (raw) {
        let data = null;
        try {
          data = raw ? JSON.parse(raw) : null;
        } catch (err) {
          data = null;
        }
        if (!resp.ok) {
          const detail = data && data.detail ? String(data.detail) : '';
          throw new Error(detail || '请求失败（' + resp.status + '）');
        }
        return data;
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

    if (editingId === item.id && enabled) {
      const input = document.createElement('textarea');
      input.className = 'memory-edit';
      input.maxLength = MAX_TEXT;
      input.rows = 2;
      input.value = item.text || '';
      input.setAttribute('aria-label', '修改这条记忆');
      const actions = document.createElement('div');
      actions.className = 'memory-actions';
      actions.appendChild(button('保存', '', function () {
        saveEdit(item.id, input.value);
      }));
      actions.appendChild(button('取消', '', function () {
        editingId = null;
        setStatus('');
        render();
      }));
      row.appendChild(input);
      row.appendChild(actions);
      setTimeout(function () { input.focus(); }, 0);
      return row;
    }

    const text = document.createElement('p');
    text.className = 'memory-text';
    text.textContent = item.text == null ? '' : String(item.text);
    row.appendChild(text);

    const actions = document.createElement('div');
    actions.className = 'memory-actions';
    if (enabled) {
      actions.appendChild(button('编辑', '', function () {
        if (busy) return;
        editingId = item.id;
        setStatus('');
        render();
      }));
    }
    actions.appendChild(button('删除', '', function () {
      removeItem(item.id);
    }));
    row.appendChild(actions);
    return row;
  }

  function render() {
    const enabled = !!(snapshot && snapshot.enabled);
    const items = snapshot && Array.isArray(snapshot.items) ? snapshot.items : [];

    toggleBtn.setAttribute('aria-checked', enabled ? 'true' : 'false');
    toggleText.textContent = enabled ? '已开启' : '已关闭';
    countEl.textContent = items.length + ' / ' + MAX_ITEMS;
    clearBtn.hidden = items.length === 0;
    clearBtn.disabled = items.length === 0;
    emptyEl.hidden = items.length > 0;

    listEl.textContent = '';   // 整表重画：文本只走 textContent，不拼 HTML
    items.forEach(function (item) {
      listEl.appendChild(renderItem(item, enabled));
    });
  }

  function apply(data) {
    if (!data || typeof data !== 'object') return;
    snapshot = data;
    editingId = null;
    render();
  }

  function load(gen) {
    dialog.dataset.state = 'loading';
    api('/api/memory').then(function (data) {
      if (gen !== generation) return;
      apply(data);
      setStatus('');
      dialog.dataset.state = 'ready';
    }).catch(function (err) {
      if (gen !== generation) return;
      dialog.dataset.state = 'error';
      setStatus('加载失败：' + err.message + '，关掉再点「我的记忆」可以重试', 'error');
    });
  }

  function open() {
    generation += 1;   // 新一代：上一次打开（可能还是别的账号）的响应全部作废
    busy = false;
    editingId = null;
    snapshot = null;
    listEl.textContent = '';
    emptyEl.hidden = true;
    countEl.textContent = '0 / ' + MAX_ITEMS;
    toggleBtn.setAttribute('aria-checked', 'false');
    toggleBtn.setAttribute('aria-busy', 'false');
    toggleText.textContent = '已关闭';
    clearBtn.hidden = true;
    clearBtn.disabled = true;
    setStatus('');
    if (!dialog.open) dialog.showModal();
    load(generation);
  }

  function toggle() {
    // 快照还没到（首屏加载中 / 加载失败）就先不写：避免拿着「猜的」开关状态去 PUT
    if (busy || !snapshot) return;
    const gen = generation;
    const next = !(snapshot && snapshot.enabled);
    busy = true;
    toggleBtn.setAttribute('aria-busy', 'true');
    dialog.dataset.state = 'saving';
    setStatus('保存中…');
    api('/api/memory', {
      method: 'PUT',
      body: JSON.stringify({ enabled: next }),
    }).then(function (data) {
      if (gen !== generation) return;
      apply(data);
      setStatus(next ? '已开启：之后新发的偏好和事实才会被记下来' : '已关闭：记忆保留，但不再用于对话', 'ok');
      dialog.dataset.state = 'ready';
    }).catch(function (err) {
      if (gen !== generation) return;
      setStatus('保存失败：' + err.message + '，可以再点一次重试', 'error');
      dialog.dataset.state = 'ready';
    }).finally(function () {
      if (gen !== generation) return;
      busy = false;
      toggleBtn.setAttribute('aria-busy', 'false');
    });
  }

  function saveEdit(itemId, rawText) {
    if (busy) return;
    const text = String(rawText || '').trim();
    if (!text) {
      setStatus('记忆内容不能为空', 'error');
      return;
    }
    if (text.length > MAX_TEXT) {
      setStatus('一条记忆最多 ' + MAX_TEXT + ' 字', 'error');
      return;
    }
    if (!window.confirm('保存这条修改？')) return;
    const gen = generation;
    busy = true;
    dialog.dataset.state = 'saving';
    setStatus('保存中…');
    api('/api/memory/' + encodeURIComponent(itemId), {
      method: 'PATCH',
      body: JSON.stringify({ text: text }),
    }).then(function (data) {
      if (gen !== generation) return;
      apply(data);
      setStatus('已保存', 'ok');
      dialog.dataset.state = 'ready';
    }).catch(function (err) {
      if (gen !== generation) return;
      // 输入框还在原地，用户点「保存」就能重试
      setStatus('保存失败：' + err.message + '，可以再点一次重试', 'error');
      dialog.dataset.state = 'ready';
    }).finally(function () {
      if (gen !== generation) return;
      busy = false;
    });
  }

  function removeItem(itemId) {
    if (busy) return;
    if (!window.confirm('删除这条记忆？删掉之后不能恢复。')) return;
    const gen = generation;
    busy = true;
    dialog.dataset.state = 'saving';
    setStatus('删除中…');
    api('/api/memory/' + encodeURIComponent(itemId), {
      method: 'DELETE',
    }).then(function (data) {
      if (gen !== generation) return;
      apply(data);
      setStatus('已删除', 'ok');
      dialog.dataset.state = 'ready';
    }).catch(function (err) {
      if (gen !== generation) return;
      setStatus('删除失败：' + err.message + '，可以再点一次重试', 'error');
      dialog.dataset.state = 'ready';
    }).finally(function () {
      if (gen !== generation) return;
      busy = false;
    });
  }

  function clearAll() {
    if (busy) return;
    if (!window.confirm('清空全部记忆？会删掉所有条目，删了不能恢复；开关状态会保留。')) return;
    const gen = generation;
    busy = true;
    dialog.dataset.state = 'saving';
    setStatus('清空中…');
    api('/api/memory', {
      method: 'DELETE',
    }).then(function (data) {
      if (gen !== generation) return;
      apply(data);
      setStatus('已清空全部记忆', 'ok');
      dialog.dataset.state = 'ready';
    }).catch(function (err) {
      if (gen !== generation) return;
      setStatus('清空失败：' + err.message + '，可以再点一次重试', 'error');
      dialog.dataset.state = 'ready';
    }).finally(function () {
      if (gen !== generation) return;
      busy = false;
    });
  }

  opener.addEventListener('click', open);
  closeBtn.addEventListener('click', function () { dialog.close(); });
  toggleBtn.addEventListener('click', toggle);
  clearBtn.addEventListener('click', clearAll);
  // 点弹窗外面的遮罩也关掉
  dialog.addEventListener('click', function (event) {
    if (event.target === dialog) dialog.close();
  });
})();

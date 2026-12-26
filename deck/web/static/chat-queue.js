/* 队列的消费、暂停和换轮都在服务端发生。本页只在用户操作时写入。 */
window.createChatQueue = function createChatQueue(options) {
  'use strict';
  const { draft, accepted, refreshControls, observe, isBusy } = options;
  const panel = document.getElementById('chat-queue');
  if (!panel) return null;
  const toggle = document.getElementById('queue-toggle');
  const list = document.getElementById('queue-items');
  const add = document.getElementById('queue-add');
  const resume = document.getElementById('queue-resume');
  const status = document.getElementById('queue-status');
  const drafts = document.getElementById('queue-drafts');
  const warning = document.getElementById('queue-warning');
  let current = null;
  let timer;
  let canAdd = false;

  function uuid() {
    if (crypto.randomUUID) return crypto.randomUUID();
    // 局域网 HTTP 页面也能生成符合 UUID v4 的随机请求号。
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    return Array.from(bytes, (n, i) => ([4, 6, 8, 10].includes(i) ? '-' : '') + n.toString(16).padStart(2, '0')).join('');
  }

  function action(text, onClick) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = text;
    btn.addEventListener('click', onClick);
    return btn;
  }

  function editRow(row, item) {
    const input = document.createElement('textarea');
    input.setAttribute('aria-label', '编辑待发送的文字');
    input.rows = 2;
    input.defaultValue = item.message;
    const cancel = action('取消', () => renderRow(row, item));
    const save = action('保存', () => {
      const message = input.value.trim();
      if (!message) return input.focus();
      mutate(`/${item.id}`, 'PATCH', { message, version: item.version });
    });
    input.addEventListener('keydown', (ev) => {
      if (ev.key === 'Escape' && !ev.isComposing && !cancel.disabled) cancel.click();
    });
    row.replaceChildren(input, cancel, save);
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }

  function renderRow(row, item) {
    row.dataset.queueId = item.id;
    row.dataset.version = item.version;
    const text = document.createElement('div');
    if (item.quote || item.reply_to || item.reply_turn_id) {
      const quote = document.createElement('small');
      quote.textContent = `引用 · ${item.quote || '原消息'}`;
      text.append(quote);
    }
    const message = document.createElement('span');
    message.textContent = item.message;
    text.append(message);
    const edit = action('编辑', () => editRow(row, item));
    const withdraw = action('撤回', () => mutate(`/${item.id}?version=${item.version}`, 'DELETE'));
    row.replaceChildren(text, edit, withdraw);
  }

  // 服务端已经消费或被其他设备改动的行，不能再就地保存。留下原稿供用户复制。
  function preserveEdit(row) {
    const input = row.querySelector('textarea');
    if (!input || !input.value || input.value === input.defaultValue) return;
    const entry = document.createElement('div');
    const label = document.createElement('label');
    label.textContent = '队列已变更，未保存的文字可在这里复制';
    const copy = document.createElement('textarea');
    copy.readOnly = true;
    copy.rows = 2;
    copy.value = input.value;
    copy.addEventListener('focus', () => copy.select());
    label.append(copy);
    entry.append(label, action('关闭', () => {
      entry.remove();
      controls(canAdd);
    }));
    drafts.append(entry);
  }

  // 轮询只增删、更新发生变化的行，保留正在打字的光标和选区。
  function renderItems(items, savedId) {
    const rows = new Map(Array.from(list.children, row => [row.dataset.queueId, row]));
    const ids = new Set(items.map(item => String(item.id)));
    rows.forEach((row, id) => {
      if (ids.has(id)) return;
      if (id !== savedId) preserveEdit(row);
      row.remove();
    });
    items.forEach((item, index) => {
      const key = String(item.id);
      const next = list.children[index];
      const row = rows.get(key) || document.createElement('div');
      row.setAttribute('role', 'listitem');
      if (savedId === key || current.conflictId === key || row.dataset.version !== String(item.version)) {
        if (savedId !== key) preserveEdit(row);
        renderRow(row, item);
      }
      if (row !== next) list.insertBefore(row, next || null);
    });
  }

  function controls(ready) {
    canAdd = ready;
    const state = current?.state;
    const count = state?.items.length || 0;
    add.hidden = !current || !ready;
    add.disabled = !ready || !!current?.writing;
    const paused = !!state?.paused;
    const expanded = toggle.getAttribute('aria-expanded') === 'true';
    const label = paused ? '已暂停' : '稍后发送';
    toggle.textContent = `${label} · ${count} 条`;
    toggle.parentElement.hidden = !count && !paused;
    toggle.disabled = !count;
    list.hidden = !expanded || !count;
    resume.hidden = !paused;
    const running = state?.running || isBusy();
    resume.disabled = !count || running || !!current?.writing;
    const note = [paused ? state.reason : '', paused && running ? '当前回复结束后可恢复发送' : '',
      current?.notice].filter(Boolean).join(' · ');
    if (status.textContent !== note) status.textContent = note;
    warning.hidden = !count && add.hidden && !paused;
    panel.hidden = warning.hidden && !note && !drafts.childElementCount;
  }

  function apply(state, editedId) {
    const previous = current.state;
    current.state = state;
    renderItems(state.items, editedId);
    current.conflictId = null;
    controls(canAdd);
    observe(current.id, state, previous);
  }

  function schedule(view) {
    if (current !== view) return;
    clearTimeout(timer);
    if (document.hidden) return;
    const active = view.state?.items.length || view.state?.running || view.uncertain;
    timer = setTimeout(refresh, active ? 2200 : 8000);
  }

  async function refresh() {
    const view = current;
    if (!view || view.writing) return;
    const request = ++view.request;
    try {
      const resp = await fetch(view.url, { cache: 'no-store', signal: AbortSignal.timeout(15000) });
      if (!resp.ok) throw new Error();
      const state = await resp.json();
      if (view !== current || request !== view.request || !Array.isArray(state?.items)) return;
      // 丢失响应后，只认服务端列表中相同的请求号。没有看到也不能推断未入队。
      if (view.uncertain && state.items.some(item => item.request_id === view.uncertain.body.request_id)) {
        accepted(view.uncertain.body);
        view.uncertain = null;
        view.notice = '';
        refreshControls();
      }
      apply(state);
    } catch (err) {
      // 保留上次快照与草稿，下次轮询或回前台时再读。
    } finally {
      if (request === view.request) schedule(view);
    }
  }

  function setWriting(view, method) {
    view.writing = method;
    for (const node of list.querySelectorAll('button, textarea')) node.disabled = !!method;
    refreshControls();
  }

  async function mutate(suffix, method, body) {
    const view = current;
    if (!view || view.writing) return;
    clearTimeout(timer);
    view.request += 1;
    view.notice = '';
    setWriting(view, suffix || 'add');
    let reload = false;
    try {
      const resp = await fetch(view.url + suffix, {
        method, signal: AbortSignal.timeout(15000),
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      });
      const result = await resp.json();
      if (view !== current) return;
      if (!resp.ok) {
        if (resp.status >= 500) throw new Error();
        if (!suffix) view.uncertain = null;
        view.notice = typeof result.detail === 'string' ? result.detail : '队列操作失败，请核对后重试';
        if (resp.status === 409) {
          if (method === 'PATCH') view.conflictId = suffix.slice(1);
          reload = true;
        }
        return;
      }
      if (!Array.isArray(result?.items)) throw new Error();
      if (!suffix) {
        view.uncertain = null;
        accepted(body);
        toggle.setAttribute('aria-expanded', 'true');
      }
      apply(result, method === 'PATCH' ? suffix.slice(1) : undefined);
    } catch (err) {
      if (view !== current) return;
      view.notice = suffix ? '操作结果未确认，请核对队列' : '未确认是否已入队，请先核对队列和历史消息';
      reload = true;
    } finally {
      if (view === current) {
        setWriting(view, '');
        if (reload) refresh();
        else schedule(view);
      }
    }
  }

  add.addEventListener('click', () => {
    if (!current || !canAdd || current.writing) return;
    const data = draft();
    if (!data.turn_id || !data.message) return;
    const key = JSON.stringify(data);
    if (current.uncertain?.key !== key) {
      current.uncertain = { key, body: { ...data, request_id: uuid() } };
    }
    mutate('', 'POST', current.uncertain.body);
  });
  resume.addEventListener('click', () => {
    const head = list.firstElementChild?.dataset;
    if (resume.disabled || !head || !current?.state?.paused) return;
    mutate('/resume', 'POST', { id: Number(head.queueId), version: Number(head.version) });
  });
  toggle.addEventListener('click', () => {
    toggle.setAttribute('aria-expanded', String(list.hidden));
    controls(canAdd);
  });

  function open(id) {
    if (current?.id !== id) {
      clearTimeout(timer);
      current = id ? { id, url: `/api/sessions/${encodeURIComponent(id)}/queue`, request: 0 } : null;
      list.replaceChildren();
      drafts.replaceChildren();
      toggle.setAttribute('aria-expanded', 'true');
      refreshControls();
    }
    refresh();
  }

  if (window.ResizeObserver) {
    const composer = document.getElementById('composer');
    const jump = document.getElementById('to-bottom');
    new ResizeObserver(() => { jump.style.bottom = `${composer.offsetHeight + 16}px`; }).observe(composer);
  }
  return { open, controls, refresh, get adding() { return current?.writing === 'add'; } };
};

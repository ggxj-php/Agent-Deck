/* 聊天页的消息操作。引用只读主流程交给我们的公开正文，不从气泡取 innerText，
   这样工具结果、思考过程、记忆和其他操作按钮都不会混入引用。 */
window.createConversation = function createConversation(hooks) {
  'use strict';
  const { sessionId, jump, branch, isBusy, closeSidebar, refreshSessions } = hooks;

  const input = document.getElementById('input');
  const messages = new WeakMap();
  const speaker = role => role === 'user' ? '我' : '助手';
  const status = text => { document.getElementById('status').textContent = text; };
  const initialHint = '搜索所有会话的标题和消息正文';
  const draft = element('div');
  draft.id = 'reply-draft';
  draft.hidden = true;
  document.getElementById('composer').prepend(draft);
  const opener = button('', search);
  opener.id = 'side-search';
  opener.title = '搜索会话';
  opener.setAttribute('aria-label', opener.title);
  document.querySelector('#sidebar .side-head').append(opener);

  let reply = null;
  let dialog = null;
  let branching = false;

  function element(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    return node;
  }

  function button(label, action, cls = 'cv-action') {
    const btn = element('button', cls, label);
    btn.type = 'button';
    btn.addEventListener('click', action);
    return btn;
  }

  function close() {
    if (dialog) {
      dialog.close();
      dialog.remove();
      dialog = null;
    }
  }

  // 每次打开用独立节点。异步回调只接触自己的弹窗，关闭立即清掉原文和表单。
  function sheet(title) {
    close();
    const panel = element('dialog', 'cv-sheet');
    dialog = panel;
    const head = element('div', 'cv-head');
    const dismiss = button('×', close, 'cv-close');
    dismiss.setAttribute('aria-label', '关闭');
    head.append(element('h2', '', title), dismiss);
    const body = element('div', 'cv-body');
    const note = element('p', 'cv-note');
    note.setAttribute('role', 'status');
    panel.setAttribute('aria-label', title);
    panel.append(head, body);
    panel.addEventListener('close', () => {
      if (panel === dialog) close();
    });
    document.body.append(panel);
    panel.showModal();
    return { panel, body, note };
  }

  document.addEventListener('visibilitychange', () => { if (document.hidden) close(); });
  window.addEventListener('pagehide', close);

  function citation(ref, prefix) {
    const content = element('span', 'cv-citation');
    content.append(element('b', '', prefix + speaker(ref.role)), element('span', '', ref.text));
    return content;
  }

  function clear() {
    reply = null;
    draft.replaceChildren();
    draft.hidden = true;
  }

  function payload() {
    if (!reply || reply.sid !== sessionId()) return {};
    const result = reply.id ? { reply_to: reply.id } : { reply_turn_id: reply.turn };
    if (!reply.id && Number.isSafeInteger(reply.segment)) result.reply_segment = reply.segment;
    if (reply.quote) result.quote = reply.text;
    return result;
  }

  function preview() {
    if (!reply || reply.sid !== sessionId()) return null;
    const { id, role, text, segment } = reply;
    return { id, role, text, segment };
  }

  // 与服务端的纯文字视图一致，选段里也不含交付物标记、附件摘要和表情占位符。
  function plain(item) {
    return String(item.text || '')
      .replace(/\n*\[\[artifact:[0-9a-f]{16}\|[^\]\n]*\]\]\n*/g, '\n')
      .replace(/^\[(?:附件|图片) #[0-9a-f]+[ \t]+uploads\/[^\r\n]*\]\r?$/gim, '')
      .replace(/\[(?:附件|图片) #[0-9a-f]+(?:\s+uploads\/[^\]]*)?\]/gi, '')
      .replace(/\[sticker:[^\]]*\]/gi, '').trim();
  }

  function quoteMessage(state, source, selected, note) {
    const { item } = state;
    const part = selected?.trim();
    if (selected != null && (!part || !source.includes(part))) {
      note.textContent = '请在消息原文中选中要引用的文字。';
      return;
    }
    if (part && Array.from(part).length > 2000) {
      note.textContent = '选段最多 2000 字，请缩短后再试。';
      return;
    }
    const text = part || Array.from(source.slice(0, 1000)).slice(0, 500).join('');
    if (!text || !plain(item).includes(text)) {
      note.textContent = '消息内容已变化，请重新选择。';
      return;
    }
    // 正在生成的引用必须冻结点击时的内容。稳定消息默认交给服务端取前 500 字。
    reply = { sid: sessionId(), role: item.role, id: item.id || null, turn: item.turn_id, segment: item.segment,
      text, quote: !!part || !item.id || !state.stableAtOpen };
    close();
    const cancel = button('×', () => { clear(); input.focus(); }, 'cv-dismiss');
    cancel.setAttribute('aria-label', '取消引用');
    draft.replaceChildren(citation(reply, '正在引用 · '), cancel);
    draft.hidden = false;
    input.focus();
  }

  function actions(state, selection) {
    const { item } = state;
    const source = plain(item);
    state.stableAtOpen = !!item.id;
    const { panel, body, note } = sheet('消息操作');
    if (source) {
      const choose = part => quoteMessage(state, source, part, note);
      const label = item.id ? '引用这条消息' : '引用当前内容';
      body.append(element('p', 'cv-preview', source.slice(0, 240)),
        button(label, () => choose(), 'cv-action cv-primary cv-quote'));
      if (source.length > 500 && Array.from(source.slice(0, 1001)).length > 500) {
        body.append(element('p', 'cv-hint', '默认引用前 500 字，可选取其他段落。'));
      }
      if (selection && source.includes(selection)) {
        body.append(button('引用所选文字', () => choose(selection)));
      }
      body.append(button('选段引用', () => {
        const text = element('textarea');
        text.value = source;
        text.readOnly = true;
        text.rows = 7;
        text.setAttribute('aria-label', '消息原文');
        const confirm = button('引用所选文字', () => {
          choose(text.value.slice(text.selectionStart, text.selectionEnd));
        }, 'cv-action cv-primary');
        note.textContent = '';
        body.replaceChildren(element('p', 'cv-hint', '长按或拖动选择原文中的一段，最多 2000 字。'),
          text, confirm, note);
        text.focus();
      }));
    }
    if (!source) body.append(element('p', 'cv-hint', '这条消息还没有可引用的文字。'));
    if (item.id) {
      const make = button('从这里创建分支', () => createBranch(item.id, panel, make, note));
      body.append(make, element('p', 'cv-hint', '保留到这条为止的对话文字，原会话不变。文件、工作区和操作卡片不会复制。'));
    }
    body.append(note);
  }

  async function createBranch(id, panel, make, note) {
    if (branching) return;
    if (isBusy()) {
      note.textContent = '请等当前回复结束后再创建分支。';
      return;
    }
    const sid = sessionId();
    branching = make.disabled = true;
    note.textContent = '正在创建分支…';
    let created = false;
    try {
      const response = await fetch(`/api/sessions/${encodeURIComponent(sid)}/branch`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message_id: id }),
      });
      if (!response.ok) {
        note.textContent = response.status === 404 ? '原消息已不可用。' : '创建失败，请稍后重试。';
        return;
      }
      const result = await response.json();
      if (!result.id) throw new Error();
      created = true;
      if (!panel.open || sessionId() !== sid) {
        await refreshSessions();
        return;
      }
      close();
      if (!await branch(result)) status('分支已创建，可在会话列表中打开。');
    } catch {
      if (created) status('分支已创建，可在会话列表中打开。');
      else note.textContent = '未能确认创建结果，请先查看会话列表。';
    } finally {
      branching = make.disabled = false;
    }
  }

  function longPress(bubble, show) {
    let timer, x, y;
    const cancel = () => { clearTimeout(timer); timer = null; };
    bubble.addEventListener('pointerdown', event => {
      cancel();
      if (event.pointerType !== 'touch' || event.target.closest('a, button, input, textarea, summary, img, iframe')) return;
      if (event.target.closest('details') && !event.target.closest('.content')) return;
      x = event.clientX;
      y = event.clientY;
      timer = setTimeout(() => {
        if (bubble.isConnected && !dialog) show(event.target);
      }, 450);
    });
    bubble.addEventListener('pointermove', event => {
      if (timer && Math.hypot(event.clientX - x, event.clientY - y) > 10) cancel();
    });
    for (const name of ['pointerup', 'pointercancel', 'pointerleave']) bubble.addEventListener(name, cancel);
    bubble.addEventListener('contextmenu', event => { if (dialog?.open) event.preventDefault(); });
  }

  function message(row, item) {
    let state = messages.get(row);
    if (!state) {
      const bubble = row.querySelector('.bubble');
      let column = row.querySelector('.msg-col');
      if (!column) {
        column = element('div', 'msg-col');
        bubble.replaceWith(column);
        column.append(bubble);
      }
      let bar = column.querySelector('.msg-acts');
      if (!bar) {
        bar = element('div', 'msg-acts');
        column.append(bar);
      }
      state = { bar, column };
      messages.set(row, state);
      const sourceAt = node => {
        for (; node && node !== bubble; node = node.parentNode) {
          const source = hooks.sourceOf(node);
          if (source) return source;
        }
      };
      const show = target => {
        const selection = window.getSelection();
        const selected = selection && bubble.contains(selection.anchorNode) && bubble.contains(selection.focusNode)
          ? selection.toString().trim() : '';
        // 点击时锁定对应段，后续流式正文仍可继续更新这个气泡。
        const start = selected && sourceAt(selection.anchorNode);
        const source = sourceAt(target) || start || state.item;
        const withinSource = !start || (start === source && sourceAt(selection.focusNode) === source);
        actions({ item: source }, withinSource ? selected : '');
      };
      const more = button('', () => show(), 'msg-act cv-more');
      more.innerHTML = `<span><svg viewBox="0 0 20 20" aria-hidden="true" fill="currentColor">
        <path d="M3 4h6v5c0 3.7-1.9 6.1-5.3 7.1l-.8-2.2C5 13.1 6 12 6.1 10H3zm9 0h6v5c0 3.7-1.9 6.1-5.3 7.1l-.8-2.2C14 13.1 15 12 15.1 10H12z"/>
      </svg>引用</span>`;
      more.title = '引用或创建分支';
      more.setAttribute('aria-label', '引用及更多消息操作');
      more.setAttribute('aria-haspopup', 'dialog');
      more.addEventListener('mousedown', event => event.preventDefault()); // 保留鼠标选区
      bar.append(more);
      state.more = more;
      longPress(bubble, target => { if (!more.hidden) show(target); });
    }
    state.item = item;
    state.more.hidden = !item.id && !item.turn_id;
    // 只给生成中的草稿补编号。旧历史可能没有段号，重绘时不能覆盖已选的消息。
    if (item.id && item.turn_id && item.role === 'assistant' && reply?.turn === item.turn_id &&
        !reply.id && reply.sid === sessionId() && reply.segment === item.segment) {
      reply.id = item.id;
    }
    if (item.reply) {
      const ref = item.reply;
      const view = button('', () => jump(sessionId(), ref.id), 'cv-reference');
      view.setAttribute('aria-label', '查看引用原文');
      view.disabled = !ref.id;
      view.append(citation(ref, '引用 · '));
      state.ref?.remove();
      state.column.prepend(view);
      state.ref = view;
    }
    if (item.role === 'assistant' && item.id && item.memory_count > 0) {
      state.memory?.remove();
      state.memory = button(`本次带入了 ${item.memory_count} 条记忆`, () => trace(item), 'msg-act cv-trace');
      state.bar.append(state.memory);
    }
  }

  function resultRow(hit, query) {
    const result = button('', () => {
      close();
      closeSidebar();
      jump(hit.session_id, hit.message_id || 0);
    }, 'cv-result');
    const title = hit.role === 'title';
    const summary = title ? hit.title : hit.snippet;
    result.append(element('small', '', title ? '会话标题' : `${hit.title} · ${speaker(hit.role)}`));
    const pos = summary.toLowerCase().indexOf(query.toLowerCase());
    if (pos < 0) result.append(summary);
    else result.append(summary.slice(0, pos), element('mark', '', summary.slice(pos, pos + query.length)),
      summary.slice(pos + query.length));
    return result;
  }

  function search() {
    const { panel, body, note } = sheet('搜索会话');
    const field = element('input', 'cv-search');
    field.type = 'search';
    field.autocomplete = 'off';
    field.placeholder = '搜索标题或消息';
    field.setAttribute('aria-label', field.placeholder);
    body.before(field);
    const list = element('div');
    const more = button('加载更多结果', () => load(version));
    more.hidden = true;
    note.textContent = initialHint;
    body.append(list, note, more);
    let version = 0, timer;
    async function load(request) {
      if (!panel.open || request !== version) return;
      const q = field.value.trim();
      const params = { q, limit: 20, offset: list.childElementCount };
      more.hidden = true;
      note.textContent = '搜索中…';
      try {
        // 关键词放在请求正文中，避免出现在代理访问日志的 URL 里。
        const response = await fetch('/api/search', {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(params), cache: 'no-store',
        });
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (!panel.open || request !== version) return;
        for (const hit of data.items) list.append(resultRow(hit, q));
        note.textContent = list.childElementCount ? '' : '没找到匹配的会话或消息。';
        more.textContent = '加载更多结果';
        more.hidden = !data.has_more;
      } catch {
        if (!panel.open || request !== version) return;
        note.textContent = '未能加载搜索结果。';
        more.textContent = '重试';
        more.hidden = false;
      }
    }
    function update(event) {
      const request = ++version;
      clearTimeout(timer);
      more.hidden = true;
      list.replaceChildren();
      note.textContent = initialHint;
      if (event.isComposing) return;
      const text = field.value.trim();
      if (Array.from(text).length > 100) {
        note.textContent = '搜索文字最多 100 字。';
        return;
      }
      if (text) timer = setTimeout(() => load(request), 240);
    }
    field.addEventListener('input', update);
    field.addEventListener('compositionend', update);
    field.focus();
  }

  function trace(message) {
    const { panel, body, note } = sheet('本次带入的记忆');
    const path = `/api/sessions/${encodeURIComponent(sessionId())}/messages/${message.id}/memories`;
    const list = element('div');
    const kinds = { memory: '长期记忆', profile: '偏好与习惯', task: '跟进事项', fact: '事实', diary: '日记' };
    const basis = { explicit: '你的原话', edited: '你已修订', inferred: '推断，待确认', confirmed: '本人已确认', summary: '自动整理' };
    body.append(element('p', 'cv-hint', '这里显示记忆库中的当前内容，纠正会影响之后的对话。'), note, list);
    function expired(response) {
      if (!panel.open) return true;
      if (response.status === 401 || response.status === 412) {
        close();
        status('登录信息已变更，请刷新页面后重试。');
        return true;
      }
      return false;
    }

    async function load() {
      list.replaceChildren();
      note.textContent = '正在读取…';
      try {
        const response = await fetch(path, { cache: 'no-store' });
        if (expired(response)) return;
        if (!response.ok) throw new Error();
        const { items } = await response.json();
        if (!panel.open) return;
        const scope = response.headers.get('X-Memory-Scope');
        const missing = message.memory_count - items.length;
        note.textContent = missing > 0 ? `${missing} 条记忆已不可用。` : '';
        for (const item of items) {
          const card = element('div', 'cv-record');
          const meta = [item.day, kinds[item.kind], basis[item.basis]].filter(Boolean).join(' · ');
          const view = () => {
            card.replaceChildren(element('small', '', meta), element('p', '', item.text));
            if (scope) card.append(button('纠正', () => edit(card, item, scope, view)));
          };
          view();
          list.append(card);
        }
      } catch {
        if (panel.open) note.textContent = '这些记忆暂时不可用，请稍后重试。';
      }
    }

    function edit(card, item, scope, view) {
      // 保存会重新读取整组来源，先避免打开多个可能被刷新丢弃的草稿。
      const editors = list.querySelectorAll('button');
      for (const editor of editors) editor.disabled = true;
      const cancel = button('取消', () => {
        for (const editor of editors) editor.disabled = false;
        view();
      });
      const field = element('textarea');
      const limit = item.kind === 'diary' ? 600 : 160;
      field.value = item.text;
      field.rows = item.kind === 'diary' ? 6 : 3;
      field.setAttribute('aria-label', '纠正这条记忆');
      const feedback = element('p', 'cv-note');
      feedback.setAttribute('role', 'status');
      const save = button('保存修改', async () => {
        if (save.disabled) return;
        const text = field.value.trim();
        if (!text || Array.from(text).length > limit) {
          feedback.textContent = `请输入 1 到 ${limit} 字。`;
          return;
        }
        if (!window.confirm('保存这条修改？为避免旧内容写回，将取消正在排队的记忆提取和历史回顾。')) return;
        field.disabled = save.disabled = cancel.disabled = true;
        feedback.textContent = '保存中…';
        try {
          const base = item.source === 'growth' ? '/api/memory/growth/' : '/api/memory/';
          const response = await fetch(base + encodeURIComponent(item.id), {
            method: 'PATCH', body: JSON.stringify({ text }), cache: 'no-store',
            headers: { 'Content-Type': 'application/json', 'X-Memory-Action': '1', 'X-Memory-Scope': scope },
          });
          if (expired(response)) return;
          if (!response.ok && ![404, 409].includes(response.status)) throw new Error();
          // PATCH 返回全库快照，绝不能用它重绘这条答复的来源。
          await load();
        } catch {
          feedback.textContent = '未能保存，请稍后重试。';
        } finally {
          field.disabled = save.disabled = cancel.disabled = false;
        }
      }, 'cv-action cv-primary');
      card.replaceChildren(field, feedback, save, cancel);
      field.focus();
    }
    load();
  }

  return { message, payload, preview, clear, reset() { close(); clear(); } };
};

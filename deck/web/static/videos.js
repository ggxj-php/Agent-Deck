/* 「我的视频」页面：列任务、看进度、播放/下载成片。
 *
 * 数据全部来自本地服务端（/api/videos*），渲染服务的地址和令牌在前端是看不到的。
 * 有任务在排队/渲染时每 10 秒自己刷一次；全部结束就停，省得白跑。 */
(function () {
  'use strict';

  var POLL_MS = 10000;
  var listEl = document.getElementById('vd-list');
  var refreshBtn = document.getElementById('vd-refresh');
  var subEl = document.getElementById('vd-sub');
  var toastEl = document.getElementById('vd-toast');
  var playerEl = document.getElementById('vd-player');
  var videoEl = document.getElementById('vd-video');
  var playerNameEl = document.getElementById('vd-player-name');
  var playerDlEl = document.getElementById('vd-player-dl');

  var timer = null;
  var loading = false;
  var lastItems = [];

  function esc(text) {
    return String(text == null ? '' : text).replace(/[&<>"']/g, function (ch) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
    });
  }

  var toastTimer = null;
  function toast(text) {
    toastEl.textContent = text;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.hidden = true; }, 2600);
  }

  function ago(ts) {
    if (!ts) return '';
    var diff = Date.now() / 1000 - ts;
    if (diff < 60) return '刚刚';
    if (diff < 3600) return Math.floor(diff / 60) + ' 分钟前';
    if (diff < 86400) return Math.floor(diff / 3600) + ' 小时前';
    var d = new Date(ts * 1000);
    return (d.getMonth() + 1) + '月' + d.getDate() + '日';
  }

  function clock(ts) {
    if (!ts) return '';
    var d = new Date(ts * 1000);
    function p(n) { return n < 10 ? '0' + n : '' + n; }
    return (d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
  }

  function request(path, options) {
    var opts = options || {};
    opts.credentials = 'same-origin';
    opts.headers = opts.headers || {};
    return fetch(path, opts).then(function (resp) {
      if (resp.status === 401) {
        location.href = '/login';
        return Promise.reject(new Error('未登录'));
      }
      return resp.json().catch(function () { return {}; }).then(function (data) {
        if (!resp.ok) {
          var msg = (data && (data.detail || data.error)) || ('请求失败（' + resp.status + '）');
          throw new Error(typeof msg === 'string' ? msg : '请求失败');
        }
        return data;
      });
    });
  }

  function card(item) {
    var state = item.state || 'unknown';
    var wrap = document.createElement('div');
    wrap.className = 'vd-card';

    var metaBits = [];
    if (item.duration) metaBits.push('目标 ' + item.duration + ' 秒');
    if (item.duration_seconds) metaBits.push('成片 ' + item.duration_seconds + ' 秒');
    if (item.tts === false) {
      metaBits.push('无配音');
    } else {
      metaBits.push(item.voice_text ? '音色 ' + item.voice_text : '带配音');
    }
    metaBits.push(clock(item.created_at));

    var html = '' +
      '<div class="vd-card-top">' +
        '<div class="vd-card-topic">' + esc(item.title || item.topic || '未命名任务') + '</div>' +
        '<span class="vd-badge ' + esc(state) + '">' + esc(item.stage_text || state) + '</span>' +
      '</div>' +
      '<div class="vd-meta">' + metaBits.map(function (bit) {
        return '<span>' + esc(bit) + '</span>';
      }).join('') + '</div>';

    if (state === 'running') {
      var pct = (item.render_percent !== null && item.render_percent !== undefined)
        ? item.render_percent : (item.percent || 0);
      html += '<div class="vd-bar"><i style="width:' + Math.max(2, pct) + '%"></i></div>' +
              '<div class="vd-eta">' + esc(item.eta || '正在渲染') +
              (pct ? '（' + pct + '%）' : '') + '</div>';
    } else if (state === 'queued') {
      html += '<div class="vd-eta">' +
              (item.position ? '排队第 ' + item.position + ' 位 · ' : '') +
              esc(item.eta || '等待开始') + '</div>';
    }

    if (state === 'failed' && item.error) {
      html += '<div class="vd-err">' + esc(item.error) + '</div>';
    }

    var acts = [];
    if (item.can_download) {
      acts.push('<button type="button" class="vd-btn primary" data-act="play">▶ 播放</button>');
      acts.push('<a class="vd-btn" data-act="download" download href="/api/videos/' +
                encodeURIComponent(item.id) + '/file">下载</a>');
    }
    if (item.can_cancel) {
      acts.push('<button type="button" class="vd-btn ghost" data-act="cancel">取消</button>');
    }
    acts.push('<button type="button" class="vd-btn danger" data-act="delete">删除记录</button>');
    html += '<div class="vd-acts">' + acts.join('') + '</div>';

    wrap.innerHTML = html;

    wrap.addEventListener('click', function (ev) {
      var btn = ev.target.closest('[data-act]');
      if (!btn) return;
      var act = btn.getAttribute('data-act');
      if (act === 'play') play(item);
      else if (act === 'download') toast('开始下载，稍等…');
      else if (act === 'cancel') cancelJob(item);
      else if (act === 'delete') deleteJob(item);
    });

    return wrap;
  }

  function render(items, summary) {
    listEl.innerHTML = '';
    document.getElementById('vd-active').textContent = summary.active || 0;
    document.getElementById('vd-done').textContent = summary.done || 0;
    document.getElementById('vd-total').textContent = summary.total || 0;

    if (!items.length) {
      listEl.innerHTML = '<div class="vd-empty">还没有视频任务。<br>' +
        '回到对话里说一句「帮我做个视频，讲讲<code>为什么锂电池会起火</code>」，' +
        '任务就会出现在这里。</div>';
      return;
    }
    items.forEach(function (item) { listEl.appendChild(card(item)); });
  }

  function syncTimer(hasActive) {
    if (hasActive && !timer) {
      timer = setInterval(function () {
        if (document.hidden) return;
        load(true);
      }, POLL_MS);
    } else if (!hasActive && timer) {
      clearInterval(timer);
      timer = null;
    }
  }

  function load(silent) {
    if (loading) return;
    loading = true;
    if (!silent) {
      refreshBtn.classList.add('busy');
      refreshBtn.textContent = '刷新中…';
    }
    request('/api/videos').then(function (data) {
      if (data.configured === false) {
        listEl.innerHTML = '<div class="vd-empty">视频生成还没接上。<br>' +
          '管理员在后台「接口设置 → 视频生成」填好地址和令牌就能用了。</div>';
        subEl.textContent = '视频服务未配置';
        syncTimer(false);
        return;
      }
      lastItems = data.items || [];
      var summary = data.summary || {};
      subEl.textContent = summary.active
        ? summary.active + ' 个任务在排队/渲染（每 10 秒自动刷新）'
        : '生成任务在这里排队、出片、下载';
      render(lastItems, summary);
      syncTimer((summary.active || 0) > 0);
    }).catch(function (err) {
      if (!silent) toast(err.message || '加载失败');
    }).then(function () {
      loading = false;
      refreshBtn.classList.remove('busy');
      refreshBtn.textContent = '刷新';
    });
  }

  function play(item) {
    var url = '/api/videos/' + encodeURIComponent(item.id) + '/file?inline=1';
    playerNameEl.textContent = item.title || item.topic || '成片';
    playerDlEl.setAttribute('href', '/api/videos/' + encodeURIComponent(item.id) + '/file');
    playerDlEl.setAttribute('download', '');
    videoEl.src = url;
    playerEl.hidden = false;
    var p = videoEl.play();
    if (p && p.catch) p.catch(function () { /* 用户自己点播放就行 */ });
  }

  function closePlayer() {
    playerEl.hidden = true;
    videoEl.pause();
    videoEl.removeAttribute('src');
    videoEl.load();
  }

  function cancelJob(item) {
    if (!confirm('取消「' + (item.title || item.topic) + '」？\n还没开始渲染的才能取消。')) return;
    request('/api/videos/' + encodeURIComponent(item.id) + '/cancel', { method: 'POST' })
      .then(function () { toast('已取消'); load(true); })
      .catch(function (err) { toast(err.message || '取消失败'); });
  }

  function deleteJob(item) {
    if (!confirm('从列表里删掉「' + (item.title || item.topic) + '」？\n只删这条记录，已经出好的片子还在服务器上。')) return;
    request('/api/videos/' + encodeURIComponent(item.id), { method: 'DELETE' })
      .then(function () { toast('已删除'); load(true); })
      .catch(function (err) { toast(err.message || '删除失败'); });
  }

  refreshBtn.addEventListener('click', function () { load(false); });
  document.getElementById('vd-player-close').addEventListener('click', closePlayer);
  playerEl.addEventListener('click', function (ev) {
    if (ev.target === playerEl) closePlayer();
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key === 'Escape' && !playerEl.hidden) closePlayer();
  });
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) load(true);
  });

  load(false);
})();

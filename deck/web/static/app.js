'use strict';

/* 网页前端：把后端的 SSE 事件流画成聊天记录。
   会话 id 存在 sessionStorage，点「新会话」换一个 id，历史就重开一份。
   用 sessionStorage 而不是 localStorage：它按标签页隔离，开两个标签页就是
   两个独立会话；同一标签页刷新仍保留，关掉标签页才丢。 */

const STORAGE_KEY = 'taffy_session_id';
/* 「深度思考」开关存 localStorage（跟会话 id 不一样：这个希望同一个浏览器
   里所有标签页共用、刷新也在）。默认是开。 */
const THINK_KEY = 'taffy_thinking';
let AVATAR = '/static/avatar.jpg';
/* 当前人设（名字、头像、欢迎语、输入框提示、状态文案都从后端拿，换人设不用改前端） */
let personaInfo = null;

const onlineText = () => (personaInfo && personaInfo.status_online) || '在线';
const thinkingText = () => (personaInfo && personaInfo.status_thinking) || '正在思考…';

/* 换网页图标：删掉旧的 link 再新建一个（带时间戳绕开缓存），最稳 */
function setFavicon(url) {
  if (!url) return;
  const full = url + (url.includes('?') ? '&' : '?') + 'v=' + Date.now();
  document.querySelectorAll('link[rel="icon"], link[rel="shortcut icon"], link[rel^="icon"]')
    .forEach((node) => node.remove());
  const link = document.createElement('link');
  link.rel = 'icon';
  link.type = full.includes('.png') || full.includes('/api/persona/icon') ? 'image/png' : '';
  link.href = full;
  document.head.appendChild(link);
}

/* 主题色：把一个 #rrggbb 往白 / 黑方向混，得到浅色档和深色档 */
function mixColor(hex, target, ratio) {
  const value = String(hex || '').replace('#', '');
  if (value.length !== 6) return hex;
  const num = parseInt(value, 16);
  const base = {
    r: (num >> 16) & 255, g: (num >> 8) & 255, b: num & 255,
  };
  const to = target === 'white' ? { r: 255, g: 255, b: 255 } : { r: 0, g: 0, b: 0 };
  const blend = (a, b) => Math.round(a + (b - a) * ratio);
  const out = [blend(base.r, to.r), blend(base.g, to.g), blend(base.b, to.b)];
  return '#' + out.map((n) => n.toString(16).padStart(2, '0')).join('');
}

function applyTheme(theme) {
  const color = /^#[0-9a-fA-F]{6}$/.test(theme || '') ? theme : '#5b6b8c';
  const root = document.documentElement.style;
  root.setProperty('--pink', mixColor(color, 'white', 0.25));
  root.setProperty('--pink-dark', color);
  root.setProperty('--pink-deep', mixColor(color, 'black', 0.3));
  root.setProperty('--pink-pale', mixColor(color, 'white', 0.45));
  root.setProperty('--pink-mist', mixColor(color, 'white', 0.78));
  root.setProperty('--bg', mixColor(color, 'white', 0.93));
  root.setProperty('--line', mixColor(color, 'white', 0.7));
  root.setProperty('--accent', color);
}

function applyPersona(info) {
  if (!info) return;
  personaInfo = info;
  const name = info.name || '助手';
  document.title = `${name} · Agent`;
  applyTheme(info.theme);
  const themeMeta = document.querySelector('meta[name="theme-color"]');
  if (themeMeta && /^#[0-9a-fA-F]{6}$/.test(info.theme || '')) {
    themeMeta.content = info.theme;
  }
  // 网页图标跟着身份卡换（favicon 浏览器缓存很凶，重建 link + 加时间戳才换得动）
  if (info.icon) setFavicon(info.icon);
  if (info.avatar) AVATAR = info.avatar;
  document.querySelectorAll('img.avatar, img.side-avatar, img.user-avatar').forEach((img) => {
    img.src = AVATAR;
    img.alt = name;
  });
  const topName = document.getElementById('top-name');
  if (topName) topName.textContent = name;
  if (info.placeholder) inputEl.placeholder = info.placeholder;
}

async function loadPersona() {
  try {
    const resp = await fetch('/api/persona', { cache: 'no-store' });
    if (!resp.ok) return;
    applyPersona(await resp.json());
  } catch (err) {
    /* 拿不到就用内置文案，不影响聊天 */
  }
}

/* 表情包清单从后端读（后台可以增删，加了新的刷新一下就有）。
   读不到就用下面这份内置的兜底，反正不能因为接口挂了就不发表情包。
   文件名带后缀，所以 gif 直接就是动图。 */
const FALLBACK_STICKERS = {
  happy: ['happy1.png', 'happy2.png', 'happy3.png'],
  think: ['think1.png', 'think2.png', 'think3.png'],
  confused: ['confused1.png', 'confused2.png', 'confused3.png'],
  proud: ['proud1.png', 'proud2.png', 'proud3.png'],
  cry: ['cry1.png', 'cry2.png'],
  angry: ['angry1.png', 'angry2.png', 'angry3.png'],
  sleepy: ['sleepy1.png', 'sleepy2.png'],
  love: ['love1.png', 'love2.png', 'love3.png'],
};

let stickerLib = null;

async function loadStickerLib() {
  try {
    const resp = await fetch('/api/stickers', { cache: 'no-store' });
    if (resp.ok) {
      const data = await resp.json();
      if (data && typeof data === 'object') stickerLib = data;
    }
  } catch (err) {
    /* 用兜底那份 */
  }
}

function stickerPool(mood) {
  const fromServer = stickerLib && stickerLib[mood];
  if (fromServer && fromServer.length) {
    return fromServer.map((item) => item.name || item);
  }
  return FALLBACK_STICKERS[mood] || [];
}

const messagesEl = document.getElementById('messages');
const emptyHeroEl = document.getElementById('empty-hero');
const emptyTitleEl = document.getElementById('empty-title');
const formEl = document.getElementById('composer');
const inputEl = document.getElementById('input');
const sendEl = document.getElementById('send');
const statusEl = document.getElementById('status');
const newChatEl = document.getElementById('new-chat');
const toBottomEl = document.getElementById('to-bottom');
const imageInputEl = document.getElementById('image-input');
const fileInputEl = document.getElementById('file-input');
const pickPlusEl = document.getElementById('pick-plus');
const attachPopEl = document.getElementById('attach-pop');
let pendingFiles = [];            // 已上传、还没发出去的文件 [{id,name,size}]
const FILE_MAX_COUNT = 6;
const FILE_MAX_BYTES = 20 * 1024 * 1024;
const attachBarEl = document.getElementById('attach-bar');
const gitApprovalsEl = document.getElementById('git-approvals');
const ctxBarEl = document.getElementById('ctx-bar');
const ctxFillEl = document.getElementById('ctx-fill');
const ctxTextEl = document.getElementById('ctx-text');
const thinkToggleEl = document.getElementById('think-toggle');

let sessionId = null;      // 当前会话 id（存在后端 SQLite 里）
let me = null;             // 当前登录用户
let sessions = [];         // 侧边栏的会话列表
let busy = false;
let activeReply = null; // 当前 SSE 订阅及本机唯一的停止请求
let pendingImages = []; // 已经选好、还没发出去的多张图片（data URL 列表）
let attachEpoch = 0;    // 切换会话/清空草稿时递增，异步上传回来后据此丢弃旧会话结果

/* Git 一次性审批（待确认操作）：只给网页登录本人明确同意/拒绝。
   批准不是「现在就替用户执行」，而是让助手重新执行同一操作时恰好放行一次；
   因此这里绝不自动确认、也绝不替用户发任何模型消息。 */
let gitApprovals = [];          // 当前会话仍待确认的操作摘要
let gitApprovalEpoch = 0;       // 每次刷新/切会话递增：旧会话迟到的回包直接丢
let gitApprovalTick = null;     // 过期倒计时（每秒一次）
let gitApprovalInflight = false; // 同一时刻只拉一次
let gitApprovalAgain = false;   // 拉取途中又有触发：结束后补拉一次

/* 历史分页：只影响聊天区展示，不影响服务端模型上下文。 */
const HISTORY_PAGE_SIZE = 30;
let historyCursor = 0;
let historyNewest = 0;
let historyHasNewer = false;
let historyNewerEl = null;
let historyEpoch = 0;
let sessionRequest = 0;
let historyTodoEl = null;
let historyHasMore = false;
let historyLoading = false;
let historyMoreEl = null;
const IMAGE_MAX_COUNT = 6;  // 一轮最多几张，和后端 uploads.MAX_COUNT 对齐

marked.setOptions({ gfm: true, breaks: true });

/* 任何接口回 401 都说明登录过期了，直接踢回登录页，别让页面卡在死状态 */
/* 兜底：任何没被 catch 的 JS 错都摆到状态栏上（带错误信息），
   免得页面挂了却只显示一句「连不上服务」，查都没法查。 */
window.addEventListener('error', (event) => {
  try {
    const status = document.getElementById('status');
    if (status) status.textContent = '页面出错了：' + (event.message || '未知错误');
  } catch (err) { /* 忽略 */ }
});
window.addEventListener('unhandledrejection', (event) => {
  try {
    const status = document.getElementById('status');
    const reason = event.reason;
    if (status) {
      status.textContent = '页面出错了：' + ((reason && reason.message) || reason || '未知错误');
    }
  } catch (err) { /* 忽略 */ }
});

const _realFetch = window.fetch.bind(window);
window.fetch = async (input, init) => {
  const resp = await _realFetch(input, init);
  if (resp.status === 401 && !String(input).includes('/api/auth/login')
      && !String(input).includes('/api/auth/register')) {
    location.replace('/login');
    throw new Error('登录过期了');
  }
  return resp;
};

const sidebarEl = document.getElementById('sidebar');
const sideScrimEl = document.getElementById('side-scrim');
const sideToggleEl = document.getElementById('side-toggle');
const sideListEl = document.getElementById('side-list');
const sideNameEl = document.getElementById('side-name');
const sideInviteEl = document.getElementById('side-invite');
const sideInviteCodeEl = document.getElementById('side-invite-code');
const sideNewEl = document.getElementById('side-new');
const sideAdminEl = document.getElementById('side-admin');
const sidePassEl = document.getElementById('side-pass');
const sideBindEmailEl = document.getElementById('side-bind-email');
const sideLogoutEl = document.getElementById('side-logout');
const passModalEl = document.getElementById('user-modal');
const passOldEl = document.getElementById('pass-old');
const passNewEl = document.getElementById('pass-new');
const passConfirmEl = document.getElementById('pass-confirm');
const passMsgEl = document.getElementById('pass-msg');
const passOkEl = document.getElementById('pass-ok');
const userOpenEl = document.getElementById('user-open');
const userCloseEl = document.getElementById('user-close');
const userLogoutEl = document.getElementById('user-logout');
const userTitleEl = document.getElementById('user-title');
const userSubEl = document.getElementById('user-sub');
const userInviteEl = document.getElementById('user-invite');
const userCreatedEl = document.getElementById('user-created');
const userSessionsEl = document.getElementById('user-sessions');
const userEmailListEl = document.getElementById('user-email-list');
const userEmailMsgEl = document.getElementById('user-email-msg');
const userBindToggleEl = document.getElementById('user-bind-toggle');
const bindFormEl = document.getElementById('bind-form');
const bindEmailEl = document.getElementById('bind-email');
const bindCodeEl = document.getElementById('bind-code');
const bindSendCodeEl = document.getElementById('bind-send-code');
const bindMsgEl = document.getElementById('bind-msg');
const bindOkEl = document.getElementById('bind-ok');
const bindCancelEl = document.getElementById('bind-cancel');
const userResetFormEl = document.getElementById('user-reset-form');
const userResetEmailFieldEl = document.getElementById('user-reset-email-field');
const userResetEmailEl = document.getElementById('user-reset-email');
const userResetMsgEl = document.getElementById('user-reset-msg');
const userResetSendEl = document.getElementById('user-reset-send');
const userResetHintEl = document.getElementById('user-reset-hint');

const el = (tag, cls) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  return node;
};

// 每个正文块保留自己的引用来源。工具可能把它移入折叠区，编号也可能稍后才到。
const answerSources = new WeakMap();
function markAnswerPart(turn, node) {
  if (!turn.item) return;
  answerSources.set(node, turn.item);
  turn.item.anchor ||= node;
}

const conversation = window.createConversation?.({
  sessionId: () => sessionId,
  sourceOf: node => answerSources.get(node),
  refreshSessions: loadSessions,
  jump: (sid, mid) => switchSession(sid, mid),
  branch: async ({ id }) => {
    const source = sessionId;
    const request = sessionRequest;
    await loadSessions();
    if (sessionId !== source || sessionRequest !== request) return false;
    return switchSession(id);
  },
  isBusy: () => busy,
  closeSidebar,
});

const chatQueue = window.createChatQueue?.({
  isBusy: () => busy,
  draft: () => ({
    message: inputEl.value.trim(),
    thinking: thinkingOn(),
    turn_id: activeReply?.turnId,
    ...replyDraft().fields,
  }),
  accepted: (draft) => {
    if (inputEl.value.trim() === draft.message) {
      inputEl.value = '';
      autosize();
    }
    clearSentReply(draft);
  },
  refreshControls: refreshSendAction,
  observe: observeQueue,
});

function describeMessage(row, item) {
  if (item.id) {
    row.dataset.messageId = item.id;
    if (item.anchor) item.anchor.dataset.segmentId = item.id;
  }
  conversation?.message(row, item);
}

// 仅提交引用坐标和选段。预览只用于自己的气泡，不作为原文交给服务端。
function replyDraft() {
  const { reply_to, reply_turn_id, reply_segment, quote } = conversation?.payload() || {};
  const fields = {};
  if (reply_to) fields.reply_to = reply_to;
  else if (reply_turn_id) {
    fields.reply_turn_id = reply_turn_id;
    if (Number.isSafeInteger(reply_segment)) fields.reply_segment = reply_segment;
  }
  if (quote) fields.quote = quote;
  return { fields, preview: conversation?.preview() };
}

function clearSentReply(fields) {
  const current = conversation?.payload();
  if (!current) return;
  const ids = savedStreamIds.get(fields.reply_turn_id);
  if ((fields.reply_to && fields.reply_to === current.reply_to && fields.quote === current.quote)
      || (fields.reply_turn_id && fields.quote === current.quote &&
          ((fields.reply_turn_id === current.reply_turn_id && fields.reply_segment === current.reply_segment) ||
            (current.reply_to && current.reply_to === ids?.[fields.reply_segment ?? 0])))) {
    conversation.clear();
  }
}

/* ---------------- 数学式子美化 ---------------- */

/* 模型大部分时候用 Unicode 写数学（x²、√、×），本来就正常；只有在写复杂公式时
   才会漏出 LaTeX。旧版用正则一个个替换，碰到嵌套花括号（比如求根公式里的
   \frac{-b\pm\sqrt{b^2-4ac}}{2a}）就全盘失效，矩阵更是原样吐出来。
   这里改成真正扫描一遍：花括号配对、递归转换，转换不了的保持原样，绝不吞内容。
   代码块和行内代码一律原样保留。 */

const MATH_WORDS = {
  // 分隔 / 括号类（表格、条件概率里很常见）
  mid: '|', vert: '|', lvert: '|', rvert: '|', Vert: '‖', backslash: '\\',
  lbrace: '{', rbrace: '}', langle: '⟨', rangle: '⟩',
  // 运算符
  times: '×', cdot: '·', div: '÷', pm: '±', mp: '∓', ast: '∗', star: '⋆',
  oplus: '⊕', otimes: '⊗', bullet: '•',
  // 关系
  le: '≤', leq: '≤', ge: '≥', geq: '≥', ne: '≠', neq: '≠', approx: '≈',
  equiv: '≡', cong: '≅', sim: '∼', simeq: '≃', propto: '∝', ll: '≪', gg: '≫',
  // 大符号
  infty: '∞', sum: '∑', prod: '∏', coprod: '∐',
  int: '∫', iint: '∬', iiint: '∭', oint: '∮',
  partial: '∂', nabla: '∇', forall: '∀', exists: '∃', nexists: '∄',
  // 集合 / 逻辑
  in: '∈', notin: '∉', ni: '∋', subset: '⊂', subseteq: '⊆', supset: '⊃',
  supseteq: '⊇', cup: '∪', cap: '∩', setminus: '∖', emptyset: '∅',
  varnothing: '∅', therefore: '∴', because: '∵', neg: '¬', land: '∧', lor: '∨',
  // 箭头
  rightarrow: '→', to: '→', Rightarrow: '⇒', leftarrow: '←', Leftarrow: '⇐',
  leftrightarrow: '↔', Leftrightarrow: '⇔', Longrightarrow: '⟹', implies: '⟹',
  iff: '⟺', mapsto: '↦', uparrow: '↑', downarrow: '↓',
  // 省略号 / 点
  ldots: '…', cdots: '⋯', dots: '…', vdots: '⋮', ddots: '⋱', prime: '′',
  // 几何
  angle: '∠', perp: '⊥', parallel: '∥', triangle: '△', circ: '∘', degree: '°',
  // 函数名：去掉反斜杠，保持原来的字母
  sin: 'sin', cos: 'cos', tan: 'tan', cot: 'cot', sec: 'sec', csc: 'csc',
  arcsin: 'arcsin', arccos: 'arccos', arctan: 'arctan',
  sinh: 'sinh', cosh: 'cosh', tanh: 'tanh',
  log: 'log', ln: 'ln', lg: 'lg', exp: 'exp', lim: 'lim', max: 'max', min: 'min',
  sup: 'sup', inf: 'inf', det: 'det', dim: 'dim', ker: 'ker', gcd: 'gcd',
  deg: 'deg', arg: 'arg', mod: 'mod', bmod: 'mod',
  // 希腊字母
  alpha: 'α', beta: 'β', gamma: 'γ', delta: 'δ', epsilon: 'ε', varepsilon: 'ε',
  zeta: 'ζ', eta: 'η', theta: 'θ', vartheta: 'ϑ', iota: 'ι', kappa: 'κ',
  lambda: 'λ', mu: 'μ', nu: 'ν', xi: 'ξ', pi: 'π', varpi: 'ϖ', rho: 'ρ',
  varrho: 'ϱ', sigma: 'σ', varsigma: 'ς', tau: 'τ', upsilon: 'υ', phi: 'φ',
  varphi: 'φ', chi: 'χ', psi: 'ψ', omega: 'ω',
  Gamma: 'Γ', Delta: 'Δ', Theta: 'Θ', Lambda: 'Λ', Xi: 'Ξ', Pi: 'Π',
  Sigma: 'Σ', Upsilon: 'Υ', Phi: 'Φ', Psi: 'Ψ', Omega: 'Ω',
  // 其他
  ell: 'ℓ', hbar: 'ℏ', Re: 'ℜ', Im: 'ℑ', aleph: 'ℵ',
  checkmark: '✓', square: '□', blacksquare: '■',
};

// 从 s[i] === '{' 开始找配对的花括号，返回 [内容, 结束位置]；配不上返回 null
function readBrace(s, i) {
  if (s[i] !== '{') return null;
  let depth = 0;
  for (let k = i; k < s.length; k++) {
    const ch = s[k];
    if (ch === '\\') { k++; continue; }   // \{ \} 这种转义不算结构
    if (ch === '{') depth++;
    else if (ch === '}') {
      depth--;
      if (depth === 0) return [s.slice(i + 1, k), k + 1];
    }
  }
  return null;
}

// 读命令后面的一个参数：{...} 或者单个字符
function readArg(s, i) {
  while (i < s.length && s[i] === ' ') i++;
  if (i >= s.length) return null;
  if (s[i] === '{') return readBrace(s, i);
  return [s[i], i + 1];
}

// 矩阵 / cases / aligned 这些环境排一下，别让 \begin{pmatrix} 原样露出来
function renderEnv(env, body) {
  const rows = body.split(/\\\\/)
    .map((r) => r.trim())
    .filter((r) => r.length);
  if (!rows.length) return '';
  const cells = rows.map((r) => r.split('&').map((c) => convertLatex(c.trim())));

  if (env === 'aligned' || env === 'align' || env === 'gathered' || env === 'split' ||
      env === 'equation' || env === 'gather') {
    // 多行推导：一行一段，保持原来的顺序
    return '<span class="math-lines">' + cells.map((r) => r.join(' ')).join('<br>') + '</span>';
  }
  const cls = env === 'cases' ? 'math-cases' : 'math-mat';
  const trs = cells.map((r) => '<tr>' + r.map((c) => '<td>' + c + '</td>').join('') + '</tr>').join('');
  return '<table class="' + cls + '"><tbody>' + trs + '</tbody></table>';
}

// 递归转换一段 LaTeX
function convertLatex(src) {
  let out = '';
  let i = 0;
  while (i < src.length) {
    const ch = src[i];

    if (ch === '\\') {
      // \{ \} \% \& \_ \# 这类是「转义成字面量」，直接输出后面的字符
      const esc = src[i + 1];
      if (esc && '{}%&_#'.includes(esc)) {
        out += esc;
        i += 2;
        continue;
      }
      const m = /^\\([A-Za-z]+|[,;:! ])/.exec(src.slice(i));
      if (!m) { out += ch; i++; continue; }
      const name = m[1];
      i += m[0].length;

      // \frac{a}{b}
      if (name === 'frac' || name === 'dfrac' || name === 'tfrac') {
        const a = readArg(src, i);
        if (!a) { out += 'frac'; continue; }
        const b = readArg(src, a[1]);
        if (!b) { out += '(' + convertLatex(a[0]) + ')/'; i = a[1]; continue; }
        const fa = convertLatex(a[0]);
        const fb = convertLatex(b[0]);
        // 简单的 a/b 不加括号，复杂一点的才包起来
        const simple = /^[\w\u0370-\u03ff.]+$/.test(fa) && /^[\w\u0370-\u03ff.]+$/.test(fb);
        out += simple ? fa + '/' + fb : '(' + fa + ')/(' + fb + ')';
        i = b[1];
        continue;
      }

      // \sqrt{x} / \sqrt[n]{x}
      if (name === 'sqrt') {
        let deg = '';
        if (src[i] === '[') {
          const close = src.indexOf(']', i);
          if (close > 0) { deg = src.slice(i + 1, close); i = close + 1; }
        }
        const a = readArg(src, i);
        if (!a) { out += '√'; continue; }
        out += (deg ? '<sup>' + deg + '</sup>' : '') + '√(' + convertLatex(a[0]) + ')';
        i = a[1];
        continue;
      }

      // \text{...} 这类只取里面的文字
      if (name === 'text' || name === 'mathrm' || name === 'mathbf' || name === 'mathit' ||
          name === 'mathsf' || name === 'mathtt' || name === 'operatorname' || name === 'mathcal' ||
          name === 'textbf' || name === 'textit' || name === 'textrm' || name === 'textsf' ||
          name === 'texttt' || name === 'textnormal' || name === 'boxed' ||
          name === 'overline' || name === 'underline') {
        const a = readArg(src, i);
        if (a) { out += convertLatex(a[0]); i = a[1]; continue; }
      }

      // \begin{pmatrix} ... \end{pmatrix}
      if (name === 'begin') {
        const a = readArg(src, i);
        if (a) {
          const env = a[0].trim();
          const endTag = '\\end{' + env + '}';
          const endIdx = src.indexOf(endTag, a[1]);
          if (endIdx >= 0) {
            const body = src.slice(a[1], endIdx);
            // document 只是个外壳，里面照常转
            out += (env === 'document') ? convertLatex(body) : renderEnv(env, body);
            i = endIdx + endTag.length;
            continue;
          }
        }
        continue;
      }

      // 导言区命令：整条丢掉（连同它的 {...} 参数）
      if (name === 'documentclass' || name === 'usepackage' || name === 'pagestyle' ||
          name === 'thispagestyle' || name === 'setlength' || name === 'newcommand') {
        const a = readArg(src, i);
        if (a) i = a[1];
        continue;
      }

      if (name === 'end') continue;   // 孤零零的 \end 丢掉
      if (name === 'left' || name === 'right' || name === 'big' || name === 'Big' ||
          name === 'bigg' || name === 'Bigg' || name === 'displaystyle' || name === 'limits' ||
          name === 'nolimits') continue;   // 纯排版命令，没有字形
      if (name === ',' || name === ';' || name === ':' || name === '!' || name === ' ') {
        out += ' ';
        continue;
      }
      if (name === 'quad') { out += ' '; continue; }
      if (name === 'qquad') { out += '  '; continue; }
      if (name in MATH_WORDS) { out += MATH_WORDS[name]; continue; }
      out += '\\' + name;   // 认不出来就原样留着，绝不吞掉
      continue;
    }

    // 上下标：^{...} _{...} 或者 ^2 _n
    // 注意前面必须是字母/数字/右括号，否则 _这是斜体_ 会被当成下标
    if (ch === '^' || ch === '_') {
      const before = i > 0 ? src[i - 1] : '';
      const canBeScript = /[0-9A-Za-z\u0370-\u03ff}\)\]]/.test(before);
      const a = canBeScript ? readArg(src, i + 1) : null;
      if (a) {
        const tag = ch === '^' ? 'sup' : 'sub';
        out += '<' + tag + '>' + convertLatex(a[0]) + '</' + tag + '>';
        i = a[1];
        continue;
      }
    }

    out += ch;
    i++;
  }
  return out;
}

// URL / 邮箱先藏起来，免得里面的 _ 被当成下标
function protectLinks(text, bag) {
  return text.replace(/https?:\/\/[^\s<>()"'`]+|[\w.+-]+@[\w.-]+\.\w+/g, (m) => {
    bag.push(m);
    return '\u0001' + (bag.length - 1) + '\u0001';
  });
}

function restoreLinks(text, bag) {
  return text.replace(/\u0001(\d+)\u0001/g, (m, n) => bag[Number(n)] || m);
}

function normalizeHeadings(text) {
  // 模型常在表情包 / 公式块后面直接跟「## 第 12 页」，没有空行 → markdown 不认标题，
  // 页面上就露出「## 」两个字。这里给标题行前面补空行。
  return text
    .replace(/([^\n])\n(#{1,6}\s)/g, '$1\n\n$2')
    .replace(/(@@sticker:\d+@@)[ \t]*(#{1,6}\s)/g, '$1\n\n$2')
    .replace(/(\$\$[^$]*\$\$)\s*(#{1,6}\s)/g, '$1\n\n$2');
}

function mathifyText(seg) {
  seg = normalizeHeadings(seg);
  const bag = [];
  let out = protectLinks(seg, bag);

  // 行间公式：单独成块
  out = out.replace(/\$\$([\s\S]+?)\$\$/g,
    (m, e) => '\n\n<div class="math-block">' + convertLatex(e) + '</div>\n\n');
  out = out.replace(/\\\[([\s\S]+?)\\\]/g,
    (m, e) => '\n\n<div class="math-block">' + convertLatex(e) + '</div>\n\n');

  // 行内公式：只认看起来真是数学的（避免把 "$5" 这种金额吃掉）
  out = out.replace(/\$([^$\n]+?)\$/g, (m, e) => {
    // 表头 / 表格里经常是 $0$、$1/3$ 这种很短的式子，光看有没有 ^_= 会漏；
    // 规则：带反斜杠或 ^_= 的一定是公式；否则只要「不含中文、不含空格单词」也当公式
    const looksMath = /[\\^_{}=<>]/.test(e)
      || (/^[\s0-9a-zA-Z()+\-*/.,|]+$/.test(e) && /[0-9]/.test(e));
    if (!looksMath) return m;
    return convertLatex(e);
  });
  out = out.replace(/\\\(([\s\S]+?)\\\)/g, (m, e) => convertLatex(e));

  // 兜底：正文里散落的 \frac、\sin、^{}、_{} 也翻掉
  out = convertLatex(out);

  // 乘法星号：两边都是字母数字才换，避免误伤 markdown 的 * 列表和 **加粗**
  out = out.replace(/([0-9A-Za-z])\s*\*\s*(?=[0-9A-Za-z])/g, '$1 × ');

  return restoreLinks(out, bag);
}

// 模型经常把公式塞进 ``` 代码块里（前半段用 Unicode 画矩阵，后半段又漂成裸 LaTeX），
// 所以代码块不能一律跳过：里面要是 LaTeX 就转，是真代码就原样留着。
const LATEX_HINT = /\\(?:frac|dfrac|tfrac|sqrt|sum|prod|int|iint|iiint|oint|lim|left|right|begin|end|pm|mp|cdot|times|div|le|leq|ge|geq|ne|neq|approx|equiv|cong|infty|alpha|beta|gamma|delta|epsilon|theta|lambda|mu|pi|rho|sigma|tau|phi|chi|psi|omega|Delta|Sigma|Omega|partial|nabla|forall|exists|in|notin|subset|cup|cap|rightarrow|Rightarrow|leftarrow|leftrightarrow|to|mapsto|quad|qquad|text|mathrm|mathbf|mathit|overline|underline|vec|hat|bar|dot|ddot|cdots|ldots|dots|vdots|ddots|prime|circ|degree|angle|perp|parallel|triangle|pm|mp)\b/;

// 真代码的特征：有这些词就绝不按公式处理
const CODE_HINT = /\b(?:function|def|class|import|from|const|let|var|return|if|else|elif|for|while|print|console|public|private|protected|void|static|struct|typedef|include|package|func|async|await|try|catch|throw|raise|lambda|echo|printf|System\.out)\b|;;|=>|->\s*\{|</;

function looksLikeLatex(body) {
  if (!body) return false;
  if (CODE_HINT.test(body)) return false;
  return LATEX_HINT.test(body);
}

function mathifyLegacy(text) {
  // 按围栏代码块 / 行内代码切分
  return text
    .split(/(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)/g)
    .map((part) => {
      const isFence = part.startsWith('```') || part.startsWith('~~~');
      const isInline = !isFence && part.startsWith('`') && part.endsWith('`') && part.length > 1;

      if (isFence) {
        // 去掉围栏本身，看里面装的是什么
        const body = part.replace(/^(?:```|~~~)[^\n]*\n?/, '').replace(/(?:```|~~~)\s*$/, '');
        if (looksLikeLatex(body)) {
          // LaTeX 的 % 注释行、空行先清掉
          const clean = body
            .split('\n')
            .filter((line) => !/^\s*%/.test(line))
            .join('\n')
            .trim();
          return '\n\n<div class="math-block">' + convertLatex(clean) + '</div>\n\n';
        }
        return part;
      }
      if (isInline) {
        const body = part.slice(1, -1);
        if (looksLikeLatex(body)) return convertLatex(body);
        return part;
      }
      return mathifyText(part);
    })
    .join('');
}

/* ---------------- Markdown / 代码高亮 ---------------- */

/* 模型正文可能被知识库/网页内容带偏，DOMPurify 默认白名单放行 <style> 和
   style 属性，能被拿来塞钓鱼覆盖层，这里一律禁掉。 */
const SANITIZE_CONFIG = { FORBID_TAGS: ['style'], FORBID_ATTR: ['style'] };

/* ---------------- MathJax 公式排版 ----------------
 * 自己把 LaTeX 翻译成 Unicode 永远只能做到「能认出是什么」，做不到豆包那种排版
 * （真正的上下分式、积分上下限、矩阵括号、cases 大括号）。
 * 所以公式交给 MathJax（本地打包的 tex-svg.js，输出 SVG，不依赖网络和字体文件）：
 *   1. mathify 先把 $...$ / $$...$$ 换成占位符，避免 markdown 把 _ * \ 吃掉；
 *   2. marked 渲染完、DOMPurify 洗完，restoreMath 把占位符换回公式元素；
 *   3. typesetMath 调 MathJax 排版（增量渲染只排尾巴，开销可控）。
 */
let mathBag = [];
let lastMathBag = [];
const MATH_TOKEN_RE = /@@math:(\d+)@@/;

function looksMathTex(tex) {
  return /[\\^_{}=<>]/.test(tex)
    || (/^[\s0-9a-zA-Z\u0370-\u03ff\u2190-\u22ff()+\-*/.,|!%:;\[\]±×÷]+$/.test(tex)
        && /[0-9a-zA-Z\u0370-\u03ff\u2190-\u22ff]/.test(tex));
}

/* 模型偶尔会写 \⟕/\⟖/\⟗ 这类「反斜杠 + Unicode 符号」：
   MathJax 会把它们当未定义命令，局部渲染成红字。这里统一转成 mathrel/Unicode。 */
function fixMathTex(tex) {
  return String(tex || '')
    // bbox 原插件允许用户自定义 CSS。简单颜色/间距只保留框与内容。
    .replace(/\\bbox(?:\[[a-zA-Z0-9#.,\s]+\])?(?=\s*\{)/g, '\\boxed')
    .replace(/\\⟕/g, '\\mathrel{⟕}')
    .replace(/\\⟖/g, '\\mathrel{⟖}')
    .replace(/\\⟗/g, '\\mathrel{⟗}')
    .replace(/(?<!\\)\\([^\x00-\x7F])/g, '$1')
    .replace(/(?<!\\)#/g, '\\#');
}

/* 模型有时把公式包在反引号里（代码样式），看起来就是原始 LaTeX。
   如果反引号里的内容明显是数学（带 LaTeX 命令 / 上下标），按行内公式渲染。 */
function looksLikeTexInline(s) {
  s = String(s || '');
  if (/\\[#%&_{}$]/.test(s)) return true;                     // \# \_ \{ …
  if (/[_^]\{[^{}]*\}/.test(s)) return true;                  // x_{...} / x^{...}
  if (/\\[A-Za-z]+/.test(s) && /[{}_^]/.test(s)) return true; // \pi_{...}
  return false;
}

function mathify(text) {
  if (!window.MathJax) {
    return mathifyLegacy(text);          // MathJax 没加载成功就退回老办法
  }
  const bag = [];
  const out = text
    .split(/(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)/g)
    .map((part) => {
      const isFence = part.startsWith('```') || part.startsWith('~~~');
      const isInline = !isFence && part.startsWith('`') && part.endsWith('`') && part.length > 1;
      if (isFence) return part;               // 代码块原样保留
      if (isInline) {
        const inner = part.slice(1, -1);
        if (looksLikeTexInline(inner)) {
          bag.push({ tex: fixMathTex(inner), display: false });
          return `@@math:${bag.length - 1}@@`;
        }
        return part;                          // 普通行内代码保持原样
      }
      // 在 Markdown 去除反斜杠之前，一次性保护四种定界符。
      return part.replace(/(?<!\\)(?:\$\$([\s\S]+?)(?<!\\)\$\$|\\\[([\s\S]+?)\\\]|\\\((.+?)\\\)|(?<!\$)\$(?!\$)((?:\\[^\n]|[^\\$\n])+)\$(?!\$))/g,
        (m, block, bracket, paren, inline) => {
          if (inline != null && !looksMathTex(inline)) return m;
          const tex = block ?? bracket ?? paren ?? inline;
          bag.push({ tex: fixMathTex(tex), display: block != null || bracket != null });
          return `@@math:${bag.length - 1}@@`;
        });
    })
    .join('');
  mathBag = bag;
  return out;
}

const pendingTex = new WeakMap();
/* 只排版亲自生成的节点，不重新扫描代码或整段已渲染的历史。 */
function restoreMath(root, bag) {
  if (!root || !bag || !bag.length || !window.MathJax) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
  const nodes = [];
  while (walker.nextNode()) {
    if (walker.currentNode.nodeValue.includes('@@math:')) nodes.push(walker.currentNode);
  }
  nodes.forEach((node) => {
    const parts = node.nodeValue.split(/(@@math:\d+@@)/);
    const frag = document.createDocumentFragment();
    parts.forEach((part) => {
      const m = MATH_TOKEN_RE.exec(part);
      if (m) {
        const item = bag[Number(m[1])];
        if (item) {
          const span = document.createElement('span');
          span.className = item.display ? 'math-tex math-display' : 'math-tex';
          span.textContent = item.display ? `$$${item.tex}$$` : `$${item.tex}$`;
          pendingTex.set(span, item);
          frag.appendChild(span);
        }
        return;
      }
      if (part) frag.appendChild(document.createTextNode(part));
    });
    if (node.parentNode) node.parentNode.replaceChild(frag, node);
  });
}

const mathTypesetTimers = new WeakMap();

/* 流式时 tail 每 ~100ms 重渲一次，直接排太费；防抖一下，等这一波内容稳定再排 */
function scheduleTypeset(root, delay = 140) {
  if (!root) return;
  const prev = mathTypesetTimers.get(root);
  if (prev) clearTimeout(prev);
  mathTypesetTimers.set(root, setTimeout(() => {
    mathTypesetTimers.delete(root);
    typesetMath(root);
  }, delay));
}

// MathJax 3 的异步扩展加载需串行。流式更新淘汰的旧节点不再写回。
let mathQueue = Promise.resolve();
function typesetMath(root) {
  if (!root || !window.MathJax) return;
  if (document.readyState === 'loading' || !MathJax.startup?.promise) {
    if (document.readyState !== 'complete') {
      window.addEventListener('load', () => typesetMath(root), { once: true });
    }
    return;
  }
  for (const span of root.querySelectorAll('.math-tex')) {
    const item = pendingTex.get(span);
    if (!item) continue;
    pendingTex.delete(span);
    mathQueue = mathQueue.then(async () => {
      if (!span.isConnected) return;
      await MathJax.startup.promise;
      const svg = await MathJax.tex2svgPromise(item.tex, {display: item.display});
      if (!span.isConnected) return;
      if (svg.querySelector('[data-mjx-error], [data-mml-node="merror"]')) {
        span.classList.add('math-error');
        return;
      }
      // tex2svgPromise 只转换节点；还需挂载全局 SVG 字形与辅助 MathML 样式。
      MathJax.startup.document.updateDocument();
      span.replaceChildren(svg);
    }).catch(() => {
      // 单条失败保留可复制的 TeX，不让一个缺失扩展中断整条消息。
      span.classList.add('math-error');
    });
  }
}

/* Agent 有时把下载链接直接写成一串 /d/<token>/文件名，markdown 不会自动识别（不是 http 开头）。
   这里在渲染前把它替换成可点击的 markdown 链接，显示成「下载附件」。 */
function linkifyDownloads(text) {
  return String(text || '').replace(
    /(^|[^\w(])(\/d\/[0-9a-f]{32}(?:\/[^\s)\]）>,，。]+)?)/g,
    (m, prefix, url) => `${prefix}[⬇ 下载附件](${url})`,
  );
}

/* 表情包占位符 @@sticker:N@@ 是我们自己往正文里塞的。
   它要是正好贴在 ``` / ## / - / > / | 前面，那一行就不再以块级标记开头了，
   markdown 会把围栏当普通文字，代码块只剩一片空白、正文跑到卡片外面
   （2026-11-07 用户截图反馈的就是这条）。渲染前统一补空行。 */
function normalizeBlockBreaks(text) {
  return String(text || '')
    .replace(/(@@sticker:\d+@@)[ \t]*(```|~~~)/g, '$1\n\n$2')
    .replace(/(@@sticker:\d+@@)[ \t]*(#{1,6}\s)/g, '$1\n\n$2')
    .replace(/(@@sticker:\d+@@)(?=[-+]\s|\d+[.)]\s|>\s|\|)/g, '$1\n\n');
}

function renderMarkdown(text) {
  mathBag = [];
  const src = normalizeBlockBreaks(linkifyDownloads(text));
  const html = DOMPurify.sanitize(marked.parse(mathify(src)), SANITIZE_CONFIG);
  lastMathBag = mathBag;
  mathBag = [];
  return html;
}

/* 复制文本。手机连局域网 IP 打开时是 http 页面，不是安全上下文，
   navigator.clipboard 直接不存在，只调它就会「复制失败」。
   所以先用 execCommand 同步复制（还能保住用户点击的手势），不行再退回异步 API。 */
async function copyText(text) {
  const area = document.createElement('textarea');
  area.value = text;
  area.readOnly = true;
  area.contentEditable = 'true';        // iOS Safari 只有这样才能 select()
  area.style.position = 'fixed';
  area.style.top = '-1000px';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.select();
  area.setSelectionRange(0, text.length);
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } catch (err) {
    ok = false;
  }
  document.body.removeChild(area);
  if (ok) return true;

  if (navigator.clipboard) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (err) {
      return false;
    }
  }
  return false;
}

/* 复制失败就把代码选中，让用户长按 / 双击手动复制，别干瞪眼 */
function selectNode(node) {
  const range = document.createRange();
  range.selectNodeContents(node);
  const selection = window.getSelection();
  selection.removeAllRanges();
  selection.addRange(range);
}

function enhance(root) {
  root.querySelectorAll('a[href]').forEach((a) => {
    a.target = '_blank';
    a.rel = 'noopener noreferrer';
  });

  root.querySelectorAll('pre > code').forEach((code) => {
    const pre = code.parentElement;
    const langMatch = /language-([\w+#-]+)/.exec(code.className);
    hljs.highlightElement(code);
    if (pre.querySelector('.code-bar')) return;

    const bar = el('div', 'code-bar');
    const lang = el('span', 'code-lang');
    lang.textContent = langMatch ? langMatch[1] : 'text';

    const copy = el('button', 'code-copy');
    copy.type = 'button';
    copy.textContent = '复制';
    copy.addEventListener('click', async () => {
      const ok = await copyText(code.textContent);
      copy.textContent = ok ? '已复制' : '已选中，长按复制';
      if (!ok) selectNode(code);
      setTimeout(() => { copy.textContent = '复制'; }, 1800);
    });

    bar.append(lang, copy);
    pre.appendChild(bar);
  });
}

/* 流式下每个增量都重渲染整块，用 rAF 压一下频率，别把帧率拖垮。
   长代码块下每帧对整个 raw 重跑 marked+hljs 是 O(n²)，再加一道时间闸：
   两次渲染之间至少隔 RENDER_MIN_MS，期间的增量合并进这一帧（读的是最新 raw），
   收尾时 send() 会再排一次，最后的内容不会漏画。 */
const RENDER_MIN_MS = 60;

/* 增量渲染：
 *   以前每来一小段就 innerHTML = renderMarkdown(整段)，回复越长每次越慢，
 *   长回复 + 表情包图片一多，主线程直接被占满 → 卡一下然后内容「一股脑」冒出来。
 *   现在把正文分两段：
 *     head —— 已经稳定的段落（以空行/代码块结束为界），只追加渲染一次，不重排；
 *     tail —— 最后一个还没写完的段落，每帧只重渲这一小段。
 */
function scheduleRender(block) {
  if (block.pending) return;
  block.pending = true;
  // 越长间隔越大，进一步压住长回复的重绘次数
  const delay = Math.min(180, RENDER_MIN_MS + Math.floor(block.raw.length / 400) * 20);
  setTimeout(() => requestAnimationFrame(() => {
    block.pending = false;
    renderBlockIncremental(block);
    updateToBottom();
  }), delay);
}

/* 找「稳定切分点」：最后一个空行，且不在没闭合的代码块里 */
function stableSplit(text) {
  let fence = 0;
  let displayEnd = '';
  let cut = -1;
  for (let i = 0; i < text.length; i += 1) {
    if (!displayEnd && text.startsWith('```', i)) {
      fence ^= 1;
      i += 2;
      continue;
    }
    if (fence) continue;
    if (text[i - 1] !== '\\') {
      if (displayEnd && text.startsWith(displayEnd, i)) {
        displayEnd = ''; i++; continue;
      }
      if (!displayEnd && (text.startsWith('$$', i) || text.startsWith('\\[', i))) {
        displayEnd = text[i] === '$' ? '$$' : '\\]'; i++; continue;
      }
    }
    if (!displayEnd && text[i] === '\n' && text[i + 1] === '\n') cut = i + 2;
  }
  return cut;
}

function renderBlockIncremental(block) {
  const raw = block.raw || '';
  if (!block.head) {
    const head = el('div', 'md-head');
    const tail = el('div', 'md-tail');
    block.el.append(head, tail);
    block.head = head;
    block.tail = tail;
    block.rendered = 0;
  }
  const moods = block.turn ? block.turn.stickers : [];

  // 代码围栏还没闭合时，不做「稳定段落搬进 head」的增量优化：
  // 一旦把半个围栏搬进 head、剩下半个留在 tail，markdown 会把 ```asm 当普通文字、
  // 再单独开一个空代码块（用户看到的就是「代码跑到卡片外面」）。
  // 这时候干脆整块重渲，慢一点但一定正确。
  const fencesOpen = (raw.match(/```/g) || []).length % 2 === 1;
  if (fencesOpen) {
    block.head.innerHTML = '';
    block.rendered = 0;
    block.tail.innerHTML = renderMarkdown(raw);
    restoreMath(block.tail, lastMathBag);
    enhance(block.tail);
    hydrateStickers(block.tail, moods);
    scheduleTypeset(block.tail);
    return;
  }

  const cut = stableSplit(raw);
  if (cut > block.rendered) {
    // 稳定段落：渲染一次后整块搬进 head，后面不再碰它
    const holder = document.createElement('div');
    holder.innerHTML = renderMarkdown(raw.slice(block.rendered, cut));
    restoreMath(holder, lastMathBag);
    enhance(holder);
    hydrateStickers(holder, moods);
    while (holder.firstChild) block.head.appendChild(holder.firstChild);
    typesetMath(block.head);
    block.rendered = cut;
  }

  // 尾巴：只渲染还没稳定的那一小段
  const tailText = raw.slice(block.rendered);
  block.tail.innerHTML = renderMarkdown(tailText);
  restoreMath(block.tail, lastMathBag);
  enhance(block.tail);
  hydrateStickers(block.tail, moods);
  scheduleTypeset(block.tail);
}

/* ---------------- 滚动 ---------------- */

/* 不再自动吸底跟随。内容流式增长时视图一动不动，用户想翻到哪就翻到哪，
   不会被新来的内容顶回去。只有发消息这一下才把最新一条带进视野。 */
function scrollToBottom() {
  messagesEl.scrollTop = messagesEl.scrollHeight;
  updateToBottom();
}

/* 刷新 / 切会话之后要稳稳落到最底：markdown 是延迟渲染的、图片也异步加载，
   只滚一次会被后来的内容顶上去。这里在接下来 1 秒内补滚几次；
   用户自己往上翻过就立刻停手，不跟人抢滚动条。 */
let pinTimer = null;
let userHeldUp = false;

messagesEl.addEventListener('scroll', () => {
  const gap = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight;
  userHeldUp = gap > 40;
}, { passive: true });

function pinToBottom() {
  userHeldUp = false;
  scrollToBottom();
  if (pinTimer) clearInterval(pinTimer);
  const started = Date.now();
  pinTimer = setInterval(() => {
    if (userHeldUp || Date.now() - started > 1000) {
      clearInterval(pinTimer);
      pinTimer = null;
      return;
    }
    scrollToBottom();
  }, 80);
}

/* 只要没贴着底，右下角就冒一个「回到底部」的按钮；翻到底了它就自己藏起来。 */
const NEAR_BOTTOM = 80;

function updateToBottom() {
  const gap = messagesEl.scrollHeight - messagesEl.scrollTop - messagesEl.clientHeight;
  toBottomEl.classList.toggle('show', gap > NEAR_BOTTOM);
}

messagesEl.addEventListener('scroll', updateToBottom, { passive: true });
window.addEventListener('resize', updateToBottom);

toBottomEl.addEventListener('click', () => {
  messagesEl.scrollTo({ top: messagesEl.scrollHeight, behavior: 'smooth' });
});

/* ---------------- 消息渲染 ---------------- */


/* 后端会在用户消息里塞 [附件 #id uploads/xxx（名字，大小KB）：…] 标记，
   聊天记录里把它变成一排文件卡片，并把标记文本从显示内容里去掉。 */
const ATTACH_MARK_RE = /\[附件 #([0-9a-f]+) uploads\/([^\s（]+)（([^\r\n]*)，(\d+)KB）：(?:[^\r\n]*\](?=[ \t]*$)|[^\]\r\n]*\])/gim;

function splitAttachments(text) {
  const files = [];
  const clean = String(text || '').replace(ATTACH_MARK_RE, (m, id, fname, name, size) => {
    files.push({ id, name: name || fname, size: Number(size) * 1024 });
    return '';
  }).replace(/\n{3,}/g, '\n\n').trim();
  return { clean, files };
}

function fileChips(files) {
  const wrap = el('div', 'sent-files');
  files.forEach((file) => {
    const item = el('div', 'sent-file');
    const icon = el('span', 'sent-file-icon');
    icon.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/><path d="M14 3v5h5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>';
    const name = el('span', 'sent-file-name');
    name.textContent = file.name;
    const size = el('span', 'sent-file-size');
    size.textContent = `${Math.max(1, Math.round((file.size || 0) / 1024))}KB`;
    item.append(icon, name, size);
    wrap.appendChild(item);
  });
  return wrap;
}

function addUser(text, images, files, plain, parent = messagesEl, scroll = true) {
  const row = el('div', 'msg user');
  const col = el('div', 'msg-col');
  const bubble = el('div', 'bubble');
  if (images && images.length) {
    const wrap = el('div', 'sent-images');
    images.forEach((src) => {
      const img = el('img', 'sent-image');
      img.src = src;
      img.alt = '发送的图片';
      wrap.appendChild(img);
    });
    bubble.appendChild(wrap);
  }
  if (files && files.length) bubble.appendChild(fileChips(files));
  if (text) {
    const box = el('div', 'text');
    box.textContent = text;
    bubble.appendChild(box);
  }
  col.appendChild(bubble);

  /* 气泡下面那排「复制 / 重新发送」。
     重发只认还在手上的内容：历史消息里的图片是 /api/uploads/xx 这种地址，
     当成 data URL 再发一遍服务端不认，所以只重发文字和附件 id（跟 App 端一个规矩）。 */
  const realText = plain === undefined ? text : plain;
  const againImages = (images || []).filter((src) => String(src).startsWith('data:'));
  const againFiles = (files || [])
    .filter((file) => file && file.id)
    .map((file) => ({ id: file.id, name: file.name, size: file.size }));
  if (realText || againImages.length || againFiles.length) {
    col.appendChild(userActions({ text: realText || '', images: againImages, files: againFiles, bubble }));
  }

  row.appendChild(col);
  parent.appendChild(row);
  if (scroll) scrollToBottom();
  if (parent === messagesEl) updateEmptyHero(true);
  return row;
}

/* 用户消息下面的小按钮：复制全文 / 重新发送。样式克制一点，别抢气泡的戏。 */
function userActions(payload) {
  const bar = el('div', 'msg-acts');

  if (payload.text) {
    const copy = el('button', 'msg-act');
    copy.type = 'button';
    copy.textContent = t('msgCopy');
    copy.addEventListener('click', async () => {
      const ok = await copyText(payload.text);
      copy.textContent = ok ? t('msgCopied') : t('msgCopyManual');
      if (!ok) selectNode(payload.bubble.querySelector('.text') || payload.bubble);
      setTimeout(() => { copy.textContent = t('msgCopy'); }, 1800);
    });
    bar.appendChild(copy);
  }

  const again = el('button', 'msg-act');
  again.type = 'button';
  again.textContent = t('msgResend');
  again.addEventListener('click', () => resendUser(payload));
  bar.appendChild(again);

  return bar;
}

/* 重新发送：原样再发一遍（文字 / 图片 / 附件），不动输入框里正在写的东西。 */
function resendUser(payload) {
  if (busy || chatQueue?.adding) {
    statusEl.textContent = t('resendBusy');
    return;
  }
  if (!payload.text && !payload.images.length && !payload.files.length) {
    statusEl.textContent = t('resendEmpty');
    return;
  }
  send(payload.text, payload.images, { files: payload.files, keepDraft: true });
}

/* 历史里的用户消息长这样：「我发了两张图\n\n[图片 #abc123 uploads/abc123.jpg：摘要]」
   把标记抠出来换成缩略图，剩下的当正文；助手的正文里夹着 [sticker:mood]，按位置拆开。 */
const HISTORY_IMG_MARK = /\[图片 #([0-9a-f]{6,32})(?:[ \t]+uploads\/[^\r\n]*\](?=[ \t]*$)|[^\]\r\n]*\])/gim;

/* 产物标记：后端在 assistant 正文里留的 [[artifact:16位id|标题]] */
const ARTIFACT_MARK = /\[\[artifact:([0-9a-f]{16})\|([^\]\n]*?)(?:\|([^\]\n]*))?\]\]/g;

function updateEmptyHero(hasMessages, welcome) {
  if (!emptyHeroEl) return;
  emptyHeroEl.hidden = Boolean(hasMessages);
  if (welcome && emptyTitleEl) emptyTitleEl.textContent = welcome;
}

document.addEventListener('click', (ev) => {
  const chip = ev.target.closest && ev.target.closest('.empty-chip');
  if (!chip) return;
  inputEl.value = chip.textContent.trim();
  autosize();
  inputEl.focus();
});

function _cleanHistoryUserText(text) {
  const raw = String(text || '');
  // 兼容旧数据：继续时把 checkpoint 工具日志拼进了用户正文，页面只显示“继续”。
  const mark = raw.indexOf('【上一轮中断检查点】');
  return (mark >= 0 ? raw.slice(0, mark) : raw).trim();
}

function _isInternalHistoryItem(item) {
  if (item && item.internal) return true;
  const text = String((item && item.text) || '');
  return text.startsWith('[系统自动附加图片]');
}

function renderHistory(items, parent = messagesEl, opts = {}) {
  // 旧接口没有任何编号时沿用拼接逻辑。其余段落即使共用气泡也保留各自的原文。
  const blocks = [];
  (items || []).forEach((item) => {
    if (_isInternalHistoryItem(item)) return;
    const role = item.role === 'user' ? 'user' : 'assistant';
    const text = role === 'user' ? _cleanHistoryUserText(item.text) : String(item.text || '');
    const last = blocks[blocks.length - 1];
    if (!item.id && !last?.id && !item.turn_id && !last?.turn_id && role === 'assistant' && last?.role === 'assistant') {
      last.text += (last.text ? '\n' : '') + text;
    } else {
      blocks.push({ ...item, role, text });
    }
  });

  const scroll = opts.scroll !== false;
  let turn;
  blocks.forEach((block) => {
    if (block.role === 'user') {
      turn = null;
      const ids = [];
      const re = new RegExp(HISTORY_IMG_MARK);
      let hit;
      while ((hit = re.exec(block.text)) !== null) ids.push(hit[1]);
      let body = block.text.replace(HISTORY_IMG_MARK, '').trim();
      const parsed = splitAttachments(body);
      body = parsed.clean;
      const row = addUser(body || (ids.length || parsed.files.length ? '' : '（空消息）'),
              ids.map((id) => `/api/uploads/${id}`),
              parsed.files,
              body, parent, scroll);   // 第 4 个参数是「复制 / 重发」用的正文，别把「（空消息）」这种占位符带上
      if (block.id) describeMessage(row, { ...block, text: body });
      return;
    }
    if (!block.turn_id || block.turn_id !== turn?.item.turn_id) turn = addAgent(parent, scroll);
    turn.item = block;
    turn.content = null;
    renderAssistantBlock(turn, block.text);
    if (block.id) describeMessage(turn.row, block);
  });
  if (parent === messagesEl) updateEmptyHero(blocks.length > 0);
}

/* 渲染一条 assistant 正文：按 [[artifact:...]] 切成几段，段内再处理表情包标记 */
function renderAssistantBlock(turn, text) {
  ARTIFACT_MARK.lastIndex = 0;
  let last = 0;
  let hit;
  while ((hit = ARTIFACT_MARK.exec(text)) !== null) {
    renderAssistantText(turn, text.slice(last, hit.index));
    // 关键：把当前正文块「封口」，卡片后面的文字会另起一块排到卡片下方，
    // 不然它们还会往同一个 .content 里追加，DOM 上就都跑到卡片前面去了
    turn.content = null;
    const card = buildArtifactCard(hit[1], hit[2] || '', String(hit[3] || '').toLowerCase() === 'deliverable');
    markAnswerPart(turn, card);
    turn.bubble.appendChild(card);
    last = hit.index + hit[0].length;
  }
  renderAssistantText(turn, text.slice(last));
  flushQueuedStickers(turn, true);
  if (turn.content) scheduleRender(turn.content);
  // 历史消息里也可能残留“画完图又接着写正文”的中间位置标记：渲染完统一把交付图沉到底部
  const deliverables = Array.from(turn.bubble.querySelectorAll('.artifact.deliverable'));
  deliverables.forEach((node) => turn.bubble.appendChild(node));
}

/* 段内：正文 + 表情包标记 */
function renderAssistantText(turn, text) {
  if (!text) return;
  text = snapStickersToBoundaries(text);
  const mark = /\[\s*sticker\s*:\s*([a-zA-Z_]+)(?:\s*:\s*([^\]\s]+))?\s*\]/gi;
  let last = 0;
  let hit;
  while ((hit = mark.exec(text)) !== null) {
    const chunk = text.slice(last, hit.index);
    if (chunk) contentChunk(turn, chunk);
    addSticker(turn, hit[1].toLowerCase(), hit[2] || '');
    last = hit.index + hit[0].length;
  }
  const tail = text.slice(last);
  if (tail) contentChunk(turn, tail);
}

function addAgent(parent = messagesEl, scroll = true) {
  const row = el('div', 'msg agent');
  const avatar = el('img', 'avatar');
  avatar.src = AVATAR;
  avatar.alt = '助手';
  const bubble = el('div', 'bubble');
  row.append(avatar, bubble);
  parent.appendChild(row);
  if (scroll) scrollToBottom();
  return { row, bubble, thinking: null, content: null, loading: null, tools: [], stickers: [], process: null, failed: false, interrupted: false, finalSeen: false, todoEl: null, todoData: null };
}

function thinkingChunk(turn, text) {
  if (!turn.thinking) {
    const box = el('details', 'thinking');
    box.open = false;
    const summary = el('summary');
    const spin = el('span', 'spin');
    const label = el('span', 'tsum');
    label.textContent = '思考中…';
    summary.append(spin, label);
    const body = el('div', 'thinking-body');
    box.append(summary, body);
    // 展开的瞬间滚到底部，看到最新那句
    box.addEventListener('toggle', () => {
      if (box.open) body.scrollTop = body.scrollHeight;
    });
    ensureProcess(turn).body.appendChild(box);
    turn.thinking = { box, body };
  }
  const body = turn.thinking.body;
  body.textContent += text;
  // 面板开着的时候跟着新内容滚到底，不然新写的几句得手动翻
  if (turn.thinking.box.open) body.scrollTop = body.scrollHeight;
  updateToBottom();
}

/* 发出消息后、模型第一个字还没回来：气泡里先放一个「正在想…」的跳动占位，
   别让用户对着一个空气泡发呆。任何事件（思考/正文/工具/表情包/产物）一到就撤掉。 */
function showLoading(turn, labelText) {
  if (!turn) return;
  if (turn.loading) {
    if (labelText) {
      const label = turn.loading.querySelector('.loading-text');
      if (label) label.textContent = labelText;
    }
    return;
  }
  const box = el('div', 'bubble-loading');
  for (let i = 0; i < 3; i += 1) box.appendChild(el('span', 'dot'));
  const label = el('span', 'loading-text');
  label.textContent = labelText || t('loading');
  box.appendChild(label);
  turn.bubble.appendChild(box);
  turn.loading = box;
  // 秒数一直走：模型想很久的时候，用户能看见它确实在动，而不是卡死
  let seconds = 0;
  const baseText = labelText || t('loading');
  turn.loadingTimer = setInterval(() => {
    seconds += 1;
    label.textContent = `${baseText} ${seconds}s`;
  }, 1000);
  updateToBottom();
}

function clearLoading(turn) {
  if (!turn) return;
  if (turn.loadingTimer) {
    clearInterval(turn.loadingTimer);
    turn.loadingTimer = null;
  }
  if (!turn.loading) return;
  turn.loading.remove();
  turn.loading = null;
}

/* 正文/工具/表情包一来，就说明这段思考结束了，把标题标一下。
   盒子开不开交给用户自己决定，这里不强行收起。 */
function settleThinking(turn) {
  if (!turn.thinking) return;
  turn.thinking.box.querySelector('.tsum').textContent = '已深度思考';
  turn.thinking = null;
}

function contentChunk(turn, text) {
  settleThinking(turn);
  if (!turn.content) {
    const box = el('div', 'content');
    markAnswerPart(turn, box);
    // 流式正文始终放在执行过程组外面：组默认折叠，答案在跑的时候就该看得见。
    // 后面的工具/中间产物开始时，toolStart / addArtifact 才把上一段收进组里。
    turn.bubble.appendChild(box);
    turn.content = { el: box, raw: '', pending: false, turn };
  }
  turn.content.raw += text;
  scheduleRender(turn.content);
  if (turn.queuedStickers && turn.queuedStickers.length) flushQueuedStickers(turn, false);
}

function toolStart(turn, name, args) {
  settleThinking(turn);
  flushQueuedStickers(turn, true);   // 这一块正文结束了，排队的表情先放掉
  turn.content = null; // 工具跑完后的正文另起一块，保持先后顺序

  const card = el('details', 'tool');
  card.open = false;
  const summary = el('summary');
  const label = el('span', 'tname');
  label.textContent = name;
  const state = el('span', 'tstate');
  state.textContent = '运行中…';
  summary.append(label, state);

  const body = el('div', 'tool-body');
  const argsLabel = el('div', 'tool-label');
  argsLabel.textContent = '参数';
  const argsPre = el('pre', 'tool-args');
  argsPre.textContent = prettyArgs(args);
  const resultLabel = el('div', 'tool-label');
  resultLabel.textContent = '结果';
  const resultPre = el('pre', 'tool-result');
  resultPre.textContent = '等待中…';
  body.append(argsLabel, argsPre, resultLabel, resultPre);

  card.append(summary, body);
  const process = ensureProcess(turn);
  absorbStreamedContent(turn);   // 工具开始前已经流出来的正文：收进组里，别挡最终答案
  process.body.appendChild(card);
  process.tools += 1;
  process.meta.textContent = `执行中 · ${process.tools} 个工具`;
  // 按出现顺序存：一轮里同名工具可能调两次，用 name 当 key 后面那张会把前面顶掉
  turn.tools.push({ name, card, done: false });
  updateToBottom();
}

function toolEnd(turn, name, result) {
  // 找同名里还没收尾的那张（先出现的先收尾），别让后一张顶掉前一张
  const entry = turn.tools.find((t) => t.name === name && !t.done);
  if (!entry) return;
  entry.done = true;
  const card = entry.card;
  card.querySelector('.tool-result').textContent = result;
  const state = card.querySelector('.tstate');
  state.textContent = '完成';
  state.classList.add('ok');
  updateToBottom();
}

/* 第一个思考/工具事件出现时，建一个总的“执行过程”组。
   运行中也默认折叠成一行：标题 + 工具数 + 状态，用户自己点开才看细节。 */
function ensureProcess(turn) {
  if (turn.process) return turn.process;
  const box = el('details', 'process');
  box.open = false;
  const summary = el('summary');
  const name = el('span', 'pname');
  name.textContent = '执行过程';
  const meta = el('span', 'pmeta');
  meta.textContent = '执行中…';
  summary.append(name, meta);
  const body = el('div', 'process-body');
  box.append(summary, body);
  turn.bubble.appendChild(box);
  // 不在建组时吞正文：流式正文要一直留在组外看得见。
  // 等真的有工具/中间产物开始时，才由 absorbStreamedContent 把上一段收进组。
  turn.process = { box, body, meta, name, tools: 0, artifacts: 0 };
  return turn.process;
}

/* 工具/中间产物开始时：把组外已经流出来的这一段正文、表情收进执行过程组。
   交付物（deliverable）、Todo 卡和问答卡是给用户看的，永远留在组外。 */
function absorbStreamedContent(turn) {
  if (!turn || !turn.process) return;
  // 最终答复已经落地（answer/失败/中断）之后不该再吸正文：异常迟到的工具事件
  // 不能把组外的最终答案吞进折叠组里。
  if (turn.finalSeen || turn.failed || turn.interrupted) return;
  const body = turn.process.body;
  Array.from(turn.bubble.children).forEach((child) => {
    if (child === turn.process.box || !child.classList) return;
    if (child.classList.contains('deliverable')) return;
    if (child.classList.contains('content') || child.classList.contains('sticker') ||
        (child.classList.contains('artifact') && !child.classList.contains('deliverable'))) {
      body.appendChild(child);
    }
  });
}

/* 一轮结束后整理执行过程组：最终正文/交付物留在组外，别的过程内容收进组里。
   这里只更新状态文案，绝不改 open —— 组默认折叠；用户展开过就一直开着，
   后面的工具事件、重连收尾都不能把它强行展开或反复关掉。 */
function collapseProcess(turn) {
  if (!turn || !turn.process) return;
  const process = turn.process;
  // 组外正文不只最后一块：交付图 / 中间草图会把一段正文切成 A → 图 → B，
  // 最后那次工具或中间草图之后的所有正文都属于最终答复，必须全部留在组外；
  // 只有分界之前的正文才是中间过程，收进组里。交付物本身不算分界（它常夹在正文中间）。
  const children = Array.from(turn.bubble.children);
  let boundary = children.indexOf(process.box);
  children.forEach((child, index) => {
    if (child === process.box || !child.classList) return;
    if (child.classList.contains('tool') || child.classList.contains('thinking') ||
        (child.classList.contains('artifact') && !child.classList.contains('deliverable'))) {
      boundary = Math.max(boundary, index);
    }
  });
  const finalContents = new Set();
  children.forEach((child, index) => {
    if (index < boundary || !child.classList) return;
    if (child.classList.contains('content')) finalContents.add(child);
  });
  // 旧历史 / 异常路径的兜底：没有组外正文时，至少保证最后一块正文露出来
  if (!finalContents.size) {
    const allContents = Array.from(turn.bubble.querySelectorAll('.content'));
    const last = allContents.length ? allContents[allContents.length - 1] : null;
    if (last) finalContents.add(last);
  }
  // 最终正文必须在组外；兜底挑中的那块如果还在组里，也挪出来
  finalContents.forEach((node) => {
    if (node.closest('.process')) {
      node.remove();
      turn.bubble.appendChild(node);
    }
  });
  // 交付物由 event.deliverable 明确标记，前端不再猜“最后一张图”
  // 交付图一律沉到正文最下面：模型可能画完图又接着写正文/表格，
  // 卡片如果留在原位置就会卡在正文中间（历史刷新后也一样）。
  turn.bubble.querySelectorAll('.artifact.deliverable').forEach((node) => {
    turn.bubble.appendChild(node);
  });
  // 兜底：运行中漏在组外的中间内容，收尾时一并扫进总组
  Array.from(turn.bubble.children).forEach((child) => {
    if (child === process.box || finalContents.has(child)) return;
    if (!child.classList) return;
    if (child.classList.contains('deliverable')) return;
    if (child.classList.contains('todo-card') || child.classList.contains('ask-card')) return;
    if (child.classList.contains('content') || child.classList.contains('sticker') ||
        child.classList.contains('artifact') || child.classList.contains('thinking') ||
        child.classList.contains('tool')) {
      process.body.appendChild(child);
    }
  });
  // 状态和工具数照常更新，但不动折叠状态（open 只在创建时设为 false）
  process.name.textContent = '执行过程';
  if (turn.failed || turn.interrupted) {
    process.meta.textContent = turn.failed ? '处理失败' : '已中断';
    return;
  }
  const bits = [];
  if (process.tools) bits.push(`${process.tools} 个工具`);
  if (process.artifacts) bits.push(`${process.artifacts} 个产物`);
  process.meta.textContent = bits.length ? `已完成 · ${bits.join(' · ')}` : '已完成';
}

/* 表情包在正文里放一个占位符（@@sticker:0@@），markdown 渲染完再把占位符换成 <img>。
   这样 markdown 永远是一个完整的块（粗体 / 列表 / 代码块不会被劈开），
   表情包又能停在它**原本的位置**（句子之间），不会一股脑堆到最后。 */
const STICKER_TOKEN_SPLIT = /(@@sticker:\d+@@)/;

/* 表情包只放在「句子结束」处：句末标点 / 换行之后。
   模型经常把 [sticker:x] 写在句子中间（「2026 参考 / [sticker] 2027 参考」），
   而表情包是块级元素，会把一句话劈成两半，很难看。 */
const STICKER_ANY_MARK = /\[\s*sticker\s*:\s*([a-zA-Z_]+)(?:\s*:\s*([^\]\s]+))?\s*\]/gi;

function snapStickersToBoundaries(text) {
  STICKER_ANY_MARK.lastIndex = 0;
  const marks = [];
  let m;
  while ((m = STICKER_ANY_MARK.exec(text)) !== null) {
    marks.push({ start: m.index, end: STICKER_ANY_MARK.lastIndex, raw: m[0] });
  }
  if (!marks.length) return text;

  let out = '';
  let cursor = 0;
  const trailing = [];                                  // 后面找不到边界的，放到最后
  for (const mark of marks) {
    if (mark.start < cursor) continue;                 // 已经被前面的搬走了
    out += text.slice(cursor, mark.start);
    // 往后找最近的句末标点 / 换行
    let cut = -1;
    for (let i = mark.end; i < text.length; i += 1) {
      const ch = text[i];
      if ('。！？!?…；;'.includes(ch)) { cut = i + 1; break; }
      if (ch === '\n') { cut = i + 1; break; }
    }
    if (cut === -1) {
      trailing.push(mark.raw);                         // 这句没写标点：挪到这段最后
      cursor = mark.end;
    } else {
      out += text.slice(mark.end, cut) + mark.raw;     // 先说完这句，再放表情
      cursor = cut;
    }
  }
  out += text.slice(cursor) + trailing.join('');
  return out;
}
const STICKER_TOKEN_EXACT = /^@@sticker:(\d+)@@$/;

function stickerImg(value) {
  // 传进来可能是「心情」也可能是「具体文件名」：
  // 文件名（带后缀）= 发图时已经定死的，原样用；心情 = 老格式，随机挑一张兜底
  const token = String(value || '');
  let name = '';
  if (/\.[a-z0-9]+$/i.test(token)) {
    name = token;
  } else {
    const pool = stickerPool(token);
    if (!pool.length) return null;
    name = pool[Math.floor(Math.random() * pool.length)];
  }
  const img = el('img', 'sticker');
  img.src = `/api/persona/sticker/${encodeURIComponent(name)}`;
  img.alt = token || 'sticker';
  img.loading = 'lazy';
  img.addEventListener('error', () => img.remove());
  return img;
}

function stripStickerTokensInCode(root) {
  // 万一占位符落进了 <pre>/<code>，界面上只会显示 @@sticker:2@@ 这种乱码 → 清掉
  if (!root) return;
  root.querySelectorAll('pre, code').forEach((box) => {
    const walker = document.createTreeWalker(box, NodeFilter.SHOW_TEXT, null);
    const nodes = [];
    while (walker.nextNode()) {
      if (walker.currentNode.nodeValue.includes('@@sticker:')) nodes.push(walker.currentNode);
    }
    nodes.forEach((node) => {
      node.nodeValue = node.nodeValue.replace(/@@sticker:\d+@@/g, '');
    });
  });
}

function hydrateStickers(root, moods) {
  stripStickerTokensInCode(root);
  if (!moods || !moods.length || !root) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
  const nodes = [];
  while (walker.nextNode()) {
    if (walker.currentNode.nodeValue.includes('@@sticker:')) nodes.push(walker.currentNode);
  }
  nodes.forEach((node) => {
    const parts = node.nodeValue.split(STICKER_TOKEN_SPLIT);
    const frag = document.createDocumentFragment();
    parts.forEach((part) => {
      const match = part.match(STICKER_TOKEN_EXACT);
      if (match) {
        const img = stickerImg(moods[Number(match[1])]);
        if (img) frag.appendChild(img);
        return;
      }
      if (part) frag.appendChild(document.createTextNode(part));
    });
    if (node.parentNode) node.parentNode.replaceChild(frag, node);
  });
}

function addSticker(turn, mood, name) {
  settleThinking(turn);
  const safe = String(mood || '').replace(/[^a-z]/gi, '');
  // name 是发图时就定好的文件名（后端会写进历史标记），有就用它，刷新不会变
  const token = String(name || '').trim() || safe;
  if (!token) return;
  if (!turn.stickers) turn.stickers = [];
  const index = turn.stickers.length;
  turn.stickers.push(token);
  // 先排队：等正文出现句末标点/换行再插，避免把句子劈开
  if (!turn.queuedStickers) turn.queuedStickers = [];
  turn.queuedStickers.push(index);
  // 回复一开头就是表情包（正文还没开始）→ 立刻显示，不然气泡里啥也没有，
  // 后面模型去调工具（可能要十几秒），用户看着就是「卡死了」
  flushQueuedStickers(turn, !turn.content);
}

/* 把排队的表情包插进正文：force=true 时（这一块正文结束了）直接插 */
function flushQueuedStickers(turn, force) {
  if (!turn || !turn.queuedStickers || !turn.queuedStickers.length) return;
  if (!turn.content) {
    if (!force) return;
    const idx = turn.queuedStickers.splice(0);
    idx.forEach((i) => contentChunk(turn, `@@sticker:${i}@@\n`));
    return;
  }
  const endsAtBoundary = /[。！？!?…；;\n]\s*$/.test(turn.content.raw);
  if (!force && !endsAtBoundary) return;
  // 正文正处在未闭合的 ``` 代码围栏里：先别插，否则占位符会落进代码块变成乱码
  const fences = (turn.content.raw.match(/```/g) || []).length;
  if (!force && fences % 2 === 1) return;
  const index = turn.queuedStickers.shift();
  // 占位符必须独占一行：只贴在换行后面的话，下一段正文要是以 ``` 开头就被粘住，
  // 围栏不再是行首，整个代码块当场塌成普通文字。前后各留一个换行最稳。
  const lead = /\n$/.test(turn.content.raw) ? '' : '\n';
  contentChunk(turn, `${lead}@@sticker:${index}@@\n`);
  if (force && turn.queuedStickers.length) flushQueuedStickers(turn, true);
}

// 助手画的图：用沙箱 iframe 渲染，脚本能跑但摸不到父页面
function _todoCounts(items, counts) {
  if (counts && typeof counts === 'object') {
    return {
      pending: Number(counts.pending || 0),
      inProgress: Number(counts.inProgress || 0),
      completed: Number(counts.completed || 0),
    };
  }
  const out = { pending: 0, inProgress: 0, completed: 0 };
  (items || []).forEach((x) => {
    if (x && x.status === 'completed') out.completed += 1;
    else if (x && x.status === 'in_progress') out.inProgress += 1;
    else out.pending += 1;
  });
  return out;
}

function _renderTodoCard(card, items, counts, state) {
  const list = (items || []).filter((x) => x && x.content);
  const c = _todoCounts(list, counts);
  const total = list.length;
  const done = c.completed;
  const wasToggled = card.dataset.userToggled === '1';
  const defaultExpanded = state === 'done' ? false : true;
  const expanded = wasToggled ? card.dataset.expanded !== '0' : defaultExpanded;
  card.className = 'todo-card' + (expanded ? '' : ' collapsed');
  card.dataset.todoState = state;
  const head = el('div', 'todo-head');
  const title = el('span', 'todo-title');
  if (state === 'failed') title.textContent = `任务未完成 ${done}/${total}`;
  else if (state === 'done') title.textContent = `任务完成 ${done}/${total}`;
  else title.textContent = `任务进度 ${done}/${total}`;
  const chip = el('span', 'todo-chip');
  chip.textContent = `已完成 ${done}/${total}`;
  const chevron = el('span', 'todo-chevron');
  chevron.textContent = expanded ? '▾' : '▸';
  head.append(title, chip, chevron);
  const bar = el('div', 'todo-bar');
  const fill = el('div', 'todo-fill');
  fill.style.width = total ? `${Math.round(done * 100 / total)}%` : '0%';
  bar.appendChild(fill);
  const body = el('div', 'todo-list');
  list.forEach((item) => {
    const row = el('div', `todo-item ${item.status || 'pending'}`);
    const mark = el('span', 'todo-mark');
    mark.textContent = item.status === 'completed' ? '✓'
      : item.status === 'in_progress' ? '◐' : '○';
    const text = el('span', 'todo-text');
    text.textContent = item.content;
    row.append(mark, text);
    body.appendChild(row);
  });
  card.replaceChildren(head, bar, body);
  if (card.dataset.todoBound !== '1') {
    card.dataset.todoBound = '1';
    card.addEventListener('click', (event) => {
      if (!event.target.closest('.todo-head')) return;
      card.dataset.userToggled = '1';
      card.dataset.expanded = card.classList.contains('collapsed') ? '1' : '0';
      _renderTodoCard(card, card._todoItems || [], card._todoCounts || {},
                      card.dataset.todoState || 'running');
    });
  }
  card._todoItems = list;
  card._todoCounts = counts || {};
  card.dataset.expanded = expanded ? '1' : '0';
}
function upsertTodo(turn, event) {
  if (!event || !Array.isArray(event.todos) || !event.todos.length) return;
  // 历史快照卡和实时卡只能留一个：实时事件到了就撤掉顶部快照
  if (historyTodoEl) { historyTodoEl.remove(); historyTodoEl = null; }
  turn.todoData = { todos: event.todos, counts: event.counts || {} };
  if (!turn.todoEl) {
    turn.todoEl = el('div', 'todo-card');
    turn.todoEl.dataset.todoState = 'running';
    turn.bubble.insertBefore(turn.todoEl, turn.bubble.firstChild);
  }
  _renderTodoCard(turn.todoEl, event.todos, event.counts, 'running');
  updateToBottom();
}

function finishTodo(turn) {
  if (!turn || !turn.todoEl || !turn.todoData) return;
  const state = turn.failed ? 'failed' : turn.interrupted ? 'failed' : 'done';
  _renderTodoCard(turn.todoEl, turn.todoData.todos, turn.todoData.counts, state);
}

function removeArtifactCard(turn, event) {
  const id = String(event.id || '').replace(/[^0-9a-f]/gi, '');
  if (!id) return;
  turn.bubble.querySelectorAll('.artifact').forEach((card) => {
    if (card.dataset.artifactId === id) card.remove();
  });
}

function addArtifact(turn, event) {
  settleThinking(turn);
  flushQueuedStickers(turn, true);
  turn.content = null;

  const id = String(event.id || '').replace(/[^0-9a-f]/gi, '');
  if (!id) return;

  // 结构化图（draw_diagram）直接内联 SVG：iframe 那套要算高度、还会留大片空白，
  // 手机上看着像「什么都没画」。内联后高度天然自适应，点「放大」还是走产物页。
  const card = event.svg
    ? buildInlineSvgCard(id, event.title, event.svg)
    : buildArtifactCard(id, event.title);
  if (event.deliverable === true) {
    card.classList.add('deliverable');
    turn.bubble.appendChild(card);
  } else {
    const process = ensureProcess(turn);
    absorbStreamedContent(turn);   // 画中间草图前已经流出来的正文，先收进组里
    process.body.appendChild(card);
    process.artifacts += 1;
    process.meta.textContent = `执行中 · ${process.tools} 个工具 · ${process.artifacts} 个产物`;
  }
  updateToBottom();
}

/* 画图产物卡片：流式时和刷新后渲染历史都走这一个函数 */
/* 内联 SVG 卡片：标题栏 + 直接塞进气泡的 SVG（可点放大看原图） */
function buildInlineSvgCard(id, titleText, svg) {
  const wrap = el('div', 'artifact artifact-inline');
  wrap.dataset.artifactId = id;
  const bar = el('div', 'artifact-bar');
  const title = el('span', 'artifact-title');
  title.textContent = titleText || '画的图';
  const open = el('a', 'artifact-open');
  open.href = `/api/artifact/${id}`;
  open.target = '_blank';
  open.rel = 'noopener noreferrer';
  open.textContent = '放大';
  bar.appendChild(title);
  bar.appendChild(open);

  const body = el('div', 'artifact-svg');
  // SVG 是服务端生成的，还是要过一遍净化（防标签/属性注入）
  body.innerHTML = DOMPurify.sanitize(String(svg || ''), {
    USE_PROFILES: { svg: true, svgFilters: true },
    ADD_TAGS: ['use'],
  });
  wrap.appendChild(bar);
  wrap.appendChild(body);
  return wrap;
}

function buildArtifactCard(id, titleText, deliverable = false) {
  const wrap = el('div', 'artifact');
  wrap.dataset.artifactId = id;
  if (deliverable) wrap.classList.add('deliverable');
  const bar = el('div', 'artifact-bar');
  const title = el('span', 'artifact-title');
  title.textContent = titleText || '画的图';
  const open = el('a', 'artifact-open');
  open.href = `/api/artifact/${id}`;
  open.target = '_blank';
  open.rel = 'noopener noreferrer';
  open.textContent = '放大';
  bar.appendChild(title);
  bar.appendChild(open);

  const frame = el('iframe', 'artifact-frame');
  // 关键：只给 allow-scripts，绝不带 allow-same-origin ——
  // 这样脚本跑在不透明源里，读不到本站的 cookie / localStorage，也摸不到父页面
  frame.setAttribute('sandbox', 'allow-scripts');
  frame.setAttribute('referrerpolicy', 'no-referrer');
  frame.setAttribute('loading', 'lazy');
  frame.setAttribute('title', titleText || '画的图');
  frame.src = `/api/artifact/${id}`;

  wrap.appendChild(bar);
  wrap.appendChild(frame);

  // iframe 是 sandbox（读不到它的 document），只能把可用宽高 post 进去让它自己等比缩放
  fitArtifactFrame(frame);
  frame.addEventListener('load', () => {
    fitArtifactFrame(frame);
    setTimeout(() => fitArtifactFrame(frame), 300);
  });
  // 刷新后历史消息只剩 id（实时流里才带 svg）：把 SVG 再拉回来换掉 iframe，
  // 免得又出现「卡片里一大片空白、以为没画出来」
  inlineSvgFromServer(wrap, id);
  return wrap;
}

/* 从服务端取产物的 <svg> 并内联；拿不到就保留原来的 iframe */
async function inlineSvgFromServer(wrap, id) {
  try {
    const resp = await fetch(`/api/artifact/${id}/svg`, { cache: 'no-store' });
    if (!resp.ok) return;
    const svg = await resp.text();
    if (!svg || svg.indexOf('<svg') < 0) return;
    const frame = wrap.querySelector('iframe.artifact-frame');
    if (!frame) return;
    const body = el('div', 'artifact-svg');
    body.innerHTML = DOMPurify.sanitize(svg, {
      USE_PROFILES: { svg: true, svgFilters: true },
      ADD_TAGS: ['use'],
    });
    frame.replaceWith(body);
    wrap.classList.add('artifact-inline');
  } catch (err) {
    /* 取不到就继续用 iframe */
  }
}

/* 可视高度上限：别让一张图把整个聊天窗铺满，最多占七成 */
function artifactMaxHeight() {
  const vh = window.innerHeight || document.documentElement.clientHeight || 800;
  return Math.max(240, Math.min(820, Math.round(vh * 0.7)));
}

function fitArtifactFrame(frame) {
  if (!frame || !frame.contentWindow) return;
  try {
    frame.contentWindow.postMessage({
      type: 'taffy-artifact-fit',
      width: frame.clientWidth || 360,
      maxHeight: artifactMaxHeight(),
    }, '*');
  } catch (err) {
    /* 发不进去就算了，产物自己会按视口兜底 */
  }
}

// ➜ 窗口尺寸变了（横竖屏切换）重新适配一遍
let artifactResizeTimer = null;
window.addEventListener('resize', () => {
  clearTimeout(artifactResizeTimer);
  artifactResizeTimer = setTimeout(() => {
    document.querySelectorAll('iframe.artifact-frame').forEach(fitArtifactFrame);
  }, 200);
});

// 产物里的脚本会把自身高度报上来，据此调整 iframe 高度（最高 820px）
window.addEventListener('message', (event) => {
  const data = event.data;
  if (!data || data.type !== 'taffy-artifact-height') return;
  const frames = document.querySelectorAll('iframe.artifact-frame');
  for (const frame of frames) {
    if (frame.contentWindow === event.source) {
      const height = Number(data.height) || 0;
      if (height > 0) {
        // 上限跟着可视高度走，最多七成屏
        const maxH = artifactMaxHeight();
        frame.style.height = Math.max(120, Math.min(maxH, height)) + 'px';
      }
      break;
    }
  }
});

function errorBubble(turn, message, canContinue) {
  settleThinking(turn);
  turn.content = null;
  const box = el('div', 'error');
  box.textContent = t('errorPrefix') + message;
  turn.bubble.appendChild(box);
  // 断流 / 网络抖一下这种，给个按钮让模型接着讲，不用自己打字
  if (canContinue) addContinueAction(turn);
  updateToBottom();
}

/* 提示条下面加一个「点我继续」按钮：点了自动发「继续」 */
function addContinueAction(turn) {
  if (!turn) return;
  const row = el('div', 'bubble-actions');
  const btn = el('button', 'continue-btn');
  btn.type = 'button';
  btn.textContent = t('continueBtn');
  btn.addEventListener('click', () => {
    if (busy || chatQueue?.adding) return;
    btn.disabled = true;
    row.remove();
    send('继续', [], { files: [], keepDraft: true });
  });
  row.appendChild(btn);
  turn.bubble.appendChild(row);
}

/* 系统提示条（不是助手说的话），比如「历史太长，旧的那段压成摘要了」 */
function noticeBubble(turn, text, canContinue) {
  turn.content = null;
  const box = el('div', 'notice');
  box.textContent = text;
  turn.bubble.appendChild(box);
  if (canContinue) addContinueAction(turn);
  updateToBottom();
}

function prettyArgs(raw) {
  // 正常 SSE 的 arguments 是模型给的 JSON 字符串；万一上游/续传路径给了对象，
  // 也直接排版成 JSON，别在「参数」里显示 [object Object]。
  if (raw && typeof raw === 'object') {
    try {
      return JSON.stringify(raw, null, 2);
    } catch (err) {
      return String(raw);
    }
  }
  try {
    return JSON.stringify(JSON.parse(raw), null, 2);
  } catch (err) {
    return raw || '{}';
  }
}

/* ---------------- 会话 ---------------- */

async function ensureSession(force) {
  if (!force && sessionId) return sessionId;
  const request = ++sessionRequest;
  // 服务正在重启的那几秒 nginx 会回 502/503/504，等 1.5 秒重试一次，
  // 不然用户点「新会话」正好撞上重启就会莫名其妙失败一次。
  for (let attempt = 0; attempt < 2; attempt += 1) {
    if (request !== sessionRequest) return null;
    const resp = await fetch('/api/sessions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Client-Capabilities': 'interactive' },
      body: '{}',
    });
    if (request !== sessionRequest) return null;
    if (resp.ok) {
      const data = await resp.json();
      if (request !== sessionRequest) return null;
      if (!data || !data.session || !data.session.id) {
        throw new Error('服务返回的会话 id 不对');
      }
      sessionId = data.session.id;
      sessionStorage.setItem(STORAGE_KEY, sessionId);
      chatQueue?.open(sessionId);
      await loadSessions();
      return request === sessionRequest ? sessionId : null;
    }
    if ([502, 503, 504].includes(resp.status) && attempt === 0) {
      statusEl.textContent = t('restarting');
      await new Promise((resolve) => setTimeout(resolve, 1500));
      continue;
    }
    throw new Error(`HTTP ${resp.status}`);
  }
  throw new Error('重试之后还是不行');
}

/* ---------------- 侧边栏：用户 / 会话列表 ---------------- */

function openSidebar() {
  sidebarEl.classList.add('open');
  sideScrimEl.hidden = false;
}

function closeSidebar() {
  sidebarEl.classList.remove('open');
  sideScrimEl.hidden = true;
}

function paintUser() {
  if (!me) return;
  sideNameEl.textContent = me.name;
  sideInviteCodeEl.textContent = me.invite_code || '—';
  // 只有管理员才看得到「管理员后台」入口
  sideAdminEl.hidden = !me.is_admin;
  // 没有绑定邮箱的用户，侧边栏「更多」里出现绑定入口；有邮箱后自动收起
  const hasEmail = Array.isArray(me.emails) && me.emails.length > 0;
  if (sideBindEmailEl) sideBindEmailEl.hidden = hasEmail;
}

async function loadMe() {
  const resp = await fetch('/api/auth/me', { cache: 'no-store' });
  if (!resp.ok) {
    location.replace('/login');
    return null;
  }
  const data = await resp.json();
  me = data.user;
  paintUser();
  return me;
}

async function loadSessions() {
  try {
    const resp = await fetch('/api/sessions', { cache: 'no-store' });
    if (!resp.ok) return;
    const data = await resp.json();
    sessions = data.sessions || [];
    renderSessionList();
  } catch (err) {
    /* 列不出来就先这样，下一轮再说 */
  }
}

function renderSessionList() {
  sideListEl.innerHTML = '';
  if (!sessions.length) {
    const empty = el('div', 'side-empty');
    empty.textContent = '还没有会话';
    sideListEl.appendChild(empty);
    return;
  }
  sessions.forEach((item) => {
    const row = el('div', 'side-item');
    if (item.id === sessionId) row.classList.add('on');
    const title = el('button', 'side-item-title');
    title.type = 'button';
    title.textContent = item.title || '新会话';
    title.title = item.title || '';
    title.addEventListener('click', () => switchSession(item.id, 0, { resetAttachments: true }));
    const del = el('button', 'side-item-del');
    del.type = 'button';
    del.textContent = '×';
    del.setAttribute('aria-label', '删除这个会话');
    del.addEventListener('click', async (event) => {
      event.stopPropagation();
      if (!window.confirm(`删掉「${item.title || '新会话'}」？会话和对应工作区文件都会一起删除，删了就回不来了`)) return;
      // 记住它在列表里的位置，删完跳到「附近」的那条去，而不是新建一个
      const index = sessions.findIndex((row) => row.id === item.id);
      const wasCurrent = item.id === sessionId;
      const resp = await fetch(`/api/sessions/${item.id}`, { method: 'DELETE' });
      // 404 说明它本来就已经没了（别的设备删过），也按删成功处理
      if (resp.status === 409) {
        statusEl.textContent = t('deleteBusy');
        return;
      }
      if (!resp.ok && resp.status !== 404) {
        statusEl.textContent = t('deleteFailed', { code: resp.status });
        return;
      }
      // 先从本地列表摘掉，别等网络刷新：万一 loadSessions 失败，
      // 后面就会拿着一个已经不存在的 id 去 switchSession，直接 404
      sessions = sessions.filter((row) => row.id !== item.id);
      renderSessionList();
      await loadSessions();          // 跟服务端对齐；失败也不影响上面的本地摘除
      if (!wasCurrent || sessionId !== item.id) {
        // 删的不是当前会话：列表刷新一下就行
        closeSidebar();
        return;
      }
      if (sessions.length) {
        // 优先接原来位置的下一条，没有就退到上一条
        const target = sessions[Math.min(Math.max(index, 0), sessions.length - 1)];
        if (target) {
          await switchSession(target.id);
          closeSidebar();
          return;
        }
      }
      // 一条都不剩了：这时才需要新建一个
      leaveSession();
      messagesEl.innerHTML = '';
      try {
        if (!await ensureSession()) return;
        welcome();
      } catch (err) {
        statusEl.textContent = t('createSessionFailed', { reason: (err && err.message) || t('unknownReason') });
      }
      closeSidebar();
    });
    row.append(title, del);
    sideListEl.appendChild(row);
  });
}

// 队列由服务端推进。换轮后先以历史补齐漏掉的消息，再为下一轮单独创建气泡。
const savedStreamIds = new Map();
let lastTurnId = '';
let liveProbe = null;
let syncingHistory = null;
let retryHistory = false;

function observeQueue(id, state, previous) {
  if (busy || sessionId !== id || historyHasNewer || liveProbe || syncingHistory) return;
  if (retryHistory || (state.turn_id && state.turn_id !== lastTurnId && (previous || state.running || lastTurnId))) {
    reconcileHistory(id, state.turn_id);
  } else if (!state.turn_id && previous?.items.length && !state.items.length && !state.paused) {
    reconcileHistory(id);
  }
}

async function reconcileHistory(id, expected = '', retries = 2) {
  if (!id || busy || sessionId !== id || historyHasNewer || syncingHistory) return;
  const request = sessionRequest;
  const token = {};
  syncingHistory = token;
  try {
    const data = await fetchHistoryPage(id);
    if (request !== sessionRequest || sessionId !== id || busy || syncingHistory !== token) return;
    if (!Array.isArray(data?.history)) {
      retryHistory = true;
      statusEl.textContent = '未能同步最新消息，请刷新查看';
      return;
    }
    applyHistorySession(id, data, 0, { expected, retries });
  } finally {
    if (syncingHistory === token) syncingHistory = null;
  }
}

function streamUrl(id, since, turnId) {
  const params = new URLSearchParams({ session_id: id, since, turn_id: turnId });
  return `/api/chat/live/stream?${params}`;
}

function messageById(id) {
  if (!Number.isSafeInteger(id) || id <= 0) return null;
  const row = messagesEl.querySelector(`.msg[data-message-id="${id}"]`);
  if (row) return row;
  const part = messagesEl.querySelector(`[data-segment-id="${id}"]`);
  return answerSources.get(part)?.id === id ? part.closest('.msg') : null;
}

async function maybeAttachLive(id, tail, { expected, retries = 2 } = {}) {
  if (!id || busy || historyHasNewer || liveProbe?.id === id) return;
  const probe = { id };
  liveProbe = probe;
  let info;
  try {
    const resp = await fetch(`/api/chat/live?session_id=${encodeURIComponent(id)}`, {
      cache: 'no-store', signal: AbortSignal.timeout(15000),
    });
    if (!resp.ok) throw new Error();
    info = await resp.json();
    if (probe !== liveProbe || busy || sessionId !== id) return;
  } catch (err) {
    if (probe === liveProbe) retryHistory = true;
    return;
  } finally {
    if (liveProbe === probe) liveProbe = null;
  }
  // 首次进入也可能在历史请求和探活之间换轮。若连新提问都没读到，先补齐上一轮。
  const userRow = messageById(info?.user_id);
  const missingUser = !userRow && (info?.user_id || (info?.running && info.user_id === null));
  if ((expected && info?.turn_id && expected !== info.turn_id) ||
      (!expected && retries > 0 && missingUser) ||
      (!info?.running && info?.assistant_id && !messageById(info.assistant_id))) {
    retryHistory = true;
    if (retries > 0) await reconcileHistory(id, info.turn_id, retries - 1);
    return;
  }
  lastTurnId = info?.turn_id || '';
  retryHistory = false;
  if (!info?.running || !info.turn_id) {
    if (tail?.await_user && !info?.running) {
      const bubble = messageById(tail.id)?.querySelector('.bubble');
      if (bubble && !bubble.querySelector('.ask-card')) {
        showAskCard({ el: bubble }, tail.await_user, true);
      }
    }
    return;
  }
  if (messageById(info.assistant_id)) return;
  const user = { id: info.user_id, role: 'user', text: info.message || '', reply: info.reply };
  const row = userRow || (user.text || user.id ? addUser(user.text, [], []) : null);
  if (!userRow && row && user.id) describeMessage(row, user);
  const turn = addAgent();
  turn.userRow = row;
  turn.user = user;
  showLoading(turn, '后台还在生成，正在接回…');
  const progress = beginReply(turn);
  progress.attaching = true;
  progress.cancelled = info.cancelled;
  try {
    await readReplyStream(id, progress, (ev) => handleEvent(turn, ev), null, info.turn_id);
  } catch (err) {
    if (progress.started) await recoverReply(progress, err);
    else {
      retryHistory = true;
      noticeBubble(turn, err.message || '这条回复没接回来，请刷新查看进度。');
    }
  } finally {
    if (pendingTurn?.turn !== turn) await finishTurnCleanup(turn);
  }
}

function leaveSession() {
  sessionRequest += 1;
  clearImage();
  sessionId = null;
  sessionStorage.removeItem(STORAGE_KEY);
  resetHistoryPager();
  savedStreamIds.clear();
  lastTurnId = '';
  conversation?.reset();
  chatQueue?.open(null);
  _clearGitApprovals();
}

function resetHistoryPager() {
  historyEpoch += 1;
  liveProbe = null;
  syncingHistory = null;
  retryHistory = false;
  historyCursor = 0;
  historyNewest = 0;
  historyHasMore = false;
  historyHasNewer = false;
  historyLoading = false;
  historyMoreEl?.remove();
  historyNewerEl?.remove();
  historyMoreEl = historyNewerEl = null;
}

function renderHistoryMore() {
  historyMoreEl?.remove();
  historyNewerEl?.remove();
  historyMoreEl = historyNewerEl = null;
  if (!sessionId) return;
  function pageButton(newer) {
    const btn = el('button', 'history-more');
    btn.type = 'button';
    btn.textContent = newer ? '加载更新' : '加载更早';
    btn.addEventListener('click', () => loadHistoryDirection(newer));
    return btn;
  }
  if (historyHasMore && historyCursor) {
    historyMoreEl = pageButton(false);
    messagesEl.prepend(historyMoreEl);
  }
  if (historyHasNewer && historyNewest) {
    historyNewerEl = pageButton(true);
    messagesEl.append(historyNewerEl);
  }
}

async function loadHistoryDirection(newer) {
  const cursor = newer ? historyNewest : historyCursor;
  if (!sessionId || !cursor || historyLoading) return;
  const epoch = historyEpoch;
  const id = sessionId;
  historyLoading = true;
  if (historyMoreEl) historyMoreEl.disabled = true;
  if (historyNewerEl) historyNewerEl.disabled = true;
  (newer ? historyNewerEl : historyMoreEl).textContent = '加载中…';
  try {
    const data = await fetchHistoryPage(id, cursor, newer);
    if (epoch !== historyEpoch || id !== sessionId) return;
    if (!data) {
      statusEl.textContent = '加载历史消息失败，请重试';
      return;
    }
    const holder = document.createDocumentFragment();
    renderHistory(data.history, holder, { scroll: false });
    if (newer) {
      historyNewerEl.before(holder);
      historyNewest = data.newest_id || historyNewest;
      historyHasNewer = !!data.has_newer;
      if (!historyHasNewer) maybeAttachLive(id, data.history?.at(-1));
    } else {
      const beforeHeight = messagesEl.scrollHeight;
      historyMoreEl.after(holder);
      messagesEl.scrollTop += messagesEl.scrollHeight - beforeHeight;
      historyCursor = data.oldest_id || historyCursor;
      historyHasMore = !!data.has_more;
    }
  } finally {
    if (epoch === historyEpoch) {
      historyLoading = false;
      renderHistoryMore();
      updateToBottom();
    }
  }
}

async function fetchHistoryPage(id, cursor = 0, newer = false) {
  try {
    const q = cursor
      ? `?limit=${HISTORY_PAGE_SIZE}&${newer ? 'after' : 'before'}=${cursor}&with_context=0`
      : `?limit=${HISTORY_PAGE_SIZE}`;
    const resp = await fetch(`/api/sessions/${id}/messages${q}&whole_turns=1`, { cache: 'no-store', signal: AbortSignal.timeout(15000) });
    if (!resp.ok) return null;
    return await resp.json();
  } catch (err) {
    return null;
  }
}

async function loadTodoSnapshot(id) {
  const epoch = historyEpoch;
  try {
    const resp = await fetch(`/api/sessions/${id}/todo`, { cache: 'no-store' });
    if (!resp.ok) return;
    const data = await resp.json();
    const todos = (data && data.todos) || [];
    if (!todos.length || sessionId !== id || epoch !== historyEpoch) return;
    // 实时流已经画出 Todo 卡时，不要再插历史快照，避免上下各一张
    if (messagesEl.querySelector('.todo-card')) return;
    const card = el('div', 'todo-card');
    const counts = (data && data.counts) || {};
    const active = Number(counts.pending || 0) + Number(counts.inProgress || 0);
    _renderTodoCard(card, todos, counts, active > 0 ? 'running' : 'done');
    historyTodoEl = card;
    messagesEl.insertBefore(card, messagesEl.firstChild);
  } catch (err) {
    /* Todo 是增强信息，拉不到不影响聊天 */
  }
}

function locateMessage(mid) {
  const row = messageById(mid);
  if (!row) return false;
  const parts = row.querySelectorAll('[data-segment-id]');
  const target = parts.length > 1 ? Array.from(parts).find(node => answerSources.get(node)?.id === mid) || row : row;
  const process = target.closest('details.process');
  if (process) process.open = true;
  clearInterval(pinTimer);
  messagesEl.querySelector('.history-target')?.classList.remove('history-target');
  target.classList.add('history-target');
  target.scrollIntoView({ block: 'center' });
  requestAnimationFrame(() => {
    if (target.isConnected && target.classList.contains('history-target')) target.scrollIntoView({ block: 'center' });
  });
  return true;
}

function applyHistorySession(id, data, anchor = 0, sync = null) {
  if (id !== sessionId) {
    conversation?.reset();
    savedStreamIds.clear();
    lastTurnId = '';
  }
  sessionId = id;
  sessionStorage.setItem(STORAGE_KEY, sessionId);
  _clearGitApprovals();       // 切会话先把上一个会话的待确认清掉
  messagesEl.innerHTML = '';
  historyTodoEl = null;
  resetHistoryPager();
  loadTodoSnapshot(id);
  historyCursor = data.oldest_id || 0;
  historyHasMore = !!data.has_more;
  historyNewest = data.newest_id || 0;
  historyHasNewer = !!data.has_newer;
  const items = (data && data.history) || [];
  if (items.length) {
    renderHistory(items, messagesEl, { scroll: false });
    renderHistoryMore();
  } else {
    welcome();            // 空会话也得有开场白，不然一片空白
  }
  paintContext(data.context);
  renderSessionList();
  if (!anchor) pinToBottom();
  statusEl.textContent = onlineText();
  if (!sync) chatQueue?.open(id);
  if (!historyHasNewer) maybeAttachLive(id, items.at(-1), sync || {});
  refreshGitApprovals();    // 重开 / 切回会话都重新拉一次待确认操作
  return !anchor || locateMessage(anchor);
}

async function switchSession(id, anchor = 0, { resetAttachments = false } = {}) {
  if (anchor && id === sessionId && locateMessage(anchor)) {
    sessionRequest += 1;
    closeSidebar();
    return true;
  }
  // 助手正在回话的时候切会话会让两段流搅在一起，先拦一下并说明原因
  if (busy) {
    statusEl.textContent = t('busySwitch');
    closeSidebar();
    return false;
  }
  // 就算点的是当前会话也要重画一次：万一页面被某次失败清空了，点一下能救回来
  closeSidebar();
  const request = ++sessionRequest;
  try {
    const q = anchor ? `&anchor=${encodeURIComponent(anchor)}` : '';
    const resp = await fetch(`/api/sessions/${id}/messages?limit=${HISTORY_PAGE_SIZE}&whole_turns=1${q}`, { cache: 'no-store' });
    if (busy || request !== sessionRequest) return false;
    if (!resp.ok) {
      if (anchor && resp.status === 404) {
        statusEl.textContent = '原消息已失效';
        return false;
      }
      if (resp.status === 404) {
        // 这条会话已经没了（别的设备删过 / 本地列表过期）：
        // 从列表里摘掉，别留着它一直 404；当前指向它也一并清掉
        sessions = sessions.filter((row) => row.id !== id);
        renderSessionList();
        if (sessionId === id) {
          leaveSession();
          messagesEl.replaceChildren();
        }
        statusEl.textContent = t('sessionGone');
        if (!sessionId) {
          if (sessions.length) {
            await switchSession(sessions[0].id);
          } else {
            try {
              if (!await ensureSession(true)) return false;
              welcome();
            } catch (err) {
              statusEl.textContent = t('createSessionFailed', { reason: (err && err.message) || t('unknownReason') });
            }
          }
        }
        return false;
      }
      statusEl.textContent = t('switchFailed', { code: resp.status });
      return false;
    }
    const data = await resp.json();
    if (busy || request !== sessionRequest) return false;
    if (anchor && !data.history?.some((item) => item.id === anchor)) {
      statusEl.textContent = '原消息已失效';
      return false;
    }
    // 侧栏重选也要作废旧上传。同会话内定位原文、发送前回到末尾则保留草稿附件。
    if (resetAttachments || id !== sessionId) clearImage();
    const located = applyHistorySession(id, data, anchor);
    if (!anchor) inputEl.focus();
    return located;
  } catch (err) {
    if (request === sessionRequest) statusEl.textContent = t('switchFailedReason', { reason: (err && err.message) || t('unknownReason') });
    return false;
  }
}

sideToggleEl.addEventListener('click', openSidebar);
sideScrimEl.addEventListener('click', closeSidebar);
sideNewEl.addEventListener('click', async () => {
  if (busy) return;
  messagesEl.innerHTML = '';
  leaveSession();
  paintContext(null);
  try {
    if (!await ensureSession(true)) return;
    welcome();
    loadSessions();
    statusEl.textContent = onlineText();
  } catch (err) {
    statusEl.textContent = t('newSessionFailed', { reason: (err && err.message) || t('unknownReason') });
  }
  closeSidebar();
  inputEl.focus();
});

sideInviteEl.addEventListener('click', async () => {
  const code = (me && me.invite_code) || '';
  if (!code) return;
  try {
    await navigator.clipboard.writeText(code);
    statusEl.textContent = t('copyInvite');
  } catch (err) {
    statusEl.textContent = t('copyFailed', { code });
  }
});

sideLogoutEl.addEventListener('click', async () => {
  try {
    await fetch('/api/auth/logout', { method: 'POST' });
  } catch (err) { /* 忽略 */ }
  location.replace('/login');
});

/* ---------------- 用户中心（改密码 / 退出登录） ---------------- */

function fmtDay(ts) {
  if (!ts) return '—';
  const d = new Date(Number(ts) * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function passMsg(text, ok) {
  passMsgEl.hidden = !text;
  passMsgEl.textContent = text || '';
  passMsgEl.classList.toggle('ok', Boolean(ok));
}

function bindMsg(text, ok) {
  bindMsgEl.hidden = !text;
  bindMsgEl.textContent = text || '';
  bindMsgEl.classList.toggle('ok', Boolean(ok));
}

function userEmailMsg(text, ok) {
  userEmailMsgEl.hidden = !text;
  userEmailMsgEl.textContent = text || '';
  userEmailMsgEl.classList.toggle('ok', Boolean(ok));
}

function startEmailCountdown(button, seconds, idleText) {
  if (button._timer) clearInterval(button._timer);
  let left = Math.max(1, Math.ceil(Number(seconds) || 60));
  const paint = () => {
    if (left > 0) {
      button.disabled = true;
      button.textContent = `${left} 秒后重发`;
      left -= 1;
    } else {
      clearInterval(button._timer);
      button._timer = null;
      button.disabled = false;
      button.textContent = idleText;
    }
  };
  paint();
  if (left >= 0) button._timer = setInterval(paint, 1000);
}

function openBindForm(show) {
  bindFormEl.hidden = !show;
  bindMsg('');
  if (show) {
    bindEmailEl.value = '';
    bindCodeEl.value = '';
    bindOkEl.disabled = false;
    userEmailMsg('');
    bindEmailEl.focus();
  }
}

function renderUserEmails() {
  const emails = (me && Array.isArray(me.emails)) ? me.emails : [];
  userEmailListEl.innerHTML = '';
  if (!emails.length) {
    const empty = el('div', 'user-email-empty');
    empty.textContent = '还没有绑定邮箱。绑定后可以用邮箱登录、收改密码链接。';
    userEmailListEl.appendChild(empty);
  } else {
    emails.forEach((item) => {
      const row = el('div', 'user-email-item');
      const addr = el('span');
      addr.textContent = item.email || '';
      const meta = el('span', 'user-email-meta');
      meta.textContent = item.source === 'register' ? '注册绑定' : '已验证';
      row.append(addr, meta);
      userEmailListEl.appendChild(row);
    });
  }
  // 最多 10 个由后端兜底；到上限就收起入口，避免白填一遍
  userBindToggleEl.hidden = emails.length >= 10;
  userResetFormEl.hidden = !emails.length;
  userResetHintEl.textContent = emails.length
    ? '不需要原密码，发一个 15 分钟内有效的链接到你绑定的邮箱。'
    : '还没有绑定邮箱，先绑定邮箱后可用邮箱改密码。';
  userResetEmailEl.innerHTML = '';
  emails.forEach((item) => {
    const option = document.createElement('option');
    option.value = item.email || '';
    option.textContent = item.email || '';
    userResetEmailEl.appendChild(option);
  });
  if (!emails.length) {
    userResetMsgEl.hidden = true;
    userResetMsgEl.textContent = '';
  }
}

function closeUserModal() {
  passModalEl.hidden = true;
  passMsg('');
  passOldEl.value = '';
  passNewEl.value = '';
  passConfirmEl.value = '';
  openBindForm(false);
  userEmailMsg('');
  userResetMsgEl.hidden = true;
  userResetMsgEl.textContent = '';
}

async function openUserModal() {
  closeSidebar();
  passModalEl.hidden = false;
  passMsg('');
  passOldEl.value = '';
  passNewEl.value = '';
  passConfirmEl.value = '';
  openBindForm(false);
  userEmailMsg('');
  userResetMsgEl.hidden = true;
  userResetMsgEl.textContent = '';
  // 先拿最新的用户信息，再画
  try {
    const resp = await fetch('/api/auth/me', { cache: 'no-store' });
    if (resp.ok) {
      const data = await resp.json();
      me = data.user || me;
      paintUser();
      if (me) {
        userTitleEl.textContent = me.name;
        userSubEl.textContent = me.is_admin ? '管理员 · 用户中心' : '用户中心';
        userInviteEl.textContent = me.invite_code || '—';
        userCreatedEl.textContent = fmtDay(me.created_at);
        userSessionsEl.textContent = String(data.sessions || 0) + ' 条';
      }
    }
  } catch (err) { /* 拿不到就用缓存的那份 */ }
  if (me && !userTitleEl.textContent) userTitleEl.textContent = me.name;
  renderUserEmails();
  passOldEl.focus();
}

userOpenEl.addEventListener('click', openUserModal);
userCloseEl.addEventListener('click', closeUserModal);
passModalEl.addEventListener('click', (event) => {
  if (event.target === passModalEl) closeUserModal();   // 点遮罩关掉
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && !passModalEl.hidden) closeUserModal();
});

userInviteEl.addEventListener('click', async () => {
  const code = (me && me.invite_code) || userInviteEl.textContent;
  try {
    await navigator.clipboard.writeText(code);
    statusEl.textContent = t('copyInvite');
  } catch (err) {
    statusEl.textContent = t('copyFailed', { code });
  }
});

document.getElementById('pass-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  passMsg('');
  const next = passNewEl.value;
  if (next !== passConfirmEl.value) {
    passMsg('两次输入的新密码不一样');
    passConfirmEl.focus();
    return;
  }
  if (next.length < 8) {
    passMsg('新密码至少 8 位');
    return;
  }
  passOkEl.disabled = true;
  try {
    const resp = await fetch('/api/auth/password', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ old_password: passOldEl.value, new_password: next }),
    });
    let data = null;
    try { data = await resp.json(); } catch (err) { data = null; }
    if (!resp.ok) {
      passMsg((data && data.detail) || '改不了');
      passOkEl.disabled = false;
      return;
    }
    passOldEl.value = '';
    passNewEl.value = '';
    passConfirmEl.value = '';
    passMsg('密码改好啦（下次登录用新的）', true);
    statusEl.textContent = t('passwordSaved');
  } catch (err) {
    passMsg('连不上服务器');
  }
  passOkEl.disabled = false;
});

/* 没有邮箱的用户：侧边栏入口直接打开用户中心并展开绑定表单 */
if (sideBindEmailEl) {
  sideBindEmailEl.addEventListener('click', async () => {
    await openUserModal();
    openBindForm(true);
    try { bindFormEl.scrollIntoView({ block: 'nearest' }); } catch (err) { /* 老浏览器 */ }
  });
}

userBindToggleEl.addEventListener('click', () => {
  const show = bindFormEl.hidden;
  openBindForm(show);
  if (show) {
    userEmailMsg('');
    bindEmailEl.focus();
  }
});

bindCancelEl.addEventListener('click', () => openBindForm(false));

bindSendCodeEl.addEventListener('click', async () => {
  const email = bindEmailEl.value.trim();
  if (!email) {
    bindMsg('先填要绑定的邮箱');
    bindEmailEl.focus();
    return;
  }
  bindSendCodeEl.disabled = true;
  bindMsg('');
  try {
    const resp = await fetch('/api/auth/email/bind/send-code', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email }),
    });
    let data = null;
    try { data = await resp.json(); } catch (err) { data = null; }
    if (!resp.ok) {
      bindMsg((data && data.detail) || '发送失败，请稍后再试');
      if (resp.status === 429) {
        startEmailCountdown(bindSendCodeEl, (data && data.retry_after) || 60, '重新发送');
      } else {
        bindSendCodeEl.disabled = false;
      }
      return;
    }
    bindMsg('验证码已发到邮箱，10 分钟内有效。', true);
    startEmailCountdown(bindSendCodeEl, (data && data.retry_after) || 60, '重新发送');
  } catch (err) {
    bindMsg('连不上服务器，请稍后再试');
    bindSendCodeEl.disabled = false;
  }
});

bindFormEl.addEventListener('submit', async (event) => {
  event.preventDefault();
  const email = bindEmailEl.value.trim();
  const code = bindCodeEl.value.trim();
  if (!email || !code) {
    bindMsg('邮箱和验证码都得填');
    return;
  }
  bindOkEl.disabled = true;
  bindMsg('');
  try {
    const resp = await fetch('/api/auth/email/bind', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email, code }),
    });
    let data = null;
    try { data = await resp.json(); } catch (err) { data = null; }
    if (!resp.ok) {
      bindMsg((data && data.detail) || '绑定失败，请稍后再试');
      bindOkEl.disabled = false;
      return;
    }
    me = data.user || me;
    paintUser();
    renderUserEmails();
    openBindForm(false);
    userEmailMsg(`邮箱绑定成功：${email}`, true);
    statusEl.textContent = '邮箱已绑定';
  } catch (err) {
    bindMsg('连不上服务器，请稍后再试');
    bindOkEl.disabled = false;
  }
});

userResetFormEl.addEventListener('submit', async (event) => {
  event.preventDefault();
  const email = userResetEmailEl.value;
  if (!email) {
    userResetMsgEl.hidden = false;
    userResetMsgEl.textContent = '还没有可用的绑定邮箱，先绑定一个再试。';
    return;
  }
  userResetSendEl.disabled = true;
  userResetMsgEl.hidden = true;
  userResetMsgEl.textContent = '';
  userResetMsgEl.classList.remove('ok');
  try {
    const resp = await fetch('/api/auth/password/reset/request', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email }),
    });
    let data = null;
    try { data = await resp.json(); } catch (err) { data = null; }
    userResetMsgEl.hidden = false;
    if (!resp.ok) {
      userResetMsgEl.textContent = (data && data.detail) || '发送失败，请稍后再试';
      if (resp.status === 429) {
        startEmailCountdown(userResetSendEl, (data && data.retry_after) || 60, '发送改密码链接');
      } else {
        userResetSendEl.disabled = false;
      }
      return;
    }
    userResetMsgEl.textContent = '已发送 15 分钟内有效的改密码链接，请查收邮箱（包括垃圾箱）。';
    startEmailCountdown(userResetSendEl, (data && data.retry_after) || 60, '发送改密码链接');
  } catch (err) {
    userResetMsgEl.hidden = false;
    userResetMsgEl.textContent = '连不上服务器，请稍后再试';
    userResetSendEl.disabled = false;
  }
});

userLogoutEl.addEventListener('click', async () => {
  try {
    await fetch('/api/auth/logout', { method: 'POST' });
  } catch (err) { /* 退不了也照样跳 */ }
  location.replace('/login');
});

/* ---------------- 意见反馈 ----------------
   和 App 端共用一套接口：POST /api/issues 提交，GET /api/issues/mine 看自己提过的。
   图片走 data URL 提交（服务端按 id 归档，管理员处理完会把图删掉），
   列表里的图要带 cookie 才能看，所以直接 img.src 指到 /api/issues/image/... 。 */

const ISSUE_MAX_IMAGES = 4;
const ISSUE_MAX_BYTES = 4 * 1024 * 1024;   // 单张上限，和后端 issues.MAX_IMAGE_BYTES 对齐
const ISSUE_STATUS_TEXT = { pending: '审核中', accepted: '已采纳', rejected: '已打回' };

const sideIssueEl = document.getElementById('side-issue');
const userIssueEl = document.getElementById('user-issue');
const issueModalEl = document.getElementById('issue-modal');
const issueCloseEl = document.getElementById('issue-close');
const issueSubEl = document.getElementById('issue-sub');
const issueFormEl = document.getElementById('issue-form');
const issueSubjectEl = document.getElementById('issue-subject');
const issueBodyEl = document.getElementById('issue-body');
const issuePicsEl = document.getElementById('issue-pics');
const issueFileEl = document.getElementById('issue-file');
const issuePickEl = document.getElementById('issue-pick');
const issueCountEl = document.getElementById('issue-count');
const issueSubmitEl = document.getElementById('issue-submit');
const issueMsgEl = document.getElementById('issue-msg');
const issueListEl = document.getElementById('issue-list');
const issueRefreshEl = document.getElementById('issue-refresh');

let issueImages = [];      // 还没提交的配图（data URL）

function issueMsg(text, ok) {
  issueMsgEl.hidden = !text;
  issueMsgEl.textContent = text || '';
  issueMsgEl.classList.toggle('ok', Boolean(ok));
}

function renderIssuePics() {
  issuePicsEl.innerHTML = '';
  issueImages.forEach((src, index) => {
    const item = el('div', 'issue-pic');
    const img = el('img');
    img.src = src;
    img.alt = '反馈配图';
    const del = el('button', 'issue-pic-del');
    del.type = 'button';
    del.textContent = '×';
    del.setAttribute('aria-label', '去掉这张图');
    del.addEventListener('click', () => {
      issueImages.splice(index, 1);
      renderIssuePics();
    });
    item.append(img, del);
    issuePicsEl.appendChild(item);
  });
  issuePicsEl.hidden = !issueImages.length;
  issuePickEl.disabled = issueImages.length >= ISSUE_MAX_IMAGES;
  issueCountEl.textContent = issueImages.length
    ? `${issueImages.length}/${ISSUE_MAX_IMAGES} 张`
    : `最多 ${ISSUE_MAX_IMAGES} 张，单张 ${ISSUE_MAX_BYTES / 1024 / 1024}MB`;
}

issuePickEl.addEventListener('click', () => issueFileEl.click());

issueFileEl.addEventListener('change', () => {
  const files = Array.from(issueFileEl.files || []);
  issueFileEl.value = '';
  files.forEach((file) => {
    if (issueImages.length >= ISSUE_MAX_IMAGES) {
      issueMsg(`最多带 ${ISSUE_MAX_IMAGES} 张图`);
      return;
    }
    if (!file.type.startsWith('image/')) {
      issueMsg('只能加图片');
      return;
    }
    if (file.size > ISSUE_MAX_BYTES) {
      issueMsg(`这张太大：${file.name}（单张上限 ${ISSUE_MAX_BYTES / 1024 / 1024}MB）`);
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      issueImages.push(reader.result);
      renderIssuePics();
    };
    reader.onerror = () => issueMsg('读图片失败');
    reader.readAsDataURL(file);
  });
});

function issueStamp(ts) {
  const num = Number(ts);
  if (!num) return '';
  const d = new Date(num * 1000);
  const pad = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function issueCard(item) {
  const card = el('div', 'issue-card');

  const head = el('div', 'issue-card-head');
  const title = el('div', 'issue-card-title');
  title.textContent = item.title || '（没有标题）';
  const status = item.status || 'pending';
  const chip = el('span', 'issue-chip');
  chip.classList.add(status);
  chip.textContent = ISSUE_STATUS_TEXT[status] || ISSUE_STATUS_TEXT.pending;
  head.append(title, chip);
  card.appendChild(head);

  const time = el('div', 'issue-card-time');
  time.textContent = issueStamp(item.created_at);
  card.appendChild(time);

  if (item.body) {
    const body = el('div', 'issue-card-body');
    body.textContent = item.body;
    card.appendChild(body);
  }

  const pics = item.images || [];
  if (pics.length) {
    const wrap = el('div', 'issue-card-pics');
    pics.forEach((name) => {
      const img = el('img');
      img.src = `/api/issues/image/${item.id}/${encodeURIComponent(name)}`;
      img.alt = '反馈配图';
      img.loading = 'lazy';
      img.addEventListener('click', () => window.open(img.src, '_blank', 'noopener'));
      wrap.appendChild(img);
    });
    card.appendChild(wrap);
  }

  if (item.admin_note) {
    const note = el('div', 'issue-card-note');
    note.textContent = `管理员回复：${item.admin_note}`;
    card.appendChild(note);
  }

  return card;
}

function renderIssues(items) {
  issueListEl.innerHTML = '';
  if (!items.length) {
    const empty = el('div', 'issue-empty');
    empty.textContent = '还没提过反馈。碰到问题、想要什么功能，上面写完点提交就行。';
    issueListEl.appendChild(empty);
    return;
  }
  items.forEach((item) => issueListEl.appendChild(issueCard(item)));
}

async function loadIssues() {
  issueListEl.innerHTML = '';
  const loading = el('div', 'issue-empty');
  loading.textContent = '正在读…';
  issueListEl.appendChild(loading);
  try {
    const resp = await fetch('/api/issues/mine', { cache: 'no-store' });
    if (!resp.ok) {
      throw new Error(resp.status === 401 ? '登录状态过期了，刷新一下页面' : `HTTP ${resp.status}`);
    }
    const data = await resp.json();
    renderIssues(data.issues || []);
  } catch (err) {
    issueListEl.innerHTML = '';
    const bad = el('div', 'issue-empty');
    bad.textContent = `读不到反馈列表：${err.message || err}`;
    issueListEl.appendChild(bad);
  }
}

function closeIssueModal() {
  issueModalEl.hidden = true;
  issueMsg('');
}

function openIssueModal() {
  closeSidebar();
  closeUserModal();
  issueModalEl.hidden = false;
  // 文案跟着身份卡走：换人设不用改这里
  const who = (personaInfo && personaInfo.name) || '助手';
  issueSubEl.textContent = `${who} 还在打磨，碰到问题或者想要什么功能，写在这里；管理员处理完这里会显示结果。`;
  renderIssuePics();
  issueMsg('');
  loadIssues();
  setTimeout(() => issueSubjectEl.focus(), 60);
}

sideIssueEl.addEventListener('click', openIssueModal);
userIssueEl.addEventListener('click', openIssueModal);
issueCloseEl.addEventListener('click', closeIssueModal);
issueRefreshEl.addEventListener('click', loadIssues);
issueModalEl.addEventListener('click', (event) => {
  if (event.target === issueModalEl) closeIssueModal();
});
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && !issueModalEl.hidden) closeIssueModal();
});

issueFormEl.addEventListener('submit', async (event) => {
  event.preventDefault();
  const title = issueSubjectEl.value.trim();
  const body = issueBodyEl.value.trim();
  if (!title) {
    issueMsg('标题别空着');
    issueSubjectEl.focus();
    return;
  }
  if (!body) {
    issueMsg('正文别空着');
    issueBodyEl.focus();
    return;
  }
  issueSubmitEl.disabled = true;
  issueMsg('提交中…');
  try {
    const resp = await fetch('/api/issues', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title, body, images: issueImages }),
    });
    let data = null;
    try { data = await resp.json(); } catch (err) { data = null; }
    if (!resp.ok) {
      issueMsg((data && data.detail) || `提交失败（HTTP ${resp.status}）`);
      issueSubmitEl.disabled = false;
      return;
    }
    issueSubjectEl.value = '';
    issueBodyEl.value = '';
    issueImages = [];
    renderIssuePics();
    issueMsg(t('issueSent'), true);
    statusEl.textContent = t('issueSent');
    await loadIssues();
  } catch (err) {
    issueMsg('连不上服务器，等会儿再试');
  }
  issueSubmitEl.disabled = false;
});

/* ---------------- 改密码 ---------------- */

sidePassEl.addEventListener('click', openUserModal);

/* ---------------- 上下文占用 ----------------
   后端按「中文 1 字 1 token、英文 4 字符 1 token」粗估（见 taffy/context.py），
   所以这个百分比是估的，不是 API 报的真实用量；够用来提醒「快满了」。
   用到窗口的八成时后端会自动把旧历史压成摘要，压完这个数会掉下来。 */

const CTX_WARN = 80;   // 到这条线就变橙：接着聊就要触发自动压缩了

function paintContext(info) {
  if (!info || !info.limit) {
    ctxBarEl.hidden = true;
    return;
  }
  const percent = Math.max(0, Math.min(100, info.percent || 0));
  ctxBarEl.hidden = false;
  ctxFillEl.style.width = `${percent}%`;
  ctxFillEl.classList.toggle('warn', percent >= CTX_WARN);
  ctxTextEl.textContent = `${percent}% · ${Math.round(info.tokens / 1000)}k/` +
    `${Math.round(info.limit / 1000)}k`;
  ctxBarEl.title = `这段对话大概占了 ${info.tokens} token，模型窗口 ${info.limit} token` +
    `（用到 ${Math.round((info.compress_at || 0.8) * 100)}% 时自动压缩）`;
}

async function refreshContext() {
  const asked = sessionId || '';   // 记下这次问的是哪个会话，回填前核对还在不在
  try {
    const resp = await fetch(
      `/api/context?session_id=${encodeURIComponent(asked)}`,
      { cache: 'no-store' },
    );
    if (!resp.ok) return;
    const info = await resp.json();
    // 切了会话的话，旧会话的用量不能画到新会话上，否则百分比误导压缩判断
    if (asked === (sessionId || '')) paintContext(info);
  } catch (err) {
    /* 拿不到就先不显示，下一轮再说 */
  }
}

/* ---------------- Git 一次性审批：输入区上方的待确认卡片 ----------------
   模型跑 Git 工具时，服务端会先生成一条待确认记录（按钮只属于网页本人）。
   这里只做展示和提交：动作、项目、远端、目标提交、分支、文件、剩余有效期全部
   用 textContent 渲染；切会话 / 离线 / 过期立刻清掉；旧会话迟到的回包按
   epoch + sessionId 丢掉，不能串到新会话上。批准后要用户自己让助手重新执行
   同一操作才会生效，本文件不会自动发送任何模型消息。 */

const GIT_APPROVAL_ACTION_TEXT = {
  push: '推送',
  pull: '拉取',
  restore: '恢复文件',
  remote: '设置远端',
};

function _gitApprovalAction(action) {
  return GIT_APPROVAL_ACTION_TEXT[action] || String(action || 'Git 操作');
}

function _gitShortCommit(value) {
  const text = String(value || '');
  if (!text) return '—';
  return text.length > 12 ? `${text.slice(0, 12)}…` : text;
}

function _gitRemainText(seconds) {
  const left = Math.max(0, Math.ceil(Number(seconds) || 0));
  const minutes = Math.floor(left / 60);
  return `${minutes}:${String(left % 60).padStart(2, '0')}`;
}

function _gitApprovalRemaining(item, now = Date.now()) {
  if (!item || !item._expiresAt) return 0;
  return Math.max(0, Math.ceil((item._expiresAt - now) / 1000));
}

function _clearGitApprovals() {
  gitApprovals = [];
  gitApprovalEpoch += 1;         // 旧会话 / 旧请求的回包就此作废
  gitApprovalAgain = false;
  if (gitApprovalTick) {
    clearInterval(gitApprovalTick);
    gitApprovalTick = null;
  }
  if (gitApprovalsEl) {
    gitApprovalsEl.innerHTML = '';
    gitApprovalsEl.hidden = true;
  }
}

async function refreshGitApprovals() {
  if (!sessionId) {
    _clearGitApprovals();
    return;
  }
  if (gitApprovalInflight) {
    gitApprovalAgain = true;
    return;
  }
  if (navigator.onLine === false) {
    _clearGitApprovals();        // 离线：先清掉，别把旧待办留在屏幕上
    return;
  }
  const asked = sessionId;
  const epoch = gitApprovalEpoch + 1;
  gitApprovalEpoch = epoch;
  gitApprovalInflight = true;
  try {
    const resp = await fetch(
      `/api/sessions/${encodeURIComponent(asked)}/git-approvals`,
      { cache: 'no-store' });
    // 切了会话 / 又有更新的刷新：这份回包已经过期，不能画出来
    if (epoch !== gitApprovalEpoch || sessionId !== asked) return;
    if (!resp.ok) {
      if (resp.status === 404) {
        gitApprovals = [];
        paintGitApprovals();
      }
      return;
    }
    const data = await resp.json();
    if (epoch !== gitApprovalEpoch || sessionId !== asked) return;
    // 服务端明确回带 session_id：对不上就是串号，整份丢弃
    if (!data || data.session_id !== asked) return;
    const now = Date.now();
    gitApprovals = (Array.isArray(data.approvals) ? data.approvals : [])
      .map((item) => ({
        ...item,
        _expiresAt: now + Math.max(0, Number(item.expires_in) || 0) * 1000,
      }));
    paintGitApprovals();
  } catch (err) {
    if (epoch === gitApprovalEpoch && sessionId === asked
        && navigator.onLine === false) {
      _clearGitApprovals();
    }
  } finally {
    gitApprovalInflight = false;
    if (gitApprovalAgain) {
      gitApprovalAgain = false;
      refreshGitApprovals();
    }
  }
}

function _gitApprovalFact(label, value) {
  const row = el('div', 'ga-fact');
  const key = el('span', 'ga-fact-label');
  key.textContent = label;
  const val = el('span', 'ga-fact-value');
  val.textContent = value;       // 一律纯文本：动作/路径/远端/文件名都不当 HTML
  row.append(key, val);
  return row;
}

function _buildGitApprovalCard(item) {
  const card = el('div', 'git-approval-card');
  card.dataset.approvalId = String(item.approval_id || '');

  const head = el('div', 'ga-head');
  const action = el('span', 'ga-action');
  action.textContent = _gitApprovalAction(item.action);
  const remain = el('span', 'ga-remain');
  remain.dataset.role = 'remain';
  remain.textContent = `剩 ${_gitRemainText(_gitApprovalRemaining(item))}`;
  head.append(action, remain);
  card.appendChild(head);

  if (item.remote) {
    // 远端是用户最需要核对的：单独一行、加粗放大
    const remote = el('div', 'ga-remote');
    remote.textContent = String(item.remote);
    card.appendChild(remote);
  }

  const facts = el('div', 'ga-facts');
  facts.appendChild(_gitApprovalFact('项目', item.path || '—'));
  if (!item.remote) facts.appendChild(_gitApprovalFact('远端', '—'));
  facts.appendChild(_gitApprovalFact('分支', item.branch || '—'));
  facts.appendChild(_gitApprovalFact('目标提交', _gitShortCommit(item.target)));
  const files = Array.isArray(item.files) ? item.files : [];
  let filesText = '—';
  if (files.length) {
    filesText = files.slice(0, 4).join('、');
    if (files.length > 4) filesText += ` 等 ${files.length} 个文件`;
  }
  facts.appendChild(_gitApprovalFact('文件', filesText));
  card.appendChild(facts);

  const hint = el('div', 'ga-hint');
  hint.textContent = '同意只对这一次有效；批准后要让助手再次执行同一操作才会生效，内容变了要重新批准。';
  card.appendChild(hint);

  const actions = el('div', 'ga-actions');
  const allow = el('button', 'ga-allow');
  allow.type = 'button';
  allow.textContent = '同意一次';
  const deny = el('button', 'ga-deny');
  deny.type = 'button';
  deny.textContent = '拒绝';
  allow.addEventListener('click', () => decideGitApproval(item, true, allow, deny));
  deny.addEventListener('click', () => decideGitApproval(item, false, allow, deny));
  actions.append(allow, deny);
  card.appendChild(actions);
  return card;
}

function _tickGitApprovals() {
  if (!gitApprovalsEl || !gitApprovals.length) return;
  const now = Date.now();
  const before = gitApprovals.length;
  gitApprovals = gitApprovals.filter(
    (item) => _gitApprovalRemaining(item, now) > 0);
  if (gitApprovals.length !== before) {
    paintGitApprovals();         // 过期立刻撤掉（服务端也已作废）
    return;
  }
  gitApprovalsEl.querySelectorAll('.git-approval-card').forEach((card) => {
    const item = gitApprovals.find(
      (row) => String(row.approval_id) === card.dataset.approvalId);
    const label = card.querySelector('[data-role="remain"]');
    if (item && label) {
      label.textContent = `剩 ${_gitRemainText(_gitApprovalRemaining(item, now))}`;
    }
  });
}

function paintGitApprovals() {
  if (!gitApprovalsEl) return;
  gitApprovalsEl.innerHTML = '';
  if (!gitApprovals.length || !sessionId) {
    gitApprovalsEl.hidden = true;
    if (gitApprovalTick) {
      clearInterval(gitApprovalTick);
      gitApprovalTick = null;
    }
    return;
  }
  gitApprovals.forEach((item) => {
    gitApprovalsEl.appendChild(_buildGitApprovalCard(item));
  });
  gitApprovalsEl.hidden = false;
  if (!gitApprovalTick) {
    gitApprovalTick = setInterval(_tickGitApprovals, 1000);
  }
}

async function decideGitApproval(item, approved, allowBtn, denyBtn) {
  const asked = sessionId;
  const epoch = gitApprovalEpoch;
  if (!asked || !item || !item.approval_id) return;
  const buttons = [allowBtn, denyBtn].filter(Boolean);
  buttons.forEach((btn) => { btn.disabled = true; });
  try {
    const resp = await fetch(
      `/api/sessions/${encodeURIComponent(asked)}/git-approvals/` +
      encodeURIComponent(item.approval_id),
      {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Git-Approval': '1',
        },
        body: JSON.stringify({ approved: approved === true }),
      });
    // 提交期间切了会话：结果不能画到新会话上，也不弹旧会话的提示
    if (epoch !== gitApprovalEpoch || sessionId !== asked) return;
    let data = null;
    try { data = await resp.json(); } catch (err) { data = null; }
    if (!resp.ok) {
      const detail = (data && data.detail) || `HTTP ${resp.status}`;
      statusEl.textContent = `审批失败：${detail}`;
      if (resp.status === 404 || resp.status === 410) {
        await refreshGitApprovals();   // 已失效：以服务端为准刷新
      } else {
        buttons.forEach((btn) => { btn.disabled = false; });
      }
      return;
    }
    gitApprovals = gitApprovals.filter(
      (row) => row.approval_id !== item.approval_id);
    paintGitApprovals();
    if (approved === true) {
      // 明确告诉用户：这一下只是「同意」，真正执行还得让助手再跑一次同一操作
      statusEl.textContent =
        '已同意这一次；请让助手再次执行同一操作才会生效，操作内容有变化需要重新批准。';
    } else {
      statusEl.textContent = '已拒绝这次操作，不会执行。';
    }
    // 不自动确认、不自动重发：要不要让助手重试由用户自己决定
  } catch (err) {
    if (epoch === gitApprovalEpoch && sessionId === asked) {
      statusEl.textContent = '审批没提交成功，请检查网络后重试';
      buttons.forEach((btn) => { btn.disabled = false; });
    }
  }
}

/* 离线 / 回到前台：离线立刻清空；回前台重新对一次服务端（可能已过期或被处理） */
window.addEventListener('offline', () => { _clearGitApprovals(); });
window.addEventListener('online', () => {
  if (sessionId) refreshGitApprovals();
});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && sessionId) {
    refreshGitApprovals();
  }
});

/* ---------------- SSE ---------------- */

/* 手机切后台、信号抖动的时候，这条流可能悄无声息地断掉：
   服务端那一轮本来就在后台线程里跑，断线只是少一个订阅者。所以这里不急着报错——
   先把断点（progress.since = 第几个事件）记下来，挂起；回前台/联网后调
   /api/chat/live/stream?since= 从断点接着收，画面就能接上。 */
const STREAM_IDLE_MS = 180000;

/* 解析一条 SSE 流；progress.since 记录「已处理到第几个事件」，重连时用它续传。
   touch 每读到一块数据就调一次，用来喂外面的静默看门狗。 */
async function readSSE(body, onEvent, progress, touch) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    if (touch) touch();
    buffer += decoder.decode(value, { stream: true });
    let cut;
    while ((cut = buffer.indexOf('\n\n')) >= 0) {
      const chunk = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      const idLine = chunk.split('\n').find((l) => l.startsWith('id:'));
      if (idLine) {
        const seq = Number(idLine.slice(3).trim());
        if (Number.isFinite(seq)) progress.since = seq + 1;
      }
      const line = chunk.split('\n').find((l) => l.startsWith('data:'));
      if (!line) continue;             // 心跳注释行
      const payload = line.slice(5).trim();
      if (payload === '[DONE]') {
        progress.ended = true;
        return;
      }
      let event;
      try {
        event = JSON.parse(payload);
      } catch (err) {
        continue;                      // 半截 JSON，忽略
      }
      if (event.type === 'stopped') {
        if (event.turn_id !== progress.turnId) continue;
        progress.stopped = event;
        refreshSendAction();
      }
      onEvent(event);                  // 渲染异常让它冒出去
    }
  }
  if (progress.started && !progress.stopped) throw new Error('这条回复断在半路了');
}

async function streamChat(id, message, onEvent, images, files, progress) {
  const body = { session_id: id, message, thinking: thinkingOn(), ...progress.draft?.fields };
  if (progress.afterTurnId) body.after_turn_id = progress.afterTurnId;
  if (images && images.length) body.images = images;
  if (files && files.length) body.files = files;
  await readReplyStream(id, progress, onEvent, body);
}

// 首次发送、挂接后台任务和断线续订都按最近一块 SSE 数据判断连接是否仍有响应。
async function readReplyStream(id, progress, onEvent, body, expectedId) {
  const controller = new AbortController();
  let stalled = false;
  let last = Date.now();
  const watchdog = setInterval(() => {
    const timeout = progress.afterTurnId && !progress.started ? 15000 : STREAM_IDLE_MS;
    if (Date.now() - last > timeout) {
      stalled = true;
      controller.abort();
    }
  }, 3000);

  try {
    const url = expectedId ? streamUrl(id, progress.since, expectedId) : '/api/chat';
    const resp = await fetch(url, expectedId ? { cache: 'no-store', signal: controller.signal } : {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    if (!resp.ok || !resp.body) {
      if (expectedId) {
        progress.reconcile = resp.status === 404 || resp.status === 409;
        throw new Error('这条回复没接回来，请刷新查看进度。');
      }
      // 409「上一条还在回」这种带上服务端的说明，别只显示状态码
      let detail = '';
      try { detail = (await resp.json()).detail || ''; } catch (err) { /* 不是 JSON 就算了 */ }
      throw new Error(detail || `服务返回 ${resp.status}`);
    }
    bindStream(progress, id, resp, expectedId);
    await readSSE(resp.body, onEvent, progress, () => { last = Date.now(); });
  } catch (err) {
    if (stalled) throw new Error('这条回复断在半路了（网络波动）');
    throw err;
  } finally {
    clearInterval(watchdog);
  }
}

/* 挂起的这一轮：{sessionId, progress, onEvent, turn} */
let pendingTurn = null;

async function recoverReply(progress, error) {
  const { id, turn } = progress;
  abandonInterrupt(progress);
  pendingTurn = { sessionId: id, progress, onEvent: (event) => handleEvent(turn, event), turn };
  statusEl.textContent = '网络断了，后台仍在继续生成，回到页面会自动接上…';
  const result = await resumePendingTurn();
  if (result.state === 'failed') {
    pendingTurn = null;
    retryHistory = true;
    errorBubble(turn, error.message || String(error), true);
  }
}

/* 把挂起的那一轮接回来。返回 {state, turn}：
   done    = 已经接完（调用方负责收尾清理）
   failed  = 接不回来（调用方报错）
   deferred= 仍在后台/离线，先留着，回到前台再试 */
async function resumePendingTurn() {
  const job = pendingTurn;
  if (!job || job.resuming) return { state: 'deferred' };
  job.resuming = true;
  try {
    return await reconnectStream(job);
  } finally {
    job.resuming = false;
  }
}

async function reconnectStream(job) {
  if (!job.progress.turnId || sessionId !== job.sessionId) {
    job.progress.reconcile = true;
    return { state: 'failed' };
  }
  try {
    await readReplyStream(job.sessionId, job.progress, job.onEvent, null, job.progress.turnId);
  } catch (err) {
    abandonInterrupt(job.progress);
    if (document.visibilityState === 'visible' && navigator.onLine !== false) {
      return { state: 'failed' };
    }
    return { state: 'deferred' };
  }
  pendingTurn = null;
  return { state: 'done', turn: job.turn };
}

function bindMessageIds(turn, event) {
  if (!turn.item || (event.turn_id && event.turn_id !== turn.item.turn_id)) return;
  if (turn.user && event.user_id && turn.user.id !== event.user_id) {
    const existing = messageById(event.user_id);
    turn.user.id = event.user_id;
    if (existing && existing !== turn.userRow) {
      turn.userRow?.remove();
      turn.userRow = existing;
    } else if (turn.userRow) {
      describeMessage(turn.userRow, turn.user);
    } else {
      // 探活可能早于用户消息首次入库，此时连正文也拿不到。等保存后再从历史补齐。
      turn.needsHistory = true;
    }
  }
  if (event.assistant_id) {
    const ids = event.assistant_ids?.length ? event.assistant_ids : [event.assistant_id];
    const segments = [...(turn.segments || []), turn.item];
    if (ids.length !== segments.length || ids.at(-1) !== event.assistant_id) {
      // 若旧服务的流缺少分段信息，由历史恢复准确的引用目标，不能猜测段号。
      turn.needsHistory = true;
      return;
    }
    savedStreamIds.set(turn.item.turn_id, ids);
    segments.forEach((item, index) => {
      item.id = ids[index];
      // 长回复可能只在历史第一页留下末几段，看不见最初的提问。用保存编号兜底去重。
      const existing = messageById(item.id);
      if (existing && existing !== turn.row && existing.matches('.agent')) existing.remove();
      item.memory_count = item.id === event.assistant_id ? event.memory_count : 0;
      describeMessage(turn.row, item);
    });
  }
}

// 工具前后各段有独立的引用编号，但同一轮始终共用气泡、执行过程和操作栏。
function startAnswerSegment(turn) {
  if (!turn.item || !turn.splitAnswer) return;
  turn.splitAnswer = false;
  if (!turn.item.text.trim()) return;
  settleThinking(turn);
  flushQueuedStickers(turn, true);
  turn.segments ||= [];
  turn.segments.push(turn.item);
  turn.content = null;
  turn.item = { role: 'assistant', text: '', turn_id: turn.item.turn_id, segment: turn.segments.length };
}

function handleEvent(turn, event) {
  // 有正文 / 思考 / 工具 / 产物任何一样就撤掉占位；
  // 但单纯的「表情包」事件不算：模型常先甩一张图再去跑十几秒的工具，
  // 这时候占位留着（还带秒数）比空气泡更像在干活。
  if (turn.loading && event.type !== 'sticker' && event.type !== 'message_ids') clearLoading(turn);
  switch (event.type) {
    case 'message_ids':
      bindMessageIds(turn, event);
      break;
    case 'thinking':
      thinkingChunk(turn, event.text);
      break;
    case 'content':
      if (event.text) startAnswerSegment(turn);
      contentChunk(turn, event.text);
      if (turn.item && event.text) {
        const first = !turn.item.text;
        turn.item.text += event.text;
        if (first) describeMessage(turn.row, turn.item);
      }
      break;
    case 'tool_pending':
      if (event.name === 'delegate_fish') { showLoading(turn, '正在分配小鱼任务…'); break; }
      // 模型正在生成工具参数（画图那一大段 HTML 可能要十几秒）：先显示进度
      showLoading(turn, `正在准备 ${event.name}…`);
      break;
    case 'answer_break':
      turn.splitAnswer = true;
      break;
    case 'tool_start':
      turn.splitAnswer = true;
      if (event.name === 'delegate_fish') break;
      // send_sticker 不用画工具卡片，紧接着的 sticker 事件就是它的样子
      if (event.name !== 'send_sticker') toolStart(turn, event.name, event.arguments);
      break;
    case 'shoal':
      settleThinking(turn);
      turn.content = null;
      window.Tides?.watch(turn, event);
      scrollToBottom();
      break;
    case 'tool_end':
      if (event.name === 'delegate_fish') { showLoading(turn, '正在汇总…'); break; }
      toolEnd(turn, event.name, event.result);
      // Git 工具跑完可能刚生成待确认记录：工具结果一到就拉一次
      refreshGitApprovals();
      // 工具跑完还要等模型下一轮：先挂个「正在想…」，别让界面空着
      showLoading(turn);
      break;
    case 'sticker':
      addSticker(turn, event.mood, event.name);
      break;
    case 'artifact':
      addArtifact(turn, event);
      break;
    case 'artifact_superseded':
      removeArtifactCard(turn, event);
      break;
    case 'todo':
      upsertTodo(turn, event);
      break;
    case 'await_user':
      if (turn.item && event.question) {
        turn.splitAnswer = true;
        startAnswerSegment(turn);
        turn.item.text = event.question;
        describeMessage(turn.row, turn.item);
      }
      showAskCard(turn, event);
      break;
    case 'notice':
      // 限流排队之类的提示：给个气泡，顺手刷新前端空闲计时
      noticeBubble(turn, event.text || '');
      break;
    case 'stopped':
      turn.interrupted = true;
      for (const tool of turn.tools.filter((entry) => !entry.done)) {
        tool.card.querySelector('.tstate').textContent = '已中断';
        tool.card.querySelector('.tool-result').textContent = '执行结果未知，请核对后再操作。';
      }
      noticeBubble(turn, event.saved ? '已停止' : '已停止，但未确认完整保存。');
      break;
    case 'cut':
      turn.interrupted = true;
      noticeBubble(turn, t('cutNotice', { reason: event.reason || '网络中断' }), true);
      break;
    case 'compressed':
      noticeBubble(turn, t('compressedNotice', {
        n: event.dropped,
        before: Math.round(event.before_tokens / 1000),
        after: Math.round(event.after_tokens / 1000),
      }));
      break;
    case 'answer':
      turn.finalSeen = true;
      break;
    case 'done':
      if (event.context) paintContext(event.context);
      break;
    case 'error':
      turn.failed = true;
      errorBubble(turn, event.message, true);
      break;
    default:
      break;
  }
}

/* ---------- ask_user：服务端让用户拍板时弹的选择卡 ---------- */
function showAskCard(turn, event, restored = false) {
  const box = el('div', 'ask-card');
  if (!restored) {
    const q = el('div', 'ask-question');
    markAnswerPart(turn, q);
    q.textContent = event.question || '要我怎么做？';
    box.appendChild(q);
  }

  const opts = el('div', 'ask-options');
  const buttons = [];
  (event.options || []).forEach((text) => {
    const btn = el('button', 'ask-option');
    btn.type = 'button';
    btn.textContent = text;
    btn.addEventListener('click', () => submit(text));
    buttons.push(btn);
    opts.appendChild(btn);
  });
  box.appendChild(opts);

  let input = null;
  if (event.allow_custom) {
    const row = el('div', 'ask-custom');
    input = el('input', 'ask-input');
    input.type = 'text';
    input.placeholder = '也可以自己输入…';
    const ok = el('button', 'ask-option ask-send');
    ok.type = 'button';
    ok.textContent = '确定';
    ok.addEventListener('click', () => {
      const v = (input.value || '').trim();
      if (v) submit(v);
    });
    input.addEventListener('keydown', (ev) => {
      if (ev.key === 'Enter') {
        ev.preventDefault();
        const v = (input.value || '').trim();
        if (v) submit(v);
      }
    });
    row.append(input, ok);
    box.appendChild(row);
  }

  let sent = false;
  function submit(text) {
    if (sent || busy || chatQueue?.adding) return;
    sent = true;
    buttons.forEach((b) => { b.disabled = true; });
    if (input) input.disabled = true;
    box.classList.add('asked');
    const picked = el('div', 'ask-picked');
    picked.textContent = `已选择：${text}`;
    box.appendChild(picked);
    send(`我选择：${text}`, [], { files: [], keepDraft: true });
  }

  (turn.bubble || turn.el || messagesEl).appendChild(box);
  if (!restored) box.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
}

/* ---------------- 回到前台重连 ----------------
   手机上切后台再切回来，浏览器/系统常年会把之前的连接悄悄掐掉，页面就卡在死状态。
   回到前台先探一下服务还在不在：连着就把状态改回「在线」，连不上就再试几次，
   实在不行才提示刷新。正在跑的那条流有它自己的静默计时器兜底，这里不去打扰。 */

const RECONNECT_TRIES = 3;
const RECONNECT_WAIT_MS = 800;

async function reachable() {
  const resp = await fetch('/api/ping', { cache: 'no-store' });
  return resp.ok;
}

async function resume() {
  if (document.visibilityState !== 'visible') return;
  chatQueue?.refresh();
  if (pendingTurn) {
    const result = await resumePendingTurn();
    if (result.state === 'done') {
      await finishTurnCleanup(result.turn);
    } else if (result.state === 'failed') {
      const job = pendingTurn;
      pendingTurn = null;
      if (job) {
        retryHistory = true;
        errorBubble(job.turn, '网络中断，这条回复没接回来，刷新一下页面看结果', true);
        await finishTurnCleanup(job.turn);
      }
    }
    return;
  }
  for (let i = 0; i < RECONNECT_TRIES; i += 1) {
    try {
      if (await reachable()) {
        if (!busy) statusEl.textContent = onlineText();
        return;
      }
    } catch (err) {
      /* 没连上，接着试 */
    }
    statusEl.textContent = t('reconnecting');
    await new Promise((resolve) => setTimeout(resolve, RECONNECT_WAIT_MS));
  }
  statusEl.textContent = t('offlineRefresh');
}

document.addEventListener('visibilitychange', resume);
window.addEventListener('online', resume);
// pageshow 每次加载都会触发，只有从 bfcache 里捞回来的那次才需要探活
window.addEventListener('pageshow', (e) => { if (e.persisted) resume(); });

/* ---------------- 发送 ---------------- */

function refreshSendAction() {
  const reply = activeReply;
  const pending = reply?.intent || reply?.cancelled || reply?.stopped;
  const action = inputEl.value.trim() ? '插嘴' : '停止';
  const label = busy ? (pending ? '停止中' : action) : '发送';
  sendEl.textContent = label;
  sendEl.setAttribute('aria-label', label);
  const ready = !!reply?.turnId && reply.id === sessionId && !pending && !reply.disconnected && !reply.ended;
  sendEl.disabled = !!chatQueue?.adding || (busy && !ready);
  inputEl.readOnly = !!reply?.intent || !!(reply?.afterTurnId && !reply.started);
  chatQueue?.controls(busy && ready && !!inputEl.value.trim() && !pendingImages.length && !pendingFiles.length);
}

function beginReply(turn, afterTurnId) {
  sessionRequest += 1;
  liveProbe = null;
  retryHistory = false;
  busy = true;
  pickPlusEl.disabled = true;
  activeReply = { turn, since: 0, afterTurnId };
  refreshSendAction();
  return activeReply;
}

function bindStream(progress, id, resp, expectedId) {
  const turnId = resp.headers.get('X-Turn-Id');
  if ((expectedId && turnId !== expectedId)
      || (progress.afterTurnId && (!turnId || turnId === progress.afterTurnId))) {
    if (expectedId) progress.reconcile = true;
    resp.body.cancel().catch(() => {});
    throw new Error('无法确认回复编号，请刷新查看');
  }
  if (progress.attaching && !progress.started) {
    // 后台会在工具运行中保存已完成的答复。确认同一轮从头重放后，移除这次提问后面的历史副本。
    const { userRow, row } = progress.turn;
    if (userRow?.dataset.messageId) {
      let node = userRow.nextElementSibling;
      while (node && node !== row && node.matches('.msg.agent[data-message-id]')) {
        node.remove();
        node = userRow.nextElementSibling;
      }
    }
  }
  if (progress.afterTurnId && !progress.started) {
    inputEl.value = '';  // 补充拿到成功响应头才清草稿
    autosize();
  }
  if (!progress.started && progress.draft) clearSentReply(progress.draft.fields);
  if (turnId) {
    lastTurnId = turnId;
    progress.turn.item ||= { role: 'assistant', text: '', turn_id: turnId, segment: 0 };
  }
  Object.assign(progress, { id, turnId, started: true, disconnected: false });
  refreshSendAction();
}

async function postStop(reply) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 10000);
  try {
    const resp = await fetch('/api/chat/stop', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: reply.id, turn_id: reply.turnId }),
      signal: controller.signal,
    });
    return resp.ok && (await resp.json()).ok === true;
  } catch (err) {
    return false;
  } finally {
    clearTimeout(timer);
  }
}

function abandonInterrupt(reply) {
  reply.disconnected = true;
  if (reply.intent) {
    clearTimeout(reply.intent.timer);
    if (reply.intent.text) noticeBubble(reply.turn, '补充未发送，已保留草稿。');
    reply.intent = null;
  }
  refreshSendAction();
}

async function interruptReply(text) {
  const reply = activeReply;
  if (!reply?.turnId || reply.id !== sessionId || reply.intent || sendEl.disabled) return;
  // 停止确认前就固定引用，保存通知可能把草稿中的轮次编号切换为消息编号。
  const intent = { text, draft: replyDraft() };
  reply.intent = intent;
  refreshSendAction();
  statusEl.textContent = text ? '正在停止，保存后发送补充…' : '正在停止…';
  intent.ack = postStop(reply);
  const accepted = await intent.ack;
  if (reply !== activeReply || reply.intent !== intent || reply.ended) return;
  if (!accepted) {
    reply.intent = null;
    statusEl.textContent = text ? '未确认停止，补充已留在输入框。' : '未确认停止，请核对回复状态。';
    refreshSendAction();
    return;
  }
  // 工具可能还在阻塞。等待太久就撤销自动接话，保留草稿让用户决定。
  intent.timer = setTimeout(() => {
    if (reply !== activeReply || reply.intent !== intent) return;
    reply.cancelled = true;
    reply.intent = null;
    statusEl.textContent = text ? '还在等待停止，补充已留在输入框。' : '正在等待当前操作结束…';
    refreshSendAction();
  }, 30000);
}

async function finishTurnCleanup(turn) {
  const reply = activeReply;
  if (reply && (reply.turn !== turn || reply.closing)) return;
  let followup = '';
  if (reply) reply.closing = true;
  const intent = reply?.intent;
  if (intent) {
    // 最后一帧可能先于停止接口返回。两边都确认，且用户仍在原会话，才消费一次。
    const accepted = await intent.ack;
    clearTimeout(intent.timer);
    if (accepted && reply.ended && reply.stopped?.saved === true && reply.id === sessionId
        && !turn.failed && reply.intent === intent && inputEl.value.trim() === intent.text) {
      followup = intent.text;
    } else if (intent.text) {
      noticeBubble(turn, '补充未发送，已保留草稿。');
    } else if (!reply.stopped) {
      noticeBubble(turn, '未确认停止，请核对回复状态。');
    }
  }
  clearLoading(turn);
  flushQueuedStickers(turn, true);
  settleThinking(turn);
  collapseProcess(turn);
  finishTodo(turn);
  if (turn.content) scheduleRender(turn.content);
  activeReply = null;
  busy = false;
  refreshSendAction();
  pickPlusEl.disabled = false;
  statusEl.textContent = onlineText();
  refreshContext();     // 这一轮又添了几条，顺便把上下文占用刷新一下
  refreshGitApprovals(); // 回合结束：等确认的 Git 操作可能刚出现
  loadSessions();       // 首句聊完，标题会从「新会话」变成那句话
  if (followup) {
    return send(followup, [], { files: [], keepDraft: true, sessionId: reply.id, afterTurnId: reply.turnId, draft: intent.draft });
  }
  if (turn.needsHistory || (reply?.reconcile && !reply.attaching)) await reconcileHistory(reply?.id || sessionId);
  // 挂接失败后等下一次轮询再试，避免服务器持续返回错误时立即循环重连。
  if (!retryHistory) chatQueue?.refresh();
  if (!busy && !document.querySelector('dialog[open]') && !document.activeElement?.closest('#chat-queue')) inputEl.focus();
}

async function send(text, images, options) {
  if (busy || chatQueue?.adding) return;
  const opts = options || {};
  const draft = opts.draft || (opts.keepDraft ? null : replyDraft());
  const chipFiles = opts.files || pendingFiles.slice();
  // 搜索结果在历史中间时，先回到会话末尾，避免跳过未读消息直接接上新回复。
  if (historyHasNewer) {
    const draftText = inputEl.value;
    const original = sessionId;
    if (!await switchSession(original) || busy || sessionId !== original) return;
    const unchanged = (a, b) => a.length === b.length && a.every((entry, i) => entry === b[i]);
    if (!opts.keepDraft && (inputEl.value !== draftText || !unchanged(images || [], pendingImages) ||
        !unchanged(chipFiles, pendingFiles) || JSON.stringify(draft) !== JSON.stringify(replyDraft()))) {
      statusEl.textContent = '草稿已更改，请核对后再发送';
      return;
    }
  }
  if (historyTodoEl) { historyTodoEl.remove(); historyTodoEl = null; }
  if (!opts.keepDraft) {
    inputEl.value = '';
    autosize();
  }
  statusEl.textContent = thinkingText();
  // 先把待发附件记下来：clearImage() 会把 pendingFiles 清空，
  // 之前就是它抢在组装请求前清掉，导致 agent 永远收不到附件
  // 请求里只带 id；气泡上的文件卡片还得靠 name/size，所以分开传
  const filesToSend = chipFiles.map((f) => ({ id: f.id }));
  const userRow = addUser(text, images, chipFiles);
  if (!opts.files) clearImage();

  const turn = addAgent();
  turn.userRow = userRow;
  turn.user = { role: 'user', text, reply: draft?.preview };
  if (turn.user.reply && draft.fields.reply_turn_id) {
    // 插嘴请求沿用点击时的轮次号，预览则可跳到刚刚落库的回答。
    const ids = savedStreamIds.get(draft.fields.reply_turn_id);
    const id = ids?.[draft.preview.segment ?? 0];
    turn.user.reply = { ...draft.preview, id };
  }
  showLoading(turn);            // 首字回来之前先显示「正在想…」
  const progress = beginReply(turn, opts.afterTurnId);
  progress.draft = draft;
  let id = null;
  try {
    id = opts.sessionId || await ensureSession();
    if (!id || id !== sessionId) return;
    await streamChat(id, text, (event) => handleEvent(turn, event), images, filesToSend, progress);
  } catch (err) {
    // 只在「请求已经发出去过」时才尝试接回；没发出去（比如 409）就照常报错
    if (id && progress.started) {
      await recoverReply(progress, err);
    } else if (opts.afterTurnId) {
      userRow.remove();
      errorBubble(turn, `${err.message || err}。补充已保留，请核对会话后再发送。`, false);
    } else {
      if (draft?.preview && !inputEl.value) {
        inputEl.value = text;
        autosize();
      }
      errorBubble(turn, err && err.message ? err.message : String(err), true);
    }
  } finally {
    if (!(pendingTurn && pendingTurn.turn === turn)) {
      await finishTurnCleanup(turn);
    }
  }
}

/* ---------------- 输入框 ---------------- */

function autosize() {
  inputEl.style.height = 'auto';
  // scrollHeight 不含边框，而全局是 border-box，所以要把上下边框加回去，
  // 否则撑高之后输入框会比两边按钮矮 2px，又错位了。
  const cs = getComputedStyle(inputEl);
  const border = parseFloat(cs.borderTopWidth) + parseFloat(cs.borderBottomWidth);
  inputEl.style.height = Math.min(inputEl.scrollHeight + border, 140) + 'px';
}

inputEl.addEventListener('input', autosize);
inputEl.addEventListener('input', refreshSendAction);

/* ---------------- 发图片（可以多张） ----------------
   图片只在浏览器里读成 data URL，随请求发上去；服务端先用魔术字节验一遍，
   真图片才落到 workspace/uploads/，助手自己调 read_img 看——这样图片内容
   会走「外部内容边界」，比直接塞多模态请求安全。这一轮结束服务端会把临时
   图片删掉，服务器上不留原图。 */

const IMAGE_MAX_BYTES = 10 * 1024 * 1024; // 单张上限 10MB，超了前端直接提示用户

function renderAttachBar() {
  refreshSendAction();
  attachBarEl.innerHTML = '';
  if (!pendingImages.length && !pendingFiles.length) {
    attachBarEl.hidden = true;
    return;
  }
  pendingImages.forEach((src, index) => {
    const item = el('div', 'attach-item');
    const img = el('img', 'attach-preview');
    img.src = src;
    img.alt = '待发送的图片';
    const del = el('button', 'attach-remove');
    del.type = 'button';
    del.textContent = '×';
    del.setAttribute('aria-label', '移除这张图片');
    del.addEventListener('click', () => {
      pendingImages.splice(index, 1);
      renderAttachBar();
      inputEl.focus();
    });
    item.append(img, del);
    attachBarEl.appendChild(item);
  });
  pendingFiles.forEach((file, index) => {
    const item = el('div', 'attach-item attach-file');
    const icon = el('div', 'attach-file-icon');
    icon.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/><path d="M14 3v5h5" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>';
    const name = el('div', 'attach-file-name');
    name.textContent = file.name;
    name.title = `${file.name}（${Math.round((file.size || 0) / 1024)}KB）`;
    const del = el('button', 'attach-remove');
    del.type = 'button';
    del.textContent = '×';
    del.setAttribute('aria-label', '移除这个文件');
    del.addEventListener('click', () => {
      pendingFiles.splice(index, 1);
      renderAttachBar();
      inputEl.focus();
    });
    item.append(icon, name, del);
    attachBarEl.appendChild(item);
  });
  attachBarEl.hidden = false;
}

/* 上传一个普通文件：读成 data URL → 后端存 workspace（20 分钟自动清）→ 拿到 id */
function uploadFileEntry(file) {
  if (pendingFiles.length >= FILE_MAX_COUNT) {
    statusEl.textContent = `最多一次 ${FILE_MAX_COUNT} 个附件`;
    return;
  }
  if (file.size > FILE_MAX_BYTES) {
    statusEl.textContent = `文件太大：${file.name}（上限 20MB）`;
    return;
  }
  const version = attachEpoch;
  const reader = new FileReader();
  reader.onload = async () => {
    try {
      statusEl.textContent = `正在上传 ${file.name}…`;
      const resp = await fetch('/api/uploads/file', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: file.name, data_url: reader.result }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error((data && data.detail) || `HTTP ${resp.status}`);
      if (version !== attachEpoch) return;
      pendingFiles.push(data.file);
      renderAttachBar();
      statusEl.textContent = `已添加 ${pendingFiles.length} 个文件`;
      inputEl.focus();
    } catch (err) {
      if (version === attachEpoch) statusEl.textContent = `上传失败：${err.message}`;
    }
  };
  reader.onerror = () => { statusEl.textContent = '读文件失败'; };
  reader.readAsDataURL(file);
}

function clearImage() {
  attachEpoch += 1;
  pendingFiles = [];
  pendingImages = [];
  imageInputEl.value = '';
  attachBarEl.innerHTML = '';
  attachBarEl.hidden = true;
}

pickPlusEl.addEventListener('click', (ev) => {
  ev.stopPropagation();
  attachPopEl.hidden = !attachPopEl.hidden;
});
document.addEventListener('click', () => { attachPopEl.hidden = true; });
attachPopEl.addEventListener('click', (ev) => {
  const opt = ev.target.closest('.attach-opt');
  if (!opt) return;
  attachPopEl.hidden = true;
  if (opt.dataset.kind === 'image') imageInputEl.click();
  else fileInputEl.click();
});
fileInputEl.addEventListener('change', () => {
  const files = Array.from(fileInputEl.files || []);
  fileInputEl.value = '';
  files.forEach(uploadFileEntry);
});

imageInputEl.addEventListener('change', () => {
  const files = Array.from(imageInputEl.files || []);
  imageInputEl.value = '';
  if (!files.length) return;
  let rejected = 0;
  let tooBig = 0;
  files.forEach((file) => {
    const version = attachEpoch;
    if (pendingImages.length >= IMAGE_MAX_COUNT) { rejected += 1; return; }
    if (!file.type.startsWith('image/')) { rejected += 1; return; }
    if (file.size > IMAGE_MAX_BYTES) {
      rejected += 1;
      tooBig += 1;
      if (tooBig === 1) {
        statusEl.textContent = `图片太大了：${file.name}（${(file.size / 1024 / 1024).toFixed(1)}MB，单张上限 10MB）`;
      }
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      if (version !== attachEpoch || pendingImages.length >= IMAGE_MAX_COUNT) return;
      pendingImages.push(reader.result);
      renderAttachBar();
      statusEl.textContent = t('imagesSelected', { n: pendingImages.length });
      inputEl.focus();
    };
    reader.onerror = () => { statusEl.textContent = t('readImageFailed'); };
    reader.readAsDataURL(file);
  });
  if (rejected && !tooBig) {
    statusEl.textContent = t('imagesRejected', { n: rejected, max: IMAGE_MAX_COUNT });
  }
});


/* ---------- 桌面端：把文件拖进聊天框就能上传 ---------- */
let dragDepth = 0;
window.addEventListener('dragenter', (ev) => {
  if (!ev.dataTransfer || !Array.from(ev.dataTransfer.types || []).includes('Files')) return;
  dragDepth += 1;
  document.body.classList.add('drop-active');
});
window.addEventListener('dragover', (ev) => {
  if (ev.dataTransfer && Array.from(ev.dataTransfer.types || []).includes('Files')) {
    ev.preventDefault();
    ev.dataTransfer.dropEffect = 'copy';
  }
});
window.addEventListener('dragleave', () => {
  dragDepth = Math.max(0, dragDepth - 1);
  if (!dragDepth) document.body.classList.remove('drop-active');
});
window.addEventListener('drop', (ev) => {
  const files = Array.from((ev.dataTransfer && ev.dataTransfer.files) || []);
  if (!files.length) return;
  ev.preventDefault();
  dragDepth = 0;
  document.body.classList.remove('drop-active');
  files.forEach((file) => {
    const version = attachEpoch;
    if (file.type && file.type.startsWith('image/')) {
      if (pendingImages.length >= IMAGE_MAX_COUNT) return;
      if (file.size > IMAGE_MAX_BYTES) {
        statusEl.textContent = `图片太大了：${file.name}（单张上限 10MB）`;
        return;
      }
      const reader = new FileReader();
      reader.onload = () => {
        if (version !== attachEpoch || pendingImages.length >= IMAGE_MAX_COUNT) return;
        pendingImages.push(reader.result); renderAttachBar();
      };
      reader.readAsDataURL(file);
    } else {
      uploadFileEntry(file);
    }
  });
});

/* 回车不发送，老老实实在输入框里换行；要发就点「发送」按钮。
   手机端也一样，软键盘的回车键只负责换行，不会手滑把半句话发出去。 */
sendEl.addEventListener('click', (e) => {
  if (e.detail > 1) e.preventDefault(); // 旧轮很快结束时，双击第二下不能停掉新轮
});
formEl.addEventListener('submit', (e) => {
  e.preventDefault();
  const text = inputEl.value.trim();
  if (busy) {
    interruptReply(text);
    return;
  }
  if (!text && !pendingImages.length) return;
  send(text, pendingImages.slice());
});

newChatEl.addEventListener('click', async () => {
  if (busy) return;
  messagesEl.innerHTML = '';
  leaveSession();
  paintContext(null);      // 新会话，占用归零
  updateToBottom();
  try {
    if (!await ensureSession(true)) return;
    welcome();
    pinToBottom();
    refreshContext();
    statusEl.textContent = onlineText();
  } catch (err) {
    statusEl.textContent = t('newSessionFailed', { reason: (err && err.message) || t('unknownReason') });
  }
  inputEl.focus();
});

/* ---------------- 深度思考开关 ---------------- */

/* 默认开。关掉之后后端会带 enable_thinking=false 发请求：模型不再先想一大段，
   回答快好几倍，但复杂推理、算法推导这类会变浅。 */
function thinkingOn() {
  return localStorage.getItem(THINK_KEY) !== '0';
}

function paintThinking() {
  const on = thinkingOn();
  thinkToggleEl.classList.toggle('on', on);
  thinkToggleEl.classList.toggle('off', !on);
  thinkToggleEl.setAttribute('aria-checked', on ? 'true' : 'false');
  thinkToggleEl.title = on
    ? '深度思考：开（点一下关掉，回答更快）'
    : '深度思考：关（点一下打开，难题想得更细）';
}

thinkToggleEl.addEventListener('click', () => {
  localStorage.setItem(THINK_KEY, thinkingOn() ? '0' : '1');
  paintThinking();
});

paintThinking();

/* ---------------- 开场 ---------------- */

function welcome() {
  const turn = addAgent();
  if (personaInfo && personaInfo.welcome) {
    contentChunk(turn, personaInfo.welcome);
    return;
  }
  contentChunk(
    turn,
    '用户来啦～我是Agent Deck，有什么想聊的直接说就好。\n\n' +
    '算法题、代码、知识库里的资料都可以问我；嵌入式、单片机（STM32 那种）、物联网、' +
    '计算机组成原理、数字取证这些助手也懂。左下角可以发图片给助手看（看完就删，不会留着）；' +
    '左上角 ☰ 是侧边栏，你所有的会话都在里面，随时切回来接着聊；' +
    '点顶栏名字能进用户中心（改密码 / 退出登录）；' +
    '想换个话题就点「新会话」，助手会把之前的事忘干净从头开始～\n\n' +
    '输入框上面那条是这段对话占了多少「上下文」，快满的时候助手会自己把前面聊过的' +
    '压成摘要，不会聊着聊着就卡住。'
  );
}

// ---------- 返回键确认：防手滑把聊天关掉 ----------
//
// 手机上从左边一划（或者按返回键）就把整个页面带走了，聊到一半的内容直接没。
// 做法：页面进来先压一格「守护历史」，这样用户按返回时触发的是 popstate、
// 页面留在原地，我们先弹自己的确认框；确认了才真的退出去。
const leaveModalEl = document.getElementById('leave-modal');
const leaveCancelEl = document.getElementById('leave-cancel');
const leaveOkEl = document.getElementById('leave-ok');

let leavingConfirmed = false;   // 已经确认离开，别再拦

function closeLeaveModal() {
  leaveModalEl.hidden = true;
}

// 压一格守护历史。确认离开之后就别再压了，否则用户永远退不出去。
function armLeaveGuard() {
  if (leavingConfirmed) return;
  history.pushState({ taffyGuard: 1 }, '', location.href);
}

window.addEventListener('popstate', () => {
  if (leavingConfirmed) return;
  armLeaveGuard();              // 先把历史补回来，页面留在原地
  leaveModalEl.hidden = false;  // 弹确认框
});

leaveCancelEl.addEventListener('click', closeLeaveModal);

leaveOkEl.addEventListener('click', () => {
  leavingConfirmed = true;
  closeLeaveModal();
  // 退两格：一格是守护格，一格才是真正的上一页。
  // 第二次退的时候如果历史里已经没有更早的页面（比如微信里直接打开链接），
  // 浏览器会自己忽略，用户再按一次返回就退出了。
  history.back();
  setTimeout(() => history.back(), 120);
});

// 点遮罩空白处 = 取消
leaveModalEl.addEventListener('click', (event) => {
  if (event.target === leaveModalEl) closeLeaveModal();
});

// ESC 也取消
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && !leaveModalEl.hidden) closeLeaveModal();
});

armLeaveGuard();

(async function init() {
  // 这些接口互不依赖，先并行发出去，别让首屏一个个等 RTT。
  loadStickerLib();   // 不等它，表情包清单到了就用新的，没到就用兜底那份
  loadPersona();      // 同理：名字/头像/欢迎语拿到了就换，没到先用内置文案
  // 如果本机还记着上次会话，历史可以和 sessions 同时预取，少等一个 RTT。
  const cachedSid = sessionStorage.getItem(STORAGE_KEY);
  const prefetched = cachedSid ? fetchHistoryPage(cachedSid) : null;
  try {
    await Promise.all([loadMe(), loadSessions(), prefetched || Promise.resolve(null)]);
    if (sessions.length) {
      const latest = sessions[0].id;
      if (cachedSid === latest && prefetched) {
        const data = await prefetched;
        if (data) {
          applyHistorySession(latest, data);
        } else {
          await switchSession(latest);
        }
      } else {
        // 没有本地缓存或最近会话变了，走普通分页加载。
        await switchSession(latest);
      }
    }
    if (!sessionId) {
      if (!await ensureSession()) return;
      welcome();
    }
    renderSessionList();
    refreshContext();  // 刷新页面后把上下文用了几成接回来
    refreshGitApprovals();  // 重开会话：有待确认的 Git 操作就摆出来
  } catch (err) {
    statusEl.textContent = t('offline');
  }
  inputEl.focus();
})();


/* ---------- 侧边栏：技能列表（只读） ---------- */

/* 低频入口都收在侧栏底部的「更多」菜单里；.side-foot 只保留成外层壳，
   这样旧代码里往 .side-foot 插控件的做法不会落到菜单外面散着。 */
function sideMoreMenu() {
  return document.getElementById('side-more-menu') || document.querySelector('.side-foot');
}

function ensureSkillsEntry() {
  if (document.getElementById('side-skills')) return;
  const menu = sideMoreMenu();
  if (!menu) return;
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'side-link side-skills';
  btn.id = 'side-skills';
  btn.textContent = '技能';
  btn.addEventListener('click', showSkillsPanel);
  const anchor = menu.querySelector('.side-download');
  if (anchor && anchor.nextSibling) menu.insertBefore(btn, anchor.nextSibling);
  else menu.prepend(btn);
}

async function showSkillsPanel() {
  let mask = document.getElementById('skills-mask');
  if (mask) { mask.remove(); return; }
  mask = document.createElement('div');
  mask.id = 'skills-mask';
  mask.style.cssText = 'position:fixed;inset:0;background:rgba(20,16,32,.45);z-index:9999;display:flex;align-items:center;justify-content:center;padding:18px';
  const box = document.createElement('div');
  box.style.cssText = 'background:#fff;border-radius:18px;max-width:520px;width:100%;max-height:80vh;overflow:auto;padding:18px 20px;box-shadow:0 18px 60px rgba(0,0,0,.25)';
  box.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">'
    + '<b style="font-size:16px">已安装的技能</b>'
    + '<button type="button" id="skills-close" style="border:0;background:#f3f0fa;border-radius:999px;padding:6px 14px;font:inherit;cursor:pointer">关闭</button></div>'
    + '<div id="skills-list" style="font-size:13.5px;line-height:1.6;color:#444">加载中…</div>';
  mask.appendChild(box);
  document.body.appendChild(mask);
  mask.addEventListener('click', (ev) => { if (ev.target === mask) mask.remove(); });
  box.querySelector('#skills-close').addEventListener('click', () => mask.remove());
  try {
    const resp = await fetch('/api/skills', { cache: 'no-store' });
    const data = await resp.json();
    const list = document.getElementById('skills-list');
    if (!data.skills || !data.skills.length) { list.textContent = '还没有安装技能。'; return; }
    list.innerHTML = data.skills.map((sk) =>
      '<div style="padding:10px 0;border-bottom:1px solid #f0edf7">'
      + '<b>' + sk.name.replace(/[&<>]/g, '') + '</b>'
      + '<div style="color:#777;margin-top:2px">' + (sk.description_zh || sk.description || '无描述').replace(/[&<>]/g, '') + '</div></div>'
    ).join('');
  } catch (err) {
    document.getElementById('skills-list').textContent = '拉取失败：' + err;
  }
}

document.addEventListener('DOMContentLoaded', ensureSkillsEntry);
setTimeout(ensureSkillsEntry, 800);


/* ---------- 侧边栏：远程接管浏览器 ---------- */
function ensureTakeoverEntry() {
  if (document.getElementById('takeover-entry')) return;
  const menu = sideMoreMenu();
  if (!menu) return;
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'side-link';
  btn.id = 'takeover-entry';
  btn.textContent = '接管浏览器';
  btn.title = '看服务器上的浏览器画面，手动点验证码/按钮';
  btn.addEventListener('click', () => window.open('/takeover', '_blank'));
  menu.prepend(btn);
}
document.addEventListener('DOMContentLoaded', ensureTakeoverEntry);
setTimeout(ensureTakeoverEntry, 900);

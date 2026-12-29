/* ============================================================
   应用入口：路由、顶栏、请求日志面板

   ★ 请求日志是这个界面「用来测试功能」的关键部分：
     它把每一次 API 调用的方法、路径、状态码、耗时、
     以及请求编号显示在抽屉里。
     这样界面上任何一个操作，你都能立刻看到它到底发了什么、后端回了什么。
   ============================================================ */

// ★ 用裸名导入（hne/*），真实 URL 由 index.html 里的 importmap 决定，
//   并且带版本号。原因见 index.html 顶部与 js/boot.js 的说明。
import { api, auth, onRequestLogged, session } from 'hne/api';
import { $, $$, esc, modal, mount, toastErr, toastOk } from 'hne/ui';
import { icon, loadReading, readingDialog } from 'hne/folio';
// ★ 诊断收集要在**最早的时机**挂上：它监听所有请求，晚一步就漏掉启动期的失败。
import { initDiagnostics } from 'hne/diagnostics';
import { renderAuth } from 'hne/auth';
import { openFinder } from 'hne/workspace';

const view = document.getElementById('view');

// 切换页面后，尚在下载的模块没有权利再挂载旧页面。模块 URL 由 import map 统一加版本。
function lazy(load, name) {
  return async (root, ctx) => {
    const module = await load();
    if (!ctx.signal.aborted) return module[name](root, ctx);
  };
}

const ROUTES = {
  providers: { title: '模型配置', render: lazy(() => import('hne/providers'), 'renderProviders') },
  presets: { title: '提示词预设', render: lazy(() => import('hne/presets'), 'renderPresets') },
  cards: { title: '角色卡', render: lazy(() => import('hne/cards'), 'renderCards') },
  books: { title: '世界书', render: lazy(() => import('hne/books'), 'renderBooks') },
  plugins: { title: '插件', render: lazy(() => import('hne/plugins'), 'renderPlugins') },
  chat: { title: '叙事会话', render: lazy(() => import('hne/chat'), 'renderChat') },
  storage: { title: '存储设置', render: lazy(() => import('hne/storage'), 'renderStorage') },
};

async function chooseItem(row) {
  if (!session.isLoggedIn || !row) return;
  const cmd = row.command;
  if (['reading', 'reqlog', 'about'].includes(cmd)) return $('#btn-' + cmd).click();
  if (cmd === 'home') return navigate('chat', { home: true });
  if (cmd === 'story' || cmd === 'pure') {
    if (currentRoute !== 'chat' || !$('#btn-new-session')) await navigate('chat', { home: true });
    return $(cmd === 'story' ? '#btn-new-session' : '#btn-pure-chat')?.click();
  }
  if (cmd && Object.hasOwn(ROUTES, cmd)) return navigate(cmd);
  if (row.area === 'chat') return navigate('chat', { sessionId: row.id, archived: row.archived });
  if (Object.hasOwn(ROUTES, row.area)) return navigate(row.area, { itemId: row.id });
}

function findItems() {
  drawer();
  if (!$('#reqlog').hidden) $('#reqlog-close').click();
  openFinder(chooseItem);
}

// ★ 默认落在「叙事会话」页：页面的价值最终体现在这里（顶栏也把它排在第一位）。
//   以前默认是角色卡页，进来先看到一堆卡片，与顶栏的顺序观感不一致。
let currentRoute = 'chat';

/**
 * ★ 每次切页都会换一个 AbortController，并把它的 signal 传给视图。
 *
 * 为什么必须这么做？
 *   #view 这个元素是**常驻**的，切页只是替换它内部的内容。
 *   如果视图把监听器挂在 #view 上（事件委托），那么这个监听器**永远不会被移除** ——
 *   访问过的每个页面都会在 #view 上留下一个监听器，越积越多。
 *
 * 这个 bug 的表现很有迷惑性：
 *   · 在世界书页点卡片，会同时触发之前"角色卡页"留下的监听器，
 *     它拿着世界书的 id 去请求 /character-cards/{id}，于是弹出一堆「角色卡不存在」
 *   · 一个按钮被 N 个监听器各开一次弹窗，要关 N 次
 *   · 多个监听器依次把按钮改成"加载中"，后一个会把前一个的 spinner 当成原文存下来，
 *     结果按钮变成空白且卡在禁用状态
 *
 * 用 AbortController 之后，切页时 signal.abort() 会一次性摘掉该页所有监听器。
 */
let routeAbort = null;

// 主菜单、会话抽屉互斥，切页和窗口放大后恢复常规布局。
function drawer(name = '') {
  document.body.dataset.drawer = name;
  $('#rail-toggle').setAttribute('aria-expanded', String(name === 'rail'));
  $('#session-toggle').setAttribute('aria-expanded', String(name === 'sessions'));
  if (name) {
    if (!$('#reqlog').hidden) $('#reqlog-close').click();
    const target = name === 'rail' ? '#nav .active' : '#shelf-close';
    $(target)?.focus({ preventScroll: true });
  }
}

function bindChrome() {
  view.addEventListener('error', ({ target }) => {
    if (target.matches?.('img.portrait')) target.remove();
  }, true);
  const hamburger = $('#rail-toggle');
  const sessions = $('#session-toggle');
  hamburger.innerHTML = icon('menu', 22);
  sessions.innerHTML = icon('list', 21);
  for (const [btn, name] of [[hamburger, 'rail'], [sessions, 'sessions']]) {
    btn.addEventListener('click', () => drawer(document.body.dataset.drawer === name ? '' : name));
  }
  $('.rail-scrim').addEventListener('click', () => drawer());
  matchMedia('(max-width: 860px)').addEventListener('change', () => drawer());
  for (const btn of $$('#nav .nav-item')) {
    btn.insertAdjacentHTML('afterbegin', icon(btn.dataset.route, 22));
  }
  for (const [key, symbol] of Object.entries({ find: 'search', reading: 'palette', reqlog: 'log', about: 'about', logout: 'logout' })) {
    const btn = $('#btn-' + key);
    const label = btn.textContent;
    btn.setAttribute('aria-label', label);
    btn.title ||= label;
    btn.innerHTML = icon(symbol, 19) + `<span>${label}</span>`;
  }
  $('#btn-reading').addEventListener('click', () => readingDialog(modal, async (host, signal) => {
    try {
      const plugin = await import('hne/plugins');
      if (signal.aborted) return;
      if (!$('#hne-plugin-theme')) plugin.applyPluginTheme();
      await plugin.bindThemes(host, signal);
    } catch {
      if (!signal.aborted) host.textContent = '插件配色暂时不可用。';
    }
  }));
  $('#btn-find').addEventListener('click', findItems);
  window.yunmeng?.onFind?.(() => { if (session.isLoggedIn) findItems(); });
  window.addEventListener('hne-open-item', e => chooseItem(e.detail));
  $('.topbar-right').addEventListener('click', () => drawer(), true);
  document.addEventListener('keydown', async e => {
    if (e.defaultPrevented || e.isComposing || $('#modal-root .modal-mask, dialog[open]') || !session.isLoggedIn) return;
    if ((e.ctrlKey || e.metaKey) && e.shiftKey && !e.altKey && e.key.toLowerCase() === 'f') {
      e.preventDefault();
      findItems();
      return;
    }
    if (e.key === 'Escape') {
      if (document.body.dataset.drawer) {
        (document.body.dataset.drawer === 'rail' ? hamburger : sessions).focus();
        drawer();
      } else if (!$('#reqlog').hidden) $('#reqlog-close').click();
      else if (document.body.classList.contains('reading-only')) $('[data-act=focus]')?.click();
    }
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k' && !e.altKey) {
      e.preventDefault();
      if (currentRoute !== 'chat') await navigate('chat');
      if (currentRoute !== 'chat' || !session.isLoggedIn) return;
      if (!$('#reqlog').hidden) $('#reqlog-close').click();
      if (document.body.classList.contains('reading-only')) $('[data-act=focus]')?.click();
      if (matchMedia('(max-width: 860px)').matches) drawer('sessions');
      $('#session-search')?.select();
    }
  });
  view.addEventListener('click', async e => {
    if (e.target.closest('[data-find-all]')) return findItems();
    const start = e.target.closest('button[data-start-card]');
    if (start) {
      start.disabled = true;
      const signal = routeAbort.signal;
      try {
        const { openCreateDialog } = await import('hne/chat');
        if (signal.aborted) return;
        await openCreateDialog(view, signal, {
          cardId: Number(start.dataset.startCard),
          onCreated: sessionId => navigate('chat', { sessionId }),
        });
      } catch (err) {
        if (!signal.aborted) toastErr(err.message || '无法打开会话');
      } finally {
        start.disabled = false;
      }
      return;
    }
    const route = e.target.closest('button[data-jump]')?.dataset.jump;
    if (route) navigate(route);
  });
  window.addEventListener('hne-close-drawer', () => drawer());
}

function showChrome(loggedIn) {
  document.getElementById('topbar').hidden = !loggedIn;
  if (!loggedIn) return;

  const user = session.user;
  $('#user-chip').textContent = user?.username || '';
  $('#user-chip').title = user ? `${user.username}（#${user.id}）` : '';
  loadReading(user?.id);

  // 顶栏的监听器也只绑一次，避免重复绑定导致一次点击触发多次
  if (showChrome.bound) return;
  showChrome.bound = true;
  bindChrome();

  $('#btn-home').addEventListener('click', () => navigate('chat', { home: true }));
  $('#nav').addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-route]');
    if (btn) navigate(btn.dataset.route);
  });
  $('#btn-logout').addEventListener('click', () => {
    auth.logout();
    toastOk('已退出登录');
    start();
  });
}

function highlightNav() {
  for (const b of $$('#nav .nav-item')) {
    const current = b.dataset.route === currentRoute;
    b.classList.toggle('active', current);
    if (current) b.setAttribute('aria-current', 'page');
    else b.removeAttribute('aria-current');
  }
  document.title = `${ROUTES[currentRoute]?.title || ''} · 云梦枢`;
}

function navigate(route, options = {}) {
  if (!ROUTES[route]) route = 'cards';

  // 先摘掉上一个页面的所有监听器，再渲染新页面
  if (routeAbort) routeAbort.abort();
  routeAbort = new AbortController();

  const signal = routeAbort.signal;
  currentRoute = route;
  document.body.dataset.page = route;
  document.body.classList.remove('reading-only');
  drawer();
  window.scrollTo(0, 0);
  highlightNav();

  mount(view, `<div class="empty" role="status">正在载入${ROUTES[route].title}…</div>`);
  return ROUTES[route]
    .render(view, { scope: 'mine', ...options, signal })
    .catch((err) => {
      if (signal.aborted) return; // 已经切走了，忽略旧页面的报错
      mount(
        view,
        `<div class="alert danger">渲染失败：${esc(err.message || String(err))}</div>`,
      );
    });
}

/* ==================================================================
   请求日志面板
   ================================================================== */
const logEntries = [];
const MAX_LOG = 80;

function initRequestLog() {
  const panel = document.getElementById('reqlog');
  const list = document.getElementById('reqlog-list');
  const countEl = document.getElementById('reqlog-count');

  /**
   * ★ 开关抽屉必须同时做两件事：
   *   1. 设置 hidden 属性（CSS 里有 [hidden]{display:none!important} 兜底）
   *   2. 给 body 加/去 log-open，让主内容区让出宽度
   *
   * 之前只做了第 1 件，而且因为 .reqlog 写了 display:flex，
   * 作者样式盖过了浏览器内置的 [hidden]{display:none}，
   * 结果「关闭」按钮点了完全没反应。这类问题只在浏览器里才看得见。
   */
  function setOpen(open) {
    panel.hidden = !open;
    document.body.classList.toggle('log-open', open);
    $('#btn-reqlog').classList.toggle('active', open);
    if (open) renderLog();
  }

  $('#btn-reqlog').addEventListener('click', () => setOpen(panel.hidden));
  $('#reqlog-close').addEventListener('click', () => setOpen(false));
  // ★ 「关于」：版本 / 存储方式 / 目录 / 开源地址 / 复制诊断信息（见 js/about.js）
  $('#btn-about').addEventListener('click', async () => {
    try {
      const { showAbout } = await import('hne/about');
      if (session.isLoggedIn && !$('#modal-root .modal-mask')) showAbout();
    } catch { toastErr('关于页面暂时不可用'); }
  });
  $('#reqlog-clear').addEventListener('click', () => {
    logEntries.length = 0;
    renderLog();
  });

  function logRow(e) {
    const st = e.status || 0;
    const cls = st >= 500 || st === 0 ? 'rl-st-5' : st >= 400 ? 'rl-st-4' : 'rl-st-2';
    return `<div class="rl" data-i="${e.index}">
      <div class="rl-line">
        <span class="rl-method">${esc(e.method)}</span>
        <span class="rl-path" title="${esc(e.url)}">${esc(e.url)}</span>
        <span class="rl-status ${cls}">${st || 'ERR'}</span>
        <span class="rl-dur">${e.durationMs}ms</span>
      </div>
      <div class="rl-body hidden" data-body="${e.index}"></div>
    </div>`;
  }

  let sequence = 0;
  function renderLog() {
    countEl.textContent = logEntries.length ? `${logEntries.length} 条` : '暂无';
    list.innerHTML = logEntries.length ? logEntries.map(logRow).join('')
      : '<div class="rl faint">还没有请求。操作后可在这里查看。</div>';
  }

  list.addEventListener('click', (e) => {
    const row = e.target.closest('.rl');
    if (!row) return;
    const i = row.dataset.i;
    const bodyEl = row.querySelector(`[data-body="${i}"]`);
    if (!bodyEl) return;

    if (bodyEl.classList.contains('hidden')) {
      const entry = logEntries.find(item => item.index === Number(i));
      if (!entry) return;
      bodyEl.innerHTML = `
        ${entry.requestId ? `<div><b>request_id</b> ${esc(entry.requestId)}</div>` : ''}
        ${entry.error ? `<div style="color:#ef6d5a"><b>网络错误</b> ${esc(entry.error)}</div>` : ''}
        ${entry.code ? `<div>结果 ${esc(entry.code)}</div>` : ''}
        <div class="mt8 faint">已隐藏请求与响应正文及查询参数。</div>`;
      bodyEl.classList.remove('hidden');
    } else {
      bodyEl.classList.add('hidden');
    }
  });

  window.addEventListener('hne-session-end', () => {
    logEntries.length = 0;
    renderLog();
    setOpen(false);
    routeAbort?.abort();
  });
  onRequestLogged((entry) => {
    const item = { ...entry, index: ++sequence };
    logEntries.unshift(item);
    if (logEntries.length > MAX_LOG) logEntries.length = MAX_LOG;
    countEl.textContent = `${logEntries.length} 条`;
    if (!panel.hidden) {
      // 保留展开行与滚动位置，新增请求只渲染一行。
      if (logEntries.length === 1) list.replaceChildren();
      list.insertAdjacentHTML('afterbegin', logRow(item));
      if (list.childElementCount > MAX_LOG) list.lastElementChild.remove();
    }
  });

  renderLog();
}

/* ==================================================================
   启动
   ================================================================== */
async function start() {
  const topbar = document.getElementById('topbar');

  if (!session.isLoggedIn) {
    topbar.hidden = true;
    document.body.dataset.page = 'auth';
    document.body.classList.remove('reading-only');
    drawer();
    currentRoute = 'chat';
    loadReading(null);
    renderAuth(view, {
      onLoggedIn: async () => {
        showChrome(true);
        // 顶栏的事件监听每次登录都要重新绑，所以先重置整个顶栏
        location.reload();
      },
    });
    return;
  }

  // 有令牌，但用户信息可能丢了（比如手动清了 localStorage 的一部分）
  if (!session.user) {
    try {
      await auth.loadMe();
    } catch {
      auth.logout();
      start();
      return;
    }
  }

  showChrome(true);
  highlightNav();
  // ★ 启用中的 CSS 主题插件在这里生效（取一次拼好的样式，注入 <style>）。
  //   不 await：主题是锦上添花，失败了不能挡住主界面（applyPluginTheme 自己吞异常）。
  if (document.documentElement.dataset.paper === 'plugin') {
    import('hne/plugins').then(mod => mod.applyPluginTheme()).catch(() => toastErr('插件配色未能载入'));
  }
  navigate(currentRoute);
}

/* 令牌过期时自动退回登录页 —— 拦截所有 401 太分散，
   这里用最直接的办法：在 api.js 抛错后由各视图提示，
   同时在全局加一个 fetch 结果的兜底检查。 */
window.addEventListener('unhandledrejection', (e) => {
  const err = e.reason;
  if (err?.status === 401) {
    auth.logout();
    toastErr('登录状态已失效，请重新登录');
    start();
  }
});

// ★ 先让诊断收集器开始监听，再启动界面 —— 否则启动期的失败（例如后端还没起来）
//   不会被记进「复制诊断信息」里，而那恰恰是最需要报出去的一类。
initDiagnostics();
initRequestLog();
start();

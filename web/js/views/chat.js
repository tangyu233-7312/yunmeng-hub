/* ============================================================
   叙事会话视图（对话界面 + SSE 流式打字机）

   ==================== 为什么不用 EventSource？====================
   浏览器原生的 EventSource 只能发 GET、**且不能自定义请求头**，
   意味着 JWT 只能塞进 URL 的查询串里。那会把登录令牌写进服务器访问日志、
   浏览器历史、以及任何中间代理的日志里，是明确的安全隐患。

   所以这里用 fetch + ReadableStream 手动解析 SSE：
     · 可以照常带 Authorization: Bearer 头
     · 可以随时 abort（"停止生成"按钮）
     · 事件格式与后端 sse_event() 严格对应
       （event: <名字>\ndata: <JSON>\n\n）

   ==================== 监听器泄漏（必读）====================
   #view 是常驻元素，切页只替换内部内容。所有挂在 root 上的委托监听器
   必须带 { signal }，否则会泄漏到其它页面（详见 app.js 里的说明）。
   ============================================================ */

import { api, session as authSession } from 'hne/api';
import { icon, tone, portrait } from 'hne/folio';
import { bindHomePins, searchOptions } from 'hne/workspace';
import { consumeStream, drafts, exportStory, detailPage, findMessages } from 'hne/chat-tools';
import { StreamTextBuffer, ReasoningBuffer } from 'hne/stream-buffer';
import {
  $,
  $$,
  buttonLoading,
  confirmDialog,
  esc,
  fmtRelative,
  formValues,
  freshViewSignal,
  looksLikeHtml,
  modal,
  mount,
  mountRich,
  mountSegmented,
  splitRichSegments,
  textField,
  toastErr,
  toastOk,
  toastWarn,
} from 'hne/ui';

const API_PREFIX = '/api/v1';
const streamBuffers = new WeakMap();
const thoughts = new WeakMap();
let navigation = 0;
let listRevision = 0;
let listRequest;
let homeController;
let pageRequest;
let listItems = [];
let reloadRevision = 0;

function stillHere(id, revision) {
  return id === state.sessionId && navigation === revision && !activeSignal?.aborted;
}

function invalidateView() {
  navigation++;
  pageRequest?.abort();
  clearTimeout(generatingTimer);
  stopStreaming();
}

window.addEventListener('hne-session-end', () => {
  invalidateView();
  listItems = [];
  state.detail = null;
  state.sessionId = null;
  state.status = 'active';
});


const state = {
  status: 'active',
  sessionId: null,
  detail: null,
  streaming: false,
  /** 最近一轮的模型用量（TokenUsage 形状），用于头部统计条的"本轮"一栏 */
  usage: null,
  /** 用户点了「稍后」之后，本次会话视图内不再弹总结横幅（刷新/切会话后重置） */
  summaryDismissed: false,
};

/** 当前导航批次的信号（切页时 abort） */
let activeSignal = null;

// 缓存跟随气泡释放。原文选择在同一会话的静默刷新期间保留。
const regexViewCache = new WeakMap();
const regexViewRawChoice = new Set();

/** 正在进行的流式请求控制器，用于「停止生成」 */
let streamController = null;

/** 协议类型 → 人话。纯聊天头部要用它把"这套 API 到底怎么被调用的"说清楚。 */
const PROTOCOL_LABEL = {
  openai_compatible: 'OpenAI 兼容协议',
  anthropic: 'Anthropic Messages 协议',
};

/* ==================================================================
   入口
   ================================================================== */
export async function renderChat(root, ctx = {}) {
  // ★ 每次调用都换一个新的监听器批次（旧的会被 abort）：
  //   `#view` 是常驻元素，反复渲染本视图会让委托监听器叠加 ——
  //   表现就是"一次点击弹出 N 个窗"（真实事故，另外两个视图也有同样的坑）。
  const fresh = freshViewSignal('chat', ctx.signal);
  activeSignal = fresh.signal;
  const signal = activeSignal;

  signal.addEventListener('abort', invalidateView, { once: true });
  if (ctx.home) {
    state.sessionId = null;
    state.detail = null;
  }
  if (ctx.sessionId || ctx.home) state.status = ctx.archived ? 'archived' : 'active';
  mount(root, shell());
  $$('#chat-status button', root).forEach(b => b.classList.toggle('active', b.dataset.status === state.status));
  bindStatic(root, signal);
  if (ctx.sessionId) {
    // 快找可指向已归档或折叠的分支。详情与侧栏互不依赖。
    await Promise.all([openSession(root, Number(ctx.sessionId), signal), refreshSessions(root, signal)]);
    return;
  }

  const startedAt = navigation;
  const known = await refreshSessions(root, signal);
  if (startedAt !== navigation || signal.aborted) return;

  // 优先打开 URL 里指定的会话（从会话列表跳转过来时用），否则沿用上次的
  const wanted = Number(state.sessionId || 0);
  if (wanted) {
    if (sessionIsGone(known, wanted)) {
      state.sessionId = null;
      state.detail = null;
      showMissingSession(root);
    } else {
      await openSession(root, wanted, signal);
    }
  }
}

/**
 * ★ "这个会话还活着吗" —— 用**已经取回来的列表**判断，而不是再发一次请求。
 *
 * 真实场景：会话在别处被删掉了（删角色卡时勾了「连同对话记录一起删除」，
 * 或在另一个标签页删的），而本页 `state.sessionId` 还指着它。
 * 以前"重进对话页 / 点刷新"都会**无条件**再请求一次那个已删的会话，
 * 浏览器控制台于是留下一条红色 404（探针每轮都报它）——
 * 用户看到的是"前端好像坏了"，而界面其实早就正确地走了"会话不存在"的分支。
 *
 * ★ 只有"列表确实能代表这个会话"时才敢下结论：列表是按当前标签页
 *   （活跃 / 已归档）过滤的。若已知这个会话属于**另一个**筛选
 *   （`state.detail.status` 与当前 tab 不一致），它本来就不该出现在列表里，
 *   这时一律返回 false，退回直接请求（老的 404 兜底仍在 `openSession` 里）。
 *   `known` 为 null（列表没取到 / 请求被 abort）时同样不下结论。
 */
function sessionIsGone(known, id) {
  if (!known || !id || state.detail?.branch?.lines?.length > 1) return false;
  const listMatchesFilter =
    !state.detail || state.detail.id !== id || state.detail.status === state.status;
  return listMatchesFilter && !known.has(id);
}

function welcome(root, recent) {
  const main = $('#chat-main', root);
  if (!main || state.sessionId) return;
  const resume = recent && state.status === 'active';
  main.innerHTML = `
    <div class="story-home">
      <div class="story-cover" aria-hidden="true"></div>
      <div class="story-summary">
        <div class="rubric">
          <svg viewBox="0 0 64 16" width="64" height="16" fill="none" stroke="currentColor" aria-hidden="true">
            <path d="M1 8h27m13 0h22M34 2l3 6-3 6-3-6Z"/><circle cx="3" cy="8" r="2"/>
          </svg>
          ${resume ? (recent.game_enabled ? '最近的旅程' : '最近阅读') : '叙事会话'}
        </div>
        <h2>${resume ? esc(recent.title) : '从这里，进入故事'}</h2>
        ${resume ? `<div class="story-byline">${esc(recent.character_card?.name || '纯聊天')}<i></i>${recent.round_count ?? 0} 轮</div>` : ''}
        <p class="${resume ? 'last-preview' : ''}">${resume ? esc(recent.game_enabled ? '旅途进度已保留。' : recent.last_message_preview || '从上次停下的地方继续。') : '挑选一个角色，写下你的第一句对白。'}</p>
        <div class="story-foot">
          <button class="btn" data-act="${resume ? 'resume' : 'new-story'}" data-id="${resume ? recent.id : ''}">
            ${resume ? (recent.game_enabled ? '继续游戏' : '继续阅读') : '新建会话'}${icon('arrow', 19)}
          </button>
          ${resume ? '' : `<button class="btn sec" data-act="new-pure">纯聊天</button>`}
          <button class="btn sec" data-find-all>${icon('search')}全局查找</button>
        </div>
      </div>
      <div class="home-pins"></div>
      <div class="shortcuts">
        <button data-jump="cards">${icon('cards', 21)}角色卡</button>
        <button data-jump="books">${icon('books', 21)}世界书</button>
        <button data-jump="providers">${icon('providers', 21)}模型配置</button>
      </div>
    </div>`;
  homeController?.abort();
  homeController = new AbortController();
  bindHomePins($('.home-pins', main), AbortSignal.any([homeController.signal, activeSignal]));
}

function shell() {
  return `
  <div class="chat-layout" id="chat-layout">
    <aside class="chat-side panel" id="chat-side" aria-label="会话列表">
      <div class="shelf-title">
        <h1>叙事会话</h1>
        <button class="btn link mobile-close" id="shelf-close" aria-label="收起会话列表">${icon('cross', 21)}</button>
      </div>
      <div class="shelf-create">
        <button class="btn" id="btn-new-session">${icon('plus')}新建会话</button>
        <button class="btn sec" id="btn-pure-chat" title="不使用角色卡，直接和模型聊天">${icon('chat',16)}纯聊天</button>
      </div>
      <label class="shelf-search">${icon('search')}<input type="search" id="session-search" maxlength="100" placeholder="搜索会话标题" aria-label="搜索会话标题" /><kbd>Ctrl K</kbd></label>
      <div class="segmented" id="chat-status">
        <button data-status="active" class="active">进行中</button>
        <button data-status="archived">已归档</button>
      </div>
      <div id="session-list" class="session-list">
        <div class="empty" style="padding:20px"><div class="big">⏳</div><div>加载中…</div></div>
      </div>

      <!-- ★ 显示选项：立绘舞台的**默认开关**。
           为什么放在侧边栏：以前只有顶栏那个「🎭 舞台」按钮，看着像个临时开关，
           想"以后都别给我显示立绘"的人找不到入口。这里的语义是：
             这个会话单独设过 → 用你设的；没设过 → 用这里的默认值。
           只影响看的方式（不落库、不发请求）。整块在"这张卡没有 VN 舞台"时隐藏。 -->
      <div class="side-util" id="side-vn" hidden>
        <div class="side-util-label">显示选项</div>
        <div class="side-util-row">
          <span>立绘舞台</span>
          <label class="switch" title="默认是否显示立绘/背景舞台；单个会话里用顶栏的 🎭 舞台 按钮临时覆盖">
            <input type="checkbox" id="vn-stage-default" checked />
            <span class="track"></span>
            <span class="thumb"></span>
          </label>
        </div>
        <div class="side-util-row">
          <span>🖼 沉浸模式</span>
          <label class="switch" title="把舞台铺满整个对话区、暂时藏起消息列表（历史消息用顶栏的「沉浸中」按钮切回来）">
            <input type="checkbox" id="vn-immersive" />
            <span class="track"></span>
            <span class="thumb"></span>
          </label>
        </div>
        <div class="side-util-hint" id="side-vn-hint">默认显示立绘与背景。</div>
      </div>

      <!-- ★ 内置状态栏开关**单独一块**，不并进上面的 #side-vn：
           #side-vn 在没开 VN 舞台的卡上会整块 hidden，而状态栏是**每张卡都可能有**的
           （只要卡里定义了 state_schema），并进去的话这类卡就再也关不掉状态栏了。
           语义与立绘开关一致：本会话单独设过 → 用你设的；没设过 → 用这里的默认。 -->
      <div class="side-util" id="side-state" hidden>
        <div class="side-util-label">界面</div>
        <div class="side-util-row">
          <span>内置状态栏</span>
          <label class="switch" title="系统自带的「状态栏」卡片（剧情/场景/好感等）。关掉只影响显示，卡里自己的 HTML 状态栏照常渲染">
            <input type="checkbox" id="state-bar-default" checked />
            <span class="track"></span>
            <span class="thumb"></span>
          </label>
        </div>
        <div class="side-util-hint" id="side-state-hint">默认显示系统状态栏；单条上也能随时「收起」。</div>
      </div>
    </aside>

    <section class="chat-main panel" id="chat-main">
      <div class="empty" data-start>正在打开书架…</div>
    </section>

    <!--
      ★ 拖动调节大小（用户明确要求："考虑放大或者像窗口一样让用户自己决定大小"）。
        用窗口右下角那种"两个方向一起拖"的手柄：
          左右拖 → 改左侧会话列表宽度
          上下拖 → 改整个对话区高度
        尺寸存在 localStorage 里，下次进来还是你调好的样子。
        纯 CSS 的 resize 做不到"同时改宽和高"，所以这里用 JS 自己实现。
    -->
    <div class="chat-resize" id="chat-resize" role="separator"
         title="拖动调整大小：左右改会话列表宽度，上下改对话区高度"
         aria-label="拖动调整对话区大小"></div>
  </div>`;
}

/* ==================================================================
   静态事件绑定（只要带 { signal }，切页时自动摘掉）
   ================================================================== */
function bindStatic(root, signal) {
  $('#btn-new-session', root).addEventListener('click', () => openCreateDialog(root, signal));
  $('#btn-pure-chat', root).addEventListener('click', () => openPureChatDialog(root, signal));

  /* ---------------- 拖动调节对话区大小 ---------------- */
  initChatResize(root, signal);

  /* ---------------- 侧边栏：立绘舞台的默认开关 ----------------
     ★ 这个开关写的是**全局默认**（以后新开的会话用它），但生效值另有优先级：
       当前会话单独设过（顶栏「🎭 舞台」点过）就以那个为准。
       2026-10-13 用户反馈"图中按钮失效了，点不了" —— 真因就是**只写了默认值**：
       点这一下时渲染读到的还是那个按会话存的键，于是开关立刻弹回原位、
       舞台纹丝不动。
     ★ 修法：点这个开关时**顺带清掉本会话的单独设置**（正是提示里承诺的
       "跟回默认"），所以这一次点击一定看得见效果；"默认"本身的作用一点没少。
       刻意选"清掉"而不是"同时写两份"：后者会让"这个会话我单独调过"这个状态
       在用户以为自己在改默认时被悄悄改掉，下次就说不清到底哪个在生效。
     ★ 反方向（顶栏 🎭 舞台）**只写本会话**：它是临时覆盖，与全局默认互不干扰。 */
  $('#vn-stage-default', root)?.addEventListener(
    'change',
    (e) => {
      setVnStageDefault(Boolean(e.target.checked));
      const detail = state.detail;
      if (detail) {
        // ★ 见下方 clearVnStage 的注释：不清掉本会话的单独设置，
        //   这一下点下去会立刻弹回原位（用户看到的就是"按钮失效"）。
        clearVnStage(detail);
        renderChatPanel(root, detail);
      }
    },
    { signal },
  );

  // 沉浸模式是**按会话**的（不像上面那个是全局默认），直接写这个会话的键
  $('#vn-immersive', root)?.addEventListener(
    'change',
    (e) => {
      const detail = state.detail;
      if (!detail?.vn) return;
      setVnImmersive(detail, Boolean(e.target.checked));
      renderChatPanel(root, detail);
    },
    { signal },
  );

  /* ---------------- 侧边栏：系统状态栏的默认开关 ----------------
     ★ 与上面的立绘开关**同一套语义**（2026-10-13 那个坑原样适用）：
       写全局默认 → 顺带清掉本会话的单独设置 → 再重渲染。
       只写默认不清单会话，开关会立刻弹回原位（看起来像"点了没反应"）。
     ★ 刻意**不** abort 当前 view signal：这里只需切一小块 DOM，
       交给用户的还是原来那次渲染 — 重走 renderChatPanel 会打断滚动位置。
       （toggleStateBar 已经在做 DOM 替换，这里复用它。） */
  $('#state-bar-default', root)?.addEventListener(
    'change',
    (e) => {
      const want = Boolean(e.target.checked);
      setStateBarDefault(want);
      const detail = state.detail;
      if (!detail) {
        // 没开会话时只改默认值就够了（此刻没有可画的 DOM）。
        refreshSideStateBar(root, detail);
        return;
      }
      // ★ 必须**先清掉本会话的单独设置**再画，否则 stateBarOn 读到的还是旧值；
      // ★ 然后调 setStateBarOpen（按显式目标值画），**不能**调 toggleStateBar：
      //   后者是"翻转当前生效值"，此刻偏好已是新值，再翻就翻了回去 —
      //   实测症状：关掉开关状态栏不动、再打开反而收起了。
      clearStateBar(detail);
      setStateBarOpen(root, detail, want, { asDefault: true });
    },
    { signal },
  );

  $('#chat-status', root).addEventListener(
    'click',
    (e) => {
      const btn = e.target.closest('button[data-status]');
      if (!btn) return;
      state.status = btn.dataset.status;
      $$('#chat-status button', root).forEach((b) =>
        b.classList.toggle('active', b.dataset.status === state.status),
      );
      refreshSessions(root, signal);
    },
    { signal },
  );

  let searchTimer;
  $('#session-search', root).addEventListener('input', () => {
    clearTimeout(searchTimer);
    listRequest?.abort();
    listRevision++;
    searchTimer = setTimeout(() => refreshSessions(root, signal), 180);
  }, { signal });
  signal.addEventListener('abort', () => clearTimeout(searchTimer), { once: true });

  const closeDrawer = () => window.dispatchEvent(new Event('hne-close-drawer'));
  $('#shelf-close', root).addEventListener('click', closeDrawer, { signal });
  const closeActions = () => {
    const opened = $('.si-more[aria-expanded=true]', root);
    if (opened) {
      opened.setAttribute('aria-expanded', 'false');
      opened.nextElementSibling.hidden = true;
    }
  };
  document.addEventListener('click', e => {
    if (!e.target.closest('.si-more')) closeActions();
  }, { signal });
  document.addEventListener('keydown', e => {
    if (e.defaultPrevented || e.isComposing || $('#modal-root .modal-mask')) return;
    if (e.key === 'Escape') {
      const open = $('.si-more[aria-expanded=true]', root);
      if (open) { e.preventDefault(); closeActions(); open.focus(); }
      else if ($('#session-search', root) === e.target && e.target.value) {
        e.preventDefault();
        e.target.value = '';
        clearTimeout(searchTimer);
        refreshSessions(root, signal);
      }
    }
  }, { capture: true, signal });

  // ---------------- 会话列表的委托监听器 ----------------
  $('#session-list', root).addEventListener(
    'click',
    async (e) => {
      if (e.target.closest('[data-more-sessions]')) return refreshSessions(root, signal, true);
      const item = e.target.closest('.session-item');
      if (!item) return;
      const id = Number(item.dataset.id);
      if (!id) return;

      const more = e.target.closest('.si-more');
      if (more) {
        const show = more.getAttribute('aria-expanded') !== 'true';
        closeActions();
        if (show) {
          more.nextElementSibling.hidden = false;
          more.setAttribute('aria-expanded', 'true');
          item.scrollIntoView({ block: 'nearest' });
        }
        return;
      }
      if (e.target.closest('[data-act="rename"]')) return renameSession(root, id, signal);
      if (e.target.closest('[data-act="archive"]')) return toggleArchive(root, id, signal);
      if (e.target.closest('[data-act="delete"]')) return deleteSession(root, id, signal);

      closeDrawer();
      await openSession(root, id, signal);
    },
    { signal },
  );

  // HTML 卡片与本地规则游戏共用同一个原生草稿入口，不代理发送。
  $('#chat-main', root).addEventListener('hne-draft', (ev) => {
    suggest(root, ev.detail);
  }, { signal });

  // ---------------- 消息区的委托监听器 ----------------
  $('#chat-main', root).addEventListener(
    'click',
    async (e) => {
      const btn = e.target.closest('button[data-act]');
      if (!btn) return;
      const act = btn.dataset.act;

      if (act === 'resume') {
        if(listItems.find(item=>item.id===Number(btn.dataset.id))?.game_enabled){
          try { sessionStorage.removeItem('hne.game.read.'+btn.dataset.id); } catch {}
        }
        return openSession(root, Number(btn.dataset.id), signal);
      }
      if (act === 'new-pure') return $('#btn-pure-chat', root).click();
      if (act === 'new-story') return $('#btn-new-session', root).click();
      if (act === 'reading') return $('#btn-reading').click();
      if (act === 'focus') {
        document.body.classList.toggle('reading-only');
        btn.setAttribute('aria-pressed', String(document.body.classList.contains('reading-only')));
        return;
      }
      if (act === 'earlier') return loadEarlier(root, btn);
      if (act === 'find') return findMessages(state.detail, signal);
      if (act === 'export-story') return exportDialog(signal);
      if (act === 'connect') return connectModel(root, signal);
      if (act === 'send') return sendMessage(root, signal);
      if (act === 'stop') return streamController?.abort();
      if (act === 'refresh') {
        const revision = navigation;
        // ★ 刷新按钮面对的是"内存里记着的会话 id"，它可能已经被删掉了。
        //   先用列表确认再请求 —— 否则会白打一次注定 404 的请求（控制台留红字）。
        const known = await refreshSessions(root, signal);
        if (revision !== navigation || signal.aborted) return;
        if (sessionIsGone(known, state.sessionId)) {
          state.sessionId = null;
          state.detail = null;
          showMissingSession(root);
          return;
        }
        return openSession(root, state.sessionId, signal);
      }
      // ★ 记忆总结横幅（用户要求：到点只提醒，总结与否由他自己决定、不强制花 token）
      if (act === 'summary-run') return runMemorySummary(root);
      if (act === 'summary-later') {
        state.summaryDismissed = true;
        const bar = $('#summary-banner', root);
        if (bar) bar.remove();
        return;
      }
      if (act === 'summary-mute') return muteMemoryReminder(root);
      if (act === 'prompt') return showPromptDialog();
      if (act === 'memories') return openMemoryDialog(root, signal);
      if (act === 'translate') return openTranslateDialog(root, signal);
      if (act === 'toggle-translation') return toggleTranslation(btn);
      if (act === 'translate-msg') return translateOneMessage(root, btn);
      // ★ 预设美化（酒馆正则的显示层）：按需向后端要这条消息渲染后的样子。
      //   实测单条美化能到 74 KB（预设内联 CSS），所以**不能**随消息列表一起发，
      //   只能点一次算一次。算出来的 HTML 只在 iframe 沙箱里画，不落库。
      if (act === 'regex-view') return showRegexView(root, btn);
      // ★ VN 舞台开关：只改"看的方式"，不落库（所以是本地开关，不发请求）。
      //   切换后重画面板即可 —— 舞台数据（该显示哪张立绘）是后端算好的。
      if (act === 'vn-stage') {
        const detail = state.detail;
        if (!detail?.vn) return;
        setVnStage(detail, !vnStageOn(detail));
        renderChatPanel(root, detail);
        return;
      }
      // ★ VN 沉浸模式：把舞台铺满对话区、藏掉消息列表（纯 CSS 切换）
      if (act === 'vn-immersive') {
        const detail = state.detail;
        if (!detail?.vn) return;
        setVnImmersive(detail, !vnImmersive(detail));
        renderChatPanel(root, detail);
        return;
      }
      if (act === 'settings') return openSettingsDialog(root, signal);
      // ---------------- 对话分支（平行世界） ----------------
      // ★ 分支功能**没有开关**（用户 2026-10-13 拍板去掉）：
      //   入口就是每条角色回复下面那个「🌿 分支」；防误点靠它后面的确认弹窗。
      if (act === 'branch-switch') {
        return switchBranch(root, signal, Number(btn.dataset.sid));
      }
      if (act === 'branch-rename') {
        return renameBranch(root, signal, btn.dataset.label || '');
      }
      if (act === 'fork-msg') return forkFromMessage(root, signal, msgOf(btn));
      if (act === 'continue-reply') return continuePendingReply(root, signal);
      if (act === 'toggle-reason') return toggleReasoning(btn);
      if (act === 'branch-delete') return deleteBranchLine(root, signal);
      if (act === 'remember-story') {
        const msg = msgOf(btn);
        const id = state.sessionId;
        if (!msg || !await confirmDialog({
          title: '补记这一轮的往事',
          message: '将这条回复和前一条玩家发言交给当前会话模型整理一次，可能收费。结果写入当前进度。后来的变化仍需核对，已记录的回合会跳过。',
          confirmText: '整理这一轮',
        })) return;
        if (id !== state.sessionId) return;
        btn.disabled = true;
        try {
          const result = await api.post(`/narrative/sessions/${id}/story-memory/from-message/${msg.id}`);
          if (result.saved) {
            toastOk(`已补记 ${result.saved} 条，打开「记忆」查看原话`);
            if (state.sessionId === id) await silentReload(root);
          } else toastWarn(result.notes[0] || '这一轮没有新的重要往事');
        } catch (err) {
          toastErr(err.toDisplay?.() || err.message);
        } finally {
          btn.disabled = false;
        }
        return;
      }
      if (act === 'regen') return regenerateMessage(root, signal, msgOf(btn));
      if (act === 'edit-state') return openStateEditor(root);
      if (act === 'toggle-state') {
        // 就地切换详情，重绘整个视图会中止当前请求。
        const bar = root.querySelector('#state-bar');
        const detail = bar?.querySelector('.state-bar-detail');
        if (detail) {
          detail.classList.toggle('hidden');
          bar.classList.toggle('expanded');
        }
        return;
      }
      if (act === 'toggle-state-bar') {
        toggleStateBar(root, btn);
        return;
      }
      if (act === 'show-card-state' || act === 'hide-card-state') {
        // ★ 只翻「谁占主位」，不动数据：
        //   作者优先时系统那条**本来就在**（细条），所以重画那一块就够了。
        //   「展开」= 这次按作者优先（清掉"你对系统那份单独做过的选择"）；
        //   「收起」= 这次按系统优先（给系统那条写一条"显示"的会话偏好）。
        //   作者面板的显隐由同一个优先级决定（系统优先时它自动降为细条），
        //   所以不存在"收起两次变成两条都没了"的情况，这里只翻一个值就够。
        if (act === 'show-card-state') {
          clearStateBar(state.detail);
          return redrawStateArea(root);
        }
        setStateBarOn(state.detail, true);
        return redrawStateArea(root);
      }
      if (act === 'copy-msg') return copyMessage(btn);
      if (act === 'edit-msg') return openEditDialog(root, signal, msgOf(btn));
      if (act === 'retract-msg') return retractMessage(root, signal, msgOf(btn));
      if (act === 'scroll-bottom') {
        const box = $('#messages', root);
        if (box) box.scrollTop = box.scrollHeight;
      }
    },
    { signal },
  );

  // 输入框：Enter 发送，Shift+Enter 换行（与聊天软件的习惯一致）
  $('#chat-main', root).addEventListener(
    'keydown',
    (e) => {
      if (e.target.id !== 'composer-input') return;
      if (!e.isComposing && e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        sendMessage(root, signal);
      }
    },
    { signal },
  );

  // 输入时让发送按钮跟着启用/禁用，避免用户点了没反应还以为坏了
  $('#chat-main', root).addEventListener(
    'input',
    (e) => {
      if (e.target.id !== 'composer-input') return;
      sizeComposer(e.target);
      const undo = $('.rp-undo', root);
      if (undo) undo.hidden = selectedDrafts.get(e.target)?.after !== e.target.value;
      drafts.write(e.target.dataset.draftKey, e.target.value);
      const btn = $('#btn-send', root);
      if (btn) btn.disabled = state.streaming || (btn.dataset.act === 'send' && !e.target.value.trim());
    },
    { signal },
  );

  // 用户往上翻看历史时，给一个「回到最新」的浮动按钮：
  // 长会话里流式输出会把新内容顶到下面，没有它就得手动滚很久
  $('#chat-main', root).addEventListener(
    'scroll',
    (e) => {
      if (e.target.id !== 'messages') return;
      const btn = $('.scroll-bottom', root);
      if (!btn) return;
      const box = e.target;
      const away = box.scrollHeight - box.scrollTop - box.clientHeight > 160;
      btn.classList.toggle('hidden', !away);
    },
    { capture: true, signal },
  );
}

/* ==================================================================
   ★ 拖动调节对话区大小
   ================================================================== */
const CHAT_SIZE_KEY = 'hne_chat_size';
//: 会话列表宽度的可调范围。下限保证会话标题还能看，上限避免把对话区挤没
const SIDE_W_MIN = 220;
const SIDE_W_MAX = 560;
//: 对话区高度的可调范围
const SIDE_H_MIN = 320;
//: 拖到窗口底部时留的一点余量（看着不顶死）；真正的高度上限按**实测**算，
//: 不再用固定的 innerHeight - 150（那样在小窗口里拖到底也还是拖不动）
const SIDE_H_BOTTOM_GAP = 0;
// 默认铺满阅读区。仍允许通过手柄向上收起并记忆用户自定的高度。
const SIDE_H_DEFAULT_RATIO = 1;

/**
 * 对话区顶部到窗口底部的**实测**可用高度。
 *
 * ★ 为什么必须实测：布局上方的顶栏 + 页头高度会随主题、缩放、窄屏换行而变，
 *   以前写死 `calc(100vh - 220px)` 只是一个估计值 —— 估多了会留白，
 *   估少了输入框被挤出屏幕，而拖动手柄的上限又是另一套算法（innerHeight - 150），
 *   两者对不上时用户就会觉得"往下拖没反应"。
 */
function chatAvailableHeight(layout) {
  const top = layout.getBoundingClientRect().top;
  return Math.max(SIDE_H_MIN, Math.round(window.innerHeight - top - SIDE_H_BOTTOM_GAP));
}

/** 默认高度：实测可用高度的 90%（留出"往下拖"的余量，见 SIDE_H_DEFAULT_RATIO），
 *  且永远不超过可用高度、不低于 SIDE_H_MIN 与可用高度中较小者。
 *  （小窗口里可用高度可能还不到 320px，这时不能死守 320 —— 那会硬逼出滚动条。） */
function chatDefaultHeight(layout) {
  const avail = chatAvailableHeight(layout);
  return Math.max(Math.min(SIDE_H_MIN, avail), Math.round(avail * SIDE_H_DEFAULT_RATIO));
}

/** 把两侧尺寸写到 CSS 变量上（布局全靠 CSS，JS 只负责给值） */
function applyChatSize(root, w, h) {
  const layout = $('#chat-layout', root);
  if (!layout) return;
  layout.style.setProperty('--chat-side-w', `${w}px`);
  // h === null 表示"没调过高度" → 用实测默认高度。
  // ★ 两种情况都写同一个变量、都带 px 单位（不再用 data-height 另开一条 CSS 规则：
  //   那条规则里的 calc(var(--chat-h) * 1px) 会被浏览器判为无效值整条丢掉，
  //   于是布局被内容撑到 1500px+、手柄被顶出视口 —— 用户就说"拖不动"）。
  const height = h === null ? chatDefaultHeight(layout) : Math.round(h);
  layout.style.setProperty('--chat-h', `${height}px`);
  if (h === null) delete layout.dataset.height;
  else layout.dataset.height = '1';
  // 高度变了会影响"消息区还能滚多少"和舞台的可用空间，广播一次让视图自己重算。
  // （以前只在拖动结束时发一次，导致拖动过程中舞台/滚动位置不跟着更新）
  window.dispatchEvent(new CustomEvent('hne:chat-resized', { detail: { width: w, height } }));
}

function initChatResize(root, signal) {
  const layout = $('#chat-layout', root);
  const handle = $('#chat-resize', root);
  if (!layout || !handle) return;

  // ★ 手柄是 position:fixed（窄屏/页面很长时 absolute 会被顶到视口外，抓不到），
  //   但要**贴住对话区的右下角**，而不是死钉在视口右下角：
  //   布局变小之后，钉在视口底部的手柄会离布局很远，用户根本不知道自己在拖什么，
  //   而且拖动时手柄自己会"缩"，手感完全错乱。
  //   所以：算出布局右下角，再夹进视口内（保证任何时候都够得着）。
  const positionChatResize = () => {
    const r = layout.getBoundingClientRect();
    const size = handle.offsetWidth || 26;
    const margin = 8;
    const right = Math.max(margin, Math.min(window.innerWidth - r.right + margin, window.innerWidth - size - margin));
    // 布局底边在视口内 → 贴布局；超出视口 → 夹到视口底部上方
    const bottom = r.bottom <= window.innerHeight
      ? Math.max(margin, window.innerHeight - r.bottom + margin)
      : margin + 6;
    handle.style.right = `${Math.round(right)}px`;
    handle.style.bottom = `${Math.round(bottom)}px`;
  };
  positionChatResize();
  window.addEventListener('scroll', positionChatResize, { passive: true, signal });
  window.addEventListener('resize', positionChatResize, { signal });
  // applyChatSize 每次改尺寸都会广播这个事件（拖动过程中也会）
  window.addEventListener('hne:chat-resized', positionChatResize, { signal });

  const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), hi);
  // 拖动上限 = 实测可用高度（= 窗口底部再留 28px），不是写死的 innerHeight - 150
  const maxHeight = () => chatAvailableHeight(layout);
  // 拖动下限 = min(320, 可用高度)：小窗口里 320 会比可用空间还大，
  // 用它当下限会硬逼出滚动条；取小值之后"能拖到的范围"永远在视口之内。
  const minHeight = () => Math.min(SIDE_H_MIN, maxHeight());

  function chatSizeOnDrag(start, ev) {
    return {
      w: clamp(Math.round(start.w + (ev.clientX - start.x)), SIDE_W_MIN, SIDE_W_MAX),
      h: clamp(Math.round(start.h + (ev.clientY - start.y)), minHeight(), maxHeight()),
    };
  }

  // 恢复上次调好的尺寸（存 localStorage，刷新后仍然是你调的样子）
  let saved = null;
  try {
    saved = JSON.parse(localStorage.getItem(CHAT_SIZE_KEY) || 'null');
  } catch {
    saved = null;
  }
  if (saved && Number.isFinite(saved.w)) {
    // 存过的高度也要夹进**当前**视口的可选范围（换台显示器/改缩放之后旧值可能不合适）
    const restored = Number.isFinite(saved.h) ? clamp(saved.h, minHeight(), maxHeight()) : null;
    applyChatSize(root, clamp(saved.w, SIDE_W_MIN, SIDE_W_MAX), restored);
  }

  const save = (w, h) => {
    try {
      localStorage.setItem(CHAT_SIZE_KEY, JSON.stringify({ w, h }));
    } catch {
      /* 隐私模式下写不进去，忽略即可，不影响本次拖动 */
    }
  };

  // ★ 拖动状态必须记在函数外：指针移出窗口时 `pointerup` 可能永远收不到
  //   （在 iframe 上方松开、切到别的窗口、浏览器吞掉释放事件），
  //   旧的写法会把"正在拖动"这件事卡住 —— 用户看到的就是"拖着拖着就拖不动了"。
  let dragging = false;

  // 拖动：pointerdown 之后把监听器挂到 window 上（见下面的说明），
  // 这样指针跑到哪儿都还在算，不依赖 setPointerCapture 是否成功。
  handle.addEventListener(
    'pointerdown',
    (e) => {
      e.preventDefault();
      if (dragging) return;
      dragging = true;
      const startW = layout.querySelector('.chat-side')?.getBoundingClientRect().width ?? 300;
      const startH = layout.getBoundingClientRect().height;
      const start = { w: startW, h: startH, x: e.clientX, y: e.clientY };
      layout.dataset.resizing = '1';

      // ★ 监听器挂在 **window** 上，不是手柄自己身上。
      //   以前挂手柄 + setPointerCapture 兜底：捕获一旦失败（合成事件、
      //   某些浏览器/输入设备组合），鼠标一移出那个 26px 的小方块就再也收不到
      //   pointermove —— 表现就是"拖一点点就停住，像是只能左右动"。
      //   挂 window 之后，指针移到哪儿都还在算（拖到空白处也算），不依赖捕获是否成功。
      const onMove = (ev) => {
        if (!dragging) return;
        ev.preventDefault();
        const { w, h } = chatSizeOnDrag(start, ev);
        applyChatSize(root, w, h);
      };
      const onUp = () => {
        if (!dragging) return;
        dragging = false;
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        window.removeEventListener('pointercancel', onUp);
        window.removeEventListener('blur', onUp);
        delete layout.dataset.resizing;
        const rect = layout.getBoundingClientRect();
        const w = layout.querySelector('.chat-side')?.getBoundingClientRect().width ?? 300;
        save(Math.round(w), Math.round(rect.height));
        // 高度变了会影响"消息区还能滚多少"，让视图里的滚动逻辑重新判断一次
        window.dispatchEvent(new Event('resize'));
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
      window.addEventListener('pointercancel', onUp);
      // 窗口失焦（alt+tab / 切到别的应用）也算结束，否则会一直卡在"拖动中"
      window.addEventListener('blur', onUp);
    },
    { signal },
  );

  // 双击手柄 = 恢复默认大小（用户调歪了之后有个"一键回去"的出口）
  handle.addEventListener(
    'dblclick',
    () => {
      layout.style.removeProperty('--chat-side-w');
      layout.style.removeProperty('--chat-h');
      delete layout.dataset.height;
      try {
        localStorage.removeItem(CHAT_SIZE_KEY);
      } catch {
        /* 同上 */
      }
      window.dispatchEvent(new Event('resize'));
    },
    { signal },
  );

  // 窗口尺寸变化时：用户调过的夹回可视范围；没调过的（跟随默认高）重新实测铺满。
  window.addEventListener(
    'resize',
    () => {
      // 抽屉收起或窗口很窄时，实际宽度不是用户拖动设定的宽度。
      const w = parseFloat(layout.style.getPropertyValue('--chat-side-w')) || 312;
      if (!layout.dataset.height) {
        // 默认高度必须跟着窗口走，否则拉大窗口后底下会空一大条
        applyChatSize(root, w, null);
        return;
      }
      // ★ 这里必须用 minHeight()，不能再用 SIDE_H_MIN：
      //   onUp 会派发一个 resize 事件来刷新消息区，如果这条夹取还按 320 算，
      //   用户刚拖好的高度会被**立刻夹回 320** —— 表现就是"一松手就弹回原来的样子"。
      // ★ 这里必须用 parseFloat，不能用 Number()：
      //   CSS 变量读出来是带单位的字符串 "447px"，而 `Number("447px")` 是 **NaN**，
      //   再 `|| 0` 就变成 0，夹一下就成了 320 —— 表现就是"一松手立刻弹回最小高度"。
      //   （实测踩过：rawH 明明是 387px，最终却写回 320px。）
      const raw = parseFloat(layout.style.getPropertyValue('--chat-h'));
      const h = clamp(Number.isFinite(raw) && raw > 0 ? raw : chatDefaultHeight(layout), minHeight(), maxHeight());
      applyChatSize(root, clamp(Math.round(w), SIDE_W_MIN, SIDE_W_MAX), h);
    },
    { signal },
  );
}

/* ==================================================================
   会话列表
   ================================================================== */
async function refreshSessions(root, signal = activeSignal, append = false) {
  const box = $('#session-list', root);
  if (!box || signal?.aborted) return null;
  const rev = ++listRevision;
  listRequest?.abort();
  listRequest = new AbortController();
  const request = signal ? AbortSignal.any([signal, listRequest.signal]) : listRequest.signal;
  const q = $('#session-search', root)?.value.trim() || '';
  let page;
  try {
    page = await api.get('/narrative/sessions', {
      status: state.status, q, limit: 50, offset: append ? listItems.length : 0,
    }, { signal: request });
  } catch (err) {
    if (signal?.aborted || rev !== listRevision) return null;
    if (append) toastErr(err.toDisplay());
    else box.innerHTML = `<div class="alert danger" style="margin:10px">${esc(err.toDisplay())}</div>`;
    return null;
  }
  if (signal?.aborted || rev !== listRevision) return null;
  const seen = append ? new Set(listItems.map(item => item.id)) : null;
  const added = seen ? page.items.filter(item => !seen.has(item.id)) : page.items;
  if (append) listItems.push(...added);
  else listItems = added;
  if (!append && !q && !state.sessionId) welcome(root, listItems[0]);
  if (!listItems.length && q) {
    box.innerHTML = '<div class="empty">没有匹配的会话</div>';
    return null;
  }
  if (!listItems.length) {
    box.innerHTML = `<div class="empty" style="padding:26px">
      ${icon('books', 25)}
      <div class="small">${state.status === 'archived' ? '没有已归档的会话' : '还没有会话'}</div>
    </div>`;
    return new Set();
  }

  const markup = added
    .map(
      (s) => `
      <div class="session-item ${s.id === state.sessionId ? 'active' : ''}" data-id="${s.id}" data-tone="${tone(s.character_card?.name || s.title)}">
        <button type="button" class="si-open" aria-label="打开会话 ${esc(s.title)}"></button>
        <div class="si-top">
          <span class="si-avatar">${portrait(s.character_card, esc)}</span>
          <span class="si-title" title="${esc(s.title)}">${esc(s.title)}</span>
        </div>
        <div class="si-preview">${
          s.game_enabled && !s.round_count ? '游戏存档 · '+esc(s.character_card?.name || s.title) : s.last_message_preview
            ? `${s.last_message_role === 'user' ? '我：' : ''}${esc(s.last_message_preview)}`
            : '<span class="faint">（还没有消息）</span>'
        }</div>
        <div class="si-meta">
          <!-- ★ 显示**轮次**而不是消息条数（用户 2026-10-13 要求：一问一答算一轮）。
               条数对用户没有意义，"聊了几轮"才是他心里的进度。 -->
          <span>${s.game_enabled && !s.model_name ? '本地可玩' : (s.round_count ?? 0)+' 轮'}</span>
          ${
            // ★ 只显示**有几条世界线**，不显示「主线 / 平行线」（用户 2026-10-13 的要求：
            //   "别让用户还要注意是主线还是平行"）。切换与删除都在会话上方的切换器里。
            (s.branch_line_count ?? 1) > 1
              ? `<span>·</span><span title="这条故事有 ${s.branch_line_count} 条世界线；用会话上方的「世界线」切换器来回切，删除也在那一行">🌿 ${s.branch_line_count} 条世界线</span>`
              : ''
          }
          <span>·</span>
          <span>${esc(s.model_name || '未配置模型')}</span>
          <span class="spacer"></span>
          <span class="faint">${esc(fmtRelative(s.last_active_at || s.created_at, !!s.last_active_at))}</span>
        </div>
        ${s.warnings?.length ? `<div class="si-warn" title="${esc(s.warnings.join('；'))}">⚠ ${esc(s.warnings[0])}</div>` : ''}
        <button class="si-more" data-act="more" aria-expanded="false" aria-label="管理会话 ${esc(s.title)}" title="会话操作">${icon('more', 19)}</button>
        <div class="si-actions" hidden>
          <button class="btn link small" data-act="rename">${icon("edit",14)}改名</button>
          <button class="btn link small" data-act="archive">${icon("archive",14)}${s.status === 'archived' ? '恢复' : '归档'}</button>
          <button class="btn link small danger-link" data-act="delete">${icon("remove",14)}删除</button>
        </div>
      </div>`,
    )
    .join('');
  if (append) {
    box.querySelector('[data-more-sessions]')?.remove();
    box.insertAdjacentHTML('beforeend', markup);
  } else box.innerHTML = markup;
  if (listItems.length < page.total && added.length) {
    box.insertAdjacentHTML('beforeend', `<button class="btn sec sm" data-more-sessions>加载更多（${listItems.length} / ${page.total}）</button>`);
  }
  // 分页、标题过滤和分支折叠都可能导致会话不在当前列表。
  return q || listItems.length < page.total || listItems.some(s => s.branch_line_count > 1)
    ? null : new Set(listItems.map((s) => s.id));
}

/* ==================================================================
   打开一个会话
   ================================================================== */
async function openSession(root, id, signal) {
  if (!id || signal?.aborted) return;
  homeController?.abort();
  window.dispatchEvent(new Event('hne-close-drawer'));
  invalidateView();
  const revision = navigation;
  pageRequest = new AbortController();
  state.detail = null;
  state.sessionId = id;
  // 换会话时重置"稍后"状态：横幅该出现就出现（它是会话级设置决定的）
  state.summaryDismissed = false;
  const main = $('#chat-main', root);
  main.innerHTML = `<div class="empty" style="padding:60px"><div class="big">⏳</div><div>加载会话…</div></div>`;

  let detail;
  try {
    detail = await detailPage(id, pageRequest.signal);
  } catch (err) {
    if (!stillHere(id, revision)) return;
    // ★ 会话已经不存在了（用户删了它，或删角色卡时勾了「连同对话记录」）。
    //   以前这里直接把 "会话不存在" 摊在右侧，用户既不知道是哪个会话，
    //   也不知道发生了什么 —— 而左侧列表其实是空的，两边信息互相矛盾。
    //   正确做法：**清掉记住的会话 id**，回到干净的未选中状态并说明原因。
    if (err.status === 404) {
      state.sessionId = null;
      state.detail = null;
      showMissingSession(root);
      refreshSessions(root, signal);
      return;
    }
    main.innerHTML = `<div class="alert danger" style="margin:16px">${esc(err.toDisplay())}</div>`;
    return;
  }
  if (!stillHere(id, revision)) return;

  state.detail = detail;
  // ★ 换了会话：清掉上一个会话的"美化结果"与"用户选过看原文"的记录。
  //   不清的话缓存会一直涨，用户的"看原文"选择也会串到别的会话上。
  regexViewRawChoice.clear();
  // 换了会话，上一轮的用量就不该继续显示（否则会让人以为这个会话花过这些 token）
  state.usage = null;
  // ★ 这一轮可能正在**后台**写（用户切走过，服务端继续写完了）：把它当"正在流式"来看待，
  //   于是发送按钮禁用、「停止」可用 —— 与真正在本地接收时的手感一致。
  state.streaming = Boolean(detail.generating);
  renderChatPanel(root, detail);
  hydrateRichMessages(root);
  // ★ 默认美化：打开会话就自动把该美化的消息画出来（用户要求的默认行为）。
  //   放在 hydrateRichMessages 之后：两者都用 mountRich，顺序反了会被覆盖。
  //   **不 await**：它是"锦上添花"，不该拖住会话打开的渲染。
  autoBeautify(root);
  $$('.session-item', root).forEach((el) =>
    el.classList.toggle('active', Number(el.dataset.id) === id),
  );
  // 正在后台写、或者最后一句还是用户消息（刚发出去就切走了）：都要接上，
  // 否则用户回来看到的是"自己那句话孤零零摆着"，还得手动刷新才看到结果。
  const lastMsg = detail.messages?.[detail.messages.length - 1];
  if (detail.generating || lastMsg?.role === 'user') scheduleGeneratingPoll(root, id);
}

/**
 * 「这条世界线的回复正在写…」的提示。
 *
 * ★ 为什么需要它：用户切走会让服务端**中止**这一轮，并把已经写出来的部分
 *   标注「（回复中断）」存下来（见 stopStreaming 的说明）。切回来后如果回复
 *   还没落库，界面上如果什么都不说，看起来就像"自己那句话被丢了"。
 */
function generatingHTML(detail) {
  if (!detail?.generating) return '';
  return `<div class="alert info" id="generating-hint"
      style="display:flex;align-items:center;gap:10px;margin:10px 16px">
    <span style="flex:1">
      ✍️ 这一轮正在生成中（可能是在另一个标签页里发起的）。写好后会自动出现在这里，
      不用重新花钱生成。
    </span>
  </div>`;
}

/**
 * 轮询到"这一轮的回复真的出现在会话里"为止（然后重渲染）。
 *
 * ==================== ★ 为什么不能只看到 generating=false 就收手 ====================
 * 用户 2026-10-13 反馈："用户输入后立即切换，再立马点回来依然会剩下用户孤零零的一段，
 * 需要刷新一下才能看到结果。"
 *
 * 原因就是这个收手条件太急：切回来那一刻，服务端**可能刚好收尾**
 * （`generating` 已经是 false），但那一轮的落库/可见还有一步之遥 ——
 * 于是轮询看到 false 就停了，界面停在"用户孤零零一句话"，
 * 只有手动刷新（重新拉一次详情）才看到结果。
 *
 * 所以判据改成**看内容**：会话最后一条还是用户消息 → 说明这一轮还没有回复，
 * 再等几拍；`grace` 用完之后才认输（那时界面会给「让 AI 写这条走向」重试入口）。
 * 这样"刚写完、刚好错过"和"还在写"两种情况都能自动接上，不需要用户刷新。
 */
let generatingTimer = null;
function scheduleGeneratingPoll(root, sessionId, grace = 6) {
  const revision = navigation;
  clearTimeout(generatingTimer);
  generatingTimer = setTimeout(async () => {
    // 已经切到别的会话/世界线了：不再轮询
    if (!stillHere(sessionId, revision) || streamController) return;
    let detail;
    try {
      detail = await detailPage(sessionId, pageRequest?.signal);
    } catch {
      // 网络抖动就再试一次，不打扰用户
      if (stillHere(sessionId, revision)) scheduleGeneratingPoll(root, sessionId, grace);
      return;
    }
    if (!stillHere(sessionId, revision) || streamController) return;

    const msgs = detail.messages || [];
    const lastIsUser = msgs.length > 0 && msgs[msgs.length - 1].role === 'user';
    if (detail.generating || (lastIsUser && grace > 0)) {
      // ★ 还在写（或者刚刚写完、还没到账）就不重渲染：用户可能正在输入框里打字，
      //   每 1.5 秒重建一次面板会把他的草稿抹掉。
      generatingTimer = null;
      scheduleGeneratingPoll(root, sessionId, detail.generating ? grace : grace - 1);
      return;
    }
    if (lastIsUser) {
      // 等够了还是没有回复 ⇒ 这一轮确实什么都没留下（例如刚发出去就被中断）。
      // 按服务端真相重渲染一次：界面会给出「让 AI 写这条走向」的重试入口，
      // 而不是让用户对着一个看不出所以然的界面。
      const draft0 = $('#composer-input', root)?.value || '';
      state.detail = detail;
      state.streaming = false;
      renderChatPanel(root, detail);
      hydrateRichMessages(root);
      if (draft0) {
        const input = $('#composer-input', root);
        if (input) input.value = draft0;
      }
      return;
    }

    // 回复到了：渲染出来（顺手保住输入框里的草稿）
    const draft = $('#composer-input', root)?.value || '';
    state.detail = detail;
    state.streaming = false;
    renderChatPanel(root, detail);
    hydrateRichMessages(root);
    // 新到账的这一轮也要美化（与 openSession 同一个理由：默认美化要覆盖新消息）
    autoBeautify(root);
    if (draft) {
      const input = $('#composer-input', root);
      if (input) input.value = draft;
    }
    await refreshSessions(root);
    toastOk('刚才那一轮的回复写好了');
  }, 1500);
}

/**
 * 「这个会话已经不存在了」的空状态。
 *
 * ★ 为什么不做成一个错误提示条？
 *   会话不存在**不是错误**：删掉角色卡时勾上「连同对话记录」就会这样，
 *   而用户此刻已经在「角色卡」页做过一次确认了。这条路走回来再看到红字，
 *   只会让人以为系统坏了（这是用户实际反馈过的问题）。
 *   说清"发生了什么 + 现在能做什么"，比抛一个错误码有用得多。
 */
function showMissingSession(root) {
  const main = $('#chat-main', root);
  if (!main) return;
  mount(
    main,
    `<div class="empty" style="padding:60px">
      <div class="big">🗂</div>
      <div><strong>这个会话已经不在了</strong></div>
      <div class="small mt8">
        它可能被删除了 —— 删除角色卡时如果勾选了「连同对话记录一起删除」，
        用它开的会话也会一起消失。
      </div>
      <div class="small mt14">从左边选一个会话，或者点右上角「+ 新建会话」重新开始。</div>
    </div>`,
  );
}

function roleLabel(role) {
  return { user: '我', assistant: state.detail?.character_card?.name || (state.detail?.pure_chat ? '助手' : '角色'), system: '系统' }[role] || role;
}

/**
 * 消息正文 + 悬停时出现的操作按钮。
 *
 * ★ 谁能用哪个按钮，是**刻意**的：
 *   · 复制      任何消息都能复制
 *   · 编辑      只有 user 消息能改（assistant 是模型产物，改它等于伪造历史）
 *   · 撤回      只有 user 消息能撤回 —— 会连带删掉它之后的全部内容
 *   · 重新生成  只有 assistant 消息能重新生成 —— 同样会删掉它之后的内容，
 *               但**不会**多出一条重复的用户发言（这是它存在的意义）
 *   · 分支      只有"前面确实有你说过的话"的 assistant 消息才给
 *               —— 开场白前面什么都没有，在那儿分支必然失败（见下方说明）
 * 把不可能的操作藏起来，比点下去报错体验好得多。
 *
 * @param m     消息（后端 MessageOut）
 * @param opts  { forkable } 这条回复能不能分叉（由 renderMessages 算，理由见下）
 */
function messageActions(m, opts = {}) {
  const buttons = [
    `<button class="btn link small" data-act="copy-msg">${icon('copy',14)}复制</button>`,
    // ★ 逐条翻译（第十六轮）：适用于"忘了开翻译中间件"或"只想看这一条"的用户。
    //   它与全局设置**绑定但不依赖开关** —— 点这一下就是同意花这一次调用。
    `<button class="btn link small" data-act="translate-msg" ` +
      `title="把这一条译成翻译面板里设定的目标语言（花一次模型调用；已经有译文的不重复翻译）">${icon('translate',14)}翻译</button>`,
  ];
  if (m.role === 'user') {
    buttons.push(`<button class="btn link small" data-act="edit-msg">${icon('edit',14)}编辑</button>`);
    buttons.push(
      `<button class="btn link small danger-link" data-act="retract-msg" ` +
        `title="删掉这句话以及它之后的全部内容">${icon('back',14)}撤回</button>`,
    );
  } else if (m.role === 'assistant') {
    if (state.detail?.regex_view?.display_count > 0) {
      buttons.push(`<button class="btn link small" data-act="regex-view" title="按预设美化正文">${icon('eye', 14)}美化</button>`);
    }
    buttons.push(
      `<button class="btn link small" data-act="regen" ` +
        `title="用同一句话让模型重新写一遍（会删掉这条回复之后的内容，但不会多出发言）">${icon('refresh',14)}重新生成</button>`,
    );
    // ★ 对话分支（平行世界）：开启分支模式、还没两条线、且**这条回复前面有用户发言**。
    //   与「重新生成」的区别必须让用户一眼看懂：
    //     重新生成 = 替换这条回复（原来那条没了）
    //     分支     = 保留这条回复，另开一条线写**另一条走向**（两条都在）
    //   ★ 为什么必须排除开场白：分叉要"用你说过的那句话"当锚点另写一条走向，
    //     而开场白前面根本没有用户消息 —— 后端会（正确地）拒绝。
    //     实测确认过：不给这个判断的话，开场白上也会挂一个点了必报错的按钮。
    if (!state.detail?.pure_chat && opts.forkable) {
      buttons.push(`<button class="btn link small" data-act="remember-story" title="调用一次会话模型，补记本轮剧情">${icon('memories',14)}补记</button>`);
    }
    if (state.detail?.branch?.can_branch && opts.forkable) {
      buttons.push(
        `<button class="btn link small" data-act="fork-msg" ` +
          `title="从这条回复分叉出另一条世界线：保留现在这条，另写一种走向（两条线各自独立，互不影响）">${icon('branch',14)}分支</button>`,
      );
    }
  }
  return `<div class="msg-actions">${buttons.join('')}</div>`;
}

/**
 * 这条消息该不该进富文本渲染？
 *
 * ★ 不能只看 `looksLikeHtml`：围栏卡片（```` ``` ```` + `<body>`）是
 *   酒馆助手的事实标准，它的特征标签是 `<body>`，而 `_HTML_HINTS` 里
 *   **没有** body（那张表是给裸 HTML 标签用的）。只看 looksLikeHtml 的话，
 *   作者辛苦包的卡片会原样显示成源码 + 两个孤零零的 ```。
 */
function needsRichRender(text) {
  if (!text) return false;
  if (looksLikeHtml(text)) return true;
  // 围栏卡片：交给 splitRichSegments 判断（它认得出就返回 card 段）
  const segs = splitRichSegments(text);
  return segs.some((s) => s.kind === 'card');
}

/**
 * 把一条消息的正文渲染进 `.msg-body`：混排消息分段渲染，其余保持老行为。
 *
 * ==================== 为什么要有这个统一入口 ====================
 * 有三处地方要把消息画成富文本：历史消息（`hydrateRichMessages`）、
 * 流式收尾（`finishBubble`）、以及将来的新入口。三处各写一遍必然会分叉
 * （本项目已经踩过：同一根因只修一条路 = 没修）。
 *
 * ★ 老行为原样保留：**整条都是卡片**（没有正文混排）时仍然走 `mountRich`，
 *   用户看到的还是「渲染视图 / 源码」两个页签，一个字都没变；
 *   只有真的混排才切换 — 这样这次改动的风险面就只有"混排消息"这一类。
 *
 * @returns {boolean} 是否挂上了渲染
 */
function renderRichBody(body, text) {
  if (!body) return false;
  const char = state.detail?.character_card?.name || '';
  const user = authSession.user?.username || '';
  const segments = splitRichSegments(text);
  // 混排：正文不进 iframe，卡片各自一个沙箱
  if (mountSegmented(body, segments, { char, user, keepProseLineBreaks: true })) {
    return true;
  }
  // 单张卡片：用切出来的内容渲染（围栏已经在这里剥掉了）。
  // ★ 交给 mountRich 时传 noStrip，并且不能再靠 looksLikeHtml 判断 —
  //   围栏卡片的内容可能是 `<body>...</body>` 这种不含提示词的写法。
  const only = segments.length === 1 ? segments[0] : null;
  if (only && only.kind === 'card') {
    mountRich(body, only.html, {
      char,
      user,
      noStrip: true,
      keepProseLineBreaks: true,
    });
    return true;
  }
  // 单段纯文本：不打富文本，让调用方保持原来的纯文本排版
  if (!looksLikeHtml(text)) return false;
  mountRich(body, text, { char, user, keepProseLineBreaks: true });
  return true;
}

/**
 * 把气泡里"看起来是 HTML 卡片"的消息真正渲染出来（开场白最常见）。
 *
 * ★ 为什么流式期间不渲染、等收尾才渲染：
 *   流式是往 `.msg-body` 里不断追加纯文本的；一旦插进 iframe，
 *   后续的 delta 就没地方写了。所以流式全程纯文本，收尾时才切换。
 * ★ 为什么要给用户留「源码」页签：
 *   HTML 卡片渲染失败时，用户得能看到原始内容，否则只会以为"系统卡了"。
 * ★ 为什么开 `keepProseLineBreaks`：
 *   卡里常见"HTML 外壳 + 裸换行正文"（实测本机 8 张卡里有 1 张是这样）。
 *   iframe 会把裸换行折叠成空格，正文就挤成一坨 —— 与美化那条是同一个根因，
 *   所以同一处修法；规范用 <p>/<br> 分段的卡不受影响（缩进空白会被跳过）。
 */
function hydrateRichMessages(root, onlyBubble) {
  const bubbles = onlyBubble ? [onlyBubble] : Array.from($$('.msg', root));
  for (const bubble of bubbles) {
    const body = bubble.querySelector('.msg-body');
    if (!body || body.dataset.richMounted) continue;
    const text = body.textContent || '';
    if (!needsRichRender(text)) continue;
    // ★ 先记下原文：分段渲染后 .msg-body 里可能只剩一堆分段 div，
    //   而复制/编辑/重新生成/切译文都要从 textContent 拿原话（见 msgOf），
    //   记在 dataset 上比从 DOM 反推可靠 — 且 DOM 里的 HTML 已经被清洗过，
    //   反推出来的"原文"会丢标签、也会丢卡片里的文字。
    body.dataset.rawContent = text;
    body.dataset.richMounted = '1';
    renderRichBody(body, text);
  }
}

async function loadEarlier(root, btn) {
  const detail = state.detail;
  if (!detail?.messages.length || state.streaming) return;
  const box = $('#messages', root);
  const first = detail.messages[0].id;
  const restore = buttonLoading(btn, '正在加载');
  try {
    const page = await api.get(`/narrative/sessions/${detail.id}/messages`,
      { before_id: first }, { signal: pageRequest?.signal });
    if (detail !== state.detail || !box.isConnected || state.streaming) return;
    const oldHeight = box.scrollHeight;
    const top = box.scrollTop;
    if (page.items.length) {
      btn.insertAdjacentHTML('afterend', renderMessages({ messages: page.items }));
      detail.messages.unshift(...page.items);
    }
    detail.messages_truncated = page.has_more;
    restore();
    if (page.has_more) btn.textContent = `加载更早消息（已显示 ${detail.messages.length} / ${detail.messages_total}）`;
    else btn.remove();
    hydrateRichMessages(root);
    box.scrollTop = top + box.scrollHeight - oldHeight;
    if (page.items.length) autoBeautify(root, page.items, first);
  } catch (err) {
    restore();
    if (err.name !== 'AbortError') toastErr(err.message);
  }
}

function exportDialog(signal) {
  const detail = state.detail;
  if (!detail) return;
  const m = modal({
    title: '导出当前世界线',
    bodyHTML: '导出所有历史消息的阅读文本，不含思考、图片、密钥及模型配置。导出文件请妥善保管。',
    footHTML: '<button class="btn sec" data-close>取消</button><button class="btn sec" data-format="json">JSON</button><button class="btn" data-format="md">Markdown</button>',
  });
  m.foot.addEventListener('click', async event => {
    const btn = event.target.closest('[data-format]');
    if (!btn) return;
    const restore = buttonLoading(btn, '导出中');
    try {
      await exportStory(detail, btn.dataset.format, signal);
      m.close();
    } catch (err) {
      if (err.name !== 'AbortError') toastErr(err.message);
    } finally { restore(); }
  });
}

function gameResultHTML(result) {
  if (!result) return '';
  if (result.blocked) {
    return `<div class="story-result blocked"><b>未执行</b><span>${esc(result.blocked)}</span></div>`;
  }
  const roll = result.roll;
  const steps = Array.isArray(result.steps) ? result.steps : [];
  const changes = Array.isArray(result.changes) ? result.changes : [];
  const discovered = Array.isArray(result.discoveries) ? result.discoveries : [];
  const found = discovered.length ? `<div class="story-found"><b>新发现</b>${discovered.map(x =>
    `<span>${esc(x.type)} · ${esc(x.name)}</span>`).join('')}</div>` : '';
  if (!steps.length && !found && !result.notice) return '';
  const title = steps.length > 1 && steps.every(step => step === steps[0])
    ? `${steps[0]} × ${steps.length}` : steps.join(' → ');
  const die = roll ? `<span class="story-die">D20　${esc(roll.face)} ${roll.bonus >= 0 ? '+' : ''}${esc(roll.bonus)}
    = ${esc(roll.total)} / 难度 ${esc(roll.dc)}　${esc(roll.rank)}</span>` : '';
  return `<aside class="story-result" aria-label="本轮结算">
    ${title ? `<b>${esc(title)}</b>` : ''}${die}
    ${changes.map(t => `<span>${esc(t)}</span>`).join('')}
    ${roll && result.outcome ? `<small>${esc(result.outcome)}</small>` : ''}
    ${found}${result.notice ? `<small>${esc(result.notice)}</small>` : ''}
  </aside>`;
}

function renderMessages(detail) {
  if (!detail.messages.length) {
    return `<div class="empty" style="padding:40px">
      <div class="big">${icon(detail.pure_chat ? 'chat' : 'feather', 33)}</div>
      <div><strong>${detail.pure_chat ? '开始对话' : '由你写下第一句'}</strong></div>
      <div class="small mt8">${!detail.provider ? '先配置模型。已经输入的内容会保留，确认发送后才会发出。'
        : detail.pure_chat ? '直接输入问题，或说说你想聊的事。' : '这个角色没有开场白，试着打个招呼。'}</div>
    </div>`;
  }

  const total = detail.messages.length;
  return (
    (detail.messages_truncated
      ? `<button class="btn sec sm" style="margin:10px auto;display:block" data-act="earlier">
           加载更早消息（已显示 ${total} / ${detail.messages_total}）</button>`
      : '') +
    // ★ 气泡里必须有 .msg-reason：推理模型流式的思考内容往这个容器里写
    //   （appendReasoning）。以前这里漏了，而 appendMessage 造的新气泡有 ——
    //   于是"打开历史会话 → 点重新生成"时 appendReasoning 拿到 null 直接崩，
    //   用户看到的就是 Cannot read properties of null (reading 'classList')。
    detail.messages
      .map(
        (m, index) => `
      <div class="msg ${m.role}" data-id="${m.id}"${altTextAttrs(m)}>
        <div class="msg-role">${esc(roleLabel(m.role))}${
          m.model_name ? `<span class="faint"> · ${esc(m.model_name)}</span>` : ''
        }${m.token_count ? `<span class="faint msg-tokens" title="这条消息占用/消耗的 token"> · ${m.token_count} token</span>` : ''}${
          m.latency_ms ? `<span class="faint"> · ${(m.latency_ms / 1000).toFixed(1)}s</span>` : ''
        }
        </div>
        ${reasoningHTML(m)}
        <div class="msg-reason hidden"></div>
        <div class="msg-body">${esc(displayText(m))}</div>
        ${gameResultHTML(m.game_result)}
        ${translationChipHTML(m)}
        ${rollsHTML(m.rolls)}
        ${imagesHTML(m.images)}
        ${messageActions(m, { forkable: detail.previousUser ?? forkableAt(detail.messages, index) })}
      </div>`,
      )
      .join('')
  );
}

/**
 * 历史消息里的**思考过程**（折叠着，点一下展开）。
 *
 * ==================== ★ 为什么必须做（用户 2026-10-13）====================
 * 用户原话："如果用户想看模型思考过程怎么办？而且已经明确得知许多预设就会更改模型的
 * 思考链路，包括完全杀掉原生思考、破甲等。所以将思考过程放出来是十分有必要的。"
 *
 * 在此之前，思考过程只在**流式生成的那几秒**显示一眼（appendReasoning 往
 * `.msg-reason` 里写），一刷新就没了 —— 于是"换个预设以后模型的思考到底变了没有"
 * 根本无法回看、无法对比，而这恰恰是他调提示词时最需要看的东西。
 *
 * ★ 为什么默认**折叠**：推理模型的思考经常占输出的 80% 以上（项目里实测过，
 *   见 token 统计里的「其中思考」）。历史里每条回复都摊开一大段思考，
 *   会把真正读的故事挤没。所以默认只给一行「💭 思考过程（N 字）」。
 * ★ 为什么流式期间**不折叠**：那会儿用户就是在等着看它吐字，摊开才自然
 *   （`appendReasoning` 会把 .msg-reason 显示出来）。
 */
function reasoningHTML(m) {
  const text = (m?.reasoning || '').trim();
  if (!text) return '';
  const interrupted = text.includes('本轮被中断');
  // ★ 必须是 <button>，不能是 <div>：委托监听器用的是
  //   `e.target.closest('button[data-act]')`（见 bindStatic），div 会被**静默忽略** ——
  //   点了没反应、也不报错。这不是推理出来的：真实浏览器里点过一次才发现（v1 就是 div）。
  return `<button type="button" class="msg-reason-toggle" data-act="toggle-reason"
      title="点开/收起模型这一轮的思考过程 —— 提示词预设会改变它（有的会直接杀掉原生思考），想对比就靠它">
      💭 思考过程（${text.length} 字${interrupted ? '，本轮被中断' : ''}）
      <span class="faint">· 点开看</span>
    </button>
    <div class="msg-reason hidden">${esc(text)}</div>`;
}

/**
 * 点「💭 思考过程」：展开 / 收起紧跟在它后面的那个 `.msg-reason`。
 *
 * ★ 用 `nextElementSibling` 而不是全局查 `.msg-reason`：一屏里有几十条消息，
 *   每条都有自己的思考块，必须只动**点的那一条**。
 */
function toggleReasoning(btn) {
  const box = btn.nextElementSibling;
  if (!box || !box.classList.contains('msg-reason')) return;
  const willShow = box.classList.contains('hidden');
  box.classList.toggle('hidden', !willShow);
  btn.querySelector('.faint')?.replaceChildren(
    document.createTextNode(willShow ? '· 点一下收起' : '· 点开看'),
  );
}

/**
 * 这条回复能不能「🌿 分支」。
 *
 * ★ 判据是"它前面确实有你说过的话" —— 分叉要用**那句话**当锚点另写一条走向
 *   （后端 branch.fork 就是这么做的），所以开场白（前面空空如也）不能分叉。
 *   不给这个判断的话，开场白上会挂一个"点了必然报错"的按钮 ——
 *   实测确认过这种按钮真的会出现（探针里数到 2 个分叉按钮，其中一个是开场白）。
 */
function forkableAt(messages, index) {
  for (let i = index - 1; i >= 0; i -= 1) {
    if (messages[i]?.role === 'user') return true;
  }
  return false;
}

/* ==================================================================
   自动翻译中间件（原文 / 译文可切换）
   ★ 一条消息最多两份文本，**不变量**：
       `content`     = 模型看到的文本（输入侧是译文、输出侧是模型原文）
       `translation` = 另一份 + 元信息；其中 `translation.text` 就是**给人看的文本**
                       （输出侧=译文、输入侧=用户原话），`display` 把这条规则显式写出来
     两份都放进 DOM（`data-alt-text`），切换是**纯前端**的 —— 不发请求、不改数据。
   ================================================================== */
function displayText(m) {
  const t = m.translation;
  if (!t || !t.text) return m.content;
  return t.display === 'content' ? m.content : t.text;
}

function altText(m) {
  const t = m.translation;
  if (!t || !t.text) return '';
  return t.display === 'content' ? t.text : m.content;
}

function altTextAttrs(m) {
  const alt = altText(m);
  if (!alt) return '';
  // 富文本（HTML 卡片）消息不做切换：换 textContent 会把挂好的 iframe 一起毁掉
  // ★ 判据必须与 hydrateRichMessages 完全一致（needsRichRender，不是 looksLikeHtml）：
  //   漏掉围栏卡片（```+<body>，looksLikeHtml 不认）的代价不是"少个功能"，
  //   会渲染出一个点下去毫无反应的「看看另一份」按钮 — 用户只会以为界面坏了。
  if (needsRichRender(String(m.content || '')) || needsRichRender(alt)) return '';
  const showing = alt === m.content ? 'content' : 'translation';
  return ` data-alt-text="${esc(alt)}" data-showing="${showing}"`;
}

function translationChipHTML(m) {
  const t = m.translation;
  if (!t || !t.text) return '';
  const parts = [];
  if (t.direction === 'input') parts.push(`已译成${esc(t.lang || '')}再发给模型`);
  else parts.push(`${esc(t.lang || '')}译文`);
  if (t.used_model && t.tokens) parts.push(`${t.tokens} token`);
  if (!t.used_model) parts.push('未调用模型');
  if (t.error) parts.push(`失败：${esc(t.error)}`);
  const toggle = altTextAttrs(m)
    ? `<button class="btn link small" data-act="toggle-translation">看看另一份</button>`
    : '';
  return `<div class="msg-trans">🌐 ${parts.join(' · ')}${toggle}</div>`;
}

/** 切换某条消息的原文/译文（纯前端：两份文本都在 DOM 里）。 */
function toggleTranslation(btn) {
  const bubble = btn.closest('.msg');
  const body = bubble?.querySelector('.msg-body');
  const alt = bubble?.dataset.altText;
  if (!body || !alt) return;
  if (body.dataset.regexView === '1') {
    unpaintRegexView(bubble);
    syncRegexViewButton(bubble);
  }
  // ★ 富文本（HTML 卡片 / 分段渲染）消息不参与切换：换 textContent 会把
  //   挂好的分段和 iframe 一起毁掉，用户就再也看不到卡片了。
  //   （与 finishBubble 里富文本不做译文覆盖的判断保持一致。）
  if (body.dataset.rawContent) return;
  const current = body.textContent;
  body.textContent = alt;
  bubble.dataset.altText = current;
  bubble.dataset.showing = bubble.dataset.showing === 'content' ? 'translation' : 'content';
  btn.textContent = bubble.dataset.showing === 'content' ? '看译文' : '看原文';
}

/**
 * 骰子气泡（骰子插件）。
 *
 * ★ 点数是**后端掷的**，这里只负责显示：`/r 1d100` 与模型写的 `<roll>` 都走这一份。
 *   界面上必须能一眼看出"这是系统掷的"（🎲），否则用户会以为模型在编数字 ——
 *   而"模型编不出真随机"正是这个插件存在的理由。
 * ★ 掷骰失败（表达式写坏了）也要显示出来，且要写清原因：
 *   静默丢掉会让用户以为插件坏了。
 */
function rollsHTML(rolls) {
  if (!Array.isArray(rolls) || !rolls.length) return '';
  const chips = rolls
    .map((r) => {
      const detail = String(r.text || '');
      if (r.error) {
        return `<span class="roll-chip bad" title="${esc(detail)}">🎲 ${esc(
          r.expression || '掷骰',
        )} · 失败</span>`;
      }
      const label = r.label ? `<span class="roll-label">${esc(r.label)}</span>` : '';
      const judge = r.compare
        ? `<span class="roll-judge ${r.success ? 'ok' : 'bad'}">${
            r.success ? '成功' : '失败'
          } ${esc(r.compare)}${esc(String(r.target))}</span>`
        : '';
      const cls = r.compare ? (r.success ? 'win' : 'lose') : '';
      return `<span class="roll-chip ${cls}" title="${esc(detail)}">🎲 ${label}${esc(
        r.expression,
      )} = <b>${esc(String(r.total))}</b>${judge}</span>`;
    })
    .join('');
  return `<div class="msg-rolls">${chips}</div>`;
}

/**
 * 生图插件的配图。
 *
 * ★ 图片不进正文（content）里：正文会被作为历史发给模型，<img> 标记既浪费
 *   token 又污染叙事；这里只渲染后端单独存在 images_json 里的 URL。
 * ★ 只接受 /media/imagegen/ 下的站内路径：后端虽然已经只存随机文件名，
 *   前端再挡一次，避免哪天数据被改成外链（隐私 / 混合内容）。
 * ★ 用 <a> 包一层：点开看原图，不在气泡里撑出巨大的高度。
 */
function imagesHTML(images) {
  if (!Array.isArray(images) || !images.length) return '';
  const figures = images
    .map((img) => {
      const url = String(img?.url || '');
      if (!/^\/media\/imagegen\/[A-Za-z0-9._-]+$/.test(url)) return '';
      const prompt = String(img?.prompt || '').trim();
      const alt = prompt ? prompt.slice(0, 120) : '配图';
      const title = prompt ? ` title="${esc(prompt.slice(0, 500))}"` : '';
      return `<figure class="msg-image"><a href="${esc(url)}" target="_blank" rel="noreferrer noopener"><img src="${esc(url)}" alt="${esc(alt)}"${title} loading="lazy" /></a></figure>`;
    })
    .filter(Boolean)
    .join('');
  return figures ? `<div class="msg-images">${figures}</div>` : '';
}

/** 把配图放进气泡（先移除旧的，避免 image 事件与 done 各画一遍）。 */
function putImages(bubble, images) {
  if (!bubble) return;
  bubble.querySelector('.msg-images')?.remove();
  const html = imagesHTML(images);
  if (html) bubble.insertAdjacentHTML('beforeend', html);
}

/** 生图是同步等待（可能十几秒）：必须让用户看见"在画"，而不是以为卡住了。 */
function showImageGenerating(bubble, count) {
  if (!bubble) return;
  let hint = bubble.querySelector('.msg-image-status');
  if (!hint) {
    hint = document.createElement('div');
    hint.className = 'msg-image-status';
    bubble.appendChild(hint);
  }
  const n = Number(count) || 0;
  hint.textContent = `🎨 正在生成配图${n > 1 ? `（${n} 张）` : ''}…`;
}

function clearImageGenerating(bubble) {
  bubble?.querySelector('.msg-image-status')?.remove();
}

/**
 * 「该总结了」横幅。
 *
 * ★ 为什么做成横幅而不是自动总结：用户的原话是"总结与否也是由用户自己决定，不强制
 *   （因为总结要消耗 API 的 Token，或者有些用户单纯不想总结）"。
 *   所以到点只提醒、并**如实写出这次大概要花多少 token**，点不点由用户决定；
 *   自动总结要在「记忆」面板里自己打开（`memory_summary.auto`）。
 */
function summaryBannerHTML(detail) {
  const info = detail?.memory_summary;
  if (!info || !info.enabled || !info.due || info.auto || state.summaryDismissed) return '';
  if (info.remind === false) return '';
  const cost = Number(info.cost_tokens || 0);
  const costText = cost > 0 ? `预计消耗 ${cost} token，按模型服务商计费` : '本地整理，不调用模型';
  return `<div class="alert info" id="summary-banner" style="display:flex;align-items:center;gap:10px">
    <span style="flex:1">
      <strong>第 ${esc(String(info.from_round))}–${esc(String(info.to_round))} 轮</strong>可整理为摘要。
      ${esc(costText)}。
    </span>
    <button class="btn sm" data-act="summary-run">立即总结</button>
    <button class="btn sec sm" data-act="summary-later">稍后</button>
    <button class="btn link small" data-act="summary-mute" title="这条会话不再弹总结提醒（可在「记忆」面板里改回来）">不再提醒</button>
  </div>`;
}

/**
 * 「这条线停在你的话上，AI 还没回复」的提示 + 一键重试。
 *
 * ==================== ★ 为什么必须有它 ====================
 * 真实反馈（2026-10-13，用户点了「分支」之后）：
 *     "我点了分支后，ai 并没有回复我那一轮的消息"
 * 根因不是后端不会写（实测那条替代走向**已经落库**），而是**失败完全不可见**：
 *     · 那次生成若被中断/出错，错误只在气泡上闪一下；
 *     · 紧接着的 `silentReload` 会拿服务端数据**重建整个面板**，把错误气泡抹掉；
 *     · 于是这条线永远停在"你的话没有回复"的样子，而且**没有任何入口再触发一次** ——
 *       用户只能放弃这条线、重新分叉。
 * 现在：只要会话的最后一条消息是**用户消息**（= 这一轮还没答完），就在这里
 * 摆一个明确的入口请他重试。判据取自服务端数据，所以**任何原因**造成的
 * 中断（限流、超时、切走页面、进程被杀）都能被这个入口救回来。
 */
function pendingReplyHTML(detail) {
  const msgs = detail?.messages || [];
  const last = msgs[msgs.length - 1];
  if (!last || last.role !== 'user') return '';
  // 正在流式生成时不要显示（那会儿本来就还没回复，显示会显得多余且闪烁）
  if (state.streaming) return '';
  // ★ 正在**后台**写这一轮时也不显示"没被回复"：它马上就出来了，
  //   这时候给一个"让 AI 写"的按钮反而会让用户以为回复丢了、又点一次白花钱。
  if (detail?.generating) return '';
  return `<div class="alert info pending-reply" id="pending-reply"
      style="display:flex;align-items:center;gap:10px;margin:10px 16px">
    <span style="flex:1">
      ⏳ 这条世界线停在你的这句话上 —— AI 还没有写出回复
      （可能是刚才那次生成失败了、或者中途被打断）。
    </span>
    <button class="btn sm" data-act="continue-reply"
      title="用你刚才那句话再让 AI 写一次（花一次模型调用）">让 AI 写这条走向</button>
  </div>`;
}

/**
 * 点「让 AI 写这条走向」：把提示块换成一个空白气泡，然后走现成的重新生成通路。
 *
 * ★ 为什么不复用 `sendMessage`：那会**多出一条重复的用户发言**
 *   （用户那句话已经在库里了），模型会以为自己被问了两遍。
 *   `regenerateMessage` 不传 message_id 时正是"用最后一条用户消息重新生成"，
 *   语义刚好 —— 这也是分叉后生成另一条走向用的同一条通路。
 */
async function continuePendingReply(root, signal) {
  if (state.streaming) return;
  if (!state.sessionId) return;
  $('#pending-reply', root)?.remove();
  const bubble = appendMessage(root, { role: 'assistant', content: '', pending: true });
  await regenerateMessage(root, signal, null, bubble);
}

/* ==================================================================
   对话分支（平行世界 / 世界线）

   ★ 核心保证（用户最在意的一条）：**两条世界线完全独立**。
     实现上，一条世界线就是一个独立会话 —— 消息、长期记忆、结构化状态、
     剧情总结全都按 session_id 隔离（后端本来就如此），
     所以「在第二条线说话、第一条线跟着变」在结构上不可能发生。

   ★ **没有开关**（用户 2026-10-13 拍板去掉）：入口就是每条角色回复下面的
     「🌿 分支」，防误点靠它后面的确认弹窗（取消则什么都不发生、0 token）。
     只有**真的出现两条线**时，下面这条切换器才渲染；否则一个字都不显示。
   ================================================================== */

/** 世界线切换条：只有**真有两条线**时才渲染，其余情况一个字都不显示。 */
function branchBarHTML(detail) {
  const b = detail?.branch;
  const lines = b?.lines || [];

  // ★ 只有**一条线**时这里**什么都不显示**（用户 2026-10-13 的要求）。
  //   以前这里摆着一条常驻提示占一整行，用户原话："不要那个弹窗，或者让它只在
  //   打开分支的前几秒显示一会"。现在提示彻底不常驻 —— 用户第一次点「🌿 分支」时，
  //   确认弹窗本身就把"会发生什么"讲清楚了，不需要在界面上再挂一条。
  //   等真的有两条线了，这一条切换器才出现（那时候它才是有用的）。
  if (lines.length < 2) return '';

  // ★ 标签上显示**轮次**而不是消息条数（用户要求）。
  const tabs = lines
    .map(
      (l) => `<button class="branch-tab${l.is_current ? ' active' : ''}" data-act="branch-switch"
        data-sid="${l.id}"
        title="切换到「${esc(l.label)}」（${l.round_count ?? 0} 轮）${
          l.archived ? ' · 这条线已归档，切过去会自动恢复' : ''
        }">${esc(l.label)}<span class="faint"> · ${l.round_count ?? 0} 轮</span></button>`,
    )
    .join('');

  const current = lines.find((l) => l.is_current);
  // ★ 删除入口就放在**选择主线/平行线的地方**（用户 2026-10-13 的要求）：
  //   以前只能去左边的会话列表删，而平行线在列表里跟主线**同名**，
  //   用户根本认不出哪条是哪条（他实测就是这么找不到删除按钮的）。
  //   现在平行线不再单独出现在列表里，删除只能在这里做 —— 所以必须有。
  const canDelete = lines.length > 1;
  // ★ 「关闭分支」这个按钮**去掉了**：分支功能不再有开关（开关只会在
  //   "关掉之后入口消失、用户以为功能没了"这一点上添乱）。
  //   两条线都在的时候，能做的只有三件事：切过去、改名、删掉一条。
  return `<div class="branch-bar" id="branch-bar">
    <span class="branch-label">${icon('branch',15)} 世界线</span>
    <div class="branch-tabs">${tabs}</div>
    <span class="small faint" style="flex:1">
      ${b.can_branch
        ? '两条线各自独立：在这一条说话，另一条不会跟着变。'
        : `最多 ${b.max} 条线（已用满）。想再分叉请先删掉一条（点右边的「删除这条线」）。`}
    </span>
    ${
      canDelete
        ? `<button class="btn link small danger-link" data-act="branch-delete"
             title="删除**当前这条**世界线（连同它的对话记录，无法恢复）。另一条线不受影响。">删除这条线</button>`
        : ''
    }
    <button class="btn link small" data-act="branch-rename"
      data-label="${esc(current?.label || '')}"
      title="给当前这条世界线改个名字（默认「主线」/「平行线」）">改名</button>
  </div>`;
}

/**
 * 从某条回复分叉出另一条世界线。
 *
 * ★ 这里的交互顺序是刻意的：先分叉（同步、快）→ 切到新线 → 再让模型
 *   在新线上生成"另一条走向"。生成走的是**现成的重新生成通路**
 *   （新线末尾正好是分叉点前面那条用户消息），所以流式、状态校验、
 *   骰点、翻译、记忆写入全都不用另写一份。
 */
async function forkFromMessage(root, signal, msg) {
  if (state.streaming) return;
  if (!state.sessionId || !msg?.id) return;
  const sourceId = state.sessionId;
  const revision = navigation;
  const b = state.detail?.branch;
  if (!b?.enabled) return;

  if (!b.can_branch) {
    toastWarn(`最多只支持 ${b.max || 2} 条世界线，已经用满了。`);
    return;
  }

  const go = await confirmDialog({
    title: '从这条回复分支',
    message:
      '会新建一条**世界线**，并在这个位置让 AI 另写一种走向。\n\n' +
      '· 现在这条回复以及之后的剧情**保持不动**，随时能切回来看；\n' +
      '· 两条线从此各走各的：在一条线里说话、改状态、总结，都不会影响另一条；\n' +
      '· 分叉之后会花一次模型调用（让 AI 写新那条走向）。',
    confirmText: '分叉并生成另一条走向',
  });
  if (!go || !stillHere(sourceId, revision)) return;

  const btn = root.querySelector(`.msg[data-id="${msg.id}"] [data-act="fork-msg"]`);
  const restore = btn ? buttonLoading(btn, '分叉中') : () => {};

  let forked;
  try {
    // ★ api.post 返回的是响应壳里的 data，所以这里直接就是
    //   BranchForkResult {session, source_session_id, note}。
    forked = await api.post(`/narrative/sessions/${state.sessionId}/branch/fork`, {
      after_message_id: msg.id,
    });
    toastOk(
      forked?.note ? `已分叉出另一条世界线。${forked.note}` : '已分叉出另一条世界线',
    );
  } catch (err) {
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
    return;
  } finally {
    restore();
  }
  const twin = forked?.session;
  if (!twin?.id || !stillHere(sourceId, revision)) return;

  // 切到新线（消息列表里会多出这条会话，列表也要刷新）
  await openSession(root, twin.id, signal);
  await refreshSessions(root, signal);
  if (!stillHere(twin.id, revision + 1) || !state.detail || state.streaming) return;

  // ★ 在界面上先放一个空白助手气泡，再在新线上生成"另一条走向"。
  //   为什么必须自己造这个气泡：`regenerateMessage` 在不传 message 时
  //   （useLastUser=true）**没有**可复用的气泡 —— 它的 index 是 -1，
  //   取不到节点就直接 return 了。那个"空白气泡"平时由「编辑后自动重生成」
  //   那条路提供，这里同样得自己给一个。
  //   位置正好：新线复制到那条用户消息为止，这个气泡接在它后面。
  const bubble = appendMessage(root, { role: 'assistant', content: '', pending: true });
  await regenerateMessage(root, signal, null, bubble);
}

/** 删除**当前这条**世界线（另一条不受影响）。 */
async function deleteBranchLine(root, signal) {
  if (!state.sessionId) return;
  const b = state.detail?.branch;
  const lines = b?.lines || [];
  const current = lines.find((l) => l.is_current);
  if (lines.length < 2) {
    // 只有一条线时不在这里删（那等于删整个会话，用左侧列表的删除更清楚）
    return;
  }
  const other = lines.find((l) => !l.is_current);
  const rounds = current?.round_count ?? 0;

  // ★ 不可逆操作，必须问清楚：删哪条、另一条会怎样、能不能恢复。
  const go = await confirmDialog({
    title: `删除世界线「${current?.label || '这一条'}」`,
    message:
      `会删除「${current?.label || '这一条'}」以及它的全部对话记录（${rounds} 轮）。\n\n` +
      `· **另一条线「${other?.label || '另一条'}」不受影响**，会接着保留；\n` +
      `· 删除后会自动切到另一条线；\n` +
      `· 删掉的对话记录**无法恢复**。`,
    confirmText: '删除这条世界线',
    danger: true,
  });
  if (!go) return;

  try {
    await api.del(`/narrative/sessions/${state.sessionId}`);
    toastOk(`已删除「${current?.label || '这一条'}」，已切到另一条世界线`);
    // 切到幸存的那条线：删掉的正是当前会话，只能换一个 id 打开
    await openSession(root, other.id, signal);
    await refreshSessions(root, signal);
  } catch (err) {
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
  }
}

/** 切换到另一条世界线。 */
async function switchBranch(root, signal, targetId) {
  if (!targetId || targetId === state.sessionId) return;
  await openSession(root, targetId, signal);
  await refreshSessions(root, signal);
}

/** 给当前世界线改名。 */
async function renameBranch(root, signal, currentLabel) {
  if (!state.sessionId) return;
  const name = window.prompt('给这条世界线起个名字（留空恢复默认「主线」/「平行线」）', currentLabel || '');
  if (name === null) return;
  try {
    await api.patch(`/narrative/sessions/${state.sessionId}/branch/label`, { label: name });
    toastOk('世界线已改名');
    await openSession(root, state.sessionId, signal);
    await refreshSessions(root, signal);
  } catch (err) {
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
  }
}

/** 点横幅上的「立即总结」：唯一会花 token 的手动入口。 */
async function runMemorySummary(root) {  if (!state.sessionId) return;
  const btn = $('#summary-banner [data-act="summary-run"]', root);
  // ★ 反馈必须**在第一个 await 之前**就摆上（同步执行到 await 时按钮已经禁用/变字），
  //   否则用户会以为没点上、连点几下 —— 真实事故：他连点几次，AI 连着总结了好几遍、白花 token。
  const restore = btn ? buttonLoading(btn, '总结中…') : () => {};
  const banner = $('#summary-banner', root);
  if (banner) {
    const hint = document.createElement('span');
    hint.className = 'small muted';
    hint.id = 'summary-running';
    hint.textContent = '正在总结（要调用一次模型，请稍等）…';
    banner.appendChild(hint);
  }
  try {
    const res = await api.post(`/narrative/sessions/${state.sessionId}/memory-summary/run`, {});
    toastOk(res?.message ? res.message : '已总结');
    state.summaryDismissed = false;
    await openSession(root, state.sessionId, null);
  } catch (err) {
    // 409 = 上一次还在跑：如实说出来，而不是静默再跑一遍
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
    const running = $('#summary-running', root);
    if (running) running.remove();
    if (banner) {
      const note = document.createElement('span');
      note.className = 'small';
      note.id = 'summary-running';
      note.textContent = '这次没有重复总结（上一次还在进行中，或已经没有新内容可总结）。';
      banner.appendChild(note);
    }
  } finally {
    restore();
  }
}

/** 「不再提醒」：把这条会话的提醒开关关掉（只影响这条会话）。 */
async function muteMemoryReminder(root) {
  if (!state.sessionId) return;
  try {
    await api.patch(`/narrative/sessions/${state.sessionId}/memory-summary`, { remind: false });
    state.summaryDismissed = true;
    const bar = $('#summary-banner', root);
    if (bar) bar.remove();
    toastOk('这条会话不再提醒总结（可在「记忆」面板里改回来）');
  } catch (err) {
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
  }
}

/**
 * 结构化状态栏：**字段由角色卡 / 世界书决定**（不再是写死的 HP/背包/位置/任务）。
 *
 * ★ 状态由后端解析模型每轮输出的 `<state>` 块后**落库在会话上**
 *   （见 app/narrative/state.py），字段清单由 `app/narrative/state_schema.py`
 *   从「卡 extensions.hne.state_schema > 世界书 [状态栏] 条目 > 卡 initial_state」
 *   解析一次并落库（detail.state_schema）。
 * ★ 前端只负责"按 schema 画" —— 千万别在这里"自己算一份"或"猜一套字段"，
 *   否则显示给用户的与模型看到的会不一致（老实现硬编码 HP，于是没声明 HP 的
 *   魔法少女卡也长出 `HP 100/100` 血条，这是用户指出的设计错误）。
 */
/** 最后一轮模型回复里输出的 `<state>` 原文（给状态条「看作者原格式」用；没有就是空串）。 */
function lastRawState(detail) {
  const rows = Array.isArray(detail?.messages) ? detail.messages : [];
  for (let i = rows.length - 1; i >= 0; i -= 1) {
    if (rows[i]?.role === 'assistant') return rows[i].state_raw || '';
  }
  return '';
}

/* ==================================================================
   系统状态栏的显示开关（2026-10-20 用户要求）
   ==================================================================
   ★ 为什么只在本地存、不写 PATCH：这是**看的方式**，不是数据。
     关掉只影响画不画那一条，`<state>` 照常解析落库、协议照常注入提示词。
     所以用户随手动、回话全程不丢状态。卡作者在 HTML 里自绘了面板时，
     两套数字打架，用户可以顺手把"系统那条"收起来。
   ★ 为什么不干脆不画：彻底不画的话，用户再也找不到状态数据、也点不到
     「手动填写 / 纠正」。所以收起时留一条 `.state-bar-collapsed` 细条
     （文案 + 「显示」按钮），随时能一键找回。
   ★ 三种来源，和 VN 舞台同一套语义：本会话明确选过 → 用你选的；
     没选过 → 全局默认（侧边栏「📊 系统状态栏」开关）。
   ================================================================== */
const STATE_BAR_KEY = 'hne_state_bar';
//: 全局默认（默认展开：结构化状态是这套系统相对酒馆的核心能力之一）
const STATE_BAR_DEFAULT_KEY = 'hne_state_bar_default';

function stateBarDefaultOn() {
  try {
    return window.localStorage.getItem(STATE_BAR_DEFAULT_KEY) !== '0';
  } catch {
    return true;
  }
}

function setStateBarDefault(on) {
  try {
    window.localStorage.setItem(STATE_BAR_DEFAULT_KEY, on ? '1' : '0');
  } catch {
    /* 隐私模式下记不住，本次仍然生效 */
  }
}

/** 这个会话的状态栏要不要画？ */
function stateBarOn(detail) {
  if (!detail?.id) return stateBarDefaultOn();
  let stored = null;
  try {
    stored = window.localStorage.getItem(`${STATE_BAR_KEY}:${detail.id}`);
  } catch {
    stored = null;
  }
  if (stored !== null) return stored === '1';
  return stateBarDefaultOn();
}

function setStateBarOn(detail, on) {
  if (!detail?.id) return;
  try {
    window.localStorage.setItem(`${STATE_BAR_KEY}:${detail.id}`, on ? '1' : '0');
  } catch {
    /* 同上：记不住也照样生效 */
  }
}

/** 清掉"这个会话单独设过"，让它重新听全局默认（与 clearVnStage 同一套语义）。 */
function clearStateBar(detail) {
  if (!detail?.id) return;
  try {
    window.localStorage.removeItem(`${STATE_BAR_KEY}:${detail.id}`);
  } catch {
    /* 删不掉也不影响：这次渲染已经按新默认走了 */
  }
}

/**
 * 收起 / 显示系统状态栏（消息区里那条的「收起 / 显示」按钮）。
 *
 * ★ 为什么是**只换 DOM**、不走 renderChatPanel：重渲染会 abort 当前 view signal，
 *   把用户正在看的滚动位置和展开状态全打断（与 `toggle-state` 同一个坑）。
 * ★ 为什么写 localStorage 而不是只改 DOM：用户要的是"这条会话以后就这样"，
 *   只改 DOM 的话下一条消息流式结束、整页刷新一次就弹回来了 — 那正是
 *   本项在 2026-10-13 修过的"假死开关"（见 test_sidebar_stage_switch_actually_takes_effect）。
 * ★ 状态数据一个字都不动：这里只决定画不画，`<state>` 早就在后端解析落库了。
 */
function toggleStateBar(root, btn) {
  const detail = state.detail;
  // 收起状态下点击的是 #messages 里那条 `.state-bar-collapsed` 下的「显示」按钮；
  // 展开状态下点的是 `.state-bar` 里的「收起」。两处都只翻**一个**值。
  if (!detail || !btn) return false;
  // ★ 点的是哪一边：主位上系统那条点「收起」（按当前生效值翻），
  //   让位的那条点「显示」= 这次改成系统优先（等价于"我选系统那份"）。
  const wasDeferred = btn.closest('#state-bar-collapsed')?.dataset?.deferred === '1';
  const target = wasDeferred ? true : !stateBarOn(detail);
  return setStateBarOpen(root, detail, target);
}

/**
 * 把状态栏画成**指定**状态（on=true 展开 / false 收起细条）。
 *
 * ★ 为什么单独抽出来、而不是让侧边栏开关去调 toggleStateBar：
 *   toggleStateBar 的语义是"翻转**当前生效值**"，而侧边栏开关点下去时，
 *   偏好已经被写成了新值 — 再调 toggle 就会**又翻回去**，净效果为零
 *   （实测症状：关掉开关，状态栏纹丝不动；再打开，反而收起了）。
 *   这里按显式目标值画，谁调都不会翻错方向。
 * ★ 只换 DOM、不走 renderChatPanel：重渲染会 abort 当前 view signal，
 *   把用户正在看的滚动位置和展开状态全打断。
 */
function setStateBarOpen(root, detail, on, { asDefault = false } = {}) {
  if (!detail) return false;
  const box = root.querySelector('#messages');
  if (!box) return false;
  // ★ 偏好先写：下面的重绘要按"新的生效值"算主位给谁（顺序反了会画回旧样子）。
  //   ★ asDefault：从侧边栏改的是**全局默认**，不写本会话的键（见调用方）。
  if (!asDefault) setStateBarOn(detail, on);
  // ★ 只重绘"状态区"这一块（系统那条 + 卡状态面板），不整页重渲染：
  //   整页重渲染会 abort 当前 view signal，把用户的滚动位置和展开状态全打断。
  //   ★ 为什么需要整块重绘而不是只换一个节点：两套状态栏是**互相让位**的关系，
  //     换掉其中一个必然要同时换另一个，否则会出现"两条都收起了"或"两条都在"。
  return redrawStateArea(root);
}

/**
 * 重绘消息区末尾那块"状态区"（系统状态栏 + 卡自带状态，二者互相让位）。
 *
 * ★ 单独抽出来是因为**两处**要同一份排版逻辑：首次渲染（`renderChatPanel` 的
 *   模板字符串）与点「收起 / 显示 / 展开」时的局部替换。两处各写一遍必然分叉
 *   —— 本项目踩过太多"同一根因只修一条路"。
 * ★ 为什么要整块替换：两套状态栏是**互相让位**的关系，换掉其中一个必然要同时
 *   换另一个，否则会出现"两条都收起了"或"两条都展开"的不一致画面。
 */
function renderStateArea(detail, box, existing) {
  const holder = document.createElement('div');
  holder.innerHTML = stateAreaHTML(detail);
  const fresh = Array.from(holder.children);
  if (!existing.length) {
    // 之前一条都没有（比如刚收到第一份卡状态）：追加到末尾即可
    fresh.forEach((el) => box.appendChild(el));
    return;
  }
  // 插在第一条旧节点**前面**，再把旧的全删掉 —— 顺序与原来一致，也不会留残影
  const anchor = existing[0];
  const parent = anchor.parentNode;
  fresh.forEach((el) => parent.insertBefore(el, anchor));
  existing.forEach((el) => el.remove());
}

/**
 * 把状态区按**当前偏好**原地重画一遍（不重渲染整页：那会打断滚动与展开状态）。
 *
 * ★ 只做一件很笨但可靠的事：找出现有的那几条、整块换掉。
 *   两套状态栏互相让位，只换其中一条必然出现"两条都在 / 两条都没了"。
 */
function redrawStateArea(root) {
  const detail = state.detail;
  const box = root.querySelector?.('#messages') || document.querySelector('#messages');
  if (!detail || !box) return false;
  const ids = ['state-bar', 'state-bar-collapsed', 'card-state', 'card-state-collapsed'];
  const existing = Array.from(box.children).filter((el) => ids.includes(el.id));
  renderStateArea(detail, box, existing);
  refreshSideStateBar(root, detail);
  box.scrollTop = box.scrollHeight;
  return true;
}

/**
 * 消息区末尾"状态区"的 HTML：系统状态栏 + 卡自带状态，二者互相让位。
 *
 * ★ **唯一**的排版来源：首屏渲染与后续局部重绘都调它（见 `renderStateArea`）。
 *   分成两处写死过一次就分叉 —— 首屏按新规则画、点一下又变回旧规则，是本项目
 *   反复踩过的形状。
 * ★ 优先级（用户 2026-10-20 拍板）：
 *   作者有状态且用户没单独选过系统那份 → 作者在上、系统收成细条；
 *   否则系统按自己的开关画、作者那份收成细条（两边都留入口，数据都还在）。
 */
function stateAreaHTML(detail) {
  if (!detail?.card_state?.has_value) {
    return stateBarOn(detail)
      ? stateBarHTML(detail.state, detail.state_schema, lastRawState(detail))
      : stateBarCollapsedHTML(detail);
  }
  if (authorStateFirst(detail)) {
    return cardStateHTML(detail.card_state) + stateBarDeferredHTML(detail, detail.card_state);
  }
  return (
    (stateBarOn(detail)
      ? stateBarHTML(detail.state, detail.state_schema, lastRawState(detail))
      : stateBarCollapsedHTML(detail)) + cardStateCollapsedHTML(detail.card_state)
  );
}

/**
 * 这张会话该由**谁的**状态栏占据主位？
 *
 * 用户 2026-10-20 拍板：**作者优先**（保证作者原意图）。
 * 语义与「收起 / 显示」同一条规则：本会话单独选过 → 用你选的；
 * 没选过 → 有作者状态就让位，没有就画系统那份。
 *
 * ★ 这里只回答"主位给谁"，不决定"画不画"：无论给谁，
 *   另一边都以**细条**出现（数据都在，随时能点回来）。
 */
function authorStateFirst(detail) {
  if (!detail?.id) return false;
  if (!detail?.card_state?.has_value) return false;
  let stored = null;
  try {
    stored = window.localStorage.getItem(`${STATE_BAR_KEY}:${detail.id}`);
  } catch {
    stored = null;
  }
  // 用户对**系统**状态栏做过选择（收起 / 显示）→ 尊重他
  if (stored !== null) return false;
  return true;
}

/** 侧边栏「📊 系统状态栏」开关同步成当前会话的**生效值**。 */
function refreshSideStateBar(root, detail) {
  const box = root.querySelector('#side-state');
  const input = root.querySelector('#state-bar-default');
  if (!input) return;
  // ★ 开关只在"这张卡真的会画状态栏"时才有意义：
  //   没开任何会话 / 卡里没定义 state_schema / 纯聊天模式 → 整块藏掉，
  //   否则用户会看到一个点了毫无变化的开关（不如没有）。
  const fields = Array.isArray(detail?.state_schema?.fields) ? detail.state_schema.fields : [];
  const usable = Boolean(detail?.id) && fields.length > 0 && !detail?.pure_chat;
  if (box) box.hidden = !usable;
  if (!usable) return;
  input.checked = stateBarOn(detail);
  const hint = root.querySelector('#side-state-hint');
  if (!hint) return;
  let perSession = false;
  try {
    perSession = Boolean(
      detail?.id && window.localStorage.getItem(`${STATE_BAR_KEY}:${detail.id}`) !== null,
    );
  } catch {
    perSession = false;
  }
  hint.textContent = perSession
    ? '这个会话你单独调过（消息区那条的「收起 / 显示」），以你调的为准；动上面的开关会重新跟回默认。'
    : input.checked
      ? '默认显示系统状态栏；单条上也能随时「收起」。'
      : '已默认隐藏系统状态栏 — 状态照常解析、照常注入提示词，只是不画出来。';
}

/** 收起时那一行细条：必须留一个**能点回来**的按钮，否则用户找不回状态。 */
function stateBarCollapsedHTML(detail) {
  const fields = Array.isArray(detail?.state_schema?.fields) ? detail.state_schema.fields : [];
  const st = detail?.state;
  const has = st && typeof st === 'object' && Object.keys(st).length > 0;
  const tip = fields.length
    ? `${fields.length} 个字段${has ? '，模型每轮仍在更新' : '，模型还没输出过'}`
    : '这张卡没定义状态栏格式';
  return (
    `<div class="state-bar-collapsed" id="state-bar-collapsed">` +
    `<span class="faint">📊 系统状态栏已收起（${esc(tip)}）</span>` +
    `<button class="btn link small" data-act="toggle-state-bar" ` +
    `title="重新显示系统状态栏（状态数据一直在，只是没画）">显示</button>` +
    `</div>`
  );
}

function stateBarHTML(st, schema, rawState) {
  const fields = Array.isArray(schema?.fields) ? schema.fields : [];
  const editBtn = (label, title) =>
    `<button class="btn link small" data-act="edit-state" title="${esc(title)}">${label}</button>`;
  const toggleBtn = `<button class="btn link small" data-act="toggle-state" title="展开 / 收起状态详情（默认收起，不占地方）">详情</button>`;
  // ★ 「收起」放在**每一条**状态栏上（包括空状态那条）：空状态也在 DOM 里常驻，
  //   只给"有状态"的那种挂按钮，用户会在没状态的时候找不到开关。
  const hideBtn = `<button class="btn link small" data-act="toggle-state-bar" ` +
    `title="收起系统状态栏（只影响显示；状态照常解析落库、照常注入提示词）">收起</button>`;

  // ★ 一行摘要：只放"值"，不放血条/背包那种占地方的渲染 —— 那些在详情里。
  //   用户反馈："状态栏占用的空间有点大，导致对话很小" ⇒ 默认只占一行。
  const compact = fields
    .map((f) => {
      const value = st ? st[f.name] : null;
      if (value === undefined || value === null || String(value) === '') return '';
      const label = esc(f.label || f.name);
      if (Array.isArray(value)) return `<span class="state-chip">${label} ${value.length}</span>`;
      if (typeof value === 'object') return `<span class="state-chip">${label} ${Object.keys(value).length}</span>`;
      return `<span class="state-chip">${label} ${esc(String(value))}</span>`;
    })
    .filter(Boolean)
    .join('');

  // ★ 「看作者原格式」：模型这一轮输出的 `<state>` 原文。
  //   为什么要留：状态被按 schema 解析成字段后，卡作者写的复杂/美化排版就没了，
  //   用户看复杂卡时仍然需要能看到"作者原本写的是什么样"。
  const raw = String(rawState || '').trim();
  const rawHTML = raw
    ? `<div class="state-raw"><div class="small muted">作者原格式（模型这一轮输出的
       <code>&lt;state&gt;</code> 原文，未解析）</div>
       <pre class="state-raw-pre">${esc(raw)}</pre></div>`
    : '';

  const wrap = (line, detail = '', empty = false) =>
    `<div class="state-bar${empty ? ' empty' : ''}" id="state-bar">` +
    `<div class="state-bar-line">${line}</div>` +
    (detail ? `<div class="state-bar-detail hidden">${detail}</div>` : '') +
    `</div>`;

  // ---------------- 这张卡没有定义状态栏 ----------------
  if (!fields.length) {
    // ★ 库里还有"迁移前建的老会话"（没有 schema 记录但有状态数据）：
    //   那时后端会退回旧五字段渲染，这里就不该说"未定义"（否则是界面骗人）。
    if (st && Object.keys(st).length) {
      const detail = stateBarFieldsHTML(st, schema);
      return wrap(
        `🧭 这条会话是旧版建的（当时状态栏字段是写死的），现在按旧格式显示。` +
          `${toggleBtn}${editBtn('编辑', '这条旧会话没有字段定义，直接改 JSON')}${hideBtn}`,
        detail,
      );
    }
    const howto = `想让角色有状态栏，就在卡里写 <code>extensions.hne.state_schema</code>
      （或 <code>initial_state</code>），或者在它关联的世界书里加一条名字以
      <code>[状态栏]</code> 开头的条目、正文里放一段 <code>&lt;state&gt;{…}&lt;/state&gt;</code> 示例。`;
    return wrap(
      `这张卡没有定义状态栏格式。${toggleBtn}${hideBtn}`,
      `<div class="small muted">${howto}</div>${rawHTML}${editBtn('手动填写', '模型没输出时，也可以自己先建一份')}`,
      true,
    );
  }

  // ---------------- 有字段定义、但模型还没输出过状态 ----------------
  if (!st || !Object.keys(st).length) {
    const names = fields.map((f) => f.label || f.name).join(' / ');
    return wrap(
      `🧭 还没有状态：模型每轮回复末尾输出 <code>&lt;state&gt;</code> 块后，` +
        `这里会显示 ${esc(names)}。${toggleBtn}` +
        editBtn('手动填写', '模型没输出时，也可以自己先建一份') + hideBtn,
      `<div class="small muted">字段由角色卡 / 世界书定义：${esc(names)}</div>${rawHTML}`,
      true,
    );
  }

  // ---------------- 正常：一行摘要 + 详情（详情里是原来那套完整渲染）----------------
  const line =
    `🧭 <span class="state-bar-chips">${compact}</span>` +
    `${toggleBtn}${editBtn('纠正', '模型写错了就自己改（校验规则与模型输出时同一套）')}${hideBtn}`;
  return wrap(line, `${stateBarFieldsHTML(st, schema)}${rawHTML}`);
}

/**
 * 状态栏**详情**：按 schema 把每个字段画出来（血条 / 数字 / 背包 / 任务 / 布尔）。
 *
 * ★ 这一段是第十六轮从 `stateBarHTML` 原样搬过来的 —— 探针按
 *   `#state-bar .state-hp` 与文案断言，所以类名与文案一个都不能改。
 */

/**
 * 卡作者自带的状态栏（第二状态存储的界面那半边）。
 *
 * ==================== 为什么它排在系统状态栏**前面** ====================
 * 用户 2026-10-20 拍板："卡自带的状态块优先（保证作者原意图），系统那份收起来"。
 * 所以这里画一张卡作者自己的面板；系统那条 `#state-bar` 仍然渲染 ——
 * 只是以 `#state-bar-collapsed` 的**细条**形态出现（数据一个字都没少）。
 *
 * ★ 为什么不干脆不画系统那条：它是"界面上唯一能找到状态数据、能手动纠正"的入口
 *   （2026-10-20 加「收起」时定下的原则：收起可以，消失不行）。
 * ★ 为什么字段名不做任何加工：这是**作者的**字段，我们连名字都不认识，
 *   按原样列出来并标上来源，比硬套成"HP / 背包"更诚实。
 */
function cardStateHTML(cardState) {
  const value = cardState?.value;
  const rows =
    value && typeof value === 'object'
      ? Object.keys(value)
          .slice(0, 60)
          .map((key) => {
            const raw = value[key];
            const shown =
              raw !== null && typeof raw === 'object'
                ? `<code class="card-state-json">${esc(JSON.stringify(raw))}</code>`
                : Array.isArray(raw)
                  ? esc(raw.join(' / '))
                  : esc(String(raw ?? ''));
            return `<div class="card-state-row"><span class="card-state-key">${esc(key)}</span>` +
              `<span class="card-state-val">${shown}</span></div>`;
          })
          .join('')
      : '';
  const drift = Array.isArray(cardState?.drift?.missing) ? cardState.drift.missing : [];
  const retyped = Array.isArray(cardState?.drift?.retyped) ? cardState.drift.retyped : [];
  // ★ 漂移提示只报**能确证**的两件事（字段消失 / 类型变了），不做数值偏移
  //   —— 卡状态没有 schema，数值"该往哪边算"无从定义（见后端 card_state.diff_fields）。
  const driftHTML = drift.length || retyped.length
    ? `<div class="card-state-drift small">⚠ 与上一轮相比：` +
      (drift.length ? `少了 ${esc(drift.join('、'))}` : '') +
      (drift.length && retyped.length ? '；' : '') +
      (retyped.length
        ? retyped
            .map((d) => `${esc(d.key)} 类型变了（${esc(d.was)} → ${esc(d.now)}）`)
            .join('；')
        : '') +
      `</div>`
    : '';
  return (
    `<div class="card-state" id="card-state">` +
    `<div class="card-state-head">` +
    `<span>🃏 角色卡自带状态</span>` +
    `<span class="card-state-src" title="系统原样保管、不校验、不注入提示词">${esc(cardState?.label || '')}</span>` +
    (cardState?.updates ? `<span class="faint small">已更新 ${cardState.updates} 次</span>` : '') +
    // ★ 「收起」必须存在于**面板里**，否则作者面板一旦占主位就没有出口：
    //   系统那条已经让位成细条、卡面板又收不起来 ⇒ 两条都看不到（收起可以，消失不行）。
    `<button class="btn link small" data-act="hide-card-state" ` +
    `title="切回系统状态栏占主位（作者的数据仍在，随时点回来了）">收起</button>` +
    `</div>` +
    (rows ? `<div class="card-state-body">${rows}</div>` : '') +
    driftHTML +
    `<div class="card-state-hint small faint">${esc(cardState?.hint || '')}</div>` +
    `</div>`
  );
}

/**
 * 系统状态栏占主位时，**作者那份**的形态：一条细条（点一下展开看作者的）。
 *
 * ★ 与上面那个函数对称：任何一边占主位，另一边都留一个能点回来的入口 ——
 *   这跟 2026-10-20「收起」那条教训是同一件事：收起可以，消失不行。
 */
function cardStateCollapsedHTML(cardState) {
  return (
    `<div class="card-state-collapsed" id="card-state-collapsed">` +
    `<span class="faint">🃏 角色卡自带状态（${esc(cardState?.label || '作者格式')}，` +
    `已更新 ${Number(cardState?.updates || 0)} 次）</span>` +
    `<button class="btn link small" data-act="show-card-state" ` +
    `title="展开看作者自己写的状态（只影响显示）">展开</button>` +
    `</div>`
  );
}

/**
 * 系统状态栏在"作者状态优先"时的形态：一条细提示（带「显示系统状态」按钮）。
 *
 * ★ 与用户手动「收起」那条**长得一样、语义不同**：
 *   那条是"你自己收的"，这条是"因为有作者状态，系统这份让位了"。
 *   点按钮 = 这次先看系统那份（`setStateBarOpen` 画回来，不改作者优先级）。
 */
function stateBarDeferredHTML(detail, cardState) {
  const fields = Array.isArray(detail?.state_schema?.fields) ? detail.state_schema.fields : [];
  const tip = fields.length
    ? `${fields.length} 个字段`
    : detail?.state && Object.keys(detail.state).length
      ? '旧版会话的状态'
      : '没有可显示的状态';
  return (
    `<div class="state-bar-collapsed" id="state-bar-collapsed" data-deferred="1">` +
    `<span class="faint">📊 系统状态栏让位给作者的状态栏（${esc(tip)}，数据仍在）</span>` +
    `<button class="btn link small" data-act="toggle-state-bar" ` +
    `title="临时看系统那份状态（作者的状态栏不受影响）">显示</button>` +
    `</div>`
  );
}

function stateBarFieldsHTML(st, schema) {
  const fields = Array.isArray(schema?.fields) ? schema.fields : [];
  const editBtn = (label, title) =>
    `<button class="btn link small" data-act="edit-state" title="${esc(title)}">${label}</button>`;

  // ---------------- 这张卡没有定义状态栏 ----------------
  if (!fields.length) {
    // ★ 兜底：正常情况下"没有字段定义"由 stateBarHTML 的一行摘要处理掉了；
    //   这里只在被直接调用时给一个不重复 id 的片段（绝不产生第二个 #state-bar）。
    if (st && Object.keys(st).length) {
      return `<div class="state-inner">🧭 这条会话是旧版建的（当时状态栏字段是写死的），现在按旧格式显示。
        重新新建一条会话就会按角色卡自己声明的字段显示。
        ${editBtn('编辑', '这条旧会话没有字段定义，直接改 JSON')}
      </div>`;
    }
    return `<div class="state-inner">🧭 这张角色卡没有定义状态栏格式，所以这里没有状态可显示。
      <br /><span class="small">想让角色有状态栏，就在卡里写
      <code>extensions.hne.state_schema</code>（或 <code>initial_state</code>），
      或者在它关联的世界书里加一条名字以 <code>[状态栏]</code> 开头的条目、
      正文里放一段 <code>&lt;state&gt;{…}&lt;/state&gt;</code> 示例。</span>
    </div>`;
  }

  // ---------------- 有字段定义、但模型还没输出过状态 ----------------
  if (!st || !Object.keys(st).length) {
    return `<div class="state-inner">
      🧭 还没有状态：模型每轮回复末尾输出 <code>&lt;state&gt;</code> 块后，
      这里会显示 ${esc(fields.map((f) => f.label || f.name).join(' / '))}。
      ${editBtn('手动填写', '模型没输出时，也可以自己先建一份')}
    </div>`;
  }

  const parts = [];
  for (const f of fields) {
    const name = f.name;
    const value = st[name];
    const icon = f.icon ? `${esc(f.icon)} ` : '';
    const label = esc(f.label || name);
    const type = f.type || 'text';
    if (type === 'meter') {
      const maxField = f.max_field || 'max';
      const cur = Number(value);
      const max = Number(st[maxField]);
      if (!Number.isFinite(cur) || !Number.isFinite(max) || max <= 0) continue;
      const pct = Math.max(0, Math.min(100, Math.round((cur / max) * 100)));
      const level = pct <= 25 ? 'low' : pct <= 60 ? 'mid' : 'high';
      parts.push(
        `<span class="state-item state-hp" title="${esc(
          f.description || `${f.label || name}（由模型每轮状态块更新，越界会被后端夹住）`,
        )}">` +
          `<b>${icon}${label}</b>` +
          `<span class="state-hp-track"><span class="state-hp-fill ${level}" style="width:${pct}%"></span></span>` +
          `<span class="state-hp-text">${cur} / ${max}${esc(f.unit || '')}</span></span>`,
      );
    } else if (type === 'number') {
      if (value === undefined || value === null || value === '') continue;
      parts.push(
        `<span class="state-item" title="${esc(f.description || '')}">${icon}${label} <b>${esc(String(value))}</b>${esc(f.unit || '')}</span>`,
      );
    } else if (type === 'list') {
      if (!Array.isArray(value) || !value.length) continue;
      parts.push(
        `<span class="state-item" title="${esc(f.description || '')}">${icon}${label} ` +
          value.map((item) => `<span class="state-chip">${esc(String(item))}</span>`).join('') +
          `</span>`,
      );
    } else if (type === 'tuples') {
      if (!Array.isArray(value) || !value.length) continue;
      const mark = { active: '●', done: '✔', failed: '✘' };
      parts.push(
        `<span class="state-item state-quests" title="${esc(f.description || '')}">${icon}${label} ` +
          value
            .map(
              (q) =>
                `<span class="state-quest ${esc(String(q?.status || 'active'))}">` +
                `${mark[q?.status] || '●'} ${esc(String(q?.title || ''))}</span>`,
            )
            .join('') +
          `</span>`,
      );
    } else if (type === 'flags') {
      if (!value || typeof value !== 'object' || Array.isArray(value)) continue;
      const chips = Object.entries(value)
        .map(([k, v]) => `<span class="state-chip">${esc(k)}：${esc(String(v))}</span>`)
        .join('');
      if (!chips) continue;
      parts.push(`<span class="state-item" title="${esc(f.description || '')}">${icon}${label} ${chips}</span>`);
    } else {
      if (value === undefined || value === null || String(value) === '') continue;
      parts.push(
        `<span class="state-item" title="${esc(f.description || '')}">${icon}${label} ${esc(String(value))}</span>`,
      );
    }
  }
  if (!parts.length) {
    return `<div class="state-inner">🧭 状态块已解析，但里面还没有可显示的字段。
      ${editBtn('填写', '把模型没写的字段补上')}</div>`;
  }
  parts.push(editBtn('纠正', '模型写错了就自己改（校验规则与模型输出时同一套）'));
  return (
    `<div class="state-inner" title="这些状态来自模型每轮输出的 &lt;state&gt; 块，已由后端校验并落库；字段由角色卡 / 世界书定义">` +
    parts.join('') +
    `</div>`
  );
}

/**
 * 手动纠正状态：弹一个文本框让用户改当前状态的 JSON。
 *
 * ★ 为什么值得做：模型一定会写错（HP 记错、把丢掉的钥匙又写回背包）。
 *   没有这个入口时用户只能忍着让错误一路滚下去，或者重开会话。
 * ★ 校验仍然在后端（PATCH /sessions/{id}/state 走的是与模型输出同一套 normalize），
 *   所以"人写的"不会绕过"HP 越界夹住 / 上限跳变拒绝 / 脏字段丢弃"。
 *
 * ★ 这里原先写的是 `openDialog(...)` —— chat.js 里根本没有这个函数（它叫 `modal`），
 *   于是点「纠正」抛 ReferenceError、弹窗根本不开（探针 3.1 抓到的真实 bug）。
 *   教训：整页加载/弹窗这类"点了没反应"的问题，只有真实点击的断言能发现。
 */
async function openStateEditor(root) {
  const current = state.detail?.state;
  const fields = Array.isArray(state.detail?.state_schema?.fields)
    ? state.detail.state_schema.fields
    : [];
  // ★ 骨架按**这张卡声明的字段**生成（老实现硬编码 hp/inventory/location/quests，
  //   连没声明 HP 的卡也弹出一份带 HP 的骨架 —— 字段与提示词/状态栏就对不上了）。
  const scaffold = {};
  for (const f of fields) {
    if (f.type === 'meter') {
      scaffold[f.name] = f.initial_current ?? f.initial ?? 0;
      scaffold[f.max_field || 'max'] = f.initial_max ?? 100;
    } else if (f.type === 'number') {
      scaffold[f.name] = f.initial ?? 0;
    } else if (f.type === 'list' || f.type === 'tuples') {
      scaffold[f.name] = [];
    } else if (f.type === 'flags') {
      scaffold[f.name] = {};
    } else {
      scaffold[f.name] = '';
    }
  }
  // ★ 没有状态时**也要能编辑**（以前这里直接 return，点了"手动填写"毫无反应，
  //   属于静默无操作）。给一份骨架让用户手填，保存后 PATCH 会把第一份状态写进会话。
  const skeleton = current || scaffold;
  const fieldHint = fields.length
    ? fields
        .map((f) => `${f.label || f.name}（${f.type === 'meter' ? `${f.name} + ${f.max_field || 'max'}` : f.name}）`)
        .join('、')
    : '这张卡没有定义字段，可以直接写一个 JSON 对象（保存后以后就按它显示）';
  const m = modal({
    title: current ? '纠正当前状态' : '手动建立状态',
    bodyHTML: `
      <div class="hint mb8">
        直接改这段 JSON 即可（字段：${esc(fieldHint)}）。保存后会再过一遍校验：
        越界的数值会被夹住，缺失字段沿用原值。
        ${current ? '' : '现在还没有状态，下面是一份骨架，改成你要的数值即可。'}
      </div>
      <textarea name="state" rows="14" style="width:100%;font-family:var(--mono);font-size:12px">${esc(
        JSON.stringify(skeleton, null, 2),
      )}</textarea>`,
    footHTML: `<button class="btn sec" data-close>取消</button>
               <button class="btn" id="btn-save-state">保存</button>`,
  });
  $('#btn-save-state', m.root).addEventListener('click', async () => {
    let parsed = null;
    try {
      parsed = JSON.parse($('[name=state]', m.root).value);
    } catch (err) {
      toastErr(`JSON 格式不对：${err.message}`);
      return;
    }
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
      toastErr('状态必须是一个 JSON 对象');
      return;
    }
    try {
      const res = await api.patch(`/narrative/sessions/${state.detail.id}/state`, {
        state: parsed,
      });
      m.close();
      toastOk(res?.message ? `状态已保存（${res.message}）` : '状态已保存');
      await silentReload(root);
    } catch (err) {
      toastErr(err.toDisplay ? err.toDisplay() : String(err));
    }
  });
}

function sizeComposer(el) {
  el.style.height = 'auto';
  el.style.height = Math.min(el.scrollHeight + 2, Math.max(80, window.innerHeight * 0.23)) + 'px';
}

const selectedDrafts = new WeakMap();

function suggest(root, value) {
  const input = $('#composer-input', root);
  if (!input || !state.detail || input.dataset.draftKey !== drafts.key(state.detail)) return;
  if (state.streaming || state.detail.generating) return toastWarn('等这一轮回复完成后再选行动');
  if (typeof value !== 'string' || !value.trim()) return;
  const prior = selectedDrafts.get(input);
  // 只替换刚选中且未经编辑的建议。已有手写内容留在原处。
  const base = prior?.after === input.value ? prior.before : input.value;
  const text = value.trim().slice(0, 500);
  input.value = base + (base && !base.endsWith('\n') ? '\n' : '') + text;
  selectedDrafts.set(input, { before: base, after: input.value });
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);
}

function undoSuggestion(input) {
  const prior = selectedDrafts.get(input);
  if (!prior || prior.after !== input.value) return;
  selectedDrafts.delete(input);
  input.value = prior.before;
  input.dispatchEvent(new Event('input', { bubbles: true }));
  input.focus();
}

function renderChatPanel(root, detail, previous = null) {
  const main = $('#chat-main', root);
  const pureChat = Boolean(detail.pure_chat);
  const roleplay = !pureChat &&
    detail.state_schema?.fields?.some(f => f.name === '行动建议' && f.type === 'list');
  const p = detail.provider;
  // ★ 纯聊天 = 适配层验收台：把"这一轮到底怎么被调用的"摊在头上
  //   （协议 / 模型 / 流式开关 / 备用模型），换配置之后一眼能看出差别。
  const providerLine = p && !pureChat
    ? esc(p.model_name)
    : p
    ? `${esc(p.name)} / ${esc(p.model_name)} · ${esc(PROTOCOL_LABEL[p.provider_type] || p.provider_type)} · ${
        p.stream_enabled === false ? '<b>非流式</b>' : '流式'
      }${p.fallback_provider_id ? ' · 已设备用模型' : ''}`
    : '未配置模型';
  // ★ 沉浸模式：整个对话区多一个属性，CSS 据此把舞台铺满、藏掉消息列表
  const immersive = vnImmersive(detail);
  if (immersive) main.dataset.immersive = '1';
  else delete main.dataset.immersive;
  const oldBox = previous?.id === detail.id ? $('#messages', root) : null;
  const oldInput = $('#composer-input', root);
  const focused = oldInput && document.activeElement === oldInput;
  const selection = focused && [oldInput.selectionStart, oldInput.selectionEnd];
  const frame = document.createElement('template');
  frame.innerHTML = `
    <div class="chat-head">
      <div class="chat-portrait" data-tone="${tone(detail.character_card?.name || detail.title)}">
        ${portrait(detail.character_card, esc)}
      </div>
      <div class="chat-head-main">
        <div class="chat-title" id="chat-title">${esc(detail.title)}</div>
        <div class="small muted" id="chat-sub">
          ${pureChat ? '<span class="badge info">纯聊天</span> 无角色 · ' :
            roleplay && detail.title === detail.character_card?.name ? '' : esc(detail.character_card?.name || '（角色卡已删除）') + ' · '}
          ${providerLine}
          · ${detail.round_count ?? 0} 轮
        </div>
        <!-- ★ Token 统计：把「上一轮花了多少」摊开给用户看。
             reasoning_tokens 单独列出来，是因为推理模型可能把 88% 的输出配额
             花在思考上（实测数据），不单独显示就完全看不出钱花在哪了。
             这一块每次流式结束时由 updateTokenStats() 就地更新，不重建整个面板。 -->
        <div class="small faint token-stats" id="token-stats">${tokenStatsHTML(null, detail)}</div>
      </div>
      <div class="chat-head-actions">
        ${detail.game_enabled ? '<button type="button" class="btn sm" id="game-enter">进入游戏</button>' : ''}
        <button class="btn sec sm focus-toggle" data-act="focus" title="专注阅读，按 Esc 退出" aria-label="专注阅读" aria-pressed="${document.body.classList.contains('reading-only')}">${icon('focus')}${icon('exitFocus')}</button>
        <button class="btn sec sm" data-act="reading" title="字体与配色" aria-label="字体与配色">Aa</button>
        <button class="btn sec sm" data-act="find" title="查找会话原文" aria-label="查找会话原文">${icon('search',18)}</button>
        <button class="btn sec sm" data-act="memories" title="剧情记忆、总结和向量召回">${icon('memories',17)}<span>记忆</span></button>
        <button class="btn sec sm${detail.translate?.settings?.enabled ? ' on' : ''}" data-act="translate" id="btn-translate" title="跨语言对话：原文 / 译文可切换（默认关闭，开会多花钱）">${icon('translate',17)}<span>翻译</span>${detail.translate?.settings?.enabled ? '开' : ''}</button>
        <button class="btn sec sm" data-act="export-story" aria-label="导出" title="导出故事">${icon("export",17)}<span>导出</span></button>
        <button class="btn sec sm" data-act="prompt" title="看看这一轮到底给模型发了什么">${icon('prompt',17)}<span>提示词</span></button>
        ${detail.vn ? `<button class="btn sec sm${vnStageOn(detail) ? ' on' : ''}" data-act="vn-stage" id="btn-vn-stage" title="立绘舞台：背景 + 立绘 + 台词框（表情跟着状态栏变）">🎭 舞台${vnStageOn(detail) ? '开' : '关'}</button>` : ''}
        ${
          detail.vn && vnStageOn(detail)
            ? `<button class="btn sec sm${immersive ? ' on' : ''}" data-act="vn-immersive" id="btn-vn-immersive"
                 title="沉浸模式：舞台铺满整个对话区、暂时藏起消息列表（历史消息点一下就能回来）">${
                   immersive ? '沉浸中' : '沉浸'
                 }</button>`
            : ''
        }
        <button class="btn sec sm" data-act="settings" aria-label="会话设置" title="会话设置">${icon("settings",17)}<span>设置</span></button>
        <button class="btn sec sm" data-act="refresh" aria-label="刷新" title="刷新">${icon("refresh",17)}</button>
      </div>
    </div>

    <div id="chat-alerts">${detail.warnings?.length ? alertsHTML(detail.warnings) : ''}</div>

    ${pureChat ? '' : branchBarHTML(detail)}

    ${pureChat ? '' : summaryBannerHTML(detail)}

    ${pureChat ? '' : vnStageHTML(detail)}
    ${roleplay ? `<section class="rp-hero" data-session="${detail.id}" hidden></section>` : ''}

    <!-- ★ 第十六轮：状态条挪到**消息区末尾**（= 最新那条回复的下方），
         并且默认只占一行 — 用户反馈"顶部那个框太大，把对话挤小了"。
         ★ 2026-10-20：加了「收起」。收起时渲染的是一条细提示
         .state-bar-collapsed（带「显示」按钮）而不是什么都不画 —
         什么都不画的话用户既找不到状态、也点不到「纠正 / 手动填写」。
         ★ 注意：这段在**模板字符串里**，绝不能出现反引号，否则会把
           后面的插值表达式变成真代码、把整段 HTML 变成普通字符串 —
           表现：页面某块整个消失 / 控制台报 "xxx is not defined"。
         首屏就按生效值决定画哪一种，避免"先画出来再闪一下消失"。 -->
    <div class="messages" id="messages">${oldBox ? '' : renderMessages(detail)}${pureChat ? '' : stateAreaHTML(detail)}</div>
    ${pendingReplyHTML(detail)}
    ${generatingHTML(detail)}
    <button class="btn sec sm scroll-bottom hidden" data-act="scroll-bottom">↓ 回到最新</button>

    ${roleplay ? '<section class="rp-choices" aria-label="行动建议"></section>' : ''}
    <div class="composer">
      <textarea id="composer-input" rows="2"
        aria-label="输入消息" placeholder="${pureChat ? '输入消息…' : '写下你的回应…'}"></textarea>
      <div class="composer-side">
        <!-- ★ data-act 不能少：sendMessage 是靠 #chat-main 上的**委托监听器**
             根据 button[data-act] 分发的。少了这个属性，点「发送」会毫无反应
             （而且不报错）—— 这正是浏览器探针抓出来的问题。 -->
        ${p
          ? `<button class="btn" id="btn-send" data-act="send" disabled>发送 ${icon("send",16)}</button>`
          : '<button class="btn" id="btn-send" data-act="connect">配置模型</button>'}
        <button class="btn sec hidden" id="btn-stop" data-act="stop">停止</button>
      </div>
    </div>
    <div class="composer-hint small faint">
      ${p ? `<span class="key-help">Enter 发送　·　Shift + Enter 换行</span>
        <span>上下文预算：窗口 ${p.context_window} / 最大输出 ${p.max_tokens}（<strong>含思考过程</strong>）</span>`
        : '<span>可先写草稿，配置模型后再发送。</span>'}
    </div>
  `;

  if (oldBox) {
    const slot = frame.content.querySelector('#messages');
    // 普通收尾只补新气泡，保留已经展开的思考、翻译选择和历史富文本。
    const old = new Map(previous.messages.map(m => [m.id, m]));
    const nodes = new Map([...oldBox.querySelectorAll(':scope > .msg[data-id]')].map(n => [Number(n.dataset.id), n]));
    const content = document.createDocumentFragment();
    if (detail.messages_truncated) {
      const more = document.createElement('button');
      more.className = 'btn sec sm';
      more.dataset.act = 'earlier';
      more.textContent = `加载更早消息（已显示 ${detail.messages.length} / ${detail.messages_total}）`;
      content.appendChild(more);
    }
    for (const [index, m] of detail.messages.entries()) {
      const node = nodes.get(m.id);
      if (node && !node.matches('.pending,.failed,.aborted,[data-rewriting]') &&
          JSON.stringify(old.get(m.id)) === JSON.stringify(m)) {
        content.appendChild(node);
      } else {
        const t = document.createElement('template');
        t.innerHTML = renderMessages({ messages: [m], previousUser: forkableAt(detail.messages, index) });
        content.appendChild(t.content);
      }
    }
    slot.prepend(content);
  }
  main.replaceChildren(frame.content);
  let gameArt;
  if (detail.game_enabled) {
    const entry = $('#game-enter', main);
    entry.disabled = true;
    gameArt = import('hne/game').then(({ mountGame }) => {
      if (!entry.isConnected) return;
      entry.disabled = false;
      return mountGame(main, detail, {
        resume: !!oldBox, signal: activeSignal,
        refresh: () => { if (entry.isConnected) void silentReload(root); },
      });
    }).catch(() => {
      if (!entry.isConnected) return;
      entry.textContent = '游戏加载失败，点击重试';
      entry.disabled = false;
      entry.onclick = () => openSession(root, detail.id, activeSignal);
    });
  }
  const composer = $('#composer-input', root);
  composer.dataset.draftKey = drafts.key(detail);
  composer.value = drafts.read(composer.dataset.draftKey)?.text ?? '';
  sizeComposer(composer);
  if (focused && oldBox) {
    composer.focus({ preventScroll: true });
    composer.setSelectionRange(...selection);
  }
  $('#btn-send', root).disabled = state.streaming || (Boolean(p) && !composer.value.trim());
  if (roleplay) {
    const host = $('.rp-choices', main);
    composer.placeholder = '选一项再改写，或直接写下你的对白和行动…';
    import('hne/roleplay').then(({ mountRoleplay }) => {
      if (!host.isConnected) return;
      return mountRoleplay(main, detail, {
        gameArt,
        choose: value => suggest(root, value),
        undo: () => undoSuggestion(composer),
        signal: activeSignal,
      });
    }).catch(() => {
      if (host.isConnected) host.textContent = '建议面板加载失败，仍可在下方自由输入。';
    });
  }
  const box = $('#messages', root);
  if (box) box.scrollTop = roleplay && detail.messages.length === 1 ? 0 : box.scrollHeight;
  // 侧边栏的"显示选项"跟着这次渲染同步（没有 VN 舞台时整块藏起来）
  refreshSideVn(root, detail);
  // ★ 状态栏开关也要在每次打开/刷新会话时回填成**这个会话的生效值**，
  //   否则侧边栏会一直显示上次那个会话的勾选状态（看起来像"开关不管事"）。
  refreshSideStateBar(root, detail);
}

function alertsHTML(list) {
  return list.map((t) => `<div class="alert warn" style="margin:10px 16px">⚠ ${esc(t)}</div>`).join('');
}

/* ==================================================================
   VN 舞台（角色卡立绘）
   ★ 数据全部由**后端**算好（`detail.vn`）：现在该显示哪张立绘、表情叫什么、
     有哪些可选表情，都是 `app/narrative/vn.py` 按"状态栏里的表情字段"算出来的。
     前端只画 —— 这样"表情 → 立绘"的规则只有一份，探针也能直接断言。
   ★ 开关状态存在浏览器本地（按会话记）：这是**看的方式**，不是数据，
     所以不落库、也不该占一次 PATCH。
   ================================================================== */
const VN_STAGE_KEY = 'hne_vn_stage';
//: 全局默认：没有为某个会话单独设过时，用这个值决定要不要显示立绘舞台。
//  ★ 为什么不做成后端设置：它跟 `hne_chat_size` 一样只是"看的方式"，
//    与数据/计费/模型行为都无关，落库反而多一次请求和一张表。
const VN_STAGE_DEFAULT_KEY = 'hne_vn_stage_default';

/** 全局默认开不开（默认开：卡既然声明了 VN，就先让用户看到效果）。 */
function vnStageDefault() {
  try {
    return window.localStorage.getItem(VN_STAGE_DEFAULT_KEY) !== '0';
  } catch {
    return true;
  }
}

function setVnStageDefault(on) {
  try {
    window.localStorage.setItem(VN_STAGE_DEFAULT_KEY, on ? '1' : '0');
  } catch {
    /* 隐私模式下记不住，本次仍然生效 */
  }
}

function vnStageOn(detail) {
  if (!detail?.vn) return false;
  let stored = null;
  try {
    stored = window.localStorage.getItem(`${VN_STAGE_KEY}:${detail.id}`);
  } catch {
    stored = null;
  }
  // 这个会话单独设过 → 以它为准（用户的显式选择永远最大）
  if (stored !== null) return stored === '1';
  // 没设过 → 用侧边栏那个默认开关
  return vnStageDefault();
}

/** 把侧边栏那块"显示选项"同步成当前会话的状态（没有 VN 就整块藏起来）。 */
function refreshSideVn(root, detail) {
  const box = root.querySelector('#side-vn');
  if (!box) return;
  if (!detail?.vn) {
    box.hidden = true;
    return;
  }
  box.hidden = false;
  const input = box.querySelector('#vn-stage-default');
  const on = vnStageOn(detail);
  if (input) input.checked = on;
  // 沉浸模式只在"舞台开着"时有意义：舞台关了就把这一行禁掉，避免出现
  // "沉浸模式开着但什么都没有"的迷惑状态。
  const immersiveInput = box.querySelector('#vn-immersive');
  if (immersiveInput) {
    immersiveInput.checked = vnImmersive(detail);
    immersiveInput.disabled = !on;
    immersiveInput.closest('.side-util-row')?.classList.toggle('disabled', !on);
  }
  const hint = box.querySelector('#side-vn-hint');
  if (hint) {
    let perSession = false;
    try {
      perSession = window.localStorage.getItem(`${VN_STAGE_KEY}:${detail.id}`) !== null;
    } catch {
      perSession = false;
    }
    hint.textContent = perSession
      ? '这个会话你单独调过，以你调的为准（点这里的开关、或用顶栏「🎭 舞台」，都能跟回默认）。'
      : on
        ? '默认显示立绘与背景；单个会话可用顶栏「🎭 舞台」临时关掉。'
        : '已默认隐藏立绘舞台 —— 角色照常对话，只是不显示画面。';
  }
}

function setVnStage(detail, on) {
  try {
    window.localStorage.setItem(`${VN_STAGE_KEY}:${detail.id}`, on ? '1' : '0');
  } catch {
    /* 隐私模式下 localStorage 可能不可用：舞台照常显示，只是记不住开关 */
  }
}

/**
 * 清掉「这个会话单独设过」的立绘舞台选择，让它重新听**全局默认**的。
 *
 * ★ 为什么必须存在（2026-10-13 的真实反馈："图中按钮失效了，点不了"）：
 *   侧边栏那个开关写的是全局默认，而生效值优先读按会话存的键 ——
 *   对有单独设置的会话，点侧边栏开关只改了一个**不生效**的值，
 *   界面于是立刻弹回原位（真实浏览器 + 真实鼠标事件复现）。
 *   清掉这一项之后，那次点击才真的落到画面上；提示文案里承诺的
 *   "跟回默认"也正是这个动作。
 *
 * ★ 与 `setVnStage` 的分工：顶栏 🎭 舞台 = 为**这个会话**临时覆盖（写）；
 *   侧边栏开关 = 改**全局默认**并让本会话跟回它（清）。两者语义不重叠。
 */
function clearVnStage(detail) {
  if (!detail?.id) return;
  try {
    window.localStorage.removeItem(`${VN_STAGE_KEY}:${detail.id}`);
  } catch {
    /* 隐私模式下 localStorage 不可用：本次仍然按刚写的默认值渲染 */
  }
  // 沉浸模式是"舞台的从属状态"（舞台都关了还沉浸着，会剩一个空对话框）：
  // 跟回默认时一并清掉。★ 不清会有个很突然的后果：用户把默认关着、这次点开，
  // 而本会话存着 immersive=1 → 一点开关就直接被丢进沉浸模式（消息列表全没了）。
  // 清掉之后，语义是"这个会话的画面选项全部回到默认"，不会再翻出隐藏的旧偏好。
  try {
    window.localStorage.removeItem(`${VN_IMMERSIVE_KEY}:${detail.id}`);
  } catch {
    /* 同上 */
  }
}

//: VN 沉浸模式（把舞台铺满整个对话区、藏掉消息列表），按会话记忆，默认关。
//  ★ 为什么默认关而不是"开了舞台就沉浸"：沉浸模式下看不到历史消息，
//    对第一次用的人太激进；但用户点一下就能进，且进过之后会记住。
const VN_IMMERSIVE_KEY = 'hne_vn_immersive';

function vnImmersive(detail) {
  if (!detail?.vn || !vnStageOn(detail)) return false;
  try {
    return window.localStorage.getItem(`${VN_IMMERSIVE_KEY}:${detail.id}`) === '1';
  } catch {
    return false;
  }
}

function setVnImmersive(detail, on) {
  try {
    window.localStorage.setItem(`${VN_IMMERSIVE_KEY}:${detail.id}`, on ? '1' : '0');
  } catch {
    /* 同上 */
  }
}

function vnStageHTML(detail) {
  const vn = detail?.vn;
  if (!vn || !vnStageOn(detail)) return '';
  const position = ['left', 'center', 'right'].includes(vn.position) ? vn.position : 'center';
  const dim = Math.max(0, Math.min(80, Number(vn.background_dim ?? 20))) / 100;
  const scale = Math.max(0.3, Math.min(2, Number(vn.sprite_scale ?? 1)));
  // 台词框显示**最后一句角色台词**（最后一条 assistant 消息）；
  // 还没有台词时给一句提示，而不是空白框。
  const lines = (detail.messages || []).filter((m) => m.role === 'assistant');
  const last = lines[lines.length - 1];
  const line = last ? String(last.content || '').trim() : '';
  const dialogue = line || '（还没有台词 —— 在下面说一句话让角色开口）';
  const sprite = vn.sprite_url
    ? `<img class="vn-sprite" src="${esc(vn.sprite_url)}" alt="立绘"
            style="--vn-scale:${scale}" />`
    : `<div class="vn-no-sprite">这张卡没有可用的立绘<br /><span class="small faint">（地址写坏了？在角色卡编辑里能看到原因）</span></div>`;
  const mood = vn.expression
    ? `<span class="vn-mood" title="表情来自状态栏字段：${esc(vn.expression_field)}">${esc(vn.expression)}</span>`
    : '';
  const warn = vn.warnings?.length
    ? `<div class="vn-warn">⚠ ${vn.warnings.map((w) => esc(w)).join('；')}</div>`
    : '';
  return `
    <div class="vn-stage pos-${position}" id="vn-stage">
      ${
        vn.background
          ? `<img class="vn-bg" src="${esc(vn.background)}" alt="" />
             <div class="vn-bg-dim" style="--vn-dim:${dim}"></div>`
          : ''
      }
      ${sprite}
      ${vn.show_name ? `<div class="vn-nameplate">${esc(vn.name || '')}${mood}</div>` : ''}
      ${
        vnImmersive(detail)
          ? '<button class="vn-exit" data-act="vn-immersive" title="退出沉浸模式（恢复消息列表）">✕ 退出沉浸</button>'
          : ''
      }
      <div class="vn-line">${esc(dialogue.slice(0, 1200))}${line.length > 1200 ? '…' : ''}</div>
      ${warn}
    </div>`;
}

/**
 * Token 统计条的 HTML。
 *
 * @param usage 最近一轮的模型用量（来自 SSE 的 done 事件；null 表示还没聊过）
 * @param detail 会话详情（用它显示累计值）
 *
 * ★ 为什么"累计"和"本轮"要分开显示？
 *   累计值包含全部历史（会随对话无限增长，且删消息后会重算），
 *   而"本轮"才是用户刚刚为这一次点击付的钱 —— 后者才是排查成本问题的依据。
 */
function tokenStatsHTML(usage, detail) {
  const counts = `<span title="历史为保留消息估算之和。累计为本线启用统计以来已保存回复的模型上报量，含已撤回回复，不含另行翻译、总结和图片。">历史约 ${detail?.history_tokens ?? 0} · 对话累计上报 ${detail?.reported_tokens ?? 0} token</span>`;
  if (!usage) return counts;
  const parts = [
    `本轮 输入 ${usage.prompt_tokens || 0}`,
    `输出 ${usage.completion_tokens || 0}`,
  ];
  if (usage.reasoning_tokens) {
    parts.push(
      `<span style="color:var(--warn)" title="思考也算在输出配额里（实测推理模型可能占 80% 以上）">其中思考 ${usage.reasoning_tokens}</span>`,
    );
  }
  parts.push(`合计 ${usage.total_tokens || 0}`);
  return `${parts.join(' · ')} ｜ ${counts}`;
}

/** 流式结束后就地更新统计条（不重建面板，避免打断用户正在看的滚动位置）。 */
function updateTokenStats(root, usage, detail) {
  const box = $('#token-stats', root);
  if (!box) return;
  box.innerHTML = tokenStatsHTML(usage, detail ?? state.detail);
}

/**
 * 组装 consumeStream 需要的回调（发消息与重新生成共用一份）。
 *
 * ★ 抽出来是为了避免两条流式路径各写一遍、然后各自演化 ——
 *   这个项目已经因为"预览与真实请求走两条路径"踩过一次坑（见 pitfalls 第 15 条）。
 */
async function renderStream(root, bubble, response, id, revision, controller) {
  const handlers = streamHandlers(root, bubble);
  const guarded = Object.fromEntries(Object.entries(handlers).map(([name, fn]) =>
    [name, data => { if (stillHere(id, revision) && controller === streamController) fn(data); }]));
  try {
    await consumeStream(response, guarded);
  } finally {
    flushDelta(bubble);
  }
}

function streamHandlers(root, bubble) {
  return {
    onMeta: (data) => {
      // ★ 输入侧翻译发生在"流开始之前"（后端先落用户消息再生成），
      //   所以第一个事件到了就说明那一步已经过去，把提示收掉换回"生成中"。
      clearTranslating(bubble);
      setMeta(root, data);
    },
    onNotes: (data) => showNotes(root, data.notes || []),
    onReason: (delta) => appendReasoning(bubble, delta),
    onDelta: (delta) => appendDelta(root, bubble, delta),
    // ★ 正文已经流完了，但译文还要等**一次完整的模型调用**（实测好几秒）。
    //   不提示的话用户看完外语原文就干等，以为界面卡住了（真实反馈）。
    onTranslating: (data) => showTranslating(bubble, data.lang, data.direction),
    onImageStart: (data) => {
      showImageGenerating(bubble, data?.count);
      scrollBottom(root, false);
    },
    onImage: (data) => {
      clearImageGenerating(bubble);
      putImages(bubble, data?.images);
      if (bubble && data?.error) {
        bubble.insertAdjacentHTML('beforeend', `<div class="msg-warn">⚠ ${esc(data.error)}</div>`);
      }
      scrollBottom(root, false);
    },
    onDone: (data) => {
      flushDelta(bubble);
      clearTranslating(bubble);
      clearImageGenerating(bubble);
      finishBubble(bubble, data);
      // ★ 记下来：silentReload 会重建头部，统计条要能补回来
      state.usage = data.usage || null;
      updateTokenStats(root, state.usage);
    },
    onError: (data) => {
      flushDelta(bubble);
      clearTranslating(bubble);
      failBubble(bubble, data);
      // ★ 必须**再弹一次 toast**：失败气泡会在下面的 silentReload 里被服务端数据
      //   重建掉，用户只看到"闪了一下就没了" —— 真实反馈就是"点了分支，AI 像没反应"。
      //   全程没有任何提示时，用户只会以为功能坏了。
      toastErr(data?.message || '生成失败');
    },
  };
}

/**
 * 在气泡的标题行上显示「正在翻译…」。
 *
 * ★ 为什么要有它：翻译中间件是**同步**跑在流末尾的（`engine.py::translate_reply`），
 *   用户看到最后一个字之后会有几秒"什么都没发生" —— 这段等待必须可见。
 * ★ 用真实 DOM 节点而不是 CSS `content`：探针要能断言到这句话。
 */
function showTranslating(bubble, lang, direction) {
  if (!bubble) return;
  bubble.classList.add('translating');
  const role = bubble.querySelector('.msg-role');
  if (!role) return;
  let hint = role.querySelector('.tr-hint');
  if (!hint) {
    hint = document.createElement('span');
    hint.className = 'tr-hint';
    role.appendChild(hint);
  }
  const where = direction === 'input' ? '你的输入' : '回复';
  hint.textContent = `🌐 正在翻译${where}成${lang || '目标语言'}…`;
}

/** 收掉「正在翻译…」提示（译好了 / 出错 / 开始生成 都要收）。 */
function clearTranslating(bubble) {
  if (!bubble) return;
  bubble.classList.remove('translating');
  bubble.querySelector('.tr-hint')?.remove();
}

// 默认美化当前页。数据以原文为准，切换显示不请求模型、不修改消息。
function paintRegexView(bubble, item) {
  const body = bubble.querySelector('.msg-body');
  if (!body || !item?.html) return;
  if (body.dataset.regexView === '1' && regexViewCache.get(bubble)?.html === item.html) return;
  // 切到译文时保留译文，不允许迟到的显示层结果覆盖它。
  if (bubble.dataset.showing === 'translation') return;
  body.dataset.regexView = '1';
  body.dataset.rawContent = item.raw;
  body.dataset.richMounted = '1';
  mountRich(body, item.html, {
    char: state.detail?.character_card?.name || '',
    user: authSession.user?.username || '',
    keepProseLineBreaks: true,
  });
}

function unpaintRegexView(bubble) {
  const body = bubble.querySelector('.msg-body');
  if (body?.dataset.regexView !== '1') return;
  body.textContent = body.dataset.rawContent ?? '';
  delete body.dataset.regexView;
  delete body.dataset.rawContent;
  delete body.dataset.richMounted;
}

function syncRegexViewButton(bubble) {
  const btn = bubble.querySelector('[data-act="regex-view"]');
  if (!btn) return;
  const shown = bubble.querySelector('.msg-body')?.dataset.regexView === '1';
  btn.innerHTML = shown ? icon('hiddenEye',14) + '原文' : icon('eye',14) + '美化';
  btn.title = shown ? '切回模型原文' : '按预设美化正文';
}

async function autoBeautify(root, page, before) {
  const detail = state.detail;
  if (!detail?.regex_view?.display_count) return;
  const rows = page || detail.messages.slice(-200);
  if (!rows.length) return;
  const signal = pageRequest?.signal;
  const target = new Map(rows.filter(m => m.role === 'assistant').map(m => [m.id, m.content]));
  if (!target.size) return;
  let result;
  try {
    result = await api.get(`/narrative/sessions/${detail.id}/regex-view`,
      { limit: rows.length, before_id: before }, { signal });
  } catch (err) {
    if (!signal?.aborted && state.detail === detail) console.warn('默认美化未完成，可在消息下重试', err.status);
    return;
  }
  if (signal?.aborted || state.detail !== detail) return;
  const matches = new Map(result.items.map(item => [item.message_id, item]));
  for (const bubble of $$('#messages .msg.assistant[data-id]', root)) {
    const id = Number(bubble.dataset.id);
    if (!target.has(id)) continue;
    const item = matches.get(id);
    if (item && item.raw !== target.get(id)) continue;
    if (!item) {
      unpaintRegexView(bubble);
      regexViewCache.delete(bubble);
    } else {
      if (!regexViewRawChoice.has(id)) paintRegexView(bubble, item);
      regexViewCache.set(bubble, { html: item.html, raw: item.raw });
    }
    syncRegexViewButton(bubble);
  }
}

async function showRegexView(root, btn) {
  const bubble = btn.closest('.msg');
  const id = Number(bubble?.dataset.id);
  const detail = state.detail;
  if (!id || !detail) return;
  const body = bubble.querySelector('.msg-body');
  if (body.dataset.regexView === '1') {
    unpaintRegexView(bubble);
    regexViewRawChoice.add(id);
    syncRegexViewButton(bubble);
    return;
  }
  const restore = buttonLoading(btn, '渲染中');
  try {
    let item = regexViewCache.get(bubble);
    if (!item) {
      const { data, message } = await api.getRaw(
        `/narrative/sessions/${detail.id}/messages/${id}/regex-view`, null, { signal: pageRequest?.signal });
      if (!bubble.isConnected || detail !== state.detail) return;
      if (!data?.html || data.html === data.raw) {
        toastWarn(message || '这条消息没有匹配的美化规则。');
        return;
      }
      item = { html: data.html, raw: data.raw };
      regexViewCache.set(bubble, item);
      if (message) toastOk(message);
    }
    if (bubble.dataset.showing === 'translation') {
      const toggle = $('[data-act=toggle-translation]', bubble);
      if (toggle) toggleTranslation(toggle);
    }
    regexViewRawChoice.delete(id);
    paintRegexView(bubble, item);
  } catch (err) {
    if (bubble.isConnected && err.name !== 'AbortError') toastErr(err.toDisplay?.() || err.message);
  } finally {
    restore();
    syncRegexViewButton(bubble);
  }
}

/**
 * 逐条翻译：把**这一条**消息译成面板里设定的目标语言（开场白也可以）。
 *
 * ★ 不走 autoReload、只改这一条气泡：整页重渲染会 abort 当前 view signal，
 *   把用户正在看的滚动位置和展开状态全打断（本项目的已知坑）。
 * ★ 后端会把"跳过/失败"的原因放在响应壳的 message 里（例如"这条看起来已经是简体中文"），
 *   这里必须如实弹出来 —— 点了没反应是最糟的体验。
 * ★ 两份文本都留在 DOM 里（`dataset.altText`），切换仍是纯前端。
 */
async function translateOneMessage(root, btn) {
  const bubble = btn.closest('.msg');
  const id = Number(bubble?.dataset.id);
  const sessionId = state.sessionId;
  if (!bubble || !id || !sessionId) return;

  // ★ 必须用 rawBodyText：分段渲染过的消息 textContent 拼出来的不是原文
  //   （卡片里的标签被清洗过），拿它当"原文"翻译会让译文对不上原文。
  const body = bubble.querySelector('.msg-body');
  const original = rawBodyText(body);
  btn.disabled = true;
  showTranslating(bubble, state.detail?.translate?.settings?.target_lang, 'reply');
  try {
    const envelope = await api.postRaw(
      `/narrative/sessions/${sessionId}/messages/${id}/translate`,
    );
    clearTranslating(bubble);
    const translation = envelope?.data?.message?.translation;
    if (!translation?.text) {
      // 没有译文 = 被跳过了（已有译文 / 已经是目标语言 / 太长 / 没配模型）⇒ 如实说
      toastErr(envelope?.message || '这条没有可翻译的内容');
      return;
    }
    // ★ 与 altTextAttrs 同一判据：卡片与分段消息不覆盖正文，否则 iframe 和分段一起没掉。
    if (body && !needsRichRender(original)) {
      unpaintRegexView(bubble);
      syncRegexViewButton(bubble);
      bubble.dataset.altText = original;
      bubble.dataset.showing = 'translation';
      body.textContent = translation.text;
    }
    if (!bubble.querySelector('[data-act="toggle-translation"]')) {
      bubble.insertAdjacentHTML(
        'beforeend',
        translationChipHTML({ translation, content: original }),
      );
    }
    toastOk(envelope?.message || '翻译完成');
  } catch (err) {
    clearTranslating(bubble);
    toastErr(err?.toDisplay ? err.toDisplay() : String(err));
  } finally {
    btn.disabled = false;
  }
}

/* ==================================================================
   消息级操作：复制 / 编辑 / 撤回 / 重新生成
   ================================================================== */

/**
 * 从一条消息的 `.msg-body` 取**模型原文**。
 *
 * ★ 为什么不直接 `textContent`：消息被渲染成富文本后，body 里要么是
 *   iframe（读不到内容），要么是切成好几段的 div（`textContent` 会把
 *   卡片里被清洗掉标签的文字也拼进来，顺序也对不上原文）。
 *   所以渲染前一律把原始文本存进 `dataset.rawContent`，这里优先读它；
 *   没渲染过的消息没有这个字段，自然回落到 `textContent`。
 */
function rawBodyText(body) {
  if (!body) return '';
  const raw = body.dataset.rawContent;
  return typeof raw === 'string' && raw ? raw : body.textContent || '';
}

/** 从被点的按钮找到它所在的那条消息（data-id 是后端消息 id）。 */
function msgOf(btn) {
  const node = btn.closest('.msg');
  if (!node) return null;
  return {
    id: Number(node.dataset.id),
    role: node.classList.contains('user') ? 'user' : 'assistant',
    content: rawBodyText(node.querySelector('.msg-body')),
  };
}

/** 复制一条消息的正文。 */
async function copyMessage(btn) {
  const msg = msgOf(btn);
  if (!msg?.content) return;
  try {
    await navigator.clipboard.writeText(msg.content);
    toastOk('已复制到剪贴板');
  } catch {
    // 无头浏览器 / 非 https 环境下 clipboard API 可能不可用，退回到旧办法
    const ta = document.createElement('textarea');
    ta.value = msg.content;
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand?.('copy');
    ta.remove();
    ok ? toastOk('已复制到剪贴板') : toastErr('复制失败，请手动选中文本');
  }
}

/** 编辑并重新生成，成功时才改变历史。 */
async function openEditDialog(root, signal, msg) {
  if (!msg) return;
  const id = state.sessionId;
  const revision = navigation;
  const m = modal({
    title: '编辑这条消息',
    width: 'wide',
    bodyHTML: `
      <div class="alert warn">
        新回复生成成功后会<strong>替换这轮问答并删除后续剧情</strong>。失败或中途停止时保留原对话。
      </div>
      <div class="field">
        <label>你说的话</label>
        <textarea name="content" rows="5">${esc(msg.content)}</textarea>
      </div>`,
    footHTML: `<button class="btn sec" data-close>取消</button>
               <button class="btn" id="btn-save-edit">保存并重新生成</button>`,
  });

  const input = $('[name=content]', m.root);
  input.focus();
  input.setSelectionRange(input.value.length, input.value.length);

  const save = async () => {
    const content = (input.value || '').trim();
    if (!content) {
      toastErr('内容不能为空');
      return;
    }
    if (!stillHere(id, revision) || state.streaming) return;
    m.close();
    const bubble = appendMessage(root, { role: 'assistant', content: '', pending: true });
    await regenerateMessage(root, signal, null, bubble, { id: msg.id, content });
  };

  $('#btn-save-edit', m.root).addEventListener('click', save);
  // Ctrl/Cmd + Enter 快速保存（文本域里 Enter 是换行，不能直接提交）
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      save();
    }
  });
}

/** 撤回最后一轮：删掉最后一条用户消息及之后的内容，并把原话放回输入框。 */
async function retractMessage(root, signal, msg) {
  if (!msg) return;
  const id = state.sessionId;
  const revision = navigation;
  const ok = await confirmDialog({
    title: '撤回这一轮',
    message:
      `会删除你说的话以及之后角色的回复（共若干条），无法恢复。\n\n` +
      `撤回后这句话会放回输入框，你可以改了再发。`,
    confirmText: '撤回',
    danger: true,
  });
  if (!ok || !stillHere(id, revision)) return;

  try {
    const res = await api.post(`/narrative/sessions/${id}/messages/${msg.id}/retract`);
    if (!stillHere(id, revision)) return;
    toastOk(`已撤回（删除了 ${res.deleted_messages} 条消息）`);
    await openSession(root, id, signal);
    await refreshSessions(root, signal);
    if (!stillHere(id, revision + 1)) return;
    // 把原话放回输入框：撤回之后十有八九是要改一改再发
    const input = $('#composer-input', root);
    if (input && res.retracted_content) {
      input.value = res.retracted_content;
      input.dispatchEvent(new Event('input', { bubbles: true }));
      input.focus();
    }
  } catch (err) {
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
  }
}

/**
 * 重新生成某一条回复。
 *
 * ★ 与"撤回后重发"的区别：不会多出一条重复的用户消息，
 *   提示词里的历史与上一轮完全一致（见后端 …/regenerate 的说明）。
 * ★ 会删掉这条回复**之后**的内容 —— 那些内容是接着它写的，留着会前后矛盾。
 *   如果它后面确实还有内容，先让用户确认（这和撤回一样是破坏性操作）。
 */
async function regenerateMessage(root, signal, msg, bubbleOverride, edit = null) {
  if (state.streaming || signal?.aborted || !state.detail || state.detail.id !== state.sessionId) return;
  const id = state.sessionId;
  const revision = navigation;
  if (!state.sessionId) return;
  // 编辑走独立的改写接口，分叉或续写才会默认使用最后一条提问。
  const useLastUser = !msg || !msg.id;

  // 这条回复之后还有消息吗？有的话必须先确认（会一起删掉）
  const box = $('#messages', root);
  const nodes = Array.from(box?.querySelectorAll('.msg') || []);
  const index = useLastUser ? -1 : nodes.findIndex((el) => Number(el.dataset.id) === msg.id);
  const followerCount = index >= 0 ? nodes.length - index - 1 : 0;

  if (followerCount > 0) {
    const go = await confirmDialog({
      title: '重新生成这条回复',
      message:
        `新回复生成成功后将替换原回复，并删除后续 ${followerCount} 条消息。失败时保留原剧情。\n\n` +
        `用户消息本身不会被改动，也不会多出一条重复的发言。`,
      confirmText: '生成成功后替换',
      danger: true,
    });
    if (!go) return;
  }

  // ★ 目标气泡优先用调用方传进来的：
  if (!stillHere(id, revision) || state.streaming) return;
  const bubble = bubbleOverride || nodes[index];
  if (!bubble) return;
  // 就地变成"生成中"，而不是先删再插（避免闪烁）
  bubble.dataset.rewriting = '1';
  bubble.classList.add('pending');
  bubble.classList.remove('failed');
  bubble.querySelector('.msg-reason')?.classList.add('hidden');
  // 旧的按钮先摘掉：重新生成结束后 finishBubble 会按新的消息 id 重新补上
  bubble.querySelector('.msg-actions')?.remove();
  const body = bubble.querySelector('.msg-body');
  if (body) body.textContent = '';
  bubble.querySelectorAll('.msg-error, .msg-warn').forEach((el) => el.remove());

  state.streaming = true;
  const actions = $('.rp-choices', root);
  if (actions) actions.hidden = true;
  const sendBtn = $('#btn-send', root);
  const stopBtn = $('#btn-stop', root);
  if (sendBtn) sendBtn.disabled = true;
  stopBtn?.classList.remove('hidden');

  clearTimeout(generatingTimer);
  const controller = new AbortController();
  streamController = controller;
  try {
    // ★ 路径里绝不能出现 undefined/null：那个会话已经被删掉时，
    //   模板串会拼出 `…/sessions/null/regenerate`，后端返回 422，
    //   用户看到的是"请求失败"而不是"这个会话已经不在了"。
    //    （这条是浏览器探针的"没有意外失败请求"抓出来的。）
    if (state.sessionId === null || state.sessionId === undefined || !Number(state.sessionId)) {
      throw Object.assign(new Error('会话已不存在，请从左侧重新选一个'), {
        display: '会话已不存在，请从左侧重新选一个',
        status: 404,
      });
    }
    const path = edit ? `/messages/${edit.id}/rewrite` :
      '/regenerate' + (useLastUser ? '' : `?message_id=${msg.id}`);
    const response = await fetch(`${API_PREFIX}/narrative/sessions/${id}${path}`, {
      method: 'POST',
      headers: {
        ...(authSession.token ? { Authorization: `Bearer ${authSession.token}` } : {}),
        ...(edit ? { 'Content-Type': 'application/json' } : {}),
      },
      body: edit ? JSON.stringify({ content: edit.content }) : undefined,
      signal: controller.signal,
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => null);
      throw Object.assign(new Error(payload?.message || `请求失败（HTTP ${response.status}）`), {
        display: payload?.message || `请求失败（HTTP ${response.status}）`,
        status: response.status,
      });
    }
    await renderStream(root, bubble, response, id, revision, controller);
  } catch (err) {
    if (err.name === 'AbortError') {
      bubble.classList.remove('pending');
      bubble.classList.add('aborted');
    } else {
      const text = err.display || err.message || '重新生成失败';
      // ★ 必须额外弹一次 toast：失败气泡会在 finally 的 silentReload 里
      //   随列表一起被重建掉，用户只看到"红条闪了一下"就没了（真实反馈）。
      toastErr(text);
      failBubble(bubble, {
        message: text,
        code: err.status === 0 ? 'NETWORK_ERROR' : 'REQUEST_FAILED',
      });
    }
  } finally {
    if (!stillHere(id, revision) || streamController !== controller) return;
    state.streaming = false;
    streamController = null;
    if (sendBtn) sendBtn.disabled = false;
    stopBtn?.classList.add('hidden');
    await silentReload(root);
    if (actions?.isConnected) actions.hidden = false;
  }
}

/* ==================================================================
   发消息 + 流式接收
   ================================================================== */
async function sendMessage(root, signal) {
  if (state.streaming || signal?.aborted) return;
  const id = state.sessionId;
  const revision = navigation;
  const input = $('#composer-input', root);
  if (!id || id !== state.detail?.id || input?.dataset.draftKey !== drafts.key(state.detail)) {
    toastWarn('会话正在切换，请稍后再发');
    return;
  }
  const text = (input?.value || '').trim();
  if (!text) return;
  if (!state.detail.provider) return connectModel(root, signal);

  const key = input.dataset.draftKey;
  const requestId = drafts.begin(key, text);
  selectedDrafts.delete(input);
  const actions = $('.rp-choices', root);
  if (actions) actions.hidden = true;
  input.value = '';
  sizeComposer(input);
  const sendBtn = $('#btn-send', root);
  const stopBtn = $('#btn-stop', root);
  sendBtn.disabled = true;
  stopBtn.classList.remove('hidden');
  state.streaming = true;

  // ★ 用户消息先落到界面上（后端也是先落库再调模型）：
  //   这样即使模型失败，用户也看得到自己说了什么
  appendMessage(root, { role: 'user', content: text });
  const bubble = appendMessage(root, { role: 'assistant', content: '', pending: true });

  // ★ 输入侧翻译也是"同步跑在前面"的（后端先落用户消息再做生成），
  //   所以在这里先把提示挂上；第一个事件（meta）到了就收掉换回"生成中"。
  const tr = state.detail?.translate?.settings || {};
  if (tr.enabled && tr.mode === 'middleware' && (tr.direction === 'input' || tr.direction === 'both')) {
    showTranslating(bubble, tr.target_lang, 'input');
  }

  clearTimeout(generatingTimer);
  const controller = new AbortController();
  streamController = controller;
  const { signal: abortSignal } = controller;

  try {
    const response = await fetch(`${API_PREFIX}/narrative/sessions/${id}/stream`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${authSession.token}`, 'Content-Type': 'application/json',
        'Idempotency-Key': requestId,
      },
      body: JSON.stringify({ content: text }),
      signal: abortSignal,
    });
    if (response.ok) drafts.accepted(key, requestId);
    if (!response.ok) {
      // 校验失败（404 / 400 / 401）走的是普通 JSON 响应，此时流还没开始
      let payload = null;
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }
      if (response.status === 409 && payload?.detail?.message_id) drafts.accepted(key, requestId);
      throw Object.assign(new Error(payload?.message || `请求失败（HTTP ${response.status}）`), {
        display: payload?.message || `请求失败（HTTP ${response.status}）`,
        status: response.status,
      });
    }

    await renderStream(root, bubble, response, id, revision, controller);
  } catch (err) {
    if (err.name === 'AbortError') {
      bubble.classList.remove('pending');
      bubble.classList.add('aborted');
      if (!bubble.querySelector('.msg-body').textContent.trim()) {
        bubble.querySelector('.msg-body').innerHTML = '<span class="faint">（已停止生成）</span>';
      } else {
        bubble.querySelector('.msg-body').insertAdjacentHTML(
          'beforeend',
          '<span class="faint"> ……（已停止生成）</span>',
        );
      }
    } else {
      if (stillHere(id, revision)) toastErr(err.display || err.message || '发送失败，已保留草稿');
      failBubble(bubble, {
        message: err.display || err.message || '发送失败',
        code: err.status === 0 ? 'NETWORK_ERROR' : 'REQUEST_FAILED',
      });
    }
  } finally {
    if (!stillHere(id, revision) || streamController !== controller) return;
    state.streaming = false;
    streamController = null;
    sendBtn.disabled = false;
    stopBtn.classList.add('hidden');
    // 拉一次最新详情：消息 id、token 统计、裁剪情况都以服务端为准
    await silentReload(root);
    if (actions?.isConnected) actions.hidden = false;
  }
}

/**
 * 断开前端的接收（切会话 / 切世界线 / 点「停止」都走这里）。
 *
 * ==================== ★ 断开 = 中止，但一个字都不许丢 ====================
 * 用户 2026-10-13 反馈：
 *     "在 AI 输出的过程中切换到其他角色卡或者世界线会直接打断 ai 的生成，
 *      再回来就会发现用户输入孤零零的摆在那里……只有再消耗 token 点
 *      「让 AI 写这个走向」。"
 * 他的判断是对的（上游确实已经在算了），但真正的问题是**丢掉的东西没告诉他**。
 * 现在的约定：断开就让服务端**中止这一轮**（上游一起停，没生成的部分不用付钱），
 * 但**已经写出来的字会被保留并标注「（回复中断）」** —— 切回去看到的是
 * "你的话 + 已经写出来的那段 + 中断标注"，绝不会是空白。
 * （后端实现在 app/narrative/streaming.py 顶部有完整说明。）
 */
function stopStreaming() {
  if (streamController) {
    streamController.abort();
    streamController = null;
  }
  state.streaming = false;
  $('#btn-stop')?.classList.add('hidden');
  $('#btn-send')?.removeAttribute('disabled');
}

function scrollBottom(root, force) {
  const box = $('#messages', root);
  if (!box) return;
  const nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
  if (force || nearBottom) box.scrollTop = box.scrollHeight;
}

function appendMessage(root, { role, content, pending }) {
  const box = $('#messages', root);
  if (!box) return null;
  const node = document.createElement('div');
  node.className = `msg ${role}${pending ? ' pending' : ''}`;
  node.innerHTML = `
    <div class="msg-role">${esc(roleLabel(role))}<span class="typing"></span></div>
    <div class="msg-reason hidden"></div>
    <div class="msg-body">${esc(content)}</div>`;
  box.appendChild(node);
  // ★ 状态条要始终待在消息区**最后**（它是"最新那条回复的下方"）：
  //   新气泡插进来之后把它挪到末尾，否则它会显示在新回复的上方（位置就不对了）。
  const bar = box.querySelector('#state-bar');
  if (bar) box.appendChild(bar);
  scrollBottom(root, true);
  return node;
}

function appendReasoning(bubble, delta) {
  if (!bubble) return;
  let box = bubble.querySelector('.msg-reason');
  // ★ 兜底：缺容器就现造一个，别让"第一个思考增量"把整条流打断。
  //   气泡有两条来源（appendMessage / renderMessages），少写一个 div 的代价
  //   就是重新生成整个失败 —— 所以这里不再假设它一定存在。
  if (!box) {
    box = document.createElement('div');
    box.className = 'msg-reason hidden';
    const body = bubble.querySelector('.msg-body');
    if (body) bubble.insertBefore(box, body);
    else bubble.appendChild(box);
  }
  box.classList.remove('hidden');
  if (!thoughts.has(bubble)) {
    const node = document.createTextNode('');
    box.replaceChildren(node);
    thoughts.set(bubble, new ReasoningBuffer(text => node.appendData(text)));
  }
  thoughts.get(bubble).append(delta);
}

function appendDelta(root, bubble, delta) {
  if (!bubble) return;
  const body = bubble.querySelector('.msg-body');
  let buffer = streamBuffers.get(bubble);
  if (!buffer) {
    let textNode = null;
    buffer = new StreamTextBuffer((update) => {
      if (update.reset) {
        body.textContent = update.delta;
        textNode = null;
      } else if (update.delta) {
        if (!textNode) {
          textNode = document.createTextNode('');
          body.appendChild(textNode);
        }
        textNode.appendData(update.delta);
      }
      scrollBottom(root, false);
    });
    streamBuffers.set(bubble, buffer);
  }
  return buffer.append(delta);
}

function flushDelta(bubble) {
  thoughts.get(bubble)?.flush();
  thoughts.delete(bubble);
  const buffer = bubble && streamBuffers.get(bubble);
  if (!buffer) return;
  buffer.flush();
  streamBuffers.delete(bubble);
}

function setMeta(root, data) {
  const sub = $('#chat-sub', root);
  if (!sub) return;
  const trimmed = data.trimmed
    ? ` · ⚠ 上下文已裁剪（丢弃 ${data.history_dropped} 条，保留 ${data.history_kept} 条）`
    : '';
  // 3.9：世界书命中数与记忆召回数要显示出来，
  // 否则用户完全不知道"关键词触发"和"长期记忆"到底有没有在工作
  const book = data.world_book_entries
    ? ` · 世界书命中 ${data.world_book_entries} 条${
        data.world_book_matched > data.world_book_entries
          ? `（共 ${data.world_book_matched} 条，超出预算）`
          : ''
      }`
    : '';
  const memory = data.recalled_memories ? ` · 回忆 ${data.recalled_memories} 条` : '';
  const text = `估算输入 ${data.estimated_input_tokens} / 预算 ${data.input_budget} token${book}${memory}${trimmed}`;
  // 先移除上一次的，避免反复发消息时越堆越多
  sub.querySelectorAll('.chat-meta').forEach((node) => node.remove());
  sub.insertAdjacentHTML(
    'beforeend',
    `<span class="chat-meta" title="输入预算 = 上下文窗口 − 最大输出（含思考）− 安全余量；世界书只注入命中的条目；回忆按语义检索">` +
      ` · ${esc(text)}</span>`,
  );
  if (data.memory_error) {
    sub.insertAdjacentHTML(
      'beforeend',
      `<span class="chat-meta" style="color:var(--warn)"> · ⚠ 记忆检索失败：${esc(
        data.memory_error,
      )}</span>`,
    );
  }
}

function showNotes(root, notes) {
  if (!notes?.length) return;
  const box = $('#chat-alerts', root);
  if (!box) return;
  box.insertAdjacentHTML(
    'beforeend',
    notes
      .map((t) => `<div class="alert info" style="margin:10px 16px">ℹ ${esc(t)}</div>`)
      .join(''),
  );
}

/**
 * 把消息操作按钮补进一个**流式生成出来的**气泡。
 *
 * ★ 必须在这里补，不能只等流结束后的整页刷新：
 *   appendMessage 造的空气泡只有 role/正文，按钮是 renderMessages 才渲染的，
 *   而 renderMessages 要等 silentReload 回来才跑。中间那段时间里
 *   "重新生成 / 复制"按钮是不存在的 —— 浏览器探针正好卡在这个窗口上抓到了失败
 *   （表现出来就像"功能没做"）。所以流一结束就就地补上，不再依赖刷新时机。
 */
function attachActions(bubble, data) {
  if (!bubble || bubble.querySelector('.msg-actions')) return;
  const id = Number(data?.message_id) || Number(bubble.dataset.id) || null;
  if (id) bubble.dataset.id = String(id);
  const role = Number(id) && bubble.classList.contains('user') ? 'user' : 'assistant';
  // ★ forkable 必须按**真实的 DOM 前序消息**算，不能想当然写成 true：
  //   流式气泡的来源不止一条（发消息 / 重新生成 / 分叉后在新线上生成），
  //   还有"开场白刚渲染出来"这类没有前序用户消息的情形。
  //   判据与 renderMessages 里的 forkableAt 完全一致：前面得有一条 user 消息。
  bubble.insertAdjacentHTML(
    'beforeend',
    messageActions({ role, id }, { forkable: hasPrecedingUserMessage(bubble) }),
  );
}

/** 这条气泡前面（DOM 里）是否有一条用户消息 —— 分叉能否成立的唯一判据。 */
function hasPrecedingUserMessage(bubble) {
  for (let node = bubble?.previousElementSibling; node; node = node.previousElementSibling) {
    if (!node.classList?.contains('msg')) continue;
    if (node.classList.contains('user')) return true;
  }
  return false;
}

function finishBubble(bubble, data) {
  if (!bubble) return;
  bubble.classList.remove('pending');
  // ★ 先捞纯文本、最后才挂渲染：
  //   下面的"截断警告"是插进 .msg-body 里的，等它插完再取 textContent，
  //   会把警告文字也当成消息正文渲染进卡片里。
  const body = bubble.querySelector('.msg-body');
  const rawText = body?.textContent || '';
  if (data.truncated) {
    bubble.insertAdjacentHTML(
      'beforeend',
      '<div class="msg-warn">⚠ 输出达到「最大输出 token」上限被截断（该上限包含思考过程）</div>',
    );
  }
  const role = bubble.querySelector('.msg-role');
  if (data.model_name) role.insertAdjacentHTML('beforeend', `<span class="faint"> · ${esc(data.model_name)}</span>`);
  (data.notes || []).forEach((t) => {
    bubble.insertAdjacentHTML('beforeend', `<div class="msg-warn">ℹ ${esc(t)}</div>`);
  });
  attachActions(bubble, data);
  // 骰子气泡：随 "done" 事件一起到（不等刷新，用户立刻看到点数）
  const rolls = rollsHTML(data.rolls);
  if (rolls) bubble.insertAdjacentHTML('beforeend', rolls);
  // 生图：image 事件通常先到；done 再补一次（同一份数据，putImages 会去重）
  clearImageGenerating(bubble);
  // 只有后端真的带了数组才重画：老响应没有 images 字段时不要抹掉已有的图
  if (Array.isArray(data.images)) putImages(bubble, data.images);
  // 翻译中间件：译好了就把正文切成"给人看的那一份"，并给出切换按钮。
  // ★ 两份文本都留在 DOM 里（data-alt-text），切换是纯前端的 —— 不发请求、不改数据。
  if (data.translation?.text) {
    const alt =
      data.translation.display === 'content' ? data.translation.text : rawText;
    const shown =
      data.translation.display === 'content' ? rawText : data.translation.text;
    // ★ 判据同 altTextAttrs / toggleTranslation：卡片与分段混排都不覆盖正文
    if (body && !needsRichRender(rawText)) {
      bubble.dataset.altText = alt;
      bubble.dataset.showing =
        data.translation.display === 'content' ? 'content' : 'translation';
      body.textContent = shown;
    }
    bubble.insertAdjacentHTML(
      'beforeend',
      translationChipHTML({ translation: data.translation, content: rawText }),
    );
  }
  // ★ 最小回复长度：云端接口都没有 min_tokens 参数，所以这条要求只能写进提示词 +
  //   生成后真实量一遍。量到偏短就如实说出来，而不是假装没这回事
  //   （用户要的是"硬性规则"，静默放过就等于没有）。
  const minChars = Number(state.detail?.builtin_guard?.min_reply_chars || 0);
  const actual = rawText.trim().length;
  if (minChars > 0 && actual > 0 && actual < minChars) {
    bubble.insertAdjacentHTML(
      'beforeend',
      `<div class="msg-warn">⚠ 本次回复只有 ${actual} 字，低于内置守卫规则要求的 ${minChars} 字。` +
        `可以点「重新生成」，或在「提示词预设」里把这条规则调小/删掉。</div>`,
    );
  }
  // HTML 卡片（尤其是开场白）在这一刻才换成"渲染视图"
  if (body && needsRichRender(rawText)) {
    // ★ 与 hydrateRichMessages 同一理由：先存原文，再渲染。
    //   分段渲染会把 .msg-body 拆成好几块 div，之后 textContent 拼出来的
    //   已经不是原文了（卡片里的文字是清洗过的），复制/编辑就拿到错的东西。
    body.dataset.rawContent = rawText;
    body.dataset.richMounted = '1';
    renderRichBody(body, rawText);
  }
}

function failBubble(bubble, data) {
  if (!bubble) return;
  bubble.classList.remove('pending');
  bubble.classList.add('failed');
  bubble.insertAdjacentHTML(
    'beforeend',
    `<div class="msg-error">⚠ ${esc(data.message || '生成失败')}${
      data.code ? ` <span class="faint">(${esc(data.code)})</span>` : ''
    }</div>`,
  );
  // 失败的回复同样要能"重新生成"与"复制"，否则用户只能重开会话
  attachActions(bubble, data);
}

async function silentReload(root) {
  const id = state.sessionId;
  const revision = navigation;
  const request = ++reloadRevision;
  if (!id) return;
  try {
    // ★ 先把这一轮的「上下文用量」记下来：
    //   renderChatPanel 会重建整个头部，如果不带过去，
    //   刚显示出来的用量提示会在流结束的瞬间被抹掉（探针里实测到了这个闪烁）。
    const previousMeta = $('#chat-sub .chat-meta', root)?.textContent || '';
    const detail = await detailPage(id, pageRequest?.signal);
    if (request !== reloadRevision || !stillHere(id, revision) || streamController) return;
    const previous = state.detail;
    if (previous?.id === id && detail.messages_truncated) {
      const overlap = previous.messages.findIndex(m => m.id === detail.messages[0]?.id);
      if (overlap > 0 && overlap + detail.messages.length <= detail.messages_total) {
        detail.messages.unshift(...previous.messages.slice(0, overlap));
        detail.messages_truncated = detail.messages.length < detail.messages_total;
      }
    }
    state.detail = detail;
    // 只更新标题栏统计与消息列表，不重置用户正在看的滚动位置
    const box = $('#messages', root);
    const atBottom = box ? box.scrollHeight - box.scrollTop - box.clientHeight < 120 : true;
    const oldTop = box?.scrollTop || 0;
    renderChatPanel(root, detail, previous);
    if (!atBottom) $('#messages', root).scrollTop = oldTop;
    hydrateRichMessages(root);
    if (detail.generating) scheduleGeneratingPoll(root, id);
    // 重建头部会把 token 统计重置成"还没调用"，这里用记住的上一轮用量补回来
    updateTokenStats(root, state.usage, detail);
    if (previousMeta) {
      const sub = $('#chat-sub', root);
      if (sub) sub.insertAdjacentHTML('beforeend', `<span class="chat-meta">${esc(previousMeta)}</span>`);
    }
    if (atBottom) scrollBottom(root, true);
    // ★ 新写出来的这一轮同样要美化（预设的显示层正则）：
    //   renderChatPanel 刚把面板重建成纯文本，不补这一步的话
    //   新回复永远是原样，而"默认美化"就只对历史消息生效、对新消息失效 ——
    //   用户会看到同一条会话里新旧消息排版不一样。
    autoBeautify(root);
    refreshSessions(root, activeSignal);
  } catch {
    /* 刷新失败不影响已经显示的内容 */
  }
}

/* ==================================================================
   SSE 解析（与后端 sse_event 严格对应）
   ================================================================== */


/* ==================================================================
   新建会话
   ================================================================== */
// 新建与设置共用列表。当前角色可能排在第一页以外，不能悄悄选中另一张。
async function cardChoices(id, signal) {
  const list = await api.get('/workspace/options/cards', { selected: id }, { signal });
  if (id && !list.some(c => c.id === id)) throw new Error('当前角色卡已不可用，请刷新后重试。');
  return list;
}

async function presetChoices(signal) {
  try {
    const result = await api.get('/workspace/options/presets', null, { signal });
    return Array.isArray(result) ? result : result.items;
  } catch {
    return null;
  }
}

function presetSelect(presets, boundId) {
  if (!presets || (boundId && !presets.some(p => p.id === boundId))) {
    return '<div class="hint">预设列表暂不可用，保留原设置。</div>';
  }
  const active = presets.find(p => p.is_active);
  return `<select name="prompt_preset_id" aria-label="提示词预设">
    <option value="">${active ? `跟随全局默认 · ${esc(active.name)}` : '使用系统默认'}</option>
    ${presets.map(p => `<option value="${p.id}" ${p.id === boundId ? 'selected' : ''}>${esc(p.name)}${p.is_active ? '（全局默认）' : ''}</option>`).join('')}
  </select>`;
}

async function showCreatedSession(root, id) {
  const live = activeSignal;
  if (live?.aborted) return;
  state.status = 'active';
  state.sessionId = id;
  $('#session-search', root).value = '';
  $$('#chat-status button', root).forEach(b => b.classList.toggle('active', b.dataset.status === 'active'));
  const startedAt = navigation;
  await refreshSessions(root, live);
  if (startedAt === navigation) await openSession(root, id, live);
}

export async function openCreateDialog(root, signal, { cardId, onCreated } = {}) {
  let cards, providers, presets;
  try {
    [cards, providers, presets] = await Promise.all([
      cardChoices(cardId, signal),
      api.get('/workspace/options/providers', null, { signal }),
      presetChoices(signal),
    ]);
  } catch (err) {
    if (!signal?.aborted) toastErr(err.toDisplay ? err.toDisplay() : String(err));
    return;
  }
  if (signal?.aborted) return;
  if (!cards.length) {
    const first = modal({
      title: '选一个开始方式',
      width: 'narrow',
      bodyHTML: '还没有可用的角色卡。你可以先去卡库新建或导入角色，也可以直接和模型聊天。',
      footHTML: `<button class="btn sec" data-close id="first-pure">纯聊天</button>
        <button class="btn" data-close id="first-card">前往角色卡</button>`,
    });
    $('#first-card', first.foot).onclick = () => $('#nav [data-route="cards"]').click();
    $('#first-pure', first.foot).onclick = () => openPureChatDialog(root, signal);
    return;
  }

  const cardOptions = cards
    .map(
      (c) =>
        `<option value="${c.id}" ${c.id === cardId ? 'selected' : ''}>${esc(c.name)}${c.is_owner ? '' : '（公开卡）'} #${c.id}${
          c.has_greeting ? '' : ' · 无开场白'
        }</option>`,
    )
    .join('');

  const providerOptions = providers.length
    ? providers
        .map(
          (p) =>
            `<option value="${p.id}" ${p.is_default ? 'selected' : ''}>${esc(p.name)} · ${esc(
              p.model_name,
            )}</option>`,
        )
        .join('')
    : '';

  const m = modal({
    title: '新建叙事会话',
    bodyHTML: `
      <div class="field">
        <label for="sel-card">角色卡</label>
        <select name="character_card_id" id="sel-card">${cardOptions}</select>
        <div class="hint">可以使用公开角色。更多角色可从卡库直接开聊。</div>
      </div>
      <div class="field">
        <label>模型配置</label>
        ${
          providerOptions
            ? `<select name="llm_provider_id">${providerOptions}</select>`
            : `<div class="alert warn">还没有可用模型。可以先创建会话，再点输入框旁的「配置模型」。</div>`
        }
      </div>
      <div class="field">
        <label>提示词预设</label>
        ${presetSelect(presets)}
      </div>
      ${textField('会话标题（可选）', 'title', '', { placeholder: '留空则用「角色名 · 时间」' })}
      <div class="hint">有开场白时，角色会先开口。创建会话不会调用模型。</div>`,
    footHTML: `
      <button class="btn sec" data-close>取消</button>
      <button class="btn" id="btn-create">创建会话</button>`,
  });

  searchOptions(m, 'cards', cards);
  $('#btn-create', m.root).addEventListener('click', async (e) => {
    const restore = buttonLoading(e.target, '创建中');
    try {
      const values = formValues(m.root);
      const payload = {
        character_card_id: Number(values.character_card_id),
        title: values.title?.trim() || null,
      };
      if (providerOptions) payload.llm_provider_id = Number(values.llm_provider_id);
      if (values.prompt_preset_id) payload.prompt_preset_id = Number(values.prompt_preset_id);

      const created = await api.post('/narrative/sessions', payload);
      m.close();
      toastOk('会话已创建');
      if (signal?.aborted) return;
      if (onCreated) await onCreated(created.id);
      else await showCreatedSession(root, created.id);
    } catch (err) {
      toastErr(err.toDisplay ? err.toDisplay() : String(err));
    } finally {
      restore();
    }
  });
}

/* ==================================================================
   纯聊天（无角色）
   ================================================================== */
async function openPureChatDialog(root, signal) {
  let providers;
  try {
    providers = await api.get('/workspace/options/providers', null, { signal });
  } catch (err) {
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
    return;
  }
  if (signal?.aborted) return;

  const providerOptions = (providers || [])
    .map(
      (p) =>
        `<option value="${p.id}" ${p.is_default ? 'selected' : ''}>${esc(p.name)} · ${esc(
          p.model_name,
        )} · ${esc(PROTOCOL_LABEL[p.provider_type] || p.provider_type)}</option>`,
    )
    .join('');

  const m = modal({
    title: '新建纯聊天（无角色）',
    bodyHTML: `
      <div class="hint mb8">直接和模型对话，使用通用助手提示词，跳过角色设定和剧情规则。</div>
      <div class="field">
        <label>模型配置</label>
        ${
          providerOptions
            ? `<select name="llm_provider_id">${providerOptions}</select>
               <div class="hint">之后可以在会话设置里更换模型。</div>`
            : `<div class="alert warn">还没有可用模型。可以先创建会话，再点输入框旁的「配置模型」。</div>`
        }
      </div>
      ${textField('会话标题（可选）', 'title', '', { placeholder: '留空则用「纯聊天 · 时间」' })}`,
    footHTML: `
      <button class="btn sec" data-close>取消</button>
      <button class="btn" id="btn-create-pure">创建并开始</button>`,
  });

  $('#btn-create-pure', m.root).addEventListener('click', async (e) => {
    const restore = buttonLoading(e.target, '创建中');
    try {
      const values = formValues(m.root);
      const payload = { character_card_id: null, title: values.title?.trim() || null };
      if (providerOptions) payload.llm_provider_id = Number(values.llm_provider_id);
      const created = await api.post('/narrative/sessions', payload);
      m.close();
      toastOk('纯聊天会话已创建');
      if (!signal?.aborted) await showCreatedSession(root, created.id);
    } catch (err) {
      toastErr(err.toDisplay ? err.toDisplay() : String(err));
    } finally {
      restore();
    }
  });
}

/* ==================================================================
   会话操作
   ================================================================== */
async function renameSession(root, id, signal) {
  const current = state.detail?.id === id ? state.detail.title : '';
  const m = modal({
    title: '重命名会话',
    width: 'narrow',
    bodyHTML: textField('新标题', 'title', current, { maxlength: 200 }),
    footHTML: `<button class="btn sec" data-close>取消</button>
               <button class="btn" id="btn-ok">保存</button>`,
  });

  $('#btn-ok', m.root).addEventListener('click', async (e) => {
    const title = ($('[name=title]', m.root).value || '').trim();
    if (!title) {
      toastErr('标题不能为空');
      return;
    }
    const restore = buttonLoading(e.target, '保存中');
    try {
      await api.patch(`/narrative/sessions/${id}`, { title });
      m.close();
      toastOk('已重命名');
      await refreshSessions(root, signal);
      if (state.sessionId === id) await openSession(root, id, signal);
    } catch (err) {
      toastErr(err.toDisplay ? err.toDisplay() : String(err));
    } finally {
      restore();
    }
  });
}

async function toggleArchive(root, id, signal) {
  const item = $$('.session-item', root).find((el) => Number(el.dataset.id) === id);
  const isArchived = item?.querySelector('[data-act="archive"]')?.textContent.includes('恢复');
  const next = isArchived ? 'active' : 'archived';
  try {
    await api.patch(`/narrative/sessions/${id}`, { status: next });
    toastOk(next === 'archived' ? '已归档（不会删掉任何消息）' : '已恢复到进行中');
    if (state.sessionId === id && next === 'archived' && state.status === 'active') {
      // 归档后它就不在当前列表里了，清掉右侧面板避免"看着像还在"
      state.sessionId = null;
      $('#chat-main', root).innerHTML = `<div class="empty" style="padding:60px">
        <div class="big">🗂</div><div>这个会话已归档</div>
        <div class="small mt8">切到左边「已归档」标签可以继续查看或恢复它。</div></div>`;
    }
    await refreshSessions(root, signal);
  } catch (err) {
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
  }
}

async function deleteSession(root, id, signal) {
  const ok = await confirmDialog({
    title: '删除会话',
    message: '会话与其中的全部消息都会被永久删除，无法恢复。确定吗？',
    confirmText: '删除',
    danger: true,
  });
  if (!ok) return;

  try {
    const result = await api.del(`/narrative/sessions/${id}`);
    toastOk(`已删除（连同 ${result.deleted_messages} 条消息）`);
    if (state.sessionId === id) {
      state.sessionId = null;
      $('#chat-main', root).innerHTML = `<div class="empty" style="padding:60px">
        <div class="big">💬</div><div>会话已删除</div></div>`;
    }
    await refreshSessions(root, signal);
  } catch (err) {
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
  }
}

/* ==================================================================
   提示词 / 设置
   ================================================================== */
async function showPromptDialog() {
  const detail = state.detail;
  if (!detail) return;
  try {
    const preview = await api.get(`/narrative/sessions/${detail.id}/prompt`, {}, { signal: pageRequest?.signal });
    if (state.detail !== detail) return;
    detail.prompt = preview;
  } catch (err) {
    if (err.name !== 'AbortError') toastErr(err.message);
    return;
  }
  const sourceText = {
    card: '角色卡自带的自定义系统提示词',
    assembled: '引擎按角色卡的人设字段自动拼装',
    world_book_only: '只有世界书设定（没有角色卡）',
    none: '没有任何设定（角色卡可能已被删除）',
    pure_chat: '纯聊天会话 · 通用助手提示词（不套预设与守卫）',
    preset: `提示词预设装配${detail.effective_preset ? ` · ${detail.effective_preset.name}` : ''}`,
  }[detail.prompt.system_prompt_source] || detail.prompt.system_prompt_source;

  const used = detail.prompt.preset_blocks_used || [];
  const skipped = detail.prompt.preset_blocks_skipped || [];
  const disabled = detail.prompt.preset_blocks_disabled || [];
  const unknownMacros = detail.prompt.preset_unknown_macros || [];
  const depths = detail.prompt.depth_blocks || [];

  // ★ 混合检索（关键词 + 语义融合）也要摊开：
  //   加了融合/去重/重排之后，排序不再是"命中就进"，用户没法自己判断
  //   "为什么这条进来了、那条没有" —— 所以计数 + 逐条来源/分数/去留原因都给出来。
  const retrieval = detail.prompt.retrieval || {};
  const retrievalItems = detail.prompt.retrieval_items || [];
  const retrievalHTML = detail.prompt.retrieval_summary
    ? `
      <div class="hint mb8" id="retrieval-summary">
        🔎 ${esc(detail.prompt.retrieval_summary)}
        ${
          retrievalItems.length
            ? `<details class="mt8"><summary>逐条候选明细（${retrievalItems.length} 条：来源 / 两路名次 / 最终分 / 去留原因）</summary>
                 <pre class="prompt-view small">${esc(retrievalItems.join('\n'))}</pre></details>`
            : ''
        }
        ${
          (retrieval.errors || []).length
            ? `<div class="small" style="color:var(--warn)">${esc((retrieval.errors || []).join('；'))}</div>`
            : ''
        }
      </div>`
    : '';

  // ★ 预设生效时必须把"每一块的下场"摊开：
  //   破甲这类东西看不见就等于不知道有没有生效，用户会反复怀疑。
  //   这里只给汇总与去向，逐条内容交给下面的"完整装配预览"（由服务端同一套逻辑构建），
  //   避免前端自己再拼一份、然后和服务端不一致。
  const presetHTML = detail.prompt.preset_id
    ? `
      <div class="form-section mt14">
        <h3>预设装配明细 · ${esc(detail.prompt.preset_name || '')}</h3>
        <div class="mb8">
          <span class="badge ok">生效 ${used.length} 块</span>
          ${depths.length ? `<span class="badge info">深度注入 ${depths.length} 块（depth ${depths.join('/')}）</span>` : ''}
          ${disabled.length ? `<span class="badge neutral">被禁用 ${disabled.length} 块</span>` : ''}
          ${skipped.length ? `<span class="badge warn">跳过 ${skipped.length} 块</span>` : ''}
        </div>
        <div class="hint">
          生效的块：${used.map((x) => `<code>${esc(x)}</code>`).join('、')}
        </div>
        ${disabled.length ? `<div class="hint mt8">被禁用（你关掉的，不会注入）：${disabled.map(esc).join('、')}</div>` : ''}
        ${skipped.length ? `<div class="hint mt8">被跳过（没有内容 / 本系统不支持）：${skipped.map(esc).join('；')}</div>` : ''}
        ${
          unknownMacros.length
            ? `<div class="alert warn mt8">预设里用到本系统不认识的宏：${unknownMacros
                .map((x) => `<code>${esc(x)}</code>`)
                .join('、')} —— 它们会<strong>原样保留</strong>在提示词里（不会生效，但也不会被悄悄删掉）。</div>`
            : ''
        }
        <div class="mt8">
          <button class="btn sec sm" id="btn-preview-preset">查看完整装配预览（含深度注入插在哪里）</button>
        </div>
        <div id="preset-preview" class="mt8"></div>
      </div>`
    : '';

  const m = modal({
    title: '本次会发给模型的提示词',
    width: 'wide',
    bodyHTML: `
      <div class="alert info">
        来源：<strong>${esc(sourceText)}</strong>
        ${detail.prompt.world_book_entries ? ` · 注入世界书 ${detail.prompt.world_book_entries} 条` : ''}
        ${detail.prompt.has_post_history_instructions ? ' · 含尾注指令' : ''}
      </div>
      <div class="hint mb8">
        这份预览按当前的全部历史构建。真正请求时如果超出上下文预算，
        最早的消息会被裁掉并压进「前情提要」——界面上会在对话里提示。
        另外，被「剧情总结」覆盖的若干轮不会逐条发送（它们由前情提要代表，
        全文可在「设置」里看到）。
      </div>
      ${retrievalHTML}
      <pre class="prompt-view">${esc(detail.prompt.system_prompt || '（空）')}</pre>
      ${presetHTML}`,
    footHTML: `<button class="btn sec" data-close>关闭</button>`,
  });

  // 完整预览走服务端的同一套装配逻辑（不是前端再猜一遍）
  const btn = $('#btn-preview-preset', m.root);
  if (btn) {
    btn.addEventListener('click', async () => {
      const box = $('#preset-preview', m.root);
      const restore = buttonLoading(btn, '构建中');
      try {
        const preview = await api.get('/prompt-presets/preview', {
          session_id: detail.id,
        });
        box.innerHTML = renderPresetPreview(preview);
      } catch (err) {
        box.innerHTML = `<div class="alert danger">${esc(err.toDisplay ? err.toDisplay() : String(err))}</div>`;
      } finally {
        restore();
      }
    });
  }
}

/** 把装配预览渲染成"逐条消息 + 来源块"的清单。 */
function renderPresetPreview(preview) {
  const notes = (preview.notes || []).map((n) => `<div class="hint">${esc(n)}</div>`).join('');
  const warnings = (preview.warnings || [])
    .map((w) => `<div class="alert warn mt8">${esc(w)}</div>`)
    .join('');
  const rows = (preview.messages || [])
    .map((msg) => {
      const where =
        msg.position === 'depth'
          ? `<span class="badge info">插进历史 · depth ${msg.depth}</span>`
          : msg.position === 'history'
            ? '<span class="badge neutral">对话历史</span>'
            : '<span class="badge ok">系统提示词</span>';
      return `
        <div class="card-sm">
          <div class="mb8">${where} <span class="badge neutral">${esc(msg.role)}</span>
            <span class="faint small">来源：${(msg.from_blocks || []).map(esc).join('、')}</span></div>
          <pre class="prompt-view" style="max-height:220px">${esc((msg.content || '').slice(0, 4000))}</pre>
        </div>`;
    })
    .join('');

  return `
    <div class="alert info">
      实际生效的预设：<strong>${esc(preview.preset_name || '（未使用预设）')}</strong>
      · 本次带上 ${preview.history_messages} 条历史消息
    </div>
    ${warnings}
    <div class="stack">${rows}</div>
    <div class="mt8">${notes}</div>`;
}

/* ==================================================================
   长期记忆（3.9）：看看模型"记住"了什么
   ================================================================== */
async function openMemoryDialog(root, signal) {
  const detail = state.detail;
  if (!detail) return;

  const m = modal({
    title: '记忆管理面板',
    width: 'wide',
    bodyHTML: `
      ${detail.pure_chat ? '' : '<section id="story-memory" class="form-section sf-memory"></section>'}
      <div id="mem-summary"><div class="empty" style="padding:16px">加载记忆总结设置…</div></div>
      <div class="form-section mt14">
        <h3>长期记忆（向量召回）</h3>
        <div class="hint mb8">
          每聊完一轮，对话内容都会被存进向量库；之后你说到相关的事情时，
          系统会按<strong>语义</strong>把相关的几条回忆找出来，附在系统提示词里 ——
          所以哪怕字面上完全不同（"我的宠物叫什么" vs "我养了只橘猫"），也能想起来。
          记忆默认<strong>只在当前会话内</strong>检索。启用人物独立视角后，对话暂停写入和调用共用的向量记忆。
        </div>
        <div class="row" style="align-items:flex-end">
          <div style="flex:2">
            <label class="small muted">按语义检索（留空则随便看看）</label>
            <input type="text" id="mem-q" placeholder="例如：我们约在哪里见面" />
          </div>
          <div style="flex:0 0 auto">
            <button class="btn sec" id="btn-mem-search">检索</button>
          </div>
        </div>
        <div class="mt14" id="mem-list"><div class="empty" style="padding:20px">加载中…</div></div>
      </div>
      <div class="form-section mt14">
        <h3>手动记住一条</h3>
        <div class="hint mb8">剧情里定下来的事（约定、承诺、关键道具）值得单独记一条。</div>
        <div class="row" style="align-items:flex-end">
          <div style="flex:2">
            <input type="text" id="mem-new" placeholder="例如：约定每逢满月在小镇钟楼碰面" />
          </div>
          <div style="flex:0 0 auto">
            <button class="btn" id="btn-mem-add">记住</button>
          </div>
        </div>
      </div>`,
    footHTML: `
      <button class="btn sec danger-link" id="btn-mem-clear">清空本会话记忆</button>
      <button class="btn link small danger-link" id="btn-mem-clear-all"
        title="把所有会话的长期记忆一起清掉（一开多张卡时慎用）">清空全部会话…</button>
      <span class="spacer"></span>
      <button class="btn sec" data-close>关闭</button>`,
  });

  let reloadFacts = () => {};
  if (!detail.pure_chat) {
    const target = $('#story-memory', m.root);
    import('hne/story-memory').then(({ attachStoryMemory }) => {
      if (target.isConnected) reloadFacts = attachStoryMemory(target, detail.id, m.signal, text => {
        if (detail.id !== state.sessionId) return;
        m.close();
        suggest(root, text);
      });
    }).catch(() => { target.textContent = '剧情记忆加载失败，请重试'; });
  }

  // ---------------- 记忆总结（「记忆管理面板」的核心一块）----------------
  //
  // ★ 设计要点（用户拍板）：
  //   · 总结与否**由用户决定**：到点只弹横幅提醒，绝不偷偷花 token（auto 默认关）
  //   · 轮数可调（默认 8）、五种总结提示词、字数上限、可以单独指定总结模型
  //   · 总结内容**可编辑**，并且能「恢复上一次」
  const summaryUrl = `/narrative/sessions/${detail.id}/memory-summary`;
  async function loadSummary(data, anchorDraft) {
    const box = $('#mem-summary', m.root);
    if (!box || m.signal.aborted) return;
    try {
      data ??= await api.get(summaryUrl, null, { signal: m.signal });
      if (m.signal.aborted) return;
    } catch (err) {
      box.innerHTML = `<div class="alert danger">${esc(err.toDisplay ? err.toDisplay() : String(err))}</div>`;
      return;
    }
    const s = data.settings || {};
    const cov = data.coverage;
    const rem = data.reminder || {};
    const modeOptions = (data.modes || [])
      .map((item) => `<option value="${esc(item.value)}" ${s.mode === item.value ? 'selected' : ''}>${esc(item.label)}</option>`)
      .join('');
    const modeHint = (data.modes || []).find((item) => item.value === s.mode)?.hint || '';
    const providerOptions = [
      `<option value="">跟随会话模型</option>`,
      ...(data.providers || []).map(
        (p) =>
          `<option value="${p.id}" ${String(s.provider_id ?? '') === String(p.id) ? 'selected' : ''}>${esc(p.name)} · ${esc(p.model_name)}</option>`,
      ),
    ].join('');
    const charOptions = (data.max_chars_choices || []).map(
      (n) => `<option value="${n}" ${Number(s.max_chars) === Number(n) ? 'selected' : ''}>${n} 字</option>`,
    ).join('');
    box.innerHTML = `
      <div class="form-section">
        <h3>记忆总结</h3>
        <div class="hint mb8">
          每攒够若干轮就把「旧总结 + 这一块对话」合并成<strong>一份</strong>新总结（旧总结被替换，
          所以同一段剧情只占一份 token）。被覆盖的对话不再逐条发给模型。
          <strong>总结会消耗你的 API token</strong>，所以默认只提醒、不自动做。
        </div>
        <label class="row" style="gap:8px;align-items:center">
          <input type="checkbox" name="ms-enabled" ${s.enabled ? 'checked' : ''} />
          <span>启用记忆总结</span>
        </label>
        <label class="row mt8" style="gap:8px;align-items:center">
          <input type="checkbox" name="ms-auto" ${s.auto ? 'checked' : ''} />
          <span>到点<strong>自动</strong>总结（会自己花 token；不勾就只弹横幅等你点）</span>
        </label>
        <label class="row mt8" style="gap:8px;align-items:center">
          <input type="checkbox" name="ms-remind" ${s.remind ? 'checked' : ''} />
          <span>到点在对话上方弹横幅提醒（不花钱）</span>
        </label>
        <div class="row mt14" style="gap:14px;flex-wrap:wrap;align-items:flex-end">
          <div>
            <label class="small muted">每几轮触发</label>
            <input type="number" name="ms-rounds" min="${data.rounds_range?.[0] ?? 2}" max="${data.rounds_range?.[1] ?? 50}"
              value="${esc(String(s.rounds ?? 8))}" style="width:90px" />
          </div>
          <div>
            <label class="small muted">总结模式</label>
            <select name="ms-mode">${modeOptions}</select>
          </div>
          <div>
            <label class="small muted">字数上限</label>
            <select name="ms-max-chars">${charOptions}</select>
          </div>
          <div>
            <label class="small muted">总结用哪个模型</label>
            <select name="ms-provider">${providerOptions}</select>
          </div>
        </div>
        <div class="hint mt8" id="ms-mode-hint">${esc(modeHint)}</div>
        <label class="row mt8" style="gap:8px;align-items:center">
          <input type="checkbox" name="ms-preset-prompt" ${s.use_preset_prompt ? 'checked' : ''} />
          <span>从「提示词预设」里的「记忆总结」块读取提示词</span>
        </label>
        <div class="mt8">
          <label class="small muted">自定义总结提示词（选「自定义」模式时生效）</label>
          <textarea name="ms-prompt" rows="4" style="width:100%;font-family:var(--mono);font-size:12px"
            placeholder="留空则用所选模式的内置模板">${esc(s.prompt || '')}</textarea>
        </div>

        <div class="mt14">
          <div class="row" style="align-items:center;gap:10px">
            <strong>总结内容</strong>
            <span class="small muted">
              ${cov ? `覆盖第 ${cov.from_round}~${cov.to_round} 轮` : '还没有总结'}
              ${rem.due ? ` · 已积累 ${rem.pending} 轮待总结` : ''}
              <span id="ms-estimate">${s.mode === 'copy' ? ' · 本地整理，不调用模型' :
                rem.cost_tokens > 0 ? ` · 本次约 ${rem.cost_tokens} token` : ' · 暂无新轮次'}</span>
            </span>
            <span class="spacer"></span>
            <button class="btn sm" id="btn-ms-run">立即总结</button>
            <button class="btn sec sm" id="btn-ms-save">保存设置</button>
            <button class="btn sec sm" id="btn-ms-restore" ${data.history?.length ? '' : 'disabled'}
              title="把总结换回上一个版本">恢复上一次</button>
          </div>
          <div class="hint mt8" id="ms-unsaved" role="status" hidden>设置或正文有改动，请先保存再总结。</div>
          <textarea name="ms-content" rows="8" class="mt8" ${data.content ? '' : 'readonly'}
            style="width:100%;font-family:var(--mono);font-size:12px"
            placeholder="还没有总结。首次生成后可直接在这里编辑。">${esc(data.content || '')}</textarea>
          <div class="hint">
            可以直接改上面的内容并点「保存设置」—— 改完会重新盖上覆盖表头；
            历史版本 ${data.history?.length || 0} 份，随时能「恢复上一次」。
          </div>
        </div>

        <div class="mt14" id="ms-anchors">
          <div class="row" style="align-items:center;gap:10px">
            <strong>📌 记忆锚点</strong>
            <span class="small muted" id="ms-anchor-count">
              ${(data.anchors?.count || 0)}/${(data.anchors?.max_items || 5)} ·
              ${(data.anchors?.chars || 0)}/${(data.anchors?.max_chars || 2000)} 字
            </span>
            <span class="spacer"></span>
            <button class="btn sec sm" id="btn-ms-anchor-save">保存锚点</button>
          </div>
          <div class="hint mb8">
            锚点是你亲手写下的<strong>硬设定</strong>（例如"主角是女性""绝不能承认自己是 AI"）：
            每轮都会<strong>整条</strong>注入系统提示词，既不会被回忆顶掉，也不会被剧情总结折叠。
            最多 ${(data.anchors?.max_items || 5)} 条、合计 ${(data.anchors?.max_chars || 2000)} 字。
          </div>
          <div id="ms-anchor-list"></div>
          <button class="btn sec sm mt8" id="btn-ms-anchor-add">+ 添加锚点</button>
        </div>
      </div>`;

    // ---------------- 记忆锚点（最多 5 条 / 2000 字）----------------
    const anchorList = $('#ms-anchor-list', m.root);
    const anchorItems = anchorDraft ?? [...(data.anchors?.items || [])];
    const anchorMax = Number(data.anchors?.max_items || 5);
    const anchorMaxChars = Number(data.anchors?.max_chars || 2000);
    const anchorOneMax = Number(data.anchors?.max_one_chars || 500);

    function refreshAnchorCount() {
      const total = anchorItems.reduce((sum, item) => sum + (item || '').length, 0);
      const box = $('#ms-anchor-count', m.root);
      if (box) box.textContent = `${anchorItems.length}/${anchorMax} · ${total}/${anchorMaxChars} 字`;
      const add = $('#btn-ms-anchor-add', m.root);
      if (add) add.disabled = anchorItems.length >= anchorMax;
    }

    function renderAnchors() {
      anchorList.innerHTML = anchorItems
        .map(
          (item, index) => `
          <div class="row mt8" style="gap:8px;align-items:center">
            <input type="text" data-anchor="${index}" maxlength="${anchorOneMax}"
              value="${esc(item || '')}" placeholder="例如：主角是女性，名叫薇拉" style="flex:1" />
            <button class="btn link small danger-link" data-anchor-del="${index}">删除</button>
          </div>`,
        )
        .join('') || `<div class="small faint">还没有锚点。加一条就会每轮都带上它。</div>`;
      $$('[data-anchor]', anchorList).forEach((input) => {
        input.addEventListener('input', () => {
          anchorItems[Number(input.dataset.anchor)] = input.value;
          refreshAnchorCount();
        });
      });
      $$('[data-anchor-del]', anchorList).forEach((btn) => {
        btn.addEventListener('click', () => {
          anchorItems.splice(Number(btn.dataset.anchorDel), 1);
          renderAnchors();
          refreshAnchorCount();
        });
      });
      refreshAnchorCount();
    }
    renderAnchors();
    $('#btn-ms-anchor-add', m.root).addEventListener('click', () => {
      if (anchorItems.length >= anchorMax) {
        toastWarn(`最多只能加 ${anchorMax} 条锚点`);
        return;
      }
      anchorItems.push('');
      renderAnchors();
    });
    $('#btn-ms-anchor-save', m.root).addEventListener('click', async (e) => {
      const restore = buttonLoading(e.currentTarget, '保存中');
      box.inert = true;
      try {
        // 空条目由后端清洗（去空白/去重），超限会被拒绝并说明原因
        const res = await api.put(summaryUrl + '/anchors', {
          anchors: anchorItems.filter((item) => (item || '').trim()),
        });
        anchorItems.splice(0, anchorItems.length, ...(res.anchors?.items || []));
        renderAnchors();
        toastOk('锚点已保存');
      } catch (err) {
        toastErr(err.toDisplay ? err.toDisplay() : String(err));
      } finally {
        box.inert = false;
        restore();
      }
    });

    // 只提交改动，防止保存偏好时误提交空摘要或为原文生成无意义的历史副本。
    const fieldKeys = {
      enabled: 'enabled', auto: 'auto', remind: 'remind', rounds: 'rounds', mode: 'mode',
      'max-chars': 'max_chars', provider: 'provider_id', 'preset-prompt': 'use_preset_prompt',
      prompt: 'prompt', content: 'content',
    };
    const fields = Object.entries(fieldKeys).map(([name, key]) => {
      const el = $(`[name=ms-${name}]`, box);
      const read = () => {
        if (el.type === 'checkbox') return el.checked;
        if (key === 'provider_id') return el.value ? Number(el.value) : null;
        if (key === 'rounds' || key === 'max_chars') return Number(el.value);
        return el.value;
      };
      return { key, read, initial: read() };
    });
    const changes = () => Object.fromEntries(fields.filter(f => f.initial !== f.read()).map(f => [f.key, f.read()]));
    const mode = $('[name=ms-mode]', box);
    const run = $('#btn-ms-run', box);
    const save = $('#btn-ms-save', box);
    const revert = $('#btn-ms-restore', box);
    const syncControls = () => {
      const dirty = Object.keys(changes()).length > 0;
      $('#ms-mode-hint', box).textContent = data.modes?.find(item => item.value === mode.value)?.hint || '';
      $('#ms-unsaved', box).hidden = !dirty;
      $('#ms-estimate', box).hidden = dirty;
      $('[name=ms-provider]', box).disabled = mode.value === 'copy';
      save.disabled = !dirty;
      run.disabled = dirty || !s.enabled;
      revert.disabled = dirty || !data.history?.length;
    };
    box.oninput = syncControls;
    syncControls();

    // 直接显示服务端返回的面板。保存设置、总结、恢复均保留尚未保存的锚点。
    async function apply(btn, label, submit) {
      if (box.inert || btn.disabled) return;
      const restore = buttonLoading(btn, label);
      box.inert = true;
      try {
        const result = await submit();
        if (!m.signal.aborted) {
          toastOk(result.message || '已更新');
          await loadSummary(result.data, anchorItems);
        }
        if (!signal?.aborted && state.sessionId === detail.id) void silentReload(root);
      } catch (err) {
        if (!m.signal.aborted) toastErr(err.toDisplay?.() || err.message);
      } finally {
        box.inert = false;
        restore();
      }
    }
    save.onclick = () => apply(save, '保存中', () => api.patchRaw(summaryUrl, changes()));
    run.onclick = () => apply(run, '正在总结…', () => api.postRaw(summaryUrl + '/run', {}));
    revert.onclick = () => apply(revert, '恢复中', () => api.postRaw(summaryUrl + '/restore', {}));
  }
  loadSummary();

  async function load(query = '') {
    const box = $('#mem-list', m.root);
    box.innerHTML = `<div class="empty" style="padding:20px"><div class="big">⏳</div><div>检索中…</div></div>`;
    try {
      const data = await api.get(`/narrative/sessions/${detail.id}/memories`, { q: query });
      if (!data.hits.length) {
        box.innerHTML = `<div class="empty" style="padding:20px">
          <div class="big">🧠</div>
          <div>${query ? '没有找到相关记忆' : '这个会话还没有记忆'}</div>
          <div class="small mt8">先聊几轮，记忆就会自动积累。</div>
        </div>`;
        return;
      }
      box.innerHTML = data.hits
        .map(
          (h) => `
        <div class="panel" style="padding:10px;margin-bottom:8px">
          <div class="small">
            <span class="badge ${h.kind === 'fact' ? 'info' : 'neutral'}">${
              h.kind === 'fact' ? '手动记住' : '对话'
            }</span>
            <span class="faint mono">相似度 ${(h.similarity * 100).toFixed(0)}%</span>
          </div>
          <div class="mt8 mem-text">${esc(h.text)}</div>
        </div>`,
        )
        .join('');
    } catch (err) {
      // ★ 记忆面板里的失败必须显示出来：这里的降级（悄悄跳过）会让用户
      //   以为"我什么都没记住"，从而反复重写设定
      box.innerHTML = `<div class="alert danger">${esc(err.toDisplay())}</div>`;
    }
  }

  $('#btn-mem-search', m.root).addEventListener('click', (e) => {
    load($('#mem-q', m.root).value.trim());
  });
  $('#mem-q', m.root).addEventListener('keydown', (e) => {
    if (e.key === 'Enter') load($('#mem-q', m.root).value.trim());
  });

  $('#btn-mem-add', m.root).addEventListener('click', async (e) => {
    const input = $('#mem-new', m.root);
    const text = input.value.trim();
    if (!text) {
      toastErr('先写点要记住的内容');
      return;
    }
    const restore = buttonLoading(e.target, '保存中');
    try {
      await api.post(`/narrative/sessions/${detail.id}/memories`, { text });
      input.value = '';
      toastOk('已记住');
      await load(text);
    } catch (err) {
      toastErr(err.toDisplay ? err.toDisplay() : String(err));
    } finally {
      restore();
    }
  });

  $('#btn-mem-clear', m.root).addEventListener('click', async () => {
    const ok = await confirmDialog({
      title: '清空本会话的长期记忆',
      message:
        `将清空这个会话的剧情与人物记忆（含所有修订）和向量记忆。总结和锚点会保留。` +
        `\n\n对话记录不会被删除。此操作不可恢复。`,
      confirmText: '清空本会话',
      danger: true,
    });
    if (!ok) return;
    try {
      await api.del(`/narrative/sessions/${detail.id}/memories`);
      reloadFacts();
      toastOk('已清空本会话的长期记忆（对话记录不受影响）');
      await load();
    } catch (err) {
      toastErr(err.toDisplay ? err.toDisplay() : String(err));
    }
  });

  // 次级入口：真的想一次清干净时用（多开几张卡的人很容易误伤，所以放在这里）
  $('#btn-mem-clear-all', m.root).addEventListener('click', async () => {
    const ok = await confirmDialog({
      title: '清空全部会话的长期记忆',
      message:
        '<strong>所有会话</strong>的剧情与人物记忆（含所有修订）和向量记忆都会清空。总结和锚点会保留。' +
        '\n\n对话记录不会被删除。此操作不可恢复。',
      confirmText: '全部清空',
      danger: true,
    });
    if (!ok) return;
    try {
      await api.del('/narrative/memories');
      reloadFacts();
      toastOk('已清空全部长期记忆（对话记录不受影响）');
      await load();
    } catch (err) {
      toastErr(err.toDisplay ? err.toDisplay() : String(err));
    }
  });

  await load();
}

/* ==================================================================
   自动翻译中间件（跨语言对话）
   ★ 三种模式，成本差别很大，所以界面上必须写清楚：
       off        关闭
       prompt     只在系统提示词末尾加一句"请用 X 回复"—— 0 token，但模型可能不听话
       middleware 生成之后真的调一次模型翻译 —— 每轮多一次调用，原文/译文可切换
   ★ 默认关闭：本项目对"未经同意花用户 token"零容忍（与记忆总结同一条规矩）。
   ================================================================== */
async function openTranslateDialog(root, signal) {
  const detail = state.detail;
  if (!detail?.id) return;

  let data;
  try {
    data = await api.get(`/narrative/sessions/${detail.id}/translate`);
  } catch (err) {
    toastErr(err.toDisplay ? err.toDisplay() : String(err));
    return;
  }

  const m = modal({
    title: '翻译中间件（跨语言对话）',
    width: 'wide',
    bodyHTML: `<div id="tr-body"><div class="empty" style="padding:16px">加载中…</div></div>`,
    footHTML: `<button class="btn sec" data-close>关闭</button>
               <button class="btn" id="btn-save-translate">保存设置</button>`,
  });

  let panel = data;

  function render() {
    const s = panel.settings || {};
    const modeOptions = (panel.modes || [])
      .map(
        (item) =>
          `<option value="${esc(item.value)}" ${s.mode === item.value ? 'selected' : ''}>${esc(item.label)}</option>`,
      )
      .join('');
    const dirOptions = (panel.directions || [])
      .map(
        (item) =>
          `<option value="${esc(item.value)}" ${s.direction === item.value ? 'selected' : ''}>${esc(item.label)}</option>`,
      )
      .join('');
    const langOptions = (panel.lang_choices || [])
      .map((lang) => `<option value="${esc(lang)}" ${s.target_lang === lang ? 'selected' : ''}>${esc(lang)}</option>`)
      .join('');
    const providerOptions = [
      `<option value="">跟随会话模型</option>`,
      ...(panel.providers || []).map(
        (p) =>
          `<option value="${p.id}" ${Number(s.provider_id) === Number(p.id) ? 'selected' : ''}>${esc(p.name)} · ${esc(p.model_name)}</option>`,
      ),
    ].join('');
    const modeHint = (panel.modes || []).find((item) => item.value === s.mode)?.hint || '';
    const latest = panel.latest;
    $('#tr-body', m.root).innerHTML = `
      <div class="alert info">
        角色卡是外语、或者你想用中文聊外语卡时用它。<strong>默认关闭</strong>：
        <span class="mono">middleware</span> 模式每轮会**多调一次模型**（花钱），
        <span class="mono">prompt</span> 模式只写一句提示词（0 token，但模型可能不听话）。
        <br />★ 只需要选<strong>翻译成什么语言</strong>（默认简体中文）——
        <strong>源语言自动识别</strong>：英文、日文、韩文…都能认出来再译，不用你自己挑。
      </div>
      <label class="checkbox-line mb8">
        <input type="checkbox" id="tr-enabled" ${s.enabled ? 'checked' : ''} />
        <span>启用翻译中间件</span>
      </label>
      <div class="row">
        <div style="flex:2">
          <label class="small muted">模式</label>
          <select id="tr-mode">${modeOptions}</select>
          <div class="hint">${esc(modeHint)}</div>
        </div>
        <div style="flex:2">
          <label class="small muted">方向</label>
          <select id="tr-direction">${dirOptions}</select>
        </div>
      </div>
      <div class="row mt8">
        <div style="flex:1">
          <label class="small muted">翻译成什么语言</label>
          <select id="tr-target">${langOptions}</select>
          <div class="hint">源语言自动识别（英文 / 日文 / 韩文…），两个方向都用这个目标</div>
        </div>
        <div style="flex:2">
          <label class="small muted">用哪个模型翻译</label>
          <select id="tr-provider">${providerOptions}</select>
          <div class="hint">可以指定一个更便宜的模型专门做翻译（与"总结用哪个模型"同一套）。
            ★ 翻译是机械任务：本项目会把它的思考强度降到最小
            （若该模型不认这个参数，适配器会自动去掉并重试，不会让翻译失败），
            但预估只按原文字数粗算、<b>不含思考 token</b> —— 实测有模型译一次就烧掉几千 token。</div>
        </div>
      </div>
      <label class="checkbox-line mt8">
        <input type="checkbox" id="tr-keep" ${s.keep_original !== false ? 'checked' : ''} />
        <span>保留原文（消息下方可切换原文 / 译文）</span>
      </label>
      <div class="form-section mt14">
        <h3>现在的状态</h3>
        <div class="small muted">${esc(panel.summary || '')}</div>
        <div class="small faint mt8">
          已译消息 ${panel.translated_messages || 0} 条 ·
          翻译累计消耗 ${panel.spent_tokens || 0} token ·
          这一轮预估约 ${panel.cost_tokens || 0} token（粗估，不含思考 token）
          ${latest ? ` · 最近一次：${esc(latest.direction === 'input' ? '输入' : '回复')}→${esc(latest.lang || '')}${latest.used_model ? '' : '（未调用模型）'}` : ''}
        </div>
      </div>`;
  }

  function readForm() {
    return {
      enabled: Boolean($('#tr-enabled', m.root)?.checked),
      mode: $('#tr-mode', m.root)?.value || 'off',
      direction: $('#tr-direction', m.root)?.value || 'reply',
      target_lang: $('#tr-target', m.root)?.value || '简体中文',
      provider_id: $('#tr-provider', m.root)?.value ? Number($('#tr-provider', m.root).value) : null,
      keep_original: Boolean($('#tr-keep', m.root)?.checked),
    };
  }

  render();

  $('#btn-save-translate', m.root).addEventListener('click', async (e) => {
    const restore = buttonLoading(e.target, '保存中');
    try {
      panel = await api.patch(`/narrative/sessions/${detail.id}/translate`, readForm());
      render();
      toastOk(panel.summary ? `已保存：${panel.summary}` : '已保存');
      // 头部按钮的"开/关"状态与面板同步（不发第二次请求）
      if (state.detail) state.detail.translate = panel;
      const btn = $('#btn-translate', root);
      if (btn) {
        btn.classList.toggle('on', Boolean(panel.settings?.enabled));
        btn.innerHTML = `${icon('translate',17)}<span>翻译</span>${panel.settings?.enabled ? '开' : ''}`;
      }
    } catch (err) {
      toastErr(err.toDisplay ? err.toDisplay() : String(err));
    } finally {
      restore();
    }
  });
}

async function connectModel(root, signal) {
  const id = state.sessionId;
  const revision = navigation;
  const btn = $('#btn-send', root);
  if (!btn || btn.disabled || !id || !stillHere(id, revision)) return;
  btn.disabled = true;
  try {
    const providers = await api.get('/workspace/options/providers', null, { signal });
    if (!stillHere(id, revision)) return;
    if (providers.length) return await openSettingsDialog(root, signal, providers);
    const { createSessionProvider } = await import('hne/providers');
    if (!stillHere(id, revision)) return;
    createSessionProvider(async providerId => {
      if (!stillHere(id, revision)) {
        toastOk('配置已创建，可在会话设置里选用。');
        return;
      }
      try {
        await api.patch(`/narrative/sessions/${id}`, { llm_provider_id: providerId });
      } catch (err) {
        toastErr('配置已创建，绑定失败。请在会话设置中选择模型。');
        return;
      }
      if (!stillHere(id, revision)) return;
      toastOk('已绑定模型');
      await openSession(root, id, signal);
      await refreshSessions(root, signal);
    });
  } catch (err) {
    if (!signal.aborted) toastErr(err.toDisplay?.() || String(err));
  } finally {
    btn.disabled = false;
  }
}

async function openSettingsDialog(root, signal, available = null) {
  const detail = state.detail;
  if (!detail) return;

  let providers, cards, presets;
  try {
    [providers, cards, presets] = await Promise.all([
      available ?? api.get('/workspace/options/providers', null, { signal }),
      detail.pure_chat ? [] : cardChoices(detail.character_card?.id, signal),
      detail.pure_chat ? [] : presetChoices(signal),
    ]);
  } catch (err) {
    if (!signal?.aborted) toastErr(err.toDisplay ? err.toDisplay() : String(err));
    return;
  }
  if (signal?.aborted || detail !== state.detail) return;

  const m = modal({
    title: '会话设置',
    bodyHTML: `
      ${detail.pure_chat ? '<p class="hint mb8">纯聊天使用通用助手，不加载角色和剧情规则。</p>' : `<div class="field">
        <label>角色卡</label>
        <select name="character_card_id" ${cards.length ? '' : 'disabled'}>
          ${detail.character_card ? '' : '<option value="">无角色</option>'}
          ${cards
            .map(
              (c) =>
                `<option value="${c.id}" ${c.id === detail.character_card?.id ? 'selected' : ''}>${esc(
                  c.name,
                )} #${c.id}</option>`,
            )
            .join('')}
        </select>
        ${cards.length ? '<div class="hint">换卡只影响之后的对话，已有内容保持原样。</div>' : ''}
      </div>`}
      <div class="field">
        <label>模型配置</label>
        <select name="llm_provider_id">
          ${detail.provider ? '' : '<option value="">暂未指定模型</option>'}
          ${providers
            .map(
              (p) =>
                `<option value="${p.id}" ${p.id === detail.provider?.id ? 'selected' : ''}>${esc(
                  p.name,
                )} · ${esc(p.model_name)}</option>`,
            )
            .join('')}
        </select>
        <div class="hint">不同模型对同一段剧情的人设把握差异很大，可以随时切换对比。</div>
      </div>
      ${detail.pure_chat ? '' : `<div class="field">
        <label>提示词预设</label>
        ${presetSelect(presets, detail.prompt_preset?.id)}
        <div class="hint">
          当前使用<strong>${esc(detail.effective_preset?.name || '系统默认')}</strong>。
          ${detail.builtin_guard
            ? `另外应用「${esc(detail.builtin_guard.name)}」${detail.builtin_guard.min_reply_chars ? `（每次回复至少 ${detail.builtin_guard.min_reply_chars} 字）` : ''}。`
            : '内置守卫规则已删除，可在「提示词预设」页还原。'}
        </div>
      </div>
      <details class="guide">
        <summary>如何创建剧情分支？</summary>
        <p>在角色回复下点「分支」并确认，模型会写出另一种走向。主线和平行线各自保存对话、记忆、状态与总结。每个故事最多保留这两条线。</p>
        ${detail.branch?.has_sibling ? '<p>当前已有两条线，可在会话上方切换或删除。</p>' : ''}
      </details>`}
      ${
        detail.rolling_summary
          ? `<div class="field">
               <label>剧情总结（前情提要${
                 detail.summary_coverage
                   ? ` · 覆盖第 ${detail.summary_coverage.from_round}~${detail.summary_coverage.to_round} 轮`
                   : ''
               }）</label>
               <div class="hint mb8">
                 每隔几轮合并旧总结和新增对话，已总结的内容不再逐条发给模型。
               </div>
               <pre class="prompt-view">${esc(detail.rolling_summary)}</pre>
             </div>`
          : ''
      }`,
    footHTML: `<button class="btn sec" data-close>取消</button>
               <button class="btn" id="btn-save-settings">保存</button>`,
  });

  searchOptions(m, 'cards', cards);
  $('#btn-save-settings', m.root).addEventListener('click', async (e) => {
    const restore = buttonLoading(e.target, '保存中');
    try {
      const values = formValues(m.root);
      const payload = {};
      if (values.character_card_id) payload.character_card_id = Number(values.character_card_id);
      if (values.llm_provider_id) payload.llm_provider_id = Number(values.llm_provider_id);
      // 空值表示主动解绑。列表加载失败时不提交，避免意外覆盖已有选择。
      if ('prompt_preset_id' in values) {
        payload.prompt_preset_id = values.prompt_preset_id ? Number(values.prompt_preset_id) : null;
      }
      await api.patch(`/narrative/sessions/${detail.id}`, payload);
      // ★ 这里**不再**调 `/branch` 开关接口（用户 2026-10-13 拍板去掉那个开关：
      //   分支始终可用，防误点靠点「🌿 分支」之后的确认弹窗）。
      m.close();
      toastOk('设置已更新');
      await openSession(root, detail.id, signal);
      await refreshSessions(root, signal);
    } catch (err) {
      toastErr(err.toDisplay ? err.toDisplay() : String(err));
    } finally {
      restore();
    }
  });
}

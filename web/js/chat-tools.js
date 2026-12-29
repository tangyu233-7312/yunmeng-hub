import { api, request, session } from 'hne/api';
import { $, esc, modal } from 'hne/ui';

export async function consumeStream(response, handlers) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  let buffer = '';
  let eventName = 'message';
  let dataLines = [];

  const flush = () => {
    if (!dataLines.length) {
      eventName = 'message';
      return;
    }
    const raw = dataLines.join('\n');
    dataLines = [];
    const name = eventName;
    eventName = 'message';
    let data = {};
    try {
      data = JSON.parse(raw);
    } catch {
      return; // 解析不了的片段直接跳过，不能因此中断整个流
    }
    if (name === 'meta') handlers.onMeta?.(data);
    else if (name === 'notes') handlers.onNotes?.(data);
    else if (name === 'reason') handlers.onReason?.(data.delta || '');
    else if (name === 'delta') handlers.onDelta?.(data.delta || '');
    else if (name === 'translating') handlers.onTranslating?.(data);
    else if (name === 'image_start') handlers.onImageStart?.(data);
    else if (name === 'image') handlers.onImage?.(data);
    else if (name === 'done') handlers.onDone?.(data);
    else if (name === 'error') handlers.onError?.(data);
  };

  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let index;
    while ((index = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, index).replace(/\r$/, '');
      buffer = buffer.slice(index + 1);

      if (line === '') {
        // 空行 = 一条事件结束（SSE 规范的硬性约定）
        flush();
      } else if (line.startsWith(':')) {
        // 注释行（心跳），忽略
      } else if (line.startsWith('event:')) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith('data:')) {
        dataLines.push(line.slice(5).trim());
      }
    }
  }
  flush();
}

export function detailPage(id, signal) {
  return api.get(`/narrative/sessions/${id}`, { with_prompt: false, message_limit: 40 }, { signal });
}

// 仅本标签页持有草稿。快速切换时，以原始会话的键确认接收，避免清掉下一份草稿。
const prefix = 'hne:draft:';
const pending = new Map();
export const drafts = {
  key(detail) {
    if (!session.user?.id || !detail?.id) return '';
    return `${prefix}${session.user.id}:${detail.id}:${detail.created_at}`;
  },
  read(key) {
    if (!key) return null;
    try {
      return pending.get(key) ?? JSON.parse(sessionStorage.getItem(key) || 'null');
    } catch {
      return pending.get(key);
    }
  },
  write(key, text, requestKey = null) {
    if (!key) return;
    const value = { text, requestKey };
    if (text) pending.set(key, value);
    else pending.delete(key);
    try {
      if (text) sessionStorage.setItem(key, JSON.stringify(value));
      else sessionStorage.removeItem(key);
    } catch { /* 存储不可用时留在内存。 */ }
  },
  begin(key, text) {
    const old = this.read(key);
    const id = (old?.text?.trim() === text && old.requestKey) || crypto.randomUUID?.() ||
      Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('');
    this.write(key, text, id);
    return id;
  },
  accepted(key, id) {
    if (this.read(key)?.requestKey === id) this.write(key, '');
  },
};
window.addEventListener('hne-session-end', () => {
  pending.clear();
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith(prefix)) sessionStorage.removeItem(key);
    }
  } catch { /* 仅内存模式 */ }
});

export async function exportStory(detail, format, signal) {
  // 始终从服务端重新读取整条世界线。只导出阅读所需字段，不写入模型配置或推理内容。
  const head = await detailPage(detail.id, signal);
  const pick = ({ role, content, translation, created_at }) => ({
    role, content: translation?.display === 'content' ? content : (translation?.text || content), created_at,
  });
  const pages = [head.messages.map(pick)];
  let before = head.messages[0]?.id;
  let more = head.messages_truncated;
  while (more && before) {
    const page = await api.get(`/narrative/sessions/${head.id}/messages`,
      { before_id: before, limit: 200 }, { signal });
    if (!page.items.length || page.items[0].id >= before) break;
    before = page.items[0].id;
    pages.push(page.items.map(pick));
    more = page.has_more;
  }
  const messages = pages.reverse().flat();
  if (more || messages.length !== head.messages_total) throw new Error('对话已变化，请刷新后重新导出');
  const story = { version: 1, title: head.title, messages };
  const data = format === 'json' ? JSON.stringify(story, null, 2)
    : ['# ' + head.title, ...messages.map(m =>
        `## ${m.role === 'user' ? '我' : '角色'}\n\n${m.content}`)].join('\n\n');
  const link = document.createElement('a');
  link.download = (head.title.replace(/[<>:"/\\|?*\x00-\x1f]/g, '_').slice(0, 90) || '故事') + '.' + format;
  link.href = URL.createObjectURL(new Blob([data], { type: 'text/plain;charset=utf-8' }));
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 30000);
}

// 查找独立于对话滚动区。只取命中片段，选中后再加载这一句和之前的两条消息。
export function findMessages(detail, signal) {
  if (!detail || signal.aborted) return;
  const url = `/narrative/sessions/${detail.id}/messages`;
  const name = role => role === 'user' ? '我' : detail.character_card?.name || '助手';
  const m = modal({
    title: '查找会话原文', width: 'story-lookup',
    bodyHTML: `<form class="story-find">
        <input type="search" autocomplete="off" aria-label="查找内容" maxlength="100" required
          placeholder="输入人物、地点或一段话">
        <button class="btn" type="submit">查找</button>
      </form>
      <p class="hint" role="status">搜索这条世界线中模型收发的正文，包含未加载的消息，不含译文和思考过程。</p>
      <div class="find-list"></div>
      <button class="btn sm sec" data-find-more hidden>更多结果</button>`,
    footHTML: '<button class="btn" data-close>完成</button>',
  });
  signal.addEventListener('abort', m.close, { once: true, signal: m.signal });
  const list = $('.find-list', m.body);
  const field = $('input', m.body);
  const note = $('[role=status]', m.body);
  const more = $('[data-find-more]', m.body);
  let active, query, cursor;
  m.signal.addEventListener('abort', () => active?.abort());

  async function search(append) {
    if (!append) {
      query = field.value.trim();
      field.value = query;
      if (!query) return field.reportValidity();
      cursor = undefined;
      list.replaceChildren();
    }
    active?.abort();
    const controller = active = new AbortController();
    more.hidden = true;
    note.textContent = '正在查找…';
    try {
      const { data } = await request('POST', url + '/search', {
        body: { query, before_id: cursor }, signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      list.insertAdjacentHTML('beforeend', data.items.map(row => `
        <button class="find-hit" data-hit="${row.id}">
          <strong>${esc(name(row.role))}</strong>
          <span>${esc(row.left)}<mark>${esc(row.match)}</mark>${esc(row.right)}</span>
        </button>`).join(''));
      cursor = data.items.at(-1)?.id;
      more.hidden = !data.has_more;
      note.textContent = list.childElementCount
        ? `已显示 ${list.childElementCount} 条，按时间倒序。点选一条查看前后文。`
        : '没有找到这段话，试试更短的关键词。';
    } catch (err) {
      if (controller.signal.aborted) return;
      note.textContent = err.toDisplay?.() || '查找失败，请重试。';
      more.hidden = !append;
    }
  }
  $('form', m.body).onsubmit = e => { e.preventDefault(); search(false); };
  more.onclick = () => search(true);
  list.onclick = e => {
    const hit = e.target.closest('[data-hit]');
    if (!hit) return;
    const hits = [...list.children];
    let index = hits.indexOf(hit), request;
    const context = modal({
      title: '原文与前后文', width: 'story-lookup',
      footHTML: `<div class="hit-pager">
        <button class="btn sec sm" data-newer aria-keyshortcuts="ArrowLeft">← 较新</button>
        <output aria-live="polite"></output>
        <button class="btn sec sm" data-older aria-keyshortcuts="ArrowRight">较早 →</button>
      </div><button class="btn sec" data-close>返回结果</button>`,
    });
    m.signal.addEventListener('abort', context.close, { once: true, signal: context.signal });
    const newer = $('[data-newer]', context.foot), older = $('[data-older]', context.foot);
    newer.onclick = () => display(index - 1);
    older.onclick = () => display(index + 1);
    context.root.addEventListener('keydown', event => {
      if (event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
      if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
        event.preventDefault();
        display(index + (event.key === 'ArrowLeft' ? -1 : 1));
      }
    });
    async function display(next) {
      if (!hits[next]) return;
      index = next;
      const current = hits[index];
      const id = Number(current.dataset.hit);
      const match = $('mark', current).textContent;
      request?.abort();
      request = new AbortController();
      const signal = AbortSignal.any([context.signal, request.signal]);
      newer.disabled = !index;
      older.disabled = index === hits.length - 1;
      $('output', context.foot).textContent = `${index + 1} / ${hits.length}`;
      context.body.textContent = '正在读取…';
      try {
        const page = await api.get(`${url}/${id}/context`, null, { signal });
        if (signal.aborted) return;
        context.body.innerHTML = page.items.map(row => {
          const text = row.content;
          const i = row.id === id ? text.indexOf(match) : -1;
          const body = i < 0 ? esc(text) :
            `${esc(text.slice(0, i))}<mark>${esc(match)}</mark>${esc(text.slice(i + match.length))}`;
          return `<article class="found-msg" ${row.id === id ? 'data-current' : ''}>
            <strong>${esc(name(row.role))}</strong><p>${body}</p></article>`;
        }).join('');
        const target = $('mark', context.body) || $('[data-current]', context.body);
        target?.scrollIntoView({ block: 'center' });
      } catch (err) {
        if (!signal.aborted) context.body.textContent = err.toDisplay?.() || '读取失败，请重试。';
      }
    }
    display(index);
  };
}

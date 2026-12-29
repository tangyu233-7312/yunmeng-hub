/* 工作台只在本机记录按账号区分的资源引用。名称和权限每次向服务端核实。 */
import { api, session } from 'hne/api';
import { $, esc, modal, toastWarn } from 'hne/ui';
import { icon } from 'hne/folio';

const names = { chat: '会话', cards: '角色卡', books: '世界书', presets: '预设', providers: '模型', plugins: '插件' };
const commands = [
  ['home', '故事首页', 'chat'], ['story', '新建会话', 'plus'], ['pure', '新建纯聊天', 'chat'],
  ['cards', '角色卡', 'cards'], ['books', '世界书', 'books'], ['presets', '提示词预设', 'presets'],
  ['providers', '模型配置', 'providers'], ['plugins', '插件', 'plugins'], ['storage', '存储设置', 'storage'],
  ['reading', '外观与阅读', 'palette'], ['reqlog', '请求日志', 'log'], ['about', '关于与诊断', 'about'],
].map(([command, title, symbol]) => ({ command, title, symbol }));
const pinKey = () => 'ymh:pins:' + session.user?.id;
const identity = r => r.area + ':' + r.id;
function readPins() {
  try {
    const list = JSON.parse(localStorage.getItem(pinKey()));
    if (!Array.isArray(list)) return [];
    return list.filter(r => r && Object.hasOwn(names, r.area) && Number.isSafeInteger(r.id) && r.id > 0)
      .slice(0, 12).map(({ area, id }) => ({ area, id }));
  } catch { return []; }
}

function savePins(items) {
  try { localStorage.setItem(pinKey(), JSON.stringify(items)); }
  catch { toastWarn('未能保存常用项目，请检查浏览器存储设置。'); return false; }
  window.dispatchEvent(new Event('hne-pins'));
  return true;
}

const find = (body, signal) => api.post('/workspace/find', body, undefined, { signal });

// 较大的下拉列表用名称按需检索。更新匹配项时保留已选项，必须显式选择才会改绑定。
export function searchOptions(dialog, area, rows) {
  if (rows.length < 100) return;
  const cards = area === 'cards';
  const select = $(cards ? '[name=character_card_id]' : '[name=world_book_id]', dialog.root);
  if (!select) return;
  const input = document.createElement('input');
  input.type = 'search';
  input.maxLength = 100;
  input.placeholder = '按名称查找全部可用' + names[area];
  input.setAttribute('aria-label', input.placeholder);
  const info = document.createElement('div');
  info.className = 'hint';
  info.setAttribute('aria-live', 'polite');
  select.before(input);
  select.after(info);
  const blank = select.querySelector('option[value=""]');
  let timer, pending;
  input.addEventListener('input', () => {
    clearTimeout(timer);
    pending?.abort();
    info.textContent = '正在查找…';
    timer = setTimeout(async () => {
      pending = new AbortController();
      const signal = AbortSignal.any([pending.signal, dialog.signal]);
      try {
        const q = input.value.trim();
        const results = q ? await api.get('/workspace/options/' + area, { q }, { signal }) : rows;
        if (signal.aborted) return;
        const current = select.selectedOptions[0];
        const options = results.filter(r => String(r.id) !== current?.value).map(r => new Option(
          cards ? `${r.name}${r.is_owner ? '' : '（公开卡）'} #${r.id}${r.has_greeting ? '' : ' · 无开场白'}` : r.name,
          String(r.id)));
        select.replaceChildren(...new Set([blank, current, ...options].filter(Boolean)));
        if (current) current.selected = true;
        info.textContent = results.length ? '展开下拉框选择，最多显示 100 项。' : '没有匹配项，已保留当前选择。';
      } catch { if (!signal.aborted) info.textContent = '查找失败，已保留当前选择。'; }
    }, 200);
  });
  dialog.signal.addEventListener('abort', () => clearTimeout(timer), { once:true });
}

// 三个小型配置列表一次性返回全部行。在首绘时准备文本，不必为每个按键重读表格或请求后端。
export function filterCatalog(root, area, items, fields, states) {
  const grid = $(`[data-view="${area}"]`, root);
  if (!grid || !items.length) return;
  const nodes = new Map([...grid.querySelectorAll('[data-id]')].map(el => [Number(el.dataset.id), el]));
  const entries = items.map(item => ({
    node: nodes.get(item.id),
    text: fields(item).join(' ').toLowerCase(),
    flags: states.map(([, test]) => test(item)),
  }));
  const bar = document.createElement('div');
  bar.className = 'catalog-tools';
  bar.innerHTML = `<label>${icon('search')}<input type="search" placeholder="筛选${names[area]}" aria-label="筛选${names[area]}"></label>
    <select aria-label="按状态筛选"><option value="">全部状态</option>
      ${states.map(([name], i) => `<option value="${i}">${esc(name)}</option>`).join('')}</select>
    <output>共 ${entries.length} 项</output>`;
  const panel = area === 'providers' ? grid.closest('.panel') : grid;
  panel.before(bar);
  const input = $('input', bar), filter = $('select', bar), count = $('output', bar);
  bar.addEventListener('input', () => {
    const q = input.value.trim().toLowerCase();
    let visible = 0;
    for (const record of entries) {
      const show = (!filter.value || record.flags[Number(filter.value)]) && record.text.includes(q);
      if (record.node) record.node.hidden = !show;
      if (show) visible++;
    }
    count.textContent = visible ? `${visible} / ${entries.length} 项` : '没有匹配项';
    panel.hidden = visible === 0;
  });
}
const short = r => [names[r.area], r.archived ? '已归档' : '', r.subtitle].filter(Boolean).join(' · ');

// 只有固定了项目才查目录。切换页面或连续增删时丢弃旧结果。
export function bindHomePins(box, signal) {
  let pending;
  async function refresh() {
    pending?.abort();
    const pins = readPins();
    box.replaceChildren();
    if (!pins.length) return;
    pending = new AbortController();
    const request = AbortSignal.any([pending.signal, signal]);
    try {
      const list = await find({ pins }, request);
      if (request.aborted || !box.isConnected) return;
      box.innerHTML = list.map((r, index) => `<button type="button" data-link="${index}" title="${esc(short(r))}">
        ${icon(r.area, 17)}<span>${esc(r.title)}</span></button>`).join('');
      box.onclick = e => {
        const link = e.target.closest('button[data-link]');
        if (link) window.dispatchEvent(new CustomEvent('hne-open-item', { detail: list[link.dataset.link] }));
      };
    } catch { /* 首页仍可继续会话。 */ }
  }
  // 页面退出后释放监听。首页被会话面板替换时也不再请求目录。
  const changed = () => { if (box.isConnected) refresh(); else window.removeEventListener('hne-pins', changed); };
  window.addEventListener('hne-pins', changed, { signal });
  refresh();
}

export function openFinder(choose) {
  if (!session.user?.id || $('#modal-root .modal-mask') || $('dialog[open]')) return;
  const win = modal({
    title: '全局查找',
    width: 'finder',
    bodyHTML: `<label class="lookup-input">${icon('search', 22)}
        <input type="search" placeholder="查找标题、名称或模型 ID" maxlength="100" aria-label="查找我的项目" autocomplete="off" />
      </label>
      <div class="lookup-tabs">
        ${Object.entries({ all:'全部', ...names }).map(([area, label]) =>
          `<button data-area="${area}" aria-pressed="${area === 'all'}">${label}</button>`).join('')}
      </div>
      <div class="lookup-status" aria-live="polite"></div>
      <div class="lookup-list"></div>`,
    footHTML: `<span>↑ ↓ 选择　Enter 打开　Esc 返回</span><span>仅查找当前账号</span>`,
  });
  const input = $('input', win.body), list = $('.lookup-list', win.body), status = $('.lookup-status', win.body);
  let area = 'all', selected = 0, rows = [], pins = readPins(), timer, pending;
  const pinned = r => pins.some(item => identity(r) === identity(item));
  const highlight = n => {
    selected = n;
    list.querySelectorAll('.lookup-row').forEach((node, i) => node.classList.toggle('chosen', i === selected));
    list.children[n]?.scrollIntoView({ block: 'nearest' });
  };
  function draw() {
    const top = list.scrollTop;
    list.innerHTML = rows.map((r, index) => `<div class="lookup-row ${index === selected ? 'chosen' : ''}">
      <button class="lookup-go" data-open="${index}">
        ${icon(r.symbol || r.area, 19)}<strong>${esc(r.title)}</strong>
        <span>${esc(r.command ? '功能' : short(r))}</span>
      </button>
      ${r.command ? '' : `<button data-pin="${index}" aria-pressed="${pinned(r)}"
        title="${pinned(r) ? '取消固定' : '固定到首页'}" aria-label="${pinned(r) ? '取消固定' : '固定到首页'} ${esc(r.title)}">${icon('pin')}</button>`}
      </div>`).join('');
    list.scrollTop = top;
  }
  async function run() {
    clearTimeout(timer);
    pending?.abort();
    pending = new AbortController();
    const signal = AbortSignal.any([pending.signal, win.signal]);
    const q = input.value.trim(), home = !q && area === 'all';
    const options = area === 'all' ? commands.filter(c => c.title.includes(q)) : [];
    rows = [];
    selected = 0;
    list.replaceChildren();
    status.textContent = '正在查找…';
    try {
      const found = home && !pins.length ? [] : await find(home ? { pins } :
        { q, area: area === 'all' ? null : area }, signal);
      if (signal.aborted) return;
      if (home && found.length !== pins.length) {
        // 已删除的引用从本机列表移除。不要覆盖其它标签页刚写入的内容。
        if (JSON.stringify(readPins()) === JSON.stringify(pins)) {
          pins = found.map(({ area, id }) => ({ area, id }));
          savePins(pins);
        }
      }
      rows = [...found, ...options];
      status.textContent = home ? (found.length ? '常用项目与快捷操作' : '快捷操作　·　查找项目后可固定到首页')
        : !rows.length ? '没有找到，试试更短的名称。'
        : area === 'all' ? '每类最多显示 4 项，选择分类可查看更多' : '最多显示 24 项，输入名称可缩小范围';
    } catch {
      if (signal.aborted) return;
      rows = options;
      status.textContent = '目录未能载入，重新输入可重试。';
    }
    draw();
  }
  function open(n) {
    const row = rows[n];
    if (!row) return;
    win.close();
    choose(row);
  }
  win.body.addEventListener('click', e => {
    const button = e.target.closest('button');
    if (!button) return;
    const data = button.dataset;
    if (data.area) {
      area = data.area;
      win.body.querySelectorAll('[data-area]').forEach(b => b.setAttribute('aria-pressed', String(button === b)));
      input.focus();
      run();
    } else if (data.open !== undefined) open(Number(data.open));
    else if (data.pin !== undefined) {
      const r = rows[data.pin];
      if (!r) return;
      pins = readPins();
      const remove = pinned(r);
      if (!remove && pins.length >= 12) return toastWarn('最多固定 12 项，请先取消一项。');
      const next = remove ? pins.filter(item => identity(item) !== identity(r)) : [{area:r.area,id:r.id}, ...pins];
      if (!savePins(next)) return;
      pins = next;
      input.focus();
      if (!input.value.trim() && area === 'all') run();
      else draw();
    }
  });
  input.addEventListener('keydown', e => {
    if (!rows.length || e.isComposing) return;
    if (e.key === 'Enter') { e.preventDefault(); open(selected); }
    if (['ArrowDown','ArrowUp'].includes(e.key)) {
      e.preventDefault();
      highlight((selected + (e.key === 'ArrowDown' ? 1 : -1) + rows.length) % rows.length);
    }
  });
  function query(e) {
    clearTimeout(timer);
    pending?.abort();
    rows = [];
    list.replaceChildren();
    status.textContent = '正在查找…';
    if (!e.isComposing) timer = setTimeout(run, 180);
  }
  input.addEventListener('input', query);
  input.addEventListener('compositionend', query);
  win.signal.addEventListener('abort', () => clearTimeout(timer), { once: true });
  window.addEventListener('hne-session-end', win.close, { signal: win.signal });
  run();
}

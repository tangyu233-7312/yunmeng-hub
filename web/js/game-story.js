/* 游戏里显示会话的原生节点。只移动已有元素，发送、流式接收、草稿和重试仍由 chat.js 负责。 */
import { esc } from 'hne/ui';
import { api } from 'hne/api';
import { glyph } from 'hne/game-art';

export function chatBridge(main, stage, detail) {
  const targets = new Map();
  const messages = main.querySelector('#messages');
  const choices = main.querySelector('.rp-choices');
  const composer = main.querySelector('.composer');
  const input = composer.querySelector('#composer-input');
  const originalHint = input.placeholder;
  const threadNodes = [...main.querySelectorAll('#chat-alerts, #messages, #pending-reply, #generating-hint, .scroll-bottom')];
  // 先记录全部原位，避免给其他界面的选择器制造第二份同名 ID。
  for (const node of [...threadNodes, choices, composer].filter(Boolean)) {
    const mark = document.createComment('story-slot');
    node.before(mark);
    targets.set(node, mark);
  }
  const restore = node => {
    const mark = targets.get(node);
    if (mark && mark.nextSibling !== node) mark.after(node);
  };
  function move(show, dialogue) {
    const thread = stage.querySelector('.gm-thread');
    const dock = stage.querySelector('.gm-dock');
    const wasNear = messages.scrollHeight - messages.clientHeight - messages.scrollTop < 80;
    const previous = messages.scrollTop;
    const active = show && dialogue;
    stage.toggleAttribute('data-dialogue', active);
    if (thread) thread.hidden = !active;
    if (active && !thread.contains(messages)) {
      thread.append(...threadNodes);
      if (choices) dock.append(choices);
    } else if (!active) {
      for (const node of threadNodes) restore(node);
      restore(choices);
    }
    if (show) {
      if (composer.parentNode !== dock || composer !== dock.lastElementChild) dock.append(composer);
      input.dataset.free = '';
      input.placeholder = active ? '写下对白或行动，按 Enter 发送…' : '输入行动后可推演，也可直接发送给对话模型…';
    } else {
      restore(composer);
      delete input.dataset.free;
      input.placeholder = originalHint;
    }
    if (messages.clientHeight) {
      messages.scrollTop = wasNear && detail.messages.length > 1 ? messages.scrollHeight : previous;
    }
  }
  return { input, move };
}

export function conversationHeader(detail) {
  return `<section class="gm-thread" hidden aria-label="当前会话">
    <header class="gm-conversation-head">
      <b>旅途对话</b>
      <span>${esc(detail.provider?.model_name || '未配置模型')}　·　${detail.round_count || 0} 轮</span>
      <button type="button" data-act="memories" title="剧情与人物记忆">${glyph('行记', 15)}记忆</button>
      <button type="button" data-act="find" title="查找本局消息">${glyph('搜索', 15)}查找</button>
      <button type="button" data-act="settings" title="会话和模型设置">${glyph('偏好', 15)}设置</button>
    </header>
  </section>`;
}

const items = v => Array.isArray(v) ? v.filter(x => typeof x === 'string' && x.trim()) : [];
// 位置、计时、装备和战斗由同一份存档驱动。人情、线索和建议来自本轮剧情。
export function storyHud(stage, s, g) {
  stage.querySelector('.gm-clock').textContent = [s.时刻, s.天气].filter(Boolean).join('　·　');
  const head = stage.querySelector('.gm-hud');
  const fields = [
    ['体魄', s.体魄 == null ? null : [s.体魄, s.体魄上限].filter(x => x != null).join(' / ')],
    ['风铢', s.风铢], ['行囊', s.行囊 ? s.行囊.length + ' 种' : null], ['线索', s.线索?.length],
  ];
  if (g.story.open_world && s.风铢 == null) {
    const coin = g.meters[g.story.currency];
    if (coin) fields[1] = [coin.label, g.state.stats[g.story.currency]];
  }
  head.innerHTML = fields.filter(([, value]) => value != null)
    .map(([key, value]) => `<div><small>${esc(key)}</small><b>${esc(value)}</b></div>`).join('');
  delete head.dataset.rev;
}

function lines(title, values, action) {
  const rows = items(values);
  if (!rows.length) return '';
  return `<section class="gm-notes"><h4>${esc(title)}</h4>${rows.map(text => action
    ? `<button type="button" data-thought="${esc(action(text))}">${esc(text)}${glyph('提交', 14)}</button>`
    : `<p>${esc(text)}</p>`).join('')}</section>`;
}

const discoveryNames = { place:'地点', item:'物品', npc:'人物', quest:'委托', enemy:'敌人', lore:'见闻' };
const expedition = '我想探索一处未知的地方。出发前我留在原地，先打听新路和那边的人物、货物、危险与委托。';

function discoveryList(g,items) {
  return items.map(e => {
    const place = e.kind === 'place' ? e.name : e.at;
    const dest = Object.entries(g.world.map).find(([, p]) => p.name === place);
    const here = dest?.[0] === g.state.location;
    const label = { npc:'交谈 · ', item:e.source === 'find' ? '拾取' : '买入 ', enemy:'挑战', quest:'接受 ' }[e.kind];
    const option = label && g.actions.find(a => a.label === label + e.name && !a.hidden && !a.disabled);
    const nearby = g.state.discoveries?.some(item => item.kind === e.kind && item.name === e.name);
    const unavailable = e.finished || e.status || e.remaining === 0 || nearby;
    const draft = !here ? '我前往' + place + '。' : option?.label ||
      (label && !unavailable && !g.state.fight && !g.actions.some(a => a.label === label + e.name) ? label + e.name : '');
    const note = e.remaining != null ? '库存 ' + e.remaining :
      ({active:'进行中',done:'已完成',failed:'未完成'})[e.status] || (e.finished ? '已完成' : '');
    return `<article class="ow-entry" data-kind="${esc(e.kind)}">
      <div><small>${discoveryNames[e.kind] || '见闻'}　·　${esc(e.at)}</small>
      <b>${esc(e.name)}</b>${e.description ? `<p>${esc(e.description)}</p>` : ''}
      ${e.target ? `<small>目标　${esc(e.target)}</small>` : ''}
      ${note ? `<small>　${esc(note)}</small>` : ''}</div>
      ${draft ? `<button type="button" data-thought="${esc(draft)}" title="${esc(draft)}">${here ? esc(label.trim().replace(' ·','')) : '前往'} ${glyph('提交',13)}</button>` : ''}
    </article>`;
  }).join('');
}

function discoveries(g) {
  const records = g.state.discoveries || [];
  const total = g.state.discovery_count ?? records.length;
  return `<div class="ow-lead">
      <small>旅途手札　/　${total} 项发现</small>
      <b>地图之外</b>
      <p>写下想去的地方，或顺着故事探寻新的目的地。</p>
      <button type="button" data-thought="${esc(expedition)}" data-explore>拟写探索行动 ${glyph('提交',15)}</button>
    </div>
    <p class="ow-hint">发送后才探索，可能额外调用一次模型。</p>
    ${total ? `<div class="ow-archive">
      <div class="ow-filters"><label class="gm-filter">${glyph('搜索',16)}<input type="search" maxlength="100" data-lookup placeholder="搜索全部发现" aria-label="搜索全部发现"></label>
        <select aria-label="发现类型" data-ow-type><option value="">全部</option>${Object.entries(discoveryNames).map(([key,v])=>`<option value="${key}">${v}</option>`).join('')}</select>
      </div>
      <div class="ow-pages" hidden><button type="button" data-page="prev">上一页</button><small aria-live="polite"></small><button type="button" data-page="next">下一页</button></div>
      <div data-results>${discoveryList(g,[...records].reverse().slice(0,32))}</div>
    </div>` : ''}`;
}

// 当前面板只持有一页搜索结果。切页、输入和读档均让旧请求失效。
export function bindArchive(content,g,url,signal) {
  const box=content.querySelector('.ow-archive');
  if (!box) return;
  const input=box.querySelector('[data-lookup]');
  const select=box.querySelector('[data-ow-type]');
  const rows=box.querySelector('[data-results]');
  const pages=box.querySelector('.ow-pages');
  const label=pages.querySelector('small');
  let cursors=[null], next=null, revision=0, timer;
  async function load(id) {
    if (!box.isConnected || id!==revision) return;
    const query={q:input.value.trim(),kind:select.value};
    if(cursors.at(-1)!=null) query.before=cursors.at(-1);
    pages.hidden=false;
    label.textContent='查询中…';
    const buttons=pages.querySelectorAll('button');
    buttons.forEach(b => b.disabled=true);
    try {
      const page=await api.get(url+'/discoveries',query,{signal});
      if (!box.isConnected || id!==revision) return;
      if (page.rev!==g.rev) throw new Error('进度已变化，重新打开探索查看');
      next=page.next;
      rows.innerHTML=discoveryList(g,page.items);
      label.textContent=page.items.length ? `第 ${cursors.length} 页` : '未找到记录';
      buttons[0].disabled=cursors.length===1;
      buttons[1].disabled=next==null;
      pages.hidden=page.items.length>0 && next==null && cursors.length===1;
    } catch(err) {
      if (box.isConnected && id===revision) {
        label.textContent=err.message || '查询失败';
        rows.replaceChildren();
      }
    }
  }
  function reset(delay) {
    clearTimeout(timer);
    cursors=[null];
    const id=++revision;
    timer=setTimeout(()=>load(id),delay);
  }
  input.oninput=()=>reset(200);
  select.onchange=()=>reset(0);
  pages.onclick=ev=>{
    const button=ev.target.closest('button[data-page]');
    if (!button) return;
    ev.stopPropagation();
    if (button.dataset.page==='prev') cursors.pop();
    else cursors.push(next);
    load(++revision);
  };
  if ((g.state.discovery_count ?? g.state.discoveries?.length ?? 0) > 32) load(++revision);
}

export function storyPanel(g, tab, s, resource) {
  switch (tab) {
    case '探索': return discoveries(g);
    case '行动':
      return lines('眼前的线索', items(s.线索).slice(-2), t => `我想进一步查证这条线索：「${t}」。`);
    case '任务':
      return lines('在意的委托', s.委托, t => `我打算先处理这件事：「${t}」。`) +
        lines('已知线索', s.线索) || '<p>还没有接受委托。</p>';
    case '见闻':
      return lines('线索', s.线索) + lines('新路', s.新路) + lines('人情', s.人情) || '<p>旅途中还没有新见闻。</p>';
    case '人物':
      return lines('同行', s.同行) + lines('人情', s.人情) + g.story.people.filter(p =>
        !p.hidden || [...items(s.同行), ...items(s.人情)].some(t => t.includes(p.name))).map(p => {
        const face = resource(p.image);
        const meet = '交谈 · ' + p.name;
        const nearby = g.actions.some(a => a.label === meet && !a.hidden && !a.disabled);
        const draft = p.where && !nearby ? '我前往' + p.where + '。' : '我想找' + p.name + '聊聊。';
        return `<button type="button" class="gm-face" data-thought="${esc(draft)}">
          ${face ? `<img src="${esc(face)}" alt="" loading="lazy" referrerpolicy="no-referrer">` : ''}
          <span><b>${esc(p.name)}</b><small>${esc([p.info, p.where].filter(Boolean).join(' · '))}</small></span>${glyph('提交', 15)}</button>`;
      }).join('');
    case '状态':
      return `<div class="gm-tools"><button data-act="memories" type="button">剧情与人物记忆</button><button data-act="edit-state" type="button">纠正会话状态</button></div>` +
        Object.entries(s).filter(([k]) => k !== '行动建议').map(([k, v]) =>
          lines(k, Array.isArray(v) ? v : [String(v ?? '')])).join('');
    case '行记':
      return lines('身份', [s.身份]) + lines('沿途见闻', s.线索) + lines('人情约定', s.人情) +
        lines('发现的路', s.新路) + '<small>完整旅程保存在对话中，可按关键词查找。</small>';
    default:
      return null;
  }
}

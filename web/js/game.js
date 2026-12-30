/* 规则来自会话，界面只预览动作并提交 ID。网页、桌面和卡内按钮走同一入口。 */
import { api } from 'hne/api';
import { sections, showWorld } from 'hne/game-world';
import { esc, mountRich } from 'hne/ui';
import { glyph, landscape } from 'hne/game-art';
import { bindArchive, chatBridge, conversationHeader, storyHud, storyPanel } from 'hne/game-story';

const views = new WeakMap();

const time = (t) =>
  `第 ${Math.floor(t / 1440) + 1} 日　${String(Math.floor(t / 60) % 24).padStart(2, '0')}:${String(t % 60).padStart(2, '0')}`;
const btn = (kind, value, label, cls = '') =>
  `<button type="button" data-${kind}="${esc(value)}" class="${cls}">${esc(label)}</button>`;
const slots = {
  quick: '快速存档',
  auto: '自动存档',
  1: '存档一',
  2: '存档二',
  3: '存档三',
  4: '存档四',
  5: '存档五',
};
const duration = (minutes) =>
  [
    Math.floor(minutes / 60) ? Math.floor(minutes / 60) + ' 小时' : '',
    minutes % 60 ? (minutes % 60) + ' 分钟' : '',
  ]
    .filter(Boolean)
    .join(' ');
const details = (a) =>
  [
    duration(a.minutes),
    ...Object.entries(a.cost).map(([k, n]) => k + ' −' + n),
    ...Object.entries(a.consume).map(([k, n]) => k + ' ×' + n),
    a.check ? `${a.check.stat} · ${a.check.chance}%` : '',
    a.disabled,
  ]
    .filter(Boolean)
    .join('　');
const plus = (n) => (n >= 0 ? '+' + n : '−' + Math.abs(n));
const test = (roll) =>
  !roll
    ? ''
    : `<div class="gm-roll">
  <strong>${roll.face ?? '20'}</strong><span>${esc(roll.stat)} ${plus(roll.bonus)}　难度 ${roll.dc}
  <small>${roll.face ? `合计 ${roll.total} · ${roll.rank}` : `投一枚二十面骰 · 成功率 ${roll.chance}%`}</small></span></div>`;

function signature(g, source, remote) {
  const { scene, state: s } = g;
  const phase = g.facts.hour < 6 || g.facts.hour >= 19 ? 'night' : g.facts.hour >= 16 ? 'evening' : 'day';
  const id =
    s.media.illustration && source(s.media.illustration)
      ? s.media.illustration
      : phase === 'night' && source(scene.night)
        ? scene.night
        : scene.background;
  const key = JSON.stringify([phase, scene.landscape, g.facts.weather, id, scene.cast, remote]);
  return { key, phase, pic: source(id), faces: (scene.cast || []).map(source).filter(Boolean) };
}

function routeSummary(trip) {
  if (!trip) return '';
  return `<div class="gm-route-info"><b>${trip.locations.map(esc).join('　→　')}</b>
    <span>${trip.preference === 'cheap' ? '节省路费' : '优先用时'}　·　${duration(trip.minutes)}　${trip.currency ? esc(trip.currency) + ' ' + trip.fare : ''}</span>
    <small>预计抵达　${time(trip.arrival)}</small></div>`;
}

function trackers(g) {
  const k = g.state.tracked;
  if (!k || !Object.hasOwn(g.world.quests, k)) return '';
  const q = g.world.quests[k],
    next = q.objectives?.find((x) => !x.met);
  return `<button class="gm-track" type="button" data-tab="任务">${glyph('任务', 15)}<span>${esc(q.name)}${next ? '　·　' + esc(next.text) : ''}</span>${glyph('提交', 14)}</button>`;
}

function choices(steps) {
  if (!steps?.length) return '';
  return `<label class="gm-next">接着做<select data-next><option value="">选择下一步</option>
    ${steps.map((x) => `<option value="${esc(x.id)}">${esc(x.group)}　·　${esc(x.label)}</option>`).join('')}</select>
    <button data-append type="button">加入计划</button></label>`;
}

function layout(stage, g, detail) {
  stage.innerHTML = `<div class="gm-wrap">
    <aside class="gm-rail">
      <div class="gm-mast"><div class="gm-brandmark">${glyph('行动', 29)}</div><h2>${esc(g.title)}</h2></div>
      <nav aria-label="游戏面板"></nav>
      <div class="gm-util"><button type="button" data-save="quick" title="快速存档">${glyph('存档')}<span>快存</span></button>
      <button type="button" data-close>${glyph('返回')}<span>回到对话</span></button></div>
    </aside>
    <main class="gm-main">
      <div class="gm-scene">
        <div class="gm-art"></div>
        <div class="gm-place"><div><small class="gm-clock"></small><h3></h3></div>
        <div class="gm-hud"></div></div>
      </div>
      ${conversationHeader(detail)}
      <div class="gm-body">
        <div class="gm-panel-title"><span></span><button type="button" data-dismiss>回到剧情　×</button></div>
        <div role="status" class="gm-feedback"></div><div class="gm-content"></div>
      </div>
      <div class="gm-dock">
        <div class="gm-switch">
          ${btn('dialogue', '', '剧情对话')}${btn('rules', '', '规则操作')}
          <span class="gm-plans">${btn('plan', 'local', '本地推演')}${g.hasModel ? btn('plan', 'ai', 'AI 推演') : ''}</span>
          <span class="gm-dock-status" role="status"></span>
        </div>
      </div>
    </main>
  </div>`;
}

function paintScene(stage, g, source, remote, old) {
  const { state: s, scene } = g;
  const art = stage.querySelector('.gm-art');
  const { key, phase, pic, faces } = signature(g, source, remote);
  if (art.dataset.signature !== key) {
    art.dataset.signature = key;
    art.innerHTML = `${landscape(phase, scene.landscape, g.facts.weather)}
      ${pic ? '<img class="gm-bg" referrerpolicy="no-referrer" alt="场景">' : ''}
      <div class="gm-cast">${faces.map(() => '<img alt="在场人物" referrerpolicy="no-referrer">').join('')}</div>`;
    art.querySelectorAll('img').forEach((img) => {
      img.onerror = () => img.remove();
    });
    if (pic) art.querySelector('.gm-bg').src = pic;
    art.querySelectorAll('.gm-cast img').forEach((img, i) => {
      img.src = faces[i];
    });
  }
  const point = stage.querySelector('.gm-place h3');
  point.textContent = scene.name || g.world.map[s.location]?.name || s.location || '序章';
  stage.querySelector('.gm-clock').textContent = [time(s.time), g.facts.season, g.facts.weather]
    .filter(Boolean)
    .join('　·　');
  const head = stage.querySelector('.gm-hud');
  const stats = panelStats(g, old);
  if (head.dataset.rev !== g.rev) {
    head.innerHTML = stats;
    head.dataset.rev = g.rev;
  }
}

function panelStats(g, old) {
  return g.hud
    .map((k) => {
      const meter = g.meters[k],
        n = g.state.stats[k];
      const d = n - (old?.[k] ?? n);
      const ratio = (100 * (n - meter.min)) / (meter.max - meter.min || 1);
      return `<div><small>${esc(meter.label)}</small> <b>${n}${meter.max ? ' / ' + meter.max : ''}</b>
      ${d ? `<em>${plus(d)}</em>` : ''}
      ${meter.max ? `<span class="gm-meter"><i style="width:${ratio}%"></i></span>` : ''}</div>`;
    })
    .join('');
}

function fieldLabel(g, path) {
  const [group, ...tail] = path.split('.');
  const key = tail.join('.');
  const labels = {
    location: '地点',
    day: '日期',
    weight: '负重',
    team: '同行人数',
    combat: '交战中',
    season: '季节',
    weather: '天气',
  };
  const units = {
    items: '行囊',
    gear: '装备',
    bonus: '加成',
    bonds: '关系',
    party: '同行',
    quests: '任务',
    npc: '行踪',
    event: '事件',
    business: '产业',
    owns: '持有',
    visited: '到访',
  };
  if (group === 'stats') return g.meters[key]?.label || key;
  if (group === 'vars') return key.split('.').join(' · ');
  if (!key) return labels[path] || path;
  const title = g.world.labels[group]?.[key] || key;
  return (units[group] || group) + ' · ' + title;
}
function fieldValue(g, k, v) {
  if (v === null || v === undefined) return '—';
  if (typeof v === 'boolean') return v ? '是' : '否';
  if (k === 'location' || k.startsWith('npc.')) return g.world.map[v]?.name ?? v;
  if (k.startsWith('quests.') || k.startsWith('event.')) {
    return (
      {
        done: '已完成',
        active: '进行中',
        failed: '失败',
        waiting: '待发生',
        cooldown: '冷却中',
        available: '可接取',
      }[v] || v
    );
  }
  return v;
}
function statPanel(g) {
  return Object.entries(g.facts)
    .filter(
      ([k, v]) =>
        k.startsWith('stats.') ||
        k.startsWith('vars.') ||
        (k.startsWith('bonus.') && v) ||
        k === 'location' ||
        k === 'turn',
    )
    .map(
      ([k, v]) =>
        `<div class="gm-row"><span>${k === 'turn' ? '行动次数' : esc(fieldLabel(g, k))}</span><b>${esc(fieldValue(g, k, v))}</b></div>`,
    )
    .join('');
}
function journal(g) {
  return (
    [...g.state.log]
      .reverse()
      .map(
        (x) => `<article>
    <small>${time(x.time)} · ${esc(x.label)}</small>
    ${x.intent ? '<p>' + esc(x.intent) + '</p>' : ''}<p>${esc(x.text)}</p>${test(x.roll)}${x.prose ? '<p>' + esc(x.prose) + '</p>' : ''}
    <small>${Object.entries(x.delta)
      .map(
        ([name, pair]) =>
          esc(fieldLabel(g, name)) + '　' + pair.map((v) => esc(fieldValue(g, name, v))).join(' → '),
      )
      .join('　')}</small>
    </article>`,
      )
      .join('') || '<p>行动后会在这里记下经历和检定结果。</p>'
  );
}

function storage(g) {
  return (
    '<p>存档记录本局的游戏进度与行记。读档保留聊天原文，上一步可从自动存档找回。</p>' +
    Object.entries(slots)
      .map(([id, title]) => {
        const x = g.slots[id];
        return `<article class="gm-row"><div>${title}<small>${x ? esc(time(x.time) + ' · ' + (x.location || '第 ' + x.turn + ' 步') + ' · ' + x.title) : '空'}</small></div>
        ${id !== 'auto' ? btn('save', id, x ? '覆盖' : '存入') : ''}${x ? btn('load', id, '读取') : ''}</article>`;
      })
      .join('')
  );
}

function setupMedia(stage) {
  const loops = new Map();
  function stop() {
    for (const audio of loops.values()) audio.pause();
    loops.clear();
  }
  const watcher = new MutationObserver(() => {
    if (!stage.isConnected) {
      stop();
      watcher.disconnect();
    }
  });
  watcher.observe(document.body, { childList: true, subtree: true });
  return {
    stop,
    sync(sources) {
      for (const [src, audio] of loops) {
        if (!sources.includes(src)) {
          audio.pause();
          loops.delete(src);
        }
      }
      for (const src of sources.filter(Boolean)) {
        if (loops.has(src)) continue;
        const audio = new Audio(src);
        audio.volume = 0.34;
        audio.loop = true;
        loops.set(src, audio);
        audio.play().catch(() => {
          loops.delete(src);
        });
      }
    },
  };
}

export function mountGame(main, detail, { resume = false, signal, refresh } = {}) {
  // 同一会话收到下一轮时复用素材与面板，版本变化后重新读取游戏。
  const last = views.get(main);
  const view = resume && last?.id === detail.id ? last : { id: detail.id };
  views.set(main, view);
  const entry = main.querySelector('#game-enter');
  const stage = document.createElement('dialog');
  stage.className = 'game-stage';
  stage.setAttribute('aria-label', '游戏模式');
  stage.hidden = true;
  main.append(stage);
  const media = setupMedia(stage);
  const url = '/narrative/sessions/' + detail.id + '/game';
  const key = 'hne.game.read.' + detail.id;
  let g = view.game?.rev === detail.game_revision ? view.game : null,
    busy = false,
    tab = view.tab || '行动',
    pendingTab = '',
    selected,
    confirm,
    message = '';
  let remote = !!view.remote,
    audioOn = !!view.audio,
    zoom = view.zoom || 100;
  let proposal = null,
    businessName = '',
    voice = null;
  const stopVoice = () => {
    if (voice) window.speechSynthesis?.cancel();
    voice = null;
  };
  const nameBox = () => `<label class="gm-name">产业名称（可选）
    <input maxlength="24" data-business value="${esc(businessName)}" placeholder="给新产业取名">
    </label>`;
  // 移动原生编辑器，草稿、输入法、停止、配置模型和发送校验只有一份。
  const { input, move } = chatBridge(main, stage, detail);
  let dialogue = view.dialogue ?? !!main.querySelector('.rp-choices');
  const showThread = () => stage.removeAttribute('data-panel-open');
  function fill(text) {
    showThread();
    main.dispatchEvent(new CustomEvent('hne-draft', { detail: text }));
  }

  function choiceDraft(id) {
    const option = g.actions.find(a => a.id === id);
    if (option) fill(option.label);
  }

  function attachComposer() {
    const dock = stage.querySelector('.gm-dock');
    if (!dock || stage.hidden) return;
    move(true, dialogue);
    dock.querySelector('.gm-switch').hidden = !!g.story;
    dock.querySelector('[data-dialogue]').setAttribute('aria-pressed', String(dialogue));
    dock.querySelector('[data-rules]').setAttribute('aria-pressed', String(!dialogue));
    dock.querySelector('.gm-plans').hidden = dialogue;
    dock.querySelector('.gm-dock-status').textContent = dialogue
      ? (detail.provider ? '点击行动填入草稿' : '可先写草稿，再配置模型')
      : 'Enter 本地推演，点发送与模型对话';
  }

  const resource = (id) => {
    const src = id && Object.hasOwn(g.assets, id) ? g.assets[id] : '';
    return src && (remote || src.startsWith('data:')) ? src : '';
  };

  function bind(frame) {
    for (const span of frame.contentDocument?.querySelectorAll('span[data-game-bind]') || []) {
      const name = span.dataset.gameBind;
      if (Object.hasOwn(g.facts, name)) span.textContent = String(g.facts[name]);
    }
  }
  function actionGrid(list) {
    if (!list.length) return '';
    const search =
      list.length > 8
        ? `<label class="gm-filter">${glyph('搜索', 16)}<input type="search" data-filter placeholder="筛选 ${list.length} 个行动" aria-label="筛选行动"></label>`
        : '';
    return `${search}<div class="gm-grid">${list
      .map(
        (a, i) => `<button type="button" data-choice="${esc(a.id)}" ${a.disabled ? 'disabled' : ''}>
        <span class="gm-numeral">${String(i + 1).padStart(2, '0')}</span>
        <span><b>${esc(a.label)}</b><small>${esc(details(a) || a.description || '查看行动')}</small></span>${glyph('提交', 16)}</button>`,
      )
      .join('')}</div>`;
  }
  function controls() {
    return `<div class="gm-aids">
      ${g.state.log.length && detail.provider ? btn('describe', '', 'AI 演绎') : ''}
      ${window.speechSynthesis ? `<button type="button" data-read title="本地朗读或停止" aria-label="本地朗读或停止">${glyph('朗读', 16)}</button>` : ''}
    </div>`;
  }
  let boundRevision = '',
    priority = 'fast';
  function render(old) {
    if (!stage.isConnected || !g) return;
    if (boundRevision !== g.rev) {
      main.querySelectorAll('#messages .rich-frame').forEach(bind);
      boundRevision = g.rev;
    }
    const { scene, state: s, theme: t } = g;
    if (g.story) dialogue = true;
    const story = g.story;
    const current = detail.state || {};
    const tabs = sections(g);
    Object.assign(view, { game: g, tab, dialogue, remote, audio: audioOn, zoom });
    if (!tabs.includes(tab)) view.tab = tab = '行动';
    const item = g.actions.find((a) => a.id === selected);
    stage.dataset.page = tab === '行动' ? 'scene' : 'panel';
    const last = s.log.at(-1);
    const ops = g.actions.filter((a) => a.group === tab && !a.hidden);
    const notes = story ? storyPanel(g, tab, current, resource) : null;
    let panel;
    if (confirm) {
      panel = `<h3>${confirm.op === 'load' ? '读取' : '覆盖'}「${slots[confirm.slot]}」？</h3>
        <p>${confirm.op === 'load' ? '将当前进度转入自动存档，替换之前的自动存档。' : '原存档将被替换。'}</p>
        ${btn('back', '', '取消')} ${btn('confirm', '', '确定', 'gm-primary')}`;
    } else if (proposal) {
      const steps = proposal.steps;
      panel = `<h3>${proposal.route ? '行程预览' : '行动预览'}</h3>${routeSummary(proposal.route)}
        ${proposal.typed ? '<p>' + esc(proposal.typed) + '</p>' : ''}
        ${steps.map((a, i) => `<article><b>${i + 1}　${esc(a.label)}</b><small>${esc([proposal.route ? a.description : '', details(a)].filter(Boolean).join(' · '))}</small>${test(a.check)}</article>`).join('')}
        ${steps.some((a) => a.id.startsWith('build:')) ? nameBox() : ''}
        ${choices(proposal.following)}
        <div class="gm-tools">${btn('back', '', '返回')}
        ${proposal.following && steps.length > 1 ? btn('undo-step', '', '移除末步') : ''}
        ${btn('sequence', '', proposal.route ? '确认启程' : '执行方案', 'gm-primary')}</div>`;
    } else if (item) {
      panel = `<h3>${esc(item.label)}</h3><p>${esc(item.description)}</p>
        <p>${esc(details(item))}</p>${test(item.check)}${item.id.startsWith('build:') ? nameBox() : ''}
        <div class="gm-tools">${btn('back', '', '返回')}
        ${item.disabled || item.check || item.hidden ? '' : btn('queue', item.id, '加入计划')}
        ${item.disabled ? '' : btn('run', item.id, item.check ? '掷骰行动' : '确认行动', 'gm-primary')}</div>`;
    } else if (story && tab === '行动') {
      panel = trackers(g) + showWorld(g, tab, zoom, resource)
        + actionGrid(ops.filter(a => !a.disabled)) + (s.fight ? '' : notes);
    } else if (story && tab === '地图') {
      panel = showWorld({ ...g, drafting: true }, tab, zoom, resource);
      if (s.discovery_count > (s.discoveries?.length || 0)) {
        panel += '<div class="gm-tools"><small>当前仅显示相关地点</small><button type="button" data-tab="探索">查找全部发现</button></div>';
      }
    } else if (story && notes !== null) {
      const record = tab === '行记' ? journal(g)
        : ['任务', '见闻'].includes(tab) ? showWorld(g, tab, zoom, resource) : '';
      panel = record + actionGrid(ops) + notes;
    } else if (tab === '状态') {
      panel = statPanel(g);
    } else if (tab === '存档') panel = storage(g);
    else if (tab === '行记') panel = journal(g);
    else if (tab === '偏好') {
      panel = `<p>外部资源会连接卡片指定的站点。本局默认仅加载内嵌资源。朗读只使用设备本地语音。</p>
      <p>${story ? '发送后会按实际行动自动赶路、交易或检定。复杂行动可能多调用一次会话模型来选择操作。询价、问路不结算。' : '本地推演按行动名称与别名匹配。AI 推演和 AI 演绎会把行动与相关游戏资料发给会话模型，使用模型额度。'}</p>
      ${btn('remote', '', remote ? '停用外部资源' : '允许外部资源')} ${btn('audio', '', audioOn ? '关闭声音' : '开启声音')}`;
    } else {
      const useScene = tab === '行动';
      panel = `${
        useScene
          ? `${trackers(g)}
        <div class="gm-line"><p class="gm-prose">${esc(s.text || scene.text || '请选择行动')}</p>${controls()}</div>${test(last?.roll)}
        ${scene.html ? '<div class="gm-html"></div>' : ''}
        ${last?.prose ? '<p class="gm-prose">' + esc(last.prose) + '</p>' : ''}`
          : ''
      }
        ${showWorld(g, tab, zoom, resource)}${actionGrid(ops)}`;
    }
    if (!stage.querySelector('.gm-wrap')) {
      layout(stage, { ...g, hasModel: Boolean(detail.provider) }, detail);
      stage.style.setProperty('--gm-bg', t.surface);
      stage.style.setProperty('--gm-text', t.ink);
      stage.style.setProperty('--gm-gold', t.accent);
      stage.style.setProperty(
        '--gm-font',
        t.font === 'serif' ? '"Noto Serif SC","Songti SC","SimSun",serif' : '"Microsoft YaHei",sans-serif',
      );
    }
    const nav = stage.querySelector('nav');
    const navTemplate = tabs.join('|');
    if (nav.dataset.tabs !== navTemplate) {
      nav.dataset.tabs = navTemplate;
      nav.innerHTML = tabs
        .map(
          (k) => `<button type="button" data-tab="${esc(k)}">${glyph(k, 18)}<span>${esc(k)}</span></button>`,
        )
        .join('');
    }
    for (const b of nav.querySelectorAll('[data-tab]')) {
      const active = b.dataset.tab === tab;
      b.classList.toggle('gm-current', active);
      if (active) b.setAttribute('aria-current', 'page');
      else b.removeAttribute('aria-current');
    }
    attachComposer();
    stage.querySelector('.gm-panel-title span').textContent = tab === '行动' ? (s.fight ? '战斗行动' : '可选行动') : tab;
    paintScene(stage, g, resource, remote, old);
    if (story) storyHud(stage, current, g);
    stage.querySelector('.gm-feedback').textContent = message;
    const content = stage.querySelector('.gm-content');
    content.innerHTML = panel;
    if (story && tab === '探索') bindArchive(content, g, url, signal);
    if (story && tab === '地图') {
      const box = content.querySelector('.gm-viewport');
      const marker = content.querySelector('.gm-here');
      if (box && marker) {
        box.scrollLeft = marker.offsetLeft - box.clientWidth / 2;
        box.scrollTop = marker.offsetTop - box.clientHeight / 2;
      }
    }
    const select = content.querySelector('[data-priority]');
    if (select) select.value = priority;
    const template = content.querySelector('.gm-html');
    if (template) mountRich(template, scene.html, { gameScene: true });
    content.querySelectorAll('img').forEach((img) => {
      img.onerror = () => img.remove();
    });
    if (!stage.hidden && audioOn) media.sync([resource(scene.music), resource(scene.ambient)]);
    else media.stop();
  }

  function close() {
    stopVoice();
    stage.close();
    stage.hidden = true;
    move(false, false);
    showThread();
    media.stop();
    try {
      sessionStorage.setItem(key, '1');
    } catch {}
    entry.focus();
  }
  async function open(action) {
    if (!stage.isConnected || busy) return;
    stage.hidden = false;
    if (!stage.open) stage.showModal();
    try {
      sessionStorage.removeItem(key);
    } catch {}
    if (!g) {
      busy = true;
      stage.innerHTML = '<div class="gm-body">载入存档中…</div>';
      try {
        g = await load();
        if (!stage.isConnected) return;
      } catch (e) {
        stage.innerHTML = `<div class="gm-body">${esc(e.message)} ${btn('close', '', '回到对话')}</div>`;
        return;
      } finally {
        busy = false;
      }
    }
    if (action) {
      proposal = null;
      if (action.startsWith('panel:') && sections(g).includes(action.slice(6))) {
        tab = action.slice(6);
        if (tab === '行动') dialogue = true;
        stage.toggleAttribute('data-panel-open', tab !== '行动');
        selected = confirm = null;
        message = '';
        render();
        return;
      }
      if (dialogue && g.actions.some(a => a.id === action)) {
        render();
        choiceDraft(action);
        return;
      }
      selected = g.actions.find((a) => a.id === action)?.id;
      confirm = null;
      message = selected ? '' : '当前条件下无法执行该操作。';
    }
    render();
    stage.scrollTop = 0;
  }
  async function send(cmd) {
    if (busy) return;
    busy = true;
    stage.setAttribute('aria-busy', 'true');
    stopVoice();
    const feedback = stage.querySelector('.gm-feedback');
    if (feedback) feedback.textContent = cmd.op === 'describe' || cmd.ai ? '等待会话模型…' : '处理中…';
    const info = stage.querySelector('.gm-dock-status');
    if (info && feedback) info.textContent = feedback.textContent;
    const old = g.state.stats;
    try {
      const next = await api.post(url, { rev: g.rev, ...cmd });
      if (!stage.isConnected) return;
      if (next.proposal) {
        if (cmd.op === 'plan' && input.value !== cmd.text) {
          proposal = null;
          message = '推演期间草稿已改动，请重新推演或直接发送。';
          return;
        }
        proposal = { ...next.proposal, typed: cmd.op === 'plan' ? cmd.text : '' };
        selected = null;
        businessName = proposal.name;
        message = '仅预览，尚未消耗时间与资源。';
        return;
      }
      g = { ...g, ...next };
      proposal = null;
      businessName = '';
      message =
        cmd.op === 'save'
          ? '进度已保存'
          : cmd.op === 'load'
            ? '已载入游戏进度'
            : cmd.op === 'mark'
              ? '地图已更新'
              : '';
      if (cmd.op === 'load' && g.story) refresh?.();
      if (cmd.op === 'track') message = cmd.action ? '任务已追踪' : '已取消追踪';
      if (!['save', 'mark', 'track'].includes(cmd.op)) tab = '行动';
      if (cmd.op === 'act' && !stage.hidden && audioOn && resource(g.state.media.sound)) {
        new Audio(resource(g.state.media.sound)).play().catch(() => {});
      }
      selected = null;
      if (cmd.op === 'act' && cmd.text && input.value === cmd.text) {
        input.value = '';
        input.dispatchEvent(new Event('input', { bubbles: true }));
      }
    } catch (e) {
      message = e.message;
      if (e.status === 409) {
        try {
          g = await api.get(url);
          selected = proposal = null;
        } catch {}
      }
    } finally {
      confirm = null;
      busy = false;
      if (pendingTab) {
        tab = pendingTab;
        pendingTab = '';
        selected = proposal = null;
        stage.toggleAttribute('data-panel-open', dialogue);
      }
      stage.removeAttribute('aria-busy');
      render(old);
      if (info && message) info.textContent = message;
      stage.scrollTop = 0;
    }
  }
  stage.addEventListener('click', (event) => {
    const b = event.target.closest('button');
    if (!b) return;
    const d = b.dataset;
    if (b.closest('.gm-thread,.rp-choices') || (d.act && !b.closest('.gm-dock'))) return;
    if ('close' in d) return close();
    if ('dismiss' in d) return showThread();
    if (d.thought) return fill(d.thought);
    if (busy || !g) {
      // 读档期间允许切换面板，待新进度返回后打开最后一次点选的页签。
      if (d.tab && g) pendingTab = d.tab;
      if (b.closest('.gm-dock')) event.stopPropagation();
      return;
    }
    if (d.act === 'send' || d.act === 'connect') {
      startConversation();
      return;
    }
    if ('dialogue' in d || 'rules' in d) {
      if (g.story) return;
      dialogue = 'dialogue' in d;
      showThread();
      selected = confirm = proposal = null;
      message = '';
      render();
      return;
    }
    message = '';
    if (d.tab) {
      tab = d.tab;
      stage.toggleAttribute('data-panel-open', dialogue);
      stage.querySelector('.gm-body').scrollTop = 0;
      selected = confirm = proposal = null;
      stage.scrollTop = 0;
    }
    if (d.plan) {
      if (!input.value.trim() || input.value.length > 500) {
        stage.querySelector('.gm-dock-status').textContent = '请先在对话框输入 1 到 500 字的行动，再点推演。';
        input.focus();
        return;
      }
      return send({ op: 'plan', text: input.value, ai: d.plan === 'ai' });
    }
    if (dialogue && d.choice) return choiceDraft(d.choice);
    if (dialogue && (d.route || d.marker)) {
      const key = d.route || d.marker;
      const dest = g.world.map[key] || g.story?.places.find(p => p.id === key);
      if (dest) fill(g.story
        ? (d.marker ? '我留在' + dest.name + '，观察附近的动静。' : '我前往' + dest.name + '。')
        : '我想去' + dest.name + '，先打听沿途情况。');
      return;
    }
    if (d.queue) return send({ op: 'queue', steps: [d.queue], name: businessName });
    if (d.route) return send({ op: 'route', action: d.route, preference: priority });
    if ('track' in d) return send({ op: 'track', action: d.track });
    if ('append' in d && proposal) {
      const next = stage.querySelector('[data-next]')?.value;
      if (!next) {
        stage.querySelector('[data-next]')?.focus();
        return;
      }
      return send({ op: 'queue', steps: [...proposal.steps.map((a) => a.id), next], name: businessName });
    }
    if ('undoStep' in d && proposal)
      return send({ op: 'queue', steps: proposal.steps.slice(0, -1).map((a) => a.id), name: businessName });
    if ('sequence' in d && proposal)
      return send({
        op: 'act',
        steps: proposal.steps.map((a) => a.id),
        name: businessName,
        text: proposal.typed || '',
      });
    if ('mark' in d)
      return send({
        op: 'mark',
        action: stage.querySelector('[data-mark-ref]').value,
        text: stage.querySelector('[data-mark-text]').value,
      });
    if ('describe' in d) return send({ op: 'describe' });
    if ('read' in d) {
      if (voice) {
        stopVoice();
        return;
      }
      const text = g.state.log.at(-1)?.prose || g.state.text || g.scene.text;
      const voices = window.speechSynthesis.getVoices().filter((v) => v.localService);
      const zh = voices.find((v) => v.lang.startsWith('zh'));
      if (!zh || !text) message = '暂未找到本地中文语音或可朗读的正文。';
      else {
        const speech = new SpeechSynthesisUtterance(text);
        voice = speech;
        speech.voice = zh;
        speech.onend = speech.onerror = () => {
          if (voice === speech) voice = null;
        };
        window.speechSynthesis.speak(speech);
        return;
      }
    }
    if (d.zoom) zoom = Math.min(300, Math.max(100, zoom + Number(d.zoom) * 50));
    if (d.marker) {
      const loc = g.world.map[d.marker];
      message = [loc.name, loc.terrain, d.marker === g.state.location ? '当前位置' : '暂无可用直达路线']
        .filter(Boolean)
        .join(' · ');
    }
    if (d.choice) {
      selected = d.choice;
      stage.scrollTop = 0;
    }
    if ('back' in d) {
      selected = confirm = proposal = null;
      businessName = '';
    }
    if ('audio' in d) audioOn = !audioOn;
    if ('remote' in d) remote = !remote;
    if (d.run) return send({ op: 'act', action: d.run, name: businessName });
    if ('confirm' in d && confirm) return send(confirm);
    if (d.save || d.load) {
      const slot = d.save || d.load;
      const cmd = { op: d.load ? 'load' : 'save', slot };
      if (d.save && (!g.slots[slot] || slot === 'quick')) return send(cmd);
      selected = null;
      confirm = cmd;
      tab = '存档';
    }
    render();
  });
  stage.addEventListener('input', (event) => {
    if (event.target.matches('[data-priority]')) priority = event.target.value;
    if (event.target.matches('[data-filter]')) {
      const term = event.target.value.trim().toLowerCase();
      stage.querySelectorAll('.gm-grid button').forEach((b) => {
        b.hidden = !b.textContent.toLowerCase().includes(term);
      });
    }
    if (event.target.matches('[data-mark-ref]'))
      stage.querySelector('[data-mark-text]').value = g.state.marks[event.target.value] || '';
    if (event.target === input && proposal?.typed && proposal.typed !== input.value) {
      proposal = null;
      message = '草稿已改动，请重新推演或直接发送。';
      render();
    }
    if (event.target.matches('[data-business]')) businessName = event.target.value;
  });
  function startConversation() {
    if (!detail.provider) return close();
    showThread();
    if (!dialogue) {
      dialogue = true;
      selected = confirm = proposal = null;
      render();
    }
  }

  stage.addEventListener('keydown', (event) => {
    if (event.target.closest('.gm-thread,.rp-choices')) return;
    if (event.target === input) {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        if (busy || !dialogue) {
          event.preventDefault();
          event.stopPropagation();
          if (!busy) stage.querySelector('[data-plan="local"]').click();
        } else if (input.value.trim()) startConversation();
      }
      return;
    }
    event.stopPropagation();
    if (event.isComposing || event.altKey || event.ctrlKey || event.metaKey) return;
    if (!busy && !event.target.closest('input,textarea,select')) {
      if (/^[1-9]$/.test(event.key)) {
        const choice = stage.querySelectorAll('.gm-grid button')[Number(event.key) - 1];
        if (choice && !choice.hidden) {
          event.preventDefault();
          choice.click();
        }
      } else if (event.key === '/') {
        const input = stage.querySelector('[data-filter],[data-free]');
        if (input) {
          event.preventDefault();
          input.focus();
        }
      }
    }
  });
  stage.addEventListener('cancel', (ev) => {
    ev.preventDefault();
    if (stage.hasAttribute('data-panel-open') && matchMedia('(max-width: 960px)').matches) showThread();
    else close();
  });
  stage.addEventListener('game-bind', (ev) => {
    if (g) bind(ev.detail);
  });
  stage.addEventListener('game-preview', (ev) => open(ev.detail));
  entry.onclick = () => {
    if (g?.story) dialogue = true;
    return open();
  };
  let reading = false;
  try {
    reading = sessionStorage.getItem(key) === '1';
  } catch {}
  let pending;
  function load() {
    if (g) return Promise.resolve(g);
    if (!pending) {
      // 一轮行动只需重取账本和可用菜单。开局冻结的内嵌素材不随回合变化。
      const assets = view.game?.assets;
      pending = api.get(assets ? url + '?resources=false' : url, null, { signal }).then(result => {
        if (assets) result.assets = assets;
        if (stage.isConnected) {
          g = result;
          if (g.story && view.dialogue === undefined) dialogue = true;
          view.game = g;
        }
        return result;
      }).finally(() => { pending = null; });
    }
    return pending;
  }
  if (!reading) open();
  return load().then(game => {
    if (!stage.isConnected) return null;
    if (reading) render();
    if (!game.story) return null;
    let choices = game.actions.filter(a => a.group === '行动' && !a.disabled && !a.hidden);
    if (game.story.open_world && !game.state.fight) {
      // 本轮没给出建议时，优先保留能和附近人物、委托、遭遇互动的选择。
      const nearby = game.actions.filter(a => /^(talk:|accept:)/.test(a.id) && !a.disabled && !a.hidden);
      choices = [...nearby.slice(0, 2), ...choices, ...nearby.slice(2)];
    }
    // 战斗优先给出真实可用的技能，模型漏报建议时也有可直接填入的动作。
    return {
      ...game.story, assets: game.assets, fighting: !!game.state.fight,
      available: choices.slice(0, 3).map(a => a.label),
    };
  }).catch(() => null);
}

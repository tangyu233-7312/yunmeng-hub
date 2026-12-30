/* AI 互动卡。场景和建议只读会话状态，所有行动共用聊天草稿与发送流程。 */
import { api } from 'hne/api';
import { esc, modal } from 'hne/ui';

const activeCards = new WeakMap();
const safeImage = /^data:image\/(?:png|jpeg|webp|gif);base64,/i;
const safeAudio = /^data:audio\/(?:mpeg|wav|ogg|mp4);base64,/i;
const array = v => Array.isArray(v) ? v : [];

function suggestions(detail) {
  const last = detail.messages.at(-1);
  if (detail.generating || last?.role === 'user') return [];
  // 服务端已按本轮回包校验并清空失效建议，原始文本只供查看。
  return array(detail.state?.行动建议).filter(t => typeof t === 'string' && t.trim()).slice(0, 5);
}

function presentation(main, detail, signal, gameArt) {
  const id = detail.character_card.id;
  const session = detail.id;
  const saved = activeCards.get(main);
  if (saved?.session === session && saved.id === id && saved.signal === signal) return saved;
  saved?.dispose();
  const media = { id, signal, session };
  // 同一会话重绘时保留配乐。切到别的会话、回首页或离开视图时释放。
  const watch = new MutationObserver(() => {
    if (main.querySelector('.rp-hero')?.dataset.session !== String(session)) media.dispose();
  });
  media.dispose = () => {
    watch.disconnect();
    media.music?.pause();
    signal.removeEventListener('abort', media.dispose);
    if (activeCards.get(main) === media) activeCards.delete(main);
  };
  watch.observe(main, { childList: true });
  signal.addEventListener('abort', media.dispose, { once: true });
  activeCards.set(main, media);
  // 游戏已随存档获取了全部图像，避免为同一张卡再下载一次。
  media.ready = (gameArt || api.get('/character-cards/' + id, null, { signal })
    .then(c => c.extensions?.hne?.roleplay || null)).catch(err => {
      media.dispose();
      throw err;
    });
  return media;
}

export async function mountRoleplay(main, detail, { choose, undo, signal, gameArt }) {
  const hero = main.querySelector('.rp-hero');
  const host = main.querySelector('.rp-choices');
  const input = main.querySelector('#composer-input');
  const messages = main.querySelector('#messages');
  const nearEnd = () => messages.scrollHeight - messages.scrollTop - messages.clientHeight < 80;
  // 增加选项和插图会压缩阅读区。跟随最新回复时保持贴底，翻阅历史时保留当前位置。
  const follow = detail.messages.length > 1 && nearEnd();
  const state = detail.state || {};
  const game = await gameArt;
  if (!host.isConnected || signal.aborted) return;
  const offered = suggestions(detail);
  const useActions = !detail.generating && detail.messages.at(-1)?.role === 'assistant'
    && (game?.fighting || !offered.length) && game?.available?.length;
  const list = useActions ? game.available : offered;
  const hint = !detail.provider ? '先写草稿，配置模型后再发送' :
    detail.generating ? '模型正在续写…' : useActions ? (game.fighting ? '战斗行动 · 发送后检定' : '此地可用行动 · 发送后执行') :
    list.length ? '点击填入，可改写后发送' :
    detail.messages.at(-1)?.role === 'assistant' && detail.round_count
      ? '本轮没有新建议，可自由输入或重新生成' : '自由输入，由 AI 接续故事';
  host.innerHTML = `<div class="rp-caption"><span>${hint}</span>
    <button type="button" class="rp-undo" hidden>撤回选择</button>
    ${list.length ? '<button class="rp-fold" type="button" aria-expanded="true">收起建议</button>' : ''}</div>
    <div class="rp-list">${list.map((v, i) =>
      `<button type="button" ${useActions ? 'data-available' : 'data-suggestion'}="${i}"><small>0${i+1}</small>${esc(v)}</button>`).join('')}</div>`;
  host.onclick = ev => {
    const b = ev.target.closest('button');
    if (!b) return;
    if (b.classList.contains('rp-undo')) return undo();
    if (b.classList.contains('rp-fold')) {
      const options = host.querySelector('.rp-list');
      options.hidden = !options.hidden;
      b.textContent = options.hidden ? '展开建议' : '收起建议';
      b.setAttribute('aria-expanded', String(!options.hidden));
    } else if (b.matches('[data-suggestion],[data-available]')) {
      choose(list[Number(b.dataset.suggestion ?? b.dataset.available)]);
    }
  };
  if (follow) messages.scrollTop = messages.scrollHeight;
  if (!detail.character_card) return;
  const media = presentation(main, detail, signal, gameArt);
  let config;
  try { config = game || await media.ready; } catch {
    if (hero.isConnected && !signal.aborted) host.querySelector('.rp-caption span').textContent = '配图加载失败，仍可编辑并发送';
    return;
  }
  if (!hero.isConnected || !config || signal.aborted) return;
  const location = String(state.地点 || '');
  const known = [location, ...array(state.新路), ...array(state.同行), ...array(state.人情)];
  const visible = item => typeof item?.name === 'string' &&
    (!item.hidden || known.some(value => typeof value === 'string' && value.includes(item.name)));
  const places = array(config.places).filter(visible).slice(0, 80);
  const people = array(config.people).filter(visible).slice(0, 40);
  const src = (ref, re = safeImage) => {
    const url = config.assets?.[ref];
    return typeof url === 'string' && re.test(url) ? url : '';
  };
  const place = places.find(p => p.name === location) || places.find(p => location.includes(p.name));
  const picture = src((state.天色 === '夜' && place?.night) || place?.image || config.cover);
  const music = src(config.music, safeAudio);
  function openPanel(group) {
    if (group === '行动') { input.focus(); return; }
    if (group !== '地图' && group !== '人物') return;
    const rows = group === '地图' ? places : people;
    const view = modal({
      title: group === '地图' ? '舆图 · 选择目的地' : '人物 · 寻访与交谈',
      bodyHTML: `<p class="small muted">选择后可在输入框编辑，发送时再检查路线和行动条件。</p>
        <div class="rp-atlas">${rows.map((row, i) => `<button type="button" data-stop="${i}">
          ${src(row.image) ? `<img alt="" loading="lazy" src="${esc(src(row.image))}">` : ''}
          <span><b>${esc(row.name)}</b><small>${esc(row.info || '')}</small></span></button>`).join('')}</div>`,
    });
    view.body.onclick = e => {
      const row = rows[e.target.closest('[data-stop]')?.dataset.stop];
      if (!row || !host.isConnected) return;
      view.close();
      choose(group === '地图'
        ? (place === row ? `我想在${row.name}四处走走，留意街巷里有什么新鲜事。` : `我前往${row.name}。`)
        : `我想找${row.name}聊聊。若对方不在身边，我先打听下落。`);
    };
  }
  host.addEventListener('rp-open', ev => openPanel(ev.detail));
  const atBottom = detail.messages.length > 1 && nearEnd();
  hero.hidden = false;
  hero.innerHTML = `${picture ? '<img class="rp-scene" alt="旅途风景">' : ''}
    <div class="rp-location"><small>${esc([state.时刻, state.天气].filter(Boolean).join('　·　'))}</small>
    <b>${esc(location || detail.character_card.name)}</b></div>
    <div class="rp-tools">${config.entry ? `<button type="button" class="rp-return" data-enter>${esc(config.entry)}　›</button>` : ''}${places.length ? '<button type="button" data-panel="地图">舆图</button>' : ''}
      ${people.length ? '<button type="button" data-panel="人物">人物</button>' : ''}
      ${music ? '<button type="button" data-music>配乐</button>' : ''}</div>`;
  if (picture) hero.querySelector('img').src = picture;
  if (atBottom) messages.scrollTop = messages.scrollHeight;
  const sound = hero.querySelector('[data-music]');
  const update = () => {
    if (sound) {
      const on = media.music && !media.music.paused;
      sound.textContent = on ? '静音' : '配乐';
      sound.setAttribute('aria-pressed', String(!!on));
    }
  };
  update();
  hero.onclick = async ev => {
    const button = ev.target.closest('button');
    if (!button) return;
    if (button.hasAttribute('data-enter')) return main.querySelector('#game-enter')?.click();
    if (button.dataset.panel) return openPanel(button.dataset.panel);
    if (button !== sound) return;
    if (!media.music) {
      media.music = new Audio(music);
      media.music.loop = true;
      media.music.volume = .3;
    }
    if (media.music.paused) {
      try { await media.music.play(); } catch { sound.textContent = '播放失败'; return; }
    } else media.music.pause();
    update();
  };
}

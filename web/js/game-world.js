import { esc } from 'hne/ui';

const row = (title, text, extra = '') =>
  `<article><b>${esc(title)}</b><small>${esc(text)}</small>${extra}</article>`;
const status = { active: '进行中', failed: '未完成', done: '已完成' };

export function sections(g) {
  const w = g.world;
  const result = g.story?.open_world ? ['行动', '探索'] : ['行动'];
  for (const [k, value] of Object.entries({
    地图: w.map,
    行囊: w.bag,
    人物: w.people,
    任务: w.quests,
    经营: [...w.properties, ...w.business],
    图鉴: w.codex,
    见闻: g.state.news,
  })) {
    if (Object.keys(value).length) result.push(k);
  }
  return [...new Set([...result, ...g.actions.map((a) => a.group), '状态', '行记', '存档', '偏好'])];
}

function mapView(g, zoom) {
  const { map } = g.world,
    here = g.state.location;
  const points = Object.entries(map);
  const minSize = g.story?.open_world && points.length > 9 ? Math.ceil(Math.sqrt(points.length) * 128) : 0;
  const visitedPlaces = new Set(g.state.visited);
  const direct = new Map(g.actions.map((a) => [a.id, a]));
  const links = [],
    markers = [];
  const x = (v) => 12 + v.x * 0.76,
    y = (v) => 12 + v.y * 0.76;
  for (const [id, node] of points) {
    for (const target of node.routes) {
      const dest = map[target];
      links.push(`<line x1="${x(node)}%" x2="${x(dest)}%" y1="${y(node)}%" y2="${y(dest)}%"
        stroke="${id === here ? 'var(--gm-gold)' : 'var(--gm-line)'}" stroke-width="2" stroke-dasharray="5 5"/>`);
    }
    const op = direct.get('go:' + id);
    const visited = visitedPlaces.has(id);
    markers.push(`<button type="button" class="gm-pin ${id === here ? 'gm-here' : ''}"
      style="left:${x(node)}%;top:${y(node)}%" ${id === here ? 'data-marker="' + esc(id) + '"' : 'data-route="' + esc(id) + '"'} ${op ? 'data-direct="1"' : ''}>
      ${g.state.marks[id] ? '⚑ ' : ''}${id === here ? '◆ ' : g.drafting ? '' : visited ? '◇ ' : '？'}${esc(node.name)}</button>`);
  }
  return `<div class="gm-tools"><button type="button" data-zoom="-1" aria-label="缩小地图">−</button>
    <span>${zoom}%</span><button type="button" data-zoom="1" aria-label="放大地图">＋</button>
    ${g.drafting ? '<small>点选地点拟稿　◆ 所在地</small>' : `<select data-priority aria-label="选路偏好"><option value="fast">优先用时</option><option value="cheap">节省路费</option></select>
    <small>点地点规划行程　◆ 所在地　◇ 到访过　？未到访</small>`}</div>
    <div class="gm-viewport"><div class="gm-map" style="width:${zoom}%;height:${zoom}%;min-width:${minSize}px;min-height:${minSize}px">
      <svg width="100%" height="100%" aria-hidden="true">${links.join('')}</svg>${markers.join('')}
    </div></div>
    ${g.world.local_history?.length ? `<section class="gm-local" aria-label="当地现状">
      <h4>${esc(map[here]?.name || '')} · 当地现状</h4>
      ${g.world.local_history.map(e=>`<div><b>${esc(e.name)}</b><strong>${esc(e.state)}</strong>
        <small>${esc(e.date)} · ${esc(e.source)}</small></div>`).join('')}
    </section>` : ''}
    ${g.drafting ? '' : `<div class="gm-free"><select data-mark-ref aria-label="标注地点">${points
      .map(
        ([id, node]) =>
          `<option value="${esc(id)}" ${id === here ? 'selected' : ''}>${esc(node.name)}</option>`,
      )
      .join('')}</select>
      <input data-mark-text maxlength="60" aria-label="地图备注" placeholder="清空后可取消标记" value="${esc(g.state.marks[here] || '')}">
      <button type="button" data-mark>标注</button></div>`}
    ${Object.entries(g.state.marks)
      .map(([id, memo]) => row('⚑ ' + map[id].name, memo))
      .join('')}`;
}

export function showWorld(g, tab, zoom, resource) {
  const w = g.world,
    s = g.state;
  switch (tab) {
    case '行动': {
      const f = w.fight;
      return f
        ? row(
            `${f.name} · ${f.hp} / ${f.max}`,
            `第 ${s.fight.round + 1} 回合　下次行动 · ${f.intent[0]}　威力 ${f.intent[1]}　${w.map[s.location]?.terrain || ''}`,
          )
        : '';
    }
    case '地图':
      return mapView(g, zoom);
    case '行囊':
      return (
        `<h3>负重 ${g.facts.weight}${w.capacity ? ' / ' + w.capacity : ''}</h3>` +
        Object.entries(w.bag)
          .map(([k, item]) => {
            const props = [item.quality, '重量 ' + item.weight, item.description];
            if (item.slot) props.push((s.gear[item.slot] === k ? '已装备 · ' : '部位 · ') + item.slot);
            if (item.durability) props.push('耐久 ' + item.remaining + '/' + item.durability);
            for (const [stat, n] of Object.entries(item.bonus))
              props.push(g.meters[stat].label + ' ' + (n > 0 ? '+' : '') + n);
            return row(item.name + ' × ' + s.bag[k], props.filter(Boolean).join('　'));
          })
          .join('')
      );
    case '人物':
      return Object.entries(w.people)
        .map(([k, p]) => {
          const title = `${p.name}　${p.role}　关系 ${s.bonds[k]}${s.party.includes(k) ? ' · 同行' : ''}`;
          const lines = [
            p.where,
            p.home ? '家在' + p.home : '',
            p.goal,
            ...Object.entries(p.ties).map(([n, t]) => n + ' · ' + t),
          ];
          const notes = s.notes[k] || [];
          const face = resource(p.portrait);
          return `<div class="gm-person">${face ? '<img src="' + esc(face) + '" referrerpolicy="no-referrer" alt="" />' : ''}${row(title, lines.filter(Boolean).join('　'), notes.length ? '<details><summary>共同经历</summary>' + notes.map(esc).join('<br>') + '</details>' : '')}</div>`;
        })
        .join('');
    case '任务':
      return Object.entries(w.quests)
        .map(([k, q]) =>
          row(
            q.kind + ' · ' + q.name + '　' + (status[s.quests[k]] || (q.at && q.at !== w.map[s.location]?.name ? '去' + q.at + '接取' : '可接受')),
            q.description,
            s.quests[k] === 'active'
              ? `<div class="gm-goals">${(q.objectives || []).map((o) => `<div>${o.met ? '✓' : '◇'} ${esc(o.text)} ${o.destination && !o.met ? `<button data-route="${esc(o.destination)}">规划路线</button>` : ''}</div>`).join('')}
              <button data-track="${s.tracked === k ? '' : esc(k)}">${s.tracked === k ? '取消追踪' : '追踪任务'}</button></div>`
              : '',
          ),
        )
        .join('');
    case '经营':
      return (
        w.properties
          .map((p) =>
            row(
              p.name,
              `日收益 ${p.income} · 需要 ${p.staff} 人 · ${p.staff <= s.party.length ? '营业中' : '暂停营业'}`,
            ),
          )
          .join('') +
        w.business
          .map((p) =>
            row(
              p.name + ' · ' + p.location,
              `等级 ${p.level} · 日收入 ${p.income * p.level} · 维护费 ${p.upkeep} · 需要 ${p.staff} 人`,
            ),
          )
          .join('')
      );
    case '图鉴':
      return w.codex.map((e) => row(e.category + ' · ' + e.name, e.description)).join('');
    case '见闻':
      return [...s.news]
        .reverse()
        .map((x) => row('第 ' + x.day + ' 日 · ' + x.title, x.text))
        .join('');
    default:
      return '';
  }
}

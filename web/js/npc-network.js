/* 制卡和会话共用一套人物档案、关系编辑器。只读幕后记录不发起模型请求。 */
import { api } from 'hne/api';
import { esc, confirmDialog, downloadJson, toastErr, toastOk } from 'hne/ui';

let serial = 0;
const textBox = (key, title, value = '', max = 140, list = '') =>
  `<label>${title}<input type="text" data-field="${key}" maxlength="${max}" value="${esc(value)}" ${list ? `list="${list}"` : ''}></label>`;

function scale(key, name, v, min = 0) {
  return `<label class="nn-scale">${name}<output>${v}</output>
    <input type="range" data-field="${key}" min="${min}" max="100" value="${v}"></label>`;
}

export function mountNetwork(host, data = {}, known = [], author = false) {
  const listId = 'nn-names-' + (++serial);
  host.classList.add('nn-editor');
  host.innerHTML = `<label class="nn-choice"><input type="checkbox" data-autonomy ${data.autonomy ? 'checked' : ''}>
    允许人物自主决策</label>
    <p class="hint">角色可根据动机和关系选择合作、竞争、保密、说谎或背叛。自动启用独立视角。${author ? '新会话先按本地规则运行。玩家可在记忆面板切换 AI。' : '选择 AI 选行动后人物可自主传播秘密。本地规则会保密。'}</p>
    <label class="nn-choice"><input type="checkbox" data-clock ${data.clock ? 'checked' : ''}> 按游戏时间推进</label>
    <label class="nn-choice"><input type="checkbox" data-adaptive ${data.adaptive ? 'checked' : ''}> AI 自主规划目标</label>
    <p class="hint">开启后，人物可根据各自经历改变主意、放弃计划或开始新事业。自动启用独立视角、人物自主决策和世界时钟。${author ? '新会话由玩家自行选择是否启用 AI。' : '仅「AI 选行动」会产生新的目标，本地规则继续推进已有计划。'}</p>
    ${author ? '' : `<label class="nn-quota" data-goal-limit><span data-quota-title>跨过 30 天时的推演上限</span>
      <select data-long-reviews>${[1,2,3].map(n=>`<option value="${n}" ${n===(data.long_reviews??1)?'selected':''}>${n} 人 · 最多 ${n} 次请求${n===1?'（省 Token）':''}</option>`).join('')}</select></label>`}
    <div class="nn-schedule">
      <label class="nn-choice"><input type="checkbox" data-contact ${data.on_contact !== false ? 'checked' : ''}> 仅在人物出场时推进</label>
      <p class="hint" data-contact-hint></p>
      <div class="nn-fields">
        <label>决策间隔（游戏小时）<input type="number" min="1" max="168" data-clock-hours value="${Number(data.decision_hours ?? 4)}"></label>
        <label>普通卡每次发言（分钟）<input type="number" min="0" max="1440" data-scene-minutes value="${Number(data.scene_minutes ?? 10)}"></label>
      </div>
      <p class="hint">每个人单独计时。游戏卡按行动实耗时间推进。多年的日常自动合并，默认每次发言最多额外推演一次。关闭页面不消耗时间。</p>
    </div>
    <details class="nn-sheet"><summary>人物档案与关系 <small data-count></small></summary>
      <div class="nn-tools"><button type="button" class="btn sec sm" data-add="profile">＋ 人物</button>
        <button type="button" class="btn sec sm" data-add="link">＋ 关系</button>
        <button type="button" class="btn link small" data-import-network>导入人物设定</button>
        <button type="button" class="btn link small" data-export-network>导出人物设定</button>
        <input type="file" data-file hidden accept=".json,application/json"></div>
      <datalist id="${listId}"></datalist>
      <p class="hint">沿用游戏人物的姓名即可补充性格。普通卡可直接创建人物。越靠近 100，倾向越强。导出的设定包含人物秘密和初始关系，不含聊天与存档。</p>
      <div data-profiles></div>
      <p class="hint">每条关系只有一个方向。好感与信任范围为 −100 到 100。反向关系需单独填写。已有互动的关系以存档为准。</p>
      <div data-links></div>
    </details>`;
  const clock = host.querySelector('[data-clock]');
  const adaptive = host.querySelector('[data-adaptive]');
  const auto = host.querySelector('[data-autonomy]');
  const quota = host.querySelector('[data-goal-limit]');
  const contact = host.querySelector('[data-contact]');
  const syncClock = () => {
    if (!auto.checked || !clock.checked) adaptive.checked = false;
    host.querySelector('.nn-schedule').hidden = !clock.checked;
    if (quota) {
      quota.hidden = !adaptive.checked;
      quota.querySelector('[data-quota-title]').textContent = contact.checked ? '同轮遇到多名久别 30 天的人物时' : '跨过 30 天时的推演上限';
    }
    host.querySelector('[data-contact-hint]').textContent = contact.checked
      ? '离开后保留原进度。下次点名、交谈或拜访时，才补上这段时间的经历。睡觉、闭关或路过不会唤醒其他人。'
      : '所有已知且未同行的人物都按时间并行活动，跨日也会在幕后推进。';
  };
  adaptive.addEventListener('change', () => {
    if (adaptive.checked) {
      auto.checked = clock.checked = true;
      auto.dispatchEvent(new Event('change'));
      clock.dispatchEvent(new Event('change'));
    }
    syncClock();
  });
  auto.addEventListener('change', syncClock);
  clock.addEventListener('change', syncClock);
  contact.addEventListener('change', syncClock);
  syncClock();
  const profiles = host.querySelector('[data-profiles]');
  const links = host.querySelector('[data-links]');
  const entries = () => [...host.querySelectorAll('[data-row]')];
  const collect = row => Object.fromEntries([...row.querySelectorAll('[data-field]')].map(e =>
    [e.dataset.field, e.type === 'range' ? Number(e.value) : e.value.trim()]));
  function present() {
    const names = new Set(known);
    for (const row of entries()) {
      const p = collect(row);
      const title = row.querySelector('summary span');
      if (row.dataset.row === 'profile') {
        if (p.name) names.add(p.name);
        title.textContent = [p.name || '新人物', p.role].filter(Boolean).join(' · ');
      } else title.textContent = (p.actor || '人物') + ' → ' + (p.other || '对象');
    }
    host.querySelector('datalist').innerHTML = [...names].map(n => `<option value="${esc(n)}"></option>`).join('');
    host.querySelector('[data-count]').textContent = `${profiles.children.length} 人 · ${links.children.length} 条关系`;
  }
  function add(type, p, opened = false) {
    const row = document.createElement('details');
    row.dataset.row = type;
    row.open = opened;
    const fields = type === 'profile' ? `
      <div class="nn-fields">${textBox('name','姓名',p.name,48,listId)}${textBox('role','身份',p.role)}${textBox('place','所在地',p.place)}</div>
      ${textBox('personality','性格与处事方式',p.personality)}
      ${textBox('interests','想得到或害怕失去什么',p.interests)}
      ${textBox('goal','眼下的目标',p.goal)}
      ${textBox('secret','只有本人知道的事',p.secret)}
      <label>计划调整权限<select data-policy>${[['free','自由调整或放弃'],['finish','完成后再续'],['fixed','固定计划']].map(([v,label])=>`<option value="${v}" ${p.goal_policy===v?'selected':''}>${label}</option>`).join('')}</select></label>
      <details class="nn-project" ${p.project ? 'open' : ''}><summary>公开计划 · 按阶段推进</summary>
        <p class="hint">每行填一个完成后可见的结果，最多 6 步，每步 60 字。写入公开见闻，请勿填入秘密。留空则按职业处理日常。</p>
        <label>阶段<textarea rows="3" data-stages placeholder="清理水渠&#10;修复水车&#10;备好第一批伤药">${esc((p.project?.stages || []).join('\n'))}</textarea></label>
        <div class="nn-fields">
          <label>每步所需小时<input type="number" min="1" max="876000" data-pace value="${Number(p.project?.hours ?? 4)}"></label>
          <label>等谁完成后开始<input type="text" list="${listId}" data-after maxlength="48" placeholder="留空即并行" value="${esc(p.project?.after || '')}"></label>
        </div>
      </details>
      <div class="nn-fields">${scale('discretion','守密',p.discretion ?? 65)}${scale('honesty','诚实',p.honesty ?? 65)}${scale('loyalty','重情',p.loyalty ?? 55)}</div>
      ` : `<div class="nn-fields">${textBox('actor','从谁出发',p.actor,48,listId)}${textBox('other','看待谁',p.other,48,listId)}${textBox('label','关系与缘由',p.label)}</div>
      <div class="nn-fields">${scale('affinity','好感',p.affinity ?? 0,-100)}${scale('trust','信任',p.trust ?? 0,-100)}</div>`;
    row.innerHTML = `<summary><span></span></summary><div class="nn-form">${fields}
      <div class="nn-tools">
        ${type === 'link' ? '<button type="button" class="btn sec sm" data-reverse>添加反向关系</button>' : ''}
        <button type="button" data-remove class="btn link small danger-link">移除本条</button>
      </div></div>`;
    (type === 'profile' ? profiles : links).append(row);
    if (opened) { present(); row.querySelector('input').focus(); }
  }
  function populate(config) {
    profiles.replaceChildren();
    links.replaceChildren();
    (config.profiles || []).forEach(p => add('profile',p));
    (config.links || []).forEach(p => add('link',p));
    present();
  }
  populate(data);
  const validate = payload => api.post('/narrative/npc/validate', payload);
  const file = host.querySelector('[data-file]');
  host.querySelector('[data-import-network]').onclick = () => file.click();
  file.onchange = async () => {
    const selected = file.files[0];
    file.value = '';
    if (!selected) return;
    try {
      if (selected.size > 1024 * 1024) throw new Error('人物设定文件上限为 1 MB');
      const raw = JSON.parse(await selected.text());
      if (!Array.isArray(raw?.profiles) || !Array.isArray(raw?.links))
        throw new Error('请使用「导出人物设定」生成的 JSON 文件');
      const data = await validate(raw);
      if (!file.isConnected) return;
      if (entries().length && !await confirmDialog({
        title: '替换人物设定', message: `将载入 ${data.profiles.length} 人、${data.links.length} 条关系。当前表单里的人物档案和初始关系会被替换，保存后生效。`, confirmText:'替换',
      })) return;
      if (!file.isConnected) return;
      populate(data);
      if (data.profiles.some(p => p.project)) {
        clock.checked = true;
        clock.dispatchEvent(new Event('change'));
      }
      const toggle = host.querySelector('[data-autonomy]');
      toggle.checked = data.autonomy;
      toggle.dispatchEvent(new Event('change'));
      toastOk('已填入人物设定，确认后请保存');
    } catch (err) { toastErr(err.toDisplay?.() || err.message); }
  };
  host.querySelector('[data-export-network]').onclick = async () => {
    try {
      const {autonomy, profiles, links} = readNetwork();
      const data = await validate({autonomy, profiles, links});
      downloadJson(data, '人物设定.json');
    } catch (err) { toastErr(err.toDisplay?.() || err.message); }
  };
  host.onclick = e => {
    const b = e.target.closest('button');
    if (!b) return;
    if (b.dataset.add) add(b.dataset.add, {}, true);
    if (b.hasAttribute('data-remove')) { b.closest('[data-row]').remove(); present(); }
    if (b.hasAttribute('data-reverse')) {
      const p = collect(b.closest('[data-row]'));
      add('link',{actor:p.other,other:p.actor},true);
    }
  };
  host.oninput = e => {
    const el = e.target;
    if (el.type === 'range') el.parentElement.querySelector('output').textContent = el.value;
    if (['name','role','actor','other'].includes(el.dataset.field)) present();
  };
  return readNetwork;

  function readNetwork() {
    const values = { autonomy:host.querySelector('[data-autonomy]').checked,
      profiles:[...profiles.children].map(collect),links:[...links.children].map(collect) };
    values.clock = clock.checked;
    values.on_contact = contact.checked;
    values.adaptive = adaptive.checked;
    if (quota) values.long_reviews = Number(quota.querySelector('select').value);
    values.decision_hours = Number(host.querySelector('[data-clock-hours]').value);
    values.scene_minutes = Number(host.querySelector('[data-scene-minutes]').value);
    if (!Number.isInteger(values.decision_hours) || values.decision_hours < 1 || values.decision_hours > 168 ||
        !Number.isInteger(values.scene_minutes) || values.scene_minutes < 0 || values.scene_minutes > 1440)
      throw new Error('决策间隔应为 1 到 168 小时，普通卡发言为 0 到 1440 分钟');
    for (const [i,row] of [...profiles.children].entries()) {
      const policy = row.querySelector('[data-policy]').value;
      if (policy !== 'free') values.profiles[i].goal_policy = policy;
      const stages = row.querySelector('[data-stages]').value.split(/\r?\n/).map(s => s.trim()).filter(Boolean);
      const after = row.querySelector('[data-after]').value.trim();
      if (!stages.length && !after) continue;
      const hours = Number(row.querySelector('[data-pace]').value);
      if (!stages.length || stages.length > 6 || stages.some(s => s.length > 60) || !Number.isInteger(hours) || hours < 1 || hours > 876000)
        throw new Error('计划应有 1 到 6 步，每步不超过 60 字，耗时 1 到 876000 小时');
      values.profiles[i].project = {stages, hours, ...(after ? {after} : {})};
    }
    const persons = values.profiles.map(x => x.name);
    if (persons.some(n => !n) || new Set(persons).size !== persons.length)
      throw new Error('请补齐人物姓名并检查是否重名');
    const pairs = new Set();
    for (const link of values.links) {
      const id = JSON.stringify([link.actor,link.other]);
      if (!link.actor || !link.other || link.actor === link.other || pairs.has(id))
        throw new Error('请检查关系双方与方向，不能重复或指向本人');
      pairs.add(id);
    }
    return values;
  }
}

export function attachLedger(host, url, people, signal) {
  host.innerHTML = `<summary>幕后关系 <small>含剧情剧透</small></summary>
    <p class="hint">仅供玩家查阅。人物在故事中只读自己的经历，未必了解另一方的真实想法。</p>
    <select aria-label="查看人物视角"><option value="">所有人物</option>${people.map(n => `<option>${esc(n)}</option>`).join('')}</select>
    <div data-ledger></div>`;
  const select = host.querySelector('select');
  const output = host.querySelector('[data-ledger]');
  let revision = 0;
  function score(value) { return (value > 0 ? '+' : '') + value; }
  async function show(before = null) {
    const key = ++revision;
    if (!before) output.textContent = '正在读取关系…';
    try {
      const data = await api.get(url + '/social', {actor:select.value,before}, {signal});
      if (key !== revision || !output.isConnected) return;
      if (!before) output.innerHTML = data.links.map(e => `<div class="nn-edge">
        <div><strong>${esc(e.actor)} → ${esc(e.other)}</strong><small>${esc(e.label || '相识')}</small></div>
        <span>好感 ${score(e.affinity)}</span><span>信任 ${score(e.trust)}</span></div>`).join('');
      if (!before && data.shared?.length) {
        output.insertAdjacentHTML('afterbegin', `<section class="nn-shared" aria-label="共同经历时间线">
          <h4>共同经历 <small>按发生时间排列</small></h4>
          ${data.shared.map(e=>`<article>
            <small>${esc(e.date)}</small>
            <strong>${esc(e.people.join(' · '))}</strong>
            <p>${esc(e.text)}</p></article>`).join('')}
          ${data.shared.length===20 ? '<small>这里只列出最近 20 件，更早的经历可在剧情记忆中搜索。</small>' : ''}
        </section>`);
      }
      output.querySelector('[data-more]')?.remove();
      output.insertAdjacentHTML('beforeend', data.memories.map(x => `<article class="nn-diary">
        <small>第 ${x.step} 轮 · ${esc(x.method)} · ${esc(x.action)}</small>
        <strong>${esc(x.actor)} 对 ${esc(x.other)}</strong><p>${esc(x.experience)}</p>
        ${x.reason ? `<p>动机　${esc(x.reason)}</p>` : ''}
        ${x.plan ? `<p>打算　${esc(x.plan)}</p>` : ''}</article>`).join(''));
      if (!output.children.length) output.textContent = '暂无关系和经历。';
      if (data.next) {
        const more = document.createElement('button');
        more.type='button'; more.className='btn sec sm'; more.dataset.more='';
        more.textContent='更早的往来'; more.onclick=()=>show(data.next); output.append(more);
      }
    } catch (err) { if (key === revision) output.textContent=err.toDisplay?.() || err.message; }
  }
  select.onchange=()=>show();
  host.ontoggle=()=>{ if (host.open) show(); };
  if (host.open) show();
}

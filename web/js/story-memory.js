/* 单个角色卡会话的剧情记忆。浏览、查证、翻页均不调用模型。 */
import { api } from 'hne/api';
import { attachLedger, mountNetwork } from 'hne/npc-network';
import { esc, toastOk, toastErr, confirmDialog } from 'hne/ui';

export function attachStoryMemory(host, id, signal, draft) {
  if (!host) return () => {};
  const url = `/narrative/sessions/${id}/story-memory`;
  host.innerHTML = `<div class="sf-heading">
    <h3>剧情与人物记忆</h3>
    <select aria-label="剧情记忆整理模式" disabled>
      <option value="off">关闭</option><option value="smart">只整理重要回合</option>
      <option value="all">每轮整理</option>
    </select>
    </div>
    <p class="hint" data-explain></p>
    <details class="npc-config">
      <summary>人物视角与离场活动 <small data-npc-status>读取设置…</small></summary>
      <div class="npc-body">
        <label><input type="checkbox" data-isolate> 独立人物视角</label>
        <p class="hint">私下对话只提供给当事人。不会自动读取旧的未标注对话、共用总结、锚点和向量回忆。玩家仍能阅读全部原文。</p>
        <div class="npc-row">
          <label>离场活动<select data-life><option value="off">关闭</option><option value="rules">本地规则</option><option value="ai">AI 选行动</option></select></label>
          <label data-rounds>每隔多少轮<input type="number" min="1" max="20" step="1" data-interval></label>
        </div>
        <p class="hint" data-round-hint>按轮次运行时，单次行动满两小时也会触发一次。AI 选行动会额外调用会话模型，可能收费。</p>
        <div data-network></div>
        <details class="npc-roster"><summary>补充人物名单</summary>
          <p class="hint">游戏卡自动读取已知人物。普通卡可每行输入一位，姓名必填，其他内容供公开活动使用。</p>
          <textarea rows="3" data-cast placeholder="姓名 | 身份 | 所在地 | 目标"></textarea>
        </details>
        <div class="npc-actions"><small data-focus></small><button type="button" class="btn sec sm" data-npc-save disabled>保存人物设置</button></div>
        <section data-timeline hidden></section>
        <details class="nn-ledger"></details>
        <div data-npc-log></div>
      </div>
    </details>
    <div class="sf-tools"><input type="search" maxlength="100" placeholder="搜索人物、约定、状态或原话" aria-label="搜索剧情记忆">
    <button type="button" class="btn sec sm" data-search>查找</button></div>
    <div data-records aria-live="polite"></div>
    <div class="sf-pages" hidden><button class="btn sec sm" type="button" data-prev>上一页</button>
    <small></small><button class="btn sec sm" type="button" data-next>下一页</button></div>`;
  const get = sel => host.querySelector(sel);
  const npcUrl = `/narrative/sessions/${id}/npc`;
  let npc, readNetwork;
  const save = get('[data-npc-save]');
  const selectActor = () => {
    for (const slot of host.querySelectorAll('[data-share]')) {
      const actor = slot.dataset.sender;
      const targets = (npc?.people || []).filter(n => n !== actor);
      slot.hidden = !npc?.settings.isolate || !targets.length;
      if (slot.hidden) continue;
      slot.innerHTML = `<select aria-label="转告对象">${targets.map(n => `<option>${esc(n)}</option>`).join('')}</select>
        <button class="btn sec sm" type="button">拟写转告</button>`;
      if (npc.settings.autonomy) slot.querySelector('button').textContent = '请求转告';
      slot.querySelector('button').onclick = () => draft?.(`我委托${actor}写信，把秘密 #${slot.dataset.share} 单独转告给${slot.querySelector('select').value}。`);
    }
  };
  function paintClock(clock, history = []) {
    const section = get('[data-timeline]');
    section.hidden = !clock;
    if (!clock) { section.replaceChildren(); return; }
    const last = clock.last;
    const contact = npc.settings.on_contact;
    const dataGoal = p => p.goal && npc?.settings?.adaptive ? `<div class="nn-goal"><small>${esc(p.source)}</small>${esc(p.goal)}</div>` : '';
    section.innerHTML = `<div class="nn-time"><strong>世界时钟<small>${contact ? ' · 随剧情出场' : ' · 全员并行'}</small></strong><span>${esc(clock.label)}</span></div>
      ${last ? `<p class="nn-elapsed">${esc(last.text)}</p>` : ''}
      <div class="nn-plans">${clock.plans.map(p=>`<article>
        <div><strong>${esc(p.actor)}</strong><small>${p.stage} / ${p.total} 步${p.cycles ? ' · 日常 ' + p.cycles + ' 轮' : ''}</small></div>
        ${contact ? `<small class="nn-seen">${p.seen_label ? '上次出场　'+esc(p.seen_label)+(p.absent?' · 已过去 '+esc(p.absent):'') : '尚未接触 · 保留原进度'}</small>` : ''}
        ${dataGoal(p)}
        <progress max="100" value="${Number(p.progress)}" aria-label="${esc(p.actor)}的计划"></progress>
        <span>${esc(p.status)}</span>
        ${contact && p.absent ? '<small class="nn-next">重逢时补全这段经历</small>' : ''}
        ${p.queued ? `<small class="nn-next">完成后　${esc(p.queued)}</small>` : ''}
        ${p.legacy?.length ? `<small class="nn-next">已达成　${esc(p.legacy.join('、'))}</small>` : ''}
      </article>`).join('')}</div>
      ${clock.reviews?.length ? `<details class="nn-reviews"><summary>人物为什么改变计划 <small>含剧透</small></summary>
        <p class="hint">仅供玩家查看。动机不写进公共见闻，也不会直接交给其他角色。</p>
        ${clock.reviews.map(e=>`<article><small>第 ${Math.floor(e.time/1440)+1} 日 · ${esc(e.method)}</small>
          <strong>${esc(e.actor)} · ${esc(e.action)}</strong>
          <p>${esc(e.previous || '原有安排')}${e.plan ? ' → '+esc(e.plan.goal) : ''}</p>
          ${e.life ? `<p>${esc(e.life)}</p>` : ''}
          <span>${esc(e.why)}</span>
          ${e.next ? `<small class="nn-next">后续打算　${esc(e.next.goal)}</small>` : ''}
        </article>`).join('')}</details>` : ''}
      ${history.length ? `<details class="nn-history">
        <summary>地点沿革 <small>最近 ${history.length} 条 · 含剧透</small></summary>
        <p class="hint">按游戏中的发生时间排列。亲眼所见会约束人物补写的往事。</p>
        ${history.map(e => `<article><small>${esc(e.date)}　${esc(e.source)}</small>
          <strong>${esc(e.site)} · ${esc(e.name)}　<em>${esc(e.state)}</em></strong>
        </article>`).join('')}</details>` : ''}
      <div class="nn-tools"><button type="button" class="btn sec sm" data-rest>睡一觉 · 8 小时</button>
        <button type="button" class="btn sec sm" data-day>等待一天</button></div>
      <p class="hint">点击只填入对话框。也可以自己输入「我闭关三年」。发送后会结算沿途事件、日薪和任务期限。</p>`;
    get('[data-rest]').onclick = () => draft?.('我睡了一觉。');
    get('[data-day]').onclick = () => draft?.('我等待一天。');
  }
  function paintNpc(data) {
    npc = data;
    const s = data.settings;
    get('[data-isolate]').checked = s.isolate;
    get('[data-life]').value = s.life;
    get('[data-interval]').value = s.interval;
    get('[data-cast]').value = s.cast.join('\n');
    readNetwork = mountNetwork(get('[data-network]'),s,data.people);
    attachLedger(get('.nn-ledger'),npcUrl,data.people,signal);
    paintClock(data.clock, data.world_history);
    const automatic = get('[data-autonomy]');
    const clock = get('[data-clock]');
    const sync = () => {
      get('[data-rounds]').hidden = clock.checked;
      get('[data-round-hint]').hidden = clock.checked;
      if (clock.checked && get('[data-life]').value === 'off') get('[data-life]').value = 'rules';
      get('[data-isolate]').disabled = automatic.checked;
      if (automatic.checked) {
        get('[data-isolate]').checked = true;
        if (get('[data-life]').value === 'off') get('[data-life]').value = 'rules';
      }
    };
    automatic.onchange = sync;
    clock.onchange = sync;
    get('[data-life]').onchange = () => {
      if (get('[data-life]').value === 'off') {
        automatic.checked = false;
        clock.checked = false;
        clock.dispatchEvent(new Event('change'));
      }
      sync();
    };
    sync();
    const modeName = {off:'活动关闭',rules:'本地活动',ai:'AI 活动'}[s.life];
    get('[data-npc-status]').textContent = (s.isolate ? '独立视角' : '共用视角') + ' · ' + modeName + (data.clock ? ' · ' + data.clock.label : '');
    get('[data-focus]').textContent = data.focus ? '最近交谈 · ' + data.focus : '已知人物 ' + data.people.length;
    const list = data.log.flatMap(turn => turn.events.map(e => ({...e, step:turn.step})));
    get('[data-npc-log]').innerHTML = `<h4>世界动态</h4>${list.length ?
      list.map(e => `<article><small>${Number.isInteger(e.time) ? `第${Math.floor(e.time/1440)+1}日 ${String(Math.floor(e.time/60)%24).padStart(2,'0')}:${String(e.time%60).padStart(2,'0')}` : `第 ${e.step} 轮`}　·　${esc(e.kind)}${e.method ? '　·　' + esc(e.method) : ''}</small>
      <p>${esc(e.text)}${esc(e.detail || '')}</p></article>`).join('') :
      '<p class="hint">尚无活动。游戏内也能在「见闻」里查看公开进展。</p>'}`;
    save.disabled = false;
    selectActor();
  }
  api.get(npcUrl, null, {signal}).then(paintNpc).catch(() => {
    get('[data-npc-status]').textContent = '读取失败，请重新打开';
  });
  save.onclick = async () => {
    const interval = Number(get('[data-interval]').value);
    if (!Number.isInteger(interval) || interval < 1 || interval > 20) return toastErr('间隔应为 1 到 20 轮');
    save.disabled = true;
    try {
      paintNpc(await api.put(npcUrl, {
        ...readNetwork(), isolate:get('[data-isolate]').checked, life:get('[data-life]').value, interval,
        cast:get('[data-cast]').value.split(/\r?\n/).map(v => v.trim()).filter(Boolean),
      }));
      toastOk('已更新本局人物设置');
    } catch (err) { toastErr(err.toDisplay?.() || err.message); }
    finally { save.disabled = false; }
  };
  const mode = get('select');
  const input = get('input[type=search]');
  const records = get('[data-records]');
  const pages = get('.sf-pages');
  let cursors = [null], next, current, version = 0;
  function describe() {
    const tip = {
      off: '关闭时暂停自动整理剧情。独立视角下的秘密和人物经历仍按知情范围使用。',
      smart: '遇到约定、关键线索或人际变化等信号时整理，可能漏掉含蓄表达。',
      all: '每次完整回复后整理，适合细节较多的长篇故事。',
    };
    get('[data-explain]').textContent = tip[current] + ' 每次整理会额外调用一次会话模型，可能收费。只处理开启后的新对话。';
  }
  function source(f) {
    return `<blockquote>${esc(f.quote)}<small>${esc(f.speaker)}　·　消息 #${f.message_id}　·　${esc(f.status)}</small></blockquote>`;
  }
  function record(f) {
    const old = f.previous || [];
    return `<article class="sf-note">
      <header><strong>${esc(f.who)}</strong><small>${esc(f.kind)}</small>
        <span class="sf-status" data-open="${f.status === '待履行'}">${esc(f.status)}</span></header>
      ${f.participants ? `<small>第${Math.floor(f.minute/1440)+1}日 · ${esc(f.participants.join('、'))} 共同亲历</small>` : ''}
      <p>${esc(f.text)}</p>
      ${f.learned_from ? `<small>由 ${esc(f.learned_from)} 转告</small>` : ''}
      ${f.kind === '私密' ? `<div class="npc-share" data-share="${f.id}" data-sender="${esc(f.who)}" hidden></div>` : ''}
      <details><summary>${f.participants ? '查看共同记录' : '查看原话'}${old.length ? '和 ' + old.length + ' 次旧记录' : ''}</summary>
        ${source(f)}${old.map(source).join('')}
        <button type="button" class="btn sec sm danger-link" data-forget="${f.id}" ${f.participants?'data-joint':''}>${f.participants?'移除共同记录':'忘记这件事'}</button>
      </details></article>`;
  }
  async function load() {
    const key = ++version;
    pages.hidden = true;
    records.textContent = '正在读取记忆…';
    try {
      const data = await api.get(url, { q: input.value.trim(), before: cursors.at(-1) }, { signal });
      if (!host.isConnected || key !== version) return;
      current = data.mode;
      mode.value = current;
      mode.disabled = false;
      describe();
      next = data.next;
      records.innerHTML = data.items.length ? data.items.map(record).join('') :
        `<p class="hint">${input.value.trim() ? '没有匹配的往事。' : '还没有记录。开启后，可以和角色约定下一次见面。'}</p>`;
      selectActor();
      pages.hidden = next == null && cursors.length === 1;
      get('[data-prev]').disabled = cursors.length === 1;
      get('[data-next]').disabled = next == null;
      pages.querySelector('small').textContent = '第 ' + cursors.length + ' 页';
    } catch (e) {
      if (key === version) records.textContent = e.toDisplay?.() || '记忆读取失败，请重试';
    }
  }
  mode.onchange = async () => {
    mode.disabled = true;
    try {
      const data = await api.put(url, { mode: mode.value });
      current = data.mode;
      describe();
      toastOk(current === 'off' ? '已关闭本会话的剧情记忆' : '已更新本会话的剧情记忆');
    } catch (e) {
      mode.value = current;
      toastErr(e.toDisplay?.() || e.message);
    } finally {
      mode.disabled = false;
    }
  };
  const search = () => { cursors = [null]; return load(); };
  get('[data-search]').onclick = search;
  get('[data-prev]').onclick = () => { cursors.pop(); load(); };
  get('[data-next]').onclick = () => { cursors.push(next); load(); };
  input.onkeydown = e => { if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); search(); } };
  input.onsearch = search;
  records.onclick = async e => {
    const button = e.target.closest('[data-forget]');
    if (!button || !await confirmDialog({
      title: button.hasAttribute('data-joint')?'移除共同记录':'忘记这件事',
      message: button.hasAttribute('data-joint')?'将从本会话所有当事人的时间线中移除这件共同经历。读旧档也无法恢复，原有对话文字会保留。': '会删除本会话中这件事的全部修订，读旧档也无法恢复。原始聊天、向量记忆、总结和其他世界线保留。',
      confirmText: '确认忘记', danger: true,
    })) return;
    try {
      await api.del(url + '/' + button.dataset.forget);
      if (button.hasAttribute('data-joint') && npc) attachLedger(get('.nn-ledger'),npcUrl,npc.people,signal);
      await search();
    } catch (e) { toastErr(e.toDisplay?.() || e.message); }
  };
  load();
  return search;
}

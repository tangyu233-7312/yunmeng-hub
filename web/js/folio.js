// 统一线稿图标。路径和属性均来自本地常量，不拼入外部文本。
const strokes = {
  pin: 'm15 3 6 6-2 2-1-1-5 6 1 3-9-9 3 1 6-5-1-1zM3 21l6.5-6.5',
  chat: 'M4 4h16a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1h-9l-6 4v-4H4a1 1 0 0 1-1-1V5a1 1 0 0 1 1-1ZM7 9h10M7 13h6',
  providers: 'M4 5h16v5H4zM4 14h16v5H4zM7 7.5h1m-1 9h1',
  cards: 'M7 3h13v16H7zM4 7H3v15h13v-1M11 9a2.5 2.5 0 1 1 5 0a2.5 2.5 0 1 1-5 0M9.5 16c0-4 8-4 8 0',
  books: 'M12 6C9 4 6 4 2 4v14c4 0 7 0 10 2 3-2 6-2 10-2V4c-4 0-7 0-10 2v14',
  presets: 'M5 5v14M12 5v14M19 5v14M2 9h6M9 15h6M16 10h6',
  plugins: 'M4 4h6a2.4 2.4 0 1 1 4 0h6v6a2.4 2.4 0 1 1 0 4v6h-6a2.4 2.4 0 1 0-4 0H4v-6a2.4 2.4 0 1 0 0-4z',
  storage: 'M4 6a8 3 0 1 0 16 0a8 3 0 1 0-16 0v12a8 3 0 0 0 16 0V6M4 12a8 3 0 0 0 16 0',
  log: 'M5 3h14v18H5zM8 8h8m-8 4h8m-8 4h4',
  about: 'M12 3a9 9 0 1 0 .01 0M12 11v5M12 7.4v.2',
  logout: 'M11 4H4v16h7M9 12h12m-4-4 4 4-4 4',
  menu: 'M3 6h18M3 12h18M3 18h18',
  list: 'M3 4h18v16H3zM9 4v16M5.5 8H7m-1.5 4H7',
  more: 'M5 12h.2m6.7 0h.2m6.7 0h.2',
  plus: 'M4.5 12h15M12 4.5v15',
  cross: 'M6 6l12 12M18 6 6 18',
  search: 'M17 10.5A6.5 6.5 0 1 0 4 10.5a6.5 6.5 0 0 0 13 0M15.5 15.5 21 21',
  settings: 'M3 9l2-4 3 1 2-1 1-3h3l1 3 2 1 2.5-1 2 4-2 2v2l2 2-2 4-2.5-1-2 1-1 3h-3l-1-3-2-1-3 1-2-4 2-2v-2zM15.5 12a3.4 3.4 0 1 1-6.8 0 3.4 3.4 0 0 1 6.8 0',
  refresh: 'M20 10a8 8 0 1 0-1 7M20 4v6h-6',
  memories: 'M4 19V7a3 3 0 0 1 3-3h12v12H7a3 3 0 0 0 0 6h12M9 4v7l2.5-2 2.5 2V4M17 16v5',
  prompt: 'M8 6 2 12l6 6M16 6l6 6-6 6M14 4l-4 16',
  translate: 'M3 6h12M9 3v3m4 0Q11 14 4 17M6 10q2 3 5 5m1 6 4.5-11L21 21m-7-4h5',
  export: 'M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5',
  copy: 'M8 8h12v13H8zM16 5V3H4v13h1',
  edit: 'M4 16 16 4l4 4L8 20l-5 1zM13 7l4 4M12 20h8',
  back: 'M9 5 3 11l6 6M3 11h11q7 0 7 8',
  branch: 'M6 21V3m0 14c0-7 12-2 12-10V3m-4 4 4-4 4 4',
  send: 'M3 4l18 8-18 8 2-8zM5 12h16',
  feather: 'M3 21 16 8m-9 9Q4 5 21 3q-1 14-14 14m4-4h5',
  arrow: 'M3 12h17m-6-6 6 6-6 6',
  palette: 'M12 2a10 10 0 1 0 0 20c6 0-3-7 5-7 7 0 6-12-5-13ZM7 11h.4M10 7h.4M15 8h.4',
  focus: 'M9 4H4v5m11-5h5v5M4 15v5h5m6 0h5v-5',
  exitFocus: 'M4 9h5V4m6 0v5h5M4 15h5v5m6 0v-5h5',
  eye: 'M2 12q10-15 20 0-10 15-20 0m13 0a3 3 0 1 0-6 0 3 3 0 0 0 6 0',
  hiddenEye: 'M3 3l18 18M8 6q7-3 14 6l-3 4M5 8l-3 4q6 9 14 6',
  archive: 'M3 4h18v4H3zM5 8v12h14V8M10 12h4',
  remove: 'M3 6h18M9 6V3h6v3M6 7l1 14h10l1-14M10 10v7m4-7v7',
};

export function icon(key, size = 18) {
  return `<svg class="ink-icon" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${key === 'more' ? 3.6 : 1.65}" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${strokes[key]}"/></svg>`;
}

export function tone(name) {
  const value = [...String(name || '')].reduce((n, c) => (n * 53 + c.codePointAt(0)) >>> 0, 0);
  return ['luna', 'iris', 'dusk', 'nova', 'mist', 'dawn', 'orbit'][value % 7];
}

// 没有自定义头像时，用角色名稳定选择一个天体轮廓。颜色只取自当前主题。
export function planet(name) {
  const shape = tone(name);
  const art = {
    luna: '<path d="M26 7a17 17 0 1 0 15 26A19 19 0 0 1 26 7Z"/><path d="m32 9 1.6 6L39 17l-5.4 1.5L32 25l-1.7-6.5L25 17l5.3-2Z"/>',
    iris: '<circle cx="24" cy="24" r="11"/><path d="M24 1l2 10h-4Zm0 46 2-10h-4ZM1 24l10-2v4Zm46 0-10-2v4Z"/><circle cx="24" cy="24" r="17" fill="none" stroke="currentColor" stroke-dasharray="1 4"/>',
    dusk: '<circle cx="24" cy="24" r="15"/><path fill="var(--orbit-shade)" d="M11 17q21 0 22 16Q22 18 11 20ZM9 24Q20 21 30 35Q18 25 9 28Z"/>',
    nova: '<path d="M24 2 27 17 36 12 30 21 46 24 30 27 36 36 27 31 24 46 21 31 12 36 18 27 2 24 18 21 12 12 21 17Z"/><circle cx="24" cy="24" r="4" fill="var(--orbit-shade)"/>',
    mist: '<circle cx="21" cy="27" r="13"/><circle cx="36" cy="11" r="5"/><circle cx="10" cy="10" r="2"/><path fill="var(--orbit-shade)" d="M25 15A13 13 0 0 1 13 37 16 16 0 0 0 25 15Z"/>',
    dawn: '<path d="M10 27a14 14 0 0 1 28 0ZM5 30h38v2H5zM12 35h24v1H12zM18 39h12v1H18z"/><path stroke="currentColor" stroke-width="2" d="M24 4v5m-14 0 4 4m20 0 4-4"/>',
    orbit: '<circle cx="24" cy="24" r="13"/><path d="M11 24C-8 39 6 42 32 27q18-11 8-14l-3 1" stroke="currentColor" fill="none" stroke-width="2"/><circle cx="13" cy="7" r="2"/>',
  };
  return `<svg class="planet" viewBox="0 0 48 48" fill="currentColor" aria-hidden="true">${art[shape]}</svg>`;
}

// 用户图标和顶部标识沿用项目原画。
export function portrait(card, esc) {
  if (!card) return icon('chat', 23);
  return planet(card.name) + (card.avatar_url
    ? `<img alt="" class="portrait" src="${esc(card.avatar_url)}" loading="lazy" decoding="async" referrerpolicy="no-referrer">`
    : '');
}

let preferences = {};
let accountKey = '';
export function loadReading(userId) {
  accountKey = userId ? 'ymh:folio:' + userId : '';
  try { preferences = JSON.parse(localStorage.getItem(accountKey)) || {}; }
  catch { preferences = {}; }
  if (!preferences || typeof preferences !== 'object' || Array.isArray(preferences)) preferences = {};
  if (!userId) document.getElementById('hne-plugin-theme')?.remove();
  applyReading(true);
}

function saveReading(refresh = false) {
  applyReading(refresh);
  try { localStorage.setItem(accountKey, JSON.stringify(preferences)); return true; }
  catch { return false; }
}

// 读取实际计算色，兼容插件设置的十六进制、rgb 和 CSS 变量。
const swatch = document.createElement('canvas');
swatch.width = swatch.height = 1;
const context = swatch.getContext('2d', { willReadFrequently: true });
function luminance(color) {
  if (!context) return 0;
  context.clearRect(0, 0, 1, 1);
  context.fillStyle = '#000';
  context.fillStyle = color;
  context.fillRect(0, 0, 1, 1);
  const [r, g, b] = Array.from(context.getImageData(0, 0, 1, 1).data, n => {
    const t = n / 255;
    return t <= .04045 ? t / 12.92 : ((t + .055) / 1.055) ** 2.4;
  });
  return .2126 * r + .7152 * g + .0722 * b;
}

export function syncTheme(follow = false) {
  if (follow && accountKey) {
    preferences.paper = 'plugin';
    saveReading(true);
    document.querySelectorAll('.read-group [name=paper]').forEach(r => { r.checked = r.value === 'plugin'; });
    return;
  }
  const html = document.documentElement;
  const css = document.getElementById('hne-plugin-theme');
  const using = html.dataset.paper === 'plugin';
  if (css) css.media = using ? 'all' : 'not all';
  html.toggleAttribute('data-styled', using && /--bg\s*:/.test(css?.textContent || ''));
  html.removeAttribute('data-bright');
  const style = getComputedStyle(document.body);
  const bright = luminance(style.getPropertyValue('--bg')) > .36;
  html.toggleAttribute('data-bright', bright);
  html.style.colorScheme = bright ? 'light' : 'dark';
  html.style.setProperty('--button-ink', luminance(style.getPropertyValue('--brand')) > .19 ? '#11142b' : '#fff');
  document.dispatchEvent(new Event('hne-theme-change'));
}

function applyReading(refresh) {
  const html = document.documentElement;
  const { paper = 'ink', type = 'sans', size = 16, spacing = 'regular' } = preferences;
  html.dataset.paper = paper;
  html.dataset.storyFont = type;
  html.dataset.leading = spacing;
  html.dataset.preview = preferences.preview === 'hide' ? 'hide' : 'show';
  html.dataset.density = preferences.density === 'compact' ? 'compact' : 'normal';
  html.style.setProperty('--story-size', Math.min(23, Math.max(14, Number(size) || 16)) + 'px');
  if (refresh) syncTheme();
}

export function readingDialog(modal, bindThemes) {
  const choices = (key, label, options, fallback) => `
    <fieldset class="read-group"><legend>${label}</legend>
      <div>${Object.entries(options).map(([value, name]) => `
        <label><input type="radio" name="${key}" value="${value}" ${(preferences[key] || fallback) === value ? 'checked' : ''}><span>${name}</span></label>`).join('')}
      </div>
    </fieldset>`;
  const m = modal({
    title: '外观与阅读',
    width: 'narrow',
    bodyHTML: `<div class="read-preview">窗外的云缓缓退去。<br>「下一站，是你昨晚的梦。」</div>
      ${choices('paper', '界面配色', { ink: '暮墨', light: '晨雾', night: '夜读', dream: '星轨', plugin: '跟随插件' }, 'ink')}
      <div class="theme-picker"></div>
      ${choices('type', '对话字体', { sans: '黑体', serif: '宋体' }, 'sans')}
      <div class="read-size"><label for="font-size">字号</label>
        <input type="range" id="font-size" name="size" min="14" max="23" step="1" value="${parseInt(getComputedStyle(document.documentElement).getPropertyValue('--story-size')) || 16}">
        <output></output></div>
      ${choices('spacing', '行间距', { tight: '紧凑', regular: '适中', wide: '宽松' }, 'regular')}
      ${choices('preview', '首页及侧栏消息预览', { show: '显示', hide: '隐藏' }, 'show')}
      ${choices('density', '列表间距', { normal: '舒适', compact: '紧凑' }, 'normal')}`,
    footHTML: '<span class="muted small">已在这台设备上自动保存</span><span class="spacer"></span><button class="btn" data-close>完成</button>',
  });
  bindThemes(m.body.querySelector('.theme-picker'), m.signal);
  const update = () => {
    const size = getComputedStyle(m.body.querySelector('.read-preview')).fontSize;
    m.body.querySelector('output').textContent = size.replace('px', ' px');
  };
  document.addEventListener('hne-theme-change', update, { signal: m.signal });
  m.body.addEventListener('input', ({ target }) => {
    if (!['paper', 'type', 'size', 'spacing', 'preview', 'density'].includes(target.name)) return;
    preferences[target.name] = target.value;
    if (!saveReading(target.name === 'paper')) m.foot.querySelector('.muted').textContent = '仅在本次使用时生效';
    update();
  });
  update();
}

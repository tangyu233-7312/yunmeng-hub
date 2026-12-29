/* 舞台本地绘制。天空、山形和建筑独立于操作区，换面板时不重建。 */
const paths = {
  行动: 'M12 2a10 10 0 1 0 .01 0M16.8 7.2l-3 6.6-6.6 3 3-6.6z',
  地图: 'M3 5l6-2 6 2 6-2v16l-6 2-6-2-6 2zM9 3v16M15 5v16',
  行囊: 'M9 6V4a2 2 0 0 1 2-2h2q2 0 2 2v2M4 11a5 5 0 0 1 5-5h6a5 5 0 0 1 5 5v8q0 2-2 2H6q-2 0-2-2zM4 12h16M10 11v3h4v-3',
  人物: 'M10 4a4 4 0 1 0 .01 0M3 21v-2a7 5 0 0 1 14 0v2M16 4q6 4 0 8M18 15q4 1 3 6',
  任务: 'M5 5v16M5 5q4-4 9-1t7 1v10q-2 1-7-1t-9 0',
  市集: 'M3 9l2-6h14l2 6a3 3 0 1 1-6 0a3 3 0 1 1-6 0a3 3 0 1 1-6 0M5 12v9h14v-9M10 21v-5h4v5',
  工坊: 'M3 9l5-6 12 6-4 5-5-4-7 10-2-2 7-10-2-1-2 3zM13 21h8',
  经营: 'M3 8l9-6 9 6zM5 11v7M10 11v7M15 11v7M20 11v7M2 21h20',
  状态: 'M2 12h5l3-8 4 16 3-8h5',
  行记: 'M6 4h13v17H6q-3 0-3-3V7q0-3 3-3M3 17h16M9 9h6M9 12h4',
  见闻: 'M2 5h20v14H2zM2 5l10 8 10-8M3 18l6-6M21 18l-6-6',
  图鉴: 'M2 4q6-1 10 3 5-4 10-3v15q-6-1-10 2-5-3-10-2zM12 7v14',
  存档: 'M4 3h12l5 5v13H4zM8 3v6h8V3M8 21v-7h9v7',
  偏好: 'M3 6h9M17 6h4M3 12h3M11 12h10M3 18h12M20 18h1M12 4h5v4h-5zM6 10h5v4H6zM15 16h5v4h-5z',
  返回: 'M10 5H4v14h6M13 7l6 5-6 5M8 12h11',
  时刻: 'M12 2a10 10 0 1 0 .01 0M12 6v6l4 3',
  朗读: 'M3 9h4l5-5v16l-5-5H3zM16 8q4 4 0 8M19 5q6 7 0 14',
  提交: 'M3 12h17M14 6l6 6-6 6',
  搜索: 'M10 3a7 7 0 1 0 .01 0M15 15l6 6',
  星: 'M12 2l2.4 7.6L22 12l-7.6 2.4L12 22l-2.4-7.6L2 12l7.6-2.4z',
  遍历: 'M3 5h18M3 12h18M3 19h18',
};
export function glyph(name, size = 18) {
  return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[name] || paths.星}"/></svg>`;
}

export function landscape(phase, kind = 'valley', weather = '') {
  if (kind === 'none') return '';
  let seed = 938;
  const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
  const times = (n, fn) => Array.from({ length: n }, (_, i) => fn(i)).join('');
  const night = phase === 'night';
  const rain = /雨|雪/.test(weather);
  const sky = night
    ? ['#1c203d', '#656390', '#bbb0c7']
    : phase === 'evening'
      ? ['#616183', '#e59372', '#ffcb8f']
      : ['#797f9e', '#ebad8c', '#ffe4b0'];
  const light = night ? '#ede6f5' : '#fff2c9';
  function forest(x, length, y, dy, height, count, ink) {
    const coords = Array.from({ length: count }, () => random()).sort((a, b) => a - b);
    // 合并树形路径，减少图层和独立节点。
    const trees = coords
      .map((f) => {
        const a = Math.round(x + length * f),
          b = Math.round(y + dy * f + Math.sin(f * 13) * 4),
          h = Math.round(height * (0.35 + 0.9 * random())),
          w = Math.round(h * 0.17);
        const left = [],
          right = [];
        for (const t of [0.29, 0.45, 0.61, 0.77, 0.93]) {
          const dx = Math.round(w * t),
            top = Math.round(b - h + h * t);
          left.push([a - dx, top], [a - Math.round(dx * 0.43), top - Math.round(h * 0.052)]);
          right.push([a + dx, top], [a + Math.round(dx * 0.43), top - Math.round(h * 0.052)]);
        }
        const pts = [
          ...left,
          [a - 1, b - 6],
          [a - 1, b + 4],
          [a + 1, b + 4],
          [a + 1, b - 6],
          ...right.reverse(),
        ];
        return `M${a} ${b - h}${pts.map(([x, y]) => 'L' + x + ' ' + y).join('')}Z`;
      })
      .join('');
    return `<path fill="${ink}" d="${trees}"/>`;
  }
  function ridge(points, color, noise) {
    let d = '';
    for (let i = 1; i < points.length; i++) {
      const [x, y] = points[i - 1],
        [x2, y2] = points[i];
      for (let j = 0; j < 16; j++) {
        const t = j / 16;
        d += `${!d ? 'M' : 'L'}${Math.round(x + (x2 - x) * t)} ${Math.round(y + (y2 - y) * t + noise * (random() - 0.5))}`;
      }
    }
    return `<path fill="${color}" d="${d} L1280 ${points.at(-1)[1]}V460H0Z"/>`;
  }
  const spires = `<g id="gm-tower">
    <path fill="#27253a" d="M0 0v-115h57V0M-8-117l12-19 11-9 13-51 14 51 11 9 13 19z"/>
    <path fill="#985f57" d="M0-116h33V0H0zM-9-117l18-21 19-57 7 60-3 18z"/>
    <path fill="#df9464" d="M0-116h6V0H0zM-8-118l18-21 18-56-13 58-16 19z"/>
    <path stroke="#252539" stroke-width="2" d="M28-216v33M-6-111h67M-5-80h65M-5-74h65M-5-35h65" />
    <path fill="#f0b370" d="M28-214l27 4-27 5z"/>
    <circle cx="17" cy="-96" r="11" fill="#312535"/><circle cx="17" cy="-96" r="8.5" fill="#ffce78"/>
    <path d="M17-102v6l5 2" fill="none" stroke="#392438" stroke-width="1.6"/>
    <path fill="#ffcf80" d="M10-46v-16q0-10 5-7v23zm10 0v-23q5-3 5 7v16zM39-102h4v13h-4zm8 0h4v13h-4zM40-64h5v17h-5z"/>
  </g>`;
  const station = `<g transform="translate(891 307)">
    <use href="#gm-tower" transform="translate(51 -4) scale(.94)"/>
    <path d="M-113 10v-61l22-24h99l22-18 33 36h91l19 26v53z" fill="#28273a"/>
    <path d="M-122-47l27-33h101l19 32zM16-89l17-12 37 45-12 4zM72-60h83l23 29H70Z" fill="#47344a"/>
    <path d="M-122-46l27-33h101M-16-53l42-49 42 50M66-60h89" fill="none" stroke="#f3b278" stroke-width="3"/>
    <path fill="#aa6552" d="M-15 0v-48l41-49 41 49V3Z"/>
    <path fill="#29283e" d="M0 0v-42a26 26 0 0 1 52 0V0Z"/>
    <path fill="#ffc87c" d="M5 0v-43a21 21 0 0 1 42 0V0Z"/>
    <path stroke="#342a3b" stroke-width="2" d="M4-42h45M4-22h45M15-61v60M26-64V0M37-61v60"/>
    ${times(5, (i) => `<path fill="#ffbc70" d="M${-103 + i * 17}-34h8v17h-8zM${76 + i * 17}-25h7v14h-7z"/>`)}
    <path stroke="#252337" stroke-width="6" d="M-67-78v-21M-43-78v-15M122-56v-30"/>
    <path stroke="#191c30" stroke-width="4" d="M-135-8h327M-125-5V9m23-13V9M7-4V9m37-13V9m35-13V9m74-13V9"/>
  </g>`;
  const viaduct = `<g fill="#2d2b42">
    <path d="M45 288H961V303H45Z"/><path d="M30 288H947" stroke="#de9f6a" stroke-width="2"/>
    ${times(10, (i) => `<path transform="translate(${82 + i * 85} 300)" fill-rule="evenodd" d="M0 0H86V150H0ZM8 150V49a35 35 0 0 1 70 0V150Z"/><path d="M${82 + i * 85} 289v-10h68v10m-33 0v-10" stroke="#302b40" stroke-width="1.8" fill="none"/>`)}
    <g transform="translate(513 275)">
      ${times(3, (i) => `<g transform="translate(${i * 75} 0)"><path d="M0-8h70V9H0Z"/><path stroke="#d98c65" stroke-width="3" d="M0-7h70"/><path stroke="#ffe2a7" stroke-width="6" stroke-dasharray="6 4" d="M3 0h64"/></g>`)}
      <path d="M-54 9l8-18h17v-12h25V9ZM-45-7v-11h8v11z"/><path fill="#ffe59c" d="M-24-17h11v9h-11z"/>
    </g></g>
    <path fill="url(#gm-stream)" opacity=".78" d="M471 257C456 229 514 244 517 229S579 225 583 208Q610 192 732 200L800 224Q645 194 598 223T471 257Z"/>`;
  const fleet = `<g fill="#28283d">${times(4, (i) => `<g transform="translate(${390 + i * 142},${305 + (i % 2) * 32}) scale(${i === 2 ? 1.1 : 0.55})"><path d="M-49 0H49L34 15H-28Z M-38-6L-3-89V-6Z"/><path fill="#ffdcaa" d="M2-70L36-8H2Z"/><path stroke="#302b43" stroke-width="3" d="M0 0V-101"/></g>`)}</g>`;
  return `<svg class="gm-horizon" viewBox="0 0 1280 460" preserveAspectRatio="xMidYMid slice" aria-hidden="true">
    <defs>
      <linearGradient id="gm-air" x2="0" y2="1">${sky.map((c, i) => `<stop offset="${i * 0.31}" stop-color="${c}"/>`).join('')}</linearGradient>
      <linearGradient id="gm-water" x2="0" y2="1"><stop stop-color="#f1ac84"/><stop offset=".8" stop-color="#6b607f"/></linearGradient>
      <linearGradient id="gm-stream"><stop stop-color="#ffdda5"/><stop offset="1" stop-color="#f9c9ba" stop-opacity="0"/></linearGradient>
      <linearGradient id="gm-crag" x2="0" y2="1"><stop stop-color="#645974"/><stop offset=".64" stop-color="${night ? '#847ea2' : '#d8a08d'}"/></linearGradient>
      <radialGradient id="gm-corona"><stop stop-color="${light}"/><stop offset="1" stop-color="${light}" stop-opacity="0"/></radialGradient>
      ${spires}
    </defs>
    <rect width="1280" height="460" fill="url(#gm-air)"/>
    <circle cx="618" cy="170" r="188" fill="url(#gm-corona)"/>
    <circle cx="618" cy="170" r="51" fill="${light}"/>
    <g fill="#ffdfc0" opacity="${night ? 0.85 : 0.34}">${times(85, () => `<circle cx="${Math.floor(random() * 1280)}" cy="${Math.floor(random() * 178)}" r="${random() > 0.78 ? 1.2 : 0.62}"/>`)}</g>
    <path fill="url(#gm-stream)" opacity=".46" d="M116 115Q378 78 616 120L424 108L333 117L109 131ZM421 173L889 122L970 158L563 176ZM268 138L348 123H498Z"/>
    ${ridge(
      [
        [0, 141],
        [151, 100],
        [197, 150],
        [262, 135],
        [341, 212],
        [415, 170],
        [500, 224],
        [561, 198],
        [597, 221],
        [672, 180],
        [710, 189],
        [812, 95],
        [866, 148],
        [911, 133],
        [978, 211],
        [1106, 88],
        [1242, 171],
        [1280, 120],
      ],
      'url(#gm-crag)',
      7,
    )}
    <path fill="#f5d2b8" opacity=".83" d="M720 181L812 94L861 144L822 123L852 171L802 119L779 179L781 143L749 174L768 143ZM375 201L415 170L462 202L421 185L404 207L406 187ZM1034 161L1107 87L1164 125L1110 103L1088 131L1092 117Z"/>
    ${ridge(
      [
        [0, 120],
        [196, 195],
        [231, 182],
        [291, 197],
        [404, 244],
        [508, 232],
        [564, 266],
        [650, 236],
        [688, 251],
        [770, 220],
        [845, 233],
        [918, 194],
        [970, 237],
        [1106, 168],
        [1280, 96],
      ],
      '#72617d',
      6,
    )}
    <path fill="url(#gm-stream)" opacity=".65" d="M50 190L475 239L676 210L1103 198L770 247L451 261Z"/>
    ${ridge(
      [
        [0, 119],
        [180, 183],
        [307, 222],
        [455, 244],
        [577, 289],
        [716, 255],
        [870, 264],
        [1066, 149],
        [1210, 158],
        [1280, 130],
      ],
      '#4b465f',
      4,
    )}
    <path fill="url(#gm-water)" d="M0 265H1280V460H0Z"/>
    <path stroke="#f8c998" opacity=".66" d="${times(52, () => `M${445 + Math.round(random() * 260)} ${269 + Math.round(random() * 99)}h${10 + Math.round(random() * 72)}`)}"/>
    <g fill="none" stroke="#494053" stroke-width="1.8" stroke-linecap="round">${times(6, (i) => `<path d="M-11-3Q-4-5 0 2Q3-6 10-7" transform="translate(${434 + i * 25} ${152 - Math.round(random() * 46)}) scale(${0.5 + i * 0.09})"/>`)}</g>
    ${forest(726, 440, 265, -98, 30, 57, '#4b415a')}
    ${kind === 'valley' ? viaduct : kind === 'harbor' ? fleet : ''}
    <path fill="#27283e" d="M0 174L120 203L328 277L368 286L376 320L312 350L494 398L600 460H0ZM1280 129L1133 218L1054 233L951 302L769 302L723 323L768 347L859 389L648 460H1280Z"/>
    ${forest(21, 365, 193, 114, 64, 72, '#29283c')}
    ${forest(1005, 277, 268, -119, 74, 63, '#25263b')}
    ${kind === 'valley' ? station : kind === 'ridge' ? '<use href="#gm-tower" transform="translate(886 307) scale(1.13)"/>' : '<use href="#gm-tower" transform="translate(963 307) scale(.8)"/>'}
    <path fill="#16192c" d="M0 244L148 291L297 353L540 430L729 403L911 345L1280 262V460H0Z"/>
    ${forest(-28, 300, 280, 87, 119, 35, '#16192c')}
    ${forest(1040, 267, 336, -82, 115, 30, '#16192c')}
    <g stroke="#1c1d30" fill="none">
      <path stroke-width="4" d="M106 360V77M88 88h37m-35 11h31M332 337V202M320 210h23M1093 351V125m-21 12h46"/>
      <path stroke-width="1.55" d="M0 112Q63 109 107 84Q174 162 332 208Q392 244 482 256M0 119Q48 126 107 98Q185 186 332 214L481 260M1280 113Q1162 157 1093 136Q1042 190 973 205"/>
    </g>
    ${night ? '<rect width="1280" height="460" fill="#20214d" opacity=".35"/>' : ''}
    ${rain ? '<rect width="1280" height="460" fill="#4a536c" opacity=".38"/>' : ''}
    ${rain ? `<path stroke="#fff2ef" stroke-width="1.2" opacity=".4" d="${times(185, () => `M${Math.floor(random() * 1280)} ${Math.floor(random() * 455)}l-3 9`)}"/>` : ''}
  </svg>`;
}

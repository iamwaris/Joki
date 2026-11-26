// Growth tab (addon): contacts found vs. valid emails per day.
// Data: /api/trend (found, valid). Drawn as inline SVG, no libraries.

let _growthMode = 'daily';
let _growthDays = 30;
let _growthData = null;

async function loadGrowth() {
  const el = document.getElementById('growth');
  if (!el) return;
  if (!el.dataset.ready) {
    el.innerHTML =
      '<div class="section-head"><div><h2>Growth</h2>' +
      '<p>Contacts Harvey found each day, and how many of them have a confirmed (valid) email. ' +
      'Only valid emails are ever sent to.</p></div></div>' +
      '<div class="card" style="padding:16px">' +
        '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;margin-bottom:8px">' +
          '<div id="growth-legend" style="display:flex;gap:16px;font-size:13px"></div>' +
          '<div style="display:flex;gap:6px;flex-wrap:wrap">' +
            '<button class="btn btn-sm" data-gmode="daily">Per day</button>' +
            '<button class="btn btn-sm" data-gmode="total">Running total</button>' +
            '<button class="btn btn-sm" data-gdays="14">14 days</button>' +
            '<button class="btn btn-sm" data-gdays="30">30 days</button>' +
            '<button class="btn btn-sm" data-gdays="90">90 days</button>' +
          '</div>' +
        '</div>' +
        '<div id="growth-chart" style="position:relative;width:100%"></div>' +
        '<div id="growth-summary" class="stats-grid" style="margin-top:12px"></div>' +
      '</div>';
    el.querySelectorAll('[data-gmode]').forEach(b => b.onclick = () => { _growthMode = b.dataset.gmode; drawGrowth(); });
    el.querySelectorAll('[data-gdays]').forEach(b => b.onclick = () => { _growthDays = +b.dataset.gdays; fetchGrowth(); });
    el.dataset.ready = '1';
  }
  fetchGrowth();
}

async function fetchGrowth() {
  const t = await api('/api/trend?days=' + _growthDays + '&tz=' + -new Date().getTimezoneOffset());
  const chart = document.getElementById('growth-chart');
  if (!t || !Array.isArray(t.days)) {
    chart.innerHTML = '<p class="muted" style="font-size:13px">Couldn\'t load the numbers. Is the dashboard still running?</p>';
    return;
  }
  if (!Array.isArray(t.valid)) {
    chart.innerHTML = '<p class="muted" style="font-size:13px">Restart the dashboard (close it and run <b>harvey dashboard</b> again) to load the valid-email numbers.</p>';
    return;
  }
  _growthData = t;
  drawGrowth();
}

function drawGrowth() {
  const t = _growthData;
  if (!t) return;
  document.querySelectorAll('#growth [data-gmode]').forEach(b => b.className = 'btn btn-sm ' + (b.dataset.gmode === _growthMode ? 'btn-primary' : 'btn-secondary'));
  document.querySelectorAll('#growth [data-gdays]').forEach(b => b.className = 'btn btn-sm ' + (+b.dataset.gdays === _growthDays ? 'btn-primary' : 'btn-secondary'));

  const css = getComputedStyle(document.documentElement);
  const col = n => (css.getPropertyValue(n) || '').trim();
  const cFound = col('--accent') || '#1D4ED8', cValid = col('--good') || '#1F7A4D';
  const cLine = col('--line') || '#E7E7EA', cMuted = col('--text-3') || '#8B8B93';

  const cum = a => { let s = 0; return a.map(v => (s += v)); };
  // Skip the empty days before Harvey's first contact (but always show at least a week).
  const first = t.found.findIndex(v => v > 0);
  const start = first < 0 ? 0 : Math.max(0, Math.min(first - 1, t.days.length - 7));
  const found = (_growthMode === 'total' ? cum(t.found) : t.found.slice()).slice(start);
  const valid = (_growthMode === 'total' ? cum(t.valid) : t.valid.slice()).slice(start);
  const days = t.days.slice(start), n = days.length;

  const W = 760, H = 280, L = 40, R = 14, T = 14, B = 34;
  const top = Math.max(1, ...found, ...valid);
  const step = niceStep(top / 4);
  const yMax = Math.ceil(top / step) * step;
  const x = i => L + (n === 1 ? (W - L - R) / 2 : i * (W - L - R) / (n - 1));
  const y = v => T + (H - T - B) * (1 - v / yMax);
  const path = a => a.map((v, i) => (i ? 'L' : 'M') + x(i).toFixed(1) + ' ' + y(v).toFixed(1)).join(' ');
  const fmt = d => { const p = d.split('-'); return +p[2] + ' ' + ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][+p[1] - 1]; };

  let grid = '';
  for (let v = 0; v <= yMax; v += step) {
    grid += '<line x1="' + L + '" x2="' + (W - R) + '" y1="' + y(v) + '" y2="' + y(v) + '" stroke="' + cLine + '"/>' +
            '<text x="' + (L - 6) + '" y="' + (y(v) + 4) + '" text-anchor="end" font-size="11" fill="' + cMuted + '">' + v + '</text>';
  }
  const every = Math.max(1, Math.ceil(n / 8));
  let xl = '';
  days.forEach((d, i) => {
    // every Nth day, plus the last day unless it would overlap the one before
    if (i % every === 0 ? (i === n - 1 || n - 1 - i >= every / 2 || every === 1) : (i === n - 1 && (n - 1) % every >= every / 2))
      xl += '<text x="' + x(i) + '" y="' + (H - 12) + '" text-anchor="middle" font-size="11" fill="' + cMuted + '">' + fmt(d) + '</text>';
  });
  const dots = (a, c) => a.map((v, i) => '<circle cx="' + x(i) + '" cy="' + y(v) + '" r="3" fill="' + c + '"/>').join('');
  const hits = days.map((d, i) => {
    const w = (W - L - R) / Math.max(1, n - 1);
    return '<rect x="' + (x(i) - w / 2) + '" y="' + T + '" width="' + w + '" height="' + (H - T - B) + '" fill="transparent">' +
           '<title>' + fmt(d) + ': ' + found[i] + ' found, ' + valid[i] + ' valid' + '</title></rect>';
  }).join('');

  document.getElementById('growth-chart').innerHTML =
    '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" role="img" aria-label="Contacts found and valid emails per day">' +
      grid + xl +
      '<path d="' + path(found) + '" fill="none" stroke="' + cFound + '" stroke-width="2.5" stroke-linejoin="round"/>' +
      '<path d="' + path(valid) + '" fill="none" stroke="' + cValid + '" stroke-width="2.5" stroke-linejoin="round"/>' +
      dots(found, cFound) + dots(valid, cValid) + hits +
    '</svg>';

  document.getElementById('growth-legend').innerHTML =
    '<span><i style="display:inline-block;width:12px;height:3px;background:' + cFound + ';vertical-align:middle;margin-right:6px"></i>Contacts found</span>' +
    '<span><i style="display:inline-block;width:12px;height:3px;background:' + cValid + ';vertical-align:middle;margin-right:6px"></i>Valid emails</span>';

  const tf = t.found.reduce((a, b) => a + b, 0), tv = t.valid.reduce((a, b) => a + b, 0);
  const last = t.days.length - 1;
  const card = (label, value, note) =>
    '<div class="stat-card"><div class="label">' + label + '</div><div class="value">' + value + '</div>' +
    (note ? '<div class="muted" style="font-size:12px">' + note + '</div>' : '') + '</div>';
  document.getElementById('growth-summary').innerHTML =
    card('Found today', t.found[last], t.valid[last] + ' valid') +
    card('Found, last ' + t.days.length + ' days', tf, '') +
    card('Valid, last ' + t.days.length + ' days', tv, '') +
    card('Valid rate', tf ? Math.round(100 * tv / tf) + '%' : '–', 'valid ÷ found');
}

function niceStep(raw) {
  if (raw <= 1) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(raw)));
  const m = raw / p;
  return (m <= 1 ? 1 : m <= 2 ? 2 : m <= 5 ? 5 : 10) * p;
}

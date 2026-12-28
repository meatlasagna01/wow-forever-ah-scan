"use strict";

const TZ = Intl.DateTimeFormat().resolvedOptions().timeZone;
const INTERVALS = [
  ["1h", 3600], ["2h", 7200], ["4h", 14400], ["6h", 21600], ["12h", 43200], ["1d", 86400],
];
const WH = (id) => `https://www.wowhead.com/forever/item=${id}`;

let INDEX = null;
let sortKey = "score";
let sortAsc = false;
let current = null; // { row, hist }
let interval = 3600;
let limit = 300;
const UNKNOWN = "__unknown";
const WATCH = "__watch";
let chart = null, qchart = null, rchart = null;
let REDDIT = null;
let NEWS = null;
let EXTRAS = null;
const TONE_DIR = { shortage: 1, demand: 1, supply_cut: 1, flood: -1, supply_up: -1 };
const TONE_LABEL = { shortage: "shortage", demand: "demand", supply_cut: "supply cut", flood: "flood", supply_up: "more supply" };
const bucketCache = new Map();

// ---------- formatting ----------
function gold(c) {
  if (c == null) return "–";
  const g = Math.floor(c / 10000), s = Math.floor((c % 10000) / 100), cp = c % 100;
  if (g >= 1000) return `${g.toLocaleString()}g`;
  if (g > 0) return `${g}g ${s}s`;
  if (s > 0) return `${s}s ${cp}c`;
  return `${cp}c`;
}
const pct = (x) => (x == null ? "–" : `${(x * 100).toFixed(1)}%`);
const num = (x, d = 0) => (x == null ? "–" : Number(x).toLocaleString(undefined, { maximumFractionDigits: d }));
function ago(iso) {
  const m = Math.round((Date.now() - Date.parse(iso)) / 60000);
  if (m < 60) return `${m} min ago`;
  const h = Math.round(m / 60);
  return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} days ago`;
}
function localTime(iso) {
  return new Date(iso).toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" });
}
function itemLink(r) {
  const label = r.n || `Item ${r.id}`;
  const q = r.q == null ? "" : ` class="q${r.q}"`;
  return `<a href="${WH(r.id)}" target="_blank" rel="noopener"${q} data-wh-rename-link="${r.n ? "false" : "true"}">${escapeHtml(label)}</a>`;
}
function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ---------- table ----------
function filtered() {
  const q = document.getElementById("q").value.trim().toLowerCase();
  const minSold = parseFloat(document.getElementById("minSold").value) || 0;
  const minDiscRaw = document.getElementById("minDisc").value;
  const minDisc = minDiscRaw === "" ? null : parseFloat(minDiscRaw) / 100;
  const onlyListed = document.getElementById("onlyListed").checked;
  const hideGrey = document.getElementById("hideGrey").checked;
  const cat = document.getElementById("cat").value;
  const sub = document.getElementById("subcat").value;
  let rows = INDEX.items.filter((r) => {
    if (q) return (r.n || "").toLowerCase().includes(q) || String(r.id) === q; // search ignores other filters
    if (cat === WATCH) return !!r.w && (!sub || r.w === sub); // watchlist: always show every item
    if (cat === UNKNOWN ? r.c : cat && r.c !== cat) return false;
    if (sub && r.sc !== sub) return false;
    if (onlyListed && !r.price) return false;
    if (hideGrey && r.q === 0) return false;
    if (minSold && (r.sold == null || r.sold < minSold) && INDEX.snapshots7 > 1) return false;
    if (minDisc != null && (r.disc == null || r.disc < minDisc)) return false;
    return true;
  });
  const k = sortKey;
  rows.sort((a, b) => {
    const av = a[k], bv = b[k];
    if (av == null && bv == null) return 0;
    if (av == null) return 1;
    if (bv == null) return -1;
    const c = typeof av === "string" ? av.localeCompare(bv) : av - bv;
    return sortAsc ? c : -c;
  });
  return rows;
}

function renderTable() {
  const rows = filtered();
  const shown = rows.slice(0, limit);
  document.getElementById("more").hidden = rows.length <= limit;
  document.querySelector("#tbl tbody").innerHTML = shown.map((r) => `
    <tr data-id="${r.id}">
      <td>${r.w ? '<span class="star" title="Watchlist">★</span> ' : ""}${itemLink(r)}</td>
      <td class="num">${gold(r.price)}</td>
      <td class="num">${gold(r.med7)}</td>
      <td class="num ${r.disc > 0 ? "pos" : r.disc < 0 ? "neg" : ""}">${pct(r.disc)}</td>
      <td class="num">${num(r.sold, 1)}</td>
      <td class="num">${num(r.qty)}</td>
      <td class="num">${r.score == null ? "–" : r.score.toFixed(3)}</td>
    </tr>`).join("");
  document.getElementById("count").textContent =
    `${rows.length.toLocaleString()} items match${rows.length > shown.length ? `, showing the top ${shown.length.toLocaleString()}` : ""}.`;
  document.querySelectorAll("#tbl th").forEach((th) => {
    th.classList.toggle("sorted", th.dataset.k === sortKey);
    th.classList.toggle("asc", th.dataset.k === sortKey && sortAsc);
  });
  if (window.$WowheadPower) window.$WowheadPower.refreshLinks();
}

// ---------- detail ----------
async function loadHistory(id) {
  const b = id % INDEX.buckets;
  if (!bucketCache.has(b)) {
    bucketCache.set(b, fetch(`data/items/${b}.json`, { cache: "no-cache" }).then((r) => r.json()));
  }
  return (await bucketCache.get(b))[id] || { h: [], d: [] };
}

function candles(hist, step) {
  // Hourly snapshots -> candles. Open = previous candle's close, so single-sample candles still show movement.
  const out = [], vol = [], qty = [];
  let cur = null, prevClose = null, prevQ = null;
  const flush = () => {
    if (!cur) return;
    out.push({ time: cur.t, open: cur.o, high: Math.max(cur.h, cur.o), low: Math.min(cur.l, cur.o), close: cur.c });
    vol.push({ time: cur.t, value: cur.sold, color: "rgba(217,164,65,0.45)" });
    qty.push({ time: cur.t, value: cur.q });
    prevClose = cur.c;
  };
  for (const [t, p, q] of hist.h) {
    const g = p / 10000;
    const bucket = Math.floor(t / step) * step;
    if (!cur || cur.t !== bucket) {
      flush();
      cur = { t: bucket, o: prevClose ?? g, h: g, l: g, c: g, sold: 0, q };
    }
    cur.h = Math.max(cur.h, g); cur.l = Math.min(cur.l, g); cur.c = g; cur.q = q;
    if (prevQ != null && q < prevQ) cur.sold += prevQ - q;
    prevQ = q;
  }
  flush();
  if (step === 86400 && hist.d.length) {
    // Prepend daily candles older than the hourly window.
    const firstHourly = out.length ? out[0].time : Infinity;
    const older = hist.d
      .map(([day, o, h, l, c, aq]) => ({ t: Date.parse(day + "T00:00:00Z") / 1000, o, h, l, c, aq }))
      .filter((d) => d.t < firstHourly);
    out.unshift(...older.map((d) => ({ time: d.t, open: d.o / 1e4, high: d.h / 1e4, low: d.l / 1e4, close: d.c / 1e4 })));
    qty.unshift(...older.map((d) => ({ time: d.t, value: d.aq })));
  }
  return { out, vol, qty };
}

function makeCharts() {
  const base = {
    layout: { background: { color: "transparent" }, textColor: "#8a92a3" },
    grid: { vertLines: { color: "#20242c" }, horzLines: { color: "#20242c" } },
    timeScale: { timeVisible: true, secondsVisible: false, borderColor: "#262a33" },
    rightPriceScale: { borderColor: "#262a33" },
    localization: {
      timeFormatter: (t) => new Date(t * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric" }),
    },
    autoSize: true,
  };
  chart = LightweightCharts.createChart(document.getElementById("chart"), base);
  chart.candle = chart.addCandlestickSeries({
    upColor: "#2fbf71", downColor: "#e5534b", wickUpColor: "#2fbf71", wickDownColor: "#e5534b", borderVisible: false,
    priceFormat: { type: "custom", formatter: (g) => gold(Math.round(g * 10000)), minMove: 0.0001 },
  });
  chart.vol = chart.addHistogramSeries({ priceScaleId: "vol", priceFormat: { type: "volume" } });
  chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.78, bottom: 0 } });
  qchart = LightweightCharts.createChart(document.getElementById("qchart"), base);
  qchart.line = qchart.addAreaSeries({ lineColor: "#6b8afd", topColor: "rgba(107,138,253,0.3)", bottomColor: "rgba(107,138,253,0)", lineWidth: 2 });
  chart.subscribeClick(onChartClick);
  chart.subscribeCrosshairMove((param) => {
    const hit = param.hoveredObjectId != null && MARKER_POSTS.has(+param.hoveredObjectId);
    document.getElementById("chart").style.cursor = hit ? "pointer" : "";
    // Your Auctionator posts: price and quantity only on hover, to keep the chart clean.
    const tip = document.getElementById("posttip");
    const label = param.hoveredObjectId != null && POST_LABELS.get(String(param.hoveredObjectId));
    if (label && param.point) {
      tip.textContent = label;
      tip.hidden = false;
      const box = document.getElementById("chart");
      tip.style.left = `${Math.max(0, Math.min(param.point.x + 12, box.clientWidth - tip.offsetWidth))}px`;
      tip.style.top = `${Math.max(0, param.point.y - 34)}px`;
    } else {
      tip.hidden = true;
    }
  });
  document.getElementById("newspop").addEventListener("click", (e) => { if (e.target.closest(".close")) hideNewsPop(); });
  rchart = LightweightCharts.createChart(document.getElementById("rchart"), base);
  rchart.bars = rchart.addHistogramSeries({ priceFormat: { type: "volume" } });
  chart.timeScale().subscribeVisibleLogicalRangeChange((r) => {
    if (!r) return;
    qchart.timeScale().setVisibleLogicalRange(r);
    rchart.timeScale().setVisibleLogicalRange(r);
  });
}

function drawChart() {
  if (!current) return;
  if (!chart) makeCharts();
  const { out, vol, qty } = candles(current.hist, interval);
  chart.candle.setData(out);
  chart.vol.setData(vol);
  qchart.line.setData(qty);
  const rs = REDDIT && REDDIT.series[String(current.row.id)];
  document.getElementById("rwrap").hidden = !REDDIT;
  if (REDDIT) {
    // One bar per candle (zeros included) so the three charts line up bar for bar.
    const agg = new Map();
    for (const [h, n, up, down] of rs || []) {
      const t = Math.floor(h / interval) * interval;
      const a = agg.get(t) || [0, 0, 0];
      a[0] += n; a[1] += up; a[2] += down;
      agg.set(t, a);
    }
    rchart.bars.setData(out.map((c) => {
      const t = Math.floor(c.time / interval) * interval;
      const [n, up, down] = agg.get(t) || [0, 0, 0];
      const color = up > down ? "rgba(47,191,113,0.7)" : down > up ? "rgba(229,83,75,0.7)" : "rgba(138,146,163,0.6)";
      return { time: c.time, value: n, color };
    }));
  }
  chart.candle.setMarkers([...newsMarkers(out), ...postMarkers(out)].sort((a, b) => a.time - b.time));
  hideNewsPop();
  chart.timeScale().fitContent();
  qchart.timeScale().fitContent();
  // The mentions chart may have been hidden (zero width) on first draw; copy the candle range explicitly.
  requestAnimationFrame(() => {
    const r = chart.timeScale().getVisibleLogicalRange();
    if (r) rchart.timeScale().setVisibleLogicalRange(r);
  });
  document.querySelectorAll("#intervals button").forEach((b) => b.classList.toggle("on", +b.dataset.s === interval));
}

let MARKER_POSTS = new Map(); // candle time -> news posts flagged on that candle

function newsMarkers(out) {
  // One flag per candle that had economy news; markers must sit on a candle time, in order.
  MARKER_POSTS = new Map();
  if (!NEWS || !out.length) return [];
  const id = current.row.id, first = out[0].time, last = out[out.length - 1].time;
  for (const p of NEWS.posts) {
    if (p.e < NEWS.econ_min && !p.i.includes(id)) continue;
    const t = Math.floor(p.t / interval) * interval;
    if (t < first || t > last + interval) continue;
    const ct = out.reduce((best, c) => (c.time <= t ? c.time : best), first);
    if (!MARKER_POSTS.has(ct)) MARKER_POSTS.set(ct, []);
    MARKER_POSTS.get(ct).push(p);
  }
  return [...MARKER_POSTS.entries()].sort((a, b) => a[0] - b[0]).map(([time, posts]) => {
    const blue = posts.some((p) => p.bl), item = posts.some((p) => p.i.includes(id));
    return {
      id: String(time), time, position: "aboveBar", shape: "arrowDown",
      color: item ? "#e0a526" : blue ? "#3fa7ff" : "#8a92a3",
      text: posts.length > 1 ? `${posts.length} news` : (blue ? "Blue" : "News"),
    };
  });
}

let POST_LABELS = new Map(); // marker id -> "You posted ..." hover text

function postMarkers(out) {
  // Your own Auctionator postings, one marker per candle; details show on hover.
  POST_LABELS = new Map();
  const po = current.hist.po;
  if (!po || !out.length) return [];
  const first = out[0].time, last = out[out.length - 1].time, by = new Map();
  for (const [t0, p, q] of po) {
    const t = Math.floor(t0 / interval) * interval;
    if (t < first || t > last + interval) continue;
    const ct = out.reduce((best, c) => (c.time <= t ? c.time : best), first);
    const a = by.get(ct) || [0, p];
    a[0] += q; by.set(ct, a);
  }
  return [...by.entries()].map(([time, [q, p]]) => {
    POST_LABELS.set(`po${time}`, `You posted ${q} @ ${gold(p)}`);
    return { id: `po${time}`, time, position: "belowBar", shape: "arrowUp", color: "#b07cff", size: 0.8 };
  });
}

function extrasHtml(row, hist) {
  const parts = [];
  if (row.mat) {
    const m = row.mat, under = m.r != null && m.r < 1;
    parts.push(`<div><b>Material cost:</b> ${gold(m.cost)} (Classic recipe). Listed at ` +
      `<span class="${under ? "pos" : ""}">${m.r == null ? "–" : Math.round(m.r * 100) + "%"}</span> of it now, ` +
      `usually ${m.r7 == null ? "–" : Math.round(m.r7 * 100) + "%"}.` +
      (m.dump ? ` <span class="chip up">cheaper than usual vs its materials</span>` : "") + `</div>`);
  }
  if (hist.x && hist.x.length) {
    const xa = row.xah;
    const track = EXTRAS && EXTRAS.xah && EXTRAS.xah.n
      ? ` When other houses moved ${EXTRAS.xah.lead_min}%+ in 6h and ours lagged, ours followed within 24h ${EXTRAS.xah.hits} of ${EXTRAS.xah.n} times (watchlist, last 30 days).` : "";
    parts.push(`<h3>Other auction houses</h3>` +
      (xa ? `<div class="small-text">Ours is ${xa.vs > 1 ? "+" : ""}${Math.round((xa.vs - 1) * 100)}% vs the other houses' median price. ` +
        `6h move: others ${pctTxt(xa.o6)}, ours ${pctTxt(xa.m6)}.` +
        (xa.lead != null ? ` <span class="chip ${xa.lead > 0 ? "up" : "down"}">others moved first</span>` : "") + track + `</div>` : "") +
      `<table class="book"><thead><tr><th>House</th><th class="num">Lowest</th><th class="num">Median</th><th class="num">Listed</th><th>As of</th></tr></thead><tbody>` +
      hist.x.map(([n, f, q, md, t]) => `<tr><td>${escapeHtml(n)}</td><td class="num">${gold(f)}</td><td class="num">${gold(md)}</td>` +
        `<td class="num">${num(q)}</td><td class="muted">${new Date(t * 1000).toLocaleString(undefined, { weekday: "short", hour: "numeric", minute: "2-digit" })}</td></tr>`).join("") +
      `<tr><td><b>Ours</b></td><td class="num">${gold(row.price)}</td><td class="num">–</td><td class="num">${num(row.qty)}</td><td></td></tr></tbody></table>`);
  }
  if (row.ad || (hist.ad && hist.ad.length) || (hist.po && hist.po.length)) {
    const days = (hist.ad || []).slice(-7).reverse();
    parts.push(`<h3>Your Auctionator scans</h3>` +
      (row.ad ? `<div class="small-text">Lowest price in your last scan: <b>${gold(row.ad.p)}</b> (${escapeHtml(row.ad.day || "")}).</div>` : "") +
      (days.length ? `<table class="book"><thead><tr><th>Day</th><th class="num">Low</th><th class="num">High</th><th class="num">Most listed</th></tr></thead><tbody>` +
        days.map(([t, lo, hi, av]) => `<tr><td>${new Date(t * 1000).toLocaleDateString()}</td><td class="num">${gold(lo)}</td><td class="num">${gold(hi)}</td><td class="num">${num(av)}</td></tr>`).join("") +
        `</tbody></table>` : "") +
      (hist.po && hist.po.length ? `<div class="small-text">Your last posts: ` + hist.po.slice(-5).reverse()
        .map(([t, p, q]) => `${q} @ ${gold(p)} (${new Date(t * 1000).toLocaleDateString()})`).join(", ") + `. Purple arrows on the chart (hover for price and quantity).</div>` : ""));
  }
  return parts.join("");
}

function hideNewsPop() {
  document.getElementById("newspop").hidden = true;
}

function onChartClick(param) {
  // Clicking a flag opens its article; a flag with several articles, or a click on the
  // candle under a flag, shows a small list to pick from.
  const onFlag = param.hoveredObjectId != null && MARKER_POSTS.has(+param.hoveredObjectId);
  const posts = MARKER_POSTS.get(onFlag ? +param.hoveredObjectId : param.time);
  if (!posts || !param.point) return hideNewsPop();
  if (onFlag && posts.length === 1) {
    window.open(posts[0].u, "_blank", "noopener");
    return hideNewsPop();
  }
  const pop = document.getElementById("newspop");
  pop.innerHTML = `<button class="ghost close" aria-label="Close">✕</button>` + posts.map(newsHtml).join("");
  pop.hidden = false;
  const box = document.getElementById("chart");
  pop.style.left = `${Math.max(0, Math.min(param.point.x - 20, box.clientWidth - pop.offsetWidth))}px`;
  pop.style.top = `${Math.min(param.point.y + 12, box.clientHeight - 40)}px`;
}

function bestTimes(hist) {
  // Average price relative to that local day's median, by local hour and weekday.
  const pts = hist.h.map(([t, p]) => ({ d: new Date(t * 1000), p }));
  const days = new Map();
  for (const x of pts) {
    const key = x.d.toLocaleDateString();
    if (!days.has(key)) days.set(key, []);
    days.get(key).push(x);
  }
  if (days.size < 3) return null;
  const byHour = Array.from({ length: 24 }, () => []), byDow = Array.from({ length: 7 }, () => []);
  for (const list of days.values()) {
    const sorted = list.map((x) => x.p).sort((a, b) => a - b);
    const med = sorted[Math.floor(sorted.length / 2)];
    for (const x of list) {
      byHour[x.d.getHours()].push(x.p / med);
      byDow[x.d.getDay()].push(x.p / med);
    }
  }
  const avg = (a) => (a.length ? a.reduce((s, v) => s + v, 0) / a.length : null);
  const pick = (arr, cmp) => arr.map((a, i) => [i, avg(a)]).filter((x) => x[1] != null).sort((a, b) => cmp(a[1], b[1]))[0];
  const hourName = (h) => new Date(2000, 0, 1, h).toLocaleTimeString(undefined, { hour: "numeric" });
  const dowName = (d) => ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"][d];
  const lowH = pick(byHour, (a, b) => a - b), highH = pick(byHour, (a, b) => b - a);
  const lowD = pick(byDow, (a, b) => a - b), highD = pick(byDow, (a, b) => b - a);
  return {
    buyHour: `${hourName(lowH[0])} (${pct(lowH[1] - 1)} vs day median)`,
    sellHour: `${hourName(highH[0])} (+${pct(highH[1] - 1)})`,
    buyDay: `${dowName(lowD[0])} (${pct(lowD[1] - 1)})`,
    sellDay: `${dowName(highD[0])} (+${pct(highD[1] - 1)})`,
    days: days.size,
  };
}

async function openItem(id) {
  const row = INDEX.items.find((r) => r.id === id);
  if (!row) return;
  const hist = await loadHistory(id);
  current = { row, hist };
  showTab("market");
  document.getElementById("detail").hidden = false;
  document.getElementById("d-name").innerHTML = itemLink(row);
  document.getElementById("d-meta").textContent = [row.c, `ID ${row.id}`].filter(Boolean).join(" · ");
  const stat = (l, v, cls = "") => `<div class="stat"><div class="v ${cls}">${v}</div><div class="l">${l}</div></div>`;
  document.getElementById("d-stats").innerHTML = [
    stat("Lowest price now", gold(row.price)),
    stat("7-day median", gold(row.med7)),
    stat("Discount vs 7d", pct(row.disc), row.disc > 0 ? "pos" : row.disc < 0 ? "neg" : ""),
    stat("30-day low / high", `${gold(row.low30)} / ${gold(row.high30)}`),
    stat(`Est. sold per day${row.ss === "listings" ? " (from listings)" : ""}`, num(row.sold, 1)),
    ...(row.bz ? [
      stat("Listings now", num(row.bz.listings)),
      stat("Units within 5% / 10% of lowest", `${num(row.bz.q5)} / ${num(row.bz.q10)}`),
    ] : []),
    ...(row.u90 ? [stat("Under 90% of median: units / cost", `${num(row.u90[0])} / ${gold(row.u90[1])}`)] : []),
    stat("Listed now", num(row.qty)),
    stat("Listed in % of snapshots (7d)", pct(row.pres)),
  ].join("");
  const bt = bestTimes(hist);
  document.getElementById("d-times").innerHTML = bt
    ? `<div><b>Usually cheapest:</b> around ${bt.buyHour}, and on ${bt.buyDay}.</div>
       <div><b>Usually priciest:</b> around ${bt.sellHour}, and on ${bt.sellDay}.</div>
       <div class="muted small-text">Based on ${bt.days} days of hourly prices, in your time zone (${TZ}).</div>`
    : `<div class="muted">Best buy and sell times appear after 3 days of data.</div>`;
  document.getElementById("d-book").innerHTML = bookTable(hist.b, row.med7);
  document.getElementById("d-extras").innerHTML = extrasHtml(row, hist);
  if (REDDIT) {
    const posts = REDDIT.recent.filter((p) => p.i.includes(row.id)).slice(0, 8);
    document.getElementById("d-social").innerHTML = posts.length
      ? `<h3>Recent social mentions (72h)</h3><div class="posts">${posts.map(postHtml).join("")}</div>`
      : `<div class="muted small-text">No social mentions of this item in the last 72 hours.</div>`;
  }
  if (NEWS) {
    const posts = NEWS.posts.filter((p) => p.i.includes(row.id)).slice(0, 6);
    document.getElementById("d-news").innerHTML = posts.length
      ? `<h3>News naming this item (60 days)</h3><div class="posts">${posts.map(newsHtml).join("")}</div>` : "";
  }
  drawChart();
  document.getElementById("detail").scrollIntoView({ behavior: "smooth", block: "start" });
  history.replaceState(null, "", `#item=${id}`);
  if (window.$WowheadPower) window.$WowheadPower.refreshLinks();
}

function bookTable(book, med7) {
  if (!book || !book.length) return "";
  let cumQ = 0, cumC = 0;
  const rows = book.slice(0, 25).map(([u, q]) => {
    cumQ += q; cumC += u * q;
    const vs = med7 ? (u / med7 - 1) : null;
    return `<tr><td class="num">${gold(u)}</td><td class="num ${vs < 0 ? "pos" : vs > 0 ? "neg" : ""}">${vs == null ? "–" : pct(vs)}</td>
      <td class="num">${num(q)}</td><td class="num">${num(cumQ)}</td><td class="num">${gold(cumC)}</td></tr>`;
  }).join("");
  return `<h3>Price wall (current listings)</h3>
    <div class="muted small-text">Buying everything down to a row costs the total on that row. Rows under the median (green) are the cheap end.</div>
    <table class="book"><thead><tr><th class="num">Price each</th><th class="num">vs 7d median</th><th class="num">Units</th>
    <th class="num">Units total</th><th class="num">Cost to buy all up to here</th></tr></thead><tbody>${rows}</tbody></table>`;
}

// ---------- categories ----------
function countBy(rows, key) {
  const m = new Map();
  for (const r of rows) if (r[key]) m.set(r[key], (m.get(r[key]) || 0) + 1);
  return [...m.entries()].sort((a, b) => b[1] - a[1]);
}
function setupCategories() {
  const listed = INDEX.items.filter((r) => r.price);
  const unknown = listed.filter((r) => !r.c).length;
  const saved = localStorage.getItem("cat2") ?? (INDEX.watch_count ? WATCH : "Consumable");
  document.getElementById("cat").innerHTML =
    (INDEX.watch_count ? `<option value="${WATCH}">★ Watchlist: flasks, herbs, elixirs, enchanting, Darkmoon cards (${INDEX.watch_count})</option>` : "") +
    `<option value="">All categories</option>` +
    countBy(listed, "c").map(([c, n]) => `<option value="${escapeHtml(c)}">${escapeHtml(c)} (${n})</option>`).join("") +
    (unknown ? `<option value="${UNKNOWN}">New Forever items, not categorized (${unknown})</option>` : "");
  document.getElementById("cat").value = saved;
  if (document.getElementById("cat").value !== saved) document.getElementById("cat").value = "";
  fillSub();
}
function fillSub() {
  const cat = document.getElementById("cat").value;
  localStorage.setItem("cat2", cat);
  const sel = document.getElementById("subcat");
  const isWatch = cat === WATCH;
  const rows = isWatch ? INDEX.items.filter((r) => r.w) : INDEX.items.filter((r) => r.price && cat && cat !== UNKNOWN && r.c === cat);
  sel.innerHTML = `<option value="">All</option>` +
    countBy(rows, isWatch ? "w" : "sc").map(([c, n]) => `<option value="${escapeHtml(c)}">${escapeHtml(c)} (${n})</option>`).join("");
  sel.disabled = !rows.length;
}

// ---------- social chatter ----------
function rLabel(k) {
  return (REDDIT.labels[k] || k).replace(/^\w/, (c) => c.toUpperCase());
}

function postHtml(p) {
  const chips = [
    ...p.i.map((i) => `<span class="chip">${escapeHtml(REDDIT.labels[i] || i)}</span>`),
    ...p.g.map((g) => `<span class="chip">${escapeHtml(g)}</span>`),
    ...p.to.map((t) => `<span class="chip ${TONE_DIR[t] > 0 ? "up" : "down"}">${TONE_LABEL[t] || t}</span>`),
  ].join("");
  const text = p.k === "c" || !p.ti ? p.b : p.ti;
  const ctx = p.k === "c" ? `comment on “${escapeHtml(p.ti.slice(0, 80))}”` : `post · ${p.sc ?? 0} likes · ${p.nc ?? 0} replies`;
  return `<div class="post"><a href="${escapeHtml(p.u)}" target="_blank" rel="noopener">${escapeHtml(text.slice(0, 220))}</a>
    <div class="meta">${escapeHtml(p.s)} · ${ago(new Date(p.t * 1000).toISOString())} · ${ctx}${p.fv ? " · mentions Forever" : ""}</div>
    <div>${chips}</div></div>`;
}

function renderPosts() {
  const f = document.getElementById("r-filter").value;
  const list = REDDIT.recent.filter((p) => !f || p.i.map(String).includes(f) || p.g.includes(f)).slice(0, 60);
  document.getElementById("r-posts").innerHTML = list.length
    ? list.map(postHtml).join("") : `<div class="muted">Nothing tagged in the last 72 hours.</div>`;
  if (window.$WowheadPower) window.$WowheadPower.refreshLinks();
}

async function bootReddit() {
  try {
    const r = await fetch("data/social.json", { cache: "no-cache" });
    if (!r.ok) return;
    REDDIT = await r.json();
  } catch { return; }
  const sec = document.getElementById("reddit");
  sec.hidden = false;
  const hours = REDDIT.first ? Math.round((REDDIT.built - REDDIT.first) / 3600) : 0;
  const last24 = REDDIT.volume.filter((v) => v[0] >= REDDIT.built - 86400);
  const n24 = last24.reduce((s, v) => s + v[1] + v[2], 0), t24 = last24.reduce((s, v) => s + v[3], 0);
  document.getElementById("r-sub").textContent =
    `Last 24h: ${n24.toLocaleString()} relevant posts and comments, ${t24.toLocaleString()} about items or the economy. ` +
    (hours < 7 * 24 ? `Spike ratios firm up after 7 days of collection (${hours}h so far).` : "Spike = last 24h vs daily average of the 6 days before.");
  const spikes = REDDIT.spikes.filter((s) => s.n > 0).slice(0, 16);
  document.getElementById("r-spikes").innerHTML = spikes.length ? spikes.map((s) => {
    const tilt = s.up > s.down ? `<span class="pos">▲ ${s.up}</span>` : s.down > s.up ? `<span class="neg">▼ ${s.down}</span>` : "";
    const x = s.x != null ? `${s.x.toFixed(1)}× usual` : "new";
    return `<div class="spike ${s.x >= 2 ? "hot" : ""}" data-k="${escapeHtml(s.k)}"><div class="v">${escapeHtml(rLabel(s.k))}</div>
      <div class="muted small-text">${s.n} in 24h · ${x} ${tilt}</div></div>`;
  }).join("") : `<div class="muted">No item or economy mentions in the last 24 hours yet.</div>`;
  const keys = [...new Set(REDDIT.recent.flatMap((p) => [...p.i.map(String), ...p.g]))];
  document.getElementById("r-filter").innerHTML = `<option value="">All tagged</option>` +
    keys.map((k) => `<option value="${escapeHtml(k)}">${escapeHtml(rLabel(k))}</option>`).join("");
  document.getElementById("r-filter").addEventListener("input", renderPosts);
  document.getElementById("r-spikes").addEventListener("click", (e) => {
    const el = e.target.closest(".spike");
    if (!el) return;
    const id = +el.dataset.k;
    if (id && INDEX.items.some((r) => r.id === id)) openItem(id);
    else { document.getElementById("r-filter").value = el.dataset.k; renderPosts(); }
  });
  document.getElementById("r-toggle").addEventListener("click", (e) => {
    const body = document.getElementById("r-body");
    body.hidden = !body.hidden;
    e.target.textContent = body.hidden ? "Show" : "Hide";
  });
  renderPosts();
  if (current) drawChart();
}

// ---------- Twitch streams ----------
let TWITCH = null;
const TW_SIG = { farming: ["Farming", "#e67e22"], gold: ["Gold making", "#d9a441"], crafting: ["Crafting", "#2fbf71"], raid: ["Raid", "#8a92a3"] };

function twChart(series) {
  const cut = TWITCH.built - 7 * 86400;
  const rows = series.filter((r) => r[0] >= cut);
  if (rows.length < 2) return `<div class="muted small-text">The chart fills in after a few runs.</div>`;
  const W = 900, H = 140, t0 = rows[0][0], t1 = rows[rows.length - 1][0];
  const max = Math.max(1, ...rows.flatMap((r) => r.slice(3)));
  const x = (t) => ((t - t0) / Math.max(1, t1 - t0)) * W, y = (v) => H - (v / max) * (H - 10);
  const lines = TWITCH.signals.map((k, j) => {
    const pts = rows.map((r) => `${x(r[0]).toFixed(1)},${y(r[3 + j]).toFixed(1)}`).join(" ");
    return `<polyline fill="none" stroke="${TW_SIG[k][1]}" stroke-width="${k === "farming" ? 2 : 1.2}" points="${pts}"><title>${TW_SIG[k][0]}</title></polyline>`;
  }).join("");
  const days = [];
  for (let d = Math.ceil(t0 / 86400) * 86400; d < t1; d += 86400)
    days.push(`<line x1="${x(d)}" x2="${x(d)}" y1="0" y2="${H}" stroke="#262a33"/><text x="${x(d) + 3}" y="12" fill="#8a92a3" font-size="11">${new Date(d * 1000).toLocaleDateString(undefined, { weekday: "short" })}</text>`);
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" style="width:100%;height:140px">${days.join("")}${lines}
    <text x="${W - 4}" y="24" text-anchor="end" fill="#8a92a3" font-size="11">peak ${num(max)} viewers</text></svg>`;
}

function twMove(m) {
  const [i, p0, p1, pn] = m;
  const name = escapeHtml(TWITCH.labels[i] || i);
  if (!p0) return `<span class="chip">${name}</span>`;
  const ch = (a) => (a ? ((a - p0) / p0) * 100 : null);
  const c24 = ch(p1), cn = ch(pn);
  const txt = c24 !== null ? `24h after: <span class="${pctCls(c24)}">${pctTxt(c24)}</span>` : `since: <span class="${pctCls(cn)}">${pctTxt(cn)}</span>`;
  return `<span class="chip">${name} · ${txt}</span>`;
}

function twSession(s) {
  const chips = [
    ...(s.live ? [`<span class="chip up">LIVE</span>`] : []),
    ...s.s.map((k) => `<span class="chip" style="border-color:${TW_SIG[k] ? TW_SIG[k][1] : ""}">${escapeHtml(TW_SIG[k] ? TW_SIG[k][0] : k)}</span>`),
    ...s.m.map(twMove),
    ...s.i.filter((i) => !s.m.some((m) => m[0] === i)).map((i) => `<span class="chip">${escapeHtml(TWITCH.labels[i] || i)}</span>`),
  ].join("");
  const when = s.live ? `live now · ${num(s.v)} viewers` : `seen ${ago(new Date(s.ls * 1000).toISOString())}`;
  return `<div class="post"><a href="https://www.twitch.tv/${escapeHtml(s.l)}" target="_blank" rel="noopener"><b>${escapeHtml(s.n)}</b>: ${escapeHtml(s.ti)}</a>
    <div class="meta">${when} · peak ${num(s.pk)} · signal since ${new Date(s.f * 1000).toLocaleString()}${s.a ? " · alerted" : ""}</div><div>${chips}</div></div>`;
}

async function bootTwitch() {
  try {
    const r = await fetch("data/twitch.json", { cache: "no-cache" });
    if (!r.ok) return;
    TWITCH = await r.json();
  } catch { return; }
  document.getElementById("twitch").hidden = false;
  const last = TWITCH.series[TWITCH.series.length - 1];
  const hours = Math.round((TWITCH.built - TWITCH.first) / 3600);
  document.getElementById("t-sub").textContent =
    `Last checked ${ago(new Date(TWITCH.last * 1000).toISOString())}. ` +
    (hours < 7 * 24 ? `"Usual" levels firm up after 7 days of collection (${hours}h so far).` : "Usual = median at this time of day over the last 7 days.");
  const farm = last[3], usual = TWITCH.usual_farm;
  const stat = (l, v, cls = "") => `<div class="stat"><div class="l">${l}</div><div class="v ${cls}">${v}</div></div>`;
  document.getElementById("t-stats").innerHTML =
    stat("Forever streams live", num(last[1])) + stat("Viewers", num(last[2])) +
    stat("Farming viewers", num(farm) + (usual ? ` <span class="muted small-text">(usual ${num(usual)})</span>` : ""),
         usual && farm >= 2 * Math.max(usual, 50) ? "neg" : "") +
    stat("Gold making viewers", num(last[4])) + stat("Raid viewers", num(last[6]));
  document.getElementById("t-chart").innerHTML = twChart(TWITCH.series);
  document.getElementById("t-items").innerHTML = TWITCH.items_now.slice(0, 12).map(([k, v, n]) =>
    `<div class="spike" data-k="${escapeHtml(k)}"><div class="v">${escapeHtml(TWITCH.labels[k] || k)}</div>
      <div class="muted small-text">${num(v)} viewers on ${n} stream${n > 1 ? "s" : ""} now</div></div>`).join("");
  document.getElementById("t-items").addEventListener("click", (e) => {
    const el = e.target.closest(".spike");
    if (el && INDEX.items.some((r) => r.id === +el.dataset.k)) openItem(+el.dataset.k);
  });
  const list = TWITCH.sessions.filter((s) => s.live || s.ls >= TWITCH.built - 72 * 3600).slice(0, 40);
  document.getElementById("t-list").innerHTML = list.length ? list.map(twSession).join("")
    : `<div class="muted">No WoW Forever streams with farming, gold or item titles in the last 72 hours.</div>`;
  document.getElementById("t-toggle").addEventListener("click", (e) => {
    const body = document.getElementById("t-body");
    body.hidden = !body.hidden;
    e.target.textContent = body.hidden ? "Show" : "Hide";
  });
}

// ---------- news and blue posts ----------
function newsHtml(p) {
  const chips = [
    ...(p.bl ? [`<span class="chip blue">Blue post</span>`] : []),
    ...(p.e >= NEWS.econ_min ? [`<span class="chip econ">Economy · ${p.e}</span>`] : []),
    ...p.i.map((i) => `<span class="chip">${escapeHtml((REDDIT && REDDIT.labels[i]) || (INDEX.items.find((r) => r.id === i) || {}).n || i)}</span>`),
    ...p.w.slice(0, 6).map((w) => `<span class="chip">${escapeHtml(w)}</span>`),
    ...p.to.map((t) => `<span class="chip ${TONE_DIR[t] > 0 ? "up" : "down"}">${TONE_LABEL[t] || t}</span>`),
  ].join("");
  return `<div class="post ${p.bl ? "blue" : ""}"><a href="${escapeHtml(p.u)}" target="_blank" rel="noopener"><b>${escapeHtml(p.ti)}</b></a>
    <div class="meta">${escapeHtml(p.s)} · ${ago(new Date(p.t * 1000).toISOString())} · ${new Date(p.t * 1000).toLocaleString()}</div>
    <div class="small-text">${escapeHtml(p.b.slice(0, 260))}</div><div>${chips}</div></div>`;
}

function renderNews() {
  const f = document.getElementById("n-filter").value;
  const list = NEWS.posts.filter((p) => f === "all" || (f === "blue" ? p.bl : p.e >= NEWS.econ_min)).slice(0, 60);
  document.getElementById("n-posts").innerHTML = list.length
    ? list.map(newsHtml).join("") : `<div class="muted">Nothing here in the last 60 days.</div>`;
}

async function bootNews() {
  try {
    const r = await fetch("data/news.json", { cache: "no-cache" });
    if (!r.ok) return;
    NEWS = await r.json();
  } catch { return; }
  document.getElementById("news").hidden = false;
  const week = NEWS.posts.filter((p) => p.t >= NEWS.built - 7 * 86400);
  document.getElementById("n-sub").textContent =
    `Wowhead WoW Forever news, last 7 days: ${week.length} articles, ${week.filter((p) => p.bl).length} blue posts or hotfixes, ` +
    `${week.filter((p) => p.e >= NEWS.econ_min).length} about the economy. Economy score ${NEWS.alert_min}+ is sent to Discord.`;
  document.getElementById("n-filter").addEventListener("input", renderNews);
  document.getElementById("n-toggle").addEventListener("click", (e) => {
    const body = document.getElementById("n-body");
    body.hidden = !body.hidden;
    e.target.textContent = body.hidden ? "Show" : "Hide";
  });
  renderNews();
  if (current) drawChart();
}

// ---------- news price forecasts ----------
let IMPACT = null;
const GROUP_PL = { Herb: "Herbs", Flask: "Flasks", Elixir: "Elixirs", Potion: "Potions", Vial: "Vials", Reagent: "Reagents", "Enchanting mat": "Enchanting mats", "Darkmoon card": "Darkmoon cards" };
const pctTxt = (x) => (x === null || x === undefined ? "–" : `${x > 0 ? "+" : ""}${Math.round(x)}%`);
const pctCls = (x) => (x === null || x === undefined || Math.abs(x) < 3 ? "" : x > 0 ? "up" : "down");

function trackText(t) {
  const part = (d) => ["High", "Medium", "Low"].filter((l) => d && d[l]).map((l) => `${l} ${d[l][0]}/${d[l][1]}`).join(", ");
  const bits = [];
  if (t.live) bits.push(`live forecasts: ${part(t.live)}`);
  if (t.backtest) bits.push(`backtest on past news: ${part(t.backtest)}`);
  return bits.length ? `Right direction so far, by confidence: ${bits.join("; ")}.` : "No forecast has been graded yet.";
}

function impactHtml(f) {
  const rows = f.groups.map((g) => {
    const act = (h) => `<span class="${pctCls(g.actual[h])}">${pctTxt(g.actual[h])}</span>`;
    const items = g.items.filter((x) => x.named || Math.abs(x.e24) >= 3).slice(0, 3)
      .map((x) => `<a href="#item=${x.id}">${escapeHtml(x.n)}</a> ${pctTxt(Math.abs(x.e24) >= Math.abs(x.e72) ? x.e24 : x.e72)}${x.named ? " (named)" : ""}`).join(", ");
    return `<tr><td><b>${GROUP_PL[g.g] || g.g}</b></td>
      <td class="${pctCls(g.e24)}">${pctTxt(g.e24)}</td><td class="${pctCls(g.e72)}">${pctTxt(g.e72)}</td>
      <td>${act(24)} / ${act(72)}</td>
      <td><span class="chip ${g.level === "High" ? "up" : g.level === "Medium" ? "econ" : ""}">${g.level === "None" ? "no move" : g.level + " " + g.score}</span></td>
      <td>${g.risk}</td><td>${g.n ? `${g.hits}/${g.n}` : "anchor"}</td>
      <td class="small-text">${escapeHtml(g.action)}${items ? `<br><span class="muted">${items}</span>` : ""}</td></tr>`;
  }).join("");
  const chips = [
    ...(f.bl ? [`<span class="chip blue">Blue post</span>`] : []),
    ...(f.bt ? [`<span class="chip">backtest</span>`] : [`<span class="chip econ">live</span>`]),
    ...f.types.map((t) => `<span class="chip" title="${escapeHtml(t.why)}">${escapeHtml(t.label)}</span>`),
    ...f.flags.map((x) => `<span class="chip down">${escapeHtml(x)}</span>`),
  ].join("");
  return `<div class="post ${f.bl ? "blue" : ""}"><a href="${escapeHtml(f.u)}" target="_blank" rel="noopener"><b>${escapeHtml(f.ti)}</b></a>
    <div class="meta">${new Date(f.t * 1000).toLocaleString()} · ${ago(new Date(f.t * 1000).toISOString())}</div><div>${chips}</div>
    <div class="tablewrap"><table class="impact"><thead><tr><th></th><th>Forecast 24h</th><th>72h</th><th>Actual 24h / 72h</th>
    <th>Confidence</th><th>Risk</th><th>Past</th><th>What to do</th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
}

function upcomingHtml(ev) {
  const when = new Date(ev.t * 1000);
  const days = Math.round((ev.t * 1000 - Date.now()) / 864e5);
  const soon = days <= 0 ? "today" : days === 1 ? "tomorrow" : `in ${days} days`;
  const groups = (ev.groups || []).filter((g) => g.level !== "None");
  const past = (ev.past || []).slice(-1).map((p) => `<div class="small-text">Last time (${escapeHtml(p.ti)}): ` +
    Object.entries(p.g).map(([g, v]) => `${GROUP_PL[g] || g} <span class="${pctCls(v[0])}">${pctTxt(v[0])}</span> in the 3 days before, ` +
      `<span class="${pctCls(v[1])}">${pctTxt(v[1])}</span> after`).join("; ") + `.</div>`).join("");
  return `<div class="post"><div><b>${escapeHtml(ev.ti)}</b> · ${when.toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })} (${soon})` +
    (ev.every ? ` <span class="chip">every ${ev.every}</span>` : "") + (ev.ok ? "" : ` <span class="chip">date not confirmed</span>`) +
    (ev.u ? ` · <a href="${escapeHtml(ev.u)}" target="_blank" rel="noopener">source</a>` : "") + `</div>` +
    (ev.note ? `<div class="muted small-text">${escapeHtml(ev.note)}</div>` : "") + past +
    (groups.length ? `<div class="small-text">` + groups.map((g) => `${GROUP_PL[g.g] || g.g}: <span class="${pctCls(g.e24)}">${pctTxt(g.e24)}</span> / ` +
      `<span class="${pctCls(g.e72)}">${pctTxt(g.e72)}</span> (24h / 72h after, ${g.level}) ➜ ${escapeHtml(g.action)}`).join("<br>") + `</div>` :
      (ev.k && ev.k !== "info" && !ev.groups ? `<div class="muted small-text">Forecast appears 14 days before.</div>` : "")) + `</div>`;
}

async function bootImpact() {
  try {
    const r = await fetch("data/impact.json", { cache: "no-cache" });
    if (!r.ok) return;
    IMPACT = await r.json();
  } catch { return; }
  if (IMPACT.upcoming && IMPACT.upcoming.length) {
    document.getElementById("upcoming").hidden = false;
    document.getElementById("u-list").innerHTML = IMPACT.upcoming.map(upcomingHtml).join("");
  }
  if (!IMPACT.recent.length) return;
  document.getElementById("impact").hidden = false;
  document.getElementById("i-sub").textContent =
    `How each news article should move watchlist prices, from how similar news moved them since ` +
    `${new Date(IMPACT.history_from * 1000).toLocaleDateString()}, plus the normal weekly pattern. ` +
    `Backtest rows leave their own news out, so they show how the method would have done.`;
  document.getElementById("i-track").textContent = trackText(IMPACT.track);
  document.getElementById("i-list").innerHTML = IMPACT.recent.map(impactHtml).join("");
  document.getElementById("i-types").innerHTML = `<table class="impact"><thead><tr><th>Kind of news</th><th>Times seen</th>` +
    IMPACT.groups.map((g) => `<th>${GROUP_PL[g] || g} 24h (anchor)</th>`).join("") + `</tr></thead><tbody>` +
    IMPACT.types.map((t) => `<tr><td title="${escapeHtml(t.why)}">${escapeHtml(t.label)}</td><td>${t.n}</td>` +
      IMPACT.groups.map((g) => {
        const o = t.g[g]["24"];
        const avg = o.obs.length ? o.obs.reduce((a, b) => a + b, 0) / o.obs.length : null;
        return `<td><span class="${pctCls(avg)}">${o.obs.length ? pctTxt(avg) : "–"}</span> <span class="muted">(${pctTxt(o.prior)})</span></td>`;
      }).join("") + `</tr>`).join("") + `</tbody></table>
    <div class="muted">Measured: average move beyond the weekly pattern in the 24h after past news of that kind. In brackets: the anchor used until there is history, which is the size of a typical, large or very large 24h move for that group in our own price history.</div>`;
  document.getElementById("i-toggle").addEventListener("click", (e) => {
    const body = document.getElementById("i-body");
    body.hidden = !body.hidden;
    e.target.textContent = body.hidden ? "Show" : "Hide";
  });
}

// ---------- raid activity (Warcraft Logs) ----------
const DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const howLabel = (k) => { const h = k % 24; return `${DAYS[Math.floor(k / 24)]} ${(h % 12) || 12} ${h < 12 ? "AM" : "PM"}`; };
const hourLabel = (k) => howLabel(k).split(" ").slice(1).join(" ");

async function bootRaids() {
  let R;
  try {
    const r = await fetch("data/raids.json", { cache: "no-cache" });
    if (!r.ok) return;
    R = await r.json();
  } catch { return; }
  if (!R.daily || !R.daily.length) return;
  document.getElementById("raids").hidden = false;
  const age = (Date.now() / 1000 - R.last_run) / 3600;
  document.getElementById("wl-sub").textContent =
    `Public WoW Forever raid logs on Warcraft Logs (${Object.values(R.zones).join(", ")}). Every log is a raid group that just used flasks and potions, ` +
    `so this shows when consumable demand peaks. Times are US Eastern.` + (R.backfilling ? " Still loading history." : "") +
    (age > 6 ? ` Last update ${Math.round(age)}h ago.` : "");
  const yest = R.daily.filter((d) => d[0] < new Date().toLocaleDateString("en-CA", { timeZone: "America/New_York" }));
  const y = yest[yest.length - 1];
  document.getElementById("wl-stats").innerHTML = (y ? `Yesterday <b>${y[1].toLocaleString()}</b> raid logs from ${y[2].toLocaleString()} guilds` : "") +
    (R.base ? ` · 14-day average ${R.base.toLocaleString()}` : "") +
    (R.trend !== null ? ` · last 7 days <span class="${pctCls(R.trend)}">${pctTxt(R.trend)}</span> vs the week before` : "") +
    (R.surge ? ` · last 24h ${R.surge.n.toLocaleString()} (<span class="${pctCls((R.surge.ratio - 1) * 100)}">${R.surge.ratio.toFixed(2)}x</span> the same time ${R.surge.weeks > 1 ? "the last 2 weeks" : "last week"})` : "") +
    (R.peaks.length ? `<br>Raid peaks: ${R.peaks.slice(0, 3).map((k) => `${howLabel(k)} (${Math.round(R.how[k])}/h)`).join(", ")}` : "");
  const max = Math.max(...R.daily.map((d) => d[1]), 1);
  const lastDay = R.daily[R.daily.length - 1][0];
  document.getElementById("wl-daily").innerHTML = R.daily.map((d) =>
    `<div class="${d === R.daily[R.daily.length - 1] && !yest.includes(d) ? "today" : ""}" style="height:${(100 * d[1] / max).toFixed(1)}%" ` +
    `title="${escapeHtml(d[0])}: ${d[1]} logs, ${d[2]} guilds, ${d[3]} raid hours&#10;${escapeHtml(Object.entries(d[4]).map(([z, n]) => `${z} ${n}`).join(", "))}${d[0] === lastDay && !yest.includes(d) ? " (today so far)" : ""}"></div>`).join("");
  // Hour-of-week heatmap: raid logs per hour, with the flask price (vs 7-day median) on hover.
  const hm = Math.max(...R.how.filter((v) => v !== null), 1);
  const fl = (R.groups.Flask || {}).prof || [];
  let h = `<table class="heat"><tr><th class="d"></th>` + Array.from({ length: 24 }, (_, i) => `<th>${i % 3 === 0 ? hourLabel(i).replace(" ", "") : ""}</th>`).join("") + `</tr>`;
  for (let d = 0; d < 7; d++) {
    h += `<tr><th class="d">${DAYS[d]}</th>`;
    for (let i = 0; i < 24; i++) {
      const k = d * 24 + i, v = R.how[k];
      const a = v === null ? 0 : 0.08 + 0.92 * v / hm;
      h += `<td style="background:rgba(217,164,65,${a.toFixed(2)})" title="${howLabel(k)}: ${v === null ? "no data" : v.toFixed(1) + " raid logs/h"}` +
        `${fl[k] !== null && fl[k] !== undefined ? `, flasks ${pctTxt(fl[k])} vs 7-day median` : ""}"></td>`;
    }
    h += `</tr>`;
  }
  document.getElementById("wl-heat").innerHTML = h + `</table><div class="muted small-text">When raids start, last 28 days (darker = more). Hover for flask prices at that hour.</div>`;
  document.getElementById("wl-groups").innerHTML = `<table class="impact"><thead><tr><th>Group</th><th>Cheapest 3h (buy)</th><th>Priciest 3h (sell)</th>` +
    `<th>6h before vs after raids</th><th>Best lag</th><th>Daily model</th></tr></thead><tbody>` +
    Object.entries(R.groups).map(([g, x]) => {
      const dm = x.daily || {};
      if (x.buy === undefined || x.buy === null) return `<tr><td>${GROUP_PL[g] || g}</td><td colspan="5" class="muted">Not enough price history since raids began yet.</td></tr>`;
      return `<tr><td>${GROUP_PL[g] || g}</td>` +
        `<td>${howLabel(x.buy)}-${hourLabel((x.buy + 3) % 168)} <span class="${pctCls(x.buy_v)}">${pctTxt(x.buy_v)}</span></td>` +
        `<td>${howLabel(x.sell)}-${hourLabel((x.sell + 3) % 168)} <span class="${pctCls(x.sell_v)}">${pctTxt(x.sell_v)}</span></td>` +
        `<td><span class="${pctCls(x.pre)}">${x.pre > 0 ? "+" : ""}${x.pre.toFixed(1)}%</span></td>` +
        `<td title="Hours by which prices trail (+) or lead (-) raid counts, where they line up best">${x.lag === null ? "–" : `${x.lag > 0 ? "+" : ""}${x.lag}h (r ${x.r})`}</td>` +
        `<td title="Noon-to-noon price change against that evening's raid count, ${dm.n} days">${dm.n ? `r ${dm.r ?? "–"}, ${dm.n} days${dm.level ? ` (${dm.level})` : ""}` : "–"}</td></tr>`;
    }).join("") + `</tbody></table><div class="muted">Prices are each group's median against its own 7-day median, by hour of the week, over ${Math.round((Object.values(R.groups)[0] || {}).days || 0)} days. ` +
    `The daily model feeds the forecast below only once it is clear (r 0.3+ over 10+ days).</div>`;
  document.getElementById("wl-fc").innerHTML = R.forecast.length ? `<b>Next days</b><br>` + R.forecast.map((f) => {
    const day = new Date(f.day + "T12:00:00").toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
    const gs = Object.entries(f.g).map(([g, v]) => `${GROUP_PL[g] || g} <span class="${pctCls(v)}">${pctTxt(v)}</span>`).join(", ");
    return `${day}: about ${f.exp.toLocaleString()} raids (<span class="${pctCls(f.vs)}">${pctTxt(f.vs)}</span> vs average)` +
      (f.so_far !== undefined ? `, ${f.so_far.toLocaleString()} so far` : "") + (gs ? ` ➜ noon-to-noon ${gs}` : "");
  }).join("<br>") : "";
  document.getElementById("wl-toggle").addEventListener("click", (e) => {
    const body = document.getElementById("wl-body");
    body.hidden = !body.hidden;
    e.target.textContent = body.hidden ? "Show" : "Hide";
  });
}

// ---------- tabs ----------
const TABS = ["market", "flips", "signals", "houses", "trades"];
let activeTab = null;

function showTab(name) {
  if (!TABS.includes(name)) name = "market";
  if (name === activeTab) return;
  activeTab = name;
  for (const t of TABS) document.getElementById(`tab-${t}`).hidden = t !== name;
  document.querySelectorAll(".tabs a").forEach((a) => {
    const on = a.dataset.tab === name;
    a.classList.toggle("on", on);
    a.setAttribute("aria-selected", on ? "true" : "false");
  });
  // Keep the tab bar where it was instead of leaving the new tab scrolled to the old one's depth.
  const nav = document.querySelector(".tabs");
  if (window.scrollY > nav.offsetTop) window.scrollTo(0, nav.offsetTop);
  if (window.$WowheadPower) window.$WowheadPower.refreshLinks();
}

// #item=<id> opens an item on Market; #market, #flips, #signals, #houses, #trades pick a tab.
function route() {
  const m = location.hash.match(/item=(\d+)/);
  if (m) { openItem(+m[1]); return; }
  showTab(location.hash.slice(1));
}

// ---------- paper portfolio (top of the flips tab) ----------
const gold0 = (c) => `${c < 0 ? "-" : ""}${gold(Math.abs(Math.round(c)))}`;
const gain = (c) => `<span class="${c > 0 ? "pos" : c < 0 ? "neg" : "muted"}">${c > 0 ? "+" : ""}${gold0(c)}</span>`;
const pfWhen = (iso) => {
  const h = +iso.slice(11, 13);
  return `${dayName(iso.slice(0, 10), { weekday: "short" })} ${etHour(h)}`;
};
const pfWindow = (iso, win) => `${pfWhen(iso)} to ${etHour((+iso.slice(11, 13) + win) % 24)}`;

function pfTable(title, heads, rows) {
  if (!rows.length) return "";
  return `<h3>${title}</h3><div class="table-wrap"><table class="pf"><thead><tr>` +
    heads.map(([h, n]) => `<th${n ? ` class="num"` : ""}>${h}</th>`).join("") + `</tr></thead><tbody>` +
    rows.map(([id, ...cells]) => `<tr data-id="${id}">` +
      cells.map((c, i) => `<td${heads[i][1] ? ` class="num"` : ""}>${c}</td>`).join("") + `</tr>`).join("") + `</tbody></table></div>`;
}

function pfChart(P) {
  const v = P.values;
  if (v.length < 6) return "";
  const W = 900, H = 120, t0 = v[0][0], t1 = v[v.length - 1][0];
  const all = v.map((r) => r[1]).concat(P.start_copper), lo = Math.min(...all), hi = Math.max(...all), pad = (hi - lo) * 0.08 || 1;
  const x = (t) => ((t - t0) / (t1 - t0)) * W, y = (c) => H - ((c - lo + pad) / (hi - lo + 2 * pad)) * H;
  const color = v[v.length - 1][1] >= P.start_copper ? "var(--up)" : "var(--down)";
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Portfolio value over time">` +
    `<line x1="0" x2="${W}" y1="${y(P.start_copper)}" y2="${y(P.start_copper)}" stroke="var(--muted)" stroke-dasharray="4 4" vector-effect="non-scaling-stroke"/>` +
    `<polyline fill="none" stroke="${color}" stroke-width="2" vector-effect="non-scaling-stroke" points="${v.map((r) => `${x(r[0]).toFixed(1)},${y(r[1]).toFixed(1)}`).join(" ")}"/></svg>` +
    `<div class="chart-caption muted">Value since the start, from ${gold(lo)} to ${gold(hi)}. Dashed line: the ${gold(P.start_copper)} it started with.</div>`;
}

async function bootPortfolio() {
  let P;
  try {
    const r = await fetch("data/portfolio.json", { cache: "no-cache" });
    if (!r.ok) return;
    P = await r.json();
  } catch { return; }
  const el = (id) => document.getElementById(id), name = (p) => escapeHtml(p.n || `Item ${p.item}`);
  const start = dayName(P.start, { weekday: "long", month: "long", day: "numeric" });
  el("pf-title").textContent = `${Math.round(P.start_copper / 1e4)} gold portfolio`;
  el("pf-sub").textContent = P.started
    ? `Simulated trades since ${start}. It can only spend its own gold.`
    : `Simulated, starts ${start}. The buys below are a preview; most are set at ${etHour((FLIPS && FLIPS.report_hour) || 9)} that day.`;
  const diff = P.value - P.start_copper, last24 = P.values.length ? P.values[P.values.length - 1][0] - 86400 : 0;
  const before = P.values.filter((v) => v[0] <= last24).pop();
  const stats = [["Value now", gold(P.value)], ["Gold to spend", gold(P.cash)]];
  if (P.started) {
    stats.push(["Gained or lost", `${gain(diff)} <span class="muted small-text">${signed(diff / P.start_copper)}</span>`]);
    if (before) stats.push(["Last 24 hours", gain(P.values[P.values.length - 1][1] - before[1])]);
    if (P.closed.length) stats.push(["Finished flips in profit", `${P.won} of ${P.closed.length}`]);
  }
  el("pf-stats").innerHTML = stats.map(([l, v]) => `<div class="stat"><div class="v">${v}</div><div class="l">${l}</div></div>`).join("");
  el("pf-chart").innerHTML = pfChart(P);

  const holding = pfTable("Holding now", [["Item"], ["Qty", 1], ["Paid", 1], ["Worth", 1], ["So far", 1], ["Sell each at", 1], ["Sell window"]],
    P.holdings.map((p) => {
      const paid = p.left * p.cost / p.bought;
      return [p.item, name(p), num(p.left), gold0(paid), gold0(p.value), gain(p.value - paid), gold(p.sell_at),
        `${pfWindow(p.sell, P.win)} <span class="muted">then ${gold(p.even)}+, any price from ${pfWhen(p.sell_by)}</span>`];
    }));
  const buys = pfTable(P.started ? "Next buys" : "Planned first buys",
    [["Item"], ["Buy window"], ["Each, at most", 1], ["Up to", 1], ["Cost", 1], ["Sell window"], ["Sell at", 1], ["Expect", 1]],
    P.buys.map((p) => [p.item, name(p), pfWindow(p.buy, P.win), gold(p.buy_at), num(p.qty), gold0(p.qty * p.buy_at),
      pfWindow(p.sell, P.win), gold(p.sell_at), signed(p.pred)]));
  const closed = pfTable("Finished flips", [["Item"], ["Bought"], ["Qty", 1], ["Paid", 1], ["Got", 1], ["Result", 1]],
    P.closed.slice(0, 60).map((p) => [p.item, name(p), dayName(p.buy.slice(0, 10), { month: "short", day: "numeric" }), num(p.bought),
      gold0(p.cost), gold0(p.got), `${gain(p.got - p.cost)} <span class="muted">${signed(p.got / p.cost - 1)}</span>`]));
  el("pf-body").innerHTML = holding + buys + closed ||
    `<div class="muted">Nothing held and nothing planned right now. The next picks come after ${etHour((FLIPS && FLIPS.report_hour) || 9)}.</div>`;
  el("pf-body").addEventListener("click", (e) => {
    const tr = e.target.closest("tr[data-id]");
    if (tr) location.hash = `item=${tr.dataset.id}`;
  });
  el("pf-foot").textContent = `All times Eastern; no trades between ${etHour(P.quiet[0])} and ${etHour(P.quiet[1])}. Buys happen in time order while there is gold left, so not every one goes through. ` +
    `No more than ${Math.round(P.cap * 100)}% goes into one item. Worth and results are after the 5% auction house cut.`;
  el("portfolio").hidden = false;
}

// ---------- flips today tab ----------
let FLIPS = null, calDay = null, calGroup = "";
const CAL_GROUPS = [["", "All"], ["Flask", "Flasks"], ["Elixir", "Elixirs"], ["Potion", "Potions"], ["Herb", "Herbs"], ["Darkmoon card", "Darkmoon cards"], ["other", "Other"]];
const calGroupOf = (p) => (CAL_GROUPS.some(([k]) => k && k === p.g) ? p.g : "other");

// Plan times are Eastern wall-clock time, whatever time zone the browser is in.
function etNow() {
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", {
    timeZone: "America/New_York", hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  }).formatToParts(new Date()).map((x) => [x.type, x.value]));
  return { day: `${p.year}-${p.month}-${p.day}`, h: +p.hour + p.minute / 60, label: `${+p.hour % 12 || 12}:${p.minute} ${p.hour < 12 ? "AM" : "PM"}` };
}
const dayNum = (d) => Date.parse(`${d}T00:00:00Z`) / 86400e3;
const addDays = (d, n) => new Date((dayNum(d) + n) * 86400e3).toISOString().slice(0, 10);
const dayName = (d, opts) => new Date(`${d}T00:00:00Z`).toLocaleDateString("en-US", { timeZone: "UTC", ...opts });
const etHour = (h) => `${h % 12 || 12} ${h % 24 < 12 ? "AM" : "PM"}`;
const signed = (x) => `${x > 0 ? "+" : ""}${Math.round(x * 100)}%`;

// Hours from midnight of `day` to an Eastern time stamp (negative = the day before).
const calHour = (iso, day) => (dayNum(iso.slice(0, 10)) - dayNum(day)) * 24 + +iso.slice(11, 13);

function calBlocks(day) {
  // One block per side and start hour, holding every item with that window; clipped to the day.
  const by = new Map();
  for (const p of FLIPS.picks) {
    if (calGroup && calGroupOf(p) !== calGroup) continue;
    for (const side of ["buy", "sell"]) {
      const start = calHour(p[side], day), end = start + FLIPS.win;
      if (end <= 0 || start >= 24) continue;
      const key = `${side}${start}`;
      if (!by.has(key)) by.set(key, { side, start, end, from: Math.max(0, start), to: Math.min(24, end), picks: [] });
      by.get(key).picks.push(p);
    }
  }
  const blocks = [...by.values()].sort((a, b) => a.start - b.start || a.side.localeCompare(b.side));
  // Windows are two hours long, so at most two blocks of a side overlap: two lanes are enough.
  for (const side of ["buy", "sell"]) {
    const mine = blocks.filter((b) => b.side === side);
    const free = [0, 0];
    for (const b of mine) {
      b.lane = free[0] <= b.from ? 0 : 1;
      free[b.lane] = b.to;
      b.wide = !mine.some((o) => o !== b && o.from < b.to && b.from < o.to);
    }
  }
  return blocks;
}

function calItem(p, side, day, state) {
  const row = INDEX.items.find((r) => r.id === p.id);
  const name = escapeHtml((row && row.n) || p.n || `Item ${p.id}`);
  const from = p.day < day ? ` <span class="muted">(${dayName(p.day, { weekday: "short" })} pick)</span>` : "";
  let price, note = "";
  if (side === "buy") {
    price = `≤ ${gold(p.buy_at)}`;
    if (p.reached != null) {
      note = p.reached ? `<span class="pos">✓ reached, avg ${gold(p.real_buy)}</span>` : `<span class="muted">not reached, avg ${gold(p.real_buy)}</span>`;
    } else if (state !== "past" && row && row.price) {
      note = row.price <= p.buy_at ? `<span class="pos">now ${gold(row.price)}, at buy price</span>` : `<span class="muted">now ${gold(row.price)}</span>`;
    }
  } else {
    price = `~ ${gold(p.sell_at)}`;
    if (p.reached === false) note = `<span class="muted">skipped, buy price not reached</span>`;
    else if (p.actual != null) note = `<span class="${p.actual > 0 ? "pos" : "neg"}">went for avg ${gold(p.real_sell)}, ${signed(p.actual)}</span>`;
    else note = `<span class="muted">expect ${signed(p.pred)}</span>` + (state === "now" && row && row.price ? ` <span class="muted">· now ${gold(row.price)}</span>` : "");
  }
  return `<a class="cal-item${p.reached === false ? " off" : ""}" href="#item=${p.id}"><span class="cal-name">${name}${from}</span>` +
    `<b class="cal-price">${price}</b><span class="cal-note">${note}</span></a>`;
}

function renderFlips() {
  const now = etNow();
  if (!calDay) calDay = now.day;
  const isToday = calDay === now.day;
  const first = FLIPS.picks.length ? FLIPS.picks.reduce((m, p) => (p.day < m ? p.day : m), now.day) : now.day;
  document.getElementById("c-prev").disabled = calDay <= first;
  document.getElementById("c-next").disabled = calDay > now.day;
  document.getElementById("c-today").disabled = isToday;
  document.getElementById("c-title").textContent =
    `${isToday ? "Flips today, " : "Flips, "}${dayName(calDay, { weekday: "long", month: "long", day: "numeric" })}`;
  document.querySelectorAll("#c-groups button").forEach((b) => b.classList.toggle("on", b.dataset.g === calGroup));

  const blocks = calBlocks(calDay);
  const stateOf = (b) => (calDay < now.day ? "past" : calDay > now.day ? "next" : now.h >= b.end ? "past" : now.h >= b.start ? "now" : "next");
  const count = (side) => blocks.filter((b) => b.side === side && (!isToday || stateOf(b) !== "past"))
    .reduce((n, b) => n + b.picks.filter((p) => !isToday || p.reached !== false).length, 0);
  const planned = FLIPS.picks.some((p) => p.day === calDay);
  const sub = [`${count("buy")} ${isToday ? "left " : ""}to buy, ${count("sell")} ${isToday ? "left " : ""}to sell`];
  if (isToday) {
    const open = blocks.filter((b) => stateOf(b) === "now"), next = blocks.find((b) => stateOf(b) === "next");
    if (open.length) sub.push(`open now: ${open.map((b) => `${b.side} until ${etHour(b.end)}`).join(", ")}`);
    if (next) sub.push(`next: ${next.side} at ${etHour(next.start)}`);
  }
  if (FLIPS.preview === calDay) sub.push(`preview, final prices come after ${etHour(FLIPS.report_hour)}`);
  else if (!planned && calDay >= now.day) sub.push(`only overnight flips so far, this day's picks come after ${etHour(FLIPS.report_hour)}`);
  document.getElementById("c-sub").textContent = sub.join(" · ");

  const grid = document.getElementById("c-grid");
  if (!blocks.length) {
    grid.innerHTML = `<div class="cal-empty muted">No flips ${calGroup ? "of this type " : ""}on this day.</div>`;
    return;
  }
  const h0 = Math.min(8, ...blocks.map((b) => b.from), isToday ? Math.floor(now.h) : 8);
  const at = (h) => h - h0 + 2; // grid row of an hour (row 1 is the header)
  const parts = [`<div class="cal-col buy" style="grid-area:1/2/2/4">Buy</div><div class="cal-col sell" style="grid-area:1/4/2/6">Sell</div>`];
  for (let h = h0; h < 24; h++) parts.push(`<div class="cal-hour" style="grid-area:${at(h)}/1/${at(h) + 1}/6"><span>${etHour(h)}</span></div>`);
  let lined = !isToday;
  const line = () => {
    lined = true;
    const h = Math.floor(now.h);
    parts.push(`<div class="cal-now" style="grid-area:${at(h)}/1/${at(h) + 1}/6;--f:${((now.h - h) * 100).toFixed(0)}%"><span>${now.label}</span></div>`);
  };
  for (const b of blocks) {
    if (!lined && b.start > now.h) line();
    const col = (b.side === "buy" ? 2 : 4) + (b.wide ? 0 : b.lane), st = stateOf(b);
    parts.push(`<div class="cal-block ${b.side} ${st}" style="grid-area:${at(b.from)}/${col}/${at(b.to)}/${col + (b.wide ? 2 : 1)}">` +
      `<div class="cal-when"><b>${b.side === "buy" ? "Buy" : "Sell"}</b> ${etHour((b.start + 24) % 24)} to ${etHour(b.end % 24)}${st === "now" ? ` <span class="badge">now</span>` : ""}</div>` +
      b.picks.map((p) => calItem(p, b.side, calDay, st)).join("") + `</div>`);
  }
  if (!lined) line();
  grid.innerHTML = parts.join("");
}

async function bootFlips() {
  try {
    const r = await fetch("data/flips.json", { cache: "no-cache" });
    if (!r.ok) throw new Error(r.status);
    FLIPS = await r.json();
  } catch {
    document.getElementById("c-sub").textContent = "The flip plan appears after the next collector run.";
    document.querySelector(".cal-nav").hidden = true;
    return;
  }
  const have = new Set(FLIPS.picks.map(calGroupOf));
  document.getElementById("c-groups").innerHTML = CAL_GROUPS.filter(([k]) => !k || have.has(k))
    .map(([k, l]) => `<button data-g="${k}">${l}</button>`).join("");
  document.getElementById("c-groups").addEventListener("click", (e) => {
    if (e.target.dataset.g != null) { calGroup = e.target.dataset.g; renderFlips(); }
  });
  const go = (d) => { calDay = d; renderFlips(); };
  document.getElementById("c-prev").addEventListener("click", () => go(addDays(calDay, -1)));
  document.getElementById("c-next").addEventListener("click", () => go(addDays(calDay, 1)));
  document.getElementById("c-today").addEventListener("click", () => go(etNow().day));
  const t = FLIPS.track;
  if (t.n) {
    document.getElementById("c-track").textContent =
      `Track record, last ${t.days} days: ${t.won} of ${t.n} flips that reached the buy price made money, average ${signed(t.avg)}.`;
  }
  renderFlips();
  // Keep the "now" line and open windows current; follow midnight if the page stays open on today.
  let seen = etNow().day;
  setInterval(() => {
    const d = etNow().day;
    if (d !== seen && calDay === seen) calDay = d;
    seen = d;
    renderFlips();
  }, 60e3);
}

// ---------- other houses tab ----------
let hSort = "vs", hAsc = true;

function renderHouses() {
  const onlyLead = document.getElementById("h-lead").checked;
  const key = (r) => (hSort === "n" ? (r.n || "") : hSort === "price" ? r.price : r.xah[hSort]);
  const rows = INDEX.items.filter((r) => r.xah && (!onlyLead || r.xah.lead != null)).sort((a, b) => {
    const x = key(a), y = key(b);
    if (x == null) return 1;
    if (y == null) return -1;
    const c = typeof x === "string" ? x.localeCompare(y) : x - y;
    return hAsc ? c : -c;
  });
  const vsTxt = (v) => (v == null ? "–" : `${v > 1 ? "+" : ""}${Math.round((v - 1) * 100)}%`);
  document.querySelector("#h-tbl tbody").innerHTML = rows.length ? rows.map((r) => {
    const x = r.xah;
    return `<tr data-id="${r.id}"><td>${itemLink(r)}</td><td class="num">${gold(r.price)}</td>` +
      `<td class="num ${x.vs > 1.05 ? "neg" : x.vs < 0.95 ? "pos" : ""}">${vsTxt(x.vs)}</td>` +
      `<td class="num">${gold(x.cheap_floor)}</td><td class="muted">${escapeHtml(x.cheap || "")}</td>` +
      `<td class="num">${pctTxt(x.o6)}</td><td class="num">${pctTxt(x.m6)}</td>` +
      `<td>${x.lead != null ? `<span class="chip ${x.lead > 0 ? "up" : "down"}">others moved first</span>` : ""}</td></tr>`;
  }).join("") : `<tr><td colspan="8" class="muted">${onlyLead ? "No item has the \"others moved first\" signal right now." : "No other-house prices yet."}</td></tr>`;
  document.querySelectorAll("#h-tbl th").forEach((th) => {
    th.classList.toggle("sorted", th.dataset.k === hSort);
    th.classList.toggle("asc", th.dataset.k === hSort && hAsc);
  });
  if (window.$WowheadPower) window.$WowheadPower.refreshLinks();
}

function bootHouses() {
  const xs = INDEX.items.filter((r) => r.xah);
  const leads = xs.filter((r) => r.xah.lead != null).length;
  const x = EXTRAS && EXTRAS.xah;
  const nh = x && x.houses ? Object.keys(x.houses).length : 0;
  document.getElementById("h-sub").textContent = xs.length
    ? `${xs.length} watchlist items compared with ${nh || "the other"} Forever auction houses. Green: ours is cheaper, red: dearer.`
    : "Other-house prices appear after the next collector run.";
  document.getElementById("h-track").textContent = x && x.n
    ? `When other houses moved ${x.lead_min}%+ in 6h and ours lagged, ours followed within 24h ${x.hits} of ${x.n} times (last 30 days).`
    : "";
  const badge = document.querySelector('.tabs a[data-tab="houses"]');
  if (leads) badge.insertAdjacentHTML("beforeend", ` <span class="badge" title="Items where other houses moved first">${leads}</span>`);
  document.getElementById("h-lead").addEventListener("input", renderHouses);
  document.querySelectorAll("#h-tbl th").forEach((th) => th.addEventListener("click", () => {
    if (hSort === th.dataset.k) hAsc = !hAsc;
    else { hSort = th.dataset.k; hAsc = th.dataset.k === "n" || th.dataset.k === "cheap" || th.dataset.k === "vs"; }
    renderHouses();
  }));
  rowClicks("h-tbl");
  renderHouses();
}

// ---------- my trades tab ----------
function bootTrades() {
  const a = EXTRAS && EXTRAS.addon;
  const sub = document.getElementById("a-sub");
  if (!a || !a.realm) {
    sub.textContent = "No Auctionator upload yet. Use the upload button to send your Auctionator file.";
    document.querySelector("#a-tbl tbody").innerHTML = `<tr><td colspan="7" class="muted">Your posts show here after your first upload.</td></tr>`;
    return;
  }
  sub.textContent = `Realm ${a.realm}` + (a.imported ? ` · last upload imported ${localTime(a.imported)} (${ago(a.imported)})` : "");
  const byId = new Map(INDEX.items.map((r) => [r.id, r]));
  const recent = a.recent || [];
  const dayAgo = Date.now() / 1000 - 86400;
  const last24 = recent.filter((p) => p[1] >= dayAgo);
  const stat = (l, v) => `<div class="stat"><div class="v">${v}</div><div class="l">${l}</div></div>`;
  document.getElementById("a-stats").innerHTML = [
    stat("Items in your scans", num(a.items)),
    stat("Posts recorded", num(a.posts)),
    stat("Posts in the last 24h", recent.length >= 100 && last24.length === recent.length ? "100+" : num(last24.length)),
    stat("Value posted, last 24h", gold(last24.reduce((s, p) => s + p[2] * p[3], 0))),
  ].join("");
  document.querySelector("#a-tbl tbody").innerHTML = recent.length ? recent.map(([id, t, p, q]) => {
    const r = byId.get(id) || { id, n: null };
    const vs = r.price ? (p / r.price - 1) * 100 : null;
    return `<tr data-id="${id}"><td class="muted">${new Date(t * 1000).toLocaleString(undefined, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" })}</td>` +
      `<td>${itemLink(r)}</td><td class="num">${num(q)}</td><td class="num">${gold(p)}</td><td class="num">${gold(r.price)}</td>` +
      `<td class="num ${vs == null ? "" : vs > 0.5 ? "neg" : vs < -0.5 ? "pos" : ""}">${vs == null ? "–" : pctTxt(Math.round(vs))}</td><td class="num">${gold(r.med7)}</td></tr>`;
  }).join("") : `<tr><td colspan="7" class="muted">No posts in your uploads yet.</td></tr>`;
  rowClicks("a-tbl");
}

function rowClicks(tableId) {
  document.querySelector(`#${tableId} tbody`).addEventListener("click", (e) => {
    if (e.target.closest("a")) return;
    const tr = e.target.closest("tr[data-id]");
    if (tr) location.hash = `item=${tr.dataset.id}`;
  });
}

// ---------- boot ----------
async function boot() {
  INDEX = await fetch("data/index.json", { cache: "no-cache" }).then((r) => r.json());
  document.getElementById("sub").textContent =
    `${INDEX.label} · ${INDEX.items.filter((r) => r.price).length.toLocaleString()} items listed · history since ${localTime(INDEX.first)}`;
  const fresh = document.getElementById("fresh");
  fresh.textContent = `Snapshot ${localTime(INDEX.latest)} (${ago(INDEX.latest)})`;
  fresh.classList.toggle("stale", Date.now() - Date.parse(INDEX.latest) > 3 * 3600e3);

  const banner = document.getElementById("banner");
  if (INDEX.snapshots7 < 24) {
    banner.hidden = false;
    banner.textContent = `Still collecting: ${INDEX.snapshots7} hourly snapshot${INDEX.snapshots7 === 1 ? "" : "s"} so far. ` +
      `Flip scores need 24 (about a day); best buy and sell times need 3 days.` +
      (INDEX.watch_count ? " Watchlist items already include about 14 days of history pulled from the API." : "");
    if (!INDEX.watch_count) sortKey = INDEX.snapshots7 > 1 ? "sold" : "qty";
  }

  document.getElementById("intervals").innerHTML =
    INTERVALS.map(([l, s]) => `<button data-s="${s}">${l}</button>`).join("");
  document.getElementById("intervals").addEventListener("click", (e) => {
    const s = e.target.dataset.s;
    if (s) { interval = +s; drawChart(); }
  });
  document.querySelectorAll("#tbl th").forEach((th) => th.addEventListener("click", () => {
    if (sortKey === th.dataset.k) sortAsc = !sortAsc;
    else { sortKey = th.dataset.k; sortAsc = th.dataset.k === "n"; }
    renderTable();
  }));
  document.querySelector("#tbl tbody").addEventListener("click", (e) => {
    if (e.target.closest("a")) return;
    const tr = e.target.closest("tr");
    if (tr) openItem(+tr.dataset.id);
  });
  setupCategories();
  ["q", "minSold", "minDisc", "onlyListed", "hideGrey", "subcat"].forEach((id) =>
    document.getElementById(id).addEventListener("input", () => { limit = 300; renderTable(); }));
  document.getElementById("cat").addEventListener("input", () => { limit = 300; fillSub(); renderTable(); });
  document.getElementById("more").addEventListener("click", () => { limit += 500; renderTable(); });
  document.getElementById("d-close").addEventListener("click", () => {
    document.getElementById("detail").hidden = true;
    current = null;
    history.replaceState(null, "", "#market");
  });
  renderTable();
  showTab(/item=/.test(location.hash) ? "market" : location.hash.slice(1));
  await Promise.all([bootFlips().then(bootPortfolio), bootReddit(), bootNews(), bootImpact(), bootTwitch(), bootRaids(),
    fetch("data/extras.json", { cache: "no-cache" }).then((r) => (r.ok ? r.json() : null)).then((x) => { EXTRAS = x; }).catch(() => {})]);
  bootHouses();
  bootTrades();
  if (/item=/.test(location.hash)) route();
  // Tab links set #market, #signals, ...; item links inside panels use #item=<id>.
  window.addEventListener("hashchange", route);
}

boot().catch((e) => {
  document.getElementById("sub").textContent = `Couldn't load data: ${e.message}`;
});

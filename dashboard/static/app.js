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
let chart = null, qchart = null;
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
  chart.timeScale().subscribeVisibleLogicalRangeChange((r) => r && qchart.timeScale().setVisibleLogicalRange(r));
}

function drawChart() {
  if (!current) return;
  if (!chart) makeCharts();
  const { out, vol, qty } = candles(current.hist, interval);
  chart.candle.setData(out);
  chart.vol.setData(vol);
  qchart.line.setData(qty);
  chart.timeScale().fitContent();
  qchart.timeScale().fitContent();
  document.querySelectorAll("#intervals button").forEach((b) => b.classList.toggle("on", +b.dataset.s === interval));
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
    (INDEX.watch_count ? `<option value="${WATCH}">★ Watchlist: flasks, herbs, elixirs (${INDEX.watch_count})</option>` : "") +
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
    history.replaceState(null, "", location.pathname);
  });
  renderTable();
  const m = location.hash.match(/item=(\d+)/);
  if (m) openItem(+m[1]);
}

boot().catch((e) => {
  document.getElementById("sub").textContent = `Couldn't load data: ${e.message}`;
});

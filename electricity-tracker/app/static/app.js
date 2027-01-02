"use strict";

const state = {
  today: [],
  tomorrow: [],
  currentDay: "today",
  consumptionView: "hourly",
  chargingDays: 7,
  insightsDays: 30,
};

// Shorthand for document.getElementById. Added because the trips code was
// written with it — an idiom carried over from another add-on in this repo
// where it does exist — and calling an undefined function at the top level
// stopped the whole script, leaving every figure on the page as a dash.
function el(id) { return document.getElementById(id); }

function escapeHtml(str) {
  return String(str).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}

async function fetchJSON(path) {
  const res = await fetch(path);
  if (!res.ok) throw new Error(`${path}: HTTP ${res.status}`);
  return res.json();
}

function relTime(isoUtc) {
  if (!isoUtc) return null;
  const then = new Date(isoUtc).getTime();
  if (Number.isNaN(then)) return null;
  const diffSec = Math.max(0, Math.floor((Date.now() - then) / 1000));
  if (diffSec < 60) return "just now";
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} min ago`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} h ago`;
  return `${Math.floor(diffSec / 86400)} d ago`;
}

function hm(isoLocal) {
  return isoLocal.slice(11, 16);
}

function fmtKwh(value) {
  return value == null ? "–" : `${value.toFixed(value < 10 ? 2 : 1)}`;
}

function fmtKr(value) {
  return value == null ? "–" : value.toFixed(2);
}

// --- "Price now" card ---

function priceTier(value, rows) {
  if (!rows || !rows.length) return "normal";
  const values = rows.map((r) => r.total_dkk_kwh);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const range = max - min || 1;
  if (value <= min + range / 3) return "cheap";
  if (value >= max - range / 3) return "expensive";
  return "normal";
}

// --- when to plug in ----------------------------------------------------------
//
// The cheapest *hour* is already on the card above and is the wrong unit: a
// charge needs several consecutive hours, and the cheapest one is very often
// pressed against an expensive one. This is the cheapest run long enough to
// finish the charge, priced by its mean, against what starting now would cost.

function fmtClock(iso) {
  const at = new Date(iso);
  if (isNaN(at)) return "";
  const day = new Date();
  const sameDay = at.toDateString() === day.toDateString();
  const hhmm = `${String(at.getHours()).padStart(2, "0")}:`
    + `${String(at.getMinutes()).padStart(2, "0")}`;
  return sameDay ? hhmm : `${shortDay(at.toISOString().slice(0, 10))} ${hhmm}`;
}

async function loadChargeWindow() {
  const box = el("charge-window");
  let data;
  try {
    data = await fetchJSON("api/charge-window");
  } catch (err) { box.hidden = true; return; }

  const w = data.window;
  if (!w) {
    // Not enough published prices to hold one window. Says so rather than
    // showing nothing, because "no answer" and "no prices yet" look identical
    // on a blank card and only one of them is worth waiting out.
    box.hidden = false;
    el("charge-window-main").textContent = "Not enough prices yet to pick a window.";
    el("charge-window-note").textContent =
      "Tomorrow's prices are published around 13:00.";
    return;
  }

  box.hidden = false;
  const hours = w.hours % 1 === 0 ? `${w.hours}h` : `${Math.round(w.hours * 60)} min`;
  el("charge-window-main").textContent =
    `Cheapest ${hours}: ${fmtClock(w.start)}–${fmtClock(w.end)} `
    + `at ${w.average_dkk_kwh.toFixed(2)} kr/kWh`;

  const parts = [];
  if (w.saving_dkk_kwh != null && w.saving_dkk_kwh > 0.005) {
    // Per kWh and for a typical charge: the rate is the honest unit, and the
    // total is the one that decides whether it is worth waiting for.
    parts.push(`${w.saving_dkk_kwh.toFixed(2)} kr/kWh less than starting now`);
  } else if (w.saving_dkk_kwh != null) {
    parts.push("no cheaper than starting now");
  }
  if (data.minutes_source === "your usual charge") {
    parts.push(`sized from your usual ${Math.round(data.minutes)} min charge`);
  }
  el("charge-window-note").textContent = parts.join(" · ");
}

function renderNow(data) {
  const valueEl = document.getElementById("price-now-value");
  const updatedEl = document.getElementById("now-updated");
  const breakdownEl = document.getElementById("price-breakdown");
  const cheapestEl = document.getElementById("cheapest-today");
  const priciestEl = document.getElementById("priciest-today");

  const now = data.current_price;
  if (!now) {
    valueEl.textContent = "–";
    valueEl.className = "price-now-value";
    breakdownEl.textContent = "";
    updatedEl.textContent = "no data";
  } else {
    valueEl.textContent = now.total_dkk_kwh.toFixed(2);
    valueEl.className = `price-now-value price-${priceTier(now.total_dkk_kwh, data.today)}`;
    breakdownEl.innerHTML = [
      `Spot ${now.spot_dkk_kwh.toFixed(2)}`,
      ...(now.supplier_markup_dkk_kwh ? [`Markup ${now.supplier_markup_dkk_kwh.toFixed(2)}`] : []),
      `Grid ${now.grid_tariff_dkk_kwh.toFixed(2)} (${now.grid_tariff_band})`,
      `Transmission ${now.transmission_tariff_dkk_kwh.toFixed(2)}`,
      `Tax ${now.electricity_tax_dkk_kwh.toFixed(2)}`,
      `+${Math.round(now.vat_rate * 100)}% VAT`,
    ].map((s) => `<span>${escapeHtml(s)}</span>`).join("");
    updatedEl.textContent = hm(now.time_dk);
  }

  cheapestEl.textContent = data.cheapest_hour_today
    ? `${hm(data.cheapest_hour_today.time_dk)} · ${data.cheapest_hour_today.total_dkk_kwh.toFixed(2)} kr`
    : "–";
  priciestEl.textContent = data.priciest_hour_today
    ? `${hm(data.priciest_hour_today.time_dk)} · ${data.priciest_hour_today.total_dkk_kwh.toFixed(2)} kr`
    : "–";

  document.getElementById("price-area-pill").textContent = data.price_area || "–";
  renderPriceConfigWarning(data.price_config_warning);

  renderPowerNow(data.saveeye, now);
}

// Sits under the price breakdown, where the zeros it is complaining about are
// already visible — "Grid 0.00, Transmission 0.00" means nothing to someone who
// does not know those are meant to be filled in.
function renderPriceConfigWarning(warning) {
  renderPriceConfigWarningInto("price-config-warning", warning);
}

function renderPriceConfigWarningInto(hostId, warning) {
  const host = document.getElementById(hostId);
  if (!warning) {
    host.hidden = true;
    return;
  }
  host.hidden = false;
  host.innerHTML =
    `${escapeHtml(warning.detail)} Missing: ${warning.missing.map((m) => `<code>${escapeHtml(m)}</code>`).join(", ")}.`;
}

function renderPowerNow(saveeye, currentPrice) {
  const row = document.getElementById("power-now-row");
  const valueEl = document.getElementById("power-now-value");
  const rateEl = document.getElementById("power-now-rate");

  const watts = saveeye && saveeye.payload ? saveeye.payload.instant_power_w : null;
  if (watts == null) {
    row.hidden = true;
    return;
  }
  row.hidden = false;
  const kw = watts / 1000;
  valueEl.textContent = `${kw.toFixed(2)} kW now`;
  document.getElementById("power-now-dot").style.background = saveeye.connected ? "var(--success)" : "var(--text-muted)";
  if (currentPrice) {
    const rate = kw * currentPrice.total_dkk_kwh;
    rateEl.textContent = `≈ ${rate.toFixed(2)} kr/h at this rate`;
  } else {
    rateEl.textContent = "";
  }
}

// --- Shared chart primitives: a smooth line + soft gradient-wash area ---

// Catmull-Rom through every point, converted to cubic Bezier segments (the
// standard 1/6-tension form) — a natural curve with no manual tangent math
// at each call site.
// Fritsch-Carlson monotone cubic: a smooth curve that never overshoots the
// points it passes through. Catmull-Rom is prettier on gently varying data but
// swings past its endpoints on spiky series — and a charging chart is mostly
// zeroes with occasional 30 kWh nights, where that swing dips the curve below
// the axis and draws negative charging. Impossible quantities must not be
// drawable, so any series with a hard floor uses this instead.
function monotoneLinePath(points) {
  const n = points.length;
  if (n < 3) return smoothLinePath(points);

  const dx = [];
  const slope = [];
  for (let i = 0; i < n - 1; i++) {
    const h = points[i + 1][0] - points[i][0];
    dx.push(h);
    slope.push(h === 0 ? 0 : (points[i + 1][1] - points[i][1]) / h);
  }

  const m = new Array(n);
  m[0] = slope[0];
  m[n - 1] = slope[n - 2];
  for (let i = 1; i < n - 1; i++) {
    // A sign change means this point is a local extreme: a flat tangent there
    // is exactly what stops the curve continuing past it.
    m[i] = slope[i - 1] * slope[i] <= 0 ? 0 : (slope[i - 1] + slope[i]) / 2;
  }
  for (let i = 0; i < n - 1; i++) {
    if (slope[i] === 0) {
      m[i] = 0;
      m[i + 1] = 0;
      continue;
    }
    const a = m[i] / slope[i];
    const b = m[i + 1] / slope[i];
    const sum = a * a + b * b;
    if (sum > 9) {
      const t = 3 / Math.sqrt(sum);
      m[i] = t * a * slope[i];
      m[i + 1] = t * b * slope[i];
    }
  }

  let d = `M${points[0][0].toFixed(2)},${points[0][1].toFixed(2)}`;
  for (let i = 0; i < n - 1; i++) {
    const third = dx[i] / 3;
    d += ` C${(points[i][0] + third).toFixed(2)},${(points[i][1] + m[i] * third).toFixed(2)}` +
         ` ${(points[i + 1][0] - third).toFixed(2)},${(points[i + 1][1] - m[i + 1] * third).toFixed(2)}` +
         ` ${points[i + 1][0].toFixed(2)},${points[i + 1][1].toFixed(2)}`;
  }
  return d;
}

function smoothLinePath(points) {
  if (points.length === 1) {
    // A single point still needs a valid path (a bare "M" is legal SVG and
    // draws nothing) — the area path built on top of it degrades to a
    // harmless zero-width sliver rather than malformed "L" with no "M".
    return `M${points[0][0].toFixed(2)},${points[0][1].toFixed(2)}`;
  }
  if (points.length === 0) return "";
  if (points.length === 2) {
    return `M${points[0][0].toFixed(2)},${points[0][1].toFixed(2)} L${points[1][0].toFixed(2)},${points[1][1].toFixed(2)}`;
  }
  let d = `M${points[0][0].toFixed(2)},${points[0][1].toFixed(2)}`;
  for (let i = 0; i < points.length - 1; i++) {
    const p0 = points[i - 1] || points[i];
    const p1 = points[i];
    const p2 = points[i + 1];
    const p3 = points[i + 2] || p2;
    const c1x = p1[0] + (p2[0] - p0[0]) / 6;
    const c1y = p1[1] + (p2[1] - p0[1]) / 6;
    const c2x = p2[0] - (p3[0] - p1[0]) / 6;
    const c2y = p2[1] - (p3[1] - p1[1]) / 6;
    d += ` C${c1x.toFixed(2)},${c1y.toFixed(2)} ${c2x.toFixed(2)},${c2y.toFixed(2)} ${p2[0].toFixed(2)},${p2[1].toFixed(2)}`;
  }
  return d;
}

// --- The y axis ---
//
// Without one, a curve shows the shape and hides the scale: 0.30 kr/kWh and
// 3.00 kr/kWh draw the identical picture, and a consumption chart says nothing
// about whether the evening peak is half a kWh or five. Ticks land on round
// numbers rather than on the data's own extremes — a gridline at 2.00 is worth
// reading, one at 1.87 is just the highest point restated — and the topmost
// label carries the unit, so the axis says what it measures without spending a
// whole row on a caption.
function yAxisTicks(min, max, unit, expanded) {
  const wanted = expanded ? 5 : 3;
  const span = max - min;
  // 1, 2 or 5 times a power of ten: the intervals people read without doing
  // arithmetic. Anything else and a gridline needs working out. The thresholds
  // are the midpoints between those choices, so the step picked is the one
  // whose tick count comes closest to what was asked for.
  const rough = span / wanted;
  const magnitude = Math.pow(10, Math.floor(Math.log10(rough)));
  const normalised = rough / magnitude;
  // Never finer than 0.01: that is the last digit anything here is quoted in
  // (0.01 kr/kWh, 0.01 kWh), and a 0.005 step would have to label its own
  // gridlines with a rounded number they do not sit on.
  const step = Math.max(0.01,
    (normalised < 1.5 ? 1 : normalised < 3 ? 2 : normalised < 7 ? 5 : 10) * magnitude);
  const decimals = Math.max(0, Math.ceil(-Math.log10(step)));

  const ticks = [];
  const seen = new Set();
  // A thousandth of a step of slack at each end: a tick sitting exactly on min
  // or max is a real tick, and floating-point drift should not drop it.
  const slack = step / 1000;
  for (let v = Math.ceil((min - slack) / step) * step; v <= max + slack; v += step) {
    const label = v.toFixed(decimals);
    // A flat series rounds several ticks to the same text; one gridline for it.
    if (seen.has(label)) continue;
    seen.add(label);
    ticks.push({ value: v, label });
  }
  if (!ticks.length) ticks.push({ value: min, label: min.toFixed(decimals) });
  ticks[ticks.length - 1].label += ` ${unit}`;

  // 8px type runs about 4.6 user units to the character, and the gutter has to
  // hold the widest label, unit and all — measuring it here is what keeps the
  // axis from overlapping the curve.
  const widest = Math.max(...ticks.map((t) => t.label.length));
  return { ticks, gutter: Math.round(widest * 4.6) + 8 };
}

// One shared renderer for the price curve and both consumption views — same
// shape (a time series), same treatment (smooth line, soft area wash,
// per-point hover, sparse axis labels), differing only in baseline,
// tooltip text, and which optional markers apply.
//
// `opts.series` is one entry per line to draw, each with its own `valueOf`;
// a series that returns null for a row simply has no point there, so two
// series covering different stretches of the same x axis (measured hours vs
// live estimate) share one set of scales and axis labels. Series are drawn
// in order, so put the primary one first — extreme dots, the "now" marker
// and the hover targets all anchor to it.
// What each chart host last drew, keyed by element id. Recorded by the renderer
// itself rather than by each caller, so expanding a chart needs no cooperation
// from the code that drew it — and a chart added later gets it for free.
const chartRenders = new Map();

function renderSmoothChart(host, rows, opts) {
  const series = opts.series;
  const hasAnyValue = rows && rows.some((r) => series.some((s) => s.valueOf(r) != null));
  if (!hasAnyValue) {
    host.innerHTML = `<p class="empty-state">${opts.emptyText}</p>`;
    // Forget it, so the expander cannot open a chart that is no longer there.
    if (host.id) chartRenders.delete(host.id);
    return null;
  }
  if (host.id) chartRenders.set(host.id, { rows, opts });

  // Expanded renders pass their own box; the default is the in-card size.
  const W = opts.width || 600, H = opts.height || 160;
  // padRight is 8, not 3: a point on the last day sits at the right edge, and
  // at 3 the curve's shoulder and half its stroke fell outside the viewBox —
  // so a charge on the final day of the range was drawn as a line rising off
  // the chart with its peak cut away.
  const padTop = 14, padBottom = 20, padRight = 8;
  const values = [];
  rows.forEach((r) => series.forEach((s) => {
    const v = s.valueOf(r);
    if (v != null) values.push(v);
  }));
  const min = opts.baseline === "zero" ? 0 : Math.min(...values);
  const max = Math.max(...values, min + 0.01);
  const range = max - min;
  const baselineY = H - padBottom;
  const yFor = (v) => padTop + (1 - (v - min) / range) * (H - padTop - padBottom);

  // The gutter holds the value labels, so it has to be measured before
  // anything is placed horizontally.
  const yAxis = opts.yUnit ? yAxisTicks(min, max, opts.yUnit, Boolean(opts.expanded)) : null;
  const padLeft = yAxis ? yAxis.gutter : padRight;
  const innerW = W - padLeft - padRight;
  const stepX = rows.length > 1 ? innerW / (rows.length - 1) : 0;

  const pointAt = (s, r, i) => {
    const v = s.valueOf(r);
    if (v == null) return null;
    return [padLeft + i * stepX, yFor(v)];
  };
  const seriesPoints = series.map((s) => rows.map((r, i) => pointAt(s, r, i)));

  // Gridlines first: they belong behind the data, not across it.
  const grid = !yAxis ? "" : yAxis.ticks.map(({ value, label }) => {
    const y = yFor(value).toFixed(2);
    return (
      `<line class="chart-grid-line" x1="${padLeft}" y1="${y}" x2="${(W - padRight).toFixed(2)}" y2="${y}"/>` +
      `<text class="chart-axis-label chart-axis-value" x="${(padLeft - 5).toFixed(2)}" y="${y}"` +
      ` text-anchor="end" dominant-baseline="middle">${escapeHtml(label)}</text>`
    );
  }).join("");

  // Days a trip covers, shaded behind the line. A band rather than a pin,
  // because a trip is a stretch of days and one mark would say the driving
  // happened at a single moment. Built here with the gridlines: this is the
  // layer that goes behind the data, and putting it in `extras` (composed
  // after the lines) would paint it over the chart instead.
  let bands = "";
  if (opts.bandAt) {
    let run = null;
    const runs = [];
    rows.forEach((r, i) => {
      const label = opts.bandAt(r);
      if (label && run && run.label === label) { run.to = i; return; }
      if (run) runs.push(run);
      run = label ? { label, from: i, to: i } : null;
    });
    if (run) runs.push(run);
    // Half a step of overhang at each end, so a one-day trip is a visible
    // band rather than a zero-width line nobody can hit with a finger.
    const half = (stepX || 8) / 2;
    bands = runs.map((b) =>
      `<rect class="chart-trip-band" x="${(padLeft + b.from * stepX - half).toFixed(2)}"`
      + ` y="${padTop}" width="${((b.to - b.from) * stepX + half * 2).toFixed(2)}"`
      + ` height="${(baselineY - padTop).toFixed(2)}">`
      + `<title>${escapeHtml(b.label)}</title></rect>`).join("");
  }

  let defs = "";
  let areas = "";
  let lines = "";
  series.forEach((s, si) => {
    // A series can be interrupted (Saveeye was offline for an hour); each
    // uninterrupted run is its own path so the gap stays a gap instead of
    // being bridged by a straight line that implies data we don't have.
    const curve = opts.monotone ? monotoneLinePath : smoothLinePath;
    for (const run of contiguousRuns(seriesPoints[si])) {
      const linePath = curve(run);
      if (s.area) {
        const first = run[0], last = run[run.length - 1];
        areas +=
          `<path class="chart-area" fill="url(#${s.gradientId})" ` +
          `d="${linePath} L${last[0].toFixed(2)},${baselineY} L${first[0].toFixed(2)},${baselineY} Z"/>`;
      }
      // An inline style, NOT a stroke="" attribute. A presentation attribute
      // loses to any stylesheet rule, and .chart-line sets stroke — so the
      // attribute form is silently overridden and the line stays one colour.
      const stroke = s.stopClassOf
        ? ` style="stroke:url(#${s.gradientId}-stroke)"` : "";
      lines += `<path class="chart-line ${s.lineClass || ""}"${stroke} d="${linePath}"/>`;
    }
    // A gradient along the line, one stop per reading, so the curve carries a
    // second variable in its colour. userSpaceOnUse rather than the default
    // bounding-box units: a series broken into runs would otherwise map each
    // run's own extent to 0..1 and recolour every fragment from scratch.
    if (s.stopClassOf) {
      const stops = rows.map((r, i) => {
        const offset = rows.length > 1 ? (i / (rows.length - 1)) * 100 : 0;
        return `<stop offset="${offset.toFixed(2)}%" class="${s.stopClassOf(r, i)}"/>`;
      }).join("");
      defs +=
        `<linearGradient id="${s.gradientId}-stroke" gradientUnits="userSpaceOnUse" ` +
        `x1="${padLeft}" y1="0" x2="${padLeft + innerW}" y2="0">${stops}</linearGradient>`;
    }
    if (s.area) {
      defs +=
        `<linearGradient id="${s.gradientId}" x1="0" y1="0" x2="0" y2="1">` +
        `<stop offset="0%" class="chart-area-stop-top ${s.stopClass || ""}"/>` +
        `<stop offset="100%" class="chart-area-stop-bottom ${s.stopClass || ""}"/>` +
        `</linearGradient>`;
    }
  });

  const primary = seriesPoints[0];
  let extras = "";
  if (opts.nowIndex != null && opts.nowIndex >= 0 && primary[opts.nowIndex]) {
    const [nx, ny] = primary[opts.nowIndex];
    extras +=
      `<line class="chart-now-line" x1="${nx.toFixed(2)}" y1="${padTop}" x2="${nx.toFixed(2)}" y2="${baselineY}"/>` +
      `<circle class="chart-now-dot" cx="${nx.toFixed(2)}" cy="${ny.toFixed(2)}" r="3"/>`;
  }

  if (opts.extremeDots) {
    const valueOf = series[0].valueOf;
    let minIdx = -1, maxIdx = -1;
    rows.forEach((r, i) => {
      if (valueOf(r) == null) return;
      if (minIdx < 0 || valueOf(r) < valueOf(rows[minIdx])) minIdx = i;
      if (maxIdx < 0 || valueOf(r) > valueOf(rows[maxIdx])) maxIdx = i;
    });
    if (minIdx >= 0) {
      extras +=
        `<circle class="chart-dot chart-dot-cheap" cx="${primary[minIdx][0].toFixed(2)}" cy="${primary[minIdx][1].toFixed(2)}" r="2.6"/>` +
        `<circle class="chart-dot chart-dot-expensive" cx="${primary[maxIdx][0].toFixed(2)}" cy="${primary[maxIdx][1].toFixed(2)}" r="2.6"/>`;
    }
  }

  // One hover target per x position, on whichever series actually has a point
  // there — the tooltip text covers every series at once anyway.
  const hitTargets = rows.map((r, i) => {
    const p = seriesPoints.map((sp) => sp[i]).find(Boolean);
    if (!p) return "";
    // data-tip, not <title>: the browser draws its own tooltip from a <title>
    // after about a second, so keeping both means two tooltips, one of them
    // late and ugly. aria-label keeps the value available to a screen reader.
    const text = escapeHtml(opts.tooltipOf(r));
    return (
      `<circle class="chart-hit" cx="${p[0].toFixed(2)}" cy="${p[1].toFixed(2)}" r="7"` +
      ` data-tip="${text}" aria-label="${text}"></circle>`
    );
  }).join("");

  const labels = rows.map((r, i) => {
    const text = opts.axisLabelOf(r, i, Boolean(opts.expanded));
    return text ? `<text class="chart-axis-label" x="${(padLeft + i * stepX).toFixed(2)}" y="${H - 4}">${text}</text>` : "";
  }).join("");

  host.innerHTML = (
    `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="${escapeHtml(opts.ariaLabel)}">` +
    `<defs>${defs}</defs>` + grid + bands + areas + lines + extras + hitTargets + labels +
    `</svg>`
  );
  return { seriesPoints };
}

function contiguousRuns(points) {
  const runs = [];
  let run = [];
  for (const p of points) {
    if (p) {
      run.push(p);
    } else if (run.length) {
      runs.push(run);
      run = [];
    }
  }
  if (run.length) runs.push(run);
  return runs;
}

// --- Expanding a chart ---

// A chart in a card is about 160px tall on a phone, which is enough to see a
// shape and not enough to read a value off. Expanding re-renders the same data
// into a full-width box more than twice as tall, with denser axis labels — the
// hover tooltips are SVG <title>, so they come along unchanged.
const EXPANDED = { width: 600, height: 340 };

function expandChart(hostId, title) {
  const saved = chartRenders.get(hostId);
  const host = document.getElementById("chart-modal-host");
  document.getElementById("chart-modal-title").textContent = title;
  if (!saved) {
    host.innerHTML = '<p class="empty-state">Nothing to show yet.</p>';
  } else {
    renderSmoothChart(host, saved.rows, {
      ...saved.opts,
      ...EXPANDED,
      expanded: true,
      // Gradients are referenced by id and the small chart is still in the
      // document, so reusing its ids would point both at whichever the browser
      // found first. Same colours either way, but an id collision is a bug
      // waiting for the day the two stop matching.
      series: saved.opts.series.map((series) => (
        series.gradientId ? { ...series, gradientId: `${series.gradientId}-expanded` } : series
      )),
    });
  }
  openChartModal();
}

function openChartModal() {
  document.getElementById("chart-backdrop").classList.add("open");
}

function closeChartModal() {
  document.getElementById("chart-backdrop").classList.remove("open");
  // Drop the enlarged SVG rather than leaving a second copy of every chart in
  // the document between openings.
  document.getElementById("chart-modal-host").innerHTML = "";
}

function wireChartExpansion() {
  document.querySelectorAll(".chart-expand-btn").forEach((btn) => {
    btn.addEventListener("click", () => expandChart(btn.dataset.chart, btn.dataset.title));
  });
  document.getElementById("chart-modal-close").addEventListener("click", closeChartModal);
  const backdrop = document.getElementById("chart-backdrop");
  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop) closeChartModal();
  });
  // A full-screen overlay that only closes by hitting a small ✕ is a trap on a
  // phone; Escape is the habit on a desktop.
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && backdrop.classList.contains("open")) closeChartModal();
  });
}

// --- Price curve chart ---

// Which prices count as cheap, judged against the rest of the same day.
//
// Relative rather than absolute, because a Danish spot day is not comparable to
// the one before it: 1.5 kr/kWh can be the bargain of one day and the peak of
// another, so a fixed threshold would paint whole days a single colour and say
// nothing about when to actually run the washing machine.
//
// Thirds rather than a continuous ramp: the question is "is now one of the
// cheap hours", which has three useful answers, and a smooth rainbow makes
// every hour look subtly different from its neighbour when most are not.
function priceBander(rows) {
  const values = rows.map((r) => r.total_dkk_kwh).filter((v) => v != null).sort((a, b) => a - b);
  if (!values.length) return () => "price-stop-mid";

  const lo = values[0], hi = values[values.length - 1];
  const mean = values.reduce((a, b) => a + b, 0) / values.length;

  // A flat day has no cheap hours, and banding one would invent a story out of
  // a few øre — green at 1.71 and amber at 1.78 reads as a real difference when
  // it is noise. Below a tenth of the day's own level, leave it uncoloured.
  if (mean <= 0 || (hi - lo) / mean < 0.10) return () => "price-stop-mid";

  const at = (frac) => values[Math.min(values.length - 1, Math.floor(frac * values.length))];
  const cheapBelow = at(1 / 3), dearAbove = at(2 / 3);
  return (v) => {
    if (v == null) return "price-stop-mid";
    if (v <= cheapBelow) return "price-stop-cheap";
    if (v >= dearAbove) return "price-stop-dear";
    return "price-stop-mid";
  };
}


function renderPriceChart(rows, highlightKey) {
  const host = document.getElementById("price-chart");
  const empty = document.getElementById("price-chart-empty");
  if (!rows || !rows.length) {
    host.innerHTML = "";
    empty.hidden = false;
    return;
  }
  empty.hidden = true;

  const nowIndex = highlightKey ? rows.findIndex((r) => r.time_dk === highlightKey) : -1;
  const band = priceBander(rows);
  renderSmoothChart(host, rows, {
    series: [{
      valueOf: (r) => r.total_dkk_kwh,
      area: true,
      gradientId: "price-area-gradient",
      stopClassOf: (r) => band(r.total_dkk_kwh),
    }],
    tooltipOf: (r) => `${hm(r.time_dk)} — ${r.total_dkk_kwh.toFixed(2)} DKK/kWh`,
    axisLabelOf: (r, _i, expanded) => {
      const hourStr = r.time_dk.slice(11, 13);
      const minStr = r.time_dk.slice(14, 16);
      const every = expanded ? 1 : 3;
      return minStr === "00" && Number(hourStr) % every === 0 ? hourStr : "";
    },
    emptyText: "No price data yet.",
    ariaLabel: "Electricity price today",
    yUnit: "kr/kWh",
    baseline: "min",
    nowIndex,
    extremeDots: true,
  });
}

function currentDayRows() {
  return state.currentDay === "tomorrow" ? state.tomorrow : state.today;
}

function refreshChart(nowLocalIso) {
  const rows = currentDayRows();
  // Last (most recent) row at or before now — not the first: `rows` is
  // ascending and every earlier row also satisfies "<= now", so a plain
  // .find() always matched index 0 regardless of the actual time.
  let highlight = null;
  if (state.currentDay === "today" && nowLocalIso) {
    const nowKey = nowLocalIso.slice(0, 16) + ":00";
    for (let i = rows.length - 1; i >= 0; i--) {
      if (rows[i].time_dk <= nowKey) {
        highlight = rows[i].time_dk;
        break;
      }
    }
  }
  renderPriceChart(rows, highlight);
  document.getElementById("curve-day-note").textContent =
    rows.length ? `(${rows.length / 4}h)` : "";
}

// --- Consumption summary tiles ---

function renderConsumptionSummary(consumption, configured) {
  const empty = document.getElementById("consumption-empty");
  const tiles = document.getElementById("consumption-tiles");
  const chartCard = document.getElementById("consumption-chart-card");

  if (!configured || !consumption) {
    empty.hidden = false;
    tiles.style.opacity = "0.4";
    chartCard.hidden = true;
    return;
  }
  empty.hidden = true;
  tiles.style.opacity = "1";
  chartCard.hidden = false;

  document.getElementById("c-today-kwh").textContent = fmtKwh(consumption.today_kwh);
  document.getElementById("c-yesterday-kwh").textContent = fmtKwh(consumption.yesterday_kwh);
  document.getElementById("c-week-kwh").textContent = fmtKwh(consumption.week_kwh);
  document.getElementById("c-month-kwh").textContent = fmtKwh(consumption.month_kwh);
  // With a standing charge configured the tiles show the billed figure —
  // energy plus that charge — because that is the number that turns up on the
  // invoice. Without one the two are identical.
  const billed = consumption.has_fixed_charge;
  document.getElementById("c-today-cost").textContent =
    fmtKr(billed ? consumption.today_billed_dkk : consumption.today_cost_dkk);
  document.getElementById("c-yesterday-cost").textContent =
    fmtKr(billed ? consumption.yesterday_billed_dkk : consumption.yesterday_cost_dkk);
  document.getElementById("c-week-cost").textContent =
    fmtKr(billed ? consumption.week_billed_dkk : consumption.week_cost_dkk);
  document.getElementById("c-month-cost").textContent =
    fmtKr(billed ? consumption.month_billed_dkk : consumption.month_cost_dkk);
  document.getElementById("consumption-fixed-note").textContent = billed
    ? `Includes the standing charge: ${fmtKr(consumption.month_fixed_dkk)} kr so far this month.`
    : "";
}

// --- EV charging (Easee) ---

function renderEasee(easee) {
  const card = document.getElementById("easee-card");
  if (!easee) {
    card.hidden = true;
    return;
  }
  card.hidden = false;

  const session = easee.session;
  const empty = document.getElementById("easee-empty");
  if (!session) {
    empty.hidden = false;
    // "No data yet" is true of a fresh install and equally true of a sampler
    // that died four months ago, and those call for opposite reactions. The
    // payload carries last_sync for exactly this case: a successful poll
    // writes it and a failing one does not, so its age is how long the poll
    // has been down. Reading it here is the difference between a dashboard
    // that says nothing is wrong and one that says what is.
    const since = easee.last_sync;
    const silent = Boolean(since) && isStale(since);
    const pill = document.getElementById("easee-status-pill");
    pill.textContent = silent ? `no readings · last ${relTime(since)}` : "no data yet";
    pill.classList.toggle("pill-stale", silent);
    empty.textContent = silent
      ? `No charger readings since ${relTime(since)}. The poll has stopped — the add-on log will say why, `
        + `on a line beginning "Easee sync failed". Completed charges still arrive from Easee, but their `
        + `cost is estimated until the hourly readings are backfilled.`
      : "No charging session data yet.";
    document.getElementById("easee-power").textContent = "–";
    document.getElementById("easee-energy").textContent = "–";
    document.getElementById("easee-cost").textContent = "–";
    document.getElementById("easee-started").textContent = "";
    return;
  }
  empty.hidden = true;

  // A status is only as current as the poll behind it. Easee is polled on the
  // background tick, and a failed sync writes no row at all — so a stale
  // reading has to say so rather than sit there looking live.
  const age = relTime(session.measured_at);
  const stale = isStale(session.measured_at);
  const pill = document.getElementById("easee-status-pill");
  pill.textContent = stale ? `${session.status || "–"} · ${age}` : session.status || "–";
  // Two different kinds of stale: the reading is old (no recent poll), or the
  // charger's own numbers have frozen while it still claims power.
  pill.classList.toggle("pill-stale", stale || Boolean(session.stale_reading));

  document.getElementById("easee-power").textContent =
    session.total_power_w != null ? `${(session.total_power_w / 1000).toFixed(2)} kW` : "–";
  document.getElementById("easee-energy").textContent =
    session.session_energy_kwh != null ? `${session.session_energy_kwh.toFixed(2)} kWh` : "–";
  document.getElementById("easee-cost").textContent =
    session.session_cost_dkk != null ? `${session.session_cost_dkk.toFixed(2)} kr` : "–";

  const started = relTime(session.session_started_at);
  const ended = relTime(session.session_ended_at);
  document.getElementById("easee-started").textContent = !started
    ? ""
    : ended
    // The car has been unplugged since, so this is a past charge, not a
    // running one whose start keeps receding into the distance.
    ? `Last session ${started} → ended ${ended}`
    : session.session_start_observed
    ? `Session started ${started}`
    : `Watching since ${started}`;

  const notes = [];
  // A frozen reading is the one case where the honest answer is "we do not
  // know", so it is said first and in full.
  if (session.stale_reading) {
    const s = session.stale_reading;
    notes.push(
      `The charger has reported the same energy for ${s.hours} h while claiming ${s.claimed_kw} kW. ` +
      `That would be ${s.expected_kwh} kWh, so the reading is stale rather than live — Easee serves a ` +
      "charger's last known state when it cannot reach it.");
  }
  // Easee reports CHARGING through a pause, so a derived PAUSED needs to say
  // why — otherwise it just looks like the add-on disagreeing with the app.
  if (session.status === "PAUSED") {
    notes.push(session.reason
      ? `Plugged in but not drawing — ${session.reason}.`
      : "Plugged in but not drawing: the charger reports a session with no power.");
  }
  // The cost and the energy can describe different amounts: energy is Easee's
  // own session counter, cost is only what this add-on was awake to price.
  // Saying so is the difference between a cheap-looking charge and a wrong one.
  if (session.cost_is_partial) {
    notes.push(
      `Cost covers ${session.cost_covers_kwh.toFixed(2)} of ${session.session_energy_kwh.toFixed(2)} kWh — ` +
      "the rest was charged before this add-on was watching.");
  }
  document.getElementById("easee-note").textContent = notes.join(" ");
}

// Two background ticks without a reading means a sync is failing or the add-on
// was asleep; either way the number on screen is no longer a live one.
const EASEE_STALE_AFTER_MS = 2 * 300 * 1000;

function isStale(isoUtc) {
  if (!isoUtc) return true;
  const then = new Date(isoUtc).getTime();
  if (Number.isNaN(then)) return true;
  return Date.now() - then > EASEE_STALE_AFTER_MS;
}

// --- Charging history ---

function fmtDuration(minutes) {
  if (minutes == null) return "–";
  if (minutes < 60) return `${minutes} min`;
  const h = Math.floor(minutes / 60);
  const m = minutes % 60;
  return m ? `${h} h ${m} min` : `${h} h`;
}

// Dates render dd/mm/yy throughout. What was here before produced MM/DD, which
// is not merely a different convention but an actively misleading one for a
// Danish household: "09/01" reads as 9 January and meant 1 September.
//
// Sliced from the ISO string rather than parsed into a Date. These values are
// already calendar days in local time — `2026-09-01`, not an instant — and
// putting them through Date() would reinterpret them as UTC midnight and shift
// half the year's dates back a day.
// Matched rather than split: "not-a-date" splits into three truthy parts and
// would render "date/a/t" into a tooltip. Anything that is not a calendar day
// gives back nothing.
const ISO_DAY = /^(\d{4})-(\d{2})-(\d{2})/;

function fmtDate(iso) {
  const parts = ISO_DAY.exec(iso || "");
  return parts ? `${parts[3]}/${parts[2]}/${parts[1].slice(2)}` : "";
}

// Without the year, for chart axes: the labels repeat every few pixels and the
// range they cover is already stated by the selector directly above them.
function shortDay(iso) {
  const parts = ISO_DAY.exec(iso || "");
  return parts ? `${parts[3]}/${parts[2]}` : "";
}

function renderChargingMonths(monthly) {
  const host = document.getElementById("charging-monthly");
  if (!host) return;

  // Only worth showing once there is something to compare. One month of data
  // in a monthly table is the same number twice.
  if (!monthly || !monthly.months || monthly.months.length < 2) {
    host.hidden = true;
    host.innerHTML = "";
    return;
  }

  const monthName = (m) => {
    const [y, mm] = m.split("-");
    return `${["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep",
               "Oct", "Nov", "Dec"][Number(mm) - 1]} ${y.slice(2)}`;
  };

  const rows = monthly.months.map((m) => `
    <tr${m.partial ? ' class="month-partial"' : ""}>
      <td>${monthName(m.month)}${m.partial ? " <em>so far</em>" : ""}</td>
      <td class="num">${m.sessions}</td>
      <td class="num">${m.energy_kwh.toFixed(1)}</td>
      <td class="num">${m.cost_dkk == null ? "–" : m.cost_dkk.toFixed(0)}</td>
    </tr>`).join("");

  const avg = monthly.average;
  // The average row states how many months it is over. An average across three
  // complete months presented as if it covered five would be a guess, and the
  // partial current month is deliberately not among them.
  const avgRow = !avg ? "" : `
    <tr class="month-average">
      <td>avg / month<em> · ${avg.months} complete</em></td>
      <td class="num">${avg.sessions}</td>
      <td class="num">${avg.energy_kwh.toFixed(1)}</td>
      <td class="num">${avg.cost_dkk == null ? "–" : avg.cost_dkk.toFixed(0)}</td>
    </tr>`;

  const missing = monthly.months.filter((m) => m.cost_dkk == null).length;
  const note = missing
    ? `<p class="muted">${missing} month${missing > 1 ? "s have" : " has"} `
      + "sessions without a full price, so no cost is shown for them — a partly "
      + "priced month would look cheaper than it was.</p>"
    : "";

  host.innerHTML = `
    <table class="month-table">
      <thead><tr><th>Month</th><th class="num">Sessions</th>
        <th class="num">kWh</th><th class="num">kr</th></tr></thead>
      <tbody>${rows}${avgRow}</tbody>
    </table>${note}`;
  host.hidden = false;
}


// --- long trips ---------------------------------------------------------------
//
// A trip is context for the charging chart. "Why did we use 60 kWh that week"
// is a question the numbers alone cannot answer, and the answer is usually that
// somebody drove to Jutland.

async function loadTrips() {
  const data = await fetchJSON("api/trips");
  const host = el("trip-list");
  const count = el("trip-count");
  count.hidden = data.trips.length === 0;
  count.textContent = ` ${data.trips.length}`;

  if (!data.trips.length) {
    host.innerHTML = '<p class="muted">No trips logged.</p>';
    return;
  }
  host.innerHTML = data.trips.map((trip) => {
    const when = trip.started_on === trip.ended_on
      ? fmtDate(trip.started_on)
      : `${fmtDate(trip.started_on)} – ${fmtDate(trip.ended_on)}`;
    const figures = [
      trip.sessions ? `${trip.energy_kwh.toFixed(1)} kWh charged` : "no charging logged",
      trip.cost_dkk == null ? null : `${trip.cost_dkk.toFixed(2)} kr`,
      trip.distance_km ? `${Math.round(trip.distance_km)} km` : null,
      // Offered because it is what an EV owner compares between trips, and
      // labelled "charged" because that is what it measures.
      trip.kwh_per_100km ? `${trip.kwh_per_100km} kWh/100 km charged` : null,
    ].filter(Boolean).join(" · ");
    return `
      <div class="trip-row">
        <span class="trip-main">
          <strong>${escapeHtml(trip.label)}</strong>
          <span class="trip-sub">${escapeHtml(when)} · ${escapeHtml(figures)}</span>
        </span>
        <button type="button" class="btn-small btn-danger" data-trip-delete="${trip.id}"
          aria-label="Delete trip">✕</button>
      </div>`;
  }).join("");
}

el("trip-add").addEventListener("click", async () => {
  const error = el("trip-error");
  error.hidden = true;
  const response = await fetch("api/trips", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      started_on: el("trip-from").value,
      ended_on: el("trip-to").value || null,
      label: el("trip-label").value,
      distance_km: el("trip-km").value || null,
    }),
  });
  const body = await response.json();
  if (!response.ok) {
    // Shown in the form rather than an alert: the field that needs fixing is
    // right there, and a dialog makes you dismiss it before you can look.
    error.textContent = body.error || "Could not log that trip.";
    error.hidden = false;
    return;
  }
  for (const id of ["trip-from", "trip-to", "trip-label", "trip-km"]) el(id).value = "";
  await loadTrips();
  await loadChargingHistory();
});

el("trip-list").addEventListener("click", async (event) => {
  const button = event.target.closest("[data-trip-delete]");
  if (!button) return;
  if (!confirm("Delete this trip? The charging itself is not touched.")) return;
  await fetch(`api/trips/${button.dataset.tripDelete}`, { method: "DELETE" });
  await loadTrips();
  await loadChargingHistory();
});

function renderChargingHistory(data) {
  const card = document.getElementById("charging-history-card");
  if (!data.enabled) {
    card.hidden = true;
    return;
  }
  card.hidden = false;

  const totals = data.totals || { sessions: 0, energy_kwh: 0, cost_dkk: null, avg_dkk_kwh: null };
  document.getElementById("ch-sessions").textContent = totals.sessions;
  document.getElementById("ch-kwh").textContent = fmtKwh(totals.energy_kwh);
  document.getElementById("ch-cost").textContent = fmtKr(totals.cost_dkk);
  document.getElementById("ch-avg").textContent =
    totals.avg_dkk_kwh == null ? "–" : totals.avg_dkk_kwh.toFixed(2);

  const empty = document.getElementById("charging-empty");
  const chart = document.getElementById("charging-chart");
  const list = document.getElementById("charging-sessions");
  if (!data.sessions.length) {
    empty.hidden = false;
    chart.innerHTML = "";
    list.innerHTML = "";
    renderChargingMonths(null);
    document.getElementById("charging-note").textContent = "";
    return;
  }
  empty.hidden = true;
  renderChargingMonths(data.monthly);

  renderSmoothChart(chart, data.daily, {
    series: [{ valueOf: (d) => d.kwh, area: true, gradientId: "charging-area-gradient" }],
    bandAt: (d) => (data.trip_days || {})[d.day] || null,
    tooltipOf: (d) => {
      const cost = d.cost_known ? `${d.cost.toFixed(2)} kr` : "cost n/a";
      const trip = (data.trip_days || {})[d.day];
      const base = d.sessions
        ? `${fmtDate(d.day)} — ${d.kwh.toFixed(2)} kWh, ${cost} (${d.sessions} session${d.sessions > 1 ? "s" : ""})`
        : `${fmtDate(d.day)} — no charging`;
      // The whole point of logging a trip: a spike with no explanation beside
      // it is the thing you come back to the chart wondering about.
      return trip ? `${base} · ${trip}` : base;
    },
    axisLabelOf: (d, i, expanded) => {
      const step = Math.max(1, Math.ceil(data.daily.length / (expanded ? 16 : 8)));
      return i % step === 0 ? shortDay(d.day) : "";
    },
    emptyText: "No charging in this range.",
    ariaLabel: "Charging energy per day",
    yUnit: "kWh",
    baseline: "zero",
    // Most days are zero with occasional big nights; an overshooting spline
    // would draw negative charging between them.
    monotone: true,
  });

  // Newest first, and capped: the chart carries the shape, the list is for
  // looking up individual charges, and a 90-day list of every session is a
  // wall nobody reads.
  const shown = data.sessions.slice(0, 12);
  list.innerHTML = shown.map((session) => {
    const started = new Date(session.started_at);
    const time = `${String(started.getHours()).padStart(2, "0")}:${String(started.getMinutes()).padStart(2, "0")}`;
    const rate = session.avg_dkk_kwh == null ? "–" : `${session.avg_dkk_kwh.toFixed(2)} kr/kWh`;
    return `
      <div class="session-row">
        <span class="session-when">
          <strong>${escapeHtml(fmtDate(session.day))} ${escapeHtml(time)}</strong>
          ${session.ongoing ? '<span class="pill pill-accent">charging</span>' : ""}
          ${session.cost_is_estimated ? '<span class="pill pill-quiet" title="Recovered from Easee\'s own record; this add-on was not watching. The cost is spread evenly across the hours the cable was in.">estimated</span>' : ""}
          <span class="session-sub">${escapeHtml(fmtDuration(session.duration_minutes))}${
            // Not a charging window but a plug-in one, so it is not comparable
            // with the duration on any other row and must not look like it is.
            session.span_is_plugged_in ? " plugged in" : ""
          } · ${escapeHtml(rate)}${
            session.cost_is_partial
              ? ` · <span class="session-partial">cost covers ${session.cost_covers_kwh.toFixed(1)} kWh</span>`
              : ""
          }</span>
        </span>
        <span class="session-figure">${session.energy_kwh.toFixed(2)}<span>kWh</span></span>
        <span class="session-figure">${session.cost_dkk == null ? "–" : session.cost_dkk.toFixed(2)}<span>kr</span></span>
      </div>`;
  }).join("");

  const notes = [];
  if (data.sessions.length > shown.length) {
    notes.push(`Showing the ${shown.length} most recent of ${data.sessions.length} sessions.`);
  }
  const estimated = data.sessions.filter((s) => s.cost_is_estimated).length;
  if (estimated) {
    notes.push(
      `${estimated} session${estimated > 1 ? "s" : ""} came from Easee's own record because this ` +
      "add-on was not running at the time. The energy is Easee's; the cost is spread evenly " +
      "across the hours the cable was in, so it is an estimate.");
  }
  if (totals.partial_sessions) {
    notes.push(
      `${totals.partial_sessions} session${totals.partial_sessions > 1 ? "s" : ""} began before this add-on ` +
      "was watching, so the cost above covers less energy than the kWh figure.");
  }
  document.getElementById("charging-note").textContent = notes.join(" ");
}

async function loadChargingHistory() {
  try {
    renderChargingHistory(await fetchJSON(`api/easee/history?days=${state.chargingDays}`));
  } catch (err) {
    document.getElementById("charging-chart").innerHTML =
      `<p class="empty-state">Could not load charging history: ${escapeHtml(String(err))}</p>`;
  }
}

// --- Consumption chart (measured vs live estimate) ---

// Two comparable series over the same hours: what the meter actually
// reported through Eloverblik, and what Saveeye's own counter says. They
// cover different stretches — Eloverblik runs 1-3 days behind, Saveeye only
// goes back as far as this add-on has been collecting — which is exactly
// what makes seeing both worthwhile.
const CONSUMPTION_SERIES = [
  { name: "measured", valueOf: (r) => r.measured_kwh, area: true, gradientId: "consumption-measured-gradient" },
  { name: "saveeye", valueOf: (r) => r.saveeye_kwh, lineClass: "chart-line-saveeye" },
];

function fmtSeriesPair(measured, saveeye, suffix) {
  const parts = [];
  if (measured != null) parts.push(`meter ${measured.toFixed(2)} kWh${suffix ? suffix(true) : ""}`);
  if (saveeye != null) parts.push(`Saveeye ${saveeye.toFixed(2)} kWh${suffix ? suffix(false) : ""}`);
  return parts.length ? parts.join(" · ") : "no reading";
}

function aggregateDaily(rows) {
  const map = new Map();
  for (const r of rows) {
    const day = r.time_dk.slice(0, 10);
    const entry = map.get(day) || {
      day, kwh: 0, cost: 0, costKnown: true,
      measured_kwh: null, measuredHours: 0,
      saveeye_kwh: null, saveeyeHours: 0,
      saveeyeUnrecordedMin: 0,
    };
    entry.kwh += r.kwh;
    if (r.cost_dkk != null) entry.cost += r.cost_dkk;
    else entry.costKnown = false;
    if (r.measured_kwh != null) {
      entry.measured_kwh = (entry.measured_kwh || 0) + r.measured_kwh;
      entry.measuredHours += 1;
    }
    if (r.saveeye_kwh != null) {
      entry.saveeye_kwh = (entry.saveeye_kwh || 0) + r.saveeye_kwh;
      entry.saveeyeHours += 1;
      entry.saveeyeUnrecordedMin += r.saveeye_unrecorded_min || 0;
    }
    map.set(day, entry);
  }
  return [...map.values()].sort((a, b) => a.day.localeCompare(b.day));
}

function renderHourlyChart(rows) {
  const host = document.getElementById("consumption-chart");
  renderSmoothChart(host, rows, {
    series: CONSUMPTION_SERIES,
    tooltipOf: (r) => {
      const costStr = r.cost_dkk != null ? `${r.cost_dkk.toFixed(2)} kr` : "cost n/a";
      const pair = fmtSeriesPair(r.measured_kwh, r.saveeye_kwh, (isMeasured) => {
        if (isMeasured) return "";
        if (r.source === "saveeye_partial") return " so far";
        const gap = r.saveeye_unrecorded_min || 0;
        return gap >= 1 ? ` (${Math.round(gap)} min unrecorded)` : "";
      });
      return `${hm(r.time_dk)} — ${pair}, ${costStr}`;
    },
    axisLabelOf: (r, _i, expanded) =>
      (Number(r.time_dk.slice(11, 13)) % (expanded ? 1 : 3) === 0 ? r.time_dk.slice(11, 13) : ""),
    emptyText: "No consumption data yet today.",
    ariaLabel: "Hourly consumption today, measured and live estimate",
    yUnit: "kWh",
    baseline: "zero",
  });
}

function renderDailyChart(rows) {
  const host = document.getElementById("consumption-chart");
  const daily = aggregateDaily(rows);
  const step = Math.max(1, Math.ceil(daily.length / 10));
  renderSmoothChart(host, daily, {
    series: CONSUMPTION_SERIES,
    tooltipOf: (d) => {
      const costStr = d.costKnown ? `${d.cost.toFixed(2)} kr` : "cost n/a";
      // A day either source only partly covers is flagged with its hour count —
      // otherwise a half-reported day reads as a genuine drop in consumption.
      const hours = (n) => (n > 0 && n < 24 ? ` (${n}/24 h)` : "");
      // Two different shortfalls, and they must not read as the same one.
      // Hours missing means the estimate does not cover the day; minutes
      // unrecorded means it does cover it, on top of a window where the meter
      // reader was down and nothing measured the house at all.
      const gap = (n) => (n >= 1 ? ` (${Math.round(n)} min unrecorded)` : "");
      const pair = fmtSeriesPair(d.measured_kwh, d.saveeye_kwh,
        (isMeasured) => (isMeasured
          ? hours(d.measuredHours)
          : hours(d.saveeyeHours) + gap(d.saveeyeUnrecordedMin)));
      return `${fmtDate(d.day)} — ${pair}, ${costStr}`;
    },
    axisLabelOf: (d, i, expanded) => (i % (expanded ? Math.max(1, Math.ceil(step / 2)) : step) === 0
      ? shortDay(d.day) : ""),
    emptyText: "No consumption data yet.",
    ariaLabel: "Daily consumption, measured and live estimate",
    yUnit: "kWh",
    baseline: "zero",
  });
}

function renderConsumptionChart(rows) {
  const legend = document.getElementById("consumption-chart-legend");
  const hasMeasured = rows.some((r) => r.measured_kwh != null);
  const hasSaveeye = rows.some((r) => r.saveeye_kwh != null);
  document.getElementById("legend-measured").hidden = !hasMeasured;
  document.getElementById("legend-saveeye").hidden = !hasSaveeye;
  legend.hidden = !(hasMeasured || hasSaveeye);
  if (state.consumptionView === "hourly") {
    renderHourlyChart(rows);
  } else {
    renderDailyChart(rows);
  }
}

async function loadConsumptionChart() {
  const days = state.consumptionView === "hourly" ? 1 : state.consumptionView;
  try {
    const rows = await fetchJSON(`api/consumption?days=${days}`);
    renderConsumptionChart(rows);
  } catch (err) {
    document.getElementById("consumption-chart").innerHTML =
      `<p class="empty-state">Could not load consumption: ${escapeHtml(String(err))}</p>`;
  }
}

// --- Insights ---

function hourLabel(hour) {
  return `${String(hour).padStart(2, "0")}:00`;
}

function renderPaid(perf) {
  const empty = document.getElementById("insights-paid-empty");
  const verdict = document.getElementById("insights-verdict");
  if (!perf) {
    empty.hidden = false;
    verdict.textContent = "–";
    verdict.className = "pill";
    ["ins-paid", "ins-flat", "ins-diff"].forEach((id) => (document.getElementById(id).textContent = "–"));
    document.getElementById("insights-paid-note").textContent = "";
    return;
  }
  empty.hidden = true;
  document.getElementById("ins-paid").textContent = perf.avg_paid_dkk_kwh.toFixed(2);
  document.getElementById("ins-flat").textContent = perf.flat_dkk_kwh.toFixed(2);
  const better = perf.difference_pct > 0;
  // Words rather than a sign: "−1.2%" next to "beating flat" is ambiguous —
  // a minus reads just as easily as "you did 1.2% worse".
  document.getElementById("ins-diff").textContent = perf.difference_pct === 0
    ? "level"
    : `${Math.abs(perf.difference_pct).toFixed(1)}% ${better ? "cheaper" : "dearer"}`;
  verdict.textContent = better ? "beating flat" : perf.difference_pct === 0 ? "level" : "behind flat";
  verdict.className = `pill ${better ? "pill-good" : perf.difference_pct === 0 ? "" : "pill-bad"}`;
  document.getElementById("insights-paid-note").textContent = better
    ? `Using power when it is cheaper saved ${perf.difference_dkk.toFixed(2)} kr over ` +
      `${fmtKwh(perf.kwh)} kWh, against consuming the same amount evenly.`
    : `Consuming evenly would have cost ${Math.abs(perf.difference_dkk).toFixed(2)} kr less over ` +
      `${fmtKwh(perf.kwh)} kWh — the usage is falling in the pricier hours.`;
}

function renderProfile(data) {
  const host = document.getElementById("insights-profile-chart");
  const profile = data.hourly_profile || [];
  renderSmoothChart(host, profile, {
    series: [{ valueOf: (p) => p.avg_kwh, area: true, gradientId: "insights-profile-gradient" }],
    tooltipOf: (p) => `${hourLabel(p.hour)} — ${p.avg_kwh.toFixed(2)} kWh average` +
      (p.avg_price != null ? `, ${p.avg_price.toFixed(2)} kr/kWh` : ""),
    axisLabelOf: (p, _i, expanded) =>
      (p.hour % (expanded ? 2 : 4) === 0 ? String(p.hour).padStart(2, "0") : ""),
    emptyText: "No consumption recorded yet.",
    ariaLabel: "Average consumption by hour of day",
    yUnit: "kWh",
    baseline: "zero",
    // Mostly-zero night hours with a sharp evening peak: an overshooting
    // spline would draw negative consumption between them.
    monotone: true,
  });
  const busiest = profile.reduce((a, b) => (b.avg_kwh > a.avg_kwh ? b : a), profile[0] || { avg_kwh: 0 });
  document.getElementById("insights-profile-note").textContent = busiest && busiest.avg_kwh
    ? `Busiest hour: ${hourLabel(busiest.hour)}, averaging ${busiest.avg_kwh.toFixed(2)} kWh.`
    : "";
}

function renderPriceByHour(prices) {
  const host = document.getElementById("insights-price-chart");
  if (!prices) {
    host.innerHTML = '<p class="empty-state">No price history yet.</p>';
    document.getElementById("ins-cheapest").textContent = "–";
    document.getElementById("ins-priciest").textContent = "–";
    return;
  }
  renderSmoothChart(host, prices.by_hour, {
    series: [{ valueOf: (p) => p.avg_price, area: true, gradientId: "insights-price-gradient" }],
    tooltipOf: (p) => `${hourLabel(p.hour)} — ${p.avg_price.toFixed(2)} kr/kWh average`,
    axisLabelOf: (p, _i, expanded) =>
      (p.hour % (expanded ? 2 : 4) === 0 ? String(p.hour).padStart(2, "0") : ""),
    emptyText: "No price history yet.",
    ariaLabel: "Average price by hour of day",
    yUnit: "kr/kWh",
    baseline: "min",
  });
  const hours = (list) => list.map((h) => String(h.hour).padStart(2, "0")).join(" · ");
  document.getElementById("ins-cheapest").textContent = hours(prices.cheapest);
  document.getElementById("ins-priciest").textContent = hours(prices.priciest);
}

function renderBaseline(baseline) {
  const note = document.getElementById("insights-baseline-note");
  if (!baseline) {
    ["ins-baseline", "ins-baseline-year", "ins-baseline-share"].forEach(
      (id) => (document.getElementById(id).textContent = "–"));
    note.textContent = "Needs at least a day of hourly readings.";
    return;
  }
  document.getElementById("ins-baseline").textContent = baseline.kw.toFixed(2);
  document.getElementById("ins-baseline-year").textContent = Math.round(baseline.annual_kwh);
  document.getElementById("ins-baseline-share").textContent =
    baseline.share_pct == null ? "–" : `${baseline.share_pct.toFixed(0)}%`;
  note.textContent =
    "The level the house sits at when nothing in particular is happening — standby draw, " +
    "the fridge, anything always on. Estimated from the quietest tenth of hours, not the " +
    "minimum, so one outage hour cannot define it.";
}

function renderInsightDays(extremes) {
  const host = document.getElementById("insights-days");
  if (!extremes) {
    host.innerHTML = '<p class="empty-state">No days recorded yet.</p>';
    return;
  }
  const row = (label, day, figure) => day
    ? `<div class="insight-row"><span><strong>${escapeHtml(day.day)}</strong>
         <span class="insight-label">${escapeHtml(label)}</span></span>
       <span class="insight-figure">${escapeHtml(figure(day))}</span></div>`
    : "";
  host.innerHTML = [
    row("most used", extremes.most_kwh, (d) => `${d.kwh.toFixed(1)} kWh`),
    row("most spent", extremes.most_cost, (d) => `${d.cost.toFixed(2)} kr`),
    row("best rate", extremes.best_rate, (d) => `${(d.cost / d.kwh).toFixed(2)} kr/kWh`),
    row("worst rate", extremes.worst_rate, (d) => `${(d.cost / d.kwh).toFixed(2)} kr/kWh`),
  ].join("") || '<p class="empty-state">No days recorded yet.</p>';
}

function renderInsightEv(ev) {
  const card = document.getElementById("insights-ev-card");
  if (!ev || !ev.sessions) {
    card.hidden = true;
    return;
  }
  card.hidden = false;
  document.getElementById("ins-ev-kwh").textContent = fmtKwh(ev.energy_kwh);
  document.getElementById("ins-ev-share").textContent =
    ev.share_of_house_pct == null ? "–" : `${ev.share_of_house_pct.toFixed(0)}%`;
  document.getElementById("ins-ev-rate").textContent =
    ev.avg_dkk_kwh == null ? "–" : ev.avg_dkk_kwh.toFixed(2);
  let note = `${ev.sessions} charging session${ev.sessions === 1 ? "" : "s"} in this range` +
    (ev.partial_sessions ? `, ${ev.partial_sessions} only partly costed.` : ".");
  if (ev.house_behind) {
    note += " The share is over 100% because Eloverblik's meter readings run a few days behind" +
      " the charger — the house total does not yet cover all of this charging.";
  }
  document.getElementById("insights-ev-note").textContent = note;
}

async function loadInsights() {
  let data;
  try {
    data = await fetchJSON(`api/insights?days=${state.insightsDays}`);
  } catch (err) {
    document.getElementById("insights-empty").hidden = false;
    document.getElementById("insights-empty").textContent = `Could not load insights: ${err}`;
    return;
  }
  document.getElementById("insights-empty").hidden = true;
  document.getElementById("insights-range-note").textContent =
    `${data.from} to ${data.to} · ${data.consumption_hours} hours of readings`;
  renderPriceConfigWarningInto("insights-config-warning", data.price_config_warning);
  renderPaid(data.price_performance);
  renderProfile(data);
  renderPriceByHour(data.prices);
  renderBaseline(data.baseline);
  renderInsightDays(data.extremes);
  renderInsightEv(data.ev);
}

function wireTabs() {
  document.getElementById("tabs").addEventListener("click", (e) => {
    const btn = e.target.closest(".tab");
    if (!btn) return;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("tab-on", b === btn));
    const active = btn.dataset.tab;
    document.getElementById("tab-dashboard").hidden = active !== "dashboard";
    document.getElementById("tab-insights").hidden = active !== "insights";
    // Loaded on first view rather than at startup: it is a heavier query than
    // the dashboard needs, and most opens never reach this tab.
    if (active === "insights") loadInsights();
  });

  document.getElementById("insights-range-toggle").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-btn");
    if (!btn) return;
    document.querySelectorAll("#insights-range-toggle .seg-btn").forEach((b) => b.classList.remove("seg-on"));
    btn.classList.add("seg-on");
    state.insightsDays = Number(btn.dataset.days);
    loadInsights();
  });
}

// --- Main summary load ---

async function loadSummary() {
  let data;
  try {
    data = await fetchJSON("api/summary");
  } catch (err) {
    document.getElementById("now-updated").textContent = "error";
    return;
  }
  state.today = data.today || [];
  state.tomorrow = data.tomorrow || [];
  document.getElementById("curve-tomorrow-btn").disabled = state.tomorrow.length === 0;

  renderNow(data);
  refreshChart(data.now_local);
  renderConsumptionSummary(data.consumption, data.eloverblik_configured);
  renderEasee(data.easee);

  const priceSync = relTime(data.last_price_sync);
  const consumptionSync = relTime(data.last_consumption_sync);
  document.getElementById("last-price-sync").textContent =
    priceSync ? `Prices synced ${priceSync}` : "Prices not yet synced";
  document.getElementById("last-consumption-sync").textContent =
    data.eloverblik_configured ? (consumptionSync ? `Consumption synced ${consumptionSync}` : "Consumption not yet synced") : "";
}

// --- Settings sheet ---

async function refreshSaveeyeStatus() {
  const out = document.getElementById("saveeye-status");
  try {
    const data = await fetchJSON("api/saveeye/now");
    if (!data.enabled) {
      out.textContent = "saveeye_enabled is off.";
      return;
    }
    if (!data.payload) {
      out.textContent = `Enabled, waiting for the first message${data.detail ? ` (${data.detail})` : ""}...`;
      return;
    }
    const w = data.payload.instant_power_w;
    const cum = data.payload.cumulative_wh;
    let storedCount = "?";
    try {
      const stats = await fetchJSON("api/stats");
      storedCount = stats.counts && stats.counts.saveeye_samples != null ? stats.counts.saveeye_samples : "?";
    } catch (_) {
      // best-effort — the status line still works without it
    }
    out.textContent =
      `${data.connected ? "Connected" : "Disconnected"} — device ${data.payload.device_serial}\n` +
      `Instant power: ${w != null ? `${w} W` : "n/a"}\n` +
      `Cumulative energy: ${cum != null ? `${cum} Wh` : "MISSING — this device's telemetry has no energy counter, only power"}\n` +
      `Samples stored (needed for hourly kWh): ${storedCount}\n` +
      `Last message: ${relTime(data.received_at) || data.received_at}`;
  } catch (err) {
    out.textContent = `Could not reach /api/saveeye/now: ${err}`;
  }
}

let _saveeyeStatusInterval = null;

function wireSettingsSheet() {
  const backdrop = document.getElementById("settings-backdrop");
  document.getElementById("settings-open-btn").addEventListener("click", () => {
    backdrop.classList.add("open");
    refreshSaveeyeStatus();
    // Fetched when the sheet opens rather than at boot: it counts every row in
    // every table, which is not work to do on the way to showing a price.
    loadSqlTables();
    _saveeyeStatusInterval = setInterval(refreshSaveeyeStatus, 10000);
  });
  const closeSettings = () => {
    backdrop.classList.remove("open");
    clearInterval(_saveeyeStatusInterval);
  };
  document.getElementById("settings-close-btn").addEventListener("click", closeSettings);
  backdrop.addEventListener("click", (e) => {
    if (e.target === backdrop) closeSettings();
  });

  document.getElementById("eloverblik-test-btn").addEventListener("click", async () => {
    const btn = document.getElementById("eloverblik-test-btn");
    const out = document.getElementById("eloverblik-test-result");
    btn.disabled = true;
    btn.textContent = "Testing…";
    out.innerHTML = "";
    try {
      const res = await fetch("api/eloverblik/diagnose");
      const data = await res.json();
      if (!res.ok || !data.ok) {
        out.innerHTML = `<div class="diag-output">Error: ${escapeHtml(data.error || res.statusText)}</div>`;
      } else if (!data.metering_points || !data.metering_points.length) {
        out.innerHTML =
          '<div class="diag-output">Connected, but no metering points came back. Make sure the ' +
          "refresh token belongs to the account the meter is registered to.</div>";
      } else {
        const lines = data.metering_points.map((mp) => JSON.stringify(mp, null, 2)).join("\n\n");
        out.innerHTML =
          `<p class="muted">Found ${data.metering_points.length} metering point(s). Copy the id ` +
          `into <code>eloverblik_metering_point</code>:</p><div class="diag-output">${escapeHtml(lines)}</div>`;
      }
    } catch (err) {
      out.innerHTML = `<div class="diag-output">Request failed: ${escapeHtml(String(err))}</div>`;
    } finally {
      btn.disabled = false;
      btn.textContent = "Test Eloverblik connection";
    }
  });

  document.getElementById("restore-input").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    const result = document.getElementById("restore-result");
    if (!file) return;
    // A restore swaps the whole database. One deliberate confirmation, because
    // there is no undo and the file picker is one tap away from the download.
    if (!window.confirm("Restore this backup? It replaces all current data.")) {
      e.target.value = "";
      return;
    }
    result.textContent = "Restoring…";
    const form = new FormData();
    form.append("file", file);
    try {
      const res = await fetch("api/restore", { method: "POST", body: form });
      const body = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(body.error || `server returned ${res.status}`);
      result.textContent = "Restored. Reloading…";
      setTimeout(() => location.reload(), 900);
    } catch (err) {
      result.textContent = `Restore failed: ${err.message}`;
    }
    e.target.value = "";
  });

  document.getElementById("easee-backfill-btn").addEventListener("click", async () => {
    const btn = document.getElementById("easee-backfill-btn");
    const out = document.getElementById("easee-backfill-result");
    // No date range: the endpoint defaults to the stretch between the last
    // polled sample and now, which is the hole by definition.
    btn.disabled = true;
    const label = btn.textContent;
    btn.textContent = "Fetching from Easee…";
    out.innerHTML = '<p class="muted">This asks Easee for one month at a time and can take a while.</p>';
    try {
      const res = await fetch("api/easee/backfill-hourly", { method: "POST" });
      const data = await res.json();
      if (data.ok) {
        out.innerHTML = `<p>Stored ${data.hours} hourly readings across ${data.chunks} request(s). `
          + "Charging costs are recalculated from them the next time the history loads.</p>";
      } else if (data.hours) {
        // A partial fill is kept, so say what survived rather than only what broke.
        out.innerHTML = `<p class="muted">Stopped after ${data.hours} readings: `
          + `${escapeHtml(data.error || "unknown error")}. What was fetched is saved; run it again to continue.</p>`;
      } else {
        out.innerHTML = `<p class="muted">${escapeHtml(data.error || "Backfill failed.")}</p>`;
      }
    } catch (err) {
      out.innerHTML = `<p class="muted">${escapeHtml(err.message)}</p>`;
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  });

  document.getElementById("easee-test-btn").addEventListener("click", async () => {
    const btn = document.getElementById("easee-test-btn");
    const out = document.getElementById("easee-test-result");
    btn.disabled = true;
    btn.textContent = "Testing…";
    out.innerHTML = "";
    try {
      const res = await fetch("api/easee/diagnose");
      const data = await res.json();
      if (!res.ok || !data.ok) {
        out.innerHTML = `<div class="diag-output">Error: ${escapeHtml(data.error || res.statusText)}</div>`;
      } else if (!data.chargers || !data.chargers.length) {
        out.innerHTML = '<div class="diag-output">Connected, but no chargers came back on this account.</div>';
      } else {
        const lines = data.chargers.map((c) => `${c.id} — ${c.name}`).join("\n");
        out.innerHTML =
          `<p class="muted">Found ${data.chargers.length} charger(s). Leave <code>easee_charger_id</code> ` +
          `empty to use the first one, or copy an id in to pick a specific one:</p>` +
          `<div class="diag-output">${escapeHtml(lines)}</div>`;
      }
    } catch (err) {
      out.innerHTML = `<div class="diag-output">Request failed: ${escapeHtml(String(err))}</div>`;
    } finally {
      btn.disabled = false;
      btn.textContent = "Test Easee connection";
    }
  });

  wireSqlConsole();
}


// --- The SQL console ---------------------------------------------------------
//
// Read-only queries against the add-on's own database. It exists because some
// questions are not a chart: "why is 29 August 2.35 kWh short" is a look at
// saveeye_samples for a counter reset, and the alternative is downloading a
// backup and opening it on a laptop.

let sqlTablesLoaded = false;

async function loadSqlTables() {
  if (sqlTablesLoaded) return;
  const host = document.getElementById("sql-tables");
  try {
    const data = await fetch("api/debug/tables").then((r) => r.json());
    host.innerHTML = (data.tables || []).map((t) =>
      `<button type="button" class="sql-table-btn" data-table="${escapeHtml(t.name)}"` +
      ` title="${escapeHtml(t.columns.join(", "))}">${escapeHtml(t.name)}` +
      `<span>${t.rows.toLocaleString("da-DK")}</span></button>`).join("");
    sqlTablesLoaded = true;
  } catch (err) {
    host.innerHTML = "";
  }
}

function renderSqlResult(data) {
  const out = document.getElementById("sql-result");
  const note = document.getElementById("sql-note");
  if (!data.columns.length) {
    out.innerHTML = "";
    note.textContent = `No columns returned. ${data.ms} ms.`;
    return;
  }
  const head = data.columns.map((c) => `<th>${escapeHtml(c)}</th>`).join("");
  const body = data.rows.map((row) =>
    "<tr>" + row.map((value) => (value === null
      ? '<td class="sql-null">NULL</td>'
      : `<td>${escapeHtml(String(value))}</td>`)).join("") + "</tr>").join("");
  out.innerHTML = `<table><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table>`;
  note.textContent = `${data.rows.length} row${data.rows.length === 1 ? "" : "s"}`
    + (data.truncated ? ` (stopped at ${data.row_limit} — add a LIMIT to see the rest)` : "")
    + ` · ${data.ms} ms`;
}

async function runSql() {
  const btn = document.getElementById("sql-run-btn");
  const out = document.getElementById("sql-result");
  const note = document.getElementById("sql-note");
  const sql = document.getElementById("sql-input").value.trim();
  if (!sql) return;
  btn.disabled = true;
  btn.textContent = "Running…";
  note.textContent = "";
  try {
    const res = await fetch("api/debug/query", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sql }),
    });
    const data = await res.json();
    if (!res.ok) {
      out.innerHTML = `<div class="sql-error">${escapeHtml(data.error || res.statusText)}</div>`;
    } else {
      renderSqlResult(data);
    }
  } catch (err) {
    out.innerHTML = `<div class="sql-error">${escapeHtml(String(err))}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "Run";
  }
}

function wireSqlConsole() {
  const input = document.getElementById("sql-input");
  document.getElementById("sql-run-btn").addEventListener("click", runSql);

  // Ctrl/Cmd+Enter runs it. Plain Enter has to stay a newline — a query worth
  // opening this box for is rarely one line.
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); runSql(); }
  });

  // A table name puts a query in the box rather than running one: the point of
  // the chips is to save you guessing what the columns are called, and a click
  // that silently ran something would be a click you had to undo.
  document.getElementById("sql-tables").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-table]");
    if (!btn) return;
    input.value = `SELECT * FROM ${btn.dataset.table} LIMIT 50`;
    input.focus();
  });
}

function wireChartToggles() {
  document.getElementById("curve-day-toggle").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-btn");
    if (!btn || btn.disabled) return;
    document.querySelectorAll("#curve-day-toggle .seg-btn").forEach((b) => b.classList.remove("seg-on"));
    btn.classList.add("seg-on");
    state.currentDay = btn.dataset.day;
    refreshChart(new Date().toISOString());
  });

  document.getElementById("charging-range-toggle").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-btn");
    if (!btn) return;
    document.querySelectorAll("#charging-range-toggle .seg-btn").forEach((b) => b.classList.remove("seg-on"));
    btn.classList.add("seg-on");
    state.chargingDays = Number(btn.dataset.days);
    loadChargingHistory();
  });

  document.getElementById("consumption-range-toggle").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-btn");
    if (!btn) return;
    document.querySelectorAll("#consumption-range-toggle .seg-btn").forEach((b) => b.classList.remove("seg-on"));
    btn.classList.add("seg-on");
    state.consumptionView = btn.dataset.view === "hourly" ? "hourly" : Number(btn.dataset.view);
    loadConsumptionChart();
  });
}

// --- Tariff history ---------------------------------------------------------
//
// Tariffs change on a date. Recording that is what keeps last winter priced at
// last winter's rates instead of being recalculated at this year's, which is
// what happened the first time a rate actually moved.

const TARIFF_NUMERIC = [
  ["grid_tariff_low", "Grid, low"],
  ["grid_tariff_normal", "Grid, normal"],
  ["grid_tariff_high", "Grid, peak"],
  ["transmission_tariff", "Transmission"],
  ["electricity_tax", "Elafgift"],
  ["supplier_markup", "Markup"],
  ["vat_rate", "VAT"],
];
const TARIFF_WINDOWS = [
  "grid_tariff_low_start", "grid_tariff_low_end",
  "grid_tariff_high_start", "grid_tariff_high_end",
];

function renderTariffPeriods(body) {
  const list = document.getElementById("tariff-periods-list");
  if (!list) return;
  const periods = body.periods || [];
  if (!periods.length) {
    list.innerHTML = '<p class="muted">No tariff changes recorded. Every hour is '
      + "priced at what the Configuration tab says now.</p>";
    return;
  }
  const rows = periods.map((period) => {
    const parts = TARIFF_NUMERIC
      .filter(([field]) => period[field] !== undefined)
      .map(([field, label]) => `${label} ${period[field]}`);
    TARIFF_WINDOWS.forEach((field) => {
      if (period[field] !== undefined) parts.push(`${field.replace(/_/g, " ")} ${period[field]}`);
    });
    const detail = parts.length ? parts.join(" · ") : "nothing recorded";
    const note = period.note ? `<br><span class="muted">${escapeHtml(period.note)}</span>` : "";
    return `<li><strong>From ${escapeHtml(period.valid_from)}</strong> — ${escapeHtml(detail)}${note}
      <button type="button" class="btn-link tp-delete" data-date="${escapeHtml(period.valid_from)}">Remove</button></li>`;
  });
  list.innerHTML = `<ul class="tariff-periods">${rows.join("")}</ul>`;
  list.querySelectorAll(".tp-delete").forEach((btn) => {
    btn.addEventListener("click", async () => {
      btn.disabled = true;
      await fetch(`api/tariff-periods/${encodeURIComponent(btn.dataset.date)}`, { method: "DELETE" });
      loadTariffPeriods();
    });
  });
}

async function loadTariffPeriods() {
  const list = document.getElementById("tariff-periods-list");
  if (!list) return;
  try {
    const res = await fetch("api/tariff-periods");
    renderTariffPeriods(await res.json());
  } catch (err) {
    list.innerHTML = '<p class="muted">Could not load the tariff history.</p>';
  }
}

function wireTariffPeriodForm() {
  const btn = document.getElementById("tp-save-btn");
  if (!btn) return;
  btn.addEventListener("click", async () => {
    const out = document.getElementById("tp-result");
    const validFrom = document.getElementById("tp-valid-from").value;
    if (!validFrom) {
      out.innerHTML = '<p class="muted">Pick the date the change took effect.</p>';
      return;
    }
    // Only fields actually filled in are sent: a period overrides what it
    // records and leaves the rest to fall through to the settings, so an
    // empty box has to mean "unchanged", not zero.
    const payload = { valid_from: validFrom };
    TARIFF_NUMERIC.forEach(([field]) => {
      const value = document.getElementById(`tp-${field}`).value.trim();
      if (value !== "") payload[field] = Number(value);
    });
    TARIFF_WINDOWS.forEach((field) => {
      const value = document.getElementById(`tp-${field}`).value.trim();
      if (value !== "") payload[field] = value;
    });
    const note = document.getElementById("tp-note").value.trim();
    if (note) payload.note = note;
    if (Object.keys(payload).length <= 1) {
      out.innerHTML = '<p class="muted">Fill in at least one rate.</p>';
      return;
    }
    btn.disabled = true;
    try {
      const res = await fetch("api/tariff-periods", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (res.ok) {
        out.innerHTML = '<p>Saved. Costs are recalculated from it the next time a chart loads.</p>';
        renderTariffPeriods(data);
      } else {
        out.innerHTML = `<p class="muted">${escapeHtml(data.error || "Could not save that.")}</p>`;
      }
    } catch (err) {
      out.innerHTML = '<p class="muted">Could not reach the add-on.</p>';
    } finally {
      btn.disabled = false;
    }
  });
}

function init() {
  wireSettingsSheet();
  wireTariffPeriodForm();
  loadTariffPeriods();
  wireChartToggles();
  wireChartExpansion();
  wireTabs();
  loadSummary();
  loadConsumptionChart();
  loadChargingHistory();
  loadChargeWindow();
  loadTrips();
  // Refreshed on the slow tick: prices change hourly at most, and tomorrow's
  // arrive once a day around 13:00.
  setInterval(loadChargeWindow, 300000);
  setInterval(loadSummary, 60000);
  setInterval(loadConsumptionChart, 300000);
  setInterval(loadChargingHistory, 300000);
}

document.addEventListener("DOMContentLoaded", init);

// --- chart hover --------------------------------------------------------------
//
// A real tooltip rather than the browser's <title> one, which waits about a
// second, is styled by the OS, and does nothing whatever on a touchscreen. Gym
// Tracker's weight chart already worked this way; this is the same idea for the
// charts here, which are built as SVG strings rather than assembled node by
// node.
//
// Delegated from the document, so it covers every chart including ones that
// re-render on a timer, and needs no wiring at the call site.

const chartTip = {
  el: null,
  point: null,
  node() {
    if (!this.el) {
      this.el = document.createElement("div");
      this.el.className = "chart-tip";
      this.el.hidden = true;
      document.body.appendChild(this.el);
    }
    return this.el;
  },
  show(hit, text) {
    const tip = this.node();
    tip.textContent = text;
    tip.hidden = false;
    if (this.point && this.point !== hit) this.point.classList.remove("is-on");
    hit.classList.add("is-on");
    this.point = hit;

    // Placed above the point and clamped to the viewport, so a tooltip near
    // the top or the right edge stays readable instead of being cut off.
    const box = hit.getBoundingClientRect();
    const size = tip.getBoundingClientRect();
    const left = Math.min(
      Math.max(6, box.left + box.width / 2 - size.width / 2),
      window.innerWidth - size.width - 6);
    const above = box.top - size.height - 8;
    tip.style.left = `${left}px`;
    tip.style.top = `${above > 6 ? above : box.bottom + 8}px`;
  },
  hide() {
    if (this.point) this.point.classList.remove("is-on");
    this.point = null;
    if (this.el) this.el.hidden = true;
  },
};

// Nearest by horizontal distance rather than whatever is directly under the
// cursor: on a dense chart the points are a few pixels apart and requiring a
// direct hit makes the tooltip flicker in and out as you move along the line.
function nearestChartHit(svg, clientX) {
  let best = null;
  let bestDistance = Infinity;
  for (const hit of svg.querySelectorAll(".chart-hit")) {
    const box = hit.getBoundingClientRect();
    const distance = Math.abs(box.left + box.width / 2 - clientX);
    if (distance < bestDistance) {
      bestDistance = distance;
      best = hit;
    }
  }
  return bestDistance <= 44 ? best : null;
}

function handleChartPointer(event) {
  const svg = event.target.closest("svg");
  if (!svg || !svg.querySelector(".chart-hit")) {
    chartTip.hide();
    return;
  }
  const hit = nearestChartHit(svg, event.clientX);
  const text = hit && hit.dataset.tip;
  if (text) chartTip.show(hit, text);
  else chartTip.hide();
}

document.addEventListener("pointermove", handleChartPointer);
// Touch: a tap shows it, and a tap anywhere else puts it away. Without the
// second half the tooltip would sit there until the next chart was touched.
document.addEventListener("pointerdown", handleChartPointer);
document.addEventListener("pointerleave", () => chartTip.hide());
window.addEventListener("scroll", () => chartTip.hide(), { passive: true });

/* verdance viz — map front end. Plain JS on MapLibre GL; all data comes from the local server. */
"use strict";

// Every ColorBrewer palette, with its own colours for each number of classes, and three that are not
// ColorBrewer's. Sequential ones run low → high; diverging ones fail → pass, split at the rule's threshold.
const NINE = {
  Viridis: ["#440154", "#472d7b", "#3b528b", "#2c728e", "#21918c", "#28ae80", "#5ec962", "#addc30", "#fde725"],
  Magma: ["#000004", "#1c1044", "#4f127b", "#812581", "#b5367a", "#e55064", "#fb8761", "#fec287", "#fcfdbf"],
  Cividis: ["#00224e", "#123570", "#3b496c", "#575d6d", "#707173", "#8a8779", "#a69d75", "#c4b56c", "#e4cf5b"],
};
const PALETTES = { // name -> the heading it is listed under
  ...Object.fromEntries([...colorbrewer.schemeGroups.singlehue, ...colorbrewer.schemeGroups.sequential, ...Object.keys(NINE)].map(p => [p, "sequential"])),
  ...Object.fromEntries(colorbrewer.schemeGroups.diverging.map(p => [p, "diverging"])),
  ...Object.fromEntries(colorbrewer.schemeGroups.qualitative.map(p => [p, "qualitative"])),
};
const METHODS = ["quantile", "equal", "jenks", "log", "rank", "rule"];
const NODATA = "#c9c4b8", FILTERED = "#e4dfd3";
const PARK = "#7b3294", PARK_LINE = "#542788", GRID_LINE = "#3f4a63";
const GRID_RE = /^(h3|s2|geohash|a5|rhealpix)_\d+$/;
const INK = "#1d1d1b", PAPER = "#f4f1ea";
// the two ways to count the rule's "3" (--rule_t3_metric)
const T3_METRICS = ["proximity", "visibility"];

const BASEMAPS = {
  paper: { text: "ui.basemap.none", style: null },
  positron: { label: "OpenFreeMap Positron", style: "https://tiles.openfreemap.org/styles/positron" },
  liberty: { label: "OpenFreeMap Liberty", style: "https://tiles.openfreemap.org/styles/liberty" },
  osm: {
    label: "OpenStreetMap",
    raster: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
    attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
    maxzoom: 19, saturation: -0.5,
  },
  esri: {
    label: "Esri World Imagery",
    raster: ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],
    attribution: 'Imagery © <a href="https://www.esri.com">Esri</a> — Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community',
    maxzoom: 19, saturation: 0,
  },
  eox: {
    text: "ui.basemap.eox",
    raster: ["https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2020_3857/default/g/{z}/{y}/{x}.jpg"],
    attribution: '<a href="https://s2maps.eu">Sentinel-2 cloudless</a> by EOX IT Services GmbH (Copernicus Sentinel data 2020), CC BY-NC-SA 4.0',
    maxzoom: 15, saturation: -0.3,
  },
};

const target = opacity => ({
  metric: null, stats: null, flagStats: null, range: null, hidden: new Set(),
  // view: a rule flag is drawn as a "gradient" of the value it tests, or as plain pass/fail ("flag")
  view: "gradient",
  // the rule's threshold colours remember a palette of their own, so both keep a fitting one
  method: "quantile", k: 7, palette: null, diverging: "RdBu", reverse: false, opacity,
});
// what the Show switch offers, and the target each choice colours
const SHOW = {
  buildings: { target: "buildings", counted: "ui.buildings", note: "ui.note.buildings" },
  areas: { target: "units", counted: "ui.areas", note: "ui.note.areas" },
  satellite: { target: "satellite", counted: "ui.pixels", note: "ui.note.satellite" },
};
const state = {
  catalog: null,
  region: "en-GB", // how numbers are written
  basemap: "osm",
  show: "areas", // the one layer that is coloured
  buildings: target(1),
  units: { ...target(0.7), layer: null },
  satellite: target(0.85),
  coloursOpen: false,
  trees: { visible: false },
  parks: { visible: false },
  outlines: new Set(), // unit layers drawn as boundary lines, whatever is coloured
  selected: null, // {layer, id}
};

const $ = id => document.getElementById(id);
const metricsOf = layer => (layer === "satellite" ? state.catalog.satellite : state.catalog.layers[layer]).metrics;
const metricInfo = (layer, name) => metricsOf(layer).find(m => m.name === name);
const shownTarget = () => SHOW[state.show].target;
/** Metrics under their group headings, in the server's order of groups. */
const grouped = metrics => state.catalog.groups.flatMap(g => metrics.filter(m => m.group === g));
const tileUrl = (layer, metric) => `${location.origin}/tiles/${encodeURIComponent(layer)}/${encodeURIComponent(metric || "_")}/{z}/{x}/{y}.pbf`;
const getJSON = url => fetch(url).then(r => (r.ok ? r.json() : null));
const statsFor = (layer, m) => (m ? getJSON(`/api/stats/${encodeURIComponent(layer)}/${encodeURIComponent(m)}`) : Promise.resolve(null));
const unitLayerNames = () => Object.keys(state.catalog.layers).filter(k => k !== "buildings");
const layerOf = t => (t === "units" ? state.units.layer : t === "satellite" && !state.catalog.satellite ? null : t);

/** What a target draws: a rule flag in gradient view shows the metric it tests. */
function drawn(t) {
  const s = state[t];
  const layer = layerOf(t);
  const base = layer && s.metric ? metricInfo(layer, s.metric) : null;
  const flag = base && base.kind === "boolean" && base.gradient && s.view === "gradient" ? base : null;
  return { layer, base, flag, info: flag ? metricInfo(layer, base.gradient) : base };
}

/* ---------- words and numbers, in the chosen language ---------- */

/** A text of the chosen language, with its {placeholders} filled in. */
const T = (key, values = {}) => state.catalog.texts[key].replace(/\{(\w+)\}/g, (_, name) => values[name]);

const formatters = {};
/** A number as the language writes it: 12,345.6 or 12.345,6. */
function num(value, options = {}) {
  const key = JSON.stringify(options);
  formatters[key] ??= new Intl.NumberFormat(state.region, options);
  return formatters[key].format(value);
}
const fixed = (value, digits) => num(value, { minimumFractionDigits: digits, maximumFractionDigits: digits });
const percent = (value, digits = 1) => num(value / 100, { style: "percent", minimumFractionDigits: digits, maximumFractionDigits: digits });

function fmt(value, info) {
  if (value === null || value === undefined || Number.isNaN(value)) return "—";
  if (typeof value === "boolean") return T(value ? "ui.yes" : "ui.no");
  if (typeof value !== "number") return String(value);
  const kind = info ? info.kind : "value";
  if (kind === "count") return Number.isInteger(value) ? num(value) : fixed(value, 1);
  if (kind === "percent") return percent(value);
  if (kind === "distance") return `${num(Math.round(value))} m`;
  const a = Math.abs(value);
  return a >= 1000 ? num(Math.round(value)) : a >= 1 ? fixed(value, 2) : num(value, { minimumSignificantDigits: 3, maximumSignificantDigits: 3 });
}
const tick = (v, info) => fmt(v, info).replace(/ m$/, "");

/* ---------- colour ---------- */

function sample(ramp, n) {
  if (n >= ramp.length) return ramp.slice();
  if (n <= 1) return [ramp[Math.floor(ramp.length / 2)]];
  return Array.from({ length: n }, (_, i) => ramp[Math.round((i * (ramp.length - 1)) / (n - 1))]);
}

function hexMix(a, b, f) {
  const p = h => [1, 3, 5].map(i => parseInt(h.slice(i, i + 2), 16));
  const [x, y] = [p(a), p(b)];
  return "#" + x.map((v, i) => Math.round(v + (y[i] - v) * f).toString(16).padStart(2, "0")).join("");
}

/** Colour at fraction f (0-1) along a ramp, interpolated. */
function rampAt(ramp, f) {
  const x = Math.max(0, Math.min(1, f)) * (ramp.length - 1);
  const i = Math.min(Math.floor(x), ramp.length - 2);
  return hexMix(ramp[i], ramp[i + 1], x - i);
}

/** The most classes a palette has colours for: some qualitative ones stop at eight. */
const mostClasses = name => Math.min(9, name in NINE ? 9 : Math.max(...Object.keys(colorbrewer[name])));

/** `n` colours of a palette: ColorBrewer's own choice for that many classes where it has one. */
function paletteColors(name, n) {
  const lists = colorbrewer[name];
  if (lists && lists[n]) return lists[n].slice();
  const all = NINE[name] || lists[Math.max(...Object.keys(lists))];
  return PALETTES[name] === "qualitative" ? all.slice(0, n) : sample(all, n);
}

/** Whether a target is coloured by the rule's threshold, or by yes and no. */
const byRule = (s, info) => info.kind === "boolean" || s.method === "rule";

/** The palette in use: the reader's choice, else one that suits the metric. */
const paletteOf = (s, info) => (byRule(s, info) ? s.diverging : s.palette || (info.better ? "Blues" : "YlOrBr"));

/** `n` colours from low to high, turned so that the "good" end is the palette's last colour. */
function sequentialRamp(s, info, n, name = paletteOf(s, info)) {
  const ramp = paletteColors(name, n);
  return (info.better === "low") !== s.reverse ? ramp.reverse() : ramp;
}

/** Six colours from fail to pass. */
function divergingRamp(s, name = s.diverging) {
  const ramp = paletteColors(name, 6);
  return s.reverse ? ramp.reverse() : ramp;
}

const passColor = s => divergingRamp(s)[5];
const failColor = s => divergingRamp(s)[0];

/* ---------- class breaks ---------- */

/** Values at the server's 101 percentiles (older stores lack them: fall back to their quantiles). */
const pcts = stats => stats.pcts || [stats.domain[0], ...stats.quantile, stats.domain[1]];

function cleanBreaks(bs, stats) {
  const [lo, hi] = stats.domain;
  const r = b => (stats.integer ? Math.round(b) : +b.toPrecision(6));
  return [...new Set(bs.map(r))].filter(b => b > lo && b <= hi).sort((a, b) => a - b);
}

function quantileBreaks(stats, k) {
  const p = pcts(stats);
  const at = q => p[Math.round(q * (p.length - 1))];
  let breaks = cleanBreaks(Array.from({ length: k - 1 }, (_, i) => at((i + 1) / k)), stats);
  if (breaks.length < Math.min(3, k - 1)) {
    // one value (often 0) dominates: it keeps its own class and the rest split the values above it
    const above = p.filter(v => v > p[0]);
    if (above.length) {
      const q = f => above[Math.round(f * (above.length - 1))];
      breaks = cleanBreaks([above[0], ...Array.from({ length: k - 2 }, (_, i) => q((i + 1) / (k - 1)))], stats);
    }
  }
  return breaks;
}

function logBreaks(stats, k) {
  const [lo, hi] = stats.domain;
  const top = Math.log1p(hi - lo);
  return cleanBreaks(Array.from({ length: k - 1 }, (_, i) => lo + Math.expm1((top * (i + 1)) / k)), stats);
}

/** Fisher-Jenks natural breaks over the percentile values (each stands for 1 % of the features). */
function jenksBreaks(stats, k) {
  const v = pcts(stats).slice().sort((a, b) => a - b);
  const n = v.length;
  if (n <= k) return cleanBreaks(v.slice(1), stats);
  const lower = Array.from({ length: n + 1 }, () => new Array(k + 1).fill(0));
  const cost = Array.from({ length: n + 1 }, () => new Array(k + 1).fill(Infinity));
  for (let j = 1; j <= k; j++) { lower[1][j] = 1; cost[1][j] = 0; }
  for (let l = 2; l <= n; l++) {
    let s1 = 0, s2 = 0, w = 0, var_ = 0;
    for (let m = 1; m <= l; m++) {
      const i3 = l - m + 1, val = v[i3 - 1];
      s2 += val * val; s1 += val; w++;
      var_ = s2 - (s1 * s1) / w;
      if (i3 > 1) {
        for (let j = 2; j <= k; j++) {
          if (cost[l][j] >= var_ + cost[i3 - 1][j - 1]) { lower[l][j] = i3; cost[l][j] = var_ + cost[i3 - 1][j - 1]; }
        }
      }
    }
    lower[l][1] = 1; cost[l][1] = var_;
  }
  const breaks = [];
  let idx = n;
  for (let j = k; j >= 2; j--) { idx = lower[idx][j] - 1; breaks.unshift(v[idx]); }
  return cleanBreaks(breaks, stats);
}

/**
 * How a numeric metric is coloured: stepped classes {breaks, colors} or, for the rank method,
 * continuous {stops, colors} interpolated between percentile values.
 */
function classify(info, stats, s) {
  if (!stats || !stats.domain) return { breaks: [], colors: [NODATA] };
  const [lo, hi] = stats.domain;
  const integer = !!stats.integer;

  if (s.method === "rule" && info.threshold !== null) {
    const t = info.threshold;
    // three classes either side of the rule threshold, which is always a break
    // "meets" means >= t for counts/percent and <= t for distances, so the break sits on the passing side
    const tBreak = info.better === "low" ? (integer ? t + 1 : t + 1e-9) : t;
    const below = [1 / 3, 2 / 3].map(f => lo + (t - lo) * f).map(b => (integer ? Math.ceil(b) : b)).filter(b => b < tBreak);
    const above = [1 / 3, 2 / 3].map(f => t + (hi - t) * f).map(b => (integer ? Math.ceil(b) : b)).filter(b => b > tBreak);
    const breaks = [...new Set([...below, tBreak, ...above])].sort((a, b) => a - b);
    const nBelow = breaks.filter(b => b <= tBreak).length;
    const nAbove = breaks.length + 1 - nBelow;
    const ramp = divergingRamp(s);
    const fail = ramp.slice(0, 3), pass = ramp.slice(3);
    const pick = (arr, k) => (k <= 0 ? [] : k <= arr.length ? arr.slice(0, k) : sample(arr, k));
    let colors;
    if (info.better === "low") colors = [...pick(pass.slice().reverse(), nBelow), ...pick(fail.slice().reverse(), nAbove)];
    else colors = [...(nBelow <= fail.length ? fail.slice(fail.length - nBelow) : sample(fail, nBelow)), ...pick(pass, nAbove)];
    return { breaks, colors, threshold: t };
  }

  if (s.method === "rank") {
    const ramp = sequentialRamp(s, info, mostClasses(paletteOf(s, info)));
    // stops every 5th percentile; colour position = rank, so skewed data still spans the ramp
    const p = pcts(stats);
    const stops = [], colors = [];
    for (let i = 0; i < p.length; i += Math.max(1, Math.round((p.length - 1) / 20))) {
      if (stops.length && p[i] <= stops[stops.length - 1]) continue;
      stops.push(p[i]);
      colors.push(rampAt(ramp, i / (p.length - 1)));
    }
    return stops.length > 1 ? { stops, colors, continuous: true } : { breaks: [], colors: [ramp[ramp.length - 1]] };
  }
  const k = Math.max(2, Math.min(mostClasses(paletteOf(s, info)), s.k));
  const breaks = s.method === "equal" ? cleanBreaks(Array.from({ length: k - 1 }, (_, i) => lo + ((hi - lo) * (i + 1)) / k), stats)
    : s.method === "log" ? logBreaks(stats, k)
      : s.method === "jenks" ? jenksBreaks(stats, k)
        : quantileBreaks(stats, k);
  return { breaks, colors: sequentialRamp(s, info, breaks.length + 1) };
}

function colorForValue(v, cls) {
  if (cls.continuous) {
    const { stops, colors } = cls;
    if (v <= stops[0]) return colors[0];
    for (let i = 1; i < stops.length; i++) {
      if (v <= stops[i]) return hexMix(colors[i - 1], colors[i], (v - stops[i - 1]) / (stops[i] - stops[i - 1]));
    }
    return colors[colors.length - 1];
  }
  let i = 0;
  while (i < cls.breaks.length && v >= cls.breaks[i]) i++;
  return cls.colors[Math.min(i, cls.colors.length - 1)];
}

/** MapLibre fill-color expression for a target (handles nulls, booleans and the brush). */
function colorExpression(info, stats, s) {
  const v = ["get", info.name];
  if (info.kind === "boolean") {
    const col = (val, c) => (s.hidden.has(String(val)) ? FILTERED : c);
    return ["case", ["==", v, true], col(true, passColor(s)), ["==", v, false], col(false, failColor(s)), col(null, NODATA)];
  }
  const cls = classify(info, stats, s);
  const num = ["to-number", v];
  let expr;
  if (cls.continuous) expr = ["interpolate", ["linear"], num, ...cls.stops.flatMap((b, i) => [b, cls.colors[i]])];
  else expr = cls.breaks.length ? ["step", num, cls.colors[0], ...cls.breaks.flatMap((b, i) => [b, cls.colors[i + 1]])] : cls.colors[0];
  if (s.range) {
    const [a, b] = s.range;
    const upperOp = s.rangeExclusiveUpper ? "<" : "<=";
    const preds = [];
    if (a !== null && Number.isFinite(a)) preds.push([">=", num, a]);
    if (b !== null && Number.isFinite(b)) preds.push([upperOp, num, b]);
    if (preds.length) expr = ["case", preds.length === 1 ? preds[0] : ["all", ...preds], expr, FILTERED];
  }
  return ["case", ["==", v, null], s.range ? FILTERED : NODATA, expr];
}

/** Tile URL of the satellite layer: the server paints pixels with the classes worked out here. */
function rasterUrl() {
  const s = state.satellite, { info } = drawn("satellite");
  const cls = classify(info, s.stats, s);
  const q = new URLSearchParams({
    c: cls.colors.map(c => c.slice(1)).join(","), b: (cls.continuous ? cls.stops : cls.breaks).join(","), m: cls.continuous ? "linear" : "step",
  });
  if (s.range) {
    const [lo, hi] = s.range;
    if (lo !== null) q.set("lo", lo);
    // whole numbers use a half-open top (see the brush), and the server's range includes its ends
    if (hi !== null) q.set("hi", s.rangeExclusiveUpper ? hi - 0.5 : hi);
  }
  return `${location.origin}/raster/${encodeURIComponent(info.name)}/{z}/{x}/{y}.png?${q}`;
}

/* ---------- map ---------- */

function baseStyle(key) {
  const b = BASEMAPS[key];
  const style = {
    version: 8,
    glyphs: "https://tiles.openfreemap.org/fonts/{fontstack}/{range}.pbf",
    sources: {},
    layers: [{ id: "paper", type: "background", paint: { "background-color": PAPER } }],
  };
  if (b.raster) {
    style.sources.basemap = { type: "raster", tiles: b.raster, tileSize: 256, attribution: b.attribution, maxzoom: b.maxzoom };
    style.layers.push({ id: "basemap", type: "raster", source: "basemap", paint: { "raster-saturation": b.saturation ?? -0.2, "raster-opacity": 0.9 } });
  }
  return b.style || style;
}

function dataSources() {
  const c = state.catalog;
  const b = drawn("buildings");
  const sources = {
    buildings: { type: "vector", tiles: [tileUrl("buildings", b.info && b.info.name)], minzoom: c.min_zoom.buildings, maxzoom: 16, promoteId: "id" },
  };
  if (state.units.layer) {
    const u = drawn("units");
    sources.units = { type: "vector", tiles: [tileUrl(state.units.layer, u.info && u.info.name)], minzoom: 0, maxzoom: 14, promoteId: "id" };
  }
  if (c.satellite) {
    sources.satellite = { type: "raster", tiles: [rasterUrl()], tileSize: 256, minzoom: 0, maxzoom: 15, bounds: c.satellite.bounds };
  }
  for (const layer of state.outlines) {
    if (c.layers[layer]) sources[`outline-${layer}`] = { type: "vector", tiles: [tileUrl(layer, null)], minzoom: 0, maxzoom: 14 };
  }
  if (c.parks) sources.parks = { type: "vector", tiles: [tileUrl("parks", null)], minzoom: 0, maxzoom: 14, promoteId: "id" };
  if (c.trees) sources.trees = { type: "vector", tiles: [tileUrl("trees", null)], minzoom: c.min_zoom.trees, maxzoom: 16 };
  return sources;
}

function treeRadius() {
  const lat = (state.catalog.bounds[1] + state.catalog.bounds[3]) / 2;
  // metres → pixels on MapLibre's 512 px world: px = m · 2^z / (78271.517 · cos φ)
  const k = z => 2 ** z / (78271.517 * Math.cos((lat * Math.PI) / 180));
  if (!state.catalog.trees.sized) return ["interpolate", ["linear"], ["zoom"], 14, 1.5, 18, 3];
  const r = ["coalesce", ["get", "radius_m"], 1.5];
  return ["interpolate", ["exponential", 2], ["zoom"], 14, ["max", 1, ["*", r, k(14)]], 22, ["*", r, k(22)]];
}

/** The paint that makes a target as opaque as its slider says: layer id -> properties. */
function opacityPaint(t) {
  const o = state[t].opacity;
  const line = Math.min(1, 2 * o); // the thin edges stay until the colours are nearly gone
  return {
    buildings: { "gp-buildings": { "fill-opacity": o }, "gp-buildings-line": { "line-opacity": 0.35 * line } },
    units: { "gp-units-fill": { "fill-opacity": o }, "gp-units-line": { "line-opacity": line } },
    satellite: { "gp-satellite": { "raster-opacity": o } },
  }[t];
}

function dataLayers() {
  const vis = on => (on ? "visible" : "none");
  const u = state.units;
  const [showBuildings, showAreas] = [state.show === "buildings", state.show === "areas"];
  const layers = [];
  if (state.catalog.satellite) {
    layers.push({
      id: "gp-satellite", type: "raster", source: "satellite", layout: { visibility: vis(state.show === "satellite") },
      paint: { "raster-resampling": "nearest", "raster-fade-duration": 0, ...opacityPaint("satellite")["gp-satellite"] },
    });
  }
  if (state.units.layer) {
    const d = drawn("units");
    layers.push({
      id: "gp-units-fill", type: "fill", source: "units", "source-layer": "features",
      layout: { visibility: vis(showAreas) },
      paint: {
        "fill-color": u.stats && d.info ? colorExpression(d.info, u.stats, u) : NODATA,
        ...opacityPaint("units")["gp-units-fill"],
      },
    });
  }
  if (state.catalog.parks) {
    const pv = { visibility: vis(state.parks.visible) };
    const used = ["==", ["get", "used"], true];
    layers.push(
      {
        id: "gp-parks", type: "fill", source: "parks", "source-layer": "features", layout: pv,
        paint: { "fill-color": PARK, "fill-opacity": ["case", used, 0.35, 0.08] }
      },
      {
        id: "gp-parks-line", type: "line", source: "parks", "source-layer": "features", layout: pv, filter: used,
        paint: { "line-color": PARK_LINE, "line-width": ["interpolate", ["linear"], ["zoom"], 10, 0.8, 16, 2] }
      },
      {
        id: "gp-parks-small", type: "line", source: "parks", "source-layer": "features", layout: pv, filter: ["!", used],
        paint: { "line-color": PARK, "line-width": 1, "line-dasharray": [2, 1.5], "line-opacity": 0.8 }
      },
    );
  }
  const b = drawn("buildings");
  layers.push(
    {
      id: "gp-buildings", type: "fill", source: "buildings", "source-layer": "features",
      layout: { visibility: vis(showBuildings) },
      paint: {
        "fill-color": state.buildings.stats && b.info ? colorExpression(b.info, state.buildings.stats, state.buildings) : NODATA,
        ...opacityPaint("buildings")["gp-buildings"],
      },
    },
    {
      id: "gp-buildings-line", type: "line", source: "buildings", "source-layer": "features", minzoom: 16,
      layout: { visibility: vis(showBuildings) },
      paint: { "line-color": INK, "line-width": 0.5, ...opacityPaint("buildings")["gp-buildings-line"] },
    },
  );
  if (state.units.layer) {
    layers.push({
      id: "gp-units-line", type: "line", source: "units", "source-layer": "features",
      layout: { visibility: vis(showAreas) },
      paint: { "line-color": PAPER, "line-width": 0.8, ...opacityPaint("units")["gp-units-line"] },
    });
  }
  // boundary lines: census levels solid (coarser = heavier), grids thin and dashed
  const census = unitLayerNames().filter(k => !GRID_RE.test(k));
  for (const layer of state.outlines) {
    if (!state.catalog.layers[layer]) continue;
    const grid = GRID_RE.test(layer);
    const rank = census.indexOf(layer);
    const width = grid ? 0.7 : Math.max(0.8, 2.6 - 0.7 * rank);
    layers.push({
      id: `gp-outline-${layer}`, type: "line", source: `outline-${layer}`, "source-layer": "features",
      paint: grid
        ? { "line-color": GRID_LINE, "line-width": width, "line-dasharray": [3, 2], "line-opacity": 0.75 }
        : { "line-color": INK, "line-width": ["interpolate", ["linear"], ["zoom"], 10, width * 0.7, 16, width * 1.3], "line-opacity": 0.85 },
    });
  }
  if (state.catalog.trees) {
    const t = state.catalog.trees;
    layers.push({
      id: "gp-trees", type: "circle", source: "trees", "source-layer": "features",
      layout: { visibility: vis(state.trees.visible) },
      paint: {
        "circle-radius": treeRadius(),
        "circle-color": t.has_height ? ["interpolate", ["linear"], ["coalesce", ["get", "height"], 8], 3, "#a1d76a", 12, "#4d9221", 25, "#1b4314"] : "#4d9221",
        "circle-opacity": 0.55,
        "circle-stroke-color": "#1b4314",
        "circle-stroke-width": ["interpolate", ["linear"], ["zoom"], 14, 0, 17, 0.6],
        "circle-stroke-opacity": 0.7,
      },
    });
  }
  const sel = state.selected;
  for (const [id, src] of [["gp-selected-building", "buildings"], ["gp-selected-unit", "units"]]) {
    if (src === "units" && !state.units.layer) continue;
    const match = sel && (src === "buildings" ? sel.layer === "buildings" : sel.layer === state.units.layer) ? sel.id : "";
    layers.push({
      id, type: "line", source: src, "source-layer": "features",
      filter: ["==", ["to-string", ["coalesce", ["id"], ["get", "id"]]], String(match)],
      paint: { "line-color": INK, "line-width": 2.5 },
    });
  }
  return layers;
}

let map;

function applyStyle() {
  const transformStyle = (_prev, next) => ({
    ...next,
    sources: { ...next.sources, ...dataSources() },
    layers: [...next.layers, ...dataLayers()],
  });
  map.setStyle(baseStyle(state.basemap), { transformStyle, diff: false });
}

function refreshLayer(which) {
  // cheap paint/visibility updates without reloading the style
  if (!map.isStyleLoaded()) return map.once("idle", () => refreshLayer(which));
  for (const layer of dataLayers()) {
    if (!map.getLayer(layer.id)) continue;
    if (which && !layer.id.includes(which)) continue;
    for (const [k, v] of Object.entries(layer.paint || {})) map.setPaintProperty(layer.id, k, v);
    for (const [k, v] of Object.entries(layer.layout || {})) map.setLayoutProperty(layer.id, k, v);
    if (layer.filter) map.setFilter(layer.id, layer.filter);
  }
}

/** Repaint a target's layer and redraw its legend and colour controls. */
function restyle(t) {
  if (t === "satellite") map.getSource("satellite")?.setTiles([rasterUrl()]);
  else refreshLayer(t);
  renderPanel();
  saveView();
}

/* ---------- metric switching ---------- */

const metricReq = { buildings: 0, units: 0, satellite: 0 };
let detailsReq = 0;

/** Give a target a metric and its statistics. False when a later choice overtook this one. */
async function loadMetric(t, metric, beforeStats) {
  const reqId = ++metricReq[t];
  const s = state[t];
  s.metric = metric;
  s.range = null;
  s.hidden = new Set();
  const d = drawn(t);
  // a flag's gradient centres on its threshold, like the park distance in rule mode
  if (d.flag) s.method = "rule";
  if (s.method === "rule" && (!d.info || d.info.threshold === null)) s.method = "quantile";
  beforeStats?.(d);
  const [stats, flagStats] = await Promise.all([statsFor(d.layer, d.info && d.info.name), d.flag ? statsFor(d.layer, d.flag.name) : null]);
  if (reqId !== metricReq[t]) return false;
  s.stats = stats;
  s.flagStats = flagStats;
  return true;
}

async function setMetric(t, metric) {
  const ready = await loadMetric(t, metric, d => {
    renderPicker();
    // switch tiles before awaiting the stats: tiles requested meanwhile (e.g. while panning)
    // would otherwise come from the old URL and lack the new metric
    if (t !== "satellite" && d.info) map.getSource(t)?.setTiles([tileUrl(d.layer, d.info.name)]);
  });
  if (ready) restyle(t);
}

async function setLevel(layer) {
  const kept = metricsOf(layer).some(m => m.name === state.units.metric && !m.hidden);
  state.units.layer = layer;
  hideDetails();
  if (!await loadMetric("units", kept ? state.units.metric : defaultMetric(layer), renderPicker)) return;
  applyStyle();
  renderPanel();
  saveView();
}

function setShow(show) {
  state.show = show;
  hideDetails();
  renderShow();
  refreshLayer();
  saveView();
}

function renderPicker() {
  const t = shownTarget(), layer = layerOf(t);
  metricPicker($("metric-picker"), layer ? grouped(metricsOf(layer)) : [], state[t].metric, m => setMetric(t, m));
}

function defaultMetric(layer) {
  const ms = metricsOf(layer).filter(m => !m.hidden).map(m => m.name);
  const prefs = ["meets_3_30_300", "pct_meets_3_30_300"];
  return prefs.find(p => ms.includes(p)) || ms.find(m => /tree_count_\d+m$/.test(m)) || ms.find(m => m === "canopy_cover") || ms[0] || null;
}

/* ---------- sidebar panels: colour controls + legend per target ---------- */

function el(tag, attrs = {}, text) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e[k] = v;
    else e.setAttribute(k, v);
  }
  if (text !== undefined) e.textContent = text;
  return e;
}

function selectOf(options, value, onchange, attrs = {}) {
  const sel = el("select", attrs);
  for (const [v, label, group] of options) {
    let parent = sel;
    if (group) parent = sel.querySelector(`optgroup[label="${group}"]`) || sel.appendChild(el("optgroup", { label: group }));
    parent.append(new Option(label, v, false, v === value));
  }
  sel.onchange = () => onchange(sel.value);
  return sel;
}

function rampPreview(colors) {
  const bar = el("div", { class: "ramp-preview" });
  for (const c of colors) { const sw = el("span"); sw.style.background = c; bar.append(sw); }
  return bar;
}

/** How opaque the coloured layer is. Moving it repaints the map only, so the slider keeps its place. */
function opacityControl(t) {
  const s = state[t];
  const row = el("div", { class: "opacity" });
  const shown = el("output", { for: "opacity" });
  const slider = el("input", { type: "range", id: "opacity", min: 0, max: 100, step: 5, value: Math.round(100 * s.opacity) });
  const tell = () => {
    shown.textContent = percent(+slider.value, 0);
    slider.setAttribute("aria-valuetext", shown.textContent);
  };
  slider.oninput = () => {
    s.opacity = slider.value / 100;
    tell();
    for (const [id, paint] of Object.entries(opacityPaint(t))) {
      if (map.getLayer(id)) for (const [k, v] of Object.entries(paint)) map.setPaintProperty(id, k, v);
    }
  };
  slider.onchange = saveView;
  tell();
  row.append(el("label", { class: "label", for: "opacity" }, T("ui.opacity")), slider, shown);
  return row;
}

/** The legend and colour controls of the layer being shown. */
function renderPanel() {
  const t = shownTarget();
  const panel = $("panel");
  const focused = panel.contains(document.activeElement) && document.activeElement.id;
  panel.innerHTML = "";
  const s = state[t];
  const { base, flag, info } = drawn(t);
  if (!base) return;

  if (base.kind === "boolean" && base.gradient) {
    const seg = el("div", { class: "seg" });
    for (const [view, label] of [["gradient", T("ui.view.gradient")], ["flag", T("ui.view.flag")]]) {
      seg.append(el("button", { type: "button", class: s.view === view ? "on" : "", onclick: () => { s.view = view; setMetric(t, s.metric); } }, label));
    }
    panel.append(seg);
  }
  const legend = el("div", { class: "legend" });
  // the metric drawn, which for a rule flag in gradient view is the one it tests
  const title = el("p", { class: "legend-title" });
  title.append(explained(el("span", {}, info.label), info));
  legend.append(title);
  if (flag && s.flagStats) legend.append(passFail(s.flagStats, s));
  if (s.stats) legend.append(info.kind === "boolean" ? categories(t) : histogramBlock(t, info));
  if (t === "buildings" && map && map.getZoom() < state.catalog.min_zoom.buildings) {
    legend.append(el("p", { class: "note" }, T("ui.zoom_in", { zoom: state.catalog.min_zoom.buildings })));
  }
  const colours = el("details");
  colours.open = state.coloursOpen;
  colours.ontoggle = () => { state.coloursOpen = colours.open; };
  colours.append(el("summary", {}, T("ui.colours_and_classes")), styleControls(t, info));
  panel.append(legend, opacityControl(t), colours);
  if (focused) $(focused)?.focus(); // drawing the panel again must not lose the keyboard's place
}

function styleControls(t, info) {
  const s = state[t];
  const grid = el("div", { class: "style-grid" });
  const boolean = info.kind === "boolean";
  const rule = byRule(s, info), current = paletteOf(s, info), most = mostClasses(current);

  grid.append(el("span", { class: "label", id: "palette-label" }, T("ui.palette")));
  const picker = el("div", { id: "palette-picker" });
  // shown the way they would be drawn: turned round for a metric where low is good
  const drawnAs = p => (rule ? divergingRamp(s, p) : sequentialRamp(s, info, mostClasses(p), p));
  listPicker(picker, Object.entries(PALETTES).map(([p, group]) => ({ name: p, label: p, group: T(`ui.palette.${group}`), colors: drawnAs(p) })), current, p => {
    if (rule) s.diverging = p; else s.palette = p;
    restyle(t);
  }, "palette");
  const flip = el("button", { type: "button", id: "flip", class: "flip" + (s.reverse ? " on" : ""), "aria-pressed": s.reverse, title: T("ui.reverse.title"), onclick: () => { s.reverse = !s.reverse; restyle(t); } }, T("ui.reverse"));
  grid.append(picker, flip);
  if (PALETTES[current] === "qualitative" && !boolean) grid.append(el("p", { class: "method-note" }, T("ui.palette.qualitative.note")));

  if (!boolean) {
    grid.append(el("span", { class: "label" }, T("ui.classes")));
    const methods = METHODS.filter(m => m !== "rule" || info.threshold !== null);
    grid.append(selectOf(methods.map(m => [m, T(`ui.method.${m}`)]), s.method, v => { s.method = v; s.range = null; restyle(t); }, { id: "classification", "aria-label": T("ui.classification") }));
    const ks = [3, 4, 5, 6, 7, 8, 9].filter(k => k <= most).map(k => [String(k), `${k}`]);
    const ksel = selectOf(ks, String(Math.min(s.k, most)), v => { s.k = +v; restyle(t); }, { id: "class-count", class: "k", "aria-label": T("ui.class_count"), title: T("ui.class_count") });
    ksel.disabled = s.method === "rule" || s.method === "rank";
    grid.append(ksel);
    grid.append(el("p", { class: "method-note" }, s.method === "rule"
      ? T(info.better === "low" ? "ui.split.low" : "ui.split.high", { value: fmt(info.threshold, info) }) : T(`ui.method.${s.method}.note`)));
  }
  return grid;
}

function passFail(stats, s) {
  const row = el("div", { class: "passfail" });
  const n = stats.true + stats.false;
  const share = percent(n ? (100 * stats.true) / n : 0, 0);
  row.innerHTML = `<span class="swatch" style="background:${passColor(s)}"></span><span>${T("ui.count_share", { name: T("ui.meets"), n: num(stats.true), share })}</span>
    <span class="swatch" style="background:${failColor(s)}"></span><span>${T("ui.count", { name: T("ui.not_meets"), n: num(stats.false) })}</span>`;
  return row;
}

function categories(t) {
  const s = state[t];
  const cats = el("div", { class: "cats" });
  for (const [key, label, color, n] of [["true", T("ui.meets"), passColor(s), s.stats.true], ["false", T("ui.not_meets"), failColor(s), s.stats.false], ["null", T("ui.no_data"), NODATA, s.stats.null]]) {
    if (!n && key === "null") continue;
    const row = el("div", { class: "cat" + (s.hidden.has(key) ? " off" : ""), title: T("ui.fade") });
    row.innerHTML = `<span class="swatch" style="background:${color}"></span><span>${label}</span><span>${num(n)}</span>`;
    row.onclick = () => { s.hidden.has(key) ? s.hidden.delete(key) : s.hidden.add(key); restyle(t); };
    cats.append(row);
  }
  return cats;
}

/**
 * Histogram bins in value space. Linear scales use the server's exact counts; the log
 * method redraws them on a log axis from the percentiles, so counts there are estimates.
 */
function bins(stats, method) {
  const [lo, hi] = stats.domain;
  const n = stats.n - stats.null;
  if (method !== "log" || !stats.pcts) {
    const w = (hi - lo) / stats.hist.length;
    return { exact: true, scale: v => (v - lo) / (hi - lo), bins: stats.hist.map((c, i) => ({ x0: lo + i * w, x1: lo + (i + 1) * w, count: c })) };
  }
  const top = Math.log1p(hi - lo), N = 30;
  const p = stats.pcts;
  const cdf = x => {
    if (x <= p[0]) return 0;
    if (x >= p[p.length - 1]) return 1;
    let i = 1;
    while (p[i] < x) i++;
    const span = p[i] - p[i - 1];
    return (i - 1 + (span ? (x - p[i - 1]) / span : 1)) / (p.length - 1);
  };
  const edge = i => lo + Math.expm1((top * i) / N);
  return {
    exact: false,
    scale: v => Math.log1p(Math.max(0, v - lo)) / top,
    bins: Array.from({ length: N }, (_, i) => ({ x0: edge(i), x1: edge(i + 1), count: Math.round(n * (cdf(edge(i + 1)) - cdf(edge(i)))) })),
  };
}

function histogramBlock(t, info) {
  const s = state[t];
  const wrap = el("div");
  if (!s.stats.domain) { wrap.append(el("p", { class: "note" }, T("ui.no_values"))); return wrap; }
  const B = bins(s.stats, s.method);
  const cls = classify(info, s.stats, s);
  const NS = "http://www.w3.org/2000/svg";
  const W = 280, H = 64, top = 4, base = 44;
  const svg = document.createElementNS(NS, "svg");
  svg.setAttribute("class", "hist");
  svg.setAttribute("viewBox", `0 0 ${W} ${H}`);
  svg.setAttribute("preserveAspectRatio", "none");
  const add = (tag, attrs) => {
    const e = document.createElementNS(NS, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    svg.append(e);
    return e;
  };
  const x = v => B.scale(v) * W;
  const [lo, hi] = s.stats.domain;
  const n = B.bins.length;
  const bw = W / n;
  const max = Math.max(...B.bins.map(b => b.count), 1);
  const inRange = b => {
    if (!s.range) return true;
    const mid = (b.x0 + b.x1) / 2;
    const [a, c] = s.range;
    if (a !== null && mid < a) return false;
    if (c !== null && (s.rangeExclusiveUpper ? mid >= c : mid > c)) return false;
    return true;
  };
  B.bins.forEach((b, i) => {
    const h = b.count ? Math.max(1, (Math.sqrt(b.count) / Math.sqrt(max)) * (base - top)) : 0;
    const on = inRange(b);
    add("rect", { x: i * bw + 0.5, y: base - h, width: Math.max(bw - 1, 0.5), height: h, fill: on ? colorForValue((b.x0 + b.x1) / 2, cls) : FILTERED, stroke: on ? "rgba(29,29,27,.35)" : "none", "stroke-width": 0.5 });
  });
  add("line", { class: "axis", x1: 0, x2: W, y1: base + 0.5, y2: base + 0.5 });
  for (const b of cls.breaks || []) if (b > lo && b < hi) add("line", { class: "axis", x1: x(b), x2: x(b), y1: base, y2: base + 4 });
  const showT = info.threshold !== null && info.threshold > lo && info.threshold < hi;
  if (showT) add("line", { class: "threshold", x1: x(info.threshold), x2: x(info.threshold), y1: top - 4, y2: base + 4 });
  const label = (v, anchor, xx) => { add("text", { x: xx, y: H - 4, "text-anchor": anchor }).textContent = tick(v, info); };
  label(lo, "start", 0);
  label(s.stats.integer && B.exact ? hi - (hi - lo) / n : hi, "end", W);
  if (showT && x(info.threshold) > 30 && x(info.threshold) < W - 30) label(info.threshold, "middle", x(info.threshold));

  // brush: drag across bins to keep only that value range
  let start = null;
  const binAt = ev => {
    const r = svg.getBoundingClientRect();
    return Math.max(0, Math.min(n - 1, Math.floor(((ev.clientX - r.left) / r.width) * n)));
  };
  svg.addEventListener("pointerdown", ev => { start = binAt(ev); svg.setPointerCapture(ev.pointerId); });
  svg.addEventListener("pointercancel", () => { start = null; });
  svg.addEventListener("pointerup", ev => {
    if (start === null) return;
    const [i, j] = [Math.min(start, binAt(ev)), Math.max(start, binAt(ev))];
    start = null;
    // the end bins also hold the outliers beyond the 0.5-99.5 % domain; null marks an
    // unbounded end so MapLibre never receives non-JSON ±Infinity, and integer bins use
    // half-open upper bounds [x0, x1) so clicking [0, 1) selects 0 without 1.
    if (i === 0 && j === n - 1) {
      s.range = null;
      s.rangeExclusiveUpper = false;
    } else {
      s.range = [i === 0 ? null : B.bins[i].x0, j === n - 1 ? null : B.bins[j].x1];
      s.rangeExclusiveUpper = Boolean(s.stats.integer && B.exact && j < n - 1);
    }
    restyle(t);
  });
  wrap.append(svg);

  const foot = el("div", { class: "legend-foot" });
  const valid = s.stats.n - s.stats.null;
  const { counted } = Object.values(SHOW).find(x => x.target === t);
  if (s.range) {
    const shown = B.bins.filter(inRange).reduce((a, b) => a + b.count, 0);
    foot.append(el("span", {}, T(B.exact ? "ui.shown" : "ui.shown_about", { n: num(shown), total: num(valid) })));
    foot.append(el("a", { onclick: () => { s.range = null; restyle(t); } }, T("ui.clear")));
  } else {
    foot.append(el("span", {}, T("ui.count", { name: T(counted), n: num(valid) })
      + (s.stats.null ? ` · ${T("ui.count", { name: T("ui.no_data"), n: num(s.stats.null) })}` : "")));
    foot.append(el("span", {}, T("ui.drag")));
  }
  wrap.append(foot);
  return wrap;
}

function renderParksLegend() {
  const box = $("parks-legend");
  box.innerHTML = "";
  const p = state.catalog.parks;
  if (!p || !state.parks.visible) return;
  const counted = p.min_area_ha ? T("ui.parks.counted_min", { min: num(p.min_area_ha) }) : T("ui.parks.counted");
  box.innerHTML = `<div class="cats">
    <div class="cat"><span class="swatch" style="background:${PARK};opacity:.55;border:1.5px solid ${PARK_LINE}"></span><span>${counted}</span><span>${num(p.used)}</span></div>
    ${p.count > p.used ? `<div class="cat"><span class="swatch dashed" style="border-color:${PARK}"></span><span>${T("ui.parks.not_counted")}</span><span>${num(p.count - p.used)}</span></div>` : ""}
  </div>`;
}

/* ---------- study-area summary ---------- */

function renderSummary() {
  const sm = state.catalog.summary;
  const box = $("summary");
  if (!sm) return;
  box.hidden = false;
  // on a phone the card would cover most of the map, so it starts folded
  const pref = loadPref("summaryCollapsed");
  const collapsed = pref === undefined ? window.innerWidth <= 720 : pref === true;
  box.classList.toggle("collapsed", collapsed);
  const figures = [[T("ui.buildings"), num(sm.buildings)]];
  if (sm.trees !== null) figures.push([T("ui.trees"), num(sm.trees)]);
  if (sm.parks) figures.push([T("ui.summary.parks"), T("ui.of", { n: num(sm.parks.used), total: num(sm.parks.count) })]);
  if (sm.canopy_cover) {
    const cc = sm.canopy_cover;
    figures.push([cc.label, fmt(cc.value, { kind: "percent" }), cc]);
  }
  for (const m of sm.medians) figures.push([T("ui.summary.median", { metric: m.label }), fmt(m.value, m), m]);

  const share = st => (st && st.true + st.false ? (100 * st.true) / (st.true + st.false) : null);
  // with both "3" metrics, the rule is shown under each (the one Merge's meets_3 used first)
  const metrics = T3_METRICS.filter(m => sm.rule[`meets_3_${m}`]);
  const both = metrics.length === 2;
  if (both && sm.t3_metric === "visibility") metrics.reverse();
  const heads = both && metrics.every(m => sm.rule[`meets_3_30_300_${m}`])
    ? metrics.map(m => [T(`ui.summary.with_${m}`), `meets_3_30_300_${m}`, m === sm.t3_metric])
    : [[T("ui.summary.meeting"), "meets_3_30_300", true]];
  const threes = both ? metrics.map(m => ["3", `meets_3_${m}`, T(`ui.part.${m}`)]) : [["3", "meets_3", T("ui.part.trees")]];
  const crit = [...threes, ["30", "meets_30", T("ui.part.canopy")], ["300", "meets_300", T("ui.part.park")]].filter(([, f]) => sm.rule[f]);

  const fold = T(collapsed ? "ui.summary.expand" : "ui.summary.collapse");
  box.innerHTML = `<h2><span>${T("ui.study_area")}</span><button type="button" class="toggle" id="summary-toggle" aria-expanded="${!collapsed}"
    title="${fold}" aria-label="${fold}">${collapsed ? "+" : "−"}</button></h2>
    <div class="summary-body"><div class="sub"></div><dl class="figures"></dl>${crit.length ? `<div class="rule"></div>` : ""}</div>`;
  box.querySelector(".sub").textContent = state.catalog.study_area_name;
  const dl = box.querySelector(".figures");
  for (const [k, v, metric] of figures) {
    const dt = el("dt");
    dt.append(explained(el("span", {}, k), metric));
    dl.append(dt, el("dd", {}, v));
  }
  if (crit.length) {
    const r = box.querySelector(".rule");
    if (heads.length > 1) r.append(el("div", { class: "rule-title" }, T("ui.summary.meeting_rule")));
    for (const [label, flag, main] of heads) {
      const pct = share(sm.rule[flag]);
      const head = el("div", { class: main ? "rule-head" : "rule-head alt" });
      if (heads.length > 1 && main) head.title = T("ui.summary.main");
      head.append(explained(el("span", {}, label), metricInfo("buildings", flag)), el("strong", {}, pct === null ? "—" : percent(pct)));
      r.append(head);
    }
    const bars = el("div", { class: "bars" });
    for (const [part, f, what] of crit) {
      const pct = share(sm.rule[f]);
      const bar = el("div", { class: "bar", title: T("ui.summary.with_result", { n: num(sm.rule[f].true), total: num(sm.rule[f].true + sm.rule[f].false) }) });
      const fillEl = el("i");
      fillEl.style.width = `${pct ?? 0}%`;
      bar.append(fillEl);
      const name = el("span");
      name.append(explained(el("span", {}, `${part} · ${what}`), metricInfo("buildings", f)));
      bars.append(name, bar, el("span", { class: "pct" }, pct === null ? "—" : percent(pct)));
    }
    r.append(bars);
  }
  $("summary-toggle").onclick = () => { savePref("summaryCollapsed", !collapsed); renderSummary(); };
}

/* ---------- collapsible sidebar ---------- */

function setSidebar(collapsed, save = true) {
  document.body.classList.toggle("sidebar-collapsed", collapsed);
  const b = $("sidebar-toggle");
  const what = T(collapsed ? "ui.sidebar.show" : "ui.sidebar.hide");
  b.textContent = collapsed ? "›" : "‹";
  b.title = what;
  b.setAttribute("aria-label", what);
  b.setAttribute("aria-expanded", String(!collapsed));
  if (save) savePref("sidebarCollapsed", collapsed);
  // the map container changed size
  if (map) map.resize();
}

/* ---------- details ---------- */

async function showDetails(feature) {
  const reqId = ++detailsReq;
  const layerId = feature.layer.id;
  const body = $("details-body");
  if (layerId === "gp-parks") {
    const p = feature.properties;
    state.selected = null;
    const min = state.catalog.parks.min_area_ha;
    body.innerHTML = `<h3></h3><div class="sub">${T("ui.park")}</div><table></table>`;
    body.querySelector("h3").textContent = p.name || T("ui.park.unnamed");
    const rows = [[T("ui.park.size"), p.area_ha != null ? `${fixed(+p.area_ha, 2)} ha` : "—"],
    [T("ui.park.counted"), p.used === true || p.used === "true" ? T("ui.yes") : +p.area_ha < min ? T("ui.park.too_small", { min: num(min) }) : T("ui.no")]];
    body.querySelector("table").innerHTML = rows.map(([k, v]) => `<tr><td>${k}</td><td>${v}</td></tr>`).join("");
  } else if (layerId === "gp-trees") {
    const p = feature.properties;
    state.selected = null;
    body.innerHTML = `<h3>${T("ui.tree")}</h3><div class="sub">${T("ui.tree.source")}</div><table></table>`;
    const rows = [[T("ui.tree.crown_radius"), p.radius_m != null ? `${fixed(+p.radius_m, 1)} m` : "—"], [T("ui.tree.height"), p.height != null ? `${fixed(+p.height, 1)} m` : "—"]];
    body.querySelector("table").innerHTML = rows.map(([k, v]) => `<tr><td>${k}</td><td>${v}</td></tr>`).join("");
  } else {
    const isBuilding = layerId.startsWith("gp-buildings");
    const layer = isBuilding ? "buildings" : state.units.layer;
    const id = String(feature.id ?? feature.properties.id);
    state.selected = { layer, id };
    const data = await getJSON(`/api/feature/${encodeURIComponent(layer)}/${encodeURIComponent(id)}`);
    if (!data || reqId !== detailsReq) return;
    const metrics = metricsOf(layer);
    const current = isBuilding ? state.buildings.metric : state.units.metric;
    const metricNames = new Set(metrics.map(m => m.name));
    const label = k => (state.catalog.layers[k] ? state.catalog.layers[k].label : k);
    // unit codes, shown with their level label and name (columns.geo_level_labels / geo_level_names)
    const codes = Object.keys(data).filter(k => k !== "id" && k !== "name" && !k.startsWith("name:") && !metricNames.has(k) && data[k] !== null);
    metricDetails(isBuilding ? T("ui.building.title", { id }) : `${label(layer)} ${data.name || id}`,
      codes.map(k => `${label(k)} ${data["name:" + k] ?? data[k]}`).join(" · ") || T(isBuilding ? "ui.building" : "ui.area"),
      metrics, data, current);
  }
  openDetails();
}

/** Fill the pop-up with a place's values under the same headings as the metric list. */
function metricDetails(title, sub, metrics, data, current) {
  const body = $("details-body");
  body.replaceChildren(el("h3", {}, title), el("div", { class: "sub" }, sub));
  const tables = shown => {
    const out = [];
    let group = null;
    for (const m of shown) {
      if (m.group !== group) { group = m.group; out.push(el("h4", { class: "group" }, group), el("table")); }
      const tr = el("tr", { class: m.name === current ? "current" : "" }), name = el("td");
      name.append(explained(el("span", {}, m.label), m));
      tr.append(name, el("td", {}, fmt(data[m.name], m)));
      out[out.length - 1].append(tr);
    }
    return out;
  };
  const all = grouped(metrics);
  body.append(...tables(all.filter(m => !m.hidden)));
  const hidden = all.filter(m => m.hidden && data[m.name] !== null && data[m.name] !== undefined);
  if (hidden.length) {
    const more = el("details");
    const table = el("table");
    for (const m of hidden) {
      const tr = el("tr"), name = el("td");
      name.append(explained(el("span", {}, m.label), m));
      tr.append(name, el("td", {}, fmt(data[m.name], m)));
      table.append(tr);
    }
    more.append(el("summary", {}, T("ui.more_figures")), table);
    body.append(more);
  }
}

function openDetails() {
  const details = $("details");
  details.hidden = false;
  details.scrollTop = 0;
  // keep the popup clear of the summary card above it
  const summary = $("summary");
  details.style.maxHeight = !summary.hidden && window.innerWidth > 720
    ? `${Math.max(160, window.innerHeight - summary.getBoundingClientRect().bottom - 24)}px`
    : "";
  refreshLayer("selected");
}

async function showPixel({ lng, lat }) {
  const reqId = ++detailsReq;
  const data = await getJSON(`/api/pixel/${lng.toFixed(6)}/${lat.toFixed(6)}`);
  if (reqId !== detailsReq) return;
  if (!data) return hideDetails();
  state.selected = null;
  metricDetails(T("ui.pixel.title"), `${lat.toFixed(5)}, ${lng.toFixed(5)}`, metricsOf("satellite"), data, state.satellite.metric);
  openDetails();
}

function hideDetails() {
  detailsReq++;
  $("details").hidden = true;
  state.selected = null;
  refreshLayer("selected");
}

/* ---------- controls ---------- */

/** Draw the Show switch, and the controls of the layer it is on. */
function renderShow() {
  for (const b of $("show").querySelectorAll("button")) {
    const on = b.dataset.value === state.show;
    b.classList.toggle("on", on);
    b.setAttribute("aria-pressed", String(on));
  }
  $("show-note").textContent = T(SHOW[state.show].note) + (state.catalog.satellite ? "" : ` ${T("ui.note.no_satellite")}`);
  $("level-row").hidden = state.show !== "areas";
  renderPicker();
  renderPanel();
}

function buildControls() {
  const c = state.catalog;
  $("area-name").textContent = c.study_area_name;

  for (const e of document.querySelectorAll("[data-text]")) e.textContent = T(e.dataset.text);
  for (const e of document.querySelectorAll("[data-name]")) { e.title = T(e.dataset.name); e.setAttribute("aria-label", e.title); }
  const languages = $("language");
  for (const [code, name] of Object.entries(c.languages)) {
    const option = new Option(name, code, false, code === c.language);
    option.lang = code;
    languages.append(option);
  }
  languages.onchange = () => setLanguage(languages.value);

  // basemap
  const bm = $("basemap");
  for (const [key, b] of Object.entries(BASEMAPS)) bm.append(new Option(b.text ? T(b.text) : b.label, key, false, key === state.basemap));
  bm.onchange = () => { state.basemap = bm.value; saveView(); applyStyle(); };

  // what to colour
  const unitLayers = unitLayerNames();
  const available = { buildings: true, areas: unitLayers.length > 0, satellite: !!c.satellite };
  for (const b of $("show").querySelectorAll("button")) {
    b.disabled = !available[b.dataset.value];
    b.onclick = () => setShow(b.dataset.value);
  }
  const lsel = $("unit-layer");
  for (const k of unitLayers) lsel.append(new Option(c.layers[k].label, k, false, k === state.units.layer));
  lsel.onchange = () => setLevel(lsel.value);

  // boundary outlines, any number of unit layers at once
  const ol = $("outlines");
  for (const k of unitLayers) {
    const row = el("label", { class: "row" });
    const box = el("input", { type: "checkbox" });
    box.checked = state.outlines.has(k);
    box.onchange = e => { e.target.checked ? state.outlines.add(k) : state.outlines.delete(k); applyStyle(); saveView(); };
    row.append(box, el("span", {}, c.layers[k].label));
    ol.append(row);
  }
  if (!unitLayers.length) $("outlines-controls").hidden = true;

  // parks
  const pbox = $("show-parks");
  pbox.checked = state.parks.visible;
  if (!c.parks) {
    pbox.disabled = true;
    $("parks-row").classList.add("disabled");
    $("parks-note").textContent = `· ${T("ui.not_available")}`;
  } else {
    $("parks-note").textContent = `· ${T("ui.parks.note", { n: num(c.parks.used) })}`;
    pbox.onchange = e => { state.parks.visible = e.target.checked; refreshLayer("parks"); renderParksLegend(); saveView(); };
  }

  // trees
  const tbox = $("show-trees");
  tbox.checked = state.trees.visible;
  if (!c.trees) {
    tbox.disabled = true;
    $("trees-row").classList.add("disabled");
    $("trees-row").title = T("ui.no_trees");
    $("trees-note").textContent = `· ${T("ui.not_available")}`;
  } else {
    $("trees-note").textContent = `· ${T(c.trees.sized ? "ui.trees.sized" : "ui.trees.dots")}`;
    tbox.onchange = e => { state.trees.visible = e.target.checked; refreshLayer("trees"); saveView(); };
  }
  const layers = $("map-layers");
  layers.open = loadPref("mapLayersOpen") === true;
  layers.ontoggle = () => savePref("mapLayersOpen", layers.open);
  $("sidebar-toggle").onclick = () => setSidebar(!document.body.classList.contains("sidebar-collapsed"));
  $("details-close").onclick = hideDetails;
  document.addEventListener("keydown", e => { if (e.key === "Escape") hideDetails(); });
}

/* ---------- persistence (per browser; best effort) ---------- */

const VIEW_KEY = "verdance-viz-view-2"; // -2: views from before the Show switch are not carried over
const STYLE_KEYS = ["method", "k", "palette", "diverging", "reverse", "view", "opacity"];

function readStore() {
  try { return JSON.parse(localStorage.getItem(VIEW_KEY) || "null") || {}; } catch (_) { return {}; }
}
function writeStore(obj) {
  try { localStorage.setItem(VIEW_KEY, JSON.stringify(obj)); } catch (_) { /* storage unavailable */ }
}
function loadPref(key) { return readStore()[key]; }
function savePref(key, value) { writeStore({ ...readStore(), [key]: value }); }

function saveView() {
  const pick = s => Object.fromEntries(STYLE_KEYS.map(k => [k, s[k]]));
  writeStore({
    ...readStore(),
    area: state.catalog.study_area_name,
    basemap: state.basemap,
    show: state.show,
    unitLayer: state.units.layer,
    metrics: { buildings: state.buildings.metric, units: state.units.metric, satellite: state.satellite.metric },
    colours: { buildings: pick(state.buildings), units: pick(state.units), satellite: pick(state.satellite) },
    trees: state.trees.visible,
    parks: state.parks.visible,
    outlines: [...state.outlines],
  });
}

function loadView() {
  const v = readStore();
  return v.area === state.catalog.study_area_name ? v : {};
}

/* ---------- language ---------- */

/** What to ask the server for, best first: the address, this browser's earlier choice, then its own languages. */
function wantedLanguages() {
  const own = navigator.languages || [navigator.language];
  return [new URLSearchParams(location.search).get("lang"), loadPref("language"), ...own].filter(Boolean);
}

/** Remember a language and open the page again in it. The view and the place on the map are kept. */
function setLanguage(code) {
  savePref("language", code);
  const url = new URL(location.href);
  if (loadPref("language") === code) url.searchParams.delete("lang");
  else url.searchParams.set("lang", code); // a browser that stores nothing still gets the language asked for
  history.replaceState(null, "", url);
  location.reload();
}

/* ---------- boot ---------- */

async function main() {
  const catalog = await getJSON(`/api/catalog?lang=${encodeURIComponent(wantedLanguages().join(","))}`);
  if (!catalog) throw new Error("The results could not be loaded from the local server");
  state.catalog = catalog;
  document.documentElement.lang = catalog.language;
  // numbers follow the reader's own country when it speaks the language: es-MX writes 1,234.5 and es-CO 1.234,5
  state.region = (navigator.languages || []).find(l => l.startsWith(`${catalog.language}-`)) || catalog.region;
  document.title = `${catalog.study_area_name} · verdance`;

  const has = (layer, m) => layer && metricsOf(layer).some(x => x.name === m && !x.hidden);
  const saved = loadView();
  const unitLayers = unitLayerNames();
  const restoreStyle = (s, st) => {
    if (!st) return;
    if (METHODS.includes(st.method)) s.method = st.method;
    if (st.k >= 3 && st.k <= 9) s.k = st.k;
    if (Object.hasOwn(PALETTES, st.palette)) s.palette = st.palette;
    if (Object.hasOwn(PALETTES, st.diverging)) s.diverging = st.diverging;
    if (typeof st.opacity === "number" && st.opacity >= 0 && st.opacity <= 1) s.opacity = st.opacity;
    s.reverse = !!st.reverse;
    s.view = st.view === "flag" ? "flag" : "gradient";
  };
  state.basemap = BASEMAPS[saved.basemap] ? saved.basemap : "osm";
  state.parks.visible = !!saved.parks && !!catalog.parks;
  state.outlines = new Set((saved.outlines || []).filter(k => unitLayers.includes(k)));
  state.trees.visible = !!saved.trees && !!catalog.trees;
  // open on the finest census level that has results: a grid only when there is nothing else
  const withResults = unitLayers.filter(k => metricsOf(k).some(m => !m.hidden));
  const census = withResults.filter(k => !GRID_RE.test(k));
  state.units.layer = unitLayers.includes(saved.unitLayer) ? saved.unitLayer : census.at(-1) || withResults.at(-1) || unitLayers.at(-1) || null;
  const offered = { buildings: true, areas: withResults.length > 0, satellite: !!catalog.satellite };
  state.show = offered[saved.show] ? saved.show : offered.areas ? "areas" : "buildings";

  await Promise.all(["buildings", "units", "satellite"].map(t => {
    const layer = layerOf(t);
    if (!layer) return null;
    const savedMetric = saved.metrics && saved.metrics[t], savedColours = saved.colours && saved.colours[t];
    restoreStyle(state[t], savedColours);
    const chosen = state[t].method;
    return loadMetric(t, has(layer, savedMetric) ? savedMetric : defaultMetric(layer), d => {
      // a flag opens on its threshold colours, unless this browser chose others
      if (d.flag && savedColours && chosen !== "rule") state[t].method = chosen;
    });
  }));

  setSidebar(loadPref("sidebarCollapsed") === true, false);
  map = new maplibregl.Map({
    container: "map",
    style: { version: 8, sources: {}, layers: [] },
    bounds: catalog.bounds,
    fitBoundsOptions: { padding: 40 },
    hash: true,
    attributionControl: { compact: true },
    maxPitch: 0,
    dragRotate: false,
    locale: {
      "Map.Title": T("ui.map"),
      "NavigationControl.ZoomIn": T("ui.map.zoom_in"),
      "NavigationControl.ZoomOut": T("ui.map.zoom_out"),
      "AttributionControl.ToggleAttribution": T("ui.map.attribution"),
    },
  });
  map.touchZoomRotate.disableRotation();
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }), "bottom-right");
  map.addControl(new maplibregl.ScaleControl({ unit: "metric" }), "bottom-right");
  buildControls();
  applyStyle();
  renderShow();
  renderParksLegend();
  renderSummary();

  let lastZoomOk = map.getZoom() >= catalog.min_zoom.buildings;
  map.on("zoomend", () => {
    const ok = map.getZoom() >= catalog.min_zoom.buildings;
    if (ok !== lastZoomOk) { lastZoomOk = ok; if (state.show === "buildings") renderPanel(); }
  });
  map.on("click", ev => {
    const order = ["gp-trees", "gp-buildings", "gp-parks", "gp-units-fill"];
    const layers = order.filter(id => map.getLayer(id) && map.getLayoutProperty(id, "visibility") !== "none");
    const hits = map.queryRenderedFeatures(ev.point, { layers });
    if (!hits.length) return state.show === "satellite" ? showPixel(ev.lngLat) : hideDetails();
    hits.sort((a, b) => order.indexOf(a.layer.id) - order.indexOf(b.layer.id));
    showDetails(hits[0]);
  });
  for (const id of ["gp-trees", "gp-buildings", "gp-parks", "gp-units-fill"]) {
    map.on("mouseenter", id, () => { map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", id, () => { map.getCanvas().style.cursor = ""; });
  }
}

main().catch(err => {
  document.body.insertAdjacentHTML("beforeend", `<section class="card" style="top:40%;left:50%;transform:translateX(-50%)"><h1></h1><p></p></section>`);
  // without the catalogue there are no texts, so this one is also here in English
  document.querySelector("body > section:last-child h1").textContent = state.catalog ? T("ui.error") : "Could not start the map";
  document.querySelector("body > section:last-child p").textContent = String(err);
  console.error(err);
});

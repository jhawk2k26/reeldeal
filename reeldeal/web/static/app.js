// ReelDeal UI - plain JavaScript, no build step, no CDN (works offline).
// Everything that comes from the server is escaped before it touches innerHTML:
// file names are user-controlled text.

import * as cleanup from "./cleanup.js";

const $ = (sel, el = document) => el.querySelector(sel);
const view = $("#view");

// ------------------------------------------------------------------ helpers
const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ESC[c]);

const MiB = 1024 ** 2, GiB = 1024 ** 3, TiB = 1024 ** 4;
function fmtSize(n) { // binary units, so numbers match Windows Explorer
  if (!n || n < 0) return "0 GB";
  if (n >= TiB) return `${(n / TiB).toFixed(2)} TB`;
  if (n >= GiB) return `${(n / GiB).toFixed(1)} GB`;
  return `${Math.max(1, Math.round(n / MiB))} MB`;
}
const fmtNum = (n) => (n ?? 0).toLocaleString();
function fmtDur(sec) {
  if (!sec) return "?";
  const m = Math.round(sec / 60), h = Math.floor(m / 60);
  return h ? `${h}h ${String(m % 60).padStart(2, "0")}m` : `${m} min`;
}
function fmtElapsed(sec) {
  sec = Math.round(sec || 0);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  return h ? `${h}h ${m}m` : m ? `${m}m ${s}s` : `${s}s`;
}
function ago(ts) {
  if (!ts) return "never";
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}
function fmtRate(bps) {
  if (!bps) return "?";
  const m = bps / 1e6;
  return m >= 10 ? `${m.toFixed(0)} Mbps` : m >= 1 ? `${m.toFixed(1)} Mbps` : `${Math.round(bps / 1000)} kbps`;
}
const pad2 = (n) => String(n ?? 0).padStart(2, "0");
const sxe = (s, e) => (e == null ? "" : `S${pad2(s)}E${pad2(e)}`); // no episode number -> callers show the file name
const basename = (p) => String(p || "").split(/[\\/]/).pop();
const gain = (r) => (r.verdict === "shrink" || r.verdict === "shrink_fix" ? Math.max(0, r.savings || 0) : 0);

async function api(path, { method = "GET", body, timeout } = {}) {
  // A request that never answers used to leave a button stuck forever: give up after a while, and say why.
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeout || (method === "GET" ? 30000 : 120000));
  const opts = { method, headers: {}, signal: ctl.signal };
  if (method !== "GET") opts.headers["X-ReelDeal"] = "1"; // the server refuses changes without it
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let res, data = null;
  try {
    res = await fetch(path, opts);
    try { data = await res.json(); } catch { data = null; }
  } catch (e) {
    const err = new Error(e.name === "AbortError" ? "ReelDeal took too long to answer. Try again in a moment."
      : "Can't reach ReelDeal - is it still running? (run.ps1 starts it again)");
    err.status = 0;
    throw err;
  } finally { clearTimeout(timer); }
  if (!res.ok) {
    const msg = (data && (data.detail || data.error)) || `${res.status} ${res.statusText}`;
    const err = new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    err.status = res.status;
    throw err;
  }
  return data;
}
// One click = one request: a second click while the first is still on its way does nothing.
const inFlight = new Set();
async function once(key, fn) {
  if (inFlight.has(key)) return undefined;
  inFlight.add(key);
  try { return await fn(); } finally { inFlight.delete(key); }
}

let toastTimer;
function toast(msg, ms = 4500) {
  const t = $("#toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, ms);
}

// ------------------------------------------------------------------ vocabulary
const STATUS = {
  direct: { sym: "\u2713", label: "Plays directly", cls: "ok", term: "direct-play" },
  test: { sym: "?", label: "Worth a test", cls: "info", term: "test-clip" },
  audio_convert: { sym: "\u266A", label: "Sound gets converted", cls: "warn", term: "direct-stream" },
  video_convert: { sym: "\u21BB", label: "Picture gets converted", cls: "warn", term: "transcode" },
  wrong: { sym: "!", label: "Won't look right", cls: "bad", term: "dv-profile-5" },
  broken: { sym: "\u2715", label: "Broken", cls: "bad", term: "broken-file" },
  incomplete: { sym: "\u2026", label: "Still downloading", cls: "muted", term: "incomplete-download" },
  unreadable: { sym: "?", label: "Couldn't read", cls: "muted", term: null },
  unknown: { sym: "\u2013", label: "Not checked", cls: "muted", term: null },
};
const STATUS_ORDER = ["direct", "test", "audio_convert", "video_convert", "wrong", "broken", "unknown"];
const STATUS_RANK = { incomplete: -1, unknown: -1, direct: 0, test: 1, audio_convert: 2, video_convert: 3, wrong: 4, broken: 5, unreadable: 5 };
const LEVEL_SYM = { ok: "\u2713", good: "+", info: "i", warn: "!", bad: "\u2715" };

const VERDICT = {
  shrink: { cls: "info", short: "Shrink" },
  shrink_fix: { cls: "info", short: "Shrink + fix" },
  fix: { cls: "warn", short: "Fix" },
  leave: { cls: "muted", short: "Leave" },
  leave_premium: { cls: "good", short: "Leave for now" },
  broken: { cls: "bad", short: "Broken" },
  incomplete: { cls: "muted", short: "Downloading" },
  unreadable: { cls: "warn", short: "Unreadable" },
};

const ATTN = {
  broken: { label: "Broken files", desc: "Won't play at all - replace these.", cls: "bad", term: "broken-file" },
  truncated: { label: "Cut-off drone clips", desc: "Recording stopped before it was saved (battery, crash). Often recoverable.", cls: "bad", term: "truncated" },
  incomplete: { label: "Unfinished downloads", desc: "Still downloading, or the download died.", cls: "gray", term: "incomplete-download" },
  unreadable: { label: "Couldn't read", desc: "Network hiccup or a locked file - retried on the next scan.", cls: "warn", term: null },
  "wrong-colors": { label: "Wrong colors on a TV", desc: "Dolby Vision 5 with no backup picture: purple/green on a TV without Dolby Vision.", cls: "bad", term: "dv-profile-5" },
  "video-convert": { label: "Picture gets converted", desc: "Plex has to convert the video for at least one TV - heavy work.", cls: "warn", term: "transcode" },
  "audio-convert": { label: "Sound gets converted", desc: "Plex converts the sound (TrueHD, DTS, 5.1 AAC) for at least one TV.", cls: "warn", term: "direct-stream" },
  "free-fix": { label: "Free fixes", desc: "A playable Dolby track is already inside - it just needs to be the default.", cls: "good", term: "free-fix" },
  "fake-hdr": { label: "8-bit \"HDR\"", desc: "Flagged as HDR, but really converted from SDR.", cls: "warn", term: "fake-hdr" },
  "plex-naming": { label: "Plex may not find these", desc: "Episodes with no season/episode number (S03E05) in the name.", cls: "warn", term: "plex-naming" },
  "filename-fib": { label: "Filename fibs", desc: "The name promises quality the file doesn't have.", cls: "info", term: "filename-fib" },
  shrinkable: { label: "Worth shrinking", desc: "Would get much smaller at Excellent quality.", cls: "info", term: "ballpark" },
  ignored: { label: "Ignored", desc: "You marked these as can't fix. They don't count as problems.", cls: "gray", term: null },
};

const CODEC_TERM = { hevc: "hevc", h264: "h264", av1: "av1", vp9: "vp9", mpeg2video: "mpeg2" };
const CODEC_SHORT = { hevc: "HEVC", h264: "H.264", av1: "AV1", vp9: "VP9", mpeg2video: "MPEG-2", vc1: "VC-1", mpeg4: "MPEG-4" };
const codecShort = (r) => CODEC_SHORT[r.codec] || r.codec_name || "";
const AUDIO_TERM = { ac3: "dolby-digital", eac3: "dolby-digital-plus", truehd: "truehd", aac: "aac", flac: "lossless" };
const audioTerm = (a) => AUDIO_TERM[a.codec] || (a.codec === "dts" ? (a.lossless ? "dts-hd-ma" : "dts") : a.lossless ? "lossless" : "codec");
function hdrTerm(label) {
  const l = label || "SDR";
  const dv = /^Dolby Vision ([578])/.exec(l);
  if (dv) return `dv-profile-${dv[1]}`;
  if (l.startsWith("Dolby Vision")) return "dolby-vision";
  if (l.startsWith("HDR10+")) return "hdr10plus";
  if (l.startsWith("HDR10")) return "hdr10";
  if (l.startsWith("8-bit")) return "fake-hdr";
  if (l === "HLG") return "hlg";
  return "sdr";
}
const BR_SOURCE = { header: "from the stream", tag: "from the MKV stats tag", estimated: "estimated", typical: "typical for this format" };

// ------------------------------------------------------------------ glossary tooltips
let GLOSSARY = {};
function term(key, label) {
  const text = esc(label);
  return key && GLOSSARY[key] ? `<span class="term" data-term="${esc(key)}" tabindex="0">${text}</span>` : text;
}
function qi(key) {
  return key && GLOSSARY[key] ? `<span class="qi" data-term="${esc(key)}" tabindex="0" role="button" aria-label="What does this mean?">?</span>` : "";
}

const tip = $("#tip");
let tipFor = null;
function showTip(el) {
  const g = GLOSSARY[el.dataset.term];
  if (!g) return;
  tip.innerHTML = `<div class="tip-term">${esc(g.term)}</div><div>${esc(g.plain)}</div>`
    + (g.why ? `<div class="tip-why">${esc(g.why)}</div>` : "")
    + (g.nerd ? `<div class="tip-nerd">${esc(g.nerd)}</div>` : "");
  tip.hidden = false;
  const r = el.getBoundingClientRect();
  const tw = tip.offsetWidth, th = tip.offsetHeight;
  const x = Math.min(Math.max(8, r.left + r.width / 2 - tw / 2), window.innerWidth - tw - 8);
  let y = r.bottom + 8;
  if (y + th > window.innerHeight - 8) y = Math.max(8, r.top - th - 8);
  tip.style.left = `${x}px`;
  tip.style.top = `${y}px`;
  tipFor = el;
}
function hideTip() { tip.hidden = true; tipFor = null; }
document.addEventListener("mouseover", (e) => {
  const t = e.target.closest?.("[data-term]");
  if (t) { if (t !== tipFor) showTip(t); } else if (tipFor) hideTip();
});
document.addEventListener("focusin", (e) => { const t = e.target.closest?.("[data-term]"); if (t) showTip(t); });
document.addEventListener("focusout", (e) => { if (e.target.closest?.("[data-term]")) hideTip(); });
document.addEventListener("scroll", hideTip, true);

// ------------------------------------------------------------------ small pieces
function chip(cls, html, title) {
  return `<span class="chip ${esc(cls)}"${title ? ` title="${esc(title)}"` : ""}>${html}</span>`;
}
function resBadges(r) {
  if (!r.res) return "";
  let h = `<span class="badge${r.res === "4K" ? " k4" : ""}">${esc(r.res)}</span>`;
  if (r.hdr && r.hdr !== "SDR") {
    const cls = r.hdr.startsWith("Dolby") ? "dv" : r.hdr.startsWith("8-bit") ? "bad" : "hdr";
    h += `<span class="badge ${cls}">${esc(r.hdr.replace("Dolby Vision", "DV"))}</span>`;
  }
  return h;
}
function tvIcon(status, title) {
  const m = STATUS[status] || STATUS.unknown;
  return `<span class="tvicon ${esc(status)}" title="${esc(title)}">${m.sym}</span>`;
}
function rowStatusFor(r, setupId) {
  if (r.status !== "ok" && r.status !== "broken") return r.status; // incomplete / unreadable
  return (r.playback || {})[setupId] || "unknown";
}
function verdictChip(r) {
  if (r.ignored) return chip("muted", "Ignored", "You marked this one as can't fix");
  const v = VERDICT[r.verdict] || { cls: "muted", short: r.verdict || "?" };
  const g = gain(r);
  const label = g > 0 ? `${v.short} ~${fmtSize(g)}` : v.short;
  return chip(v.cls, esc(label), r.verdict_label);
}
function kv(rows) {
  const cells = rows.filter((r) => r && r[1] != null && r[1] !== "")
    .map(([k, v, t]) => `<div class="k">${t ? term(t, k) : esc(k)}</div><div>${v}</div>`).join("");
  return `<div class="kv">${cells}</div>`;
}
const setupShort = (s) => String(s.name || s.id).split(/\s+/)[0];

// ------------------------------------------------------------------ state
let scanState = null;
let LIB = null; // {rows, setups}
let SETUPS = []; // kept across LIB invalidations so Queue test-clip answers stay visible
const ui = { q: "", kind: "all", sort: "name", tag: "", open: new Set() };
let renderSeq = 0;
let lastDashRefresh = 0;

async function loadLibrary(force = false) {
  if (!LIB || force) {
    LIB = await api("/api/library");
    if (LIB && Array.isArray(LIB.setups)) SETUPS = LIB.setups;
  }
  return LIB;
}
function currentRoute() {
  const h = location.hash.replace(/^#\/?/, "");
  const [path, q] = h.split("?");
  return { path: path || "", params: new URLSearchParams(q || "") };
}

// ------------------------------------------------------------------ dashboard
async function viewDashboard() {
  const d = await api("/api/dashboard");
  if (!d.files && !d.incomplete) {
    const has = (d.sources || []).length > 0;
    return `<h1>Welcome to ReelDeal</h1>
      <p class="sub">See how every video in your Plex library plays on your TVs - and which ones are worth fixing or shrinking.</p>
      <div class="glass card"><h2>${has ? "Ready for the first scan" : "First, show ReelDeal where your videos are"}</h2>
        <p class="muted">${has ? "Your folders are set. The first scan reads every file; later scans only look at what changed."
          : "Pick the drive or folder Plex reads your movies and shows from. Scanning only reads - nothing gets changed."}</p>
        <a class="btn primary" href="#/scan">${has ? "Start scanning" : "Pick drives"}</a></div>
      <div class="glass card"><h2>Set up playback</h2>
        <p>Choose a local folder, mapped drive or network share in Scan. Then add your TVs and players so ReelDeal can check compatibility.</p>
        <p>Plex is optional. Leave the token blank to skip automatic refresh.</p>
        <a class="btn" href="#/settings">Set up TVs and optional Plex</a></div>`;
  }
  const last = d.last_scan;
  const firstSetup = (d.setups || [])[0];
  const readable = firstSetup ? Object.values(d.per_setup[firstSetup.id] || {}).reduce((a, b) => a + b, 0) : 0;
  const tile = (label, value, hint, cls = "") =>
    `<div class="glass card stat ${cls}"><div class="label">${label}</div><div class="value">${esc(value)}</div><div class="hint">${esc(hint)}</div></div>`;

  const noTvs = !(d.setups || []).length;
  let h = (noTvs ? `<div class="glass card section"><h2>Tell ReelDeal about your TVs</h2>
      <p class="muted">Whether a video plays directly depends on the TV and streamer you watch it on. Add yours and every verdict updates.</p>
      <a class="btn primary" href="#/settings">Add my TVs</a></div>` : "") + `<h1>Your library</h1>
    <p class="sub">${fmtNum(d.movies)} movies &middot; ${fmtNum(d.episodes)} episodes${d.shows ? ` of ${fmtNum(d.shows)} shows` : ""}
      &middot; ${fmtSize(d.size)} &middot; scanned ${esc(ago(last && (last.finished || last.started)))}</p>
    <div class="grid cols-4">
      ${tile("Videos", fmtNum(d.files), `${fmtNum(d.hours)} hours of video`)}
      ${tile("Library size", fmtSize(d.size), d.incomplete ? `+ ${fmtNum(d.incomplete)} unfinished download${d.incomplete === 1 ? "" : "s"}` : "on the scanned drives")}
      ${tile(term("direct-play", "Plays directly on every TV"), fmtNum(d.all_direct), `of ${fmtNum(readable)} readable videos`)}
      ${tile(term("ballpark", "Could free up"), d.savings > 0 ? `~${fmtSize(d.savings)}` : "0 GB", `${fmtNum(d.shrink_count)} file${d.shrink_count === 1 ? "" : "s"} worth shrinking`, "accent")}
    </div>`;

  const ft = d.footage || {};
  if (ft.count) {
    h += `<div class="section"><h3>Drone footage</h3><div class="glass card row" data-go="#/library" role="link" tabindex="0">
      <div><div class="t-title">${fmtNum(ft.count)} clips &middot; ${fmtSize(ft.size)}</div>
        <div class="muted small">${ft.shrink_count ? `~${fmtSize(ft.savings)} to gain from ${fmtNum(ft.shrink_count)} clip${ft.shrink_count === 1 ? "" : "s"} (rough until a test sample)` : "Nothing worth shrinking yet."}
        ${ft.cut_off ? ` &middot; <b>${fmtNum(ft.cut_off)} cut off mid-recording</b> ${qi("truncated")}` : ""}</div></div></div></div>`;
  }
  h += `<div class="section"><h3>Needs a look</h3>`;
  h += d.attention.length
    ? `<div class="grid cols-3">${d.attention.map((x) => {
      const m = ATTN[x.tag] || { label: x.tag, desc: "", cls: "info", term: null };
      return `<div class="glass attn ${m.cls}" data-go="#/library?f=${encodeURIComponent(x.tag)}" role="link" tabindex="0">
        <div class="count">${fmtNum(x.count)}</div>
        <div><div class="title">${esc(m.label)} ${qi(m.term)}</div><div class="desc">${esc(m.desc)} <span class="dim">${fmtSize(x.size)}</span></div>${BULK[x.tag] && x.bulk ? `
          <button class="btn small primary bulk" data-bulk="${esc(x.tag)}" data-bulk-action="${BULK[x.tag].action}">${esc(BULK[x.tag].label(x.bulk))}</button>` : ""}</div></div>`;
    }).join("")}</div>`
    : `<div class="glass card muted">Nothing needs attention. Tidy library.</div>`;
  h += `</div>`;

  h += `<div class="section"><h3>On your TVs</h3><div class="grid cols-2">${(d.setups || []).map((s) => {
    const c = d.per_setup[s.id] || {};
    const tot = Object.values(c).reduce((a, b) => a + b, 0) || 1;
    const keys = STATUS_ORDER.filter((k) => c[k]);
    const segs = keys.map((k) => `<span class="s-${k}" style="width:${((c[k] / tot) * 100).toFixed(2)}%" title="${esc(STATUS[k].label)}: ${c[k]}"></span>`).join("");
    const legend = keys.map((k) => `<span><i class="s-${k}"></i>${term(STATUS[k].term, STATUS[k].label)} <b>${fmtNum(c[k])}</b></span>`).join("");
    return `<div class="glass card"><div class="row"><h2 style="margin:0">${esc(s.name)}</h2><span class="dim small">${esc(s.player)}</span></div>
      <div class="stack section">${segs}</div><div class="legend">${legend}</div></div>`;
  }).join("")}</div></div>`;

  const bars = (title, list, t) => {
    if (!list || !list.length) return "";
    const max = Math.max(...list.map((x) => x.size)) || 1;
    return `<div class="glass card"><h2>${t ? term(t, title) : esc(title)}</h2><div class="bars">${list.slice(0, 8).map((x) =>
      `<div class="bar-row"><span>${esc(x.label)}</span><div class="bar"><span style="width:${((x.size / max) * 100).toFixed(1)}%"></span></div><span class="num dim">${fmtSize(x.size)} &middot; ${fmtNum(x.count)}</span></div>`).join("")}</div></div>`;
  };
  h += `<div class="section"><h3>What's in it</h3><div class="grid cols-2">
    ${bars("Resolution", d.by_res, "resolution")}${bars("HDR", d.by_hdr, "hdr")}
    ${bars("Video codec", d.by_codec, "codec")}${bars("Sound Plex plays first", d.by_audio, "default-track")}</div></div>`;

  h += `<div class="section grid cols-2"><div class="glass card"><h2>Biggest files</h2>${d.biggest.map((b) =>
    `<div class="line clickable" data-open="${b.id}" tabindex="0"><span class="num" style="min-width:72px">${fmtSize(b.size)}</span>
      <span class="t-title">${esc(b.title || "?")}${b.year ? ` <span class="dim">(${esc(b.year)})</span>` : ""}</span><span class="spacer"></span>${resBadges(b)}</div>`).join("")}</div>`;
  h += `<div class="glass card"><h2>${term("duplicate", "Possible duplicates")}</h2>${d.duplicates.length ? d.duplicates.slice(0, 12).map((g) =>
    `<div class="section"><div class="t-title">${esc(g.title)}${g.year ? ` <span class="dim">(${esc(g.year)})</span>` : ""} <span class="dim small">Review • ${fmtSize(g.size)} total</span></div>
      ${g.files.map((f) => `<div class="line clickable small" data-open="${f.id}" tabindex="0"><span class="num" style="min-width:72px">${fmtSize(f.size)}</span>${resBadges(f)}<span class="t-path">${esc(f.path)}</span></div>`).join("")}</div>`).join("")
    : `<div class="muted">No movie appears twice.</div>`}</div></div>`;
  return h;
}

const BULK = { // dashboard cards that can be done in one go (2.9)
  "free-fix": { action: "free-fix", label: (n) => `Fix all ${fmtNum(n)}` },
  "audio-convert": { action: "add-dd", label: (n) => `Add Dolby Digital to all ${fmtNum(n)}` },
};

// ------------------------------------------------------------------ library
const SORTS = {
  name: { label: "Name", key: (x) => x.sortName, dir: 1 },
  size: { label: "Size", key: (x) => x.size, dir: -1 },
  gain: { label: "Space to gain", key: (x) => x.gain, dir: -1 },
  mbps: { label: "Bitrate", key: (x) => x.mbps, dir: -1 },
};

function matches(r) {
  if (ui.kind === "movie" && (r.kind === "episode" || r.kind === "footage")) return false;
  if (ui.kind === "episode" && r.kind !== "episode") return false;
  if (ui.kind === "footage" && r.kind !== "footage") return false;
  if (ui.tag && !(r.attention || []).includes(ui.tag)) return false;
  if (ui.q) {
    const hay = `${r.title || ""} ${r.show || ""} ${r.year || ""} ${r.episode_title || ""} ${r.path}`.toLowerCase();
    if (!ui.q.toLowerCase().split(/\s+/).filter(Boolean).every((w) => hay.includes(w))) return false;
  }
  return true;
}

function buildItems(rows) {
  const items = [];
  const shows = new Map();
  for (const r of rows) {
    if (!matches(r)) continue;
    if (r.kind === "episode") {
      const name = r.show || r.title || "Unknown show";
      let g = shows.get(name);
      if (!g) {
        g = { group: true, name, sortName: name.toLowerCase(), eps: [], size: 0, gain: 0, mbps: 0 };
        shows.set(name, g);
        items.push(g);
      }
      g.eps.push(r);
      g.size += r.size || 0;
      g.gain += gain(r);
      g.mbps = Math.max(g.mbps, r.mbps || 0);
    } else {
      items.push({ row: r, sortName: `${(r.title || basename(r.path)).toLowerCase()} ${r.year || ""}`, size: r.size || 0, gain: gain(r), mbps: r.mbps || 0 });
    }
  }
  const s = SORTS[ui.sort] || SORTS.name;
  items.sort((a, b) => {
    const ka = s.key(a), kb = s.key(b);
    if (ka === kb) return a.sortName.localeCompare(b.sortName);
    if (typeof ka === "string") return ka.localeCompare(kb) * s.dir;
    return (ka > kb ? 1 : -1) * s.dir;
  });
  for (const it of items) {
    if (it.group) it.eps.sort((a, b) => (a.season ?? 0) - (b.season ?? 0) || (a.episode ?? 0) - (b.episode ?? 0) || a.path.localeCompare(b.path));
  }
  return items;
}

function itemRow(r, setups, cls = "item") {
  const name = r.kind === "episode"
    ? `<span class="t-title">${esc(sxe(r.season, r.episode) || basename(r.path))}</span>${r.episode_title ? ` <span class="muted">${esc(r.episode_title)}</span>` : ""}<div class="t-path">${esc(basename(r.path))}</div>`
    : r.kind === "footage"
      ? `<div class="t-title">${esc(r.title || basename(r.path))}${r.shot ? ` <span class="dim">${esc(r.shot)}</span>` : ""}</div><div class="t-path">${esc(r.path)}</div>`
      : `<div class="t-title">${esc(r.title || basename(r.path))}${r.year ? ` <span class="dim">(${esc(r.year)})</span>` : ""}</div><div class="t-path">${esc(r.path)}</div>`;
  const tvs = setups.map((s) => {
    if (r.kind === "footage") return `<td class="tv-cell dim" title="Drone footage isn't for your TVs">\u2013</td>`;
    const st = rowStatusFor(r, s.id);
    return `<td class="tv-cell">${tvIcon(st, `${s.name}: ${(STATUS[st] || STATUS.unknown).label}`)}</td>`;
  }).join("");
  return `<tr class="${cls}" data-open="${r.id}" tabindex="0">
    <td>${name}</td><td>${resBadges(r)}</td>
    <td class="hide-sm nowrap">${esc(codecShort(r))}${r.bit_depth ? ` <span class="dim">${esc(r.bit_depth)}-bit</span>` : ""}</td>
    <td class="hide-sm">${esc(r.audio || "")}</td>${tvs}
    <td class="num">${fmtSize(r.size)}</td><td class="num hide-sm dim">${r.mbps ? `${esc(r.mbps)}` : ""}</td>
    <td>${verdictChip(r)}</td></tr>`;
}

function groupRow(g, setups) {
  const open = ui.open.has(g.name);
  const seasons = new Set(g.eps.map((e) => e.season)).size;
  const res = [...new Set(g.eps.map((e) => e.res).filter(Boolean))];
  const codecs = [...new Set(g.eps.map(codecShort).filter(Boolean))];
  const needs = g.eps.filter((e) => (e.attention || []).length).length;
  const tvs = setups.map((s) => {
    let worst = "unknown";
    for (const e of g.eps) {
      const st = rowStatusFor(e, s.id);
      if ((STATUS_RANK[st] ?? -1) > (STATUS_RANK[worst] ?? -1)) worst = st;
    }
    return `<td class="tv-cell">${tvIcon(worst, `${s.name}, worst episode: ${(STATUS[worst] || STATUS.unknown).label}`)}</td>`;
  }).join("");
  let h = `<tr class="group${open ? " open" : ""}" data-show="${esc(g.name)}" tabindex="0">
    <td><span class="caret">&#9656;</span> <span class="t-title">${esc(g.name)}</span>
      <span class="dim small">${fmtNum(g.eps.length)} episode${g.eps.length === 1 ? "" : "s"}${seasons > 1 ? `, ${seasons} seasons` : ""}</span></td>
    <td>${res.slice(0, 3).map((x) => `<span class="badge${x === "4K" ? " k4" : ""}">${esc(x)}</span>`).join("")}</td>
    <td class="hide-sm">${esc(codecs.slice(0, 2).join(", "))}</td><td class="hide-sm"></td>${tvs}
    <td class="num">${fmtSize(g.size)}</td><td class="num hide-sm dim">${g.mbps ? esc(g.mbps) : ""}</td>
    <td>${needs ? chip("warn", `${fmtNum(needs)} need a look`) : chip("muted", "Fine")}</td></tr>`;
  if (open) h += g.eps.map((e) => itemRow(e, setups, "item ep")).join("");
  return h;
}

function renderLibraryBody() {
  const body = $("#libbody");
  if (!body || !LIB) return;
  const items = buildItems(LIB.rows);
  const setups = LIB.setups;
  const count = items.reduce((n, it) => n + (it.group ? it.eps.length : 1), 0);
  const size = items.reduce((n, it) => n + it.size, 0);
  $("#libcount").textContent = `${fmtNum(count)} of ${fmtNum(LIB.rows.length)} files \u00B7 ${fmtSize(size)}`;
  body.innerHTML = items.length
    ? items.map((it) => (it.group ? groupRow(it, setups) : itemRow(it.row, setups))).join("")
    : `<tr><td colspan="${7 + setups.length}" class="empty">Nothing matches. Try a different search or filter.</td></tr>`;
}

async function viewLibrary(params) {
  ui.tag = params.get("f") || ""; // "#/library" always means everything
  await loadLibrary();
  const { rows, setups } = LIB;
  if (!rows.length) {
    return `<h1>Library</h1><div class="glass card"><p class="muted">Nothing scanned yet.</p><a class="btn primary" href="#/scan">Go to Scan</a></div>`;
  }
  const tagCounts = {};
  for (const r of rows) for (const t of r.attention || []) tagCounts[t] = (tagCounts[t] || 0) + 1;
  const tags = Object.keys(ATTN).filter((t) => tagCounts[t]);
  const filters = [`<span class="chip ${ui.tag ? "muted" : "info sel"}" data-tag="" role="button" tabindex="0">Everything</span>`]
    .concat(tags.map((t) => `<span class="chip ${ATTN[t].cls === "gray" ? "muted" : ATTN[t].cls}${ui.tag === t ? " sel" : ""}" data-tag="${esc(t)}" role="button" tabindex="0">${esc(ATTN[t].label)} <b>${fmtNum(tagCounts[t])}</b></span>`));
  const running = scanState && scanState.running;
  return `<div class="row"><h1>Library</h1><span class="spacer"></span><span class="muted small" id="libcount"></span></div>
    ${running ? `<div class="banner small">A scan is running - this list refreshes when it finishes.</div>` : ""}
    <div class="glass" style="margin-top:10px">
      <div class="toolbar">
        <input type="search" id="q" placeholder="Search titles, shows, folders..." value="${esc(ui.q)}" aria-label="Search">
        <div class="seg" id="kind" role="group" aria-label="Show">
          ${[["all", "All"], ["movie", "Movies"], ["episode", "TV"], ...(rows.some((r) => r.kind === "footage") ? [["footage", "Drone"]] : [])].map(([k, l]) => `<button data-kind="${k}" class="${ui.kind === k ? "on" : ""}">${l}</button>`).join("")}
        </div>
        <label class="muted small">Sort <select id="sort">${Object.entries(SORTS).map(([k, s]) => `<option value="${k}"${ui.sort === k ? " selected" : ""}>${s.label}</option>`).join("")}</select></label>
      </div>
      <div class="filters" id="filters">${filters.join("")}</div>
      <table class="lib"><thead><tr>
        <th>Title</th><th>${term("resolution", "Picture")}</th><th class="hide-sm">${term("codec", "Codec")}</th><th class="hide-sm">${term("default-track", "Sound")}</th>
        ${setups.map((s) => `<th title="${esc(s.name)} + ${esc(s.player)}">${esc(setupShort(s))}</th>`).join("")}
        <th class="num">Size</th><th class="num hide-sm">${term("bitrate", "Mbps")}</th><th>Verdict</th>
      </tr></thead><tbody id="libbody"></tbody></table>
    </div>`;
}

function bindLibrary() {
  renderLibraryBody();
  const q = $("#q");
  let t;
  q?.addEventListener("input", () => {
    clearTimeout(t);
    t = setTimeout(() => { if (q.isConnected) { ui.q = q.value.trim(); renderLibraryBody(); } }, 120); // ignore a box from a page that's gone
  });
  $("#sort")?.addEventListener("change", (e) => { ui.sort = e.target.value; renderLibraryBody(); });
}

// ------------------------------------------------------------------ file drawer
const drawer = $("#drawer"), scrim = $("#scrim"), dbody = $("#drawer-body");
let drawerId = null;
const CLOSE_BTN = `<button class="close" data-action="close" aria-label="Close">\u2715</button>`;

async function openFile(id) {
  drawerId = id;
  dbody.innerHTML = `${CLOSE_BTN}<div class="empty">Loading...</div>`;
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
  scrim.hidden = false;
  try {
    const d = await api(`/api/file/${encodeURIComponent(id)}`);
    if (drawerId !== id) return;
    DRAWER.d = d;
    await loadEncoders();
    if (drawerId !== id) return;
    dbody.innerHTML = fileHtml(d);
    dbody.scrollTop = 0;
    if ($(`#estout-${d.id}`)) scheduleEstimate(d.id, 0);
    const det = $("details.nerd", dbody);
    det?.addEventListener("toggle", async () => {
      if (!det.open || det.dataset.loaded) return;
      det.dataset.loaded = "1";
      const pre = $("pre", det);
      try { pre.textContent = JSON.stringify(await api(`/api/file/${encodeURIComponent(id)}/raw`), null, 2); }
      catch (e) { pre.textContent = `Couldn't load: ${e.message}`; }
    });
    $(".close", dbody)?.focus({ preventScroll: true });
  } catch (e) {
    if (drawerId === id) dbody.innerHTML = `${CLOSE_BTN}<div class="empty">${esc(e.message)}</div>`;
  }
}
function closeDrawer() {
  drawer.classList.remove("open");
  drawer.setAttribute("aria-hidden", "true");
  scrim.hidden = true;
  drawerId = null;
  hideTip();
}

function tvCard(c) {
  const m = STATUS[c.status] || STATUS.unknown;
  const line = (k, x) => (x
    ? `<div class="line"><span class="lvl ${esc(x.level)}">${LEVEL_SYM[x.level] || "\u2022"}</span><span class="k">${esc(k)}</span><span>${esc(x.text)} ${qi(x.term)}</span></div>`
    : "");
  return `<div class="tvcard"><div class="top">${tvIcon(c.status, m.label)}<span class="name">${esc(c.setup_name)}</span>
      <span class="dim small">${esc(c.player || "")}</span><span class="spacer"></span>${chip(m.cls, term(m.term, c.headline || m.label))}</div>
    ${line("Picture", c.picture)}${line("Sound", c.sound)}${(c.notes || []).map((n) => line("", n)).join("")}</div>`;
}

function verdictHtml(est) {
  let h = `<div class="verdict"><div class="big">${esc(est.label)}</div>${est.reason ? `<div class="muted">${esc(est.reason)}</div>` : ""}`;
  const shrinkish = ["shrink", "shrink_fix", "leave_premium"].includes(est.verdict) || (est.verdict === "fix" && /shrink/i.test(est.label || ""));
  const rows = [
    est.src_video_mbps != null ? ["Video bitrate now", esc(`${est.src_video_mbps} Mbps`), "bitrate"] : null,
    est.target_video_mbps != null ? ["Excellent-quality target", esc(`${est.target_video_mbps} Mbps`), "vmaf"] : null,
  ];
  if (shrinkish && est.est_size && est.savings > 0) {
    rows.push(["After shrinking", `about ${esc(fmtSize(est.est_size))} <span class="dim">(${esc(fmtSize(est.est_size_low))} to ${esc(fmtSize(est.est_size_high))})</span>`, "ballpark"]);
    rows.push(["Space freed", `about ${esc(fmtSize(est.savings))}`, null]);
  }
  if (rows.some(Boolean)) h += `<div class="section">${kv(rows)}</div>`;
  if (est.fixes && est.fixes.length) {
    h += `<div class="section"><h3>Fixes</h3>${est.fixes.map((f) =>
      `<div class="line"><span class="lvl good">+</span><span><b>${esc(f.label)}</b> <span class="dim">- ${esc(f.cost)}</span> ${qi(f.id === "default-track" ? "free-fix" : f.id === "add-dd" ? "dolby-digital" : "dv-profile-5")}</span></div>`).join("")}</div>`;
  }
  if (est.assumes) {
    const basis = est.basis === "measured" ? term("vmaf", "Measured") : term("ballpark", "Ballpark");
    h += `<div class="dim small section">${basis} (+/-${Math.round((est.accuracy || 0.35) * 100)}%): assumes ${esc(est.assumes)}. Nothing is changed until you say so.</div>`;
  }
  return `${h}</div>`;
}

function audioTable(list) {
  if (!list || !list.length) return `<div class="muted">No sound tracks.</div>`;
  return `<table class="tracks"><thead><tr><th>#</th><th>${term("codec", "Format")}</th><th>${term("audio-channels", "Channels")}</th><th>Language</th><th>${term("bitrate", "Bitrate")}</th><th></th></tr></thead><tbody>${list.map((a) => {
    const tags = [
      a.default ? chip("ok", term("default-track", "default")) : "",
      a.lossless ? chip("info", term("lossless", "lossless")) : "",
      a.forced ? chip("muted", "forced") : "",
      a.commentary ? chip("muted", "commentary") : "",
    ].join(" ");
    return `<tr><td>${esc(a.n)}</td><td>${term(audioTerm(a), a.name)}${a.title ? `<div class="dim small">${esc(a.title)}</div>` : ""}</td>
      <td>${esc(a.channels_label || a.channels)}</td><td>${esc(a.language || "?")}</td>
      <td class="nowrap">${a.bitrate ? `${a.bitrate_source === "typical" ? "~" : ""}${esc(fmtRate(a.bitrate))}` : "?"}</td><td>${tags}</td></tr>`;
  }).join("")}</tbody></table>`;
}

function subsTable(list) {
  if (!list || !list.length) return `<div class="muted">No subtitle tracks inside the file.</div>`;
  return `<table class="tracks"><thead><tr><th>#</th><th>${term("subtitles", "Format")}</th><th>Language</th><th>Title</th><th></th></tr></thead><tbody>${list.map((s) => {
    const tags = [
      s.default ? chip("ok", "default") : "",
      s.forced ? chip("info", term("forced-subs", "forced")) : "",
      s.sdh ? chip("muted", "SDH") : "",
    ].join(" ");
    return `<tr><td>${esc(s.n)}</td><td>${term(s.kind === "image" ? "pgs" : "srt", s.name)}</td><td>${esc(s.language || "?")}</td><td class="dim">${esc(s.title || "")}</td><td>${tags}</td></tr>`;
  }).join("")}</tbody></table>`;
}

function videoRows(v, hdrLabel) {
  const dv = v.dolby_vision;
  const size = `${v.width}\u00D7${v.height}` + (v.display_width && v.display_width !== v.width ? ` (shown as ${v.display_width}\u00D7${v.height})` : "");
  const range = v.color_range === "pc" ? "full range" : v.color_range === "tv" ? "limited range" : v.color_range;
  return [
    ["Codec", esc([v.name, v.profile, v.level ? `level ${v.level}` : null].filter(Boolean).join(" \u00B7 ")), CODEC_TERM[v.codec] || "codec"],
    ["Frame size", `${esc(size)} <span class="dim">${esc(v.resolution)}</span>`, "resolution"],
    v.fps ? ["Frame rate", `${esc(`${+Number(v.fps).toFixed(3)} fps`)}${v.interlaced ? ` \u00B7 ${term("interlaced", "interlaced")}` : ""}`, "frame-rate"] : null,
    v.bit_depth ? ["Bit depth", esc(`${v.bit_depth}-bit`), "bit-depth"] : null,
    v.chroma ? ["Color sampling", esc(v.chroma), "chroma"] : null,
    ["HDR", esc(hdrLabel || "SDR"), hdrTerm(hdrLabel)],
    dv ? ["Dolby Vision", esc(`Profile ${dv.label}${dv.level ? `, level ${dv.level}` : ""}${dv.has_el ? ", two layers" : ""}`
      + (dv.fallback ? ` \u00B7 backup picture: ${dv.fallback}` : dv.profile === 5 ? " \u00B7 no backup picture" : "")),
    [5, 7, 8].includes(dv.profile) ? `dv-profile-${dv.profile}` : "dolby-vision"] : null,
    v.hdr_base && v.hdr_base !== "SDR" ? ["HDR10+", v.hdr10plus === true ? "Yes" : v.hdr10plus === false ? "No" : "Not checked", "hdr10plus"] : null,
    v.mastering ? ["Mastering display", esc(`${v.mastering.max_nits ?? "?"} nits max, ${v.mastering.min_nits ?? "?"} nits min`), "mastering-display"] : null,
    v.content_light ? ["MaxCLL / MaxFALL", esc(`${v.content_light.max_cll ?? "?"} / ${v.content_light.max_fall ?? "?"} nits`), "maxcll"] : null,
    ["Color", esc([v.color_primaries, v.color_transfer, v.color_space].map((x) => x || "?").join(" / ")) + (range ? ` \u00B7 ${term("color-range", range)}` : ""), null],
    v.bitrate ? ["Video bitrate", `${esc(fmtRate(v.bitrate))} <span class="dim">(${esc(BR_SOURCE[v.bitrate_source] || v.bitrate_source || "")})</span>`, "bitrate"] : null,
  ];
}

function fileHtml(d) {
  const n = d.name || {}, m = d.media, a = d.analysis, row = d.row || {};
  const title = n.kind === "episode"
    ? `${esc(n.show || n.title)} <span class="dim">${esc(sxe(n.season, n.episode) || (n.season != null ? `Season ${n.season}` : ""))}</span>${n.episode_title ? ` &middot; ${esc(n.episode_title)}` : ""}`
    : `${esc(n.title || basename(d.display_path))}${n.year ? ` <span class="dim">(${esc(n.year)})</span>` : ""}`;
  let h = `${CLOSE_BTN}<h1>${title}</h1><div class="mono dim">${esc(d.display_path)}</div>`;
  if (d.status === "incomplete") {
    return `${h}<div class="verdict section"><div class="big">${term("incomplete-download", "Still downloading")}</div>
      <p class="muted">${esc(fmtSize(d.size))} so far. ReelDeal analyzes it once the download finishes and the file gets its real name.</p></div>`;
  }
  if (!m || !a) {
    return `${h}<div class="verdict section"><div class="big">Couldn't read this file</div>
      <p class="muted">${esc(d.error || "The analyzer gave up on it.")} It will be tried again on the next scan.</p></div>${ignoreHtml(d)}`;
  }
  h += `<div class="headline">${esc(a.summary.headline)}</div>${a.summary.lines.map((l) => `<div class="muted">${esc(l)}</div>`).join("")}`;
  if (a.playback && a.playback.length) h += `<div class="section"><h3>On your TVs</h3>${a.playback.map(tvCard).join("")}</div>`;
  if (a.footage) {
    h += `<div class="section"><h3>${term("drone-footage", "Drone footage")}</h3>${kv([
      ["Source", esc(a.footage.label), null],
      a.footage.creation_time ? ["Shot", esc(String(a.footage.creation_time).replace("T", " ").slice(0, 16)), null] : null,
      ["GPS tag", a.footage.has_gps ? "Yes - kept by a shrink" : "None", null],
      ["Shrink keeps", "capture date (tag and file date), GPS, bit depth, colors, sound. The .SRT/.LRF files next to it aren't touched.", null],
    ])}</div>`;
  }
  h += `<div class="section"><h3>What to do</h3>${verdictHtml(a.estimate)}</div>`;
  h += actionsHtml(d);
  if (d.ignored || (d.row && (d.row.attention || []).length)) h += ignoreHtml(d);
  if (a.flags && a.flags.length) {
    h += `<div class="section"><h3>Worth knowing</h3>${a.flags.map((f) =>
      `<div class="line"><span class="lvl ${esc(f.level)}">${LEVEL_SYM[f.level] || "\u2022"}</span><span><b>${esc(f.title)}</b> - ${esc(f.text)} ${qi(f.term)}</span></div>`).join("")}</div>`;
  }
  if (m.ok && m.video) {
    h += `<div class="section"><h3>Video</h3>${kv(videoRows(m.video, row.hdr))}</div>`;
  }
  h += `<div class="section"><h3>Sound</h3>${audioTable(m.audio)}</div>`;
  h += `<div class="section"><h3>Subtitles</h3>${subsTable(m.subtitles)}</div>`;
  h += `<div class="section"><h3>File</h3>${kv([
    ["Container", esc(m.container || "?"), "container"],
    ["Length", esc(fmtDur(m.duration)), null],
    ["Size", esc(fmtSize(d.size)), null],
    ["Overall bitrate", esc(fmtRate(m.bitrate)), "bitrate"],
    m.chapters ? ["Chapters", esc(m.chapters), null] : null,
    m.title_tag ? ["Title inside the file", esc(m.title_tag), null] : null,
    ["Scanned", esc(ago(d.scanned_at)), null],
  ])}</div>`;
  h += `<details class="nerd"><summary>${term("nerd-stats", "Nerd stats")} - the raw analyzer output</summary><pre class="raw">Loading...</pre></details>`;
  return h;
}

// ------------------------------------------------------------------ scan page
const PHASE = {
  idle: "Not scanning", walking: "Looking for videos", probing: "Reading videos", finishing: "Wrapping up",
  done: "Finished", cancelled: "Cancelled", error: "Failed",
};
const KIND = { local: "This PC", network: "Network", removable: "Removable", other: "Drive" };

let LAST_SCAN = null; // from /api/status: the last finished scan in the database
function progressHtml(s) {
  if (!s) return `<div class="muted">Waiting for status...</div>`;
  if (s.phase === "idle") {
    const l = LAST_SCAN;
    return `<h2>Not scanning</h2><p class="muted">${l
      ? `Last scan ${esc(ago(l.finished || l.started))}: ${fmtNum(l.found)} videos found, ${fmtNum(l.probed)} read${l.errors ? `, ${fmtNum(l.errors)} problems` : ""}${l.cancelled ? " (stopped early)" : ""}.`
      : "No scans yet. Pick what to scan, then press Scan now."}</p>`;
  }
  const pct = s.phase === "probing" && s.to_probe ? Math.round((s.probed / s.to_probe) * 100)
    : ["done", "finishing"].includes(s.phase) ? 100 : 0;
  const indet = s.running && s.phase === "walking";
  const counters = [
    ["Videos found", s.found], ["Unchanged", s.unchanged], ["To read", s.to_probe],
    ["Read", s.probed], ["Downloading", s.incomplete], ["Problems", s.errors],
  ];
  let h = `<div class="row"><h2 style="margin:0">${esc(PHASE[s.phase] || s.phase)}</h2>
      ${s.running ? `<span class="muted small">${esc(fmtElapsed(s.elapsed))}</span>` : s.finished ? `<span class="muted small">took ${esc(fmtElapsed(s.elapsed))}</span>` : ""}
      <span class="spacer"></span>${s.running ? `<button class="btn danger small" data-action="cancel">Stop scan</button>` : ""}</div>
    <div class="progress section${indet ? " indet" : ""}"><span style="width:${indet ? 30 : pct}%"></span></div>
    <div class="counters">${counters.map(([k, v]) => `<div><b>${fmtNum(v)}</b><span class="muted small">${esc(k)}</span></div>`).join("")}</div>`;
  if (s.running && s.current) h += `<div class="current" title="${esc(s.current)}">${esc(s.current)}</div>`;
  if (s.message) h += `<p class="${s.phase === "error" ? "errtext" : "muted"}">${esc(s.message)}</p>`;
  if (s.recent_errors && s.recent_errors.length) {
    h += `<details class="section"><summary class="muted">${fmtNum(s.errors)} problem${s.errors === 1 ? "" : "s"} - details</summary>
      <div class="errlist">${s.recent_errors.slice().reverse().map((e) => `<div><span class="mono">${esc(e.path)}</span><br><span class="dim">${esc(e.error)}</span></div>`).join("")}</div></details>`;
  }
  return h;
}

async function viewScan() {
  const src = await api("/api/sources");
  const conf = src.configured || [];
  const have = new Set(conf.map((s) => s.path.toLowerCase()));
  const sugg = (src.suggested || []).filter((x) => !have.has(String(x.path).toLowerCase()));
  const running = scanState && scanState.running;
  const anyEnabled = conf.some((s) => s.enabled !== false);
  return `<h1>Scan</h1>
    <p class="sub">Scanning only reads your files - nothing is changed, moved or deleted. Later scans skip anything that hasn't changed.</p>
    <div class="grid cols-2">
      <div class="glass card">
        <h2>What to scan</h2>
        ${conf.length ? conf.map((s) => `<div class="src">
            <input type="checkbox" class="toggle" data-toggle="${esc(s.path)}" ${s.enabled !== false ? "checked" : ""} aria-label="Include ${esc(s.display)} in scans">
            <div><div class="path">${esc(s.display)}</div>${s.display !== s.path ? `<div class="dim small mono">${esc(s.path)}</div>` : ""}</div>
            <span class="spacer"></span>${roleSelect(s.role, `data-role="${esc(s.path)}" aria-label="What's in ${esc(s.display)}"`)}
            <button class="btn small danger" data-remove="${esc(s.path)}">Remove</button></div>`).join("")
          : `<div class="muted">Nothing added yet. Pick a drive below or type a folder.</div>`}
        <form id="addsrc" class="row section" autocomplete="off">
          <input type="text" id="newsrc" placeholder="P:\\  or  \\\\server\\share\\Movies" style="flex:1;min-width:200px" aria-label="Folder or drive to add">
          ${roleSelect("plex", `id="newrole" aria-label="What's in it"`)}
          <button class="btn" type="submit">Add</button>
        </form>
        ${sugg.length ? `<div class="section"><h3>Drives on this computer</h3><div class="row">${sugg.map((x) =>
          `<button class="chip ${x.kind === "network" ? "info" : "muted"}" data-add="${esc(x.display)}" title="${esc(x.path)}">+ ${esc(x.display)}${x.label ? ` ${esc(x.label)}` : ""}
            <span class="dim">${esc(KIND[x.kind] || x.kind)}${x.free != null ? ` \u00B7 ${esc(fmtSize(x.free))} free` : ""}</span></button>`).join("")}</div></div>` : ""}
        <div class="section row">
          <button class="btn primary" data-action="scan" ${running || !anyEnabled ? "disabled" : ""}>${running ? "Scanning..." : "Scan now"}</button>
          <span class="muted small">${anyEnabled ? "" : "Add or tick a folder first."}</span>
        </div>
      </div>
      <div class="glass card" id="scanprog">${progressHtml(scanState)}</div>
    </div>`;
}

const ROLES = [["plex", "Plex library"], ["footage", "Drone / camera footage"]];
function roleSelect(role, attrs) {
  return `<select ${attrs}>${ROLES.map(([k, l]) => `<option value="${k}"${(role || "plex") === k ? " selected" : ""}>${l}</option>`).join("")}</select>`;
}
async function addSource(path) {
  const role = $("#newrole")?.value || "plex";
  try {
    await api("/api/sources", { method: "POST", body: { path, role } });
    toast(`Added ${path}${role === "footage" ? " as drone footage" : ""}`);
    route();
  } catch (e) { toast(e.message); }
}

// ------------------------------------------------------------------ settings
let TVEDIT = null; // {setups, players, caps} being edited on the Settings page
const CAP_LABEL = { dolby_vision: ["Dolby Vision", "dolby-vision"], hdr10plus: ["HDR10+", "hdr10plus"], hlg: ["HLG", "hlg"], dts: ["Decodes DTS", "dts"] };
function triSelect(cap, v) {
  const opt = (val, label, on) => `<option value="${val}"${on ? " selected" : ""}>${label}</option>`;
  return `<select data-cap="${cap}">${opt("", "Not sure", v !== true && v !== false)}${opt("yes", "Yes", v === true)}${opt("no", "No", v === false)}</select>`;
}
function tvEditorHtml() {
  const E = TVEDIT;
  const cards = E.setups.map((x, i) => `<div class="tvcard" data-i="${i}">
      <div class="row"><input type="text" data-f="name" value="${esc(x.name)}" placeholder="Name, e.g. Living room TV" maxlength="60" style="flex:1;min-width:180px" aria-label="TV name">
        <button class="btn small danger" data-tvdel="${i}">Remove</button></div>
      <div class="row section">
        <label class="muted small">${term("roku", "Streamer")} <select data-f="player">${E.players.map((p) => `<option value="${esc(p.id)}"${p.id === x.player ? " selected" : ""}>${esc(p.label)}</option>`).join("")}</select></label>
        <label class="muted small">${term("wifi-buffering", "Connection")} <select data-f="network"><option value="wifi"${x.network !== "wired" ? " selected" : ""}>Wi-Fi</option><option value="wired"${x.network === "wired" ? " selected" : ""}>Wired</option></select></label>
      </div>
      <div class="row section">${E.caps.map((c) => `<label class="muted small">${term(CAP_LABEL[c][1], CAP_LABEL[c][0])} ${triSelect(c, (x.tv || {})[c])}</label>`).join("")}</div>
    </div>`).join("");
  return `${cards || `<p class="muted">No TVs yet. Add the TVs you watch Plex on, with the streamer plugged into each.</p>`}
    <div class="row section"><button class="btn" data-action="tvadd">+ Add a TV</button><span class="spacer"></span>
      <button class="btn primary" data-action="tvsave">Save TVs</button></div>
    <p class="dim small">The yes/no boxes are about the TV itself. "Not sure" is fine: ReelDeal then says "worth a test" instead of guessing.</p>`;
}
function renderTvEditor() { const el = $("#tvedit"); if (el) el.innerHTML = tvEditorHtml(); }

document.addEventListener("click", async e => {
  const btn = e.target.closest("[data-report]");
  if (!btn) return;
  const totals = btn.nextElementSibling;
  btn.disabled = true;
  totals.textContent = "Checking quarantine folders...";
  try {
    const report = await api("/api/report");
    totals.innerHTML = `${kv([
        ["Reclaimed after purge", fmtNum(report.reclaimed_bytes) + " bytes"],
        ["Awaiting purge (net)", fmtNum(report.pending_bytes) + " bytes"],
        ["Quarantine on disk", fmtSize(report.quarantine_bytes)],
        ["Undone copies on disk", fmtSize(report.undone_bytes)],
        ...report.hardware.map(h => [h.encoder, h.jobs + (h.jobs === 1 ? " shrink, " : " shrinks, ") + h.speed + "x realtime"]),
      ])}`;
  } catch (err) { totals.textContent = err.message; }
  finally { btn.disabled = false; }
});

document.addEventListener("change", async e => {
  if (!e.target.matches("#restoreprefs")) return;
  const file = e.target.files[0];
  e.target.value = "";
  if (!file) return;
  try {
    if (file.size > 65536) throw new Error("Choose a ReelDeal preferences file.");
    const body = JSON.parse(await file.text());
    if (!await ask("<h2>Replace TV and scan preferences?</h2><p>This recalculates library verdicts. Folders and Plex settings stay on this computer.</p>", "Restore")) return;
    await api("/api/preferences", {method:"PUT", body});
    location.reload();
  } catch (err) { toast(err instanceof SyntaxError ? "Invalid backup file." : err.message); }
});

async function viewSettings() {
  const [s, su, px, enc, autoOpts] = await Promise.all([api("/api/settings"), api("/api/setups"), api("/api/plex"), loadEncoders(), api("/api/automation")]);
  TVEDIT = { setups: JSON.parse(JSON.stringify(su.setups)), players: su.players, caps: su.caps };
  const scan = s.scan || {};
  return `<h1>Settings</h1><p class="sub">How ReelDeal judges your files. Every verdict depends on your TVs, so set those up first.</p>
    <div class="grid cols-2">
      <div class="glass card"><h2>Your TVs</h2><div id="tvedit">${tvEditorHtml()}</div></div>
      <div class="glass card"><h2>Space and performance</h2><button class="btn small" data-report>Calculate totals</button><div id="totals"></div>
      <p class="small muted">Quarantine includes visible undone copies. Offline folders may be missing. Export for estimated and actual times.</p>
      <div class="actions"><a class="btn small" href="/api/report.csv">Download CSV</a><a class="btn small" href="/api/report.pdf">Download PDF</a></div></div>
      <div class="glass card"><h2>Portable settings</h2>
        <p>Back up TV profiles, scan workers, minimum size and timeouts. Paths, exclusions, credentials, automation and queue settings stay local.</p>
        <div class="actions"><a class="btn small" href="/api/preferences">Back up</a>
          <label class="btn small">Restore<input hidden type="file" id="restoreprefs" accept=".json"></label></div></div>
      <div class="glass card"><h2>Scanning</h2>${kv([
        ["Files read at once", esc(scan.workers), null],
        ["Ignore videos smaller than", esc(`${scan.min_size_mb} MB`), null],
        ["Give up on one file after", esc(`${scan.probe_timeout_sec} s`), null],
        ["Skipped folders", (scan.exclude || []).map((x) => `<span class="badge">${esc(x)}</span>`).join(" "), null],
      ])}</div>
      <div class="glass card"><h2>Automation</h2>
        <label>Job alerts on this browser
          <select id="alerts">${[["toast", "In ReelDeal"], ["desktop", "Desktop"], ["off", "Off"]].map(([key, label]) =>
            `<option value="${key}" ${alertMode() === key ? "selected" : ""}>${label}</option>`).join("")}</select>
        </label>
        <p class="muted small">Keep this page open for completion and failure alerts.</p>
        <label><input type="checkbox" data-auto="watch" ${autoOpts.watch ? "checked" : ""}> Watch enabled folders for new videos</label>
        <p class="muted small">Checks every minute while ReelDeal runs. Use Scan for replacements and removals.</p>
        <label><input type="checkbox" data-auto="pause" ${autoOpts.pause ? "checked" : ""} ${px.has_token ? "" : "disabled"}> Pause queue during Plex playback</label>
        <p class="muted small">Requires a saved token. If Plex goes offline the queue waits for a successful check. Manual pauses stay in effect.</p>
      </div>
      <div class="glass card"><h2>Plex (optional)</h2>
        <p class="muted small">With your Plex token, ReelDeal asks Plex to look at a movie's folder right after fixing it. Without one, Plex notices on its own, just later.
          Paste the token here only, never into a chat. It stays in settings.json in your own user folder.</p>
        <form id="plexform" class="actions">
          <input id="plexurl" type="text" value="${esc(px.url)}" placeholder="http://127.0.0.1:32400" aria-label="Plex URL" style="flex:1;min-width:200px">
          <input id="plextoken" type="password" autocomplete="off" placeholder="${px.has_token ? "Token saved - paste a new one to replace it" : "Plex token"}" aria-label="Plex token" style="flex:1;min-width:200px">
          <button class="btn primary" type="submit">Save</button>
          ${px.has_token ? `<button class="btn" type="button" data-action="plexcheck">Check</button><button class="btn danger" type="button" data-action="plexclear">Remove</button>` : ""}
        </form>
        <div id="plexres" class="small section"></div></div>
      <div class="glass card"><h2>About</h2>${kv([
        ["ReelDeal", esc(`version ${$("#ver").dataset.v || "?"}`), null],
        ["Analyzer (ffprobe)", esc((s.tools && s.tools.version) || "not found - run tools\\setup\\get-ffmpeg.ps1"), null],
        ["Working encoders", esc(enc.available ? Object.keys(enc.available).filter(k => enc.available[k]).join(", ") || "None detected. Check FFmpeg." : "Check unavailable"), null],
        ["Data folder", `<span class="mono">${esc(s.data_dir)}</span>`, null],
        ["Made by", "WebPCDesigns", null],
      ])}</div>
    </div>`;
}

// ------------------------------------------------------------------ jobs: fixes, samples, shrinks (2.9)
function alertMode() {
  try { return localStorage.getItem("reeldeal.alerts") || "toast"; } catch { return "toast"; }
}

let seenAlerts = null;
function jobAlerts(events, recent) {
  const first = seenAlerts === null;
  seenAlerts ??= new Set();
  const messages = [];
  for (const event of events) {
    const key = event.id + "/" + event.finished;
    if (seenAlerts.has(key)) continue;
    seenAlerts.add(key);
    const mode = alertMode();
    if (first || mode === "off") continue;
    const fin = recent.find(j => j.id === event.id && j.finished === event.finished);
    const name = ACTION[event.action]?.verb || event.action;
    const status = event.state === "done" ? "finished" : fin && isRefused(fin) ? "skipped" : "failed";
    const title = `${name} ${status} (#${event.id})`;
    if (mode === "desktop" && window.Notification?.permission === "granted") {
      const send = () => {
        try {
          const ids = JSON.parse(localStorage.getItem("reeldeal.sent") || "[]");
          if (ids.includes(key) || alertMode() !== "desktop") return;
          new Notification("ReelDeal", { body: title, tag: key });
          localStorage.setItem("reeldeal.sent", JSON.stringify([...ids.slice(-99), key]));
        } catch { toast(title); }
      };
      if (navigator.locks) navigator.locks.request("reeldeal.alert", send);
      else send();
    } else messages.push(title + (fin?.title ? " - " + fin.title : "") + (fin?.error ? " - " + fin.error : ""));
  }
  if (messages.length) toast(messages.join(" | "), 7000);
  if (seenAlerts.size > 300) seenAlerts = new Set([...seenAlerts].slice(-200));
}

document.addEventListener("change", async (e) => {
  const box = e.target;
  if (box.id === "alerts") {
    try {
      if (box.value === "desktop" && await window.Notification?.requestPermission() !== "granted") {
        box.value = "toast";
        toast("Desktop alerts unavailable. Using in-app alerts.");
      }
      localStorage.setItem("reeldeal.alerts", box.value);
    } catch { box.value = alertMode(); toast("Could not save alert preferences."); }
    return;
  }
  if (!box.dataset.auto) return;
  box.disabled = true;
  try {
    const key = box.dataset.auto;
    await api("/api/automation", { method: "PUT", body: { [key]: box.checked } });
    toast("Automation saved.");
  } catch (err) { box.checked = !box.checked; toast(err.message); }
  finally { box.disabled = false; }
});

let JOBS = { active: [], recent: [], running: 0, queued: 0 };
const ACTION = {
  "free-fix": { label: "Apply free fix", verb: "Free fix", term: "free-fix" },
  "add-dd": { label: "Add Dolby Digital track", verb: "Add Dolby Digital", term: "dolby-digital" },
  sample: { label: "Test sample", verb: "Test sample", term: "vmaf" },
  shrink: { label: "Shrink", verb: "Shrink", term: "preset" },
  "test-clip": { label: "Make test clip", verb: "Test clip", term: null },
};
const JOB_STATE = {
  queued: { cls: "muted", label: "Waiting" }, running: { cls: "info", label: "Working" },
  verifying: { cls: "info", label: "Checking" }, swapping: { cls: "warn", label: "Swapping files" },
  done: { cls: "ok", label: "Done" }, failed: { cls: "bad", label: "Failed" },
  cancelled: { cls: "muted", label: "Cancelled" }, undone: { cls: "muted", label: "Undone" },
};
const OUTCOME = { played_fine: "Played fine", no_sound: "No sound", wrong_colors: "Wrong colors", no_dolby_vision: "No Dolby Vision" };
const CLIP_TEST = { dts: "DTS sound", dv8: "Dolby Vision", hdr10plus: "HDR10+", general: "playback" };

function fmtEta(sec) {
  if (sec == null) return "";
  if (sec < 60) return "under a minute";
  if (sec < 3600) return `${Math.round(sec / 60)} min`;
  const h = Math.floor(sec / 3600), m = Math.round((sec % 3600) / 60);
  return `${h} h ${m ? `${m} min` : ""}`.trim();
}

// A small modal instead of confirm(): it can show the costs, and it works the same on a phone.
const modal = $("#modal"), modalBox = $("#modal-box");
let modalResolve = null;
function ask(html, yes = "Do it", { danger = false } = {}) {
  modalBox.innerHTML = `${html}<div class="actions"><button class="btn" data-modal="no">Cancel</button>
    <button class="btn ${danger ? "danger" : "primary"}" data-modal="yes">${esc(yes)}</button></div>`;
  modal.hidden = false;
  $('[data-modal="yes"]', modalBox).focus();
  return new Promise((res) => { modalResolve = res; });
}
function closeModal(v) {
  modal.hidden = true;
  if (modalResolve) { const r = modalResolve; modalResolve = null; r(v); }
}

function quoteHtml(q) {
  const rows = [
    ["Takes about", esc(fmtEta(q.seconds)) + (q.action === "shrink" ? ` <span class="dim">(rough until the first real shrink)</span>` : ""), null],
    q.work_bytes ? ["Room needed on this PC", esc(fmtSize(q.work_bytes)), null] : null,
    q.share_bytes ? ["Written to the movie's drive", esc(fmtSize(q.share_bytes)), null] : null,
  ];
  return kv(rows);
}

function swapNote(action) {
  if (action === "sample") return `<p class="muted small">Only reads the movie. Nothing on your drive changes.</p>`;
  if (action === "test-clip") return `<p class="muted small">Copies one minute into a "ReelDeal Test Clips" folder next to your movies. The movie itself isn't touched.</p>`;
  return `<p class="muted small">Done with a ${term("safe-swap", "safe swap")}: the original goes to ${term("quarantine", "quarantine")}, never the bin, so you can ${term("undo", "undo")} it.</p>`;
}

async function startJob(fileId, action, params, title) {
  let q;
  try { q = await api(`/api/jobs/quote?${new URLSearchParams({ file_id: fileId, action, ...(params || {}) })}`); }
  catch (e) { return toast(e.message); }
  const name = ACTION[action]?.verb || action;
  if (q.problem) {
    await ask(`<h2>Can't ${esc(name.toLowerCase())} this one</h2><p>${esc(q.problem)}</p>`, "OK");
    return;
  }
  const what = action === "shrink" ? `${name} at ${esc((params.preset || "excellent").replace(/^./, (c) => c.toUpperCase()))} quality` : esc(name);
  if (!(await ask(`<h2>${what}?</h2><p class="t-title">${esc(title || "")}</p>${quoteHtml(q)}${swapNote(action)}`, action === "sample" ? "Run it" : "Do it"))) return;
  try {
    const job = await api("/api/jobs", { method: "POST", body: { file_id: +fileId, action, params } });
    JOBS = { ...JOBS, active: [...(JOBS.active || []), job] };
    updateJobPill();
    if (drawerId && String(drawerId) === String(fileId)) openFile(drawerId); // its buttons become "Working on it"
    toast(`${name} queued. Follow it on the Queue page.`);
  } catch (e) { toast(e.message); }
}

async function startBulk(tag, action, count) {
  let q;
  try { q = await api(`/api/jobs/quote-bulk?${new URLSearchParams({ tag, action })}`); }
  catch (e) { return toast(e.message); }
  const name = ACTION[action]?.verb || action;
  if (!q.count) return toast("Nothing in that group right now.");
  const html = `<h2>${esc(name)} on all ${fmtNum(q.count)}?</h2>${kv([
    ["Takes about", `${esc(fmtEta(q.wall_seconds))} <span class="dim">(${q.lanes} at a time)</span>`, null],
    ["Written to the drives", esc(fmtSize(q.share_bytes)), null],
    ["Room needed on this PC", `${esc(fmtSize(q.work_bytes))} <span class="dim">(per job)</span>`, null],
  ])}${swapNote(action)}<p class="dim small">Videos that can't be done right now are skipped and listed.</p>`;
  if (!(await ask(html, `Queue ${fmtNum(q.count)}`))) return;
  try {
    const r = await api("/api/jobs/bulk", { method: "POST", body: { tag, action } });
    toast(`Queued ${fmtNum(r.queued.length)}.${r.skipped.length ? ` Skipped ${r.skipped.length}: ${r.skipped[0].why}` : ""}`, 8000);
  } catch (e) { toast(e.message); }
}

function clipTestsFor(card, m) { // which test clip(s) can settle open questions on this TV
  const v = (m && m.video) || {};
  const tests = [];
  if (card.status === "test") {
    if (card.picture_status === "test" && v.dolby_vision && v.dolby_vision.profile === 8) tests.push("dv8");
    else if (card.picture_status === "test" && v.hdr10plus) tests.push("hdr10plus");
    else if (card.sound_status === "test" && (m.audio || []).some((a) => a.codec === "dts")) tests.push("dts");
    else tests.push("general");
  }
  if (v.dolby_vision && v.dolby_vision.profile === 8 && card.picture && card.picture.level === "info" && !tests.includes("dv8")) tests.push("dv8");
  if (v.hdr10plus && (card.notes || []).some((n) => n.term === "hdr10plus" && /this TV may not use it/i.test(n.text)) && !tests.includes("hdr10plus")) tests.push("hdr10plus");
  return tests;
}

// ------------------------------------------------------------------ shrink options with live numbers
// The option lists come from /api/encoders when the encoder update is installed; until then these defaults.
const ENC_FALLBACK = {
  codecs: [{ id: "hevc", label: "HEVC" }, { id: "av1", label: "AV1" }],
  hardware: [{ id: "gpu", label: "GPU (NVENC)" }, { id: "cpu", label: "CPU" }, { id: "hybrid", label: "GPU + CPU" }],
  presets: [{ id: "archive", label: "Archive", target_vmaf: 97 }, { id: "excellent", label: "Excellent", target_vmaf: 95 },
    { id: "great", label: "Great", target_vmaf: 93 }, { id: "good", label: "Good", target_vmaf: 90 }, { id: "compact", label: "Compact", target_vmaf: 87 }],
  speeds: [{ id: "fast", label: "Fast" }, { id: "balanced", label: "Balanced" }, { id: "slow", label: "Slow" }],
  defaults: { codec: "hevc", hardware: "cpu", preset: "excellent", speed: "balanced", cap_1080p: false, audio: "all", subs: "keep" },
  calibrated: false, fallback: true,
};
// Rough size factors for the stub only (relative to Excellent HEVC); the real numbers come from /api/estimate.
const STUB_PRESET = { archive: 1.45, excellent: 1, great: 0.8, good: 0.62, compact: 0.5 };
let ENC = null;
const optItems = (list) => (list || []).map((x) => (typeof x === "string" ? { id: x, label: x.replace(/^./, (c) => c.toUpperCase()) } : x));
async function loadEncoders() {
  if (ENC) return ENC;
  try { const r = await api("/api/encoders"); ENC = { ...ENC_FALLBACK, ...r, fallback: false }; }
  catch { ENC = ENC_FALLBACK; }
  return ENC;
}
function encOpts() {
  const def = (ENC || ENC_FALLBACK).defaults || ENC_FALLBACK.defaults;
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("reeldeal.enc") || "{}"); } catch { saved = {}; }
  return supportedOptions({ ...ENC_FALLBACK.defaults, ...def, ...saved });
}
function supportedOptions(o) {
  const a = ENC && ENC.available;
  if (!a || !a[o.codec + "_nvenc"]) o.hardware = "cpu";
  return o;
}
function saveEncOpts(o) { try { localStorage.setItem("reeldeal.enc", JSON.stringify(o)); } catch { /* private mode */ } }

function encPanelHtml(d) {
  const E = ENC || ENC_FALLBACK, o = encOpts();
  const sel = (key, list, label) => `<label class="muted small">${label} <select data-enc="${key}">${optItems(list).map((x) =>
    `<option value="${esc(x.id)}"${String(o[key]) === String(x.id) ? " selected" : ""}>${esc(x.label)}${x.target_vmaf ? ` (${x.target_vmaf})` : ""}</option>`).join("")}</select></label>`;
  const res4k = (d.row || {}).res === "4K";
  return `<div class="encpanel" data-encfile="${d.id}">
    <div class="actions">${sel("preset", E.presets, term("vmaf", "Quality"))}${sel("codec", E.codecs, term("codec", "Codec"))}
      ${sel("hardware", E.hardware, "On")}${sel("speed", E.speeds, "Speed")}</div>
    <div class="actions">
      ${res4k ? `<label class="muted small"><input type="checkbox" data-enc="cap_1080p"${o.cap_1080p ? " checked" : ""}> Make it 1080p</label>` : ""}
      <label class="muted small">Sound <select data-enc="audio"><option value="all"${o.audio !== "main_dd" ? " selected" : ""}>Keep all tracks</option>
        <option value="main_dd"${o.audio === "main_dd" ? " selected" : ""}>Main track + Dolby Digital</option></select></label>
      <label class="muted small">Subtitles <select data-enc="subs"><option value="keep"${o.subs !== "strip" ? " selected" : ""}>Keep</option>
        <option value="strip"${o.subs === "strip" ? " selected" : ""}>Remove</option></select></label></div>
    <div class="estout" id="estout-${d.id}" aria-live="polite"><span class="dim">Working out the numbers...</span></div></div>`;
}

let estSeq = 0, estTimer = null;
const DRAWER = { d: null }; // the file shown in the drawer, for the stub estimate
function scheduleEstimate(fileId, delay = 200) {
  clearTimeout(estTimer);
  const out = $(`#estout-${fileId}`);
  if (out) out.classList.add("stale"); // numbers fade while new ones are on the way, so you see it reacting
  estTimer = setTimeout(() => refreshEstimate(fileId), delay);
}
async function refreshEstimate(fileId) {
  const seq = ++estSeq, o = encOpts();
  const out = () => $(`#estout-${fileId}`);
  let html;
  try {
    const r = await api("/api/estimate", { method: "POST", body: { file_ids: [+fileId], ...o }, timeout: 20000 });
    const it = (r.items || [])[0];
    html = it ? estItemHtml(it, r) : `<span class="dim">No estimate for this one.</span>`;
  } catch (e) {
    if (e.status === 404 || e.status === 405) html = await stubEstimateHtml(fileId, o);
    else html = `<span class="errtext small">${esc(e.message)}</span>`;
  }
  if (seq !== estSeq || !out()) return; // a newer change already asked again, or the drawer closed
  out().innerHTML = html;
  out().classList.remove("stale");
}
const BASIS = { measured: "measured with a real sample", calibrated: "from calibration on your files", ballpark: "ballpark" };
function estItemHtml(it) {
  const size = (DRAWER.d && DRAWER.d.size) || 0;
  const pct = size && it.savings != null ? ` (${Math.round((it.savings / size) * 100)}%)` : "";
  return `${it.problem ? `<div class="warntext small">${esc(it.problem)}</div>` : ""}${kv([
    ["After shrinking", `about <b>${esc(fmtSize(it.est_bytes))}</b>${it.est_bytes_low ? ` <span class="dim">(${esc(fmtSize(it.est_bytes_low))} to ${esc(fmtSize(it.est_bytes_high))})</span>` : ""}`, "ballpark"],
    ["Space freed", it.savings > 0 ? `about ${esc(fmtSize(it.savings))}${pct}` : "none - it would not get smaller", null],
    it.target_vmaf ? ["Quality target", esc(`VMAF ${it.target_vmaf}`), "vmaf"] : null,
    it.est_seconds ? ["Takes about", esc(fmtEta(it.est_seconds)), null] : null,
  ])}${(it.warnings || []).length ? `<div class="estwarn">${it.warnings.map((w) =>
    `<div class="warntext small"><span class="lvl warn">!</span> ${esc(typeof w === "string" ? w : w.text || w.message || JSON.stringify(w))}</div>`).join("")}</div>` : ""}
  <div class="dim small">${esc(BASIS[it.basis] || it.basis || "")}${it.encoder ? ` &middot; ${esc(it.encoder)}` : ""}</div>`;
}
async function stubEstimateHtml(fileId, o) {
  // Until the encoder update lands: scale this file's own ballpark by preset/codec. Honest label, rough numbers.
  const d = DRAWER.d && String(DRAWER.d.id) === String(fileId) ? DRAWER.d : null;
  const est = d && d.analysis && d.analysis.estimate;
  if (!est || !est.est_size) return `<span class="dim">No size estimate for this one.</span>`;
  let bytes = est.est_size * (STUB_PRESET[o.preset] || 1) * (o.codec === "av1" ? 0.8 : 1);
  if (o.cap_1080p && (d.row || {}).res === "4K") bytes *= 0.4;
  bytes = Math.min(bytes, d.size);
  let secs = null;
  try { secs = (await api(`/api/jobs/quote?${new URLSearchParams({ file_id: fileId, action: "shrink", preset: o.preset })}`)).seconds; } catch { /* leave it out */ }
  if (o.hardware === "cpu" && secs) secs *= o.codec === "av1" ? 3 : 4;
  return estItemHtml({ est_bytes: Math.round(bytes), est_bytes_low: Math.round(bytes * 0.65), est_bytes_high: Math.round(bytes * 1.35),
    savings: d.size - Math.round(bytes), target_vmaf: (optItems(ENC_FALLBACK.presets).find((x) => x.id === o.preset) || {}).target_vmaf,
    est_seconds: secs, basis: "ballpark" }) + `<div class="dim small">Rough: the encoder update isn't installed yet, so these numbers only scale the ballpark.</div>`;
}
function onEncChange(e) {
  const t = e.target;
  if (!t.dataset || t.dataset.enc === undefined) return;
  const o = encOpts();
  o[t.dataset.enc] = t.type === "checkbox" ? t.checked : t.value;
  supportedOptions(o);
  saveEncOpts(o);
  const panel = t.closest("[data-encfile]");
  if (panel) {
    panel.querySelector('[data-enc="hardware"]').value = o.hardware;
    scheduleEstimate(panel.dataset.encfile);
  }
}
document.addEventListener("change", onEncChange);

function ignoreHtml(d) {
  return d.ignored
    ? `<div class="banner small section">You marked this video as can't fix, so it no longer shows up as a problem.
        <button class="btn small" data-ignore="${d.id}" data-on="0">Stop ignoring</button></div>`
    : `<div class="section"><button class="btn small" data-ignore="${d.id}" data-on="1">Can't fix this - stop warning me</button>
        <span class="dim small">Hides it from problem lists and bulk fixes. Replacing the file brings it back.</span></div>`;
}
function actionsHtml(d) {
  const a = d.analysis, est = a && a.estimate, m = d.media;
  if (!est || d.status !== "ok") return "";
  const busy = JOBS.active.find((j) => j.file_id === d.id);
  if (busy) {
    return `<div class="section"><h3>Working on it</h3><div class="line">${chip(JOB_STATE[busy.state]?.cls || "info", esc(JOB_STATE[busy.state]?.label || busy.state))}
      <span>${esc(ACTION[busy.action]?.verb || busy.action)}</span><span class="spacer"></span><a class="btn small" href="#/queue">Open the queue</a></div></div>`;
  }
  const btn = (action, label, extra = "", cls = "") =>
    `<button class="btn ${cls}" data-job="${action}" data-file="${d.id}"${extra}>${esc(label)}</button>`;
  const out = [];
  for (const f of est.fixes || []) {
    if (f.id === "default-track") out.push(btn("free-fix", ACTION["free-fix"].label, "", "primary"));
    if (f.id === "add-dd") out.push(btn("add-dd", ACTION["add-dd"].label));
  }
  const shrinkish = ["shrink", "shrink_fix"].includes(est.verdict);
  if (shrinkish || est.sample_candidate || est.measured) out.push(btn("sample", est.measured ? "Sample again" : ACTION.sample.label));
  if (shrinkish) out.push(btn("shrink", "Shrink", "", est.fixes && est.fixes.length ? "" : "primary"));
  for (const c of a.playback || []) {
    for (const t of clipTestsFor(c, m)) {
      const lbl = t === "general" ? `Make test clip for ${setupShort({ name: c.setup_name })}`
        : `Test ${CLIP_TEST[t] || t} on ${setupShort({ name: c.setup_name })}`;
      out.push(btn("test-clip", lbl, ` data-test="${t}" data-setup="${esc(c.setup_id)}"`));
    }
  }
  if (!out.length) return "";
  return `<div class="section"><h3>Do it</h3>${shrinkish || est.sample_candidate || est.measured ? encPanelHtml(d) : ""}<div class="actions">${out.join("")}</div>
    <div class="dim small section">Each one shows the time and space it needs before anything starts. ${qi("safe-swap")}</div></div>`;
}

function jobTitle(j) {
  return `<span class="t-title clickable" ${j.file_id ? `data-open="${j.file_id}" tabindex="0"` : ""}>${esc(j.title || basename(j.path) || "?")}</span>`;
}

function jobResult(j) {
  const r = j.result || {};
  if (j.action === "sample" && (r.cq != null || r.vmaf_mean != null || r.preset)) {
    return r.passed && r.cq != null ? `VMAF ${(+r.vmaf_mean || 0).toFixed(1)} at CQ ${r.cq}${r.projected_size ? `, about ${fmtSize(r.projected_size)} after shrinking` : ""}`
      : `couldn't reach ${r.preset || "target"} quality (best VMAF ${(+r.vmaf_mean || 0).toFixed(1)})`;
  }
  if (j.action === "test-clip" && r.clip) return `Clip: ${basename(r.clip)}`;
  if (r.size_after) return `${fmtSize(r.size_before)} \u2192 ${fmtSize(r.size_after)}`;
  return "";
}

const LANE_OF = { "free-fix": "remux", "add-dd": "remux", "test-clip": "remux", sample: "gpu", shrink: "gpu" };
const LANE_LABEL = { remux: "Quick fixes", gpu: "GPU encoder", cpu: "CPU encoder", encode: "Encoder" };
const laneOf = (j) => j.lane || LANE_OF[j.action] || "encode";
// ffmpeg's speed jumps around (scene changes, disk hiccups): smooth the ETA so it doesn't bounce 3 min -> 40 min -> 5 min.
const ETA_SMOOTH = new Map();
function smoothEta(j) {
  if (j.eta_sec == null || j.state !== "running") { ETA_SMOOTH.delete(j.id); return null; }
  const prev = ETA_SMOOTH.get(j.id);
  const v = prev == null || Math.abs(prev - j.eta_sec) > prev ? j.eta_sec : prev * 0.7 + j.eta_sec * 0.3;
  ETA_SMOOTH.set(j.id, v);
  return v;
}
function waitLeft(j) { return j.not_before ? Math.max(0, Math.round(j.not_before - Date.now() / 1000)) : 0; }
function jobMeta(j) {
  const pct = Math.round((j.progress || 0) * 100);
  const eta = smoothEta(j);
  const retryIn = j.state === "queued" ? waitLeft(j) : 0;
  let first;
  if (j.state === "queued") {
    if (retryIn) first = `retrying in ${retryIn < 60 ? `${retryIn} s` : fmtEta(retryIn)}`;
    else {
      const line = (JOBS.active || []).filter((x) => x.state === "queued" && laneOf(x) === laneOf(j));
      const pos = line.findIndex((x) => x.id === j.id) + 1;
      first = pos > 1 ? `waiting - ${pos}${["", "st", "nd", "rd"][pos] || "th"} in line` : "waiting for a free slot";
    }
  } else if (["verifying", "swapping"].includes(j.state)) first = `${pct}% \u00B7 ${j.state === "verifying" ? "checking the new file" : "swapping files"}`;
  else first = `${pct}%`;
  if (j.state === "queued" && retryIn && j.stage) first = String(j.stage).replace(/in \d+ s$/, `in ${retryIn} s`);
  return [first, j.state === "running" && j.stage ? j.stage : "",
    eta != null ? `about ${fmtEta(eta)} left` : "",
    j.speed && j.state === "running" ? `${(+j.speed).toFixed(1)}\u00D7 realtime` : "",
    j.attempts > 1 ? `attempt ${j.attempts}` : "",
    j.started && j.state !== "queued" ? `running ${fmtElapsed(Date.now() / 1000 - j.started)}` : ""].filter(Boolean).join(" \u00B7 ");
}
function barHtml(j) {
  const pct = Math.round((j.progress || 0) * 100);
  const indet = ["verifying", "swapping"].includes(j.state) || (j.state === "running" && !pct && j.eta_sec == null);
  return `<div class="bar${indet ? " indet" : ""}${j.state === "queued" ? " waiting" : ""}"><span style="width:${j.state === "queued" ? 0 : indet ? 30 : Math.max(1, pct)}%"></span></div>`;
}
function controlButton(action, label, id = "") {
  return `<button class="btn small" data-control="${action}" data-target="${id}">${label}</button>`;
}

function policyHtml() {
  const p = JOBS.policy || {};
  const hours = p.start ? `${p.start} to ${p.end} local time` : "Any time";
  return `<div class="actions">
    ${p.paused ? controlButton("resume", "Resume queue") : controlButton("pause", "Pause queue")}
    ${controlButton("schedule", "Schedule & limits")}
    ${p.closed ? controlButton("run-now", "Run outside hours") : p.override ? controlButton("use-schedule", "Return to schedule") : ""}
    </div><p class="meta">${p.plex ? (p.plex === "playing" ? "Waiting for Plex playback to finish. " : p.plex === "checking" ? "Checking Plex. " : "Plex unavailable. Waiting to reconnect. ") : ""}${p.paused ? "Queue paused. " : ""}${p.closed ? "Outside scheduled hours. " : ""}
    ${p.override ? "Hours overridden until the next opening. " : ""}${hours} · ${p.max_jobs ? "Up to " + p.max_jobs + " at once" : "Default lane limits"}</p>`;
}

async function changeQueue(button) {
  const body = {action: button.dataset.control};
  if (button.dataset.target) body.id = Number(button.dataset.target);
  if (body.action === "schedule") {
    const p = JOBS.policy || {};
    if (!await ask(`<h2>Schedule & limits</h2>
      <label><input id="hours" type="checkbox" ${p.start ? "checked" : ""}> Use daily hours on this PC</label>
      <p><label>Start <input id="qstart" type="time" value="${p.start || "22:00"}"></label>
      <label>End <input id="qend" type="time" value="${p.end || "06:00"}"></label></p>
      <label>Maximum simultaneous jobs <input id="qmax" type="number" min="1" max="64" placeholder="Default" value="${p.max_jobs || ""}"></label>
      <p class="muted">An earlier end time runs overnight. Leave the maximum blank for normal lane limits. Saving ends any hours override.</p>`, "Save")) return;
    if ($("#hours").checked) Object.assign(body, {start: $("#qstart").value, end: $("#qend").value});
    if ($("#qmax").value) body.max_jobs = Number($("#qmax").value);
  }
  try {
    await api("/api/jobs/control", {method: "POST", body});
    await refreshJobs();
  } catch (err) { toast(err.message); }
}

function activeJobHtml(j) {
  const st = JOB_STATE[j.state] || { cls: "info", label: j.state };
  const canCancel = ["queued", "running", "verifying"].includes(j.state);
  const queued = j.state === "queued";
  const controls = queued || (j.state === "running" && j.resume && (j.stage || "").startsWith("encoding"));
  const label = j.paused && controls ? chip("warn", queued ? "Paused" : "Pausing") : j.state === "queued" && waitLeft(j) ? chip("warn", "Will retry") : chip(st.cls, esc(st.label));
  return `<div class="job" data-job-id="${j.id}"><div>${label} <b>${esc(ACTION[j.action]?.verb || j.action)}</b> ${jobTitle(j)}
      <div class="meta">${esc(jobMeta(j))}</div>${j.state === "queued" && j.error ? `<div class="dim small">${esc(j.error)}</div>` : ""}</div>
    <div class="actions">${controls ? controlButton(j.paused ? "resume" : "pause", j.paused ? "Resume" : "Pause", j.id) : ""}
    ${queued ? controlButton("up", "Move up", j.id) + controlButton("down", "Move down", j.id) : ""}
    ${canCancel ? `<button class="btn small danger" data-cancel="${j.id}">Cancel</button>` : ""}</div>
    ${barHtml(j)}</div>`;
}
function lanesHtml() {
  const a = JOBS.active || [];
  if (!a.length) return "";
  let lanes = JOBS.lanes;
  if (!lanes) { // older server: work it out from the jobs
    lanes = {};
    for (const j of a) {
      const l = (lanes[laneOf(j)] ||= { busy: 0, limit: null });
      if (j.state !== "queued") l.busy++;
    }
  }
  return `<div class="lanes">${Object.entries(lanes).filter(([k, l]) => l.busy || a.some((j) => laneOf(j) === k)).map(([k, l]) => {
    const mine = a.filter((j) => laneOf(j) === k);
    const waiting = mine.filter((j) => j.state === "queued").length;
    const left = mine.filter((j) => j.state === "running").map((j) => ETA_SMOOTH.get(j.id) ?? j.eta_sec).filter((x) => x != null);
    return `<div class="lane"><b>${esc(LANE_LABEL[k] || k)}</b> <span class="muted small">${l.busy}${l.limit ? ` of ${l.limit}` : ""} busy${waiting ? ` \u00B7 ${waiting} waiting` : ""}${left.length ? ` \u00B7 current one done in ${esc(fmtEta(Math.max(...left)))}` : ""}</span></div>`;
  }).join("")}</div>`;
}
// A refusal (nothing to do, video gone...) ended before ffmpeg ran: no file was touched, so it's "Skipped", not red.
const isRefused = (j) => j.state === "failed" && !!(j.result && j.result.refused);
const canRetry = (j) => ["failed", "cancelled"].includes(j.state) && !isRefused(j) && !j.file_ignored;
// What "Clear history" removes: never done jobs (they hold Undo) and never one with a swap journal.
const canClear = (j) => ["failed", "cancelled", "undone"].includes(j.state) && !j.journal;

function answersHtml(j) {
  const r = j.result || {};
  const setups = (LIB && LIB.setups) || SETUPS;
  const want = j.params && j.params.setup_id;
  const list = setups.filter((s) => !want || s.id === want);
  if (!r.outcomes || !list.length) return "";
  const done = new Set((r.answers || []).map((x) => x.setup_id));
  return `<div class="answers">${list.map((s) => done.has(s.id)
    ? `<div class="meta">${esc(s.name)}: answered ${esc(OUTCOME[(r.answers.find((x) => x.setup_id === s.id) || {}).outcome] || "")}</div>`
    : `<div class="actions"><span class="meta">How did the ${esc(CLIP_TEST[r.test] || "")} clip play on ${esc(s.name)}?</span>${r.outcomes.map((o) =>
      `<button class="btn small" data-answer="${j.id}" data-setup="${esc(s.id)}" data-outcome="${o}">${esc(OUTCOME[o] || o)}</button>`).join("")}</div>`).join("")}</div>`;
}

function recentJobHtml(j) {
  const refused = isRefused(j);
  const quiet = refused || (j.file_ignored && j.state === "failed"); // a can't-fix video's failure isn't news
  const st = refused ? { cls: "muted", label: "Skipped" } : quiet ? { cls: "muted", label: "Ignored" }
    : JOB_STATE[j.state] || { cls: "muted", label: j.state };
  const took = j.started && j.finished ? fmtEta(j.finished - j.started) : "";
  const res = j.state === "done" ? jobResult(j) : "";
  const canUndo = j.state === "done" && j.undo && ["free-fix", "add-dd", "shrink"].includes(j.action);
  return `<div class="job"><div>${chip(st.cls, esc(st.label))} <b>${esc(ACTION[j.action]?.verb || j.action)}</b> ${jobTitle(j)}
      <div class="meta">${esc([ago(j.finished || j.created), took ? `took ${took}` : "", res].filter(Boolean).join(" \u00B7 "))}</div></div>
    <div>${canUndo && j.action === "shrink" ? `<button class="btn small" data-compare="${j.id}">Compare frames</button>` : ""}${canUndo ? `<button class="btn small" data-undo="${j.id}">Undo</button>` : ""}${canRetry(j)
      ? `<button class="btn small${j.resume && j.resume.chunks_done ? " primary" : ""}" data-retry="${j.id}">${j.resume && j.resume.chunks_done
        ? `Resume from chunk ${j.resume.chunks_done + 1} of ${j.resume.chunks_total}` : "Retry"}</button>` : ""}</div>
    ${j.error ? `<div class="${quiet ? "dim small" : "err"}">${esc(j.error)}</div>` : ""}
    ${j.state === "done" && j.action === "test-clip" ? answersHtml(j) : ""}</div>`;
}

function queueBodyHtml() {
  const a = JOBS.active || [], r = JOBS.recent || [];
  const failed = r.filter(canRetry).length, clearable = r.filter(canClear).length;
  const waiting = a.filter((j) => j.state === "queued").length;
  return `<div class="glass card"><div class="row"><h2 style="margin:0">Working now</h2><span class="spacer"></span>
      ${waiting ? `<button class="btn small" data-clearqueue>Clear queue (${fmtNum(waiting)} waiting)</button>` : ""}</div>${policyHtml()}<div id="lanes">${lanesHtml()}</div><div class="joblist">${a.length ? a.map(activeJobHtml).join("")
    : `<div class="muted">Nothing running. Start a fix from a video's details, or from the dashboard.</div>`}</div></div>
    <div class="glass card section"><div class="row"><h2 style="margin:0">History</h2><span class="spacer"></span>
      ${failed > 1 ? `<button class="btn small" data-retryall>Retry all ${failed}</button>` : ""}
      ${clearable ? `<button class="btn small" data-clearhist>Clear history</button>` : ""}
      ${r.some((j) => j.action === "test-clip" && j.state === "done") ? `<button class="btn small" data-action="delclips">Delete test clips</button>` : ""}</div>
      <div class="joblist">${r.length ? r.map(recentJobHtml).join("") : `<div class="muted">Nothing yet.</div>`}</div>
      <div class="dim small section">Originals are kept in ${term("quarantine", "quarantine")} on the same drive. ReelDeal never deletes them; you do, when you're happy.</div></div>`;
}

async function viewQueue() {
  try { JOBS = await api("/api/jobs"); } catch { /* keep what the live feed gave */ }
  if (!LIB) { try { await loadLibrary(); } catch { /* answers just won't show */ } }
  return `<h1>Queue</h1><p class="sub">Fixes, samples and shrinks. Pauses and closing hours stop new jobs. Chunked encodes pause at a chunk boundary. Other active work finishes safely.</p><div id="queuebody">${queueBodyHtml()}</div>`;
}

function updateJobPill() {
  const pill = $("#jobpill"), a = JOBS.active || [];
  const run = a.filter((j) => j.state !== "queued");
  if (!a.length) { pill.hidden = true; return; }
  const top = run[0];
  const eta = top ? (ETA_SMOOTH.get(top.id) ?? top.eta_sec) : null;
  pill.innerHTML = `<span class="dot"></span>${run.length ? `Working${top ? ` &middot; ${Math.round((top.progress || 0) * 100)}%${eta != null ? ` &middot; ${esc(fmtEta(eta))}` : ""}` : ""}`
    : a.some((j) => waitLeft(j)) ? "Retrying soon" : "Waiting"}${a.length > 1 ? ` &middot; ${a.length} jobs` : ""}`;
  pill.hidden = false;
}

function onJobs(next) {
  const before = new Map((JOBS.active || []).map((j) => [j.id, j]));
  JOBS = next || JOBS;
  updateJobPill();
  const nowActive = new Set((JOBS.active || []).map((j) => j.id));
  let anyFinished = false;
  for (const [id, j] of before) {
    if (nowActive.has(id)) continue;
    const fin = (JOBS.recent || []).find((x) => x.id === id);
    if (!fin) continue;
    anyFinished = true;
    LIB = null; // a finished job changes that file's verdict
    if (fin.state === "cancelled") toast("Job cancelled.");
    if (drawerId && String(drawerId) === String(fin.file_id)) openFile(drawerId);
  }
  if (anyFinished) softRefresh();
  const qb = $("#queuebody");
  if (!qb) return;
  const sig = JSON.stringify([JOBS.policy, (JOBS.active || []).map((j) => [j.id, j.state, j.paused, !!j.resume, (j.stage || "").startsWith("encoding"), j.attempts || 0, !!waitLeft(j)]),
    (JOBS.recent || []).map((j) => [j.id, j.state, ((j.result || {}).answers || []).length, (j.resume || {}).chunks_done || 0])]);
  if (sig !== queueSig) { queueSig = sig; qb.innerHTML = queueBodyHtml(); return; }
  for (const j of JOBS.active || []) { // same jobs, new numbers: patch in place so buttons don't jump under a finger
    const row = qb.querySelector(`[data-job-id="${j.id}"]`);
    if (!row) continue;
    const tmp = document.createElement("div");
    tmp.innerHTML = activeJobHtml(j);
    const meta = row.querySelector(".meta"), fresh = tmp.querySelector(".meta");
    if (meta && fresh) meta.textContent = fresh.textContent;
    const bar = row.querySelector(".bar"), freshBar = tmp.querySelector(".bar");
    if (bar && freshBar) { bar.className = freshBar.className; bar.firstElementChild.style.width = freshBar.firstElementChild.style.width; }
  }
  const ln = $("#lanes");
  if (ln) ln.innerHTML = lanesHtml();
}
let queueSig = "";
async function refreshJobs() {
  try { onJobs(await api("/api/jobs")); } catch { /* the live feed will catch up */ }
}
// "Retrying in 40 s" and "running 3 min" count down/up between server updates.
setInterval(() => { if ((JOBS.active || []).length && $("#queuebody")) onJobs(JOBS); }, 1000);

// A finished job or scan changes verdicts: refresh what's on screen without throwing away the search box,
// the open groups or the scroll position (a full re-render used to jump the page under your finger).
async function softRefresh() {
  const { path } = currentRoute();
  if (path === "library" && $("#libbody")) {
    try { await loadLibrary(true); renderLibraryBody(); } catch { /* keep the old list */ }
  } else if (path === "") route();
}
// ------------------------------------------------------------------ router
const ROUTES = { "": viewDashboard, library: viewLibrary, scan: viewScan, queue: viewQueue, settings: viewSettings, cleanup: cleanup.view };
const AFTER = { library: bindLibrary, cleanup: cleanup.bind };
cleanup.setup({ api, esc, ask, toast, fmtSize, ago, resBadges, chip, openFile });

async function route() {
  const seq = ++renderSeq;
  const { path, params } = currentRoute();
  const fn = ROUTES[path] || viewDashboard;
  const name = ROUTES[path] ? path : "";
  document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("active", (a.dataset.route === "dashboard" ? "" : a.dataset.route) === name));
  hideTip();
  try {
    const html = await fn(params);
    if (seq !== renderSeq) return; // the user already moved on
    view.innerHTML = html;
    if (AFTER[name]) AFTER[name]();
    if (name === "") lastDashRefresh = Date.now();
    if (name === "queue") queueSig = "";
  } catch (e) {
    if (seq !== renderSeq) return;
    view.innerHTML = `<div class="glass card"><h2>Couldn't load this page</h2><p class="muted">${esc(e.message)}</p>
      <p class="dim small">Is ReelDeal still running? Restart it with run.ps1 if the window was closed.</p></div>`;
  }
}

// ------------------------------------------------------------------ events (delegated, so re-renders need no re-binding)
document.addEventListener("click", async (e) => {
  const q = e.target.closest(".qi");
  if (q) { // the little ? badges: tap to see the explanation (touch screens), never navigate
    e.preventDefault();
    e.stopPropagation();
    if (tipFor === q && !tip.hidden) hideTip(); else showTip(q);
    return;
  }
  const m = e.target.closest("[data-modal]");
  if (m) return closeModal(m.dataset.modal === "yes");
  const control = e.target.closest("[data-control]");
  if (control) return changeQueue(control);
  const jb = e.target.closest("[data-job],[data-bulk],[data-cancel],[data-undo],[data-answer],[data-retry],[data-retryall],[data-clearhist],[data-clearqueue]");
  if (jb) { e.preventDefault(); e.stopPropagation(); return jobClick(jb); }
  const el = e.target.closest("[data-action],[data-ignore],[data-open],[data-go],[data-show],[data-tag],[data-kind],[data-add],[data-remove],[data-tvdel]");
  if (!el) return;
  if (el.dataset.action === "close") return closeDrawer();
  if (el.dataset.ignore) {
    const id = el.dataset.ignore, on = el.dataset.on === "1";
    el.disabled = true;
    try {
      await api(`/api/file/${encodeURIComponent(id)}/ignore`, { method: "POST", body: { ignore: on } });
      toast(on ? "Ignored. It won't show up as a problem any more." : "Back on the problem lists.");
      LIB = null;
      route();
      return openFile(Number(id));
    } catch (err) { toast(err.message); el.disabled = false; }
    return;
  }
  if (el.dataset.open) return openFile(el.dataset.open);
  if (el.dataset.go) { ui.q = ""; location.hash = el.dataset.go; return; } // a dashboard card shows its whole category
  if (el.dataset.show !== undefined) {
    const s = el.dataset.show;
    if (ui.open.has(s)) ui.open.delete(s); else ui.open.add(s);
    return renderLibraryBody();
  }
  if (el.dataset.tag !== undefined) {
    ui.tag = el.dataset.tag;
    history.replaceState(null, "", ui.tag ? `#/library?f=${encodeURIComponent(ui.tag)}` : "#/library");
    document.querySelectorAll("#filters .chip").forEach((c) => c.classList.toggle("sel", c.dataset.tag === ui.tag));
    return renderLibraryBody();
  }
  if (el.dataset.kind) {
    ui.kind = el.dataset.kind;
    document.querySelectorAll("#kind button").forEach((b) => b.classList.toggle("on", b.dataset.kind === ui.kind));
    return renderLibraryBody();
  }
  if (el.dataset.add) return addSource(el.dataset.add);
  if (el.dataset.remove) {
    try { await api("/api/sources", { method: "DELETE", body: { path: el.dataset.remove } }); route(); }
    catch (err) { toast(err.message); }
    return;
  }
  if (el.dataset.action === "scan") {
    el.disabled = true;
    try { scanState = await api("/api/scan", { method: "POST", body: {} }); updatePill(); const p = $("#scanprog"); if (p) p.innerHTML = progressHtml(scanState); }
    catch (err) { toast(err.message); el.disabled = false; }
    return;
  }
  if (el.dataset.action === "tvadd") {
    TVEDIT.setups.push({ name: "", player: TVEDIT.players[0].id, tv: {}, network: "wifi" });
    return renderTvEditor();
  }
  if (el.dataset.tvdel !== undefined) { TVEDIT.setups.splice(+el.dataset.tvdel, 1); return renderTvEditor(); }
  if (el.dataset.action === "tvsave") {
    el.disabled = true;
    try {
      const r = await api("/api/setups", { method: "PUT", body: { setups: TVEDIT.setups } });
      LIB = null;
      toast(`Saved. Re-checked ${fmtNum(r.reanalyzed)} videos against your TVs.`);
      route();
    } catch (err) { toast(err.message); el.disabled = false; }
    return;
  }
  if (el.dataset.action === "plexcheck") {
    const out = $("#plexres");
    out.textContent = "Asking Plex...";
    try {
      const r = await api("/api/plex/check", { method: "POST", body: {} });
      out.innerHTML = r.ok ? `<span class="lvl ok">✓</span> Plex answered. Libraries: ${r.libraries.map((l) => esc(l.title)).join(", ") || "none"}`
        : `<span class="lvl bad">✕</span> ${esc(r.why)}`;
    } catch (err) { out.textContent = err.message; }
    return;
  }
  if (el.dataset.action === "plexclear") {
    try { await api("/api/plex", { method: "PUT", body: { token: "" } }); toast("Plex token removed."); route(); }
    catch (err) { toast(err.message); }
    return;
  }
  if (el.dataset.action === "delclips") {
    if (!(await ask(`<h2>Delete the test clips?</h2><p>Only the clips ReelDeal made are removed. Your movies aren't touched.</p>`, "Delete them", { danger: true }))) return;
    try { const r = await api("/api/test-clips", { method: "DELETE" }); toast(`Deleted ${fmtNum(r.removed.length)} clip${r.removed.length === 1 ? "" : "s"}.`); }
    catch (err) { toast(err.message); }
    return;
  }
  if (el.dataset.action === "cancel") {
    try { scanState = await api("/api/scan/cancel", { method: "POST", body: {} }); toast("Stopping after the files being read right now..."); }
    catch (err) { toast(err.message); }
  }
});

async function jobClick(el) {
  if (el.dataset.job) {
    const action = el.dataset.job, id = el.dataset.file, params = {};
    if (action === "shrink" || action === "sample") {
      Object.assign(params, encOpts());
      if (DRAWER.d && String(DRAWER.d.id) === String(id) && (DRAWER.d.row || {}).kind === "footage") params.profile = "footage";
    }
    if (action === "test-clip") { params.test = el.dataset.test; params.setup_id = el.dataset.setup; }
    return once(`job-${id}`, () => startJob(id, action, params, $("#drawer-body h1")?.textContent || ""));
  }
  if (el.dataset.bulk) return once(`bulk-${el.dataset.bulk}`, () => startBulk(el.dataset.bulk, el.dataset.bulkAction));
  if (el.dataset.retry) {
    el.disabled = true;
    return once(`retry-${el.dataset.retry}`, async () => {
      try {
        const j = await api(`/api/jobs/${el.dataset.retry}/retry`, { method: "POST", body: {} });
        toast(j && j.resume && j.resume.chunks_done ? `Resuming from chunk ${j.resume.chunks_done + 1} of ${j.resume.chunks_total}.` : "Queued again.");
        refreshJobs();
      } catch (err) {
        toast(err.status === 404 || err.status === 405 ? "Retry arrives with the next ReelDeal update." : err.message);
        el.disabled = false;
      }
    });
  }
  if (el.dataset.retryall !== undefined) {
    const ids = (JOBS.recent || []).filter(canRetry).map((j) => j.id);
    if (!ids.length) return;
    el.disabled = true;
    return once("retryall", async () => {
      let ok = 0, last = "";
      for (const id of ids) {
        try { await api(`/api/jobs/${id}/retry`, { method: "POST", body: {} }); ok++; } catch (err) { last = err.message; }
      }
      toast(ok ? `Queued ${ok} again.${last ? ` Some didn't: ${last}` : ""}` : last || "Nothing to retry.");
      refreshJobs();
      el.disabled = false;
    });
  }
  if (el.dataset.clearqueue !== undefined) {
    const n = (JOBS.active || []).filter((j) => j.state === "queued").length;
    if (!n) return;
    if (!(await ask(`<h2>Clear the queue?</h2><p>Cancels ${esc(fmtNum(n))} waiting job${n === 1 ? "" : "s"}, including paused work.
      Running jobs keep going. Use their Cancel button to stop them.</p>`, "Clear queue"))) return;
    el.disabled = true;
    return once("clearqueue", async () => {
      try {
        const r = await api("/api/jobs/clear-queue", { method: "POST", body: {} });
        toast(`Cancelled ${fmtNum(r.cancelled)} waiting job${r.cancelled === 1 ? "" : "s"}.`);
        await refreshJobs();
      } catch (err) { toast(err.message); el.disabled = false; }
    });
  }
  if (el.dataset.clearhist !== undefined) {
    const n = (JOBS.recent || []).filter(canClear).length;
    if (!n) return;
    if (!(await ask(`<h2>Clear history?</h2><p>Removes ${esc(fmtNum(n))} failed, skipped, cancelled and undone job${n === 1 ? "" : "s"} from the list.
      Finished fixes keep their Undo.</p>`, "Clear them"))) return;
    el.disabled = true;
    return once("clearhist", async () => {
      try {
        const r = await api("/api/jobs/clear", { method: "POST", body: {} });
        toast(`Cleared ${fmtNum(r.cleared)} job${r.cleared === 1 ? "" : "s"}.`);
        await refreshJobs();
      } catch (err) { toast(err.message); el.disabled = false; }
    });
  }
  if (el.dataset.cancel) {
    el.disabled = true;
    try { await api(`/api/jobs/${el.dataset.cancel}/cancel`, { method: "POST", body: {} }); }
    catch (err) { toast(err.message); el.disabled = false; }
    return;
  }
  if (el.dataset.undo) {
    const ok = await ask(`<h2>Undo this?</h2><p>The original comes back out of ${term("quarantine", "quarantine")} and the new file is set aside
      (renamed to <span class="mono">.reeldeal-undone</span>, not deleted).</p>`, "Undo it");
    if (!ok) return;
    try { await api(`/api/jobs/${el.dataset.undo}/undo`, { method: "POST", body: {} }); LIB = null; toast("Undone. The original is back."); route(); }
    catch (err) { toast(err.message); }
    return;
  }
  if (el.dataset.answer) {
    try {
      const r = await api(`/api/jobs/${el.dataset.answer}/clip-result`, { method: "POST", body: { setup_id: el.dataset.setup, outcome: el.dataset.outcome } });
      LIB = null;
      toast(`Thanks. ${Object.keys(r.change || {}).length ? "Updated that TV and re-checked" : "Noted. Re-checked"} ${fmtNum(r.reanalyzed)} videos.`);
      route();
    } catch (err) { toast(err.message); }
  }
}

document.addEventListener("change", async (e) => {
  const t = e.target;
  if (t.dataset && t.dataset.role !== undefined) {
    try {
      const r = await api("/api/sources", { method: "PATCH", body: { path: t.dataset.role, role: t.value } });
      LIB = null;
      toast(r.reanalyzed ? `Re-judged ${fmtNum(r.reanalyzed)} files.` : "Saved. It applies from the next scan.");
    } catch (err) { toast(err.message); route(); }
    return;
  }
  if (t.dataset && t.dataset.toggle !== undefined) {
    try { await api("/api/sources", { method: "PATCH", body: { path: t.dataset.toggle, enabled: t.checked } }); route(); }
    catch (err) { toast(err.message); t.checked = !t.checked; }
  }
});

function tvEditInput(e) { // keep the editor state in sync with what's typed/picked
  const card = e.target.closest?.("#tvedit [data-i]");
  if (!card || !TVEDIT) return;
  const x = TVEDIT.setups[+card.dataset.i];
  if (e.target.dataset.f) x[e.target.dataset.f] = e.target.value;
  if (e.target.dataset.cap) { x.tv = x.tv || {}; x.tv[e.target.dataset.cap] = e.target.value === "yes" ? true : e.target.value === "no" ? false : null; }
}
document.addEventListener("input", tvEditInput);
document.addEventListener("change", tvEditInput);

document.addEventListener("submit", async (e) => {
  if (e.target.id === "plexform") {
    e.preventDefault();
    const inp = $("#plextoken"), urlInp = $("#plexurl");
    const tok = inp.value.trim(), url = urlInp ? urlInp.value.trim() : "";
    const body = {};
    if (url) body.url = url;
    if (tok) body.token = tok;
    if (!Object.keys(body).length) return toast("Enter a Plex address or paste the token first.");
    try { await api("/api/plex", { method: "PUT", body }); inp.value = ""; toast("Plex settings saved."); route(); }
    catch (err) { toast(err.message); }
    return;
  }
  if (e.target.id !== "addsrc") return;
  e.preventDefault();
  const v = $("#newsrc").value.trim();
  if (v) addSource(v);
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (!modal.hidden) closeModal(false);
    else if (!tip.hidden) hideTip();
    else if (drawer.classList.contains("open")) closeDrawer();
    return;
  }
  if ((e.key === "Enter" || e.key === " ") && e.target.matches?.("[data-open],[data-go],[data-show],[data-tag],.qi")) {
    e.preventDefault();
    e.target.click();
  }
});
scrim.addEventListener("click", closeDrawer);
$("#scanpill").addEventListener("click", () => { location.hash = "#/scan"; });
$("#jobpill").addEventListener("click", () => { location.hash = "#/queue"; });
modal.addEventListener("click", (e) => { if (e.target === modal) closeModal(false); });
window.addEventListener("hashchange", () => { if (drawer.classList.contains("open")) closeDrawer(); route(); });

// ------------------------------------------------------------------ live scan progress (server-sent events)
function updatePill() {
  const s = scanState, pill = $("#scanpill");
  if (s && s.running) {
    const what = s.phase === "probing" && s.to_probe ? `${fmtNum(s.probed)} / ${fmtNum(s.to_probe)}` : `${fmtNum(s.found)} found`;
    pill.innerHTML = `<span class="dot"></span>Scanning &middot; ${esc(what)}`;
    pill.hidden = false;
  } else {
    pill.hidden = true;
  }
}

let es = null, esDown = false, esBackoff = 1000;
function setConn(down) {
  const b = $("#conn");
  if (b) b.hidden = !down;
  esDown = down;
}
function connectEvents() {
  if (es) es.close();
  es = new EventSource("/api/events");
  es.onopen = () => {
    esBackoff = 1000;
    if (esDown) { // back after a restart or a sleep: everything on screen may be stale
      setConn(false);
      LIB = null;
      refreshJobs();
      route();
      toast("Reconnected to ReelDeal.");
    }
  };
  es.onerror = () => {
    setConn(true);
    if (es.readyState === EventSource.CLOSED) { // the browser gave up: keep trying, slower each time
      setTimeout(connectEvents, esBackoff);
      esBackoff = Math.min(esBackoff * 2, 30000);
    }
  };
  es.onmessage = (e) => {
    if (esDown) setConn(false);
    const prev = scanState;
    try { scanState = JSON.parse(e.data); } catch { return; }
    updatePill();
    if (scanState.jobs) onJobs(scanState.jobs);
    jobAlerts(scanState.alerts || [], scanState.jobs?.recent || []);
    if (prev && prev.revision !== scanState.revision) { LIB = null; softRefresh(); }
    const { path } = currentRoute();
    const name = ROUTES[path] ? path : "";
    if (name === "scan") {
      const p = $("#scanprog");
      if (p) p.innerHTML = progressHtml(scanState);
      const btn = view.querySelector('[data-action="scan"]');
      if (btn && !scanState.running && prev && prev.running) route();
    }
    if (prev && prev.running && !scanState.running) {
      LIB = null; // stale now
      toast(scanState.message || "Scan finished.");
      softRefresh();
    } else if (scanState.running && name === "" && Date.now() - lastDashRefresh > 5000) {
      lastDashRefresh = Date.now();
      route();
    }
  };
}

// ------------------------------------------------------------------ start
(async function init() {
  try { GLOSSARY = await api("/api/glossary"); } catch { GLOSSARY = {}; }
  try {
    const st = await api("/api/status");
    const ver = $("#ver");
    ver.textContent = `v${st.version}`;
    ver.dataset.v = st.version;
    scanState = st.scan;
    LAST_SCAN = st.last_scan;
    updatePill();
  } catch { /* the page will show its own error */ }
  connectEvents();
  route();
})();

document.addEventListener("click", e => {
  const button = e.target.closest("[data-compare]");
  if (!button) return;
  const dialog = document.createElement("dialog");
  dialog.className = "glass card";
  dialog.style.cssText = "width:min(96vw,1500px);color:inherit;background:#101827";
  dialog.innerHTML = `<form method="dialog"><button class="btn small" style="float:right">Close</button></form>
    <h2>Compare frames</h2><label>Seconds from start <input type="number" required min="0" step="0.01" value="0"></label>
    <button class="btn small" data-load>Show both</button><p role="status"></p><div class="row"></div>`;
  document.body.append(dialog);
  dialog.onclose = () => dialog.remove();
  dialog.showModal();
  const load = dialog.querySelector("[data-load]"), status = dialog.querySelector("p"), pair = dialog.querySelector(".row");
  load.onclick = async () => {
    const input = dialog.querySelector("input");
    if (!input.reportValidity()) return;
    load.disabled = input.disabled = true;
    pair.replaceChildren();
    status.textContent = "Checking both files and decoding frames. Large videos may take several minutes.";
    try {
      const frames = await api(`/api/jobs/${button.dataset.compare}/frames?seconds=${Number(input.value)}`, {timeout: 900000});
      pair.innerHTML = ["Original", "Encoded"].map((label,i) =>
        `<div style="flex:1;min-width:0">${label}<img alt="${label}" style="width:100%" src="data:image/png;base64,${frames[i]}"></div>`).join("");
      status.textContent = `Both at ${Number(input.value)} s. Previews scaled to fit.`;
    } catch (err) { status.textContent = err.message; }
    finally { load.disabled = input.disabled = false; }
  };
  load.click();
});

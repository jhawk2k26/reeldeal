// ReelDeal "Clean up" page: swapped-out originals in quarantine, and movies stored twice.
// Deleting here is permanent (network drives have no Recycle Bin), so every delete goes through
// a modal that lists exactly what goes and only enables its button once "DELETE" is typed.

let h = null; // helpers from app.js: {api, esc, ask, toast, fmtSize, ago, resBadges, chip, openFile}
let Q = { items: [], total: 0 };
let D = { groups: [] };
let busy = false;

export function setup(helpers) { h = helpers; }

const canPick = (it) => !(it.linked && !it.replacement_exists);

function qStatus(it) {
  const { chip } = h;
  if (it.undone_copy) return chip("info", "a new version you undid");
  if (it.linked && it.replacement_exists) return chip("ok", "replaced by the new file ✓");
  if (it.linked) return chip("bad", "the new file is missing - this may be your only copy");
  return chip("warn", "no record of what replaced this");
}

function quarantineCard() {
  const { esc, fmtSize, ago } = h;
  const intro = `<p class="muted">When ReelDeal fixes or shrinks a file, it moves the original here instead of deleting it.
    The new versions are already in place - these are only kept so you can undo.</p>`;
  if (!Q.items.length) return `<div class="glass card"><h2>Swapped-out originals</h2>${intro}<div class="empty">Nothing in quarantine.</div></div>`;
  const rows = Q.items.map((it, i) => {
    const ok = canPick(it);
    return `<tr${ok ? "" : ' class="cu-locked"'}>
      <td><input type="checkbox" class="cu-pick" data-i="${i}"${ok ? "" : " disabled"} aria-label="Select"></td>
      <td><div class="t-title">${esc(it.title || it.display)}</div><div class="t-path" title="${esc(it.path)}">${esc(it.display || it.path)}</div></td>
      <td class="num">${esc(fmtSize(it.size))}</td>
      <td class="nowrap dim">${esc(ago(it.mtime))}</td>
      <td>${qStatus(it)}</td></tr>`;
  }).join("");
  return `<div class="glass card"><h2>Swapped-out originals</h2>${intro}
    <table class="lib cu-table"><thead><tr>
      <th><input type="checkbox" id="cu-all" aria-label="Select all"></th><th>File</th><th class="num">Size</th><th>Age</th><th>Status</th>
    </tr></thead><tbody>${rows}</tbody></table>
    <div class="row section"><span id="cu-sel" class="muted">Selected: 0 files</span><span class="spacer"></span>
      <button class="btn danger" id="cu-qdel" disabled>Delete selected</button></div></div>`;
}

function fileInfo(f) {
  const { esc, resBadges } = h;
  const bits = [f.codec_name, f.audio].filter((x) => x && typeof x === "string").map((s) => `<span class="badge">${esc(s)}</span>`).join("");
  return resBadges(f) + bits;
}

function dupCard() {
  const { esc, fmtSize, chip } = h;
  const intro = `<p class="muted">The same movie stored more than once. Keep the copy you like best and delete the rest.</p>`;
  if (!D.groups.length) return `<div class="glass card section"><h2>Duplicate movies</h2>${intro}<div class="empty">No movie appears twice.</div></div>`;
  const groups = D.groups.map((g) => {
    const live = g.files.filter((f) => f.exists).length;
    const files = g.files.map((f) => {
      const last = f.exists && live <= 1;
      const why = f.busy ? "A job is using this file right now" : last ? "This is the only copy left" : "";
      return `<div class="cu-file${f.exists ? "" : " cu-missing"}">
        <div class="cu-size">${esc(fmtSize(f.size))}</div>
        <div class="cu-meta"><div>${fileInfo(f)}${f.exists ? "" : chip("bad", "missing on disk")}${f.busy ? chip("info", "in use") : ""}</div>
          <a href="#" class="t-path cu-open" data-cu-open="${esc(f.id)}" title="${esc(f.path)}">${esc(f.path)}</a></div>
        <button class="btn danger small" data-cu-del="${esc(f.id)}"${f.busy || last ? ` disabled title="${esc(why)}"` : ""}>Delete this copy</button></div>`;
    }).join("");
    return `<div class="cu-group"><div class="cu-gtitle">${esc(g.title)}${g.year ? ` <span class="dim">(${esc(g.year)})</span>` : ""}
      <span class="dim small">${g.files.length} copies</span></div>${files}</div>`;
  }).join("");
  return `<div class="glass card section"><h2>Duplicate movies</h2>${intro}${groups}</div>`;
}

export async function view() {
  const [q, d] = await Promise.all([h.api("/api/cleanup/quarantine"), h.api("/api/cleanup/duplicates")]);
  Q = { items: (q && q.items) || [], total: (q && q.total) || 0 };
  D = { groups: (d && d.groups) || [] };
  return `<div id="cu-root"><h1>Clean up</h1>
    <p class="sub">Free up space by deleting files you no longer need. Nothing here is deleted until you confirm it.</p>
    ${quarantineCard()}${dupCard()}</div>`;
}

async function rerender() {
  const v = document.getElementById("view");
  try { v.innerHTML = await view(); bind(); } catch (e) { h.toast(e.message); }
}

// The confirm box: warning, exact list, then "type DELETE". Resolves true only for an exact "DELETE".
async function confirmDelete(bodyHtml) {
  const p = h.ask(`<h2>Delete forever?</h2>
    <div class="cu-warn">This can't be undone. Network drives (like P:) have no Recycle Bin.</div>${bodyHtml}
    <label class="cu-type">Type DELETE to confirm<input type="text" id="cu-confirm" autocomplete="off" spellcheck="false"></label>`,
    "Delete forever", { danger: true });
  const box = document.getElementById("modal-box");
  const input = box.querySelector("#cu-confirm"), yes = box.querySelector('[data-modal="yes"]');
  yes.disabled = true;
  input.addEventListener("input", () => { yes.disabled = input.value !== "DELETE"; });
  input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !yes.disabled) yes.click(); });
  input.focus();
  const ok = await p;
  return ok && input.value === "DELETE";
}

function listHtml(rows, totalLabel, total) {
  const { esc, fmtSize } = h;
  return `<ul class="cu-list">${rows.map(([name, size]) => `<li><span>${esc(name)}</span><span class="num">${esc(fmtSize(size))}</span></li>`).join("")}
    </ul><div class="cu-total"><span>${esc(totalLabel)}</span><span class="num">${esc(fmtSize(total))}</span></div>`;
}

function picked() {
  return [...document.querySelectorAll("#cu-root .cu-pick:checked")].map((c) => Q.items[+c.dataset.i]).filter(Boolean);
}

function updateSel() {
  const sel = picked(), total = sel.reduce((a, it) => a + (it.size || 0), 0);
  const label = document.getElementById("cu-sel"), btn = document.getElementById("cu-qdel");
  if (label) label.textContent = `Selected: ${sel.length} file${sel.length === 1 ? "" : "s"}${sel.length ? `, ${h.fmtSize(total)}` : ""}`;
  if (btn) btn.disabled = !sel.length;
  const all = document.getElementById("cu-all"), boxes = [...document.querySelectorAll("#cu-root .cu-pick:not(:disabled)")];
  if (all) { all.checked = boxes.length > 0 && sel.length === boxes.length; all.indeterminate = sel.length > 0 && sel.length < boxes.length; }
}

async function deleteQuarantine() {
  const sel = picked();
  if (!sel.length || busy) return;
  const total = sel.reduce((a, it) => a + (it.size || 0), 0);
  const ok = await confirmDelete(`<p>These ${sel.length} original${sel.length === 1 ? "" : "s"} will be deleted:</p>
    ${listHtml(sel.map((it) => [it.display || it.path, it.size]), "Total", total)}
    <p class="muted">Undo stops working for these fixes.</p>`);
  if (!ok) return;
  busy = true;
  try {
    const r = await h.api("/api/cleanup/quarantine/delete", { method: "POST", body: { paths: sel.map((it) => it.path), confirm: "DELETE" } });
    const refused = (r && r.refused) || [];
    let msg = `Freed ${h.fmtSize(r && r.freed)}`;
    if (refused.length) msg += ` - kept ${refused.length}: ${refused.map((x) => x.why).filter(Boolean).join("; ")}`;
    h.toast(msg, refused.length ? 9000 : 4500);
  } catch (e) { h.toast(e.message, 8000); } finally { busy = false; }
  rerender();
}

async function deleteDuplicate(id) {
  if (busy) return;
  const g = D.groups.find((x) => x.files.some((f) => String(f.id) === String(id)));
  if (!g) return;
  const gone = g.files.find((f) => String(f.id) === String(id));
  const keep = g.files.filter((f) => f !== gone && f.exists);
  const { esc } = h;
  const ok = await confirmDelete(`<p><b>${esc(g.title)}</b>${g.year ? ` (${esc(g.year)})` : ""}</p>
    <h3>Deleted</h3>${listHtml([[gone.path, gone.size]], "Total", gone.size || 0)}
    <h3 class="section">You keep</h3>${keep.length ? listHtml(keep.map((f) => [f.path, f.size]), "Kept", keep.reduce((a, f) => a + (f.size || 0), 0))
      : `<p class="cu-warn">No other copy exists on disk.</p>`}`);
  if (!ok) return;
  busy = true;
  try {
    const r = await h.api("/api/cleanup/duplicates/delete", { method: "POST", body: { file_id: gone.id, confirm: "DELETE" } });
    h.toast(`Freed ${h.fmtSize(r && r.freed)}`);
  } catch (e) { h.toast(e.message, 8000); } finally { busy = false; }
  rerender();
}

// Listeners go on #cu-root, which every render replaces, so calling bind() again never doubles them.
export function bind() {
  const root = document.getElementById("cu-root");
  if (!root || root.dataset.bound) return;
  root.dataset.bound = "1";
  root.addEventListener("change", (e) => {
    if (e.target.id === "cu-all") root.querySelectorAll(".cu-pick:not(:disabled)").forEach((c) => { c.checked = e.target.checked; });
    if (e.target.id === "cu-all" || e.target.classList.contains("cu-pick")) updateSel();
  });
  root.addEventListener("click", (e) => {
    const del = e.target.closest("[data-cu-del]"), open = e.target.closest("[data-cu-open]");
    if (e.target.closest("#cu-qdel")) deleteQuarantine();
    else if (del && !del.disabled) deleteDuplicate(del.dataset.cuDel);
    else if (open) { e.preventDefault(); if (h.openFile) h.openFile(open.dataset.cuOpen); }
  });
  updateSel();
}

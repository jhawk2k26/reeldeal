// ReelDeal 4.1 "Graphics card power" card on the Settings page: pick how much power the GPU may draw
// while GPU encodes run. The old limit always comes back when the queue is idle or ReelDeal closes.

let h = null; // helpers from app.js: {api, esc, toast}

export function setup(helpers) { h = helpers; }

function cardHtml(p) {
  const { esc } = h;
  if (!p.available) {
    return `<p class="muted small">No NVIDIA graphics card found (nvidia-smi didn't answer), so there's nothing to set here.</p>`;
  }
  const g = p.gpu;
  const opts = p.profiles.map((o) => `<option value="${esc(o.key)}"${o.key === p.profile ? " selected" : ""}>${esc(o.label)}${o.watts ? ` - ${o.watts} W` : ""}</option>`).join("");
  const cur = p.profiles.find((o) => o.key === p.profile) || p.profiles[0];
  const note = p.restore_pending
    ? `<p class="small">ReelDeal set ${esc(p.applied)} W. ${esc(p.restore_to)} W comes back when the queue is idle or ReelDeal closes.</p>` : "";
  const cpu = p.cpu && p.cpu.p_cores ? `on the ${p.cpu.p_cores.length} fast (P-core) threads, ` : "";
  return `<p class="muted small">How much power your ${esc(g.name)} may draw while ReelDeal encodes on it.
      Right now its limit is ${esc(g.limit)} W (factory default ${esc(g.default)} W, allowed ${esc(g.min)}-${esc(g.max)} W).
      The limit only changes while GPU encodes run; the one you had comes back afterwards.</p>
    <div class="actions"><select id="powerprof" aria-label="GPU power profile">${opts}</select></div>
    <p class="dim small" id="powerdesc">${esc(cur.desc)} ${esc(p.how)}</p>${note}
    ${p.last_error ? `<p class="small bad">${esc(p.last_error)}</p>` : ""}
    <p class="dim small">CPU encodes (x265 / SVT-AV1) run ${cpu}at below-normal priority, so the PC stays responsive.</p>`;
}

async function load(el) {
  try { el.innerHTML = cardHtml(await h.api("/api/power")); }
  catch (e) { el.innerHTML = `<p class="muted small">${h.esc(e.message)}</p>`; }
}

export function bind() {
  const el = document.getElementById("powercard");
  if (!el) return;
  load(el);
  el.addEventListener("change", async (e) => {
    if (e.target.id !== "powerprof") return;
    try {
      el.innerHTML = cardHtml(await h.api("/api/power", { method: "PUT", body: { profile: e.target.value } }));
      h.toast("Power profile saved. It applies when the next GPU encode starts.");
    } catch (err) { h.toast(err.message); load(el); }
  });
}

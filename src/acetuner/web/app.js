"use strict";
// Interfaz de AceTuner: JS sin dependencias. Todo se pinta con textContent (los nombres vienen de listas ajenas).

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k in el && typeof v !== "string") el[k] = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {} };
  if (init.method !== "GET") init.headers["X-AceTuner"] = "1";
  if (opts.body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.body);
  }
  const r = await fetch("/api" + path, init);
  const data = await r.json().catch(() => ({}));
  if (r.status === 401 && path !== "/login") { setSession({ auth_required: true, can_edit: false }); openLogin(); }
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : `error ${r.status}`);
  return data;
}

let toastTimer;
function toast(msg, bad = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast" + (bad ? " bad" : "");
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), bad ? 6000 : 3500);
}

function ago(s) {
  if (s === null || s === undefined) return "—";
  s = Math.max(0, Math.round(s));
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.round(s / 60)} min`;
  if (s < 86400) {
    const m = Math.round((s % 3600) / 60);
    return `${Math.floor(s / 3600)} h` + (m ? ` ${m} min` : "");
  }
  const d = Math.floor(s / 86400), hh = Math.round((s % 86400) / 3600);
  return `${d} d` + (hh ? ` ${hh} h` : "");
}
function size(b) {
  if (b === null || b === undefined) return "—";
  if (b >= 1e9) return `${(b / 1e9).toFixed(1).replace(".", ",")} GB`;
  return `${Math.round(b / 1e6)} MB`;
}
const secs = (s) => `${String(s).replace(".", ",")} s`;
const pill = (text, kind = "") => h("span", { class: "pill " + kind }, text);
const led = (kind = "") => h("span", { class: "led " + kind, "aria-hidden": "true" });
const host = (url) => { try { return new URL(url).hostname; } catch { return url; } };
const file = (url) => { try { return new URL(url).pathname.split("/").pop() || url; } catch { return url; } };
const norm = (s) => (s || "").normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
// replaceChildren sin los huecos (null/false) que dejan las partes opcionales
const fill = (el, ...kids) => el.replaceChildren(...kids.flat().filter((x) => x !== null && x !== undefined && x !== false));
// la CSP no deja atributos style: el ancho va por CSSOM
const bar = (pct) => { const d = h("div"); d.style.width = `${pct}%`; return d; };
const kv = (k, v, cls) => h("div", {}, h("dt", {}, k), h("dd", { class: cls || null }, v));
function copyText(text) {
  const done = () => toast("Copiado: " + text);
  if (navigator.clipboard && window.isSecureContext) { navigator.clipboard.writeText(text).then(done, () => toast("No se pudo copiar", true)); return; }
  const ta = h("textarea", { readonly: "" }); ta.value = text; ta.className = "sr";
  document.body.append(ta); ta.select();
  try { document.execCommand("copy"); done(); } catch { toast("No se pudo copiar", true); }
  ta.remove();
}
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
function clock(inSeconds) {
  if (inSeconds === null || inSeconds === undefined) return "—";
  if (inSeconds <= 0) return "ya";
  if (inSeconds < 6 * 3600) return `en ${ago(inSeconds)}`;
  const d = new Date(Date.now() + inSeconds * 1000);
  const hhmm = d.toLocaleTimeString("es-ES", { hour: "2-digit", minute: "2-digit" });
  return (d.toDateString() === new Date().toDateString() ? "hoy a las " : "mañana a las ") + hhmm;
}

// Logo del canal, o sus iniciales si no hay (o si la imagen no carga)
function initials(name) {
  const words = (name || "?").trim().split(/\s+/);
  const first = words[0] || "?";
  if (first.length <= 4 && (/[^A-Za-zÀ-ÿ]/.test(first) || first === first.toUpperCase())) return first.toUpperCase();
  const pick = words.slice(0, 2).map((w) => w[0]).join("");
  return (pick.length > 1 ? pick : first.slice(0, 2)).toUpperCase();
}
function logoEl(name, url, cls = "") {
  const box = h("span", { class: "logo " + cls, "aria-hidden": "true" });
  const fallback = () => { box.replaceChildren(initials(name)); if (!cls.includes("mid") && !cls.includes("big")) box.classList.add("none"); };
  if (url) {
    box.append(h("img", { src: url, alt: "", loading: "lazy", referrerpolicy: "no-referrer", onerror: fallback }));
  } else {
    fallback();
  }
  return box;
}

// ------------------------------------------------------------------ pestañas

let current = "status";
function showTab(name) {
  current = name;
  for (const b of $$("[data-tab]")) {
    if (b.dataset.tab === name) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  }
  $("#tab-status").hidden = name !== "status";
  $("#tab-channels").hidden = name !== "channels";
  $("#tab-settings").hidden = name !== "settings";
  try { localStorage.setItem("tab", name); } catch {}
  window.scrollTo(0, 0);
  if (name === "status") loadStatus();
  if (name === "channels") loadChannels(); else if (name === "settings") loadSettings();
}
for (const b of $$("[data-tab]")) b.addEventListener("click", () => showTab(b.dataset.tab));

// ------------------------------------------------------------------ estado

let status = null;
const COLO = {
  MAD: "Madrid", BCN: "Barcelona", LIS: "Lisboa", OPO: "Oporto", PAR: "París", CDG: "París", MRS: "Marsella",
  LHR: "Londres", MAN: "Mánchester", FRA: "Fráncfort", AMS: "Ámsterdam", BRU: "Bruselas", MXP: "Milán",
  FCO: "Roma", ZRH: "Zúrich", DUS: "Düsseldorf", MUC: "Múnich", DUB: "Dublín",
};
const VPN = {
  on: ["Cloudflare WARP", "WARP", "ok"],
  plus: ["Cloudflare WARP+", "WARP+", "ok"],
  off: ["Sin VPN · sale por tu conexión", "Sin VPN", ""],
  down: ["Sin conexión", "VPN caída", "bad"],
};

async function loadStatus() {
  const onStatus = current === "status";
  try { status = await api("/status" + (onStatus ? "?upload=1" : "")); }
  catch (e) {
    if (onStatus) { $("#alerts-box").hidden = false; $("#alerts").replaceChildren(h("div", { class: "alert bad" }, "No se puede leer el estado: " + e.message)); }
    return;
  }
  $("#version").textContent = status.version;
  if (onStatus) renderStatus(status);
  schedulePoll();
}

// bytes de la lectura anterior de cada sesión, para sacar lo que llega del motor y lo que se manda a Plex
let prevBytes = new Map();
function sessionRates(sessions) {
  const now = Date.now(), next = new Map(), out = new Map();
  for (const x of sessions) {
    const p = prevBytes.get(x.id);
    next.set(x.id, { t: now, i: x.bytes_in, o: x.bytes_out });
    if (p && now - p.t > 500) {
      const dt = (now - p.t) / 1000;
      out.set(x.id, { in: Math.max(0, (x.bytes_in - p.i) / 1024 / dt), out: Math.max(0, (x.bytes_out - p.o) / 1024 / dt) });
    }
  }
  prevBytes = next;
  return out;
}
const rate = (r) => r === undefined ? "—" : r >= 1024 ? `${(r / 1024).toFixed(1)} MB/s` : `${Math.round(r)} KB/s`;

function sessionLed(x) {
  if (x.state !== "emitiendo") return ["warn", "abriendo…", "Abriendo"];
  if (x.health === "lost") return ["bad", `sin datos hace ${x.waiting} s`, "Sin datos"];
  if (x.health === "waiting") return ["warn", `sin datos hace ${x.waiting} s`, "Esperando datos"];
  return ["ok", null, "Emitiendo"];
}

function renderStatus(s) {
  // avisos
  const alerts = [];
  if (!s.engine.running) alerts.push(["bad", "El motor de Ace no está en marcha."]);
  if (s.vpn.enabled && s.vpn.state === "down") alerts.push(["bad", "No hay salida a internet por la VPN: los canales no abrirán." + (s.vpn.error ? ` (${s.vpn.error})` : "")]);
  for (const src of s.sources) {
    if (src.error) alerts.push(["", `La lista «${src.name}» falla: ${src.error}.` + (src.entries ? " Se sigue usando su última copia buena." : "")]);
  }
  for (const c of s.channels.conflicts) alerts.push(["", "Canales que se pisan: " + c]);
  if (s.epg.error) alerts.push(["", "Guía: " + s.epg.error]);
  $("#alerts-box").hidden = !alerts.length;
  $("#alerts").replaceChildren(...alerts.map(([k, t]) => h("div", { class: "alert " + k }, t)));

  // motor
  const e = s.engine;
  $("#engine-led").className = "led " + (e.running ? "ok" : "bad");
  fill($("#engine"), 
    e.running ? kv("Activo desde hace", ago(e.up_for)) : kv("Estado", h("span", { class: "t-bad" }, "parado")),
    kv("Reinicios", String(e.restarts ?? 0)),
    kv("Variantes vivas", s.live_index.variants === null ? "sin datos todavía"
      : `${s.live_index.variants} · hace ${ago(s.live_index.ago)}`));

  // VPN
  const v = s.vpn;
  $("#vpn-box").hidden = !v.enabled;
  if (v.enabled) {
    const [name, , kind] = VPN[v.state] || ["Comprobando…", "", ""];
    $("#vpn-led").className = "led " + kind;
    $("#vpn-name").textContent = name;
    fill($("#vpn"), 
      v.colo && (v.state === "on" || v.state === "plus") ? kv("Salida", COLO[v.colo] ? `${COLO[v.colo]} · ${v.colo}` : v.colo) : null,
      kv("Comprobado", v.checked_ago === null ? "todavía no" : `hace ${ago(v.checked_ago)}`),
      v.state === "down" && v.error ? kv("Error", v.error) : null);
  }

  // subida P2P
  const u = s.upload;
  const limit = u.max_rate ? `de ${u.max_rate} KB/s` : "KB/s · sin límite";
  if (!u.sharing.length) {
    $("#upload").replaceChildren(
      h("div", { class: "upload-what" }, "Sin compartir nada: solo se comparte lo que se está viendo"),
      h("div", { class: "upload-what" }, u.max_rate ? `Límite: ${u.max_rate} KB/s` : "Sin límite de subida"));
  } else {
    const pct = u.rate !== null && u.max_rate ? Math.min(100, Math.round((u.rate / u.max_rate) * 100)) : null;
    fill($("#upload"),
      h("div", { class: "upload-what" }, "Ofreciendo " + u.sharing.join(", ")),
      h("div", { class: "big-num" }, h("b", {}, u.rate === null ? "—" : String(u.rate)), h("span", { class: "muted small" }, limit)),
      pct === null ? null : h("div", { class: "bar" }, bar(pct)),
      u.rate === 0 ? h("div", { class: "upload-what" },
        "Nadie te pide datos ahora: el motor no acepta conexiones de otros peers y los que conecta van por delante de ti en el directo. Es normal; no afecta a lo que ves.") : null);
  }

  // sintonizadores
  const sessions = s.tuners.sessions;
  const rates = sessionRates(sessions);
  $("#tuners-title").textContent = `Sintonizadores · ${sessions.length} de ${s.tuners.count} en uso`;
  const cards = sessions.map((x) => {
    let [kind, note, title] = sessionLed(x);
    const r = rates.get(x.id);
    // llega vídeo del motor pero Plex no se lo lleva: lo normal es que Plex haya colgado y esto se cierre solo enseguida
    if (kind === "ok" && r && r.in > 0 && r.out === 0) [kind, note, title] = ["warn", "Plex no está pidiendo vídeo", "Plex no lee"];
    const open = () => openDetail(x.uid);
    const stat = (label, value, sub, tip) => h("div", { class: "sstat", title: tip || null },
      h("span", { class: "sstat-k" }, label), h("b", {}, value), sub ? h("span", { class: "sstat-sub" }, sub) : null);
    const dur = (t) => (t < 60 ? secs(Math.round(t)) : ago(t));
    const stalledSub = x.starved ? `Plex sin datos ${dur(x.starved)}` : null;
    return h("article", { class: "session clickable", tabindex: "0", role: "button", "aria-label": `Abrir ${x.channel}`,
      title: "Abrir la ficha del canal", onclick: open, onkeydown: (ev) => { if (ev.key === "Enter" && ev.target === ev.currentTarget) open(); } },
      h("div", { class: "session-top" },
        logoEl(x.channel, x.logo, "mid"),
        h("div", { class: "session-main" },
          h("div", { class: "session-head" },
            h("span", { class: "snum" }, x.number),
            h("span", { class: "name" }, x.channel),
            x.kind ? kindPill(x.kind) : null),
          h("div", { class: "session-state" },
            h("span", { class: "led " + kind, role: "img", "aria-label": title }),
            h("span", { class: "t-" + kind }, note || title))),
        canEdit && x.state === "emitiendo"
          ? h("button", { type: "button", class: "btn small", onclick: (ev) => { ev.stopPropagation(); killSession(x); } }, "Cortar")
          : null),
      h("div", { class: "session-stats" },
        stat("Viendo", ago(x.for)),
        stat("Recibe", rate(r && r.in), null, x.kind === "iptv" ? "Lo que llega del servidor IPTV" : "Lo que llega de la red de Ace"),
        stat("A Plex", rate(r && r.out), size(x.bytes_out), "Lo que se lleva Plex"),
        stat("Parado", dur(x.stalled || 0), stalledSub, "Tiempo que el motor dejó de dar vídeo")),
      h("dl", { class: "kv session-kv" },
        kv("Variante", x.variant ? `«${x.variant}»` : x.cid ? "—" : "probando variantes…"),
        x.first_byte_after !== null ? kv("Abrió en", secs(x.first_byte_after)) : null,
        x.client ? kv("Lo pide", x.client) : null,
        x.cid ? kv(x.kind === "iptv" ? "Id" : "Content id", h("span", { class: "mono", title: x.cid }, x.cid.slice(0, 12) + "…")) : null));
  });
  for (let i = sessions.length; i < s.tuners.count; i++) cards.push(h("div", { class: "free-slot" }, `Sintonizador ${i + 1} libre`));
  $("#sessions").replaceChildren(...cards);

  // canales
  const c = s.channels;
  const tile = (n, label, filter, cls = "") => h("button", { type: "button", class: "tile", onclick: () => { chFilter = filter; showTab("channels"); } },
    h("b", { class: cls }, n === null || n === undefined ? "—" : String(n)), h("span", {}, label));
  $("#tiles").replaceChildren(
    tile(c.total, "en las listas", "all"),
    tile(c.enabled, "activos en Plex", "on"),
    tile(c.live, "con alguna variante viva", "live", "t-ok"),
    tile(s.epg.enabled ? s.epg.without_guide : null, "sin guía", "noguide", s.epg.without_guide ? "t-warn" : ""));

  // listas
  if (!s.sources.length) $("#lists").replaceChildren(h("p", { class: "muted small list-empty" }, "Ninguna lista activa. Se añaden en Ajustes."));
  else $("#lists").replaceChildren(...s.sources.map((src) => h("div", { class: "list-row", title: entriesText(src.entries, src.iptv) },
    led(src.error ? (src.entries ? "warn" : "bad") : "ok"),
    h("span", { class: "name" }, src.name),
    h("span", { class: "meta" + (src.error ? " t-bad" : "") },
      src.error ? (src.last_ok_ago === null ? "falla" : `falla · copia de hace ${ago(src.last_ok_ago)}`)
        : `${src.entries} · ${src.last_ok_ago === null ? "sin leer" : "hace " + ago(src.last_ok_ago)}`))));

  // guía: cuántos canales tienen programación y de qué guías sale; las que no aportan nada, plegadas
  const g = s.epg;
  const total = g.with_guide + g.without_guide;
  $("#epg-summary").replaceChildren(!g.enabled ? "Desactivada en config.toml"
    : g.building ? "Construyendo ahora…"
    : h("span", {}, h("b", {}, `${g.with_guide} de ${total}`), " canales activos con programación"));
  const useful = g.sources.filter((x) => x.used || x.helped || x.error)
    .sort((a, b) => (b.used || 0) - (a.used || 0) || (b.helped || 0) - (a.helped || 0));
  const idle = g.sources.filter((x) => !x.used && !x.helped && !x.error);
  const guideRow = (x) => h("div", { class: "list-row", title: x.url },
    led(x.error ? "bad" : x.used || x.helped ? "ok" : ""),
    h("span", { class: "name" }, host(x.url), h("span", { class: "muted" }, " · " + file(x.url))),
    h("span", { class: "meta" + (x.error ? " t-bad" : "") }, x.error ? "falla"
      : [x.used ? plural(x.used, "canal", "canales") : null,
         x.helped ? `imágenes de ${x.helped}` : null].filter(Boolean).join(" · ") || "ninguno"));
  fill($("#epg-sources"),
    useful.map(guideRow),
    idle.length ? h("details", { class: "more" },
      h("summary", {}, `${plural(idle.length, "guía más", "guías más")} sin ningún canal tuyo`),
      h("p", { class: "muted small more-note" }, "Las anuncian tus listas y se descargan igual. Si sobran, se quitan en Ajustes › Guías."),
      idle.map(guideRow)) : null,
    g.sources.length ? null : h("p", { class: "muted small" }, "Ninguna guía todavía."));

  // próximo
  const nextGuide = g.sources.map((x) => x.next_in).filter((x) => x !== null && x !== undefined);
  fill($("#next"), 
    kv("Leer listas", clock(s.next.lists_in)),
    g.enabled ? kv("Descargar guías", nextGuide.length ? clock(Math.min(...nextGuide)) : "—") : null,
    kv("Revisar variantes vivas", s.next.live_in === null ? "nunca" : clock(s.next.live_in)));

  // Plex
  const base = location.origin;
  const link = (label, help, url) => h("div", { class: "copy-row" },
    h("div", { class: "copy-label" }, h("span", {}, label), h("span", { class: "muted small" }, help)),
    h("div", { class: "copy-box" },
      h("code", { class: "copy-url" }, url),
      h("button", { type: "button", class: "btn small", onclick: () => copyText(url) }, "Copiar")));
  $("#plex").replaceChildren(
    link("Sintonizador", "Plex › Ajustes › Live TV y DVR › Configurar", base),
    link("Guía XMLTV", "en el mismo asistente, «Guía XMLTV»", `${base}/xmltv.xml`),
    link("Lista M3U", "para VLC u otro reproductor", `${base}/playlist.m3u`));
}

async function killSession(x) {
  if (!confirm(`¿Cortar ${x.number} ${x.channel}? Quien lo esté viendo en Plex se quedará sin imagen.`)) return;
  try { await api(`/sessions/${x.id}`, { method: "DELETE" }); toast("Sesión cortada"); } catch (e) { toast(e.message, true); }
  loadStatus();
}

for (const b of $$("[data-refresh]")) {
  b.addEventListener("click", async () => {
    try {
      await api(`/refresh?what=${b.dataset.refresh}`, { method: "POST" });
      toast(b.dataset.refresh === "lists" ? "Leyendo las listas…" : "Descargando las guías…");
      setTimeout(loadStatus, 3000);
    } catch (e) { toast(e.message, true); }
  });
}

// En Estado se refresca a menudo (más con alguien viendo, por los LED); fuera de Estado, no
let pollTimer;
function schedulePoll() {
  clearTimeout(pollTimer);
  const busy = status && status.tuners.sessions.length;
  if (current !== "status") return;
  const every = busy ? 3000 : 6000;
  pollTimer = setTimeout(() => {
    if (document.hidden || $("#detail").open) schedulePoll(); else loadStatus();
  }, every);
}
// divisor de la cabecera solo con la página desplazada, como en el Glance
addEventListener("scroll", () => document.documentElement.classList.toggle("scrolled", scrollY > 4), { passive: true });
document.addEventListener("visibilitychange", () => { if (!document.hidden && current === "status") loadStatus(); });

// ------------------------------------------------------------------ canales

let channels = [];
let chFilter = "all";
const picked = new Set();
const CHIPS = [
  ["all", "Todos"], ["on", "Activos"], ["off", "Desactivados"], ["live", "Con variante viva"],
  ["dead", "Sin confirmar"], ["noguide", "Sin guía"], ["iptv", "Con IPTV"], ["manual", "Cambiados a mano"],
];

// P2P = Ace Stream; IPTV = un stream http que se abre directamente
const kindPill = (kind) => {
  const p = pill(kind === "iptv" ? "IPTV" : "P2P", "kind " + kind);
  p.title = kind === "iptv" ? "IPTV: stream http abierto directamente, sin la red de Ace" : "P2P: por la red de Ace Stream";
  return p;
};
const entriesText = (n, iptv) => (n === null || n === undefined) ? "" : iptv ? `${n - iptv} de Ace (P2P) y ${iptv} IPTV` : `${n} de Ace (P2P)`;

const liveCount = (c) => c.variants.filter((v) => v.live).length;
const isManual = (c) => Object.values(c.manual).some((v) => v !== null);
const hasGuide = (c) => Boolean(c.epg) || c.epg_pending;

async function loadChannels() {
  try { channels = await api("/channels"); } catch (e) { toast(e.message, true); return; }
  const groups = [...new Set(channels.map((c) => c.group).filter(Boolean))].sort((a, b) => a.localeCompare(b, "es"));
  const sel = $("#group");
  const keep = sel.value;
  sel.replaceChildren(h("option", { value: "" }, "Todos los grupos"), ...groups.map((g) => h("option", { value: g }, g)));
  sel.value = groups.includes(keep) ? keep : "";
  const uids = new Set(channels.map((c) => c.uid));
  for (const u of [...picked]) if (!uids.has(u)) picked.delete(u);
  const on = channels.filter((c) => c.enabled).length;
  $("#channels-sub").textContent = `${channels.length} en las listas · ${on} activos · cada canal junta todas sus variantes con un número fijo.`;
  renderChannels();
}

function visible() {
  const q = norm($("#q").value.trim());
  const group = $("#group").value;
  return channels.filter((c) => {
    if (group && c.group !== group) return false;
    if (q && !norm(`${c.number} ${c.name} ${c.auto.name || ""}`).includes(q)) return false;
    switch (chFilter) {
      case "on": return c.enabled;
      case "off": return !c.enabled;
      case "live": return liveCount(c) > 0;
      case "dead": return liveCount(c) === 0;
      case "noguide": return !hasGuide(c);
      case "iptv": return c.variants.some((v) => v.kind === "iptv");
      case "manual": return isManual(c);
      default: return true;
    }
  });
}

function guidePill(c) {
  if (c.epg) return pill("sí", "ok");
  if (c.epg_id === "-") return pill("quitada");
  if (c.epg_pending) return pill("…");
  return pill("no", "warn");
}

function variantsSummary(c) {
  const out = [String(c.variants.length)];
  const live = liveCount(c);
  const veto = c.variants.filter((v) => v.veto_in).length;
  const failed = c.variants.filter((v) => v.cooldown_in).length;
  if (live) out.push(" · ", h("span", { class: "t-ok" }, plural(live, "viva", "vivas")));
  else if (c.variants.length) out.push(" · ", h("span", { class: "muted" }, "sin confirmar"));
  if (veto) out.push(" · ", h("span", { class: "t-warn" }, plural(veto, "apartada", "apartadas")));
  if (failed) out.push(" · ", h("span", { class: "t-bad" }, `${failed} falló`));
  return out;
}

function renderChannels() {
  $("#chips").replaceChildren(...CHIPS.map(([id, label]) => h("button", {
    type: "button", "aria-pressed": String(chFilter === id),
    onclick: () => { chFilter = id; renderChannels(); },
  }, label)));
  const list = visible();
  $("#channels tbody").replaceChildren(...(list.length ? list.map((c) => {
    const separate = c.variant_mode === "separate" && c.variants.length > 1;
    const meta = [c.group, c.epg ? null : c.epg_id === "-" ? "guía quitada" : "sin guía",
      liveCount(c) ? plural(liveCount(c), "viva", "vivas") : null].filter(Boolean).join(" · ");
    return h("tr", { class: (c.enabled ? "" : "off") + (picked.has(c.uid) ? " picked" : ""), onclick: () => openDetail(c.uid) },
      h("td", { class: "c-pick", onclick: (ev) => ev.stopPropagation() },
        h("input", { type: "checkbox", class: "pick", checked: picked.has(c.uid), disabled: !canEdit, "aria-label": `Seleccionar ${c.name}`,
          onchange: (ev) => { ev.target.checked ? picked.add(c.uid) : picked.delete(c.uid); renderChannels(); } })),
      h("td", { class: "c-num" }, String(c.number)),
      h("td", {}, h("div", { class: "ch" }, logoEl(c.name, c.logo),
        h("div", { class: "grow" },
          h("span", { class: "ch-name" }, c.name),
          c.in_use ? [" ", pill("viendo", "on")] : null,
          separate ? h("span", { class: "ch-tag" }, `${c.number}.1–${c.number}.${Math.min(c.variants.length, settingsMax())}`) : null,
          isManual(c) ? h("span", { class: "ch-tag" }, "cambiado a mano") : null,
          meta ? h("div", { class: "ch-meta" }, meta) : null))),
      h("td", { class: "hide-sm dim" }, c.group || "—"),
      h("td", { class: "hide-sm" }, guidePill(c)),
      h("td", { class: "hide-sm" }, variantsSummary(c)),
      h("td", { class: "c-sw", onclick: (ev) => ev.stopPropagation() },
        h("input", { type: "checkbox", class: "sw", checked: c.enabled, disabled: !canEdit, "aria-label": `Activar ${c.name}`,
          onchange: (ev) => quickToggle(c, ev.target) })));
  }) : [h("tr", {}, h("td", { colspan: "7", class: "dim" }, channels.length ? "Ningún canal con ese filtro." : "Todavía no hay canales: mira si las listas se leen bien."))]));

  const shown = list.map((c) => c.uid);
  const all = $("#pick-all");
  all.disabled = !canEdit || !shown.length;
  all.checked = shown.length > 0 && shown.every((u) => picked.has(u));
  all.indeterminate = !all.checked && shown.some((u) => picked.has(u));
  $("#bulk").hidden = !picked.size;
  $("#bulk-count").textContent = picked.size === 1 ? "1 seleccionado" : `${picked.size} seleccionados`;
}
const settingsMax = () => (status && status.settings.variants_max) || 3;

$("#q").addEventListener("input", renderChannels);
$("#group").addEventListener("change", renderChannels);
$("#pick-all").addEventListener("change", (ev) => {
  for (const c of visible()) ev.target.checked ? picked.add(c.uid) : picked.delete(c.uid);
  renderChannels();
});
$("#bulk-clear").addEventListener("click", () => { picked.clear(); $("#bulk-group").hidden = true; renderChannels(); });
$("#bulk-group-btn").addEventListener("click", () => {
  const g = $("#bulk-group");
  g.hidden = !g.hidden;
  if (!g.hidden) $("#bulk-group-input").focus();
});

async function bulk(set, done) {
  try {
    const r = await api("/channels/bulk", { method: "POST", body: { uids: [...picked], set } });
    toast(`${plural(r.changed, "canal", "canales")}: ${done}`);
    picked.clear();
    $("#bulk-group").hidden = true;
  } catch (e) { toast(e.message, true); }
  loadChannels();
}
for (const b of $$("[data-bulk]")) {
  b.addEventListener("click", () => {
    const on = b.dataset.bulk === "on";
    bulk({ enabled: on }, `${on ? "activados" : "desactivados"}. Reescanea los canales en Plex para verlo.`);
  });
}
$("#bulk-group-apply").addEventListener("click", () => {
  const g = $("#bulk-group-input").value.trim();
  bulk({ group: g || null }, g ? `al grupo «${g}».` : "grupo automático.");
  $("#bulk-group-input").value = "";
});

async function quickToggle(c, box) {
  const want = box.checked;
  const body = { enabled: want === c.auto.enabled ? null : want };
  try {
    await api(`/channels/${c.uid}`, { method: "PATCH", body });
    toast(`${c.name}: ${want ? "activado" : "desactivado"}. Reescanea los canales en Plex para verlo.`);
  } catch (e) { box.checked = !want; toast(e.message, true); }
  loadChannels();
}

// ------------------------------------------------------------------ ficha de un canal

let edit = null; // { c, epg_id, disabled: Set }
const MODES = { backup: "Un canal con respaldos", separate: "Cada variante, un canal" };

function triSelect(sel, manual, auto) {
  sel.replaceChildren(
    h("option", { value: "" }, `Automático (${auto ? "sí" : "no"})`),
    h("option", { value: "true" }, "Sí"),
    h("option", { value: "false" }, "No"));
  sel.value = manual === null || manual === undefined ? "" : String(manual);
}
const triValue = (sel) => (sel.value === "" ? null : sel.value === "true");

async function openDetail(uid) {
  let c;
  try { c = await api(`/channels/${uid}`); } catch (e) { toast(e.message, true); return; }
  edit = { c, epg_id: c.manual.epg_id ?? null, disabled: new Set(c.manual.disabled_variants || []) };
  $("#d-number").textContent = `Canal ${c.number}` + (c.group ? ` · ${c.group}` : "") + (c.tvg_id ? ` · tvg-id ${c.tvg_id}` : "");
  $("#d-title").textContent = c.name;
  $("#d-logo").replaceWith(Object.assign(logoEl(c.name, c.logo, "big"), { id: "d-logo" }));
  for (const k of ["name", "group", "logo"]) {
    const input = $("#f-" + k);
    input.value = c.manual[k] ?? "";
    input.placeholder = c.auto[k] ?? (k === "logo" ? "sin logo" : "");
  }
  triSelect($("#f-enabled"), c.manual.enabled, c.auto.enabled);
  const vm = $("#f-variant_mode");
  vm.replaceChildren(
    h("option", { value: "" }, `Automático (${(MODES[c.auto.variant_mode] || "").toLowerCase()})`),
    ...Object.entries(MODES).map(([k, label]) => h("option", { value: k }, label)));
  vm.value = c.manual.variant_mode ?? "";
  $("#g-q").value = "";
  $("#g-results").replaceChildren();
  renderGuide();
  renderVariants();
  for (const el of $$("#detail-form input, #detail-form select, #d-save, #d-reset, #g-auto, #g-none")) {
    if (el.id !== "g-q") el.disabled = !canEdit;
  }
  const d = $("#detail");
  if (!d.open) d.showModal();
}

function renderGuide() {
  const { c, epg_id } = edit;
  let text, kind = "";
  if (epg_id !== (c.manual.epg_id ?? null)) {
    text = epg_id === null ? "Al guardar: guía automática." : epg_id === "-" ? "Al guardar: sin guía." : `Al guardar: guía «${epg_id}».`;
  } else if (c.epg) {
    const how = { epg_id: "fijada a mano", "tvg-id": "automática", "tvg-name": "automática", name: "por el nombre" }[c.epg.by] || c.epg.by;
    text = [c.epg.guide_name || c.epg.id, h("span", { class: "muted" }, ` · ${host(c.epg.source)} · ${how} · ${plural(c.epg.programmes, "programa", "programas")}`)];
    kind = "ok";
  } else if (c.epg_pending) {
    text = "La guía se está preparando (tarda un par de minutos tras arrancar).";
  } else if (c.epg_id === "-") {
    text = "Guía quitada a mano: Plex ve bloques vacíos.";
  } else {
    text = "Sin programación: ninguna guía trae programas para este canal. Búscalo abajo.";
    kind = "warn";
  }
  const extra = [];
  if (epg_id === (c.manual.epg_id ?? null) && c.epg_id_problem === "empty") extra.push(` «${c.epg_id}» está en las guías, pero ahora no trae programas.`);
  if (epg_id === (c.manual.epg_id ?? null) && c.epg_id_problem === "unknown") extra.push(` Ojo: «${c.epg_id}» no aparece en las guías descargadas.`);
  $("#g-led").className = "led " + kind;
  $("#g-current").replaceChildren(...[text, extra].flat());
  $("#g-auto").hidden = epg_id === null;
  $("#g-none").hidden = epg_id === "-";
}

$("#g-auto").addEventListener("click", () => { edit.epg_id = null; renderGuide(); });
$("#g-none").addEventListener("click", () => { edit.epg_id = "-"; renderGuide(); });

let searchTimer;
$("#g-q").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(searchGuide, 250);
});
async function searchGuide() {
  const q = $("#g-q").value.trim();
  if (q.length < 2) { $("#g-results").replaceChildren(); return; }
  let rows;
  try { rows = await api(`/epg/channels?q=${encodeURIComponent(q)}`); } catch (e) { toast(e.message, true); return; }
  $("#g-results").replaceChildren(...(rows.length ? rows.map((r) => h("li", {},
    logoEl(r.names[0] || r.id, r.icon),
    h("div", { class: "grow" }, h("div", {}, r.id), h("div", { class: "sub" }, [...new Set(r.names)].join(" · ") + " — " + host(r.source))),
    h("button", { type: "button", class: "btn small", disabled: !canEdit, onclick: () => { edit.epg_id = r.id; renderGuide(); } }, "Usar")))
    : [h("li", { class: "muted" }, "Nada con ese nombre en las guías descargadas.")]));
}

const HEALTH = [["salud buena", "t-ok"], [null, ""], ["salud regular", "t-warn"], ["salud mala", "t-bad"]];

function variantState(v) {
  const out = [];
  if (v.in_use) out.push(pill("viendo", "on"));
  if (v.sub) out.push(pill(`canal ${v.sub}`));
  if (v.live === true && !v.in_use) {
    const why = v.live_why === "index" ? "Sale en el índice de canales vivos de Ace"
      : v.live_why === "responds" ? "El servidor IPTV respondió en la última comprobación"
      : v.last_ok ? `Abrió bien hace ${ago(Math.round(Date.now() / 1000 - v.last_ok))}` : null;
    const p = pill("viva", "ok"); if (why) p.title = why; out.push(p);
  }
  if (v.veto_in) out.push(pill(`apartada ${ago(v.veto_in)}`, "warn"));
  if (v.cooldown_in) out.push(pill(`falló, espera ${ago(v.cooldown_in)}`, "bad"));
  if (v.ghost) out.push(pill("ya no está en la lista"));
  if (v.live === false && !out.length) out.push(v.live_why === "silent"
    ? h("span", { class: "small t-bad", title: "El servidor IPTV no respondió en la última comprobación" }, "no responde")
    : h("span", { class: "muted small" }, "falló hace poco"));
  if (v.live === null && !out.length) out.push(h("span", { class: "muted small", title: "No sale en el índice de Ace y no se ha probado hace poco: puede emitir igual" }, "sin confirmar"));
  const [label, cls] = HEALTH[v.health] || [null, ""];
  if (label) out.push(h("span", { class: "small " + cls }, label));
  return out;
}

function renderVariants() {
  const { c, disabled } = edit;
  const separate = (c.manual.variant_mode ?? c.auto.variant_mode) === "separate";
  $("#d-variants-note").textContent = separate ? "· cada una sale en Plex con su propio número" : "· se prueban en este orden";
  const vs = [...c.variants].sort((a, b) => (a.order ?? 99) - (b.order ?? 99));
  $("#d-variants tbody").replaceChildren(...(vs.length ? vs.map((v, i) => {
    const off = disabled.has(v.cid);
    const tags = [v.quality ? `${v.quality}p` : null, v.uhd ? "UHD" : null, v.stars ? "★".repeat(v.stars) : null,
      v.ttfb ? `arranca en ${secs(v.ttfb)}` : null].filter(Boolean);
    return h("tr", { class: off ? "unused" : "" },
      h("td", {}, String(i + 1)),
      h("td", {}, h("div", { class: "vname" }, v.name, " ", kindPill(v.kind)),
        h("div", { class: "sub" }, h("span", { class: "mono" }, v.cid.slice(0, 8) + "…"),
          ` · ${off ? "solo como último recurso" : v.source}`, tags.length ? ` · ${tags.join(" · ")}` : "",
          v.last_fail_why && v.fails ? ` · último fallo: ${v.last_fail_why}` : "")),
      h("td", {}, variantState(v)),
      h("td", {}, h("input", { type: "checkbox", class: "sw", checked: !off, disabled: !canEdit, "aria-label": `Usar ${v.name}`,
        onchange: (ev) => { ev.target.checked ? disabled.delete(v.cid) : disabled.add(v.cid); renderVariants(); } })),
      h("td", {}, (v.veto_in || v.cooldown_in || v.fails) && canEdit
        ? h("button", { type: "button", class: "btn small", title: "Quitar el veto y los fallos", onclick: () => forgive(v) }, "Perdonar")
        : null));
  }) : [h("tr", {}, h("td", { colspan: "5", class: "dim" }, "Este canal ya no tiene variantes en las listas."))]));
}

async function forgive(v) {
  try { await api(`/variants/${v.cid}/forgive`, { method: "POST" }); toast("Variante perdonada"); } catch (e) { toast(e.message, true); }
  openDetail(edit.c.uid);
}

function collect() {
  const { c } = edit;
  const body = {};
  for (const k of ["name", "group", "logo"]) {
    const v = $("#f-" + k).value.trim() || null;
    if (v !== (c.manual[k] ?? null)) body[k] = v;
  }
  const en = triValue($("#f-enabled"));
  if (en !== (c.manual.enabled ?? null)) body.enabled = en;
  const vm = $("#f-variant_mode").value || null;
  if (vm !== (c.manual.variant_mode ?? null)) body.variant_mode = vm;
  if (edit.epg_id !== (c.manual.epg_id ?? null)) body.epg_id = edit.epg_id;
  const dis = [...edit.disabled].sort();
  const before = [...(c.manual.disabled_variants || [])].sort();
  if (dis.join() !== before.join()) body.disabled_variants = dis.length ? dis : null;
  return body;
}

$("#d-save").addEventListener("click", async () => {
  const body = collect();
  if (!Object.keys(body).length) { $("#detail").close(); return; }
  try {
    const r = await api(`/channels/${edit.c.uid}`, { method: "PATCH", body });
    const rescan = "enabled" in body || "variant_mode" in body;
    const warn = r.warnings && r.warnings.length;
    toast((warn ? r.warnings.join(" ") : "Guardado.") + (rescan ? " Reescanea los canales en Plex para verlo." : ""), Boolean(warn));
    $("#detail").close();
    loadChannels();
  } catch (e) { toast(e.message, true); }
});

$("#d-reset").addEventListener("click", async () => {
  if (!confirm("¿Volver a dejar todo este canal en automático?")) return;
  const body = Object.fromEntries(Object.keys(edit.c.manual).map((k) => [k, null]));
  try {
    await api(`/channels/${edit.c.uid}`, { method: "PATCH", body });
    toast("Canal en automático.");
    $("#detail").close();
    loadChannels();
  } catch (e) { toast(e.message, true); }
});
// tocar fuera del cajón lo cierra
$("#detail").addEventListener("click", (ev) => { if (ev.target === ev.currentTarget) ev.currentTarget.close(); });

// ------------------------------------------------------------------ sesión (modo edición)

let canEdit = true;
let authRequired = false;

function setSession(s) {
  canEdit = s.can_edit;
  authRequired = s.auth_required;
  $("#login-btn").hidden = canEdit || !authRequired;
  $("#editing").hidden = !(canEdit && authRequired);
  for (const b of $$("[data-refresh]")) b.disabled = !canEdit;
  $("#settings-form").disabled = !canEdit;
  $("#auth-note").replaceChildren(
    !authRequired
      ? h("div", { class: "alert info" }, "Sin contraseña: cualquiera de tu red puede cambiar ajustes y canales. Para pedirla, pon ",
          h("code", {}, 'password = "…"'), " en la sección [server] de config.toml.")
      : !canEdit ? h("div", { class: "alert info" }, "Modo lectura. Pulsa «Entrar para editar» para cambiar algo.") : "");
}

async function loadSession() {
  try { setSession(await api("/session")); } catch {}
}

function openLogin() {
  const d = $("#login");
  $("#login-error").hidden = true;
  $("#login-pass").value = "";
  if (!d.open) d.showModal();
}
$("#login-btn").addEventListener("click", openLogin);
$("#login-cancel").addEventListener("click", () => $("#login").close());
$("#login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  try {
    setSession(await api("/login", { method: "POST", body: { password: $("#login-pass").value } }));
    $("#login").close();
    toast("Modo edición");
    showTab(current);
  } catch (e) {
    $("#login-error").textContent = e.message;
    $("#login-error").hidden = false;
  }
});
$("#logout-btn").addEventListener("click", async () => {
  try { await api("/logout", { method: "POST" }); } catch {}
  await loadSession();
  showTab(current);
});

// ------------------------------------------------------------------ ajustes

let cfg = null; // respuesta de GET /api/settings
let draft = null; // { lists, guides, values: {clave: valor|null}, rules: [reglas de la web] }

// [etiqueta, ayuda, unidad]
const LABELS = {
  "tune.timeout": ["Espera máxima al abrir", "antes de dar error a Plex", "s"],
  "tune.hedge_after": ["Abrir otra variante tras", "segundos sin imagen", "s"],
  "tune.max_parallel": ["Variantes a la vez", "abriéndose en paralelo", ""],
  "tune.live_every": ["Consultar canales vivos cada", "0 = nunca", "s"],
  "channels.variants_max": ["Canales por variante, como mucho", "con «cada variante, un canal»", ""],
  "sources.refresh_every": ["Leer las listas cada", "", "s"],
  "epg.enabled": ["Guía real", "descargar y montar la guía", ""],
  "epg.use_url_tvg": ["Usar las guías de las listas", "las que anuncian con url-tvg", ""],
  "epg.names": ["Nombres de la guía", "«M+ LaLiga» en vez de «M+ LALIGA»", ""],
  "epg.days": ["Días de guía", "hacia delante", ""],
  "epg.past_hours": ["Horas pasadas", "que se dejan en la guía", ""],
  "epg.refresh_every": ["Descargar las guías cada", "", "s"],
};
const GROUPS = {
  "values-tune": ["tune.timeout", "tune.hedge_after", "tune.max_parallel", "tune.live_every"],
  "values-channels": ["channels.variants_max", "sources.refresh_every"],
  "values-epg": ["epg.enabled", "epg.use_url_tvg", "epg.names", "epg.days", "epg.past_hours", "epg.refresh_every"],
};
const ENTRY = [["all", "Todos"], ["rules", "Los que cumplan las reglas"], ["none", "Ninguno, los elijo yo"]];
const FIELD = { group: "grupo contiene", name: "nombre contiene", list: "de la lista", guide: "tiene guía" };
const PREFER = [["iptv", "IPTV"], ["p2p", "P2P (Ace)"]];
const PREFER_HELP = {
  iptv: "IPTV suele abrir antes y no depende de que haya gente compartiendo. Si falla, se pasa a las de Ace.",
  p2p: "Las de Ace primero; las IPTV quedan como respaldo por si ninguna de Ace da imagen.",
};
const VARIANTS_HELP = {
  backup: "Un número por canal: si una variante no da imagen, AceTuner salta sola a la siguiente. La otra opción da a cada variante su propio número en Plex, sin saltos.",
  separate: "Cada variante sale en Plex con su propio número (7.1, 7.2…), sin saltos entre ellas. Se puede cambiar canal a canal desde su ficha.",
};

async function loadSettings() {
  try { cfg = await api("/settings"); } catch (e) { toast(e.message, true); return; }
  if (!status) await loadStatus();
  draft = {
    lists: cfg.lists.map((x) => ({ ...x })),
    guides: cfg.guides.map((x) => ({ ...x })),
    values: Object.fromEntries(Object.entries(cfg.values).map(([k, v]) => [k, v.web])),
    rules: cfg.rules.filter((r) => r.origin === "web").map(({ origin, ...r }) => r),
  };
  renderSettings();
}

function bodyOf(d) {
  const values = {};
  for (const [k, v] of Object.entries(d.values)) {
    if (v === null) continue;
    const [sec, key] = k.split(".");
    (values[sec] ||= {})[key] = v;
  }
  return {
    values,
    lists: {
      added: Object.fromEntries(d.lists.filter((x) => x.origin === "web").map((x) => [x.name, x.url])),
      off: d.lists.filter((x) => !x.enabled).map((x) => x.name),
      order: d.lists.map((x) => x.name),
      backup: d.lists.filter((x) => x.mode === "backup").map((x) => x.name),
    },
    epg: {
      added: d.guides.filter((g) => g.origin === "web").map((g) => g.url),
      ignored: d.guides.filter((g) => g.ignored).map((g) => g.url),
    },
    rules: d.rules,
  };
}
const initialBody = () => JSON.stringify(bodyOf({
  lists: cfg.lists, guides: cfg.guides,
  values: Object.fromEntries(Object.entries(cfg.values).map(([k, v]) => [k, v.web])),
  rules: cfg.rules.filter((r) => r.origin === "web").map(({ origin, ...r }) => r),
}));

const effective = (k) => draft.values[k] ?? cfg.values[k].file;
function setValue(k, v) {
  draft.values[k] = v === cfg.values[k].file ? null : v;
  markDirty();
}

function changes() {
  const now = bodyOf(draft), was = JSON.parse(initialBody());
  let n = 0;
  for (const k of Object.keys(draft.values)) {
    const [sec, key] = k.split(".");
    if ((now.values[sec] || {})[key] !== (was.values[sec] || {})[key]) n++;
  }
  for (const k of ["lists", "epg", "rules"]) if (JSON.stringify(now[k]) !== JSON.stringify(was[k])) n++;
  return n;
}

function markDirty() {
  const n = changes();
  $("#settings-dirty").textContent = n === 1 ? "1 cambio sin guardar" : `${n} cambios sin guardar`;
  if (n) clearTimeout(savedTimer);
  $("#save-bar").classList.toggle("show", Boolean(n) && canEdit);
  $("#save-bar").classList.remove("saved");
  $("#settings-save").disabled = !n;
  $("#settings-undo").disabled = !n;
}

function seg(container, key, options) {
  const file = cfg.values[key].file;
  const now = effective(key);
  container.replaceChildren(...options.map(([value, label]) => h("button", {
    type: "button", role: "radio", "aria-checked": String(now === value),
    title: value === file ? "Lo de config.toml" : null,
    onclick: () => { setValue(key, value); renderSettings(); },
  }, label)));
}

function valueRow(k) {
  const v = cfg.values[k];
  const [label, help, unit] = LABELS[k] || [k, "", ""];
  let input;
  if (v.kind === "bool") {
    input = h("input", { type: "checkbox", class: "sw", checked: Boolean(effective(k)), "aria-label": label,
      onchange: (ev) => setValue(k, ev.target.checked) });
  } else {
    const box = h("input", { type: "number", min: String(v.min), max: String(v.max), step: v.kind === "int" ? "1" : "any",
      placeholder: String(v.file), "aria-label": label, inputmode: "decimal" });
    box.value = draft.values[k] ?? "";
    box.addEventListener("input", () => {
      const n = box.value === "" ? null : Number(box.value);
      draft.values[k] = n === null || Number.isNaN(n) ? null : n;
      markDirty();
    });
    input = h("label", { class: "num" }, box, unit || null);
  }
  return h("div", { class: "row" }, h("span", { class: "t" }, label, help ? h("small", {}, help) : null), input);
}

function renderSettings() {
  const lists = draft.lists;
  const move = (i, j) => { [lists[i], lists[j]] = [lists[j], lists[i]]; renderSettings(); };
  $("#lists-table tbody").replaceChildren(...lists.map((x, i) => h("tr", {},
    h("td", {}, h("div", { class: "order-btns" },
      h("button", { type: "button", disabled: i === 0, "aria-label": `Subir ${x.name}`, onclick: () => move(i, i - 1) }, "↑"),
      h("button", { type: "button", disabled: i === lists.length - 1, "aria-label": `Bajar ${x.name}`, onclick: () => move(i, i + 1) }, "↓"))),
    h("td", {}, h("div", {}, h("strong", {}, x.name), x.origin === "file" ? h("span", { class: "muted small" }, " · config.toml") : null),
      h("div", { class: "sub" }, x.url)),
    h("td", { class: "hide-sm" }, x.entries === undefined || x.entries === null ? pill("nueva")
      : x.error ? pill("falla", "bad")
      : h("span", { class: "list-kinds", title: entriesText(x.entries, x.iptv) },
        x.entries - (x.iptv || 0) ? pill(`${x.entries - (x.iptv || 0)} P2P`, "ok") : null,
        x.iptv ? pill(`${x.iptv} IPTV`, "kind iptv") : null)),
    h("td", {}, h("select", { class: "mini-select", "aria-label": `Qué hacer con los canales de ${x.name}`,
      onchange: (ev) => { x.mode = ev.target.value; markDirty(); } },
      h("option", { value: "channels", selected: x.mode !== "backup" }, "Añadir"),
      h("option", { value: "backup", selected: x.mode === "backup" }, "Solo respaldo"))),
    h("td", {}, h("input", { type: "checkbox", class: "sw", checked: x.enabled, "aria-label": `Usar ${x.name}`,
      onchange: (ev) => { x.enabled = ev.target.checked; markDirty(); } })),
    h("td", {}, x.origin === "web"
      ? h("button", { type: "button", class: "link danger", onclick: () => { lists.splice(i, 1); renderSettings(); } }, "Quitar")
      : null))));

  const guides = draft.guides;
  const FROM = { file: "config.toml", web: "añadida aquí", list: "una lista" };
  $("#guides-table tbody").replaceChildren(...(guides.length ? guides.map((g, i) => h("tr", {},
    h("td", { class: g.ignored ? "dim" : "" }, `${host(g.url)} · ${file(g.url)}`),
    h("td", { class: "hide-sm dim" }, FROM[g.origin]),
    h("td", { class: g.used ? "" : "dim" }, g.error ? pill("error", "bad") : g.used === null || g.used === undefined ? "—" : `${g.used} de ${g.channels ?? "?"}`),
    h("td", {}, h("input", { type: "checkbox", class: "sw", checked: !g.ignored, "aria-label": `Usar ${host(g.url)}`,
      onchange: (ev) => { g.ignored = !ev.target.checked; renderSettings(); } })),
    h("td", {}, g.origin === "web"
      ? h("button", { type: "button", class: "link danger", onclick: () => { guides.splice(i, 1); renderSettings(); } }, "Quitar")
      : null)))
    : [h("tr", {}, h("td", { colspan: "5", class: "dim" }, "Sin guías. Añade una o activa «Usar las guías de las listas»."))]));

  // qué canales entran
  seg($("#entry"), "channels.entry", ENTRY);
  const mode = effective("channels.entry");
  const fileRules = cfg.rules.filter((r) => r.origin === "file");
  const ruleRow = (r, onRemove) => h("div", { class: "rule" },
    pill(r.action === "include" ? "Incluir" : "Excluir", r.action === "include" ? "ok" : "bad"),
    h("span", { class: "grow" }, FIELD[r.field], r.value ? [" ", h("b", {}, r.value)] : null),
    onRemove ? h("button", { type: "button", class: "x", "aria-label": "Quitar la regla", onclick: onRemove }, "✕")
      : h("span", { class: "muted small" }, "config.toml"));
  $("#rules").hidden = mode !== "rules";
  $("#rule-add").hidden = mode !== "rules";
  fill($("#rules"), 
    ...fileRules.map((r) => ruleRow(r, null)),
    ...draft.rules.map((r, i) => ruleRow(r, () => { draft.rules.splice(i, 1); renderSettings(); })),
    !fileRules.length && !draft.rules.length ? h("p", { class: "muted small" }, "Sin reglas todavía: entran todos hasta que añadas alguna.") : null);
  $("#rule-value").hidden = $("#rule-field").value === "guide";
  previewRules();

  // variantes
  seg($("#prefer"), "tune.prefer", PREFER);
  $("#prefer-help").textContent = PREFER_HELP[effective("tune.prefer")] || "";
  seg($("#variants-mode"), "channels.variants", Object.entries(MODES));
  $("#variants-help").textContent = VARIANTS_HELP[effective("channels.variants")] || "";
  for (const [id, keys] of Object.entries(GROUPS)) {
    $("#" + id).replaceChildren(...keys.filter((k) => cfg.values[k])
      .filter((k) => k !== "channels.variants_max" || effective("channels.variants") === "separate")
      .map(valueRow));
  }

  // solo en config.toml
  const f = cfg.fixed;
  const fixedRow = (label, help, value) => h("div", { class: "row" }, h("span", { class: "t" }, label, help ? h("small", {}, help) : null), h("span", { class: "v" }, value));
  const up = status && status.upload;
  fill($("#fixed"), 
    fixedRow("Nombre del sintonizador", null, f.device_name),
    fixedRow("Sintonizadores", null, String(f.tuner_count)),
    fixedRow("Puerto", null, String(f.port)),
    fixedRow("Contraseña para editar", "[server] password o ACETUNER_PASSWORD", authRequired ? pill("puesta", "ok") : pill("sin poner")),
    up ? fixedRow("Subida P2P máxima", "[aceclient.upload] max_rate", up.max_rate ? `${up.max_rate} KB/s` : "sin límite") : null,
    f.config ? fixedRow("Fichero", null, h("span", { class: "mono" }, f.config)) : null);
  markDirty();
}

let previewTimer, previewSeq = 0;
function previewRules() {
  clearTimeout(previewTimer);
  previewTimer = setTimeout(async () => {
    const seq = ++previewSeq;
    const mode = effective("channels.entry");
    let p;
    try { p = await api("/rules/preview", { method: "POST", body: { entry: mode, rules: draft.rules } }); }
    catch (e) { $("#rules-preview").textContent = e.message; return; }
    if (seq !== previewSeq) return;
    const manual = "Los canales que actives o apagues a mano mandan sobre esto.";
    $("#rules-preview").replaceChildren(...(mode === "all" ? ["Entran todos: ", h("b", {}, String(p.total)), ". ", manual]
      : mode === "none" ? ["No entra ninguno por sí solo: solo los que actives a mano."]
      : ["Con estas reglas entran ", h("b", {}, `${p.enabled} de ${p.total}`), ". ", manual]));
  }, 250);
}

$("#rule-field").addEventListener("change", () => { $("#rule-value").hidden = $("#rule-field").value === "guide"; });
$("#add-rule").addEventListener("click", () => {
  const field = $("#rule-field").value;
  const value = field === "guide" ? null : $("#rule-value").value.trim();
  if (field !== "guide" && !value) { toast("Escribe el texto de la regla", true); return; }
  const rule = { action: $("#rule-action").value, field, value };
  if (draft.rules.some((r) => JSON.stringify(r) === JSON.stringify(rule))) { toast("Esa regla ya está", true); return; }
  draft.rules.push(rule);
  $("#rule-value").value = "";
  renderSettings();
});
$("#rule-value").addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); $("#add-rule").click(); } });

$("#add-list").addEventListener("click", () => {
  const name = $("#new-list-name").value.trim();
  const url = $("#new-list-url").value.trim();
  if (!/^[A-Za-z0-9-][A-Za-z0-9_-]{0,63}$/.test(name)) { toast("El nombre solo admite letras, cifras, - y _", true); return; }
  if (draft.lists.some((x) => x.name.toLowerCase() === name.toLowerCase())) { toast("Ya hay una lista con ese nombre", true); return; }
  if (!/^https?:\/\/\S+$/i.test(url)) { toast("La dirección tiene que empezar por http:// o https://", true); return; }
  draft.lists.push({ name, url, origin: "web", enabled: true, mode: $("#new-list-mode").value });
  $("#new-list-name").value = ""; $("#new-list-url").value = ""; $("#new-list-mode").value = "channels";
  renderSettings();
});
$("#add-guide").addEventListener("click", () => {
  const url = $("#new-guide-url").value.trim();
  if (!/^https?:\/\/\S+$/i.test(url)) { toast("La dirección tiene que empezar por http:// o https://", true); return; }
  if (draft.guides.some((g) => g.url === url)) { toast("Esa guía ya está", true); return; }
  draft.guides.push({ url, origin: "web", ignored: false });
  $("#new-guide-url").value = "";
  renderSettings();
});
$("#settings-undo").addEventListener("click", loadSettings);
let savedTimer;
$("#settings-save").addEventListener("click", async () => {
  try {
    cfg = await api("/settings", { method: "PUT", body: bodyOf(draft) });
    await loadSettings();
    const bar = $("#save-bar");
    $("#settings-dirty").textContent = "Guardado. Las listas y guías nuevas se leen ahora mismo.";
    bar.classList.add("show", "saved");
    savedTimer = setTimeout(() => bar.classList.remove("show", "saved"), 2500);
  } catch (e) { toast(e.message, true); }
});
window.addEventListener("beforeunload", (ev) => {
  if (current === "settings" && cfg && draft && changes()) ev.preventDefault();
});

// ------------------------------------------------------------------ arranque

let start = "status";
try { start = localStorage.getItem("tab") || "status"; } catch {}
loadSession().then(() => showTab(["channels", "settings"].includes(start) ? start : "status"));

/* ConvertWiki web UI – vanilla JS, no build step. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const TOKEN = new URLSearchParams(location.search).get("token") || localStorage.getItem("cw-token") || "";
if (TOKEN) localStorage.setItem("cw-token", TOKEN);

const state = { current: null, editing: false, lastQueryId: null, notes: [] };

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (TOKEN) headers["Authorization"] = "Bearer " + TOKEN;
  if (opts.json !== undefined) { headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(opts.json); }
  const r = await fetch(path, Object.assign({}, opts, { headers }));
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (_) {}
    throw new Error(msg);
  }
  const ct = r.headers.get("content-type") || "";
  return ct.includes("json") ? r.json() : r.text();
}
const enc = (id) => id.split("/").map(encodeURIComponent).join("/");
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
function toast(msg) { const t = $("#toast"); t.textContent = msg; t.classList.remove("hidden"); clearTimeout(t._h); t._h = setTimeout(() => t.classList.add("hidden"), 2500); }

/* ------------------------------------------------------------------ views */
function show(view) {
  $$(".tabs button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  $$(".view").forEach((v) => v.classList.toggle("active", v.id === "view-" + view));
  ({ graph: loadGraph, stats: loadStats, import: loadFormats, sync: loadSync, integrations: loadIntegrations }[view] || (() => {}))();
}
$$(".tabs button").forEach((b) => b.addEventListener("click", () => show(b.dataset.view)));

/* ------------------------------------------------------------------ sidebar */
async function loadTree() {
  const tree = await api("/api/tree");
  const render = (node) => {
    if (node.type === "note") return `<li><span class="note" data-id="${esc(node.id)}" title="${esc(node.id)}">${esc(node.title || node.name)}</span></li>`;
    const kids = node.children.map(render).join("");
    return node.name ? `<li><span class="folder">▾ ${esc(node.name)}</span><ul>${kids}</ul></li>` : `<ul>${kids}</ul>`;
  };
  $("#tree").innerHTML = render(tree);
  $$("#tree .note").forEach((el) => el.addEventListener("click", () => openNote(el.dataset.id)));
  $$("#tree .folder").forEach((el) => el.addEventListener("click", () => el.nextElementSibling.classList.toggle("hidden")));
  const tags = await api("/api/tags");
  $("#tags").innerHTML = Object.entries(tags).map(([t, n]) => `<span class="tag" data-tag="${esc(t)}">#${esc(t)} ${n}</span>`).join("");
  $$("#tags .tag").forEach((el) => el.addEventListener("click", () => { $("#search").value = "tag:" + el.dataset.tag; runSearch(); }));
  state.notes = (await api("/api/notes")).map((n) => n.id);
}

/* ------------------------------------------------------------------ search */
let suggestTimer;
$("#search").addEventListener("input", () => {
  clearTimeout(suggestTimer);
  const q = $("#search").value.trim();
  if (!q) { $("#suggest").classList.add("hidden"); $("#search-results").classList.add("hidden"); return; }
  const timer = suggestTimer = setTimeout(async () => {
    const last = q.split(/\s+/).pop();
    if (last.includes(":") || last.length < 2) return $("#suggest").classList.add("hidden");
    const s = await api("/api/search/suggest?q=" + encodeURIComponent(last));
    if (timer !== suggestTimer) return;  // a newer keystroke or Enter superseded this request
    $("#suggest").innerHTML = s.map((x) => `<div>${esc(x)}</div>`).join("");
    $("#suggest").classList.toggle("hidden", !s.length);
    $$("#suggest div").forEach((d) => d.addEventListener("click", () => {
      const parts = $("#search").value.trim().split(/\s+/); parts.pop(); parts.push(d.textContent.includes(" ") ? `"${d.textContent}"` : d.textContent);
      $("#search").value = parts.join(" "); $("#suggest").classList.add("hidden"); runSearch();
    }));
  }, 180);
});
$("#search").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { clearTimeout(suggestTimer); suggestTimer = null; $("#suggest").classList.add("hidden"); runSearch(); }
  if (e.key === "Escape") $("#suggest").classList.add("hidden");
});
document.addEventListener("click", (e) => { if (!e.target.closest(".search-wrap")) $("#suggest").classList.add("hidden"); });

async function runSearch() {
  const q = $("#search").value.trim();
  if (!q) return;
  const res = await api(`/api/search?source=ui&limit=30&q=${encodeURIComponent(q)}`);
  state.lastQueryId = res.query_id;
  const box = $("#search-results");
  box.classList.remove("hidden");
  box.innerHTML = `<div class="muted">${res.total} risultati · ${res.latency_ms} ms <a class="link" id="close-search">chiudi</a></div>` +
    res.hits.map((h, i) => `<div class="hit" data-id="${esc(h.id)}" data-pos="${i}"><b>${esc(h.title)}</b><small>${esc(h.id)} · ${h.score}</small><div>${mdInline(h.snippet)}</div></div>`).join("");
  $("#close-search").addEventListener("click", () => box.classList.add("hidden"));
  $$("#search-results .hit").forEach((el) => el.addEventListener("click", () => {
    api("/api/search/click", { method: "POST", json: { query_id: state.lastQueryId, note_id: el.dataset.id, position: +el.dataset.pos } });
    openNote(el.dataset.id);
  }));
}
const mdInline = (s) => esc(s).replace(/\*\*(.+?)\*\*/g, "<mark>$1</mark>");

/* ------------------------------------------------------------------ markdown rendering */
function renderMarkdown(text) {
  let body = text.replace(/^---\n[\s\S]*?\n---\n?/, "");
  // callouts > [!note] Title
  body = body.replace(/^> \[!(\w+)\][-+]? ?(.*)$/gm, (_, k, t) => `> <span class="callout-title">${esc(k.toUpperCase())}${t ? " · " + esc(t) : ""}</span>`);
  // highlights ==x==
  body = body.replace(/==([^=\n]+)==/g, "<mark>$1</mark>");
  // embeds ![[file]] and wikilinks [[target|alias]]
  body = body.replace(/!\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]/g, (_, t, alt) => {
    if (/\.(png|jpe?g|gif|webp|svg|bmp)$/i.test(t)) return `<img data-embed="${esc(t)}" alt="${esc(alt || t)}">`;
    if (/\.(mp4|webm|mov)$/i.test(t)) return `<video controls data-embed="${esc(t)}"></video>`;
    if (/\.(mp3|wav|ogg|m4a)$/i.test(t)) return `<audio controls data-embed="${esc(t)}"></audio>`;
    return `<a class="wikilink" data-target="${esc(t)}">⤷ ${esc(alt || t)}</a>`;
  });
  body = body.replace(/\[\[([^\]|#]+)(#[^\]|]*)?(?:\|([^\]]*))?\]\]/g, (_, t, h, alias) => {
    const resolved = state.notes.some((n) => n === t || n.endsWith("/" + t) || n.toLowerCase() === t.toLowerCase());
    return `<a class="wikilink ${resolved ? "" : "unresolved"}" data-target="${esc(t)}">${esc(alias || t + (h || ""))}</a>`;
  });
  const html = window.marked ? marked.parse(body, { gfm: true, breaks: false }) : `<pre>${esc(body)}</pre>`;
  return html.replace(/<blockquote>\s*<p><span class="callout-title">/g, '<blockquote class="callout"><p><span class="callout-title">');
}

async function bindPreview() {
  $$("#preview a.wikilink").forEach((a) => a.addEventListener("click", async () => {
    const r = await api(`/api/resolve?target=${encodeURIComponent(a.dataset.target)}&source=${encodeURIComponent(state.current || "")}`);
    if (r.id) openNote(r.id);
    else if (r.file) window.open("/api/files/" + enc(r.file));
    else if (confirm(`La nota "${a.dataset.target}" non esiste. Crearla?`)) {
      const n = await api("/api/notes", { method: "POST", json: { title: a.dataset.target } });
      await loadTree(); openNote(n.id);
    }
  }));
  for (const el of $$("#preview [data-embed]")) {
    const r = await api(`/api/resolve?target=${encodeURIComponent(el.dataset.embed)}`);
    if (r.file) el.src = "/api/files/" + enc(r.file) + (TOKEN ? "?token=" + TOKEN : "");
  }
  $$("#preview input[type=checkbox]").forEach((c) => (c.disabled = true));
}

/* ------------------------------------------------------------------ notes */
async function openNote(id, { stay = false } = {}) {
  if (!stay) show("editor");
  const n = await api("/api/notes/" + enc(id));
  state.current = n.id;
  $("#note-id").value = n.id;
  $("#editor").value = n.content;
  $("#preview").innerHTML = renderMarkdown(n.content);
  bindPreview();
  const li = (ids) => ids.map((x) => `<li><a class="wikilink" data-open="${esc(x)}">${esc(x)}</a></li>`).join("") || "<li class='muted'>—</li>";
  $("#backlinks").innerHTML = li(n.backlinks);
  $("#outlinks").innerHTML = li(n.outlinks);
  $("#unresolved").innerHTML = n.unresolved.map((x) => `<li>${esc(x)}</li>`).join("") || "<li class='muted'>—</li>";
  $$(".note-side [data-open]").forEach((a) => a.addEventListener("click", () => openNote(a.dataset.open)));
  $$("#tree .note").forEach((el) => el.classList.toggle("active", el.dataset.id === n.id));
  setEditing(false);
  history.replaceState(null, "", "#" + enc(n.id));
  loadSuggestions(n.id);
  drawLocalGraph(n.id);
}

async function loadSuggestions(id) {
  const s = await api("/api/wiki/suggestions/" + enc(id));
  const items = [...s.mentions.map((m) => ({ ...m, label: "menzione" })), ...s.related.map((m) => ({ ...m, label: "simile " + m.score }))];
  $("#suggestions").innerHTML = items.map((m) => `<li><a class="wikilink" data-open="${esc(m.target)}">${esc(m.target)}</a> <small class="muted">${esc(m.label)}</small></li>`).join("") || "<li class='muted'>—</li>";
  $$("#suggestions [data-open]").forEach((a) => a.addEventListener("click", () => openNote(a.dataset.open)));
  if (s.mentions.length) {
    const b = document.createElement("li");
    b.innerHTML = `<button>Collega le menzioni</button>`;
    b.querySelector("button").addEventListener("click", async () => {
      const r = await api("/api/wiki/link-mentions?note_id=" + encodeURIComponent(id), { method: "POST" });
      toast(`${r.links.length} link creati`); openNote(id);
    });
    $("#suggestions").appendChild(b);
  }
}

function setEditing(on) {
  state.editing = on;
  $("#editor").classList.toggle("hidden", !on);
  $("#preview").classList.toggle("hidden", on);
  $("#toggle-mode").textContent = on ? "Anteprima" : "Modifica";
  if (!on) { $("#preview").innerHTML = renderMarkdown($("#editor").value); bindPreview(); }
}
$("#toggle-mode").addEventListener("click", () => setEditing(!state.editing));
$("#save").addEventListener("click", saveNote);
document.addEventListener("keydown", (e) => { if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); saveNote(); } if ((e.ctrlKey || e.metaKey) && e.key === "e") { e.preventDefault(); setEditing(!state.editing); } });
async function saveNote() {
  const id = $("#note-id").value.trim();
  if (!id) return toast("Specifica un percorso");
  await api("/api/notes/" + enc(id), { method: "PUT", json: { content: $("#editor").value } });
  toast("Salvato"); await loadTree(); openNote(id);
}
$("#new-note").addEventListener("click", async () => {
  const title = prompt("Titolo della nuova nota");
  if (!title) return;
  const n = await api("/api/notes", { method: "POST", json: { title } });
  await loadTree(); await openNote(n.id); setEditing(true);
});
$("#rename").addEventListener("click", async () => {
  if (!state.current) return;
  const nid = prompt("Nuovo percorso", state.current);
  if (!nid || nid === state.current) return;
  const n = await api(`/api/notes/${enc(state.current)}/rename`, { method: "POST", json: { new_id: nid } });
  toast("Rinominata, link aggiornati"); await loadTree(); openNote(n.id);
});
$("#delete").addEventListener("click", async () => {
  if (!state.current || !confirm(`Spostare "${state.current}" nel cestino?`)) return;
  await api("/api/notes/" + enc(state.current), { method: "DELETE" });
  state.current = null; $("#editor").value = ""; $("#preview").innerHTML = ""; loadTree();
});
$("#reload").addEventListener("click", async () => { await api("/api/index/rebuild", { method: "POST" }); loadTree(); toast("Indice ricostruito"); });

/* ------------------------------------------------------------------ graph (force layout on canvas) */
function forceGraph(canvas, data, opts = {}) {
  const ctx = canvas.getContext("2d");
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth || canvas.width, H = canvas.clientHeight || canvas.height;
  canvas.width = W * dpr; canvas.height = H * dpr; ctx.scale(dpr, dpr);
  const nodes = data.nodes.map((n, i) => ({ ...n, x: W / 2 + Math.cos(i) * (50 + i), y: H / 2 + Math.sin(i) * (50 + i), vx: 0, vy: 0 }));
  const idx = new Map(nodes.map((n, i) => [n.id, i]));
  const edges = data.edges.filter((e) => idx.has(e.source) && idx.has(e.target)).map((e) => ({ ...e, s: idx.get(e.source), t: idx.get(e.target) }));
  const style = getComputedStyle(document.documentElement);
  const accent = style.getPropertyValue("--accent").trim(), muted = style.getPropertyValue("--muted").trim(), border = style.getPropertyValue("--border").trim(), text = style.getPropertyValue("--text").trim();
  let view = { x: 0, y: 0, k: 1 }, drag = null, hover = null, alpha = 1, userView = false;
  function fit() {
    if (userView || !nodes.length) return;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const n of nodes) { x0 = Math.min(x0, n.x); y0 = Math.min(y0, n.y); x1 = Math.max(x1, n.x); y1 = Math.max(y1, n.y); }
    const pad = 40, k = Math.min(2, (W - pad * 2) / Math.max(x1 - x0, 1), (H - pad * 2) / Math.max(y1 - y0, 1));
    view = { k, x: W / 2 - ((x0 + x1) / 2) * k, y: H / 2 - ((y0 + y1) / 2) * k };
  }
  function step() {
    const k = Math.sqrt((W * H) / Math.max(nodes.length, 1)) * 0.6;
    for (let i = 0; i < nodes.length; i++) for (let j = i + 1; j < nodes.length; j++) {
      const a = nodes[i], b = nodes[j]; let dx = a.x - b.x, dy = a.y - b.y; let d2 = dx * dx + dy * dy || 0.01;
      if (d2 > 250000) continue; const f = (k * k) / d2 * 0.05 * alpha; a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f;
    }
    for (const e of edges) { const a = nodes[e.s], b = nodes[e.t]; const dx = b.x - a.x, dy = b.y - a.y; const d = Math.sqrt(dx * dx + dy * dy) || 1; const f = (d - k) * 0.02 * alpha; a.vx += dx / d * f; a.vy += dy / d * f; b.vx -= dx / d * f; b.vy -= dy / d * f; }
    for (const n of nodes) { n.vx += (W / 2 - n.x) * 0.002 * alpha; n.vy += (H / 2 - n.y) * 0.002 * alpha; if (n !== drag) { n.x += n.vx; n.y += n.vy; } n.vx *= 0.6; n.vy *= 0.6; }
    alpha = Math.max(alpha * 0.995, 0.02);
  }
  const radius = (n) => n.type === "note" ? 3 + Math.sqrt(n.degree || 0) * 1.8 : 3;
  function draw() {
    fit();
    ctx.clearRect(0, 0, W, H); ctx.save(); ctx.translate(view.x, view.y); ctx.scale(view.k, view.k);
    ctx.strokeStyle = border; ctx.lineWidth = 1 / view.k;
    for (const e of edges) { const a = nodes[e.s], b = nodes[e.t]; const hl = hover && (a === hover || b === hover); ctx.strokeStyle = hl ? accent : border; ctx.beginPath(); ctx.moveTo(a.x, a.y); ctx.lineTo(b.x, b.y); ctx.stroke(); }
    for (const n of nodes) {
      ctx.fillStyle = n.id === opts.focus || n === hover ? accent : n.type === "tag" ? "#10b981" : n.type === "unresolved" ? muted : text;
      ctx.globalAlpha = n.type === "unresolved" ? 0.5 : 1;
      ctx.beginPath(); ctx.arc(n.x, n.y, radius(n), 0, Math.PI * 2); ctx.fill();
      if (view.k > 0.7 || n === hover || n.degree > 4 || nodes.length < 40) { ctx.fillStyle = muted; ctx.font = `${11 / view.k}px system-ui`; ctx.fillText(n.label, n.x + radius(n) + 2, n.y + 3); }
    }
    ctx.globalAlpha = 1; ctx.restore();
  }
  const toWorld = (ev) => { const r = canvas.getBoundingClientRect(); return { x: (ev.clientX - r.left - view.x) / view.k, y: (ev.clientY - r.top - view.y) / view.k }; };
  const pick = (p) => nodes.find((n) => (n.x - p.x) ** 2 + (n.y - p.y) ** 2 < (radius(n) + 4) ** 2);
  let pan = null, moved = false;
  canvas.onmousedown = (ev) => { const p = toWorld(ev); drag = pick(p); moved = false; if (drag) userView = true; else pan = { x: ev.clientX - view.x, y: ev.clientY - view.y }; };
  canvas.ondblclick = () => { userView = false; };
  canvas.onmousemove = (ev) => { const p = toWorld(ev); moved = true; if (drag) { drag.x = p.x; drag.y = p.y; alpha = Math.max(alpha, 0.3); } else if (pan) { userView = true; view.x = ev.clientX - pan.x; view.y = ev.clientY - pan.y; } else { hover = pick(p) || null; canvas.style.cursor = hover ? "pointer" : "default"; } };
  canvas.onmouseup = () => { if (drag && !moved && drag.type === "note" && opts.onClick) opts.onClick(drag.id); if (drag && drag.type === "tag" && !moved) { $("#search").value = drag.label.replace("#", "tag:"); runSearch(); } drag = null; pan = null; };
  canvas.onwheel = (ev) => { ev.preventDefault(); userView = true; const f = ev.deltaY < 0 ? 1.1 : 0.9; const r = canvas.getBoundingClientRect(); const mx = ev.clientX - r.left, my = ev.clientY - r.top; view.x = mx - (mx - view.x) * f; view.y = my - (my - view.y) * f; view.k *= f; };
  let frames = 0;
  (function loop() { if (!canvas.isConnected || canvas._stop) return; if (frames++ < 600 || drag || alpha > 0.05) step(); draw(); canvas._raf = requestAnimationFrame(loop); })();
  return () => { canvas._stop = true; cancelAnimationFrame(canvas._raf); };
}
let stopGraph = null, stopLocal = null;
async function loadGraph() {
  const data = await api(`/api/graph?tags=${$("#g-tags").checked}&unresolved=${$("#g-unresolved").checked}`);
  $("#graph-info").textContent = `${data.nodes.length} nodi · ${data.edges.length} collegamenti`;
  if (stopGraph) stopGraph();
  const c = $("#graph"); c._stop = false;
  stopGraph = forceGraph(c, data, { onClick: openNote });
}
async function drawLocalGraph(id) {
  const data = await api(`/api/graph?focus=${encodeURIComponent(id)}&depth=2`);
  if (stopLocal) stopLocal();
  const c = $("#local-graph"); c._stop = false;
  stopLocal = forceGraph(c, data, { focus: id, onClick: openNote });
}
$("#g-refresh").addEventListener("click", loadGraph);
$("#g-tags").addEventListener("change", loadGraph);
$("#g-unresolved").addEventListener("change", loadGraph);
$("#build-wiki").addEventListener("click", async () => {
  if (!confirm("Collegare menzioni, aggiungere sezioni 'Related' e creare note indice (MOC) per tag?")) return;
  const r = await api("/api/wiki/build", { method: "POST", json: { link_mentions: true, related: true, moc: "tag" } });
  toast(`Wiki costruita: ${r.mentions_linked} link, ${r.notes_with_related} note con correlati, ${r.moc_notes.length} indici`);
  await loadTree(); loadGraph();
});

/* ------------------------------------------------------------------ stats */
function barChart(canvas, labels, values) {
  const ctx = canvas.getContext("2d"); const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth, H = canvas.clientHeight || 160; canvas.width = W * dpr; canvas.height = H * dpr; ctx.scale(dpr, dpr);
  const style = getComputedStyle(document.documentElement); const max = Math.max(1, ...values);
  const bw = Math.min(40, (W - 30) / Math.max(values.length, 1));
  ctx.clearRect(0, 0, W, H); ctx.fillStyle = style.getPropertyValue("--accent"); ctx.font = "10px system-ui";
  values.forEach((v, i) => { const h = (v / max) * (H - 30); ctx.fillRect(25 + i * bw + 1, H - 18 - h, Math.max(bw - 2, 1), h); });
  ctx.fillStyle = style.getPropertyValue("--muted"); ctx.fillText(String(max), 0, 12);
  const every = Math.ceil(labels.length / 8); labels.forEach((l, i) => { if (i % every === 0) ctx.fillText(String(l), 25 + i * bw, H - 4); });
}
const table = (el, rows, cols) => { $(el).innerHTML = rows.length ? `<tr>${cols.map((c) => `<th>${c[1]}</th>`).join("")}</tr>` + rows.map((r) => `<tr>${cols.map((c) => `<td>${esc(r[c[0]])}</td>`).join("")}</tr>`).join("") : "<tr><td class='muted'>Nessun dato</td></tr>"; };
async function loadStats() {
  const s = await api("/api/stats/search?days=" + $("#stats-days").value);
  const pct = (x) => (x * 100).toFixed(1) + "%";
  const k = [["Ricerche", s.total_queries], ["Query uniche", s.unique_queries], ["Risultati medi", s.avg_results], ["Latenza media", s.latency_ms.avg + " ms"], ["Latenza p95", s.latency_ms.p95 + " ms"], ["Zero risultati", pct(s.zero_result_rate)], ["Click-through", pct(s.click_through_rate)], ["Abbandono", pct(s.abandonment_rate)], ["MRR", s.mean_reciprocal_rank], ["Pos. media click", s.avg_click_position ?? "—"], ["Note mai trovate", s.never_found_count], ["Documenti indicizzati", s.index.documents]];
  $("#kpis").innerHTML = k.map(([l, v]) => `<div class="kpi"><b>${esc(v)}</b><span>${esc(l)}</span></div>`).join("");
  barChart($("#chart-day"), s.per_day.map((d) => d.date.slice(5)), s.per_day.map((d) => d.count));
  barChart($("#chart-hour"), s.per_hour.map((d) => d.hour), s.per_hour.map((d) => d.count));
  table("#t-top", s.top_queries, [["query", "Query"], ["count", "N"]]);
  table("#t-zero", s.zero_result_queries, [["query", "Query"], ["count", "N"]]);
  table("#t-abandon", s.abandoned_queries, [["query", "Query"], ["count", "N"]]);
  table("#t-terms", s.top_terms, [["term", "Termine"], ["count", "N"]]);
  table("#t-clicked", s.top_clicked_notes, [["id", "Nota"], ["clicks", "Click"]]);
  table("#t-ctr", s.notes_ctr, [["id", "Nota"], ["impressions", "Impression"], ["clicks", "Click"], ["ctr", "CTR"]]);
  table("#t-views", s.top_viewed_notes, [["note_id", "Nota"], ["n", "Visite"]]);
  table("#t-never", s.never_found_notes.slice(0, 30).map((id) => ({ id })), [["id", "Nota"]]);
  const g = await api("/api/graph/stats");
  $("#graph-stats").innerHTML = `<div class="kpis">${[["Note", g.notes], ["Link", g.links], ["Link non risolti", g.unresolved_links], ["Orfane", g.orphans.length], ["Componenti", g.components], ["Densità", g.density], ["Tag", g.tags]].map(([l, v]) => `<div class="kpi"><b>${v}</b><span>${l}</span></div>`).join("")}</div>Hub: ${g.hubs.map((h) => `${esc(h.id)} (${h.backlinks})`).join(", ") || "—"}`;
}
$("#stats-refresh").addEventListener("click", loadStats);
$("#stats-days").addEventListener("change", loadStats);

/* ------------------------------------------------------------------ import */
async function loadFormats() {
  const f = await api("/api/convert/formats");
  table("#formats", f.map((x) => ({ ...x, extensions: x.extensions.join(", "), available: x.available ? "✓" : "manca: " + x.requires.join(", ") })), [["name", "Convertitore"], ["extensions", "Estensioni"], ["available", "Disponibile"]]);
}
async function uploadFiles(files) {
  for (const file of files) {
    const fd = new FormData(); fd.append("file", file); fd.append("folder", $("#import-folder").value || "imported"); fd.append("save", !$("#import-preview").checked);
    const line = document.createElement("div"); line.textContent = `⏳ ${file.name}`; $("#import-log").prepend(line);
    try {
      const r = await api("/api/convert", { method: "POST", body: fd });
      if (r.markdown !== undefined) { $("#import-preview-out").classList.remove("hidden"); $("#import-preview-out").textContent = r.markdown; line.textContent = `👁 ${file.name} (${r.converter})`; }
      else { line.innerHTML = `✓ ${esc(file.name)} → <a class="link" data-open="${esc(r.note.id)}">${esc(r.note.id)}</a> <small class="muted">${esc(r.converter)} ${r.warnings.length ? "⚠ " + esc(r.warnings.join("; ")) : ""}</small>`; line.querySelector("a").addEventListener("click", () => openNote(r.note.id)); }
    } catch (e) { line.textContent = `✗ ${file.name}: ${e.message}`; }
  }
  loadTree();
}
const dz = $("#dropzone");
dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("over"); });
dz.addEventListener("dragleave", () => dz.classList.remove("over"));
dz.addEventListener("drop", (e) => { e.preventDefault(); dz.classList.remove("over"); uploadFiles(e.dataTransfer.files); });
$("#file-input").addEventListener("change", (e) => uploadFiles(e.target.files));
$("#import-url-btn").addEventListener("click", async () => {
  const url = $("#import-url").value.trim(); if (!url) return;
  try { const r = await api("/api/convert/url", { method: "POST", json: { url, folder: $("#import-folder").value } }); toast("Importato: " + r.note.id); loadTree(); openNote(r.note.id); }
  catch (e) { toast("Errore: " + e.message); }
});

/* ------------------------------------------------------------------ RAG */
function ragParams() { return `strategy=${$("#rag-strategy").value}&max_tokens=${$("#rag-max").value}&overlap_tokens=${$("#rag-overlap").value}`; }
$("#rag-run").addEventListener("click", async () => {
  if (!state.current) return toast("Apri prima una nota");
  const chunks = await api(`/api/rag/chunks?note_id=${encodeURIComponent(state.current)}&${ragParams()}`);
  $("#rag-summary").innerHTML = `<div class="kpi"><b>${chunks.length}</b><span>chunk</span></div><div class="kpi"><b>${chunks.reduce((a, c) => a + c.tokens, 0)}</b><span>token totali</span></div>`;
  $("#rag-chunks").innerHTML = chunks.map((c) => `<div class="chunk"><header><span>#${c.index} · ${esc(c.heading_path.join(" › "))}</span><span>${c.tokens} tok · ${esc(c.block_types.join(", "))} · righe ${c.line_start}-${c.line_end} · ${c.id}</span></header><pre>${esc(c.embedding_text)}</pre></div>`).join("");
});
$("#rag-stats").addEventListener("click", async () => {
  const s = await api("/api/rag/stats?" + ragParams());
  if (!s.chunks) { $("#rag-summary").innerHTML = "<div class='muted'>Nessuna nota</div>"; return; }
  $("#rag-summary").innerHTML = [["Chunk", s.chunks], ["Note", s.notes], ["Token totali", s.tokens.total], ["Media", s.tokens.avg], ["p50", s.tokens.p50], ["p95", s.tokens.p95], ["Max", s.tokens.max], ["Duplicati", s.duplicates]].map(([l, v]) => `<div class="kpi"><b>${v}</b><span>${l}</span></div>`).join("");
  $("#rag-chunks").innerHTML = `<div class="card">Tipi di blocco: ${Object.entries(s.block_types).map(([k, v]) => `${esc(k)}: ${v}`).join(" · ")}</div>`;
});
["rag-strategy", "rag-max", "rag-overlap"].forEach((id) => $("#" + id).addEventListener("change", () => ($("#rag-export").href = "/api/rag/export.jsonl?" + ragParams())));

/* ------------------------------------------------------------------ sync */
async function loadSync() {
  const t = await api("/api/sync/targets");
  const rows = Object.entries(t).map(([name, cfg]) => `<tr><td><b>${esc(name)}</b></td><td>${esc(cfg.provider)}</td><td>${esc(cfg.mode || "bidirectional")}</td><td>${esc(cfg.local_folder || name)}</td><td><button data-sync="${esc(name)}" data-dry="1">Simula</button> <button class="primary" data-sync="${esc(name)}">Sincronizza</button></td></tr>`);
  $("#sync-targets").innerHTML = rows.length ? `<tr><th>Nome</th><th>Provider</th><th>Modalità</th><th>Cartella vault</th><th></th></tr>` + rows.join("") : "<tr><td class='muted'>Nessuna destinazione configurata</td></tr>";
  $$("[data-sync]").forEach((b) => b.addEventListener("click", async () => {
    b.disabled = true;
    try { const r = await api(`/api/sync/${encodeURIComponent(b.dataset.sync)}?dry_run=${!!b.dataset.dry}`, { method: "POST" }); toast(`↓${r.downloaded.length} ⇄${r.converted.length} ↑${r.uploaded.length} ⚠${r.conflicts.length} ✗${r.errors.length}`); loadSync(); loadTree(); }
    catch (e) { toast("Errore: " + e.message); } finally { b.disabled = false; }
  }));
  const h = await api("/api/sync/history");
  const sum = (r) => ["downloaded", "converted", "uploaded", "copy_uploaded", "copy_downloaded", "copy_deleted", "conflicts"].map((k) => [k, (r[k] || []).length]);
  const labels = { downloaded: "scaricati", converted: "convertiti", uploaded: "caricati", copy_uploaded: "copia ↑", copy_downloaded: "copia ↓", copy_deleted: "copia ✕", conflicts: "conflitti" };
  $("#sync-history").innerHTML = h.map((r) => `<div class="card"><b>${esc(r.target)}</b> · ${new Date(r.started * 1000).toLocaleString()} · ${sum(r.report).filter(([, n]) => n).map(([k, n]) => `${labels[k]} ${n}`).join(", ") || "nessuna modifica"}${r.report.backup ? ` · backup creato` : ""}${r.report.errors.length ? ` · <b>errori ${r.report.errors.length}</b><pre>${esc(r.report.errors.join("\n"))}</pre>` : ""}</div>`).join("") || "<span class='muted'>Nessuna esecuzione</span>";
  await loadVaultCopy();
  await loadBackups();
}

const CLOUD_COPY = ["google_drive", "gdrive", "google", "onedrive", "sharepoint", "graph", "zoho_workdrive", "zoho", "workdrive", "local"];
async function loadVaultCopy() {
  const st = await api("/api/sync/status");
  const fmt = (t) => (t ? new Date(t * 1000).toLocaleTimeString() : "—");
  const entries = Object.entries(st).filter(([, s]) => CLOUD_COPY.includes((s.provider || "").toLowerCase()));
  $("#vault-copy").innerHTML = entries.map(([name, s]) => `
    <div class="copy-target">
      <b>${esc(name)}</b> <span class="muted">${esc(s.provider)}</span>
      <span class="badge ${s.vault_copy ? "" : "off"}">${s.vault_copy ? "copia attiva" : "nessuna copia"}</span>
      <span class="badge ${s.auto_sync ? "" : "off"}">${s.auto_sync ? "sync automatico ogni " + s.interval + " s" : "sync manuale"}</span>
      ${s.running ? '<span class="badge">sincronizzazione in corso…</span>' : ""}
      <div class="muted">Ultimo sync: ${s.last ? fmt(s.last.finished) + (s.last.ok ? ` (${s.last.changes} modifiche)` : " ✗ " + esc(s.last.errors.join("; "))) : "—"} · prossimo: ${fmt(s.next_run)}${s.pending_local_changes ? " · modifiche locali in attesa" : ""}</div>
      <div class="row">
        <label>Cartella nel cloud <input data-copy-folder="${esc(name)}" value="${esc(s.vault_copy_folder)}"></label>
        <label>Intervallo (s) <input type="number" min="30" step="30" data-copy-interval="${esc(name)}" value="${s.interval}" style="width:90px"></label>
        ${s.vault_copy
          ? `<button data-copy-off="${esc(name)}" class="danger">Disattiva copia</button>`
          : `<button class="primary" data-copy-on="${esc(name)}">Crea copia del vault</button>`}
        <button data-auto="${esc(name)}" data-enabled="${s.auto_sync ? 0 : 1}">${s.auto_sync ? "Sospendi sync automatico" : "Attiva sync automatico"}</button>
      </div>
    </div>`).join("") || "<span class='muted'>Configura prima una destinazione Google Drive o OneDrive/SharePoint.</span>";
  $$("[data-copy-on]").forEach((b) => b.addEventListener("click", async () => {
    const name = b.dataset.copyOn;
    if (!confirm(`Creare una copia completa del vault in "${$(`[data-copy-folder="${name}"]`).value}" su ${name}?\nVerrà prima salvato un backup locale.`)) return;
    b.disabled = true;
    try {
      await api(`/api/sync/${encodeURIComponent(name)}/vault-copy`, { method: "POST", json: { folder: $(`[data-copy-folder="${name}"]`).value, interval: +$(`[data-copy-interval="${name}"]`).value, auto_sync: true, run_now: true } });
      toast("Copia del vault avviata"); loadSync();
    } catch (e) { toast("Errore: " + e.message); b.disabled = false; }
  }));
  $$("[data-copy-off]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("Interrompere l'aggiornamento della copia nel cloud? I file già copiati restano dove sono.")) return;
    await api(`/api/sync/${encodeURIComponent(b.dataset.copyOff)}/vault-copy`, { method: "DELETE" }); loadSync();
  }));
  $$("[data-auto]").forEach((b) => b.addEventListener("click", async () => {
    const name = b.dataset.auto;
    await api(`/api/sync/${encodeURIComponent(name)}/auto`, { method: "POST", json: { enabled: b.dataset.enabled === "1", interval: +$(`[data-copy-interval="${name}"]`).value } });
    loadSync();
  }));
}

async function loadBackups() {
  const list = await api("/api/vault/backups");
  const q = TOKEN ? "?token=" + encodeURIComponent(TOKEN) : "";
  $("#backups").innerHTML = list.length ? `<tr><th>File</th><th>Data</th><th>Dimensione</th></tr>` + list.map((b) => `<tr><td><a class="link" href="/api/vault/backups/${encodeURIComponent(b.name)}${q}">${esc(b.name)}</a></td><td>${new Date(b.created * 1000).toLocaleString()}</td><td>${(b.size / 1024).toFixed(1)} KB</td></tr>`).join("") : "<tr><td class='muted'>Nessun backup</td></tr>";
}
$("#backup-now").addEventListener("click", async () => { const r = await api("/api/vault/backups", { method: "POST" }); toast("Backup creato: " + r.name); loadBackups(); });

/* ------------------------------------------------------------------ live updates (Server-Sent Events) */
let treeTimer = null;
function connectLive() {
  if (!window.EventSource) return;
  const es = new EventSource("/api/events" + (TOKEN ? "?token=" + encodeURIComponent(TOKEN) : ""));
  es.onopen = () => $("#live").classList.add("on");
  es.onerror = () => $("#live").classList.remove("on");
  const refreshTree = () => { clearTimeout(treeTimer); treeTimer = setTimeout(loadTree, 400); };
  const onNote = (ev) => {
    const d = JSON.parse(ev.data);
    refreshTree();
    // reload the open note when it changed elsewhere (cloud copy, conversion, another tab) unless the user is editing it
    if (d.id && d.id === state.current && !state.editing) openNote(d.id, { stay: true });
    if (ev.type === "note.deleted" && d.id === state.current) toast(`"${d.id}" è stata eliminata`);
  };
  ["note.created", "note.updated", "note.deleted", "note.renamed"].forEach((t) => es.addEventListener(t, onNote));
  es.addEventListener("file.converted", (ev) => { const d = JSON.parse(ev.data); toast(`Convertito: ${d.source}`); refreshTree(); });
  es.addEventListener("sync.completed", (ev) => {
    const r = JSON.parse(ev.data);
    const n = ["downloaded", "converted", "uploaded", "copy_uploaded", "copy_downloaded", "copy_deleted", "conflicts"].reduce((a, k) => a + (r[k] || []).length, 0);
    if (n || r.errors.length) toast(`Sync ${r.target}: ${n} modifiche${r.errors.length ? `, ${r.errors.length} errori` : ""}`);
    if ($("#view-sync").classList.contains("active")) loadSync();
  });
  es.addEventListener("sync.started", () => { if ($("#view-sync").classList.contains("active")) loadVaultCopy(); });
  es.addEventListener("sync.failed", (ev) => toast("Sync non riuscito: " + JSON.parse(ev.data).error));
}

/* ------------------------------------------------------------------ integrations */
async function loadIntegrations() {
  $("#mcp-endpoint").textContent = location.origin + "/mcp";
  const hooks = await api("/api/webhooks");
  $("#wh-list").innerHTML = hooks.map((h) => `<tr><td>${esc(h.url)}</td><td>${esc(h.events.join(", "))}</td><td>${h.secret ? "🔒" : ""}</td><td><button data-test="${h.id}">Test</button> <button class="danger" data-del="${h.id}">✕</button></td></tr>`).join("") || "<tr><td class='muted'>Nessun webhook</td></tr>";
  $$("[data-test]").forEach((b) => b.addEventListener("click", async () => { const r = await api(`/api/webhooks/${b.dataset.test}/test`, { method: "POST" }); toast(`Test: ${r.status ?? r.error}`); loadIntegrations(); }));
  $$("[data-del]").forEach((b) => b.addEventListener("click", async () => { await api("/api/webhooks/" + b.dataset.del, { method: "DELETE" }); loadIntegrations(); }));
  const d = await api("/api/webhooks/deliveries");
  table("#wh-deliveries", d.slice(0, 20).map((x) => ({ ...x, ts: new Date(x.ts * 1000).toLocaleTimeString(), ok: x.ok ? "✓" : "✗ " + (x.error || x.status) })), [["ts", "Ora"], ["event", "Evento"], ["url", "URL"], ["ok", "Esito"]]);
  const servers = await api("/api/mcp/servers");
  $("#mcp-list").innerHTML = servers.map((s) => `<tr><td><b>${esc(s.name)}</b></td><td>${esc(s.transport)}</td><td>${esc(s.target)}</td><td><button data-tools="${esc(s.name)}">Strumenti</button> <button class="danger" data-rm="${esc(s.name)}">✕</button></td></tr>`).join("") || "<tr><td class='muted'>Nessun server</td></tr>";
  $$("[data-rm]").forEach((b) => b.addEventListener("click", async () => { await api("/api/mcp/servers/" + encodeURIComponent(b.dataset.rm), { method: "DELETE" }); loadIntegrations(); }));
  $$("[data-tools]").forEach((b) => b.addEventListener("click", async () => {
    try {
      const tools = await api(`/api/mcp/servers/${encodeURIComponent(b.dataset.tools)}/tools`);
      $("#mcp-tools").innerHTML = `<h4>${esc(b.dataset.tools)}</h4>` + tools.map((t) => `<div class="card"><b>${esc(t.name)}</b> <span class="muted">${esc(t.description || "")}</span><div class="row"><input data-args="${esc(t.name)}" placeholder='argomenti JSON {"x":1}'><input data-save="${esc(t.name)}" placeholder="salva come nota (titolo)"><button data-call="${esc(t.name)}">Esegui</button></div><pre data-out="${esc(t.name)}"></pre></div>`).join("");
      $$("[data-call]").forEach((c) => c.addEventListener("click", async () => {
        const name = c.dataset.call; const args = $(`[data-args="${name}"]`).value || "{}"; const save = $(`[data-save="${name}"]`).value;
        try { const r = await api(`/api/mcp/servers/${encodeURIComponent(b.dataset.tools)}/call`, { method: "POST", json: { tool: name, arguments: JSON.parse(args), save_as: save || null } }); $(`[data-out="${name}"]`).textContent = JSON.stringify(r, null, 2); if (r.note) loadTree(); }
        catch (e) { $(`[data-out="${name}"]`).textContent = e.message; }
      }));
    } catch (e) { toast(e.message); }
  }));
  const own = await api("/api/mcp/tools");
  table("#mcp-own-tools", own, [["name", "Strumento"], ["description", "Descrizione"]]);
}
$("#wh-add").addEventListener("click", async () => {
  const url = $("#wh-url").value.trim(); if (!url) return;
  await api("/api/webhooks", { method: "POST", json: { url, events: $("#wh-events").value.split(",").map((s) => s.trim()).filter(Boolean), secret: $("#wh-secret").value || null } });
  $("#wh-url").value = ""; loadIntegrations();
});
$("#mcp-add").addEventListener("click", async () => {
  const name = $("#mcp-name").value.trim(), target = $("#mcp-target").value.trim(); if (!name || !target) return;
  const body = /^https?:\/\//.test(target) ? { name, url: target } : { name, command: target.split(/\s+/)[0], args: target.split(/\s+/).slice(1) };
  await api("/api/mcp/servers", { method: "POST", json: body }); loadIntegrations();
});

/* ------------------------------------------------------------------ boot */
(async function init() {
  try {
    await loadTree();
    connectLive();
    const hash = decodeURIComponent(location.hash.slice(1));
    if (hash) openNote(hash);
    else if (state.notes.length) openNote(state.notes[0]);
  } catch (e) { toast("Errore: " + e.message); }
})();

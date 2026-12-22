// QuoteGIFr front end: scope picker, render + poll, copy links. No dependencies.
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const getJSON = async (url) => {
  const r = await fetch(url, { headers: { Accept: "application/json" } });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
  return r.json();
};
const debounce = (fn, ms) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };
const el = (tag, props = {}, text) => { const e = Object.assign(document.createElement(tag), props); if (text != null) e.textContent = text; return e; };
// Screen-reader announcements through the page's one polite live region (base.html).
const announce = (text) => { const r = $("#sr-status"); if (r) { r.textContent = ""; setTimeout(() => { r.textContent = text; }, 50); } };

// ---- search page: scope picker -------------------------------------------
function goScope(scope) {
  const form = $("#search-form");
  const params = new URLSearchParams();
  const q = form.elements.q.value.trim();
  if (q) params.set("q", q);
  for (const [k, v] of Object.entries(scope)) if (v !== null && v !== undefined && v !== "") params.set(k, v);
  location.href = "/?" + params.toString();
}

function initScope() {
  const form = $("#search-form");
  if (!form) return;
  const cur = { show: form.elements.show.value, season: form.elements.season.value, episode: form.elements.episode.value };

  $('[data-action="clear-scope"]', form)?.addEventListener("click", () => goScope({}));

  const picker = $('[data-role="title-picker"]', form);
  const list = $('[data-role="suggestions"]', form);
  if (picker) {
    let active = -1;
    const render = (results) => {
      list.replaceChildren();
      active = -1;
      for (const r of results) {
        const li = el("li", { tabIndex: -1 });
        li.append(el("span", { className: "kind" }, r.kind === "show" ? "TV" : "Movie"));
        li.append(el("span", {}, r.title + (r.year ? ` (${r.year})` : "")));
        if (!r.searchable) li.append(el("span", { className: "muted" }, " · no subtitles"));
        li.addEventListener("mousedown", (e) => { e.preventDefault(); choose(r); });
        list.append(li);
      }
      list.hidden = results.length === 0;
    };
    const choose = (r) => goScope(r.kind === "show" ? { show: r.key } : { movie: r.key });
    const lookup = debounce(async () => {
      const q = picker.value.trim();
      if (q.length < 2) return render([]);
      try { const data = await getJSON("/api/titles?q=" + encodeURIComponent(q)); picker._results = data.results; render(data.results); }
      catch { render([]); }
    }, 200);
    picker.addEventListener("input", lookup);
    picker.addEventListener("blur", () => setTimeout(() => (list.hidden = true), 100));
    picker.addEventListener("keydown", (e) => {
      const items = [...list.children];
      if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        if (!items.length) return;
        active = (active + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length;
        items.forEach((li, i) => li.classList.toggle("active", i === active));
      } else if (e.key === "Enter") {
        e.preventDefault();
        const r = picker._results?.[active >= 0 ? active : 0];
        if (r) choose(r);
      } else if (e.key === "Escape") {
        list.hidden = true;
      }
    });
  }

  const seasonSel = $('[data-role="season"]', form);
  const episodeSel = $('[data-role="episode"]', form);
  if (seasonSel) {
    getJSON(`/api/shows/${cur.show}/seasons`).then(({ seasons }) => {
      for (const s of seasons) {
        const name = s.season === 0 ? "Specials" : `Season ${s.season}`;
        const o = el("option", { value: s.season }, `${name} (${s.episodes})`);
        if (String(s.season) === seasonSel.dataset.selected) o.selected = true;
        seasonSel.append(o);
      }
    });
    seasonSel.addEventListener("change", () => goScope({ show: cur.show, season: seasonSel.value }));
  }
  if (episodeSel && cur.season !== "") {
    getJSON(`/api/shows/${cur.show}/seasons/${cur.season}/episodes`).then(({ episodes }) => {
      for (const ep of episodes) {
        const o = el("option", { value: ep.key }, `E${String(ep.episode ?? 0).padStart(2, "0")} — ${ep.title}${ep.searchable ? "" : " (no subtitles)"}`);
        if (String(ep.key) === episodeSel.dataset.selected) o.selected = true;
        episodeSel.append(o);
      }
    });
    episodeSel.addEventListener("change", () => goScope({ show: cur.show, season: cur.season, episode: episodeSel.value }));
  }
}

// ---- render + poll ----------------------------------------------------------
async function poll(id, onUpdate) {
  for (let i = 0; i < 300; i++) {
    const s = await getJSON(`/api/renders/${id}`);
    onUpdate(s);
    if (s.status === "done" || s.status === "error") return s;
    await new Promise((r) => setTimeout(r, i < 10 ? 700 : 1500));
  }
  throw new Error("timed out waiting for the render");
}

function showMedia(box, s) {
  const src = s.file;
  const media = s.fmt === "mp4"
    ? el("video", { src, autoplay: true, loop: true, muted: true, playsInline: true })
    : el("img", { src, alt: "rendered clip" });
  box.replaceChildren(media);
}

// ---- clip editor (scrubber) --------------------------------------------------
const fmtMs = (ms) => {
  ms = Math.max(0, Math.round(ms));
  const h = Math.floor(ms / 3600000), m = Math.floor(ms / 60000) % 60, s = Math.floor(ms / 1000) % 60, d = Math.floor(ms / 100) % 10;
  const mm = String(m).padStart(h ? 2 : 1, "0"), ss = String(s).padStart(2, "0");
  return (h ? `${h}:` : "") + `${mm}:${ss}.${d}`;
};
const PAD_BEFORE = 250, PAD_AFTER = 400;

function initEditor() {
  const ed = $("#editor");
  if (!ed) return;
  const mediaKey = Number(ed.dataset.media);
  const maxMs = Number(ed.dataset.maxMs);
  const windowMs = Number(ed.dataset.windowMs);
  const durationMs = Number(ed.dataset.duration) || Infinity;
  const init = JSON.parse(ed.dataset.init);
  const note = $("#video-note");
  if (note) {
    getJSON(`/api/media/${mediaKey}/video-notes`).then((r) => {
      if (r.warning) { note.textContent = r.warning; note.hidden = false; }
    }).catch(() => {});
  }
  const list = $("#lines");
  const form = $("#render-form");
  const status = $("#render-status");
  const state = {
    start: init.start_idx, end: init.end_idx,
    inMs: init.in_ms ?? null, outMs: init.out_ms ?? null,
    captions: Object.fromEntries(Object.entries(init.captions || {}).map(([k, v]) => [Number(k), v])),
  };
  // options
  form.elements.fmt.value = init.fmt || "gif";
  form.elements.width.value = String(init.width || 480);
  form.elements.fps.value = String(init.fps || 12);
  form.elements.burn_captions.checked = init.burn_captions ?? true;
  form.elements.caption_size.value = init.caption_size || "m";
  // captions off: no size choice, and the text editors are hidden and disabled
  const captionsOn = () => form.elements.burn_captions.checked;
  function syncCaptions() {
    $("#caption-size").classList.toggle("off", !captionsOn());
    for (const r of $("#caption-size").querySelectorAll("input")) r.disabled = !captionsOn();
    $("#caption-edit").hidden = !captionsOn();
    for (const ta of $("#captions").querySelectorAll("textarea")) ta.disabled = !captionsOn();
  }
  form.elements.burn_captions.addEventListener("change", syncCaptions);
  syncCaptions();

  const rows = () => [...list.children];
  const row = (idx) => list.querySelector(`[data-idx="${idx}"]`);
  const lineStart = (idx) => Number(row(idx).dataset.startMs);
  const lineEnd = (idx) => Number(row(idx).dataset.endMs);
  const defaultIn = () => Math.max(0, lineStart(state.start) - PAD_BEFORE);
  const defaultOut = () => Math.min(durationMs, lineEnd(state.end) + PAD_AFTER);
  const clipMs = () => state.outMs - state.inMs;

  // ---- line selection
  function select(start, end, keepTrim = false) {
    state.start = start; state.end = end;
    if (!keepTrim || state.inMs === null) { state.inMs = defaultIn(); state.outMs = defaultOut(); }
    render();
    loadFrames();
  }
  function wouldFit(idx) {
    const s = Math.min(idx, state.start), e = Math.max(idx, state.end);
    return lineEnd(e) + PAD_AFTER - Math.max(0, lineStart(s) - PAD_BEFORE) <= maxMs;
  }
  function onLine(li) {
    const idx = Number(li.dataset.idx);
    if (li.classList.contains("disabled")) return;
    if (idx < state.start || idx > state.end) select(Math.min(idx, state.start), Math.max(idx, state.end));
    else if (state.start === state.end) return;
    else if (idx === state.start) select(idx + 1, state.end);
    else if (idx === state.end) select(state.start, idx - 1);
    else select(idx, idx);
  }
  list.addEventListener("click", (e) => { const li = e.target.closest(".line"); if (li) onLine(li); });
  list.addEventListener("keydown", (e) => {
    const li = e.target.closest(".line");
    if (li && (e.key === "Enter" || e.key === " ")) { e.preventDefault(); onLine(li); }
  });

  function lineEl(ln) {
    const li = el("li", { className: "line", tabIndex: 0, role: "option" });
    li.setAttribute("aria-selected", "false");
    Object.assign(li.dataset, { idx: ln.idx, startMs: ln.start_ms, endMs: ln.end_ms });
    li.append(el("span", { className: "t" }, fmtMs(ln.start_ms)), el("span", { className: "x" }, ln.text));
    return li;
  }
  async function loadMore(dir) {
    const first = Number(rows()[0].dataset.idx), last = Number(rows().at(-1).dataset.idx);
    const [start, end] = dir < 0 ? [Math.max(0, first - 10), first - 1] : [last + 1, last + 10];
    if (end < start) return;
    const { lines } = await getJSON(`/api/media/${mediaKey}/lines?start=${start}&end=${end}`);
    if (dir < 0) list.prepend(...lines.map(lineEl)); else list.append(...lines.map(lineEl));
    if (!lines.length) $(`[data-action="more-${dir < 0 ? "before" : "after"}"]`, ed).hidden = true;
    render();
  }
  $('[data-action="more-before"]', ed).addEventListener("click", () => loadMore(-1));
  $('[data-action="more-after"]', ed).addEventListener("click", () => loadMore(1));

  // ---- trim handles
  const ranges = { in: $("#in-range"), out: $("#out-range") };
  const outputs = { in: $("#in-time"), out: $("#out-time") };
  function setTrim(which, ms, { frames = true } = {}) {
    const lo = Math.max(0, lineStart(state.start) - windowMs);
    const hi = Math.min(durationMs, lineEnd(state.end) + windowMs);
    if (which === "in") state.inMs = Math.min(Math.max(lo, Math.round(ms)), state.outMs - 200);
    else state.outMs = Math.max(Math.min(hi, Math.round(ms)), state.inMs + 200);
    render();
    if (frames) loadFrames(which);
  }
  for (const which of ["in", "out"]) {
    ranges[which].addEventListener("input", () => setTrim(which, Number(ranges[which].value), { frames: false }));
    ranges[which].addEventListener("change", () => setTrim(which, Number(ranges[which].value)));
    for (const b of ed.querySelectorAll(`[data-handle="${which}"] [data-nudge]`)) {
      b.addEventListener("click", () => setTrim(which, (which === "in" ? state.inMs : state.outMs) + Number(b.dataset.nudge)));
    }
  }
  $('[data-action="reset-trim"]', ed).addEventListener("click", () => select(state.start, state.end));

  // Frame previews: fetched only when a handle settles, never while dragging (CPU budget).
  const frameImgs = { in: $("#frame-in"), out: $("#frame-out") };
  const frameCtl = { in: null, out: null };
  function fetchFrame(which) {
    const t = which === "in" ? state.inMs : Math.max(0, state.outMs - 42);
    const img = frameImgs[which];
    const cap = img.parentElement.querySelector("figcaption");
    cap.dataset.label ??= cap.textContent;
    frameCtl[which]?.abort();
    const ctl = (frameCtl[which] = new AbortController());
    img.classList.add("loading");
    img.classList.remove("failed");
    cap.textContent = cap.dataset.label;
    fetch(`/api/media/${mediaKey}/frame?t=${t}&w=320`, { signal: ctl.signal })
      .then(async (r) => {
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || r.statusText);
        const old = img.src;
        img.src = URL.createObjectURL(await r.blob());
        if (old.startsWith("blob:")) URL.revokeObjectURL(old);
      })
      .catch((err) => {
        if (err.name === "AbortError") return;
        img.classList.add("failed");
        cap.textContent = `${cap.dataset.label}: ${err.message}`;
      })
      .finally(() => { if (frameCtl[which] === ctl) img.classList.remove("loading"); });
  }
  const fetchers = { in: debounce(() => fetchFrame("in"), 250), out: debounce(() => fetchFrame("out"), 250) };
  function loadFrames(which) {
    if (which !== "out") fetchers.in();
    if (which !== "in") fetchers.out();
  }

  // ---- captions
  const capBox = $("#captions");
  function renderCaptions() {
    capBox.replaceChildren();
    for (let i = state.start; i <= state.end; i++) {
      const r = row(i);
      if (!r) continue;
      const orig = r.querySelector(".x").textContent;
      const ta = el("textarea", { rows: 2, maxLength: 200, value: state.captions[i] ?? orig, disabled: !captionsOn() });
      ta.addEventListener("input", () => {
        if (ta.value === orig) delete state.captions[i]; else state.captions[i] = ta.value;
      });
      const label = el("label", { className: "caption" });
      label.append(el("span", { className: "t" }, fmtMs(lineStart(i))), ta);
      capBox.append(label);
    }
  }

  // ---- paint
  const barMsg = $("#bar-msg"), selSummary = $("#sel-summary");
  function barMessage(text) { barMsg.textContent = text || ""; barMsg.hidden = !text; }
  const secs = (ms) => `${(ms / 1000).toFixed(1)} s`;
  function summary() {
    const n = state.end - state.start + 1;
    const span = n === 1 ? fmtMs(lineStart(state.start)) : `${fmtMs(lineStart(state.start))}–${fmtMs(lineStart(state.end))}`;
    return { short: `${n} line${n === 1 ? "" : "s"} · ${secs(clipMs())}`, long: `${n} line${n === 1 ? "" : "s"} selected, ${n === 1 ? "at " + fmtMs(lineStart(state.start)) : "from " + fmtMs(lineStart(state.start)) + " to " + fmtMs(lineStart(state.end))}. Clip ${secs(clipMs())}` };
  }
  // Announce only once things settle, so dragging a slider doesn't read out every step.
  const announceSoon = debounce((text) => announce(text), 700);
  function render() {
    for (const li of rows()) {
      const idx = Number(li.dataset.idx);
      const sel = idx >= state.start && idx <= state.end;
      const off = !sel && !wouldFit(idx);
      li.classList.toggle("selected", sel);
      li.classList.toggle("disabled", off);
      li.setAttribute("aria-selected", String(sel));
      if (off) li.setAttribute("aria-disabled", "true"); else li.removeAttribute("aria-disabled");
    }
    const lo = Math.max(0, lineStart(state.start) - windowMs);
    const hi = Math.min(durationMs, lineEnd(state.end) + windowMs);
    for (const which of ["in", "out"]) {
      Object.assign(ranges[which], { min: lo, max: hi });
      ranges[which].value = which === "in" ? state.inMs : state.outMs;
      outputs[which].textContent = fmtMs(which === "in" ? state.inMs : state.outMs);
      ranges[which].setAttribute("aria-valuetext", fmtMs(which === "in" ? state.inMs : state.outMs));
    }
    const ms = clipMs(), over = ms > maxMs;
    $("#meter-fill").style.width = `${Math.min(100, (ms / maxMs) * 100)}%`;
    $("#meter-fill").classList.toggle("over", over);
    $("#meter-text").textContent = `${(ms / 1000).toFixed(2)} s of ${(maxMs / 1000).toFixed(0)} s max` + (over ? " — too long" : "");
    const sum = summary();
    selSummary.textContent = sum.short + (over ? ` — over the ${maxMs / 1000} s limit` : "");
    selSummary.classList.toggle("over", over);
    announceSoon(sum.long + (over ? `, which is over the ${maxMs / 1000} second limit` : ""));
    for (const b of ed.querySelectorAll('[data-action="preview"], #make-btn')) {
      if (!b.hasAttribute("data-unplayable")) b.disabled = over || b.dataset.busy === "1";
    }
    if (capBox.dataset.range !== `${state.start}-${state.end}`) {
      capBox.dataset.range = `${state.start}-${state.end}`;
      for (const k of Object.keys(state.captions)) if (k < state.start || k > state.end) delete state.captions[k];
      renderCaptions();
    }
  }

  // ---- render / preview
  function payload(extra = {}) {
    const fd = new FormData(form);
    return {
      media_key: mediaKey, start_idx: state.start, end_idx: state.end,
      start_ms: state.inMs, end_ms: state.outMs, captions: state.captions,
      fmt: fd.get("fmt"), width: Number(fd.get("width")), fps: Number(fd.get("fps")),
      burn_captions: fd.get("burn_captions") === "on", caption_size: form.elements.caption_size.value, ...extra,
    };
  }
  async function post(url, body) {
    const r = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json", Accept: "application/json" }, body: JSON.stringify(body) });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.detail || r.statusText);
    return data;
  }
  async function busy(btn, label, fn) {
    btn.dataset.busy = "1"; btn.disabled = true;
    const old = btn.textContent; btn.textContent = label;
    barMessage("");
    try { await fn(); } catch (err) {
      const msg = String(err.message || err);
      status.replaceChildren(el("p", { className: "notice" }, msg));
      barMessage(msg); announce(msg);
    }
    finally { btn.dataset.busy = ""; btn.textContent = old; render(); }
  }
  $('[data-action="preview"]', ed).addEventListener("click", (e) => busy(e.currentTarget, "Previewing…", async () => {
    status.replaceChildren(el("p", { className: "spinner" }, "Making a quick preview…"));
    const p = await post("/api/previews", payload());
    status.replaceChildren(el("video", { src: p.url, autoplay: true, loop: true, muted: true, playsInline: true, className: "preview" }),
                          el("p", { className: "hint" }, "Low-resolution preview. Make it when the timing looks right."));
    announce("Preview ready, below the options.");
    // The preview appears under the options; if that's off screen, offer a way there (no automatic jump).
    const r = status.getBoundingClientRect();
    showStatus.hidden = r.top < innerHeight - $("#action-bar").offsetHeight;
  }));
  const showStatus = $('[data-action="show-status"]', ed);
  showStatus.addEventListener("click", () => { status.scrollIntoView({ behavior: "smooth", block: "center" }); showStatus.hidden = true; });
  addEventListener("scroll", () => {
    if (!showStatus.hidden && status.getBoundingClientRect().top < innerHeight - $("#action-bar").offsetHeight) showStatus.hidden = true;
  }, { passive: true });
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    busy($("#make-btn"), "Rendering…", async () => {
      status.replaceChildren(el("p", { className: "spinner" }, "Rendering…"));
      const body = await post("/api/renders", payload());
      const s = await poll(body.id, () => {});
      if (s.status === "error") throw new Error(s.error || "render failed");
      location.href = s.page;  // the share/download page, which links back here
    });
  });

  if (state.inMs === null) select(state.start, state.end); else { render(); loadFrames(); }
}

function initResult() {
  const res = $("#result");
  if (!res) return;
  const st = res.dataset.status;
  if (st === "queued" || st === "running") {
    poll(res.dataset.id, () => {}).then((s) => {
      const box = $("#media");
      if (s.status === "done") {
        showMedia(box, s);
        if (s.link) { $("#file-link").value = s.link; $("#linkbox").hidden = false; }
      }
      else box.replaceChildren(el("p", { className: "notice" }, "Rendering failed: " + (s.error || "unknown error")));
    }).catch(() => {});
  }
}

const linkOf = (b) => (b.dataset.target ? $(b.dataset.target).value : b.dataset.url);

function flash(b, text) {
  announce(text);
  b.dataset.label ??= b.textContent;
  b.textContent = text;
  clearTimeout(b._reset);
  b._reset = setTimeout(() => { b.textContent = b.dataset.label; }, 2000);
}

async function copyLink(b, doneText) {
  const url = linkOf(b);
  if (b.dataset.target) $(b.dataset.target).select();
  try { await navigator.clipboard.writeText(url); }
  catch { prompt("Copy this link:", url); return; }
  flash(b, doneText);
}

document.addEventListener("click", async (e) => {
  const sel = e.target.closest('[data-action="select-all"]');
  if (sel) { sel.select(); return; }
  const share = e.target.closest('[data-action="share"]');
  if (share) {
    try {
      await navigator.share({ url: linkOf(share), title: share.dataset.title || "QuoteGIFr" });
    } catch (err) {
      // AbortError = the user closed the share sheet. Anything else (e.g. desktop Linux, where the
      // browser offers navigator.share but has no share sheet): copy instead, so the button always works.
      if (err?.name !== "AbortError") await copyLink(share, "Link copied");
    }
    return;
  }
  const b = e.target.closest('[data-action="copy"]');
  if (b) await copyLink(b, "Copied!");
});
// Share sheets are a phone/tablet thing; on computers the Copy button covers it.
if (navigator.share && matchMedia("(pointer: coarse)").matches) {
  for (const b of document.querySelectorAll('[data-action="share"]')) b.hidden = false;
  // With a share sheet available, Share is the main action and Copy steps back.
  document.querySelector('[data-role="copy-main"]')?.classList.add("secondary");
}

// ---- navigation: "Back to results" returns to the last search in this tab
function initNav() {
  const KEY = "qgf:lastSearch";
  if ($("#search-form")?.dataset.rememberSearch) sessionStorage.setItem(KEY, location.pathname + location.search + location.hash);
  const back = $('[data-role="back-to-results"]');
  const last = sessionStorage.getItem(KEY);
  if (back && last) { back.href = last; back.hidden = false; }
}

document.addEventListener("DOMContentLoaded", () => { initNav(); initScope(); initEditor(); initResult(); });

// Browse grid: instant client-side title filter.
function initGridFilter() {
  const input = document.querySelector('[data-role="grid-filter"]');
  const grid = document.querySelector('[data-role="grid"]');
  if (!input || !grid) return;
  const items = [...grid.children];
  const empty = document.querySelector('[data-role="grid-empty"]');
  const strip = (s) => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();
  const titles = items.map((li) => strip(li.dataset.title || ""));
  input.addEventListener("input", () => {
    const q = strip(input.value.trim());
    let shown = 0;
    items.forEach((li, i) => { const ok = !q || titles[i].includes(q); li.hidden = !ok; shown += ok; });
    if (empty) empty.hidden = shown > 0;
  });
}
document.addEventListener("DOMContentLoaded", initGridFilter);

// Links and forms that reload the same page (Movies / TV tabs, admin sorting and buttons) keep the
// user where they were instead of jumping. Never use #anchors for these.
document.addEventListener("click", (e) => {
  const a = e.target.closest("a[data-keep-scroll]");
  if (a) sessionStorage.setItem("qgf:keepScroll", String(window.scrollY));
});
// Admin "⋯" menus: only one open at a time; a click elsewhere or Escape closes them.
document.addEventListener("click", (e) => {
  for (const d of document.querySelectorAll("details.menu[open]")) {
    if (!d.contains(e.target)) d.open = false;
  }
});
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  for (const d of document.querySelectorAll("details.menu[open]")) {
    d.open = false;
    d.querySelector("summary").focus();
  }
});
// Admin "Sort by" dropdown (phones): same as clicking a column header, without jumping the view.
document.addEventListener("change", (e) => {
  if (!e.target.matches('select[data-role="sort-select"]')) return;
  sessionStorage.setItem("qgf:keepScroll", String(window.scrollY));
  location.href = e.target.value;
});
document.addEventListener("submit", (e) => {
  if (!e.defaultPrevented && e.target.matches("form[data-keep-scroll]")) {
    sessionStorage.setItem("qgf:keepScroll", String(window.scrollY));
  }
});
(() => {
  const y = sessionStorage.getItem("qgf:keepScroll");
  if (y === null) return;
  sessionStorage.removeItem("qgf:keepScroll");
  if ("scrollRestoration" in history) history.scrollRestoration = "manual";
  const restore = () => window.scrollTo(0, Number(y));
  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", restore) : restore();
})();

// ---- Plex sign-in --------------------------------------------------------------
// The plex.tv PIN steps run here in the browser, so Plex sees the sign-in coming from where the
// user is (its security alerts name that place), not from the QuoteGIFr server.
const PLEX_TV = "https://plex.tv";
const PIN_KEY = "qgf-plex-pin";
const plexHeaders = (p) => ({
  Accept: "application/json",
  "X-Plex-Product": p.product, "X-Plex-Version": p.version, "X-Plex-Client-Identifier": p.client_id,
  "X-Plex-Device": "QuoteGIFr", "X-Plex-Device-Name": p.device_name, "X-Plex-Platform": "Web",
});

async function plexLogin(box) {
  const p = JSON.parse(box.dataset.plex);
  const btn = $("button", box), err = $("#plex-login-error");
  btn.disabled = true;
  try {
    const r = await fetch(`${PLEX_TV}/api/v2/pins?strong=true`, { method: "POST", headers: plexHeaders(p) });
    if (!r.ok) throw new Error(`plex.tv answered ${r.status}`);
    const pin = await r.json();
    sessionStorage.setItem(PIN_KEY, JSON.stringify({ id: pin.id, code: pin.code, next: box.dataset.next || "/" }));
    const q = new URLSearchParams({
      clientID: p.client_id, code: pin.code, forwardUrl: p.forward,
      "context[device][product]": p.product, "context[device][deviceName]": p.device_name,
      "context[device][platform]": "Web",
    });
    location.href = "https://app.plex.tv/auth#?" + q.toString();
  } catch (e) {
    err.textContent = "Couldn't reach plex.tv. Please try again in a minute.";
    err.hidden = false;
    btn.disabled = false;
  }
}

async function plexFinish(form) {
  const p = JSON.parse(form.dataset.plex);
  const saved = JSON.parse(sessionStorage.getItem(PIN_KEY) || "null");
  sessionStorage.removeItem(PIN_KEY);
  if (!saved) { location.replace("/login?error=incomplete"); return; }
  try {
    for (let i = 0; i < 10; i++) {  // Plex may send the browser back a moment before the PIN is claimed
      const url = `${PLEX_TV}/api/v2/pins/${encodeURIComponent(saved.id)}?code=${encodeURIComponent(saved.code)}`;
      const r = await fetch(url, { headers: plexHeaders(p) });
      if (!r.ok) throw new Error(`plex.tv answered ${r.status}`);
      const pin = await r.json();
      if (pin.authToken) {
        form.elements.token.value = pin.authToken;
        form.elements.next.value = saved.next;
        form.submit();
        return;
      }
      await new Promise((res) => setTimeout(res, 1000));
    }
    location.replace("/login?error=incomplete");
  } catch (e) {
    location.replace("/login?error=plex");
  }
}

document.addEventListener("DOMContentLoaded", () => {
  const finish = $("#plex-finish");
  if (finish) plexFinish(finish);
  const box = $("#plex-login");
  $('[data-action="plex-login"]', box || document)?.addEventListener("click", () => plexLogin(box));
});

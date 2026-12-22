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

// ---- search page: quotes are searched as they are typed
// Fetches the same page a plain form submit would load and swaps the part below the box. One request at a time:
// anything typed meanwhile is searched when it returns, so a slow search never piles up on the server.
function initQuote() {
  const form = $("#search-form"), results = $("#results");
  if (!form || !results) return;
  const input = form.elements.q;
  const wanted = () => { const q = input.value.trim(); return q.length < 2 ? "" : q; };
  let shown = input.value.trim(), busy = false, toFirst = false;

  function focusFirst() {  // Enter: put the phone keyboard away and move to the first line found
    toFirst = false;
    const first = $(".hit", results);
    if (first) { input.blur(); first.focus(); }
  }
  async function run() {
    const q = wanted();
    if (busy) return;
    if (q === shown) { if (toFirst) focusFirst(); return; }
    busy = true;
    results.setAttribute("aria-busy", "true");
    const params = new URLSearchParams();
    for (const k of ["movie", "show", "season", "episode"]) if (form.elements[k].value) params.set(k, form.elements[k].value);
    if (q) params.set("q", q);
    const url = "/?" + params;
    try {
      const r = await fetch(url, { headers: { Accept: "text/html" } });
      if (r.redirected) { location.href = url; return; }  // signed out meanwhile
      if (!r.ok) throw new Error(r.statusText);
      const page = new DOMParser().parseFromString(await r.text(), "text/html");
      const fresh = $("#results", page);
      if (!fresh) { location.href = url; return; }  // the title is gone
      results.replaceChildren(...fresh.childNodes);
      document.title = page.title;
      shown = q;
      history.replaceState(history.state, "", url);
      sessionStorage.setItem("qgf:lastSearch", url);
      const n = results.querySelectorAll(".hit").length;
      if (q) announce(n ? `${n}${$(".pager a", results) ? " or more" : ""} line${n === 1 ? "" : "s"} found` : "No lines found");
    } catch {
      shown = null;  // so the same text can be tried again
      toFirst = false;
      results.replaceChildren(el("p", { className: "notice" }, "The search didn't go through. Press Enter to try again."));
    } finally {
      busy = false;
      results.removeAttribute("aria-busy");
    }
    if (wanted() !== q) run();
    else if (toFirst) focusFirst();
  }
  input.addEventListener("input", debounce(run, 250));
  form.addEventListener("submit", (e) => { e.preventDefault(); toFirst = true; run(); });
}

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

  // ✕ on the title chip goes back to the titles, on the tab that was open.
  const toTitles = $('[data-role="to-titles"]', form);
  const home = sessionStorage.getItem("qgf:titles");
  if (toTitles && home) toTitles.href = home;
  // Ready to type a quote on computers; on phones the keyboard would cover the season and episode tiles.
  if (matchMedia("(pointer: fine)").matches && !form.elements.q.value) form.elements.q.focus();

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

// Rows of a line run top to bottom in time. A line is timed as a whole, so each row's time is estimated by sharing
// the line's time out by characters. Kept in step with subs.row_times() on the server.
function rowTimes(start, end, rows) {
  const w = rows.map((r) => Math.max(1, r.length));
  const total = w.reduce((a, b) => a + b, 0), span = end - start;
  let acc = 0;
  return w.map((x) => { const a = start + Math.round(span * acc / total); acc += x; return [a, start + Math.round(span * acc / total)]; });
}
// Caption size as (share of width, cap as share of height). Kept in step with subs.CAPTION_SIZES.
const CAPTION_SIZES = { s: [0.064, 0.13], m: [0.076, 0.16], l: [0.09, 0.19] };
// libass (which burns the captions in) sizes a font by its full height, ascent + descent (Anton's OS/2 win
// metrics: 2876 + 674 units), where CSS sizes it by the em (2048 units). So the same number draws Anton about
// 0.58× as large in the clip; lines are spaced by that full height. Measured against a real render.
const ASS_EM = 2048 / (2876 + 674);
function styleCaption(ov, shot, sizeName, outWidth) {
  // Work in the clip's own pixels (subs.caption_px, subs.build_clip_ass), then scale to the picture on screen.
  const [fw, fh] = CAPTION_SIZES[sizeName] || CAPTION_SIZES.m;
  const w = Number(outWidth) || 480, h = w * shot.clientHeight / Math.max(1, shot.clientWidth), k = shot.clientWidth / w;
  const px = Math.max(14, Math.min(Math.round(w * fw), Math.round(h * fh)));
  const outline = Math.max(1.5, px / 14);  // per side
  Object.assign(ov.style, { fontSize: `${px * ASS_EM * k}px`, lineHeight: `${px * k}px`, webkitTextStroke: `${2 * outline * k}px #000` });
}
const STRIP_STEP = 250, STRIP_W = 400, STRIP_COLS = 8, STRIP_MAX = 120; // as in render.py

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

  // ---- lines and rows
  const rows = () => [...list.querySelectorAll(".line")];
  const row = (idx) => list.querySelector(`.line[data-idx="${idx}"]`);
  const lineStart = (idx) => Number(row(idx).dataset.startMs);
  const lineEnd = (idx) => Number(row(idx).dataset.endMs);
  const rowTexts = (idx) => [...row(idx).querySelectorAll(".row")].map((r) => r.textContent);
  const lastRow = (idx) => rowTexts(idx).length - 1;
  const rowTime = (idx, r) => rowTimes(lineStart(idx), lineEnd(idx), rowTexts(idx))[r];

  const state = {
    start: init.start_idx, end: init.end_idx, startRow: init.start_row ?? 0, endRow: init.end_row ?? null,
    inMs: init.in_ms ?? null, outMs: init.out_ms ?? null, active: "in",
    captions: Object.fromEntries(Object.entries(init.captions || {}).map(([k, v]) => [Number(k), v])),
    capRows: {},  // the chosen rows each caption rewrite was made for
  };
  if (state.endRow === null) state.endRow = lastRow(state.end);

  const selFirst = () => rowTime(state.start, state.startRow)[0];
  const selLast = () => rowTime(state.end, state.endRow)[1];
  const defaultIn = () => Math.max(0, selFirst() - PAD_BEFORE);
  const defaultOut = () => Math.min(durationMs, selLast() + PAD_AFTER);
  const clipMs = () => state.outMs - state.inMs;
  // the trim may reach this far around the selected lines (the server checks the same)
  const bounds = () => [Math.max(0, lineStart(state.start) - windowMs), Math.min(durationMs, lineEnd(state.end) + windowMs)];
  const selectedRows = (idx) => {
    const lo = idx === state.start ? state.startRow : 0, hi = idx === state.end ? state.endRow : lastRow(idx);
    return rowTexts(idx).slice(lo, hi + 1);
  };
  const captionText = (idx) => state.captions[idx] ?? selectedRows(idx).join("\n");
  for (const k of Object.keys(state.captions)) if (row(k)) state.capRows[k] = selectedRows(Number(k)).join("\n");

  // options
  form.elements.fmt.value = init.fmt || "gif";
  form.elements.width.value = String(init.width || 480);
  form.elements.fps.value = String(init.fps || 12);
  form.elements.burn_captions.checked = init.burn_captions ?? true;
  form.elements.caption_size.value = init.caption_size || "m";
  // the folded "Output" section says what it's set to
  const outSummary = () => {
    const fmt = { gif: "GIF", mp4: "MP4 video", webp: "WebP" }[form.elements.fmt.value];
    const size = { 320: "small", 480: "standard size", 640: "sharp" }[form.elements.width.value];
    $("#out-summary").textContent = `${fmt}, ${size}, ${form.elements.fps.value} fps`;
  };
  for (const n of ["fmt", "width", "fps"]) form.elements[n].addEventListener("change", outSummary);
  outSummary();
  // captions off: no size choice, and the text editors are hidden and disabled
  const captionsOn = () => form.elements.burn_captions.checked;
  function syncCaptions() {
    $("#caption-size").classList.toggle("off", !captionsOn());
    for (const r of $("#caption-size").querySelectorAll("input")) r.disabled = !captionsOn();
    $("#caption-edit").hidden = !captionsOn();
    $("#cap-preview").hidden = !captionsOn();
    for (const ta of $("#captions").querySelectorAll("textarea")) ta.disabled = !captionsOn();
    paintOverlays();
  }
  form.elements.burn_captions.addEventListener("change", syncCaptions);
  for (const r of $("#caption-size").querySelectorAll("input")) r.addEventListener("change", paintOverlays);
  form.elements.width.addEventListener("change", () => paintOverlays());  // the 14 px floor is in clip pixels

  // ---- picking: a tap picks one whole line; ＋ / − add or drop one row at either end
  function select(start, startRow, end, endRow) {
    Object.assign(state, { start, startRow, end, endRow });
    state.inMs = defaultIn(); state.outMs = defaultOut();
    render();
    loadFrames();
  }
  // the row before / after a position, or null if that line isn't loaded (or doesn't exist)
  const before = (idx, r) => (r > 0 ? [idx, r - 1] : row(idx - 1) ? [idx - 1, lastRow(idx - 1)] : null);
  const after = (idx, r) => (r < lastRow(idx) ? [idx, r + 1] : row(idx + 1) ? [idx + 1, 0] : null);
  const fits = (start, startRow, end, endRow) =>
    Math.min(durationMs, rowTimes(lineStart(end), lineEnd(end), rowTexts(end))[endRow][1] + PAD_AFTER)
      - Math.max(0, rowTimes(lineStart(start), lineEnd(start), rowTexts(start))[startRow][0] - PAD_BEFORE) <= maxMs;
  const singleRow = () => state.start === state.end && state.startRow === state.endRow;

  async function edge(action) {
    let p, blocked = false;
    if (action === "add-before") {
      p = before(state.start, state.startRow);
      if (!p && await loadMore(-1)) p = before(state.start, state.startRow);
      if (p && fits(p[0], p[1], state.end, state.endRow)) select(p[0], p[1], state.end, state.endRow); else blocked = !!p;
    } else if (action === "add-after") {
      p = after(state.end, state.endRow);
      if (!p && await loadMore(1)) p = after(state.end, state.endRow);
      if (p && fits(state.start, state.startRow, p[0], p[1])) select(state.start, state.startRow, p[0], p[1]); else blocked = !!p;
    } else if (action === "drop-first" && !singleRow()) {
      p = after(state.start, state.startRow);
      select(p[0], p[1], state.end, state.endRow);
    } else if (action === "drop-last" && !singleRow()) {
      p = before(state.end, state.endRow);
      select(state.start, state.startRow, p[0], p[1]);
    }
    if (blocked) barMessage(`That would go over ${maxMs / 1000} s.`);
  }
  list.addEventListener("click", (e) => {
    const li = e.target.closest(".line");
    if (!li || !e.target.closest(".pick")) return;
    const idx = Number(li.dataset.idx);
    if (!(state.start === idx && state.end === idx && state.startRow === 0 && state.endRow === lastRow(idx))) select(idx, 0, idx, lastRow(idx));
  });

  function lineEl(ln) {
    const li = el("li", { className: "line" });
    Object.assign(li.dataset, { idx: ln.idx, startMs: ln.start_ms, endMs: ln.end_ms });
    const b = el("button", { type: "button", className: "pick" });
    b.setAttribute("aria-pressed", "false");
    const x = el("span", { className: "x" });
    x.append(...(ln.rows || [ln.text]).map((r) => el("span", { className: "row" }, r)));
    b.append(el("span", { className: "t" }, fmtMs(ln.start_ms)), x);
    li.append(b);
    return li;
  }
  async function loadMore(dir, { light = false } = {}) {
    const all = rows();
    const first = Number(all[0].dataset.idx), last = Number(all.at(-1).dataset.idx);
    const [start, end] = dir < 0 ? [Math.max(0, first - 10), first - 1] : [last + 1, last + 10];
    if (end < start) { $(`[data-action="more-before"]`, ed).hidden = true; return false; }
    const { lines } = await getJSON(`/api/media/${mediaKey}/lines?start=${start}&end=${end}`);
    if (dir < 0) list.prepend(...lines.map(lineEl)); else list.append(...lines.map(lineEl));
    if (!lines.length) $(`[data-action="more-${dir < 0 ? "before" : "after"}"]`, ed).hidden = true;
    if (light) paintSelection(); else render();
    return lines.length > 0;
  }
  $('[data-action="more-before"]', ed).addEventListener("click", () => loadMore(-1));
  $('[data-action="more-after"]', ed).addEventListener("click", () => loadMore(1));

  // ---- trimmer: filmstrip track with two handles (range inputs, so keys and screen readers work)
  const ranges = { in: $("#in-range"), out: $("#out-range") };
  const strip = $("#strip"), cells = $(".cells", strip), blocks = $("#blocks");
  const frameImgs = { in: $("#frame-in"), out: $("#frame-out") };
  const figs = { in: $('[data-frame="in"]'), out: $('[data-frame="out"]') };
  let sprite = null;          // { url, start, n, h } once the filmstrip has loaded
  let dragging = null;        // which handle a pointer is moving (for snapping and the live picture)
  const THUMB = 16;           // handle width in px; positions on the track are measured between handle centres
  const frac = (t) => { const [lo, hi] = bounds(); return hi > lo ? (t - lo) / (hi - lo) : 0; };
  const pos = (t) => `calc(${THUMB / 2}px + ${frac(t)} * (100% - ${THUMB}px))`;

  function setTrim(which, ms, { frames = true } = {}) {
    const [lo, hi] = bounds();
    if (which === "in") state.inMs = Math.min(Math.max(lo, Math.round(ms)), state.outMs - 200);
    else state.outMs = Math.max(Math.min(hi, Math.round(ms)), state.inMs + 200);
    render();
    if (frames) loadFrames(which);
  }
  function setActive(which) {
    state.active = which;
    document.querySelector(`[name="fine-which"][value="${which}"]`).checked = true;
    for (const w of ["in", "out"]) figs[w].classList.toggle("active", w === which);
    ranges.in.style.zIndex = which === "in" ? 3 : 2; ranges.out.style.zIndex = which === "out" ? 3 : 2;
  }
  // gentle snapping while dragging with a finger or mouse (never for keys): the automatic trim and line edges
  function snap(which, v) {
    const [lo, hi] = bounds();
    const near = Math.max(60, (hi - lo) * 0.012);
    const points = [which === "in" ? defaultIn() : defaultOut()];
    for (const li of rows()) points.push(Number(li.dataset.startMs), Number(li.dataset.endMs));
    let best = v, bestD = near;
    for (const p of points) { const d = Math.abs(p - v); if (d < bestD) { best = p; bestD = d; } }
    return best;
  }
  for (const which of ["in", "out"]) {
    const r = ranges[which];
    r.addEventListener("pointerdown", () => { dragging = which; setActive(which); });
    r.addEventListener("focus", () => setActive(which));
    r.addEventListener("input", () => {
      const v = dragging === which ? snap(which, Number(r.value)) : Number(r.value);
      setTrim(which, v, { frames: false });
      showScrub(which);
    });
    r.addEventListener("change", () => { dragging = null; loadFrames(which); });
  }
  addEventListener("pointerup", () => { if (dragging) { const w = dragging; dragging = null; if (!$(".scrub", figs[w]).hidden) loadFrames(w); } });
  for (const radio of document.querySelectorAll('[name="fine-which"]')) radio.addEventListener("change", () => setActive(radio.value));
  for (const b of ed.querySelectorAll(".fine [data-nudge]")) {
    b.addEventListener("click", () => setTrim(state.active, (state.active === "in" ? state.inMs : state.outMs) + Number(b.dataset.nudge)));
  }
  $('[data-action="reset-trim"]', ed).addEventListener("click", () => { state.inMs = defaultIn(); state.outMs = defaultOut(); render(); loadFrames(); });
  for (const w of ["in", "out"]) figs[w].addEventListener("click", () => setActive(w));

  // The filmstrip: one small image per selection holds a frame every 250 ms across the trim range. It paints
  // the track, and while a handle moves the big picture shows the nearest of its frames, with no requests.
  const loadStrip = debounce(() => {
    const [lo, hi] = bounds();
    const start = Math.floor(lo / STRIP_STEP) * STRIP_STEP;
    const n = Math.max(1, Math.min(STRIP_MAX, Math.ceil((hi - start) / STRIP_STEP)));
    const url = `/api/media/${mediaKey}/strip?start=${start}&n=${n}&w=${STRIP_W}`;
    if (sprite?.url === url) return;
    const img = new Image();
    img.onload = () => { const rows = Math.ceil(n / STRIP_COLS); sprite = { url, start, n, rows, h: img.naturalHeight / rows }; paintStrip(); };
    img.onerror = () => { sprite = null; paintStrip(); };
    img.src = url;
  }, 300);
  // background settings that show sprite frame k in a box of width w and height h (cover, centred)
  function spriteBg(k, w, h) {
    const s = Math.max(w / STRIP_W, h / sprite.h);
    const fw = STRIP_W * s, fh = sprite.h * s;
    return { backgroundImage: `url("${sprite.url}")`, backgroundSize: `${STRIP_COLS * fw}px ${sprite.rows * fh}px`,
             backgroundPosition: `${-(k % STRIP_COLS) * fw + (w - fw) / 2}px ${-Math.floor(k / STRIP_COLS) * fh + (h - fh) / 2}px` };
  }
  const frameAt = (t) => Math.max(0, Math.min(sprite.n - 1, Math.round((t - sprite.start) / STRIP_STEP)));
  function paintStrip() {
    cells.replaceChildren();
    if (!sprite) return;
    const [lo, hi] = bounds();
    const W = strip.clientWidth - THUMB, H = strip.clientHeight;
    const count = Math.max(5, Math.round(W / (H * STRIP_W / sprite.h)));  // whole frames where they fit
    for (let i = 0; i < count; i++) {
      const t = lo + (hi - lo) * (i + 0.5) / count;
      const c = el("div", { className: "cell" });
      Object.assign(c.style, spriteBg(frameAt(t), W / count, H));
      cells.append(c);
    }
  }
  function showScrub(which) {
    if (!sprite) return;
    const shot = $(".shot", figs[which]), sc = $(".scrub", shot);
    Object.assign(sc.style, spriteBg(frameAt(which === "in" ? state.inMs : state.outMs), shot.clientWidth, shot.clientHeight));
    sc.hidden = false;
    paintOverlay(which);
  }
  function hideScrub(which) { $(".scrub", figs[which]).hidden = true; }

  // Exact frames: fetched once a handle settles, never while dragging (CPU budget).
  const frameCtl = { in: null, out: null };
  function fetchFrame(which) {
    const t = which === "in" ? state.inMs : Math.max(0, state.outMs - 42);
    const img = frameImgs[which];
    const cap = figs[which].querySelector("figcaption");
    cap.dataset.label ??= cap.textContent;
    frameCtl[which]?.abort();
    const ctl = (frameCtl[which] = new AbortController());
    img.classList.add("loading");
    img.classList.remove("failed");
    cap.textContent = cap.dataset.label;
    fetch(`/api/media/${mediaKey}/frame?t=${t}&w=640`, { signal: ctl.signal })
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
  for (const w of ["in", "out"]) {
    frameImgs[w].addEventListener("load", () => {
      const img = frameImgs[w];
      if (img.naturalWidth) $(".shot", figs[w]).style.aspectRatio = `${img.naturalWidth} / ${img.naturalHeight}`;
      if (dragging !== w) hideScrub(w);  // the still stays up until the exact frame is here
      paintOverlay(w);
    });
  }
  const fetchers = { in: debounce(() => fetchFrame("in"), 250), out: debounce(() => fetchFrame("out"), 250) };
  function loadFrames(which) {
    if (which !== "out") fetchers.in();
    if (which !== "in") fetchers.out();
  }

  // Captions drawn over the pictures, at the chosen size, the way the clip will show them.
  function captionAt(t) {
    for (let i = state.start; i <= state.end; i++) {
      if (row(i) && lineStart(i) <= t && t < lineEnd(i)) return captionText(i).trim();
    }
    return "";
  }
  function paintOverlay(which) {
    const shot = $(".shot", figs[which]), ov = $(".cap-ov", shot);
    const text = captionsOn() ? captionAt(which === "in" ? state.inMs : Math.max(0, state.outMs - 42)) : "";
    ov.textContent = text;
    ov.hidden = !text;
    if (!text) return;
    styleCaption(ov, shot, form.elements.caption_size.value, form.elements.width.value);
  }
  function paintOverlays() { paintOverlay("in"); paintOverlay("out"); paintCapPreview(); }
  // Step 3's preview: one frame from the middle of the first chosen row, with its caption at the chosen size.
  const capFig = $("#cap-preview"), capImg = $("#frame-cap");
  function paintCapPreview() {
    const shot = $(".shot", capFig), ov = $(".cap-ov", shot);
    const text = captionText(state.start).trim();
    ov.textContent = text; ov.hidden = !text;
    styleCaption(ov, shot, form.elements.caption_size.value, form.elements.width.value);
  }
  let capCtl = null;
  const loadCapFrame = debounce(() => {
    const [a, b] = rowTime(state.start, state.startRow);
    const t = Math.round((a + b) / 2 / 10) * 10;
    capCtl?.abort();
    const ctl = (capCtl = new AbortController());
    fetch(`/api/media/${mediaKey}/frame?t=${t}&w=640`, { signal: ctl.signal })
      .then(async (r) => { if (!r.ok) throw new Error(r.statusText); const old = capImg.src; capImg.src = URL.createObjectURL(await r.blob()); if (old.startsWith("blob:")) URL.revokeObjectURL(old); })
      .catch(() => {});
  }, 400);
  capImg.addEventListener("load", () => {
    if (capImg.naturalWidth) $(".shot", capFig).style.aspectRatio = `${capImg.naturalWidth} / ${capImg.naturalHeight}`;
    paintCapPreview();
  });
  addEventListener("resize", debounce(() => render({ quiet: true }), 150));

  // ---- captions editor
  const capBox = $("#captions");
  function renderCaptions() {
    capBox.replaceChildren();
    for (let i = state.start; i <= state.end; i++) {
      if (!row(i)) continue;
      const orig = selectedRows(i).join("\n");
      const ta = el("textarea", { rows: 2, maxLength: 200, value: state.captions[i] ?? orig, disabled: !captionsOn() });
      ta.addEventListener("input", () => {
        if (ta.value === orig) delete state.captions[i]; else { state.captions[i] = ta.value; state.capRows[i] = orig; }
        paintOverlays();
      });
      const label = el("label", { className: "caption" });
      label.append(el("span", { className: "t" }, fmtMs(lineStart(i))), ta);
      capBox.append(label);
    }
  }

  // ---- words for where the clip starts and ends, relative to the lines
  const quote = (s) => {
    const words = s.replace(/\s+/g, " ").replace(/^[-–—]\s*/, "").trim().split(" ");
    return `“${words.slice(0, 4).join(" ")}${words.length > 4 ? "…" : ""}”`;
  };
  const sec = (ms) => `${(Math.abs(ms) / 1000).toFixed(1)} s`;
  function describe() {
    const first = quote(selectedRows(state.start)[0] || ""), last = quote(selectedRows(state.end).at(-1) || "");
    const di = selFirst() - state.inMs, dout = state.outMs - selLast();
    const a = Math.abs(di) < 50 ? `Starts right as ${first} begins` : di > 0 ? `Starts ${sec(di)} before ${first}` : `Starts ${sec(di)} into ${first}`;
    const b = Math.abs(dout) < 50 ? `ends right as ${last} ends` : dout > 0 ? `ends ${sec(dout)} after ${last}` : `ends ${sec(dout)} before ${last} ends`;
    return [a, b.charAt(0).toUpperCase() + b.slice(1)];
  }

  // ---- paint
  const barMsg = $("#bar-msg"), selSummary = $("#sel-summary");
  function barMessage(text) { barMsg.textContent = text || ""; barMsg.hidden = !text; }
  const secs = (ms) => `${(ms / 1000).toFixed(1)} s`;
  function summary() {
    const n = state.end - state.start + 1;
    const label = n === 1 && selectedRows(state.start).length < rowTexts(state.start).length ? "part of 1 line" : `${n} line${n === 1 ? "" : "s"}`;
    const span = n === 1 ? `at ${fmtMs(lineStart(state.start))}` : `from ${fmtMs(lineStart(state.start))} to ${fmtMs(lineStart(state.end))}`;
    return { short: `${label} · ${secs(clipMs())}`, long: `${label} selected, ${span}. Clip ${secs(clipMs())}` };
  }
  // Announce only once things settle, so dragging a handle doesn't read out every step.
  const announceSoon = debounce((text) => announce(text), 700);
  // The selection in the list: chosen rows, pressed state, and the two stretch handles.
  const wrap = $("#lines-wrap");
  const handles = { top: $(".sel-top", wrap), bottom: $(".sel-bottom", wrap) };
  function paintSelection() {
    for (const li of rows()) {
      const idx = Number(li.dataset.idx);
      const sel = idx >= state.start && idx <= state.end;
      const rs = [...li.querySelectorAll(".row")];
      const lo = idx === state.start ? state.startRow : 0, hi = idx === state.end ? state.endRow : rs.length - 1;
      rs.forEach((r, i) => r.classList.toggle("in", sel && i >= lo && i <= hi));
      const partial = sel && (lo > 0 || hi < rs.length - 1);
      li.classList.toggle("selected", sel);
      li.querySelector(".pick").setAttribute("aria-pressed", sel ? (partial ? "mixed" : "true") : "false");
    }
    // the frame's edges sit on row boundaries: a whole line's edge, or the gap between two rows of one line
    const box = wrap.getBoundingClientRect(), listBox = list.getBoundingClientRect();
    const startLine = row(state.start).getBoundingClientRect(), endLine = row(state.end).getBoundingClientRect();
    const top = state.startRow === 0 ? startLine.top - 2
      : row(state.start).querySelectorAll(".row")[state.startRow].getBoundingClientRect().top - 1;
    const bottom = state.endRow === lastRow(state.end) ? endLine.bottom + 2
      : row(state.end).querySelectorAll(".row")[state.endRow].getBoundingClientRect().bottom + 1;
    Object.assign($(".sel-box", wrap).style, { top: `${top - box.top}px`, height: `${bottom - top}px`,
                                               left: `${listBox.left - box.left - 3}px`, width: `${listBox.width + 6}px` });
    const mid = `${listBox.right - box.left - 52}px`;  // towards the right end, where text rarely reaches
    Object.assign(handles.top.style, { left: mid, top: `${top - box.top}px` });
    Object.assign(handles.bottom.style, { left: mid, top: `${bottom - box.top}px` });
  }

  // Dragging a handle stretches or shrinks the selection a row at a time; the list scrolls near the screen
  // edges and loads more lines at its ends. The trim and pictures are redone once the finger lifts.
  let drag = null;
  const flatRows = () => rows().flatMap((li) => [...li.querySelectorAll(".row")].map((el, r) => ({ idx: Number(li.dataset.idx), row: r, el })));
  const flatIndex = (flat, idx, r) => flat.findIndex((f) => f.idx === idx && f.row === r);
  function applyDrag() {
    const flat = flatRows();
    const mids = flat.map((f) => { const b = f.el.getBoundingClientRect(); return (b.top + b.bottom) / 2; });
    const sK = flatIndex(flat, state.start, state.startRow), eK = flatIndex(flat, state.end, state.endRow);
    let target;
    if (drag.edge === "top") {
      target = mids.findIndex((m) => m > drag.y);
      target = Math.min(target < 0 ? flat.length - 1 : target, eK);
      let k = sK;  // step towards the target while the clip still fits
      while (k !== target) {
        const n = k + Math.sign(target - k);
        if (n < k && !fits(flat[n].idx, flat[n].row, state.end, state.endRow)) { drag.blocked = true; break; }
        k = n;
      }
      [state.start, state.startRow] = [flat[k].idx, flat[k].row];
    } else {
      target = mids.findLastIndex((m) => m < drag.y);
      target = Math.max(target < 0 ? 0 : target, sK);
      let k = eK;
      while (k !== target) {
        const n = k + Math.sign(target - k);
        if (n > k && !fits(state.start, state.startRow, flat[n].idx, flat[n].row)) { drag.blocked = true; break; }
        k = n;
      }
      [state.end, state.endRow] = [flat[k].idx, flat[k].row];
    }
    paintSelection();
    const n = state.end - state.start + 1;
    selSummary.textContent = `${n} line${n === 1 ? "" : "s"} · ${secs(defaultOut() - defaultIn())}`;
    barMessage(drag.blocked ? `${maxMs / 1000} s max` : "");
    // more lines when stretching past the loaded ones
    const all = rows();
    if (!drag.loading) {
      if (drag.edge === "top" && drag.y < all[0].getBoundingClientRect().top + 8 && !$('[data-action="more-before"]', ed).hidden) {
        drag.loading = loadMore(-1, { light: true }).finally(() => { if (drag) drag.loading = null; });
      } else if (drag.edge === "bottom" && drag.y > all.at(-1).getBoundingClientRect().bottom - 8 && !$('[data-action="more-after"]', ed).hidden) {
        drag.loading = loadMore(1, { light: true }).finally(() => { if (drag) drag.loading = null; });
      }
    }
  }
  function dragLoop() {
    if (!drag) return;
    const barTop = $("#action-bar").getBoundingClientRect().top;
    if (drag.y < 70) scrollBy(0, -Math.ceil((70 - drag.y) / 6));
    else if (drag.y > barTop - 70) scrollBy(0, Math.ceil((drag.y - barTop + 70) / 6));
    applyDrag();
    requestAnimationFrame(dragLoop);
  }
  for (const [edgeName, h] of Object.entries(handles)) {
    h.addEventListener("pointerdown", (e) => {
      e.preventDefault();
      h.setPointerCapture(e.pointerId);
      drag = { edge: edgeName, y: e.clientY, before: [state.start, state.startRow, state.end, state.endRow] };
      h.classList.add("dragging");
      requestAnimationFrame(dragLoop);
    });
    h.addEventListener("pointermove", (e) => { if (drag) drag.y = e.clientY; });
    const end = () => {
      if (!drag) return;
      const changed = drag.before.join() !== [state.start, state.startRow, state.end, state.endRow].join();
      drag = null;
      h.classList.remove("dragging");
      barMessage("");
      if (changed) select(state.start, state.startRow, state.end, state.endRow); else render();
    };
    h.addEventListener("pointerup", end);
    h.addEventListener("pointercancel", end);
    h.addEventListener("keydown", (e) => {
      const map = edgeName === "top" ? { ArrowUp: "add-before", ArrowDown: "drop-first" } : { ArrowDown: "add-after", ArrowUp: "drop-last" };
      if (map[e.key]) { e.preventDefault(); barMessage(""); edge(map[e.key]); }
    });
  }

  function render({ quiet = false } = {}) {
    paintSelection();
    checkStale();

    // trimmer
    const [lo, hi] = bounds();
    for (const which of ["in", "out"]) {
      Object.assign(ranges[which], { min: lo, max: hi });
      ranges[which].value = which === "in" ? state.inMs : state.outMs;
    }
    const [da, db] = describe();
    ranges.in.setAttribute("aria-valuetext", `${da} (${fmtMs(state.inMs)})`);
    ranges.out.setAttribute("aria-valuetext", `${db} (${fmtMs(state.outMs)})`);
    $("#in-desc").textContent = da;
    $("#out-desc").textContent = db;
    $(".dim-l", strip).style.width = pos(state.inMs);
    $(".dim-r", strip).style.left = pos(state.outMs);
    Object.assign($(".win", strip).style, { left: pos(state.inMs), right: `calc(100% - ${pos(state.outMs)})` });
    $(".tick-in", strip).style.left = pos(defaultIn());
    $(".tick-out", strip).style.left = pos(defaultOut());
    $("#end-l").textContent = `‹ ${sec(selFirst() - lo)} before`;
    $("#end-r").textContent = `${sec(hi - selLast())} after ›`;
    // where lines are spoken, under the strip: the chosen rows bright (labelled when there's room), others faint
    blocks.replaceChildren();
    const trackW = strip.clientWidth - THUMB;
    for (const li of rows()) {
      const i = Number(li.dataset.idx);
      if (lineEnd(i) <= lo || lineStart(i) >= hi) continue;
      const times = rowTimes(lineStart(i), lineEnd(i), rowTexts(i));
      times.forEach(([a, b], r) => {
        const chosen = i >= state.start && i <= state.end && (i > state.start || r >= state.startRow) && (i < state.end || r <= state.endRow);
        const fa = Math.max(0, frac(a)), fb = Math.min(1, frac(b));
        if (fb <= fa) return;
        const blk = el("div", { className: chosen ? "block" : "block other" }, chosen && (fb - fa) * trackW >= 56 ? rowTexts(i)[r] : "");
        Object.assign(blk.style, { left: pos(Math.max(lo, a)), width: `calc(${fb - fa} * (100% - ${THUMB}px) - 2px)` });
        blocks.append(blk);
      });
    }

    const ms = clipMs(), over = ms > maxMs;
    const sum = summary();
    selSummary.textContent = sum.short + (over ? ` — over the ${maxMs / 1000} s limit` : "");
    selSummary.classList.toggle("over", over);
    if (!quiet) announceSoon(sum.long + (over ? `, which is over the ${maxMs / 1000} second limit` : ""));
    for (const b of ed.querySelectorAll('[data-action="preview"], #make-btn')) {
      if (!b.hasAttribute("data-unplayable")) b.disabled = over || b.dataset.busy === "1";
    }
    const key = `${state.start}.${state.startRow}-${state.end}.${state.endRow}`;
    if (capBox.dataset.range !== key) {
      capBox.dataset.range = key;
      // a rewrite belongs to the rows it was made for: drop it when its line leaves or its chosen rows change
      for (const k of Object.keys(state.captions).map(Number)) {
        if (k < state.start || k > state.end || state.capRows[k] !== selectedRows(k).join("\n")) { delete state.captions[k]; delete state.capRows[k]; }
      }
      renderCaptions();
      loadStrip();
      loadCapFrame();
    }
    paintStrip();
    paintOverlays();
  }

  // ---- render / preview
  function payload(extra = {}) {
    const fd = new FormData(form);
    return {
      media_key: mediaKey, start_idx: state.start, end_idx: state.end, start_row: state.startRow, end_row: state.endRow,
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
      showDock(msg.length < 80 ? "Problem" : "Something went wrong", el("p", { className: "notice" }, msg));
      barMessage(msg); announce(msg);
    }
    finally { btn.dataset.busy = ""; btn.textContent = old; render(); }
  }
  // The dock in the bottom bar: the preview stays in view while the lines and trim are adjusted (nothing scrolls).
  // "Hide" folds it to one line; once the selection or settings change, it says the preview is out of date.
  const dock = $("#dock"), dockToggle = $('[data-action="dock-toggle"]', dock);
  var previewedFor = null;  // var: render() may check it before this line has run
  function foldDock(folded) {
    dock.classList.toggle("folded", folded);
    dockToggle.textContent = folded ? "Show" : "Hide";
    dockToggle.setAttribute("aria-expanded", String(!folded));
    for (const v of dock.querySelectorAll("video")) folded ? v.pause() : v.play().catch(() => {});
  }
  function showDock(title, ...nodes) {
    $("#dock-title").textContent = title;
    status.replaceChildren(...nodes);
    dock.hidden = false;
    foldDock(false);
    checkStale();
  }
  function checkStale() {
    const stale = previewedFor != null && JSON.stringify(payload()) !== previewedFor;
    $("#dock-stale").hidden = !stale;
    $("#dock").classList.toggle("stale", stale);
  }
  dockToggle.addEventListener("click", () => foldDock(!dock.classList.contains("folded")));
  ed.addEventListener("input", checkStale);
  ed.addEventListener("change", checkStale);
  $('[data-action="preview"]', ed).addEventListener("click", (e) => busy(e.currentTarget, "Previewing…", async () => {
    previewedFor = null;
    showDock("Preview", el("p", { className: "spinner" }, "Making a quick preview…"));
    const body = payload();
    const p = await post("/api/previews", body);
    previewedFor = JSON.stringify(body);
    showDock("Preview", el("video", { src: p.url, autoplay: true, loop: true, muted: true, playsInline: true, className: "preview" }),
             el("p", { className: "hint" }, "Low resolution. Make it when the timing looks right."));
    announce("Preview ready, at the bottom of the screen.");
  }));
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    busy($("#make-btn"), "Rendering…", async () => {
      previewedFor = null;
      showDock("Making it", el("p", { className: "spinner" }, "Rendering…"));
      const body = await post("/api/renders", payload());
      const s = await poll(body.id, () => {});
      if (s.status === "error") throw new Error(s.error || "render failed");
      location.href = s.page;  // the share/download page, which links back here
    });
  });

  setActive("in");
  syncCaptions();
  if (state.inMs === null) select(state.start, state.startRow, state.end, state.endRow); else { render(); loadFrames(); }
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
      else {
        box.replaceChildren(el("p", { className: "notice" }, "Rendering failed: " + (s.error || "unknown error")));
        if (res.dataset.edit) {
          const p = el("p", { className: "actions" });
          p.append(el("a", { className: "button", href: res.dataset.edit }, "Back to the editor"),
                   el("span", { className: "muted" }, "Your lines and settings are kept there; press Make it to try again."));
          box.append(p);
        }
      }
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

document.addEventListener("DOMContentLoaded", () => { initNav(); initScope(); initQuote(); initEditor(); initResult(); });

// Home page: one box filters the movie and show posters as you type (the start of any word in the title or
// original title, ignoring accents and punctuation). With text in it, both kinds show in labelled sections;
// empty, the tabs pick one. The box always starts empty: coming back to old text hid most of the titles.
// Nothing opens by itself: Enter only puts the keyboard away and moves to the first poster.
const normTitle = (s) => s.normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase()
  .replace(/['’`]/g, "").replace(/&/g, " and ").replace(/[^a-z0-9|]+/g, " ").trim();
function titleMatches(title, q) {
  if (!q) return true;
  const qWords = q.split(" ");
  return title.split("|").some((t) => {
    const words = t.trim().split(" ");
    if (qWords.every((qw) => words.some((w) => w.startsWith(qw)))) return true;
    // "spiderman" for "Spider-Man", "xmen" for "X-Men": the words run together, from any word on
    const flat = q.replace(/ /g, "");
    return words.some((_, i) => words.slice(i).join("").startsWith(flat));
  });
}
function initTitles() {
  const input = $('[data-role="find"]');
  if (!input) return;
  const groups = [...document.querySelectorAll(".title-group")];
  const tabs = $('[data-role="tabs"]'), empty = $('[data-role="grid-empty"]');
  const tab = $('[data-role="tabs"] [aria-current="page"]')?.getAttribute("href")?.split("=")[1] || groups[0]?.dataset.kind;
  const items = groups.map((g) => [...g.querySelectorAll("li")].map((li) => ({ li, t: normTitle(li.dataset.title || "") })));
  const remember = () => {
    const params = new URLSearchParams(location.search);
    params.delete("find");  // old links
    params.delete("q");
    const url = "/" + (params.toString() ? "?" + params : "");
    history.replaceState(history.state, "", url);
    sessionStorage.setItem("qgf:titles", url);
  };
  function apply() {
    const q = normTitle(input.value);
    let total = 0;
    groups.forEach((g, gi) => {
      let n = 0;
      for (const { li, t } of items[gi]) { const ok = titleMatches(t, q); li.hidden = !ok; n += ok; }
      $('[data-role="count"]', g).textContent = n;
      $('[data-role="group-head"]', g).hidden = !q;
      g.classList.toggle("filtering", !!q);
      g.hidden = q ? n === 0 : g.dataset.kind !== tab;
      total += n;
    });
    if (tabs) tabs.hidden = !!q;
    empty.hidden = !q || total > 0;
    $('[data-role="empty-q"]', empty).textContent = input.value.trim();
    return total;
  }
  input.addEventListener("input", () => {
    const n = apply();
    if (input.value.trim()) announce(n ? `${n} match${n === 1 ? "" : "es"}` : "Nothing matches");
  });
  input.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" && e.key !== "ArrowDown") return;
    e.preventDefault();
    const first = groups.flatMap((g) => g.hidden ? [] : [...g.querySelectorAll("li:not([hidden]) a")])
      .sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top)[0];
    if (first) { input.blur(); first.focus(); }
  });
  // Arrow keys move between posters, by position on screen (rows wrap with the window width).
  document.addEventListener("keydown", (e) => {
    const a = e.target.closest?.(".title-group li a");
    if (!a || !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(e.key)) return;
    const links = groups.flatMap((g) => g.hidden ? [] : [...g.querySelectorAll("li:not([hidden]) a")]);
    const box = (l) => l.getBoundingClientRect();
    const cur = box(a), i = links.indexOf(a);
    let next;
    if (e.key === "ArrowLeft") next = links[i - 1];
    else if (e.key === "ArrowRight") next = links[i + 1];
    else {
      const down = e.key === "ArrowDown";
      const rows = links.filter((l) => (down ? box(l).top > cur.top + 5 : box(l).top < cur.top - 5));
      if (!rows.length) { if (!down) input.focus(); e.preventDefault(); return; }
      const rowTop = down ? Math.min(...rows.map((l) => box(l).top)) : Math.max(...rows.map((l) => box(l).top));
      next = rows.filter((l) => Math.abs(box(l).top - rowTop) < 5)
        .sort((x, y) => Math.abs(box(x).left - cur.left) - Math.abs(box(y).left - cur.left))[0];
    }
    if (next) { e.preventDefault(); next.focus(); next.scrollIntoView({ block: "nearest" }); }
  });
  if (input.value) apply();  // typed before this script ran
  // Back can bring the page out of the browser's memory with the old text still in the box.
  addEventListener("pageshow", (e) => { if (e.persisted && input.value) { input.value = ""; apply(); } });
  remember();
}
document.addEventListener("DOMContentLoaded", initTitles);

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

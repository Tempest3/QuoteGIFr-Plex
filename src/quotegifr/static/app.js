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

function initClip() {
  const clip = $("#clip");
  if (!clip) return;
  const form = $("#render-form");
  const status = $("#render-status");
  const dur = $("#duration");
  const lines = [...clip.querySelectorAll(".line")];
  const selected = () => lines.filter((l) => l.classList.contains("selected"));
  const updateDuration = () => {
    const sel = selected();
    if (!sel.length) return;
    const ms = Number(sel.at(-1).dataset.endMs) - Number(sel[0].dataset.startMs) + 650;
    dur.textContent = `≈ ${(ms / 1000).toFixed(1)} s`;
    dur.classList.toggle("over", ms > Number(clip.dataset.maxMs));
  };
  updateDuration();

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = form.querySelector("button[type=submit]");
    btn.disabled = true;
    status.replaceChildren(el("p", { className: "spinner" }, "Rendering…"));
    try {
      const fd = new FormData(form);
      const r = await fetch("/api/renders", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "application/json" },
        body: JSON.stringify({
          media_key: Number(clip.dataset.media),
          start_idx: Number(clip.dataset.start),
          end_idx: Number(clip.dataset.end),
          fmt: fd.get("fmt"), width: Number(fd.get("width")), fps: Number(fd.get("fps")),
          burn_captions: fd.get("burn_captions") === "on",
        }),
      });
      const body = await r.json();
      if (!r.ok) throw new Error(body.detail || r.statusText);
      const s = await poll(body.id, () => {});
      if (s.status === "error") throw new Error(s.error || "render failed");
      const box = el("div", { className: "media" });
      showMedia(box, s);
      const link = el("a", { href: s.page, className: "button" }, "Open / share →");
      status.replaceChildren(box, el("p", { className: "actions" }, null));
      status.lastChild.append(link);
    } catch (err) {
      status.replaceChildren(el("p", { className: "notice" }, String(err.message || err)));
    } finally {
      btn.disabled = false;
    }
  });
}

function initResult() {
  const res = $("#result");
  if (!res) return;
  const st = res.dataset.status;
  if (st === "queued" || st === "running") {
    poll(res.dataset.id, () => {}).then((s) => {
      const box = $("#media");
      if (s.status === "done") showMedia(box, s);
      else box.replaceChildren(el("p", { className: "notice" }, "Rendering failed: " + (s.error || "unknown error")));
    }).catch(() => {});
  }
}

document.addEventListener("click", async (e) => {
  const b = e.target.closest('[data-action="copy"]');
  if (!b) return;
  try { await navigator.clipboard.writeText(b.dataset.url); b.textContent = "Copied!"; }
  catch { prompt("Copy this link:", b.dataset.url); }
});

document.addEventListener("DOMContentLoaded", () => { initScope(); initClip(); initResult(); });

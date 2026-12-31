"use strict";

const $view = document.getElementById("view");
const $q = document.getElementById("q");
const $suggest = document.getElementById("suggest");
let settings = {};
let cleanup = [];

// ---------- helpers ----------
function el(tag, attrs, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "style") n.style.cssText = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(n.dataset, v);
    else n.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    n.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return n;
}

async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: {} };
  if (opts.body !== undefined) {
    init.body = JSON.stringify(opts.body);
    init.headers["Content-Type"] = "application/json";
  }
  const r = await fetch(path, init);
  if (r.status === 401) {
    location.reload();
    throw new Error("로그인이 필요합니다");
  }
  if (!r.ok) {
    let msg = `HTTP ${r.status}`;
    try { msg = (await r.json()).detail || msg; } catch {}
    throw new Error(msg);
  }
  return r.json();
}

function toast(msg) {
  const t = document.getElementById("toast");
  t.textContent = msg;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (t.hidden = true), 2200);
}

function qs(params) {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== "") p.set(k, v);
  const s = p.toString();
  return s ? "?" + s : "";
}

function displayTitle(g) {
  return (settings.japanese_titles && g.japanese_title) || g.title || `#${g.id}`;
}

function tokenFor(ns, value) {
  const v = String(value).trim().replace(/ /g, "_");
  return ns ? `${ns}:${v}` : v;
}

function galleryTagToken(tag) {
  if (tag.startsWith("female:") || tag.startsWith("male:")) return tokenFor(null, tag);
  return tokenFor("tag", tag);
}

// Favorite tags (artist/group included) are highlighted wherever tags show and listed first,
// as Pupil does.
const isFavTag = (token) => (window.__favTags || []).includes(token.replace(/^-/, ""));
const tagRank = (token) =>
  isFavTag(token) ? 0 : token.startsWith("female:") ? 1 : token.startsWith("male:") ? 2 : 3;
const favFirst = (tokens) =>
  tokens.map((t, i) => [t, i]).sort((a, b) => tagRank(a[0]) - tagRank(b[0]) || a[1] - b[1]).map((x) => x[0]);

function chipClass(token) {
  const t = token.replace(/^-/, "");
  return "chip" + (t.startsWith("female:") ? " female" : t.startsWith("male:") ? " male" : "") +
    (token.startsWith("-") ? " neg" : "") + (!token.startsWith("-") && isFavTag(t) ? " ftag" : "");
}

// Re-mark everything on screen after the favorite tag list changes.
function refreshFavMarks() {
  document.querySelectorAll("[data-tag]").forEach((n) =>
    n.classList.toggle("ftag", !n.dataset.tag.startsWith("-") && isFavTag(n.dataset.tag)));
}

function splitTokens(text) {
  return text.trim().split(/\s+/).filter(Boolean);
}

function go(hash) {
  if (location.hash === hash) route();
  else location.hash = hash;
}

function searchHash(q, extra = {}) {
  return "#/" + qs({ q, ...extra });
}

// ---------- search context ----------
// The last search stays the "current search" while browsing its galleries and reader,
// so the search box keeps it and tags can be added to it from a detail page.
const SEARCH_KEY = "nentai.search";
let lastSearch = (() => {
  try { return JSON.parse(sessionStorage.getItem(SEARCH_KEY)) || null; } catch { return null; }
})();

function setLastSearch(v) {
  lastSearch = v;
  try {
    if (v) sessionStorage.setItem(SEARCH_KEY, JSON.stringify(v));
    else sessionStorage.removeItem(SEARCH_KEY);
  } catch {}
}

function routeSection() {
  return (location.hash.slice(1) || "/").split("?")[0].split("/").filter(Boolean)[0] || "search";
}

function currentSearch() {
  const section = routeSection();
  if (section === "search") {
    const p = new URLSearchParams(location.hash.split("?")[1] || "");
    return { q: p.get("q") || "", sort: p.get("sort") || "date_added", defaults: p.get("defaults") !== "0" };
  }
  return section === "g" || section === "r" ? lastSearch : null;
}

function searchExtra(cur) {
  return cur ? { sort: cur.sort && cur.sort !== "date_added" ? cur.sort : "", defaults: cur.defaults === false ? "0" : "" } : {};
}

// Adds a term to a query, replacing the same term or its negation.
function withToken(q, token) {
  const base = token.replace(/^-/, "");
  return [...splitTokens(q || "").filter((t) => t.replace(/^-/, "") !== base), token].join(" ");
}

const LANG_KO = { korean: "한국어", japanese: "일본어", english: "영어", chinese: "중국어" };
const TYPE_KO = { doujinshi: "동인지", manga: "망가", artistcg: "아티스트CG", gamecg: "게임CG", imageset: "이미지셋", anime: "애니" };

// ---------- tag menu ----------
let openMenu = null;
function closeMenu() {
  if (openMenu) openMenu.remove();
  openMenu = null;
}
document.addEventListener("click", (e) => {
  if (openMenu && !openMenu.contains(e.target)) closeMenu();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeMenu();
});

function tagMenu(event, token) {
  event.preventDefault();
  event.stopPropagation();
  closeMenu();
  const cur = currentSearch();
  const current = cur?.q || "";
  const extra = searchExtra(cur);
  const fav = isFavTag(token);
  const m = el("div", { class: "menu" },
    el("div", { class: "head" }, token.replace(/_/g, " ")),
    current && routeSection() !== "search" && el("div", { class: "sub", title: current }, `현재 검색: ${current.replace(/_/g, " ")}`),
    el("button", { onclick: () => { closeMenu(); go(searchHash(token, extra)); } }, "이 태그로 검색"),
    current && el("button", { onclick: () => { closeMenu(); go(searchHash(withToken(current, token), extra)); } }, "현재 검색에 추가"),
    el("button", { onclick: () => { closeMenu(); go(searchHash(withToken(current, `-${token}`), extra)); } }, current ? "현재 검색에서 제외" : "이 태그 빼고 검색"),
    el("button", {
      onclick: async () => {
        closeMenu();
        window.__favTags = fav
          ? await api(`/api/favorite-tags${qs({ tag: token })}`, { method: "DELETE" })
          : await api("/api/favorite-tags", { method: "PUT", body: { tag: token } });
        refreshFavMarks();
        toast(fav ? "즐겨찾기 태그에서 뺐습니다" : "즐겨찾기 태그에 추가했습니다");
      },
    }, fav ? "★ 즐겨찾기 태그 해제" : "☆ 즐겨찾기 태그"),
    el("button", {
      onclick: async () => {
        closeMenu();
        await api("/api/watches", { method: "POST", body: { query: token } });
        refreshWatchBadge();
        toast("와치리스트에 추가했습니다");
      },
    }, "와치리스트에 추가"),
    el("button", {
      onclick: async () => {
        closeMenu();
        const banned = Array.from(new Set([...(settings.banned_tags || []), token]));
        settings = await api("/api/settings", { method: "PUT", body: { banned_tags: banned } });
        toast("차단 태그에 추가했습니다");
      },
    }, "항상 숨기기 (차단 태그)"),
  );
  document.body.append(m);
  const r = m.getBoundingClientRect();
  m.style.left = Math.max(8, Math.min(event.clientX, innerWidth - r.width - 8)) + "px";
  m.style.top = Math.max(8, Math.min(event.clientY, innerHeight - r.height - 8)) + "px";
  openMenu = m;
}

function tagChip(token, label) {
  return el("a", {
    class: chipClass(token),
    dataset: { tag: token },
    href: searchHash(token),
    oncontextmenu: (e) => tagMenu(e, token),
    onclick: (e) => tagMenu(e, token),
  }, label || token.replace(/_/g, " "));
}

// ---------- cards ----------
function galleryCard(g, opts = {}) {
  if (g.error) {
    return el("div", { class: "card error" },
      el("div", { class: "cover" }),
      el("div", { class: "body" }, el("div", { class: "title" }, `#${g.id}`), el("div", { class: "meta" }, "불러오지 못함")));
  }
  const pct = g.progress && g.progress.pages ? Math.round(((g.progress.page + 1) / g.progress.pages) * 100) : 0;
  const fav = el("button", {
    class: "fav" + (g.favorite ? " on" : ""),
    title: "즐겨찾기",
    onclick: async (e) => {
      e.preventDefault();
      g.favorite = !g.favorite;
      fav.classList.toggle("on", g.favorite);
      fav.textContent = g.favorite ? "★" : "☆";
      await api(`/api/favorites/${g.id}`, { method: g.favorite ? "PUT" : "DELETE" });
      if (opts.onUnfavorite && !g.favorite) opts.onUnfavorite();
    },
  }, g.favorite ? "★" : "☆");
  const people = [
    ...(g.artists || []).map((a) => [a, tokenFor("artist", a)]),
    ...(g.groups || []).map((a) => [a, tokenFor("group", a)]),
  ].sort((a, b) => tagRank(a[1]) - tagRank(b[1])).slice(0, 2);
  const who = people.length === 0 ? null : el("div", { class: "meta who" }, ...people.flatMap(([name, token], i) => [
    i ? ", " : null, el("span", { class: isFavTag(token) ? "ftag" : "", dataset: { tag: token } }, name),
  ]));
  const tagTokens = favFirst((g.tags || []).map(galleryTagToken));
  const favTokens = tagTokens.filter(isFavTag);
  const meta = [TYPE_KO[g.type] || g.type, LANG_KO[g.language] || g.language, `${g.pages}p`].filter(Boolean).join(" · ");
  const list = settings.list_style === "list";
  return el("div", { class: "card" },
    el("a", { class: "cover", href: `#/g/${g.id}` },
      el("img", { src: `/api/galleries/${g.id}/thumb`, loading: "lazy", alt: "", decoding: "async" })),
    fav,
    pct ? el("div", { class: "progress", title: `${g.progress.page + 1}/${g.progress.pages}` }, el("span", { style: `width:${pct}%` })) : null,
    el("div", { class: "body" },
      el("a", { class: "title", href: `#/g/${g.id}`, title: displayTitle(g) }, displayTitle(g)),
      who,
      el("div", { class: "meta" }, meta),
      list && el("div", { class: "tags" }, tagTokens.slice(0, 14).map((t) => tagChip(t))),
      // Grid cards have no tag list; show just the favorite tags the work has.
      !list && favTokens.length > 0 && el("div", { class: "tags fav-tags" }, favTokens.slice(0, 3).map((t) => tagChip(t)))),
  );
}

function grid(items, opts) {
  if (!items.length) return el("div", { class: "empty" }, opts?.empty || "결과가 없습니다");
  return el("div", { class: "grid" + (settings.list_style === "list" ? " list" : "") }, items.map((g) => galleryCard(g, opts)));
}

function pager(page, total, perPage, hashFor) {
  const last = Math.max(1, Math.ceil(total / perPage));
  // Callers pass this straight to replaceChildren(), which would render null as text.
  if (last <= 1) return document.createDocumentFragment();
  const input = el("input", { type: "number", min: 1, max: last, value: page });
  input.addEventListener("change", () => {
    const p = Math.min(last, Math.max(1, parseInt(input.value, 10) || 1));
    go(hashFor(p));
  });
  return el("div", { class: "pager" },
    el("button", { disabled: page <= 1, onclick: () => go(hashFor(1)) }, "«"),
    el("button", { disabled: page <= 1, onclick: () => go(hashFor(page - 1)) }, "이전"),
    input, el("span", { class: "muted" }, `/ ${last}`),
    el("button", { disabled: page >= last, onclick: () => go(hashFor(page + 1)) }, "다음"),
    el("button", { disabled: page >= last, onclick: () => go(hashFor(last)) }, "»"));
}

function loading() {
  $view.replaceChildren(el("div", { class: "loading" }, "불러오는 중…"));
}

function failed(err) {
  $view.replaceChildren(el("div", { class: "err" }, `오류: ${err.message}`, el("div", {}, el("button", { onclick: route }, "다시 시도"))));
}

// ---------- views ----------
const SORTS = [
  ["date_added", "최신 추가순"],
  ["date_published", "발행일순"],
  ["popular_today", "오늘 인기"],
  ["popular_week", "주간 인기"],
  ["popular_month", "월간 인기"],
  ["popular_year", "연간 인기"],
  ["random", "랜덤"],
];

async function viewSearch(params) {
  const q = params.get("q") || "";
  const sort = params.get("sort") || "date_added";
  const page = parseInt(params.get("page") || "1", 10);
  const defaults = params.get("defaults") !== "0";
  $q.value = q;
  setLastSearch({ q, sort, defaults, hash: location.hash || "#/" });
  const hashFor = (p, extra = {}) => searchHash(q, { sort: sort !== "date_added" ? sort : "", page: p > 1 ? p : "", defaults: defaults ? "" : "0", ...extra });

  const sortSel = el("select", { onchange: () => go(searchHash(q, { sort: sortSel.value === "date_added" ? "" : sortSel.value, defaults: defaults ? "" : "0" })) },
    SORTS.map(([v, l]) => el("option", { value: v, selected: v === sort }, l)));
  const defToggle = el("label", { class: "small muted" },
    el("input", { type: "checkbox", checked: defaults, onchange: (e) => go(searchHash(q, { sort: sort !== "date_added" ? sort : "", defaults: e.target.checked ? "" : "0" })) }),
    " 기본 필터");
  const chips = el("div", { class: "query-chips" }, splitTokens(q).map((t) => {
    const rest = splitTokens(q).filter((x) => x !== t).join(" ");
    return el("a", { class: chipClass(t), href: searchHash(rest, { sort: sort !== "date_added" ? sort : "" }), title: "빼기" }, t.replace(/_/g, " "), el("span", { class: "x" }, "×"));
  }));
  const watchBtn = q && el("button", {
    class: "ghost",
    onclick: async () => {
      await api("/api/watches", { method: "POST", body: { query: q } });
      refreshWatchBadge();
      toast("와치리스트에 추가했습니다");
    },
  }, "＋ 와치");
  const info = el("span", { class: "muted small" });
  const head = el("div", { class: "toolbar" }, chips, el("span", { class: "grow" }), info, defToggle, sortSel, watchBtn);
  $view.replaceChildren(head, el("div", { class: "loading" }, "검색 중…"));

  const per = settings.per_page || 24;
  const res = await api(`/api/search${qs({ q, sort, page, per_page: per, defaults: defaults ? "" : "false" })}`);
  info.textContent = `${res.total.toLocaleString()}개`;
  if (defaults && res.query && res.query !== q.trim()) info.title = `적용된 검색: ${res.query}`;
  $view.replaceChildren(head, grid(res.items), pager(page, res.total, per, hashFor));
}

async function viewGallery(id) {
  const g = await api(`/api/galleries/${id}`);
  document.title = `${displayTitle(g)} · nentai`;
  const row = (k, values) => values && values.length
    ? el("div", { class: "row" }, el("div", { class: "k" }, k), el("div", { class: "v" }, values))
    : null;
  const favBtn = el("button", {
    onclick: async () => {
      g.favorite = !g.favorite;
      await api(`/api/favorites/${id}`, { method: g.favorite ? "PUT" : "DELETE" });
      favBtn.textContent = g.favorite ? "★ 즐겨찾기됨" : "☆ 즐겨찾기";
    },
  }, g.favorite ? "★ 즐겨찾기됨" : "☆ 즐겨찾기");
  const prog = g.progress && g.progress.page > 0 && g.progress.page < g.pages - 1 ? g.progress.page : null;
  const thumbs = el("div", { class: "thumbs" }, g.files.map((_, i) =>
    el("a", { href: `#/r/${id}${qs({ p: i + 1 })}` },
      el("img", { src: `/api/galleries/${id}/pages/${i}/thumb`, loading: "lazy", alt: "" }),
      el("span", {}, i + 1))));
  const related = el("section", {});
  const trBox = el("div", { class: "translate" });
  $view.replaceChildren(
    el("div", { class: "detail" },
      el("div", { class: "cover" }, el("a", { href: `#/r/${id}` }, el("img", { src: `/api/galleries/${id}/thumb`, alt: "" }))),
      el("div", {},
        lastSearch && el("a", { class: "backlink", href: lastSearch.hash },
          "← 검색 결과", lastSearch.q ? el("span", { class: "muted" }, ` · ${lastSearch.q.replace(/_/g, " ")}`) : null),
        el("h1", {}, displayTitle(g)),
        el("h2", {}, settings.japanese_titles ? g.title : g.japanese_title || ""),
        row("작가", g.artists.map((a) => tagChip(tokenFor("artist", a), a))),
        row("그룹", g.groups.map((a) => tagChip(tokenFor("group", a), a))),
        row("유형", [tagChip(tokenFor("type", g.type.replace(/ /g, "")), TYPE_KO[g.type.replace(/ /g, "")] || g.type)]),
        row("언어", g.language ? [tagChip(tokenFor("language", g.language), LANG_KO[g.language] || g.language)] : []),
        row("원작", g.series.map((a) => tagChip(tokenFor("series", a), a))),
        row("캐릭터", g.characters.map((a) => tagChip(tokenFor("character", a), a))),
        row("태그", favFirst(g.tags.map(galleryTagToken)).map((t) => tagChip(t, t.replace(/^tag:/, "").replace(/_/g, " ")))),
        row("다른 언어", g.languages.filter((l) => l.id !== String(id)).map((l) => el("a", { class: "chip", href: `#/g/${l.id}` }, LANG_KO[l.name] || l.name))),
        row("정보", [el("span", { class: "muted" }, `${g.pages}페이지 · ${(g.date || "").slice(0, 10)} · #${id}`)]),
        el("div", { class: "actions" },
          el("a", { href: `#/r/${id}` }, el("button", { class: "primary" }, "처음부터 읽기")),
          prog !== null && el("a", { href: `#/r/${id}${qs({ p: prog + 1 })}` }, el("button", {}, `이어 읽기 (${prog + 1}p)`)),
          favBtn,
          el("a", { href: `https://hitomi.la/galleries/${id}.html`, target: "_blank", rel: "noreferrer noopener" }, el("button", { class: "ghost" }, "원본 사이트"))),
        trBox,
      )),
    el("section", {}, el("h3", {}, "페이지"), thumbs),
    related,
  );
  translatePanel(id, g, trBox);
  if (g.related && g.related.length) {
    api(`/api/galleries${qs({ ids: g.related.slice(0, 12).join(",") })}`).then((items) => {
      related.replaceChildren(el("h3", {}, "관련 작품"), grid(items));
    }).catch(() => {});
  }
}

// ---------- translation ----------
function trProgress(job) {
  if (job.status === "queued") return job.queue_ahead ? `번역 대기 중 (앞에 ${job.queue_ahead}개)` : "번역 대기 중";
  if (job.status === "running") {
    return job.ocr_done < job.pages
      ? `번역 중 · 글자 인식 ${job.ocr_done}/${job.pages} · 번역 ${job.tr_done}/${job.pages}`
      : `번역 중 · ${job.tr_done}/${job.pages}페이지`;
  }
  if (job.status === "done") return `번역 완료 · ${job.pages}페이지`;
  if (job.status === "failed") return `번역 멈춤 (${job.tr_done}/${job.pages}페이지): ${job.error || "오류"}`;
  return job.status;
}

function translatePanel(id, g, box) {
  let timer = null;
  let alive = true;
  cleanup.push(() => { alive = false; clearTimeout(timer); });
  const call = async (method, body) => {
    try { draw(await api(`/api/galleries/${id}/translation`, { method, body })); }
    catch (e) { toast(e.message); }
  };
  const draw = (t) => {
    if (!alive) return;
    clearTimeout(timer);
    const job = t.job;
    if (!t.enabled || (!job && g.language !== "japanese")) { box.replaceChildren(); return; }
    if (t.restricted) {
      box.replaceChildren(el("span", { class: "muted" }, "이 작품은 번역할 수 없습니다 (연령 관련 태그)"));
      return;
    }
    if (!job) {
      box.replaceChildren(el("button", { onclick: () => call("POST", { redo: false }) }, "한국어로 번역"),
        el("span", { class: "muted" }, "대사를 인식해 번역문을 그림 위에 띄웁니다. 시간이 꽤 걸립니다."));
      return;
    }
    const active = job.status === "queued" || job.status === "running";
    const del = el("button", { class: "ghost", onclick: () => {
      if (active || confirm("저장된 번역을 지울까요?")) call("DELETE");
    } }, active ? "취소" : "번역 삭제");
    box.replaceChildren(...[
      el("span", { class: job.status === "failed" ? "err" : "muted" }, trProgress(job)),
      job.tr_done > 0 && el("a", { href: `#/r/${id}` }, el("button", {}, "번역 보며 읽기")),
      job.status === "failed" && el("button", { onclick: () => call("POST", { redo: false }) }, "이어서 번역"),
      job.status === "done" && el("button", { class: "ghost", onclick: () => {
        if (confirm("번역만 다시 할까요? (글자 인식 결과는 그대로 씁니다)")) call("POST", { redo: true });
      } }, "다시 번역"),
      del].filter(Boolean));
    if (active) timer = setTimeout(() => api(`/api/galleries/${id}/translation`).then(draw).catch(() => {}), 5000);
  };
  api(`/api/galleries/${id}/translation`).then(draw).catch(() => {});
}

const TR_MODES = [["overlay", "번역 말풍선"], ["subs", "번역 자막"], ["off", "번역 끔"]];

// Translated text over (or under) the page images. The images are never changed; each page gets a
// layer whose boxes follow the image's rendered size.
function readerTranslation(id, ctx) {
  const state = { pages: null, job: null, mode: "overlay", views: new Set(), shown: [], timer: null, alive: true };
  try { state.mode = localStorage.getItem("nentai.trMode") || "overlay"; } catch {}
  const btn = el("button", { hidden: true, title: "번역 표시 방식" });
  const panel = el("div", { class: "subs-panel", hidden: true });
  const label = () => {
    const name = (TR_MODES.find(([v]) => v === state.mode) || TR_MODES[0])[1];
    const j = state.job;
    btn.textContent = j && (j.status === "running" || j.status === "queued") ? `${name} (${j.tr_done}/${j.pages})` : name;
  };
  btn.addEventListener("click", () => {
    const i = TR_MODES.findIndex(([v]) => v === state.mode);
    state.mode = TR_MODES[(i + 1) % TR_MODES.length][0];
    try { localStorage.setItem("nentai.trMode", state.mode); } catch {}
    label();
    refresh();
  });

  function place(v) {
    const items = state.mode !== "off" && state.pages && state.pages[v.i];
    const lines = items ? items.filter((it) => it.ko) : [];
    // subtitles under the page (vertical mode)
    if (state.mode === "subs" && lines.length && v.inline) {
      if (!v.subs) { v.subs = el("div", { class: "subs" }); v.host.append(v.subs); }
      v.subs.replaceChildren(...lines.map((it) => el("p", {}, it.ko)));
    } else if (v.subs) { v.subs.remove(); v.subs = null; }
    // bubbles over the image
    const img = v.img;
    if (state.mode !== "overlay" || !lines.length || !img.isConnected || !img.naturalWidth) {
      if (v.layer) { v.layer.remove(); v.layer = null; }
      return;
    }
    const ir = img.getBoundingClientRect();
    const hr = v.host.getBoundingClientRect();
    if (!ir.width || !ir.height) return;
    let cw = ir.width, ch = ir.height, ox = 0, oy = 0;
    const cs = getComputedStyle(img);
    if (cs.objectFit === "contain") {
      const k = Math.min(ir.width / img.naturalWidth, ir.height / img.naturalHeight);
      cw = img.naturalWidth * k;
      ch = img.naturalHeight * k;
      const [px, py] = cs.objectPosition.split(" ").map((x) => (x.endsWith("%") ? parseFloat(x) / 100 : 0.5));
      ox = (ir.width - cw) * (px ?? 0.5);
      oy = (ir.height - ch) * (py ?? 0.5);
    }
    if (!v.layer) { v.layer = el("div", { class: "tr-layer" }); v.host.append(v.layer); }
    const L = v.layer;
    L.style.left = `${ir.left - hr.left + ox}px`;
    L.style.top = `${ir.top - hr.top + oy}px`;
    L.style.width = `${cw}px`;
    L.style.height = `${ch}px`;
    const f = Math.max(11, Math.min(22, cw * 0.028));
    L.replaceChildren(...lines.map((it) => {
      const [x0, y0, x1, y1] = it.box;
      const bw = (x1 - x0) * cw, bh = (y1 - y0) * ch;
      const n = [...it.ko].length;
      // Korean runs horizontally, so a tall vertical balloon gets a wider, shorter box.
      const need = Math.sqrt(n * 1.4) * f * 1.6;
      const w = Math.min(cw * 0.5, Math.max(bw, need, f * 3));
      const cx = Math.min(cw - w / 2, Math.max(w / 2, ((x0 + x1) / 2) * cw));
      return el("div", { class: "bubble", style: `left:${cx}px;top:${((y0 + y1) / 2) * ch}px;width:${w}px;font-size:${f}px` }, it.ko);
    }));
  }

  function attach(img, i, host, inline) {
    const v = { img, i, host, inline, layer: null, subs: null, ro: null };
    state.views.add(v);
    const go = () => place(v);
    img.addEventListener("load", go);
    v.ro = new ResizeObserver(go);
    v.ro.observe(img);
    if (img.complete) go();
  }

  function detachAll() {
    for (const v of state.views) {
      v.ro.disconnect();
      v.layer?.remove();
      v.subs?.remove();
    }
    state.views.clear();
  }

  function drawPanel() {
    const lines = state.mode === "subs" && !ctx.vertical() && state.pages
      ? state.shown.flatMap((i) => (state.pages[i] || []).filter((it) => it.ko)) : [];
    panel.hidden = !lines.length;
    panel.replaceChildren(...lines.map((it) => el("p", {}, it.ko)));
  }

  function refresh() {
    for (const v of state.views) place(v);
    drawPanel();
  }

  async function load() {
    try {
      const t = await api(`/api/galleries/${id}/translation?items=1`);
      if (!state.alive) return;
      state.job = t.job;
      state.pages = t.pages || null;
      btn.hidden = !t.job;
      label();
      refresh();
      if (t.job && (t.job.status === "running" || t.job.status === "queued")) state.timer = setTimeout(load, 15000);
    } catch {}
  }

  return {
    btn, panel, attach, detachAll, load,
    show(pages) { state.shown = pages; drawPanel(); },
    stop() { state.alive = false; clearTimeout(state.timer); detachAll(); },
  };
}

async function viewFavorites(params) {
  const page = parseInt(params.get("page") || "1", 10);
  const per = settings.per_page || 24;
  const [res, tags] = await Promise.all([
    api(`/api/favorites${qs({ page, per_page: per })}`),
    api("/api/favorite-tags"),
  ]);
  window.__favTags = tags;
  const tagRow = el("div", { class: "query-chips" }, tags.length ? tags.map((t) => tagChip(t)) : el("span", { class: "muted small" }, "태그를 눌러 즐겨찾기 태그를 추가할 수 있습니다"));
  const artists = tags.filter((t) => t.startsWith("artist:") || t.startsWith("group:"));
  $view.replaceChildren(
    el("div", { class: "panel" }, el("h3", {}, "즐겨찾기 태그"), tagRow,
      artists.length > 1 && el("p", { class: "hint" }, el("a", { href: searchHash(artists.join("|")) }, "즐겨찾는 작가·그룹 전체의 신작 보기 →"))),
    el("div", { class: "toolbar" }, el("strong", {}, "즐겨찾기 작품"), el("span", { class: "muted small" }, `${res.total}개`)),
    grid(res.items, { empty: "아직 즐겨찾기한 작품이 없습니다" }),
    pager(page, res.total, per, (p) => "#/favorites" + qs({ page: p > 1 ? p : "" })),
  );
}

async function viewHistory(params) {
  const page = parseInt(params.get("page") || "1", 10);
  const per = settings.per_page || 24;
  const res = await api(`/api/history${qs({ page, per_page: per })}`);
  $view.replaceChildren(
    el("div", { class: "toolbar" }, el("strong", {}, "읽은 기록"), el("span", { class: "muted small" }, `${res.total}개`), el("span", { class: "grow" }),
      res.total > 0 && el("button", {
        class: "ghost",
        onclick: async () => {
          if (!confirm("읽은 기록을 모두 지울까요?")) return;
          await api("/api/history", { method: "DELETE" });
          route();
        },
      }, "기록 모두 지우기")),
    grid(res.items, { empty: "읽은 기록이 없습니다" }),
    pager(page, res.total, per, (p) => "#/history" + qs({ page: p > 1 ? p : "" })),
  );
}

function fmtTime(ts) {
  if (!ts) return "아직 확인 안 함";
  const d = new Date(ts * 1000);
  return d.toLocaleString("ko-KR", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

async function viewWatch() {
  const watches = await api("/api/watches");
  const input = el("input", { type: "text", placeholder: "예: artist:abc  또는  female:glasses language:korean", style: "flex:1;min-width:220px" });
  const add = el("form", {
    class: "field",
    onsubmit: async (e) => {
      e.preventDefault();
      if (!input.value.trim()) return;
      add.querySelector("button").disabled = true;
      try {
        await api("/api/watches", { method: "POST", body: { query: input.value.trim() } });
      } finally {
        route();
      }
    },
  }, input, el("button", { class: "primary" }, "추가"));
  const checkAll = el("button", {
    onclick: async () => {
      checkAll.disabled = true;
      checkAll.textContent = "확인 중…";
      await api("/api/watches/check", { method: "POST", body: {} });
      route();
    },
  }, "모두 지금 확인");
  const rows = watches.map((w) => el("div", { class: "watch" },
    el("a", { class: "q", href: searchHash(w.query) }, w.query),
    w.new_count > 0 && el("a", { class: "new", href: "#/watch/new" + qs({ query: w.query }) }, `새 ${w.new_count}`),
    el("span", { class: "muted small", title: w.error || "" }, (w.error ? "⚠ " : "") + fmtTime(w.checked_at)),
    el("button", { class: "ghost", onclick: async (e) => { e.target.disabled = true; await api("/api/watches/check", { method: "POST", body: { query: w.query } }); route(); } }, "확인"),
    el("button", { class: "ghost", onclick: async () => { if (!confirm(`'${w.query}' 와치를 지울까요?`)) return; await api(`/api/watches${qs({ query: w.query })}`, { method: "DELETE" }); route(); } }, "삭제")));
  $view.replaceChildren(
    el("div", { class: "panel" }, el("h3", {}, "와치 추가"), add,
      el("p", { class: "hint" }, `검색어를 등록하면 ${settings.watch_interval_hours || 0}시간마다 새 작품을 확인합니다. 기본 필터(언어·차단 태그)가 함께 적용됩니다. 처음 등록할 때는 기존 작품을 기준으로만 기억합니다.`)),
    el("div", { class: "panel" },
      el("div", { class: "toolbar" }, el("h3", { style: "margin:0" }, `와치리스트 (${watches.length})`), el("span", { class: "grow" }), watches.length > 0 && checkAll),
      watches.length ? rows : el("div", { class: "muted" }, "등록된 와치가 없습니다")),
  );
  refreshWatchBadge(watches);
}

async function viewWatchNew(params) {
  const query = params.get("query") || "";
  const page = parseInt(params.get("page") || "1", 10);
  const per = settings.per_page || 24;
  const res = await api(`/api/watches/new${qs({ query, page, per_page: per })}`);
  $view.replaceChildren(
    el("div", { class: "toolbar" },
      el("a", { href: "#/watch" }, el("button", { class: "ghost" }, "← 와치리스트")),
      el("strong", {}, query), el("span", { class: "muted small" }, `새 작품 ${res.total}개`), el("span", { class: "grow" }),
      el("button", {
        onclick: async () => {
          await api("/api/watches/seen", { method: "POST", body: { query } });
          go("#/watch");
        },
      }, "모두 확인함으로 표시")),
    grid(res.items, { empty: "새 작품이 없습니다" }),
    pager(page, res.total, per, (p) => "#/watch/new" + qs({ query, page: p > 1 ? p : "" })),
  );
}

function tagBox(values, onChange, placeholder) {
  const box = el("div", { class: "tagbox" });
  const render = () => {
    const input = el("input", {
      type: "text",
      placeholder,
      onkeydown: (e) => {
        if (e.key === "Enter" || e.key === ",") {
          e.preventDefault();
          const v = input.value.trim().replace(/ /g, "_").toLowerCase();
          if (v && !values.includes(v)) {
            values.push(v);
            onChange(values);
          }
          render();
          box.querySelector("input").focus();
        }
      },
    });
    box.replaceChildren(...values.map((v) => el("span", {
      class: chipClass(v),
      onclick: () => { values.splice(values.indexOf(v), 1); onChange(values); render(); },
      title: "눌러서 삭제",
    }, v.replace(/_/g, " "), el("span", { class: "x" }, "×"))), input);
  };
  render();
  return box;
}

async function viewSettings() {
  settings = await api("/api/settings");
  const save = async (patch) => {
    settings = await api("/api/settings", { method: "PUT", body: patch });
    toast("저장했습니다");
  };
  const history = await api("/api/search-history");
  const langs = [...settings.languages];
  const quickLang = ["korean", "japanese", "english", "chinese"].map((l) => el("button", {
    class: "ghost",
    onclick: () => { if (!langs.includes(l)) { langs.push(l); save({ languages: langs }).then(route); } },
  }, `+ ${LANG_KO[l]}`));
  const select = (key, options) => el("select", { onchange: (e) => save({ [key]: e.target.value }) },
    options.map(([v, l]) => el("option", { value: v, selected: settings[key] === v }, l)));
  const number = (key, min, max) => el("input", { type: "number", min, max, value: settings[key], style: "width:90px", onchange: (e) => save({ [key]: parseInt(e.target.value, 10) }) });
  $view.replaceChildren(
    el("div", { class: "panel" }, el("h3", {}, "기본 필터"),
      el("div", { class: "field" }, el("label", {}, "언어"), tagBox(langs, (v) => save({ languages: v }), "language 이름 입력 후 Enter"), ...quickLang),
      el("div", { class: "field" }, el("label", {}, "차단 태그"), tagBox([...settings.banned_tags], (v) => save({ banned_tags: v }), "예: male:yaoi, tag:guro")),
      el("p", { class: "hint" }, "검색과 와치리스트에 항상 적용됩니다. 여러 언어는 OR, 차단 태그는 제외로 처리됩니다. 검색 화면의 '기본 필터' 체크를 끄면 잠시 무시할 수 있습니다.")),
    el("div", { class: "panel" }, el("h3", {}, "화면"),
      el("div", { class: "field" }, el("label", {}, "제목"), el("label", { style: "min-width:0" }, el("input", { type: "checkbox", checked: settings.japanese_titles, onchange: (e) => save({ japanese_titles: e.target.checked }) }), " 일본어 제목 우선")),
      el("div", { class: "field" }, el("label", {}, "목록 형태"), select("list_style", [["grid", "격자"], ["list", "목록(태그 표시)"]])),
      el("div", { class: "field" }, el("label", {}, "페이지당 개수"), number("per_page", 6, 100))),
    el("div", { class: "panel" }, el("h3", {}, "리더 기본값"),
      el("div", { class: "field" }, el("label", {}, "보기 방식"), select("reader_mode", READER_MODES)),
      el("div", { class: "field" }, el("label", {}, "넘김 방향"), select("reader_direction", [["ltr", "왼쪽 → 오른쪽"], ["rtl", "오른쪽 → 왼쪽 (일본식)"]])),
      el("div", { class: "field" }, el("label", {}, "맞춤"), select("reader_fit", READER_FITS))),
    el("div", { class: "panel" }, el("h3", {}, "와치리스트"),
      el("div", { class: "field" }, el("label", {}, "확인 주기(시간)"), number("watch_interval_hours", 0, 168)),
      el("p", { class: "hint" }, "0이면 자동 확인을 끕니다.")),
    el("div", { class: "panel" }, el("h3", {}, "검색 기록"),
      el("div", { class: "query-chips" }, history.length ? history.map((h) => el("a", { class: "chip", href: searchHash(h) }, h)) : el("span", { class: "muted" }, "없음")),
      history.length > 0 && el("p", {}, el("button", { class: "ghost", onclick: async () => { await api("/api/search-history", { method: "DELETE" }); route(); } }, "검색 기록 지우기"))),
  );
}

// ---------- reader ----------
const READER_MODES = [["vertical", "세로 스크롤"], ["single", "한 장씩"], ["spread", "두 장씩"]];
const READER_FITS = [["screen", "화면 맞춤"], ["width", "너비 맞춤"], ["height", "높이 맞춤"], ["original", "원본 크기"]];

async function viewReader(id, params) {
  const g = await api(`/api/galleries/${id}`);
  document.title = `${displayTitle(g)} · nentai`;
  document.body.classList.add("reading");
  const total = g.pages;
  let index = Math.min(total - 1, Math.max(0, (parseInt(params.get("p") || "1", 10) || 1) - 1));
  let mode = settings.reader_mode || "vertical";
  let dir = settings.reader_direction || "ltr";
  let fit = settings.reader_fit || "width";
  const src = (i, bust) => `/api/galleries/${id}/pages/${i}${bust ? `?r=${bust}` : ""}`;

  const root = el("div", { class: "reader" });
  const slider = el("input", { type: "range", min: 1, max: total, value: index + 1 });
  const num = el("span", { class: "num" });
  const modeSel = el("select", {}, READER_MODES.map(([v, l]) => el("option", { value: v, selected: v === mode }, l)));
  const fitSel = el("select", {}, READER_FITS.map(([v, l]) => el("option", { value: v, selected: v === fit }, l)));
  const dirBtn = el("button", { title: "넘김 방향" });
  const trn = readerTranslation(id, { vertical: () => mode === "vertical" });
  const top = el("div", { class: "bar top" },
    el("button", { onclick: () => go(`#/g/${id}`) }, "←"),
    el("span", { class: "title" }, displayTitle(g)), trn.btn, modeSel, fitSel, dirBtn);
  const bottom = el("div", { class: "bar bottom" }, num, slider);
  const body = el("div", { class: "rbody" });
  root.append(top, body, trn.panel, bottom);
  $view.replaceChildren(root);

  let saveTimer = null;
  const saveProgress = () => {
    clearTimeout(saveTimer);
    saveTimer = setTimeout(() => api(`/api/galleries/${id}/progress`, { method: "PUT", body: { page: index, pages: total } }).catch(() => {}), 800);
  };
  const updateChrome = () => {
    num.textContent = `${index + 1} / ${total}`;
    slider.value = index + 1;
    dirBtn.textContent = dir === "rtl" ? "←방향" : "방향→";
    const h = `#/r/${id}${qs({ p: index > 0 ? index + 1 : "" })}`;
    if (location.hash !== h) history.replaceState(null, "", h);
  };
  const toggleChrome = () => root.classList.toggle("chrome-hidden");

  // Paged modes: have the browser fetch the next few pages and the one before, so turning
  // either way shows a ready image. The server reads further ahead into its own cache.
  const preload = new Map();
  const WARM_AHEAD = 6;
  const warm = (first, last) => {
    for (let i = Math.max(0, first - 1); i < Math.min(total, last + 1 + WARM_AHEAD); i++) {
      if (!preload.has(i)) {
        const im = new Image();
        im.src = src(i);
        preload.set(i, im);
      }
    }
  };

  function pageImg(i, onload) {
    const img = el("img", { alt: `${i + 1}`, decoding: "async" });
    let tries = 0;
    img.addEventListener("error", () => {
      tries++;
      if (tries <= 2) setTimeout(() => (img.src = src(i, tries)), 800 * tries);
      else {
        const ph = el("div", { class: "ph", style: `aspect-ratio:${g.files[i].w}/${g.files[i].h}` },
          `${i + 1}페이지를 불러오지 못했습니다`,
          el("button", { onclick: (e) => { e.stopPropagation(); tries = 0; ph.replaceWith(img); img.src = src(i, Date.now()); } }, "다시"));
        img.replaceWith(ph);
      }
    });
    if (onload) img.addEventListener("load", onload);
    return img;
  }

  let teardown = () => {};

  function renderVertical() {
    root.className = `reader vertical fit-${fit}`;
    const pages = el("div", { class: "pages" });
    const imgs = [];
    for (let i = 0; i < total; i++) {
      const f = g.files[i];
      const img = pageImg(i);
      img.style.aspectRatio = `${f.w}/${f.h}`;
      img.style.setProperty("--ar", f.h ? f.w / f.h : 0.7);
      img.dataset.i = i;
      imgs.push(img);
      const pageDiv = el("div", { class: "page", dataset: { i } }, img);
      pages.append(pageDiv);
      trn.attach(img, i, pageDiv, true);
    }
    body.replaceChildren(pages);
    const loader = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (e.isIntersecting) {
          const img = e.target.querySelector("img");
          if (img && !img.src) img.src = src(+e.target.dataset.i);
        }
      }
    }, { rootMargin: "200% 0px" });
    const tracker = new IntersectionObserver((entries) => {
      for (const e of entries) {
        if (e.isIntersecting) {
          index = +e.target.dataset.i;
          updateChrome();
          saveProgress();
        }
      }
    }, { rootMargin: "-50% 0px -50% 0px" });
    pages.querySelectorAll(".page").forEach((p) => { loader.observe(p); tracker.observe(p); });
    const onClick = (e) => { if (!e.target.closest(".bar")) toggleChrome(); };
    pages.addEventListener("click", onClick);
    requestAnimationFrame(() => pages.children[index]?.scrollIntoView({ block: "start" }));
    teardown = () => { loader.disconnect(); tracker.disconnect(); };
  }

  function spreadGroups() {
    const groups = [[0]];
    for (let i = 1; i < total; i += 2) groups.push(i + 1 < total ? [i, i + 1] : [i]);
    return groups;
  }

  function renderPaged() {
    const spread = mode === "spread";
    root.className = `reader paged fit-${fit} ${dir}` + (spread ? " spread" : "");
    const stage = el("div", { class: "stage" });
    const overlay = el("div", { class: "tr-host" });
    body.replaceChildren(stage, overlay);
    window.scrollTo(0, 0);
    const groups = spread ? spreadGroups() : null;
    const groupOf = (i) => (spread ? groups.findIndex((gr) => gr.includes(i)) : i);
    const show = (i) => {
      index = Math.min(total - 1, Math.max(0, i));
      const pagesToShow = spread ? groups[groupOf(index)] : [index];
      const imgs = pagesToShow.map((p) => { const im = pageImg(p); im.src = src(p); return im; });
      trn.detachAll();
      stage.replaceChildren(...imgs);
      imgs.forEach((im, k) => trn.attach(im, pagesToShow[k], overlay, false));
      trn.show(pagesToShow);
      if (fit === "width") window.scrollTo(0, 0);
      updateChrome();
      saveProgress();
      warm(pagesToShow[0], pagesToShow[pagesToShow.length - 1]);
    };
    const step = (delta) => {
      if (spread) {
        const gi = groupOf(index) + delta;
        if (gi >= 0 && gi < groups.length) show(groups[gi][0]);
      } else {
        show(index + delta);
      }
    };
    const forward = () => step(1);
    const back = () => step(-1);
    const onClick = (e) => {
      if (e.target.closest(".bar") || e.target.closest("button")) return;
      const x = e.clientX / innerWidth;
      if (x < 0.33) (dir === "rtl" ? forward : back)();
      else if (x > 0.67) (dir === "rtl" ? back : forward)();
      else toggleChrome();
    };
    const onKey = (e) => {
      if (e.target.tagName === "INPUT" || e.target.tagName === "SELECT") return;
      if (e.key === "ArrowRight") (dir === "rtl" ? back : forward)();
      else if (e.key === "ArrowLeft") (dir === "rtl" ? forward : back)();
      else if (e.key === " " || e.key === "PageDown" || e.key === "ArrowDown" && fit !== "width") { e.preventDefault(); forward(); }
      else if (e.key === "PageUp" || e.key === "ArrowUp" && fit !== "width") { e.preventDefault(); back(); }
      else return;
    };
    let sx = null, sy = null;
    const onTouchStart = (e) => { if (e.touches.length === 1) { sx = e.touches[0].clientX; sy = e.touches[0].clientY; } else sx = null; };
    const onTouchEnd = (e) => {
      if (sx === null) return;
      const dx = e.changedTouches[0].clientX - sx, dy = e.changedTouches[0].clientY - sy;
      sx = null;
      if (Math.abs(dx) > 60 && Math.abs(dx) > Math.abs(dy) * 1.5 && (!window.visualViewport || visualViewport.scale <= 1.01)) {
        if (dx < 0) (dir === "rtl" ? back : forward)();
        else (dir === "rtl" ? forward : back)();
      }
    };
    stage.addEventListener("click", onClick);
    stage.addEventListener("touchstart", onTouchStart, { passive: true });
    stage.addEventListener("touchend", onTouchEnd);
    document.addEventListener("keydown", onKey);
    root.showPage = show;
    show(index);
    teardown = () => document.removeEventListener("keydown", onKey);
  }

  const render = () => {
    teardown();
    trn.detachAll();
    trn.show([]);
    root.showPage = null;
    if (mode === "vertical") renderVertical();
    else renderPaged();
    updateChrome();
  };
  const remember = (patch) => {
    Object.assign(settings, patch);
    api("/api/settings", { method: "PUT", body: patch }).catch(() => {});
  };
  modeSel.addEventListener("change", () => { mode = modeSel.value; remember({ reader_mode: mode }); render(); });
  fitSel.addEventListener("change", () => { fit = fitSel.value; remember({ reader_fit: fit }); render(); });
  dirBtn.addEventListener("click", () => { dir = dir === "rtl" ? "ltr" : "rtl"; remember({ reader_direction: dir }); render(); });
  slider.addEventListener("input", () => { num.textContent = `${slider.value} / ${total}`; });
  slider.addEventListener("change", () => {
    const i = parseInt(slider.value, 10) - 1;
    if (root.showPage) root.showPage(i);
    else { index = i; body.querySelectorAll(".page")[i]?.scrollIntoView({ block: "start" }); }
  });
  const onEsc = (e) => { if (e.key === "Escape") go(`#/g/${id}`); };
  document.addEventListener("keydown", onEsc);
  cleanup.push(() => {
    teardown();
    trn.stop();
    document.removeEventListener("keydown", onEsc);
    document.body.classList.remove("reading");
    clearTimeout(saveTimer);
    api(`/api/galleries/${id}/progress`, { method: "PUT", body: { page: index, pages: total } }).catch(() => {});
  });
  render();
  trn.load();
}

// ---------- search box ----------
let sugTimer = null;
let sugItems = [];
let sugActive = -1;
let sugReq = 0;

function currentToken() {
  const v = $q.value;
  const start = v.lastIndexOf(" ", ($q.selectionStart ?? v.length) - 1) + 1;
  let token = v.slice(start, $q.selectionStart ?? v.length);
  let prefix = "";
  if (token.startsWith("-")) { prefix = "-"; token = token.slice(1); }
  const bar = token.lastIndexOf("|");
  if (bar >= 0) { prefix += token.slice(0, bar + 1); token = token.slice(bar + 1); }
  return { start, prefix, token };
}

function showSuggest(items, onPick) {
  sugItems = items;
  sugActive = -1;
  if (!items.length) { $suggest.hidden = true; return; }
  $suggest.replaceChildren(...items.map((it, i) => el("li", {
    onmousedown: (e) => { e.preventDefault(); onPick(it); },
    dataset: { i },
    class: it.fav ? "ftag" : "",
  }, it.fav ? el("span", { class: "star" }, "★") : null, it.ns ? el("span", { class: "ns" }, it.ns) : null, el("span", {}, it.label.replace(/_/g, " ")), it.count != null ? el("span", { class: "count" }, it.count.toLocaleString()) : null)));
  $suggest.hidden = false;
}

function pickSuggestion(it) {
  if (it.history) {
    $q.value = it.label;
    $suggest.hidden = true;
    go(searchHash(it.label));
    return;
  }
  const { start, prefix } = currentToken();
  const end = $q.selectionStart ?? $q.value.length;
  const rest = $q.value.slice(end).replace(/^\S*/, "");
  const ins = prefix + tokenFor(it.ns || null, it.label);
  $q.value = $q.value.slice(0, start) + ins + " " + rest.trimStart();
  const pos = start + ins.length + 1;
  $q.setSelectionRange(pos, pos);
  $suggest.hidden = true;
  $q.focus();
}

$q.addEventListener("input", () => {
  clearTimeout(sugTimer);
  const { token } = currentToken();
  if (token.replace(/^[a-z]+:/, "").length < 1) {
    $suggest.hidden = true;
    return;
  }
  sugTimer = setTimeout(async () => {
    const req = ++sugReq;
    try {
      const res = await api(`/api/suggest${qs({ q: token })}`);
      if (req !== sugReq) return;
      showSuggest(res.map((s) => ({ ns: s.ns, label: s.tag, count: s.count, fav: isFavTag(tokenFor(s.ns || null, s.tag)) }))
        .sort((a, b) => (b.fav ? 1 : 0) - (a.fav ? 1 : 0)), pickSuggestion);
    } catch { /* ignore */ }
  }, 180);
});

$q.addEventListener("focus", async () => {
  if ($q.value.trim()) return;
  try {
    const hist = await api("/api/search-history");
    if (!$q.value.trim() && document.activeElement === $q) {
      // Like Pupil's empty query editor: favorite tags to pick first, then recent searches.
      const favs = (window.__favTags || []).map((t) => {
        const k = t.indexOf(":");
        return k > 0 ? { ns: t.slice(0, k), label: t.slice(k + 1), fav: true } : { label: t, fav: true };
      });
      showSuggest([...favs, ...hist.slice(0, 12).map((h) => ({ label: h, history: true }))], pickSuggestion);
    }
  } catch {}
});
$q.addEventListener("blur", () => setTimeout(() => ($suggest.hidden = true), 100));
$q.addEventListener("keydown", (e) => {
  if ($suggest.hidden || !sugItems.length) return;
  if (e.key === "ArrowDown" || e.key === "ArrowUp") {
    e.preventDefault();
    sugActive = (sugActive + (e.key === "ArrowDown" ? 1 : -1) + sugItems.length) % sugItems.length;
    [...$suggest.children].forEach((li, i) => li.classList.toggle("active", i === sugActive));
    $suggest.children[sugActive]?.scrollIntoView({ block: "nearest" });
  } else if ((e.key === "Enter" || e.key === "Tab") && sugActive >= 0) {
    e.preventDefault();
    pickSuggestion(sugItems[sugActive]);
  } else if (e.key === "Escape") {
    $suggest.hidden = true;
  }
});
document.getElementById("searchform").addEventListener("submit", (e) => {
  e.preventDefault();
  $suggest.hidden = true;
  $q.blur();
  const { sort } = searchExtra(currentSearch());
  go(searchHash($q.value.trim(), { sort }));
});

// ---------- watch badge ----------
async function refreshWatchBadge(list) {
  try {
    const watches = list || (await api("/api/watches"));
    const n = watches.reduce((a, w) => a + w.new_count, 0);
    const b = document.getElementById("watchbadge");
    b.hidden = n === 0;
    b.textContent = n > 99 ? "99+" : n;
  } catch {}
}

// ---------- router ----------
async function route() {
  closeMenu();
  for (const fn of cleanup.splice(0)) {
    try { fn(); } catch {}
  }
  const [path, query] = (location.hash.slice(1) || "/").split("?");
  const params = new URLSearchParams(query || "");
  const parts = path.split("/").filter(Boolean);
  const section = parts[0] || "search";
  document.querySelectorAll("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.nav === (section === "g" || section === "r" ? "" : section)));
  document.title = "nentai";
  if (section === "g" || section === "r") $q.value = lastSearch?.q || "";
  else if (section !== "search") {
    $q.value = "";
    setLastSearch(null);
  }
  window.scrollTo(0, 0);
  loading();
  try {
    if (section === "search") await viewSearch(params);
    else if (section === "g") await viewGallery(parseInt(parts[1], 10));
    else if (section === "r") await viewReader(parseInt(parts[1], 10), params);
    else if (section === "favorites") await viewFavorites(params);
    else if (section === "history") await viewHistory(params);
    else if (section === "watch" && parts[1] === "new") await viewWatchNew(params);
    else if (section === "watch") await viewWatch();
    else if (section === "settings") await viewSettings();
    else $view.replaceChildren(el("div", { class: "empty" }, "없는 페이지입니다"));
  } catch (err) {
    failed(err);
  }
}

window.addEventListener("hashchange", route);
(async () => {
  try {
    settings = await api("/api/settings");
    window.__favTags = await api("/api/favorite-tags");
  } catch (err) {
    failed(err);
    return;
  }
  refreshWatchBadge();
  setInterval(refreshWatchBadge, 10 * 60 * 1000);
  route();
})();

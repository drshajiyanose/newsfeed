// The phone app. It fetches one locked file, opens it with your passphrase, and keeps your ratings on this phone only.
// Story text goes in with textContent only.
"use strict";
const $ = (id) => document.getElementById(id);
const PAGE = 30;
let data = null, view = "foryou", shown = PAGE, query = "", baseline, hiddenAt = 0;

// ---- the key: made once from the passphrase, kept in this phone's IndexedDB as a key that can't be read back ----
function db(mode, fn) {
  return new Promise((ok, no) => {
    const open = indexedDB.open("news", 1);
    open.onupgradeneeded = () => open.result.createObjectStore("k");
    open.onerror = () => no(open.error);
    open.onsuccess = () => {
      const tx = open.result.transaction("k", mode), req = fn(tx.objectStore("k"));
      tx.oncomplete = () => { open.result.close(); ok(req.result); };
      tx.onerror = () => no(tx.error);
    };
  });
}
const bytes = (b64) => Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
async function makeKey(pass, box) {
  const base = await crypto.subtle.importKey("raw", new TextEncoder().encode(pass.normalize("NFC").trim()), "PBKDF2", false, ["deriveKey"]);
  return crypto.subtle.deriveKey({ name: "PBKDF2", hash: "SHA-256", salt: bytes(box.salt), iterations: box.iterations },
    base, { name: "AES-GCM", length: 256 }, false, ["decrypt"]);
}
async function unlock(key, box) {
  const plain = await crypto.subtle.decrypt({ name: "AES-GCM", iv: bytes(box.iv) }, key, bytes(box.data));
  const text = new Response(new Blob([plain]).stream().pipeThrough(new DecompressionStream("gzip")));
  return text.json();
}
async function fetchBox() {
  const r = await fetch("data.json", { cache: "no-store" });
  if (!r.ok) throw new Error("No news yet.");
  return r.json();
}

// ---- what you keep on this phone ----
// Names start with "news." because all your github.io apps share one storage area.
function read(name, fallback) { try { return JSON.parse(localStorage.getItem("news." + name)) ?? fallback; } catch { return fallback; } }
function write(name, value) { try { localStorage.setItem("news." + name, JSON.stringify(value)); } catch { /* storage full or off */ } }
let votes = read("votes", {}), saved = read("saved", {}), seen = read("seen", []);
let prefs = read("prefs", { hidden: [], order: [] });
const STOP = new Set("the and for with from that this after over says will are was has have how new its his her not you".split(" "));
const words = (s) => new Set((s.toLowerCase().match(/[a-z0-9\u0B80-\u0BFF\u0D00-\u0D7F]{3,}/g) || []).filter((w) => !STOP.has(w)));

// Ranking: the order made on GitHub, moved up or down by the words and sources you rated.
function ranked(keys) {
  const score = new Map(), taste = {}, trust = {};
  for (const v of Object.values(votes)) {
    v.words.forEach((w) => (taste[w] = (taste[w] || 0) + v.vote));
    trust[v.source] = (trust[v.source] || 0) + v.vote;
  }
  const list = keys.filter((k) => votes[k]?.vote !== -1).map((k) => data.stories[k]);
  list.forEach((s, i) => {
    let t = 0;
    words(s.title).forEach((w) => (t += Math.sign(taste[w] || 0)));
    const boost = Math.max(-10, Math.min(10, 3 * t + (trust[s.source] || 0)));
    score.set(s.key, i - boost + (seen.includes(s.key) ? 15 : 0));
  });
  return list.sort((a, b) => score.get(a.key) - score.get(b.key));
}

// ---- your topics, what is new, search ----
const groupOf = (t) => t.group || "My topics";
// All topics, by group, in your order (topics you have not moved keep the order they came in).
function topicsInOrder() {
  const pos = (t) => { const i = prefs.order.indexOf(t.key); return i < 0 ? 1000 + data.topics.indexOf(t) : i; };
  const groups = [...new Set(data.topics.map(groupOf))];
  return groups.flatMap((g) => data.topics.filter((t) => groupOf(t) === g).sort((a, b) => pos(a) - pos(b)));
}
const shownTopics = () => topicsInOrder().filter((t) => !prefs.hidden.includes(t.key));
const wanted = (s) => votes[s.key]?.vote !== -1 && !prefs.hidden.includes(s.topic);
const newest = (list) => list.sort((a, b) => b.published - a.published);
const everything = () => Object.values(data.stories).filter(wanted);
// New = not in the news you had at your last visit. Nothing is marked on the very first one.
const isNew = (s) => !!baseline && !baseline.has(s.key);
function remember() {
  write("known", [...new Set([...Object.keys(data.stories), ...read("known", [])])].slice(0, 5000));
}
function matches() {
  const terms = query.toLowerCase().split(/\s+/).filter(Boolean);
  const pool = new Map([...Object.values(saved).map((s) => [s.key, s]), ...everything().map((s) => [s.key, s])]);
  return newest([...pool.values()].filter((s) => {
    const text = [s.title, s.summary, s.source, ...s.also.map((a) => a.source)].join(" ").toLowerCase();
    return terms.every((t) => text.includes(t));
  }));
}

// ---- the screen ----
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
function btn(text, fn, cls) { const b = el("button", cls, text); b.type = "button"; b.addEventListener("click", fn); return b; }
function link(url, text, cls) {
  const a = el("a", cls, text);
  if (/^https?:\/\//.test(url)) a.href = url;
  a.target = "_blank"; a.rel = "noopener noreferrer";
  return a;
}
function ago(t) {
  const m = Math.max(0, Math.round((Date.now() / 1000 - t) / 60));
  return m < 60 ? `${m} min ago` : m < 1440 ? `${Math.round(m / 60)} h ago` : `${Math.round(m / 1440)} d ago`;
}

function card(s) {
  const c = el("article", `story${seen.includes(s.key) ? " read" : ""}`);
  const src = el("div", "src", `${s.source} · ${ago(s.published)}`);
  if (isNew(s)) src.prepend(el("span", "new", "New"));
  c.append(src);
  const t = link(s.url, s.title, "t");
  t.addEventListener("click", () => { if (!seen.includes(s.key)) { seen = [s.key, ...seen].slice(0, 2000); write("seen", seen); c.classList.add("read"); } });
  c.append(t);
  if (s.image && /^https:/.test(s.image)) {
    const i = el("img"); i.alt = ""; i.loading = "lazy"; i.referrerPolicy = "no-referrer";
    i.addEventListener("error", () => i.remove()); i.src = s.image; c.append(i);
  }
  if (s.summary) c.append(el("p", "sum", s.summary));
  if (s.also.length) {
    const m = el("div", "also", "Also: ");
    s.also.slice(0, 4).forEach((a, i) => m.append(i ? " · " : "", link(a.url, a.source)));
    c.append(m);
  }
  const rate = (vote) => {
    if (votes[s.key]?.vote === vote) delete votes[s.key];
    else votes[s.key] = { vote, words: [...words(s.title)], source: s.source };
    votes = Object.fromEntries(Object.entries(votes).slice(-300));
    write("votes", votes);
    if (vote < 0) c.remove(); else up.classList.toggle("on", !!votes[s.key]);
  };
  const up = btn("More like this", () => rate(1), votes[s.key]?.vote === 1 ? "on" : "");
  const keep = btn(saved[s.key] ? "Saved" : "Save", () => {
    if (saved[s.key]) delete saved[s.key]; else saved[s.key] = s;
    write("saved", saved);
    keep.textContent = saved[s.key] ? "Saved" : "Save"; keep.classList.toggle("on", !!saved[s.key]);
  }, saved[s.key] ? "on" : "");
  const acts = el("div", "acts");
  acts.append(up, btn("Less", () => rate(-1)), keep);
  c.append(acts);
  return c;
}

function current() {
  if (query.trim()) return matches();
  if (view === "saved") return newest(Object.values(saved));
  if (view === "latest") return newest(everything());
  if (view === "new") return newest(everything().filter(isNew));
  if (view === "foryou") return ranked(data.front).filter(wanted);
  if (view.startsWith("g:")) {
    const keys = shownTopics().filter((t) => `g:${groupOf(t)}` === view).flatMap((t) => data.byTopic[t.key] || []);
    return newest(ranked([...new Set(keys)]));
  }
  return ranked(data.byTopic[view] || []);
}

function go(next) { view = next; query = ""; $("q").value = ""; shown = PAGE; draw(); window.scrollTo(0, 0); }

function tabs(nav, items, active) {
  const at = nav.scrollLeft;
  nav.replaceChildren(...items.map(([key, name]) => btn(name, () => go(key), key === active ? "on" : "")));
  nav.scrollLeft = at;
}

// Show or hide topics, and move them within their group. Kept on this phone only.
function chooser() {
  const list = topicsInOrder();
  const keep = () => { write("prefs", prefs); draw(); };
  const rows = [el("p", "note", "Untick to hide a topic. The arrow moves it up within its group. To add a topic, edit your list on GitHub.")];
  list.forEach((t, i) => {
    const first = !i || groupOf(list[i - 1]) !== groupOf(t);
    if (first) rows.push(el("h3", null, groupOf(t)));
    const box = el("input"); box.type = "checkbox"; box.checked = !prefs.hidden.includes(t.key);
    box.addEventListener("change", () => {
      prefs.hidden = box.checked ? prefs.hidden.filter((k) => k !== t.key) : [...prefs.hidden, t.key];
      keep();
    });
    const label = el("label", null); label.append(box, t.name);
    const up = btn("↑", () => {
      const order = list.map((x) => x.key);
      [order[i - 1], order[i]] = [order[i], order[i - 1]];
      prefs.order = order;
      keep();
    });
    up.setAttribute("aria-label", `Move ${t.name} up`);
    up.disabled = first;
    const row = el("div", "pick"); row.append(label, up); rows.push(row);
  });
  return rows;
}

function draw() {
  const topics = shownTopics();
  const groups = [...new Set(topics.map(groupOf))];
  const all = [...topics.map((t) => t.key), ...groups.map((g) => `g:${g}`), "foryou", "new", "latest", "saved", "mine"];
  if (!all.includes(view)) view = "foryou";
  const topic = topics.find((t) => t.key === view);
  const group = topic ? groupOf(topic) : view.startsWith("g:") ? view.slice(2) : null;
  const count = everything().filter(isNew).length;
  tabs($("views"), [["foryou", "For you"], ["new", count ? `New (${count})` : "New"], ["latest", "Latest"], ["saved", "Saved"],
    ...groups.map((g) => [`g:${g}`, g])], group ? `g:${group}` : view);
  $("sub").hidden = !group;
  if (group) tabs($("sub"), [[`g:${group}`, "All"], ...topics.filter((t) => groupOf(t) === group).map((t) => [t.key, t.name])], view);
  const names = { foryou: "For you", new: "New since last visit", latest: "Latest", saved: "Saved", mine: "My topics" };
  $("title").textContent = query.trim() ? "Search results" : topic ? topic.name : group || names[view];
  $("status").textContent = `Collected ${ago(data.built)} from ${data.sources} sources.`;
  $("outside").replaceChildren(...(query.trim() ? [] : topic?.links || []).map((l) => link(l.url, l.name, "chip")));
  if (view === "mine" && !query.trim()) { $("stories").replaceChildren(...chooser()); $("more").hidden = true; }
  else {
    const list = current();
    $("stories").replaceChildren(...list.slice(0, shown).map(card));
    if (!list.length) $("stories").append(el("p", "note", query.trim() ? "Nothing matches." : view === "saved" ? "Nothing saved yet."
      : view === "new" ? "Nothing new since your last visit." : "No stories here right now."));
    $("more").hidden = list.length <= shown;
  }
  $("failed").replaceChildren(...(data.failed.length ? data.failed : ["All sources worked."]).map((f) => el("li", null, f)));
}

function locked(note) { $("app").hidden = true; $("locked").hidden = false; $("lockNote").textContent = note || ""; }
function opened(d) {
  data = d;
  if (baseline === undefined) { const known = read("known", null); baseline = known && new Set(known); }
  $("locked").hidden = true; $("app").hidden = false;
  draw();
  remember();
}

async function load() {
  let box, key;
  try { box = await fetchBox(); } catch { if (!data) locked("No news to show yet. Check your connection."); return; }
  try { key = await db("readonly", (s) => s.get("key")); } catch { key = null; }
  if (!key) return locked();
  try { opened(await unlock(key, box)); } catch { locked("Type your passphrase again."); }
}

$("unlock").addEventListener("submit", async (e) => {
  e.preventDefault();
  const form = e.target;
  const say = (t) => ($("lockNote").textContent = t);
  if (!window.crypto?.subtle || !window.DecompressionStream) return say("This browser is too old to open it. Update the phone, or try Chrome or Safari.");
  say("Opening…");
  let box, key, d;
  try { box = await fetchBox(); } catch { return say("Couldn't get the news file. Check your connection, and that the News run on GitHub is green."); }
  try { key = await makeKey(form.elements.pass.value, box); d = await unlock(key, box); }
  catch (err) {
    return say(err.name === "OperationError"
      ? `That passphrase doesn't match the news file made ${new Date(box.built * 1000).toLocaleString()}. If you changed the secret after that, run the workflow again.`
      : `Couldn't open the news file (${err.name}).`);
  }
  try { await db("readwrite", (s) => s.put(key, "key")); } catch { /* private browsing: ask again next time */ }
  form.reset();
  form.elements.pass.type = "password";
  opened(d);
});
$("show").addEventListener("change", (e) => { $("unlock").elements.pass.type = e.target.checked ? "text" : "password"; });
$("more").addEventListener("click", () => { shown += PAGE; draw(); });
$("lock").addEventListener("click", async () => {
  if (!confirm("This removes your passphrase, saved stories and ratings from this phone. Continue?")) return;
  try { await db("readwrite", (s) => s.clear()); } catch { /* nothing kept */ }
  ["votes", "saved", "seen", "known", "prefs"].forEach((n) => localStorage.removeItem("news." + n));
  votes = {}; saved = {}; seen = []; prefs = { hidden: [], order: [] }; baseline = undefined; query = ""; $("q").value = ""; data = null; $("stories").replaceChildren(); locked("Removed from this phone.");
});
$("q").addEventListener("input", (e) => { query = e.target.value; shown = PAGE; draw(); });
$("mine").addEventListener("click", () => go("mine"));
// Coming back after half an hour or more counts as a new visit.
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { hiddenAt = Date.now(); return; }
  if (!data) return;
  if (hiddenAt && Date.now() - hiddenAt > 30 * 60 * 1000) baseline = undefined;
  load();
});
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});
load();

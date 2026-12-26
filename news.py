"""
News feed engine: fetch, group, rank, learn. Standalone: it knows nothing about Athena, and uses no cloud AI.

  fetch    RSS and Atom feeds over https only, from public addresses only, 5 MB and 20 s at most
  group    the same story from several outlets becomes one card
  rank     fit with the topic + what you liked and disliked + freshness + how many outlets cover it
  learn    your thumbs up and down; nothing else, and it never leaves this PC

Story text is data: it is reduced to plain text, never run, and never given to a chat model.
Vectors come from Ollama on this PC (nomic-embed-text). If Ollama is off, ranking falls back to word matching.
"""
from __future__ import annotations

import array
import gzip
import html
import io
import ipaddress
import json
import math
import re
import socket
import sqlite3
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from calendar import timegm
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from operator import mul
from pathlib import Path

HERE = Path(__file__).resolve().parent
OLLAMA = "http://127.0.0.1:11434/api/embed"
MODEL = "nomic-embed-text"
DIMS = 256                       # nomic v1.5 vectors can be shortened; 256 keeps ranking quick without extra packages
MAX_BYTES, TIMEOUT = 5_000_000, 20
MAX_AGE_DAYS, KEEP_DAYS = 7, 14  # ignore stories older than this; forget unsaved, unrated ones after this
AGENT = "AthenaNews/1.0 (personal RSS reader)"
STOP = set("a an and are as at be by for from has have how in into is it its new not of on or over says that the their "
           "this to up was what when who why will with after amid more than you your".split())

SCHEMA = """
CREATE TABLE IF NOT EXISTS topics (key TEXT PRIMARY KEY, name TEXT NOT NULL, about TEXT NOT NULL, weight INTEGER NOT NULL DEFAULT 1, grp TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS feeds (id INTEGER PRIMARY KEY, topic TEXT NOT NULL, name TEXT NOT NULL, url TEXT NOT NULL UNIQUE,
  live INTEGER NOT NULL DEFAULT 1, etag TEXT, modified TEXT, last_ok REAL, error TEXT, fails INTEGER NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, feed INTEGER NOT NULL, url TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
  summary TEXT NOT NULL, published REAL NOT NULL, vec BLOB, story INTEGER, vote INTEGER NOT NULL DEFAULT 0,
  saved INTEGER NOT NULL DEFAULT 0, opened INTEGER NOT NULL DEFAULT 0, rated REAL, image TEXT, publisher TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS items_time ON items (published);
CREATE TABLE IF NOT EXISTS muted (word TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


GOOGLE = {"gn": "&hl=en-IN&gl=IN&ceid=IN:en", "gnta": "&hl=ta&gl=IN&ceid=IN:ta"}
WINDOW = {"gn": " when:3d", "gnta": " when:3d"}


def source_url(u: str) -> str:
    """topics.toml short form: "gn:words" or "gnta:words" is a Google News search feed; anything else is already an address."""
    kind, _, q = u.partition(":")
    if kind not in GOOGLE:
        return u
    return "https://news.google.com/rss/search?q=" + urllib.parse.quote_plus(q + WINDOW[kind]) + GOOGLE[kind]


class NewsError(Exception):
    """Something the reader should be told in plain words."""


# ---------- fetching ----------

def check_url(url: str) -> str:
    """https, a normal port, and a public address: a feed can never point the app at this PC or the home network."""
    u = urllib.parse.urlsplit(url.strip())
    if u.scheme == "http":
        u = u._replace(scheme="https")
    if u.scheme != "https" or not u.hostname or u.username or u.port not in (None, 443):
        raise NewsError("Use a normal https:// address.")
    try:
        ips = {i[4][0] for i in socket.getaddrinfo(u.hostname, 443, proto=socket.IPPROTO_TCP)}
    except (OSError, UnicodeError) as e:
        raise NewsError(f"Can't find {u.hostname}.") from e
    if not ips or not all(ipaddress.ip_address(i.split("%")[0]).is_global for i in ips):
        raise NewsError(f"{u.hostname} is not a public address.")
    return urllib.parse.urlunsplit(u)


class _Redirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, check_url(newurl))


def fetch(url: str, etag: str = "", modified: str = "") -> tuple[bytes | None, str, str]:
    """The feed's bytes (None = unchanged since last time), and its two change markers."""
    head = {"User-Agent": AGENT, "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*;q=0.5"}
    if etag:
        head["If-None-Match"] = etag
    if modified:
        head["If-Modified-Since"] = modified
    try:
        with urllib.request.build_opener(_Redirect).open(urllib.request.Request(check_url(url), headers=head), timeout=TIMEOUT) as r:
            body = r.read(MAX_BYTES + 1)
            if r.headers.get("Content-Encoding") == "gzip":
                body = gzip.GzipFile(fileobj=io.BytesIO(body)).read(MAX_BYTES + 1)
            if len(body) > MAX_BYTES:
                raise NewsError("The feed is too big.")
            return body, r.headers.get("ETag") or "", r.headers.get("Last-Modified") or ""
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, etag, modified
        raise NewsError(f"The site answered {e.code}.") from e
    except (OSError, EOFError, ValueError) as e:
        raise NewsError(f"Couldn't reach it ({e.__class__.__name__}).") from e


def plain(s: str, limit: int) -> str:
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", s or "")
    s = html.unescape(re.sub(r"<[^>]*>", " ", s))
    s = re.sub(r"\s+", " ", re.sub(r"[\x00-\x1f\x7f]", " ", s)).strip()
    return s if len(s) <= limit else s[:limit].rsplit(" ", 1)[0] + " …"


def picture(e) -> str:
    """The story's picture from the feed itself (https only, no tracking dots), or ''."""
    found = [(m, "") for m in e.get("media_content", []) if m.get("medium") in (None, "image") and not str(m.get("type") or "").startswith(("video", "audio"))]
    found += [(m, "") for m in e.get("media_thumbnail", [])]
    found += [(m, "href") for m in e.get("enclosures", []) if str(m.get("type") or "").startswith("image/")]
    text = str(e.get("summary", "")) + "".join(str(c.get("value", "")) for c in e.get("content", []))
    for tag in re.findall(r"(?i)<img\b[^>]*>", text[:20000]):
        src = re.search(r"""(?i)\ssrc\s*=\s*["']([^"']+)""", tag)
        if src and not re.search(r"""(?i)\b(width|height)\s*=\s*["']?1\b""", tag):
            found.append(({"url": html.unescape(src.group(1))}, ""))
    for m, key in found:
        url = re.sub(r"(?i)^http://", "https://", str(m.get(key or "url") or m.get("href") or "").strip())
        if url.lower().startswith("https://") and len(url) <= 1000 and str(m.get("width")) != "1":
            return url
    return ""


def parse(body: bytes) -> tuple[str, list[dict]]:
    """(feed title, stories). feedparser only ever sees bytes, so it never goes online itself."""
    import feedparser
    d = feedparser.parse(io.BytesIO(body))
    now, out = time.time(), []
    for e in d.entries[:200]:
        url, title = str(e.get("link") or ""), plain(e.get("title", ""), 240)
        if not title or not re.match(r"https?://", url):
            continue
        t = e.get("published_parsed") or e.get("updated_parsed")
        when = min(float(timegm(t)), now) if t else now
        text, publisher = plain(e.get("summary", ""), 320), ""
        if (urllib.parse.urlsplit(url).hostname or "") == "news.google.com":   # Google News: name the paper, not the search
            publisher = plain((e.get("source") or {}).get("title", ""), 60)
            if publisher:
                title = title.removesuffix(f" - {publisher}")
            text = ""                                      # its "summary" only repeats the headline
        out.append({"url": url[:1000], "title": title, "summary": "" if text == title else text, "published": when, "image": picture(e),
                    "publisher": publisher})
    if not out and not d.get("version"):
        raise NewsError("That page isn't a news feed.")
    return plain(d.feed.get("title", ""), 60), out


# ---------- vectors ----------

def _short(v: list[float]) -> list[float]:
    m = sum(v) / len(v)
    sd = math.sqrt(sum((x - m) ** 2 for x in v) / len(v)) or 1.0
    v = [(x - m) / sd for x in v][:DIMS]
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def ollama_embed(texts: list[str]) -> list[list[float]] | None:
    """Vectors from this PC's Ollama, or None if it isn't answering."""
    req = urllib.request.Request(OLLAMA, json.dumps({"model": MODEL, "input": texts}).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=120) as r:
            vs = json.load(r).get("embeddings") or []
        return [_short(v) for v in vs] if len(vs) == len(texts) else None
    except (OSError, ValueError):
        return None


def dot(a, b) -> float:
    return sum(map(mul, a, b))


def words(s: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9\u0B80-\u0BFF\u0D00-\u0D7F]+", s.lower()) if len(w) > 2 and w not in STOP}   # Latin, Tamil, Malayalam


# ---------- the feed ----------

class News:
    def __init__(self, db: Path, topics: Path = HERE / "topics.toml", embed=ollama_embed, get=fetch):
        self.db, self.embed, self.get = Path(db), embed, get
        self.db.parent.mkdir(parents=True, exist_ok=True)
        self.lock, self.busy = threading.RLock(), threading.Lock()
        self.last_refresh, self.smart = 0.0, False
        self._topic_vecs: dict[str, list[float]] = {}
        with self._con() as c:
            c.executescript(SCHEMA)
            if "image" not in [r["name"] for r in c.execute("PRAGMA table_info(items)")]:
                c.execute("ALTER TABLE items ADD COLUMN image TEXT")
                c.execute("UPDATE feeds SET etag = NULL, modified = NULL, next_try = 0")     # read every feed again, for pictures
            for table, column in (("topics", "grp"), ("items", "publisher")):
                if column not in [r["name"] for r in c.execute(f"PRAGMA table_info({table})")]:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            self.links = self._seed(c, tomllib.loads(topics.read_text(encoding="utf-8")))

    def _seed(self, c, data: dict) -> dict:
        """Put topics.toml into the database: everything on a first run, only what is new when its version goes up.
        Returns each topic's outside links (never stored: the file is their only home)."""
        version = int(data.get("version", 1))
        first = not c.execute("SELECT 1 FROM topics LIMIT 1").fetchone()
        row = c.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
        if first or version > int(row["value"] if row else 1):
            before = set(data.get("v1", []))
            for t in data["topic"]:
                c.execute("INSERT INTO topics (key, name, about, grp) VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                          "name = excluded.name, about = excluded.about, grp = excluded.grp",        # your less / more stays
                          (t["key"], t["name"], t["about"], t.get("group", "")))
                for name, u in t["feeds"]:
                    url = source_url(u)
                    if c.execute("UPDATE feeds SET topic = ? WHERE url = ?", (t["key"], url)).rowcount:
                        continue
                    if first or u not in before:
                        c.execute("INSERT INTO feeds (topic, name, url) VALUES (?,?,?)", (t["key"], name, url))
            c.execute("INSERT OR REPLACE INTO meta VALUES ('version', ?)", (str(version),))
        return {t["key"]: [{"name": n, "url": u} for n, u in t.get("links", []) if u.startswith("https://")] for t in data["topic"]}

    @contextmanager
    def _con(self):
        with self.lock:
            c = sqlite3.connect(self.db, timeout=30)
            c.row_factory = sqlite3.Row
            try:
                with c:
                    yield c
            finally:
                c.close()

    # ----- bringing stories in -----
    def refresh(self, force: bool = False) -> dict:
        if not self.busy.acquire(blocking=False):
            return {"running": True, "new": 0, "failed": 0}
        try:
            now = time.time()
            with self._con() as c:
                feeds = [dict(f) for f in c.execute("SELECT * FROM feeds WHERE live = 1") if force or f["next_try"] <= now]

            def one(f):
                try:
                    body, etag, mod = self.get(f["url"], f["etag"] or "", f["modified"] or "")
                    return f, (parse(body)[1] if body is not None else []), etag, mod, None
                except NewsError as e:
                    return f, [], "", "", str(e)
                except Exception as e:                     # one strange feed never stops the others
                    return f, [], "", "", f"Couldn't read it ({e.__class__.__name__})."
            new = failed = 0
            with ThreadPoolExecutor(6) as pool:
                for f, stories, etag, mod, err in pool.map(one, feeds):
                    failed += bool(err)
                    new += self._store(f, stories, etag, mod, err)
            self._add_vectors()
            self._group()
            with self._con() as c:
                c.execute("DELETE FROM items WHERE published < ? AND saved = 0 AND vote = 0", (now - KEEP_DAYS * 86400,))
            self.last_refresh = time.time()
            return {"running": False, "new": new, "failed": failed}
        finally:
            self.busy.release()

    def _store(self, f: dict, stories: list[dict], etag: str, mod: str, err: str | None) -> int:
        now, n = time.time(), 0
        with self._con() as c:
            if err:                                        # after 3 failures in a row, try only every 6 hours
                fails = f["fails"] + 1
                c.execute("UPDATE feeds SET error = ?, fails = ?, next_try = ? WHERE id = ?",
                          (err, fails, now + 6 * 3600 if fails >= 3 else 0, f["id"]))
                return 0
            c.execute("UPDATE feeds SET error = NULL, fails = 0, next_try = 0, last_ok = ?, etag = ?, modified = ? WHERE id = ?",
                      (now, etag, mod, f["id"]))
            for s in stories:
                if s["published"] > now - MAX_AGE_DAYS * 86400:
                    n += c.execute("INSERT OR IGNORE INTO items (feed, url, title, summary, published, image, publisher) VALUES (?,?,?,?,?,?,?)",
                                   (f["id"], s["url"], s["title"], s["summary"], s["published"], s["image"], s["publisher"])).rowcount
                    if s["image"]:
                        c.execute("UPDATE items SET image = ? WHERE url = ? AND COALESCE(image, '') = ''", (s["image"], s["url"]))
        return n

    def _add_vectors(self) -> None:
        with self._con() as c:
            todo = c.execute("SELECT id, title, summary FROM items WHERE vec IS NULL ORDER BY published DESC LIMIT 3000").fetchall()
            about = {t["key"]: t["about"] for t in c.execute("SELECT key, about FROM topics")}
        if set(about) - set(self._topic_vecs):
            vs = self.embed([f"search_query: {a}" for a in about.values()])
            self.smart = vs is not None
            if vs is None:
                return
            self._topic_vecs = dict(zip(about, vs))
        for i in range(0, len(todo), 32):
            part = todo[i:i + 32]
            vs = self.embed([f"search_document: {r['title']}. {r['summary']}" for r in part])
            self.smart = vs is not None
            if vs is None:
                return
            with self._con() as c:
                c.executemany("UPDATE items SET vec = ? WHERE id = ?", [(array.array("f", v).tobytes(), r["id"]) for v, r in zip(vs, part)])

    def _group(self) -> None:
        """Join a new story to one from the last 3 days that tells the same news. Careful on purpose: a missed match
        only shows two cards, but a wrong one would hide a story."""
        with self._con() as c:
            rows = c.execute("SELECT id, title, vec, story, published FROM items WHERE published > ? ORDER BY published, id",
                             (time.time() - (MAX_AGE_DAYS + 3) * 86400,)).fetchall()
        index: dict[str, list[int]] = {}
        seen, updates = [], []
        for r in rows:
            w, v = words(r["title"]), _vec(r["vec"])
            story = r["story"]
            if story is None:
                hits: dict[int, int] = {}
                for x in w:
                    for j in index.get(x, ()):
                        hits[j] = hits.get(j, 0) + 1
                best = 0.0
                for j, shared in hits.items():
                    o = seen[j]
                    if shared < 2 or r["published"] - o["t"] > 3 * 86400:
                        continue
                    over = shared / len(w | o["w"])
                    sim = dot(v, o["v"]) if v and o["v"] else 0.0
                    if (over >= 0.55 or (over >= 0.25 and sim >= 0.80)) and over + sim > best:
                        best, story = over + sim, o["story"]
                story = story or r["id"]
                updates.append((story, r["id"]))
            for x in w:
                index.setdefault(x, []).append(len(seen))
            seen.append({"w": w, "v": v, "story": story, "t": r["published"]})
        with self._con() as c:
            c.executemany("UPDATE items SET story = ? WHERE id = ?", updates)

    # ----- ranking -----
    def _pool(self, where: str = "", args: tuple = ()) -> list[dict]:
        with self._con() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM (SELECT i.*, COALESCE(NULLIF(i.publisher, ''), f.name) AS source, f.topic AS topic, f.live AS live, "
                "ROW_NUMBER() OVER (PARTITION BY f.topic ORDER BY i.published DESC) AS place FROM items i JOIN feeds f ON f.id = i.feed "
                "WHERE i.vote >= 0 " + where + ") WHERE place <= 250 ORDER BY published DESC", args)]
            muted = [m["word"] for m in c.execute("SELECT word FROM muted")]
            no = {r["story"] for r in c.execute("SELECT story FROM items WHERE vote < 0")}
        rows = [r for r in rows if r["story"] is None or r["story"] not in no]     # thumbs down hides every outlet's version
        if muted:
            rx = re.compile(r"\b(" + "|".join(map(re.escape, muted)) + r")\b", re.I)
            rows = [r for r in rows if not rx.search(r["title"] + " " + r["summary"])]
        return rows

    def _score(self, rows: list[dict]) -> None:
        with self._con() as c:
            topics = {t["key"]: dict(t) for t in c.execute("SELECT * FROM topics")}
            rated = c.execute("SELECT feed, vec, vote FROM items WHERE vote != 0 ORDER BY rated DESC LIMIT 300").fetchall()
        liked = [v for v in (_vec(r["vec"]) for r in rated if r["vote"] > 0) if v][:40]
        off = [v for v in (_vec(r["vec"]) for r in rated if r["vote"] < 0) if v][:40]
        by_feed: dict[int, list[int]] = {}
        for r in rated:
            by_feed.setdefault(r["feed"], []).append(r["vote"])
        about = {k: words(t["about"]) for k, t in topics.items()}

        def near(v, group):                                # mean of the 3 closest: you can like several different things
            top = sorted((dot(v, g) for g in group), reverse=True)[:3]
            return sum(top) / len(top) if top else 0.0
        for r in rows:
            r["v"] = _vec(r["vec"])
            tv = self._topic_vecs.get(r["topic"])
            r["fit_raw"] = dot(r["v"], tv) if r["v"] and tv else None
            r["like_raw"] = near(r["v"], liked) if r["v"] and liked else None
            r["off_raw"] = near(r["v"], off) if r["v"] and off else None
        scale = {k: _scaler([r[k] for r in rows if r[k] is not None]) for k in ("fit_raw", "like_raw", "off_raw")}
        now = time.time()
        for r in rows:
            if r["fit_raw"] is not None:
                fit = scale["fit_raw"](r["fit_raw"])
            else:
                fit = min(1.0, len(words(r["title"] + " " + r["summary"]) & about.get(r["topic"], set())) / 3)
            taste = 0.0                                    # -1 to 1, compared with today's other stories; grows with more ratings
            if r["like_raw"] is not None:
                taste += (scale["like_raw"](r["like_raw"]) * 2 - 1) * len(liked) / (len(liked) + 3)
            if r["off_raw"] is not None:
                taste -= (scale["off_raw"](r["off_raw"]) * 2 - 1) * len(off) / (len(off) + 3)
            taste = max(-1.0, min(1.0, taste))
            fv = by_feed.get(r["feed"], [])
            trust = sum(fv) / (len(fv) + 4)                # a source needs several ratings before it moves much
            fresh = 0.5 ** ((now - r["published"]) / 86400)
            weight = {0: -0.5, 1: 0.0, 2: 0.15}[topics.get(r["topic"], {"weight": 1})["weight"]]
            r["score"] = 0.35 * fit + 0.30 * taste + 0.25 * fresh + 0.10 * trust + weight - (0.25 if r["opened"] else 0)
            why = []
            if taste > 0.3:
                why.append("like stories you rated up")
            if trust > 0.3:
                why.append("a source you rate up")
            if fit > 0.7:
                why.append("strong match for the topic")
            if now - r["published"] < 3 * 3600:
                why.append("just in")
            r["why"] = why

    def stories(self, view: str = "foryou", limit: int = 30, offset: int = 0) -> dict:
        """One page of cards. view: foryou, latest, saved, or a topic key."""
        if view == "saved":
            rows = self._pool("AND i.saved = 1")
        elif view in ("foryou", "latest"):
            rows = self._pool("AND f.live = 1 AND i.published > ?", (time.time() - MAX_AGE_DAYS * 86400,))
        else:
            rows = self._pool("AND f.live = 1 AND f.topic = ?", (view,))
        self._score(rows)
        cards: dict[int, dict] = {}
        for r in sorted(rows, key=lambda r: -r["score"]):  # the best-ranked telling leads the card
            k = r["story"] or r["id"]
            if view == "saved" or k not in cards:
                cards[k if view != "saved" else -r["id"]] = r | {"also": []}
            elif r["source"] not in [cards[k]["source"], *(a["source"] for a in cards[k]["also"])]:
                cards[k]["also"].append({"source": r["source"], "url": r["url"]})
            if view != "saved":                             # borrow another outlet's picture if the lead one has none
                cards[k]["image"] = cards[k]["image"] or r["image"]
        ranked = list(cards.values())
        for r in ranked:
            if r["also"]:
                r["score"] += min(0.15, 0.05 * len(r["also"]))
                r["why"].append(f"covered by {len(r['also']) + 1} outlets")
        if view in ("latest", "saved"):
            ranked.sort(key=lambda r: -r["published"])
        else:
            if view == "foryou":
                ranked = _front(sorted(ranked, key=lambda r: -r["score"]), offset + limit)
            else:
                ranked = _mix(sorted(ranked, key=lambda r: -r["score"]), offset + limit, topics=False)
        page = ranked[offset:offset + limit]
        keys = ("id", "title", "summary", "url", "source", "topic", "published", "vote", "saved", "opened", "why", "also", "image")
        return {"stories": [{k: r[k] for k in keys} for r in page], "more": len(cards) > offset + limit, "total": len(cards)}

    # ----- what you do -----
    def rate(self, iid: int, vote: int) -> None:
        self._set(iid, "vote = ?, rated = ?", (max(-1, min(1, int(vote))), time.time()))

    def save(self, iid: int, on: bool) -> None:
        self._set(iid, "saved = ?", (int(bool(on)),))

    def opened(self, iid: int) -> None:
        self._set(iid, "opened = 1", ())

    def _set(self, iid: int, what: str, args: tuple) -> None:
        with self._con() as c:
            if not c.execute(f"UPDATE items SET {what} WHERE id = ?", (*args, int(iid))).rowcount:
                raise NewsError("That story is no longer here.")

    def topic(self, key: str, weight: int) -> None:
        if int(weight) not in (0, 1, 2):
            raise NewsError("Choose less, normal or more.")
        with self._con() as c:
            if not c.execute("UPDATE topics SET weight = ? WHERE key = ?", (int(weight), key)).rowcount:
                raise NewsError("No such topic.")

    def add_topic(self, name: str, about: str) -> str:
        name, about = plain(name, 50), plain(about, 400)
        key = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:30]
        if len(name) < 3 or len(about) < 10 or not key or key in ("foryou", "latest", "saved"):
            raise NewsError("Give the topic a name, and a sentence on what it covers.")
        with self._con() as c:
            if c.execute("SELECT 1 FROM topics WHERE key = ?", (key,)).fetchone():
                raise NewsError("You already have that topic.")
            c.execute("INSERT INTO topics (key, name, about) VALUES (?,?,?)", (key, name, about))
        return key

    def add_source(self, url: str, topic: str, name: str = "") -> dict:
        """Read the feed first; add it only if it works."""
        url = url.strip()
        if "://" not in url:
            url = "https://" + url
        url = re.sub(r"^http://", "https://", url, flags=re.I)
        with self._con() as c:
            if not c.execute("SELECT 1 FROM topics WHERE key = ?", (topic,)).fetchone():
                raise NewsError("Pick a topic for it.")
            if c.execute("SELECT 1 FROM feeds WHERE url = ?", (url,)).fetchone():
                raise NewsError("You already have that source.")
        body, etag, mod = self.get(url, "", "")
        title, found = parse(body or b"")
        host = urllib.parse.urlsplit(url).hostname or url
        with self._con() as c:
            fid = c.execute("INSERT INTO feeds (topic, name, url) VALUES (?,?,?)", (topic, plain(name, 60) or title or host, url)).lastrowid
        self._store({"id": fid, "fails": 0}, found, etag, mod, None)
        self._add_vectors()
        self._group()
        return {"id": fid, "found": len(found)}

    def source(self, fid: int, action: str) -> None:
        with self._con() as c:
            if action == "remove":
                n = c.execute("DELETE FROM feeds WHERE id = ?", (int(fid),)).rowcount
                c.execute("DELETE FROM items WHERE feed = ?", (int(fid),))
            elif action in ("on", "off"):
                n = c.execute("UPDATE feeds SET live = ?, fails = 0, next_try = 0 WHERE id = ?", (int(action == "on"), int(fid))).rowcount
            else:
                raise NewsError("Unknown action.")
        if not n:
            raise NewsError("No such source.")

    def mute(self, word: str, on: bool) -> None:
        word = plain(word, 40).lower()
        if len(word) < 3:
            raise NewsError("Use a word of 3 letters or more.")
        with self._con() as c:
            c.execute("INSERT OR IGNORE INTO muted VALUES (?)" if on else "DELETE FROM muted WHERE word = ?", (word,))

    def state(self) -> dict:
        with self._con() as c:
            feeds = [dict(r) for r in c.execute(
                "SELECT f.id, f.topic, f.name, f.url, f.live, f.last_ok, f.error, (SELECT COUNT(*) FROM items i WHERE i.feed = f.id) AS stories "
                "FROM feeds f ORDER BY f.topic, f.name")]
            order = {k: n for n, k in enumerate(self.links)}       # the file's order; your own topics come after
            topics = sorted((dict(r) | {"links": self.links.get(r["key"], [])}
                             for r in c.execute("SELECT key, name, about, weight, grp AS 'group' FROM topics ORDER BY rowid")),
                            key=lambda t: order.get(t["key"], len(order)))
            votes = c.execute("SELECT COALESCE(SUM(vote > 0), 0) AS up, COALESCE(SUM(vote < 0), 0) AS down FROM items").fetchone()
            muted = [r["word"] for r in c.execute("SELECT word FROM muted ORDER BY word")]
        return {"topics": topics, "sources": feeds, "muted": muted, "up": votes["up"], "down": votes["down"],
                "refreshed": self.last_refresh, "refreshing": self.busy.locked(), "smart": self.smart}


def _vec(b: bytes | None):
    if not b:
        return None
    a = array.array("f")
    a.frombytes(b)
    return a


def _scaler(raw: list[float]):
    """Similarity numbers only mean something next to each other: place each between today's low (0) and high (1)."""
    raw = sorted(raw)
    if len(raw) < 2:
        return lambda x: 0.5
    lo, hi = raw[int((len(raw) - 1) * .05)], raw[math.ceil((len(raw) - 1) * .95)]
    return lambda x: max(0.0, min(1.0, (x - lo) / (hi - lo))) if hi > lo else 0.5


def _front(ranked: list[dict], n: int) -> list[dict]:
    """For you: the 5 best stories, then the 3 best of every topic, then the rest. The order doesn't change with the page size."""
    top = _mix(ranked, 5, topics=True)
    used = {r["id"] for r in top}
    each, count = [], {}
    for r in ranked:
        if r["id"] not in used and count.get(r["topic"], 0) < 3:
            count[r["topic"]] = count.get(r["topic"], 0) + 1
            each.append(r)
    used |= {r["id"] for r in each}
    head = top + each
    return (head + _mix([r for r in ranked if r["id"] not in used], max(0, n - len(head)), topics=True))[:n]


def _mix(ranked: list[dict], n: int, topics: bool) -> list[dict]:
    """Keep one source or topic from filling the page: each repeat nearby costs a little."""
    pool, out = ranked[:max(200, n * 3)], []
    while pool and len(out) < n:
        near_s, near_t = [r["source"] for r in out[-8:]], [r["topic"] for r in out[-4:]]
        i = max(range(len(pool)), key=lambda k: pool[k]["score"] - 0.08 * near_s.count(pool[k]["source"])
                - (0.05 * near_t.count(pool[k]["topic"]) if topics else 0))
        out.append(pool.pop(i))
    return out

"""
Builds the phone app's news on GitHub: read the feeds, rank them, lock the result with your passphrase.

Reads three settings:  NEWS_TOPICS (your topics.toml, a repository secret), NEWS_PASSPHRASE (a secret),
                       GITHUB_REPOSITORY (set by GitHub).
The workflow log of a public repository is public, so this prints counts only: never a topic, a source or an address.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from news import News, fetch

HERE = Path(__file__).resolve().parent
ITERATIONS, MIN_PASSPHRASE, PER_TOPIC, FRONT = 600_000, 16, 40, 90


def collect(topics_text: str, get=fetch) -> dict:
    """Run the news engine once on an empty database and return what the phone shows."""
    with tempfile.TemporaryDirectory() as d:
        topics = Path(d) / "topics.toml"
        topics.write_text(topics_text, encoding="utf-8")
        news = News(Path(d) / "news.sqlite", topics, embed=lambda texts: None, get=get)
        news.refresh(force=True)
        state, stories = news.state(), {}

        def take(view, limit):
            keys = []
            for s in news.stories(view, limit)["stories"]:
                key = hashlib.sha256(s["url"].encode()).hexdigest()[:16]
                stories[key] = {k: s[k] for k in ("title", "summary", "url", "source", "topic", "published", "also", "image")} | {"key": key}
                keys.append(key)
            return keys
        front = take("foryou", FRONT)
        by_topic = {t["key"]: take(t["key"], PER_TOPIC) for t in state["topics"]}
    return {"built": int(time.time()), "stories": stories, "front": front, "byTopic": by_topic,
            "topics": [{k: t[k] for k in ("key", "name", "group", "links")} for t in state["topics"]],
            "sources": len(state["sources"]), "failed": [f"{s['name']}: {s['error']}" for s in state["sources"] if s["error"]]}


def clean(passphrase: str) -> str:
    """A pasted secret often ends with a space or a new line that you can't see; the phone does the same tidying."""
    return unicodedata.normalize("NFC", passphrase).strip()


def lock(payload: dict, passphrase: str, repository: str) -> dict:
    """AES-256-GCM with a key made from your passphrase (PBKDF2). The salt is fixed per repository, so the phone
    keeps working from build to build; the IV is new every time."""
    passphrase = clean(passphrase)
    if len(passphrase) < MIN_PASSPHRASE:
        raise ValueError(f"The passphrase must be at least {MIN_PASSPHRASE} characters.")
    salt = hashlib.sha256(f"news-phone:{repository.lower()}".encode()).digest()[:16]
    key = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), salt, ITERATIONS, 32)
    iv = os.urandom(12)
    data = AESGCM(key).encrypt(iv, gzip.compress(json.dumps(payload, ensure_ascii=False).encode()), None)
    b64 = lambda b: base64.b64encode(b).decode()
    return {"v": 1, "built": int(time.time()), "iterations": ITERATIONS, "salt": b64(salt), "iv": b64(iv), "data": b64(data)}


def build(out: Path, topics_text: str, passphrase: str, repository: str, get=fetch) -> dict:
    passphrase = clean(passphrase)
    if len(passphrase) < MIN_PASSPHRASE:
        raise ValueError(f"The passphrase must be at least {MIN_PASSPHRASE} characters.")
    payload = collect(topics_text, get)
    if not payload["stories"]:
        raise RuntimeError("No stories came in; the last good page is kept.")
    shutil.copytree(HERE / "site", out, dirs_exist_ok=True)
    (out / "data.json").write_text(json.dumps(lock(payload, passphrase, repository)), encoding="utf-8")
    return payload


def main() -> int:
    try:
        topics, passphrase = os.environ.get("NEWS_TOPICS", ""), os.environ.get("NEWS_PASSPHRASE", "")
        if not topics or not passphrase:
            print("Add the two repository secrets NEWS_TOPICS and NEWS_PASSPHRASE.")
            return 1
        p = build(HERE / "dist", topics, passphrase, os.environ.get("GITHUB_REPOSITORY", "local/news-phone"))
    except (ValueError, RuntimeError) as e:
        print(e if str(e).startswith(("The passphrase", "No stories")) else f"Build failed ({type(e).__name__}).")
        return 1
    except Exception as e:                               # a traceback could show your sources in a public log
        print(f"Build failed ({type(e).__name__}).")
        return 1
    print(f"{len(p['stories'])} stories, {p['sources']} sources, {len(p['failed'])} not working (names are inside the app).")
    return 0


if __name__ == "__main__":
    sys.exit(main())

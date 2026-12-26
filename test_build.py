"""No internet and no real topics needed. Run: python -m unittest test_build"""
import base64
import gzip
import hashlib
import json
import tempfile
import time
import unittest
from email.utils import formatdate
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

import build
import news

TOPICS = """
[[topic]]
key = "town"
group = "Places"
name = "Secret Town"
about = "news of the town"
feeds = [["Paper", "https://paper.example/feed"], ["Gone", "https://gone.example/feed"]]
links = [["X", "https://x.com/search?q=town"]]
"""
PASS = "correct horse battery staple"


def get(url, etag, modified):
    if "gone" in url:
        raise news.NewsError("The site answered 404.")
    item = f"<item><title>Road reopens</title><link>https://paper.example/1</link><pubDate>{formatdate(time.time() - 60)}</pubDate></item>"
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>{item}</channel></rss>'.encode(), "", ""


def opened(box, passphrase):
    b = lambda k: base64.b64decode(box[k])
    key = hashlib.pbkdf2_hmac("sha256", passphrase.encode(), b("salt"), box["iterations"], 32)
    return json.loads(gzip.decompress(AESGCM(key).decrypt(b("iv"), b("data"), None)))


class Build(unittest.TestCase):
    def test_published_files_hide_everything(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d)
            build.build(out, TOPICS, PASS, "me/news-phone", get)
            published = b"".join(f.read_bytes() for f in out.rglob("*") if f.is_file())
            for secret in (b"Secret Town", b"Road reopens", b"paper.example", PASS.encode()):
                self.assertNotIn(secret, published)
            data = opened(json.loads((out / "data.json").read_text()), PASS)
            self.assertEqual([s["title"] for s in data["stories"].values()], ["Road reopens"])
            self.assertEqual(data["failed"], ["Gone: The site answered 404."])
            self.assertEqual(len(data["front"]), 1)

    def test_wrong_passphrase_and_short_passphrase(self):
        box = build.lock({"a": 1}, PASS, "me/news-phone")
        with self.assertRaises(InvalidTag):
            opened(box, PASS + "!")
        with self.assertRaises(ValueError):
            build.lock({"a": 1}, "short", "me/news-phone")

    def test_stray_space_or_new_line_in_the_secret(self):
        self.assertEqual(opened(build.lock({"a": 1}, f"  {PASS}\r\n", "me/x"), PASS), {"a": 1})

    def test_same_salt_new_iv(self):
        a, b = build.lock({}, PASS, "me/x"), build.lock({}, PASS, "me/x")
        self.assertEqual(a["salt"], b["salt"])
        self.assertNotEqual(a["iv"], b["iv"])

    def test_no_stories_keeps_the_last_page(self):
        def down(*a):
            raise news.NewsError("down")
        with tempfile.TemporaryDirectory() as d, self.assertRaises(RuntimeError):
            build.build(Path(d), TOPICS, PASS, "me/x", down)


if __name__ == "__main__":
    unittest.main()

"""
wp_live_base.py
ตัวดึงข้อมูลสดจากเว็บ WordPress (ใช้ร่วมกันโดย h23_live.py และ wow_live.py)
"""
from __future__ import annotations

import base64
import binascii
import html
import os
import re
import threading
import time
import urllib.parse
from typing import Any

import requests
from bs4 import BeautifulSoup

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
TIMEOUT = int(os.environ.get("PROVIDER_TIMEOUT", "15"))
TTL = int(os.environ.get("PROVIDER_TTL", "600"))
STREAM_TTL = int(os.environ.get("PROVIDER_STREAM_TTL", "1800"))
MAX_PAGES = max(1, int(os.environ.get("PROVIDER_MAX_PAGES", "3")))
MAX_IFRAMES = max(0, int(os.environ.get("PROVIDER_MAX_IFRAMES", "4")))

EP_RE = re.compile(r"(?:ตอนที่|ตอน|\bep(?:isode)?)[\s._\-]*(\d{1,4})", re.I)
MEDIA_RE = re.compile(r"(?:https?:)?//[^\s\"'<>\\]+?\.(?:m3u8|mp4)(?:\?[^\s\"'<>\\]*)?", re.I)
QUALITY_RE = re.compile(r"(?<!\d)(2160|1440|1080|720|480|360)(?:p|(?!\d))", re.I)

SKIP_PATH_PARTS = ("/tag/", "/page/", "/wp-content/", "/wp-admin/", "/wp-json/",
                   "/feed", "/author/", "/comments", "/wp-login")
CATEGORY_HINTS = ("/category/", "/genre/", "/genres/", "/type/", "/cat/", "/catalog/")
NON_CATALOG_WORDS = ("about", "contact", "privacy", "dmca", "policy", "login",
                     "register", "feed", "wp-")
EPISODE_CONTAINERS = (".episodios, .eplister, .episode-list, .episodes, .ep-list, "
                      "#episodes, .list-episode, .mp-ep-list, .entry-content")


def env_flag(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def parse_path_overrides(raw: str) -> dict[str, str]:
    """'h23_movie=/category/movie/;h23_serie_kr=/category/korea/' -> dict"""
    out: dict[str, str] = {}
    for part in (raw or "").split(";"):
        if "=" in part:
            key, val = part.split("=", 1)
            if key.strip() and val.strip():
                out[key.strip()] = val.strip()
    return out


def _b64e(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def _b64d(text: str) -> str:
    pad = "=" * (-len(text) % 4)
    return base64.b64decode(text + pad, altchars=b"-_", validate=True).decode("utf-8")


def _clean(text: str | None) -> str:
    return " ".join(html.unescape(text or "").split())


class _Cache:
    def __init__(self) -> None:
        self.data: dict[Any, tuple[float, Any]] = {}
        self.lock = threading.Lock()

    def get(self, key, ttl):
        with self.lock:
            row = self.data.get(key)
        return row[1] if row and time.time() - row[0] < ttl else None

    def put(self, key, value) -> None:
        with self.lock:
            self.data[key] = (time.time(), value)


class WordPressProvider:
    NAME = "WordPress"
    BASE = ""
    ID_PREFIX = ""
    CONTENT_TYPE = "series"
    SEARCH_CATALOG_ID = ""
    CATALOGS: list = []          # (catalog_id, label, terms, kind)
    PATH_OVERRIDES: dict = {}
    LATEST_CATALOG_ID = ""       # catalog that lists the newest titles (site home page)
    DEFAULT_LANG = ""            # "พากย์ไทย" / "ซับไทย" for titles with no label

    def __init__(self) -> None:
        self.cache = _Cache()
        self.items: dict[str, dict] = {}
        self.episodes: dict[str, dict[int, dict]] = {}
        self.resolved: dict[str, str] = {}
        self.last_error: str | None = None
        self._local = threading.local()
        self._host = self._norm_host(self.BASE)

    # ---------- HTTP ----------
    def _session(self) -> requests.Session:
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.headers.update({
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "th-TH,th;q=0.9,en-US;q=0.8",
            })
            proxy = os.environ.get("PROVIDER_PROXY", "").strip()
            if proxy:
                s.proxies.update({"http": proxy, "https": proxy})
            self._local.session = s
        return s

    def _get(self, url: str, referer: str | None = None) -> str | None:
        for attempt in range(2):
            try:
                r = self._session().get(url, timeout=TIMEOUT,
                                        headers={"Referer": referer or self.BASE + "/"})
            except requests.RequestException as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                time.sleep(1.0 * (attempt + 1))
                continue
            if r.status_code in (400, 404):
                self.last_error = f"HTTP {r.status_code}: {url}"
                return None
            if r.status_code == 200:
                if not r.encoding or r.encoding.lower() == "iso-8859-1":
                    r.encoding = r.apparent_encoding or "utf-8"
                return r.text
            self.last_error = f"HTTP {r.status_code}: {url}"
            if r.status_code in (403, 429):
                return None
            time.sleep(1.0 * (attempt + 1))
        return None

    def _soup(self, url: str, referer: str | None = None):
        body = self._get(url, referer)
        return BeautifulSoup(body, "html.parser") if body else None

    @staticmethod
    def _norm_host(url: str) -> str:
        host = urllib.parse.urlsplit(url).netloc.lower()
        return host[4:] if host.startswith("www.") else host

    def _same_site(self, url: str) -> bool:
        return self._norm_host(url) == self._host

    @staticmethod
    def _origin(url: str) -> str:
        p = urllib.parse.urlsplit(url)
        return f"{p.scheme}://{p.netloc}"

    # ---------- IDs (base64url: ไม่มี % / : จึงไม่พังเมื่อ addon unquote) ----------
    def make_id(self, url: str) -> str:
        path = urllib.parse.unquote(urllib.parse.urlsplit(url).path).strip("/")
        return self.ID_PREFIX + _b64e(path)

    def _url_from_id(self, item_id: str) -> str:
        raw = item_id[len(self.ID_PREFIX):]
        try:
            path = _b64d(raw)
        except (binascii.Error, UnicodeDecodeError, ValueError):
            path = urllib.parse.unquote(raw)          # รองรับ ID รูปแบบเก่า
        path = path.strip("/")
        return self.BASE + "/" + (urllib.parse.quote(path, safe="/") + "/" if path else "")

    # ---------- Catalog ----------
    def catalogs(self) -> list[dict]:
        return [{"type": kind, "id": cid, "name": label,
                 "extra": [{"name": "skip", "isRequired": False}],
                 "extraSupported": ["skip"]}
                for cid, label, _terms, kind in self.CATALOGS]

    def _catalog_def(self, catalog_id):
        return next((c for c in self.CATALOGS if c[0] == catalog_id), None)

    @staticmethod
    def _term_in(term: str, text: str) -> bool:
        term = term.casefold()
        if term.isascii():
            return re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", text) is not None
        return term in text

    def _category_url(self, catalog_id: str) -> str:
        override = self.PATH_OVERRIDES.get(catalog_id)
        if override:
            url = override if override.startswith("http") else self.BASE + "/" + override.lstrip("/")
            self.resolved[catalog_id] = url
            return url
        key = ("category_url", catalog_id)
        cached = self.cache.get(key, TTL)
        if cached:
            return cached
        definition = self._catalog_def(catalog_id)
        if not definition:
            return self.BASE + "/"
        terms = definition[2]
        soup = self._soup(self.BASE + "/")
        best, best_score = None, 0
        if soup:
            for a in soup.select("a[href]"):
                href = urllib.parse.urljoin(self.BASE + "/", a.get("href", "")).split("#", 1)[0]
                if not self._same_site(href):
                    continue
                path = urllib.parse.unquote(urllib.parse.urlsplit(href).path).casefold()
                if not path.strip("/") or any(w in path for w in NON_CATALOG_WORDS):
                    continue
                label = _clean(a.get_text(" ", strip=True)).casefold()
                score = 0
                for t in terms:
                    if self._term_in(t, label):
                        score += 3
                    if self._term_in(t, path):
                        score += 2
                if not score:
                    continue
                if any(h in path for h in CATEGORY_HINTS):
                    score += 2
                if score > best_score:
                    best, best_score = href, score
        chosen = best or self.BASE + "/"
        if soup is not None:
            self.cache.put(key, chosen)
        self.resolved[catalog_id] = chosen
        return chosen

    @staticmethod
    def _page_url(base: str, page: int) -> str:
        if page <= 1:
            return base
        p = urllib.parse.urlsplit(base)
        path = p.path.rstrip("/") + f"/page/{page}/"
        return urllib.parse.urlunsplit((p.scheme, p.netloc, path, p.query, ""))

    @staticmethod
    def _img_src(img, base: str) -> str:
        if img is None:
            return ""
        for attr in ("data-src", "data-lazy-src", "data-original", "data-lazy",
                     "data-wpfc-original-src", "src"):
            v = (img.get(attr) or "").strip()
            if v and not v.startswith("data:"):
                return urllib.parse.urljoin(base, v)
        srcset = img.get("data-srcset") or img.get("srcset") or ""
        if srcset:
            return urllib.parse.urljoin(base, srcset.split(",")[0].strip().split(" ")[0])
        return ""

    def _extract_cards(self, soup) -> list[dict]:
        nodes = []
        for selector in ("article", ".movie-item", ".movie-box", ".item", ".post",
                         ".video-item", ".film-item", ".series-item", ".thumb"):
            found = soup.select(selector)
            if len(found) >= 2:
                nodes = found
                break
        if not nodes:
            nodes = soup.select("a[href]")
        items, seen = [], set()
        for node in nodes:
            a = node if node.name == "a" and node.get("href") else node.select_one("a[href]")
            if a is None:
                continue
            url = urllib.parse.urljoin(self.BASE + "/", a.get("href", "")).split("#", 1)[0]
            parts = urllib.parse.urlsplit(url)
            path = parts.path.lower()
            if (not self._same_site(url) or not path.strip("/") or parts.query
                    or any(p in path for p in SKIP_PATH_PARTS)
                    or any(h in path for h in CATEGORY_HINTS) or url in seen):
                continue
            img = node.select_one("img")
            heading = node.select_one("h2, h3, .title, .entry-title")
            title = _clean(a.get("title")) or (_clean(heading.get_text(" ", strip=True)) if heading else "")
            if not title and img is not None:
                title = _clean(img.get("alt") or img.get("title"))
            if not title:
                title = _clean(a.get_text(" ", strip=True))
            if len(title) < 2:
                continue
            seen.add(url)
            items.append({"url": url, "name": title, "poster": self._img_src(img, self.BASE + "/")})
        return items

    def _page_cards(self, base: str, page: int) -> list[dict]:
        url = self._page_url(base, page)
        key = ("cards", url)
        cached = self.cache.get(key, TTL)
        if cached is not None:
            return cached
        soup = self._soup(url)
        if soup is None:
            return []
        cards = self._extract_cards(soup)
        self.cache.put(key, cards)
        return cards

    def catalog(self, search=None, genre=None, skip=0, page_size=40,
                catalog_id=None, type_hint=None) -> list[dict]:
        try:
            skip = max(0, int(skip or 0))
        except (TypeError, ValueError):
            skip = 0
        search = (search or "").strip()
        if catalog_id == self.SEARCH_CATALOG_ID:
            if not search:
                return []
            base = f"{self.BASE}/?s={urllib.parse.quote_plus(search)}"
            kind = type_hint or self.CONTENT_TYPE
        else:
            definition = self._catalog_def(catalog_id)
            if not definition:
                return []
            kind = definition[3]
            base = self._category_url(catalog_id)

        first = self._page_cards(base, 1)
        if not first:
            return []
        per_page = len(first)
        start_page, offset = skip // per_page + 1, skip % per_page
        cards: list[dict] = []
        for page in range(start_page, start_page + MAX_PAGES):
            batch = first if page == 1 else self._page_cards(base, page)
            if not batch or (page > 1 and batch[0]["url"] == first[0]["url"]):
                break                                   # หมดหน้า / เว็บ redirect กลับหน้า 1
            cards.extend(batch)
            if len(cards) >= offset + page_size:
                break

        metas = []
        for card in cards[offset:offset + page_size]:
            item_id = self.make_id(card["url"])
            self.items[item_id] = {**self.items.get(item_id, {}), **card,
                                   "id": item_id, "type": kind}
            metas.append({"id": item_id, "type": kind, "name": card["name"],
                          "poster": card["poster"], "posterShape": "poster"})
        return metas

    def recent_ids(self, catalog_id: str, count: int) -> set[str]:
        """ids of the first `count` titles on the site's newest-first listing."""
        base = self._category_url(catalog_id)
        return {self.make_id(c["url"]) for c in self._page_cards(base, 1)[:count]}

    # ---------- Meta ----------
    @staticmethod
    def _meta_content(soup, prop: str) -> str:
        el = soup.select_one(f'meta[property="{prop}"], meta[name="{prop}"]')
        return (el.get("content") or "").strip() if el else ""

    def _info(self, item_id: str, type_hint: str | None = None):
        info = self.items.get(item_id)
        if info:
            return info
        if not item_id.startswith(self.ID_PREFIX):
            return None
        url = self._url_from_id(item_id)
        soup = self._soup(url)
        if soup is None:
            return None
        title = ""
        for selector in ("h1", ".entry-title", ".post-title"):
            el = soup.select_one(selector)
            if el and el.get_text(strip=True):
                title = _clean(el.get_text(" ", strip=True))
                break
        if not title:
            title = re.split(r"\s+[|\-–]\s+", _clean(self._meta_content(soup, "og:title")))[0]
        if not title:
            title = urllib.parse.unquote(url.rstrip("/").rsplit("/", 1)[-1]).replace("-", " ")
        poster = self._meta_content(soup, "og:image")
        if not poster:
            poster = self._img_src(soup.select_one(".post-thumbnail img, article img, .entry-content img"), url)
        info = {"id": item_id, "url": url, "name": title, "poster": poster,
                "type": type_hint or self.CONTENT_TYPE}
        self.items[item_id] = info
        return info

    def poster_source(self, item_id: str) -> str:
        info = self._info(item_id)
        return info.get("poster", "") if info else ""

    def _episode_links(self, soup, page_url: str) -> dict[int, dict]:
        page_norm = page_url.rstrip("/")
        slug = urllib.parse.unquote(page_norm.rsplit("/", 1)[-1]).casefold()[:20]
        anchors = []
        for box in soup.select(EPISODE_CONTAINERS):
            anchors.extend(box.select("a[href]"))
        if not anchors:
            anchors = soup.select("a[href]")
        eps: dict[int, dict] = {}
        related: dict[int, dict] = {}
        for a in anchors:
            href = urllib.parse.urljoin(page_url, a.get("href", "")).split("#", 1)[0]
            if not self._same_site(href) or href.rstrip("/") == page_norm:
                continue
            label = _clean(a.get_text(" ", strip=True))
            path = urllib.parse.unquote(urllib.parse.urlsplit(href).path)
            m = EP_RE.search(label) or EP_RE.search(path)
            if not m:
                continue
            ep = int(m.group(1))
            if ep <= 0 or ep in eps:
                continue
            entry = {"url": href, "title": label or f"ตอนที่ {ep}"}
            eps[ep] = entry
            if slug and slug in path.casefold():
                related[ep] = entry
        chosen = related or eps          # ตัดลิงก์ตอนของเรื่องอื่นใน sidebar ออก
        return dict(sorted(chosen.items()))

    def meta(self, item_id: str, mtype_hint: str | None = None):
        key = ("meta", item_id, mtype_hint)
        cached = self.cache.get(key, TTL)
        if cached is not None:
            return cached
        info = self._info(item_id, mtype_hint)
        if not info:
            return None
        soup = self._soup(info["url"])
        if soup is None:
            return None
        eps = self._episode_links(soup, info["url"])
        self.episodes[item_id] = eps
        mtype = mtype_hint or info.get("type") or self.CONTENT_TYPE
        desc = self._meta_content(soup, "og:description") or self._meta_content(soup, "description")
        meta = {"id": item_id, "type": mtype, "name": info["name"],
                "poster": info["poster"], "background": info["poster"],
                "posterShape": "poster", "description": _clean(desc)}
        if mtype == "movie":
            meta["behaviorHints"] = {"defaultVideoId": item_id}
        else:
            videos = [{"id": f"{item_id}:1:{ep}", "title": v["title"], "season": 1,
                       "episode": ep, "thumbnail": info["poster"]} for ep, v in eps.items()]
            meta["videos"] = videos or [{"id": f"{item_id}:1:1", "title": info["name"],
                                         "season": 1, "episode": 1, "thumbnail": info["poster"]}]
        self.cache.put(key, meta)
        return meta

    # ---------- Streams ----------
    @staticmethod
    def _split_video_id(video_id: str):
        parts = video_id.rsplit(":", 2)
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            return parts[0], int(parts[2])
        return video_id, None

    @staticmethod
    def _is_ad_url(url: str) -> bool:
        u = url.lower()
        return any(tok in u for tok in (
            "15sec", "30sec", "60sec", "/ad/", "/ads/", "_ad_", "-ad-",
            "promo", "banner", "sponsor", "1xbet", "ufa", "pgslot", "slot",
            "casino", "poker", "doubleclick", "googlesyndication", "facebook.com",
        ))

    def _stream_hints(self, referer: str, binge_group: str) -> dict:
        origin = self._origin(referer) if referer.startswith("http") else self.BASE
        return {
            "notWebReady": True,
            "bingeGroup": binge_group,
            "proxyHeaders": {
                "request": {
                    "Referer": referer,
                    "Origin": origin,
                    "User-Agent": UA,
                }
            },
        }

    def _find_media(self, url: str, referer: str | None = None, depth: int = 0):
        if MEDIA_RE.search(url) and not self._is_ad_url(url):
            ref = referer or (self._origin(url) + "/")
            return [(url, ref)]
        body = self._get(url, referer)
        if not body:
            return []
        text = html.unescape(body.replace("\\/", "/"))
        ref_origin = self._origin(url) + "/"
        found = []
        for m in MEDIA_RE.findall(text):
            full_m = ("https:" + m) if m.startswith("//") else m
            if not self._is_ad_url(full_m):
                found.append((full_m, ref_origin))
        soup = BeautifulSoup(body, "html.parser")
        for tag in soup.select("video source[src], video[src]"):
            src = (tag.get("src") or "").strip()
            if src and not src.startswith(("data:", "blob:")):
                full_src = urllib.parse.urljoin(url, src)
                if not self._is_ad_url(full_src):
                    found.append((full_src, ref_origin))
        if depth < 3 and MAX_IFRAMES:
            frames = []
            for fr in soup.select("iframe"):
                src = (
                    fr.get("src")
                    or fr.get("data-src")
                    or fr.get("data-lazy-src")
                    or fr.get("data-litespeed-src")
                    or ""
                ).strip()
                if not src or src.startswith(("about:", "javascript:")):
                    continue
                full_src = urllib.parse.urljoin(url, src)
                if not self._is_ad_url(full_src):
                    frames.append(full_src)
            for src in frames[:MAX_IFRAMES]:
                found.extend(self._find_media(src, referer=url, depth=depth + 1))
        unique, seen = [], set()
        for media, ref in found:
            if media not in seen:
                seen.add(media)
                unique.append((media, ref))
        unique.sort(key=lambda pair: (0 if ".m3u8" in pair[0].lower() else 1))
        return unique

    def streams(self, video_id: str) -> list[dict]:
        item_id, ep = self._split_video_id(video_id)
        key = ("streams", video_id)
        cached = self.cache.get(key, STREAM_TTL)
        if cached is not None:
            return cached
        info = self._info(item_id)
        if not info:
            return []
        watch_url = info["url"]
        if ep is not None:
            eps = self.episodes.get(item_id)
            if eps is None:
                soup = self._soup(info["url"])
                eps = self._episode_links(soup, info["url"]) if soup else {}
                self.episodes[item_id] = eps
            if ep in eps:
                watch_url = eps[ep]["url"]
            elif ep != 1:
                return []
        result = []
        for i, (url, referer) in enumerate(self._find_media(watch_url), 1):
            q = QUALITY_RE.search(url)
            quality = f"{q.group(1)}p" if q else ("HLS" if ".m3u8" in url.lower() else "MP4")
            title = info["name"] + (f" - ตอนที่ {ep}" if ep else "") + f"\nลิงก์ {i}"
            result.append({
                "name": f"{self.NAME}\n{quality}",
                "title": title,
                "url": url,
                "behaviorHints": self._stream_hints(referer, f"{self.ID_PREFIX}{quality}"),
            })
        if result:
            self.cache.put(key, result)
        return result

    def stats(self) -> dict:
        return {"known_items": len(self.items), "last_error": self.last_error,
                "categories": dict(self.resolved)}
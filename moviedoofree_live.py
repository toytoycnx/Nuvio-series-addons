"""
Live source for moviesdoofree.com — HTML scrape edition.

Catalog  -> home "/" or "/ดู/category/<slug>/" + "/page/N/"
            (div.movie-box cards carry name + poster + detail URL)
Meta     -> single "movie" item (site has no series)
Stream   -> detail page iframe play.php?vid=XXX
            -> play.php page jwplayer file: '...m3u8'
            (fallback template m3u8data.com/movie/<vid>.mp4/playlist.m3u8)

Same interface as indy_live.py / ezmovie_live.py.
"""
from __future__ import annotations

import html as ihtml
import os
import re
import threading
import time
import urllib.parse
from typing import Any

import requests
from bs4 import BeautifulSoup

ENABLED = os.environ.get("MDO_LIVE", "1") not in ("0", "false", "False", "")
BASE = os.environ.get("MDO_BASE", "https://moviesdoofree.com").rstrip("/")
PREFIX = "/ดู"  # site mounts everything under this Thai path
REFERER = BASE + "/"
TTL_CATALOG = int(os.environ.get("MDO_TTL", "900"))
TTL_STREAM = int(os.environ.get("MDO_STREAM_TTL", "3600"))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")

ID_PREFIX = "m3u_mdo_"
TIMEOUT = 25
PER_PAGE = 32  # observed items per listing page
SEARCH_PAGES = 8  # upstream pages scanned per search query

RE_IFRAME_VID = re.compile(r"play\.php\?vid=([A-Za-z0-9]+)")
RE_PLAYER_FILE = re.compile(r"file:\s*['\"]([^'\"]+?\.m3u8[^'\"]*)['\"]")
M3U8_TEMPLATE = "https://m3u8data.com/movie/{vid}.mp4/playlist.m3u8"

# catalog_id -> (path under BASE, display name)
# path "" = home; "/ดู/category/<encoded-slug>/" = genre
CATALOG_DEFS = [
    ("new",        "",                                            "DooFree หนังใหม่"),
    ("action",     f"{PREFIX}/category/%e0%b8%9a%e0%b8%b9%e0%b9%8a/",        "DooFree แอ็คชั่น"),
    ("drama",      f"{PREFIX}/category/drama/",                              "DooFree Drama"),
    ("drama_th",   f"{PREFIX}/category/%e0%b8%94%e0%b8%a3%e0%b8%b2%e0%b8%a1%e0%b9%88%e0%b8%b2/", "DooFree ดราม่า"),
    ("animation",  f"{PREFIX}/category/%e0%b9%81%e0%b8%ad%e0%b8%99%e0%b8%99%e0%b8%b4%e0%b9%80%e0%b8%a1%e0%b8%8a%e0%b8%b1%e0%b9%88%e0%b8%99/", "DooFree Animation"),
    ("cartoon",    f"{PREFIX}/category/%e0%b8%81%e0%b8%b2%e0%b8%a3%e0%b9%8c%e0%b8%95%e0%b8%b9%e0%b8%99-%e0%b8%ad%e0%b8%99%e0%b8%b4%e0%b9%80%e0%b8%a1%e0%b8%8a%e0%b8%b1%e0%b9%88%e0%b8%99/", "DooFree การ์ตูน-อนิเมชั่น"),
    ("comedy",     f"{PREFIX}/category/%e0%b8%95%e0%b8%a5%e0%b8%81/",         "DooFree ตลก"),
    ("romance",    f"{PREFIX}/category/%e0%b8%ab%e0%b8%99%e0%b8%b1%e0%b8%87%e0%b8%a3%e0%b8%b1%e0%b8%81-%e0%b9%82%e0%b8%a3%e0%b9%81%e0%b8%a1%e0%b8%99%e0%b8%95%e0%b8%b4%e0%b8%81/", "DooFree รักโรแมนติก"),
    ("horror",     f"{PREFIX}/category/%e0%b8%a3%e0%b8%b0%e0%b8%97%e0%b8%b6%e0%b8%81%e0%b8%82%e0%b8%a7%e0%b8%b1%e0%b8%8d/", "DooFree สยองขวัญ"),
    ("cn",         f"{PREFIX}/category/%e0%b8%ab%e0%b8%99%e0%b8%b1%e0%b8%87%e0%b8%88%e0%b8%b5%e0%b8%99/",   "DooFree หนังจีน"),
    ("fantasy",    f"{PREFIX}/category/%e0%b8%88%e0%b8%b4%e0%b8%99%e0%b8%95%e0%b8%99%e0%b8%b2%e0%b8%81%e0%b8%b2%e0%b8%a3/", "DooFree จินตนาการ"),
    ("family",     f"{PREFIX}/category/%e0%b8%84%e0%b8%a3%e0%b8%ad%e0%b8%9a%e0%b8%84%e0%b8%a3%e0%b8%b1%e0%b8%a7/", "DooFree ครอบครัว"),
    ("thriller",   f"{PREFIX}/category/thriller-2/",                          "DooFree ระทึกขวัญ"),
    ("war",        f"{PREFIX}/category/war/",                                 "DooFree สงคราม"),
    ("western",    f"{PREFIX}/category/western/",                              "DooFree คาวบอย"),
    ("documentary",f"{PREFIX}/category/%e0%b8%aa%e0%b8%b2%e0%b8%a3%e0%b8%84%e0%b8%94%e0%b8%b5/", "DooFree สารคดี"),
]
CATALOG_PATHS = {cid: path for cid, path, _n in CATALOG_DEFS}
CATALOG_NAMES = {cid: n for cid, _p, n in CATALOG_DEFS}
CAT_ID_TO_WP = {cid: path for cid, path, _n in CATALOG_DEFS}  # owns_catalog


class _TTLCache:
    def __init__(self) -> None:
        self._d: dict[Any, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: Any, ttl: int, allow_stale: bool = False) -> Any:
        with self._lock:
            hit = self._d.get(key)
        if hit and (allow_stale or time.time() - hit[0] < ttl):
            return hit[1]
        return None

    def put(self, key: Any, value: Any) -> None:
        with self._lock:
            self._d[key] = (time.time(), value)
            if len(self._d) > 3000:
                for k in sorted(self._d, key=lambda k: self._d[k][0])[:800]:
                    self._d.pop(k, None)


def _slug_of(detail_url: str) -> str:
    """Last path segment (still percent-encoded) e.g. 'bad-day-2026-...%a0/'."""
    path = urllib.parse.urlparse(detail_url).path.strip("/")
    return path.rsplit("/", 1)[-1] if path else ""


def _item_id(detail_url: str) -> str:
    # decoded slug: FastAPI hands us the percent-decoded path segment,
    # so ids must be stored decoded to match lookups
    return ID_PREFIX + urllib.parse.unquote(_slug_of(detail_url))


def _url_of(item_id: str) -> str:
    """Reconstruct detail URL from item id (slug is reversible)."""
    slug = item_id[len(ID_PREFIX):]
    return f"{BASE}{PREFIX}/{urllib.parse.quote(slug, safe='-_.~')}/"


class MoviesDooFreeLive:
    CAT_ID_TO_WP = CAT_ID_TO_WP

    def __init__(self) -> None:
        self._cache = _TTLCache()
        self._items: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._sess = requests.Session()
        self._sess.headers.update({
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "th-TH,th;q=0.9,en-US;q=0.8",
            "Referer": REFERER,
        })
        _proxy = os.environ.get("PROVIDER_PROXY", "").strip()
        if _proxy:
            self._sess.proxies.update({"http": _proxy, "https": _proxy})
        self._last_error: str | None = None

    def _get(self, url: str, timeout: int = TIMEOUT) -> requests.Response | None:
        for attempt in range(2):
            try:
                r = self._sess.get(url, timeout=timeout)
                if r.status_code in (400, 404):
                    return None
                if r.status_code == 200:
                    r.encoding = "utf-8"
                    return r
                self._last_error = f"HTTP {r.status_code} {url}"
            except Exception as e:
                self._last_error = f"{type(e).__name__}: {e}"
            time.sleep(2 * (attempt + 1))
        return None

    # ---------- catalog ----------
    def _parse_listing(self, html_text: str) -> list[dict[str, Any]]:
        soup = BeautifulSoup(html_text, "html.parser")
        items = []
        for box in soup.select("div.movie-box"):
            a = box.select_one("div.movie-title a")
            if not a or not a.get("href"):
                continue
            url = urllib.parse.urljoin(REFERER, a["href"])
            name = a.get_text(strip=True)
            img_a = box.select_one("div.movie-image a")
            poster = ""
            if img_a:
                img = img_a.find("img")
                if img:
                    poster = img.get("src") or img.get("data-src") or ""
            if not name and img_a:
                img = img_a.find("img")
                name = (img.get("alt") if img else "") or ""
            if not name or not url:
                continue
            item_id = _item_id(url)
            items.append({"id": item_id, "url": url,
                          "name": ihtml.unescape(name), "poster": poster})
        # dedup keep order
        seen, out = set(), []
        for it in items:
            if it["id"] in seen:
                continue
            seen.add(it["id"])
            out.append(it)
        return out

    def _catalog_page(self, catalog_id: str, page: int,
                      search: str | None) -> list[dict[str, Any]]:
        path = CATALOG_PATHS.get(catalog_id)
        if path is None:
            return []
        base_path = (path or "/").rstrip("/")
        url = BASE + base_path + (f"/page/{page}/" if page > 1 else "/")
        r = self._get(url)
        if not r:
            return []
        items = self._parse_listing(r.text)
        if search:
            q = search.strip().lower()
            items = [it for it in items if q in it["name"].lower()]
        out = []
        for it in items:
            info = {"id": it["id"], "url": it["url"], "name": it["name"],
                    "poster": it["poster"], "type": "movie"}
            with self._lock:
                self._items[it["id"]] = info
            out.append({
                "id": it["id"], "type": "movie", "name": it["name"],
                "poster": it["poster"], "posterShape": "poster",
            })
        return out

    def catalogs(self) -> list[dict[str, Any]]:
        return [{
            "type": "movie", "id": cid, "name": name,
            "extra": [{"name": "search", "isRequired": False},
                      {"name": "skip", "isRequired": False}],
        } for cid, _p, name in CATALOG_DEFS]

    def catalog(self, search: str | None, genre: str | None, skip: int,
                page_size: int, catalog_id: str | None = None
                ) -> list[dict[str, Any]]:
        if catalog_id not in CATALOG_PATHS:
            return []
        if search and search.strip():
            return self._search(catalog_id, search.strip(), skip, page_size)
        first_page = skip // PER_PAGE + 1
        offset = skip % PER_PAGE
        need = offset + page_size
        window: list[dict[str, Any]] = []
        for p in range(first_page, first_page + 10):
            ck = ("cat", catalog_id, p, "")
            items = self._cache.get(ck, TTL_CATALOG)
            if items is None:
                items = self._catalog_page(catalog_id, p, None)
                if items:
                    self._cache.put(ck, items)
            window.extend(items)
            if len(window) >= need or not items:
                break
        return window[offset:offset + page_size]

    def _search(self, catalog_id: str, q: str, skip: int,
                page_size: int) -> list[dict[str, Any]]:
        ck = ("search", catalog_id, q.lower())
        items = self._cache.get(ck, TTL_CATALOG)
        if items is None:
            items = []
            for p in range(1, SEARCH_PAGES + 1):
                page_items = self._catalog_page(catalog_id, p, q)
                if not page_items:
                    break
                items.extend(page_items)
                if len(items) >= skip + page_size:
                    break
            if items:
                self._cache.put(ck, items)
        return items[skip:skip + page_size]

    # ---------- detail / stream ----------
    def _detail_info(self, item_id: str) -> dict[str, Any]:
        info = self._items.get(item_id)
        if info:
            return info
        slug = item_id[len(ID_PREFIX):]
        if not slug:
            return None
        # reconstruct a minimal info from the reversible id
        name = urllib.parse.unquote(slug).replace("-", " ")
        return {"id": item_id, "url": _url_of(item_id),
                "name": name, "poster": "", "type": "movie"}

    def _vid_of(self, detail_url: str) -> str | None:
        r = self._get(detail_url)
        if r is None:
            return None
        m = RE_IFRAME_VID.search(r.text)
        return m.group(1) if m else None

    def _streams_for_vid(self, vid: str) -> list[str]:
        play_url = f"{BASE}/play.php?vid={vid}"
        r = self._get(play_url)
        if r is not None:
            urls = []
            for m in RE_PLAYER_FILE.findall(r.text):
                u = m.replace("\\/", "/")
                if u not in urls:
                    urls.append(u)
            if urls:
                return urls
        return [M3U8_TEMPLATE.format(vid=vid)]

    def meta(self, item_id: str,
             mtype_hint: str | None = None) -> dict[str, Any] | None:
        if not item_id.startswith(ID_PREFIX):
            return None
        info = self._detail_info(item_id)
        if not info:
            return None
        return {
            "id": item_id, "type": "movie", "name": info["name"],
            "poster": info["poster"], "background": info["poster"],
            "posterShape": "poster", "description": "",
            "videos": [{"id": f"{item_id}:1:1", "title": "Full",
                        "season": 1, "episode": 1,
                        "thumbnail": info["poster"]}],
        }

    def streams(self, video_id: str) -> list[dict[str, Any]]:
        if not video_id.startswith(ID_PREFIX):
            return []
        try:
            sid, _season, _ep = video_id.rsplit(":", 2)
        except ValueError:
            return []
        key = ("stream", video_id)
        cached = self._cache.get(key, TTL_STREAM)
        if cached is not None:
            return cached
        info = self._detail_info(sid)
        if not info:
            return []
        vid = self._vid_of(info["url"])
        if not vid:
            return []
        urls = self._streams_for_vid(vid)
        result = [{
            "name": f"พากย์ไทย {i+1}" if len(urls) > 1 else "HD",
            "title": f"{info['name']}",
            "url": u,
            "behaviorHints": {"notWebReady": True,
                              "proxyHeaders": {"request": {"Referer": REFERER}}},
        } for i, u in enumerate(urls)]
        if result:
            self._cache.put(key, result)
        return result

    def poster_source(self, item_id: str) -> str:
        info = self._items.get(item_id) or {}
        return info.get("poster", "")

    def name_of(self, item_id: str) -> str:
        info = self._items.get(item_id) or {}
        return info.get("name", "")

    def stats(self) -> dict[str, Any]:
        return {"mdo_live": ENABLED, "mdo_known_items": len(self._items),
                "mdo_last_error": self._last_error}


MDO = MoviesDooFreeLive()

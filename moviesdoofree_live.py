"""
Live catalog for moviesdoofree.com (WordPress REST API + best-effort stream resolver).

- Standard library only, in-memory TTL cache with stale fallback
- Catalog / search -> public WordPress REST API (/wp-json/wp/v2/posts)
- Meta             -> title, poster, excerpt
- Stream           -> attempts best-effort extraction on demand in streams()
                      (direct media / iframe player with Referer), with
                      fallback to `externalUrl` opening the movie's own page

Environment variables:
- MDO_LIVE=1
- MDO_EXTRACT=1        (0 to disable HTML/iframe extraction and return externalUrl only)
- MDO_BASE=https://moviesdoofree.com
- MDO_TYPE=movie
- MDO_TTL=300          (catalog cache, seconds)
- MDO_META_TTL=600     (meta cache, seconds)
- MDO_STREAM_TTL=180   (extracted stream cache, seconds)
"""
from __future__ import annotations

import html
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

ENABLED = os.environ.get("MDO_LIVE", "1") not in ("0", "false", "False", "")
EXTRACT_STREAMS = os.environ.get("MDO_EXTRACT", "1") not in ("0", "false", "False", "")
BASE = os.environ.get("MDO_BASE", "https://moviesdoofree.com").rstrip("/")
TTL_CATALOG = int(os.environ.get("MDO_TTL", "300"))
TTL_META = int(os.environ.get("MDO_META_TTL", "600"))
TTL_STREAM = int(os.environ.get("MDO_STREAM_TTL", "180"))
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"

CONTENT_TYPE = os.environ.get("MDO_TYPE", "movie")

ID_PREFIX = "m3u_mdo_"   # must start with addon.ID_PREFIX ("m3u_")
CATALOG_ID = "mdo_movies_new"
SEARCH_CATALOG_ID = "mdo_movies_search"
SEARCH_FIELDS = "id,slug,link,title,excerpt,modified_gmt,jetpack_featured_media_url"

RE_TAG = re.compile(r"<[^>]+>")
RE_IFRAME_SRC = re.compile(r"""<iframe[^>]+src=["']([^"']+)["']""", re.IGNORECASE)
RE_SOURCE_SRC = re.compile(r"""<(?:video|source)[^>]+src=["']([^"']+)["']""", re.IGNORECASE)
RE_MEDIA_URL = re.compile(
    r"""https?://[^\s"'<>\\]+\.(?:m3u8|mp4|mkv|webm)(?:\?[^\s"'<>\\]*)?""",
    re.IGNORECASE,
)


def clean_text(raw: str) -> str:
    text = RE_TAG.sub(" ", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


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
            if len(self._d) > 2000:
                for k in sorted(self._d, key=lambda k: self._d[k][0])[:500]:
                    self._d.pop(k, None)


class MoviesDooFreeLive:
    def __init__(self) -> None:
        self._cache = _TTLCache()
        self._posts: dict[str, dict[str, Any]] = {}  # slug -> basic info
        self._lock = threading.Lock()
        self._last_error: str | None = None

    # ---------- HTTP ----------
    def _get(self, url: str, referer: str | None = None) -> str | None:
        headers = {
            "User-Agent": UA,
            "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        }
        if referer:
            headers["Referer"] = referer
        for _attempt in range(2):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=20) as r:
                    return r.read().decode("utf-8", "replace")
            except urllib.error.HTTPError as e:
                if e.code in (400, 404):
                    return None
                self._last_error = f"HTTP {e.code} {url}"
                if e.code in (403, 429):
                    return None
            except Exception as e:  # noqa: BLE001
                self._last_error = f"{type(e).__name__}: {e}"
            time.sleep(1.5)
        return None

    @staticmethod
    def _normalize_url(raw_url: str, page_url: str) -> str:
        cleaned = html.unescape(raw_url.strip().replace("\\/", "/"))
        if cleaned.startswith("//"):
            return "https:" + cleaned
        return urllib.parse.urljoin(page_url, cleaned)

    @staticmethod
    def _is_direct_media(url: str) -> bool:
        path = urllib.parse.urlparse(url).path.lower()
        return path.endswith((".m3u8", ".mp4", ".mkv", ".webm"))

    def _extract_from_html(self, html_body: str, page_url: str, depth: int = 0) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        seen: set[str] = set()

        def add_stream(entry: dict[str, Any]) -> None:
            key = entry.get("url") or entry.get("externalUrl") or ""
            if not key or key in seen:
                return
            seen.add(key)
            found.append(entry)

        for match in RE_SOURCE_SRC.findall(html_body) + RE_MEDIA_URL.findall(html_body):
            url = self._normalize_url(match, page_url)
            if self._is_direct_media(url):
                add_stream({
                    "name": "MoviesDooFree",
                    "title": "Direct Stream",
                    "url": url,
                    "behaviorHints": {
                        "notWebReady": True,
                        "proxyHeaders": {"request": {"Referer": page_url, "User-Agent": UA}},
                    },
                })

        if depth < 1:
            for raw_src in RE_IFRAME_SRC.findall(html_body):
                iframe_url = self._normalize_url(raw_src, page_url)
                if not iframe_url.startswith(("http://", "https://")):
                    continue
                if self._is_direct_media(iframe_url):
                    add_stream({
                        "name": "MoviesDooFree",
                        "title": "Player Frame",
                        "url": iframe_url,
                        "behaviorHints": {
                            "notWebReady": True,
                            "proxyHeaders": {"request": {"Referer": page_url, "User-Agent": UA}},
                        },
                    })
                    continue
                sub_html = self._get(iframe_url, referer=page_url)
                if sub_html:
                    for sub_entry in self._extract_from_html(sub_html, iframe_url, depth=depth + 1):
                        add_stream(sub_entry)

        return found

    # ---------- catalog ----------
    def _remember(self, post: dict[str, Any]) -> dict[str, Any]:
        slug = str(post.get("slug") or post["id"])
        info = {
            "id": str(post["id"]),
            "slug": slug,
            "link": post["link"],
            "name": html.unescape(post.get("title", {}).get("rendered", "")),
            "logo": post.get("jetpack_featured_media_url") or "",
            "description": clean_text(post.get("excerpt", {}).get("rendered", "")),
            "modified": post.get("modified_gmt", ""),
        }
        with self._lock:
            self._posts[slug] = info
        return info

    def _fetch_posts(self, page: int, page_size: int, search: str) -> list[dict[str, Any]] | None:
        q: dict[str, Any] = {"per_page": page_size, "page": page, "_fields": SEARCH_FIELDS}
        if search:
            q.update({"search": search, "orderby": "relevance"})
        else:
            q.update({"orderby": "modified", "order": "desc"})
        body = self._get(f"{BASE}/wp-json/wp/v2/posts?{urllib.parse.urlencode(q)}")
        try:
            data = json.loads(body) if body else None
        except ValueError:
            return None
        return data if isinstance(data, list) else None

    def catalog(self, search: str | None, genre: str | None, skip: int, page_size: int) -> list[dict[str, Any]]:
        page = skip // page_size + 1
        term = re.sub(r"\s+", " ", (search or "").strip())
        key = ("cat", page, page_size, term.lower())
        posts = self._cache.get(key, TTL_CATALOG)
        if posts is None:
            posts = self._fetch_posts(page, page_size, term)
            if posts == [] and term and " " in term and page == 1:
                posts = self._fetch_posts(page, page_size, max(term.split(), key=len))
            if posts is None:
                posts = self._cache.get(key, 0, allow_stale=True) or []
            else:
                self._cache.put(key, posts)
        metas = []
        for p in posts:
            try:
                info = self._remember(p)
            except KeyError:
                continue
            if genre and genre not in info["name"]:
                continue
            metas.append({
                "id": ID_PREFIX + info["slug"],
                "type": CONTENT_TYPE,
                "name": info["name"],
                "poster": info["logo"],
                "posterShape": "poster",
            })
        return metas

    # ---------- meta ----------
    def _load_post(self, slug: str) -> dict[str, Any] | None:
        """Needed after a server restart when the client requests an id directly."""
        q = urllib.parse.urlencode({"slug": slug, "_fields": SEARCH_FIELDS})
        body = self._get(f"{BASE}/wp-json/wp/v2/posts?{q}")
        try:
            data = json.loads(body) if body else None
            if isinstance(data, list) and data:
                return self._remember(data[0])
        except (ValueError, KeyError):
            pass
        return None

    @staticmethod
    def _slug_of(item_id: str) -> str:
        """Accept 'm3u_mdo_<slug>' and 'm3u_mdo_<slug>:<season>:<episode>'."""
        base = item_id.split(":", 1)[0]
        return base[len(ID_PREFIX):]

    def meta(self, item_id: str) -> dict[str, Any] | None:
        if not item_id.startswith(ID_PREFIX):
            return None
        item_id = item_id.split(":", 1)[0]
        slug = self._slug_of(item_id)
        key = ("meta", slug)
        cached = self._cache.get(key, TTL_META)
        if cached is not None:
            return cached
        info = self._posts.get(slug) or self._load_post(slug)
        if not info:
            return self._cache.get(key, 0, allow_stale=True)
        result: dict[str, Any] = {
            "id": item_id,
            "type": CONTENT_TYPE,
            "name": info["name"],
            "poster": info["logo"],
            "background": info["logo"],
            "posterShape": "poster",
            "description": info.get("description") or info["name"],
        }
        if CONTENT_TYPE != "movie":
            result["videos"] = [{
                "id": f"{item_id}:1:1", "title": "Full",
                "season": 1, "episode": 1, "thumbnail": info["logo"],
            }]
        self._cache.put(key, result)
        return result

    # ---------- stream ----------
    def streams(self, video_id: str) -> list[dict[str, Any]]:
        """Extract direct/iframe streams on demand; always keep externalUrl fallback."""
        if not video_id.startswith(ID_PREFIX):
            return []
        slug = self._slug_of(video_id)
        info = self._posts.get(slug) or self._load_post(slug)
        page_url = (info or {}).get("link") or ""
        if not page_url:
            return []

        fallback = [{
            "name": "MoviesDooFree",
            "title": f"เปิดหน้าเว็บ - {info['name']}",
            "externalUrl": page_url,
        }]
        if not EXTRACT_STREAMS:
            return fallback

        key = ("stream", slug)
        cached = self._cache.get(key, TTL_STREAM)
        if cached is not None:
            return cached or fallback

        page_html = self._get(page_url, referer=BASE + "/")
        extracted = self._extract_from_html(page_html, page_url) if page_html else []
        result = extracted + fallback if extracted else fallback
        self._cache.put(key, result)
        return result

    def poster_source(self, item_id: str) -> str:
        info = self._posts.get(self._slug_of(item_id)) or {}
        return info.get("logo", "")

    def name_of(self, item_id: str) -> str:
        info = self._posts.get(self._slug_of(item_id)) or {}
        return info.get("name", "")

    def stats(self) -> dict[str, Any]:
        return {
            "mdo_live": ENABLED,
            "mdo_extract": EXTRACT_STREAMS,
            "mdo_known_posts": len(self._posts),
            "mdo_last_error": self._last_error,
        }


MDO = MoviesDooFreeLive()

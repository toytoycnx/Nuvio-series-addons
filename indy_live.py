"""
Live source for indy-anime.net (no M3U, no GitHub upload needed).

Catalog  -> WordPress REST API (posts ordered by last-modified)
Meta     -> scrape the series page for its episode list (cached)
Stream   -> scrape the episode page only when the user presses play

Everything is cached in memory for a short time (INDY_TTL seconds), so new
series / new episodes on the website show up within a few minutes.
Standard library only.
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

ENABLED = os.environ.get("INDY_LIVE", "1") not in ("0", "false", "False", "")
BASE = os.environ.get("INDY_BASE", "https://indy-anime.net").rstrip("/")
HLS_TEMPLATE = os.environ.get(
    "INDY_HLS_TEMPLATE",
    "https://hls.animeindy.com:8443/vid/{id}/video.mp4/playlist.m3u8",
)
REFERER = os.environ.get("INDY_REFERER", "https://indy.team-indy.net/")
TTL_CATALOG = int(os.environ.get("INDY_TTL", "300"))       # catalog pages
TTL_META = int(os.environ.get("INDY_META_TTL", "600"))     # episode lists
TTL_STREAM = int(os.environ.get("INDY_STREAM_TTL", "1800"))  # resolved links
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"

# Content type shown in Nuvio/Stremio. "anime" puts the addon under the Anime
# row; set INDY_TYPE=series to go back to the old behaviour.
CONTENT_TYPE = os.environ.get("INDY_TYPE", "anime")

ID_PREFIX = "m3u_indy_"
CATALOG_ID = "indy_anime_new"
SEARCH_CATALOG_ID = "indy_anime_search"
SEARCH_FIELDS = "id,link,title,modified_gmt,jetpack_featured_media_url"

# One home-screen row per WordPress category on indy-anime.net:
# (catalog id, display name, WordPress category id)
CATEGORIES = [
    ("indy_cat_286", "Indy อนิเมะพากย์ไทย", 286),
    ("indy_cat_287", "Indy อนิเมะซับไทย", 287),
    ("indy_cat_292", "Indy อนิเมะจีน", 292),
    ("indy_cat_289", "Indy อนิเมะจบแล้ว", 289),
    ("indy_cat_290", "Indy อนิเมะยังไม่จบ", 290),
    ("indy_cat_3736", "Indy อนิเมะเก่า", 3736),
    ("indy_cat_291", "Indy เดอะมูฟวี่", 291),
]
CATEGORY_BY_CATALOG = {cid: wid for cid, _name, wid in CATEGORIES}

RE_EP = re.compile(
    r'<li[^>]*class="mvp"[^>]*>\s*<a href="([^"]+)"[\s\S]*?<span class="ep-num">\s*([\d.]+)\s*</span>')
RE_IFRAME = re.compile(r'<iframe[^>]+id="indyiframe"[^>]+src="([^"]+)"', re.I)
RE_VID = re.compile(r'/(?:embed3?|server2)/([A-Za-z0-9_-]+)')
RE_PLAYERLINK = re.compile(r'var\s+playerlink\s*=\s*"([^"]+\.m3u8[^"]*)"')


def lang_of(title: str) -> str:
    if "พากย์ไทย" in title:
        return "พากย์ไทย"
    if "ซับไทย" in title:
        return "ซับไทย"
    return ""


def group_name(title: str) -> str:
    base = re.split(r"\s*(?:ตอนที่|ตอน)\s*\d", title)[0]
    base = re.sub(r"\s*(?:พากย์ไทย|ซับไทย)\s*", " ", base)
    base = re.sub(r"[\",]", " ", base)
    base = re.sub(r"\s+", " ", base).strip(" -–")
    lg = lang_of(title)
    return f"{base} ({lg})" if lg else base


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
            if len(self._d) > 2000:  # crude size cap
                for k in sorted(self._d, key=lambda k: self._d[k][0])[:500]:
                    self._d.pop(k, None)


def _released(ep: int) -> str:
    """Synthetic, strictly increasing air date so players can order episodes
    and find the next one (the site gives no real dates)."""
    import datetime
    return (datetime.date(2000, 1, 1) + datetime.timedelta(days=int(ep))).isoformat() + "T00:00:00.000Z"


class IndyLive:
    def __init__(self) -> None:
        self._cache = _TTLCache()
        self._posts: dict[str, dict[str, Any]] = {}   # post id -> basic info
        self._lock = threading.Lock()
        self._last_error: str | None = None

    # ---------- HTTP ----------
    def _get(self, url: str, referer: str | None = None) -> str | None:
        headers = {"User-Agent": UA}
        if referer:
            headers["Referer"] = referer
        for attempt in range(2):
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
            except Exception as e:  # network / timeout
                self._last_error = f"{type(e).__name__}: {e}"
            time.sleep(1.5)
        return None

    # ---------- catalog ----------
    def _remember(self, post: dict[str, Any]) -> dict[str, Any]:
        pid = str(post["id"])
        title = html.unescape(post["title"]["rendered"])
        info = {
            "pid": pid,
            "link": post["link"],
            "title": title,
            "name": group_name(title) or title,
            "logo": post.get("jetpack_featured_media_url") or "",
            "modified": post.get("modified_gmt", ""),
        }
        with self._lock:
            self._posts[pid] = info
        return info

    def _fetch_posts(self, page: int, page_size: int, search: str,
                     category: int | None = None) -> list[dict[str, Any]] | None:
        q = {"per_page": page_size, "page": page, "_fields": SEARCH_FIELDS}
        if category:
            q["categories"] = category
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

    def catalog(self, search: str | None, genre: str | None, skip: int,
                page_size: int, category: int | None = None,
                with_modified: bool = False) -> list[dict[str, Any]]:
        page = skip // page_size + 1
        term = re.sub(r"\s+", " ", (search or "").strip())
        key = ("cat", page, page_size, term.lower(), category)
        posts = self._cache.get(key, TTL_CATALOG)
        if posts is None:
            posts = self._fetch_posts(page, page_size, term, category)
            if posts == [] and term and " " in term and page == 1:
                # multi-word query found nothing: try the longest single word
                posts = self._fetch_posts(page, page_size, max(term.split(), key=len), category)
            if posts is None:   # fall back to stale data if the site hiccups
                posts = self._cache.get(key, 0, allow_stale=True) or []
            else:
                self._cache.put(key, posts)
        metas = []
        for p in posts:
            info = self._remember(p)
            if genre in ("พากย์ไทย", "ซับไทย") and genre not in info["title"]:
                continue
            meta = {
                "id": ID_PREFIX + info["pid"],
                "type": CONTENT_TYPE,
                "name": info["name"],
                "poster": info["logo"],
                "posterShape": "poster",
            }
            if with_modified:  # used by addon.py to decide the NEW badge
                meta["_modified"] = info["modified"]
            metas.append(meta)
        return metas

    # ---------- meta ----------
    def _episodes(self, pid: str) -> dict[str, str] | None:
        """{episode number: watch page url}, scraped from the series page."""
        key = ("eps", pid)
        eps = self._cache.get(key, TTL_META)
        if eps is not None:
            return eps
        info = self._posts.get(pid) or self._load_post(pid)
        if not info:
            return self._cache.get(key, 0, allow_stale=True)
        page = self._get(info["link"])
        if not page:
            return self._cache.get(key, 0, allow_stale=True)
        eps = {}
        for href, num in RE_EP.findall(page):
            try:
                n = float(num)
            except ValueError:
                continue
            if n != int(n):
                continue  # skip special episodes like 5.5
            eps[str(int(n))] = html.unescape(href)
        self._cache.put(key, eps)
        return eps

    def _load_post(self, pid: str) -> dict[str, Any] | None:
        """Needed after a server restart when Nuvio asks for an id directly."""
        body = self._get(f"{BASE}/wp-json/wp/v2/posts/{pid}?_fields={SEARCH_FIELDS}")
        try:
            return self._remember(json.loads(body)) if body else None
        except (ValueError, KeyError):
            return None

    def meta(self, item_id: str) -> dict[str, Any] | None:
        if not item_id.startswith(ID_PREFIX):
            return None
        pid = item_id[len(ID_PREFIX):]
        eps = self._episodes(pid)
        info = self._posts.get(pid)
        if eps is None or not info:
            return None
        videos = [
            {"id": f"{item_id}:1:{n}", "title": f"ตอนที่ {n}", "season": 1,
             "episode": int(n), "thumbnail": info["logo"],
             "released": _released(n)}
            for n in sorted(eps, key=int)
        ]
        return {
            "id": item_id, "type": CONTENT_TYPE, "name": info["name"],
            "poster": info["logo"], "background": info["logo"],
            "posterShape": "poster", "description": f"{len(videos)} ตอน",
            "videos": videos,
        }

    # ---------- stream ----------
    def streams(self, video_id: str) -> list[dict[str, Any]]:
        if not video_id.startswith(ID_PREFIX):
            return []
        try:
            sid, _season, ep = video_id.rsplit(":", 2)
        except ValueError:
            return []
        pid = sid[len(ID_PREFIX):]
        key = ("stream", pid, ep)
        url = self._cache.get(key, TTL_STREAM)
        if url is None:
            eps = self._episodes(pid) or {}
            watch = eps.get(str(int(ep))) if ep.isdigit() else None
            if not watch:
                return []
            info = self._posts.get(pid) or {}
            wp = self._get(watch, referer=info.get("link"))
            m = RE_IFRAME.search(wp or "")
            if not m:
                return []
            iframe = html.unescape(m.group(1))
            vid = RE_VID.search(iframe)
            if not vid:
                return []
            url = HLS_TEMPLATE.format(id=vid.group(1))
            if os.environ.get("INDY_RESOLVE_EMBED") == "1":
                emb = self._get(iframe, referer=BASE + "/")
                pm = RE_PLAYERLINK.search(emb or "")
                if pm:
                    url = pm.group(1)
            self._cache.put(key, url)
        info = self._posts.get(pid) or {}
        stream: dict[str, Any] = {
            "name": "Indy Anime",
            "title": f"{info.get('name', 'Anime')} - ตอนที่ {ep}",
            "url": url,
        }
        if REFERER:
            stream["behaviorHints"] = {
                "bingeGroup": f"indy-{pid}",
                "notWebReady": True,
                "proxyHeaders": {"request": {"Referer": REFERER}},
            }
        return [stream]

    def poster_source(self, item_id: str) -> str:
        info = self._posts.get(item_id[len(ID_PREFIX):]) or {}
        return info.get("logo", "")

    def name_of(self, item_id: str) -> str:
        info = self._posts.get(item_id[len(ID_PREFIX):]) or {}
        return info.get("name", "")

    def stats(self) -> dict[str, Any]:
        return {"indy_live": ENABLED, "indy_known_posts": len(self._posts),
                "indy_last_error": self._last_error}


INDY = IndyLive()

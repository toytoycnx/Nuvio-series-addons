"""
Live source for anime-moka.com (no M3U, no GitHub upload needed).

Catalog  -> WordPress REST API (posts ordered by last-modified, with _embed for posters)
Meta     -> scrape the series page for its /watch/... episode list (cached)
Stream   -> scrape the episode page for the team-indy iframe only when the user presses play

Everything is cached in memory for a short time (MOKA_TTL seconds), so new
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

ENABLED = os.environ.get("MOKA_LIVE", "1") not in ("0", "false", "False", "")
BASE = os.environ.get("MOKA_BASE", "https://anime-moka.com").rstrip("/")
HLS_TEMPLATE = os.environ.get(
    "MOKA_HLS_TEMPLATE",
    "https://hls.animeindy.com:8443/vid/{id}/video.mp4/playlist.m3u8",
)
REFERER = os.environ.get("MOKA_REFERER", "https://moji2.team-indy.net/")
TTL_CATALOG = int(os.environ.get("MOKA_TTL", "300"))        # catalog pages
TTL_META = int(os.environ.get("MOKA_META_TTL", "600"))      # episode lists
TTL_STREAM = int(os.environ.get("MOKA_STREAM_TTL", "1800")) # resolved links
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"

# Content type shown in Nuvio/Stremio.
CONTENT_TYPE = os.environ.get("MOKA_TYPE", "anime")

ID_PREFIX = "m3u_moka_"
CATALOG_ID = "moka_anime_new"
SEARCH_CATALOG_ID = "moka_anime_search"

# One home-screen row per WordPress category on anime-moka.com:
# (catalog id, display name, WordPress category id)
CATEGORIES = [
    ("moka_cat_286", "Moka อนิเมะพากย์ไทย", 286),
    ("moka_cat_287", "Moka อนิเมะซับไทย", 287),
    ("moka_cat_7150", "Moka อนิเมะมาใหม่ 2023", 7150),
    ("moka_cat_292", "Moka อนิเมะจีน", 292),
    ("moka_cat_289", "Moka อนิเมะจบแล้ว", 289),
    ("moka_cat_290", "Moka อนิเมะยังไม่จบ", 290),
    ("moka_cat_291", "Moka เดอะมูฟวี่", 291),
]
CATEGORY_BY_CATALOG = {cid: wid for cid, _name, wid in CATEGORIES}
# anime-moka.com does not expose jetpack_featured_media_url; use _embed=wp:featuredmedia instead.
SEARCH_FIELDS = "id,link,title,modified_gmt,_links,_embedded"

RE_WATCH_LINK = re.compile(
    r'<a[^>]+href="(https?://[^"]*/watch/[^"]+)"[^>]*>([\s\S]*?)</a>',
    re.I,
)
RE_EP_TEXT = re.compile(r"ตอนที่\s*([\d.]+)")
RE_EP_URL = re.compile(r"-ep-([\d.]+)/?(?:[?#]|$)", re.I)
RE_OG_IMAGE = re.compile(
    r'<meta[^>]+property=["\x27]og:image["\x27][^>]+content=["\x27]([^"\x27]+)["\x27]',
    re.I,
)
RE_OG_DESC = re.compile(
    r'<meta[^>]+property=["\x27]og:description["\x27][^>]+content=["\x27]([^"\x27]+)["\x27]',
    re.I,
)
RE_IFRAME = re.compile(
    r'<iframe[^>]+src="([^"]*(?:team-indy\.net|/embed/)[^"]*)"',
    re.I,
)
RE_IFRAME_ANY = re.compile(r'<iframe[^>]+src="(https?://[^"]+)"', re.I)
RE_VID = re.compile(r"/(?:embed3?|server2)/([A-Za-z0-9_-]+)")
RE_PLAYERLINK = re.compile(r'var\s+playerlink\s*=\s*"([^"]+\.m3u8[^"]*)"')
RE_MEDIA_URL = re.compile(r'https?://[^"\x27\s<>]+\.(?:m3u8|mp4)[^"\x27\s<>]*', re.I)
RE_TAG = re.compile(r"<[^>]+>")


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


def _is_ad_media_url(url: str) -> bool:
    u = url.lower()
    bad_tokens = (
        "15sec", "30sec", "60sec",
        "/ad/", "/ads/", "_ad_", "-ad-", "ad_", "ad-",
        "promo", "banner", "sponsor", "logo",
        "1xbet", "ufa", "pgslot", "slot", "bet", "casino", "poker",
    )
    return any(tok in u for tok in bad_tokens)


def _featured_media_url(post: dict[str, Any]) -> str:
    embedded = post.get("_embedded") or {}
    media = embedded.get("wp:featuredmedia") or []
    if isinstance(media, list) and media:
        first = media[0] or {}
        if isinstance(first, dict):
            return first.get("source_url") or ""
    return ""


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


class MokaLive:
    def __init__(self) -> None:
        self._cache = _TTLCache()
        self._posts: dict[str, dict[str, Any]] = {}  # post id -> basic info
        self._lock = threading.Lock()
        self._last_error: str | None = None

    # ---------- HTTP ----------
    def _get(self, url: str, referer: str | None = None) -> str | None:
        headers = {"User-Agent": UA}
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
            except Exception as e:  # network / timeout
                self._last_error = f"{type(e).__name__}: {e}"
            time.sleep(1.5)
        return None

    # ---------- catalog ----------
    def _remember(self, post: dict[str, Any]) -> dict[str, Any]:
        pid = str(post["id"])
        title = html.unescape(post["title"]["rendered"])
        prev = self._posts.get(pid) or {}
        logo = _featured_media_url(post) or prev.get("logo", "")
        info = {
            "pid": pid,
            "link": post["link"],
            "title": title,
            "name": group_name(title) or title,
            "logo": logo,
            "description": prev.get("description", ""),
            "modified": post.get("modified_gmt", ""),
        }
        with self._lock:
            self._posts[pid] = info
        return info

    def _fetch_posts(
        self, page: int, page_size: int, search: str, category: int | None = None
    ) -> list[dict[str, Any]] | None:
        q: dict[str, Any] = {
            "per_page": page_size,
            "page": page,
            "_embed": "wp:featuredmedia",
            "_fields": SEARCH_FIELDS,
        }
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

    def catalog(
        self, search: str | None, genre: str | None, skip: int, page_size: int,
        category: int | None = None, with_modified: bool = False,
    ) -> list[dict[str, Any]]:
        page = skip // page_size + 1
        term = re.sub(r"\s+", " ", (search or "").strip())
        key = ("cat", page, page_size, term.lower(), category)
        posts = self._cache.get(key, TTL_CATALOG)
        if posts is None:
            posts = self._fetch_posts(page, page_size, term, category)
            if posts == [] and term and " " in term and page == 1:
                posts = self._fetch_posts(page, page_size, max(term.split(), key=len), category)
            if posts is None:  # fall back to stale data if the site hiccups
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
    def _episodes(self, pid: str) -> dict[str, dict[str, str]] | None:
        """{episode number: {"url": watch_url, "title": ep_title}}, scraped from series page."""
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

        # Fallback poster & description from OpenGraph tags if missing
        with self._lock:
            if not info.get("logo"):
                om = RE_OG_IMAGE.search(page)
                if om:
                    info["logo"] = html.unescape(om.group(1))
            if not info.get("description"):
                dm = RE_OG_DESC.search(page)
                if dm:
                    info["description"] = html.unescape(dm.group(1)).strip()
            self._posts[pid] = info

        eps = {}
        for href, raw_text in RE_WATCH_LINK.findall(page):
            url = html.unescape(href)
            text = html.unescape(RE_TAG.sub(" ", raw_text))
            text = re.sub(r"\s+", " ", text).strip()

            m_num = RE_EP_TEXT.search(text) or RE_EP_URL.search(url)
            if not m_num:
                continue
            try:
                n = float(m_num.group(1))
            except ValueError:
                continue
            if n != int(n):
                continue  # skip special episodes like 5.5
            ep_key = str(int(n))
            if ep_key not in eps:
                eps[ep_key] = {
                    "url": url,
                    "title": text or f"ตอนที่ {ep_key}",
                }
        self._cache.put(key, eps)
        return eps

    def _load_post(self, pid: str) -> dict[str, Any] | None:
        """Needed after a server restart when Nuvio asks for an id directly."""
        q = urllib.parse.urlencode({"_embed": "wp:featuredmedia", "_fields": SEARCH_FIELDS})
        body = self._get(f"{BASE}/wp-json/wp/v2/posts/{pid}?{q}")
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
            {
                "id": f"{item_id}:1:{n}",
                "title": eps[n]["title"],
                "season": 1,
                "episode": int(n),
                "thumbnail": info["logo"],
                "released": _released(n),
            }
            for n in sorted(eps, key=int)
        ]
        desc = info.get("description") or f"{len(videos)} ตอน"
        if f"{len(videos)} ตอน" not in desc:
            desc = f"{len(videos)} ตอน | {desc}"
        return {
            "id": item_id,
            "type": CONTENT_TYPE,
            "name": info["name"],
            "poster": info["logo"],
            "background": info["logo"],
            "posterShape": "poster",
            "description": desc,
            "videos": videos,
        }

    # ---------- stream ----------
    def _extract_stream_candidates(
        self, watch_page_html: str, watch_url: str
    ) -> list[tuple[str, str, str]]:
        """Return list of (label, stream_url, referer) extracted from a watch page."""
        candidates: list[tuple[str, str, str]] = []
        seen_urls: set[str] = set()

        def add_cand(label: str, u: str, ref: str) -> None:
            u = html.unescape(u).strip()
            if not u or u in seen_urls:
                return
            seen_urls.add(u)
            candidates.append((label, u, ref))

        # 1) All iframes on the watch page (prioritize team-indy / embed)
        iframes: list[str] = []
        for m in RE_IFRAME.finditer(watch_page_html or ""):
            u = html.unescape(m.group(1)).strip()
            if u not in iframes:
                iframes.append(u)
        for m in RE_IFRAME_ANY.finditer(watch_page_html or ""):
            u = html.unescape(m.group(1)).strip()
            if u not in iframes:
                iframes.append(u)

        # Prefer embed/media streams from embed pages over raw HLS_TEMPLATE guesses
        embed_streams: list[tuple[str, str, str]] = []
        hls_guesses: list[tuple[str, str, str]] = []

        for idx, iframe in enumerate(iframes, start=1):
            full_iframe = urllib.parse.urljoin(watch_url, iframe)
            parsed = urllib.parse.urlsplit(full_iframe)
            ref = f"{parsed.scheme}://{parsed.netloc}/" if parsed.scheme and parsed.netloc else REFERER

            vid = RE_VID.search(full_iframe)
            if vid:
                hls_guesses.append((f"HLS #{idx}", HLS_TEMPLATE.format(id=vid.group(1)), ref))

            resolve_embed = os.environ.get("MOKA_RESOLVE_EMBED", "1") not in ("0", "false", "False", "")
            if resolve_embed:
                emb = self._get(full_iframe, referer=watch_url)
                if emb:
                    pm = RE_PLAYERLINK.search(emb)
                    if pm and not _is_ad_media_url(pm.group(1)):
                        embed_streams.append((f"Stream #{idx}", pm.group(1), ref))
                    for m in RE_MEDIA_URL.finditer(emb):
                        u = m.group(0)
                        if not _is_ad_media_url(u):
                            embed_streams.append((f"Media #{idx}", u, ref))

        # 2) Direct HLS / MP4 URLs inside watch page HTML (skip ad/promo/logo clips)
        direct_streams: list[tuple[str, str, str]] = []
        for m in RE_MEDIA_URL.finditer(watch_page_html or ""):
            u = m.group(0)
            if not _is_ad_media_url(u):
                direct_streams.append(("Direct", u, BASE + "/"))

        for lbl, u, r in embed_streams:
            add_cand(lbl, u, r)
        for lbl, u, r in direct_streams:
            add_cand(lbl, u, r)
        # Keep HLS guesses only if no real playable stream was resolved
        if not candidates:
            for lbl, u, r in hls_guesses:
                add_cand(lbl, u, r)

        return candidates

    def streams(self, video_id: str) -> list[dict[str, Any]]:
        if not video_id.startswith(ID_PREFIX):
            return []
        try:
            sid, _season, ep = video_id.rsplit(":", 2)
        except ValueError:
            return []
        pid = sid[len(ID_PREFIX):]
        if not ep.isdigit():
            return []

        key = ("streams_v2", pid, str(int(ep)))
        cached_list = self._cache.get(key, TTL_STREAM)
        if cached_list is None:
            eps = self._episodes(pid) or {}
            ep_info = eps.get(str(int(ep)))
            watch = ep_info["url"] if ep_info else None
            if not watch:
                info = self._posts.get(pid) or self._load_post(pid) or {}
                slug = info.get("link", "").rstrip("/").rsplit("/", 1)[-1]
                if slug:
                    watch = f"{BASE}/watch/{slug}-ep-{int(ep)}/"
            if not watch:
                return []

            info = self._posts.get(pid) or {}
            wp = self._get(watch, referer=info.get("link") or (BASE + "/"))
            if not wp:
                return []

            raw_cands = self._extract_stream_candidates(wp, watch)
            if not raw_cands:
                return []
            cached_list = [{"label": lbl, "url": u, "referer": r} for lbl, u, r in raw_cands]
            self._cache.put(key, cached_list)

        info = self._posts.get(pid) or {}
        base_title = f"{info.get('name') or info.get('title') or 'Anime'} - ตอนที่ {int(ep)}"
        out: list[dict[str, Any]] = []
        for item in cached_list:
            stream_obj: dict[str, Any] = {
                "name": f"Anime-Moka ({item['label']})",
                "title": base_title,
                "url": item["url"],
            }
            stream_ref = item.get("referer") or REFERER
            if stream_ref:
                stream_obj["behaviorHints"] = {
                    "bingeGroup": f"moka-{pid}-{item['label']}",
                    "notWebReady": True,
                    "proxyHeaders": {"request": {"Referer": stream_ref}},
                }
            out.append(stream_obj)
        return out

    def poster_source(self, item_id: str) -> str:
        info = self._posts.get(item_id[len(ID_PREFIX):]) or {}
        return info.get("logo", "")

    def name_of(self, item_id: str) -> str:
        info = self._posts.get(item_id[len(ID_PREFIX):]) or {}
        return info.get("name", "")

    def stats(self) -> dict[str, Any]:
        return {
            "moka_live": ENABLED,
            "moka_known_posts": len(self._posts),
            "moka_last_error": self._last_error,
        }


MOKA = MokaLive()

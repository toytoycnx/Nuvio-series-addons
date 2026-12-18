"""
Nuvio / Stremio Addon for Series VOD M3U Playlist.

Serves a Stremio-protocol HTTP addon (manifest, catalog, meta, stream)
parsed from the remote M3U playlist with Referer header forwarding via
behaviorHints.proxyHeaders.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import difflib
import os
import re
import struct
import threading
import time
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from itertools import zip_longest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:  # badge is skipped if Pillow is missing
    Image = None

from bs4 import BeautifulSoup

import indy_live
from indy_live import INDY
import moka_live
from moka_live import MOKA
import moviedoofree_live
from moviedoofree_live import MDO
import h23_live
from h23_live import H23
import wow_live
from wow_live import WOW
import serie_day_live
from serie_day_live import SDAY

PLAYLIST_URL = os.environ.get(
    "M3U_URL",
    "https://raw.githubusercontent.com/toytoycnx/M3U-playlist/refs/heads/main/Series_VOD_CLEAN.m3u",
)
MOVIES_URL = os.environ.get(
    "MOVIES_M3U_URL",
    "https://raw.githubusercontent.com/toytoycnx/M3U-playlist/refs/heads/main/Movies_VOD_fixed.m3u",
)
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8080"))
REFRESH_INTERVAL = int(os.environ.get("REFRESH_INTERVAL", "3600"))
PAGE_SIZE = int(os.environ.get("PAGE_SIZE", "100"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.environ.get("CACHE_PATH", os.path.join(BASE_DIR, "playlist_cache.m3u"))
MOVIES_CACHE_PATH = os.environ.get(
    "MOVIES_CACHE_PATH", os.path.join(BASE_DIR, "movies_cache.m3u")
)
TMDB_API_KEY = os.environ.get("TMDB_API_KEY", "").strip()
TMDB_CACHE_PATH = os.environ.get(
    "TMDB_CACHE_PATH", os.path.join(BASE_DIR, "tmdb_cache.json")
)

ADDON_ID = "com.nuvio.series.vod.m3u"
ADDON_NAME = "Series & Movies VOD (M3U)"
ADDON_VERSION = "1.16.0"
ID_PREFIX = "m3u_"
# MoviesDooFree live source. Its own catalog ids ("new", "action", ...) are
# namespaced with this prefix in the manifest so they never clash with others.
MDO_CAT_PREFIX = "mdo_"
MDO_SEARCH_CATALOG_ID = "mdo_search"
MDO_ID_RE = re.compile(r":\d+:\d+$")

# WordPress live sources (123-hdr.com / wow-drama.com)
WP_PROVIDERS = ((h23_live, H23), (wow_live, WOW), (serie_day_live, SDAY))
WP_PAGE_SIZE = int(os.environ.get("WP_PAGE_SIZE", "40"))
LIVE_ID_PREFIXES = (indy_live.ID_PREFIX, moka_live.ID_PREFIX,
                    h23_live.ID_PREFIX, wow_live.ID_PREFIX, serie_day_live.ID_PREFIX)


def wp_provider_by_id(item_id: str):
    for mod, prov in WP_PROVIDERS:
        if item_id.startswith(mod.ID_PREFIX):
            return mod, prov
    return None, None


def wp_provider_by_catalog(catalog_id: str):
    for mod, prov in WP_PROVIDERS:
        if catalog_id in mod.CATALOG_IDS or catalog_id == mod.SEARCH_CATALOG_ID:
            return mod, prov
    return None, None


def is_mdo_id(value: str) -> bool:
    return value.startswith(moviedoofree_live.ID_PREFIX)


def mdo_catalog_key(catalog_id: str) -> str | None:
    """Map a manifest catalog id to the internal MDO catalog key (or None)."""
    if catalog_id == MDO_SEARCH_CATALOG_ID:
        return "new"
    if catalog_id.startswith(MDO_CAT_PREFIX):
        key = catalog_id[len(MDO_CAT_PREFIX):]
        if key in moviedoofree_live.CATALOG_PATHS:
            return key
    return None


def mdo_poster_url(base_url: str, item_id: str) -> str:
    # MDO ids contain the (decoded, often Thai) slug, so they must be quoted
    return f"{base_url}/poster/{urllib.parse.quote(item_id, safe='')}.jpg"
# Content types this addon answers to. "anime" is what the Indy catalog uses.
VALID_TYPES = ("series", "movie", "anime", indy_live.CONTENT_TYPE, moka_live.CONTENT_TYPE)
# Also expose a search-only Indy/Moka catalog under "series" (some clients only
# search movie/series). Set INDY_SEARCH_ALSO_SERIES=0 once anime search works.
SEARCH_ALSO_SERIES = os.environ.get("INDY_SEARCH_ALSO_SERIES", "1") not in ("0", "false", "False", "")
MOKA_SEARCH_ALSO_SERIES = os.environ.get(
    "MOKA_SEARCH_ALSO_SERIES", "1" if SEARCH_ALSO_SERIES else "0"
) not in ("0", "false", "False", "")

RE_GROUP = re.compile(r'group-title="([^"]*)"')
RE_LOGO = re.compile(r'tvg-logo="([^"]*)"')
RE_TVG_SEASON = re.compile(r'tvg-season="(\d+)"')
RE_TVG_EPISODE = re.compile(r'tvg-episode="(\d+)"')
RE_YEAR = re.compile(r"\((\d{4})\)")
RE_SEASON_EP = re.compile(
    r"(?:Season|S)\s*(\d+)\s*(?:EP|Episode|E)?\s*(\d+)", re.IGNORECASE
)
RE_THAI_EP = re.compile(r"ตอนที่\s*(\d+)")
RE_EP_ONLY = re.compile(r"(?:EP|Episode|E)\.?\s*(\d+)", re.IGNORECASE)


def make_series_id(group_name: str) -> str:
    """Return a deterministic Stremio-safe ID for a series group."""
    digest = hashlib.sha1(group_name.encode("utf-8")).hexdigest()[:12]
    return f"{ID_PREFIX}{digest}"


def clean_series_title(raw_group: str) -> str:
    """Strip common leading artifacts like '- - ' from group-title."""
    cleaned = re.sub(r"^(?:-\s*)+", "", raw_group).strip()
    return cleaned or raw_group.strip() or "Untitled Series"


def extract_year(title: str) -> str | None:
    """Extract 4-digit release year if present in the title."""
    match = RE_YEAR.search(title)
    return match.group(1) if match else None


def parse_episode_info(ep_title: str, fallback_index: int) -> tuple[int, int, str]:
    """
    Parse (season, episode, display_title) from an episode title.
    Falls back to season 1 and sequential index when no number is found.
    """
    title = ep_title.strip()
    m_se = RE_SEASON_EP.search(title)
    if m_se:
        return int(m_se.group(1)), int(m_se.group(2)), title

    m_th = RE_THAI_EP.search(title)
    if m_th:
        return 1, int(m_th.group(1)), title

    m_ep = RE_EP_ONLY.search(title)
    if m_ep:
        return 1, int(m_ep.group(1)), title

    if "ตอนที่ Tr" in title or title.lower().startswith("trailer"):
        return 0, 1, title

    return 1, fallback_index, title


def parse_m3u(content: str) -> dict[str, Any]:
    """Parse M3U text into indexed series, metas, and episode streams."""
    series_map: dict[str, dict[str, Any]] = {}
    series_order: list[str] = []
    streams_by_video: dict[str, list[dict[str, Any]]] = {}

    current_extinf: str | None = None
    current_referrer: str | None = None

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXTINF:"):
            current_extinf = line
            current_referrer = None
        elif line.startswith("#EXTVLCOPT:http-referrer="):
            current_referrer = line.split("=", 1)[1].strip()
        elif line.startswith("#"):
            continue
        elif current_extinf is not None:
            url = line
            group_m = RE_GROUP.search(current_extinf)
            logo_m = RE_LOGO.search(current_extinf)

            raw_group = group_m.group(1).strip() if group_m else "Uncategorized"
            poster = logo_m.group(1).strip() if logo_m else ""
            ep_title = current_extinf.rsplit(",", 1)[-1].strip() or "Episode"

            digest = hashlib.sha1(raw_group.encode("utf-8")).hexdigest()[:12]
            series_id = f"{ID_PREFIX}{digest}"
            if series_id not in series_map:
                clean_name = clean_series_title(raw_group)
                series_map[series_id] = {
                    "id": series_id,
                    "type": "series",
                    "name": clean_name,
                    "raw_name": raw_group,
                    "poster": poster,
                    "posterShape": "poster",
                    "releaseInfo": extract_year(clean_name),
                    "episodes": {},
                    "_fallback_counter": 1,
                }
                series_order.append(series_id)

            series = series_map[series_id]
            if not series["poster"] and poster:
                series["poster"] = poster

            tvg_s = RE_TVG_SEASON.search(current_extinf)
            tvg_e = RE_TVG_EPISODE.search(current_extinf)
            if tvg_s and tvg_e:
                season = int(tvg_s.group(1))
                episode_num = int(tvg_e.group(1))
                display_ep = ep_title
            else:
                fallback_idx = series["_fallback_counter"]
                season, episode_num, display_ep = parse_episode_info(ep_title, fallback_idx)
                if (
                    not RE_SEASON_EP.search(ep_title)
                    and not RE_THAI_EP.search(ep_title)
                    and not RE_EP_ONLY.search(ep_title)
                ):
                    series["_fallback_counter"] += 1

            video_id = f"{series_id}:{season}:{episode_num}"
            if video_id not in series["episodes"]:
                series["episodes"][video_id] = {
                    "id": video_id,
                    "title": display_ep,
                    "season": season,
                    "episode": episode_num,
                    "thumbnail": poster or series["poster"],
                }

            stream_obj: dict[str, Any] = {
                "name": "Series VOD",
                "title": f"{series['name']} - {display_ep}",
                "url": url,
            }
            if current_referrer:
                stream_obj["behaviorHints"] = {
                    "notWebReady": True,
                    "proxyHeaders": {
                        "request": {
                            "Referer": current_referrer,
                        }
                    },
                }

            streams_by_video.setdefault(video_id, []).append(stream_obj)
            current_extinf = None
            current_referrer = None

    metas_preview: list[dict[str, Any]] = []
    meta_details: dict[str, dict[str, Any]] = {}

    for sid in series_order:
        s = series_map[sid]
        episodes_list = sorted(
            s["episodes"].values(),
            key=lambda v: (v["season"], v["episode"], v["title"]),
        )
        ep_count = len(episodes_list)
        preview: dict[str, Any] = {
            "id": s["id"],
            "type": "series",
            "name": s["name"],
            "poster": s["poster"],
            "posterShape": "poster",
            "description": f"{ep_count} ตอน",
        }
        if s["releaseInfo"]:
            preview["releaseInfo"] = s["releaseInfo"]
        metas_preview.append(preview)

        detail = {
            **preview,
            "background": s["poster"],
            "videos": episodes_list,
        }
        meta_details[sid] = detail

    metas_newest = sorted(
        metas_preview,
        key=lambda m: (
            -(int(m["releaseInfo"]) if m.get("releaseInfo") else 0),
            m["name"].lower(),
        ),
    )
    metas_az = sorted(metas_preview, key=lambda m: m["name"].lower())

    return {
        "metas": metas_newest,
        "metas_az": metas_az,
        "meta_details": meta_details,
        "streams": streams_by_video,
        "series_count": len(metas_preview),
        "episode_count": sum(len(m["videos"]) for m in meta_details.values()),
    }


def parse_movies_m3u(content: str) -> dict[str, Any]:
    """Parse Movies M3U text into indexed movie metas and streams."""
    movies_map: dict[str, dict[str, Any]] = {}
    movies_order: list[str] = []
    streams_by_movie: dict[str, list[dict[str, Any]]] = {}

    current_extinf: str | None = None
    current_referrer: str | None = None

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        if line.startswith("#EXTINF:"):
            current_extinf = line
            current_referrer = None
        elif line.startswith("#EXTVLCOPT:http-referrer="):
            current_referrer = line.split("=", 1)[1].strip()
        elif line.startswith("#"):
            continue
        elif current_extinf is not None:
            url = line
            logo_m = RE_LOGO.search(current_extinf)
            poster = logo_m.group(1).strip() if logo_m else ""
            raw_title = current_extinf.rsplit(",", 1)[-1].strip() or "Untitled Movie"
            clean_name = clean_series_title(raw_title)

            digest = hashlib.sha1(f"movie:{clean_name}".encode("utf-8")).hexdigest()[:12]
            movie_id = f"{ID_PREFIX}mov_{digest}"

            if movie_id not in movies_map:
                movies_map[movie_id] = {
                    "id": movie_id,
                    "type": "movie",
                    "name": clean_name,
                    "poster": poster,
                    "posterShape": "poster",
                    "releaseInfo": extract_year(clean_name),
                }
                movies_order.append(movie_id)
            elif not movies_map[movie_id]["poster"] and poster:
                movies_map[movie_id]["poster"] = poster

            stream_obj: dict[str, Any] = {
                "name": "Movies VOD",
                "title": clean_name,
                "url": url,
            }
            if current_referrer:
                stream_obj["behaviorHints"] = {
                    "notWebReady": True,
                    "proxyHeaders": {
                        "request": {
                            "Referer": current_referrer,
                        }
                    },
                }
            streams_by_movie.setdefault(movie_id, []).append(stream_obj)
            current_extinf = None
            current_referrer = None

    metas_preview: list[dict[str, Any]] = []
    meta_details: dict[str, dict[str, Any]] = {}
    for mid in movies_order:
        m = movies_map[mid]
        preview: dict[str, Any] = {
            "id": m["id"],
            "type": "movie",
            "name": m["name"],
            "poster": m["poster"],
            "posterShape": "poster",
        }
        if m["releaseInfo"]:
            preview["releaseInfo"] = m["releaseInfo"]
        metas_preview.append(preview)
        meta_details[mid] = {**preview, "background": m["poster"]}

    metas_newest = sorted(
        metas_preview,
        key=lambda m: (
            -(int(m["releaseInfo"]) if m.get("releaseInfo") else 0),
            m["name"].lower(),
        ),
    )
    metas_az = sorted(metas_preview, key=lambda m: m["name"].lower())

    return {
        "movies_newest": metas_newest,
        "movies_az": metas_az,
        "movie_details": meta_details,
        "movie_streams": streams_by_movie,
        "movie_count": len(metas_preview),
    }


class PlaylistStore:
    """Thread-safe store that fetches, caches, and serves parsed M3U data."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {
            "metas": [],
            "metas_az": [],
            "meta_details": {},
            "streams": {},
            "series_count": 0,
            "episode_count": 0,
            "movies_newest": [],
            "movies_az": [],
            "movie_details": {},
            "movie_streams": {},
            "movie_count": 0,
        }
        self._last_updated: float = 0.0
        self._last_error: str | None = None

    def load_initial(self) -> None:
        """Load from local caches first if present."""
        if os.path.exists(CACHE_PATH):
            try:
                with open(CACHE_PATH, "r", encoding="utf-8", errors="replace") as f:
                    parsed = parse_m3u(f.read())
                with self._lock:
                    self._data.update(parsed)
                    self._last_updated = os.path.getmtime(CACHE_PATH)
                print(
                    f"[Cache] Loaded {parsed['series_count']} series, "
                    f"{parsed['episode_count']} episodes from cache."
                )
            except Exception as exc:
                print(f"[Cache] Failed to load series cache: {exc}")

        if os.path.exists(MOVIES_CACHE_PATH):
            try:
                with open(MOVIES_CACHE_PATH, "r", encoding="utf-8", errors="replace") as f:
                    parsed_mov = parse_movies_m3u(f.read())
                with self._lock:
                    self._data.update(parsed_mov)
                print(f"[Cache] Loaded {parsed_mov['movie_count']} movies from cache.")
            except Exception as exc:
                print(f"[Cache] Failed to load movies cache: {exc}")

    def _fetch_text(self, url: str) -> str:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Nuvio-M3U-Addon/1.0"},
        )
        with urllib.request.urlopen(req, timeout=25) as resp:
            return resp.read().decode("utf-8", errors="replace")

    def refresh(self) -> None:
        """Download Series and Movies M3U playlists and update index."""
        try:
            # M3U_URL may hold several comma-separated playlist URLs; they are merged.
            raw_series = "\n".join(
                self._fetch_text(u.strip())
                for u in PLAYLIST_URL.split(",")
                if u.strip()
            )
            parsed_series = parse_m3u(raw_series)
            try:
                with open(CACHE_PATH, "w", encoding="utf-8") as f:
                    f.write(raw_series)
            except OSError as cache_err:
                print(f"[Cache] Warning: could not write series cache: {cache_err}")

            raw_movies = self._fetch_text(MOVIES_URL)
            parsed_movies = parse_movies_m3u(raw_movies)
            try:
                with open(MOVIES_CACHE_PATH, "w", encoding="utf-8") as f:
                    f.write(raw_movies)
            except OSError as cache_err:
                print(f"[Cache] Warning: could not write movies cache: {cache_err}")

            with self._lock:
                self._data.update(parsed_series)
                self._data.update(parsed_movies)
                self._last_updated = time.time()
                self._last_error = None
            print(
                f"[Refresh] Loaded {parsed_series['series_count']} series, "
                f"{parsed_movies['movie_count']} movies from remote."
            )
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            print(f"[Refresh] Error updating playlists: {exc}")

    def start_background_refresh(self) -> None:
        """Refresh immediately in background and then periodically."""

        def _loop() -> None:
            self.refresh()
            while True:
                time.sleep(REFRESH_INTERVAL)
                self.refresh()

        t = threading.Thread(target=_loop, daemon=True)
        t.start()

    def get_catalog(
        self,
        media_type: str = "series",
        catalog_id: str = "m3u_series_all",
        search: str | None = None,
        genre: str | None = None,
        skip: int = 0,
    ) -> list[dict[str, Any]]:
        with self._lock:
            if media_type == "movie":
                key = "movies_az" if catalog_id == "m3u_movies_az" else "movies_newest"
                metas = self._data.get(key, [])
            else:
                key = "metas_az" if catalog_id == "m3u_series_az" else "metas"
                metas = self._data.get(key, [])

            if genre:
                if genre in ("2024", "2023", "2022", "2021", "2020"):
                    metas = [m for m in metas if m.get("releaseInfo") == genre]
                elif genre == "ก่อนปี 2020":
                    metas = [
                        m
                        for m in metas
                        if m.get("releaseInfo") and int(m["releaseInfo"]) < 2020
                    ]
                elif genre in ("พากย์ไทย", "ซับไทย"):
                    metas = [m for m in metas if genre in m["name"]]
            if search:
                q = search.strip().lower()
                metas = [m for m in metas if q in m["name"].lower()]
            return metas[skip : skip + PAGE_SIZE]

    def get_meta(self, item_id: str, media_type: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            if media_type == "movie":
                return self._data["movie_details"].get(item_id)
            if media_type == "series":
                return self._data["meta_details"].get(item_id)
            return self._data["meta_details"].get(item_id) or self._data["movie_details"].get(item_id)

    def get_streams(self, video_id: str, media_type: str = "series") -> list[dict[str, Any]]:
        with self._lock:
            if media_type == "movie":
                return self._data["movie_streams"].get(video_id, [])
            return self._data["streams"].get(video_id, [])

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "series_count": self._data["series_count"],
                "episode_count": self._data["episode_count"],
                "movie_count": self._data["movie_count"],
                "last_updated": self._last_updated,
                "last_error": self._last_error,
            }


def make_fallback_png(width: int = 200, height: int = 300) -> bytes:
    """Generate a lightweight solid dark-slate PNG placeholder."""
    row = b"\x00" + (b"\x1e\x29\x3b" * width)
    raw = row * height

    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


FALLBACK_PNG = make_fallback_png()
_TMDB_LOCK = threading.RLock()
_TMDB_CACHE: dict[str, str | None] = {}
if os.path.exists(TMDB_CACHE_PATH):
    try:
        with open(TMDB_CACHE_PATH, "r", encoding="utf-8") as _f:
            _TMDB_CACHE.update(json.load(_f))
    except Exception:
        pass


def clean_tmdb_query(title: str) -> str:
    """Extract clean series name for TMDB search."""
    q = re.sub(r"\(\d{4}\)", "", title)
    q = re.sub(r"(?:Season|S)\s*\d+", "", q, flags=re.IGNORECASE)
    q = re.sub(r"(?:พากย์ไทย|ซับไทย|บรรยายไทย)", "", q)
    # If there is a ' - ' or ' – ' separating English and Thai titles, prefer the first part
    for sep in (" – ", " - "):
        if sep in q:
            left = q.split(sep, 1)[0].strip()
            if len(left) >= 2:
                q = left
                break
    return re.sub(r"\s+", " ", q).strip()


def lookup_tmdb_poster(series_id: str, title: str, year: str | None) -> str | None:
    """Look up series poster on TMDB with in-memory + disk caching."""
    if not TMDB_API_KEY:
        return None
    with _TMDB_LOCK:
        if series_id in _TMDB_CACHE:
            return _TMDB_CACHE[series_id]

    query = clean_tmdb_query(title)
    poster_url: str | None = None
    if query:
        params: dict[str, str] = {"query": query, "language": "th-TH"}
        if year:
            params["first_air_date_year"] = year
        headers = {"User-Agent": "Nuvio-M3U-Addon/1.0"}
        if TMDB_API_KEY.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
        else:
            params["api_key"] = TMDB_API_KEY

        url = f"https://api.themoviedb.org/3/search/tv?{urllib.parse.urlencode(params)}"
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            results = data.get("results") or []
            if not results and year:
                # Retry without year constraint
                params.pop("first_air_date_year", None)
                url2 = f"https://api.themoviedb.org/3/search/tv?{urllib.parse.urlencode(params)}"
                req2 = urllib.request.Request(url2, headers=headers)
                with urllib.request.urlopen(req2, timeout=6) as resp2:
                    results = json.loads(resp2.read().decode("utf-8")).get("results") or []
            for item in results:
                if item.get("poster_path"):
                    poster_url = f"https://image.tmdb.org/t/p/w500{item['poster_path']}"
                    break
        except Exception:
            poster_url = None

    with _TMDB_LOCK:
        _TMDB_CACHE[series_id] = poster_url
        try:
            with open(TMDB_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(_TMDB_CACHE, f, ensure_ascii=False)
        except OSError:
            pass
    return poster_url

TMDB_GENRES = {
    10759: "แอ็คชัน/ผจญภัย", 28: "แอ็คชัน", 12: "ผจญภัย", 16: "แอนิเมชัน", 35: "ตลก",
    80: "อาชญากรรม", 99: "สารคดี", 18: "ดราม่า", 10751: "ครอบครัว", 10762: "เด็ก",
    9648: "ลึกลับ", 10763: "ข่าว", 10764: "เรียลลิตี้", 10765: "ไซไฟ/แฟนตาซี",
    14: "แฟนตาซี", 36: "ประวัติศาสตร์", 27: "สยองขวัญ", 10402: "ดนตรี",
    10749: "โรแมนติก", 878: "ไซไฟ", 10770: "ทีวีมูฟวี่", 53: "ระทึกขวัญ",
    10752: "สงคราม", 10768: "สงคราม/การเมือง", 37: "คาวบอย",
}


def lookup_tmdb_details(
    item_id: str, title: str, year: str | None, media_type: str = "series"
) -> dict[str, Any] | None:
    """Poster, backdrop, overview, genres from TMDB (cached). Movies use
    /search/movie, everything else /search/tv. Returns None if no key / no match."""
    if not TMDB_API_KEY:
        return None
    kind = "movie" if media_type == "movie" else "tv"
    cache_key = f"d:{kind}:{item_id}"
    with _TMDB_LOCK:
        if cache_key in _TMDB_CACHE:
            return _TMDB_CACHE[cache_key] or None

    query = clean_tmdb_query(title)
    if not query:
        return None
    headers = {"User-Agent": "Nuvio-M3U-Addon/1.0"}
    base_params: dict[str, str] = {"query": query, "language": "th-TH"}
    if TMDB_API_KEY.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {TMDB_API_KEY}"
    else:
        base_params["api_key"] = TMDB_API_KEY
    year_key = "year" if kind == "movie" else "first_air_date_year"

    def search(params: dict[str, str]) -> list[dict[str, Any]]:
        url = f"https://api.themoviedb.org/3/search/{kind}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=6) as resp:
            return json.loads(resp.read().decode("utf-8")).get("results") or []

    try:
        params = dict(base_params)
        if year:
            params[year_key] = year
        results = search(params)
        if not results and year:
            results = search(base_params)
    except Exception:
        return None  # network error: do not cache, try again next time

    best = next((r for r in results if r.get("poster_path")), None)
    details: dict[str, Any] = {}
    if best:
        details = {
            "poster": f"https://image.tmdb.org/t/p/w500{best['poster_path']}",
            "background": (
                f"https://image.tmdb.org/t/p/w1280{best['backdrop_path']}"
                if best.get("backdrop_path") else ""
            ),
            "overview": (best.get("overview") or "").strip(),
            "genres": [TMDB_GENRES[g] for g in best.get("genre_ids", []) if g in TMDB_GENRES],
        }
    with _TMDB_LOCK:
        _TMDB_CACHE[cache_key] = details
        try:
            with open(TMDB_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(_TMDB_CACHE, f, ensure_ascii=False)
        except OSError:
            pass
    return details or None


def fetch_original_poster(poster_url: str) -> tuple[bytes, str] | None:
    """Fetch original tvg-logo with Referer header to bypass hotlink blocks."""
    if not poster_url:
        return None
    try:
        parsed = urllib.parse.urlparse(poster_url)
        origin = f"{parsed.scheme}://{parsed.netloc}/"
        req = urllib.request.Request(
            poster_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36",
                "Referer": origin,
            },
        )
        with urllib.request.urlopen(req, timeout=6) as resp:
            ctype = resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
            if not ctype.startswith("image/"):
                return None
            return resp.read(), ctype
    except Exception:
        return None


def lookup_free_poster(
    series_id: str, title: str, media_type: str = "series"
) -> str | None:
    """Look up poster via public Cinemeta and TVMaze APIs (no API key required)."""
    cache_key = f"free:{media_type}:{series_id}"
    with _TMDB_LOCK:
        if cache_key in _TMDB_CACHE:
            return _TMDB_CACHE[cache_key]

    query = clean_tmdb_query(title)
    poster_url: str | None = None
    if query:
        # 1) Cinemeta (Stremio public metadata)
        c_type = "movie" if media_type == "movie" else "series"
        try:
            u1 = f"https://v3-cinemeta.strem.io/catalog/{c_type}/top/search={urllib.parse.quote(query)}.json"
            req = urllib.request.Request(u1, headers={"User-Agent": "Nuvio-M3U-Addon/1.0"})
            with urllib.request.urlopen(req, timeout=5) as resp:
                metas = json.loads(resp.read().decode("utf-8")).get("metas") or []
            if metas and metas[0].get("poster"):
                poster_url = metas[0]["poster"]
        except Exception:
            poster_url = None

        # 2) TVMaze fallback (series only)
        if not poster_url and media_type != "movie":
            try:
                u2 = f"https://api.tvmaze.com/search/shows?q={urllib.parse.quote(query)}"
                req2 = urllib.request.Request(u2, headers={"User-Agent": "Nuvio-M3U-Addon/1.0"})
                with urllib.request.urlopen(req2, timeout=5) as resp2:
                    shows = json.loads(resp2.read().decode("utf-8")) or []
                if shows:
                    img = shows[0].get("show", {}).get("image") or {}
                    poster_url = img.get("medium") or img.get("original")
            except Exception:
                poster_url = None

    with _TMDB_LOCK:
        _TMDB_CACHE[cache_key] = poster_url
        try:
            with open(TMDB_CACHE_PATH, "w", encoding="utf-8") as f:
                json.dump(_TMDB_CACHE, f, ensure_ascii=False)
        except OSError:
            pass
    return poster_url


def _poster_title_variants(title: str) -> list[str]:
    """Create conservative title variants for a second-pass poster search."""
    base = clean_tmdb_query(title)
    candidates = [base]

    # Some playlists include multiple aliases in one title.
    for separator in (" | ", " / ", " – ", " - ", ": "):
        if separator in base:
            candidates.extend(
                part.strip() for part in base.split(separator)
                if len(part.strip()) >= 2
            )

    # Remove common Thai audio/subtitle labels and bracketed release notes.
    cleaned = re.sub(
        r"\b(?:พากย์ไทย|เสียงไทย|ซับไทย|บรรยายไทย|uncut|พากย์|ซับ)\b",
        " ", base, flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) >= 2:
        candidates.append(cleaned)

    result: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        candidate = re.sub(r"\s+", " ", candidate).strip(" -|:/")
        key = candidate.casefold()
        if len(candidate) >= 2 and key not in seen:
            seen.add(key)
            result.append(candidate)
    return result[:6]


def _poster_title_score(left: str, right: str) -> float:
    """Return a conservative similarity score for two title strings."""
    def normalize(value: str) -> str:
        value = re.sub(r"\(\d{4}\)", " ", value.casefold())
        return re.sub(r"[\W_]+", "", value, flags=re.UNICODE)

    a, b = normalize(left), normalize(right)
    if not a or not b:
        return 0.0
    if a == b or a in b or b in a:
        return 1.0
    return difflib.SequenceMatcher(None, a, b).ratio()


def lookup_extra_poster(
    series_id: str, title: str, media_type: str = "series"
) -> str | None:
    """Second-pass poster lookup using title variants and public metadata APIs.

    This is intentionally separate from lookup_free_poster so the original
    lookup order and behavior remain unchanged. Negative cache entries expire
    after six hours, allowing titles to be retried later.
    """
    cache_key = f"poster-recovery:v1:{media_type}:{series_id}"
    miss_key = f"{cache_key}:miss:{int(time.time() // 21600)}"
    with _TMDB_LOCK:
        if cache_key in _TMDB_CACHE:
            return _TMDB_CACHE[cache_key]
        if miss_key in _TMDB_CACHE:
            return None

    variants = _poster_title_variants(title)
    best_url: str | None = None
    best_score = 0.0
    c_type = "movie" if media_type == "movie" else "series"

    # Cinemeta search: query alternate spellings, then prefer the closest title.
    for query in variants:
        try:
            endpoint = (
                f"https://v3-cinemeta.strem.io/catalog/{c_type}/top/"
                f"search={urllib.parse.quote(query)}.json"
            )
            request = urllib.request.Request(
                endpoint, headers={"User-Agent": "Nuvio-M3U-Addon/1.0"}
            )
            with urllib.request.urlopen(request, timeout=5) as response:
                items = json.loads(response.read().decode("utf-8")).get("metas") or []
            for item in items[:10]:
                poster = item.get("poster")
                if not poster:
                    continue
                score = max(
                    _poster_title_score(title, item.get("name", "")),
                    *(_poster_title_score(query, item.get("name", "")) for query in variants),
                )
                if score > best_score:
                    best_score, best_url = score, poster
            if best_score >= 0.92:
                break
        except Exception:
            continue

    # TVMaze is only useful for series; keep it as a further fallback.
    if not best_url and media_type != "movie":
        for query in variants:
            try:
                endpoint = (
                    "https://api.tvmaze.com/search/shows?q="
                    f"{urllib.parse.quote(query)}"
                )
                request = urllib.request.Request(
                    endpoint, headers={"User-Agent": "Nuvio-M3U-Addon/1.0"}
                )
                with urllib.request.urlopen(request, timeout=5) as response:
                    items = json.loads(response.read().decode("utf-8")) or []
                for item in items[:10]:
                    show = item.get("show") or {}
                    image = show.get("image") or {}
                    poster = image.get("original") or image.get("medium")
                    if not poster:
                        continue
                    score = max(
                        _poster_title_score(title, show.get("name", "")),
                        *(_poster_title_score(query, show.get("name", "")) for query in variants),
                    )
                    if score > best_score:
                        best_score, best_url = score, poster
                if best_score >= 0.92:
                    break
            except Exception:
                continue

    # A low-confidence result is more dangerous than showing the placeholder.
    if best_score < 0.42:
        best_url = None

    with _TMDB_LOCK:
        if best_url:
            _TMDB_CACHE[cache_key] = best_url
        else:
            _TMDB_CACHE[miss_key] = None
        try:
            with open(TMDB_CACHE_PATH, "w", encoding="utf-8") as cache_file:
                json.dump(_TMDB_CACHE, cache_file, ensure_ascii=False)
        except OSError:
            pass
    return best_url


# ---------------------------------------------------------------------------
# Anime (type "anime"): 3 rows, All / Thai dub / Thai sub, merged from Indy + Moka.
# Series (type "series"): WOW Drama, 123HD and DooFree keep their own
# per-category rows. Titles that are new / got a new episode get a small NEW badge.
# ---------------------------------------------------------------------------
LANG_ALL, LANG_DUB, LANG_SUB = "ทั้งหมด", "พากย์ไทย", "ซับไทย"
# แยกแหล่ง Indy และ Moka ออกจากกัน แหล่งละ 3 แถว (ทั้งหมด / พากย์ไทย / ซับไทย)
INDY_ROWS = [
    ("indy_all", f"Indy {LANG_ALL}", None, None),
    ("indy_dub", f"Indy {LANG_DUB}", 286, LANG_DUB),
    ("indy_sub", f"Indy {LANG_SUB}", 287, LANG_SUB),
]
MOKA_ROWS = [
    ("moka_all", f"Moka {LANG_ALL}", None, None),
    ("moka_dub", f"Moka {LANG_DUB}", 286, LANG_DUB),
    ("moka_sub", f"Moka {LANG_SUB}", 287, LANG_SUB),
]
INDY_ROW_BY_ID = {cid: (wp, lang) for cid, _n, wp, lang in INDY_ROWS}
MOKA_ROW_BY_ID = {cid: (wp, lang) for cid, _n, wp, lang in MOKA_ROWS}
ANIME_ROWS = [
    ("anime_all", LANG_ALL, None, None),
    ("anime_dub", LANG_DUB, 286, LANG_DUB),
    ("anime_sub", LANG_SUB, 287, LANG_SUB),
]
ROW_BY_ID = {cid: (wp, lang) for cid, _n, wp, lang in ANIME_ROWS}
ANIME_SEARCH_ID = "anime_search"
# The anime rows (and the merged anime search) use this type.
ROW_TYPE = os.environ.get("ROW_TYPE", "anime")
# Old per-source search ids are answered from the merged search
LEGACY_SEARCH_IDS = (indy_live.SEARCH_CATALOG_ID, moka_live.SEARCH_CATALOG_ID)
# Indy/Moka: updated within this many days -> NEW badge on the cover
NEW_DAYS = float(os.environ.get("NEW_DAYS", "3"))
# WOW/123HD/DooFree have no dates: the first N titles of the site's newest
# list are "new"
WP_NEW_COUNT = int(os.environ.get("WP_NEW_COUNT", "20"))


def is_new(modified: str) -> bool:
    """True if the WordPress post was created/updated (new episode) recently."""
    if not modified:
        return False
    try:
        dt = datetime.datetime.fromisoformat(modified.replace("Z", ""))
    except ValueError:
        return False
    dt = dt.replace(tzinfo=datetime.timezone.utc)
    age = datetime.datetime.now(datetime.timezone.utc) - dt
    return age <= datetime.timedelta(days=NEW_DAYS)


def _fetch_rest(src: Any, search: str | None, wp_category: int | None,
                sub_skip: int, per: int) -> list[dict[str, Any]]:
    metas = src.catalog(search, None, sub_skip, per, category=wp_category, with_modified=True)
    for m in metas:
        m["_new"] = is_new(m.pop("_modified", ""))
    return metas


def wp_recent_ids(mod: Any, prov: Any) -> set[str]:
    try:
        return prov.recent_ids(mod.LATEST_CATALOG_ID, WP_NEW_COUNT)
    except Exception:
        return set()


def mdo_recent_ids() -> set[str]:
    try:
        return {m["id"] for m in MDO.catalog(None, None, 0, WP_NEW_COUNT, catalog_id="new")}
    except Exception:
        return set()


def merged_anime(search: str | None, wp_category: int | None, lang: str | None,
                 skip: int) -> list[dict[str, Any]]:
    """One list built from Indy + Moka, round-robin (each is newest first)."""
    jobs: list[Any] = []
    if indy_live.ENABLED:
        jobs.append(lambda ps, n: _fetch_rest(INDY, search, wp_category, ps, n))
    if moka_live.ENABLED:
        jobs.append(lambda ps, n: _fetch_rest(MOKA, search, wp_category, ps, n))
    if not jobs:
        return []
    per = max(1, PAGE_SIZE // len(jobs))
    # round so a client skip a bit below a page boundary (after dedupe) still
    # lands on the next upstream page instead of repeating the same one
    page_idx = (skip + PAGE_SIZE // 2) // PAGE_SIZE
    sub_skip = page_idx * per

    def run(job: Any) -> list[dict[str, Any]]:
        try:
            return job(sub_skip, per)
        except Exception as exc:  # one broken site must not empty the row
            print(f"[Anime] source error: {type(exc).__name__}: {exc}")
            return []

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        lists = list(pool.map(run, jobs))

    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for group in zip_longest(*lists):
        for m in group:
            if not m:
                continue
            key = " ".join(m["name"].split()).casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(m)
    return out


# NEW badge width as a fraction of the poster width (old size was 0.13)
BADGE_SCALE = float(os.environ.get("BADGE_SCALE", "0.07"))
_BADGE_CACHE: dict[str, tuple[bytes, str]] = {}


def _badge_font(size: int) -> Any:
    for name in ("DejaVuSans-Bold.ttf", "Arial Bold.ttf", "arialbd.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def add_new_badge(sid: str, data: bytes, ctype: str) -> tuple[bytes, str]:
    """Draw a red NEW label on the top-left corner of a poster."""
    if Image is None:
        return data, ctype
    hit = _BADGE_CACHE.get(sid)
    if hit:
        return hit
    try:
        img = Image.open(BytesIO(data)).convert("RGB")
        w, _h = img.size
        draw = ImageDraw.Draw(img)
        fsize = max(10, int(w * BADGE_SCALE))
        font = _badge_font(fsize)
        text = "NEW"
        l, t, r, b = draw.textbbox((0, 0), text, font=font)
        tw, th = r - l, b - t
        padx, pady = int(fsize * 0.40), int(fsize * 0.22)
        m = int(w * 0.03)
        draw.rounded_rectangle(
            (m, m, m + tw + 2 * padx, m + th + 2 * pady),
            radius=int(fsize * 0.25), fill=(229, 9, 20),
        )
        draw.text((m + padx - l, m + pady - t), text, font=font, fill=(255, 255, 255))
        out = BytesIO()
        img.save(out, "JPEG", quality=88)
        result = (out.getvalue(), "image/jpeg")
    except Exception as exc:
        print(f"[Badge] failed for {sid}: {exc}")
        return data, ctype
    if len(_BADGE_CACHE) > 300:
        _BADGE_CACHE.clear()
    _BADGE_CACHE[sid] = result
    return result


def run_diag() -> dict[str, Any]:
    """Live self-test of every scraped source: what the server really sees."""

    def wp_report(mod: Any, prov: Any) -> dict[str, Any]:
        r: dict[str, Any] = {"base": mod.BASE, "enabled": mod.ENABLED}
        try:
            resp = prov._session().get(mod.BASE + "/", timeout=15,
                                       headers={"Referer": mod.BASE + "/"})
            if not resp.encoding or resp.encoding.lower() in ("iso-8859-1", "latin-1", "latin1"):
                resp.encoding = "utf-8"
            head = resp.text[:3000].lower()
            r.update(
                status=resp.status_code, bytes=len(resp.content),
                server=resp.headers.get("server", ""),
                blocked=(resp.status_code in (401, 403, 429, 503)
                         or "just a moment" in head or "cf-chl" in head
                         or "attention required" in head),
            )
            cards = prov._extract_cards(BeautifulSoup(resp.text, "html.parser"))
            r["cards_on_home"] = len(cards)
            r["sample_titles"] = [c["name"] for c in cards[:5]]
            if cards:
                item_id = prov.make_id(cards[0]["url"])
                prov.items[item_id] = {**cards[0], "id": item_id, "type": "series"}
                r["first_url"] = cards[0]["url"]
                meta = prov.meta(item_id, "series") or {}
                eps = meta.get("videos") or []
                r["first_title_episodes"] = len(eps)
                ep_vid = eps[0]["id"] if eps else item_id
                streams = prov.streams(ep_vid)
                r["first_title_streams"] = len(streams)
                if mod.NAME == "SeriesDays" and hasattr(prov, "_load_sday_eps"):
                    sday_eps = prov._load_sday_eps(item_id, cards[0]["url"]) or {}
                    first_ep = next(iter(sday_eps.values()), {})
                    r["debug_sources"] = first_ep.get("sources", [])[:5]
                elif mod.NAME == "WOW Drama" and hasattr(prov, "_load_miru"):
                    miru = prov._load_miru(item_id, cards[0]["url"]) or {}
                    first_ep = next(iter((miru.get("episodes") or {}).values()), {})
                    r["debug_miru"] = {
                        "has_nonce": bool(miru.get("nonce")),
                        "ajax_url": miru.get("ajax_url"),
                        "servers": miru.get("servers"),
                        "ep1_embed": first_ep.get("embed"),
                        "ep1_id": first_ep.get("ep_id"),
                    }
                    if not first_ep.get("embed") and first_ep.get("ep_id") and miru.get("servers"):
                        srv_idx = miru["servers"][0][0]
                        r["debug_miru"]["ep1_iframe"] = prov._fetch_miru_iframe(
                            miru["ajax_url"], miru["nonce"], first_ep["ep_id"], srv_idx, cards[0]["url"]
                        )
                elif mod.NAME == "123HD":
                    try:
                        r_chk = prov._session().get(cards[0]["url"], timeout=10, allow_redirects=False)
                        r["debug_redirect"] = {
                            "status": r_chk.status_code,
                            "location": r_chk.headers.get("Location"),
                        }
                    except Exception as red_exc:
                        r["debug_redirect"] = str(red_exc)
        except Exception as exc:
            r["error"] = f"{type(exc).__name__}: {exc}"
        r["last_error"] = prov.last_error
        return r

    def mdo_report() -> dict[str, Any]:
        r: dict[str, Any] = {"base": moviedoofree_live.BASE, "enabled": moviedoofree_live.ENABLED}
        try:
            items = MDO.catalog(None, None, 0, 10, catalog_id="new")
            r["new_items"] = len(items)
            r["sample_titles"] = [m["name"] for m in items[:5]]
            if items:
                r["first_title_streams"] = len(MDO.streams(items[0]["id"] + ":1:1"))
        except Exception as exc:
            r["error"] = f"{type(exc).__name__}: {exc}"
        r["last_error"] = MDO.stats().get("mdo_last_error")
        return r

    jobs = {f"{mod.NAME}": (lambda m=mod, p=prov: wp_report(m, p)) for mod, prov in WP_PROVIDERS}
    jobs["DooFree"] = mdo_report
    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        futures = {name: pool.submit(fn) for name, fn in jobs.items()}
        report = {name: f.result() for name, f in futures.items()}
    report["Indy"] = INDY.stats()
    report["Moka"] = MOKA.stats()
    return report


STORE = PlaylistStore()


def build_manifest() -> dict[str, Any]:
    series_genre_extra = {
        "name": "genre",
        "isRequired": False,
        "options": [
            "2024",
            "2023",
            "2022",
            "2021",
            "2020",
            "ก่อนปี 2020",
            "พากย์ไทย",
            "ซับไทย",
        ],
    }
    movie_genre_extra = {
        "name": "genre",
        "isRequired": False,
        "options": [
            "2024",
            "2023",
            "2022",
            "2021",
            "2020",
            "ก่อนปี 2020",
            "พากย์ไทย",
            "ซับไทย",
        ],
    }
    series_extras = [
        series_genre_extra,
        {"name": "search", "isRequired": False},
        {"name": "skip", "isRequired": False},
    ]
    movie_extras = [
        movie_genre_extra,
        {"name": "search", "isRequired": False},
        {"name": "skip", "isRequired": False},
    ]
    def search_only(cat_type: str, cat_id: str, name: str) -> dict[str, Any]:
        # Search-only catalogs (required "search") are hidden from the home
        # screen and are what most clients query for the search box.
        return {
            "type": cat_type,
            "id": cat_id,
            "name": name,
            "extra": [{"name": "search", "isRequired": True}],
            "extraSupported": ["search"],
            "extraRequired": ["search"],
        }

    home_catalogs: list[dict[str, Any]] = []
    merged_search_catalogs: list[dict[str, Any]] = []
    if indy_live.ENABLED:
        for cat_id, cat_name, _wp, _lang in INDY_ROWS:
            home_catalogs.append(
                {
                    "type": ROW_TYPE,
                    "id": cat_id,
                    "name": cat_name,
                    "extra": [
                        {"name": "search", "isRequired": False},
                        {"name": "skip", "isRequired": False},
                    ],
                    "extraSupported": ["search", "skip"],
                }
            )
        merged_search_catalogs.append(search_only(ROW_TYPE, indy_live.SEARCH_CATALOG_ID, "Indy Anime (ค้นหา)"))
        if SEARCH_ALSO_SERIES and ROW_TYPE != "series":
            merged_search_catalogs.append(search_only("series", indy_live.SEARCH_CATALOG_ID, "Indy Anime (ค้นหา)"))
    if moka_live.ENABLED:
        for cat_id, cat_name, _wp, _lang in MOKA_ROWS:
            home_catalogs.append(
                {
                    "type": ROW_TYPE,
                    "id": cat_id,
                    "name": cat_name,
                    "extra": [
                        {"name": "search", "isRequired": False},
                        {"name": "skip", "isRequired": False},
                    ],
                    "extraSupported": ["search", "skip"],
                }
            )
        merged_search_catalogs.append(search_only(ROW_TYPE, moka_live.SEARCH_CATALOG_ID, "Anime-Moka (ค้นหา)"))
        if MOKA_SEARCH_ALSO_SERIES and ROW_TYPE != "series":
            merged_search_catalogs.append(search_only("series", moka_live.SEARCH_CATALOG_ID, "Anime-Moka (ค้นหา)"))
    # Series type: WOW Drama / 123HD / DooFree, one row per site category
    series_catalogs: list[dict[str, Any]] = []
    extra_search_catalogs: list[dict[str, Any]] = []
    for mod, _prov in WP_PROVIDERS:
        if not mod.ENABLED:
            continue
        for cid, label, _terms, _kind in mod.CATALOGS:
            series_catalogs.append(
                {
                    "type": _kind,
                    "id": cid,
                    "name": label,
                    "extra": [{"name": "skip", "isRequired": False}],
                    "extraSupported": ["skip"],
                }
            )
        extra_search_catalogs.append(
            search_only("series", mod.SEARCH_CATALOG_ID, f"{mod.NAME} (ค้นหา)")
        )
        if getattr(mod, "HAS_MOVIES", False):
            extra_search_catalogs.append(
                search_only("movie", mod.SEARCH_CATALOG_ID, f"{mod.NAME} (ค้นหา)")
            )
    if moviedoofree_live.ENABLED:
        for cid, _path, name in moviedoofree_live.CATALOG_DEFS:
            series_catalogs.append(
                {
                    "type": "movie",
                    "id": MDO_CAT_PREFIX + cid,
                    "name": name,
                    "extra": [
                        {"name": "search", "isRequired": False},
                        {"name": "skip", "isRequired": False},
                    ],
                    "extraSupported": ["search", "skip"],
                }
            )
        extra_search_catalogs.append(
            search_only("movie", MDO_SEARCH_CATALOG_ID, "DooFree (ค้นหา)")
        )
    m3u_search_catalogs = [
        search_only("series", "m3u_series_search", "Series VOD (ค้นหา)"),
        search_only("movie", "m3u_movies_search", "Movies VOD (ค้นหา)"),
    ]
    return {
        "id": ADDON_ID,
        "version": ADDON_VERSION,
        "name": ADDON_NAME,
        "description": "อนิเมะพากย์ไทย/ซับไทย + ซีรีส์ WOW / 123HD / DooFree สำหรับ Nuvio / Stremio",
        "resources": [
            "catalog",
            {"name": "meta", "types": list(VALID_TYPES), "idPrefixes": [ID_PREFIX]},
            {"name": "stream", "types": list(VALID_TYPES), "idPrefixes": [ID_PREFIX]},
        ],
        "types": list(dict.fromkeys(VALID_TYPES)),
        "idPrefixes": [ID_PREFIX],
        "catalogs": [
            # Anime rows (type anime), then the series rows, then search-only catalogs.
            *home_catalogs,
            *series_catalogs,
            *merged_search_catalogs,
            *m3u_search_catalogs,
            *extra_search_catalogs,
        ],
    }


def parse_extra_segment(segment: str) -> dict[str, str]:
    """Parse Stremio path-encoded extras like 'search=abc&skip=100'."""
    result: dict[str, str] = {}
    for pair in segment.split("&"):
        if "=" in pair:
            k, v = pair.split("=", 1)
            result[urllib.parse.unquote(k)] = urllib.parse.unquote(v)
    return result


class AddonHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[HTTP] {self.address_string()} - {format % args}")

    def _base_url(self) -> str:
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
        host_header = self.headers.get("Host", f"{HOST}:{PORT}")
        return f"{proto}://{host_header}"

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=300")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "":
            stats = STORE.stats()
            base_url = self._base_url()
            host_header = self.headers.get("Host", f"{HOST}:{PORT}")
            manifest_url = f"{base_url}/manifest.json"
            html = f"""<!doctype html>
<html lang="th">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{ADDON_NAME}</title>
  <style>
    body {{ font-family: system-ui, sans-serif; background: #0f172a; color: #f8fafc; max-width: 640px; margin: 40px auto; padding: 0 20px; line-height: 1.6; }}
    .card {{ background: #1e293b; border-radius: 12px; padding: 24px; border: 1px solid #334155; }}
    code {{ background: #0f172a; padding: 6px 10px; border-radius: 6px; display: block; word-break: break-all; margin: 12px 0; color: #38bdf8; }}
    .btn {{ display: inline-block; background: #6366f1; color: #fff; text-decoration: none; padding: 10px 18px; border-radius: 8px; font-weight: 600; margin-top: 8px; }}
  </style>
</head>
<body>
  <div class="card">
    <h1>{ADDON_NAME} v{ADDON_VERSION}</h1>
    <p>พร้อมใช้งานสำหรับ <strong>Nuvio</strong> และ <strong>Stremio</strong></p>
    <p>ซีรีส์: <strong>{stats['series_count']:,}</strong> ({stats['episode_count']:,} ตอน) | ภาพยนตร์: <strong>{stats['movie_count']:,}</strong></p>
    <p>คัดลอกลิงก์ Manifest ด้านล่างไปวางใน Nuvio (Settings → Addons → Add Addon):</p>
    <code>{manifest_url}</code>
    <a class="btn" href="stremio://{host_header}/manifest.json">ติดตั้งใน Stremio / Nuvio</a>
  </div>
</body>
</html>"""
            self._send_html(html)
            return

        if path == "/manifest.json":
            self._send_json(build_manifest())
            return

        if path == "/diag":
            self._send_json(run_diag())
            return

        if path == "/health":
            self._send_json({
                "ok": True, **STORE.stats(), **INDY.stats(), **MOKA.stats(), **MDO.stats(),
                "h23": H23.stats(), "wow": WOW.stats(), "sday": SDAY.stats(),
            })
            return

        if path.startswith("/poster/"):
            sid = urllib.parse.unquote(path[len("/poster/") :])
            if sid.endswith(".jpg"):
                sid = sid[:-4]
            wp_mod, wp = wp_provider_by_id(sid)
            if (
                is_mdo_id(sid)
                or wp is not None
                or sid.startswith(indy_live.ID_PREFIX)
                or sid.startswith(moka_live.ID_PREFIX)
            ):
                if is_mdo_id(sid):
                    logo = MDO.poster_source(sid)
                elif wp is not None:
                    logo = wp.poster_source(sid) if wp_mod.ENABLED else ""
                elif sid.startswith(moka_live.ID_PREFIX):
                    logo = MOKA.poster_source(sid)
                else:
                    logo = INDY.poster_source(sid)
                orig = fetch_original_poster(logo) if logo else None
                if orig is not None and query.get("n") == ["1"]:
                    orig = add_new_badge(sid, *orig)
                if orig is not None:
                    img_bytes, ctype = orig
                    self.send_response(200)
                    self._send_cors_headers()
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(img_bytes)))
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.end_headers()
                    self.wfile.write(img_bytes)
                    return
                if logo:
                    self.send_response(302)
                    self._send_cors_headers()
                    self.send_header("Location", logo)
                    self.end_headers()
                    return
                self.send_response(200)
                self._send_cors_headers()
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(FALLBACK_PNG)))
                self.end_headers()
                self.wfile.write(FALLBACK_PNG)
                return

            meta = STORE.get_meta(sid)
            if meta is None:
                self.send_response(404)
                self._send_cors_headers()
                self.end_headers()
                return

            tmdb_info = lookup_tmdb_details(
                sid, meta["name"], meta.get("releaseInfo"), meta.get("type", "series")
            )
            tmdb_url = tmdb_info.get("poster") if tmdb_info else None
            if tmdb_url:
                self.send_response(302)
                self._send_cors_headers()
                self.send_header("Location", tmdb_url)
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                return

            orig = fetch_original_poster(meta.get("poster", ""))
            if orig is not None:
                img_bytes, ctype = orig
                self.send_response(200)
                self._send_cors_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(img_bytes)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(img_bytes)
                return

            free_url = lookup_free_poster(sid, meta["name"], meta.get("type", "series"))
            if not free_url:
                free_url = lookup_extra_poster(sid, meta["name"], meta.get("type", "series"))
            if free_url:
                self.send_response(302)
                self._send_cors_headers()
                self.send_header("Location", free_url)
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                return

            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(FALLBACK_PNG)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            self.wfile.write(FALLBACK_PNG)
            return

        # Catalog: /catalog/<type>/<id>.json or /catalog/<type>/<id>/<extra>.json
        if path.startswith("/catalog/"):
            parts = [p for p in path.split("/") if p]
            if len(parts) < 3 or parts[1] not in VALID_TYPES:
                self._send_json({"metas": []})
                return

            media_type = parts[1]
            catalog_id = urllib.parse.unquote(parts[2])
            if catalog_id.endswith(".json"):
                catalog_id = catalog_id[:-5]

            extra: dict[str, str] = {}
            if len(parts) >= 4 and parts[3].endswith(".json"):
                extra.update(parse_extra_segment(parts[3][:-5]))
            for k, vals in query.items():
                if vals:
                    extra[k] = vals[0]

            search = extra.get("search")
            genre = extra.get("genre")
            try:
                skip = max(0, int(extra.get("skip", "0")))
            except ValueError:
                skip = 0

            base_url = self._base_url()
            mdo_key = mdo_catalog_key(catalog_id)
            if mdo_key is not None:
                live = (
                    MDO.catalog(search, genre, skip, PAGE_SIZE, catalog_id=mdo_key)
                    if moviedoofree_live.ENABLED else []
                )
                recent = mdo_recent_ids() if live else set()
                self._send_json(
                    {"metas": [{**m, "type": media_type,
                                "poster": mdo_poster_url(base_url, m["id"])
                                + ("?n=1" if m["id"] in recent else "")} for m in live]}
                )
                return
            if catalog_id in INDY_ROW_BY_ID:
                wp_cat, _row_lang = INDY_ROW_BY_ID[catalog_id]
                live = _fetch_rest(INDY, search, wp_cat, skip, PAGE_SIZE) if indy_live.ENABLED else []
                items = []
                for m in live:
                    new = m.pop("_new", False)
                    flag = "?n=1" if new else ""
                    items.append({**m, "type": media_type,
                                  "poster": f"{base_url}/poster/{m['id']}.jpg" + flag})
                self._send_json({"metas": items})
                return
            if catalog_id in MOKA_ROW_BY_ID:
                wp_cat, _row_lang = MOKA_ROW_BY_ID[catalog_id]
                live = _fetch_rest(MOKA, search, wp_cat, skip, PAGE_SIZE) if moka_live.ENABLED else []
                items = []
                for m in live:
                    new = m.pop("_new", False)
                    flag = "?n=1" if new else ""
                    items.append({**m, "type": media_type,
                                  "poster": f"{base_url}/poster/{m['id']}.jpg" + flag})
                self._send_json({"metas": items})
                return
            if catalog_id in ROW_BY_ID or catalog_id == ANIME_SEARCH_ID:
                wp_cat, row_lang = ROW_BY_ID.get(catalog_id, (None, None))
                live = merged_anime(search, wp_cat, row_lang, skip)
                items = []
                for m in live:
                    new = m.pop("_new", False)
                    flag = "?n=1" if new else ""
                    items.append({**m, "type": media_type,
                                  "poster": f"{base_url}/poster/{m['id']}.jpg" + flag})
                self._send_json({"metas": items})
                return
            wp_mod, wp = wp_provider_by_catalog(catalog_id)
            if wp is not None:
                live = (
                    wp.catalog(search, genre, skip, WP_PAGE_SIZE,
                               catalog_id=catalog_id, type_hint=media_type)
                    if wp_mod.ENABLED else []
                )
                recent = wp_recent_ids(wp_mod, wp) if live else set()
                self._send_json(
                    {"metas": [{**m, "type": media_type,
                                "poster": f"{base_url}/poster/{m['id']}.jpg"
                                + ("?n=1" if m["id"] in recent else "")} for m in live]}
                )
                return
            if catalog_id in indy_live.CATEGORY_BY_CATALOG:
                live = (
                    INDY.catalog(search, None, skip, PAGE_SIZE,
                                 category=indy_live.CATEGORY_BY_CATALOG[catalog_id])
                    if indy_live.ENABLED else []
                )
                self._send_json(
                    {"metas": [{**m, "type": media_type,
                                "poster": f"{base_url}/poster/{m['id']}.jpg"} for m in live]}
                )
                return
            if catalog_id in (indy_live.CATALOG_ID, indy_live.SEARCH_CATALOG_ID):
                live = INDY.catalog(search, genre, skip, PAGE_SIZE) if indy_live.ENABLED else []
                # answer with the same type the client asked for
                self._send_json(
                    {"metas": [{**m, "type": media_type,
                                "poster": f"{base_url}/poster/{m['id']}.jpg"} for m in live]}
                )
                return
            if catalog_id in moka_live.CATEGORY_BY_CATALOG:
                live = (
                    MOKA.catalog(search, None, skip, PAGE_SIZE,
                                 category=moka_live.CATEGORY_BY_CATALOG[catalog_id])
                    if moka_live.ENABLED else []
                )
                self._send_json(
                    {"metas": [{**m, "type": media_type,
                                "poster": f"{base_url}/poster/{m['id']}.jpg"} for m in live]}
                )
                return
            if catalog_id in (moka_live.CATALOG_ID, moka_live.SEARCH_CATALOG_ID):
                live = MOKA.catalog(search, genre, skip, PAGE_SIZE) if moka_live.ENABLED else []
                self._send_json(
                    {"metas": [{**m, "type": media_type,
                                "poster": f"{base_url}/poster/{m['id']}.jpg"} for m in live]}
                )
                return
            items = [
                {**m, "poster": f"{base_url}/poster/{m['id']}.jpg"}
                for m in STORE.get_catalog(
                    media_type=media_type,
                    catalog_id=catalog_id,
                    search=search,
                    genre=genre,
                    skip=skip,
                )
            ]
            self._send_json({"metas": items})
            return

        # Meta: /meta/<type>/<id>.json
        if path.startswith("/meta/"):
            parts = [p for p in path.split("/") if p]
            if len(parts) >= 3 and parts[1] in VALID_TYPES:
                media_type = parts[1]
                item_id = urllib.parse.unquote(parts[2])
                if item_id.endswith(".json"):
                    item_id = item_id[:-5]
                wp_mod, wp = wp_provider_by_id(item_id)
                if is_mdo_id(item_id):
                    meta = MDO.meta(item_id) if moviedoofree_live.ENABLED else None
                    if meta is not None:
                        poster_url = mdo_poster_url(self._base_url(), item_id)
                        self._send_json(
                            {"meta": {**meta, "type": media_type,
                                      "poster": poster_url, "background": poster_url}}
                        )
                        return
                elif wp is not None:
                    meta = wp.meta(item_id, mtype_hint=media_type) if wp_mod.ENABLED else None
                elif item_id.startswith(indy_live.ID_PREFIX):
                    meta = INDY.meta(item_id) if indy_live.ENABLED else None
                elif item_id.startswith(moka_live.ID_PREFIX):
                    meta = MOKA.meta(item_id) if moka_live.ENABLED else None
                else:
                    meta = STORE.get_meta(item_id, media_type=media_type)
                if meta is not None:
                    base_url = self._base_url()
                    poster_url = f"{base_url}/poster/{item_id}.jpg"
                    enriched = {**meta, "poster": poster_url, "background": poster_url}
                    if not item_id.startswith(LIVE_ID_PREFIXES):
                        td = lookup_tmdb_details(
                            item_id, meta.get("name", ""), meta.get("releaseInfo"),
                            meta.get("type") or media_type,
                        )
                        if td:
                            if td.get("background"):
                                enriched["background"] = td["background"]
                            if td.get("overview"):
                                enriched["description"] = td["overview"]
                            if td.get("genres"):
                                enriched["genres"] = td["genres"]
                    if item_id.startswith(LIVE_ID_PREFIXES):
                        enriched["type"] = media_type
                    self._send_json({"meta": enriched})
                    return
            self._send_json({"meta": None}, status=404)
            return

        # Stream: /stream/<type>/<video_id>.json
        if path.startswith("/stream/"):
            parts = [p for p in path.split("/") if p]
            if len(parts) >= 3 and parts[1] in VALID_TYPES:
                media_type = parts[1]
                video_id = urllib.parse.unquote(parts[2])
                if video_id.endswith(".json"):
                    video_id = video_id[:-5]
                if is_mdo_id(video_id):
                    # movies are requested by bare item id; MDO expects "<id>:1:1"
                    if not MDO_ID_RE.search(video_id):
                        video_id += ":1:1"
                    streams = MDO.streams(video_id) if moviedoofree_live.ENABLED else []
                    self._send_json({"streams": streams})
                    return
                wp_mod, wp = wp_provider_by_id(video_id)
                if wp is not None:
                    streams = wp.streams(video_id) if wp_mod.ENABLED else []
                    self._send_json({"streams": streams})
                    return
                if video_id.startswith(indy_live.ID_PREFIX):
                    streams = INDY.streams(video_id) if indy_live.ENABLED else []
                    self._send_json({"streams": streams})
                    return
                if video_id.startswith(moka_live.ID_PREFIX):
                    streams = MOKA.streams(video_id) if moka_live.ENABLED else []
                    self._send_json({"streams": streams})
                    return
                self._send_json({"streams": STORE.get_streams(video_id, media_type=media_type)})
                return
            self._send_json({"streams": []})
            return

        self._send_json({"error": "Not found"}, status=404)


def main() -> None:
    STORE.load_initial()
    STORE.start_background_refresh()
    server = ThreadingHTTPServer((HOST, PORT), AddonHandler)
    print(f"Nuvio Addon running at http://{HOST}:{PORT}/manifest.json")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.shutdown()


if __name__ == "__main__":
    main()
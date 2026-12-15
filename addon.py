"""
Nuvio / Stremio Addon for Series VOD M3U Playlist.

Serves a Stremio-protocol HTTP addon (manifest, catalog, meta, stream)
parsed from the remote M3U playlist with Referer header forwarding via
behaviorHints.proxyHeaders.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

PLAYLIST_URL = os.environ.get(
    "M3U_URL",
    "https://raw.githubusercontent.com/toytoycnx/M3U-playlist/refs/heads/main/Series_VOD_CLEAN.m3u",
)
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8080"))
REFRESH_INTERVAL = int(os.environ.get("REFRESH_INTERVAL", "3600"))
PAGE_SIZE = int(os.environ.get("PAGE_SIZE", "100"))
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CACHE_PATH = os.environ.get("CACHE_PATH", os.path.join(BASE_DIR, "playlist_cache.m3u"))

ADDON_ID = "com.nuvio.series.vod.m3u"
ADDON_NAME = "Series VOD (M3U)"
ADDON_VERSION = "1.0.0"
ID_PREFIX = "m3u_"

RE_GROUP = re.compile(r'group-title="([^"]*)"')
RE_LOGO = re.compile(r'tvg-logo="([^"]*)"')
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

            series_id = make_series_id(raw_group)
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

    return {
        "metas": metas_preview,
        "meta_details": meta_details,
        "streams": streams_by_video,
        "series_count": len(metas_preview),
        "episode_count": sum(len(m["videos"]) for m in meta_details.values()),
    }


class PlaylistStore:
    """Thread-safe store that fetches, caches, and serves parsed M3U data."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._data: dict[str, Any] = {
            "metas": [],
            "meta_details": {},
            "streams": {},
            "series_count": 0,
            "episode_count": 0,
        }
        self._last_updated: float = 0.0
        self._last_error: str | None = None

    def load_initial(self) -> None:
        """Load from local cache first if present, then refresh from remote."""
        if os.path.exists(CACHE_PATH):
            try:
                with open(CACHE_PATH, "r", encoding="utf-8", errors="replace") as f:
                    parsed = parse_m3u(f.read())
                with self._lock:
                    self._data = parsed
                    self._last_updated = os.path.getmtime(CACHE_PATH)
                print(
                    f"[Cache] Loaded {parsed['series_count']} series, "
                    f"{parsed['episode_count']} episodes from cache."
                )
            except Exception as exc:
                print(f"[Cache] Failed to load cache: {exc}")

        self.refresh()

    def refresh(self) -> None:
        """Download the M3U playlist and update the in-memory index."""
        try:
            req = urllib.request.Request(
                PLAYLIST_URL,
                headers={"User-Agent": "Nuvio-M3U-Addon/1.0"},
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8", errors="replace")

            parsed = parse_m3u(raw)
            try:
                with open(CACHE_PATH, "w", encoding="utf-8") as f:
                    f.write(raw)
            except OSError as cache_err:
                print(f"[Cache] Warning: could not write cache: {cache_err}")

            with self._lock:
                self._data = parsed
                self._last_updated = time.time()
                self._last_error = None
            print(
                f"[Refresh] Loaded {parsed['series_count']} series, "
                f"{parsed['episode_count']} episodes from remote."
            )
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            print(f"[Refresh] Error updating playlist: {exc}")

    def start_background_refresh(self) -> None:
        """Periodically refresh the playlist in a daemon thread."""

        def _loop() -> None:
            while True:
                time.sleep(REFRESH_INTERVAL)
                self.refresh()

        t = threading.Thread(target=_loop, daemon=True)
        t.start()

    def get_catalog(self, search: str | None, skip: int) -> list[dict[str, Any]]:
        with self._lock:
            metas = self._data["metas"]
            if search:
                q = search.strip().lower()
                metas = [m for m in metas if q in m["name"].lower()]
            return metas[skip : skip + PAGE_SIZE]

    def get_meta(self, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._data["meta_details"].get(item_id)

    def get_streams(self, video_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return self._data["streams"].get(video_id, [])

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "series_count": self._data["series_count"],
                "episode_count": self._data["episode_count"],
                "last_updated": self._last_updated,
                "last_error": self._last_error,
            }


STORE = PlaylistStore()


def build_manifest() -> dict[str, Any]:
    return {
        "id": ADDON_ID,
        "version": ADDON_VERSION,
        "name": ADDON_NAME,
        "description": "ซีรีส์ VOD จาก M3U Playlist สำหรับ Nuvio / Stremio",
        "resources": [
            "catalog",
            {"name": "meta", "types": ["series"], "idPrefixes": [ID_PREFIX]},
            {"name": "stream", "types": ["series"], "idPrefixes": [ID_PREFIX]},
        ],
        "types": ["series"],
        "idPrefixes": [ID_PREFIX],
        "catalogs": [
            {
                "type": "series",
                "id": "m3u_series_all",
                "name": "Series VOD",
                "extra": [
                    {"name": "search", "isRequired": False},
                    {"name": "skip", "isRequired": False},
                ],
            }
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
            host_header = self.headers.get("Host", f"{HOST}:{PORT}")
            manifest_url = f"http://{host_header}/manifest.json"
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
    <p>จำนวนซีรีส์: <strong>{stats['series_count']:,}</strong> เรื่อง | ตอนทั้งหมด: <strong>{stats['episode_count']:,}</strong> ตอน</p>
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

        if path == "/health":
            self._send_json({"ok": True, **STORE.stats()})
            return

        # Catalog: /catalog/series/<id>.json or /catalog/series/<id>/<extra>.json
        if path.startswith("/catalog/"):
            parts = [p for p in path.split("/") if p]
            # parts: ['catalog', type, id(.json), optional extra.json]
            if len(parts) < 3 or parts[1] != "series":
                self._send_json({"metas": []})
                return

            extra: dict[str, str] = {}
            if len(parts) >= 4 and parts[3].endswith(".json"):
                extra.update(parse_extra_segment(parts[3][:-5]))
            for k, vals in query.items():
                if vals:
                    extra[k] = vals[0]

            search = extra.get("search")
            try:
                skip = max(0, int(extra.get("skip", "0")))
            except ValueError:
                skip = 0

            self._send_json({"metas": STORE.get_catalog(search=search, skip=skip)})
            return

        # Meta: /meta/series/<id>.json
        if path.startswith("/meta/"):
            parts = [p for p in path.split("/") if p]
            if len(parts) >= 3 and parts[1] == "series":
                item_id = urllib.parse.unquote(parts[2])
                if item_id.endswith(".json"):
                    item_id = item_id[:-5]
                meta = STORE.get_meta(item_id)
                if meta is not None:
                    self._send_json({"meta": meta})
                    return
            self._send_json({"meta": None}, status=404)
            return

        # Stream: /stream/series/<video_id>.json
        if path.startswith("/stream/"):
            parts = [p for p in path.split("/") if p]
            if len(parts) >= 3 and parts[1] == "series":
                video_id = urllib.parse.unquote(parts[2])
                if video_id.endswith(".json"):
                    video_id = video_id[:-5]
                self._send_json({"streams": STORE.get_streams(video_id)})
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

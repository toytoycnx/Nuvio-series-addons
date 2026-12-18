"""
Xtream Codes live-TV source for the Nuvio / Stremio addon.

Reads channels straight from the provider's player_api.php and serves them
as Stremio type "tv". Credentials come from environment variables only.

Env vars:
  XTREAM_HOST     e.g. http://server.example.com:8080   (required)
  XTREAM_USER     username                              (required)
  XTREAM_PASS     password                              (required)
  XTREAM_EXT      m3u8 (default) or ts
  XTREAM_TTL      seconds to cache channel list (default 1800)
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import Any

HOST = os.environ.get("XTREAM_HOST", "").strip().rstrip("/")
USER = os.environ.get("XTREAM_USER", "").strip()
PASSWORD = os.environ.get("XTREAM_PASS", "").strip()
EXT = os.environ.get("XTREAM_EXT", "m3u8").strip().lstrip(".") or "m3u8"
TTL = int(os.environ.get("XTREAM_TTL", "1800"))

ENABLED = bool(HOST and USER and PASSWORD)
CONTENT_TYPE = "tv"
ID_PREFIX = "xtv_"
CATALOG_ID = "xtream_tv"
SEARCH_CATALOG_ID = "xtream_tv_search"
MAX_GENRE_OPTIONS = 150
UA = "Mozilla/5.0 (Linux; Android 12) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"


class XtreamLive:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._loaded_at = 0.0
        self._channels: list[dict[str, Any]] = []
        self._by_id: dict[str, dict[str, Any]] = {}
        self._categories: dict[str, str] = {}
        self._last_error = ""

    # ---- provider access -------------------------------------------------
    def _api(self, action: str) -> Any:
        qs = urllib.parse.urlencode(
            {"username": USER, "password": PASSWORD, "action": action}
        )
        req = urllib.request.Request(
            f"{HOST}/player_api.php?{qs}", headers={"User-Agent": UA}
        )
        with urllib.request.urlopen(req, timeout=40) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def _ensure_loaded(self) -> None:
        if not ENABLED:
            return
        if self._channels and time.time() - self._loaded_at < TTL:
            return
        with self._lock:
            if self._channels and time.time() - self._loaded_at < TTL:
                return
            try:
                cats = self._api("get_live_categories") or []
                streams = self._api("get_live_streams") or []
            except Exception as exc:  # keep serving stale data if refresh fails
                self._last_error = str(exc)
                self._loaded_at = time.time() - TTL + 60  # retry in ~1 min
                print(f"[xtream] load failed: {exc}")
                return
            categories = {
                str(c.get("category_id")): str(c.get("category_name", "")).strip()
                for c in cats
                if isinstance(c, dict)
            }
            channels: list[dict[str, Any]] = []
            for s in streams:
                if not isinstance(s, dict) or not s.get("stream_id"):
                    continue
                sid = str(s["stream_id"])
                channels.append(
                    {
                        "id": f"{ID_PREFIX}{sid}",
                        "stream_id": sid,
                        "name": str(s.get("name") or f"Channel {sid}").strip(),
                        "logo": str(s.get("stream_icon") or "").strip(),
                        "category": categories.get(str(s.get("category_id")), "อื่นๆ"),
                        "num": s.get("num") or 0,
                    }
                )
            self._channels = channels
            self._by_id = {c["id"]: c for c in channels}
            self._categories = categories
            self._loaded_at = time.time()
            self._last_error = ""

    # ---- Stremio-facing API ---------------------------------------------
    def genre_options(self) -> list[str]:
        self._ensure_loaded()
        names = []
        for name in self._categories.values():
            if name and name not in names:
                names.append(name)
        return names[:MAX_GENRE_OPTIONS]

    def _meta_preview(self, c: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": c["id"],
            "type": CONTENT_TYPE,
            "name": c["name"],
            "poster": c["logo"],
            "posterShape": "square",
            "genres": [c["category"]],
        }

    def catalog(
        self, search: str | None, genre: str | None, skip: int, page_size: int
    ) -> list[dict[str, Any]]:
        self._ensure_loaded()
        items = self._channels
        if genre:
            items = [c for c in items if c["category"] == genre]
        if search:
            q = search.strip().lower()
            items = [c for c in items if q in c["name"].lower()]
        return [self._meta_preview(c) for c in items[skip : skip + page_size]]

    def meta(self, item_id: str) -> dict[str, Any] | None:
        self._ensure_loaded()
        c = self._by_id.get(item_id)
        if c is None:
            return None
        m = self._meta_preview(c)
        m["background"] = c["logo"]
        m["logo"] = c["logo"]
        m["description"] = f"ช่องสด • {c['category']}"
        return m

    def streams(self, item_id: str) -> list[dict[str, Any]]:
        self._ensure_loaded()
        c = self._by_id.get(item_id)
        if c is None:
            return []
        url = f"{HOST}/live/{urllib.parse.quote(USER)}/{urllib.parse.quote(PASSWORD)}/{c['stream_id']}.{EXT}"
        return [{"url": url, "name": "Xtream", "title": c["name"]}]

    def stats(self) -> dict[str, Any]:
        return {
            "xtream_enabled": ENABLED,
            "xtream_channels": len(self._channels),
            "xtream_error": self._last_error,
        }


XTREAM = XtreamLive()

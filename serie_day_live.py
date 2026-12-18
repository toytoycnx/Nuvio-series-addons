"""serie_day_live.py — ดึงข้อมูลสดจาก seriesdays.com (รองรับ #ais-episodes JSON)"""
from __future__ import annotations

import json
import os
import re
from typing import Any

from bs4 import BeautifulSoup

from wp_live_base import (
    QUALITY_RE,
    STREAM_TTL,
    TTL,
    UA,
    WordPressProvider,
    _clean,
    env_flag,
    parse_path_overrides,
)

ENABLED = env_flag("SDAY_ENABLED", True)
BASE = os.environ.get("SDAY_BASE", "https://seriesdays.com").rstrip("/")
NAME = "SeriesDays"
ID_PREFIX = "m3u_sday_"
CONTENT_TYPE = "series"
SEARCH_CATALOG_ID = "sday_search"
CATALOGS = [
    ("sday_all", "SeriesDays ทั้งหมด", ("ซีรี่ย์ทั้งหมด", "series"), "series"),
    ("sday_new", "SeriesDays มาใหม่", ("มาใหม่", "episodes", "new"), "series"),
    ("sday_kr", "SeriesDays ซีรี่ย์เกาหลี", ("เกาหลี", "korea"), "series"),
    ("sday_cn", "SeriesDays ซีรี่ย์จีน", ("จีน", "china"), "series"),
    ("sday_us", "SeriesDays ซีรี่ย์ฝรั่ง", ("ฝรั่ง", "usa"), "series"),
    ("sday_jp", "SeriesDays ซีรี่ย์ญี่ปุ่น", ("ญี่ปุ่น", "japan"), "series"),
    ("sday_th", "SeriesDays ซีรี่ย์ไทย", ("ไทย", "thai"), "series"),
    ("sday_netflix", "SeriesDays NETFLIX", ("netflix",), "series"),
]
CATALOG_IDS = frozenset(c[0] for c in CATALOGS)
HAS_MOVIES = any(c[3] == "movie" for c in CATALOGS)
PATH_OVERRIDES = {
    "sday_all": "/series/",
    "sday_new": "/",
    **parse_path_overrides(os.environ.get("SDAY_PATHS", "")),
}
LATEST_CATALOG_ID = "sday_new"
DEFAULT_LANG = os.environ.get("SDAY_DEFAULT_LANG", "").strip()


class SeriesDaysLive(WordPressProvider):
    NAME = NAME
    BASE = BASE
    ID_PREFIX = ID_PREFIX
    CONTENT_TYPE = CONTENT_TYPE
    SEARCH_CATALOG_ID = SEARCH_CATALOG_ID
    CATALOGS = CATALOGS
    PATH_OVERRIDES = PATH_OVERRIDES
    LATEST_CATALOG_ID = LATEST_CATALOG_ID
    DEFAULT_LANG = DEFAULT_LANG

    def _get(self, url: str, referer: str | None = None) -> str | None:
        hdr = {"Referer": referer or self.BASE + "/"}
        try:
            r = self._session().get(url, headers=hdr, timeout=15)
            if r.status_code != 200:
                self.last_error = f"HTTP {r.status_code}: {url}"
                return None
            if not r.encoding or r.encoding.lower() in ("iso-8859-1", "latin-1", "latin1"):
                r.encoding = "utf-8"
            return r.text
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

    def _parse_ais_episodes(self, soup: BeautifulSoup) -> dict[int, dict[str, Any]] | None:
        """อ่านรายการตอนและลิงก์ตัวเล่นจาก <script id='ais-episodes'>"""
        tag = soup.select_one('script#ais-episodes[type="application/json"]')
        if not tag or not tag.string:
            return None
        try:
            rows = json.loads(tag.string)
        except ValueError:
            return None
        if not isinstance(rows, list):
            return None
        eps: dict[int, dict[str, Any]] = {}
        for idx, row in enumerate(rows, start=1):
            if not isinstance(row, dict):
                continue
            num = row.get("number")
            ep_num = int(num) if isinstance(num, int) or (isinstance(num, str) and num.isdigit()) else idx
            while ep_num in eps:
                ep_num += 1
            sources = []
            for src in row.get("sources") or []:
                if isinstance(src, dict) and src.get("url"):
                    sources.append({
                        "label": _clean(src.get("label") or src.get("lang") or "ตัวเล่นหลัก"),
                        "url": str(src["url"]).strip(),
                    })
            eps[ep_num] = {
                "url": str(row.get("url") or "").strip(),
                "title": _clean(row.get("label") or row.get("heading") or f"ตอนที่ {ep_num}"),
                "cover": str(row.get("cover") or "").strip(),
                "sources": sources,
            }
        return dict(sorted(eps.items())) if eps else None

    def _load_sday_eps(self, item_id: str, page_url: str) -> dict[int, dict[str, Any]] | None:
        key = ("sday_eps", item_id)
        cached = self.cache.get(key, TTL)
        if cached is not None:
            return cached
        soup = self._soup(page_url)
        if soup is None:
            return None
        eps = self._parse_ais_episodes(soup)
        if eps:
            self.cache.put(key, eps)
        return eps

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
        eps = self._parse_ais_episodes(soup)
        if not eps:
            return super().meta(item_id, mtype_hint)

        self.cache.put(("sday_eps", item_id), eps)
        mtype = mtype_hint or info.get("type") or self.CONTENT_TYPE
        desc = self._meta_content(soup, "og:description") or self._meta_content(soup, "description")
        videos = [
            {
                "id": f"{item_id}:1:{ep}",
                "title": data["title"],
                "season": 1,
                "episode": ep,
                "thumbnail": data.get("cover") or info["poster"],
            }
            for ep, data in sorted(eps.items())
        ]
        meta = {
            "id": item_id,
            "type": mtype,
            "name": info["name"],
            "poster": info["poster"],
            "background": info["poster"],
            "posterShape": "poster",
            "description": _clean(desc),
            "videos": videos,
        }
        self.cache.put(key, meta)
        return meta

    def streams(self, video_id: str) -> list[dict]:
        key = ("streams", video_id)
        cached = self.cache.get(key, STREAM_TTL)
        if cached is not None:
            return cached

        parts = video_id.rsplit(":", 2)
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            item_id, ep = parts[0], int(parts[2])
        else:
            p2 = video_id.rsplit(":", 1)
            if len(p2) == 2 and p2[1].isdigit():
                item_id, ep = p2[0], int(p2[1])
            else:
                item_id, ep = video_id, 1

        info = self._info(item_id)
        if not info:
            return []

        eps = self._load_sday_eps(item_id, info["url"])
        if not eps:
            return super().streams(video_id)

        ep_entry = eps.get(ep)
        if not ep_entry:
            return []

        result: list[dict] = []
        seen_urls: set[str] = set()
        for src in ep_entry.get("sources") or []:
            label = src["label"]
            embed_url = src["url"]
            try:
                media_list = self._find_media(embed_url, referer=info["url"])
            except Exception as exc:
                self.last_error = f"SDay embed {type(exc).__name__}: {exc}"
                media_list = []
            for media_url, referer in media_list:
                if media_url in seen_urls:
                    continue
                seen_urls.add(media_url)
                q = QUALITY_RE.search(media_url)
                quality = f"{q.group(1)}p" if q else ("HLS" if ".m3u8" in media_url.lower() else "MP4")
                result.append(
                    {
                        "name": f"{self.NAME}\n{label} ({quality})",
                        "title": f"{info['name']} - {ep_entry['title']}",
                        "url": media_url,
                        "behaviorHints": {
                            "notWebReady": True,
                            "bingeGroup": f"{self.ID_PREFIX}{label}-{quality}",
                            "proxyHeaders": {"request": {"Referer": referer, "User-Agent": UA}},
                        },
                    }
                )

        if result:
            self.cache.put(key, result)
        return result


SDAY = SeriesDaysLive()

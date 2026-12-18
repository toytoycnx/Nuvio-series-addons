"""wow_live.py — ดึงข้อมูลสดจาก wow-drama.com (รองรับ Miru Player / AJAX)"""
from __future__ import annotations

import json
import os
import re
from typing import Any

from bs4 import BeautifulSoup

from wp_live_base import (
    EP_RE,
    QUALITY_RE,
    STREAM_TTL,
    TTL,
    UA,
    WordPressProvider,
    _clean,
    env_flag,
    parse_path_overrides,
)

ENABLED = env_flag("WOW_ENABLED", True)
BASE = os.environ.get("WOW_BASE", "https://wow-drama.com").rstrip("/")
NAME = "WOW Drama"
ID_PREFIX = "m3u_wow_"
CONTENT_TYPE = "series"
SEARCH_CATALOG_ID = "wow_search"
CATALOGS = [
    ("wow_all", "WOW Drama ทั้งหมด", ("ทั้งหมด", "all"), "series"),
    ("wow_new", "WOW Drama มาใหม่", ("มาใหม่", "ล่าสุด", "new"), "series"),
    ("wow_cn", "WOW ซีรี่ย์จีน", ("จีน", "chinese", "china"), "series"),
    ("wow_jp", "WOW ซีรี่ย์ญี่ปุ่น", ("ญี่ปุ่น", "japan", "japanese"), "series"),
    ("wow_kr", "WOW ซีรี่ย์เกาหลี", ("เกาหลี", "korean", "korea"), "series"),
    ("wow_th", "WOW ซีรี่ย์ไทย", ("ไทย", "thai"), "series"),
]
CATALOG_IDS = frozenset(c[0] for c in CATALOGS)
HAS_MOVIES = any(c[3] == "movie" for c in CATALOGS)
# หน้าแรกของเว็บ = รายการมาใหม่ (แก้ทับได้ด้วย WOW_PATHS)
PATH_OVERRIDES = {"wow_new": "/", **parse_path_overrides(os.environ.get("WOW_PATHS", ""))}
LATEST_CATALOG_ID = "wow_new"
# ถ้าเว็บนี้เป็นพากย์ไทย/ซับไทยทั้งเว็บ ตั้ง WOW_DEFAULT_LANG ได้
DEFAULT_LANG = os.environ.get("WOW_DEFAULT_LANG", "").strip()

RE_EP_DATA = re.compile(r"var\s+epData\s*=\s*(\{.*?\})\s*;", re.S)
RE_AJAX_URL = re.compile(r"""var\s+miruAjaxUrl\s*=\s*["']([^"']+)["']""")
RE_NONCE = re.compile(r"""var\s+miruNonce\s*=\s*["']([^"']+)["']""")


class WowDramaLive(WordPressProvider):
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

    def _parse_miru(self, html_text: str, soup: BeautifulSoup) -> dict[str, Any] | None:
        """แกะข้อมูลตอน, nonce, ajax url และเซิร์ฟเวอร์จาก Miru Player บนหน้า wow-drama.com"""
        btns = soup.select(".miru-ep-btn[data-ep-id]")
        if not btns:
            return None

        ep_data: dict[str, dict[str, Any]] = {}
        m_data = RE_EP_DATA.search(html_text)
        if m_data:
            try:
                ep_data = json.loads(m_data.group(1))
            except ValueError:
                ep_data = {}

        m_ajax = RE_AJAX_URL.search(html_text)
        m_nonce = RE_NONCE.search(html_text)
        ajax_url = m_ajax.group(1) if m_ajax else f"{self.BASE}/wp-admin/admin-ajax.php"
        nonce = m_nonce.group(1) if m_nonce else ""

        servers: list[tuple[int, str]] = []
        for sbtn in soup.select(".miru-server-btn[data-server-index]"):
            idx_raw = (sbtn.get("data-server-index") or "").strip()
            if idx_raw.isdigit():
                servers.append((int(idx_raw), _clean(sbtn.get_text(" ", strip=True)) or f"Server {idx_raw}"))
        if not servers:
            servers = [(0, "ตัวเล่นหลัก"), (1, "ตัวเล่น HD")]

        # รองรับหลายแท็บ (เช่น แท็บ 1 ซับไทย -> Season 1, แท็บ 2 พากย์ไทย -> Season 2)
        tab_labels: dict[str, str] = {}
        for tbtn in soup.select(".miru-tab-btn[data-target]"):
            target = (tbtn.get("data-target") or "").strip()
            if target:
                tab_labels[target] = _clean(tbtn.get_text(" ", strip=True))

        grids = soup.select(".miru-ep-grid")
        if not grids:
            grids = [soup]

        episodes: dict[tuple[int, int], dict[str, Any]] = {}
        for season_idx, grid in enumerate(grids, start=1):
            grid_id = (grid.get("id") or "").strip()
            group_label = tab_labels.get(grid_id, "")
            grid_btns = grid.select(".miru-ep-btn[data-ep-id]")
            next_ep = 1
            for btn in grid_btns:
                ep_id = (btn.get("data-ep-id") or "").strip()
                if not ep_id:
                    continue
                btn_title = _clean(btn.get("title") or "")
                short_el = btn.select_one(".miru-ep-title")
                short_title = _clean(short_el.get_text(" ", strip=True) if short_el else "")
                m_ep = EP_RE.search(short_title) or EP_RE.search(btn_title)
                if m_ep:
                    ep_num = int(m_ep.group(1))
                else:
                    ep_num = next_ep
                while (season_idx, ep_num) in episodes:
                    ep_num += 1
                next_ep = ep_num + 1

                label = short_title or btn_title or f"ตอนที่ {ep_num}"
                if btn_title and short_title and short_title not in btn_title:
                    label = f"{short_title} ({btn_title})"
                elif btn_title and not short_title:
                    label = btn_title
                if len(grids) > 1 and group_label:
                    label = f"[{group_label}] {label}"

                embed = ""
                if ep_id in ep_data and isinstance(ep_data[ep_id], dict):
                    embed = (ep_data[ep_id].get("embed") or "").strip()

                episodes[(season_idx, ep_num)] = {
                    "ep_id": ep_id,
                    "title": label,
                    "embed": embed,
                }

        if not episodes:
            return None

        return {
            "ajax_url": ajax_url,
            "nonce": nonce,
            "servers": servers,
            "episodes": episodes,
        }

    def _load_miru(self, item_id: str, page_url: str, force: bool = False) -> dict[str, Any] | None:
        key = ("miru", item_id)
        if not force:
            cached = self.cache.get(key, TTL)
            if cached is not None:
                return cached
        html_text = self._get(page_url)
        if not html_text:
            return None
        soup = BeautifulSoup(html_text, "html.parser")
        parsed = self._parse_miru(html_text, soup)
        if parsed is not None:
            self.cache.put(key, parsed)
        return parsed

    def meta(self, item_id: str, mtype_hint: str | None = None):
        key = ("meta", item_id, mtype_hint)
        cached = self.cache.get(key, TTL)
        if cached is not None:
            return cached
        info = self._info(item_id, mtype_hint)
        if not info:
            return None
        html_text = self._get(info["url"])
        if not html_text:
            return None
        soup = BeautifulSoup(html_text, "html.parser")
        miru = self._parse_miru(html_text, soup)
        if miru is None:
            return super().meta(item_id, mtype_hint)

        self.cache.put(("miru", item_id), miru)
        mtype = mtype_hint or info.get("type") or self.CONTENT_TYPE
        desc = self._meta_content(soup, "og:description") or self._meta_content(soup, "description")
        videos = [
            {
                "id": f"{item_id}:{season}:{ep}",
                "title": data["title"],
                "season": season,
                "episode": ep,
                "thumbnail": info["poster"],
            }
            for (season, ep), data in sorted(miru["episodes"].items())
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

    def _fetch_miru_iframe(
        self, ajax_url: str, nonce: str, ep_id: str, server_idx: int, page_url: str
    ) -> str | None:
        try:
            r = self._session().post(
                ajax_url,
                data={
                    "action": "miru_get_api_player_url",
                    "ep_id": ep_id,
                    "server_idx": str(server_idx),
                    "nonce": nonce,
                },
                headers={
                    "Referer": page_url,
                    "Origin": self._origin(page_url),
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=15,
            )
            if r.status_code != 200:
                self.last_error = f"AJAX HTTP {r.status_code}: ep_id={ep_id}"
                return None
            payload = r.json()
            if payload.get("success") and isinstance(payload.get("data"), dict):
                url = (payload["data"].get("url") or "").strip()
                return url or None
        except Exception as exc:
            self.last_error = f"AJAX {type(exc).__name__}: {exc}"
        return None

    def streams(self, video_id: str) -> list[dict]:
        key = ("streams", video_id)
        cached = self.cache.get(key, STREAM_TTL)
        if cached is not None:
            return cached

        parts = video_id.rsplit(":", 2)
        if len(parts) == 3 and parts[1].isdigit() and parts[2].isdigit():
            item_id, season, ep = parts[0], int(parts[1]), int(parts[2])
        else:
            p2 = video_id.rsplit(":", 1)
            if len(p2) == 2 and p2[1].isdigit():
                item_id, season, ep = p2[0], 1, int(p2[1])
            else:
                item_id, season, ep = video_id, 1, 1

        info = self._info(item_id)
        if not info:
            return []

        miru = self._load_miru(item_id, info["url"])
        if miru is None:
            return super().streams(video_id)

        ep_entry = miru["episodes"].get((season, ep))
        if not ep_entry:
            return []

        iframe_targets: list[tuple[str, str]] = []
        if ep_entry.get("embed"):
            iframe_targets.append(("Embed", ep_entry["embed"]))
        else:
            for server_idx, server_label in miru["servers"]:
                iframe_url = self._fetch_miru_iframe(
                    miru["ajax_url"],
                    miru["nonce"],
                    ep_entry["ep_id"],
                    server_idx,
                    info["url"],
                )
                if iframe_url:
                    iframe_targets.append((server_label, iframe_url))

            # ถ้า nonce หมดอายุ ลองโหลดหน้าใหม่ 1 ครั้งเพื่อดึง nonce ล่าสุด
            if not iframe_targets:
                fresh = self._load_miru(item_id, info["url"], force=True)
                if fresh and fresh.get("nonce") != miru.get("nonce"):
                    miru = fresh
                    ep_entry = miru["episodes"].get((season, ep)) or ep_entry
                    for server_idx, server_label in miru["servers"]:
                        iframe_url = self._fetch_miru_iframe(
                            miru["ajax_url"],
                            miru["nonce"],
                            ep_entry["ep_id"],
                            server_idx,
                            info["url"],
                        )
                        if iframe_url:
                            iframe_targets.append((server_label, iframe_url))

        result: list[dict] = []
        seen_urls: set[str] = set()
        for server_label, iframe_url in iframe_targets:
            media_list = self._find_media(iframe_url, referer=info["url"])
            for media_url, referer in media_list:
                if media_url in seen_urls:
                    continue
                seen_urls.add(media_url)
                q = QUALITY_RE.search(media_url)
                quality = f"{q.group(1)}p" if q else ("HLS" if ".m3u8" in media_url.lower() else "MP4")
                result.append(
                    {
                        "name": f"{self.NAME}\n{server_label} ({quality})",
                        "title": f"{info['name']} - {ep_entry['title']}",
                        "url": media_url,
                        "behaviorHints": {
                            "notWebReady": True,
                            "bingeGroup": f"{self.ID_PREFIX}{server_label}-{quality}",
                            "proxyHeaders": {"request": {"Referer": referer, "User-Agent": UA}},
                        },
                    }
                )

        if result:
            self.cache.put(key, result)
        return result


WOW = WowDramaLive()

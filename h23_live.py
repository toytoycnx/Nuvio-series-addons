"""h23_live.py — ดึงข้อมูลสดจาก 123-hdr.com (รองรับ HaLimMovies / Sequel_select + AJAX Player)"""
from __future__ import annotations

import html
import json
import os
import re
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from wp_live_base import (
    EP_RE,
    MEDIA_RE,
    QUALITY_RE,
    STREAM_TTL,
    UA,
    WordPressProvider,
    _clean,
    env_flag,
    parse_path_overrides,
)

ENABLED = env_flag("H23_ENABLED", True)
BASE = os.environ.get("H23_BASE", "https://www.123-hdr.com").rstrip("/")
NAME = "123HD"
ID_PREFIX = "m3u_h23_"
CONTENT_TYPE = "series"
SEARCH_CATALOG_ID = "h23_search"
CATALOGS = [
    ("h23_new", "123HD มาใหม่", ("มาใหม่", "ล่าสุด", "new"), "series"),
    ("h23_movie", "123HD ภาพยนตร์", ("หนัง", "ภาพยนตร์", "movie", "movies"), "movie"),
    ("h23_serie_kr", "123HD ซีรี่ย์เกาหลี", ("เกาหลี", "korean", "korea"), "series"),
    ("h23_serie_cn", "123HD ซีรี่ย์จีน", ("จีน", "chinese", "china"), "series"),
    ("h23_serie_us", "123HD ซีรี่ย์ฝรั่ง", ("ฝรั่ง", "ตะวันตก", "western", "usa", "us"), "series"),
    ("h23_serie_jp", "123HD ซีรี่ย์ญี่ปุ่น", ("ญี่ปุ่น", "japan", "japanese"), "series"),
    ("h23_serie_th", "123HD ซีรี่ย์ไทย", ("ไทย", "thai"), "series"),
]
CATALOG_IDS = frozenset(c[0] for c in CATALOGS)
HAS_MOVIES = any(c[3] == "movie" for c in CATALOGS)
# หน้าแรกของเว็บ = รายการมาใหม่ (แก้ทับได้ด้วย H23_PATHS)
PATH_OVERRIDES = {"h23_new": "/", **parse_path_overrides(os.environ.get("H23_PATHS", ""))}
LATEST_CATALOG_ID = "h23_new"
# ถ้าเว็บนี้เป็นพากย์ไทย/ซับไทยทั้งเว็บ ตั้ง H23_DEFAULT_LANG ได้
DEFAULT_LANG = os.environ.get("H23_DEFAULT_LANG", "").strip()

RE_AJAX_PLAYER = re.compile(r"var\s+ajax_player\s*=\s*(\{.*?\})\s*;", re.S)
RE_HALIM_CFG = re.compile(r"var\s+halim_cfg\s*=\s*(\{.*?\})\s*;", re.S)
RE_IFRAME_SRC = re.compile(r"""<iframe[^>]+src=["']([^"']+)["']""", re.I)


class H23Live(WordPressProvider):
    NAME = NAME
    BASE = BASE
    ID_PREFIX = ID_PREFIX
    CONTENT_TYPE = CONTENT_TYPE
    SEARCH_CATALOG_ID = SEARCH_CATALOG_ID
    CATALOGS = CATALOGS
    PATH_OVERRIDES = PATH_OVERRIDES
    LATEST_CATALOG_ID = LATEST_CATALOG_ID
    DEFAULT_LANG = DEFAULT_LANG

    def _url_from_id(self, item_id: str) -> str:
        return super()._url_from_id(item_id).rstrip("/")

    def _episode_links(self, soup: BeautifulSoup, page_url: str) -> dict[int, dict]:
        """ดึงรายการตอนจาก <select name='Sequel_select'> ของ 123-hdr.com"""
        eps: dict[int, dict] = {}
        options = soup.select('select[name="Sequel_select"] option[value]')
        for idx, opt in enumerate(options, start=1):
            href = urllib.parse.urljoin(page_url, (opt.get("value") or "").strip()).split("#", 1)[0]
            if not href or not self._same_site(href):
                continue
            label = _clean(opt.get_text(" ", strip=True))
            m = EP_RE.search(label) or EP_RE.search(urllib.parse.unquote(urllib.parse.urlsplit(href).path))
            ep_num = int(m.group(1)) if m else idx
            while ep_num in eps:
                ep_num += 1
            eps[ep_num] = {"url": href, "title": label or f"ตอนที่ {ep_num}"}
        if eps:
            return dict(sorted(eps.items()))
        return super()._episode_links(soup, page_url)

    def _extract_halim_streams(self, html_text: str, page_url: str) -> list[tuple[str, str, str]]:
        """ยิง AJAX ไปยัง halim-ajax.php เพื่อดึง iframe/ลิงก์วิดีโอของแต่ละเซิร์ฟเวอร์"""
        soup = BeautifulSoup(html_text, "html.parser")
        ajax_url = f"{self.BASE}/wp-content/themes/halimmovies_54/halim-ajax.php"
        nonce = ""
        m_ap = RE_AJAX_PLAYER.search(html_text)
        if m_ap:
            try:
                ap = json.loads(m_ap.group(1))
                ajax_url = ap.get("url") or ajax_url
                nonce = ap.get("nonce") or ""
            except ValueError:
                pass

        csrf_el = soup.select_one('meta[name="csrf-token"]')
        csrf_token = (csrf_el.get("content") or "").strip() if csrf_el else ""

        # รวบรวมปุ่มเซิร์ฟเวอร์ (เช่น พากย์ไทย server=1, ซับไทย server=2)
        buttons: list[tuple[str, str, str, str]] = []
        seen_btn: set[tuple[str, str, str]] = set()
        for el in soup.select("[data-post-id][data-server]"):
            pid = (el.get("data-post-id") or "").strip()
            srv = (el.get("data-server") or "").strip()
            ep_attr = (el.get("data-episode") or "0").strip()
            if not pid or not srv:
                continue
            key = (pid, srv, ep_attr)
            if key in seen_btn:
                continue
            seen_btn.add(key)
            label = _clean(el.get_text(" ", strip=True)) or f"Server {srv}"
            buttons.append((pid, srv, ep_attr, label))

        if not buttons:
            m_cfg = RE_HALIM_CFG.search(html_text)
            if m_cfg:
                try:
                    cfg = json.loads(m_cfg.group(1))
                    pid = str(cfg.get("post_id") or "")
                    if pid:
                        buttons.append((pid, str(cfg.get("server") or "1"), str(cfg.get("episode") or "0"), "ตัวเล่นหลัก"))
                except ValueError:
                    pass

        out: list[tuple[str, str, str]] = []  # (server_label, media_url, referer)
        seen_media: set[str] = set()
        headers = {
            "Referer": page_url,
            "Origin": self._origin(page_url),
            "X-Requested-With": "XMLHttpRequest",
        }
        if csrf_token:
            headers["X-CSRF-TOKEN"] = csrf_token

        for pid, srv, ep_attr, label in buttons:
            try:
                r = self._session().post(
                    ajax_url,
                    data={
                        "action": "halim_ajax_player",
                        "nonce": nonce,
                        "episode": ep_attr,
                        "postid": pid,
                        "server": srv,
                        "subsv_id": "",
                    },
                    headers=headers,
                    timeout=15,
                )
                if r.status_code != 200 or not r.text:
                    continue
                body = html.unescape(r.text.replace("\\/", "/"))
                # 1) หา .m3u8 / .mp4 ตรงๆ ในผลลัพธ์ AJAX
                for m in MEDIA_RE.findall(body):
                    full_m = ("https:" + m) if m.startswith("//") else m
                    if not self._is_ad_url(full_m) and full_m not in seen_media:
                        seen_media.add(full_m)
                        out.append((label, full_m, self._origin(page_url) + "/"))
                # 2) หา iframe ในผลลัพธ์ AJAX แล้วตามไปแกะ .m3u8 / .mp4
                for iframe_src in RE_IFRAME_SRC.findall(body):
                    full_if = urllib.parse.urljoin(page_url, iframe_src.strip())
                    if self._is_ad_url(full_if):
                        continue
                    try:
                        for media_url, ref in self._find_media(full_if, referer=page_url):
                            if media_url not in seen_media:
                                seen_media.add(media_url)
                                out.append((label, media_url, ref))
                    except Exception as sub_exc:
                        self.last_error = f"H23 iframe {type(sub_exc).__name__} ({full_if}): {sub_exc}"
            except Exception as exc:
                self.last_error = f"H23 AJAX {type(exc).__name__}: {exc}"
        return out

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

        html_text = self._get(watch_url, referer=info["url"])
        if not html_text:
            return []

        found = self._extract_halim_streams(html_text, watch_url)
        if not found:
            for media_url, ref in self._find_media(watch_url):
                found.append(("ตัวเล่นหลัก", media_url, ref))

        result: list[dict] = []
        for label, media_url, referer in found:
            q = QUALITY_RE.search(media_url)
            quality = f"{q.group(1)}p" if q else ("HLS" if ".m3u8" in media_url.lower() else "MP4")
            title = info["name"] + (f" - ตอนที่ {ep}" if ep else "")
            result.append(
                {
                    "name": f"{self.NAME}\n{label} ({quality})",
                    "title": title,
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


H23 = H23Live()

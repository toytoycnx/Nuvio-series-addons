"""SeriesDays provider for Nuvio.

Uses the public WordPress archives and the site's public episode/embed references.
No CAPTCHA, login, DRM, or access-control bypass is attempted.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
from typing import Any

from bs4 import BeautifulSoup

from wp_live_base import (
    QUALITY_RE, STREAM_TTL, TTL, UA, WordPressProvider, _clean,
    env_flag, parse_path_overrides,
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
HAS_MOVIES = False
PATH_OVERRIDES = {
    "sday_all": "/series/",
    "sday_new": "/episodes/",
    "sday_kr": "/genre/ซีรี่ย์เกาหลี/",
    "sday_cn": "/genre/ซีรี่ย์จีน/",
    "sday_us": "/genre/ซีรี่ย์ฝรั่ง/",
    "sday_jp": "/genre/ซีรี่ย์ญี่ปุ่น/",
    "sday_th": "/genre/ซีรี่ย์ไทย/",
    "sday_netflix": "/genre/ซีรี่ย์-netflix/",
    **parse_path_overrides(os.environ.get("SDAY_PATHS", "")),
}
LATEST_CATALOG_ID = "sday_new"
DEFAULT_LANG = os.environ.get("SDAY_DEFAULT_LANG", "").strip()
MVSHD_HOST_SUFFIX = os.environ.get("SDAY_MVSHD_HOST_SUFFIX", "mvshd.com").lower()
MAX_ARCHIVE_PAGES = max(1, min(30, int(os.environ.get("SDAY_MAX_PAGES", "20"))))
EP_PATH_RE = re.compile(r"^(/series/.+?)/ep-\d+/?$", re.I)
UUID_RE = re.compile(r"(?:^|/)embed/([0-9a-fA-F-]{36})(?:[/?#]|$)")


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
        try:
            r = self._session().get(
                url, headers={"Referer": referer or self.BASE + "/"}, timeout=20
            )
            if r.status_code != 200:
                self.last_error = f"HTTP {r.status_code}: {urllib.parse.urlsplit(url).netloc}"
                return None
            if not r.encoding or r.encoding.lower() in ("iso-8859-1", "latin-1", "latin1"):
                r.encoding = "utf-8"
            return r.text
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

    @staticmethod
    def _parent_series_url(url: str) -> str | None:
        p = urllib.parse.urlsplit(url)
        path = urllib.parse.unquote(p.path)
        m = EP_PATH_RE.match(path)
        if not m:
            return None
        clean_path = urllib.parse.quote(m.group(1).rstrip("/") + "/", safe="/")
        return urllib.parse.urlunsplit((p.scheme, p.netloc, clean_path, "", ""))

    def _episode_archive_cards(self, base: str, page: int) -> list[dict]:
        """Turn /episodes/ watch-page cards into unique parent series cards."""
        page_url = self._page_url(base, page)
        key = ("sday_episode_archive", page_url)
        cached = self.cache.get(key, TTL)
        if cached is not None:
            return cached
        soup = self._soup(page_url)
        if soup is None:
            return []
        cards: list[dict] = []
        seen: set[str] = set()
        # Prefer card-like containers; anchor fallback handles simpler themes.
        nodes = []
        for selector in ("article", ".item", ".post", ".episode-item",
                         ".video-item", ".thumb", ".movie-item"):
            found = soup.select(selector)
            if len(found) >= 2:
                nodes = found
                break
        if not nodes:
            nodes = soup.select("a[href]")
        for node in nodes:
            anchors = [node] if node.name == "a" and node.get("href") else node.select("a[href]")
            for a in anchors:
                href = urllib.parse.urljoin(page_url, a.get("href", "")).split("#", 1)[0]
                parent = self._parent_series_url(href)
                if not parent or parent in seen or not self._same_site(parent):
                    continue
                heading = node.select_one("h1, h2, h3, .title, .entry-title")
                img = node.select_one("img")
                title = (_clean(heading.get_text(" ", strip=True)) if heading else "")
                title = title or _clean(a.get("title")) or _clean(img.get("alt") if img else "")
                # Episode-card titles often include the episode number; remove it.
                title = re.sub(r"\s*(?:ตอนที่|ตอน|EP\.?\s*)\d+.*$", "", title, flags=re.I).strip(" -|:")
                if len(title) < 2:
                    title = urllib.parse.unquote(parent.rstrip("/").rsplit("/", 1)[-1]).replace("-", " ")
                poster = self._img_src(img, page_url) if img else ""
                seen.add(parent)
                cards.append({"url": parent, "name": title, "poster": poster})
        self.cache.put(key, cards)
        return cards

    def catalog(self, search=None, genre=None, skip=0, page_size=40,
                catalog_id=None, type_hint=None) -> list[dict]:
        try:
            skip = max(0, int(skip or 0))
            page_size = max(1, min(100, int(page_size or 40)))
        except (TypeError, ValueError):
            skip, page_size = 0, 40
        search = (search or "").strip()
        if catalog_id == self.SEARCH_CATALOG_ID:
            if not search:
                return []
            base = f"{self.BASE}/?s={urllib.parse.quote_plus(search)}"
            kind = type_hint or self.CONTENT_TYPE
            is_latest = False
        else:
            definition = self._catalog_def(catalog_id)
            if not definition:
                return []
            kind = definition[3]
            base = self._category_url(catalog_id)
            is_latest = catalog_id == "sday_new"

        collect = self._episode_archive_cards if is_latest else self._page_cards
        first = collect(base, 1)
        if not first:
            return []
        per_page = max(1, len(first))
        start_page = skip // per_page + 1
        offset = skip % per_page
        cards: list[dict] = []
        seen_urls: set[str] = set()
        # SeriesDays currently has a modest archive depth; hard cap avoids runaway crawling.
        for page in range(start_page, MAX_ARCHIVE_PAGES + 1):
            batch = first if page == 1 else collect(base, page)
            if not batch:
                break
            new_count = 0
            for card in batch:
                url = card.get("url", "")
                if url and url not in seen_urls:
                    seen_urls.add(url)
                    cards.append(card)
                    new_count += 1
            if page > 1 and new_count == 0:
                break
            if len(cards) >= offset + page_size:
                break

        selected = cards[offset:offset + page_size]
        metas = []
        for card in selected:
            item_id = self.make_id(card["url"])
            self.items[item_id] = {
                **self.items.get(item_id, {}), **card,
                "id": item_id, "type": kind,
            }
            metas.append({
                "id": item_id, "type": kind, "name": card["name"],
                "poster": card["poster"], "posterShape": "poster",
            })
        return metas

    @staticmethod
    def _collect_episode_sources(value: Any, inherited_label: str = "") -> list[dict[str, str]]:
        """Normalize the site's player/language variants into labeled URLs."""
        found: list[dict[str, str]] = []
        language_keys = {
            "dub": "พากย์ไทย", "thai_dub": "พากย์ไทย", "thaidub": "พากย์ไทย",
            "พากย์ไทย": "พากย์ไทย", "เสียงไทย": "พากย์ไทย",
            "sub": "ซับไทย", "subtitle": "ซับไทย", "thai_sub": "ซับไทย",
            "thaisub": "ซับไทย", "ซับไทย": "ซับไทย", "บรรยายไทย": "ซับไทย",
        }

        def walk(node: Any, label: str = "") -> None:
            if isinstance(node, str):
                candidate = node.strip()
                if candidate.startswith(("http://", "https://", "/", "//")):
                    found.append({"label": label or "ตัวเล่นหลัก", "url": candidate})
                return
            if isinstance(node, list):
                for child in node:
                    walk(child, label)
                return
            if not isinstance(node, dict):
                return

            raw_label = (node.get("label") or node.get("lang") or node.get("language")
                         or node.get("name") or node.get("title") or label)
            current_label = _clean(str(raw_label)) if raw_label else label
            normalized = re.sub(r"[\s_-]+", "", current_label).lower()
            current_label = language_keys.get(normalized, language_keys.get(current_label, current_label))

            url = node.get("url") or node.get("src") or node.get("embed") or node.get("iframe")
            if isinstance(url, str) and url.strip():
                found.append({"label": current_label or "ตัวเล่นหลัก", "url": url.strip()})

            # Some pages group variants under keys such as dub/sub or language names.
            for key, child in node.items():
                key_text = str(key).strip()
                key_norm = re.sub(r"[\s_-]+", "", key_text).lower()
                child_label = language_keys.get(key_norm, language_keys.get(key_text, current_label))
                if key in ("sources", "players", "servers", "data", "items", "streams"):
                    walk(child, current_label)
                elif key_norm in language_keys or isinstance(child, (dict, list)):
                    walk(child, child_label or current_label)

        walk(value, inherited_label)
        unique: dict[str, dict[str, str]] = {}
        for source in found:
            url = source["url"]
            unique.setdefault(url, source)
        return list(unique.values())

    def _parse_ais_episodes(self, soup: BeautifulSoup) -> dict[int, dict[str, Any]] | None:
        tag = soup.select_one('script#ais-episodes[type="application/json"]')
        if not tag:
            return None
        raw = tag.string or tag.get_text()
        if not raw.strip():
            return None
        try:
            rows = json.loads(raw)
        except (ValueError, TypeError):
            return None
        if isinstance(rows, dict):
            rows = rows.get("episodes") or rows.get("data") or []
        if not isinstance(rows, list):
            return None
        eps: dict[int, dict[str, Any]] = {}
        for idx, row in enumerate(rows, 1):
            if not isinstance(row, dict):
                continue
            num = row.get("number") or row.get("episode") or idx
            try:
                ep_num = int(str(num).strip())
            except (ValueError, TypeError):
                ep_num = idx
            while ep_num in eps:
                ep_num += 1
            raw_sources = row.get("sources") or row.get("players") or row.get("servers") or []
            # Also accept language variants stored directly on the episode object.
            direct_variants = {
                key: row[key] for key in (
                    "dub", "thai_dub", "พากย์ไทย", "sub", "subtitle", "thai_sub", "ซับไทย"
                ) if row.get(key)
            }
            sources = self._collect_episode_sources(raw_sources)
            sources.extend(self._collect_episode_sources(direct_variants))
            deduped: dict[str, dict[str, str]] = {}
            for source in sources:
                source_url = urllib.parse.urljoin(self.BASE + "/", source["url"])
                deduped.setdefault(source_url, {"label": source["label"], "url": source_url})
            eps[ep_num] = {
                "url": urllib.parse.urljoin(self.BASE + "/", str(row.get("url") or "").strip()) if row.get("url") else "",
                "title": _clean(row.get("label") or row.get("heading") or row.get("title") or f"ตอนที่ {ep_num}"),
                "cover": urllib.parse.urljoin(self.BASE + "/", str(row.get("cover") or "").strip()) if row.get("cover") else "",
                "sources": list(deduped.values()),
            }
        return dict(sorted(eps.items())) if eps else None

    def _load_sday_eps(self, item_id: str, page_url: str):
        key = ("sday_eps", item_id)
        cached = self.cache.get(key, TTL)
        if cached is not None:
            return cached
        soup = self._soup(page_url)
        eps = self._parse_ais_episodes(soup) if soup else None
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
        videos = [{
            "id": f"{item_id}:1:{ep}", "title": data["title"],
            "season": 1, "episode": ep,
            "thumbnail": data.get("cover") or info["poster"],
        } for ep, data in sorted(eps.items())]
        meta = {
            "id": item_id, "type": mtype, "name": info["name"],
            "poster": info["poster"], "background": info["poster"],
            "posterShape": "poster", "description": _clean(desc),
            "videos": videos,
        }
        self.cache.put(key, meta)
        return meta

    @staticmethod
    def _is_mvshd_embed(embed_url: str) -> bool:
        try:
            host = (urllib.parse.urlsplit(embed_url).hostname or "").lower()
            return host == MVSHD_HOST_SUFFIX or host.endswith("." + MVSHD_HOST_SUFFIX)
        except ValueError:
            return False

    def _resolve_mvshd(self, embed_url: str, parent_page: str) -> list[tuple[str, str]]:
        parsed = urllib.parse.urlsplit(embed_url)
        match = UUID_RE.search(parsed.path + ("/" + parsed.fragment if parsed.fragment else ""))
        if not match:
            match = UUID_RE.search(embed_url)
        if not match:
            self.last_error = "MVSHD embed UUID not found"
            return []
        embed_origin = f"{parsed.scheme}://{parsed.netloc}"
        api_url = urllib.parse.urljoin(embed_origin + "/", f"api/play-token/{match.group(1)}")
        parent = urllib.parse.urlsplit(parent_page or self.BASE + "/")
        parent_origin = f"{parent.scheme}://{parent.netloc}"
        headers = {
            "User-Agent": UA, "Accept": "application/json",
            "Content-Type": "application/json", "Referer": embed_url,
            "Origin": embed_origin, "x-embed-referrer": parent_origin,
        }
        payload = {"referrer": parent_origin, "origin": parent_origin, "href": embed_url}
        try:
            response = self._session().post(api_url, headers=headers, json=payload, timeout=20)
            if response.status_code != 200:
                srv = response.headers.get("server", "")
                cf_ray = response.headers.get("cf-ray", "")
                cf_mit = response.headers.get("cf-mitigated", "")
                snippet = (response.text or "").strip().replace("\n", " ")[:200]
                self.last_error = (
                    f"MVSHD play-token HTTP {response.status_code} "
                    f"(server={srv}, cf-ray={cf_ray}, cf-mit={cf_mit}): {snippet}"
                )
                print("[SERIESDAYS DEBUG]", self.last_error, flush=True)
                return []
            data = response.json()
        except Exception as exc:
            self.last_error = f"MVSHD play-token {type(exc).__name__}: {exc}"
            return []
        if not isinstance(data, dict):
            self.last_error = "MVSHD play-token returned invalid JSON"
            return []
        raw = data.get("streamUrl") or data.get("r2Url")
        if not isinstance(raw, str) or not raw.strip():
            self.last_error = "MVSHD play-token response has no stream URL"
            return []
        stream_url = urllib.parse.urljoin(embed_origin + "/", raw.strip())
        parts = urllib.parse.urlsplit(stream_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            self.last_error = "MVSHD returned an invalid stream URL"
            return []
        return [(stream_url, embed_url)]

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
        entry = eps.get(ep)
        if not entry:
            return []
        result: list[dict] = []
        seen: set[str] = set()
        for src in entry.get("sources") or []:
            label, embed_url = src["label"], src["url"]
            if self._is_mvshd_embed(embed_url):
                media = self._resolve_mvshd(embed_url, info["url"])
                # If the public token endpoint refuses the request, inspect this
                # specific public embed page (not the shared episode page), so a
                # Thai-dub source can never be mislabeled as Thai-sub or vice versa.
                if not media:
                    media = self._find_media(embed_url, referer=entry.get("url") or info["url"])
            else:
                try:
                    media = self._find_media(embed_url, referer=info["url"])
                except Exception as exc:
                    self.last_error = f"SDay embed {type(exc).__name__}: {exc}"
                    media = []
            for media_url, referer in media:
                if media_url in seen:
                    continue
                seen.add(media_url)
                q = QUALITY_RE.search(media_url)
                quality = f"{q.group(1)}p" if q else (
                    "HLS" if ".m3u8" in media_url.lower()
                    or "/manifest" in urllib.parse.urlsplit(media_url).path.lower()
                    else "MP4"
                )
                result.append({
                    "name": f"{self.NAME}\n{label} ({quality})",
                    "title": f"{info['name']} - {entry['title']}",
                    "url": media_url,
                    "behaviorHints": self._stream_hints(
                        referer, f"{self.ID_PREFIX}{label}-{quality}"
                    ),
                })
        if result:
            self.cache.put(key, result)
        return result


SDAY = SeriesDaysLive()


from __future__ import annotations
import html, os, re, threading, time, urllib.parse
from typing import Any
import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
TIMEOUT = 20
TTL = int(os.environ.get("PROVIDER_TTL", "600"))
STREAM_TTL = int(os.environ.get("PROVIDER_STREAM_TTL", "1800"))

class _Cache:
    def __init__(self):
        self.data, self.lock = {}, threading.Lock()
    def get(self, key, ttl):
        with self.lock:
            row = self.data.get(key)
        return row[1] if row and time.time() - row[0] < ttl else None
    def put(self, key, value):
        with self.lock:
            self.data[key] = (time.time(), value)

class _WordPressProvider:
    BASE = ""
    ID_PREFIX = ""
    CONTENT_TYPE = "series"
    CATALOGS = []
    def __init__(self):
        self.cache, self.items = _Cache(), {}
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "th-TH,th;q=0.9,en-US;q=0.8",
            "Referer": self.BASE + "/",
        })
        self.last_error = None

    def _get(self, url):
        try:
            response = self.session.get(url, timeout=TIMEOUT)
            if response.status_code != 200:
                self.last_error = f"HTTP {response.status_code}: {url}"
                return None
            response.encoding = response.apparent_encoding or "utf-8"
            return response.text
        except requests.RequestException as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

    def _soup(self, url):
        body = self._get(url)
        return BeautifulSoup(body, "html.parser") if body else None

    def _category_url(self, catalog_id):
        key = ("category_url", catalog_id)
        cached = self.cache.get(key, TTL)
        if cached:
            return cached
        definition = next((x for x in self.CATALOGS if x[0] == catalog_id), None)
        if not definition:
            return self.BASE + "/"
        _cid, _label, terms, _kind = definition
        soup = self._soup(self.BASE + "/")
        links = []
        if soup:
            for a in soup.select("a[href]"):
                label = " ".join(a.get_text(" ", strip=True).split())
                href = urllib.parse.urljoin(self.BASE + "/", a.get("href", ""))
                if href.startswith(self.BASE) and any(t.casefold() in (label + " " + href).casefold() for t in terms):
                    links.append(href)
        chosen = next((u for u in links if any(t.casefold() in u.casefold() for t in terms)),
                      links[0] if links else self.BASE + "/")
        self.cache.put(key, chosen)
        return chosen

    def _extract_cards(self, soup):
        nodes = []
        for selector in ("article", ".movie-item", ".movie-box", ".post", ".item",
                         ".video-item", ".film-item", ".series-item", ".thumb"):
            found = soup.select(selector)
            if len(found) >= 2:
                nodes = found
                break
        if not nodes:
            nodes = soup.select("a[href]")
        found_items = []
        for node in nodes:
            a = node if node.name == "a" and node.get("href") else node.select_one("a[href]")
            if not a:
                continue
            url = urllib.parse.urljoin(self.BASE + "/", a.get("href", ""))
            if not url.startswith(self.BASE) or url.rstrip("/") == self.BASE:
                continue
            title = (a.get("title") or a.get_text(" ", strip=True) or "").strip()
            img = node.select_one("img") if hasattr(node, "select_one") else None
            if not title and img:
                title = (img.get("alt") or img.get("title") or "").strip()
            poster = ""
            if img:
                poster = img.get("data-src") or img.get("data-lazy-src") or img.get("src") or ""
                poster = urllib.parse.urljoin(self.BASE + "/", poster)
            if not title or len(title) < 2:
                continue
            if any(x in url.lower() for x in ("/category/", "/tag/", "/page/", "/wp-content/")):
                continue
            found_items.append({"url": url, "name": html.unescape(title), "poster": poster})
        unique, seen = [], set()
        for item in found_items:
            if item["url"] not in seen:
                seen.add(item["url"])
                unique.append(item)
        return unique

    def catalog(self, search=None, genre=None, skip=0, page_size=100, catalog_id=None):
        if catalog_id not in {x[0] for x in self.CATALOGS}:
            return []
        key = ("catalog", catalog_id, int(skip), (search or "").casefold())
        cached = self.cache.get(key, TTL)
        if cached is not None:
            return cached
        base = self._category_url(catalog_id)
        start_page = int(skip) // 20 + 1
        results = []
        for page in range(start_page, start_page + 8):
            url = base if page == 1 else base.rstrip("/") + f"/page/{page}/"
            soup = self._soup(url)
            if not soup:
                break
            cards = self._extract_cards(soup)
            if not cards:
                break
            for card in cards:
                if search and search.casefold() not in card["name"].casefold():
                    continue
                path = urllib.parse.urlparse(card["url"]).path.strip("/")
                item_id = self.ID_PREFIX + urllib.parse.quote(path, safe="")
                kind = next(x[3] for x in self.CATALOGS if x[0] == catalog_id)
                self.items[item_id] = {**card, "id": item_id, "type": kind}
                results.append({"id": item_id, "type": kind, "name": card["name"],
                                "poster": card["poster"], "posterShape": "poster"})
            if len(results) >= (int(skip) % 20) + int(page_size):
                break
        result = results[int(skip) % 20:int(skip) % 20 + int(page_size)]
        self.cache.put(key, result)
        return result

    def catalogs(self):
        return [{"type": kind, "id": cid, "name": label,
                 "extra": [{"name": "search", "isRequired": False},
                           {"name": "skip", "isRequired": False}]}
                for cid, label, _terms, kind in self.CATALOGS]

    def _info(self, item_id):
        if item_id in self.items:
            return self.items[item_id]
        if not item_id.startswith(self.ID_PREFIX):
            return None
        path = urllib.parse.unquote(item_id[len(self.ID_PREFIX):])
        url = self.BASE + "/" + path.strip("/") + "/"
        soup = self._soup(url)
        if not soup:
            return None
        title = ""
        for selector in ("h1", ".entry-title", ".post-title", "title"):
            el = soup.select_one(selector)
            if el and el.get_text(" ", strip=True):
                title = el.get_text(" ", strip=True)
                break
        if not title:
            title = path.rsplit("/", 1)[-1].replace("-", " ")
        image = soup.select_one('meta[property="og:image"]')
        poster = image.get("content", "") if image else ""
        if not poster:
            img = soup.select_one(".post-thumbnail img, article img, .entry-content img")
            if img:
                poster = img.get("data-src") or img.get("src") or ""
        info = {"id": item_id, "url": url, "name": title, "poster": poster,
                "type": self.CONTENT_TYPE}
        self.items[item_id] = info
        return info

    def meta(self, item_id, mtype_hint=None):
        info = self._info(item_id)
        if not info:
            return None
        soup = self._soup(info["url"])
        if not soup:
            return None
        videos, seen = [], set()
        for a in soup.select("a[href]"):
            href = urllib.parse.urljoin(info["url"], a.get("href", ""))
            label = " ".join(a.get_text(" ", strip=True).split())
            if not href.startswith(self.BASE) or href == info["url"]:
                continue
            if re.search(r"(ตอนที่|ep\\.?\\s*\\d+|episode\\s*\\d+|ตอนจบ)", label, re.I) and href not in seen:
                seen.add(href)
                m = re.search(r"(?:ตอนที่|ep\\.?\\s*|episode\\s*)(\\d+)", label, re.I)
                ep = int(m.group(1)) if m else len(videos) + 1
                videos.append({"id": f"{item_id}:1:{ep}", "title": label or f"ตอนที่ {ep}",
                               "season": 1, "episode": ep, "thumbnail": info["poster"]})
        if not videos and info["type"] == "movie":
            videos = [{"id": f"{item_id}:1:1", "title": "Full", "season": 1,
                       "episode": 1, "thumbnail": info["poster"]}]
        desc = soup.select_one('meta[name="description"], meta[property="og:description"]')
        return {"id": item_id, "type": info["type"], "name": info["name"],
                "poster": info["poster"], "background": info["poster"],
                "posterShape": "poster", "description": desc.get("content", "") if desc else "",
                "videos": videos}

    def streams(self, video_id):
        try:
            item_id, _season, ep = video_id.rsplit(":", 2)
        except ValueError:
            item_id, ep = video_id, "1"
        info = self._info(item_id)
        if not info:
            return []
        key = ("streams", video_id)
        cached = self.cache.get(key, STREAM_TTL)
        if cached is not None:
            return cached
        page = self._get(info["url"])
        if not page:
            return []
        soup = BeautifulSoup(page, "html.parser")
        watch_url = info["url"]
        for a in soup.select("a[href]"):
            label = a.get_text(" ", strip=True)
            m = re.search(r"(?:ตอนที่|ep\\.?\\s*|episode\\s*)(\\d+)", label, re.I)
            if m and m.group(1) == str(int(ep)):
                watch_url = urllib.parse.urljoin(info["url"], a["href"])
                break
        watch_html = self._get(watch_url) or ""
        urls = []
        pattern = r"https?://[^\"'\\s<>]+?\\.(?:m3u8|mp4)(?:\\?[^\"'\\s<>]*)?"
        for match in re.findall(pattern, watch_html, re.I):
            clean = match.replace("\\\\/", "/")
            if clean not in urls:
                urls.append(clean)
        result = [{"name": self.__class__.__name__ + " Direct",
                   "title": info["name"], "url": url,
                   "behaviorHints": {"notWebReady": True,
                                     "proxyHeaders": {"request": {"Referer": self.BASE + "/"}}}}
                  for url in urls]
        if result:
            self.cache.put(key, result)
        return result

    def poster_source(self, item_id):
        return (self.items.get(item_id) or {}).get("poster", "")
    def name_of(self, item_id):
        return (self.items.get(item_id) or {}).get("name", "")
    def stats(self):
        return {"known_items": len(self.items), "last_error": self.last_error}

BASE = os.environ.get("H23_BASE", "https://www.123-hdr.com").rstrip("/")
ID_PREFIX = "m3u_h23_"
CONTENT_TYPE = "series"
CATALOGS = [
    ("h23_movie", "123HD ภาพยนตร์", ("หนัง", "ภาพยนตร์", "movie"), "movie"),
    ("h23_serie_kr", "123HD ซีรี่ย์เกาหลี", ("เกาหลี", "korean"), "series"),
    ("h23_serie_cn", "123HD ซีรี่ย์จีน", ("จีน", "chinese"), "series"),
    ("h23_serie_us", "123HD ซีรี่ย์ฝรั่ง", ("ฝรั่ง", "ตะวันตก", "western", "us"), "series"),
    ("h23_serie_jp", "123HD ซีรี่ย์ญี่ปุ่น", ("ญี่ปุ่น", "japan"), "series"),
    ("h23_serie_th", "123HD ซีรี่ย์ไทย", ("ไทย", "thai"), "series"),
]
class H23Live(_WordPressProvider):
    BASE, ID_PREFIX, CONTENT_TYPE, CATALOGS = BASE, ID_PREFIX, CONTENT_TYPE, CATALOGS
H23 = H23Live()

"""h23_live.py — ดึงข้อมูลสดจาก 123-hdr.com"""
from __future__ import annotations

import os

from wp_live_base import WordPressProvider, env_flag, parse_path_overrides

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


H23 = H23Live()
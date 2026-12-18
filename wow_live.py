"""wow_live.py — ดึงข้อมูลสดจาก wow-drama.com"""
from __future__ import annotations

import os

from wp_live_base import WordPressProvider, env_flag, parse_path_overrides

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


WOW = WowDramaLive()
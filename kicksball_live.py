"""
KicksBall TV channels for the Nuvio addon.

Does not fetch or store any stream URL. Each channel's stream entry is an
`externalUrl` that opens the channel page (with the site's own player).
"""

from __future__ import annotations

import os
import urllib.parse
from typing import Any

ENABLED = os.environ.get("KICKSBALL_ENABLED", "1") not in ("0", "false", "False", "")
CONTENT_TYPE = "tv"
CATALOG_ID = "kicksball_tv"
# must start with addon.ID_PREFIX ("m3u_") so the manifest idPrefixes still match
ID_PREFIX = "m3u_kb_"
BASE = os.environ.get("KICKSBALL_BASE", "https://kicksball.com")
# True = open /tv/<slug>, False = open /player/<name> only
OPEN_FULL_PAGE = os.environ.get("KICKSBALL_FULL_PAGE", "1") not in ("0", "false", "False", "")

# slug (end of https://kicksball.com/tv/<slug>) -> display name
CHANNELS: dict[str, str] = {
    "cinemax-278": "CINEMAX",
    "hbo-274": "HBO",
    "hbo-family-277": "HBO Family",
    "hbo-hits-276": "HBO Hits",
    "hbo-signature-275": "HBO Signature",
    "amc-usa-386": "AMC USA",
    "axn-hd-413": "AXN HD",
    "bbc-lifestyle-527": "BBC Lifestyle",
    "food-network-397": "Food Network",
    "asian-food-network-398": "Asian Food Network",
    "asian-hits-281": "Asian Hits",
    "fashion-tv-557": "Fashion TV",
    "alure-channel-554": "Alure Channel",
    "amarintv-hd-287": "Amarin TV HD",
    "ccm-411": "CCM",
    "ch8-286": "CH8",
    "gmm25-521": "GMM25",
}


class KicksBall:
    def _meta(self, slug: str) -> dict[str, Any]:
        return {
            "id": ID_PREFIX + slug,
            "type": CONTENT_TYPE,
            "name": CHANNELS[slug],
            "posterShape": "landscape",
        }

    def catalog(self, search: str | None, genre: str | None,
                skip: int, limit: int) -> list[dict[str, Any]]:
        slugs = list(CHANNELS)
        if search:
            q = search.strip().lower()
            slugs = [s for s in slugs if q in CHANNELS[s].lower()]
        slugs.sort(key=lambda s: CHANNELS[s].lower())
        return [self._meta(s) for s in slugs[skip:skip + limit]]

    def meta(self, item_id: str) -> dict[str, Any] | None:
        slug = item_id[len(ID_PREFIX):]
        return self._meta(slug) if slug in CHANNELS else None

    def streams(self, item_id: str) -> list[dict[str, Any]]:
        slug = item_id[len(ID_PREFIX):]
        if slug not in CHANNELS:
            return []
        if OPEN_FULL_PAGE:
            page = f"{BASE}/tv/{urllib.parse.quote(slug)}"
        else:
            page = f"{BASE}/player/{urllib.parse.quote(slug.rsplit('-', 1)[0])}"
        return [{
            "name": "KicksBall",
            "title": f"เปิดเพลเยอร์เว็บ - {CHANNELS[slug]}",
            "externalUrl": page,
        }]


KICKSBALL = KicksBall()

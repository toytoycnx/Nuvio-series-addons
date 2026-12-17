#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
สร้าง Anime_VOD.m3u จาก indy-anime.net ให้เข้ากับ addon.py (รูปแบบเดียวกับ Series_VOD_CLEAN.m3u)

ใช้งาน:
  python build_indy_m3u.py                # เริ่มจาก 100 เรื่องที่อัปเดตล่าสุด
  python build_indy_m3u.py --limit 500    # เอามากขึ้น
  python build_indy_m3u.py --lang sub     # เฉพาะซับไทย (dub = พากย์ไทย)

สคริปต์ทำงานต่อจากเดิมได้ (เก็บแคชใน indy_cache.json) รันซ้ำจะดึงเฉพาะเรื่อง/ตอนที่เพิ่มหรือเปลี่ยน
ใช้แค่ไลบรารีมาตรฐาน อ่านอย่างเดียว และหน่วงเวลาระหว่างคำขอ
"""
import argparse, html, json, os, re, sys, time
import urllib.error, urllib.parse, urllib.request

BASE = "https://indy-anime.net"
HLS_TEMPLATE = "https://hls.animeindy.com:8443/vid/{id}/video.mp4/playlist.m3u8"
UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36"

RE_EP = re.compile(
    r'<li[^>]*class="mvp"[^>]*>\s*<a href="([^"]+)"[\s\S]*?<span class="ep-num">\s*([\d.]+)\s*</span>')
RE_IFRAME = re.compile(r'<iframe[^>]+id="indyiframe"[^>]+src="([^"]+)"', re.I)
RE_VID = re.compile(r'/(?:embed3?|server2)/([A-Za-z0-9_-]+)')
RE_PLAYERLINK = re.compile(r'var\s+playerlink\s*=\s*"([^"]+\.m3u8[^"]*)"')


class Client:
    def __init__(self, delay):
        self.delay = delay
        self.last = 0.0

    def get(self, url, referer=None, want_headers=False):
        wait = self.delay - (time.time() - self.last)
        if wait > 0:
            time.sleep(wait)
        headers = {"User-Agent": UA}
        if referer:
            headers["Referer"] = referer
        for attempt in range(4):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=30) as r:
                    body = r.read().decode("utf-8", "replace")
                    self.last = time.time()
                    return (body, dict(r.headers)) if want_headers else body
            except urllib.error.HTTPError as e:
                self.last = time.time()
                if e.code == 400:      # WP: page number beyond last page
                    return (None, {}) if want_headers else None
                if e.code in (403, 429):
                    raise SystemExit(f"[หยุด] เซิร์ฟเวอร์ตอบ {e.code} (อาจโดนจำกัด/Cloudflare) ลองเพิ่ม --delay แล้วรันใหม่ภายหลัง")
                if e.code == 404:
                    return (None, {}) if want_headers else None
                time.sleep(3 * (attempt + 1))
            except Exception:
                time.sleep(3 * (attempt + 1))
        return (None, {}) if want_headers else None


def load_json(path, default):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default


def save_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def lang_of(title):
    if "พากย์ไทย" in title:
        return "พากย์ไทย"
    if "ซับไทย" in title:
        return "ซับไทย"
    return ""


def group_name(title):
    base = re.split(r"\s*(?:ตอนที่|ตอน)\s*\d", title)[0]
    base = re.sub(r"\s*(?:พากย์ไทย|ซับไทย)\s*", " ", base)
    base = re.sub(r"[\",]", " ", base)
    base = re.sub(r"\s+", " ", base).strip(" -–")
    lg = lang_of(title)
    return f"{base} ({lg})" if lg else base


def list_posts(client, limit):
    posts, page = [], 1
    fields = "id,link,title,modified_gmt,jetpack_featured_media_url"
    while len(posts) < limit:
        per = min(100, limit - len(posts))
        url = (f"{BASE}/wp-json/wp/v2/posts?per_page={per}&page={page}"
               f"&orderby=modified&order=desc&_fields={fields}")
        body, _ = client.get(url, want_headers=True)
        if not body:
            break
        batch = json.loads(body)
        if not batch:
            break
        posts.extend(batch)
        if len(batch) < per:
            break
        page += 1
    return posts[:limit]


def scrape_post(client, post, cache_entry, resolve_embed, log):
    """คืน dict {title, logo, modified, episodes:{เลขตอน: vid_id หรือ m3u8}}"""
    entry = cache_entry or {}
    eps_cache = entry.get("episodes", {})
    page = client.get(post["link"])
    if not page:
        return entry or None
    found = {}
    for href, num in RE_EP.findall(page):
        try:
            n = float(num)
        except ValueError:
            continue
        if n != int(n):
            continue          # ข้ามตอนพิเศษที่เป็นเลขทศนิยม
        found[str(int(n))] = html.unescape(href)
    if not found:
        return {"title": "", "episodes": {}, "modified": post["modified_gmt"], "skip": True}

    episodes = {}
    for n, watch_url in sorted(found.items(), key=lambda kv: int(kv[0])):
        if n in eps_cache:
            episodes[n] = eps_cache[n]
            continue
        wp = client.get(watch_url, referer=post["link"])
        m = RE_IFRAME.search(wp or "")
        if not m:
            log(f"    ตอน {n}: ไม่พบตัวเล่น")
            continue
        iframe = html.unescape(m.group(1))
        vid = RE_VID.search(iframe)
        if not vid:
            log(f"    ตอน {n}: รูปแบบ iframe แปลก: {iframe}")
            continue
        url = HLS_TEMPLATE.format(id=vid.group(1))
        if resolve_embed:
            emb = client.get(iframe, referer=BASE + "/")
            pm = RE_PLAYERLINK.search(emb or "")
            if pm:
                url = pm.group(1)
        episodes[n] = url
    return {
        "title": html.unescape(post["title"]["rendered"]),
        "logo": post.get("jetpack_featured_media_url") or "",
        "modified": post["modified_gmt"],
        "episodes": episodes,
    }


def write_m3u(path, cache, lang, referer):
    entries = []
    for pid, e in cache.items():
        if e.get("skip") or not e.get("episodes"):
            continue
        lg = lang_of(e["title"])
        if lang == "sub" and lg != "ซับไทย":
            continue
        if lang == "dub" and lg != "พากย์ไทย":
            continue
        entries.append(e)
    entries.sort(key=lambda e: group_name(e["title"]).lower())
    lines = ["#EXTM3U"]
    count = 0
    for e in entries:
        grp = group_name(e["title"])
        logo = (e.get("logo") or "").replace('"', "")
        for n in sorted(e["episodes"], key=int):
            lines.append(
                f'#EXTINF:-1 tvg-logo="{logo}" tvg-season="1" tvg-episode="{int(n)}" '
                f'group-title="{grp}",{grp} ตอนที่ {int(n)}')
            if referer:
                lines.append(f"#EXTVLCOPT:http-referrer={referer}")
            lines.append(e["episodes"][n])
            count += 1
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return len(entries), count


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=100, help="จำนวนเรื่องล่าสุดที่จะตรวจ (ค่าเริ่มต้น 100)")
    ap.add_argument("--out", default="Anime_VOD.m3u")
    ap.add_argument("--cache", default="indy_cache.json")
    ap.add_argument("--delay", type=float, default=1.0, help="วินาทีระหว่างคำขอ")
    ap.add_argument("--lang", choices=["all", "sub", "dub"], default="all")
    ap.add_argument("--referer", default="https://indy.team-indy.net/",
                    help="ใส่ในไฟล์ M3U เป็น http-referrer (ใส่ว่าง '' เพื่อไม่ใส่)")
    ap.add_argument("--resolve-embed", action="store_true",
                    help="เปิดหน้า embed ทุกตอนเพื่อเอาลิงก์ m3u8 จริง (ช้ากว่าเท่าตัว)")
    args = ap.parse_args()

    client = Client(args.delay)
    cache = load_json(args.cache, {})
    log = lambda s: print(s, flush=True)

    log(f"ดึงรายการโพสต์ล่าสุด {args.limit} เรื่อง...")
    posts = list_posts(client, args.limit)
    log(f"ได้ {len(posts)} โพสต์ (แคชเดิม {len(cache)})")

    done = 0
    try:
        for i, post in enumerate(posts, 1):
            pid = str(post["id"])
            old = cache.get(pid)
            if old and old.get("modified") == post["modified_gmt"]:
                continue
            title = html.unescape(post["title"]["rendered"])
            log(f"[{i}/{len(posts)}] {title}")
            res = scrape_post(client, post, old, args.resolve_embed, log)
            if res is not None:
                cache[pid] = res
                done += 1
            if done and done % 10 == 0:
                save_json(args.cache, cache)
    except KeyboardInterrupt:
        log("\nหยุดกลางคัน กำลังบันทึกสิ่งที่ได้...")
    finally:
        save_json(args.cache, cache)

    series, eps = write_m3u(args.out, cache, args.lang, args.referer)
    log(f"\nเสร็จ: {series} เรื่อง, {eps} ตอน -> {args.out}")


if __name__ == "__main__":
    main()

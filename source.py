#!/usr/bin/env python3
"""WatchCartoonOnline (WCO) source plugin for Caelestia TV Mode 3.2 (protocol 1).

Supports:
  - Automatic mirror failover across wcostream.tv, wcoflix.tv (wcofun),
    wcoforever.net, wcoanimedub.tv, wcoanimesub.tv, and wco.tv
  - Home-style curated rows (Recent Releases, Latest Dubbed, Latest Subbed,
    Latest Cartoons, Popular & Ongoing)
  - In-tab Filters (Order, Category, Genre) and global Settings (Default language,
    Quality, Mirror) via TV_OPTIONS
  - Per-show Language option (Dubbed / Subbed) on dual-audio anime
  - Online search combining WCO live search + full catalog index + typo-tolerant fuzzy search
  - Anime backdrops, release years, Skip intro & Skip credits timestamps (AniList + AniSkip)
  - Multi-resolution FHD/HD/SD MP4 stream resolution (qualities) for mpv & downloads

Commands (Caelestia TV Mode source plugin protocol v1):
  python3 source.py rows                     -> {"rows": [{"title", "items"}, ...]}
  python3 source.py shows [<page>]           -> {"items": [...], "next": <page> | null}
  python3 source.py show <id>                -> show with seasons, episodes, and options
  python3 source.py movies [<page>]          -> {"items": [...], "next": <page> | null}
  python3 source.py movie <id>               -> one movie
  python3 source.py search <words> [<page>]  -> {"items": [...], "next": <page> | null}
  python3 source.py stream episode <id>      -> {"url", "headers", "subtitles", "qualities", "intro", "outro"}
  python3 source.py stream movie <id>        -> {"url", "headers", "subtitles", "qualities", "intro", "outro"}
"""

import base64
from concurrent.futures import ThreadPoolExecutor
import difflib
import html as html_lib
import json
import os
import re
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE_DIR = os.environ.get("TV_SOURCE_CACHE") or os.path.join(HERE, ".cache")

UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
API_UA = "caelestia-tv-mode-wco/2.4"

MIRROR_MAP = {
    "wcostream": "https://www.wcostream.tv",
    "wcoflix": "https://www.wcoflix.tv",
    "wcoforever": "https://www.wcoforever.net",
    "wcoanimedub": "https://www.wcoanimedub.tv",
    "wcoanimesub": "https://www.wcoanimesub.tv",
    "wco": "https://www.wco.tv",
}

DEFAULT_MIRRORS = [
    "https://www.wcostream.tv",
    "https://www.wcoflix.tv",
    "https://www.wcoforever.net",
    "https://www.wcoanimedub.tv",
    "https://www.wcoanimesub.tv",
    "https://www.wco.tv",
]

PAGE_SIZE = 24
SEARCH_PAGE_SIZE = 32
CATALOG_TTL = 6 * 3600         # 6 hours
GENRE_TTL = 12 * 3600          # 12 hours
META_TTL = 7 * 24 * 3600       # 7 days
ANILIST_TTL = 30 * 24 * 3600   # 30 days
ANISKIP_TTL = 30 * 24 * 3600   # 30 days
HTTP_TIMEOUT = 15


# ===================================================================== protocol helpers

def answer(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    sys.exit(0)


def fail(code, message):
    answer({"error": {"code": code, "message": message}})


# ===================================================================== config, options & cache

def load_options():
    try:
        raw = json.loads(os.environ.get("TV_OPTIONS") or "{}")
        return raw if isinstance(raw, dict) else {}
    except ValueError:
        return {}


def load_config():
    cfg = {}
    for folder in (HERE, CACHE_DIR):
        path = os.path.join(folder, "config.json")
        if os.path.isfile(path):
            try:
                with open(path, encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):
                    cfg.update(data)
            except (OSError, ValueError):
                pass
    return cfg


def cache_path(name):
    os.makedirs(CACHE_DIR, exist_ok=True)
    return os.path.join(CACHE_DIR, name)


def read_json(name):
    try:
        with open(cache_path(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json(name, obj):
    try:
        p = cache_path(name)
        tmp = f"{p}.{os.getpid()}.part"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, p)
    except OSError:
        pass


def get_mirrors(opts, cfg):
    mirrors = []
    # 1. Explicit TV_OPTIONS mirror setting (if not "auto")
    opt_m = str(opts.get("mirror") or "auto").strip().lower()
    if opt_m in MIRROR_MAP:
        mirrors.append(MIRROR_MAP[opt_m])
    # 2. Optional config.json mirror URL
    custom = cfg.get("mirror")
    if isinstance(custom, str) and custom.startswith(("http://", "https://")):
        c = custom.rstrip("/")
        if c not in mirrors:
            mirrors.append(c)
    # 3. Last working mirror (only when auto)
    if opt_m == "auto":
        last = read_json("mirror.json")
        if isinstance(last, dict) and isinstance(last.get("base"), str):
            b = last["base"].rstrip("/")
            if b and b not in mirrors:
                mirrors.append(b)
    # 4. Full failover chain
    for m in DEFAULT_MIRRORS:
        if m not in mirrors:
            mirrors.append(m)
    return mirrors


def remember_mirror(base, opts):
    if str(opts.get("mirror") or "auto").strip().lower() == "auto":
        write_json("mirror.json", {"base": base.rstrip("/"), "at": int(time.time())})


# ===================================================================== HTTP helpers

class HttpStatusError(Exception):
    def __init__(self, code, url, msg=""):
        super().__init__(f"HTTP {code} for {url}: {msg}")
        self.code = code
        self.url = url


def http_request(url, data=None, headers=None, timeout=HTTP_TIMEOUT, cfg=None):
    hdrs = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    if cfg and isinstance(cfg.get("cookie"), str) and cfg["cookie"].strip():
        hdrs["Cookie"] = cfg["cookie"].strip()
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.geturl(), raw.decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        raise HttpStatusError(e.code, url, str(e.reason)) from e


def http_get(url, headers=None, timeout=HTTP_TIMEOUT, cfg=None):
    return http_request(url, data=None, headers=headers, timeout=timeout, cfg=cfg)


def fetch_path_any_mirror(path, mirrors, opts=None, cfg=None, timeout=HTTP_TIMEOUT):
    """Fetch a path across mirrors with automatic failover. Returns (base, final_url, html)."""
    last_err = None
    saw_404 = False
    for base in mirrors:
        url = base + path
        try:
            final_url, body = http_get(url, timeout=timeout, cfg=cfg)
            if body and len(body) > 200:
                if opts is not None:
                    remember_mirror(base, opts)
                return base, final_url, body
        except HttpStatusError as e:
            last_err = e
            if e.code == 404:
                saw_404 = True
                break
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            last_err = e
            continue
    if saw_404:
        raise HttpStatusError(404, path, "Not Found")
    raise last_err or OSError("All WCO mirrors failed.")


def map_network_error(err, not_found_msg="Item not found on WCO."):
    if isinstance(err, HttpStatusError):
        if err.code == 404:
            fail("not_found", not_found_msg)
        if err.code in (401, 403):
            fail("unavailable", f"WCO refused the request (HTTP {err.code}). Try again later.")
        fail("unavailable", f"WCO returned HTTP {err.code}.")
    if isinstance(err, (socket.timeout, TimeoutError)):
        fail("timeout", "WCO took too long to respond.")
    if isinstance(err, urllib.error.URLError):
        if isinstance(err.reason, (socket.timeout, TimeoutError)):
            fail("timeout", "WCO took too long to respond.")
        fail("unavailable", f"Could not reach WCO: {err.reason}")
    fail("unavailable", f"Could not reach WCO: {err}")


# ===================================================================== text & URL normalization

def clean_html_text(s):
    if not s:
        return ""
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html_lib.unescape(s)
    s = re.sub(r"[ \t\r]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()


def normalize_cover(url):
    if not url:
        return ""
    url = html_lib.unescape(url.strip())
    m = re.search(r"catimg/(\d+\.[a-zA-Z0-9]+)", url)
    if m:
        return f"https://images.wcostream.com/catimg/{m.group(1)}"
    if url.startswith("//"):
        return "https:" + url
    if url.startswith(("http://", "https://")):
        return url
    return ""


def norm_title_key(title):
    t = html_lib.unescape(title or "").lower()
    t = re.sub(r"\benglish\s+(dubbed|subbed)\b", "", t)
    t = re.sub(r"[^a-z0-9]+", "", t)
    return t


def slug_from_anime_href(href):
    path = urllib.parse.urlparse(href).path.strip("/")
    if path.startswith("anime/"):
        slug = path[6:].strip("/")
        if slug and "/" not in slug:
            return slug
    return ""


def slug_from_video_href(href):
    path = urllib.parse.urlparse(href).path.strip("/")
    if not path or "/" in path or path.startswith("#"):
        return ""
    return path


# ===================================================================== catalog parsing

def parse_list_page(html_text):
    """Extract [(slug, title, cat_id_or_empty)] from a WCO anime/cartoon list page."""
    chunk = html_text
    i = chunk.find('class="ddmcc"')
    if i != -1:
        chunk = chunk[i:]
    j = chunk.find('id="sidebar')
    if j != -1:
        chunk = chunk[:j]

    out = []
    pat = re.compile(
        r'<li(?:\s+[^>]*?data-id="(\d+)")?[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
        re.S | re.I,
    )
    for m in pat.finditer(chunk):
        cat_id = m.group(1) or ""
        href = m.group(2)
        title = clean_html_text(m.group(3))
        slug = slug_from_anime_href(href)
        if slug and title:
            out.append((slug, title, cat_id))
    return out


def parse_homepage_cards(chunk):
    """Extract [(alt_title, cat_id)] from a homepage release section chunk."""
    out = []
    for m in re.finditer(r'<div\s+class="img"[^>]*>.*?<img[^>]+>', chunk, re.S | re.I):
        tag = m.group(0)
        src_m = re.search(r'(?:data-src|src)=["\']([^"\']+catimg/(\d+)\.[a-zA-Z0-9]+)["\']', tag, re.I)
        alt_m = re.search(r'alt=["\']([^"\']*)["\']', tag, re.I)
        if src_m:
            cat_id = src_m.group(2)
            alt = clean_html_text(alt_m.group(1)) if alt_m else ""
            if alt.lower() == "movies":
                continue
            out.append((alt, cat_id))
    return out


def parse_homepage(html_text):
    """Extract (sections_dict, popular_shows) from the WCO homepage.

    sections_dict: {"recent": [...], "dub": [...], "sub": [...], "cartoon": [...]}
      each value is [(title, cat_id)]
    popular_shows: [(slug, title, jname)]
    """
    sections = {"recent": [], "dub": [], "sub": [], "cartoon": []}
    anchors = [(m.start(), m.group(1).lower()) for m in re.finditer(r'<a\s+name="([^"]+)"', html_text, re.I)]
    name_map = {
        "recent-releases": "recent",
        "dubbed": "dub",
        "subbed": "sub",
        "cartoon": "cartoon",
    }
    if anchors:
        for idx, (pos, name) in enumerate(anchors):
            key = name_map.get(name)
            if not key:
                continue
            end = anchors[idx + 1][0] if idx + 1 < len(anchors) else pos + 40000
            sections[key] = parse_homepage_cards(html_text[pos:end])
    else:
        sections["recent"] = parse_homepage_cards(html_text)

    popular = []
    idx = html_text.find("Popular & Ongoing Series")
    if idx != -1:
        end = html_text.find("</ul>", idx)
        chunk = html_text[idx:end] if end != -1 else html_text[idx:idx + 80000]
        for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S | re.I):
            slug = slug_from_anime_href(m.group(1))
            inner = m.group(2)
            title = clean_html_text(inner)
            jm = re.search(r'data-jname="([^"]+)"', inner, re.I)
            jname = clean_html_text(jm.group(1)) if jm else ""
            if slug and title:
                popular.append((slug, title, jname))

    return sections, popular


def build_show_catalog(mirrors, opts, cfg):
    """Fetch homepage + dubbed + cartoon + subbed lists and build a sectioned v3 catalog."""
    base = None
    home_html = ""
    for m in mirrors:
        try:
            _, body = http_get(m + "/", timeout=12, cfg=cfg)
            if body and len(body) > 5000:
                base = m
                home_html = body
                remember_mirror(m, opts)
                break
        except Exception:
            continue
    if not base:
        raise OSError("Could not reach any WCO mirror.")

    paths = [
        "/dubbed-anime-list",
        "/cartoon-list",
        "/subbed-anime-list",
    ]

    def grab(p):
        try:
            _, body = http_get(base + p, timeout=15, cfg=cfg)
            return body
        except Exception:
            return ""

    with ThreadPoolExecutor(max_workers=3) as ex:
        dub_html, car_html, sub_html = list(ex.map(grab, paths))

    home_sections, popular_list = parse_homepage(home_html)
    dub_list = parse_list_page(dub_html) if dub_html else []
    car_list = parse_list_page(car_html) if car_html else []
    sub_list = parse_list_page(sub_html) if sub_html else []

    items = {}
    by_cat_id = {}
    by_title = {}

    def register(slug, title, cat_id="", genre_hint="", cat_tag="", jname=""):
        info = items.get(slug)
        if not info:
            info = {"id": slug, "title": title, "cover": "", "genres": [], "cats": []}
            items[slug] = info
        if cat_id and not info["cover"]:
            info["cover"] = f"https://images.wcostream.com/catimg/{cat_id}.jpg"
        if cat_id and cat_id not in by_cat_id:
            by_cat_id[cat_id] = slug
        if genre_hint and genre_hint not in info["genres"]:
            info["genres"].append(genre_hint)
        if cat_tag and cat_tag not in info["cats"]:
            info["cats"].append(cat_tag)
        if jname and jname.lower() != info["title"].lower() and not info.get("jname"):
            info["jname"] = jname
        tk = norm_title_key(title)
        if tk and tk not in by_title:
            by_title[tk] = slug

    for slug, title, cid in dub_list:
        register(slug, title, cid, "Anime", "dub")
    for slug, title, cid in car_list:
        register(slug, title, cid, "Cartoon", "cartoon")
    for slug, title, cid in sub_list:
        register(slug, title, cid, "Anime", "sub")
    for slug, title, jname in popular_list:
        register(slug, title, "", "", "popular", jname)

    def resolve_home_cards(cards, mark_recent=False):
        out = []
        seen = set()
        for alt, cid in cards:
            slug = by_cat_id.get(cid) or by_title.get(norm_title_key(alt))
            if slug and slug in items and slug not in seen:
                if cid and not items[slug]["cover"]:
                    items[slug]["cover"] = f"https://images.wcostream.com/catimg/{cid}.jpg"
                if mark_recent and "recent" not in items[slug]["cats"]:
                    items[slug]["cats"].append("recent")
                seen.add(slug)
                out.append(slug)
        return out

    recent_slugs = resolve_home_cards(home_sections["recent"], mark_recent=True)
    recent_dub_slugs = resolve_home_cards(home_sections["dub"], mark_recent=True)
    recent_sub_slugs = resolve_home_cards(home_sections["sub"], mark_recent=True)
    recent_car_slugs = resolve_home_cards(home_sections["cartoon"], mark_recent=True)

    def dedup_list(seq):
        out = []
        seen = set()
        for s in seq:
            if s in items and s not in seen:
                seen.add(s)
                out.append(s)
        return out

    pop_slugs = dedup_list([s for s, _, _ in popular_list])
    dub_slugs = dedup_list([s for s, _, _ in dub_list])
    car_slugs = dedup_list([s for s, _, _ in car_list])
    sub_slugs = dedup_list([s for s, _, _ in sub_list])

    all_recent = dedup_list(recent_slugs + recent_dub_slugs + recent_sub_slugs + recent_car_slugs)

    def featured_for(cat_slugs, extra_recent):
        cat_set = set(cat_slugs)
        return dedup_list(
            extra_recent
            + [s for s in all_recent if s in cat_set]
            + [s for s in pop_slugs if s in cat_set]
            + cat_slugs
        )

    all_slugs = dedup_list(all_recent + pop_slugs + dub_slugs + car_slugs + sub_slugs)
    if not all_slugs:
        raise OSError("WCO returned an empty show list.")

    dub_featured = featured_for(dub_slugs, recent_dub_slugs)
    sub_featured = featured_for(sub_slugs, recent_sub_slugs)
    car_featured = featured_for(car_slugs, recent_car_slugs)

    return {
        "v": 3,
        "at": int(time.time()),
        "items": items,
        "lists": {
            "all": all_slugs,
            "popular": dedup_list(all_recent + pop_slugs),
            "dub": dub_featured,
            "sub": sub_featured,
            "cartoon": car_featured,
        },
        "rows": {
            "recent": all_recent[:20],
            "dub": dub_featured[:20],
            "sub": sub_featured[:20],
            "cartoon": car_featured[:20],
            "popular": pop_slugs[:24],
        },
    }


def get_show_catalog(mirrors, opts, cfg):
    cached = read_json("catalog_shows.json")
    now = int(time.time())
    if (
        isinstance(cached, dict)
        and cached.get("v") == 3
        and cached.get("items")
        and now - int(cached.get("at") or 0) < CATALOG_TTL
    ):
        return cached
    try:
        fresh = build_show_catalog(mirrors, opts, cfg)
        write_json("catalog_shows.json", fresh)
        return fresh
    except Exception as e:
        if isinstance(cached, dict) and cached.get("v") == 3 and cached.get("items"):
            return cached
        map_network_error(e)


def get_genre_slugs(genre_id, mirrors, opts, cfg):
    """Fetch and cache the set of show slugs belonging to a WCO genre page ID."""
    gid = str(genre_id or "").strip()
    if not gid or not gid.isdigit():
        return None
    cache = read_json("genres.json")
    if not isinstance(cache, dict):
        cache = {}
    now = int(time.time())
    hit = cache.get(gid)
    if isinstance(hit, dict) and hit.get("slugs") is not None and now - int(hit.get("at") or 0) < GENRE_TTL:
        return set(hit["slugs"])

    try:
        _, _, body = fetch_path_any_mirror(f"/search-by-genre/page/{gid}", mirrors, opts=opts, cfg=cfg)
    except Exception as e:
        if isinstance(hit, dict) and hit.get("slugs") is not None:
            return set(hit["slugs"])
        map_network_error(e)

    i = body.find('<div class="ddmcc">')
    chunk = body[i:] if i != -1 else body
    j = chunk.find("Popular & Ongoing Series")
    if j != -1:
        chunk = chunk[:j]

    slugs = []
    seen = set()
    for m in re.finditer(r'<li>\s*<a[^>]+href="([^"]*/anime/[^"]+)"', chunk, re.I):
        slug = slug_from_anime_href(m.group(1))
        if slug and slug not in seen:
            seen.add(slug)
            slugs.append(slug)

    cache[gid] = {"at": now, "slugs": slugs}
    write_json("genres.json", cache)
    return set(slugs)


def build_movie_catalog(mirrors, opts, cfg):
    _, _, html_text = fetch_path_any_mirror("/movie-list", mirrors, opts=opts, cfg=cfg)
    chunk = html_text
    i = chunk.find('class="ddmcc"')
    if i != -1:
        chunk = chunk[i:]
    j = chunk.find('id="sidebar')
    if j != -1:
        chunk = chunk[:j]
    items = []
    seen = set()
    for m in re.finditer(r'<li>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', chunk, re.S | re.I):
        slug = slug_from_video_href(m.group(1))
        title = clean_html_text(m.group(2))
        if not slug or not title or slug in seen:
            continue
        seen.add(slug)
        year = 0
        ym = re.search(r"\((\d{4})\)", title)
        if ym:
            year = int(ym.group(1))
        items.append({"id": slug, "title": title, "year": year, "genres": ["Movie"]})
    return {"at": int(time.time()), "items": items}


def get_movie_catalog(mirrors, opts, cfg):
    cached = read_json("catalog_movies.json")
    now = int(time.time())
    if isinstance(cached, dict) and cached.get("items") and now - int(cached.get("at") or 0) < CATALOG_TTL:
        return cached["items"]
    try:
        fresh = build_movie_catalog(mirrors, opts, cfg)
        write_json("catalog_movies.json", fresh)
        return fresh["items"]
    except Exception as e:
        if isinstance(cached, dict) and cached.get("items"):
            return cached["items"]
        map_network_error(e)


# ===================================================================== AniList & AniSkip (best-effort)

def titles_match(query_title, media_obj):
    """Verify AniList result actually matches the requested show title."""
    q = norm_title_key(query_title)
    if not q or len(q) < 2:
        return False
    t = media_obj.get("title") or {}
    cands = [t.get("english"), t.get("romaji"), t.get("native")] + list(media_obj.get("synonyms") or [])
    for c in cands:
        ck = norm_title_key(c or "")
        if not ck:
            continue
        if ck == q:
            return True
        # Allow minor suffix differences (e.g. "Jujutsu Kaisen" vs "Jujutsu Kaisen Season 1")
        if len(q) >= 5 and (ck.startswith(q) or q.startswith(ck)):
            diff = abs(len(ck) - len(q))
            if diff <= max(8, int(min(len(ck), len(q)) * 0.45)):
                return True
    return False


def anilist_lookup(title, season_num=1):
    """Best-effort AniList lookup for banner backdrop, release year, and MAL id (cached)."""
    key = f"{norm_title_key(title)}::s{season_num}"
    if not key or key.startswith("::"):
        return {}
    cache = read_json("anilist.json")
    if not isinstance(cache, dict):
        cache = {}
    now = int(time.time())
    hit = cache.get(key)
    if isinstance(hit, dict) and now - int(hit.get("at") or 0) < ANILIST_TTL:
        return hit

    search_q = f"{title} Season {season_num}" if season_num > 1 else title
    payload = json.dumps({
        "query": (
            "query($s:String){Media(search:$s,type:ANIME){"
            "idMal seasonYear bannerImage title{english romaji native} synonyms}}"
        ),
        "variables": {"s": search_q},
    }).encode("utf-8")

    result = {"at": now, "mal_id": 0, "year": 0, "backdrop": ""}
    try:
        req = urllib.request.Request(
            "https://graphql.anilist.co",
            data=payload,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": API_UA,
            },
        )
        with urllib.request.urlopen(req, timeout=3.0) as r:
            body = json.loads(r.read().decode("utf-8"))
        media = (body.get("data") or {}).get("Media")
        if isinstance(media, dict) and (
            titles_match(search_q, media) or (season_num == 1 and titles_match(title, media))
        ):
            result["mal_id"] = int(media.get("idMal") or 0)
            result["year"] = int(media.get("seasonYear") or 0)
            banner = media.get("bannerImage") or ""
            if isinstance(banner, str) and banner.startswith(("http://", "https://")):
                result["backdrop"] = banner
    except Exception:
        return {}

    # Bound cache size
    if len(cache) > 1500:
        for k in sorted(cache, key=lambda x: int((cache.get(x) or {}).get("at") or 0))[:300]:
            cache.pop(k, None)
    cache[key] = result
    write_json("anilist.json", cache)
    return result


def aniskip_lookup(mal_id, ep_num, video_dur):
    """Best-effort AniSkip opening & ending lookup matched against WCO's real video duration.

    Only returns timestamps when AniSkip has a submission matching this cut's duration
    (within 15s), so re-edited/shortened English dubs (e.g. 22 min vs 24 min Japanese cut)
    never receive bogus timestamps that skip show footage or poison TV Mode's learned skips.
    """
    if mal_id <= 0 or ep_num <= 0 or video_dur < 60:
        return None, None

    req_len = int(round(video_dur))
    dur_bucket = int(round(video_dur / 5.0) * 5)

    cache = read_json("aniskip.json")
    if not isinstance(cache, dict):
        cache = {}
    key = f"v4:{mal_id}:{ep_num}:{dur_bucket}"
    now = int(time.time())
    hit = cache.get(key)
    if isinstance(hit, dict) and now - int(hit.get("at") or 0) < ANISKIP_TTL:
        return hit.get("intro"), hit.get("outro")

    intro = None
    outro = None
    try:
        url = f"https://api.aniskip.com/v2/skip-times/{mal_id}/{ep_num}?types=op&types=ed&episodeLength={req_len}"
        req = urllib.request.Request(url, headers={"User-Agent": API_UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=3.0) as r:
            data = json.loads(r.read().decode("utf-8"))
        if data.get("found") and isinstance(data.get("results"), list):
            for res in data["results"]:
                stype = res.get("skipType")
                iv = res.get("interval") or {}
                st = int(round(float(iv.get("startTime") or 0)))
                en = int(round(float(iv.get("endTime") or 0)))
                ln = int(round(float(res.get("episodeLength") or 0)))
                # Reject submissions from a different broadcast cut (>15s duration difference)
                if ln > 0 and abs(video_dur - ln) > 15:
                    continue
                if st >= video_dur or en > video_dur + 10:
                    continue
                if en > st >= 0:
                    if stype == "op" and intro is None:
                        intro = {"start": st, "end": en}
                    elif stype == "ed" and outro is None:
                        outro = {"start": st, "end": en, **({"length": ln} if ln >= en else {})}
    except urllib.error.HTTPError as e:
        if e.code != 404:
            return None, None
    except Exception:
        return None, None

    if len(cache) > 4000:
        for k in sorted(cache, key=lambda x: int((cache.get(x) or {}).get("at") or 0))[:800]:
            cache.pop(k, None)
    cache[key] = {"at": now, "intro": intro, "outro": outro}
    write_json("aniskip.json", cache)
    return intro, outro


def save_episode_map(slug, title, is_anime, seasons):
    ep_map = read_json("ep_map.json")
    if not isinstance(ep_map, dict):
        ep_map = {}
    now = int(time.time())
    for s in seasons:
        snum = int(s.get("number") or 1)
        for e in s.get("episodes") or []:
            ep_map[e["id"]] = {
                "show": slug,
                "title": title,
                "season": snum,
                "episode": int(e.get("number") or 1),
                "anime": bool(is_anime),
                "at": now,
            }
    if len(ep_map) > 5000:
        for k in sorted(ep_map, key=lambda x: int((ep_map.get(x) or {}).get("at") or 0))[:1000]:
            ep_map.pop(k, None)
    write_json("ep_map.json", ep_map)


# ===================================================================== show page parsing

def parse_show_meta(html_text, fallback_title=""):
    """Parse title, cover, description, genres from a /anime/<slug> page (works on all mirrors)."""
    title = ""
    m = re.search(r'<span\s+class="film-name\s+dynamic-name"[^>]*>(.*?)</span>', html_text, re.S | re.I)
    if m:
        title = clean_html_text(m.group(1))
    if not title:
        m = re.search(r'<h2[^>]+title="([^"]+)"', html_text, re.I)
        if m:
            title = clean_html_text(m.group(1))
    if not title:
        title = fallback_title

    cover = ""
    for pat in (
        r'<div\s+id="(?:cat-img-desc|sidebar_cat)"[^>]*>.*?<img[^>]+src=["\']([^"\']+)["\']',
        r'property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'((?:https?:)?//[^"\'\s<>]*catimg/\d+\.[a-zA-Z0-9]+)',
    ):
        cm = re.search(pat, html_text, re.S | re.I)
        if cm:
            cover = normalize_cover(cm.group(1))
            if cover:
                break

    desc = ""
    dm = re.search(r'<div\s+class="iltext"[^>]*>(.*?)</div>', html_text, re.S | re.I)
    if not dm:
        sc = re.search(
            r'<div\s+id="sidebar_cat"[^>]*>(.*?)(?:<div\s+id="cat-genre"|<b>\s*Genres|<div\s+class="video-title)',
            html_text,
            re.S | re.I,
        )
        if sc:
            ps = re.findall(r"<p[^>]*>(.*?)</p>", sc.group(1), re.S | re.I)
            if ps:
                desc = " ".join(clean_html_text(p) for p in ps if clean_html_text(p))
    else:
        desc = clean_html_text(dm.group(1))
    if desc:
        desc = re.sub(r"^Plot\s+Summary\s*:\s*", "", desc, flags=re.I).strip()

    genres = []
    for gm in re.finditer(r'href="[^"]*/search-by-genre/[^"]+"[^>]*>(.*?)</a>', html_text, re.S | re.I):
        g = clean_html_text(gm.group(1))
        if g and g not in genres:
            genres.append(g)
        if len(genres) >= 3:
            break

    return {
        "title": title,
        "cover": cover,
        "description": desc[:1500],
        "genres": genres,
    }


def clean_episode_title(raw_title, ep_num):
    """Turn WCO episode labels into clean, readable TV Mode titles."""
    t = clean_html_text(raw_title)
    t = re.sub(r"\s*[-–—]?\s*\bEnglish\s+(?:Dubbed|Subbed)\b\s*$", "", t, flags=re.I).strip()
    t2 = re.sub(r"^(?:Season\s+\d+\s*[-–—:]?\s*)", "", t, flags=re.I).strip()
    m = re.match(
        r"^(?:Episode|Ep\.?)\s*\d+(?:\.\d+)?(?:\s*[-–—]\s*\d+)?(?:\s*[-–—:]\s*|\s+)(.+)$",
        t2,
        flags=re.I,
    )
    if m and m.group(1).strip():
        return m.group(1).strip()
    if re.fullmatch(r"(?:Episode|Ep\.?)\s*\d+(?:\.\d+)?(?:\s*[-–—]\s*\d+)?", t2, flags=re.I):
        return f"Episode {ep_num}"
    return t2 or f"Episode {ep_num}"


def extract_ep_number(raw_title, fallback):
    m = re.search(r"\b(?:Episode|Ep\.?)\s*(\d+)\b", raw_title, re.I)
    if m:
        n = int(m.group(1))
        if n > 0:
            return n
    return fallback


def classify_lang(data_lang, raw_title):
    dl = (data_lang or "").strip().lower()
    if dl:
        if "sub" in dl and "dub" not in dl:
            return "sub"
        if "dub" in dl or "multi" in dl:
            return "dub"
        return "default"
    tl = (raw_title or "").lower()
    if "english subbed" in tl:
        return "sub"
    if "english dubbed" in tl:
        return "dub"
    return "default"


def parse_season_key(skey):
    """Return (is_special, base_number, part) from WCO data-season like 's1-0', 's-1-0', 's0-0'."""
    m = re.fullmatch(r"s(-?\d+)(?:-(\d+))?", (skey or "").strip().lower())
    if not m:
        return False, 1, 0
    s_num = int(m.group(1))
    part = int(m.group(2) or 0)
    if s_num <= 0:
        return True, abs(s_num), part
    return False, s_num, part


def parse_show_seasons(html_text, preferred_lang="dub"):
    """Parse seasons, episodes, per-title options, and whether show is anime.

    Returns (seasons, options, is_anime).
    When a show has both dub and sub episodes, returns ONLY the chosen language's
    clean seasons (Season 1..N) plus a per-title Language option button.
    """
    season_labels = {}
    sel = re.search(r'<select[^>]*master-sub-dropdown[^>]*>(.*?)</select>', html_text, re.S | re.I)
    if sel:
        for om in re.finditer(r'<option[^>]*value="([^"]*)"[^>]*>(.*?)</option>', sel.group(1), re.S | re.I):
            val = om.group(1).strip()
            lbl = clean_html_text(om.group(2)).rstrip(":").strip()
            if val and val != "all" and lbl:
                season_labels[val] = lbl

    raw_eps = []
    ep_pat = re.compile(
        r'<a\s+([^>]*class="[^"]*dark-episode-item[^"]*"[^>]*)>\s*<span>(.*?)</span>',
        re.S | re.I,
    )
    for m in ep_pat.finditer(html_text):
        attrs = m.group(1)
        label = clean_html_text(m.group(2))
        hm = re.search(r'href="([^"]+)"', attrs, re.I)
        if not hm:
            continue
        ep_slug = slug_from_video_href(hm.group(1))
        if not ep_slug:
            continue
        sm = re.search(r'data-season="([^"]*)"', attrs, re.I)
        lm = re.search(r'data-lang="([^"]*)"', attrs, re.I)
        skey = sm.group(1).strip() if sm else "s1-0"
        dlang = lm.group(1).strip() if lm else ""
        raw_eps.append((ep_slug, skey, classify_lang(dlang, label), label))

    if not raw_eps:
        for m in re.finditer(
            r'<div\s+class="cat-eps"[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
            html_text,
            re.S | re.I,
        ):
            ep_slug = slug_from_video_href(m.group(1))
            label = clean_html_text(m.group(2))
            if ep_slug:
                sm = re.search(r"\bSeason\s+(\d+)\b", label, re.I)
                skey = f"s{sm.group(1)}-0" if sm else "s1-0"
                raw_eps.append((ep_slug, skey, classify_lang("", label), label))

    if not raw_eps:
        return [], [], False

    langs_present = {lang for _, _, lang, _ in raw_eps}
    is_anime = ("dub" in langs_present) or ("sub" in langs_present)
    has_both = ("dub" in langs_present) and ("sub" in langs_present)

    options = []
    chosen_lang = "sub" if str(preferred_lang).lower() == "sub" else "dub"
    if has_both:
        options.append({
            "id": "language",
            "label": "Language",
            "choices": [
                {"id": "dub", "label": "Dubbed"},
                {"id": "sub", "label": "Subbed"},
            ],
            "default": chosen_lang,
        })
        filtered = [e for e in raw_eps if e[2] == chosen_lang]
        if filtered:
            raw_eps = filtered

    groups = {}
    for ep_slug, skey, _, label in raw_eps:
        groups.setdefault(skey, []).append((ep_slug, label))

    max_reg = 0
    for skey in groups:
        is_sp, base_n, _ = parse_season_key(skey)
        if not is_sp:
            max_reg = max(max_reg, base_n)

    def sort_key(item):
        skey, _ = item
        is_sp, base_n, part = parse_season_key(skey)
        return (1 if is_sp else 0, base_n, part, skey)

    seasons = []
    used_season_nums = set()
    seen_ep_ids = set()

    for skey, ep_list in sorted(groups.items(), key=sort_key):
        is_sp, base_n, _ = parse_season_key(skey)
        base_label = season_labels.get(skey)
        if not base_label:
            base_label = "Specials" if is_sp else f"Season {base_n}"
        elif base_label.lower() == "special":
            base_label = "Specials"

        cand = ((max_reg + 1) if max_reg > 0 else 0) if is_sp else base_n
        while cand in used_season_nums:
            cand += 1
        used_season_nums.add(cand)

        episodes = []
        for idx, (ep_slug, raw_label) in enumerate(reversed(ep_list), start=1):
            if ep_slug in seen_ep_ids:
                continue
            seen_ep_ids.add(ep_slug)
            ep_num = extract_ep_number(raw_label, idx)
            if episodes and ep_num <= episodes[-1]["number"] and idx > 1:
                ep_num = episodes[-1]["number"] + 1
            episodes.append({
                "id": ep_slug,
                "number": ep_num,
                "title": clean_episode_title(raw_label, ep_num),
            })

        if episodes:
            seasons.append({
                "number": cand,
                "name": base_label,
                "episodes": episodes,
            })

    return seasons, options, is_anime


# ===================================================================== metadata enrichment

def enrich_page_items(items, mirrors, cfg, include_kind=False, max_fetch=None):
    """Fill in cover, description, genres (and cached backdrop/year) for a page of items."""
    meta_cache = read_json("meta_shows.json")
    if not isinstance(meta_cache, dict):
        meta_cache = {}
    now = int(time.time())

    need_no_cover = []
    need_with_cover = []
    seen_need = set()
    for it in items:
        slug = it["id"]
        if slug in seen_need:
            continue
        m = meta_cache.get(slug)
        if isinstance(m, dict) and now - int(m.get("at") or 0) < META_TTL and m.get("cover"):
            continue
        seen_need.add(slug)
        if it.get("cover"):
            need_with_cover.append(it)
        else:
            need_no_cover.append(it)

    need = need_no_cover + need_with_cover
    if max_fetch is not None and len(need) > max_fetch:
        need = need[:max_fetch]

    if need:
        base = mirrors[0]

        def fetch_one(it):
            slug = it["id"]
            try:
                _, body = http_get(f"{base}/anime/{slug}", timeout=10, cfg=cfg)
                meta = parse_show_meta(body, fallback_title=it["title"])
                prev = meta_cache.get(slug) if isinstance(meta_cache.get(slug), dict) else {}
                if prev.get("backdrop"):
                    meta["backdrop"] = prev["backdrop"]
                if prev.get("year"):
                    meta["year"] = prev["year"]
                meta["at"] = now
                return slug, meta
            except Exception:
                return slug, None

        with ThreadPoolExecutor(max_workers=8) as ex:
            for slug, meta in ex.map(fetch_one, need):
                if meta:
                    meta_cache[slug] = meta
        write_json("meta_shows.json", meta_cache)

    enriched = []
    for it in items:
        m = meta_cache.get(it["id"]) or {}
        entry = {
            "id": it["id"],
            "title": m.get("title") or it["title"],
            "description": m.get("description") or "",
            "cover": m.get("cover") or it.get("cover") or "",
            "genres": (m.get("genres") or it.get("genres") or [])[:3],
        }
        if m.get("backdrop"):
            entry["backdrop"] = m["backdrop"]
        if m.get("year"):
            entry["year"] = int(m["year"])
        if include_kind:
            entry["kind"] = "show"
        enriched.append(entry)
    return enriched


# ===================================================================== live search

def wco_live_search(query, mirrors, cfg):
    """Query WCO's server-side /search endpoint for series (catches Japanese/romaji titles too)."""
    form = urllib.parse.urlencode({"catara": query[:40], "konuara": "series"}).encode("utf-8")
    for base in mirrors[:3]:
        try:
            _, body = http_request(
                base + "/search",
                data=form,
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": base + "/",
                },
                timeout=10,
                cfg=cfg,
            )
            results = []
            seen = set()
            for m in re.finditer(r'<div\s+class="cerceve"[^>]*>.*?</div>\s*</div>', body, re.S | re.I):
                card = m.group(0)
                am = re.search(r'<a[^>]+href="([^"]*/anime/[^"]+)"[^>]*>(.*?)</a>', card, re.S | re.I)
                if not am:
                    continue
                slug = slug_from_anime_href(am.group(1))
                title = clean_html_text(am.group(2))
                if not slug or not title or slug in seen:
                    continue
                seen.add(slug)
                im = re.search(r'<img[^>]+src="([^"]+)"', card, re.I)
                cover = normalize_cover(im.group(1)) if im else ""
                results.append({"id": slug, "title": title, "cover": cover, "genres": []})
            return results
        except Exception:
            continue
    return []


# ===================================================================== stream extraction

def extract_embed_url(page_html):
    """Extract the embed.wcostream.com/inc/embed/... iframe URL from an episode/movie page."""
    m = re.search(r'<iframe[^>]+src=["\']([^"\']*inc/embed/[^"\']+)["\']', page_html, re.I)
    if m:
        return html_lib.unescape(m.group(1))

    for sm in re.finditer(
        r'var\s+\w+\s*=\s*""\s*;\s*var\s+\w+\s*=\s*\[(.*?)\];(.*?)</script>',
        page_html,
        re.S | re.I,
    ):
        arr = re.findall(r'"([^"]+)"', sm.group(1))
        tail = sm.group(2)
        off_m = re.search(r"-\s*(\d+)\)", tail)
        if not arr or not off_m:
            continue
        offset = int(off_m.group(1))
        try:
            chars = []
            for item in arr:
                raw = base64.b64decode(item).decode("latin1")
                digits = re.sub(r"\D", "", raw)
                if digits:
                    chars.append(chr(int(digits) - offset))
            decoded = "".join(chars)
            im = re.search(r'src=["\']([^"\']*inc/embed/[^"\']+)["\']', decoded, re.I)
            if im:
                return html_lib.unescape(im.group(1))
        except Exception:
            continue

    return ""


def is_premium_gated(page_html):
    low = page_html.lower()
    return (
        "wco premium" in low
        and ("only available for premium" in low or "register for premium" in low or "premium users" in low)
    )


def parse_mvhd_duration(data):
    """Extract duration in seconds from an MP4 mvhd atom inside raw header/tail bytes."""
    idx = 0
    while True:
        pos = data.find(b"mvhd", idx)
        if pos < 4:
            return 0.0
        size = struct.unpack(">I", data[pos - 4:pos])[0]
        if 100 <= size <= 200 and pos + 24 <= len(data):
            ver = data[pos + 4]
            if ver == 0:
                timescale, dur = struct.unpack(">II", data[pos + 16:pos + 24])
            elif ver == 1 and pos + 36 <= len(data):
                timescale, dur = struct.unpack(">IQ", data[pos + 24:pos + 36])
            else:
                idx = pos + 4
                continue
            if timescale > 0 and dur > 0:
                sec = dur / timescale
                if 10.0 <= sec <= 36000.0:
                    return sec
        idx = pos + 4


def probe_video_url(url, headers):
    """Verify candidate stream is a real video and read its MP4 duration in one Range request.

    Returns (ok: bool, duration_sec: float).
    """
    hdrs = dict(headers)
    hdrs["Range"] = "bytes=0-65535"
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            final = r.geturl()
            ct = (r.headers.get("Content-Type") or "").lower()
            if "error.mp4" in final.lower():
                return False, 0.0
            if r.status not in (200, 206) or not ("video/" in ct or "octet-stream" in ct or "mpegurl" in ct):
                return False, 0.0
            chunk = r.read(65536)
            dur = parse_mvhd_duration(chunk)
            if not dur:
                cr = r.headers.get("Content-Range") or ""
                total = int(cr.split("/")[-1]) if "/" in cr and cr.split("/")[-1].isdigit() else 0
                if total > 65536:
                    try:
                        th = dict(headers)
                        th["Range"] = f"bytes={max(0, total - 131072)}-{total - 1}"
                        with urllib.request.urlopen(urllib.request.Request(final, headers=th), timeout=8) as r2:
                            dur = parse_mvhd_duration(r2.read(131072))
                    except Exception:
                        pass
            return True, dur
    except Exception:
        return False, 0.0


def infer_episode_info(slug):
    """Look up (title, season, ep_num, is_anime) from cached ep_map, or infer from episode slug."""
    ep_map = read_json("ep_map.json")
    if isinstance(ep_map, dict) and isinstance(ep_map.get(slug), dict):
        info = ep_map[slug]
        return info.get("title") or "", int(info.get("season") or 1), int(info.get("episode") or 0), bool(info.get("anime"))

    # Fallback inference from slug like 'jujutsu-kaisen-season-2-episode-5-english-dubbed'
    is_anime = bool(re.search(r"english-(?:dubbed|subbed)", slug, re.I))
    m = re.match(r"^(.*?)(?:-season-(\d+))?-episode-(\d+)\b", slug, re.I)
    if m and is_anime:
        title = m.group(1).replace("-", " ").strip().title()
        snum = int(m.group(2) or 1)
        ep_num = int(m.group(3) or 0)
        return title, snum, ep_num, True
    return "", 1, 0, False


def resolve_stream(slug, kind, mirrors, opts, cfg):
    """Resolve a WCO episode or movie slug to a direct playable MP4 stream + headers + subtitles + intro."""
    slug = slug.strip("/")
    if not slug:
        fail("not_found", "No video id was given.")

    # Resolve MAL id via AniList in parallel with WCO scraping (cached); AniSkip itself
    # runs once we know the real MP4 duration so localized dub cuts never get wrong times.
    al_future = None
    executor = None
    ep_num = 0
    if kind == "episode":
        show_title, season_num, ep_num, is_anime = infer_episode_info(slug)
        if is_anime and show_title and ep_num > 0:
            executor = ThreadPoolExecutor(max_workers=1)
            al_future = executor.submit(anilist_lookup, show_title, season_num)

    embed_url = ""
    page_base = ""
    premium_blocked = False
    last_err = None

    for base in mirrors:
        url = f"{base}/{slug}"
        try:
            _, page_html = http_get(url, timeout=15, cfg=cfg)
        except HttpStatusError as e:
            last_err = e
            if e.code == 404:
                if executor:
                    executor.shutdown(wait=False)
                fail("not_found", "This video is no longer on WCO.")
            continue
        except (urllib.error.URLError, socket.timeout, TimeoutError, OSError) as e:
            last_err = e
            continue

        embed_url = extract_embed_url(page_html)
        if embed_url:
            page_base = base
            remember_mirror(base, opts)
            break
        if is_premium_gated(page_html):
            premium_blocked = True
            break

    if not embed_url:
        if executor:
            executor.shutdown(wait=False)
        if premium_blocked:
            fail("auth", "This video requires a WCO Premium account.")
        if last_err:
            map_network_error(last_err, "This video is no longer on WCO.")
        fail("unavailable", "Could not find a video player on this WCO page.")

    if embed_url.startswith("//"):
        embed_url = "https:" + embed_url
    elif embed_url.startswith("/"):
        embed_url = page_base + embed_url

    vjs_url = embed_url.replace("/inc/embed/index.php", "/inc/embed/video-js.php")

    try:
        _, vjs_html = http_get(vjs_url, headers={"Referer": page_base + "/"}, timeout=15, cfg=cfg)
    except Exception as e:
        if executor:
            executor.shutdown(wait=False)
        map_network_error(e, "The WCO video embed could not be loaded.")

    gvl_m = re.search(r'getJSON\(\s*["\']([^"\']*getvidlink\.php[^"\']+)["\']', vjs_html, re.I)
    if not gvl_m:
        if executor:
            executor.shutdown(wait=False)
        fail("unavailable", "WCO changed its player format (getvidlink not found).")

    gvl_url = urllib.parse.urljoin(vjs_url, html_lib.unescape(gvl_m.group(1)))

    try:
        _, gvl_body = http_get(
            gvl_url,
            headers={
                "Referer": vjs_url,
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json, text/javascript, */*; q=0.01",
            },
            timeout=15,
            cfg=cfg,
        )
        data = json.loads(gvl_body)
    except Exception as e:
        if executor:
            executor.shutdown(wait=False)
        map_network_error(e, "WCO did not return a video stream link.")

    servers = []
    for k in ("server", "cdn"):
        s = (data.get(k) or "").strip().rstrip("/")
        if s and s.startswith(("http://", "https://")) and s not in servers:
            servers.append(s)

    if not servers:
        if executor:
            executor.shutdown(wait=False)
        fail("unavailable", "WCO did not return a video server.")

    # Map every resolution WCO provides (highest to lowest) and verify each in parallel
    # so we only report resolutions the server actually has for this video.
    tier_defs = [
        ("uhd", "4K"),
        ("4k", "4K"),
        ("fhd", "1080p"),
        ("hd", "720p"),
        ("enc", "576p"),
    ]
    present_tiers = []
    seen_labels = set()
    for qk, label in tier_defs:
        tok = (data.get(qk) or "").strip()
        if tok and label not in seen_labels:
            seen_labels.add(label)
            present_tiers.append((qk, label, tok))

    if not present_tiers:
        if executor:
            executor.shutdown(wait=False)
        fail("unavailable", "WCO returned no playable video streams.")

    stream_headers = {
        "User-Agent": UA,
        "Referer": vjs_url,
    }

    def verify_tier(item):
        qk, label, tok = item
        for srv in servers:
            cand = f"{srv}/getvid?evid={tok}"
            ok, dur = probe_video_url(cand, stream_headers)
            if ok:
                return qk, label, cand, dur
        return qk, label, "", 0.0

    verified = {}
    durations = {}
    qualities = []
    with ThreadPoolExecutor(max_workers=min(4, len(present_tiers))) as qex:
        for qk, label, working_url, dur in qex.map(verify_tier, present_tiers):
            if working_url:
                verified[qk] = working_url
                if dur > 0:
                    durations[qk] = dur
                qualities.append({"label": label, "url": working_url})

    pref = str(opts.get("quality") or cfg.get("quality") or "fhd").strip().lower()
    if pref == "sd":
        qual_order = ["enc", "hd", "fhd", "uhd", "4k"]
    elif pref == "hd":
        qual_order = ["hd", "fhd", "uhd", "4k", "enc"]
    else:
        qual_order = ["uhd", "4k", "fhd", "hd", "enc"]

    chosen = ""
    chosen_dur = 0.0
    for qk in qual_order:
        if qk in verified:
            chosen = verified[qk]
            chosen_dur = durations.get(qk, 0.0)
            break
    if not chosen_dur and durations:
        chosen_dur = next(iter(durations.values()))

    if not chosen:
        # Transient probe failure fallback: use preferred unprobed candidate and list unprobed tiers
        for qk in qual_order:
            tok = (data.get(qk) or "").strip()
            if tok:
                chosen = f"{servers[0]}/getvid?evid={tok}"
                break
        if not qualities:
            qualities = [
                {"label": label, "url": f"{servers[0]}/getvid?evid={tok}"}
                for _, label, tok in present_tiers
            ]

    subtitles = []
    sub_tok = (data.get("sub") or "").strip()
    if sub_tok:
        subtitles.append({
            "url": f"{servers[0]}/getvid?evid={sub_tok}",
            "lang": "en",
        })

    intro = None
    outro = None
    if al_future is not None:
        try:
            al = al_future.result(timeout=1.5) or {}
            mal_id = int(al.get("mal_id") or 0)
            if mal_id > 0 and chosen_dur >= 60:
                intro, outro = aniskip_lookup(mal_id, ep_num, chosen_dur)
        except Exception:
            intro, outro = None, None
        executor.shutdown(wait=False)

    res = {
        "url": chosen,
        "headers": stream_headers,
        "subtitles": subtitles,
        "qualities": qualities,
    }
    if intro:
        res["intro"] = intro
    if outro:
        res["outro"] = outro
    answer(res)


# ===================================================================== commands

def filtered_show_slugs(cat, mirrors, opts, cfg):
    """Apply active Category and Genre filters to the show catalog."""
    section = str(opts.get("catalog") or opts.get("section") or "all").strip().lower()
    slug_list = cat.get("lists", {}).get(section) or cat.get("lists", {}).get("all") or []

    genre_id = str(opts.get("genre") or "any").strip().lower()
    if genre_id and genre_id != "any":
        gslugs = get_genre_slugs(genre_id, mirrors, opts, cfg)
        if gslugs is not None:
            slug_list = [s for s in slug_list if s in gslugs]
    return slug_list


def cmd_rows(mirrors, opts, cfg):
    """Home-style curated rows for the WCO tab (when no filter is active)."""
    cat = get_show_catalog(mirrors, opts, cfg)
    items_map = cat.get("items") or {}
    row_defs = [
        ("Recent Releases", (cat.get("rows") or {}).get("recent") or []),
        ("Latest Dubbed Anime", (cat.get("rows") or {}).get("dub") or []),
        ("Latest Subbed Anime", (cat.get("rows") or {}).get("sub") or []),
        ("Latest Cartoons", (cat.get("rows") or {}).get("cartoon") or []),
        ("Popular & Ongoing", (cat.get("rows") or {}).get("popular") or []),
    ]

    # Collect unique items across all rows and enrich in one bounded parallel pass
    unique_items = []
    seen = set()
    for _, slugs in row_defs:
        for s in slugs:
            if s in items_map and s not in seen:
                seen.add(s)
                unique_items.append(items_map[s])

    enriched_list = enrich_page_items(unique_items, mirrors, cfg, include_kind=True, max_fetch=24)
    enriched_map = {it["id"]: it for it in enriched_list}

    rows = []
    for title, slugs in row_defs:
        row_items = [enriched_map[s] for s in slugs if s in enriched_map]
        if row_items:
            rows.append({"title": title, "items": row_items})
    answer({"rows": rows})


def cmd_shows(page_arg, mirrors, opts, cfg):
    cat = get_show_catalog(mirrors, opts, cfg)
    order = str(opts.get("order") or "featured").strip().lower()

    slug_list = filtered_show_slugs(cat, mirrors, opts, cfg)
    items_map = cat.get("items") or {}
    items = [items_map[s] for s in slug_list if s in items_map]

    if order == "az":
        items = sorted(items, key=lambda i: i["title"].lower())
    elif order == "za":
        items = sorted(items, key=lambda i: i["title"].lower(), reverse=True)

    page = int(page_arg) if page_arg and page_arg.isdigit() else 0
    start = page * PAGE_SIZE
    chunk = items[start:start + PAGE_SIZE]
    enriched = enrich_page_items(chunk, mirrors, cfg)
    nxt = str(page + 1) if start + PAGE_SIZE < len(items) else None
    answer({"items": enriched, "next": nxt})


def cmd_show(slug, mirrors, opts, cfg):
    slug = slug.strip("/")
    if not slug:
        fail("not_found", "No show id was given.")
    try:
        _, _, body = fetch_path_any_mirror(f"/anime/{slug}", mirrors, opts=opts, cfg=cfg)
    except Exception as e:
        map_network_error(e, "This show is no longer on WCO.")

    meta = parse_show_meta(body, fallback_title=slug.replace("-", " ").title())
    pref_lang = str(opts.get("language") or "dub").strip().lower()
    seasons, title_options, is_anime = parse_show_seasons(body, preferred_lang=pref_lang)
    if not seasons:
        fail("not_found", "No episodes were found for this show on WCO.")

    title = meta["title"] or slug
    backdrop = ""
    year = 0

    # Best-effort AniList enrichment for anime backdrop & year (and primes MAL id for AniSkip)
    if is_anime:
        al = anilist_lookup(title, season_num=1)
        backdrop = al.get("backdrop") or ""
        year = int(al.get("year") or 0)

    # Save metadata & episode map for fast future cards + Skip intro lookups
    meta_cache = read_json("meta_shows.json")
    if not isinstance(meta_cache, dict):
        meta_cache = {}
    meta_cache[slug] = {
        "title": title,
        "cover": meta["cover"],
        "backdrop": backdrop,
        "year": year,
        "description": meta["description"],
        "genres": meta["genres"],
        "at": int(time.time()),
    }
    write_json("meta_shows.json", meta_cache)
    save_episode_map(slug, title, is_anime, seasons)

    out = {
        "id": slug,
        "title": title,
        "description": meta["description"],
        "cover": meta["cover"],
        "genres": meta["genres"][:3],
        "seasons": seasons,
        "options": title_options,
    }
    if backdrop:
        out["backdrop"] = backdrop
    if year:
        out["year"] = year
    answer(out)


def cmd_search(query, page_arg, mirrors, opts, cfg):
    q = (query or "").strip()
    if not q:
        answer({"items": [], "next": None})

    # Run live WCO server search and catalog lookup concurrently
    with ThreadPoolExecutor(max_workers=2) as ex:
        fut_live = ex.submit(wco_live_search, q, mirrors, cfg)
        fut_cat = ex.submit(get_show_catalog, mirrors, opts, cfg)
        live_hits = fut_live.result()
        try:
            cat = fut_cat.result()
        except Exception:
            cat = {"items": {}, "lists": {}}

    items_map = cat.get("items") or {}
    # Narrow search when Category or Genre filter is active in the WCO tab
    active_cat = str(opts.get("catalog") or opts.get("section") or "all").strip().lower()
    active_genre = str(opts.get("genre") or "any").strip().lower()
    allowed_slugs = None
    if active_cat != "all" or (active_genre and active_genre != "any"):
        allowed_slugs = set(filtered_show_slugs(cat, mirrors, opts, cfg))

    q_low = q.lower()
    q_norm = norm_title_key(q)
    words = [w for w in re.split(r"\s+", q_low) if w]

    scored = {}

    def add_score(item, score):
        slug = item["id"]
        if allowed_slugs is not None and slug not in allowed_slugs:
            return
        prev = scored.get(slug)
        if not prev or score > prev[0]:
            # Merge best available cover
            merged = dict(item)
            if prev and prev[1].get("cover") and not merged.get("cover"):
                merged["cover"] = prev[1]["cover"]
            scored[slug] = (score, merged)

    # 1. Live WCO search hits (great for Japanese titles & server synonyms)
    for idx, it in enumerate(live_hits):
        t_low = it["title"].lower()
        t_norm = norm_title_key(it["title"])
        base_score = 70 - min(idx, 30) * 0.5
        if t_norm == q_norm:
            base_score += 50
        elif t_low.startswith(q_low):
            base_score += 30
        elif q_low in t_low:
            base_score += 15
        cat_item = items_map.get(it["id"])
        if cat_item:
            merged = dict(cat_item)
            if it.get("cover") and not merged.get("cover"):
                merged["cover"] = it["cover"]
            add_score(merged, base_score)
        else:
            add_score(it, base_score)

    # 2. Full local catalog search (title, jname, slug, plus space-insensitive normalized match)
    for slug, it in items_map.items():
        t_low = it["title"].lower()
        j_low = (it.get("jname") or "").lower()
        s_low = slug.replace("-", " ")
        t_norm = norm_title_key(it["title"])
        j_norm = norm_title_key(it.get("jname") or "")
        hay = f"{t_low} {j_low} {s_low}"
        word_match = all(w in hay for w in words)
        norm_match = len(q_norm) >= 3 and (q_norm in t_norm or (j_norm and q_norm in j_norm))
        if not word_match and not norm_match:
            continue
        if t_norm == q_norm or (j_norm and j_norm == q_norm):
            sc = 120
        elif t_low.startswith(q_low) or (j_low and j_low.startswith(q_low)) or t_norm.startswith(q_norm):
            sc = 95
        elif q_low in t_low:
            sc = 80
        elif word_match and all(w in t_low for w in words):
            sc = 65
        elif norm_match:
            sc = 60
        else:
            sc = 45
        if "popular" in (it.get("cats") or []):
            sc += 5
        add_score(it, sc)

    # 3. Typo-tolerant fuzzy fallback (e.g. "bayblade" -> "Beyblade", "jujitsu kaisen" -> "Jujutsu Kaisen")
    if len(q_norm) >= 4 and len(scored) < 8:
        q_bigrams = {q_norm[i:i + 2] for i in range(len(q_norm) - 1)}
        single_word = len(words) == 1
        for slug, it in items_map.items():
            if slug in scored:
                continue
            t_norm = norm_title_key(it["title"])
            j_norm = norm_title_key(it.get("jname") or "")
            best = 0.0
            t_words = re.findall(r"[a-z0-9]+", it["title"].lower()) if single_word else ()
            for cand in (t_norm, j_norm):
                if not cand:
                    continue
                shared = sum(1 for bg in q_bigrams if bg in cand)
                if shared / len(q_bigrams) < 0.35:
                    continue
                r1 = difflib.SequenceMatcher(None, q_norm, cand).ratio()
                r2 = (
                    difflib.SequenceMatcher(None, q_norm, cand[:len(q_norm) + 2]).ratio() * 0.96
                    if len(cand) > len(q_norm)
                    else 0.0
                )
                r3 = 0.0
                if single_word:
                    for tw in t_words:
                        if abs(len(tw) - len(q_norm)) <= 2:
                            r3 = max(r3, difflib.SequenceMatcher(None, q_norm, tw).ratio() * 0.94)
                best = max(best, r1, r2, r3)
            if best >= 0.72:
                sc = round(best * 40, 2) + (2 if "popular" in (it.get("cats") or []) else 0)
                add_score(it, sc)

    ranked = [v[1] for v in sorted(scored.values(), key=lambda x: (-x[0], x[1]["title"].lower()))]
    page = int(page_arg) if page_arg and page_arg.isdigit() else 0
    start = page * SEARCH_PAGE_SIZE
    chunk = ranked[start:start + SEARCH_PAGE_SIZE]
    # For very short 1-2 char typing prefixes, avoid hammering WCO with 32 detail fetches
    if len(q_norm) <= 2:
        meta_cache = read_json("meta_shows.json") or {}
        enriched = []
        for it in chunk:
            m = meta_cache.get(it["id"]) or {}
            entry = {
                "id": it["id"],
                "kind": "show",
                "title": m.get("title") or it["title"],
                "description": m.get("description") or "",
                "cover": m.get("cover") or it.get("cover") or "",
                "genres": (m.get("genres") or it.get("genres") or [])[:3],
            }
            if m.get("backdrop"):
                entry["backdrop"] = m["backdrop"]
            if m.get("year"):
                entry["year"] = int(m["year"])
            enriched.append(entry)
    else:
        enriched = enrich_page_items(chunk, mirrors, cfg, include_kind=True)
    nxt = str(page + 1) if start + SEARCH_PAGE_SIZE < len(ranked) else None
    answer({"items": enriched, "next": nxt})


def cmd_movies(page_arg, mirrors, opts, cfg):
    items = get_movie_catalog(mirrors, opts, cfg)
    order = str(opts.get("order") or "featured").strip().lower()
    if order == "az":
        items = sorted(items, key=lambda i: i["title"].lower())
    elif order == "za":
        items = sorted(items, key=lambda i: i["title"].lower(), reverse=True)
    page = int(page_arg) if page_arg and page_arg.isdigit() else 0
    start = page * PAGE_SIZE
    chunk = items[start:start + PAGE_SIZE]
    nxt = str(page + 1) if start + PAGE_SIZE < len(items) else None
    answer({"items": chunk, "next": nxt})


def cmd_movie(slug, mirrors, opts, cfg):
    slug = slug.strip("/")
    if not slug:
        fail("not_found", "No movie id was given.")
    try:
        _, _, body = fetch_path_any_mirror(f"/{slug}", mirrors, opts=opts, cfg=cfg)
    except Exception as e:
        map_network_error(e, "This movie is no longer on WCO.")

    title = ""
    m = re.search(r"<h1[^>]*>(.*?)</h1>", body, re.S | re.I)
    if m:
        t = clean_html_text(m.group(1))
        if t and "watch cartoons online" not in t.lower():
            title = t
    if not title:
        tm = re.search(r"<title>(.*?)</title>", body, re.S | re.I)
        if tm:
            title = clean_html_text(tm.group(1)).split("|")[0].strip()
    cover = ""
    cm = re.search(r'property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']', body, re.I)
    if cm:
        cover = normalize_cover(cm.group(1))
    answer({
        "id": slug,
        "title": title or slug.replace("-", " ").title(),
        "cover": cover,
        "genres": ["Movie"],
        "options": [],
    })


def main():
    args = sys.argv[1:]
    if not args:
        fail("failed", "No command given.")

    opts = load_options()
    cfg = load_config()
    mirrors = get_mirrors(opts, cfg)
    cmd = args[0]

    if cmd == "rows":
        cmd_rows(mirrors, opts, cfg)
    elif cmd == "shows":
        cmd_shows(args[1] if len(args) > 1 else "", mirrors, opts, cfg)
    elif cmd == "show":
        cmd_show(args[1] if len(args) > 1 else "", mirrors, opts, cfg)
    elif cmd == "search":
        cmd_search(args[1] if len(args) > 1 else "", args[2] if len(args) > 2 else "", mirrors, opts, cfg)
    elif cmd == "movies":
        cmd_movies(args[1] if len(args) > 1 else "", mirrors, opts, cfg)
    elif cmd == "movie":
        cmd_movie(args[1] if len(args) > 1 else "", mirrors, opts, cfg)
    elif cmd == "stream" and len(args) >= 3 and args[1] in ("episode", "movie"):
        resolve_stream(args[2], args[1], mirrors, opts, cfg)
    else:
        fail("failed", f"Unknown command: {' '.join(args)}")


if __name__ == "__main__":
    main()

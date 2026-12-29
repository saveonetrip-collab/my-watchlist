#!/usr/bin/env python3
"""
自動抓取 TMDB 台灣影劇/電影與平台榜單，並透過 Groq API 自動補上「勸退點＆冷知識」（V6）。
特色：
- 全面覆蓋：每週熱門 + 台灣熱映/播映中 + 五大平台榜單與院線榜單 + 高分經典（核心片庫電影、影集各最多 150 部）
- 榜單進榜作品優先補齊 TMDB 詳情，總片庫控制在約 300～450 部
- 讀取既有 data/watchlist.json 快取 ai_insight，已補過的影片不重複呼叫 AI，省額度又快
- 自動使用 Groq API（openai/gpt-oss-120b，失敗自動退回 qwen/qwen3.8-27b、openai/gpt-oss-20b）批次產生繁體中文「勸退點」＋「無雷/有雷冷知識」
- 每批處理 5 部作品，依提示詞長度與輸出上限控制 60 秒 token 預算，降低觸及 API 速率限制的風險
- 嚴格禁止 AI 編造評分數字；資料不足或剛上檔作品誠實標記「待確認」
- 未設定 GROQ_API_KEY 時仍可正常完成 TMDB 片庫更新，並沿用既有 AI 快取
只使用 Python 內建函式庫（不需 pip install）。
"""

import csv
import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser

API_BASE = "https://api.themoviedb.org/3"
NETFLIX_TSV_URL = "https://www.netflix.com/tudum/top10/data/all-weeks-countries.tsv"
ATMOVIES_URLS = {
    "now_playing": "https://www.atmovies.com.tw/movie/now/",
    "upcoming": "https://www.atmovies.com.tw/movie/next/",
}
GROQ_CHAT_COMPLETIONS_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_GROQ_MODELS = ("openai/gpt-oss-120b", "qwen/qwen3.8-27b", "openai/gpt-oss-20b")
GROQ_MAX_ATTEMPTS = 3
GROQ_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
GROQ_TPM_LIMIT = 8000
GROQ_TPM_WINDOW_SECONDS = 60
GROQ_MAX_OUTPUT_TOKENS = 1024
_GROQ_TOKEN_REQUESTS: list[tuple[float, int]] = []
TW_TZ = timezone(timedelta(hours=8))
TARGET_PROVIDER_KEYWORDS = ("netflix", "apple tv", "max", "disney", "amazon prime", "prime video")
NATIVE_PROVIDER_KEYWORDS = ("friday", "hami", "myvideo", "catchplay", "line tv")
PLATFORM_NAMES = ("Netflix", "Max", "Disney+", "Apple TV", "Prime Video")
GENRE_TRADITIONAL_MAP = {
    "剧情": "劇情",
    "动作冒险": "動作冒險",
    "动作": "動作",
    "冒险": "冒險",
    "悬疑": "懸疑",
    "科幻": "科幻",
    "喜剧": "喜劇",
    "犯罪": "犯罪",
    "动画": "動畫",
    "爱情": "愛情",
    "惊悚": "驚悚",
    "纪录": "紀錄",
    "奇幻": "奇幻",
    "恐怖": "恐怖",
    "历史": "歷史",
    "脱口秀": "脫口秀",
    "战争": "戰爭",
    "家庭": "家庭",
    "音乐": "音樂",
}
_PERSON_CACHE: dict[int, list[dict]] = {}


def tmdb_get(path: str, api_key: str, params: dict | None = None, lang: str = "zh-TW") -> dict:
    q = {"api_key": api_key, "language": lang}
    if params:
        q.update(params)
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "WatchlistAuto/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_text(url: str, source: str) -> str | None:
    req = urllib.request.Request(
        url,
        headers={"Accept": "text/html,text/tab-separated-values,*/*", "User-Agent": "WatchlistAuto/5.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
        try:
            return raw.decode(charset)
        except (LookupError, UnicodeDecodeError):
            for encoding in ("utf-8", "big5", "cp950"):
                try:
                    return raw.decode(encoding)
                except (LookupError, UnicodeDecodeError):
                    continue
            return raw.decode("utf-8", errors="replace")
    except Exception as exc:
        print(f"[WARN] {source} fetch failed; skipping source: {exc}")
        return None


def fetch_netflix_tw_seeds() -> list[dict]:
    text = fetch_text(NETFLIX_TSV_URL, "Netflix Taiwan weekly chart")
    if text is None:
        return []
    if not text.strip():
        print("[WARN] Netflix TSV is empty; skipping weekly chart.")
        return []
    try:
        rows = list(csv.DictReader(text.splitlines(), delimiter="\t"))
        taiwan_rows = [row for row in rows if (row.get("country_iso2") or "").upper() == "TW"]
        if not taiwan_rows:
            print("[WARN] Netflix TSV has no Taiwan rows; skipping weekly chart.")
            return []
        latest_week = max((row.get("week") or "").strip() for row in taiwan_rows)
        picked = []
        for category in ("TV", "Films"):
            category_rows = [
                row for row in taiwan_rows
                if (row.get("week") or "").strip() == latest_week
                and (row.get("category") or "").strip().casefold() == category.casefold()
            ]
            category_rows.sort(key=lambda row: int(row.get("weekly_rank") or 9999))
            for row in category_rows[:10]:
                title = (row.get("show_title") or "").strip()
                if title:
                    picked.append({
                        "title": title,
                        "search_title": clean_netflix_title(title),
                        "media_type": "tv" if category == "TV" else "movie",
                        "rank": int(row.get("weekly_rank") or len(picked) + 1),
                        "week": latest_week,
                    })
        print(f"[INFO] Netflix Taiwan latest week {latest_week}: {len(picked)} seeds.")
        return picked
    except Exception as exc:
        print(f"[WARN] Netflix TSV parse failed; skipping weekly chart: {exc}")
        return []


def clean_netflix_title(title: str) -> str:
    return re.sub(
        r"\s*:\s*(?:Season\s+\d+|Limited\s+Series|Part\s+\d+)\s*$",
        "",
        title,
        flags=re.IGNORECASE,
    ).strip()


class AtmoviesParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[tuple[str, str]] = []
        self.anchor: tuple[str, list[str]] | None = None
        self.skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_map = dict(attrs)
        if tag in ("script", "style"):
            self.skip_depth += 1
        if tag == "a" and not self.skip_depth:
            self.anchor = (attrs_map.get("href") or "", [])

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self.skip_depth:
            self.skip_depth -= 1
        if tag == "a" and self.anchor:
            href, parts = self.anchor
            title = " ".join(" ".join(parts).split())
            if title:
                self.tokens.append(("anchor", f"{title}\t{href}"))
            self.anchor = None

    def handle_data(self, data: str) -> None:
        if self.skip_depth:
            return
        if self.anchor is not None:
            self.anchor[1].append(data)
        elif data.strip():
            self.tokens.append(("text", data.strip()))


def parse_atmovies_page(kind: str, text: str) -> list[dict]:
    parser = AtmoviesParser()
    parser.feed(text)
    today = datetime.now(TW_TZ).date()
    entries = []
    movie_anchors = [
        (index, value.split("\t", 1))
        for index, (token_kind, value) in enumerate(parser.tokens)
        if token_kind == "anchor" and "/movie/" in value.split("\t", 1)[-1]
    ]
    seen_urls = set()
    for anchor_index, (index, (title, href)) in enumerate(movie_anchors):
        if not href or any(x in href for x in ("/movie/now/", "/movie/next/")) or href in seen_urls:
            continue
        seen_urls.add(href)
        last_duplicate = anchor_index
        while last_duplicate + 1 < len(movie_anchors) and movie_anchors[last_duplicate + 1][1][1] == href:
            last_duplicate += 1
        content_start = movie_anchors[last_duplicate][0] + 1
        end = movie_anchors[last_duplicate + 1][0] if last_duplicate + 1 < len(movie_anchors) else len(parser.tokens)
        neighborhood = " ".join(val for _, val in parser.tokens[content_start:end])
        date_match = re.search(
            r"(?:上映(?:日期)?|預計上映|上映時間)?\s*[:：]?\s*(20\d{2})\s*[./年-]\s*(\d{1,2})\s*[./月-]\s*(\d{1,2})\s*日?",
            neighborhood,
        )
        if not date_match:
            continue
        try:
            release = date(*(int(part) for part in date_match.groups()))
        except ValueError:
            continue
        if kind == "upcoming" and not (today < release <= today + timedelta(days=90)):
            continue
        runtime_match = re.search(r"(?:片長|片長約)\s*[:：]?\s*(\d{2,3})\s*分", neighborhood)
        screens_match = re.search(r"(\d{1,3})\s*廳", neighborhood)
        parsed_url = urllib.parse.urlparse(urllib.parse.urljoin("https://www.atmovies.com.tw", href))
        if parsed_url.hostname not in ("www.atmovies.com.tw", "atmovies.com.tw"):
            continue
        absolute_url = parsed_url._replace(scheme="https", netloc="www.atmovies.com.tw").geturl()
        entries.append({
            "title": html.unescape(title).strip(),
            "tw_release_date": release.isoformat(),
            "theater_screens": int(screens_match.group(1)) if screens_match else 0,
            "runtime_minutes": int(runtime_match.group(1)) if runtime_match else 0,
            "atmovies_url": absolute_url,
            "theater_status": kind,
        })
    if kind == "now_playing":
        entries.sort(key=lambda item: item["theater_screens"], reverse=True)
        entries = entries[:25]
    else:
        entries.sort(key=lambda item: item["tw_release_date"])
        entries = entries[:15]
    print(f"[INFO] Atmovies {kind}: parsed {len(entries)} qualifying titles.")
    return entries


def fetch_atmovies_seeds(kind: str) -> list[dict]:
    url = ATMOVIES_URLS[kind]
    text = fetch_text(url, f"Atmovies {kind}")
    if text is None:
        return []
    if not text.strip():
        print(f"[WARN] Atmovies {kind} page is empty; skipping source.")
        return []
    try:
        entries = parse_atmovies_page(kind, text)
        if not entries:
            print(f"[WARN] Atmovies {kind} returned no parseable entries.")
        return entries
    except Exception as exc:
        print(f"[WARN] Atmovies {kind} parse failed; skipping source: {exc}")
        return []


def search_tmdb_id(api_key: str, media_type: str, title: str, *, netflix_chart: bool = False) -> int | None:
    try:
        data = tmdb_get(
            f"/search/{media_type}",
            api_key,
            {"query": title, "include_adult": "false", "page": 1},
        )
        rows = data.get("results") or []
        today = datetime.now(TW_TZ).date()
        normalized_title = re.sub(r"[\W_]+", "", title.casefold())
        candidates = []
        for row in rows:
            tmdb_title = row.get("title") or row.get("name") or ""
            original_title = row.get("original_title") or row.get("original_name") or ""
            exact_title = any(
                re.sub(r"[\W_]+", "", candidate.casefold()) == normalized_title
                for candidate in (tmdb_title, original_title)
                if candidate
            )
            date_str = row.get("release_date") or row.get("first_air_date") or ""
            try:
                release_year = int(date_str[:4])
            except (TypeError, ValueError):
                release_year = 0
            popularity = float(row.get("popularity") or 0)
            vote_count = int(row.get("vote_count") or 0)
            if netflix_chart and release_year and release_year < 2000 and vote_count < 20:
                continue
            # TMDB search has no update timestamp; popularity is its recent-activity signal.
            recently_active = popularity >= 5
            if release_year and release_year < 2010 and not recently_active:
                continue
            recent = release_year >= today.year - 5 if release_year else False
            if row.get("id"):
                score = (
                    int(exact_title),
                    int(recent),
                    int(bool(row.get("poster_path"))),
                    popularity,
                    vote_count,
                )
                candidates.append((score, int(row["id"])))
        return max(candidates, default=((), None), key=lambda candidate: candidate[0])[1]
    except Exception as exc:
        print(f"[WARN] TMDB {media_type} search failed for {title!r}; keeping source entry: {exc}")
        return None


def get_tw_providers(api_key: str, media_type: str) -> list[dict]:
    try:
        data = tmdb_get(f"/watch/providers/{media_type}", api_key, {"watch_region": "TW"})
        results = data.get("results", [])
    except Exception as exc:
        print(f"[WARN] Failed to load {media_type} providers: {exc}")
        return []

    matched = []
    for p in results:
        name = (p.get("provider_name") or "").strip()
        lname = name.lower()
        if any(k in lname for k in TARGET_PROVIDER_KEYWORDS) and "channel" not in lname:
            matched.append({"id": p["provider_id"], "name": name})
    return matched


def collect_platform_charts(api_key: str) -> tuple[dict, dict[str, list[int]]]:
    charts = {
        "updated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d"),
        **{name: {"tv": [], "movie": []} for name in PLATFORM_NAMES},
        "theaters": {"now_playing": [], "upcoming": []},
    }
    prioritized_ids: dict[str, list[int]] = {"tv": [], "movie": []}
    providers_by_type = {media: get_tw_providers(api_key, media) for media in ("tv", "movie")}

    for media_type, providers in providers_by_type.items():
        try:
            data = tmdb_get(f"/watch/providers/{media_type}", api_key, {"watch_region": "TW"})
            native = []
            for provider in data.get("results", []):
                name = (provider.get("provider_name") or "").strip()
                if any(keyword in name.lower() for keyword in NATIVE_PROVIDER_KEYWORDS):
                    native.append({"id": provider.get("provider_id"), "name": name})
            print(f"[INFO] Taiwan local {media_type} providers: {json.dumps(native, ensure_ascii=False)}")
        except Exception as exc:
            print(f"[WARN] Failed to check Taiwan local {media_type} providers: {exc}")

        for platform in PLATFORM_NAMES:
            keywords = {
                "Netflix": ("netflix",),
                "Max": ("max",),
                "Disney+": ("disney",),
                "Apple TV": ("apple tv",),
                "Prime Video": ("prime", "amazon"),
            }[platform]
            matched = [
                provider for provider in providers
                if any(keyword in provider["name"].lower() for keyword in keywords)
            ]
            if not matched:
                continue
            params = {
                "watch_region": "TW",
                "with_watch_providers": "|".join(str(provider["id"]) for provider in matched),
                "with_watch_monetization_types": "flatrate",
                "sort_by": "popularity.desc",
                "page": 1,
            }
            try:
                rows = tmdb_get(f"/discover/{media_type}", api_key, params).get("results", [])[:10]
            except Exception as exc:
                print(f"[WARN] {platform} {media_type} chart failed: {exc}")
                rows = []
            for rank, row in enumerate(rows, start=1):
                uid = f"{media_type}_{row['id']}"
                charts[platform][media_type].append({"uid": uid, "rank": rank})
                if row["id"] not in prioritized_ids[media_type]:
                    prioritized_ids[media_type].append(row["id"])

    for kind, path, limit in (("now_playing", "/movie/now_playing", 15), ("upcoming", "/movie/upcoming", 10)):
        try:
            rows = tmdb_get(path, api_key, {"region": "TW", "page": 1}).get("results", [])[:limit]
        except Exception as exc:
            print(f"[WARN] Taiwan theaters {kind} chart failed: {exc}")
            rows = []
        for rank, row in enumerate(rows, start=1):
            uid = f"movie_{row['id']}"
            entry = {"uid": uid, "rank": rank}
            if kind == "upcoming":
                entry["release_date"] = row.get("release_date") or ""
            charts["theaters"][kind].append(entry)
            if row["id"] not in prioritized_ids["movie"]:
                prioritized_ids["movie"].append(row["id"])

    return charts, prioritized_ids


def get_person_other_works(api_key: str, person_id: int, exclude_tmdb_id: int) -> list[dict]:
    if person_id not in _PERSON_CACHE:
        try:
            data = tmdb_get(f"/person/{person_id}/combined_credits", api_key)
            crew = data.get("crew", []) or []
            picked = []
            seen = set()
            for c in sorted(crew, key=lambda x: float(x.get("popularity") or 0), reverse=True):
                job = (c.get("job") or "").lower()
                if job not in ("director", "creator", "executive producer", "series director"):
                    continue
                tid = c.get("id")
                if not tid or tid in seen:
                    continue
                title = c.get("title") or c.get("name")
                if not title:
                    continue
                date_str = c.get("release_date") or c.get("first_air_date") or ""
                seen.add(tid)
                picked.append({
                    "id": tid,
                    "title": title,
                    "year": date_str[:4] if len(date_str) >= 4 else "待確認",
                    "type": "電影" if c.get("media_type") == "movie" else "影集",
                    "vote": round(float(c.get("vote_average") or 0), 1),
                })
                if len(picked) >= 8:
                    break
            _PERSON_CACHE[person_id] = picked
        except Exception as exc:
            print(f"[WARN] person {person_id} credits failed: {exc}")
            _PERSON_CACHE[person_id] = []

    return [w for w in _PERSON_CACHE[person_id] if w["id"] != exclude_tmdb_id][:3]


def pick_trailer_url(raw: dict) -> str:
    videos = (raw.get("videos", {}) or {}).get("results", []) or []
    yt = [v for v in videos if v.get("site") == "YouTube" and v.get("key")]
    if not yt:
        return ""
    yt.sort(key=lambda v: (0 if v.get("type") == "Trailer" else 1, 0 if v.get("official") else 1))
    return f"https://www.youtube.com/watch?v={yt[0]['key']}"


def normalize_detail(api_key: str, media_type: str, raw: dict) -> dict:
    is_movie = media_type == "movie"
    tid = raw.get("id")
    title = raw.get("title") if is_movie else raw.get("name")
    original = raw.get("original_title") if is_movie else raw.get("original_name")
    date_str = (raw.get("release_date") if is_movie else raw.get("first_air_date")) or ""
    year = date_str[:4] if len(date_str) >= 4 else "待確認"

    tw_wp = (raw.get("watch/providers", {}).get("results", {}) or {}).get("TW", {})
    flatrate = [p.get("provider_name") for p in tw_wp.get("flatrate", []) if p.get("provider_name")]
    rent = [p.get("provider_name") for p in tw_wp.get("rent", []) if p.get("provider_name")]

    ext = raw.get("external_ids", {}) or {}
    imdb_id = raw.get("imdb_id") or ext.get("imdb_id") or ""
    imdb_url = f"https://www.imdb.com/title/{imdb_id}/" if imdb_id else ""

    credits = raw.get("credits", {}) or {}
    director_objs = []
    if is_movie:
        director_objs = [c for c in credits.get("crew", []) if c.get("job") == "Director"][:2]
    else:
        director_objs = (raw.get("created_by", []) or [])[:2]
        if not director_objs:
            director_objs = [c for c in credits.get("crew", []) if c.get("job") in ("Executive Producer", "Director")][:2]
    directors = [d.get("name") for d in director_objs if d.get("name")]

    same_director_works = []
    if director_objs and director_objs[0].get("id"):
        same_director_works = get_person_other_works(api_key, int(director_objs[0]["id"]), int(tid))

    cast = [c["name"] for c in credits.get("cast", [])[:5] if c.get("name")]

    recs_raw = (raw.get("recommendations", {}).get("results") or raw.get("similar", {}).get("results") or [])[:3]
    related = [
        {
            "id": r.get("id"),
            "title": r.get("title") if is_movie else r.get("name"),
            "media_type": media_type,
        }
        for r in recs_raw
        if r.get("title") or r.get("name")
    ]

    if is_movie:
        mins = int(raw.get("runtime") or 0)
        length_label = f"{mins} 分鐘" if mins else "片長待確認"
        runtime_minutes = mins
        episodes = 1
    else:
        seasons = int(raw.get("number_of_seasons") or 0)
        eps = int(raw.get("number_of_episodes") or 0)
        ep_rt = raw.get("episode_run_time") or []
        avg_ep = int(ep_rt[0]) if ep_rt else 45
        length_label = f"{seasons} 季 / {eps} 集" if seasons and eps else "集數待確認"
        runtime_minutes = eps * avg_ep if eps else 0
        episodes = eps

    poster = raw.get("poster_path")
    poster_url = f"https://image.tmdb.org/t/p/w500{poster}" if poster else ""

    return {
        "uid": f"{media_type}_{tid}",
        "tmdb_id": tid,
        "imdb_id": imdb_id,
        "imdb_url": imdb_url,
        "media_type": media_type,
        "type_label": "電影" if is_movie else "影集",
        "tw_title": title or original or "未命名",
        "original_title": original or "",
        "year": year,
        "release_date": date_str,
        "length_label": length_label,
        "runtime_minutes": runtime_minutes,
        "episodes": episodes,
        "genres": [
            GENRE_TRADITIONAL_MAP.get(g["name"], g["name"])
            for g in raw.get("genres", [])
            if g.get("name")
        ][:3],
        "rating": round(float(raw.get("vote_average") or 0), 1),
        "vote_count": int(raw.get("vote_count") or 0),
        "popularity": round(float(raw.get("popularity") or 0), 1),
        "overview": (raw.get("overview") or "暫無中文簡介（待確認）").strip(),
        "poster_url": poster_url,
        "tw_flatrate": flatrate,
        "tw_rent": rent[:3],
        "directors": directors,
        "same_director_works": same_director_works,
        "cast": cast,
        "related": related,
        "trailer_url": pick_trailer_url(raw),
        "tmdb_url": f"https://www.themoviedb.org/{media_type}/{tid}",
    }


def add_ids(candidates: list[int], rows: list[dict]) -> None:
    for row in rows or []:
        tid = row.get("id")
        if tid and tid not in candidates:
            candidates.append(tid)


def collect_items(
    api_key: str,
    max_per_type: int = 150,
    prioritized_ids: dict[str, list[int]] | None = None,
) -> list[dict]:
    items_by_uid: dict[str, dict] = {}
    for media_type in ("tv", "movie"):
        required = list((prioritized_ids or {}).get(media_type, []))
        candidates: list[int] = required.copy()
        candidate_target = max_per_type + max(30, max_per_type // 3)

        for page in range(1, 6):
            try:
                add_ids(candidates, tmdb_get(f"/trending/{media_type}/week", api_key, {"page": page}).get("results"))
            except Exception as exc:
                print(f"[WARN] trending {media_type} p{page} failed: {exc}")
                break

        ep = "/movie/now_playing" if media_type == "movie" else "/tv/on_the_air"
        for page in range(1, 6):
            try:
                add_ids(candidates, tmdb_get(ep, api_key, {"region": "TW", "page": page}).get("results"))
            except Exception as exc:
                print(f"[WARN] {ep} p{page} failed: {exc}")
                break

        providers = get_tw_providers(api_key, media_type)
        if providers:
            provider_ids = "|".join(str(p["id"]) for p in providers)
            for page in range(1, 11):
                if len(candidates) >= candidate_target:
                    break
                try:
                    disc = tmdb_get(
                        f"/discover/{media_type}",
                        api_key,
                        {
                            "watch_region": "TW",
                            "with_watch_providers": provider_ids,
                            "with_watch_monetization_types": "flatrate",
                            "sort_by": "popularity.desc",
                            "page": page,
                        },
                    )
                    add_ids(candidates, disc.get("results"))
                except Exception as exc:
                    print(f"[WARN] discover {media_type} p{page} failed: {exc}")
                    break

        for page in range(1, 6):
            if len(candidates) >= candidate_target:
                break
            try:
                add_ids(candidates, tmdb_get(f"/{media_type}/top_rated", api_key, {"region": "TW", "page": page}).get("results"))
            except Exception as exc:
                print(f"[WARN] top_rated {media_type} p{page} failed: {exc}")
                break

        added = 0
        detail_target = max_per_type + len(required)
        for tid in candidates:
            if added >= detail_target:
                break
            try:
                detail = tmdb_get(
                    f"/{media_type}/{tid}",
                    api_key,
                    {"append_to_response": "credits,watch/providers,recommendations,similar,videos,external_ids"},
                )
                item = normalize_detail(api_key, media_type, detail)
                items_by_uid[item["uid"]] = item
                added += 1
            except Exception as exc:
                print(f"[WARN] detail {media_type}/{tid} failed: {exc}")

    return sorted(items_by_uid.values(), key=lambda x: x["popularity"], reverse=True)


def add_prioritized_id(prioritized_ids: dict[str, list[int]], media_type: str, tmdb_id: int | None) -> None:
    if tmdb_id and tmdb_id not in prioritized_ids[media_type]:
        prioritized_ids[media_type].insert(0, tmdb_id)


def make_raw_theater_item(seed: dict) -> dict:
    title = seed["title"]
    uid_hash = hashlib.sha1((title + seed.get("atmovies_url", "")).encode("utf-8")).hexdigest()[:12]
    runtime = seed.get("runtime_minutes") or 0
    return {
        "uid": f"atmovies_{uid_hash}",
        "media_type": "movie",
        "type_label": "電影",
        "tw_title": title,
        "original_title": "",
        "year": seed["tw_release_date"][:4],
        "release_date": seed["tw_release_date"],
        "tw_release_date": seed["tw_release_date"],
        "length_label": f"{runtime} 分鐘" if runtime else "片長待確認",
        "runtime_minutes": runtime,
        "episodes": 1,
        "genres": [],
        "rating": 0,
        "vote_count": 0,
        "popularity": 0,
        "overview": "此片暫未對齊 TMDB，資料來自開眼電影網。",
        "poster_url": "",
        "tw_flatrate": [],
        "tw_rent": [],
        "directors": [],
        "same_director_works": [],
        "cast": [],
        "related": [],
        "trailer_url": "",
        "tmdb_url": "",
        "theater_status": seed["theater_status"],
        "theater_screens": seed.get("theater_screens", 0),
        "atmovies_url": seed.get("atmovies_url", ""),
    }


def apply_seed_metadata(
    items: list[dict],
    netflix_seeds: list[dict],
    theater_seeds: list[dict],
) -> tuple[set[str], int, int]:
    by_uid = {item["uid"]: item for item in items}
    priority_uids: set[str] = set()
    netflix_aligned = 0
    theater_aligned = 0
    today = datetime.now(TW_TZ).date()

    for seed in netflix_seeds:
        item = by_uid.get(f"{seed['media_type']}_{seed.get('tmdb_id')}")
        if not item:
            continue
        netflix_aligned += 1
        if not isinstance(item.get("tags"), list):
            item["tags"] = []
        if "Netflix 台灣週榜" not in item["tags"]:
            item["tags"].append("Netflix 台灣週榜")
        if seed["rank"] < item.get("netflix_tw_rank", seed["rank"] + 1):
            item["netflix_tw_rank"] = seed["rank"]
            item["netflix_tw_week"] = seed["week"]
        priority_uids.add(item["uid"])

    for seed in theater_seeds:
        if seed["theater_status"] == "upcoming":
            try:
                release_date = date.fromisoformat(seed["tw_release_date"])
            except (KeyError, TypeError, ValueError):
                print(f"[WARN] Skipping Atmovies upcoming seed with invalid release date: {seed.get('tw_release_date')!r}")
                continue
            if not (today < release_date <= today + timedelta(days=90)):
                print(f"[WARN] Skipping Atmovies upcoming seed outside the next 90 days: {seed['tw_release_date']}")
                continue

        item = by_uid.get(f"movie_{seed.get('tmdb_id')}") if seed.get("tmdb_id") else None
        if item:
            theater_aligned += 1
            priority_uids.add(item["uid"])
        else:
            item = make_raw_theater_item(seed)
            items.append(item)
            by_uid[item["uid"]] = item
            priority_uids.add(item["uid"])

        item["theater_status"] = seed["theater_status"]
        item["tw_release_date"] = seed["tw_release_date"]
        item["atmovies_url"] = seed.get("atmovies_url", "")
        if seed["theater_status"] == "now_playing":
            item["theater_screens"] = seed.get("theater_screens", 0)
            item["in_theaters"] = True
            item.pop("is_theater_upcoming", None)
            try:
                release_date = date.fromisoformat(seed["tw_release_date"])
                if (today - release_date).days > 180:
                    item["is_rerelease"] = True
            except ValueError:
                print(f"[WARN] Invalid Atmovies release date: {seed['tw_release_date']!r}")
        else:
            item["is_theater_upcoming"] = True
            item.pop("in_theaters", None)

    return priority_uids, netflix_aligned, theater_aligned


def load_cached_ai_insights(path: str) -> dict[str, dict]:
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            old = json.load(f)
        cache = {}
        for it in old.get("items", []):
            uid = it.get("uid")
            ins = it.get("ai_insight")
            if uid and isinstance(ins, dict) and (ins.get("cons") or ins.get("trivia")):
                cache[uid] = ins
        return cache
    except Exception as exc:
        print(f"[WARN] Failed to load cached watchlist.json: {exc}")
        return {}


def wait_for_groq_token_budget(estimated_tokens: int) -> None:
    while True:
        now = time.monotonic()
        _GROQ_TOKEN_REQUESTS[:] = [
            (timestamp, tokens)
            for timestamp, tokens in _GROQ_TOKEN_REQUESTS
            if now - timestamp < GROQ_TPM_WINDOW_SECONDS
        ]
        used_tokens = sum(tokens for _, tokens in _GROQ_TOKEN_REQUESTS)
        if used_tokens + estimated_tokens <= GROQ_TPM_LIMIT:
            _GROQ_TOKEN_REQUESTS.append((now, estimated_tokens))
            return
        wait = GROQ_TPM_WINDOW_SECONDS - (now - _GROQ_TOKEN_REQUESTS[0][0])
        print(f"[INFO] Groq token budget reached; waiting {wait:.1f}s.")
        time.sleep(max(wait, 0.1))


def call_groq_batch(api_key: str, model: str, batch: list[dict]) -> list[dict]:
    slim = [
        {
            "uid": it["uid"],
            "title": it["tw_title"],
            "original_title": it["original_title"],
            "year": it["year"],
            "type": it["type_label"],
            "genres": it["genres"],
            "overview": it["overview"][:220],
        }
        for it in batch
    ]
    prompt = (
        "你是嚴謹的台灣影劇整理助理。請針對以下每部作品，用繁體中文（台灣用語）輸出 JSON 陣列，"
        "每個物件必須包含：\n"
        "- uid: 原樣保留\n"
        "- status: \"ok\" 或 \"待確認\"（若該作品資訊不足、未上映或你不確定，請填 \"待確認\"，切勿編造）\n"
        "- cons: 字串陣列（2 條誠實的「勸退點」，如節奏、沉重度、血腥、門檻、評價兩極處；每條 35 字內；status 為待確認時給空陣列）\n"
        "- trivia: 物件陣列（1～2 條，每條格式 {\"text\": \"...\", \"spoiler\": false或true}；只寫有把握的幕後製作或冷知識，最多 1 條 spoiler:true；不確定就給空陣列）\n"
        "嚴格規則：絕對不要編造 IMDb、爛番茄、豆瓣分數或票房數字。\n\n"
        "作品清單：\n" + json.dumps(slim, ensure_ascii=False)
    )
    body = {
        "model": model,
        "messages": [
            {"role": "system", "content": "你是嚴謹的台灣影劇整理助理，只能輸出 JSON 陣列。"},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": GROQ_MAX_OUTPUT_TOKENS,
    }
    estimated_tokens = len(prompt) + GROQ_MAX_OUTPUT_TOKENS
    if estimated_tokens > GROQ_TPM_LIMIT:
        print(f"[WARN] Groq prompt estimate ({estimated_tokens} tokens) exceeds the per-minute budget.")
        return []
    req = urllib.request.Request(
        GROQ_CHAT_COMPLETIONS_URL,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "WatchlistAuto/5.0",
        },
        method="POST",
    )
    for attempt in range(GROQ_MAX_ATTEMPTS):
        wait_for_groq_token_budget(estimated_tokens)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            if exc.code not in GROQ_RETRYABLE_STATUS_CODES or attempt + 1 >= GROQ_MAX_ATTEMPTS:
                raise
            retry_after = 0
            try:
                retry_after = float(exc.headers.get("Retry-After", "0"))
            except (TypeError, ValueError):
                pass
            delay = min(max(2 ** (attempt + 1), retry_after), 30)
            print(f"[WARN] Groq HTTP {exc.code}; retrying in {delay:g}s ({attempt + 1}/{GROQ_MAX_ATTEMPTS - 1}).")
            time.sleep(delay)

    choices = data.get("choices") or []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    message = choice.get("message") or {}
    text = message.get("content") if isinstance(message, dict) else ""
    text = text.strip() if isinstance(text, str) else ""
    if not text:
        print(f"[WARN] Groq {model} returned an empty response.")
        return []
    while "<think>" in text:
        think_start = text.find("<think>")
        think_end = text.find("</think>", think_start)
        if think_end < 0:
            return []
        text = text[:think_start] + text[think_end + len("</think>") :]
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        print(f"[WARN] Groq {model} response did not contain valid JSON.")
        return []
    if isinstance(parsed, list):
        return parsed
    if isinstance(parsed, dict):
        if isinstance(parsed.get("items"), list):
            return parsed["items"]
        if parsed.get("uid"):
            return [parsed]
    return []


def enrich_with_groq(
    items: list[dict],
    cached: dict[str, dict],
    api_key: str,
    max_new: int = 40,
    priority_uids: set[str] | None = None,
) -> int:
    # 1. Restore cached AI insights
    reused = 0
    to_fetch = []
    for it in items:
        uid = it["uid"]
        if uid in cached:
            it["ai_insight"] = cached[uid]
            reused += 1
        else:
            to_fetch.append(it)

    print(f"[INFO] AI cache reused: {reused}, pending: {len(to_fetch)}")
    if not api_key:
        print("[INFO] GROQ_API_KEY not set; skipping AI enrichment.")
        return 0

    priorities = priority_uids or set()
    to_fetch.sort(key=lambda item: item["uid"] not in priorities)
    targets = to_fetch[:max_new]
    batch_size = 5
    enriched = 0
    today = datetime.now(TW_TZ).strftime("%Y-%m-%d")

    for i in range(0, len(targets), batch_size):
        batch = targets[i : i + batch_size]
        rows = []
        used_model = ""
        for model in DEFAULT_GROQ_MODELS:
            try:
                rows = call_groq_batch(api_key, model, batch)
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:240]
                except Exception:
                    pass
                print(f"[WARN] Groq {model} HTTP {exc.code}: {err_body}")
            except Exception as exc:
                print(f"[WARN] Groq {model} failed: {exc}")

            if rows:
                used_model = model
                break
            print(f"[WARN] Groq {model} returned no valid AI rows; trying the next model.")

        if not rows:
            print(f"[WARN] Batch {i//batch_size + 1} yielded no AI rows from any model.")
            continue

        by_uid = {r.get("uid"): r for r in rows if isinstance(r, dict) and r.get("uid")}
        for it in batch:
            r = by_uid.get(it["uid"])
            if not r:
                continue
            status = "ok" if r.get("status") == "ok" else "待確認"
            raw_cons = r.get("cons")
            cons = [str(c).strip() for c in raw_cons if str(c).strip()][:3] if isinstance(raw_cons, list) else []
            trivia = []
            raw_trivia = r.get("trivia")
            for t in (raw_trivia[:3] if isinstance(raw_trivia, list) else []):
                if isinstance(t, dict) and str(t.get("text") or "").strip():
                    trivia.append({"text": str(t["text"]).strip(), "spoiler": t.get("spoiler") is True})
                elif isinstance(t, str) and t.strip():
                    trivia.append({"text": t.strip(), "spoiler": False})
            it["ai_insight"] = {
                "status": status,
                "model": used_model,
                "updated_at": today,
                "cons": cons,
                "trivia": trivia,
            }
            if cons or trivia:
                enriched += 1

        if i + batch_size < len(targets):
            time.sleep(2)

    print(f"[OK] Newly enriched via Groq: {enriched}")
    return enriched


def main() -> int:
    api_key = os.environ.get("TMDB_API_KEY", "").strip()
    if not api_key:
        print("[ERROR] Missing TMDB_API_KEY environment variable.", file=sys.stderr)
        return 1

    groq_key = os.environ.get("GROQ_API_KEY", "").strip()
    os.makedirs("data", exist_ok=True)
    out_path = os.path.join("data", "watchlist.json")
    cached_ai = load_cached_ai_insights(out_path)

    print("[INFO] Fetching comprehensive TMDB Taiwan data (V6)...")
    platform_charts, prioritized_ids = collect_platform_charts(api_key)

    netflix_seeds = fetch_netflix_tw_seeds()
    for seed in netflix_seeds:
        seed["tmdb_id"] = search_tmdb_id(
            api_key, seed["media_type"], seed["search_title"], netflix_chart=True
        )
        add_prioritized_id(prioritized_ids, seed["media_type"], seed["tmdb_id"])
    netflix_aligned = sum(1 for seed in netflix_seeds if seed.get("tmdb_id"))
    print(f"[INFO] Netflix Taiwan TMDB alignment: {netflix_aligned}/{len(netflix_seeds)}.")

    theater_seeds = fetch_atmovies_seeds("now_playing") + fetch_atmovies_seeds("upcoming")
    for seed in theater_seeds:
        seed["tmdb_id"] = search_tmdb_id(api_key, "movie", seed["title"])
        add_prioritized_id(prioritized_ids, "movie", seed["tmdb_id"])
    theater_aligned = sum(1 for seed in theater_seeds if seed.get("tmdb_id"))
    print(f"[INFO] Atmovies TMDB alignment: {theater_aligned}/{len(theater_seeds)}.")

    items = collect_items(api_key, max_per_type=150, prioritized_ids=prioritized_ids)
    if not items:
        print("[ERROR] TMDB returned no items; keeping existing watchlist.json unchanged.", file=sys.stderr)
        return 1

    seed_priority_uids, netflix_aligned, theater_aligned = apply_seed_metadata(
        items, netflix_seeds, theater_seeds
    )
    prioritized_uids = {
        entry["uid"]
        for value in platform_charts.values() if isinstance(value, dict)
        for rows in value.values() if isinstance(rows, list)
        for entry in rows if isinstance(entry, dict) and entry.get("uid")
    }
    prioritized_uids.update(seed_priority_uids)
    item_by_uid = {item["uid"]: item for item in items}
    for platform, tables in platform_charts.items():
        if platform == "updated_at" or platform == "theaters":
            continue
        for media_type, rows in tables.items():
            tables[media_type] = [entry for entry in rows if entry["uid"] in item_by_uid]
    for kind in ("now_playing", "upcoming"):
        retained = []
        for entry in platform_charts["theaters"][kind]:
            item = item_by_uid.get(entry["uid"])
            if not item:
                print(f"[WARN] Dropping {kind} chart entry without detail: {entry['uid']}")
                continue
            retained.append(entry)
        platform_charts["theaters"][kind] = retained

    enriched_count = enrich_with_groq(items, cached_ai, groq_key, max_new=40, priority_uids=prioritized_uids)
    print(
        f"[INFO] Real seed summary: Netflix {netflix_aligned}/{len(netflix_seeds)} aligned; "
        f"Atmovies {theater_aligned}/{len(theater_seeds)} aligned."
    )

    payload = {
        "updated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M UTC+8"),
        "source": "TMDB API v3 (watch_region=TW, language=zh-TW)" + (" + Groq API" if groq_key else ""),
        "count": len(items),
        "ai_enriched_count": sum(1 for x in items if isinstance(x.get("ai_insight"), dict) and (x["ai_insight"].get("cons") or x["ai_insight"].get("trivia"))),
        "ai_new_this_run": enriched_count,
        "items": items,
        "platform_charts": platform_charts,
    }
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    size_bytes = os.path.getsize(out_path)
    print(f"[OK] Saved {len(items)} items to {out_path} (AI total: {payload['ai_enriched_count']}, JSON: {size_bytes / 1024:.1f} KiB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

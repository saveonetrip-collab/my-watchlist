#!/usr/bin/env python3
"""
自動抓取 TMDB 台灣全面影劇/電影資料（V4 完整版），輸出 data/watchlist.json。
特色：
- 全面覆蓋：每週熱門 + 台灣熱映/播映中 + 台灣主要訂閱平台 (Netflix / Apple TV / Max / Disney+ / Prime Video) + 高分經典
- 每類上限 70 部（總計最多約 140 部）
- 自動抓取 external_ids 產生精準 IMDb 直達網址 (imdb.com/title/tt...)
- 自動抓取同導演／主創其他代表作（最多 3 部）
- 自動抓取 YouTube 官方預告片連結
- 自動區分 tw_flatrate（訂閱）、tw_rent（租借）
只使用 Python 內建函式庫（不需 pip install）。
"""

import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

API_BASE = "https://api.themoviedb.org/3"
TW_TZ = timezone(timedelta(hours=8))
TARGET_PROVIDER_KEYWORDS = ("netflix", "apple tv", "max", "disney", "amazon prime")
_PERSON_CACHE: dict[int, list[dict]] = {}


def tmdb_get(path: str, api_key: str, params: dict | None = None, lang: str = "zh-TW") -> dict:
    q = {"api_key": api_key, "language": lang}
    if params:
        q.update(params)
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "WatchlistAuto/4.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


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
        "genres": [g["name"] for g in raw.get("genres", []) if g.get("name")][:3],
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


def collect_items(api_key: str, max_per_type: int = 70) -> list[dict]:
    items_by_uid: dict[str, dict] = {}
    for media_type in ("tv", "movie"):
        candidates: list[int] = []

        # 1. 每週熱門趨勢
        try:
            add_ids(candidates, tmdb_get(f"/trending/{media_type}/week", api_key, {"page": 1}).get("results"))
        except Exception as exc:
            print(f"[WARN] trending {media_type} failed: {exc}")

        # 2. 台灣院線熱映 / 播映中
        ep = "/movie/now_playing" if media_type == "movie" else "/tv/on_the_air"
        try:
            add_ids(candidates, tmdb_get(ep, api_key, {"region": "TW", "page": 1}).get("results"))
        except Exception as exc:
            print(f"[WARN] {ep} failed: {exc}")

        # 3. 台灣主要訂閱平台熱門 (Netflix / Apple TV / Max / Disney+ / Prime Video)
        providers = get_tw_providers(api_key, media_type)
        if providers:
            provider_ids = "|".join(str(p["id"]) for p in providers)
            for page in (1, 2, 3):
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

        # 4. 高分經典補齊
        try:
            add_ids(candidates, tmdb_get(f"/{media_type}/top_rated", api_key, {"region": "TW", "page": 1}).get("results"))
        except Exception as exc:
            print(f"[WARN] top_rated {media_type} failed: {exc}")

        added = 0
        for tid in candidates:
            if added >= max_per_type:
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


def main() -> int:
    api_key = os.environ.get("TMDB_API_KEY", "").strip()
    if not api_key:
        print("[ERROR] Missing TMDB_API_KEY environment variable.", file=sys.stderr)
        return 1

    print("[INFO] Fetching comprehensive TMDB Taiwan data (V4)...")
    items = collect_items(api_key, max_per_type=70)
    os.makedirs("data", exist_ok=True)
    payload = {
        "updated_at": datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M UTC+8"),
        "source": "TMDB API v3 (watch_region=TW, language=zh-TW)",
        "count": len(items),
        "items": items,
    }
    out_path = os.path.join("data", "watchlist.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"[OK] Saved {len(items)} items to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
自動抓取 TMDB 台灣影劇/電影資料，輸出成 data/watchlist.json。
只使用 Python 內建函式庫（不需 pip install）。
環境變數：TMDB_API_KEY（從 GitHub Secrets 讀取，切勿寫死在程式碼內）。
"""

import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

API_BASE = "https://api.themoviedb.org/3"
TW_TZ = timezone(timedelta(hours=8))
TARGET_PROVIDER_KEYWORDS = ("netflix", "apple tv", "max")


def tmdb_get(path: str, api_key: str, params: dict | None = None) -> dict:
    q = {"api_key": api_key, "language": "zh-TW"}
    if params:
        q.update(params)
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "WatchlistAuto/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def get_tw_providers(api_key: str, media_type: str) -> list[dict]:
    """動態查詢 TMDB 台灣可用的訂閱串流平台 ID，避免寫死 ID 失效。"""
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
        if any(k in lname for k in TARGET_PROVIDER_KEYWORDS):
            if "channel" in lname:
                continue
            matched.append({"id": p["provider_id"], "name": name})
    return matched


def normalize_detail(media_type: str, raw: dict) -> dict:
    is_movie = media_type == "movie"
    title = raw.get("title") if is_movie else raw.get("name")
    original = raw.get("original_title") if is_movie else raw.get("original_name")
    date_str = (raw.get("release_date") if is_movie else raw.get("first_air_date")) or ""
    year = date_str[:4] if len(date_str) >= 4 else "待確認"

    tw_wp = (raw.get("watch/providers", {}).get("results", {}) or {}).get("TW", {})
    flatrate = [p.get("provider_name") for p in tw_wp.get("flatrate", []) if p.get("provider_name")]
    rent = [p.get("provider_name") for p in tw_wp.get("rent", []) if p.get("provider_name")]

    credits = raw.get("credits", {}) or {}
    if is_movie:
        directors = [c["name"] for c in credits.get("crew", []) if c.get("job") == "Director"][:3]
    else:
        directors = [c["name"] for c in raw.get("created_by", [])][:3]
        if not directors:
            directors = [c["name"] for c in credits.get("crew", []) if c.get("job") in ("Executive Producer", "Director")][:2]
    cast = [c["name"] for c in credits.get("cast", [])[:4] if c.get("name")]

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
        mins = raw.get("runtime")
        length_label = f"{mins} 分鐘" if mins else "片長待確認"
    else:
        seasons = raw.get("number_of_seasons")
        eps = raw.get("number_of_episodes")
        length_label = f"{seasons} 季 / {eps} 集" if seasons and eps else "集數待確認"

    poster = raw.get("poster_path")
    poster_url = f"https://image.tmdb.org/t/p/w500{poster}" if poster else ""

    return {
        "uid": f"{media_type}_{raw.get('id')}",
        "tmdb_id": raw.get("id"),
        "media_type": media_type,
        "type_label": "電影" if is_movie else "影集",
        "tw_title": title or original or "未命名",
        "original_title": original or "",
        "year": year,
        "release_date": date_str,
        "length_label": length_label,
        "genres": [g["name"] for g in raw.get("genres", []) if g.get("name")][:3],
        "rating": round(float(raw.get("vote_average") or 0), 1),
        "vote_count": int(raw.get("vote_count") or 0),
        "popularity": round(float(raw.get("popularity") or 0), 1),
        "overview": (raw.get("overview") or "暫無中文簡介（待確認）").strip(),
        "poster_url": poster_url,
        "tw_flatrate": flatrate,
        "tw_rent": rent[:3],
        "directors": directors,
        "cast": cast,
        "related": related,
        "tmdb_url": f"https://www.themoviedb.org/{media_type}/{raw.get('id')}",
    }


def collect_items(api_key: str, max_per_type: int = 20) -> list[dict]:
    items_by_uid: dict[str, dict] = {}
    for media_type in ("tv", "movie"):
        candidates: list[int] = []
        try:
            trending = tmdb_get(f"/trending/{media_type}/week", api_key)
            for row in trending.get("results", []):
                if row.get("id") and row["id"] not in candidates:
                    candidates.append(row["id"])
        except Exception as exc:
            print(f"[WARN] trending {media_type} failed: {exc}")

        providers = get_tw_providers(api_key, media_type)
        if providers:
            provider_ids = "|".join(str(p["id"]) for p in providers)
            try:
                disc = tmdb_get(
                    f"/discover/{media_type}",
                    api_key,
                    {
                        "watch_region": "TW",
                        "with_watch_providers": provider_ids,
                        "with_watch_monetization_types": "flatrate",
                        "sort_by": "popularity.desc",
                        "page": 1,
                    },
                )
                for row in disc.get("results", []):
                    if row.get("id") and row["id"] not in candidates:
                        candidates.append(row["id"])
            except Exception as exc:
                print(f"[WARN] discover {media_type} failed: {exc}")

        added = 0
        for tid in candidates:
            if added >= max_per_type:
                break
            try:
                detail = tmdb_get(
                    f"/{media_type}/{tid}",
                    api_key,
                    {"append_to_response": "credits,watch/providers,recommendations,similar"},
                )
                item = normalize_detail(media_type, detail)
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

    print("[INFO] Fetching TMDB Taiwan data...")
    items = collect_items(api_key, max_per_type=20)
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

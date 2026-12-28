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

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta

API_BASE = "https://api.themoviedb.org/3"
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
_PERSON_CACHE: dict[int, list[dict]] = {}


def tmdb_get(path: str, api_key: str, params: dict | None = None, lang: str = "zh-TW") -> dict:
    q = {"api_key": api_key, "language": lang}
    if params:
        q.update(params)
    url = f"{API_BASE}{path}?{urllib.parse.urlencode(q)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "WatchlistAuto/5.0"})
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
        print("[WARN] Groq response did not contain valid JSON.")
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
                used_model = model
                break
            except urllib.error.HTTPError as exc:
                err_body = ""
                try:
                    err_body = exc.read().decode("utf-8", errors="replace")[:240]
                except Exception:
                    pass
                print(f"[WARN] Groq {model} HTTP {exc.code}: {err_body}")
            except Exception as exc:
                print(f"[WARN] Groq {model} failed: {exc}")

        if not rows:
            print(f"[WARN] Batch {i//batch_size + 1} yielded no AI rows.")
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
    items = collect_items(api_key, max_per_type=150, prioritized_ids=prioritized_ids)
    if not items:
        print("[ERROR] TMDB returned no items; keeping existing watchlist.json unchanged.", file=sys.stderr)
        return 1

    prioritized_uids = {
        entry["uid"]
        for value in platform_charts.values() if isinstance(value, dict)
        for rows in value.values() if isinstance(rows, list)
        for entry in rows if isinstance(entry, dict) and entry.get("uid")
    }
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
            if kind == "now_playing":
                item["in_theaters"] = True
            else:
                item["is_theater_upcoming"] = True
                item["release_date"] = entry["release_date"] or item.get("release_date", "")
            retained.append(entry)
        platform_charts["theaters"][kind] = retained

    enriched_count = enrich_with_groq(items, cached_ai, groq_key, max_new=40, priority_uids=prioritized_uids)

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

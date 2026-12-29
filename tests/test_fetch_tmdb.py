import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import fetch_tmdb


class AtmoviesParserTests(unittest.TestCase):
    def test_now_playing_parses_title_date_and_screens(self):
        html = """
        <a href="/movie/a123/">測試熱映電影</a>
        <div>上映日期：2026/12/24</div><div>77廳</div>
        """

        entries = fetch_tmdb.parse_atmovies_page("now_playing", html)

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["title"], "測試熱映電影")
        self.assertEqual(entries[0]["tw_release_date"], "2026-12-24")
        self.assertEqual(entries[0]["theater_screens"], 77)
        self.assertEqual(entries[0]["theater_status"], "now_playing")

    def test_upcoming_only_includes_dates_strictly_within_next_90_days(self):
        today = datetime.now(fetch_tmdb.TW_TZ).date()
        release_dates = (
            today - timedelta(days=1),
            today,
            today + timedelta(days=90),
            today + timedelta(days=91),
        )
        html = '<h2>近期上映推薦</h2>' + "".join(
            f'<a href="/movie/a{index}/">電影{index}</a>'
            f'<div>上映日期：{release_date:%Y/%m/%d}</div>'
            for index, release_date in enumerate(release_dates)
        )

        entries = fetch_tmdb.parse_atmovies_page("upcoming", html)

        self.assertEqual([entry["title"] for entry in entries], ["電影2"])
        self.assertEqual(entries[0]["tw_release_date"], release_dates[2].isoformat())
        self.assertEqual(entries[0]["theater_status"], "upcoming")

    def test_apply_seed_metadata_rejects_past_upcoming_seed(self):
        today = datetime.now(fetch_tmdb.TW_TZ).date()
        items = [{"uid": "movie_7"}]
        seed = {
            "tmdb_id": 7,
            "title": "已上映電影",
            "tw_release_date": (today - timedelta(days=1)).isoformat(),
            "theater_status": "upcoming",
            "atmovies_url": "https://www.atmovies.com.tw/movie/a123/",
        }

        with patch("builtins.print"):
            fetch_tmdb.apply_seed_metadata(items, [], [seed])

        self.assertNotIn("theater_status", items[0])
        self.assertNotIn("is_theater_upcoming", items[0])

    def test_netflix_search_excludes_old_inactive_same_title_results(self):
        rows = [
            {
                "id": 1,
                "name": "Proxies",
                "first_air_date": "1921-01-01",
                "popularity": 0.1,
                "vote_count": 1,
            },
            {
                "id": 2,
                "name": "Proxies",
                "first_air_date": "2024-01-01",
                "popularity": 8,
                "vote_count": 50,
            },
        ]
        with patch.object(fetch_tmdb, "tmdb_get", return_value={"results": rows}):
            match = fetch_tmdb.search_tmdb_id("test-key", "tv", "Proxies")

        self.assertEqual(match, 2)

    def test_netflix_search_rejects_pre_2000_low_vote_same_title_results(self):
        rows = [
            {
                "id": 1,
                "name": "Proxies",
                "first_air_date": "1921-01-01",
                "popularity": 8,
                "vote_count": 19,
            },
            {
                "id": 2,
                "name": "Proxies",
                "first_air_date": "1921-01-01",
                "popularity": 8,
                "vote_count": 20,
            },
        ]
        with patch.object(fetch_tmdb, "tmdb_get", return_value={"results": rows}):
            match = fetch_tmdb.search_tmdb_id("test-key", "tv", "Proxies", netflix_chart=True)

        self.assertEqual(match, 2)

    def test_non_netflix_search_keeps_existing_old_title_matching(self):
        rows = [{
            "id": 1,
            "name": "Proxies",
            "first_air_date": "1921-01-01",
            "popularity": 8,
            "vote_count": 1,
        }]
        with patch.object(fetch_tmdb, "tmdb_get", return_value={"results": rows}):
            match = fetch_tmdb.search_tmdb_id("test-key", "tv", "Proxies")

        self.assertEqual(match, 1)

    def test_netflix_search_excludes_pre_2010_without_recent_activity(self):
        rows = [{
            "id": 1,
            "name": "Proxies",
            "first_air_date": "2009-01-01",
            "popularity": 4.9,
            "vote_count": 10,
        }]
        with patch.object(fetch_tmdb, "tmdb_get", return_value={"results": rows}):
            match = fetch_tmdb.search_tmdb_id("test-key", "tv", "Proxies")

        self.assertIsNone(match)

    def test_normalize_detail_converts_simplified_genres(self):
        raw = {
            "id": 1,
            "genres": [{"name": "动作冒险"}, {"name": "脱口秀"}, {"name": "音乐"}],
        }

        item = fetch_tmdb.normalize_detail("test-key", "movie", raw)

        self.assertEqual(item["genres"], ["動作冒險", "脫口秀", "音樂"])

    def test_groq_tries_next_model_after_invalid_batch(self):
        item = {"uid": "movie_1"}
        response = [{"uid": "movie_1", "status": "ok", "cons": ["勸退點"], "trivia": []}]
        with patch.object(fetch_tmdb, "call_groq_batch", side_effect=[[], response]) as call:
            enriched = fetch_tmdb.enrich_with_groq([item], {}, "test-key", max_new=1)

        self.assertEqual(enriched, 1)
        self.assertEqual(call.call_args_list[0].args[1], fetch_tmdb.DEFAULT_GROQ_MODELS[0])
        self.assertEqual(call.call_args_list[1].args[1], fetch_tmdb.DEFAULT_GROQ_MODELS[1])
        self.assertEqual(item["ai_insight"]["cons"], ["勸退點"])


if __name__ == "__main__":
    unittest.main()

import tempfile
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.authtoken.models import Token

from .artist_merge import (
    WRONG,
    MergeError,
    build_plan,
    build_song_plan,
    merge_artists,
    merge_songs,
)
from .models import Artist, MusicRegion, Rating, RatingHistory, Song, Work
from .rank_history import artist_rank_history, song_rank_history
from .rating_history import record_rating
from .services import call_artist_top_n_multi, call_song_ranking

TODAY = date(2026, 12, 27)
NOW = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)  # 日本時間の昼12時


class RatingHistoryTestCase(TestCase):
    """好み度の履歴（RatingHistory）。現在時刻は NOW に固定する。"""

    def setUp(self):
        patcher = patch("django.utils.timezone.now", return_value=NOW)
        self.now = patcher.start()
        self.addCleanup(patcher.stop)

        self.user = User.objects.create_user("tester", password="x")
        self.artist = Artist.objects.create(name="正式な歌手")
        self.song = self.make_song("曲A", self.artist)
        self.client.force_login(self.user)

    def make_song(self, title, artist):
        return Song.objects.create(
            title=title,
            format_title=title,
            artist=artist,
            credit=artist.ensure_primary_credit(),
        )

    def rows(self, song=None):
        """(日付, 好み度) を日付順に返す"""
        return list(
            RatingHistory.objects.filter(user=self.user, song=song or self.song)
            .order_by("date")
            .values_list("date", "score")
        )

    def add_history(self, song, day, score):
        RatingHistory.objects.create(
            user=self.user, song=song, date=day, score=score
        )

    def post_score(self, score):
        res = self.client.post(
            reverse("update_rating"), {"song_id": self.song.id, "score": score}
        )
        self.assertEqual(res.status_code, 200)

    # ---- 記録
    def test_same_day_is_overwritten(self):
        self.post_score(80)
        self.post_score(90)
        self.assertEqual(self.rows(), [(TODAY, 90)])

    def test_next_day_adds_row_only_when_changed(self):
        self.post_score(80)
        self.now.return_value = NOW + timedelta(days=1)
        self.post_score(80)
        self.assertEqual(len(self.rows()), 1)
        self.post_score(85)
        self.assertEqual(
            self.rows(), [(TODAY, 80), (TODAY + timedelta(days=1), 85)]
        )

    def test_karaoke_is_not_recorded(self):
        url = reverse("update_karaoke_score")
        self.client.post(url, {"song_id": self.song.id, "karaoke_score": "91.234"})
        self.assertEqual(self.rows(), [])
        self.post_score(80)
        self.now.return_value = NOW + timedelta(days=1)
        self.client.post(url, {"song_id": self.song.id, "karaoke_score": "95"})
        self.assertEqual(self.rows(), [(TODAY, 80)])

    def test_empty_rating_is_not_recorded(self):
        Rating.objects.create(user=self.user, song=self.song)
        self.assertEqual(self.rows(), [])

    def test_api_update(self):
        res = self.client.post(
            "/api/ratings/score/update",
            {"song_id": self.song.id, "score": 77, "karaoke_score": "88.5"},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}",
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.rows(), [(TODAY, 77)])

    def test_history_api(self):
        self.add_history(self.song, date(2025, 10, 19), 70)
        self.add_history(self.song, date(2026, 8, 13), None)
        url = "/api/rating_history/"
        self.assertEqual(self.client.get(url).status_code, 401)
        res = self.client.get(
            url,
            HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}",
        )
        base = {"user_id": self.user.id, "song_id": self.song.id}
        self.assertEqual(
            res.json(),
            [
                {**base, "date": "2025-10-19", "score": 70},
                {**base, "date": "2026-08-13", "score": None},
            ],
        )

    def test_song_history_for_popup(self):
        url = reverse("song_rating_history")
        other = User.objects.create_user("other", password="x")
        RatingHistory.objects.create(
            user=other, song=self.song, date=date(2026, 1, 1), score=10
        )
        self.add_history(self.song, date(2025, 10, 19), 70)
        self.add_history(self.song, date(2026, 8, 13), 75)
        self.add_history(self.make_song("曲B", self.artist), date(2026, 8, 13), 99)
        # 自分の、その曲のぶんだけを新しい順に返す
        self.assertEqual(
            self.client.get(url, {"song_id": self.song.id}).json(),
            {
                "history": [
                    {"date": "2026/08/13", "score": 75},
                    {"date": "2025/10/19", "score": 70},
                ]
            },
        )
        self.assertEqual(
            self.client.get(url, {"song_id": self.song.id, "user": other.id}).json(),
            {"history": [{"date": "2026/01/01", "score": 10}]},
        )
        self.assertEqual(self.client.get(url, {"song_id": "x"}).status_code, 400)
        self.client.logout()
        self.assertEqual(self.client.get(url, {"song_id": 1}).status_code, 302)

    def test_artist_song_list_marks_changed_songs(self):
        changed, same = self.song, self.make_song("曲B", self.artist)
        for song, scores in ((changed, (70, 80)), (same, (70, 70))):
            self.add_history(song, date(2025, 10, 19), scores[0])
            self.add_history(song, date(2026, 8, 13), scores[1])
        res = self.client.get(reverse("artist_songs", args=[self.artist.id]))
        self.assertEqual(
            {e["song"]["song_id"]: e["has_history"] for e in res.context["songs"]},
            {changed.id: True, same.id: False},
        )

    # ---- 初期登録コマンド
    def run_init(self, *args):
        out = StringIO()
        call_command("init_rating_history", *args, stdout=out)
        return out.getvalue()

    def test_init_command_uses_run_date_in_japan_time(self):
        Rating.objects.bulk_create([Rating(user=self.user, song=self.song, score=80)])
        Rating.objects.update(updated_at=datetime(2025, 10, 1, tzinfo=timezone.utc))
        # UTC では 12/27、日本時間では 12/28
        self.now.return_value = datetime(2026, 12, 27, 16, 0, tzinfo=timezone.utc)
        self.run_init()
        self.assertEqual(self.rows(), [(date(2026, 12, 28), 80)])

    def test_init_command(self):
        other = self.make_song("曲B", self.artist)
        old = self.make_song("曲C", self.artist)
        # bulk_create はシグナルが飛ばない＝履歴機能を入れる前の採点と同じ状態
        Rating.objects.bulk_create(
            [
                Rating(user=self.user, song=self.song, score=80),
                Rating(user=self.user, song=other),
                Rating(user=self.user, song=old, score=70),
            ]
        )
        self.add_history(old, date(2026, 8, 13), 60)

        self.assertIn("新規 1 / 変更 1", self.run_init("--dry-run"))
        self.assertEqual(self.rows(), [])

        self.run_init()
        self.assertEqual(self.rows(), [(TODAY, 80)])
        self.assertEqual(self.rows(other), [])
        self.assertEqual(
            self.rows(old), [(date(2026, 8, 13), 60), (TODAY, 70)]
        )
        self.assertIn("新規 0 / 変更 0 / 登録済み 2", self.run_init())

    # ---- 過去分の取り込みコマンド
    def run_import(self, text, *args):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "history.csv"
            path.write_text(text, encoding="utf-8")
            out = StringIO()
            call_command("import_rating_history", str(path), *args, stdout=out)
        return out.getvalue()

    def test_import_command(self):
        self.add_history(self.song, date(2026, 8, 13), 99)  # 既存の履歴は変えない
        u, s = self.user.id, self.song.id
        text = (
            "date,user_id,song_id,score\n"
            f"2025-10-19,{u},{s},70\n"
            f"2026-08-13,{u},{s},80\n"
            f"2026-11-02,{u},{s},\n"
            f"2026-11-02,{u},999999,50\n"
            f"2026-11-02,999999,{s},50\n"
        )
        result = "取り込み 2 件 / 登録済み 1 / ユーザーなし 1 / 曲なし 1"
        self.assertIn(result, self.run_import(text, "--dry-run"))
        self.assertEqual(len(self.rows()), 1)

        self.assertIn(result, self.run_import(text))
        self.assertEqual(
            self.rows(),
            [
                (date(2025, 10, 19), 70),
                (date(2026, 8, 13), 99),
                (date(2026, 11, 2), None),
            ],
        )
        self.assertIn("取り込み 0 件 / 登録済み 3", self.run_import(text))

    def test_import_command_rejects_broken_csv(self):
        with self.assertRaises(CommandError):
            self.run_import("date,user,song,score\n")
        with self.assertRaises(CommandError):
            self.run_import("date,user_id,song_id,score\n2026-08-13,1,1,abc\n")

    # ---- 歌手統合
    def merge(self, wrong, choose=None):
        plan = build_plan(wrong, self.artist)
        choices = {
            f["key"]: choose
            for p in plan["pairs"]
            for r in p["ratings"]
            for f in r["fields"]
            if f["needs_choice"]
        }
        merge_artists(
            wrong.id, self.artist.id, signature=plan["signature"], choices=choices
        )

    def test_merge_keeps_history_of_both_songs(self):
        wrong = Artist.objects.create(name="誤った歌手")
        w_song = self.make_song("曲A", wrong)
        d1, d2, d3 = date(2026, 8, 1), date(2026, 9, 1), date(2026, 10, 1)
        self.add_history(w_song, d1, 60)
        self.add_history(self.song, d2, 70)
        self.add_history(w_song, d2, 65)  # 同じ日に両方の履歴がある
        self.add_history(w_song, d3, 90)
        Rating.objects.bulk_create(
            [
                Rating(user=self.user, song=w_song, score=90),
                Rating(user=self.user, song=self.song, score=70),
            ]
        )
        self.merge(wrong, choose=WRONG)
        self.assertEqual(self.rows(), [(d1, 60), (d2, 65), (d3, 90)])
        self.assertEqual(Rating.objects.get().score, 90)

    def test_merge_fills_period_before_kept_side(self):
        wrong = Artist.objects.create(name="誤った歌手")
        w_song = self.make_song("曲A", wrong)
        d1, d2, d3 = date(2026, 8, 1), date(2026, 9, 1), date(2026, 10, 1)
        self.add_history(w_song, d1, 60)
        self.add_history(self.song, d2, 70)
        self.add_history(w_song, d3, 90)
        Rating.objects.bulk_create(
            [
                Rating(
                    user=self.user, song=w_song, score=90, karaoke_score=Decimal("85")
                ),
                Rating(user=self.user, song=self.song, score=70),
            ]
        )
        self.merge(wrong, choose="target")
        # カラオケは誤り側が残るが、履歴は好み度を残した正式側に従う
        self.assertEqual(self.rows(), [(d1, 60), (d2, 70)])
        self.assertEqual(Rating.objects.get().karaoke_score, Decimal("85"))

    def test_merge_when_only_wrong_side_is_rated(self):
        wrong = Artist.objects.create(name="誤った歌手")
        w_song = self.make_song("曲A", wrong)  # 重複する曲
        w_only = self.make_song("曲Z", wrong)  # 誤り側だけにある曲
        d1 = date(2026, 8, 1)
        self.add_history(w_song, d1, 60)
        self.add_history(w_only, d1, 50)
        Rating.objects.bulk_create(
            [
                Rating(user=self.user, song=w_song, score=60),
                Rating(user=self.user, song=w_only, score=50),
            ]
        )
        self.merge(wrong)
        self.assertEqual(self.rows(), [(d1, 60)])
        self.assertEqual(self.rows(w_only), [(d1, 50)])

    def test_merge_without_history_records_today(self):
        wrong = Artist.objects.create(name="誤った歌手")
        w_song = self.make_song("曲A", wrong)
        Rating.objects.bulk_create([Rating(user=self.user, song=w_song, score=60)])
        self.merge(wrong)
        self.assertEqual(self.rows(), [(TODAY, 60)])

    def test_record_rating_ignores_missing_id(self):
        record_rating(999999)
        self.assertEqual(RatingHistory.objects.count(), 0)


class ArtistRankHistoryTestCase(TestCase):
    """歌手ランキングの遷移（rank_history.py）。TOP2 で確認する。"""

    OCT, AUG1, AUG2, SEP = (
        date(2025, 10, 19),
        date(2026, 8, 13),
        date(2026, 8, 23),
        date(2026, 9, 13),
    )

    def setUp(self):
        self.user = User.objects.create_user("tester", password="x")
        self.region = MusicRegion.objects.create(code="jp", name="邦楽")
        self.a = Artist.objects.create(name="歌手A", region=self.region)
        self.b = Artist.objects.create(name="歌手B")

    def score(self, artist, title, history, is_cover=False, rated=True):
        """history: {日付: 点数}。最後の点数を今の採点にする（履歴はそのまま残す）"""
        song = Song.objects.create(
            title=title,
            format_title=title,
            artist=artist,
            credit=artist.ensure_primary_credit(),
            is_cover=is_cover,
        )
        RatingHistory.objects.bulk_create(
            [
                RatingHistory(user=self.user, song=song, date=d, score=v)
                for d, v in history.items()
            ]
        )
        if rated:
            last = history[max(history)]
            Rating.objects.bulk_create([Rating(user=self.user, song=song, score=last)])
        return song

    def ranks(self, **kwargs):
        result = artist_rank_history(self.user.id, 2, **kwargs)
        return {a["artist_name"]: a["ranks"] for a in result["artists"]}

    def test_monthly_ranks(self):
        self.score(self.a, "A1", {self.OCT: 90, self.AUG2: 95})
        self.score(self.a, "A2", {self.OCT: 80})
        self.score(self.a, "A3", {self.OCT: 10})  # 上位2曲に入らない
        self.score(self.b, "B1", {self.OCT: 100})
        self.score(self.b, "B2", {self.AUG1: 70, self.SEP: 90})
        result = artist_rank_history(self.user.id, 2)
        # 8月は最後の日だけを点にする。10月→8月は記録の無い期間
        self.assertEqual(result["dates"], [self.OCT, self.AUG2, self.SEP])
        self.assertEqual(result["breaks"], [False, True, False])
        self.assertEqual(
            [(a["artist_name"], a["ranks"], a["totals"]) for a in result["artists"]],
            [
                # 10月は1曲しか採点しておらず対象外
                ("歌手B", [None, 2, 1], [None, 170, 190]),
                ("歌手A", [1, 1, 2], [170, 175, 175]),
            ],
        )

    def test_yearly_ranks(self):
        self.score(self.a, "A1", {self.OCT: 90, self.AUG2: 95, self.SEP: 97})
        self.score(self.a, "A2", {date(2023, 5, 1): 80})
        result = artist_rank_history(self.user.id, 2, unit="year")
        # 年ごとに最後の日。2024年は記録が無いので線を切り、隣り合う年はつなぐ
        self.assertEqual(result["dates"], [date(2023, 5, 1), self.OCT, self.SEP])
        self.assertEqual(result["breaks"], [False, True, False])
        self.assertEqual(result["artists"][0]["totals"], [None, 170, 177])

    def test_ties_share_rank(self):
        c = Artist.objects.create(name="歌手C")
        for artist, points in ((self.a, 80), (self.b, 80), (c, 70)):
            self.score(artist, "1", {self.SEP: points})
            self.score(artist, "2", {self.SEP: points})
        self.assertEqual(
            self.ranks(), {"歌手A": [1], "歌手B": [1], "歌手C": [3]}
        )

    def test_cover_and_region(self):
        for artist in (self.a, self.b):
            self.score(artist, "1", {self.SEP: 80})
            self.score(artist, "2", {self.SEP: 80}, is_cover=artist is self.b)
        self.assertEqual(self.ranks(), {"歌手A": [1]})
        self.assertEqual(self.ranks(region_id=self.region.id), {"歌手A": [1]})
        self.assertEqual(self.ranks(region_id=self.region.id + 1), {})

    def test_removed_scores(self):
        self.score(self.a, "A1", {self.AUG1: 80})
        self.score(self.a, "A2", {self.AUG1: 80})
        self.score(self.b, "B1", {self.AUG1: 90})
        # 点数を消した日が分かる曲は、その日までは数える
        self.score(self.b, "B2", {self.AUG1: 90, self.SEP: None})
        self.assertEqual(self.ranks(), {"歌手A": [2, 1]})
        # 採点ごと削除されて日付が分からない曲は、過去も含めて数えない
        self.score(self.b, "B3", {self.AUG1: 90}, rated=False)
        self.assertEqual(self.ranks(), {"歌手A": [2, 1]})

    def test_latest_matches_current_ranking(self):
        for i, artist in enumerate((self.a, self.b)):
            for n in range(4):
                self.score(artist, str(n), {self.AUG1: 50 + n, self.SEP: 60 + n * i})
        current = {
            r["artist_id"]: (r["rank_2"], r["total_2"])
            for r in call_artist_top_n_multi(self.user.id, None, top_ns=[2])
        }
        result = artist_rank_history(self.user.id, 2)
        latest = {
            a["artist_id"]: (a["ranks"][-1], a["totals"][-1]) for a in result["artists"]
        }
        self.assertEqual(latest, current)

    def test_view(self):
        url = reverse("artist_rank_history")
        self.assertEqual(self.client.get(url).status_code, 302)  # 未ログイン
        self.client.force_login(self.user)
        self.assertContains(
            self.client.get(url, {"region_id": ""}), "表示できる履歴がありません"
        )
        for n in range(5):
            self.score(self.b, f"</script>{n}", {self.AUG1: 80, self.SEP: 90})
        res = self.client.get(url, {"region_id": "", "top_n": "5"})
        self.assertEqual(
            res.context["history"],
            {
                "dates": ["2026-08-13", "2026-09-13"],
                "breaks": [False, False],
                "artists": [
                    {
                        "id": self.b.id,
                        "name": "歌手B",
                        "ranks": [1, 1],
                        "totals": [400, 450],
                    }
                ],
            },
        )

    def test_view_user_and_unit(self):
        for n in range(5):
            self.score(self.b, str(n), {self.AUG1: 80, self.SEP: 90})
        viewer = User.objects.create_user("viewer", password="x")
        self.client.force_login(viewer)
        url = reverse("artist_rank_history")
        # 指定が無ければログインユーザー本人・月ごと
        res = self.client.get(url, {"region_id": ""})
        self.assertEqual(res.context["selected_user"], viewer)
        self.assertEqual(res.context["unit"], "month")
        self.assertEqual(res.context["history"]["artists"], [])

        res = self.client.get(
            url, {"region_id": "", "user": self.user.id, "unit": "year"}
        )
        self.assertEqual(res.context["history"]["dates"], ["2026-09-13"])
        self.assertEqual(res.context["history"]["artists"][0]["totals"], [450])

    def test_no_history(self):
        self.assertEqual(
            artist_rank_history(self.user.id, 2),
            {"dates": [], "breaks": [], "artists": []},
        )

    # ---- 曲ランキングの遷移
    def song_titles(self, **kwargs):
        _dates, songs = song_rank_history(self.user.id, **kwargs)
        titles = dict(Song.objects.values_list("id", "title"))
        return [(titles[s["song_id"]], s["ranks"], s["scores"]) for s in songs]

    def test_song_ranks(self):
        self.score(self.b, "b1", {self.OCT: 80})
        self.score(self.a, "a2", {self.OCT: 70, self.AUG1: 80})
        self.score(self.a, "a1", {self.AUG1: 80})
        self.score(self.a, "top", {self.SEP: 95})
        self.score(self.a, "cover", {self.OCT: 100}, is_cover=True)
        dates, _songs = song_rank_history(self.user.id)
        self.assertEqual(dates, [self.OCT, self.AUG1, self.SEP])
        self.assertEqual(
            self.song_titles(),
            [
                ("top", [None, None, 1], [None, None, 95]),
                # 同点は 歌手名 → 曲名 の順。上の曲が増えると、点数が同じでも下がる
                ("a1", [None, 1, 2], [None, 80, 80]),
                ("a2", [2, 1, 2], [70, 80, 80]),
                ("b1", [1, 1, 2], [80, 80, 80]),
            ],
        )
        self.assertEqual(len(self.song_titles(region_id=self.region.id)), 3)

    def test_song_view_filtered_by_artist(self):
        self.score(self.b, "b1", {self.SEP: 99})
        self.score(self.a, "a1", {self.SEP: 80})
        self.score(self.a, "a2", {self.SEP: 90})
        self.client.force_login(self.user)
        url = reverse("song_rank_history")
        # 地域の指定（既定値も含む）は見ず、その歌手の中での順位にする
        res = self.client.get(url, {"artist": self.a.id, "region_id": "999"})
        self.assertEqual(
            [(r["song"].title, r["cells"][-1]["rank"]) for r in res.context["rows"]],
            [("a2", 1), ("a1", 2)],
        )
        self.assertEqual(self.client.get(url, {"artist": "0"}).status_code, 404)

    def test_song_order_matches_song_ranking(self):
        for title in ("ぶ", "ア", "い", "亜", "B", "a", "1"):
            self.score(self.b, title, {self.SEP: 80})
            self.score(self.a, title, {self.SEP: 80})
        _dates, songs = song_rank_history(self.user.id)
        self.assertEqual(
            [(s["song_id"], s["ranks"][-1]) for s in songs],
            [
                (r["song_id"], r["display_rank"])
                for r in call_song_ranking(self.user.id, None)
            ],
        )

    def test_song_view(self):
        self.score(self.a, "<b>変化あり</b>", {self.AUG1: 70, self.SEP: 80})
        for n in range(3):
            self.score(self.a, f"変化なし{n}", {self.AUG1: 90 - n})
        self.client.force_login(self.user)
        url = reverse("song_rank_history")
        with patch("songs.views.SONG_RANKING_PAGE_SIZE", 3):
            res = self.client.get(url, {"region_id": ""})
            self.assertContains(res, "26/08")
            self.assertEqual(len(res.context["rows"]), 3)
            self.assertEqual(res.context["remaining_count"], 1)
            more = self.client.get(
                reverse("song_rank_history_rows"), {"region_id": "", "offset": 3}
            ).json()
        self.assertEqual((more["loaded_count"], more["remaining_count"]), (4, 0))
        self.assertIn("&lt;b&gt;変化あり", more["html"])

        res = self.client.get(url, {"region_id": "", "changed": "1", "unit": "month"})
        self.assertEqual([r["song"].title for r in res.context["rows"]], ["<b>変化あり</b>"])
        # 年ごとでは1列しか無く、変化は見えない
        res = self.client.get(url, {"region_id": "", "changed": "1", "unit": "year"})
        self.assertContains(res, "点数が変わった曲はありません")

class SongMergeTestCase(TestCase):
    """同じ歌手の中での曲の統合（誤表記の曲を正表記の曲にまとめる）。"""

    def setUp(self):
        patcher = patch("django.utils.timezone.now", return_value=NOW)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.admin = User.objects.create_superuser("admin", password="x")
        self.other = User.objects.create_user("other", password="x")
        self.artist = Artist.objects.create(name="因幡晃")
        credit = self.artist.ensure_primary_credit()
        self.target = Song.objects.create(
            title="わかって下さい", artist=self.artist, credit=credit, year=1976
        )
        self.wrong = Song.objects.create(
            title="わかってください",
            artist=self.artist,
            credit=credit,
            lyricist="因幡晃",
            year=1977,
        )
        self.client.force_login(self.admin)

    def rate(self, user, song, when, score=None, karaoke=None):
        r = Rating.objects.create(
            user=user, song=song, score=score, karaoke_score=karaoke
        )
        Rating.objects.filter(pk=r.pk).update(updated_at=when)
        return r

    def page(self, wrong=None, target=None):
        res = self.client.get(
            reverse("song_merge"),
            {
                "artist": f"#{self.artist.pk}",
                "wrong": (wrong or self.wrong).pk,
                "target": (target or self.target).pk,
            },
        )
        self.assertEqual(res.status_code, 200)
        return res

    def post(self, plan, **choices):
        return self.client.post(
            reverse("song_merge"),
            {
                "wrong_id": self.wrong.pk,
                "target_id": self.target.pk,
                "signature": plan["signature"],
                **choices,
            },
            follow=True,
        )

    def test_newer_score_is_preselected_and_kept(self):
        old = NOW - timedelta(days=30)
        self.rate(self.admin, self.target, old, score=60, karaoke=Decimal("80.000"))
        w = self.rate(self.admin, self.wrong, NOW, score=90)
        # 正表記側にだけ採点しているユーザーは何も変わらない
        self.rate(self.other, self.target, old, score=50)

        res = self.page()
        html = res.content.decode()
        self.assertIn("2026/12/27 12:00", html)  # 誤表記側の更新日時
        self.assertIn("2026/11/27 12:00", html)  # 正表記側の更新日時
        self.assertRegex(html, r'value="wrong" required\s+checked')
        # 年は正表記側を残す。作詞は空欄なので誤表記側で埋める
        self.assertIn("年は正表記側の「1976」を残します", html)

        res = self.post(res.context["plan"], **{f"score_{w.pk}": "wrong"})
        self.assertContains(res, "に統合しました")

        self.assertFalse(Song.objects.filter(pk=self.wrong.pk).exists())
        r = Rating.objects.get(user=self.admin, song=self.target)
        self.assertEqual(
            (r.score, r.karaoke_score, r.updated_at), (90, Decimal("80.000"), NOW)
        )
        self.assertEqual(Rating.objects.get(user=self.other).score, 50)
        self.target.refresh_from_db()
        self.assertEqual((self.target.lyricist, self.target.year), ("因幡晃", 1976))
        self.assertEqual(
            list(
                RatingHistory.objects.filter(user=self.admin).values_list(
                    "song_id", "score"
                )
            ),
            [(self.target.pk, 90)],
        )

    def test_rating_only_on_wrong_moves(self):
        w = self.rate(self.admin, self.wrong, NOW - timedelta(days=3), score=70)
        plan = build_song_plan(self.wrong, self.target)
        self.assertEqual(plan["choice_count"], 0)
        merge_songs(
            self.wrong.pk, self.target.pk, signature=plan["signature"], choices={}
        )
        r = Rating.objects.get(pk=w.pk)
        self.assertEqual((r.song_id, r.score), (self.target.pk, 70))
        self.assertEqual(r.updated_at, NOW - timedelta(days=3))

    def test_choose_older(self):
        self.rate(self.admin, self.target, NOW - timedelta(days=1), score=60)
        w = self.rate(self.admin, self.wrong, NOW, score=90)
        self.post(
            build_song_plan(self.wrong, self.target), **{f"score_{w.pk}": "target"}
        )
        self.assertEqual(Rating.objects.get(user=self.admin).score, 60)

    def test_stale_or_invalid_changes_nothing(self):
        self.rate(self.admin, self.target, NOW, score=60)
        w = self.rate(self.admin, self.wrong, NOW, score=90)
        plan = build_song_plan(self.wrong, self.target)
        Rating.objects.filter(pk=w.pk).update(score=91)
        res = self.post(plan, **{f"score_{w.pk}": "wrong"})
        self.assertContains(res, "データが変わりました")
        self.assertTrue(Song.objects.filter(pk=self.wrong.pk).exists())

        res = self.post(build_song_plan(self.wrong, self.target))  # 選択なし
        self.assertContains(res, "選ばれていません")
        self.assertEqual(Rating.objects.count(), 2)

        res = self.page(wrong=self.target)
        self.assertContains(res, "同じ曲が選ばれています")
        other = Artist.objects.create(name="別の歌手")
        song = Song.objects.create(
            title="x", artist=other, credit=other.ensure_primary_credit()
        )
        with self.assertRaises(MergeError):
            build_song_plan(song, self.target)

    def test_page_access(self):
        self.assertEqual(self.client.get(reverse("song_merge")).status_code, 200)
        res = self.client.get(reverse("song_merge"), {"artist": "因幡晃", "wrong": "abc"})
        self.assertEqual(res.status_code, 200)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(reverse("song_merge")).status_code, 302)

class CreatorRenameTestCase(TestCase):
    """作詞・作曲の表記統一（完全一致の値を書き換える）。"""

    def setUp(self):
        self.admin = User.objects.create_superuser("admin", password="x")
        self.client.force_login(self.admin)
        artist = Artist.objects.create(name="かぐや姫")
        credit = artist.ensure_primary_credit()

        def make(title, lyricist=None, composer=None):
            return Song.objects.create(
                title=title, artist=artist, credit=credit,
                lyricist=lyricist, composer=composer,
            )

        self.a = make("神田川", lyricist="喜多条忠", composer="南こうせつ")
        self.b = make("曲B", lyricist="喜多條忠", composer="喜多条忠")
        self.c = make("曲C", lyricist="喜多条忠・吉田拓郎")  # 連名は対象外
        self.url = reverse("creator_rename")

    def values(self):
        return {
            s.title: (s.lyricist, s.composer)
            for s in Song.objects.order_by("title")
        }

    def test_preview_then_update(self):
        q = {"wrong": "喜多条忠", "correct": "喜多條忠", "lyricist": 1, "composer": 1}
        res = self.client.get(self.url, q)
        self.assertEqual(res.context["expected"], f"{self.a.pk},{self.b.pk}")
        self.assertEqual(res.context["partial"], 1)
        self.assertEqual(self.values()["神田川"][0], "喜多条忠")  # 確認だけでは変わらない

        res = self.client.post(self.url, {**q, "expected": res.context["expected"]}, follow=True)
        self.assertContains(res, "作詞1曲、作曲1曲")
        self.assertEqual(
            self.values(),
            {
                "神田川": ("喜多條忠", "南こうせつ"),
                "曲B": ("喜多條忠", "喜多條忠"),
                "曲C": ("喜多条忠・吉田拓郎", None),
            },
        )

    def test_lyricist_only_and_stale(self):
        q = {"wrong": "喜多条忠", "correct": "喜多條忠", "lyricist": 1}
        expected = self.client.get(self.url, q).context["expected"]
        self.assertEqual(expected, str(self.a.pk))
        Song.objects.filter(pk=self.b.pk).update(lyricist="喜多条忠")
        res = self.client.post(self.url, {**q, "expected": expected}, follow=True)
        self.assertContains(res, "対象が変わりました")
        self.assertEqual(self.values()["神田川"][0], "喜多条忠")

    def test_page_and_errors(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        res = self.client.get(self.url, {"wrong": "x", "correct": "x", "lyricist": 1})
        self.assertContains(res, "同じです")


class TieupTestCase(TestCase):
    """曲のタイアップ（Work / SongTieup）。"""

    def setUp(self):
        self.user = User.objects.create_superuser("admin", password="x")
        self.artist = Artist.objects.create(name="歌手")
        self.song = self.make_song("曲A")
        self.client.force_login(self.user)

    def make_song(self, title, artist=None):
        artist = artist or self.artist
        return Song.objects.create(
            title=title, artist=artist, credit=artist.ensure_primary_credit()
        )

    def save(self, status=200, **params):
        data = {
            "song_id": self.song.pk,
            "category": "anime",
            "title": "作品ABC",
            "usage": "op",
            "note": "",
            **params,
        }
        res = self.client.post(reverse("save_tieup"), data)
        self.assertEqual(res.status_code, status, res.content.decode())
        return res.json()

    def labels(self, song):
        return [str(t) for t in song.tieups.select_related("work")]

    def test_add_reuses_work_and_rejects_duplicate(self):
        self.save(note="第2期")
        self.save(title="作品ａｂｃ", usage="ed")  # 全角・小文字でも同じ作品
        self.save(category="drama", usage="other")
        self.assertEqual(
            self.labels(self.song),
            ["アニメ『作品ABC』OP（第2期）", "アニメ『作品ABC』ED", "ドラマ『作品ABC』"],
        )
        self.assertEqual(Work.objects.count(), 2)
        self.assertIn("既に登録", self.save(status=400)["error"])

    def test_invalid_input_changes_nothing(self):
        for params in (
            {"title": " "},
            {"title": "あ" * 201},
            {"note": "あ" * 201},
            {"category": "x"},
            {"usage": "x"},
        ):
            self.save(status=400, **params)
        self.save(status=404, song_id="")
        self.save(status=404, tieup_id="999")
        self.assertFalse(Work.objects.exists())

    def test_edit_and_delete_remove_unused_work(self):
        tieup = self.save(title="打ち間違い")["tieups"][0]
        rows = self.save(tieup_id=tieup["id"], title="正しい名前")["tieups"]
        self.assertEqual([r["label"] for r in rows], ["アニメ『正しい名前』OP"])
        self.assertEqual(Work.objects.get().title, "正しい名前")

        other = self.make_song("曲B")
        self.save(song_id=other.pk, title="正しい名前")
        url = reverse("delete_tieup")
        self.client.post(url, {"tieup_id": tieup["id"]})
        self.assertTrue(Work.objects.exists())  # 曲Bがまだ使っている
        self.client.post(url, {"tieup_id": other.tieups.get().pk})
        self.assertFalse(Work.objects.exists())

    def test_suggestions(self):
        self.save()
        url = reverse("work_suggestions")
        res = self.client.get(url, {"category": "anime", "q": "ａｂ"})
        self.assertEqual(res.json()["titles"], ["作品ABC"])
        res = self.client.get(url, {"category": "drama", "q": "ab"})
        self.assertEqual(res.json()["titles"], [])

    def test_song_list_page(self):
        self.save(title="</script>")
        url = reverse("artist_songs", args=[self.artist.pk])
        with CaptureQueriesContext(connection) as ctx:
            res = self.client.get(url)
            query_count = len(ctx)
        self.assertEqual(
            res.context["tieups"][self.song.pk][0]["label"], "アニメ『</script>』OP"
        )
        self.assertNotContains(res, "『</script>』")

        for i in range(3):  # 曲が増えてもクエリ数は変わらない
            self.save(song_id=self.make_song(f"追加{i}").pk, title=f"作品{i}")
        with self.assertNumQueries(query_count):
            self.client.get(url)

    def test_song_merge_keeps_tieups(self):
        wrong = self.make_song("曲Ａ誤")
        self.save(note="第1期")
        self.save(song_id=wrong.pk, note="第2期")
        self.save(song_id=wrong.pk, title="別作品", usage="insert")
        res = self.client.get(
            reverse("song_merge"),
            {
                "artist": f"#{self.artist.pk}",
                "wrong": wrong.pk,
                "target": self.song.pk,
            },
        )
        self.assertContains(res, "アニメ『別作品』挿入歌")
        merge_songs(
            wrong.pk,
            self.song.pk,
            signature=res.context["plan"]["signature"],
            choices={},
        )
        self.assertCountEqual(
            self.labels(self.song),
            ["アニメ『作品ABC』OP（第1期／第2期）", "アニメ『別作品』挿入歌"],
        )

    def test_artist_merge_keeps_tieups(self):
        wrong_artist = Artist.objects.create(name="誤った歌手")
        same = self.make_song("曲A", wrong_artist)  # 正式側にもある曲
        moved = self.make_song("曲C", wrong_artist)
        self.save(song_id=same.pk)
        self.save(song_id=moved.pk, usage="ed")
        plan = build_plan(wrong_artist, self.artist)
        merge_artists(
            wrong_artist.pk, self.artist.pk, signature=plan["signature"], choices={}
        )
        self.assertEqual(self.labels(self.song), ["アニメ『作品ABC』OP"])
        self.assertEqual(self.labels(moved), ["アニメ『作品ABC』ED"])

    def test_song_ranking_shows_tieups(self):
        Song.objects.filter(pk=self.song.pk).update(is_cover=False)
        Rating.objects.create(
            user=self.user, song=self.song, score=90, karaoke_score=90
        )
        self.save(note="第2期")
        for name in ("song_ranking", "song_ranking_rows"):
            for karaoke in ("", "1"):
                with self.subTest(name, karaoke=karaoke):
                    res = self.client.get(
                        reverse(name), {"region_id": "", "karaoke": karaoke}
                    )
                    html = res.content.decode()
                    if name == "song_ranking_rows":
                        html = res.json()["html"]
                    self.assertIn("アニメ『作品ABC』OP（第2期）", html)
                    self.assertIn(
                        reverse("work_songs", args=[Work.objects.get().pk]), html
                    )

    def test_work_pages(self):
        other = self.make_song("曲B")
        Song.objects.filter(pk=other.pk).update(is_cover=True)
        Rating.objects.create(user=self.user, song=other, score=90)
        self.save(note="第1期")
        self.save(usage="insert")
        self.save(song_id=other.pk, usage="ed")
        self.save(category="drama", title="別作品")

        url = reverse("work_list")
        works = self.client.get(url).context["works"]
        self.assertEqual(
            {w.title: w.song_count for w in works}, {"作品ABC": 2, "別作品": 1}
        )
        for params in ({"q": "ａｂｃ"}, {"category": "anime"}):
            works = self.client.get(url, params).context["works"]
            self.assertEqual([w.title for w in works], ["作品ABC"])

        work = Work.objects.get(title="作品ABC")
        res = self.client.get(reverse("work_songs", args=[work.pk]))
        self.assertEqual(
            [(s.rank, s.title, s.usages) for s in res.context["songs"]],
            [(1, "曲B", ["ED"]), (2, "曲A", ["OP（第1期）", "挿入歌"])],
        )
        viewer = User.objects.create_user("viewer", password="x")
        res = self.client.get(
            reverse("work_songs", args=[work.pk]), {"user": viewer.pk}
        )
        self.assertFalse(res.context["is_own_page"])
        self.assertEqual(
            self.client.get(reverse("work_songs", args=[999])).status_code, 404
        )

    def test_api_and_admin(self):
        self.save(note="第2期")
        token = Token.objects.create(user=self.user)
        auth = {"HTTP_AUTHORIZATION": f"Token {token.key}"}
        work = Work.objects.get()
        self.assertEqual(
            self.client.get("/api/works/", **auth).json(),
            [
                {
                    "id": work.pk,
                    "category": "anime",
                    "title": "作品ABC",
                    "format_title": "作品abc",
                }
            ],
        )
        self.assertEqual(
            self.client.get("/api/song_tieups/", **auth).json(),
            [
                {
                    "song_id": self.song.pk,
                    "work_id": work.pk,
                    "usage": "op",
                    "note": "第2期",
                }
            ],
        )
        for name, args in (
            ("songs_work_changelist", []),
            ("songs_work_change", [work.pk]),
            ("songs_songtieup_changelist", []),
            ("songs_song_change", [self.song.pk]),
        ):
            res = self.client.get(reverse(f"admin:{name}", args=args))
            self.assertEqual(res.status_code, 200, name)


class CsvImportTestCase(TestCase):
    """曲追加画面のCSVインポート。"""

    def setUp(self):
        self.client.force_login(User.objects.create_user("tester", password="x"))
        self.jp = MusicRegion.objects.create(code="JP", name="邦楽")
        self.en = MusicRegion.objects.create(code="EN", name="洋楽")
        self.artist = Artist.objects.create(name="サザン", region=self.jp)
        self.credit = self.artist.resolve_credit("桑田佳祐")
        self.full = self.make_song("完成", lyricist="作詞A", composer="作曲A", year=1980)
        self.partial = self.make_song("途中", lyricist="作詞B", is_cover=True)

    def make_song(self, title, **values):
        return Song.objects.create(
            title=title,
            artist=self.artist,
            credit=self.artist.ensure_primary_credit(),
            **values,
        )

    def preview(self, text, encoding="utf-8"):
        res = self.client.post(
            reverse("csv_import_preview"),
            {"csv_file": SimpleUploadedFile("a.csv", text.encode(encoding))},
        )
        self.assertEqual(res.status_code, 200, res.content.decode())
        return res.context["rows"]

    def save(self, **row):
        res = self.client.post(
            reverse("csv_import_save"), {"rows": [row]}, content_type="application/json"
        )
        self.assertEqual(res.status_code, 200)
        return res.json()["results"][0]

    def test_page_has_csv_mode(self):
        res = self.client.get(reverse("bulk_add_songs"), {"mode": "csv"})
        self.assertContains(res, 'value="csv" checked')

    def test_preview_matches_registered(self):
        rows = self.preview(
            "year,Song,Artist,region,is_cover\n"  # 順不同・一部の列だけ
            "1999,完成,サザン,,\n"
            "2001,途中,サザン,JP,0\n"
            "2002,新曲,サザン,洋楽,1\n"
            "2003,曲,新人,洋楽,\n",
            encoding="cp932",
        )
        self.assertEqual([r["checked"] for r in rows], [False, True, True, True])
        self.assertEqual(
            [r["song"] for r in rows], [self.full, self.partial, None, None]
        )
        # CSVにある値が優先。空欄は現在の値で埋める
        self.assertEqual(
            rows[0]["values"],
            # is_cover は未判定（NULL）のまま
            {"lyricist": "作詞A", "composer": "作曲A", "year": "1999", "is_cover": ""},
        )
        self.assertEqual(rows[1]["values"]["lyricist"], "作詞B")
        self.assertEqual(rows[1]["values"]["is_cover"], "0")
        self.assertEqual(rows[1]["current"]["is_cover"], "1")
        self.assertEqual(rows[2]["artist"], self.artist)
        self.assertIn("登録済みの地域", rows[2]["notes"][0])
        self.assertIsNone(rows[3]["artist"])
        self.assertEqual(rows[3]["region"], self.en)
        self.assertEqual(rows[3]["values"]["is_cover"], "0")

    def test_preview_name_variants(self):
        self.make_song("さくら ABC")
        rows = self.preview("Artist,Song\n桑田佳祐,サクラ　ａｂｃ\n")
        self.assertEqual(rows[0]["artist"], self.artist)
        self.assertEqual(rows[0]["song"].title, "さくら ABC")

    def test_preview_problem_rows(self):
        Artist.objects.create(name="同名", region=self.jp)
        Artist.objects.create(name="同名", region=self.en)
        rows = self.preview(
            "Artist,Song,region,year,is_cover\n"
            ",曲,,,\n"
            "同名,曲,,,\n"
            "同名,曲,EN,,\n"
            "新人,曲,火星,昔,たぶん\n"
            "新人,曲,,,\n"
            ",,,,\n"
        )
        self.assertEqual(len(rows), 5)
        self.assertEqual([bool(r["error"]) for r in rows], [True, True, False, False, False])
        self.assertEqual(rows[2]["artist"].region, self.en)
        self.assertEqual(len(rows[3]["notes"]), 3)
        self.assertEqual(rows[4]["notes"], ["5行目と同じ曲です"])
        self.assertEqual([r["checked"] for r in rows], [False, False, True, True, False])

    def test_preview_rejects_bad_file(self):
        url = reverse("csv_import_preview")
        for body in (b"", b"Artist,lyricist\na,b\n", b"Artist,Song\n"):
            res = self.client.post(url, {"csv_file": SimpleUploadedFile("a.csv", body)})
            self.assertEqual(res.status_code, 400, body)
            self.assertTrue(res.json()["error"])

    def test_save_creates_and_updates(self):
        new = {"artist": "新人", "title": "曲", "region_id": self.en.pk, "is_cover": "1"}
        self.assertEqual(self.save(**new, year="2000")["status"], "created")
        song = Song.objects.get(title="曲")
        self.assertEqual(
            (song.artist.region, song.credit.name, song.is_cover, song.year, song.lyricist),
            (self.en, "新人", True, 2000, None),
        )
        # 同じ曲をもう一度「新規」で送っても上書きしない
        self.assertEqual(self.save(**new, year="2020")["status"], "error")
        song.refresh_from_db()
        self.assertEqual(song.year, 2000)

        # 登録済みの曲は、空欄も含めて画面の値で上書きする
        result = self.save(
            artist="サザン", title="完成", artist_id=self.artist.pk, song_id=self.full.pk,
            lyricist="", composer="作曲Z", year="1981", is_cover="0",
        )
        self.assertEqual(result["status"], "updated")
        self.full.refresh_from_db()
        self.assertEqual(
            (self.full.lyricist, self.full.composer, self.full.year, self.full.is_cover),
            (None, "作曲Z", 1981, False),
        )

    def test_save_uses_credit_name(self):
        self.save(artist="桑田佳祐", title="波乗り", artist_id=self.artist.pk, is_cover="0")
        self.assertEqual(Song.objects.get(title="波乗り").credit, self.credit)

    def test_save_rejects_invalid_row(self):
        count = Song.objects.count()
        for bad in (
            {"artist": "新人", "title": "曲"},  # 地域なし
            {"artist": "", "title": "曲", "region_id": self.jp.pk},
            {"artist": "新人", "title": "曲", "region_id": self.jp.pk, "year": "昔"},
            {"artist": "サザン", "title": "完成", "song_id": 999999},
        ):
            self.assertEqual(self.save(**bad)["status"], "error", bad)
        self.assertEqual(Song.objects.count(), count)
        self.assertFalse(Artist.objects.filter(name="新人").exists())

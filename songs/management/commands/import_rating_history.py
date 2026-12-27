"""
過去の採点の履歴を、CSVから RatingHistory に取り込む。

CSVは tools/import/build_rating_history_csv.py で作る
（列: date,user_id,song_id,score。score が空欄の行は、採点が無くなったことを表す）。

- 同じユーザー・曲・日付の履歴が既にある行は取り込まない（既存の履歴は変えない）。
  何度実行しても重複しない
- 今のDBに無いユーザー・曲の行は飛ばす（統合や削除で無くなった曲など）

使い方:
    python manage.py import_rating_history logs/rating_history.csv --dry-run
    python manage.py import_rating_history logs/rating_history.csv
"""

import csv
from collections import Counter
from datetime import date

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from songs.models import RatingHistory, Song

COLUMNS = ["date", "user_id", "song_id", "score"]


def read_csv(path):
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            if reader.fieldnames != COLUMNS:
                raise CommandError(f"列が {','.join(COLUMNS)} ではありません")
            for row in reader:
                try:
                    score = int(row["score"]) if row["score"] else None
                    if score is not None and not 0 <= score <= 100:
                        raise ValueError("score は 0〜100")
                    yield (
                        date.fromisoformat(row["date"]),
                        int(row["user_id"]),
                        int(row["song_id"]),
                        score,
                    )
                except (TypeError, ValueError) as e:
                    raise CommandError(f"{reader.line_num} 行目が不正です: {e}")
    except OSError as e:
        raise CommandError(f"CSVを開けません: {e}")


class Command(BaseCommand):
    help = "過去の採点の履歴をCSVから取り込む"

    def add_arguments(self, parser):
        parser.add_argument("csv_path")
        parser.add_argument(
            "--dry-run", action="store_true", help="件数を表示するだけで登録しない"
        )

    @transaction.atomic
    def handle(self, *args, **options):
        user_ids = set(User.objects.values_list("id", flat=True))
        song_ids = set(Song.objects.values_list("id", flat=True))
        existing = set(RatingHistory.objects.values_list("user_id", "song_id", "date"))

        new_rows = []
        per_day = Counter()
        no_user = no_song = known = 0
        for day, user_id, song_id, score in read_csv(options["csv_path"]):
            if user_id not in user_ids:
                no_user += 1
            elif song_id not in song_ids:
                no_song += 1
            elif (user_id, song_id, day) in existing:
                known += 1
            else:
                per_day[day] += 1
                new_rows.append(
                    RatingHistory(
                        user_id=user_id, song_id=song_id, date=day, score=score
                    )
                )

        if not options["dry_run"]:
            RatingHistory.objects.bulk_create(new_rows, batch_size=500)

        for day in sorted(per_day):
            self.stdout.write(f"  {day}: {per_day[day]} 件")
        prefix = "[dry-run] " if options["dry_run"] else ""
        self.stdout.write(
            f"{prefix}取り込み {len(new_rows)} 件 / 登録済み {known} / "
            f"ユーザーなし {no_user} / 曲なし {no_song}"
        )

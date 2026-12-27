"""
今の好み度を、今日の履歴（RatingHistory）として登録する。カラオケ採点は対象外。

日付を Rating.updated_at にしないのは、更新したことのある曲が、更新前の日付では
「未採点」に見えてしまうため。実行日なら、その日の全採点が揃った状態から始まる。

履歴機能を入れた直後に1回だけ実行する。Webアプリを再読み込みした「後」に
実行すること（先に実行すると、再読み込みまでに保存された採点が漏れる）。

直近の履歴と点数が違う採点だけを登録するので、何度実行しても重複しない。

使い方:
    python manage.py init_rating_history --dry-run   # 件数の確認だけ
    python manage.py init_rating_history
"""

from django.core.management.base import BaseCommand
from django.utils import timezone

from songs.models import Rating, RatingHistory
from songs.rating_history import record_rating


class Command(BaseCommand):
    help = "今の好み度を今日の履歴として登録する（履歴機能の導入時に1回実行）"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="件数を表示するだけで登録しない"
        )

    def handle(self, *args, **options):
        today = timezone.localdate()

        # 日付の昇順に読むので、同じ曲は新しい履歴で上書きされて最後の1件が残る
        latest = {}
        for user_id, song_id, score in (
            RatingHistory.objects.order_by("date")
            .values_list("user_id", "song_id", "score")
            .iterator()
        ):
            latest[user_id, song_id] = score

        new_rows, changed = [], []
        total = same = empty = 0
        for pk, user_id, song_id, score in Rating.objects.values_list(
            "pk", "user_id", "song_id", "score"
        ).iterator():
            total += 1
            key = (user_id, song_id)
            if key not in latest:
                if score is None:
                    empty += 1
                    continue
                new_rows.append(
                    RatingHistory(
                        user_id=user_id,
                        song_id=song_id,
                        date=today,
                        score=score,
                    )
                )
            elif latest[key] == score:
                same += 1
            else:
                changed.append(pk)

        if not options["dry_run"]:
            # 実行中に画面から採点された曲は、シグナルが入れた新しい値を残す
            RatingHistory.objects.bulk_create(
                new_rows, batch_size=500, ignore_conflicts=True
            )
            for pk in changed:
                record_rating(pk)

        prefix = "[dry-run] " if options["dry_run"] else ""
        self.stdout.write(
            f"{prefix}{today} 採点 {total} 件: 新規 {len(new_rows)} / "
            f"変更 {len(changed)} / 登録済み {same} / 好み度なし {empty}"
        )

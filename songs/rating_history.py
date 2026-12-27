"""
好み度（Rating.score）の履歴（RatingHistory）の書き込み。
カラオケ採点（Rating.karaoke_score）の履歴は残さない。

Rating は最新値だけを持ち、点数が変わるたびにその日の値を RatingHistory に残す。
歌手ランキングの遷移は、この履歴から各時点の順位を計算して出す。

- 通常の採点（画面・API・admin）は signals.py の post_save から record_rating() が呼ばれる
- QuerySet.update() と bulk_create() ではシグナルが飛ばない。Rating をそれらで
  書き換える処理を足すときは、record_rating() を自分で呼ぶこと
"""

from django.utils import timezone

from .models import Rating, RatingHistory


def record_rating(rating_id):
    """
    今の好み度を、今日（日本時間）の履歴として残す。

    - 直近の履歴と同じ点数なら何もしない（保存し直しや、カラオケだけの更新は残さない）
    - 今日の履歴が既にあれば上書きする（1日1行）
    """
    row = (
        Rating.objects.filter(pk=rating_id)
        .values("user_id", "song_id", "score")
        .first()
    )
    if row is None:
        return

    latest = (
        RatingHistory.objects.filter(user_id=row["user_id"], song_id=row["song_id"])
        .order_by("-date")
        .first()
    )
    if row["score"] == (latest.score if latest else None):
        return

    RatingHistory.objects.update_or_create(
        user_id=row["user_id"],
        song_id=row["song_id"],
        date=timezone.localdate(),
        defaults={"score": row["score"]},
    )


def merge_song_history(user_id, wrong_song_id, target_song_id, keep_wrong):
    """
    歌手統合で1曲にまとめる2曲の履歴を、正式側（target）の1本にまとめる。

    keep_wrong: 誤り側の点数を残すなら True。
    点数を残した側の履歴を使う。残した側にまだ点数が無い時期は、もう片方の点数で
    補う（先に誤った表記で採点していた期間を失わないため）。
    """
    first, second = target_song_id, wrong_song_id
    if keep_wrong:
        first, second = second, first

    rows = RatingHistory.objects.filter(user_id=user_id, song_id__in=[first, second])
    by_date = {}
    for h in rows:
        by_date.setdefault(h.date, {})[h.song_id] = h.score

    current = {first: None, second: None}
    merged = []
    previous = None
    for date in sorted(by_date):
        current.update(by_date[date])
        score = current[first] if current[first] is not None else current[second]
        if score != previous:
            merged.append(
                RatingHistory(
                    user_id=user_id, song_id=target_song_id, date=date, score=score
                )
            )
            previous = score

    rows.delete()
    RatingHistory.objects.bulk_create(merged)

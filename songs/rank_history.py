"""
歌手ランキング・曲ランキングの遷移の計算。

好み度の履歴（RatingHistory）を日付順に1回だけ読み、採点の状態を更新しながら、
月ごと（または年ごと）に、その時点の順位を出す。順位の決め方は、歌手は歌手TOP / 歌手ランク
（services.call_artist_top_n_multi）、曲は全曲TOP（services.call_song_ranking）と同じ。

歌手:
  - 歌手ごとに好み度の上位N曲を合計し、多い順に並べる（同点は同順位、次は飛ばす）
  - 採点済みの曲がN曲に満たない歌手は対象外
  - カバー曲は除く
曲:
  - 好み度の高い順に並べる（同点は同順位、次は飛ばす）。カバー曲は除く

歌手・地域・カバー曲の区分は履歴を持っていないので、過去の時点も今の登録内容で計算する。
"""

from collections import defaultdict
from heapq import nlargest

from django.db.models.functions import Upper

from .models import Rating, RatingHistory, Song

# 集計の単位: (日付 → 通し番号, 線を切る基準)
# 記録の無い月・年がこの数以上続いたら、間の順位は分からないとみなして線を切る
UNITS = {
    "month": (lambda d: d.year * 12 + d.month, 3),
    "year": (lambda d: d.year, 1),
}


def _point_dates(user_id, index):
    """点にする日付。月（年）ごとに、履歴のある最後の日。"""
    last_of_period = {}
    for d in (
        RatingHistory.objects.filter(user_id=user_id)
        .order_by("date")
        .values_list("date", flat=True)
        .distinct()
    ):
        last_of_period[index(d)] = d
    return list(last_of_period.values())


def _load_changes(user_id, region_id=None, artist_id=None):
    """
    順位の計算に使う履歴を日付順に返す。
    [(date, artist_id, artist_name, song_id, score)]
    """
    filters = {"user_id": user_id, "song__is_cover": False}
    if region_id:
        filters["song__artist__region_id"] = int(region_id)
    if artist_id:
        filters["song__artist_id"] = artist_id
    rows = list(
        RatingHistory.objects.filter(**filters)
        .order_by("date")
        .values_list(
            "date", "song__artist_id", "song__artist__name", "song_id", "score"
        )
    )

    # 採点を削除しても履歴は残る。いつ削除したかは分からないので、今は採点が無いのに
    # 履歴では点数が残っている曲は、過去の時点も含めて除く（今のランキングと揃える）
    rated = set(
        Rating.objects.filter(user_id=user_id, score__isnull=False).values_list(
            "song_id", flat=True
        )
    )
    last_score = {song_id: score for _d, _a, _n, song_id, score in rows}
    deleted = {s for s, v in last_score.items() if v is not None and s not in rated}
    return [r for r in rows if r[3] not in deleted]


def _ranks(totals):
    """{id: 点数} → {id: 順位}。同点は同順位で、次の順位は飛ばす。"""
    ranks = {}
    previous = rank = None
    ordered = sorted(totals.items(), key=lambda item: -item[1])
    for i, (key, total) in enumerate(ordered, start=1):
        if total != previous:
            rank, previous = i, total
        ranks[key] = rank
    return ranks


def artist_rank_history(user_id, top_n, region_id=None, unit="month"):
    """
    歌手ランキング（TOP{top_n}）の遷移を、月ごと（unit="year" なら年ごと）に返す。
    対象は、最新時点でランキングに入っている歌手すべて。

    戻り値:
      {
        "dates": [date, ...],     # 点にする日付（古い順）
        "breaks": [bool, ...],    # True なら、1つ前の点との間は記録が無い
        "artists": [              # 最新の順位順
          {"artist_id", "artist_name",
           "ranks":  [int or None, ...],   # dates と同じ並び。None は対象外の時点
           "totals": [int or None, ...]},
        ],
      }
    """
    index, gap = UNITS[unit]
    dates = _point_dates(user_id, index)
    breaks = [False] + [
        index(cur) - index(prev) > gap
        for prev, cur in zip(dates, dates[1:])
    ]
    if not dates:
        return {"dates": [], "breaks": [], "artists": []}

    changes = _load_changes(user_id, region_id)
    names = {}
    scores = defaultdict(dict)  # artist_id → {song_id: score}
    totals = {}  # 対象の歌手だけの合計点
    snapshots = []  # dates と同じ並びの (順位, 合計点)

    pos = 0
    for point in dates:
        touched = set()
        while pos < len(changes) and changes[pos][0] <= point:
            _date, artist_id, name, song_id, score = changes[pos]
            names[artist_id] = name
            if score is None:
                scores[artist_id].pop(song_id, None)
            else:
                scores[artist_id][song_id] = score
            touched.add(artist_id)
            pos += 1
        for artist_id in touched:
            values = scores[artist_id].values()
            if len(values) >= top_n:
                totals[artist_id] = sum(nlargest(top_n, values))
            else:
                totals.pop(artist_id, None)
        snapshots.append((_ranks(totals), dict(totals)))

    latest_ranks = snapshots[-1][0]
    selected = sorted(
        latest_ranks, key=lambda a: (latest_ranks[a], names[a].upper())
    )
    return {
        "dates": dates,
        "breaks": breaks,
        "artists": [
            {
                "artist_id": a,
                "artist_name": names[a],
                "ranks": [ranks.get(a) for ranks, _totals in snapshots],
                "totals": [t.get(a) for _ranks_, t in snapshots],
            }
            for a in selected
        ],
    }


def song_rank_history(user_id, region_id=None, unit="month", artist_id=None):
    """
    曲ランキングの遷移を、月ごと（unit="year" なら年ごと）に返す。
    対象は、今のランキングに入っている曲すべて。
    artist_id を指定すると、その歌手の曲だけを対象に、その中での順位を出す。

    戻り値: (dates, songs)
      dates: 列にする日付（古い順）
      songs: 最新の順位 → 歌手名 → 曲名 の順
        [{"song_id", "ranks": [int or None, ...], "scores": [int or None, ...]}]
        ranks / scores は dates と同じ並び。None はまだ採点していない時点
    """
    index, _gap = UNITS[unit]
    dates = _point_dates(user_id, index)
    if not dates:
        return [], []

    changes = _load_changes(user_id, region_id, artist_id)
    state = {}  # song_id → score
    snapshots = []  # dates と同じ並びの (順位, 点数)
    pos = 0
    for point in dates:
        while pos < len(changes) and changes[pos][0] <= point:
            _date, _artist_id, _name, song_id, score = changes[pos]
            if score is None:
                state.pop(song_id, None)
            else:
                state[song_id] = score
            pos += 1
        snapshots.append((_ranks(state), dict(state)))

    # 名前の並びは全曲TOPと揃うよう、DBの照合順序に任せる
    name_order = {
        song_id: i
        for i, song_id in enumerate(
            Song.objects.filter(ratings__user_id=user_id)
            .order_by(Upper("artist__name"), Upper("title"), "id")
            .values_list("id", flat=True)
        )
    }
    latest_ranks = snapshots[-1][0]
    ordered = sorted(latest_ranks, key=lambda s: (latest_ranks[s], name_order[s]))
    return dates, [
        {
            "song_id": s,
            "ranks": [ranks.get(s) for ranks, _scores in snapshots],
            "scores": [scores.get(s) for _ranks_, scores in snapshots],
        }
        for s in ordered
    ]

"""
誤った表記で登録した歌手（wrong）を、正式な歌手（target）に統合する。

画面は views.artist_merge_view。build_plan() で「何が起きるか」を組み立てて表示し、
merge_artists() が同じ計画を作り直してから実行する。

採点などの書き込みに QuerySet.update() を使っているのは、save() だと
Rating.updated_at（auto_now）が統合した日時に変わってしまい、
いつ採点したのかが分からなくなるため。
update() では採点の履歴も自動では付かないので、_merge_rating() が履歴をまとめる。
"""

import hashlib

from django.db import transaction

from .models import (
    Artist,
    ArtistAlias,
    ArtistYearPreference,
    Rating,
    RatingHistory,
    Song,
    SongTieup,
)
from .rating_history import merge_song_history, record_rating
from .utils import normalize

TARGET = "target"
WRONG = "wrong"

# 採点のうち、正式側・誤り側のどちらを残すか選べる項目
RATING_FIELDS = (("score", "好み度"), ("karaoke_score", "カラオケ"))
# 重複した曲で、正式側が空欄のときだけ誤り側の値で埋める項目
SONG_FIELDS = (
    ("lyricist", "作詞"),
    ("composer", "作曲"),
    ("year", "年"),
    ("is_cover", "カバー"),
)


class MergeError(Exception):
    """画面にそのまま表示してよいエラー。"""


def choice_key(field, wrong_rating_id):
    """採点の選択ラジオボタンの name 属性。"""
    return f"{field}_{wrong_rating_id}"


def same_key(wrong_song_id):
    """「同じ曲として統合する」チェックボックスの name 属性。"""
    return f"same_{wrong_song_id}"


def _pair_songs(wrong, target):
    """
    誤り側の曲を、正式側の同じ曲と組にする。[(誤り側, 正式側 or None, 完全一致か)]

    完全一致の判定を Python の == ではなくDBに任せるのは、UNIQUE(title, artist) が
    照合順序に従うため（ja_0900_as_cs ではひらがなとカタカナが同じ扱いになる）。
    完全一致が無ければ、大文字小文字や全角半角だけが違う曲を候補にする。
    """
    wrong_songs = list(
        wrong.songs.select_related("credit")
        .prefetch_related("tieups__work")
        .order_by("title", "id")
    )
    target_songs = list(target.songs.order_by("title", "id"))

    matched = {}
    used = set()
    for song in wrong_songs:
        exact = target.songs.filter(title=song.title).first()
        if exact:
            matched[song.id] = (exact, True)
            used.add(exact.id)

    for song in wrong_songs:
        if song.id in matched:
            continue
        fmt = normalize(song.title)
        for cand in target_songs:
            if cand.id not in used and normalize(cand.title) == fmt:
                matched[song.id] = (cand, False)
                used.add(cand.id)
                break

    return [(song, *matched.get(song.id, (None, False))) for song in wrong_songs]


def _compare_rating(wrong_rating, target_rating):
    """1ユーザー・1曲ぶんの採点を並べる。値が食い違う項目だけ needs_choice になる。"""
    fields = []
    for name, label in RATING_FIELDS:
        w = getattr(wrong_rating, name)
        t = getattr(target_rating, name) if target_rating else None
        fields.append(
            {
                "name": name,
                "label": label,
                "key": choice_key(name, wrong_rating.id),
                "wrong": w,
                "target": t,
                "needs_choice": w is not None and t is not None and w != t,
                # 選択が要らないときに残る側
                "auto": WRONG if t is None and w is not None else TARGET,
            }
        )
    return {
        "wrong": wrong_rating,
        "target": target_rating,
        "user": wrong_rating.user,
        "fields": fields,
        "newer": (
            WRONG
            if target_rating is None
            or wrong_rating.updated_at > target_rating.updated_at
            else TARGET
        ),
    }


def _load_ratings(song_ids):
    """{曲ID: {ユーザーID: Rating}}"""
    ratings = {}
    for r in (
        Rating.objects.filter(song_id__in=song_ids)
        .select_related("user")
        .order_by("user__username", "id")
    ):
        ratings.setdefault(r.song_id, {})[r.user_id] = r
    return ratings


def _ratings_state(ratings):
    """確認後にデータが変わっていないかを照合するための値（採点ぶん）"""
    return sorted(
        (r.id, r.score, str(r.karaoke_score), r.updated_at.isoformat())
        for by_user in ratings.values()
        for r in by_user.values()
    )


def _pair_plan(w_song, t_song, exact, ratings):
    """誤り側の曲を正式側の曲へまとめる計画（1組ぶん）。"""
    t_ratings = ratings.get(t_song.id, {})
    # 両方に値があって食い違う曲情報。正式側が残り、誤り側は捨てられる
    dropped = [
        {"label": label, "target": getattr(t_song, f), "wrong": getattr(w_song, f)}
        for f, label in SONG_FIELDS
        if getattr(w_song, f) not in (None, "")
        and getattr(t_song, f) not in (None, "")
        and getattr(w_song, f) != getattr(t_song, f)
    ]
    return {
        "wrong": w_song,
        "target": t_song,
        "exact": exact,
        "same_key": same_key(w_song.id),
        "dropped": dropped,
        "tieups": list(w_song.tieups.all()),
        "ratings": [
            _compare_rating(r, t_ratings.get(user_id))
            for user_id, r in ratings.get(w_song.id, {}).items()
        ],
    }


def _choice_count(pairs):
    return sum(
        f["needs_choice"] for p in pairs for r in p["ratings"] for f in r["fields"]
    )


def build_plan(wrong, target):
    """統合すると何が起きるかを組み立てる（DBは更新しない）。"""
    if wrong.pk == target.pk:
        raise MergeError("同じ歌手が選ばれています。")

    song_pairs = _pair_songs(wrong, target)
    song_ids = [w.id for w, _t, _e in song_pairs]
    song_ids += [t.id for _w, t, _e in song_pairs if t]
    ratings = _load_ratings(song_ids)

    moves, pairs = [], []
    for w_song, t_song, exact in song_pairs:
        if t_song is None:
            moves.append(w_song)
            continue
        pairs.append(_pair_plan(w_song, t_song, exact, ratings))

    # 年表の好き度。score=0 は「未設定」なので、正式側が0なら誤り側を採用する
    t_prefs = {(p.user_id, p.year): p for p in target.year_prefs.all()}
    prefs = []
    for p in wrong.year_prefs.select_related("user").order_by("user_id", "year"):
        t = t_prefs.get((p.user_id, p.year))
        prefs.append(
            {"wrong": p, "target": t, "keep": TARGET if t and t.score else WRONG}
        )

    # 確認画面を出した後にデータが変わっていないかを、実行時に照合するための値
    state = [
        wrong.pk,
        target.pk,
        wrong.name,
        target.name,
        [
            (w.id, w.title, w.credit_id, t.id if t else None, t.title if t else None, e)
            for w, t, e in song_pairs
        ],
        _ratings_state(ratings),
        [
            (p["wrong"].id, p["wrong"].score, p["target"] and p["target"].score)
            for p in prefs
        ],
    ]
    signature = hashlib.sha256(repr(state).encode("utf-8")).hexdigest()

    return {
        "wrong": wrong,
        "target": target,
        "moves": moves,
        "pairs": pairs,
        "prefs": prefs,
        "pref_conflicts": [
            p
            for p in prefs
            if p["target"]
            and p["target"].score
            and p["wrong"].score
            and p["wrong"].score != p["target"].score
        ],
        "choice_count": _choice_count(pairs),
        "signature": signature,
    }


def _merge_rating(row, target_song, choices):
    """重複した曲の採点と、その履歴を1件にまとめる。"""
    w, t = row["wrong"], row["target"]
    wrong_song_id = w.song_id
    if t is None:
        Rating.objects.filter(pk=w.pk).update(song=target_song)
        merge_song_history(w.user_id, wrong_song_id, target_song.pk, keep_wrong=True)
        record_rating(w.pk)
        return

    values = {}
    keep_wrong = False  # 履歴を残すのは好み度だけなので、好み度で選んだ側を見る
    dates = []
    for f in row["fields"]:
        side = f["auto"]
        if f["needs_choice"]:
            side = choices.get(f["key"])
            if side not in (TARGET, WRONG):
                raise MergeError(
                    f"「{target_song.title}」の{f['label']}（{row['user'].username}）で、"
                    "どちらを残すか選ばれていません。"
                )
        values[f["name"]] = f[side]
        if f["name"] == "score":
            keep_wrong = side == WRONG
        if f[side] is not None:
            dates.append(w.updated_at if side == WRONG else t.updated_at)

    # 残した値の採点日を引き継ぐ（両側から1つずつ残したときは新しい方）
    if dates:
        values["updated_at"] = max(dates)
    Rating.objects.filter(pk=t.pk).update(**values)
    w.delete()
    merge_song_history(w.user_id, wrong_song_id, target_song.pk, keep_wrong)
    record_rating(t.pk)  # 履歴の最後が残した点数と違っていれば足す


def _merge_tieups(w_song, t_song):
    """
    誤り側のタイアップを正式側へ移す（移さないと曲と一緒に CASCADE で消える）。
    同じ作品・同じ使われ方が正式側にもあれば1件にまとめ、備考は両方残す。
    """
    max_length = SongTieup._meta.get_field("note").max_length
    existing = {(t.work_id, t.usage): t for t in t_song.tieups.all()}
    for w in w_song.tieups.all():
        t = existing.get((w.work_id, w.usage))
        if t is None:
            SongTieup.objects.filter(pk=w.pk).update(song=t_song)
        elif w.note and w.note not in t.note:
            note = f"{t.note}／{w.note}" if t.note else w.note
            if len(note) > max_length:
                raise MergeError(
                    f"「{t_song.title}」のタイアップの備考が長すぎてまとめられません。"
                    "先にどちらかを短くしてください。"
                )
            SongTieup.objects.filter(pk=t.pk).update(note=note)


def _merge_pair(pair, choices):
    """誤り側の曲の情報・採点・履歴・タイアップを正式側の曲へまとめ、誤り側の曲を消す。"""
    w_song, t_song = pair["wrong"], pair["target"]
    fill = {
        f: getattr(w_song, f)
        for f, _label in SONG_FIELDS
        if getattr(t_song, f) in (None, "") and getattr(w_song, f) not in (None, "")
    }
    if fill:
        Song.objects.filter(pk=t_song.pk).update(**fill)
    for row in pair["ratings"]:
        _merge_rating(row, t_song, choices)
    # 採点は無いが履歴だけ残っているユーザーの分も、曲と一緒に消さず引き継ぐ
    for user_id in set(
        RatingHistory.objects.filter(song=w_song).values_list("user_id", flat=True)
    ):
        merge_song_history(user_id, w_song.pk, t_song.pk, keep_wrong=False)
    _merge_tieups(w_song, t_song)
    w_song.delete()


@transaction.atomic
def merge_artists(wrong_id, target_id, *, signature, choices, alias_kind=None):
    """
    wrong を target に統合し、wrong を削除する。途中で失敗したら全部取り消す。

    choices: 確認画面のPOST（choice_key / same_key の値を引く）
    alias_kind: 指定すると、wrong の名前を target の別表記として残す
    """
    artists = {
        a.pk: a
        for a in Artist.objects.select_for_update()
        .filter(pk__in=[wrong_id, target_id])
        .order_by("pk")
    }
    wrong, target = artists.get(wrong_id), artists.get(target_id)
    if wrong is None or target is None:
        raise MergeError("歌手が見つかりません。既に統合または削除された可能性があります。")

    plan = build_plan(wrong, target)
    if plan["signature"] != signature:
        raise MergeError(
            "確認画面を開いた後にデータが変わりました。内容を確認し直してください。"
        )

    # 名義。主名義どうしを対応させ、別名義は正式側にも同じものを用意する
    credit_map = {
        c.id: (
            target.ensure_primary_credit()
            if c.is_primary
            else target.resolve_credit(c.name)
        )
        for c in wrong.credits.all()
    }

    moves = list(plan["moves"])
    merged = 0
    for pair in plan["pairs"]:
        w_song, t_song = pair["wrong"], pair["target"]
        if not pair["exact"] and not choices.get(pair["same_key"]):
            moves.append(w_song)  # 表記が違う別の曲として残す
            continue

        _merge_pair(pair, choices)
        merged += 1

    for song in moves:
        Song.objects.filter(pk=song.pk).update(
            artist=target, credit=credit_map[song.credit_id]
        )

    for p in plan["prefs"]:
        if p["keep"] == TARGET:
            continue  # 誤り側の行は歌手と一緒に消える
        if p["target"]:
            p["target"].delete()
        ArtistYearPreference.objects.filter(pk=p["wrong"].pk).update(artist=target)

    # 別表記。同じ表記が名義にあるなら二重管理になるので足さない
    names = [(a.name, a.kind) for a in wrong.aliases.all()]
    if alias_kind:
        names.append((wrong.name, alias_kind))
    for name, kind in names:
        if not target.credits.filter(name=name).exists():
            target.add_alias(name, kind)

    # 曲が残ったまま消すと採点まで道連れになるので、最後に必ず確かめる
    if Song.objects.filter(artist=wrong).exists():
        raise MergeError("移しきれなかった曲があるため、中止しました。")
    wrong.delete()

    return {"target": target, "moved": len(moves), "merged": merged}



# ---------------------------------------------------------------------------
# 同じ歌手の中での曲の統合（「わかってください」→「わかって下さい」など）
# ---------------------------------------------------------------------------


def build_song_plan(wrong_song, target_song):
    """誤表記の曲を正表記の曲にまとめると何が起きるかを組み立てる（DBは更新しない）。"""
    if wrong_song.pk == target_song.pk:
        raise MergeError("同じ曲が選ばれています。")
    if wrong_song.artist_id != target_song.artist_id:
        raise MergeError("別の歌手の曲です。歌手ごとまとめるなら歌手の統合を使ってください。")

    ratings = _load_ratings([wrong_song.pk, target_song.pk])
    pair = _pair_plan(wrong_song, target_song, True, ratings)
    # 名義・カバーが違っても正式側を残す。気づけるように表示だけする
    if wrong_song.credit_id != target_song.credit_id:
        pair["dropped"].append(
            {
                "label": "名義",
                "target": target_song.credit.name,
                "wrong": wrong_song.credit.name,
            }
        )
    state = [
        wrong_song.pk,
        target_song.pk,
        wrong_song.title,
        target_song.title,
        wrong_song.artist_id,
        _ratings_state(ratings),
    ]
    return {
        "pair": pair,
        "pairs": [pair],
        "choice_count": _choice_count([pair]),
        "signature": hashlib.sha256(repr(state).encode("utf-8")).hexdigest(),
    }


@transaction.atomic
def merge_songs(wrong_id, target_id, *, signature, choices):
    """wrong の曲を target の曲にまとめ、wrong を削除する。失敗したら全部取り消す。"""
    songs = {
        s.pk: s
        for s in Song.objects.select_for_update()
        .select_related("credit")
        .filter(pk__in=[wrong_id, target_id])
        .order_by("pk")
    }
    wrong, target = songs.get(wrong_id), songs.get(target_id)
    if wrong is None or target is None:
        raise MergeError("曲が見つかりません。既に統合または削除された可能性があります。")

    plan = build_song_plan(wrong, target)
    if plan["signature"] != signature:
        raise MergeError(
            "確認画面を開いた後にデータが変わりました。内容を確認し直してください。"
        )
    _merge_pair(plan["pair"], choices)
    return {"target": target, "wrong_title": wrong.title}


ALIAS_KIND_CHOICES = ArtistAlias.KIND_CHOICES

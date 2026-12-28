import re
import csv
import io
import json
from decimal import Decimal, InvalidOperation
from collections import defaultdict
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import (
    Q,
    OuterRef,
    Subquery,
    IntegerField,
    DecimalField,
    Count,
    FilteredRelation,
    Max,
    Min,
)
from django.db.models.functions import Coalesce, Lower
from django.http import HttpResponse, JsonResponse, QueryDict
from django.shortcuts import render, get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from urllib.parse import urlencode
from django.utils import timezone
from django.views.decorators.http import require_POST
from .models import (
    Artist,
    ArtistCredit,
    Song,
    Rating,
    RatingHistory,
    MusicRegion,
    ArtistYearPreference,
    UserProfile,
    Work,
    SongTieup,
    find_artist_by_any_name,
    parse_top_ns,
    format_top_ns,
    top_ns_for,
)
from .artist_merge import (
    ALIAS_KIND_CHOICES,
    MergeError,
    build_plan,
    build_song_plan,
    merge_artists,
    merge_songs,
)
from .rank_history import artist_rank_history, song_rank_history
from .utils import normalize
from .views_tieup import attach_tieups, tieups_by_song
from .services import (
    call_artist_song_top_n,
    call_artist_insufficient_songs,
    call_artist_top_n_multi,
    call_creator_song_top_n,
    call_creator_insufficient_songs,
    call_creator_top_n_multi,
    call_song_ranking,
    count_song_ranking,
)

CREATOR_TYPE_LABELS = {
    "lyricist": "作詞",
    "composer": "作曲",
    "year": "年",
}

def _matrix_rank_cells(row, top_ns):
    """
    ランク表（rank_matrix.html）の1行ぶんのセルを top_ns の順に並べて返す。
    テンプレート側で rank_5 / rank_10 … と固定で書かずに済むようにする。
    """
    return [
        {"n": n, "rank": row.get(f"rank_{n}"), "score": row.get(f"score_{n}")}
        for n in top_ns
    ]

# ランキング系4画面（歌手別/作詞別/作曲別/年別TOP）の分割表示設定。
# 全件を一度に返すとHTMLが数MBになるため、親カード→その他の順に少しずつ追加する。
RANKING_PARENT_PAGE_SIZE = 20
RANKING_OTHERS_PAGE_SIZE = 200

# 「もっと見る」の残件数表示に使う親の単位ラベル
RANKING_PARENT_LABELS = {
    "artist": "歌手",
    "lyricist": "作詞",
    "composer": "作曲",
    "year": "年",
}

# region_id パラメータ未指定時の既定地域（1 = 邦楽）。
DEFAULT_REGION_ID = "1"


def _resolve_region_and_user(request):
    """
    全画面共通のパラメータ解決。
      region_id: 未指定なら DEFAULT_REGION_ID、空文字なら None（＝全地域）
      selected_user: user パラメータ指定時はそのユーザー、無ければログインユーザー
    戻り値: (region_id, selected_user)
    """
    if "region_id" not in request.GET:
        region_id = DEFAULT_REGION_ID
    else:
        # 空文字は「地域で絞らない」の意味なので None に落とす
        region_id = request.GET.get("region_id") or None

    selected_user_id = request.GET.get("user")
    selected_user = (
        get_object_or_404(User, id=selected_user_id, is_active=True)
        if selected_user_id
        else request.user
    )

    return region_id, selected_user


def _resolve_karaoke_mode(request):
    """
    全ランキング画面共通の「🎤（カラオケ採点で集計する）」切替の解決。
    karaoke=1 のときだけ True。
    """
    return request.GET.get("karaoke") == "1"


def _resolve_ranking_params(request):
    """
    ランキング系4画面の共通パラメータ解決
    （region_id / selected_user / top_n / karaoke_mode / ranking_options）

    ranking_options は「ログイン中のユーザー自身の表示設定」。
    他人のランキングを見ているときも、列の構成は見ている側の設定に従う。
    """
    region_id, selected_user = _resolve_region_and_user(request)

    options = list(top_ns_for(request.user))

    try:
        top_n = int(request.GET.get("top_n", options[0]))
    except (TypeError, ValueError):
        top_n = options[0]
    if top_n not in options:
        # 設定から消された値がURLに残っていても落ちないようにする
        top_n = options[0]

    return region_id, selected_user, top_n, _resolve_karaoke_mode(request), options


def _ranking_dataset(kind, user_id, top_n, region_id, karaoke_mode=False):
    """
    ランキング系4画面のデータを共通形式で組み立てる。
    kind: 'artist' | 'lyricist' | 'composer' | 'year'
    karaoke_mode: True なら点数ではなくカラオケ採点で集計する
    戻り値: (rankings, insufficient_songs)
      rankings: [{parent_rank, parent_name, parent_link, total_score, songs:[...]}, ...]
    """
    if kind == "artist":
        top_n_data = call_artist_song_top_n(
            user_id, top_n, region_id, karaoke_mode=karaoke_mode
        )
        insufficient_data = call_artist_insufficient_songs(
            user_id, top_n, region_id, karaoke_mode=karaoke_mode
        )

        # artistごとに曲をグルーピング
        grouped = defaultdict(list)
        for row in top_n_data:
            key = (
                row["artist_rank"],
                row["artist_id"],
                row["artist_name"],
                row["total_score"],
            )
            # song側に共通キー row_rank を付与（テンプレートで kind 非依存に扱うため）
            row["row_rank"] = row.get("rank_artist")
            grouped[key].append(row)

        # ソートしてリスト化
        sorted_parents = sorted(grouped.items(), key=lambda x: x[0][0])

        # テンプレート共通形式（parent_rank/parent_name/parent_link）に正規化
        rankings = []
        for key, songs in sorted_parents:
            artist_rank, artist_id, artist_name, total_score = key
            rankings.append(
                {
                    "parent_rank": artist_rank,
                    "parent_name": artist_name,
                    "parent_link": reverse("artist_songs", args=[artist_id]),
                    "total_score": total_score,
                    "songs": songs,
                }
            )
    else:
        top_n_data = call_creator_song_top_n(
            user_id, top_n, region_id, kind, karaoke_mode=karaoke_mode
        )
        insufficient_data = call_creator_insufficient_songs(
            user_id, top_n, region_id, kind, karaoke_mode=karaoke_mode
        )

        # クリエイターごとに曲をグルーピング
        grouped = defaultdict(list)
        for row in top_n_data:
            key = (row["creator_rank"], row["creator"], row["total_score"])
            # song側に共通キー row_rank を付与
            row["row_rank"] = row.get("rank_creator")
            grouped[key].append(row)

        sorted_parents = sorted(grouped.items(), key=lambda x: (x[0][0], x[0][1] or ""))

        # テンプレート共通形式（parent_rank/parent_name/parent_link）に正規化
        creator_songs_url = reverse("creator_songs")
        rankings = []
        for key, songs in sorted_parents:
            creator_rank, creator_name, total_score = key
            qs = urlencode(
                {"type": kind, "name": creator_name, "region_id": region_id or ""}
            )
            rankings.append(
                {
                    "parent_rank": creator_rank,
                    "parent_name": creator_name,
                    "parent_link": f"{creator_songs_url}?{qs}",
                    "total_score": total_score,
                    "songs": songs,
                }
            )

    # その他テーブルの曲にも共通キー row_rank を付与
    for s in insufficient_data:
        s["row_rank"] = s.get("rank_within_insufficient")

    return rankings, insufficient_data


def _load_more_label(kind, remaining_parents, remaining_others):
    """「もっと見る」の文言。続きがなければ空文字を返す。"""
    if remaining_parents > 0:
        return f"もっと見る（残り{RANKING_PARENT_LABELS[kind]} {remaining_parents} 件）"
    if remaining_others > 0:
        return f"もっと見る（その他 残り {remaining_others} 曲）"
    return ""


def _ranking_page_context(kind, rankings, insufficient_songs):
    """初回描画ぶん（親カードの先頭ページのみ）と「もっと見る」の状態を返す。"""
    parents = rankings[:RANKING_PARENT_PAGE_SIZE]
    remaining_parents = len(rankings) - len(parents)
    return {
        "kind": kind,
        "rankings": parents,
        # 「その他」は親カードを使い切ってから読み込むため初回は空
        "insufficient_songs": [],
        "has_others": bool(insufficient_songs),
        "parent_offset": len(parents),
        "others_offset": 0,
        "load_more_label": _load_more_label(
            kind, remaining_parents, len(insufficient_songs)
        ),
    }


# 歌手別TOP
@login_required
def ranking_view(request):
    regions = MusicRegion.objects.all()
    users = User.objects.filter(is_active=True).order_by("username")

    region_id, selected_user, top_n, karaoke_mode, ranking_options = (
        _resolve_ranking_params(request)
    )

    rankings, insufficient_data = _ranking_dataset(
        "artist", selected_user.id, top_n, region_id, karaoke_mode
    )

    context = {
        "ranking_options": ranking_options,
        "regions": regions,
        "all_users": users,
        "top_n": top_n,
        "region_id": region_id,
        "selected_user": selected_user,
        "karaoke_mode": karaoke_mode,
        "is_own_page": selected_user == request.user,
    }
    context.update(_ranking_page_context("artist", rankings, insufficient_data))

    return render(request, "songs/artist_ranking.html", context)


# 歌手ランキング
@login_required
def artist_list_view(request):
    regions = MusicRegion.objects.all()
    users = User.objects.filter(is_active=True).order_by("username")

    region_id, selected_user = _resolve_region_and_user(request)
    karaoke_mode = _resolve_karaoke_mode(request)
    top_ns = top_ns_for(request.user)

    # 設定ぶんの top_n を1クエリでまとめて取得し、共通形式
    # (display_name/display_link/display_rank/total_score) に正規化する
    rows = call_artist_top_n_multi(
        selected_user.id, region_id, top_ns=top_ns, karaoke_mode=karaoke_mode
    )

    top_lists = []
    for n in top_ns:
        ranked = sorted(
            (r for r in rows if r[f"rank_{n}"] is not None),
            key=lambda r, n=n: r[f"order_{n}"],
        )
        top_lists.append(
            (
                f"TOP{n}",
                [
                    {
                        "display_name": r["artist_name"],
                        "display_link": reverse("artist_songs", args=[r["artist_id"]]),
                        "display_rank": r[f"rank_{n}"],
                        "total_score": r[f"total_{n}"],
                    }
                    for r in ranked
                ],
            )
        )

    return render(
        request,
        "songs/top_grid.html",
        {
            "regions": regions,
            "all_users": users,
            "region_id": region_id,
            "selected_user": selected_user,
            "karaoke_mode": karaoke_mode,
            "kind": "artist",
            "kind_label": "歌手",
            "top_lists": top_lists,
        },
    )


# 作詞別TOP / 作曲別TOP（creator_type = 'lyricist' or 'composer'）
@login_required
def creator_list_view(request, creator_type):
    if creator_type not in CREATOR_TYPE_LABELS:
        return redirect("artist_list")

    regions = MusicRegion.objects.all()
    users = User.objects.filter(is_active=True).order_by("username")

    region_id, selected_user, top_n, karaoke_mode, ranking_options = (
        _resolve_ranking_params(request)
    )

    rankings, insufficient_data = _ranking_dataset(
        creator_type, selected_user.id, top_n, region_id, karaoke_mode
    )

    template_map = {
        "lyricist": "songs/lyricist_ranking.html",
        "composer": "songs/composer_ranking.html",
        "year": "songs/year_ranking.html",
    }

    context = {
        "ranking_options": ranking_options,
        "regions": regions,
        "all_users": users,
        "top_n": top_n,
        "region_id": region_id,
        "selected_user": selected_user,
        "karaoke_mode": karaoke_mode,
        "is_own_page": selected_user == request.user,
        "creator_type": creator_type,
        "creator_label": CREATOR_TYPE_LABELS[creator_type],
    }
    context.update(_ranking_page_context(creator_type, rankings, insufficient_data))

    return render(request, template_map[creator_type], context)


# 曲メタ情報の表示フラグ。各テンプレートの include 指定と一致させること。
RANKING_KIND_FLAGS = {
    "artist": {
        "show_artist": False,
        "show_lyricist": True,
        "show_composer": True,
        "show_year": True,
    },
    "lyricist": {
        "show_artist": True,
        "show_lyricist": False,
        "show_composer": True,
        "show_year": True,
    },
    "composer": {
        "show_artist": True,
        "show_lyricist": True,
        "show_composer": False,
        "show_year": True,
    },
    "year": {
        "show_artist": True,
        "show_lyricist": True,
        "show_composer": True,
        "show_year": False,
    },
}


@login_required
def ranking_more_view(request):
    """
    ランキング系4画面共通の「もっと見る」。
    親カードが残っていれば親を、使い切っていれば「その他」の行を追加で返す。
    """
    kind = request.GET.get("kind", "artist")
    if kind not in RANKING_KIND_FLAGS:
        return JsonResponse({"error": "不正な kind です"}, status=400)

    region_id, selected_user, top_n, karaoke_mode, ranking_options = (
        _resolve_ranking_params(request)
    )

    def _offset(name):
        try:
            return max(int(request.GET.get(name, 0)), 0)
        except ValueError:
            return 0

    parent_offset = _offset("parent_offset")
    others_offset = _offset("others_offset")

    rankings, insufficient_songs = _ranking_dataset(
        kind, selected_user.id, top_n, region_id, karaoke_mode
    )

    parents = rankings[parent_offset : parent_offset + RANKING_PARENT_PAGE_SIZE]
    if parents:
        # 親カードが残っているうちは「その他」に進まない
        others = []
    else:
        others = insufficient_songs[
            others_offset : others_offset + RANKING_OTHERS_PAGE_SIZE
        ]

    parent_offset += len(parents)
    others_offset += len(others)

    is_own_page = selected_user == request.user

    parents_html = ""
    if parents:
        card_context = {
            "rankings": parents,
            "region_id": region_id,
            "is_own_page": is_own_page,
            "karaoke_mode": karaoke_mode,
        }
        card_context.update(RANKING_KIND_FLAGS[kind])
        parents_html = render_to_string(
            "songs/partials/_ranking_cards.html", card_context, request=request
        )

    others_html = ""
    if others:
        others_html = render_to_string(
            "songs/partials/_others_rows.html",
            {
                "insufficient_songs": others,
                "region_id": region_id,
                "is_own_page": is_own_page,
                "karaoke_mode": karaoke_mode,
            },
            request=request,
        )

    return JsonResponse(
        {
            "parents_html": parents_html,
            "others_html": others_html,
            "parent_offset": parent_offset,
            "others_offset": others_offset,
            "load_more_label": _load_more_label(
                kind,
                len(rankings) - parent_offset,
                len(insufficient_songs) - others_offset,
            ),
        }
    )


# 作詞TOP / 作曲TOP / 年TOP（artist_list と共通の top_grid.html を使用）
@login_required
def creator_grid_view(request, creator_type):
    if creator_type not in CREATOR_TYPE_LABELS:
        return redirect("artist_list")

    regions = MusicRegion.objects.all()
    users = User.objects.filter(is_active=True).order_by("username")

    region_id, selected_user = _resolve_region_and_user(request)
    karaoke_mode = _resolve_karaoke_mode(request)
    top_ns = top_ns_for(request.user)

    # 設定ぶんの top_n を1クエリでまとめて取得し、共通形式
    # (display_name/display_link/display_rank/total_score) に正規化する
    creator_songs_url = reverse("creator_songs")
    rows = call_creator_top_n_multi(
        selected_user.id, region_id, creator_type, top_ns=top_ns,
        karaoke_mode=karaoke_mode
    )

    top_lists = []
    for n in top_ns:
        ranked = sorted(
            (r for r in rows if r[f"rank_{n}"] is not None),
            key=lambda r, n=n: (r[f"rank_{n}"], r["creator"] or ""),
        )
        items = []
        for r in ranked:
            qs = urlencode(
                {
                    "type": creator_type,
                    "name": r["creator"],
                    "region_id": region_id or "",
                }
            )
            items.append(
                {
                    "display_name": r["creator"],
                    "display_link": f"{creator_songs_url}?{qs}",
                    "display_rank": r[f"rank_{n}"],
                    "total_score": r[f"total_{n}"],
                }
            )
        top_lists.append((f"TOP{n}", items))

    return render(
        request,
        "songs/top_grid.html",
        {
            "regions": regions,
            "all_users": users,
            "region_id": region_id,
            "selected_user": selected_user,
            "karaoke_mode": karaoke_mode,
            "kind": creator_type,
            "kind_label": CREATOR_TYPE_LABELS[creator_type],
            "top_lists": top_lists,
        },
    )


# ランク表（rank_matrix.html）の並び順に使う番兵。
# 「その top_n では圏外」の行を必ず後ろへ送るための十分に大きい値。
_RANK_OUT_OF_RANGE = 10**9


def _matrix_sort_key(row, top_ns):
    """
    ランク表の行の並び順キー。
    top_ns の先頭（最小N）の順位を最優先し、同順（または圏外）なら
    次のNへ順に見ていき、最後は表示名で安定させる。
    """
    return tuple(
        row.get(f"rank_{n}", _RANK_OUT_OF_RANGE) for n in top_ns
    ) + (row.get("display_name", ""),)


# 作詞ランク / 作曲ランク / 年ランク（artist_rank_matrix と共通の rank_matrix.html を使用）
@login_required
def creator_matrix_view(request, creator_type):
    if creator_type not in CREATOR_TYPE_LABELS:
        return redirect("artist_rank_matrix")

    regions = MusicRegion.objects.all()
    users = User.objects.filter(is_active=True).order_by("username")

    region_id, selected_user = _resolve_region_and_user(request)
    karaoke_mode = _resolve_karaoke_mode(request)
    top_ns = top_ns_for(request.user)

    # 設定ぶんの top_n を1クエリでまとめて取得（従来は top_n ごとに4回実行していた）
    creator_songs_url = reverse("creator_songs")
    rows_by_creator = {}
    for r in call_creator_top_n_multi(
        selected_user.id, region_id, creator_type, top_ns=top_ns,
        karaoke_mode=karaoke_mode
    ):
        if all(r[f"rank_{n}"] is None for n in top_ns):
            # どの top_n の条件も満たさないクリエイターは従来どおり表示しない
            continue
        creator = r["creator"]
        qs = urlencode(
            {"type": creator_type, "name": creator, "region_id": region_id or ""}
        )
        row = {
            "display_name": creator,
            "display_link": f"{creator_songs_url}?{qs}",
        }
        for n in top_ns:
            if r[f"rank_{n}"] is not None:
                row[f"rank_{n}"] = r[f"rank_{n}"]
                row[f"score_{n}"] = r[f"total_{n}"]
        row["cells"] = _matrix_rank_cells(row, top_ns)
        rows_by_creator[creator] = row

    matrix_rows = sorted(
        rows_by_creator.values(), key=lambda row: _matrix_sort_key(row, top_ns)
    )

    return render(
        request,
        "songs/rank_matrix.html",
        {
            "kind": creator_type,
            "kind_label": CREATOR_TYPE_LABELS[creator_type],
            "top_ns": top_ns,
            "regions": regions,
            "all_users": users,
            "region_id": region_id,
            "selected_user": selected_user,
            "karaoke_mode": karaoke_mode,
            "rows": matrix_rows,
        },
    )


# 曲の作詞者・作曲者・年を更新するAJAXエンドポイント
@require_POST
@login_required
def update_song_credits_view(request):
    song_id = request.POST.get("song_id")
    field = request.POST.get("field")  # 'lyricist' / 'composer' / 'year'
    value = request.POST.get("value", "").strip()

    if field not in ("lyricist", "composer", "year"):
        return JsonResponse({"success": False, "error": "無効なフィールドです"}, status=400)

    try:
        song = Song.objects.get(pk=song_id)
    except Song.DoesNotExist:
        return JsonResponse({"success": False, "error": "曲が存在しません"}, status=404)

    if field == "year":
        if value:
            try:
                value_to_save = int(value)
            except ValueError:
                return JsonResponse(
                    {"success": False, "error": "年は数値で入力してください"}, status=400
                )
        else:
            value_to_save = None
    else:
        value_to_save = value or None

    setattr(song, field, value_to_save)
    song.save(update_fields=[field])
    return JsonResponse({"success": True, "value": value_to_save})


# 曲の名義（Song.credit）を切り替えるAJAXエンドポイント。
#
# 注意: すぐ上の update_song_credits_view とは別物。名前が紛らわしいので要注意。
#   update_song_credits_view … 作詞・作曲・年（誰が作ったか）
#   この関数                 … Song.credit（どの名義でリリースされたか）
@require_POST
@login_required
def update_song_credit_view(request):
    song_id = request.POST.get("song_id")
    credit_id = request.POST.get("credit_id")

    try:
        song = Song.objects.only("id", "artist_id", "credit_id").get(pk=song_id)
    except (Song.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"success": False, "error": "曲が存在しません"}, status=404)

    try:
        credit = ArtistCredit.objects.get(pk=credit_id)
    except (ArtistCredit.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"success": False, "error": "名義が存在しません"}, status=404)

    # 別の歌手の名義を付けられないようにする。
    # Song.clean() の同じチェックは ModelForm 経由でしか走らないので、
    # AJAX から直接叩かれるここでも見る必要がある。
    if credit.artist_id != song.artist_id:
        return JsonResponse(
            {"success": False, "error": "別の歌手の名義は指定できません"}, status=400
        )

    song.credit = credit
    song.save(update_fields=["credit"])
    return JsonResponse(
        {
            "success": True,
            "credit_id": credit.id,
            "credit_name": credit.name,
            "is_primary": credit.is_primary,
        }
    )


# 名義を1件追加するAJAXエンドポイント（曲一覧の「名義追加」ポップアップ用）。
# 追加後のドロップダウンを作り直せるよう、その歌手の名義一覧を返す。
@require_POST
@login_required
def add_artist_credit_view(request):
    artist_id = request.POST.get("artist_id")
    name = (request.POST.get("name") or "").strip()

    if not name:
        return JsonResponse(
            {"success": False, "error": "名義を入力してください"}, status=400
        )

    try:
        artist = Artist.objects.get(pk=artist_id)
    except (Artist.DoesNotExist, ValueError, TypeError):
        return JsonResponse({"success": False, "error": "歌手が存在しません"}, status=404)

    # resolve_credit は表記ゆれ（正規化名一致）でも既存を返すので、
    # 「作られたかどうか」は件数の増減で見る。
    before = artist.credits.count()
    credit = artist.resolve_credit(name)
    created = artist.credits.count() > before

    # 同じ表記が別表記（ArtistAlias）にもあると二重管理になる。
    # どちらを消すかは判断できないので、画面に出して気づけるようにするだけ。
    warning = ""
    if artist.aliases.filter(name=name).exists():
        warning = f"「{name}」は別表記にも登録されています。どちらかに寄せてください。"

    return JsonResponse(
        {
            "success": True,
            "created": created,
            "warning": warning,
            "credit_id": credit.id,
            "credits": [
                {"id": c.id, "name": c.name, "is_primary": c.is_primary}
                for c in artist.credits.all()
            ],
        }
    )


@login_required
def artist_rank_matrix_view(request):
    regions = MusicRegion.objects.all()
    users = User.objects.filter(is_active=True).order_by("username")

    region_id, selected_user = _resolve_region_and_user(request)
    karaoke_mode = _resolve_karaoke_mode(request)
    top_ns = top_ns_for(request.user)

    # 設定ぶんの top_n を1クエリでまとめて取得（従来は top_n ごとに4回実行していた）
    matrix_rows = []
    for r in call_artist_top_n_multi(
        selected_user.id, region_id, top_ns=top_ns, karaoke_mode=karaoke_mode
    ):
        if all(r[f"rank_{n}"] is None for n in top_ns):
            # どの top_n の条件も満たさない歌手は従来どおり表示しない
            continue
        aid = r["artist_id"]
        row = {
            "artist_id": aid,
            "display_name": r["artist_name"],
            "display_link": reverse("artist_songs", args=[aid]),
            "region_id": r.get("region_id"),
        }
        for n in top_ns:
            if r[f"rank_{n}"] is not None:
                row[f"rank_{n}"] = r[f"rank_{n}"]
                row[f"score_{n}"] = r[f"total_{n}"]
        row["cells"] = _matrix_rank_cells(row, top_ns)
        matrix_rows.append(row)

    # 並び順：top_ns の先頭（小さいN）の順位を優先して昇順
    matrix_rows.sort(key=lambda row: _matrix_sort_key(row, top_ns))

    return render(
        request,
        "songs/rank_matrix.html",
        {
            "kind": "artist",
            "kind_label": "歌手",
            "top_ns": top_ns,
            "regions": regions,
            "all_users": users,
            "region_id": region_id,
            "selected_user": selected_user,
            "karaoke_mode": karaoke_mode,
            "rows": matrix_rows,
        },
    )


@login_required
def artist_rank_history_view(request):
    """
    歌手ランキング（TOP N）の推移。月ごと / 年ごとの表とグラフ。
    順位/合計点と、グラフで強調する歌手は画面側で切り替える。
    """
    region_id, selected_user, top_n, _karaoke, options = _resolve_ranking_params(
        request
    )
    unit = "year" if request.GET.get("unit") == "year" else "month"
    result = artist_rank_history(selected_user.id, top_n, region_id, unit=unit)
    return render(
        request,
        "songs/artist_rank_history.html",
        {
            "ranking_options": options,
            "top_n": top_n,
            "regions": MusicRegion.objects.all(),
            "region_id": region_id,
            "all_users": User.objects.filter(is_active=True).order_by("username"),
            "selected_user": selected_user,
            "unit": unit,
            "history": {
                "dates": [d.isoformat() for d in result["dates"]],
                "breaks": result["breaks"],
                "artists": [
                    {
                        "id": a["artist_id"],
                        "name": a["artist_name"],
                        "ranks": a["ranks"],
                        "totals": a["totals"],
                    }
                    for a in result["artists"]
                ],
            },
        },
    )


# 全曲TOPの1回あたり表示件数。全件を一度に返すとHTMLが十数MBになるため分割する。
SONG_RANKING_PAGE_SIZE = 200


def _resolve_song_ranking_params(request):
    """全曲TOP系ビューの共通パラメータ解決（region_id / selected_user / karaoke_mode）"""
    region_id, selected_user = _resolve_region_and_user(request)

    return region_id, selected_user, _resolve_karaoke_mode(request)


def _karaoke_ranking(selected_user, region_id):
    """カラオケ採点ランキング全件（同点は同順位、次は飛ばす）"""
    rating_qs = Rating.objects.filter(
        user=selected_user,
        karaoke_score__isnull=False,
    ).select_related("song", "song__artist")
    if region_id:
        rating_qs = rating_qs.filter(song__artist__region_id=region_id)
    rating_qs = rating_qs.order_by("-karaoke_score", Lower("song__title"))

    ranked = []
    prev_score = object()  # 必ず最初は一致しないようにセンチネル
    current_rank = 0
    next_rank = 1
    for r in rating_qs:
        ks = r.karaoke_score
        if ks != prev_score:
            current_rank = next_rank
        ranked.append(
            {
                "display_rank": current_rank,
                "artist_id": r.song.artist_id,
                "artist_name": r.song.artist.name,
                "song_id": r.song_id,
                "song_title": r.song.title,
                "score": ks,
            }
        )
        prev_score = ks
        next_rank += 1
    return ranked


def _song_ranking_slice(selected_user, region_id, karaoke_mode, offset, limit):
    """
    全曲TOPの一部（offset から limit 件）と総件数を返す。
    戻り値: (songs, total)
    """
    if karaoke_mode:
        # カラオケ採点分は件数が少ないため全件組み立ててから切り出す
        ranked = _karaoke_ranking(selected_user, region_id)
        return attach_tieups(ranked[offset : offset + limit]), len(ranked)

    # CTE 版（services.call_song_ranking）に置き換え。
    # 旧 rank_view は user_id でフィルタする前に全ユーザ分のウィンドウ計算を
    # 走らせていたため、ここでは user_id を先に絞った CTE を使う。
    songs = call_song_ranking(selected_user.id, region_id, offset=offset, limit=limit)
    total = count_song_ranking(selected_user.id, region_id)
    return attach_tieups(songs), total


@login_required
def song_ranking_view(request):
    regions = MusicRegion.objects.all()
    users = User.objects.filter(is_active=True).order_by("username")

    region_id, selected_user, karaoke_mode = _resolve_song_ranking_params(request)

    songs, total = _song_ranking_slice(
        selected_user, region_id, karaoke_mode, 0, SONG_RANKING_PAGE_SIZE
    )
    loaded = len(songs)

    return render(
        request,
        "songs/song_ranking.html",
        {
            "regions": regions,
            "users": users,
            "selected_user": selected_user,
            "songs": songs,  # テンプレートは display_rank / score を表示
            "is_own_page": selected_user == request.user,
            "region_id": region_id,
            "karaoke_mode": karaoke_mode,
            "loaded_count": loaded,
            "total_count": total,
            "remaining_count": max(total - loaded, 0),
            "page_size": SONG_RANKING_PAGE_SIZE,
        },
    )


@login_required
def song_ranking_rows_view(request):
    """「もっと見る」用。続きの行をHTML断片として返す。"""
    region_id, selected_user, karaoke_mode = _resolve_song_ranking_params(request)

    try:
        offset = max(int(request.GET.get("offset", 0)), 0)
    except ValueError:
        offset = 0

    songs, total = _song_ranking_slice(
        selected_user, region_id, karaoke_mode, offset, SONG_RANKING_PAGE_SIZE
    )
    loaded = offset + len(songs)

    html = render_to_string(
        "songs/partials/_song_ranking_rows.html",
        {
            "songs": songs,
            "region_id": region_id,
            "is_own_page": selected_user == request.user,
            "karaoke_mode": karaoke_mode,
        },
        request=request,
    )

    return JsonResponse(
        {
            "html": html,
            "loaded_count": loaded,
            "remaining_count": max(total - loaded, 0),
        }
    )


def _song_rank_history_page(request, offset):
    """
    曲ランク推移の1ページぶん。初回表示と「もっと見る」で共用する。
    changed=1 のときは、表示する列の中で点数が変わった曲だけに絞る。
    artist=ID のときは、その歌手の曲だけで順位を付ける（地域は見ない）。
    """
    region_id, selected_user = _resolve_region_and_user(request)
    artist = None
    if request.GET.get("artist", "").isdecimal():
        artist = get_object_or_404(Artist, pk=request.GET["artist"])
        region_id = None
    unit = "year" if request.GET.get("unit") == "year" else "month"
    changed_only = request.GET.get("changed") == "1"

    dates, songs = song_rank_history(
        selected_user.id, region_id, unit=unit, artist_id=artist and artist.id
    )
    if changed_only:
        songs = [s for s in songs if len(set(s["scores"]) - {None}) > 1]
    total = len(songs)
    page = songs[offset : offset + SONG_RANKING_PAGE_SIZE]

    # 曲名と歌手名は、表示するぶんだけ取る
    info = Song.objects.select_related("artist").in_bulk([s["song_id"] for s in page])
    rows = [
        {
            "song": info[s["song_id"]],
            "cells": [
                {"rank": rank, "score": score}
                for rank, score in zip(s["ranks"], s["scores"])
            ],
        }
        for s in page
    ]
    loaded = offset + len(rows)
    return {
        "region_id": region_id,
        "artist": artist,
        "selected_user": selected_user,
        "unit": unit,
        "changed_only": changed_only,
        "dates": dates,
        "rows": rows,
        "total_count": total,
        "loaded_count": loaded,
        "remaining_count": max(total - loaded, 0),
    }


@login_required
def song_rank_history_view(request):
    """曲ランキングの推移。月ごと / 年ごとの表。"""
    context = _song_rank_history_page(request, 0)
    context["regions"] = MusicRegion.objects.all()
    context["all_users"] = User.objects.filter(is_active=True).order_by("username")
    return render(request, "songs/song_rank_history.html", context)


@login_required
def song_rank_history_rows_view(request):
    """「もっと見る」用。続きの行をHTML断片として返す。"""
    try:
        offset = max(int(request.GET.get("offset", 0)), 0)
    except ValueError:
        offset = 0
    context = _song_rank_history_page(request, offset)
    return JsonResponse(
        {
            "html": render_to_string(
                "songs/partials/_song_rank_history_rows.html", context, request=request
            ),
            "loaded_count": context["loaded_count"],
            "remaining_count": context["remaining_count"],
        }
    )


# 採点
@login_required
def song_list_view(request):
    query = request.GET.get("q", "")

    # サブクエリでログインユーザーの点数を取得
    user_rating_subquery = Rating.objects.filter(
        user=request.user, song=OuterRef("pk")
    ).values("score")[:1]

    song_qs = Song.objects.select_related("artist", "credit").annotate(
        user_score=Subquery(user_rating_subquery, output_field=IntegerField())
    )

    if query:
        # 名義（例: 桑田佳祐）でも別表記（例: ザ・ハイロウズ）でも引けるようにする。
        # 1歌手が別表記を複数持てるので、別表記の JOIN で同じ曲が複数行になる。
        # distinct() が必要（名義だけなら曲は1件しか指さないので不要だった）。
        song_qs = song_qs.filter(
            Q(title__icontains=query)
            | Q(artist__name__icontains=query)
            | Q(credit__name__icontains=query)
            | Q(artist__aliases__name__icontains=query)
        ).distinct()

    # ソート：歌手名 → 自分の点数（降順）→ 曲名
    song_qs = song_qs.order_by("artist__name", "-user_score", "title")

    paginator = Paginator(song_qs, 100)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    # 点数は user_score として annotate 済みなので、
    # テンプレートに渡すためだけのフォーム生成は行わない
    return render(
        request,
        "songs/song_list.html",
        {
            "page_obj": page_obj,
            "query": query,
        },
    )


# 歌手の曲リスト
@login_required
def artist_song_list_view(request, artist_id):
    artist = get_object_or_404(Artist, pk=artist_id)

    # ユーザー選択（未指定ならログインユーザー）
    users = User.objects.filter(is_active=True).order_by("username")
    selected_user_id = request.GET.get("user")
    selected_user = (
        get_object_or_404(User, id=selected_user_id, is_active=True)
        if selected_user_id
        else request.user
    )
    is_own_page = selected_user == request.user

    # 表示対象は selected_user の点数（他人のページも見られる）
    user_score_subquery = Rating.objects.filter(
        user=selected_user,
        song=OuterRef("pk"),
    ).values("score")[:1]

    user_karaoke_subquery = Rating.objects.filter(
        user=selected_user,
        song=OuterRef("pk"),
    ).values("karaoke_score")[:1]

    songs = list(
        artist.songs.annotate(
            user_score=Subquery(user_score_subquery, output_field=IntegerField()),
            user_karaoke_score=Subquery(
                user_karaoke_subquery,
                output_field=DecimalField(max_digits=6, decimal_places=3),
            ),
        )
        .select_related("artist", "credit")
        .order_by("is_cover", "-user_score", Lower("title"))
    )

    # 点数が変わったことのある曲。履歴のアイコンを出す
    changed_song_ids = set(
        RatingHistory.objects.filter(
            user=selected_user, song__artist=artist, score__isnull=False
        )
        .values("song_id")
        .annotate(n=Count("score", distinct=True))
        .filter(n__gt=1)
        .values_list("song_id", flat=True)
    )

    # 同点は同順位、次は飛ばす（1,1,3…）。
    # prev_score は「未評価(None)の曲が先頭に来ても正しく1位から始まる」よう
    # スコアとして絶対に一致しないセンチネルで初期化する。
    ranked_songs = []
    prev_score = object()
    current_rank = 0
    next_rank = 1

    for song in songs:
        if song.user_score != prev_score:
            current_rank = next_rank

        ranked_songs.append(
            {
                "song": {
                    "song_id": song.id,
                    "song_title": song.title,
                    "artist_id": song.artist_id,
                    "artist_name": song.artist.name,
                    "lyricist": song.lyricist,
                    "composer": song.composer,
                    "year": song.year,
                    "is_cover": song.is_cover,
                    "credit_id": song.credit_id,
                    "credit_name": song.credit.name,
                },
                "rank": current_rank,
                "user_score": song.user_score,
                "user_karaoke_score": song.user_karaoke_score,
                "has_history": song.id in changed_song_ids,
            }
        )

        prev_score = song.user_score
        next_rank += 1

    # datalist 用の既存クリエイター候補（このアーティストで入力済みのもの）
    # 取得済みの songs から組み立てる（以前は artist.songs.all() を3回引き直していた）
    lyricist_suggestions = sorted({s.lyricist for s in songs if s.lyricist})
    composer_suggestions = sorted({s.composer for s in songs if s.composer})
    year_suggestions = sorted({s.year for s in songs if s.year})

    # 名義ドロップダウンの選択肢。Meta.ordering により主名義が先頭に来る。
    credits = list(artist.credits.all())

    return render(
        request,
        "songs/artist_song_list.html",
        {
            "artist": artist,
            # 作詞・作曲・年のリンク先を、この歌手の地域で開くため
            "region_id": artist.region_id,
            "songs": ranked_songs,
            "all_users": users,
            "selected_user": selected_user,
            "is_own_page": is_own_page,
            "lyricist_suggestions": lyricist_suggestions,
            "composer_suggestions": composer_suggestions,
            "year_suggestions": year_suggestions,
            "credits": credits,
            "tieups": tieups_by_song(artist),
            "work_categories": Work.CATEGORY_CHOICES,
            "tieup_usages": SongTieup.USAGE_CHOICES,
        },
    )


# 作詞者・作曲者・年の曲一覧
@login_required
def creator_song_list_view(request):
    creator_type = request.GET.get("type", "")
    creator_name = request.GET.get("name", "").strip()

    if creator_type not in CREATOR_TYPE_LABELS or not creator_name:
        return redirect("lyricist_list")

    creator_label = CREATOR_TYPE_LABELS[creator_type]

    # year は数値カラム。文字列で来るので int に変換してフィルタ
    if creator_type == "year":
        try:
            filter_value = int(creator_name)
        except ValueError:
            return redirect("year_list")
    else:
        filter_value = creator_name

    regions = MusicRegion.objects.all()
    users = User.objects.filter(is_active=True).order_by("username")
    region_id, selected_user = _resolve_region_and_user(request)
    is_own_page = selected_user == request.user

    # selected_user の点数を取る
    user_score_subquery = Rating.objects.filter(
        user=selected_user,
        song=OuterRef("pk"),
    ).values("score")[:1]

    # 検索・ランキングの曲数と揃うよう、カバー曲（と未判定の曲）は出さない
    song_qs = Song.objects.filter(is_cover=False, **{creator_type: filter_value})
    if region_id:
        song_qs = song_qs.filter(artist__region_id=region_id)

    songs = list(
        song_qs.annotate(
            user_score=Subquery(user_score_subquery, output_field=IntegerField())
        )
        .select_related("artist", "credit")
        # 複数の歌手が混ざる画面なので、同点は歌手名 → 曲名の順に並べる
        .order_by("-user_score", Lower("artist__name"), Lower("title"))
    )

    ranked_songs = []
    prev_score = object()  # 最初は必ず一致しないようにセンチネル
    current_rank = 0
    next_rank = 1

    for song in songs:
        if song.user_score != prev_score:
            current_rank = next_rank

        ranked_songs.append(
            {
                "song": {
                    "song_id": song.id,
                    "song_title": song.title,
                    "artist_id": song.artist_id,
                    "artist_name": song.artist.name,
                    "lyricist": song.lyricist,
                    "composer": song.composer,
                    "year": song.year,
                    "is_cover": song.is_cover,
                    "credit_id": song.credit_id,
                    "credit_name": song.credit.name,
                },
                "rank": current_rank,
                "user_score": song.user_score,
            }
        )

        prev_score = song.user_score
        next_rank += 1

    # 表示するメタ列（自分自身は除外）: 作詞別 → 作曲・年, 作曲別 → 作詞・年, 年別 → 作詞・作曲
    extra_columns = [c for c in ("lyricist", "composer", "year") if c != creator_type]

    return render(
        request,
        "songs/creator_song_list.html",
        {
            "creator_type": creator_type,
            "creator_name": creator_name,
            "creator_label": creator_label,
            "regions": regions,
            "region_id": region_id,
            "songs": ranked_songs,
            "all_users": users,
            "selected_user": selected_user,
            "is_own_page": is_own_page,
            "extra_columns": extra_columns,
        },
    )


# 好み度（0〜100）の更新。呼び出し元テンプレートは X-CSRFToken を付けて fetch するため
# csrf_exempt は不要（付けると CSRF 保護が外れるので付けないこと）。
@require_POST
@login_required
def update_rating_view(request):
    user = request.user
    song_id = request.POST.get("song_id")
    score = request.POST.get("score")

    try:
        song = Song.objects.get(pk=song_id)
    except Song.DoesNotExist:
        return JsonResponse({"error": "指定された曲が存在しません"}, status=404)

    if score is None or score.strip() == "":
        return JsonResponse({"error": "スコアが空です"}, status=400)

    try:
        score = int(score)
    except ValueError:
        return JsonResponse({"error": "スコアは整数で入力してください"}, status=400)

    if not (0 <= score <= 100):
        return JsonResponse({"error": "スコアは0〜100で入力してください"}, status=400)

    rating, created = Rating.objects.get_or_create(
        user=user,
        song=song,
        defaults={"score": score},
    )
    if not created:
        rating.score = score
        # karaoke_score を巻き込まないよう更新列を限定する
        rating.save(update_fields=["score", "updated_at"])

    return JsonResponse({"success": True, "score": rating.score})


@login_required
def song_rating_history_view(request):
    """
    ポップアップ用。1曲の好み度の履歴を新しい順に全部返す。
    user を指定しなければログインユーザー本人のもの。
    """
    try:
        song_id = int(request.GET.get("song_id", ""))
    except ValueError:
        return JsonResponse({"error": "song_id が不正です"}, status=400)
    user = request.user
    if request.GET.get("user", "").isdecimal():
        user = get_object_or_404(User, pk=request.GET["user"], is_active=True)

    rows = (
        RatingHistory.objects.filter(user=user, song_id=song_id)
        .order_by("-date")
        .values_list("date", "score")
    )
    return JsonResponse(
        {
            "history": [
                {"date": f"{d:%Y/%m/%d}", "score": score} for d, score in rows
            ]
        }
    )


# カラオケ採点（0〜100、小数3桁）の更新。CSRF については update_rating_view と同じ。
@require_POST
@login_required
def update_karaoke_score_view(request):
    user = request.user
    song_id = request.POST.get("song_id")
    karaoke_score_raw = request.POST.get("karaoke_score", "")

    try:
        song = Song.objects.get(pk=song_id)
    except Song.DoesNotExist:
        return JsonResponse(
            {"success": False, "error": "指定された曲が存在しません"}, status=404
        )

    if karaoke_score_raw is None or karaoke_score_raw.strip() == "":
        karaoke_score = None
    else:
        try:
            karaoke_score = Decimal(karaoke_score_raw)
        except (InvalidOperation, ValueError):
            return JsonResponse(
                {"success": False, "error": "カラオケ点数は数値で入力してください"},
                status=400,
            )
        if not (Decimal("0") <= karaoke_score <= Decimal("100")):
            return JsonResponse(
                {"success": False, "error": "カラオケ点数は0〜100で入力してください"},
                status=400,
            )

    rating, _ = Rating.objects.get_or_create(
        user=user,
        song=song,
        defaults={"karaoke_score": karaoke_score},
    )
    rating.karaoke_score = karaoke_score
    rating.save(update_fields=["karaoke_score", "updated_at"])

    return JsonResponse(
        {
            "success": True,
            "karaoke_score": str(karaoke_score) if karaoke_score is not None else None,
        }
    )


@require_POST
@login_required
def update_cover_view(request):
    """カバー曲フラグの切り替え。is_cover は "true" のときだけ True。"""
    song_id = request.POST.get("song_id")
    is_cover = request.POST.get("is_cover") == "true"

    try:
        song = Song.objects.get(pk=song_id)
    except Song.DoesNotExist:
        return JsonResponse(
            {"success": False, "error": "指定された曲が存在しません"}, status=404
        )

    song.is_cover = is_cover
    song.save(update_fields=["is_cover"])
    return JsonResponse({"success": True, "is_cover": is_cover})


def _extract_indices(post_dict, prefix):
    """
    POSTのキー名から 'prefix' に続く連番（数字）をすべて抽出してソートして返す。
    例: song_title_3, song_title_12 → [3, 12]
    """
    pat = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    idxs = set()
    for k in post_dict.keys():
        m = pat.match(k)
        if m:
            idxs.add(int(m.group(1)))
    return sorted(idxs)


def _parse_year(raw):
    """フォームの年入力を int か None に変換する（空欄・数値以外は None）。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _get_or_create_artist(name, region):
    """
    歌手を name+region で取得 or 作成する（曲追加画面の単一・複数モード共通）。
    (Artist, 曲に付ける ArtistCredit) を返す。

    同名の歌手が無ければ、名義・別表記も含めて探す。誤った表記や別名義で
    入力されたときに、別の歌手を新しく作ってしまわないため。

    Artist.format_name（正規化名）と主名義の ArtistCredit を必ず用意する。
    素の get_or_create だと format_name が NULL のままになり、
    api_views 側の正規化名での突き合わせに引っかからない歌手ができてしまう。
    """
    artist = Artist.objects.filter(
        name=name, region=region
    ).first() or find_artist_by_any_name(name, region=region)
    if artist is None:
        artist, _created = Artist.objects.get_or_create(
            name=name,
            region=region,
            defaults={"format_name": normalize(name)},
        )
    if not artist.format_name:
        artist.format_name = normalize(artist.name)
        artist.save(update_fields=["format_name"])

    return artist, artist.credit_for_input(name)


def _upsert_song(artist, title, *, is_cover, lyricist, composer, year, credit=None):
    """
    曲を1件登録／更新する（曲追加画面の単一・複数モード共通）。

    - 既存曲があれば is_cover は常に上書き、
      作詞/作曲/年は「入力があったときだけ」上書きする（空欄で既存値を消さない）。
    - 同時実行で UNIQUE(title, artist) に衝突した場合も取り直して更新に回す。
    - credit（名義）は新規作成のときだけ設定する。未指定なら主名義。
      既存曲の名義を上書きしないのは、admin で振り分けた結果を
      曲追加画面からの再送信で潰さないため。
    """
    song = Song.objects.filter(title=title, artist=artist).first()

    if song is None:
        if credit is None:
            credit = artist.ensure_primary_credit()
        try:
            return Song.objects.create(
                title=title,
                format_title=normalize(title),
                artist=artist,
                credit=credit,
                is_cover=is_cover,
                lyricist=lyricist or None,
                composer=composer or None,
                year=year,
            )
        except IntegrityError:
            # 並行リクエストなどで先に作られていた場合は既存曲の更新に切り替える
            song = Song.objects.get(title=title, artist=artist)

    song.is_cover = is_cover
    if lyricist:
        song.lyricist = lyricist
    if composer:
        song.composer = composer
    if year is not None:
        song.year = year
    song.save(update_fields=["is_cover", "lyricist", "composer", "year"])
    return song


def _save_bulk_score(user, song, raw_score):
    """曲追加画面の点数欄を保存する。空欄・数値以外・範囲外は無視する。"""
    raw_score = (raw_score or "").strip()
    if not raw_score:
        return
    try:
        score = int(raw_score)
    except ValueError:
        return
    if 0 <= score <= 100:
        Rating.objects.update_or_create(user=user, song=song, defaults={"score": score})


# 曲追加
@login_required
def bulk_add_view(request):
    regions = MusicRegion.objects.all()
    # テンプレートでは id / name / region_id しか使わないため、モデルを組み立てず値だけ取る
    artists = Artist.objects.order_by("name").values("id", "name", "region_id")

    selected_artist_id = request.GET.get("artist_id") or ""
    selected_region_id = ""
    mode = request.GET.get("mode") or request.POST.get("mode") or "single"
    done = request.GET.get("done")

    # 初期表示で出しておく行数（増減可能）
    initial_rows = 5

    # 歌手未選択でもテンプレートが参照するので必ず初期化しておく
    existing_songs = []
    existing_titles_json = "[]"

    if selected_artist_id:
        try:
            sel_artist = Artist.objects.select_related("region").get(
                id=selected_artist_id
            )
            selected_region_id = str(sel_artist.region_id)

            # この歌手の既存曲を取得
            existing_songs = list(
                Song.objects.filter(artist=sel_artist).order_by("title")
            )
            # タイトルだけを JSON にして JS に渡す
            existing_titles_json = json.dumps(
                [s.title for s in existing_songs],
                ensure_ascii=False,
            )
        except Artist.DoesNotExist:
            selected_artist_id = ""
            selected_region_id = ""
            existing_songs = []
            existing_titles_json = "[]"

    # datalist 用：作詞・作曲・年 の既存候補（全曲から重複なしで集める）
    lyricist_suggestions = sorted(
        Song.objects.exclude(lyricist__isnull=True)
        .exclude(lyricist__exact="")
        .values_list("lyricist", flat=True)
        .distinct()
    )
    composer_suggestions = sorted(
        Song.objects.exclude(composer__isnull=True)
        .exclude(composer__exact="")
        .values_list("composer", flat=True)
        .distinct()
    )
    year_suggestions = sorted(
        Song.objects.exclude(year__isnull=True)
        .values_list("year", flat=True)
        .distinct()
    )

    def render_form(error=None):
        ctx = {
            "selected_artist_id": str(selected_artist_id),
            "selected_region_id": str(selected_region_id),
            "artists": artists,
            "regions": regions,
            "initial_rows": initial_rows,
            "range_initial": range(1, initial_rows + 1),
            "mode": mode,
            "done": done,
            "existing_songs": existing_songs,
            "existing_titles_json": existing_titles_json,
            "lyricist_suggestions": lyricist_suggestions,
            "composer_suggestions": composer_suggestions,
            "year_suggestions": year_suggestions,
        }
        if error:
            ctx["error"] = error
        return render(request, "songs/bulk_add.html", ctx)

    if request.method == "POST":
        user = request.user

        if mode == "single":
            # 単一歌手の決定は従来通り
            region_id = request.POST.get("region_id")
            artist_id = request.POST.get("artist_id")
            new_artist_name = request.POST.get("new_artist_name", "").strip()
            credit = None  # None なら主名義

            if artist_id:
                try:
                    artist = Artist.objects.get(id=artist_id)
                except Artist.DoesNotExist:
                    return render_form("選択された歌手が存在しません。")
            elif new_artist_name:
                if not region_id:
                    return render_form(
                        "新しい歌手名を登録する場合、地域を選択してください。"
                    )
                try:
                    region = MusicRegion.objects.get(id=region_id)
                except MusicRegion.DoesNotExist:
                    return render_form("選択された地域が存在しません。")
                # Artist の一意制約は (name, region) なので、検索条件にも region を含める
                artist, credit = _get_or_create_artist(new_artist_name, region)
            else:
                return render_form("歌手を選択するか新規入力してください。")

            # 可変行対応：POSTキーから実在する行番号だけを抽出して回す
            indices = _extract_indices(request.POST, "song_title_")
            for i in indices:
                title = request.POST.get(f"song_title_{i}", "").strip()
                if not title:
                    continue

                song = _upsert_song(
                    artist,
                    title,
                    is_cover=request.POST.get(f"song_is_cover_{i}") == "on",
                    lyricist=request.POST.get(f"song_lyricist_{i}", "").strip(),
                    composer=request.POST.get(f"song_composer_{i}", "").strip(),
                    year=_parse_year(request.POST.get(f"song_year_{i}")),
                    credit=credit,
                )
                _save_bulk_score(user, song, request.POST.get(f"song_score_{i}"))

            return redirect("artist_songs", artist_id=artist.id)

        else:
            # 複数歌手モード：行ごとに歌手が違う。歌手を決められない行は黙って飛ばす。
            touched = set()
            indices = _extract_indices(request.POST, "song_title_")
            for i in indices:
                title = request.POST.get(f"song_title_{i}", "").strip()
                if not title:
                    continue

                artist_id_i = request.POST.get(f"artist_id_{i}")
                new_artist_name_i = request.POST.get(f"new_artist_name_{i}", "").strip()
                region_id_i = request.POST.get(f"region_id_{i}")

                # 行ごとに歌手決定
                artist = None
                credit = None  # None なら主名義
                if artist_id_i:
                    try:
                        artist = Artist.objects.get(id=artist_id_i)
                    except Artist.DoesNotExist:
                        continue
                elif new_artist_name_i:
                    if not region_id_i:
                        continue
                    try:
                        region = MusicRegion.objects.get(id=region_id_i)
                    except MusicRegion.DoesNotExist:
                        continue
                    # Artist の一意制約は (name, region) なので region も検索条件に含める
                    artist, credit = _get_or_create_artist(new_artist_name_i, region)
                else:
                    continue

                song = _upsert_song(
                    artist,
                    title,
                    is_cover=request.POST.get(f"song_is_cover_{i}") == "on",
                    lyricist=request.POST.get(f"song_lyricist_{i}", "").strip(),
                    composer=request.POST.get(f"song_composer_{i}", "").strip(),
                    year=_parse_year(request.POST.get(f"song_year_{i}")),
                    credit=credit,
                )
                _save_bulk_score(user, song, request.POST.get(f"song_score_{i}"))

                touched.add(artist.id)

            if not touched:
                return render_form("有効な入力行がありません。")
            if len(touched) == 1:
                return redirect("artist_songs", artist_id=touched.pop())
            return redirect(f"{request.path}?mode=multi&done=1")

    return render_form()


def signup_view(request):
    if request.method == "POST":
        form = UserCreationForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect("login")  # ユーザー作成後ログイン画面へ
    else:
        form = UserCreationForm()
    return render(request, "registration/signup.html", {"form": form})


def kana_to_hiragana(s: str) -> str:
    if not s:
        return s
    result = []
    for ch in s:
        code = ord(ch)
        # カタカナ → ひらがな
        if 0x30A1 <= code <= 0x30F6:  # ァ〜ヶ
            result.append(chr(code - 0x60))
        else:
            result.append(ch)
    return "".join(result)


# 検索画面の1回あたり表示件数。
# 全件（歌手は邦楽で約1350件）を一度に返すとHTMLが400KB超になり、
# ブラウザ側のパースとDOM構築が重くなるため分割する。
SEARCH_PAGE_SIZE = 200

# 検索画面（歌手 / 作詞 / 作曲 / 年）の種別と、名前列の見出し
SEARCH_KIND_LABELS = {"artist": "歌手", **CREATOR_TYPE_LABELS}

# 並び替えできる列: sort パラメータの値 → (行のキー, 最初のクリックでの向き)
SEARCH_SORT_COLUMNS = {
    "name": ("sort_name", "asc"),
    "year": ("year_range", "asc"),  # (最初の年, 最後の年)。年検索には無い列
    "rating": ("rating_count", "desc"),
    "song": ("song_count", "desc"),
}


def _year_range(first, last):
    """並び替えに使う (最初の年, 最後の年)。年が入った曲が無ければ None。"""
    return None if first is None else (first, last)


def _year_range_label(year_range):
    """(1999, 2003) → '99~'03、1年だけなら '99、年が無ければ空文字。"""
    if year_range is None:
        return ""
    first, last = year_range
    label = f"'{first % 100:02d}"
    return label if first == last else f"{label}~'{last % 100:02d}"


def _artist_search_source(user, region_id):
    """歌手検索の元データ（絞り込み・並び替え前）。曲が無い歌手も含む。"""
    # 曲数と採点数を1本のクエリでまとめて annotate すると
    # (歌手 × 曲 × 評価) の掛け算になった行を DISTINCT で数え直すことになり重い。
    # 曲側・評価側をそれぞれ1回の集計クエリで取り、Python側で突き合わせる。
    song_stats = {
        artist_id: (count, _year_range(first, last))
        for artist_id, count, first, last in Song.objects.filter(is_cover=False)
        .values_list("artist_id")
        .annotate(c=Count("id"), first=Min("year"), last=Max("year"))
    }
    rating_counts = dict(
        Rating.objects.filter(user=user, song__is_cover=False)
        .values_list("song__artist_id")
        .annotate(c=Count("id"))
        .values_list("song__artist_id", "c")
    )

    artist_qs = Artist.objects.all()
    if region_id:
        artist_qs = artist_qs.filter(region_id=region_id)

    bulk_add_url = reverse("bulk_add_songs")
    return [
        {
            "name": a["name"],
            "url": reverse("artist_songs", args=[a["id"]]),
            "count_url": f"{bulk_add_url}?artist_id={a['id']}",
            "song_count": song_stats.get(a["id"], (0, None))[0],
            "year_range": song_stats.get(a["id"], (0, None))[1],
            "rating_count": rating_counts.get(a["id"], 0),
        }
        for a in artist_qs.values("id", "name")
    ]


def _creator_search_source(user, region_id, kind):
    """作詞・作曲・年検索の元データ（絞り込み・並び替え前）。未入力の曲は対象外。"""
    qs = Song.objects.filter(is_cover=False, **{f"{kind}__isnull": False})
    if kind != "year":  # 数値カラムは '' と比較できない
        qs = qs.exclude(**{kind: ""})
    if region_id:
        qs = qs.filter(artist__region_id=region_id)

    # 歌手と違い、曲数と採点数を別クエリにして名前で突き合わせてはいけない。
    # 本番の照合順序（utf8mb4_ja_0900_as_cs）はひらがなとカタカナを同一視するので、
    # GROUP BY の代表値がクエリごとに変わり、名前がキーだと一致しないことがある。
    # 評価は1ユーザー1曲1件なので、対象ユーザーに絞って結合すれば行は増えない。
    counts = (
        qs.annotate(
            my_rating=FilteredRelation("ratings", condition=Q(ratings__user=user))
        )
        .values(kind)
        .annotate(
            song_count=Count("id"),
            rating_count=Count("my_rating__id"),
            first_year=Min("year"),
            last_year=Max("year"),
        )
        .order_by()
    )

    creator_songs_url = reverse("creator_songs")
    region_param = region_id or ""
    return [
        {
            "name": f"{c[kind]}年" if kind == "year" else c[kind],
            "url": f"{creator_songs_url}?"
            + urlencode({"type": kind, "name": c[kind], "region_id": region_param}),
            "song_count": c["song_count"],
            "rating_count": c["rating_count"],
            "year_range": _year_range(c["first_year"], c["last_year"]),
        }
        for c in counts
    ]


def _search_sort_columns(kind):
    """その種別で使える列。年検索では「年」列が名前列と同じ内容になるので外す。"""
    return {
        sort: column
        for sort, column in SEARCH_SORT_COLUMNS.items()
        if not (kind == "year" and sort == "year")
    }


def _search_top_filters(top_ns):
    """
    「採点」プルダウンの選択肢を、ユーザーの表示設定（TOPいくつ）から作る。
    top_ns は昇順（parse_top_ns が保証）。例: (5, 10, 20) →
      未採点あり / 未採点(5~) / 未採点(10~) / 未採点(20~) / 1~4曲 / 5~9曲 / 10~19曲

    未採点(n~) は「n曲以上採点済みで、まだ未採点の曲が残っている」。
    value は、未採点(n~) なら "n~"、曲数の範囲なら上限側の TOP（"10" なら 5~9曲）。
    match は行を残すかどうかの判定。
    """
    filters = [
        {
            "value": "0",
            "label": "未採点あり",
            "match": lambda r: r["song_count"] > r["rating_count"],
        },
    ]

    # ループ内の lambda は変数を既定引数で固定する（遅延評価で最後の値になるのを防ぐ）
    for n in top_ns:
        filters.append(
            {
                "value": f"{n}~",
                "label": f"未採点({n}~)",
                "match": lambda r, n=n: r["song_count"] > r["rating_count"] >= n,
            }
        )

    low = 1
    for n in top_ns:
        # TOP1 の手前（1~0曲）は範囲が無いので出さない
        if low < n:
            filters.append(
                {
                    "value": str(n),
                    "label": f"{low}曲" if low == n - 1 else f"{low}~{n - 1}曲",
                    "match": lambda r, low=low, n=n: low <= r["song_count"] < n,
                }
            )
        low = n
    return filters


def _resolve_search_params(request, kind):
    """検索4画面の共通パラメータ解決。"""
    if "region_id" not in request.GET:
        region_id = DEFAULT_REGION_ID
    else:
        region_id = request.GET.get("region_id") or None

    sort = request.GET.get("sort")
    if sort not in _search_sort_columns(kind):
        sort = "name"
    direction = request.GET.get("dir")
    if direction not in ("asc", "desc"):
        direction = SEARCH_SORT_COLUMNS[sort][1]

    # 設定から消された値がURLに残っていたら「絞り込みなし」に落とす
    top_filters = _search_top_filters(top_ns_for(request.user))
    top = request.GET.get("top", "")
    if top not in [f["value"] for f in top_filters]:
        top = ""

    return {
        "region_id": region_id,
        "q": request.GET.get("q", "").strip(),
        "top": top,
        "top_filters": top_filters,
        "sort": sort,
        "dir": direction,
    }


def _search_results(request, kind, params):
    """絞り込み・並び替え済みの全行を返す。"""
    if kind == "artist":
        rows = _artist_search_source(request.user, params["region_id"])
    else:
        rows = _creator_search_source(request.user, params["region_id"], kind)

    # 採点プルダウン
    for f in params["top_filters"]:
        if f["value"] == params["top"]:
            rows = [r for r in rows if f["match"](r)]

    # 名前の部分一致（大文字小文字・ひらがな/カタカナは無視）
    for r in rows:
        r["sort_name"] = kana_to_hiragana(r["name"].lower())
    if params["q"]:
        q_norm = kana_to_hiragana(params["q"].lower())
        rows = [r for r in rows if q_norm in r["sort_name"]]

    # 先に名前順にしておく。sort は安定なので、件数が同じ行は名前の昇順に並ぶ。
    rows.sort(key=lambda r: r["sort_name"])
    sort_key = SEARCH_SORT_COLUMNS[params["sort"]][0]
    # 年が分からない行は、昇順・降順どちらでも末尾に置く。
    blank = [r for r in rows if r[sort_key] is None]
    rows = [r for r in rows if r[sort_key] is not None]
    rows.sort(key=lambda r: r[sort_key], reverse=params["dir"] == "desc")

    return rows + blank


def _search_page(rows, offset):
    """1ページぶんを切り出し、表示用の年の範囲を付けて返す。"""
    shown = rows[offset : offset + SEARCH_PAGE_SIZE]
    for r in shown:
        r["year_label"] = _year_range_label(r["year_range"])
    return shown


def _search_headers(request, kind, params):
    """
    見出し行。クリックすると並び替えるリンクを持たせる。
    表示は200件ずつなので、並び替えはブラウザ側ではなくサーバー側で全件に対して行う。
    """
    labels = {
        "name": "歌手名" if kind == "artist" else SEARCH_KIND_LABELS[kind],
        "year": "年",
        "rating": "採点",
        "song": "曲数",
    }
    headers = []
    for sort, (_, first_dir) in _search_sort_columns(kind).items():
        active = sort == params["sort"]
        if active:
            next_dir = "asc" if params["dir"] == "desc" else "desc"
        else:
            next_dir = first_dir

        query = request.GET.copy()
        query["sort"] = sort
        query["dir"] = next_dir
        headers.append(
            {
                "label": labels[sort],
                "url": f"?{query.urlencode()}",
                "arrow": ("▼" if params["dir"] == "desc" else "▲") if active else "",
            }
        )
    return headers


# 歌手・作詞・作曲・年の検索（kind は urls.py で指定）
@login_required
def search_view(request, kind):
    params = _resolve_search_params(request, kind)
    rows = _search_results(request, kind, params)
    shown = _search_page(rows, 0)

    # 種別を切り替えても地域は引き継ぐ。検索文字・採点・並び順はリセットする。
    region_qs = urlencode({"region_id": params["region_id"] or ""})

    return render(
        request,
        "songs/search.html",
        {
            **params,
            "kind_label": SEARCH_KIND_LABELS[kind],
            "kind_options": [
                {
                    "label": label,
                    "url": f"{reverse(f'{k}_search')}?{region_qs}",
                    "selected": k == kind,
                }
                for k, label in SEARCH_KIND_LABELS.items()
            ],
            "headers": _search_headers(request, kind, params),
            "rows": shown,
            "show_year": kind != "year",
            "rows_url": reverse(f"{kind}_search_rows"),
            "regions": MusicRegion.objects.all(),
            "loaded_count": len(shown),
            "remaining_count": len(rows) - len(shown),
        },
    )


@login_required
def search_rows_view(request, kind):
    """「もっと見る」用。続きの行をHTML断片として返す。"""
    rows = _search_results(request, kind, _resolve_search_params(request, kind))

    try:
        offset = max(int(request.GET.get("offset", 0)), 0)
    except ValueError:
        offset = 0

    shown = _search_page(rows, offset)
    loaded = offset + len(shown)

    html = render_to_string(
        "songs/partials/_search_rows.html",
        {"rows": shown, "show_year": kind != "year"},
        request=request,
    )

    return JsonResponse(
        {
            "html": html,
            "loaded_count": loaded,
            "remaining_count": max(len(rows) - loaded, 0),
        }
    )


@login_required
def artist_year_heatmap_view(request):
    users = User.objects.filter(is_active=True).order_by("username")

    selected_user_id = request.GET.get("user")
    selected_user = (
        get_object_or_404(User, id=selected_user_id, is_active=True)
        if selected_user_id
        else request.user
    )

    this_year = timezone.localdate().year

    # このユーザーの最小year（何もなければ fallback）
    agg = ArtistYearPreference.objects.filter(user=selected_user).aggregate(
        min_year=Min("year")
    )
    user_min_year = agg["min_year"] or 2000

    # GET指定があれば優先、無ければ「最小year～今年」
    def _get_int(name, default):
        v = request.GET.get(name)
        if v is None or v == "":
            return default
        try:
            return int(v)
        except ValueError:
            return default

    year_from = _get_int("from", user_min_year)
    year_to = _get_int("to", this_year)

    if year_from > year_to:
        year_from, year_to = year_to, year_from

    years = list(range(year_from, year_to + 1))

    birth_year = (
        UserProfile.objects.filter(user=selected_user)
        .values_list("birth_year", flat=True)
        .first()
    )

    age_row = None
    if birth_year:
        age_row = [y - birth_year for y in years]

    # 表示対象アーティスト：このユーザーに1件でもprefがあるartistだけ
    # 並び順：そのartistの最小year昇順 → name
    # そのアーティストの最小year（=最初の行）
    first_year_sq = (
        ArtistYearPreference.objects.filter(user=selected_user, artist=OuterRef("pk"))
        .order_by("year")
        .values("year")[:1]
    )

    # その最小yearのscore（=最初の行のscore）
    first_year_score_sq = (
        ArtistYearPreference.objects.filter(user=selected_user, artist=OuterRef("pk"))
        .order_by("year")
        .values("score")[:1]
    )

    artists = (
        Artist.objects.filter(year_prefs__user=selected_user)
        .annotate(
            first_year=Subquery(first_year_sq, output_field=IntegerField()),
            first_year_score=Coalesce(
                Subquery(first_year_score_sq, output_field=IntegerField()), 0
            ),
        )
        .order_by("first_year", "-first_year_score", "name")
        .distinct()
    )

    artists = list(artists)

    # 追加候補（プルダウン用）：全アーティスト（全地域込み）
    all_artists_for_add = list(Artist.objects.all().order_by("name"))

    prefs = ArtistYearPreference.objects.filter(
        user=selected_user,
        year__gte=year_from,
        year__lte=year_to,
        artist__in=artists,
    ).values("artist_id", "year", "score")

    pref_map = {f'{p["artist_id"]}:{p["year"]}': p["score"] for p in prefs}

    return render(
        request,
        "songs/artist_year_heatmap.html",
        {
            "all_users": users,
            "selected_user": selected_user,
            "is_own_page": (selected_user == request.user),
            "artists": artists,
            "all_artists_for_add": all_artists_for_add,
            "years": years,
            "year_from": year_from,
            "year_to": year_to,
            "pref_map_json": json.dumps(pref_map, ensure_ascii=False),
            "birth_year": birth_year,
            "age_row": age_row,
        },
    )


def _parse_json_body(request):
    """
    リクエストボディの JSON を dict として読む。
    戻り値: (payload, error_response) — 失敗時は payload が None。
    """
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, JsonResponse({"error": "JSONが不正です"}, status=400)
    if not isinstance(payload, dict):
        return None, JsonResponse({"error": "JSONが不正です"}, status=400)
    return payload, None


def _resolve_heatmap_target_user(request, payload):
    """
    ヒートマップ更新APIの保存先ユーザーを決める。
    user_id 未指定ならログインユーザー。他人を指定できるのは staff のみ。
    戻り値: (target_user, error_response) — エラー時は target_user が None。
    """
    raw_user_id = payload.get("user_id")
    if not raw_user_id:
        return request.user, None

    try:
        user_id = int(raw_user_id)
    except (TypeError, ValueError):
        return None, JsonResponse({"error": "user_idが不正です"}, status=400)

    if (not request.user.is_staff) and (user_id != request.user.id):
        return None, JsonResponse({"error": "権限がありません"}, status=403)
    return get_object_or_404(User, id=user_id), None


@require_POST
@login_required
@transaction.atomic
def artist_year_heatmap_bulk_save(request):
    payload, error = _parse_json_body(request)
    if error:
        return error

    items = payload.get("items") or []
    if not isinstance(items, list):
        return JsonResponse({"error": "itemsが不正です"}, status=400)

    target_user, error = _resolve_heatmap_target_user(request, payload)
    if error:
        return error

    # 入力を (artist_id, year, score) に正規化。score は 0〜4 にクランプし、
    # 数値化できない行は捨てる（画面側の一括送信に壊れた行が混ざっても止めない）。
    cleaned = []
    for it in items:
        try:
            aid = int(it.get("artist_id"))
            year = int(it.get("year"))
            score = int(it.get("score"))
        except (AttributeError, TypeError, ValueError):
            continue
        cleaned.append((aid, year, min(max(score, 0), 4)))

    if not cleaned:
        return JsonResponse({"success": True, "deleted": 0, "created": 0, "updated": 0})

    artist_ids = list({a for a, _, _ in cleaned})
    years = list({y for _, y, _ in cleaned})

    existing = ArtistYearPreference.objects.filter(
        user=target_user,
        artist_id__in=artist_ids,
        year__in=years,
    )
    existing_map = {(p.artist_id, p.year): p for p in existing}

    to_update = []
    to_create = []
    to_delete_ids = []

    for aid, year, score in cleaned:
        key = (aid, year)
        obj = existing_map.get(key)

        if score == 0:
            # 1以上→0 は削除 / 未登録→0 は何もしない
            if obj:
                to_delete_ids.append(obj.id)
            continue

        # score 1〜4 は upsert
        if obj:
            if obj.score != score:
                obj.score = score
                to_update.append(obj)
        else:
            to_create.append(
                ArtistYearPreference(
                    user=target_user, artist_id=aid, year=year, score=score
                )
            )

    deleted = 0
    if to_delete_ids:
        deleted = ArtistYearPreference.objects.filter(id__in=to_delete_ids).delete()[0]

    created = 0
    if to_create:
        ArtistYearPreference.objects.bulk_create(to_create, ignore_conflicts=True)
        created = len(to_create)

    updated = 0
    if to_update:
        ArtistYearPreference.objects.bulk_update(to_update, ["score"])
        updated = len(to_update)

    return JsonResponse(
        {"success": True, "deleted": deleted, "created": created, "updated": updated}
    )


@require_POST
@login_required
@transaction.atomic
def artist_year_heatmap_range_set(request):
    payload, error = _parse_json_body(request)
    if error:
        return error

    try:
        artist_id = int(payload.get("artist_id"))
        y_from = int(payload.get("from"))
        y_to = int(payload.get("to"))
        score = int(payload.get("score"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "パラメータが不正です"}, status=400)

    if y_from > y_to:
        y_from, y_to = y_to, y_from
    score = min(max(score, 0), 4)

    target_user, error = _resolve_heatmap_target_user(request, payload)
    if error:
        return error

    years = list(range(y_from, y_to + 1))

    if score == 0:
        # 範囲を削除（作成しない）
        deleted = ArtistYearPreference.objects.filter(
            user=target_user, artist_id=artist_id, year__in=years
        ).delete()[0]
        return JsonResponse(
            {"success": True, "count": len(years), "deleted": deleted, "mode": "delete"}
        )

    # score 1〜4 は upsert
    existing = ArtistYearPreference.objects.filter(
        user=target_user, artist_id=artist_id, year__in=years
    )
    existing_by_year = {p.year: p for p in existing}

    to_update = []
    to_create = []

    for y in years:
        obj = existing_by_year.get(y)
        if obj:
            if obj.score != score:
                obj.score = score
                to_update.append(obj)
        else:
            to_create.append(
                ArtistYearPreference(
                    user=target_user, artist_id=artist_id, year=y, score=score
                )
            )

    if to_create:
        ArtistYearPreference.objects.bulk_create(to_create, ignore_conflicts=True)
    if to_update:
        ArtistYearPreference.objects.bulk_update(to_update, ["score"])

    return JsonResponse({"success": True, "count": len(years), "mode": "upsert"})


@require_POST
@login_required
@transaction.atomic
def artist_year_heatmap_add_artist(request):
    payload, error = _parse_json_body(request)
    if error:
        return error

    try:
        artist_id = int(payload.get("artist_id"))
    except (TypeError, ValueError):
        return JsonResponse({"error": "パラメータが不正です"}, status=400)

    target_user, error = _resolve_heatmap_target_user(request, payload)
    if error:
        return error

    year = timezone.localdate().year

    # 追加直後に行が消えないよう、初期値は 0 ではなく 1（score=0 は削除扱いのため）
    obj, created = ArtistYearPreference.objects.get_or_create(
        user=target_user,
        artist_id=artist_id,
        year=year,
        defaults={"score": 1},
    )
    if not created and obj.score == 0:
        obj.score = 1
        obj.save(update_fields=["score"])

    return JsonResponse({"success": True, "year": year, "created": created})


# ---------------------------------------------------------------------------
# 表示設定（ヘッダー右上のアイコンから開くポップアップ）
# ---------------------------------------------------------------------------


@login_required
def user_settings_view(request):
    """
    ログイン中のユーザー自身の表示設定を読み書きする。
      GET : 現在の設定を返す（ポップアップを開いたときに読みにくる）
      POST: top_ns を保存する
    管理画面に入れない一般ユーザーでも、自分の設定だけはここから変えられる。
    """
    if request.method == "POST":
        try:
            ns = parse_top_ns(request.POST.get("top_ns", ""))
        except ValidationError as e:
            return JsonResponse(
                {"success": False, "error": " / ".join(e.messages)}, status=400
            )

        UserProfile.objects.update_or_create(
            user=request.user, defaults={"top_ns_csv": format_top_ns(ns)}
        )
        return JsonResponse({"success": True, "top_ns": format_top_ns(ns)})

    return JsonResponse(
        {"success": True, "top_ns": format_top_ns(top_ns_for(request.user))}
    )


# ---------------------------------------------------------------------------
# 管理者用：作詞・作曲・年の未入力曲の一括入力
# ---------------------------------------------------------------------------

# 未入力の曲ページは歌手単位でページ分けする（1ページの歌手数）
MISSING_CREDITS_PAGE_SIZE = 50


def _is_superuser(user):
    return user.is_active and user.is_superuser


@login_required
@user_passes_test(_is_superuser)
def missing_credits_view(request):
    """
    作詞・作曲・年のいずれかが未入力の曲を一覧し、まとめて保存する。

    未入力は NULL のほかに空文字もヒットさせる（現状データは NULL のみだが念のため）。
    保存は「表示時から値が変わった項目」だけ更新する。
    """
    if request.method == "POST":
        page = request.POST.get("page", "1")
        filter_qs = request.POST.get("filter_qs", "")
        ids = [int(i) for i in request.POST.getlist("song_id") if i.isdigit()]
        artist_ids = [int(i) for i in request.POST.getlist("artist_id") if i.isdigit()]

        errors = []
        saved = 0
        try:
            with transaction.atomic():
                # 曲の行の歌手名は「表示時の歌手名」と比べるので、歌手の行の改名より前に控えておく
                shown_artist_names = dict(
                    Song.objects.filter(pk__in=ids).values_list("pk", "artist__name")
                )
                saved = _save_artist_names(request.POST, artist_ids, errors)
                saved += _save_missing_credits(request.POST, ids, errors, shown_artist_names)
                if errors:
                    # 1件でも失敗したら全部取り消す
                    raise _MissingCreditsRollback
        except _MissingCreditsRollback:
            for e in errors:
                messages.error(request, e)
            return _render_missing_credits(
                request, page, QueryDict(filter_qs), posted=request.POST
            )

        messages.success(request, f"{saved}件を保存しました。")
        params = QueryDict(filter_qs, mutable=True)
        params["page"] = page
        return redirect(f"{reverse('missing_credits')}?{params.urlencode()}")

    return _render_missing_credits(request, request.GET.get("page", "1"), request.GET)


class _MissingCreditsRollback(Exception):
    pass


def _rename_artist(artist, new_name):
    """Artist の名前を変える。主名義（ArtistCredit）の表記も合わせる。"""
    old_name = artist.name
    artist.name = new_name
    artist.format_name = normalize(new_name)
    artist.save(update_fields=["name", "format_name"])

    credit = artist.credits.filter(is_primary=True).first()
    if credit and credit.name == old_name:
        # 同じ歌手に新しい名前の別名義が既にあるときは unique に当たるので触らない
        if not artist.credits.filter(name=new_name).exclude(pk=credit.pk).exists():
            credit.name = new_name
            credit.format_name = normalize(new_name)
            credit.save(update_fields=["name", "format_name"])


def _move_song_to_artist(song, target):
    """曲を別の Artist に付け替える。名義も付け替え先のものにする。"""
    old_credit = song.credit
    if old_credit.is_primary:
        new_credit = target.ensure_primary_credit()
    else:
        # 別名義（例: 桑田佳祐）の曲なら、付け替え先にも同じ名義を用意する
        new_credit = target.resolve_credit(old_credit.name)
    song.artist = target
    song.credit = new_credit


def _save_artist_names(post, artist_ids, errors):
    """
    歌手の行での改名を保存する。保存した歌手数を返す。
    同じ地域に同名の歌手が既にいる場合はエラーにする（統合は別機能で行う）。
    """
    saved = 0
    for artist in Artist.objects.filter(pk__in=artist_ids):
        new_name = post.get(f"artist_name_{artist.pk}", "").strip()
        if not new_name:
            errors.append(f"{artist.name}：歌手名が空です")
            continue
        if new_name == artist.name:
            continue
        dup = (
            Artist.objects.filter(name=new_name, region_id=artist.region_id)
            .exclude(pk=artist.pk)
            .exists()
        )
        if dup:
            errors.append(
                f"{artist.name}：同じ地域に「{new_name}」が既にいるため改名できません"
                "（曲ごとに付け替えるか、歌手の統合を使ってください）"
            )
            continue
        _rename_artist(artist, new_name)
        saved += 1
    return saved


def _save_missing_credits(post, ids, errors, shown_artist_names):
    """
    一覧の入力内容を保存する。保存した曲数を返し、問題は errors に積む。
    呼び出し側の transaction.atomic() の中で動かす前提。

    曲の行の歌手名（付け替え）:
      - 同じ地域に同名の Artist が既にある → この曲だけその Artist に付け替える
      - 無い → 同じ地域に新しい Artist を作り、この曲だけ付け替える
      付け替えで曲が0件になった元の Artist は削除する。
      歌手そのものの改名は歌手の行で行う（_save_artist_names）。
    """
    songs = Song.objects.select_related("artist", "credit").in_bulk(ids)
    # 比較は「表示時の値」（shown_artist_names: 歌手の行の改名より前に控えたもの）と行う。
    # 歌手の行で改名しても、触っていない曲の行が古い名前で付け替えに来ないようにするため。
    orig_artist_names = shown_artist_names

    saved = 0
    moved_from = set()  # 付け替えで曲が抜けた Artist（最後に0曲なら削除する）
    for song_id in ids:
        song = songs.get(song_id)
        if song is None:
            continue
        label = song.title
        changed = []

        # --- 歌手名 ---
        new_artist_name = post.get(f"artist_{song_id}", "").strip()
        if not new_artist_name:
            errors.append(f"{label}：歌手名が空です")
            continue
        if new_artist_name != orig_artist_names.get(song_id, song.artist.name):
            artist = Artist.objects.get(pk=song.artist_id)  # 歌手の行で改名済みかもしれない
            if artist.name != new_artist_name:
                target = (
                    Artist.objects.filter(name=new_artist_name, region_id=artist.region_id)
                    .exclude(pk=artist.pk)
                    .first()
                )
                if target is None:
                    target = Artist.objects.create(
                        name=new_artist_name,
                        format_name=normalize(new_artist_name),
                        region_id=artist.region_id,
                    )
                moved_from.add(song.artist_id)
                _move_song_to_artist(song, target)
                changed += ["artist", "credit"]

        # --- カバー ---
        # チェックボックスは OFF だと送られてこないので、表示したかどうかを cover_shown_ で見る。
        # 未判定（NULL）の曲は、ON にしたときだけ True にする（触っていなければ NULL のまま）。
        if f"cover_shown_{song_id}" in post:
            checked = f"cover_{song_id}" in post
            if (song.is_cover is None and checked) or (
                song.is_cover is not None and song.is_cover != checked
            ):
                song.is_cover = checked
                changed.append("is_cover")

        # --- 名義（Song.credit） ---
        # 付け替えた曲は付け替え先の名義になっているので、プルダウンの値は使わない
        raw_credit = post.get(f"credit_{song_id}", "")
        if "artist" not in changed and raw_credit.isdigit() and int(raw_credit) != song.credit_id:
            credit = ArtistCredit.objects.filter(pk=int(raw_credit)).first()
            if credit is None or credit.artist_id != song.artist_id:
                errors.append(f"{label}：選んだ名義がこの歌手のものではありません")
                continue
            song.credit = credit
            changed.append("credit")

        # --- 曲名 ---
        new_title = post.get(f"title_{song_id}", "").strip()
        if not new_title:
            errors.append(f"{label}：曲名が空です")
            continue
        if new_title != song.title or "artist" in changed:
            dup = (
                Song.objects.filter(artist_id=song.artist_id, title=new_title)
                .exclude(pk=song.pk)
                .exists()
            )
            if dup:
                errors.append(
                    f"{label}：「{song.artist.name}」に「{new_title}」は既に登録されています"
                )
                continue
            if new_title != song.title:
                song.title = new_title
                song.format_title = normalize(new_title)
                changed += ["title", "format_title"]

        # --- 作詞・作曲 ---
        for field in ("lyricist", "composer"):
            value = post.get(f"{field}_{song_id}", "").strip() or None
            if value != getattr(song, field):
                setattr(song, field, value)
                changed.append(field)

        # --- 年 ---
        raw_year = post.get(f"year_{song_id}", "").strip()
        if raw_year:
            try:
                year = int(raw_year)
            except ValueError:
                errors.append(f"{label}：年は数値で入力してください（{raw_year}）")
                continue
        else:
            year = None
        if year != song.year:
            song.year = year
            changed.append("year")

        if changed:
            try:
                with transaction.atomic():
                    song.save(update_fields=changed)
            except IntegrityError:
                errors.append(f"{label}：保存できませんでした（重複の可能性があります）")
                continue
            saved += 1

    if not errors and moved_from:
        # 曲が0件になった歌手を消す（名義・別表記・年表の好き度は CASCADE で一緒に消える）
        Artist.objects.filter(pk__in=moved_from, songs__isnull=True).delete()

    return saved


def _missing_credits_filters(params):
    """
    GET パラメータからフィルタ値を取り出す。
    パラメータ自体が無い（初回表示）ときは 邦楽 / オリジナル を既定にし、
    「全て」は "all" で明示的に区別する。
    """
    return {
        "region": params.get("region", "1"),
        "cover": params.get("cover", "0"),
        "artist": params.get("artist", "").strip(),
        "title": params.get("title", "").strip(),
    }


def _missing_credits_queryset(filters):
    """未入力の曲ページの一覧（フィルタ適用後）。画面表示と CSV エクスポートで共用する。"""
    qs = (
        Song.objects.filter(
            Q(lyricist__isnull=True)
            | Q(lyricist="")
            | Q(composer__isnull=True)
            | Q(composer="")
            | Q(year__isnull=True)
        )
        .select_related("artist", "credit")
        .order_by("artist__name", "title", "id")
    )
    if filters["region"] != "all" and filters["region"].isdigit():
        qs = qs.filter(artist__region_id=int(filters["region"]))
    if filters["cover"] == "0":
        qs = qs.filter(is_cover=False)
    elif filters["cover"] == "1":
        qs = qs.filter(is_cover=True)
    if filters["artist"]:
        # 別名義（桑田佳祐 など）でも引っかかるように名義名も見る
        qs = qs.filter(
            Q(artist__name__icontains=filters["artist"])
            | Q(credit__name__icontains=filters["artist"])
        )
    if filters["title"]:
        qs = qs.filter(title__icontains=filters["title"])
    return qs


def _render_missing_credits(request, page_number, params, posted=None):
    filters = _missing_credits_filters(params)
    qs = _missing_credits_queryset(filters)

    # 歌手単位でページ分けする（1人の歌手の曲がページをまたがないように）
    artist_qs = (
        Artist.objects.filter(pk__in=qs.values("artist_id"))
        .order_by("name", "id")
        .prefetch_related("credits")
    )
    page = Paginator(artist_qs, MISSING_CREDITS_PAGE_SIZE).get_page(page_number)
    page_artists = list(page.object_list)

    songs_by_artist = defaultdict(list)
    for song in qs.filter(artist_id__in=[a.pk for a in page_artists]):
        songs_by_artist[song.artist_id].append(song)

    groups = []
    for artist in page_artists:
        rows = []
        for song in songs_by_artist.get(artist.pk, []):
            if posted is not None:
                # バリデーションエラー時は入力途中の値を戻す
                title = posted.get(f"title_{song.id}", song.title)
                artist_name = posted.get(f"artist_{song.id}", artist.name)
                lyricist = posted.get(f"lyricist_{song.id}", "")
                composer = posted.get(f"composer_{song.id}", "")
                year = posted.get(f"year_{song.id}", "")
                credit_id = posted.get(f"credit_{song.id}", str(song.credit_id))
                is_cover = f"cover_{song.id}" in posted
            else:
                title = song.title
                artist_name = artist.name
                lyricist = song.lyricist or ""
                composer = song.composer or ""
                year = "" if song.year is None else song.year
                credit_id = str(song.credit_id)
                is_cover = bool(song.is_cover)
            rows.append(
                {
                    "song": song,
                    "title": title,
                    "artist_name": artist_name,
                    "lyricist": lyricist,
                    "composer": composer,
                    "year": year,
                    "credit_id": credit_id,
                    "is_cover": is_cover,
                    "google_q": f"{song.title} {song.credit.name} 作詞 作曲 リリース日",
                }
            )
        groups.append(
            {
                "artist": artist,
                "name": (
                    posted.get(f"artist_name_{artist.pk}", artist.name)
                    if posted is not None
                    else artist.name
                ),
                "rows": rows,
                "credits": list(artist.credits.all()),
            }
        )

    return render(
        request,
        "songs/missing_credits.html",
        {
            "page": page,
            "groups": groups,
            "total": qs.count(),
            "artist_total": page.paginator.count,
            # 歌手名・曲名で絞り込んでいるときは最初から全部開いておく
            "expand_all": bool(filters["artist"] or filters["title"]),
            "filters": filters,
            "regions": MusicRegion.objects.order_by("id"),
            # ページ送り・保存後のリダイレクトでフィルタを引き継ぐためのクエリ文字列
            "filter_qs": urlencode(filters),
        },
    )


def _csv_cell(row, key):
    """CSV のセル値。空欄と "NULL"（大文字小文字問わず）は None とみなす。"""
    value = (row.get(key) or "").strip()
    if not value or value.upper() == "NULL":
        return None
    return value


def _decode_csv(raw):
    """UTF-8（BOM 有無）→ Shift_JIS(cp932) の順に試す。Excel 保存の CSV 対策。"""
    for enc in ("utf-8-sig", "cp932"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return None


@require_POST
@login_required
@user_passes_test(_is_superuser)
def missing_credits_import_view(request):
    """
    CSV（列: Artist, Song, lyricist, composer, year）から作詞・作曲・年を埋める。

    - Artist / Song が空の行、歌手名・曲名が完全一致する曲が無い行はスキップ
      （歌手名は本名義・別名義・別表記のどれかと一致すればよい）
    - 曲側で既に入力済みの項目は上書きしない（未入力の項目だけ埋める）
    - CSV 側が空の項目は更新しない
    完全一致は Python 側で比較する（MySQL の照合順序は大文字小文字などを区別しないため）。
    """
    filter_qs = request.POST.get("filter_qs", "")
    back = f"{reverse('missing_credits')}?{filter_qs}"

    upload = request.FILES.get("csv_file")
    if not upload:
        messages.error(request, "CSVファイルを選択してください。")
        return redirect(back)

    text = _decode_csv(upload.read())
    if text is None:
        messages.error(request, "CSVの文字コードを判別できませんでした（UTF-8 か Shift_JIS で保存してください）。")
        return redirect(back)

    reader = csv.DictReader(io.StringIO(text))
    reader.fieldnames = [(f or "").strip() for f in (reader.fieldnames or [])]
    if not {"Artist", "Song"} <= set(reader.fieldnames):
        messages.error(request, "CSVの1行目に Artist, Song 列が必要です。")
        return redirect(back)

    rows = []
    skipped_blank = 0
    for line_no, row in enumerate(reader, start=2):
        artist_name = _csv_cell(row, "Artist")
        title = _csv_cell(row, "Song")
        if not artist_name or not title:
            skipped_blank += 1
            continue
        rows.append((line_no, artist_name, title, row))

    # 曲名で候補をまとめて取ってきて、(歌手名, 曲名) の完全一致で引けるようにする。
    # 歌手名は本名義（Artist.name）・別名義（ArtistCredit）・別表記（ArtistAlias）の
    # どれで書かれていても当たるよう、全部の名前をキーとして登録しておく。
    songs_by_key = defaultdict(list)
    titles = list({t for _, _, t, _ in rows})
    for i in range(0, len(titles), 500):
        candidates = (
            Song.objects.filter(title__in=titles[i:i + 500])
            .select_related("artist")
            .prefetch_related("artist__credits", "artist__aliases")
        )
        for song in candidates:
            names = {song.artist.name}
            names.update(c.name for c in song.artist.credits.all())
            names.update(a.name for a in song.artist.aliases.all())
            for name in names:
                songs_by_key[(name, song.title)].append(song)

    not_found = []
    bad_years = []
    to_update = {}
    for line_no, artist_name, title, row in rows:
        songs = songs_by_key.get((artist_name, title))
        if not songs:
            not_found.append(f"{line_no}行目 {artist_name} / {title}")
            continue

        values = {
            "lyricist": _csv_cell(row, "lyricist"),
            "composer": _csv_cell(row, "composer"),
        }
        raw_year = _csv_cell(row, "year")
        if raw_year is not None:
            try:
                values["year"] = int(raw_year)
            except ValueError:
                bad_years.append(f"{line_no}行目 {artist_name} / {title}：{raw_year}")

        # 同名の歌手が地域違いで複数いる場合は、一致した曲すべてに入れる
        for song in songs:
            for field, value in values.items():
                if value is None:
                    continue
                current = getattr(song, field)
                if current is None or current == "":
                    setattr(song, field, value)
                    to_update[song.pk] = song

    with transaction.atomic():
        Song.objects.bulk_update(list(to_update.values()), ["lyricist", "composer", "year"], batch_size=500)

    messages.success(
        request,
        f"CSVインポート：{len(to_update)}曲を更新しました"
        f"（対象 {len(rows)}行 / 歌手名・曲名が空でスキップ {skipped_blank}行 / 該当なし {len(not_found)}行）",
    )
    if bad_years:
        messages.error(request, "年が数値でないため年だけスキップ：" + "、".join(bad_years[:20])
                       + (f" ほか{len(bad_years) - 20}件" if len(bad_years) > 20 else ""))
    if not_found:
        messages.warning(request, "該当なし：" + "、".join(not_found[:20])
                         + (f" ほか{len(not_found) - 20}件" if len(not_found) > 20 else ""))
    return redirect(back)


@require_POST
@login_required
@user_passes_test(_is_superuser)
def missing_credits_fetch_view(request):
    """
    1曲ぶん、外部API（MusicBrainz → VocaDB → iTunes）から作詞・作曲・年を取得して返す。
    DB には保存しない（画面の入力欄に入れるだけ。保存はいつもの「保存」ボタンで）。

    歌手名・曲名・作詞・作曲・年は画面上の現在値（未保存の編集を含む）を受け取り、
    空の項目だけを取りに行く。
    """
    # 重い依存（musicbrainzngs / jaconv）はこの画面を使うときだけ読む
    from .credit_fetch import fetch_credits_for_song

    try:
        song = Song.objects.select_related("artist", "credit").get(
            pk=int(request.POST.get("song_id", ""))
        )
    except (Song.DoesNotExist, ValueError):
        return JsonResponse({"success": False, "error": "曲が存在しません"}, status=404)

    current = {f: request.POST.get(f, "").strip() for f in ("lyricist", "composer", "year")}
    try:
        result = fetch_credits_for_song(
            song,
            artist_name=request.POST.get("artist"),
            title=request.POST.get("title"),
            current=current,
        )
    except Exception as e:  # 外部API起因の想定外エラーは画面に出して終わる
        return JsonResponse({"success": False, "error": f"取得に失敗しました: {e}"}, status=502)

    if result.get("_skipped"):
        return JsonResponse({"success": True, "fields": {}, "message": "未入力の項目がありません"})
    if "_error" in result:
        return JsonResponse({"success": False, "error": result["_error"]}, status=502)

    fields = {
        f: {"value": value, "source": source}
        for f, (value, source) in result.get("fields", {}).items()
    }
    diag_lines = [
        "試した表記: " + " / ".join(f"{a}｜{t}" for a, t in result.get("pairs", [])),
    ]
    for api, meta in (result.get("diagnostics") or {}).items():
        others = list(dict.fromkeys(o for o in meta.get("other_artists", []) if o))[:5]
        line = (
            f"{api}: 曲名一致={int(bool(meta.get('title_hit')))} "
            f"歌手一致={int(bool(meta.get('artist_hit')))} "
            f"両方一致={int(bool(meta.get('both_hit')))}"
        )
        if others:
            line += "（曲名一致の別歌手: " + " | ".join(others) + "）"
        diag_lines.append(line)
    if result.get("skipped_apis"):
        diag_lines.append("設定で呼ばないAPI: " + ", ".join(result["skipped_apis"]))
    if result.get("note"):
        diag_lines.append("note: " + result["note"])

    return JsonResponse(
        {
            "success": True,
            "fields": fields,
            "still_missing": result.get("still_missing", []),
            "diagnostics": "\n".join(diag_lines),
        }
    )


@login_required
@user_passes_test(_is_superuser)
def missing_credits_export_view(request):
    """
    未入力の曲ページの一覧（フィルタ適用後・全ページ分）を CSV で返す。
    形式は CSV インポートと同じ（Artist, Song, lyricist, composer, year）。
    全項目を "" で囲う。Excel でそのまま開けるよう UTF-8（BOM付き）にする。
    """
    filters = _missing_credits_filters(request.GET)
    qs = _missing_credits_queryset(filters)

    buf = io.StringIO()
    writer = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(["Artist", "Song", "lyricist", "composer", "year"])
    for song in qs.iterator():
        writer.writerow([
            song.artist.name,
            song.title,
            song.lyricist or "",
            song.composer or "",
            "" if song.year is None else song.year,
        ])

    filename = f"missing_credits_{timezone.localtime():%Y%m%d_%H%M%S}.csv"
    response = HttpResponse("\ufeff" + buf.getvalue(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@require_POST
@login_required
@user_passes_test(_is_superuser)
def missing_credits_delete_view(request):
    """
    曲を1件削除する。採点（Rating）は Rating.song の on_delete=CASCADE で一緒に消える。
    （Django の ORM が消すので、DB 側の FK 制約の設定には依存しない）
    その歌手の曲（カバー曲を含む）が0件になったら歌手も削除する。
    """
    try:
        song = Song.objects.get(pk=int(request.POST.get("song_id", "")))
    except (Song.DoesNotExist, ValueError):
        return JsonResponse({"success": False, "error": "曲が存在しません"}, status=404)

    artist_id = song.artist_id
    with transaction.atomic():
        _total, per_model = song.delete()
        # 曲が0件になった歌手は消す（付け替え時と同じ扱い）。
        # カバー曲も Song なので、カバー曲が残っていれば歌手は消えない。
        artist_deleted, _ = Artist.objects.filter(pk=artist_id, songs__isnull=True).delete()
    return JsonResponse(
        {
            "success": True,
            "deleted_ratings": per_model.get("songs.Rating", 0),
            "artist_deleted": bool(artist_deleted),
        }
    )


def _artist_label(artist):
    """歌手統合画面の入力候補。同名の歌手を区別できるよう地域とIDを付ける。"""
    region = artist.region.name if artist.region else "地域なし"
    return f"{artist.name}（{region}） #{artist.id}"


def _find_merge_artist(value):
    """入力欄の値から Artist を探す。候補から選んだ値（末尾が #ID）か、歌手名そのもの。"""
    value = (value or "").strip()
    qs = Artist.objects.select_related("region")
    m = re.search(r"#([0-9]{1,18})$", value)
    if m:
        artist = qs.filter(pk=int(m.group(1))).first()
        if artist:
            return artist
    found = list(qs.filter(name=value)[:2])
    if len(found) > 1:
        raise MergeError(f"「{value}」は複数の地域にあります。候補から選んでください。")
    if not found:
        raise MergeError(f"歌手「{value}」が見つかりません。候補から選んでください。")
    return found[0]


@login_required
@user_passes_test(_is_superuser)
def artist_merge_view(request):
    """
    誤った表記で登録した歌手を、正式な歌手に統合する。
    GET で確認画面（更新しない）、POST で実行。処理の中身は artist_merge.py。
    """
    wrong_value = request.GET.get("wrong", "")
    target_value = request.GET.get("target", "")

    if request.method == "POST":
        try:
            wrong_id = int(request.POST.get("wrong_id", ""))
            target_id = int(request.POST.get("target_id", ""))
        except ValueError:
            return redirect("artist_merge")
        wrong = Artist.objects.filter(pk=wrong_id).first()

        alias_kind = None
        if request.POST.get("add_alias"):
            alias_kind = request.POST.get("alias_kind")
            if alias_kind not in dict(ALIAS_KIND_CHOICES):
                alias_kind = "other"
        try:
            result = merge_artists(
                wrong_id,
                target_id,
                signature=request.POST.get("signature", ""),
                choices=request.POST,
                alias_kind=alias_kind,
            )
        except MergeError as e:
            messages.error(request, str(e))
        except IntegrityError:
            messages.error(
                request, "重複するデータがあり統合できませんでした。何も変更していません。"
            )
        else:
            messages.success(
                request,
                f"「{wrong.name}」を「{result['target'].name}」に統合しました"
                f"（移動{result['moved']}曲、重複{result['merged']}曲）。",
            )
            return redirect(f"{reverse('artist_merge')}?done={target_id}")
        # 失敗したら、最新の内容で確認画面を出し直す
        params = urlencode({"wrong": f"#{wrong_id}", "target": f"#{target_id}"})
        return redirect(f"{reverse('artist_merge')}?{params}")

    plan = None
    if wrong_value and target_value:
        try:
            wrong = _find_merge_artist(wrong_value)
            target = _find_merge_artist(target_value)
            wrong_value, target_value = _artist_label(wrong), _artist_label(target)
            plan = build_plan(wrong, target)
        except MergeError as e:
            messages.error(request, str(e))

    done = request.GET.get("done", "")
    return render(
        request,
        "songs/artist_merge.html",
        {
            "plan": plan,
            "wrong_value": wrong_value,
            "target_value": target_value,
            "artist_labels": [
                _artist_label(a)
                for a in Artist.objects.select_related("region").order_by("name")
            ],
            "alias_kinds": ALIAS_KIND_CHOICES,
            "done_artist": (
                Artist.objects.filter(pk=done).first() if done.isdecimal() else None
            ),
        },
    )


def _parse_id(raw):
    raw = (raw or "").strip()
    return int(raw) if raw.isdecimal() else None


@login_required
@user_passes_test(_is_superuser)
def song_merge_view(request):
    """
    同じ歌手の中で、誤った表記で登録した曲を正しい表記の曲にまとめる。
    GET で確認画面（更新しない）、POST で実行。処理の中身は artist_merge.py。
    """
    if request.method == "POST":
        try:
            wrong_id = int(request.POST.get("wrong_id", ""))
            target_id = int(request.POST.get("target_id", ""))
        except ValueError:
            return redirect("song_merge")
        try:
            result = merge_songs(
                wrong_id,
                target_id,
                signature=request.POST.get("signature", ""),
                choices=request.POST,
            )
        except MergeError as e:
            messages.error(request, str(e))
        except IntegrityError:
            messages.error(
                request, "重複するデータがあり統合できませんでした。何も変更していません。"
            )
        else:
            target = result["target"]
            messages.success(
                request,
                f"「{result['wrong_title']}」を「{target.title}」に統合しました。",
            )
            params = urlencode({"artist": f"#{target.artist_id}"})
            return redirect(f"{reverse('song_merge')}?{params}")
        # 失敗したら、最新の内容で確認画面を出し直す
        song = Song.objects.filter(pk=target_id).first()
        params = {"wrong": wrong_id, "target": target_id}
        if song:
            params["artist"] = f"#{song.artist_id}"
        return redirect(f"{reverse('song_merge')}?{urlencode(params)}")

    artist_value = request.GET.get("artist", "")
    artist, songs, plan = None, [], None
    if artist_value:
        try:
            artist = _find_merge_artist(artist_value)
            artist_value = _artist_label(artist)
        except MergeError as e:
            messages.error(request, str(e))
    if artist:
        songs = list(
            artist.songs.annotate(rating_count=Count("ratings")).order_by(
                "title", "id"
            )
        )
        by_id = {s.pk: s for s in songs}
        wrong = by_id.get(_parse_id(request.GET.get("wrong")))
        target = by_id.get(_parse_id(request.GET.get("target")))
        if wrong and target:
            try:
                plan = build_song_plan(
                    Song.objects.select_related("credit").get(pk=wrong.pk),
                    Song.objects.select_related("credit").get(pk=target.pk),
                )
            except MergeError as e:
                messages.error(request, str(e))

    return render(
        request,
        "songs/song_merge.html",
        {
            "artist": artist,
            "artist_value": artist_value,
            "songs": songs,
            "plan": plan,
            "wrong_id": request.GET.get("wrong", ""),
            "target_id": request.GET.get("target", ""),
            "artist_labels": [
                _artist_label(a)
                for a in Artist.objects.select_related("region").order_by("name")
            ],
        },
    )


CREATOR_RENAME_FIELDS = (("lyricist", "作詞"), ("composer", "作曲"))


@login_required
@user_passes_test(_is_superuser)
def creator_rename_view(request):
    """
    作詞者・作曲者の表記ゆれを直す（例: 喜多条忠 → 喜多條忠）。
    作詞・作曲は平文なので、誤表記と完全一致する値を正表記に書き換えるだけ。
    GET で対象の曲を確認（更新しない）、POST で実行。
    """
    src = request.POST if request.method == "POST" else request.GET
    wrong = (src.get("wrong") or "").strip()
    correct = (src.get("correct") or "").strip()
    fields = [f for f, _label in CREATOR_RENAME_FIELDS if src.get(f)]
    if not request.GET and request.method == "GET":
        fields = [f for f, _label in CREATOR_RENAME_FIELDS]  # 初期表示は両方チェック

    error = ""
    if wrong or correct:
        if not (wrong and correct):
            error = "誤表記と正表記の両方を入力してください。"
        elif wrong == correct:
            error = "誤表記と正表記が同じです。"
        elif not fields:
            error = "作詞・作曲のどちらかを選んでください。"

    targets = {}
    if wrong and not error:
        for f in fields:
            targets[f] = Song.objects.filter(**{f: wrong})

    if request.method == "POST" and targets and not error:
        expected = request.POST.get("expected", "")
        with transaction.atomic():
            ids = sorted(
                {pk for qs in targets.values() for pk in qs.values_list("pk", flat=True)}
            )
            # 確認画面の後に対象が変わっていたら実行しない
            if expected != ",".join(map(str, ids)):
                messages.error(
                    request, "確認画面を開いた後に対象が変わりました。確認し直してください。"
                )
            else:
                done = [
                    f"{label}{targets[f].update(**{f: correct})}曲"
                    for f, label in CREATOR_RENAME_FIELDS
                    if f in targets
                ]
                messages.success(
                    request, f"「{wrong}」を「{correct}」に書き換えました（{'、'.join(done)}）。"
                )
                return redirect("creator_rename")
        params = urlencode({"wrong": wrong, "correct": correct, **{f: 1 for f in fields}})
        return redirect(f"{reverse('creator_rename')}?{params}")

    rows = []
    if targets:
        hit = {}
        for f, qs in targets.items():
            for song in qs.select_related("artist"):
                hit.setdefault(song.pk, [song, []])[1].append(f)
        rows = sorted(hit.values(), key=lambda r: (r[0].artist.name, r[0].title))

    # 部分一致（「喜多条忠・吉田拓郎」のような連名）は書き換えない。気づけるよう件数だけ出す
    partial = 0
    if wrong and not error:
        q = Q()
        for f in fields:
            q |= Q(**{f"{f}__contains": wrong}) & ~Q(**{f: wrong})
        partial = Song.objects.filter(q).count()

    names = set(
        Song.objects.exclude(lyricist__isnull=True).values_list("lyricist", flat=True)
    ) | set(
        Song.objects.exclude(composer__isnull=True).values_list("composer", flat=True)
    )
    return render(
        request,
        "songs/creator_rename.html",
        {
            "wrong": wrong,
            "correct": correct,
            "fields": fields,
            "field_choices": CREATOR_RENAME_FIELDS,
            "error": error,
            "rows": [
                {"song": s, "fields": [dict(CREATOR_RENAME_FIELDS)[f] for f in fs]}
                for s, fs in rows
            ],
            "expected": ",".join(str(s.pk) for s, _fs in sorted(rows, key=lambda r: r[0].pk)),
            "partial": partial,
            "creator_names": sorted(n for n in names if n),
            "correct_exists": bool(correct)
            and Song.objects.filter(Q(lyricist=correct) | Q(composer=correct)).exists(),
        },
    )

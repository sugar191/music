"""
曲のタイアップ（SongTieup）の登録・編集・削除と、作品の一覧・作品別の曲一覧。

登録・編集・削除は歌手の曲一覧（artist_song_list.html）のポップアップから使う。
保存・削除の応答では、その曲のタイアップ全件を返して画面を描き直してもらう。
"""

from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import Count, IntegerField, OuterRef, Subquery
from django.db.models.functions import Lower
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from .models import Rating, Song, SongTieup, Work
from .utils import normalize

SUGGESTION_LIMIT = 20


def tieup_rows(tieups):
    """画面（JavaScript）に渡す形にする。work を取得済みの SongTieup を渡すこと。"""
    return [
        {
            "id": t.id,
            "category": t.work.category,
            "title": t.work.title,
            "usage": t.usage,
            "note": t.note,
            "label": str(t),
            "work_url": reverse("work_songs", args=[t.work_id]),
        }
        for t in tieups
    ]


def tieups_by_song(artist):
    """{曲ID: [タイアップ]}。曲一覧の初期表示用（1クエリ）。"""
    result = {}
    for t in SongTieup.objects.filter(song__artist=artist).select_related("work"):
        result.setdefault(t.song_id, []).append(t)
    return {song_id: tieup_rows(rows) for song_id, rows in result.items()}


def attach_tieups(songs):
    """曲の辞書（song_id を持つ）のリストに、表示用の tieups を足して返す（1クエリ）。"""
    result = {}
    for t in SongTieup.objects.filter(
        song_id__in=[s["song_id"] for s in songs]
    ).select_related("work"):
        result.setdefault(t.song_id, []).append(t)
    for s in songs:
        s["tieups"] = tieup_rows(result.get(s["song_id"], []))
    return songs


def _error(message, status=400):
    return JsonResponse({"success": False, "error": message}, status=status)


def _song_response(song_id):
    tieups = SongTieup.objects.filter(song_id=song_id).select_related("work")
    return JsonResponse(
        {"success": True, "song_id": song_id, "tieups": tieup_rows(tieups)}
    )


def _get_or_none(model, pk):
    try:
        return model.objects.get(pk=pk)
    except (model.DoesNotExist, ValueError, TypeError):
        return None


def _search_works(q):
    """
    作品名の部分一致。q は正規化済みのもの。
    contains は MySQL では LIKE BINARY になりひらがな・カタカナを区別するので、
    照合順序に従う icontains を使う。
    """
    return Work.objects.filter(format_title__icontains=q).order_by("title")


def _delete_work_if_unused(work_id):
    """曲が1つも無くなった作品は消す（打ち間違いが入力候補に残らないように）。"""
    Work.objects.filter(pk=work_id, tieups__isnull=True).delete()


@require_POST
@login_required
def save_tieup_view(request):
    """tieup_id があれば編集、無ければ song_id の曲に追加する。作品は無ければ作る。"""
    category = request.POST.get("category", "")
    title = request.POST.get("title", "").strip()
    usage = request.POST.get("usage", "")
    note = request.POST.get("note", "").strip()

    if category not in dict(Work.CATEGORY_CHOICES):
        return _error("種別が不正です")
    if usage not in dict(SongTieup.USAGE_CHOICES):
        return _error("使われ方が不正です")
    if not title:
        return _error("作品名を入力してください")
    for label, value, model, field in (
        ("作品名", title, Work, "title"),
        ("備考", note, SongTieup, "note"),
    ):
        max_length = model._meta.get_field(field).max_length
        if len(value) > max_length:
            return _error(f"{label}は{max_length}文字以内で入力してください")

    if request.POST.get("tieup_id"):
        tieup = _get_or_none(SongTieup, request.POST["tieup_id"])
        if tieup is None:
            return _error("タイアップが存在しません", 404)
    else:
        song = _get_or_none(Song, request.POST.get("song_id"))
        if song is None:
            return _error("曲が存在しません", 404)
        tieup = SongTieup(song=song)

    old_work_id = tieup.work_id
    try:
        with transaction.atomic():
            tieup.work = Work.resolve(category, title)
            tieup.usage = usage
            tieup.note = note
            tieup.save()
            if old_work_id and old_work_id != tieup.work_id:
                _delete_work_if_unused(old_work_id)
    except IntegrityError:
        return _error(
            "同じ作品・同じ使われ方が既に登録されています。備考に書き足してください"
        )
    return _song_response(tieup.song_id)


@require_POST
@login_required
def delete_tieup_view(request):
    tieup = _get_or_none(SongTieup, request.POST.get("tieup_id"))
    if tieup is None:
        return _error("タイアップが存在しません", 404)
    with transaction.atomic():
        tieup.delete()
        _delete_work_if_unused(tieup.work_id)
    return _song_response(tieup.song_id)


@login_required
def work_suggestions_view(request):
    """作品名の入力候補。種別を絞り、入力した文字を含む作品を返す。"""
    q = normalize(request.GET.get("q", ""))
    if not q:
        return JsonResponse({"titles": []})
    works = _search_works(q).filter(category=request.GET.get("category", ""))
    return JsonResponse(
        {"titles": list(works.values_list("title", flat=True)[:SUGGESTION_LIMIT])}
    )


@login_required
def work_list_view(request):
    """作品の一覧。種別と作品名で絞り込める。"""
    q = request.GET.get("q", "").strip()
    category = request.GET.get("category", "")
    works = _search_works(normalize(q))
    if category in dict(Work.CATEGORY_CHOICES):
        works = works.filter(category=category)
    else:
        category = ""
    return render(
        request,
        "songs/work_list.html",
        {
            # 同じ曲が OP と挿入歌の両方で付くことがあるので distinct で数える
            "works": works.annotate(song_count=Count("tieups__song", distinct=True)),
            "q": q,
            "category": category,
            "work_categories": Work.CATEGORY_CHOICES,
        },
    )


@login_required
def work_song_list_view(request, work_id):
    """
    作品別の曲一覧。点数の高い順に、使われ方と一緒に並べる。
    ランキングと違い、カバー曲も出す（カバーが主題歌になることもあるため）。
    """
    work = get_object_or_404(Work, pk=work_id)
    users = User.objects.filter(is_active=True).order_by("username")
    selected_user = request.user
    if request.GET.get("user", "").isdecimal():
        selected_user = get_object_or_404(users, pk=request.GET["user"])

    usages = {}
    for t in work.tieups.all():
        note = f"（{t.note}）" if t.note else ""
        usages.setdefault(t.song_id, []).append(f"{t.get_usage_display()}{note}")

    scores = Rating.objects.filter(user=selected_user, song=OuterRef("pk"))
    songs = list(
        Song.objects.filter(pk__in=usages)
        .annotate(
            user_score=Subquery(scores.values("score")[:1], IntegerField())
        )
        .select_related("artist")
        .order_by("-user_score", Lower("artist__name"), Lower("title"))
    )
    rank, prev_score = 0, object()  # 同点は同順位、次は飛ばす
    for i, song in enumerate(songs, 1):
        if song.user_score != prev_score:
            rank, prev_score = i, song.user_score
        song.rank = rank
        song.usages = usages[song.pk]

    return render(
        request,
        "songs/work_song_list.html",
        {
            "work": work,
            "songs": songs,
            "all_users": users,
            "selected_user": selected_user,
            "is_own_page": selected_user == request.user,
        },
    )

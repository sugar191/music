"""
曲のタイアップ（SongTieup）の登録・編集・削除と、作品名の入力候補。

歌手の曲一覧（artist_song_list.html）のポップアップから使う。
保存・削除の応答では、その曲のタイアップ全件を返して画面を描き直してもらう。
"""

from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from .models import Song, SongTieup, Work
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
        }
        for t in tieups
    ]


def tieups_by_song(artist):
    """{曲ID: [タイアップ]}。曲一覧の初期表示用（1クエリ）。"""
    result = {}
    for t in SongTieup.objects.filter(song__artist=artist).select_related("work"):
        result.setdefault(t.song_id, []).append(t)
    return {song_id: tieup_rows(rows) for song_id, rows in result.items()}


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
    works = Work.objects.filter(
        category=request.GET.get("category", ""), format_title__contains=q
    ).order_by("title")
    return JsonResponse(
        {"titles": list(works.values_list("title", flat=True)[:SUGGESTION_LIMIT])}
    )

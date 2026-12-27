from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils.dateparse import parse_datetime
from rest_framework import permissions
from rest_framework.exceptions import ValidationError
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework.views import APIView
from .models import (
    Artist,
    ArtistAlias,
    ArtistCredit,
    Song,
    Rating,
    RatingHistory,
    MusicRegion,
    Work,
    SongTieup,
    find_artist_by_any_name,
)
from .api_serializers import (
    ArtistSerializer,
    ArtistAliasSerializer,
    ArtistCreditSerializer,
    SongSerializer,
    RatingRowSerializer,
)
from .utils import normalize


def _write_api_permissions():
    """
    書き込み系APIの権限クラス。settings.REQUIRE_API_AUTH で切り替える。

    True  : トークン認証必須（本来あるべき状態）
    False : 認証なしで通す（外部クライアント更新までの移行期間のみ）

    デコレータは起動時に一度だけ評価されるため、
    .env を変えたらプロセスの再起動が必要。
    """
    if getattr(settings, "REQUIRE_API_AUTH", True):
        return [permissions.IsAuthenticated]
    return [permissions.AllowAny]


def find_song_loose_readonly(artist_name: str, title: str):
    """
    歌手名＋曲名から曲を探す（読み取り専用。format_* の補正は行わない）。
    1) 正規化済みの format_name / format_title で厳密一致
    2) 見つからなければ元の name / title の大文字小文字無視一致

    歌手名は Artist だけでなく名義（ArtistCredit）・別表記（ArtistAlias）とも
    突き合わせる。「桑田佳祐」＋「白い恋人達」でも「ザ・ハイロウズ」＋曲名でも、
    Artist にぶら下がった曲を返せるようにするため。
    """
    fn = normalize(artist_name)
    ft = normalize(title)
    stripped = artist_name.strip()
    qs = Song.objects.select_related("artist", "credit")
    # 1) 厳密一致（format_*）
    song = qs.filter(
        Q(artist__format_name=fn)
        | Q(credit__format_name=fn)
        | Q(artist__aliases__format_name=fn),
        format_title=ft,
    ).first()
    if song:
        return song
    # 2) フォールバック（DBは書かない）
    return qs.filter(
        Q(artist__name__iexact=stripped)
        | Q(credit__name__iexact=stripped)
        | Q(artist__aliases__name__iexact=stripped),
        title__iexact=title.strip(),
    ).first()


@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def update_score(request):
    data = request.data

    # 1) まず song_id を見る（優先）
    sid = data.get("song_id")
    song = None
    if sid:
        try:
            song = (
                Song.objects.select_related("artist")
                .only("id", "title", "artist__name")
                .get(id=int(sid))
            )
        except Song.DoesNotExist:
            return Response({"detail": "song not found"}, status=404)

    # 2) score / karaoke_score の入力チェック
    score_raw = data.get("score")
    karaoke_raw = data.get("karaoke_score")
    has_score = score_raw is not None and str(score_raw).strip() != ""
    has_karaoke = karaoke_raw is not None and str(karaoke_raw).strip() != ""

    # 3) 無ければ従来どおり artist/title で検索
    if song is None:
        artist = data.get("artist")
        title = data.get("title")
        if not artist or not title:
            return Response(
                {"detail": "song_id または artist/title が必要です"}, status=400
            )
        if not has_score and not has_karaoke:
            return Response(
                {"detail": "score または karaoke_score が必要です"}, status=400
            )
        song = find_song_loose_readonly(artist, title)
        if not song:
            return Response({"detail": "song not found"}, status=404)
    else:
        if not has_score and not has_karaoke:
            return Response(
                {"detail": "score または karaoke_score が必要です"}, status=400
            )

    # 4) 値の型変換とバリデーション
    score_val = None
    if has_score:
        try:
            score_val = int(score_raw)
        except (TypeError, ValueError):
            return Response(
                {"detail": "score は整数で指定してください"}, status=400
            )
        if not (0 <= score_val <= 100):
            return Response(
                {"detail": "score は 0〜100 で指定してください"}, status=400
            )

    karaoke_val = None
    if has_karaoke:
        try:
            karaoke_val = Decimal(str(karaoke_raw))
        except (TypeError, ValueError, InvalidOperation):
            return Response(
                {"detail": "karaoke_score は数値で指定してください"}, status=400
            )
        if not (Decimal("0") <= karaoke_val <= Decimal("100")):
            return Response(
                {"detail": "karaoke_score は 0〜100 で指定してください"},
                status=400,
            )

    # 5) Rating の取得 → 新規 or 部分更新
    try:
        rating = Rating.objects.get(user=request.user, song=song)
    except Rating.DoesNotExist:
        rating = None

    if rating is None:
        # 新規追加: 与えられた側だけ入る（もう片方は NULL）
        rating = Rating.objects.create(
            user=request.user,
            song=song,
            score=score_val,  # has_score=False なら None
            karaoke_score=karaoke_val,  # has_karaoke=False なら None
        )
        created = True
    else:
        update_fields = []
        if has_score:
            rating.score = score_val
            update_fields.append("score")
        if has_karaoke:
            rating.karaoke_score = karaoke_val
            update_fields.append("karaoke_score")
        if update_fields:
            update_fields.append("updated_at")
            rating.save(update_fields=update_fields)
        created = False

    return Response(
        {
            "artist": song.artist.name,
            "title": song.title,
            "score": rating.score,
            "karaoke_score": (
                str(rating.karaoke_score)
                if rating.karaoke_score is not None
                else None
            ),
            "song_id": song.id,
            "created": created,
        }
    )


class SongsRatingExport(APIView):
    """
    GET /api/songs_rating

    クエリパラメータ:
      - user_id: 任意。指定した場合はそのユーザーのみ。
      - updated_after: 任意。ISO8601形式。更新日時がこれ以降のものだけ返す。
      - limit: 任意。最大件数（安全のため上限あり）。
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, *args, **kwargs):
        qs = Rating.objects.select_related("song", "user").order_by("song_id")

        # user_id は「必須」から「任意フィルタ」へ変更
        user_id = request.query_params.get("user_id")
        if user_id:
            try:
                uid = int(user_id)
            except ValueError:
                raise ValidationError({"user_id": "must be integer"})
            qs = qs.filter(user_id=uid)

        # 差分取得用（すでにあればそのまま流用）
        updated_after = request.query_params.get("updated_after")
        if updated_after:
            dt = parse_datetime(updated_after)
            if not dt:
                raise ValidationError({"updated_after": "invalid datetime"})
            qs = qs.filter(updated_at__gte=dt)

        # 件数制限
        limit = request.query_params.get("limit")
        if limit:
            try:
                n = int(limit)
            except ValueError:
                raise ValidationError({"limit": "must be integer"})
            n = max(1, min(100000, n))  # 上限はお好みで
            qs = qs[:n]

        serializer = RatingRowSerializer(qs, many=True)
        return Response(serializer.data)


@api_view(["POST"])
@permission_classes(_write_api_permissions())
@transaction.atomic
def create_song_with_artist(request):
    """
    POST /api/songs/create_with_artist
    body: {
      "artist_name": "浜田省吾",
      "title": "もうひとつの土曜日",
      "region_id": 1,
      "credit_name": "桑田佳祐",  # 任意。この曲の名義。未指定なら主名義
      "is_cover": false,
      "lyricist": "...",   # 任意。未指定/空なら NULL のまま登録
      "composer": "...",   # 任意。未指定/空なら NULL のまま登録
      "year": 1985         # 任意。未指定/空/不正値なら NULL のまま登録
    }
    成功時: 201
      { "artist_id": 123, "song_id": 456, "credit_id": 7, "credit_name": "桑田佳祐",
        "created_artist": true/false, "created_song": true }
    既存曲がある場合: 409（lyricist/composer/year は更新しない）
      { "detail": "song already exists", "artist_id": 123, "song_id": 456 }
    バリデーション: 400
    """

    data = request.data
    artist_name = (data.get("artist_name") or "").strip()
    title = (data.get("title") or "").strip()
    region_id = data.get("region_id")
    # この曲の名義。未指定なら主名義（＝Artist.name と同じ表記）になる。
    credit_name = (data.get("credit_name") or "").strip()
    is_cover = bool(data.get("is_cover", False))
    # 任意項目：未指定 or 空文字なら None（DB は NULL のまま）
    lyricist = (data.get("lyricist") or "").strip() or None
    composer = (data.get("composer") or "").strip() or None
    # year は数値。未指定/空/数値変換失敗なら None
    raw_year = data.get("year")
    if raw_year in (None, ""):
        year = None
    else:
        try:
            year = int(raw_year)
        except (TypeError, ValueError):
            year = None

    if not artist_name or not title or region_id is None:
        return Response(
            {"detail": "artist_name, title, region_id は必須です"}, status=400
        )

    # region の存在チェック
    try:
        region = MusicRegion.objects.only("id").get(id=int(region_id))
    except (MusicRegion.DoesNotExist, ValueError):
        return Response({"detail": "region_id が不正です"}, status=400)

    # Artist を name+region で取得 or 作成（正規化も保存）。
    # 別名義（例: 桑田佳祐）で来てもサザンの Artist に辿り着けるよう、
    # 探索は名義テーブルまで見る find_artist_by_any_name に任せる。
    fmt_artist = normalize(artist_name)
    artist = find_artist_by_any_name(artist_name, region=region)

    if artist:
        created_artist = False
        # 既存に format_name が無い/違うなら補正しておく（任意だけどおすすめ）
        # ただし、他の正規化規則変更の可能性があるなら「空のときだけ更新」でもOK
        if not artist.format_name:
            artist.format_name = fmt_artist
            artist.save(update_fields=["format_name"])
    else:
        # なければ作成（nameは入力そのまま、format_nameは正規化）
        try:
            artist = Artist.objects.create(
                name=artist_name,
                format_name=fmt_artist,
                region=region,
            )
            created_artist = True
        except IntegrityError:
            # 競合（並行リクエスト等）対策：もう一度取り直す
            artist = find_artist_by_any_name(artist_name, region=region)
            if not artist:
                raise
            created_artist = False

    # 名義を決める。
    # credit_name 未指定なら主名義。artist_name 自体が別名義だった場合
    # （「桑田佳祐」で登録しに来た場合）は、それをそのまま名義として扱う。
    # 別表記（ArtistAlias）で来た場合は主名義にする。
    if credit_name:
        credit = artist.resolve_credit(credit_name)
    else:
        credit = artist.credit_for_input(artist_name)

    # Song の重複チェック（title+artist）
    fmt_title = normalize(title)
    existing = Song.objects.filter(artist=artist, title=title).only("id").first()
    if existing:
        return Response(
            {
                "detail": "song already exists",
                "artist_id": artist.id,
                "song_id": existing.id,
            },
            status=409,
        )

    # 作成（新規登録のときだけ lyricist/composer/year を保存）
    try:
        song = Song.objects.create(
            title=title,
            format_title=fmt_title,
            artist=artist,
            credit=credit,
            is_cover=is_cover,
            lyricist=lyricist,
            composer=composer,
            year=year,
        )
    except IntegrityError:
        # UNIQUE(title, artist_id) に衝突した場合の保険
        dup = Song.objects.filter(artist=artist, title=title).only("id").first()
        return Response(
            {
                "detail": "song already exists",
                "artist_id": artist.id,
                "song_id": dup.id if dup else None,
            },
            status=409,
        )

    return Response(
        {
            "artist_id": artist.id,
            "song_id": song.id,
            "credit_id": credit.id,
            "credit_name": credit.name,
            "created_artist": created_artist,
            "created_song": True,
        },
        status=201,
    )


@api_view(["POST"])
@permission_classes(_write_api_permissions())
def update_song_credits(request):
    """
    POST /api/songs/update_credits
    body: {
      "song_id": 123,
      "lyricist": "...",   # 任意。未指定/空なら NULL で上書き
      "composer": "...",   # 任意。未指定/空なら NULL で上書き
      "year": 1985         # 任意。未指定/空/不正値なら NULL で上書き
    }

    注意: 部分更新ではなく全項目の置換。3項目すべてを毎回送ること。
          （画面から1項目だけ直す用途には /update-credits/ を使う）
    成功時: 200
      { "song_id": 123, "lyricist": "...", "composer": "...", "year": 1985 }
    曲が見つからない場合: 404
    バリデーション: 400
    """

    data = request.data
    song_id = data.get("song_id")
    if song_id is None:
        return Response({"detail": "song_id は必須です"}, status=400)

    try:
        song_id_int = int(song_id)
    except (TypeError, ValueError):
        return Response({"detail": "song_id が不正です"}, status=400)

    # 未指定 or 空文字 → None（DB は NULL）
    lyricist = (data.get("lyricist") or "").strip() or None
    composer = (data.get("composer") or "").strip() or None

    # year は数値。未指定/空/数値変換失敗なら None
    raw_year = data.get("year")
    if raw_year in (None, ""):
        year = None
    else:
        try:
            year = int(raw_year)
        except (TypeError, ValueError):
            year = None

    try:
        song = Song.objects.only("id", "lyricist", "composer", "year").get(id=song_id_int)
    except Song.DoesNotExist:
        return Response({"detail": "song not found"}, status=404)

    song.lyricist = lyricist
    song.composer = composer
    song.year = year
    song.save(update_fields=["lyricist", "composer", "year"])

    return Response(
        {
            "song_id": song.id,
            "lyricist": song.lyricist,
            "composer": song.composer,
            "year": song.year,
        },
        status=200,
    )


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def artist_list(request):
    qs = Artist.objects.all().order_by("id")
    data = ArtistSerializer(qs, many=True).data
    return Response(data)


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def artist_credit_list(request):
    """
    GET /api/artist_credits/
    名義の一覧。Song.credit がこの id を指すので、
    同期スクリプトは Artist の後・Song の前にこれを流し込む必要がある。
    """
    qs = ArtistCredit.objects.all().order_by("id")
    data = ArtistCreditSerializer(qs, many=True).data
    return Response(data)


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def artist_alias_list(request):
    """
    GET /api/artist_aliases/
    別表記の一覧。Song からは参照されないので投入順の制約は無いが、
    Artist を消すと CASCADE で一緒に消えるため、同期では Artist の後に流す。
    """
    qs = ArtistAlias.objects.all().order_by("id")
    data = ArtistAliasSerializer(qs, many=True).data
    return Response(data)


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def rating_history_list(request):
    """
    GET /api/rating_history/
    好み度の履歴の一覧（全ユーザー）。開発環境への同期用。
    件数が多いので、シリアライザを通さず値だけを返す。
    """
    qs = RatingHistory.objects.order_by("id").values(
        "user_id", "song_id", "date", "score"
    )
    return Response(list(qs))


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def work_list(request):
    """GET /api/works/  タイアップ先の作品の一覧。開発環境への同期用。"""
    qs = Work.objects.order_by("id").values("id", "category", "title", "format_title")
    return Response(list(qs))


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def song_tieup_list(request):
    """GET /api/song_tieups/  曲のタイアップの一覧。開発環境への同期用。"""
    qs = SongTieup.objects.order_by("id").values(
        "song_id", "work_id", "usage", "note"
    )
    return Response(list(qs))


@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def song_list(request):
    qs = Song.objects.all().order_by("id").select_related("artist", "credit")
    data = SongSerializer(qs, many=True).data
    return Response(data)

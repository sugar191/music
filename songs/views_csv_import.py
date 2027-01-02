"""
曲追加画面の「CSVインポート」。

1. csv_import_preview_view … CSVを読み、登録済みかどうかを調べて一覧（HTML）を返す。DBは変更しない。
2. csv_import_save_view    … 一覧でチェックした行を登録・更新する（JSON）。

1. で突き止めた歌手・曲のIDを画面が持っておき、2. はそのIDに対して保存する。
2. で改めて名前から探し直すと、確認した内容と違う曲を上書きしかねないため。
"""

import csv
import io
from collections import defaultdict

from django.contrib.auth.decorators import login_required
from django.db import DatabaseError, transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_POST

from .models import Artist, ArtistAlias, ArtistCredit, MusicRegion, Song
from .utils import normalize
from .views import (
    _csv_cell,
    _decode_csv,
    _get_or_create_artist,
    _parse_json_body,
    kana_to_hiragana,
)

MAX_ROWS = 2000  # 1ファイルの上限（一覧が重くなりすぎるのを防ぐ）
MAX_SAVE_ROWS = 200  # 保存1回の上限。画面側はこれより小さく分割して送る
YEAR_MIN, YEAR_MAX = 1900, 2100
NAME_MAX = 100  # Artist.name / Song.title
CREATOR_MAX = 200  # Song.lyricist / Song.composer

COLUMNS = {
    c.lower(): c
    for c in ("Artist", "region", "Song", "lyricist", "composer", "year", "is_cover")
}

TRUE_WORDS = {"1", "true", "yes", "y", "on", "カバー"}
FALSE_WORDS = {"0", "false", "no", "n", "off", "オリジナル"}


def _fold(name):
    """
    名前の突き合わせ用キー。全角半角・大文字小文字・ひらがなカタカナの違いを無視する。
    かなまで揃えるのは、本番の照合順序（utf8mb4_ja_0900_as_cs）がひらがなとカタカナを
    同一視し、かな違いの曲名は UNIQUE 制約に当たって別の曲として登録できないため。
    """
    return kana_to_hiragana(normalize(name))


def _parse_year(value):
    """年を int か None（空欄）にする。数値でない・範囲外なら ValueError。"""
    value = str(value if value is not None else "").strip()
    if not value:
        return None
    year = int(value)
    if not YEAR_MIN <= year <= YEAR_MAX:
        raise ValueError(value)
    return year


def _parse_cover(value):
    """is_cover を "1" / "0" / ""（空欄）にする。解釈できなければ ValueError。"""
    word = normalize(str(value if value is not None else ""))
    if not word:
        return ""
    if word in TRUE_WORDS:
        return "1"
    if word in FALSE_WORDS:
        return "0"
    raise ValueError(value)


def _cover_value(is_cover):
    """DBの is_cover（NULL は未判定）を _parse_cover と同じ形にする。"""
    return "" if is_cover is None else str(int(is_cover))


class _ArtistIndex:
    """歌手を名前で引く。CSVの行ごとにクエリを発行しないよう、全歌手を先に読んでおく。"""

    def __init__(self):
        artists = {a.pk: a for a in Artist.objects.select_related("region")}
        exact, own, other = (defaultdict(dict) for _ in range(3))
        for a in artists.values():
            exact[a.name][a.pk] = a
            own[_fold(a.name)][a.pk] = a
        for model in (ArtistCredit, ArtistAlias):
            for artist_id, name in model.objects.values_list("artist_id", "name"):
                if artist_id in artists:
                    other[_fold(name)][artist_id] = artists[artist_id]
        self.exact, self.own, self.other = exact, own, other

    def find(self, name, region=None):
        """
        候補の歌手のリスト。完全一致 → 表記ゆれ → 別名義・別表記 の順に、最初に当たったもの。
        region があればその地域を優先し、いなければ他の地域から探す。
        """
        key = _fold(name)
        tiers = [
            list(names.values())
            for names in (
                self.exact.get(name, {}),
                self.own.get(key, {}),
                self.other.get(key, {}),
            )
        ]
        if region:
            for tier in tiers:
                hits = [a for a in tier if a.region_id == region.pk]
                if hits:
                    return hits
        return next((tier for tier in tiers if tier), [])


def _find_song(songs, title):
    """その歌手の曲から同じ曲を探す。完全一致を優先し、無ければ表記ゆれを無視して探す。"""
    key = _fold(title)
    return next((s for s in songs if s.title == title), None) or next(
        (s for s in songs if _fold(s.title) == key), None
    )


def _read_csv(upload):
    """(行のリスト, エラーメッセージ)。行は (行番号, {列名: 値})。"""
    if not upload:
        return None, "CSVファイルを選択してください。"
    text = _decode_csv(upload.read())
    if text is None:
        return None, (
            "CSVの文字コードを判別できませんでした"
            "（UTF-8 か Shift_JIS で保存してください）。"
        )

    reader = csv.DictReader(io.StringIO(text, newline=""))
    rows = []
    try:
        # 見出しの大文字小文字・前後の空白の違いは吸収する
        names = [(f or "").strip() for f in (reader.fieldnames or [])]
        reader.fieldnames = [COLUMNS.get(n.lower(), n) for n in names]
        if not {"Artist", "Song"} <= set(reader.fieldnames):
            return None, "CSVの1行目に Artist, Song 列が必要です。"
        for row in reader:
            row.pop(None, None)  # 見出しより多い列
            if not any((v or "").strip() for v in row.values()):
                continue
            rows.append((reader.line_num, row))
            if len(rows) > MAX_ROWS:
                return None, f"行数が多すぎます（最大{MAX_ROWS}行）。分割してください。"
    except csv.Error as e:
        return None, f"CSVを読み取れませんでした（{reader.line_num}行目付近：{e}）。"
    if not rows:
        return None, "データの行がありません。"
    return rows, None


def _build_rows(csv_rows, regions):
    """CSVの行に登録状況を突き合わせて、一覧に出す行を作る。"""
    region_by_word = {}
    for r in regions:
        for word in (str(r.pk), r.code, r.name):
            region_by_word[normalize(word)] = r

    index = _ArtistIndex()
    rows = []
    for line, cells in csv_rows:
        notes = []
        raw_region = _csv_cell(cells, "region")
        region = region_by_word.get(normalize(raw_region)) if raw_region else None
        if raw_region and not region:
            notes.append(f"地域「{raw_region}」は登録されていません")

        row = {
            "line": line,
            "artist_name": (cells.get("Artist") or "").strip(),
            "title": (cells.get("Song") or "").strip(),
            "region": region,
            "artist": None,
            "song": None,
            "error": "",
            "notes": notes,
            "cells": cells,
        }
        rows.append(row)

        if not row["artist_name"] or not row["title"]:
            row["error"] = "Artist と Song は必須です"
            continue
        if max(len(row["artist_name"]), len(row["title"])) > NAME_MAX:
            row["error"] = f"Artist と Song は{NAME_MAX}文字までです"
            continue

        found = index.find(row["artist_name"], region)
        if len(found) > 1:
            labels = "、".join(
                f"{a.name}（{a.region.name if a.region else '地域なし'}）" for a in found
            )
            row["error"] = (
                f"該当する歌手が複数います：{labels}。"
                "region 列で指定するか、登録済みの歌手名で書いてください"
            )
        elif found:
            row["artist"] = artist = found[0]
            if region and artist.region_id != region.pk:
                notes.append(f"CSVの地域は「{region.name}」ですが、登録済みの地域を使います")

    songs_by_artist = defaultdict(list)
    artist_ids = list({r["artist"].pk for r in rows if r["artist"]})
    for i in range(0, len(artist_ids), 500):
        for song in Song.objects.filter(artist_id__in=artist_ids[i : i + 500]).order_by("pk"):
            songs_by_artist[song.artist_id].append(song)

    first_lines = {}  # 同じ曲 → 最初に出てきた行番号
    for row in rows:
        artist = row["artist"]
        if artist:
            row["song"] = _find_song(songs_by_artist[artist.pk], row["title"])
        _fill_values(row)

        song = row["song"]
        complete = bool(song and song.lyricist and song.composer and song.year is not None)
        row["checked"] = not row["error"] and not complete
        if row["error"]:
            continue

        artist_key = artist.pk if artist else (
            _fold(row["artist_name"]),
            row["region"].pk if row["region"] else None,
        )
        song_key = song.pk if song else _fold(row["title"])
        first = first_lines.setdefault((artist_key, song_key), row["line"])
        if first != row["line"]:
            row["notes"].append(f"{first}行目と同じ曲です")
            row["checked"] = False
    return rows


def _fill_values(row):
    """
    入力欄の初期値を決める。CSVが空欄の項目は、登録済みの曲なら現在の値を入れておく
    （そのまま登録しても、CSVに無い項目が空で上書きされないようにするため）。
    """
    cells, song, notes = row.pop("cells"), row["song"], row["notes"]
    values = {f: _csv_cell(cells, f) or "" for f in ("lyricist", "composer")}

    for field, parse, label in (
        ("year", _parse_year, "年"),
        ("is_cover", _parse_cover, "is_cover"),
    ):
        raw = _csv_cell(cells, field)
        try:
            value = parse(raw)
        except ValueError:
            notes.append(f"{label}「{raw}」は読み取れません")
            value = None
        values[field] = "" if value is None else str(value)

    current = {"lyricist": "", "composer": "", "year": "", "is_cover": "0"}
    if song:
        current = {
            "lyricist": song.lyricist or "",
            "composer": song.composer or "",
            "year": "" if song.year is None else str(song.year),
            "is_cover": _cover_value(song.is_cover),
        }
    row["current"] = current
    row["kept"] = {f: bool(song and not v and current[f]) for f, v in values.items()}
    row["values"] = {f: v or current[f] for f, v in values.items()}


@require_POST
@login_required
def csv_import_preview_view(request):
    """CSVの内容と登録状況の一覧（HTMLの断片）を返す。エラーは JSON。"""
    csv_rows, error = _read_csv(request.FILES.get("csv_file"))
    if error:
        return JsonResponse({"error": error}, status=400)

    regions = list(MusicRegion.objects.order_by("id"))
    return render(
        request,
        "songs/partials/_csv_import_rows.html",
        {
            "rows": _build_rows(csv_rows, regions),
            "regions": regions,
            "creator_max": CREATOR_MAX,
            "year_min": YEAR_MIN,
            "year_max": YEAR_MAX,
        },
    )


class _RowError(Exception):
    """その行だけ登録できない理由。"""


def _text(item, key, max_length, label, required=False):
    value = str(item.get(key) or "").strip()
    if required and not value:
        raise _RowError(f"{label}が空です")
    if len(value) > max_length:
        raise _RowError(f"{label}は{max_length}文字までです")
    return value


def _get_by_id(qs, raw_id, message):
    try:
        return qs.get(pk=raw_id)
    except (qs.model.DoesNotExist, ValueError, TypeError, OverflowError):
        raise _RowError(message) from None


def _save_row(item):
    """1行を登録・更新し、"created" / "updated" を返す。登録できなければ _RowError。"""
    artist_name = _text(item, "artist", NAME_MAX, "Artist", required=True)
    title = _text(item, "title", NAME_MAX, "Song", required=True)
    values = {
        "lyricist": _text(item, "lyricist", CREATOR_MAX, "作詞") or None,
        "composer": _text(item, "composer", CREATOR_MAX, "作曲") or None,
    }
    try:
        values["year"] = _parse_year(item.get("year"))
    except ValueError:
        raise _RowError(f"年は{YEAR_MIN}〜{YEAR_MAX}の数値にしてください") from None
    try:
        values["is_cover"] = {"1": True, "0": False, "": None}[
            _parse_cover(item.get("is_cover"))
        ]
    except ValueError:
        raise _RowError("カバーの値が不正です") from None

    if item.get("song_id"):
        song = _get_by_id(Song.objects, item["song_id"], "曲が見つかりません（削除された可能性があります）")
        for field, value in values.items():
            setattr(song, field, value)
        song.save(update_fields=list(values))
        return "updated"

    if item.get("artist_id"):
        artist = _get_by_id(
            Artist.objects, item["artist_id"], "歌手が見つかりません（削除された可能性があります）"
        )
        credit = artist.credit_for_input(artist_name)
    else:
        region = _get_by_id(MusicRegion.objects, item.get("region_id"), "地域を選択してください")
        artist, credit = _get_or_create_artist(artist_name, region)

    # 確認後に登録された曲や、CSV内で重複した曲を、確認なしで上書きしない
    if _find_song(Song.objects.filter(artist=artist).order_by("pk"), title):
        raise _RowError("同じ曲が既に登録されています（CSV内の重複か、確認後に登録された曲）")

    Song.objects.create(
        title=title,
        format_title=normalize(title),
        artist=artist,
        credit=credit,
        **values,
    )
    return "created"


@require_POST
@login_required
def csv_import_save_view(request):
    """
    {"rows": [...]} を1行ずつ登録・更新し、{"results": [...]} を同じ順番で返す。
    登録できない行があっても、他の行は登録する。
    """
    payload, error = _parse_json_body(request)
    if error:
        return error
    items = payload.get("rows")
    if (
        not isinstance(items, list)
        or len(items) > MAX_SAVE_ROWS
        or not all(isinstance(i, dict) for i in items)
    ):
        return JsonResponse({"error": "rowsが不正です"}, status=400)

    results = []
    for item in items:
        try:
            with transaction.atomic():
                results.append({"status": _save_row(item)})
        except _RowError as e:
            results.append({"status": "error", "message": str(e)})
        except DatabaseError:
            results.append({"status": "error", "message": "DBに登録できませんでした"})
    return JsonResponse({"results": results})

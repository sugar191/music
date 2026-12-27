from django.contrib import admin
from .models import (
    Artist,
    ArtistAlias,
    ArtistCredit,
    Song,
    Rating,
    RatingHistory,
    MusicRegion,
    ArtistYearPreference,
    UserProfile,
    Work,
    SongTieup,
)
from import_export import resources
from import_export.admin import ImportExportModelAdmin


# 共通のベース管理クラス
class BaseResourceAdmin(ImportExportModelAdmin):
    pass


class MusicRegionResource(resources.ModelResource):
    class Meta:
        model = MusicRegion


class MusicRegionAdmin(BaseResourceAdmin):
    resource_class = MusicRegionResource
    search_fields = ["name"]


class ArtistResource(resources.ModelResource):
    class Meta:
        model = Artist


class ArtistCreditInline(admin.TabularInline):
    """歌手の編集画面で名義を追加・編集できるようにする。"""

    model = ArtistCredit
    extra = 0
    fields = ["name", "format_name", "is_primary"]


class ArtistAliasInline(admin.TabularInline):
    """歌手の編集画面で別表記を追加・編集できるようにする。"""

    model = ArtistAlias
    extra = 0
    fields = ["name", "format_name", "kind"]


class ArtistAdmin(BaseResourceAdmin):
    resource_class = ArtistResource
    search_fields = ["name"]
    inlines = [ArtistCreditInline, ArtistAliasInline]


class ArtistCreditResource(resources.ModelResource):
    class Meta:
        model = ArtistCredit


class ArtistCreditAdmin(BaseResourceAdmin):
    resource_class = ArtistCreditResource
    list_display = ["name", "artist", "is_primary", "format_name"]
    list_filter = ["is_primary"]
    list_select_related = ["artist"]
    search_fields = ["name", "artist__name"]


class ArtistAliasResource(resources.ModelResource):
    class Meta:
        model = ArtistAlias


class ArtistAliasAdmin(BaseResourceAdmin):
    resource_class = ArtistAliasResource
    list_display = ["name", "artist", "kind", "format_name"]
    list_filter = ["kind"]
    list_select_related = ["artist"]
    search_fields = ["name", "artist__name"]


class SongTieupInline(admin.TabularInline):
    """曲・作品の編集画面でタイアップを追加・編集できるようにする。"""

    model = SongTieup
    extra = 0
    autocomplete_fields = ["song", "work"]


class SongResource(resources.ModelResource):
    class Meta:
        model = Song


class SongAdmin(BaseResourceAdmin):
    resource_class = SongResource
    # 名義の付け替えはこの一覧から行う。credit__is_primary で絞れば
    # 「まだ主名義のままの曲」だけを拾えるので、桑田佳祐名義への
    # 振り分け作業はここで進められる。
    list_display = ["title", "artist", "credit"]
    list_filter = ["credit__is_primary"]
    list_select_related = ["artist", "credit"]
    search_fields = ["title", "artist__name", "credit__name"]
    autocomplete_fields = ["artist", "credit"]
    inlines = [SongTieupInline]


class WorkResource(resources.ModelResource):
    class Meta:
        model = Work


class WorkAdmin(BaseResourceAdmin):
    resource_class = WorkResource
    list_display = ["title", "category"]
    list_filter = ["category"]
    search_fields = ["title", "format_title"]
    inlines = [SongTieupInline]


class SongTieupResource(resources.ModelResource):
    class Meta:
        model = SongTieup


class SongTieupAdmin(BaseResourceAdmin):
    resource_class = SongTieupResource
    list_display = ["work", "usage", "song", "song__artist", "note"]
    list_filter = ["work__category", "usage"]
    list_select_related = ["work", "song__artist"]
    search_fields = ["work__title", "song__title", "song__artist__name", "note"]
    autocomplete_fields = ["song", "work"]


class RatingResource(resources.ModelResource):
    class Meta:
        model = Rating


class RatingAdmin(BaseResourceAdmin):
    resource_class = RatingResource
    list_display = ["song", "song__artist", "user", "score"]
    search_fields = ["user__username", "song__title", "song__artist__name"]


class RatingHistoryAdmin(admin.ModelAdmin):
    list_display = ["date", "user", "song", "score"]
    list_select_related = ["user", "song"]
    list_filter = ["user"]
    search_fields = ["song__title", "song__artist__name"]
    raw_id_fields = ["song"]  # 曲が1万件以上あり、プルダウンにすると重い
    date_hierarchy = "date"
    ordering = ["-date", "-id"]


class ArtistYearPreferenceResource(resources.ModelResource):
    class Meta:
        model = ArtistYearPreference


class ArtistYearPreferenceAdmin(BaseResourceAdmin):
    resource_class = ArtistYearPreferenceResource
    list_display = ["user", "artist", "year", "score"]
    search_fields = ["user__username", "artist__name"]
    list_filter = ["user", "year", "score"]


class UserProfileResource(resources.ModelResource):
    class Meta:
        model = UserProfile


class UserProfileAdmin(BaseResourceAdmin):
    resource_class = UserProfileResource
    list_display = ["user", "birth_year", "top_ns_csv"]
    search_fields = ["user__username"]
    list_filter = ["birth_year"]


admin.site.register(MusicRegion, MusicRegionAdmin)
admin.site.register(Artist, ArtistAdmin)
admin.site.register(ArtistCredit, ArtistCreditAdmin)
admin.site.register(ArtistAlias, ArtistAliasAdmin)
admin.site.register(Song, SongAdmin)
admin.site.register(Work, WorkAdmin)
admin.site.register(SongTieup, SongTieupAdmin)
admin.site.register(Rating, RatingAdmin)
admin.site.register(RatingHistory, RatingHistoryAdmin)
admin.site.register(ArtistYearPreference, ArtistYearPreferenceAdmin)
admin.site.register(UserProfile, UserProfileAdmin)

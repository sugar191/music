from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Rating
from .rating_history import record_rating


@receiver(post_save, sender=Rating, dispatch_uid="songs.record_rating_history")
def record_rating_history(sender, instance, raw=False, **kwargs):
    """採点が保存されるたびに履歴を残す（画面・API・admin のどこから保存しても通る）。"""
    if raw:  # loaddata のときは何もしない（履歴も一緒に読み込まれるため）
        return
    record_rating(instance.pk)

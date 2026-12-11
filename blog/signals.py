import logging

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from . import search
from .models import Blog

log = logging.getLogger(__name__)


def _later(fn, *args):
    """Update the index after the save commits; search must never break writing a post."""

    def run():
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - the database stays the source of truth
            log.warning("post index update failed", exc_info=True)

    if search.enabled():
        transaction.on_commit(run)


@receiver(post_save, sender=Blog)
def index_blog(sender, instance, **kwargs):
    _later(search.sync_blog, instance)


@receiver(post_delete, sender=Blog)
def unindex_blog(sender, instance, **kwargs):
    _later(search.remove_blog, instance.id)

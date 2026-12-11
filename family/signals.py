from django.conf import settings
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from . import search
from .models import AddRequest, Person


@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def claim_invited_person(sender, instance, created, **kwargs):
    """When someone signs up with an email a relative invited, attach the account to that person."""
    if not created or not instance.email:
        return
    person = (
        Person.objects.filter(user__isnull=True, email__iexact=instance.email)
        .order_by("created_at")
        .first()
    )
    if person:
        person.user = instance
        person.email = None
        person.save(update_fields=["user", "email", "updated_at"])
        from .services import fill_profile_gaps

        fill_profile_gaps(instance, person)


@receiver(post_delete, sender=AddRequest)
def discard_pending_person(sender, instance, **kwargs):
    """A request that goes away (declined, withdrawn, anchor or requester deleted) takes its new person with it."""
    if instance.target_is_new:
        Person.objects.filter(id=instance.target_id, is_pending=True).delete()


# ── Keep the search index in step with the database ──────────────────────────

@receiver(post_save, sender=settings.AUTH_USER_MODEL)
def index_member(sender, instance, **kwargs):
    search.schedule(search.sync_user, instance)


@receiver(post_delete, sender=settings.AUTH_USER_MODEL)
def unindex_member(sender, instance, **kwargs):
    search.schedule(search.remove, f"u:{instance.id}")


@receiver(post_save, sender=Person)
def index_person(sender, instance, **kwargs):
    search.schedule(search.sync_person, instance)  # also drops the entry once an account is linked


@receiver(post_delete, sender=Person)
def unindex_person(sender, instance, **kwargs):
    search.schedule(search.remove, f"p:{instance.id}")

from django.conf import settings
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import Person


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

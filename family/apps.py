from django.apps import AppConfig


class FamilyConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "family"
    verbose_name = "Family tree"

    def ready(self):
        from . import signals  # noqa: F401

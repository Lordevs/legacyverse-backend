from django.contrib import admin

from .models import DismissedMatch, Family, FamilyChild, FamilyInvite, Person, PersonMerge


@admin.register(Person)
class PersonAdmin(admin.ModelAdmin):
    list_display = ("display_name", "user", "is_deceased", "email", "created_by", "created_at")
    search_fields = ("fullname", "email", "user__email", "user__fullname")
    list_filter = ("is_deceased", "gender")
    raw_id_fields = ("user", "created_by")


class FamilyChildInline(admin.TabularInline):
    model = FamilyChild
    extra = 0
    raw_id_fields = ("person", "created_by")


@admin.register(Family)
class FamilyAdmin(admin.ModelAdmin):
    list_display = ("__str__", "union_type", "union_status", "created_at")
    raw_id_fields = ("partner1", "partner2", "created_by")
    inlines = [FamilyChildInline]


@admin.register(FamilyInvite)
class FamilyInviteAdmin(admin.ModelAdmin):
    list_display = ("token", "created_by", "relation", "person", "channel", "email", "status", "expires_at")
    list_filter = ("status", "channel")
    raw_id_fields = ("created_by", "person", "anchor", "accepted_by")


@admin.register(DismissedMatch)
class DismissedMatchAdmin(admin.ModelAdmin):
    list_display = ("person_a", "person_b", "created_by", "created_at")
    raw_id_fields = ("person_a", "person_b", "created_by")


@admin.register(PersonMerge)
class PersonMergeAdmin(admin.ModelAdmin):
    list_display = ("absorbed_name", "survivor", "merged_by", "created_at", "undone_at")
    raw_id_fields = ("survivor", "merged_by")
    readonly_fields = ("before", "after")

import datetime

from rest_framework import serializers

from .models import Family, FamilyChild, Person
from .services import RELATIONS


def _birth_year_field():
    return serializers.IntegerField(
        required=False, allow_null=True, min_value=1000, max_value=datetime.date.today().year,
        help_text="Year of birth only. Stored as 1 January of that year; the app shows just the year.",
    )


def _fold_birth_year(attrs):
    """A birth year stands in for a full date of birth (January 1st), which is never asked for."""
    year = attrs.pop("birth_year", None)
    if year and not attrs.get("date_of_birth"):
        attrs["date_of_birth"] = datetime.date(year, 1, 1)
    return attrs


class AddRelativeSerializer(serializers.Serializer):
    anchor_id = serializers.UUIDField(help_text="The person the new relative is added to.")
    relation = serializers.ChoiceField(
        choices=sorted(RELATIONS), help_text="How the new person relates to the anchor (father, sister, wife...)."
    )
    person_id = serializers.UUIDField(required=False, help_text="Link someone already in the tree instead.")
    user_id = serializers.UUIDField(required=False, help_text="Add a LegacyVerse member (from member search).")
    fullname = serializers.CharField(required=False, allow_blank=True, max_length=255)
    email = serializers.EmailField(
        required=False, allow_blank=True, help_text="Links an existing member, or invites a living relative."
    )
    gender = serializers.ChoiceField(choices=Person.GENDER_CHOICES, required=False)
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    birth_year = _birth_year_field()
    is_deceased = serializers.BooleanField(required=False, default=False)
    date_of_death = serializers.DateField(required=False, allow_null=True)
    photo = serializers.ImageField(required=False, allow_null=True)
    lineage = serializers.ChoiceField(choices=FamilyChild.LINEAGES, required=False)
    family_id = serializers.UUIDField(required=False, help_text="For children: which partnership they belong to.")
    union_type = serializers.ChoiceField(choices=Family.UNION_TYPES, required=False)
    confirm_new = serializers.BooleanField(
        required=False, default=False, help_text="Add a new person even though they look like someone already there."
    )
    not_duplicate_of = serializers.ListField(
        child=serializers.UUIDField(), required=False, default=list,
        help_text="People the user confirmed are someone else (from the duplicate prompt).",
    )

    def validate(self, attrs):
        if not attrs.get("person_id") and not attrs.get("user_id") and not attrs.get("email") and not (attrs.get("fullname") or "").strip():
            raise serializers.ValidationError({"fullname": "Enter a name or an email."})
        return _fold_birth_year(attrs)


class EditPersonSerializer(serializers.Serializer):
    fullname = serializers.CharField(required=False, max_length=255)
    gender = serializers.ChoiceField(choices=Person.GENDER_CHOICES, required=False)
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    birth_year = _birth_year_field()
    is_deceased = serializers.BooleanField(required=False)
    date_of_death = serializers.DateField(required=False, allow_null=True)
    photo = serializers.ImageField(required=False, allow_null=True)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)

    def validate(self, attrs):
        return _fold_birth_year(attrs)


class StorySerializer(serializers.Serializer):
    story = serializers.CharField(allow_blank=True, max_length=50000)


class EditFamilySerializer(serializers.Serializer):
    union_type = serializers.ChoiceField(choices=Family.UNION_TYPES, required=False)
    union_status = serializers.ChoiceField(choices=Family.UNION_STATUSES, required=False)


class EditChildSerializer(serializers.Serializer):
    lineage = serializers.ChoiceField(choices=FamilyChild.LINEAGES)


class LinkAccountSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()


class ChangeRelationSerializer(serializers.Serializer):
    anchor_id = serializers.UUIDField(help_text="The person they're related to (usually you).")
    relation = serializers.ChoiceField(choices=sorted(RELATIONS), help_text="Their new relationship to the anchor.")
    lineage = serializers.ChoiceField(choices=FamilyChild.LINEAGES, required=False)
    family_id = serializers.UUIDField(required=False, help_text="For children: which partnership they belong to.")


class CreateInviteSerializer(serializers.Serializer):
    channel = serializers.ChoiceField(choices=["whatsapp", "email", "link"], default="link")
    person_id = serializers.UUIDField(required=False, help_text="Invite someone already in the tree who has no account.")
    anchor_id = serializers.UUIDField(required=False, help_text="Who they're related to (defaults to you).")
    relation = serializers.ChoiceField(choices=sorted(RELATIONS), required=False)
    name = serializers.CharField(required=False, allow_blank=True, max_length=255)
    email = serializers.EmailField(required=False, allow_blank=True)

    def validate(self, attrs):
        if not attrs.get("person_id") and not attrs.get("relation"):
            raise serializers.ValidationError({"relation": "Choose how they're related, or who they are in the tree."})
        return attrs


class MatchSerializer(serializers.Serializer):
    fullname = serializers.CharField(required=False, allow_blank=True, max_length=255)
    anchor_id = serializers.UUIDField(required=False, help_text="Who they're being added to.")
    relation = serializers.ChoiceField(choices=sorted(RELATIONS), required=False)
    gender = serializers.ChoiceField(choices=Person.GENDER_CHOICES, required=False)
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    birth_year = _birth_year_field()
    email = serializers.EmailField(required=False, allow_blank=True)
    is_deceased = serializers.BooleanField(required=False, allow_null=True, default=None)
    include_members = serializers.BooleanField(required=False, default=True)

    def validate(self, attrs):
        return _fold_birth_year(attrs)


class MergeSerializer(serializers.Serializer):
    absorb_id = serializers.UUIDField(help_text="The duplicate to merge into this person.")
    fields = serializers.DictField(
        child=serializers.CharField(), required=False, default=dict,
        help_text="Which person's value to keep per detail: name, gender, birth_date, death, photo, email -> person id.",
    )
    dry_run = serializers.BooleanField(required=False, default=False, help_text="Preview only; nothing changes.")


class AccessSerializer(serializers.Serializer):
    role = serializers.ChoiceField(
        choices=["owner", "editor", "contributor"],
        help_text="owner: co-owns the tree (approves additions, manages access); editor: changes the tree directly; "
        "contributor: additions wait for an owner.",
    )


class VisibilitySerializer(serializers.Serializer):
    is_public = serializers.BooleanField()
    accept_terms = serializers.BooleanField(required=False, default=False)


class JoinRequestSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    relation = serializers.ChoiceField(choices=sorted(RELATIONS), help_text="How you relate to them.")
    message = serializers.CharField(required=False, allow_blank=True, max_length=500)

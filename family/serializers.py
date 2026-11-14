from rest_framework import serializers

from .models import Family, FamilyChild, Person
from .services import RELATIONS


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
    is_deceased = serializers.BooleanField(required=False, default=False)
    date_of_death = serializers.DateField(required=False, allow_null=True)
    photo = serializers.ImageField(required=False, allow_null=True)
    lineage = serializers.ChoiceField(choices=FamilyChild.LINEAGES, required=False)
    family_id = serializers.UUIDField(required=False, help_text="For children: which partnership they belong to.")
    union_type = serializers.ChoiceField(choices=Family.UNION_TYPES, required=False)

    def validate(self, attrs):
        if not attrs.get("person_id") and not attrs.get("user_id") and not attrs.get("email") and not (attrs.get("fullname") or "").strip():
            raise serializers.ValidationError({"fullname": "Enter a name or an email."})
        return attrs


class EditPersonSerializer(serializers.Serializer):
    fullname = serializers.CharField(required=False, max_length=255)
    gender = serializers.ChoiceField(choices=Person.GENDER_CHOICES, required=False)
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    is_deceased = serializers.BooleanField(required=False)
    date_of_death = serializers.DateField(required=False, allow_null=True)
    photo = serializers.ImageField(required=False, allow_null=True)
    email = serializers.EmailField(required=False, allow_blank=True, allow_null=True)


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

"""
Family tree data model.

The tree is built from two things only:

* ``Person``  - anyone in a tree. Registered members have ``user`` set; deceased relatives and
  relatives without an account are plain people (``user`` is null). A person invited by email
  keeps that email until they sign up, then the account is attached to the same person.
* ``Family``  - a family unit: up to two partners and their children (``FamilyChild``).
  Parents, children, partners and siblings are all derived from family units:
  a person's parents are the partners of the family they are a child of, and their siblings
  are the other children of that family. Siblings whose parents are unknown share a family
  with no partners.
"""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q


class Person(models.Model):
    GENDER_CHOICES = [
        ("male", "Male"),
        ("female", "Female"),
        ("other", "Other"),
        ("unknown", "Unknown"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="person",
        help_text="Set when this person has a LegacyVerse account.",
    )
    # Details for people without an account. Members' details come from their profile.
    fullname = models.CharField(max_length=255)
    gender = models.CharField(max_length=10, choices=GENDER_CHOICES, default="unknown")
    date_of_birth = models.DateField(null=True, blank=True)
    is_deceased = models.BooleanField(default=False)
    date_of_death = models.DateField(null=True, blank=True)
    photo = models.ImageField(upload_to="family_people/", null=True, blank=True)
    email = models.EmailField(
        null=True, blank=True, help_text="Invite address for a living relative without an account."
    )

    # Story for people without an account; only the person who added them writes it.
    story = models.TextField(blank=True, max_length=50000)
    story_updated_at = models.DateTimeField(null=True, blank=True)

    # What this member may do in the tree. The owner approves additions and grants editor access;
    # editors change the tree directly; contributors' additions wait for the owner. Only meaningful
    # for people with an account.
    ROLES = [("owner", "Owner"), ("editor", "Editor"), ("contributor", "Contributor")]
    tree_role = models.CharField(max_length=12, choices=ROLES, default="contributor")
    # Created by a contributor's request and not in the tree until the owner approves it.
    is_pending = models.BooleanField(default=False)

    # Tree visibility, set by the owner and stored on every account holder in the tree. Private
    # (False) is the default; a tree is public when any member's flag is true. Public trees can be
    # previewed from a member's profile. ``tree_terms_accepted_at`` records the owner's consent.
    tree_is_public = models.BooleanField(default=False)
    tree_terms_accepted_at = models.DateTimeField(null=True, blank=True)

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="family_people_added",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["email"])]

    def __str__(self):
        return self.display_name

    @property
    def has_account(self):
        return self.user_id is not None

    @property
    def display_name(self):
        return self.user.fullname if self.user_id else self.fullname


class Family(models.Model):
    UNION_TYPES = [
        ("married", "Married"),
        ("partners", "Partners"),
        ("unknown", "Unknown"),
    ]
    UNION_STATUSES = [
        ("current", "Current"),
        ("divorced", "Divorced"),
        ("separated", "Separated"),
        ("widowed", "Widowed"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    partner1 = models.ForeignKey(
        Person, on_delete=models.SET_NULL, null=True, blank=True, related_name="families_as_partner1"
    )
    partner2 = models.ForeignKey(
        Person, on_delete=models.SET_NULL, null=True, blank=True, related_name="families_as_partner2"
    )
    union_type = models.CharField(max_length=10, choices=UNION_TYPES, default="married")
    union_status = models.CharField(max_length=10, choices=UNION_STATUSES, default="current")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "families"
        constraints = [
            models.CheckConstraint(
                condition=Q(partner1__isnull=True) | Q(partner2__isnull=True) | ~Q(partner1=models.F("partner2")),
                name="family_distinct_partners",
            )
        ]

    @property
    def partner_ids(self):
        return [pid for pid in (self.partner1_id, self.partner2_id) if pid]

    def __str__(self):
        names = " & ".join(p.display_name for p in (self.partner1, self.partner2) if p) or "Unknown parents"
        return f"Family of {names}"


class FamilyChild(models.Model):
    LINEAGES = [
        ("biological", "Biological"),
        ("adopted", "Adopted"),
        ("step", "Step"),
        ("foster", "Foster"),
    ]

    family = models.ForeignKey(Family, on_delete=models.CASCADE, related_name="children")
    person = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="child_of")
    lineage = models.CharField(max_length=12, choices=LINEAGES, default="biological")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["family", "person"], name="family_child_unique"),
            # A person has at most one birth family.
            models.UniqueConstraint(
                fields=["person"], condition=Q(lineage="biological"), name="family_child_one_birth_family"
            ),
        ]

    def __str__(self):
        return f"{self.person} ({self.lineage}) in {self.family}"


def _invite_token():
    import secrets

    return secrets.token_urlsafe(24)


def _invite_expiry():
    from datetime import timedelta

    from django.utils import timezone

    return timezone.now() + timedelta(days=30)


class FamilyInvite(models.Model):
    """
    A shareable link that places whoever accepts it into the tree.

    Either ``person`` is set (they ARE someone already in the tree who has no account yet), or
    ``anchor`` + ``relation`` say where they go ("son of <anchor>"). Single use, expires.
    """

    CHANNELS = [("whatsapp", "WhatsApp"), ("email", "Email"), ("link", "Link")]
    STATUSES = [("pending", "Pending"), ("accepted", "Accepted"), ("revoked", "Revoked")]

    token = models.CharField(max_length=64, unique=True, default=_invite_token, editable=False)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="family_invites")
    person = models.ForeignKey(Person, on_delete=models.CASCADE, null=True, blank=True, related_name="invites")
    anchor = models.ForeignKey(Person, on_delete=models.CASCADE, null=True, blank=True, related_name="+")
    relation = models.CharField(max_length=12, blank=True)
    invitee_name = models.CharField(max_length=255, blank=True)
    email = models.EmailField(blank=True)
    channel = models.CharField(max_length=10, choices=CHANNELS, default="link")
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    accepted_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(default=_invite_expiry)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=Q(person__isnull=False) | (Q(anchor__isnull=False) & ~Q(relation="")),
                name="family_invite_has_target",
            )
        ]

    @property
    def is_expired(self):
        from django.utils import timezone

        return self.expires_at <= timezone.now()

    def __str__(self):
        return f"Invite {self.token[:8]} by {self.created_by} ({self.status})"


class DismissedMatch(models.Model):
    """
    Two people someone confirmed are different ("No, add a new person"), so duplicate detection and
    merge suggestions stop pairing them. Stored once per pair, ``person_a`` < ``person_b`` by id.
    """

    person_a = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="+")
    person_b = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="+")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["person_a", "person_b"], name="dismissed_match_unique_pair")]

    def __str__(self):
        return f"{self.person_a} is not {self.person_b}"


class PersonMerge(models.Model):
    """
    Two people fused into one. ``before`` and ``after`` snapshot every row the merge touched (both
    people, their family units and child links, invites, the survivor's profile gaps), so the merge
    can be undone exactly, and only while the tree still looks like ``after``.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    survivor = models.ForeignKey(Person, on_delete=models.SET_NULL, null=True, related_name="merges")
    absorbed_id = models.UUIDField(help_text="The person merged away (deleted). Old links can resolve through this.")
    absorbed_name = models.CharField(max_length=255)
    merged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    before = models.JSONField()
    after = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)
    undone_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["absorbed_id"])]

    def __str__(self):
        return f"{self.absorbed_name} merged into {self.survivor}"


class AddRequest(models.Model):
    """
    A contributor's request to add someone to the tree, waiting for the owner.

    ``target`` is the person being added: a new person created in a pending state (``target_is_new``),
    or an existing person / member to link. ``data`` holds the placement options (lineage, family...).
    """

    STATUSES = [("pending", "Pending"), ("approved", "Approved")]  # declined requests are deleted

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="family_add_requests"
    )
    anchor = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="+")
    target = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="add_requests")
    target_is_new = models.BooleanField(default=False)
    relation = models.CharField(max_length=12)
    data = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["status", "anchor"])]

    def __str__(self):
        return f"{self.requested_by} adds {self.target} as {self.relation} ({self.status})"


class JoinRequest(models.Model):
    """
    Someone asks a tree's owners to let them in ("I'm <anchor>'s <relation>"). Approving places the
    requester in the tree through the normal add-relative flow, so every placement rule still applies.
    """

    STATUSES = [("pending", "Pending"), ("approved", "Approved"), ("declined", "Declined")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    requester = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="family_join_requests")
    anchor = models.ForeignKey(Person, on_delete=models.CASCADE, related_name="join_requests")
    relation = models.CharField(max_length=12, help_text="How the requester relates to the anchor.")
    message = models.CharField(max_length=500, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default="pending")
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["requester", "anchor"], condition=Q(status="pending"), name="join_request_one_pending"
            )
        ]

    def __str__(self):
        return f"{self.requester} asks to join as {self.relation} of {self.anchor} ({self.status})"

"""
Family tree invitations: shareable links (WhatsApp, copy) and emails (sent through Resend via
Django's email backend). Accepting an invite places the new member in the tree automatically.
"""
import logging
from html import escape

from django.conf import settings
from django.core.mail import send_mail
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Family, FamilyChild, FamilyInvite, Person
from .services import (
    RELATIONS,
    FamilyError,
    _place,
    _uuid,
    ensure_person,
    load_tree,
    person_details,
    require_in_tree,
)

logger = logging.getLogger(__name__)


def invite_url(invite):
    return f"{settings.FRONTEND_URL.rstrip('/')}/join/family/{invite.token}"


def _first(name):
    return (name or "").split(" ")[0] or name


def describe(invite):
    """How the invitee fits in, from the inviter's side: "Arsalan's son", or "Ahmed" for a claim."""
    if invite.person_id:
        return person_details(invite.person)["name"]
    anchor = person_details(invite.anchor)["name"]
    return f"{anchor}'s {invite.relation}"


def share_text(invite):
    inviter = invite.created_by.fullname
    if invite.person_id:
        who = f"you ({person_details(invite.person)['name']})"
    else:
        anchor = invite.anchor
        whose = "their" if anchor.user_id == invite.created_by_id else f"{person_details(anchor)['name']}'s"
        who = f"you as {whose} {invite.relation}"
    return (
        f"{inviter} added {who} to our family tree on LegacyVerse. "
        f"Join to see the whole family and add your own memories: {invite_url(invite)}"
    )


def _has_family(person):
    return (
        Family.objects.filter(Q(partner1=person) | Q(partner2=person)).exists()
        or FamilyChild.objects.filter(person=person).exists()
    )


def create_invite(requester, *, anchor_id=None, relation=None, person_id=None, name="", email="", channel="link"):
    me = ensure_person(requester)
    tree = load_tree(me)
    invite = FamilyInvite(created_by=requester, channel=channel, invitee_name=(name or "").strip()[:255])

    if person_id:
        pid = _uuid(person_id)
        require_in_tree(tree, pid)
        person = tree.people[pid]
        if person.user_id:
            raise FamilyError(f"{person.display_name} already has an account in the tree.", code="has_account")
        if person.is_deceased:
            raise FamilyError("Someone who has passed away can't be invited.", code="deceased")
        invite.person = person
        invite.invitee_name = invite.invitee_name or person.fullname
    else:
        if relation not in RELATIONS:
            raise FamilyError("Choose how they're related.", code="bad_relation")
        aid = _uuid(anchor_id) if anchor_id else me.id
        require_in_tree(tree, aid)
        invite.anchor = tree.people[aid]
        invite.relation = relation

    email = (email or "").strip().lower()
    if channel == "email":
        if not email:
            raise FamilyError("Enter their email address.", code="email_required")
        if email == (requester.email or "").lower():
            raise FamilyError("That's your own email.", code="self")
        invite.email = email
    invite.save()

    if channel == "email":
        send_invite_email(invite)
    return invite


def send_invite_email(invite):
    inviter = invite.created_by.fullname
    url = invite_url(invite)
    greeting = f"Hi {escape(_first(invite.invitee_name))}," if invite.invitee_name else "Hi,"
    role = (
        f"as <strong>{escape(describe(invite))}</strong>"
        if not invite.person_id
        else f"as <strong>{escape(person_details(invite.person)['name'])}</strong>"
    )
    subject = f"{inviter} invited you to the family tree on LegacyVerse"
    html = f"""
<div style="background:#eee7d7;padding:32px 16px;font-family:Helvetica,Arial,sans-serif;color:#27231f">
  <div style="max-width:520px;margin:0 auto;background:#f6f1e6;border-radius:20px;padding:36px 32px">
    <p style="letter-spacing:.3em;font-size:11px;text-transform:uppercase;color:#645b50;margin:0 0 24px">LegacyVerse · Family tree</p>
    <h1 style="font-family:Georgia,serif;font-weight:500;font-size:28px;line-height:1.15;margin:0 0 16px">{escape(inviter)} added you to the family tree</h1>
    <p style="font-size:16px;line-height:1.6;margin:0 0 12px">{greeting}</p>
    <p style="font-size:16px;line-height:1.6;margin:0 0 28px">{escape(inviter)} has added you {role} on LegacyVerse, where your family keeps its stories, photos and history together. Join to see the whole tree and add your own memories.</p>
    <a href="{url}" style="display:inline-block;background:#e9a23b;color:#27231f;text-decoration:none;font-weight:600;padding:14px 28px;border-radius:999px">Join the family tree</a>
    <p style="font-size:13px;line-height:1.6;color:#645b50;margin:28px 0 0">This invitation works once and expires in 30 days. If the button doesn't work, copy this link:<br><a href="{url}" style="color:#8f5210;word-break:break-all">{url}</a></p>
  </div>
</div>"""
    text = f"{share_text(invite)}\n\nThis invitation works once and expires in 30 days."
    try:
        send_mail(subject, text, settings.DEFAULT_FROM_EMAIL, [invite.email], html_message=html, fail_silently=False)
    except Exception:
        logger.exception("Family invite email failed")
        raise FamilyError("We couldn't send the email. Check the address or try again.", status=502, code="email_failed")


def get_invite(token):
    invite = (
        FamilyInvite.objects.select_related("created_by", "person__user__profile", "anchor__user__profile")
        .filter(token=token)
        .first()
    )
    if not invite:
        raise FamilyError("This invitation link isn't valid.", status=404, code="not_found")
    return invite


def preview(invite, viewer=None):
    """Public summary shown on the join page before signing in."""
    tree_size = len(load_tree(invite.anchor or invite.person).people) if invite.status == "pending" else None
    if invite.person_id:
        role_line = f"as {person_details(invite.person)['name']}"
    else:
        anchor = invite.anchor
        whose = "their" if anchor.user_id == invite.created_by_id else f"{person_details(anchor)['name']}'s"
        role_line = f"as {whose} {invite.relation}"
    state = invite.status
    if state == "pending" and invite.is_expired:
        state = "expired"
    data = {
        "status": state,
        "inviter": {"name": invite.created_by.fullname},
        "invitee_name": invite.invitee_name or None,
        "email": invite.email or None,
        "role_line": role_line,
        "relation": invite.relation or None,
        "tree_size": tree_size,
        "expires_at": invite.expires_at,
    }
    if viewer and viewer.is_authenticated:
        person = Person.objects.filter(user=viewer).first()
        data["already_in_tree"] = bool(person) and person.id in load_tree(invite.anchor or invite.person).people
    return data


def accept_invite(user, token):
    with transaction.atomic():
        invite = FamilyInvite.objects.select_for_update().filter(token=token).first()
        if not invite:
            raise FamilyError("This invitation link isn't valid.", status=404, code="not_found")
        if invite.status == "accepted":
            if invite.accepted_by_id == user.id:
                return invite
            raise FamilyError("This invitation has already been used.", status=410, code="used")
        if invite.status == "revoked":
            raise FamilyError("This invitation was cancelled.", status=410, code="revoked")
        if invite.is_expired:
            raise FamilyError("This invitation has expired. Ask for a new link.", status=410, code="expired")
        if invite.created_by_id == user.id:
            raise FamilyError("You can't accept your own invitation.", code="self")

        root = invite.anchor or invite.person
        tree = load_tree(root)
        mine = Person.objects.filter(user=user).first()
        if mine and mine.id in tree.people:
            raise FamilyError("You're already in this family tree.", code="already_in_tree")

        if invite.person_id:
            person = Person.objects.select_for_update().get(id=invite.person_id)
            if person.user_id:
                raise FamilyError("Someone has already claimed this place in the tree.", status=410, code="claimed")
            if mine:
                if _has_family(mine):
                    raise FamilyError(
                        "You're already part of another family tree, so this place can't be linked automatically.",
                        code="in_another_tree",
                    )
                mine.delete()
            person.user = user
            person.email = None
            person.save(update_fields=["user", "email", "updated_at"])
            profile = getattr(user, "profile", None)
            if profile and not profile.date_of_birth and person.date_of_birth:
                profile.date_of_birth = person.date_of_birth
                profile.save(update_fields=["date_of_birth"])
        else:
            target = mine or ensure_person(user)
            role, implied_gender = RELATIONS[invite.relation]
            profile = getattr(user, "profile", None)
            if implied_gender and profile and profile.gender in ("", None, "prefer_not_to_say"):
                profile.gender = implied_gender
                profile.save(update_fields=["gender"])
            _place(invite.created_by, tree, tree.people[invite.anchor_id], target, role, {})

        invite.status = "accepted"
        invite.accepted_by = user
        invite.accepted_at = timezone.now()
        invite.save(update_fields=["status", "accepted_by", "accepted_at"])
    return invite


def revoke_invite(user, token):
    invite = FamilyInvite.objects.filter(token=token, created_by=user).first()
    if not invite:
        raise FamilyError("Invitation not found.", status=404, code="not_found")
    if invite.status == "pending":
        invite.status = "revoked"
        invite.save(update_fields=["status"])
    return invite

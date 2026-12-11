"""
The community side of family trees: who can see that a tree exists, public/private visibility, and
asking to join someone's tree from their profile.

A tree is private by default. Its owners can make it public after accepting the terms; a public tree
can be previewed (member count, owners) from the owner's profile. Anyone with an account can ask to
join a tree from a profile, whether it is public or private: the owners decide, and approving places
the requester through the normal add-relative flow so every placement rule still applies.
"""
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import search, services
from .matching import name_tokens
from .models import JoinRequest, Person
from .services import RELATIONS, FamilyError

User = get_user_model()

TERMS_VERSION = "2026-12"
MESSAGE_MAX = 500


# ── Visibility ────────────────────────────────────────────────────────────────

def _members(tree):
    return [p for p in tree.people.values() if p.user_id and not p.is_pending]


def is_public(tree):
    return any(p.tree_is_public for p in _members(tree))


def terms_accepted_at(tree):
    stamps = [p.tree_terms_accepted_at for p in _members(tree) if p.tree_terms_accepted_at]
    return max(stamps) if stamps else None


def visibility_payload(tree):
    accepted = terms_accepted_at(tree)
    return {"is_public": is_public(tree), "terms_accepted_at": accepted, "terms_version": TERMS_VERSION}


def set_visibility(requester, make_public, accept_terms=False):
    """Owners choose who can see the tree exists. Going public needs the terms accepted; private never does."""
    me = services.ensure_person(requester)
    with transaction.atomic():
        tree = services.load_tree(me)
        if services.role_in_tree(me, tree) != "owner":
            raise FamilyError("Only a tree owner can change who can see the tree.", status=403, code="needs_owner")
        if make_public and not accept_terms:
            raise FamilyError("Accept the terms to make the tree public.", code="terms_required")
        ids = [p.id for p in _members(tree)] + [me.id]
        update = {"tree_is_public": bool(make_public), "updated_at": timezone.now()}
        if make_public:
            update["tree_terms_accepted_at"] = timezone.now()
        Person.objects.filter(id__in=ids).update(**update)
        tree = services.load_tree(me)
    return tree


# ── Profile card ──────────────────────────────────────────────────────────────

def _surnames(name):
    tokens = name_tokens(name)
    return {tokens[-1]} if len(tokens) > 1 else set()


def profile_tree_info(viewer, username):
    """
    What a visitor may learn about ``username``'s tree: whether one exists, whether it is public, how
    big it is, who owns it, and whether the visitor is already in it or has asked to join.
    """
    target = User.objects.filter(username=username, is_active=True).first()
    if target is None or not services.is_searchable_member(target):
        raise FamilyError("That profile wasn't found.", status=404, code="not_found")

    info = {
        "user_id": str(target.id),
        "has_tree": False,
        "is_public": False,
        "member_count": 0,
        "owners": [],
        "is_you": bool(viewer.is_authenticated and viewer.id == target.id),
        "in_your_tree": False,
        "shares_family_name": False,
        "join_request": None,
        "can_request_join": False,
    }
    person = Person.objects.filter(user=target).first()
    if person is None:
        return info
    tree = services.load_tree(person)
    members = [p for p in tree.people.values() if not p.is_pending]
    if len(members) < 2:
        return info  # a lone person isn't a tree yet

    info["has_tree"] = True
    info["is_public"] = is_public(tree)
    info["member_count"] = len(members)
    info["owners"] = [
        {"user_id": str(u.id), "name": u.fullname, "username": u.username}
        for u in search.owners_of(tree)
    ]
    if not viewer.is_authenticated or info["is_you"]:
        return info

    mine = services.ensure_person(viewer)
    info["in_your_tree"] = mine.id in tree.people
    viewer_names = _surnames(viewer.fullname)
    info["shares_family_name"] = bool(viewer_names) and any(_surnames(p.display_name) & viewer_names for p in members)
    pending = JoinRequest.objects.filter(requester=viewer, anchor_id__in=list(tree.people), status="pending").first()
    if pending:
        info["join_request"] = {"id": str(pending.id), "status": pending.status, "relation": pending.relation}
    info["can_request_join"] = not info["in_your_tree"] and pending is None
    return info


# ── Public preview ────────────────────────────────────────────────────────────

def preview_tree(username):
    """
    A read-only look at a PUBLIC tree, seen from ``username``: names, how each person relates to
    them, and birth/death years. No photos, stories, emails or full dates, and nothing at all when
    the tree is private.
    """
    target = User.objects.filter(username=username, is_active=True).first()
    if target is None or not services.is_searchable_member(target):
        raise FamilyError("That profile wasn't found.", status=404, code="not_found")
    person = Person.objects.filter(user=target).first()
    if person is None:
        raise FamilyError("They haven't started a family tree yet.", status=404, code="no_tree")
    tree = services.load_tree(person)
    if not is_public(tree):
        raise FamilyError("This family tree is private.", status=403, code="private")
    relations = services.relations_from(tree, person.id)

    def year(d):
        return d.year if d else None

    people = []
    for pid, p in tree.people.items():
        if p.is_pending:
            continue
        details = services.person_details(p)
        rel = relations.get(pid) or {}
        people.append(
            {
                "id": str(pid),
                "name": details["name"],
                "gender": details["gender"],
                "born": year(details["birth_date"]),
                "died": year(details["death_date"]),
                "is_deceased": details["is_deceased"],
                "relation": "self" if pid == person.id else rel.get("label"),
                "generation": rel.get("generation", 0),
                "username": p.user.username if p.user_id else None,
            }
        )
    people.sort(key=lambda x: (x["generation"], x["born"] or 9999, x["name"].lower()))
    return {"owner": {"name": target.fullname, "username": target.username}, "people": people}


# ── Join requests ─────────────────────────────────────────────────────────────

def create_join_request(requester, username, relation, message=""):
    if relation not in RELATIONS:
        raise FamilyError("Choose how you are related.", code="bad_relation")
    target = User.objects.filter(username=username, is_active=True).first()
    if target is None or not services.is_searchable_member(target):
        raise FamilyError("That profile wasn't found.", status=404, code="not_found")
    if target.id == requester.id:
        raise FamilyError("That's your own profile.")
    anchor = Person.objects.filter(user=target).first()
    if anchor is None:
        raise FamilyError("They haven't started a family tree yet.", code="no_tree")
    tree = services.load_tree(anchor)
    if len([p for p in tree.people.values() if not p.is_pending]) < 2:
        raise FamilyError("They haven't started a family tree yet.", code="no_tree")
    mine = services.ensure_person(requester)
    if mine.id in tree.people:
        raise FamilyError("You're already in this family tree.", code="already_member")
    try:
        with transaction.atomic():
            return JoinRequest.objects.create(
                requester=requester, anchor=anchor, relation=relation, message=(message or "").strip()[:MESSAGE_MAX]
            )
    except IntegrityError:
        raise FamilyError("You've already asked to join this tree.", code="already_requested") from None


def pending_join_requests(tree):
    return list(
        JoinRequest.objects.filter(status="pending", anchor_id__in=list(tree.people))
        .select_related("requester__profile", "anchor__user")
        .order_by("created_at")
    )


def decide_join_request(decider, request_id, approve):
    """An owner lets the requester in (placed as asked) or declines; the requester can withdraw."""
    me = services.ensure_person(decider)
    with transaction.atomic():
        req = (
            JoinRequest.objects.select_for_update(of=("self",))
            .select_related("requester", "anchor")
            .filter(id=services._uuid(request_id), status="pending")
            .first()
        )
        if req is None:
            raise FamilyError("That request is no longer waiting.", status=404, code="not_found")
        if not approve and req.requester_id == decider.id:
            req.delete()
            return req
        tree = services.load_tree(me)
        services.require_in_tree(tree, req.anchor_id)
        if services.role_in_tree(me, tree) != "owner":
            raise FamilyError("Only a tree owner can decide this.", status=403, code="needs_owner")
        if approve:
            # The owner places them exactly as the requester described, through the normal rules.
            services.add_relative(decider, req.anchor_id, req.relation, {"user_id": str(req.requester_id)})
            req.status = "approved"
        else:
            req.status = "declined"
        req.decided_by = decider
        req.decided_at = timezone.now()
        req.save(update_fields=["status", "decided_by", "decided_at"])
    return req

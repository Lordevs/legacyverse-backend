"""
Family tree API. Everything is scoped to the requester's connected tree: you can see and change
anyone you are connected to through family units, and nobody else.
"""
import logging
import uuid

from django.db import IntegrityError, transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import permissions, status
from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from . import invites as invite_service
from . import community, matching, merging, search
from . import services
from .models import Family, FamilyChild, Person
from .serializers import (
    AccessSerializer,
    AddRelativeSerializer,
    ChangeRelationSerializer,
    CreateInviteSerializer,
    EditChildSerializer,
    EditFamilySerializer,
    EditPersonSerializer,
    LinkAccountSerializer,
    MatchSerializer,
    MergeSerializer,
    StorySerializer,
)
from .services import FamilyError

logger = logging.getLogger(__name__)
PARSERS = [JSONParser, MultiPartParser, FormParser]


def _error(exc):
    return Response({"error": exc.message, "code": exc.code, **exc.extra}, status=exc.status)


def _photo_url(request, image):
    if not image:
        return None
    try:
        return request.build_absolute_uri(image.url)
    except ValueError:
        return None


NO_PERMISSIONS = {
    "edit": False, "mark_deceased": False, "add_relative": False, "remove": False, "write_story": False,
    "manage_access": False,
}


def _serialize_person(request, person, relation, role, with_story=False, claim_pending=False, pending=None):
    viewer = request.user
    details = services.person_details(person)
    perms = NO_PERMISSIONS if pending else services.permissions_for(viewer, person, role)
    data = {
        "id": str(person.id),
        "name": details["name"],
        "gender": details["gender"],
        "birth_date": details["birth_date"],
        "is_deceased": details["is_deceased"],
        "death_date": details["death_date"],
        "photo": _photo_url(request, details["photo"]),
        "account": (
            {"user_id": str(person.user_id), "username": person.user.username} if person.user_id else None
        ),
        # Invited: added with an email, or sent a claim link that hasn't been used yet.
        "invite": {"status": "invited"} if (not person.user_id and (person.email or claim_pending)) else None,
        "email": person.email if (perms["edit"] and not person.user_id) else None,
        "story": {
            "has_story": bool(person.story.strip()),
            "updated_at": person.story_updated_at,
        },
        "added_by": (
            {"user_id": str(person.created_by_id), "name": person.created_by.fullname}
            if person.created_by_id and person.created_by_id != person.user_id
            else None
        ),
        "relation_to_viewer": relation["label"] if relation else None,
        "generation": relation["generation"] if relation else None,
        "permissions": perms,
        "access_role": person.tree_role if person.user_id else None,
        # Set while the owner hasn't approved this person yet; they are drawn as a preview.
        "pending": _serialize_request(request, pending, role) if pending else None,
    }
    if with_story:
        data["story"]["text"] = person.story
    return data


def _serialize_family(family, rows):
    return {
        "id": str(family.id),
        "partners": [str(pid) for pid in family.partner_ids],
        "union": {"type": family.union_type, "status": family.union_status},
        "children": [
            {"person_id": str(fc.person_id), "lineage": fc.lineage}
            for fc in sorted(rows, key=lambda r: r.created_at)
        ],
    }


def _serialize_request(request, req, role, on_canvas=True):
    target = req.target
    return {
        "request_id": str(req.id),
        "person_id": str(target.id),
        "name": services.person_details(target)["name"],
        "relation": req.relation,
        "anchor_id": str(req.anchor_id),
        "anchor_name": services.person_details(req.anchor)["name"],
        "requested_by": {"user_id": str(req.requested_by_id), "name": req.requested_by.fullname},
        "created_at": req.created_at,
        "on_canvas": on_canvas,
        "can_decide": role == "owner",
        "can_cancel": req.requested_by_id == request.user.id or role == "owner",
    }


def serialize_join_request(request, req):
    profile = getattr(req.requester, "profile", None)
    return {
        "id": str(req.id),
        "requester": {
            "user_id": str(req.requester_id),
            "name": req.requester.fullname,
            "username": req.requester.username,
            "photo": _photo_url(request, getattr(profile, "image", None)),
        },
        "anchor_id": str(req.anchor_id),
        "anchor_name": req.anchor.display_name,
        "relation": req.relation,
        "message": req.message,
        "created_at": req.created_at,
    }


def tree_payload(request):
    me = services.ensure_person(request.user)
    real = services.load_tree(me)
    role = services.role_in_tree(me, real)
    requests = services.pending_requests(real)

    with services.tree_with_pending(me, requests) as (tree, shown):
        relations = services.relations_from(tree, me.id)
        claims = invite_service.pending_claims(pid for pid, p in tree.people.items() if not p.user_id)
        payload = {
            "viewer_person_id": str(me.id),
            "access": {
                "role": role,
                "can_approve": role == "owner",
                "needs_approval": not services.can_edit(role),
                "can_step_down": services.can_step_down(me, real),
            },
            "people": {
                str(pid): _serialize_person(
                    request, person, relations.get(pid), role, claim_pending=pid in claims, pending=shown.get(pid)
                )
                for pid, person in tree.people.items()
            },
            "families": [_serialize_family(f, tree.children[f.id]) for f in tree.families.values()],
            "pending_requests": [
                _serialize_request(request, r, role, on_canvas=r.target_id in shown) for r in requests
            ],
            "visibility": community.visibility_payload(real),
            "join_requests": (
                [serialize_join_request(request, r) for r in community.pending_join_requests(real)]
                if role == "owner"
                else []
            ),
        }
    return payload


def _load_person_in_tree(request, person_id):
    me = services.ensure_person(request.user)
    tree = services.load_tree(me)
    services.require_in_tree(tree, person_id)
    return tree, tree.people[person_id], me, services.role_in_tree(me, tree)


@extend_schema(tags=["Family Tree"], summary="Your family tree: people and family units")
@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def get_tree(request):
    return Response(tree_payload(request))


@extend_schema(tags=["Family Tree"], request=AddRelativeSerializer, summary="Add or link a relative")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
@parser_classes(PARSERS)
def add_person(request):
    ser = AddRelativeSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    data = dict(ser.validated_data)
    confirm_new = data.pop("confirm_new")
    not_duplicate_of = data.pop("not_duplicate_of")

    # Safety net behind the client's live check: don't create a likely duplicate unless confirmed.
    if _creates_new_person(data) and not confirm_new:
        found = matching.match_people(
            request.user,
            fullname=data.get("fullname"),
            anchor_id=data["anchor_id"],
            relation=data["relation"],
            date_of_birth=data.get("date_of_birth"),
            gender=data.get("gender"),
            email=data.get("email"),
            is_deceased=data.get("is_deceased"),
            include_members=not data.get("is_deceased"),
        )
        if found:
            return Response(
                {
                    "error": "This person may already be in the tree.",
                    "code": "possible_duplicate",
                    "matches": _serialize_matches(request, found),
                },
                status=status.HTTP_409_CONFLICT,
            )

    try:
        person, invite_email, pending = services.add_relative(
            request.user, data.pop("anchor_id"), data.pop("relation"), data
        )
    except FamilyError as exc:
        return _error(exc)
    except IntegrityError:
        return Response({"error": "That relationship conflicts with the tree.", "code": "conflict"}, status=400)

    if pending:
        # Nothing joins the tree until the owner approves; the duplicate answers wait with the request.
        if not_duplicate_of:
            pending.data = {**pending.data, "not_duplicate_of": [str(i) for i in not_duplicate_of]}
            pending.save(update_fields=["data"])
        return Response(
            {
                "person_id": str(person.id),
                "invited": False,
                "pending": True,
                "request_id": str(pending.id),
                "tree": tree_payload(request),
            },
            status=status.HTTP_202_ACCEPTED,
        )

    if not_duplicate_of:
        matching.dismiss_matches(request.user, person, not_duplicate_of)

    if invite_email:
        # A claim link, so signing up attaches the account to this person even with another address.
        try:
            invite_service.invite_added_relative(request.user, person)
        except Exception:  # an email failure must not undo the tree change
            logger.exception("Family invite email failed")

    return Response(
        {"person_id": str(person.id), "invited": bool(invite_email), "tree": tree_payload(request)},
        status=status.HTTP_201_CREATED,
    )


def _creates_new_person(data):
    """True when add-relative would create a person rather than link someone who exists."""
    if data.get("person_id") or data.get("user_id"):
        return False
    email = (data.get("email") or "").strip()
    return not (email and services.User.objects.filter(email__iexact=email).exists())


def _serialize_matches(request, found):
    me = services.ensure_person(request.user)
    relations = services.relations_from(services.load_tree(me), me.id)
    out = []
    for m in found:
        if m["kind"] == "person":
            person = m["person"]
            details = services.person_details(person)
            rel = relations.get(person.id)
            out.append(
                {
                    "kind": "person",
                    "person_id": str(person.id),
                    "name": details["name"],
                    "photo": _photo_url(request, details["photo"]),
                    "relation_to_viewer": rel["label"] if rel else None,
                    "has_account": bool(person.user_id),
                    "already_related": m["already_related"],
                    "score": m["score"],
                    "reasons": m["reasons"],
                }
            )
        else:
            user = m["user"]
            profile = getattr(user, "profile", None)
            out.append(
                {
                    "kind": "member",
                    "user_id": str(user.id),
                    "name": user.fullname,
                    "username": user.username,
                    "photo": _photo_url(request, profile.image if profile and profile.image else None),
                    "in_another_tree": m["in_another_tree"],
                    "score": m["score"],
                    "reasons": m["reasons"],
                }
            )
    return out


@extend_schema(tags=["Family Tree"], request=MatchSerializer, summary="Find likely duplicates before adding someone")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def match_people(request):
    ser = MatchSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    found = matching.match_people(request.user, **ser.validated_data)
    return Response({"results": _serialize_matches(request, found)})


@extend_schema(tags=["Family Tree"], request=MergeSerializer, summary="Merge a duplicate into this person (or preview it)")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def merge_person(request, person_id):
    ser = MergeSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    data = ser.validated_data
    try:
        result = merging.merge_people(request.user, person_id, data["absorb_id"], data["fields"], data["dry_run"])
    except FamilyError as exc:
        return _error(exc)
    if data["dry_run"]:
        for person in result["people"].values():
            person["photo"] = _photo_url(request, person["photo"])
        return Response(result)
    merge, survivor = result
    return Response(
        {
            "merge_id": str(merge.id),
            "survivor_id": str(survivor.id),
            "absorbed_name": merge.absorbed_name,
            "tree": tree_payload(request),
        }
    )


@extend_schema(tags=["Family Tree"], summary="Undo a merge, if the tree hasn't changed since")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def undo_merge(request, merge_id):
    try:
        merging.undo_merge(request.user, merge_id)
    except FamilyError as exc:
        return _error(exc)
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], summary="One person: details, story and immediate family")
@api_view(["GET", "PATCH", "DELETE"])
@permission_classes([permissions.IsAuthenticated])
@parser_classes(PARSERS)
def person_detail(request, person_id):
    try:
        if request.method == "DELETE":
            services.remove_person(request.user, person_id)
            return Response({"tree": tree_payload(request)})

        tree, person, me, role = _load_person_in_tree(request, person_id)

        if request.method == "GET":
            relations = services.relations_from(tree, me.id)
            claim_pending = not person.user_id and person.id in invite_service.pending_claims([person.id])
            data = _serialize_person(
                request, person, relations.get(person.id), role, with_story=True, claim_pending=claim_pending
            )
            ids = lambda s: sorted(str(x) for x in s)  # noqa: E731
            data["immediate"] = {
                "parents": ids(tree.parents_of(person.id)),
                "partners": ids({p for f in tree.families_as_partner(person.id) for p in f.partner_ids} - {person.id}),
                "children": ids(tree.children_of(person.id)),
                "siblings": ids(
                    {fc.person_id for f, _ in tree.families_as_child(person.id) for fc in tree.children[f.id]}
                    - {person.id}
                ),
            }
            return Response(data)

        # PATCH
        ser = EditPersonSerializer(data=request.data, partial=True)
        if not ser.is_valid():
            return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
        data = ser.validated_data
        services.update_person(request.user, person_id, data)
        return Response({"tree": tree_payload(request)})
    except FamilyError as exc:
        return _error(exc)


@extend_schema(tags=["Family Tree"], request=StorySerializer, summary="Write the story of someone you added")
@api_view(["PUT"])
@permission_classes([permissions.IsAuthenticated])
def person_story(request, person_id):
    try:
        _, person, _, role = _load_person_in_tree(request, person_id)
    except FamilyError as exc:
        return _error(exc)
    if not services.permissions_for(request.user, person, role)["write_story"]:
        return Response(
            {"error": "Only the person who added them can write their story.", "code": "forbidden"}, status=403
        )
    ser = StorySerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    person.story = ser.validated_data["story"]
    person.story_updated_at = timezone.now()
    person.save(update_fields=["story", "story_updated_at", "updated_at"])
    return Response({"story": {"text": person.story, "updated_at": person.story_updated_at, "has_story": bool(person.story.strip())}})


def _family_in_tree(request, family_id):
    me = services.ensure_person(request.user)
    tree = services.load_tree(me)
    services.require_editor(services.role_in_tree(me, tree))
    fam = tree.families.get(family_id)
    if fam is None:
        raise FamilyError("That family isn't in your tree.", status=404, code="not_in_tree")
    return fam


@extend_schema(tags=["Family Tree"], request=EditFamilySerializer, summary="Edit a partnership (married, divorced...)")
@api_view(["PATCH"])
@permission_classes([permissions.IsAuthenticated])
def family_detail(request, family_id):
    ser = EditFamilySerializer(data=request.data, partial=True)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    try:
        fam = _family_in_tree(request, family_id)
    except FamilyError as exc:
        return _error(exc)
    for field, value in ser.validated_data.items():
        setattr(fam, field, value)
    fam.save()
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], summary="Remove one link: a partner or a child from a family unit")
@api_view(["DELETE"])
@permission_classes([permissions.IsAuthenticated])
def family_member(request, family_id, person_id):
    try:
        services.remove_link(request.user, family_id, person_id)
    except FamilyError as exc:
        return _error(exc)
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], request=EditChildSerializer, summary="Change how a child belongs (adopted, step...)")
@api_view(["PATCH"])
@permission_classes([permissions.IsAuthenticated])
def family_child(request, family_id, person_id):
    ser = EditChildSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    try:
        fam = _family_in_tree(request, family_id)
        with transaction.atomic():
            updated = FamilyChild.objects.filter(family=fam, person_id=person_id).update(
                lineage=ser.validated_data["lineage"]
            )
    except FamilyError as exc:
        return _error(exc)
    except IntegrityError:
        return Response(
            {"error": "They already have birth parents in another family.", "code": "has_parents"}, status=400
        )
    if not updated:
        return Response({"error": "That person isn't a child in this family.", "code": "not_member"}, status=404)
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], summary="Search LegacyVerse members to add to your tree")
@api_view(["GET"])
@permission_classes([permissions.IsAuthenticated])
def search_members(request):
    """
    Members (accounts) and people already in your tree who have no account, best match first.
    Tree people come back as ``kind: "person"`` with ``has_account: false``. Every row says who owns
    the tree it sits in (``tree_owners``), so you can tell which family a result belongs to.
    """
    rows = search.search(request.user, request.query_params.get("q", ""))
    return Response(
        {
            "engine": rows[0]["engine"] if rows else ("elasticsearch" if search.enabled() else "database"),
            "results": [_serialize_search_row(request, r) for r in rows],
        }
    )


def _serialize_search_row(request, row):
    if row["kind"] == "member":
        user = row["user"]
        person = row["person"]
        out = {
            "kind": "member",
            "user_id": str(user.id),
            "person_id": str(person.id) if person else None,
            "has_account": True,
            "name": user.fullname,
            "username": user.username,
            "photo": _photo_url(request, getattr(getattr(user, "profile", None), "image", None)),
        }
    else:
        person = row["person"]
        out = {
            "kind": "person",
            "user_id": None,
            "person_id": str(person.id),
            "has_account": False,
            "name": person.fullname,
            "username": None,
            "photo": _photo_url(request, person.photo if person.photo else None),
            "is_deceased": person.is_deceased,
        }
    out.update(
        in_your_tree=row["in_your_tree"],
        in_another_tree=row["in_another_tree"],
        relation_to_viewer=row.get("relation_to_viewer"),
        tree_owners=[
            {
                "user_id": str(o.id),
                "name": o.fullname,
                "username": o.username,
                "photo": _photo_url(request, getattr(getattr(o, "profile", None), "image", None)),
                "is_you": o.id == request.user.id,
            }
            for o in row.get("owners", [])
        ],
    )
    return out


@extend_schema(tags=["Family Tree"], request=LinkAccountSerializer, summary="Link a member's account to someone in the tree")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def link_account(request, person_id):
    ser = LinkAccountSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    try:
        services.link_account(request.user, person_id, ser.validated_data["user_id"])
    except FamilyError as exc:
        return _error(exc)
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], request=ChangeRelationSerializer, summary="Change how someone is related (e.g. brother to son)")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def change_relation(request, person_id):
    ser = ChangeRelationSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    data = dict(ser.validated_data)
    try:
        services.change_relation(request.user, data.pop("anchor_id"), person_id, data.pop("relation"), data)
    except FamilyError as exc:
        return _error(exc)
    except IntegrityError:
        return Response({"error": "That relationship conflicts with the tree.", "code": "conflict"}, status=400)
    return Response({"tree": tree_payload(request)})


def _invite_summary(invite):
    return {
        "token": invite.token,
        "url": invite_service.invite_url(invite),
        "share_text": invite_service.share_text(invite),
        "for": invite_service.describe(invite),
        "channel": invite.channel,
        "email": invite.email or None,
        "status": "expired" if invite.status == "pending" and invite.is_expired else invite.status,
        "created_at": invite.created_at,
        "expires_at": invite.expires_at,
    }


@extend_schema(tags=["Family Tree"], request=CreateInviteSerializer, summary="Create a family invite (WhatsApp, email or link)")
@api_view(["GET", "POST"])
@permission_classes([permissions.IsAuthenticated])
def invites(request):
    if request.method == "GET":
        qs = request.user.family_invites.select_related("created_by", "person__user", "anchor__user__profile")[:50]
        return Response({"results": [_invite_summary(i) for i in qs]})
    ser = CreateInviteSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    try:
        invite = invite_service.create_invite(request.user, **ser.validated_data)
    except FamilyError as exc:
        return _error(exc)
    return Response(_invite_summary(invite), status=status.HTTP_201_CREATED)


@extend_schema(tags=["Family Tree"], summary="Preview an invite (public), or revoke your own")
@api_view(["GET", "DELETE"])
@permission_classes([permissions.AllowAny])
def invite_detail(request, token):
    try:
        if request.method == "DELETE":
            if not request.user.is_authenticated:
                return Response({"error": "Log in to manage invitations."}, status=401)
            invite_service.revoke_invite(request.user, token)
            return Response(status=status.HTTP_204_NO_CONTENT)
        invite = invite_service.get_invite(token)
        data = invite_service.preview(invite, request.user)
        if data.get("person"):
            data["person"]["photo"] = _photo_url(request, services.person_details(invite.person)["photo"])
        return Response(data)
    except FamilyError as exc:
        return _error(exc)


@extend_schema(tags=["Family Tree"], summary="Accept an invite: join the tree in the invited place")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def accept_invite(request, token):
    try:
        invite_service.accept_invite(request.user, token)
    except FamilyError as exc:
        return _error(exc)
    except IntegrityError:
        return Response({"error": "That place in the tree is no longer free.", "code": "conflict"}, status=400)
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], summary="Approve an addition waiting for the owner")
@api_view(["POST"])
@permission_classes([permissions.IsAuthenticated])
def approve_request(request, request_id):
    try:
        req = services.decide_request(request.user, request_id, approve=True)
    except FamilyError as exc:
        return _error(exc)
    except IntegrityError:
        return Response({"error": "That relationship conflicts with the tree.", "code": "conflict"}, status=400)
    person = req.target
    if req.data.get("not_duplicate_of"):
        matching.dismiss_matches(req.requested_by, person, [uuid.UUID(i) for i in req.data["not_duplicate_of"]])
    if req.target_is_new and person.email:
        try:
            invite_service.invite_added_relative(req.requested_by, person)
        except Exception:  # an email failure must not undo the approval
            logger.exception("Family invite email failed")
    return Response({"person_id": str(person.id), "tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], summary="Decline an addition (owner) or withdraw your own")
@api_view(["POST", "DELETE"])
@permission_classes([permissions.IsAuthenticated])
def decline_request(request, request_id):
    try:
        services.decide_request(request.user, request_id, approve=False)
    except FamilyError as exc:
        return _error(exc)
    return Response({"tree": tree_payload(request)})


@extend_schema(tags=["Family Tree"], request=AccessSerializer, summary="Set a member's access: owner, editor or contributor (owners only)")
@api_view(["PATCH"])
@permission_classes([permissions.IsAuthenticated])
def person_access(request, person_id):
    ser = AccessSerializer(data=request.data)
    if not ser.is_valid():
        return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)
    try:
        services.set_access(request.user, person_id, ser.validated_data["role"])
    except FamilyError as exc:
        return _error(exc)
    return Response({"tree": tree_payload(request)})

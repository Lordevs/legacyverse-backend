"""
The family tree operations the AI agent may perform, as plain functions of (user, arguments).

No MCP or HTTP here, so they are testable on their own; ``mcp_server`` only exposes them. Every
function acts as ``user`` through ``family.services``, so tree permissions apply unchanged (a
contributor's additions become requests the owner approves).

Writes take ``apply``. With ``apply=False`` (a preview) the real operation runs inside a
transaction that is rolled back, so the user sees exactly what would happen, including any error,
and nothing changes. Results never raise for expected problems: they return ``{"ok": False, ...}``
with a ``code`` the model can act on.
"""
from django.db import IntegrityError, transaction

from . import matching, services
from .models import AddRequest, Person
from .serializers import AddRelativeSerializer
from .services import RELATIONS, FamilyError

REF_PREFIX = "$"


class _Rollback(Exception):
    pass


def uuid_of(value):
    return services._uuid(value)


def _is_ref(value):
    return isinstance(value, str) and value.startswith(REF_PREFIX)


def _fail(exc):
    return {"ok": False, "error": exc.message, "code": exc.code, **exc.extra}


def _name(person):
    return services.person_details(person)["name"]


def _year(value):
    return value.year if value else None


def _run(apply, fn):
    """Run ``fn`` for real when ``apply``; otherwise run it and roll everything back."""
    try:
        with transaction.atomic():
            result = fn()
            if not apply:
                raise _Rollback
            return result
    except _Rollback:
        return result


# ── Reading ───────────────────────────────────────────────────────────────────

def get_tree_summary(user):
    """Everyone in the user's tree with their relation to the user and direct links."""
    me = services.ensure_person(user)
    tree = services.load_tree(me)
    relations = services.relations_from(tree, me.id)
    ids = lambda s: sorted(str(x) for x in s)  # noqa: E731
    people = []
    for pid, person in tree.people.items():
        d = services.person_details(person)
        rel = relations.get(pid)
        people.append(
            {
                "id": str(pid),
                "name": d["name"],
                "gender": d["gender"],
                "born": _year(d["birth_date"]),
                "deceased": bool(d["is_deceased"]),
                "died": _year(d["death_date"]),
                "has_account": bool(person.user_id),
                "access_role": person.tree_role if person.user_id else None,
                "relation_to_user": rel["label"] if rel else None,
                "parents": ids(tree.parents_of(pid)),
                "partners": ids({p for f in tree.families_as_partner(pid) for p in f.partner_ids} - {pid}),
                "children": ids(tree.children_of(pid)),
            }
        )
    people.sort(key=lambda p: (relations.get(uuid_of(p["id"]), {}).get("degree", 99), p["name"]))
    role = services.role_in_tree(me, tree)
    return {
        "user_person_id": str(me.id),
        "user_name": _name(me),
        "user_role": role,
        "additions_need_owner_approval": not services.can_edit(role),
        "can_remove_people": services.can_edit(role),
        "can_manage_access": role == "owner",
        "pending_requests": len(services.pending_requests(tree)),
        "people": people,
    }


def find_person(user, name):
    """People in the tree whose name resembles ``name``, best first."""
    tokens = matching.name_tokens(name)
    if not tokens:
        return {"matches": []}
    me = services.ensure_person(user)
    tree = services.load_tree(me)
    relations = services.relations_from(tree, me.id)
    scored = []
    for pid, person in tree.people.items():
        d = services.person_details(person)
        score = matching.name_similarity(tokens, matching.name_tokens(d["name"]))
        if score >= 0.6:
            rel = relations.get(pid)
            scored.append(
                {
                    "id": str(pid),
                    "name": d["name"],
                    "born": _year(d["birth_date"]),
                    "deceased": bool(d["is_deceased"]),
                    "relation_to_user": rel["label"] if rel else None,
                    "score": round(score, 2),
                }
            )
    scored.sort(key=lambda m: m["score"], reverse=True)
    return {"matches": scored[:6]}


def _serialize_matches(found):
    out = []
    for m in found:
        if m["kind"] == "person":
            person = m["person"]
            out.append(
                {
                    "person_id": str(person.id),
                    "name": _name(person),
                    "already_related": m["already_related"],
                    "score": m["score"],
                    "reasons": m["reasons"],
                }
            )
        else:
            user = m["user"]
            out.append(
                {
                    "member_user_id": str(user.id),
                    "name": user.fullname,
                    "note": "A LegacyVerse member who is not in this tree.",
                    "score": m["score"],
                    "reasons": m["reasons"],
                }
            )
    return out


def check_duplicates(user, fullname, anchor_id=None, relation=None, date_of_birth=None, is_deceased=None):
    """Likely duplicates of a person about to be added."""
    try:
        data = _validate_add(
            {"anchor_id": anchor_id or str(services.ensure_person(user).id), "relation": relation or "sibling",
             "fullname": fullname, "date_of_birth": date_of_birth, "is_deceased": bool(is_deceased)}
        )
    except FamilyError as exc:
        return _fail(exc)
    found = matching.match_people(
        user,
        fullname=fullname,
        anchor_id=data["anchor_id"],
        relation=relation,
        date_of_birth=data.get("date_of_birth"),
        is_deceased=is_deceased,
        include_members=not is_deceased,
    )
    return {"matches": _serialize_matches(found)}


# ── Writing ───────────────────────────────────────────────────────────────────

def _validate_add(payload):
    ser = AddRelativeSerializer(data={k: v for k, v in payload.items() if v is not None})
    if not ser.is_valid():
        msg = "; ".join(f"{field}: {' '.join(map(str, errs))}" for field, errs in ser.errors.items())
        raise FamilyError(msg, code="invalid_input")
    return dict(ser.validated_data)


def add_relative(
    user, apply, anchor_id, relation, fullname=None, person_id=None, gender=None, date_of_birth=None,
    is_deceased=False, date_of_death=None, lineage=None, family_id=None, union_type=None, confirm_new=False,
):
    """
    Add someone new, or link someone already in the tree, as ``relation`` of ``anchor``.

    ``anchor_id`` may be a ``$ref`` naming a person an earlier step of the same plan creates; those
    can only be checked once that step has run, so a preview reports them as deferred.
    """
    if relation not in RELATIONS:
        return {"ok": False, "code": "bad_relation", "error": f"Unknown relationship. Use one of: {', '.join(sorted(RELATIONS))}."}

    if _is_ref(anchor_id) or _is_ref(person_id):
        if apply:
            return {"ok": False, "code": "unresolved_ref", "error": "A $ref was not replaced by the id of an earlier step."}
        return {
            "ok": True, "applied": False, "deferred": True,
            "summary": f"Add {fullname or 'someone'} as {relation} of {anchor_id}",
            "note": "Depends on an earlier step in this plan; it is checked when the plan is applied.",
        }

    try:
        data = _validate_add(
            {
                "anchor_id": anchor_id, "relation": relation, "person_id": person_id, "fullname": fullname,
                "gender": gender, "date_of_birth": date_of_birth, "is_deceased": is_deceased,
                "date_of_death": date_of_death, "lineage": lineage, "family_id": family_id,
                "union_type": union_type, "confirm_new": confirm_new,
            }
        )
        data.pop("not_duplicate_of", None)
        confirm = data.pop("confirm_new")

        if not data.get("person_id") and not confirm:
            found = matching.match_people(
                user, fullname=data.get("fullname"), anchor_id=data["anchor_id"], relation=relation,
                date_of_birth=data.get("date_of_birth"), gender=data.get("gender"),
                is_deceased=data.get("is_deceased"), include_members=not data.get("is_deceased"),
            )
            if found:
                return {
                    "ok": False, "code": "possible_duplicate",
                    "error": "This person may already be in the tree. Ask the user whether it is the same person; "
                             "if it is, link them with person_id; if not, repeat with confirm_new=true.",
                    "matches": _serialize_matches(found),
                }

        anchor_pk = data["anchor_id"]

        def op():
            tree_anchor = Person.objects.select_related("user__profile").filter(id=anchor_pk).first()
            anchor_name = _name(tree_anchor) if tree_anchor else "?"
            person, _invite, pending = services.add_relative(user, data.pop("anchor_id"), data.pop("relation"), data)
            return {
                "ok": True,
                "person_id": str(person.id),
                "name": _name(person),
                "pending_owner_approval": pending is not None,
                "summary": f"Add {_name(person)} as {relation} of {anchor_name}",
            }

        result = _run(apply, op)
    except FamilyError as exc:
        return _fail(exc)
    except IntegrityError:
        return {"ok": False, "code": "conflict", "error": "That relationship conflicts with the tree."}

    result["applied"] = apply
    if not apply:
        result.pop("person_id", None)  # rolled back: the id doesn't exist
    return result


def change_relation(user, apply, anchor_id, target_id, relation):
    """Re-label how ``target`` relates to ``anchor`` (a son entered as a brother, say)."""
    if _is_ref(anchor_id) or _is_ref(target_id):
        return {"ok": False, "code": "unresolved_ref", "error": "change_relation works on people already in the tree."}
    try:
        def op():
            me = services.ensure_person(user)
            tree = services.load_tree(me)
            services.require_in_tree(tree, uuid_of(anchor_id), uuid_of(target_id))
            a, t = tree.people[uuid_of(anchor_id)], tree.people[uuid_of(target_id)]
            services.change_relation(user, anchor_id, target_id, relation)
            return {"ok": True, "summary": f"Make {_name(t)} the {relation} of {_name(a)}"}

        result = _run(apply, op)
    except FamilyError as exc:
        return _fail(exc)
    except IntegrityError:
        return {"ok": False, "code": "conflict", "error": "That relationship conflicts with the tree."}
    result["applied"] = apply
    return result


EDITABLE = ("fullname", "gender", "date_of_birth", "is_deceased", "date_of_death")


def update_person(user, apply, person_id, **fields):
    """Change a person's name, gender, dates or deceased status."""
    from .serializers import EditPersonSerializer

    fields = {k: v for k, v in fields.items() if k in EDITABLE and v is not None}
    if not fields:
        return {"ok": False, "code": "nothing_to_change", "error": "No fields to change."}
    ser = EditPersonSerializer(data=fields, partial=True)
    if not ser.is_valid():
        msg = "; ".join(f"{f}: {' '.join(map(str, e))}" for f, e in ser.errors.items())
        return {"ok": False, "code": "invalid_input", "error": msg}
    try:
        def op():
            person = services.update_person(user, person_id, dict(ser.validated_data))
            return {"ok": True, "summary": f"Update {_name(person)}: " + ", ".join(f"{k}={v}" for k, v in fields.items())}

        result = _run(apply, op)
    except FamilyError as exc:
        return _fail(exc)
    result["applied"] = apply
    return result


def remove_person(user, apply, person_id):
    """Remove someone from the tree (people without an account are deleted with their story)."""
    try:
        def op():
            me = services.ensure_person(user)
            tree = services.load_tree(me)
            services.require_in_tree(tree, uuid_of(person_id))
            name = _name(tree.people[uuid_of(person_id)])
            services.remove_person(user, person_id)
            return {"ok": True, "destructive": True, "summary": f"Remove {name} from the tree"}

        result = _run(apply, op)
    except FamilyError as exc:
        return _fail(exc)
    result["applied"] = apply
    return result


# ── Approvals and access ──────────────────────────────────────────────────────

def list_pending_requests(user):
    """Additions waiting for an owner's approval, with what each would add."""
    me = services.ensure_person(user)
    tree = services.load_tree(me)
    role = services.role_in_tree(me, tree)
    requests = []
    for req in services.pending_requests(tree):
        requests.append(
            {
                "request_id": str(req.id),
                "requested_by": req.requested_by.fullname,
                "requested_by_you": req.requested_by_id == user.id,
                "person": _name(req.target),
                "person_is_new": req.target_is_new,
                "relation": req.relation,
                "anchor": _name(req.anchor),
                "anchor_id": str(req.anchor_id),
                "summary": f"Add {_name(req.target)} as {req.relation} of {_name(req.anchor)}",
            }
        )
    return {"user_role": role, "can_decide": role == "owner", "requests": requests}


def decide_request(user, apply, request_id, approve):
    """An owner approves or declines a waiting addition; anyone may withdraw their own."""
    try:
        def op():
            req = (
                AddRequest.objects.select_related("requested_by", "anchor__user", "target__user")
                .filter(id=uuid_of(request_id), status="pending")
                .first()
            )
            label = f"{_name(req.target)} as {req.relation} of {_name(req.anchor)}" if req else "request"
            services.decide_request(user, request_id, approve)
            verb = "Approve adding" if approve else "Decline adding"
            return {"ok": True, "summary": f"{verb} {label}"}

        result = _run(apply, op)
    except FamilyError as exc:
        return _fail(exc)
    except IntegrityError:
        return {"ok": False, "code": "conflict", "error": "That addition now conflicts with the tree."}
    result["applied"] = apply
    return result


ROLE_LABELS = {
    "owner": "a co-owner of the tree",
    "editor": "an editor (changes the tree directly)",
    "contributor": "a contributor (additions need an owner's approval)",
}


def set_member_access(user, apply, person_id, role):
    """An owner makes a member a co-owner, an editor or a contributor."""
    if role not in services.ACCESS_ROLES:
        return {"ok": False, "code": "bad_role", "error": "Use owner, editor or contributor."}
    try:
        def op():
            person = services.set_access(user, person_id, role)
            return {
                "ok": True,
                "destructive": role == "owner",  # flagged in the in-app checklist
                "summary": f"Make {_name(person)} {ROLE_LABELS[role]}",
            }

        result = _run(apply, op)
    except FamilyError as exc:
        return _fail(exc)
    result["applied"] = apply
    return result

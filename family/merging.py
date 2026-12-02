"""
Merging two people who are the same person into one.

The person with an account (if any) survives; the other is absorbed: every family link moves to
the survivor, family units that become identical collapse into one, invites follow, stories are
kept side by side, and the absorbed person is deleted.

A preview (``dry_run``) performs the real merge inside a savepoint and rolls it back, so what the
compare view shows is exactly what merging does. Each merge stores before/after snapshots of every
row it touched; ``undo_merge`` restores ``before`` only while the tree still matches ``after``.
"""
import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .models import Family, FamilyChild, FamilyInvite, Person, PersonMerge
from .services import (
    FamilyError,
    _cleanup,
    _uuid,
    ensure_person,
    fill_profile_gaps,
    load_tree,
    person_details,
    relations_from,
    require_editor,
    require_in_tree,
    role_in_tree,
)

# Details someone chooses between when neither side has an account.
FIELDS = ("name", "gender", "birth_date", "death", "photo", "email")
STORY_DIVIDER = "\n\n· · ·\n\n"


def _jsonable(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder))


# ── Field choices ─────────────────────────────────────────────────────────────

def _value(person, field):
    """The comparable value of one chooseable detail (None when not recorded)."""
    if field == "name":
        return person.fullname or None
    if field == "gender":
        return person.gender if person.gender != "unknown" else None
    if field == "birth_date":
        return person.date_of_birth
    if field == "death":
        return ("deceased", person.date_of_death) if person.is_deceased else None
    if field == "photo":
        return person.photo.name if person.photo else None
    if field == "email":
        return None if person.is_deceased else person.email
    raise KeyError(field)


def _choices(raw, survivor, absorbed):
    """{field: person id}. Defaults to the survivor's value, or the absorbed one where the survivor has none."""
    raw = raw or {}
    out = {}
    for field in FIELDS:
        picked = raw.get(field)
        try:
            picked = _uuid(picked) if picked else None
        except FamilyError:
            picked = None
        if picked not in (survivor.id, absorbed.id):
            has_own = _value(survivor, field) is not None
            picked = survivor.id if has_own or _value(absorbed, field) is None else absorbed.id
        out[field] = picked
    return out


def _apply_choices(survivor, absorbed, choices):
    src = lambda field: absorbed if choices[field] == absorbed.id else survivor  # noqa: E731
    survivor.fullname = src("name").fullname
    survivor.gender = src("gender").gender
    survivor.date_of_birth = src("birth_date").date_of_birth
    survivor.is_deceased = src("death").is_deceased
    survivor.date_of_death = src("death").date_of_death
    photo = src("photo").photo
    survivor.photo = photo.name if photo else None
    survivor.email = None if survivor.is_deceased else src("email").email


# ── What blocks a merge ───────────────────────────────────────────────────────

def _birth_family(tree, person_id):
    return next((fam for fam, fc in tree.families_as_child(person_id) if fc.lineage == "biological"), None)


def blockers(tree, survivor, absorbed):
    """Reasons these two can't be fused, as [{"code", "message"}]. Empty when the merge can go ahead."""
    s, a = survivor.id, absorbed.id
    s_name, a_name = person_details(survivor)["name"], person_details(absorbed)["name"]
    found = []
    if survivor.user_id and absorbed.user_id:
        found.append({"code": "both_members", "message": "Both are LegacyVerse members, so they can't be merged."})
    if any(a in f.partner_ids for f in tree.families_as_partner(s)):
        found.append({"code": "partners", "message": f"{a_name} and {s_name} are partners in the tree."})
    if a in tree.ancestors_of(s) or s in tree.ancestors_of(a):
        found.append({"code": "lineage", "message": f"One of {a_name} and {s_name} is the other's parent or ancestor."})
    fs, fa = _birth_family(tree, s), _birth_family(tree, a)
    if fs and fa and fs.id != fa.id and set(fs.partner_ids) != set(fa.partner_ids):
        found.append(
            {
                "code": "different_parents",
                "message": f"{a_name} and {s_name} have different parents in the tree. "
                "If those parents are the same people, merge them first.",
            }
        )
    return found


# ── Snapshots ─────────────────────────────────────────────────────────────────

PERSON_FIELDS = (
    "id", "user_id", "fullname", "gender", "date_of_birth", "is_deceased", "date_of_death", "photo", "email",
    "story", "story_updated_at", "created_by_id", "created_at",
)


def _person_row(person):
    row = {f: getattr(person, f) for f in PERSON_FIELDS if f != "photo"}
    row["photo"] = person.photo.name if person.photo else None
    return _jsonable(row)


def _profile_row(person):
    profile = getattr(person.user, "profile", None) if person.user_id else None
    return _jsonable({"gender": profile.gender, "date_of_birth": profile.date_of_birth}) if profile else None


def _family_ids(person_ids):
    return set(
        Family.objects.filter(
            Q(partner1_id__in=person_ids) | Q(partner2_id__in=person_ids) | Q(children__person_id__in=person_ids)
        ).values_list("id", flat=True)
    )


def _families_row(family_ids):
    families = Family.objects.filter(id__in=family_ids).order_by("id")
    children = FamilyChild.objects.filter(family_id__in=family_ids).order_by("id")
    return _jsonable(
        {
            "families": [
                {
                    "id": f.id, "partner1": f.partner1_id, "partner2": f.partner2_id, "union_type": f.union_type,
                    "union_status": f.union_status, "created_by": f.created_by_id, "created_at": f.created_at,
                }
                for f in families
            ],
            "children": [
                {
                    "id": c.id, "family": c.family_id, "person": c.person_id, "lineage": c.lineage,
                    "created_by": c.created_by_id, "created_at": c.created_at,
                }
                for c in children
            ],
        }
    )


def _invites_row(person_ids):
    rows = FamilyInvite.objects.filter(Q(person_id__in=person_ids) | Q(anchor_id__in=person_ids)).order_by("id")
    return _jsonable([{"id": i.id, "person": i.person_id, "anchor": i.anchor_id, "status": i.status} for i in rows])


# ── Merging ───────────────────────────────────────────────────────────────────

def _merge_family_into(keep, drop):
    """Move ``drop``'s children into ``keep`` (no duplicates; a birth link wins) and delete ``drop``."""
    for row in list(drop.children.all()):
        existing = keep.children.filter(person_id=row.person_id).first()
        if existing:
            was_birth = row.lineage == "biological"
            row.delete()
            if was_birth and existing.lineage != "biological":
                existing.lineage = "biological"
                existing.save(update_fields=["lineage"])
        else:
            row.family = keep
            row.save(update_fields=["family"])
    drop.delete()


def _collapse(families):
    """Family units with the same partners become one (the oldest keeps its details)."""
    groups = {}
    unique = {fam.id: fam for fam in families}.values()
    for fam in sorted(unique, key=lambda f: f.created_at):
        groups.setdefault(frozenset(fam.partner_ids), []).append(fam)
    for same in groups.values():
        for extra in same[1:]:
            _merge_family_into(same[0], extra)


def _fuse(requester, survivor, absorbed, choices):
    """Do the merge. Returns the PersonMerge record. Caller holds the transaction."""
    ids = [survivor.id, absorbed.id]
    family_ids = _family_ids(ids)
    invite_ids = [row["id"] for row in _invites_row(ids)]
    before = {
        "absorbed": _person_row(absorbed),
        "survivor": _person_row(survivor),
        "profile": _profile_row(survivor),
        "family_ids": _jsonable(sorted(family_ids, key=str)),
        "tree": _families_row(family_ids),
        "invites": _invites_row(ids),
    }

    # 1. Same parents recorded twice (e.g. siblings added from two sides): one family first.
    _collapse(
        [fam for fam, _ in _rows_as_child(survivor.id)] + [fam for fam, _ in _rows_as_child(absorbed.id)]
    )
    # 2. The absorbed person's place as a child moves to the survivor.
    for row in FamilyChild.objects.filter(person=absorbed):
        mine = FamilyChild.objects.filter(family_id=row.family_id, person=survivor).first()
        if mine:
            if row.lineage == "biological" and mine.lineage != "biological":
                row.delete()
                mine.lineage = "biological"
                mine.save(update_fields=["lineage"])
            else:
                row.delete()
        else:
            row.person = survivor
            row.save(update_fields=["person"])
    # 3. Partnerships move, and partnerships that are now the same collapse.
    Family.objects.filter(partner1=absorbed).update(partner1=survivor)
    Family.objects.filter(partner2=absorbed).update(partner2=survivor)
    _collapse(list(Family.objects.filter(Q(partner1=survivor) | Q(partner2=survivor))))
    _cleanup(family_ids)

    # 4. Invites follow the person; a claim invite is moot once the survivor has an account.
    FamilyInvite.objects.filter(anchor=absorbed).update(anchor=survivor)
    claims = FamilyInvite.objects.filter(person=absorbed)
    if survivor.user_id:
        claims.filter(status="pending").update(status="revoked")
    claims.update(person=survivor)

    # 5. Details: chosen ones for people without an account; a member's profile only fills its gaps.
    if survivor.user_id:
        fill_profile_gaps(survivor.user, absorbed)
    else:
        _apply_choices(survivor, absorbed, choices)
    stories = [s for s in (survivor.story.strip(), absorbed.story.strip()) if s]
    survivor.story = STORY_DIVIDER.join(stories)[:50000]
    stamps = [t for t in (survivor.story_updated_at, absorbed.story_updated_at) if t]
    survivor.story_updated_at = max(stamps) if stamps else None
    survivor.save()
    absorbed_id, absorbed_name = absorbed.id, absorbed.fullname
    absorbed.delete()  # clears absorbed.id

    survivor.refresh_from_db()
    after = {
        "survivor": _person_row(survivor),
        "profile": _profile_row(survivor),
        "tree": _families_row(family_ids),
        "invites": _invites_row(ids[:1]) if invite_ids else [],
    }
    return PersonMerge.objects.create(
        survivor=survivor,
        absorbed_id=absorbed_id,
        absorbed_name=absorbed_name,
        merged_by=requester,
        before=before,
        after=_jsonable(after),
    )


def _rows_as_child(person_id):
    return [(fc.family, fc) for fc in FamilyChild.objects.filter(person_id=person_id).select_related("family")]


def _immediate(tree, person_id):
    """Names of parents, partners, children and siblings."""
    name = lambda pid: person_details(tree.people[pid])["name"]  # noqa: E731
    siblings = {
        fc.person_id for fam, _ in tree.families_as_child(person_id) for fc in tree.children[fam.id]
    } - {person_id}
    partners = {p for f in tree.families_as_partner(person_id) for p in f.partner_ids} - {person_id}
    return {
        "parents": sorted(name(p) for p in tree.parents_of(person_id)),
        "partners": sorted(name(p) for p in partners),
        "children": sorted(name(p) for p in tree.children_of(person_id)),
        "siblings": sorted(name(p) for p in siblings),
    }


def _describe_person(person, relation, tree):
    details = person_details(person)
    return {
        "id": str(person.id),
        "name": details["name"],
        "gender": details["gender"],
        "birth_date": details["birth_date"],
        "is_deceased": details["is_deceased"],
        "death_date": details["death_date"],
        "photo": details["photo"],  # the view turns this into a URL
        "email": None if person.user_id else person.email,
        "account": {"username": person.user.username} if person.user_id else None,
        "story": person.story.strip()[:240],
        "relation_to_viewer": relation["label"] if relation else None,
        "immediate": _immediate(tree, person.id),
    }


def merge_people(requester, survivor_id, absorb_id, fields=None, dry_run=False):
    """
    Fuse two people. With ``dry_run`` returns a preview (both people, default choices, blockers,
    and the survivor's resulting relatives) and changes nothing. Otherwise returns (merge, survivor).
    The person with an account always survives, whichever order they are given in.
    """
    me = ensure_person(requester)
    s_id, a_id = _uuid(survivor_id), _uuid(absorb_id)
    if s_id == a_id:
        raise FamilyError("Choose two different people.", code="same_person")

    with transaction.atomic():
        tree = load_tree(me)
        require_editor(role_in_tree(me, tree))
        require_in_tree(tree, s_id, a_id)
        lock = Person.objects.select_for_update(of=("self",)).select_related("user__profile")
        survivor, absorbed = lock.get(id=s_id), lock.get(id=a_id)
        if absorbed.user_id and not survivor.user_id:
            survivor, absorbed = absorbed, survivor
        choices = _choices(fields, survivor, absorbed)
        found = blockers(tree, survivor, absorbed)

        relations = relations_from(tree, me.id)
        preview = {
            "survivor_id": str(survivor.id),
            "absorbed_id": str(absorbed.id),
            "people": {
                str(p.id): _describe_person(p, relations.get(p.id), tree) for p in (survivor, absorbed)
            },
            "choices": {f: str(pid) for f, pid in choices.items()},
            "differs": {f: _value(survivor, f) != _value(absorbed, f) for f in FIELDS},
            "editable": not survivor.user_id,
            "blockers": found,
            "result": None,
        }
        if found:
            if dry_run:
                return preview
            raise FamilyError(found[0]["message"], code=found[0]["code"], extra={"blockers": found})

        point = transaction.savepoint()
        try:
            merge = _fuse(requester, survivor, absorbed, choices)
        except IntegrityError:
            transaction.savepoint_rollback(point)
            message = "These two are linked in a way that can't be combined automatically."
            if dry_run:
                preview["blockers"] = [{"code": "conflict", "message": message}]
                return preview
            raise FamilyError(message, code="conflict")

        if dry_run:
            after = load_tree(me)
            preview["result"] = _immediate(after, survivor.id) if survivor.id in after.people else None
            transaction.savepoint_rollback(point)
            return preview
        transaction.savepoint_commit(point)
        return merge, survivor


# ── Undo ──────────────────────────────────────────────────────────────────────

def undo_merge(requester, merge_id):
    """Restore both people exactly as they were, if nothing the merge touched has changed since."""
    me = ensure_person(requester)
    with transaction.atomic():
        merge = PersonMerge.objects.select_for_update().filter(id=_uuid(merge_id)).first()
        if not merge or merge.undone_at:
            raise FamilyError("That merge can't be undone.", status=404, code="not_found")
        if not merge.survivor_id:
            raise FamilyError("The merged person has since been removed.", code="changed")
        tree = load_tree(me)
        require_editor(role_in_tree(me, tree))
        require_in_tree(tree, merge.survivor_id)
        survivor = (
            Person.objects.select_for_update(of=("self",)).select_related("user__profile").get(id=merge.survivor_id)
        )

        before, after = merge.before, merge.after
        family_ids = before["family_ids"]
        current = {
            "survivor": _person_row(survivor),
            "profile": _profile_row(survivor),
            "tree": _families_row(family_ids),
            "invites": _invites_row([survivor.id]) if after["invites"] else [],
        }
        if _jsonable(current) != after:
            raise FamilyError(
                "The tree has changed since this merge, so it can't be undone automatically.", code="changed"
            )

        # People first (family rows point at them), then the family units exactly as they were.
        FamilyChild.objects.filter(family_id__in=family_ids).delete()
        _restore_person(before["absorbed"], create=True)
        _restore_person(before["survivor"], create=False)
        for f in before["tree"]["families"]:
            Family.objects.update_or_create(
                id=f["id"],
                defaults={
                    "partner1_id": f["partner1"], "partner2_id": f["partner2"], "union_type": f["union_type"],
                    "union_status": f["union_status"], "created_by_id": f["created_by"],
                },
            )
            Family.objects.filter(id=f["id"]).update(created_at=f["created_at"])
        for c in before["tree"]["children"]:
            FamilyChild.objects.create(
                id=c["id"], family_id=c["family"], person_id=c["person"], lineage=c["lineage"], created_by_id=c["created_by"]
            )
            FamilyChild.objects.filter(id=c["id"]).update(created_at=c["created_at"])
        for i in before["invites"]:
            FamilyInvite.objects.filter(id=i["id"]).update(person_id=i["person"], anchor_id=i["anchor"], status=i["status"])
        if before["profile"] is not None and survivor.user_id:
            profile = survivor.user.profile
            profile.gender = before["profile"]["gender"]
            profile.date_of_birth = before["profile"]["date_of_birth"]
            profile.save(update_fields=["gender", "date_of_birth"])

        merge.undone_at = timezone.now()
        merge.save(update_fields=["undone_at"])
        return merge


def _restore_person(row, create):
    values = {
        "user_id": row["user_id"], "fullname": row["fullname"], "gender": row["gender"],
        "date_of_birth": row["date_of_birth"], "is_deceased": row["is_deceased"], "date_of_death": row["date_of_death"],
        "photo": row["photo"] or None, "email": row["email"], "story": row["story"],
        "story_updated_at": row["story_updated_at"], "created_by_id": row["created_by_id"],
    }
    if create:
        Person.objects.create(id=row["id"], **values)
    else:
        Person.objects.filter(id=row["id"]).update(**values)
    Person.objects.filter(id=row["id"]).update(created_at=row["created_at"])

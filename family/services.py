"""
Family tree domain logic: loading a connected tree, deriving relationship labels, permissions,
and the mutations (add a relative, remove a link, remove a person).

No HTTP here. Views call these functions and translate ``FamilyError`` into responses.
"""
import re
import unicodedata
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import F, Func, Q, Value
from django.db.models.functions import Lower
from django.utils import timezone

from .models import AddRequest, Family, FamilyChild, Person

User = get_user_model()


class FamilyError(Exception):
    def __init__(self, message, status=400, code="invalid", extra=None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.extra = extra or {}


# ── People ────────────────────────────────────────────────────────────────────

PROFILE_GENDER = {"male": "male", "female": "female", "other": "other"}


def ensure_person(user):
    """Every member has exactly one Person; create it on first use."""
    person = Person.objects.filter(user=user).first()
    if person:
        return person
    profile = getattr(user, "profile", None)
    return Person.objects.create(
        user=user,
        fullname=user.fullname,
        gender=PROFILE_GENDER.get(getattr(profile, "gender", None), "unknown"),
        created_by=user,
    )


def person_details(person):
    """Name, gender, dates and photo. Members' details come from their own profile."""
    if person.user_id:
        user = person.user
        profile = getattr(user, "profile", None)
        return {
            "name": user.fullname,
            "gender": PROFILE_GENDER.get(getattr(profile, "gender", None), "unknown"),
            "birth_date": getattr(profile, "date_of_birth", None),
            "is_deceased": bool(getattr(profile, "is_deceased", False)),
            "death_date": getattr(profile, "date_of_death", None),
            "photo": profile.image if profile and profile.image else None,
        }
    return {
        "name": person.fullname,
        "gender": person.gender,
        "birth_date": person.date_of_birth,
        "is_deceased": person.is_deceased,
        "death_date": person.date_of_death,
        "photo": person.photo if person.photo else None,
    }


# ── Loading a connected tree ──────────────────────────────────────────────────

@dataclass
class Tree:
    people: dict = field(default_factory=dict)  # id -> Person
    families: dict = field(default_factory=dict)  # id -> Family
    children: dict = field(default_factory=lambda: defaultdict(list))  # family id -> [FamilyChild]

    def contains(self, person_id):
        return person_id in self.people

    def families_as_partner(self, person_id):
        return [f for f in self.families.values() if person_id in f.partner_ids]

    def families_as_child(self, person_id):
        return [
            (self.families[fid], fc)
            for fid, rows in self.children.items()
            for fc in rows
            if fc.person_id == person_id
        ]

    def birth_family(self, person_id):
        rows = self.families_as_child(person_id)
        for fam, fc in rows:
            if fc.lineage == "biological":
                return fam
        return rows[0][0] if rows else None

    def parents_of(self, person_id):
        return {pid for fam, _ in self.families_as_child(person_id) for pid in fam.partner_ids}

    def children_of(self, person_id):
        return {
            fc.person_id for fam in self.families_as_partner(person_id) for fc in self.children[fam.id]
        }

    def descendants_of(self, person_id):
        seen, queue = set(), deque([person_id])
        while queue:
            for child in self.children_of(queue.popleft()):
                if child not in seen:
                    seen.add(child)
                    queue.append(child)
        return seen

    def ancestors_of(self, person_id):
        seen, queue = set(), deque([person_id])
        while queue:
            for parent in self.parents_of(queue.popleft()):
                if parent not in seen:
                    seen.add(parent)
                    queue.append(parent)
        return seen


def _families_touching(person_ids):
    return Family.objects.filter(
        Q(partner1_id__in=person_ids) | Q(partner2_id__in=person_ids) | Q(children__person_id__in=person_ids)
    ).distinct()


def load_tree(person):
    """Everyone connected to ``person`` through family units (batched BFS, one round per hop)."""
    tree = Tree()
    seen_people = {person.id}
    frontier = {person.id}
    while frontier:
        new_families = [f for f in _families_touching(frontier) if f.id not in tree.families]
        for fam in new_families:
            tree.families[fam.id] = fam
        rows = list(FamilyChild.objects.filter(family_id__in=[f.id for f in new_families]))
        for fc in rows:
            tree.children[fc.family_id].append(fc)
        reached = {pid for f in new_families for pid in f.partner_ids} | {fc.person_id for fc in rows}
        frontier = reached - seen_people
        seen_people |= reached

    for p in Person.objects.filter(id__in=seen_people).select_related("user__profile", "created_by"):
        tree.people[p.id] = p
    return tree


# ── Relationship labels ───────────────────────────────────────────────────────

# path (tuple of steps from the viewer) -> (male, female, neutral)
LABELS = {
    (): ("you", "you", "you"),
    ("up",): ("father", "mother", "parent"),
    ("down",): ("son", "daughter", "child"),
    ("sp",): ("husband", "wife", "spouse"),
    ("sib",): ("brother", "sister", "sibling"),
    ("up", "up"): ("grandfather", "grandmother", "grandparent"),
    ("down", "down"): ("grandson", "granddaughter", "grandchild"),
    ("up", "up", "up"): ("great-grandfather", "great-grandmother", "great-grandparent"),
    ("down", "down", "down"): ("great-grandson", "great-granddaughter", "great-grandchild"),
    ("up", "sp"): ("stepfather", "stepmother", "step-parent"),
    ("sp", "down"): ("stepson", "stepdaughter", "stepchild"),
    ("sp", "up"): ("father-in-law", "mother-in-law", "parent-in-law"),
    ("down", "sp"): ("son-in-law", "daughter-in-law", "child-in-law"),
    ("sib", "sp"): ("brother-in-law", "sister-in-law", "sibling-in-law"),
    ("sp", "sib"): ("brother-in-law", "sister-in-law", "sibling-in-law"),
    ("up", "sib"): ("uncle", "aunt", "aunt or uncle"),
    ("up", "sib", "sp"): ("uncle", "aunt", "aunt or uncle"),
    ("sib", "down"): ("nephew", "niece", "niece or nephew"),
    ("sp", "sib", "down"): ("nephew", "niece", "niece or nephew"),
    ("up", "sib", "down"): ("cousin", "cousin", "cousin"),
    ("up", "up", "sib"): ("great-uncle", "great-aunt", "great-aunt or uncle"),
    ("sib", "down", "down"): ("grandnephew", "grandniece", "grandniece or nephew"),
    ("up", "up", "sp"): ("step-grandfather", "step-grandmother", "step-grandparent"),
    ("down", "down", "sp"): ("grandson-in-law", "granddaughter-in-law", "grandchild-in-law"),
    ("sp", "up", "up"): ("grandfather-in-law", "grandmother-in-law", "grandparent-in-law"),
    ("sp", "up", "sib"): ("uncle-in-law", "aunt-in-law", "aunt or uncle-in-law"),
    ("sp", "up", "sib", "sp"): ("uncle-in-law", "aunt-in-law", "aunt or uncle-in-law"),
    ("sp", "up", "sib", "down"): ("cousin-in-law", "cousin-in-law", "cousin-in-law"),
    ("sp", "sib", "sp"): ("brother-in-law", "sister-in-law", "sibling-in-law"),
    ("sib", "sp", "sib"): ("brother-in-law", "sister-in-law", "sibling-in-law"),
    ("up", "sib", "down", "sp"): ("cousin-in-law", "cousin-in-law", "cousin-in-law"),
    ("sib", "down", "sp"): ("nephew-in-law", "niece-in-law", "niece or nephew-in-law"),
    ("sp", "sib", "down", "down"): ("grandnephew", "grandniece", "grandniece or nephew"),
}

GENERATION_STEP = {"up": -1, "down": 1, "sp": 0, "sib": 0}


def _adjacency(tree):
    adj = defaultdict(list)  # person -> [(neighbor, step, is_step_lineage)]
    for fam in tree.families.values():
        partners = fam.partner_ids
        rows = tree.children[fam.id]
        if len(partners) == 2:
            a, b = partners
            adj[a].append((b, "sp", False))
            adj[b].append((a, "sp", False))
        for fc in rows:
            step = fc.lineage == "step"
            for p in partners:
                adj[fc.person_id].append((p, "up", step))
                adj[p].append((fc.person_id, "down", step))
        for i, x in enumerate(rows):
            for y in rows[i + 1 :]:
                adj[x.person_id].append((y.person_id, "sib", False))
                adj[y.person_id].append((x.person_id, "sib", False))
    return adj


def relations_from(tree, origin_id):
    """
    Shortest path from ``origin_id`` to everyone in the tree.
    Returns {person_id: {"label": str, "generation": int, "degree": int}}.
    """
    adj = _adjacency(tree)
    paths = {origin_id: ((), 0, False)}
    queue = deque([origin_id])
    while queue:
        cur = queue.popleft()
        path, gen, _ = paths[cur]
        for nxt, step, is_step in adj[cur]:
            if nxt not in paths:
                paths[nxt] = (path + (step,), gen + GENERATION_STEP[step], is_step)
                queue.append(nxt)

    out = {}
    for pid, (path, gen, is_step) in paths.items():
        gender = person_details(tree.people[pid])["gender"] if pid in tree.people else "unknown"
        names = LABELS.get(path)
        if names:
            label = names[0] if gender == "male" else names[1] if gender == "female" else names[2]
            if is_step and len(path) == 1 and path[0] in ("up", "down"):
                label = f"step{label}" if label in ("father", "mother", "son", "daughter") else f"step-{label}"
        else:
            label = "in-law" if "sp" in path else "relative"
        out[pid] = {"label": label, "generation": gen, "degree": len(path)}
    return out


# ── Permissions ───────────────────────────────────────────────────────────────

def role_in_tree(me, tree):
    """
    The viewer's role in this tree: "owner", "editor" or "contributor". A tree nobody owns yet
    (someone starting theirs) treats whoever is acting as its owner.
    """
    if me.tree_role in ("owner", "editor"):
        return me.tree_role
    has_owner = any(p.user_id and p.tree_role == "owner" for p in tree.people.values())
    return "contributor" if has_owner else "owner"


def can_edit(role):
    return role in ("owner", "editor")


def require_editor(role, message="Only the tree owner or an editor can do that. Ask the owner for edit access."):
    if not can_edit(role):
        raise FamilyError(message, status=403, code="needs_editor")


def permissions_for(viewer, person, role):
    """
    Owners and editors change the tree directly. Contributors can add relatives (the owner approves
    them) and look after people they added themselves; everything else is read-only for them.
    Stories belong to whoever added the person.
    """
    is_self = person.user_id == viewer.id
    editor = can_edit(role)
    own_addition = not person.user_id and person.created_by_id == viewer.id
    return {
        "edit": is_self or (not person.user_id and (editor or own_addition)),
        "mark_deceased": not is_self and editor,
        "add_relative": True,
        "remove": not is_self and (editor or own_addition),
        "write_story": own_addition,
        "manage_access": role == "owner" and bool(person.user_id) and not is_self,
    }


def owner_ids(tree):
    """Members of the tree who own it. A tree can have several owners with equal rights."""
    return {pid for pid, p in tree.people.items() if p.user_id and p.tree_role == "owner"}


def can_step_down(me, tree):
    """An owner may give up ownership only while someone else still owns the tree."""
    return me.tree_role == "owner" and bool(owner_ids(tree) - {me.id})


def is_searchable_member(user):
    """Real members only: not admins, not legacy placeholder or invited-only accounts."""
    return (
        user.is_active
        and not user.is_staff
        and not getattr(user, "is_invited", False)
        and not getattr(user, "is_deceased", False)
    )


def find_invited_by_email(query):
    """
    The invited-but-not-yet-registered account whose email is exactly ``query``, else None.

    Invited placeholders stay out of name and partial searches; only someone who types the complete
    email (so already knows it) can find one. Signing up with that email later claims the same account.
    """
    email = (query or "").strip().lower()
    if "@" not in email:
        return None
    return (
        User.objects.filter(
            email__iexact=email, is_invited=True, is_active=True, is_staff=False, is_deceased=False
        )
        .select_related("profile", "person")
        .first()
    )


def is_addable_member(user):
    """Searchable members, plus invited accounts (reachable only by their exact email)."""
    return is_searchable_member(user) or bool(
        user.is_active and not user.is_staff and not user.is_deceased and getattr(user, "is_invited", False)
    )


_FOLD = {
    "a": "àáâãäåāăą", "c": "çćč", "d": "ď", "e": "èéêëēėęě", "i": "ìíîïīį", "l": "ł", "n": "ñńň",
    "o": "òóôõöøōő", "r": "ř", "s": "śšş", "t": "ť", "u": "ùúûüūůűų", "y": "ýÿ", "z": "źżž",
}
_ACCENTED = "".join(_FOLD.values())
_PLAIN = "".join(k * len(v) for k, v in _FOLD.items())


def _folded(field):
    """The column lower-cased with accents removed, so "José" matches "jose" (no DB extension needed)."""
    return Func(Lower(F(field)), Value(_ACCENTED), Value(_PLAIN), function="translate")


def _search_tokens(query):
    """Lower-cased, accent-stripped search words (an email or username stays one word)."""
    text = unicodedata.normalize("NFKD", (query or "").strip())
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return [t for t in re.split(r"\s+", text) if t]


def _search_rank(user, query, tokens):
    """Lower is better: exact email, exact name, name/email starts with the query, then the rest."""
    q = query.lower()
    name = " ".join(_search_tokens(user.fullname))
    email = user.email.lower()
    if email == q:
        return 0
    if name == " ".join(tokens):
        return 1
    if name.startswith(" ".join(tokens)) or email.startswith(q) or user.username.lower().startswith(q):
        return 2
    if all(any(part.startswith(t) for part in name.split()) for t in tokens):
        return 3
    return 4


def search_members(requester, query, limit=8):
    """
    Find LegacyVerse members by name, username or email (full or partial), flagged by tree membership.

    Every word typed must appear in the name, username or email, in any order and ignoring case and
    accents ("khan ali" finds Ali Khan, "ali@ex" finds ali@example.com). Accounts with no tree person
    yet are found too, since that person is created the first time they are added.
    """
    query = (query or "").strip()
    if len(query) < 2:
        return []
    tokens = _search_tokens(query)
    match = Q()
    for token in tokens:
        match &= Q(name_folded__contains=token) | Q(username__icontains=token) | Q(email__icontains=token)
    candidates = list(
        User.objects.filter(is_active=True, is_staff=False, is_invited=False, is_deceased=False)
        .exclude(id=requester.id)
        .annotate(name_folded=_folded("fullname"))
        .filter(match)
        .select_related("profile", "person")[:200]
    )
    candidates.sort(key=lambda u: (_search_rank(u, query, tokens), u.fullname.lower()))
    qs = candidates[:limit]
    my_tree = load_tree(ensure_person(requester)).people
    rows = []
    for user in qs:
        row = member_row(user, my_tree)
        row["rank"] = _search_rank(user, query, tokens)
        rows.append(row)
    return rows


def member_row(user, my_tree):
    """A member search result: the account, their tree person (if any) and where they sit."""
    person = getattr(user, "person", None)
    in_any_tree = bool(person) and (
        Family.objects.filter(Q(partner1=person) | Q(partner2=person)).exists()
        or FamilyChild.objects.filter(person=person).exists()
    )
    in_mine = bool(person) and person.id in my_tree
    return {
        "kind": "member",
        "rank": 0,
        "user": user,
        "person": person,
        "in_your_tree": in_mine,
        "in_another_tree": in_any_tree and not in_mine,
    }


def search_tree_people(requester, query, limit=8):
    """
    People already in the requester's tree who have no account (added by name or invite email).
    Same matching rules as member search: every word must be in the name or email, any order, no accents.
    """
    query = (query or "").strip()
    tokens = _search_tokens(query)
    if len(query) < 2 or not tokens:
        return []
    me = ensure_person(requester)
    found = []
    for person in load_tree(me).people.values():
        if person.user_id or person.id == me.id:
            continue
        name = " ".join(_search_tokens(person.fullname))
        email = (person.email or "").lower()
        if not all(t in name or t in email for t in tokens):
            continue
        if email == query.lower():
            rank = 0
        elif name == " ".join(tokens):
            rank = 1
        elif name.startswith(" ".join(tokens)) or (email and email.startswith(query.lower())):
            rank = 2
        elif all(any(part.startswith(t) for part in name.split()) for t in tokens):
            rank = 3
        else:
            rank = 4
        found.append((rank, name, person))
    found.sort(key=lambda row: (row[0], row[1]))
    return [{"person": person, "rank": rank} for rank, _, person in found[:limit]]


def link_account(requester, person_id, user_id):
    """
    Attach a member's account to someone who was added without one (e.g. they signed up later).
    Their account must not already be in a family tree; the tree person keeps their place and story.
    """
    me = ensure_person(requester)
    with transaction.atomic():
        tree = load_tree(me)
        require_editor(role_in_tree(me, tree))
        pid = _uuid(person_id)
        require_in_tree(tree, pid)
        person = Person.objects.select_for_update().get(id=pid)
        if person.user_id:
            raise FamilyError(f"{person.display_name} is already linked to an account.", code="has_account")
        if person.is_deceased:
            raise FamilyError("Someone who has passed away can't be linked to an account.", code="deceased")
        user = User.objects.filter(id=user_id).select_related("profile").first()
        if not user or not is_addable_member(user):
            raise FamilyError("That account wasn't found.", status=404, code="no_account")
        existing = Person.objects.filter(user=user).first()
        if existing:
            in_family = (
                Family.objects.filter(Q(partner1=existing) | Q(partner2=existing)).exists()
                or FamilyChild.objects.filter(person=existing).exists()
            )
            if in_family:
                raise FamilyError(
                    f"{user.fullname} is already part of a family tree. Ask them to link with you from their tree instead.",
                    code="in_another_tree",
                )
            existing.delete()  # an empty, unconnected person record for that account
        person.user = user
        person.email = None
        person.save(update_fields=["user", "email", "updated_at"])
        fill_profile_gaps(user, person)
        return person


def fill_profile_gaps(user, person):
    """
    When an account takes over a person (link, claim invite, or signup by invited email), keep what
    the family recorded wherever the member's own profile is still empty. Members' details come
    from their profile, so without this a "brother" would show as "sibling" once he joins.
    """
    profile = getattr(user, "profile", None)
    if not profile:
        return
    changed = []
    if not profile.date_of_birth and person.date_of_birth:
        profile.date_of_birth = person.date_of_birth
        changed.append("date_of_birth")
    if profile.gender in (None, "", "prefer_not_to_say") and person.gender in ("male", "female", "other"):
        profile.gender = person.gender
        changed.append("gender")
    if changed:
        profile.save(update_fields=changed)


def require_in_tree(tree, *person_ids):
    for pid in person_ids:
        if not tree.contains(pid):
            raise FamilyError("That person isn't in your family tree.", status=404, code="not_in_tree")


# ── Mutations ─────────────────────────────────────────────────────────────────

RELATIONS = {
    "father": ("parent", "male"),
    "mother": ("parent", "female"),
    "parent": ("parent", None),
    "son": ("child", "male"),
    "daughter": ("child", "female"),
    "child": ("child", None),
    "brother": ("sibling", "male"),
    "sister": ("sibling", "female"),
    "sibling": ("sibling", None),
    "husband": ("partner", "male"),
    "wife": ("partner", "female"),
    "spouse": ("partner", None),
    "partner": ("partner", None),
}


def _cleanup(family_ids):
    """Drop family units that no longer connect anyone (fewer than two members, or a lone partner)."""
    for fam in Family.objects.filter(id__in=family_ids):
        partners = len(fam.partner_ids)
        kids = fam.children.count()
        if partners + kids < 2 or (partners == 1 and kids == 0):
            fam.delete()


def _resolve_target(requester, data, tree):
    """Find or create the person being added. Returns (person, created, invite_email)."""
    existing_id = data.get("person_id")
    if existing_id:
        existing_id = _uuid(existing_id)
        require_in_tree(tree, existing_id)
        return tree.people[existing_id], False, None

    user_id = data.get("user_id")
    if user_id:
        user = User.objects.filter(id=user_id, is_active=True).select_related("profile").first()
        if not user or not is_addable_member(user):
            raise FamilyError("That account wasn't found.", status=404, code="no_account")
        if user.id == requester.id:
            raise FamilyError("You can't add yourself as your own relative.")
        return ensure_person(user), False, None

    email = (data.get("email") or "").strip().lower() or None
    if email:
        user = User.objects.filter(email__iexact=email).select_related("profile").first()
        if user:
            if user.id == requester.id:
                raise FamilyError("You can't add yourself as your own relative.")
            return ensure_person(user), False, None
        if Person.objects.filter(user__isnull=True, email__iexact=email).exists():
            raise FamilyError(
                "Someone with this email has already been invited to a family tree.", code="already_invited"
            )

    if not (data.get("fullname") or "").strip():
        raise FamilyError("Enter the person's name.", code="name_required")

    person = Person(
        fullname=data["fullname"].strip(),
        gender=data.get("gender") or "unknown",
        date_of_birth=data.get("date_of_birth"),
        is_deceased=bool(data.get("is_deceased")),
        date_of_death=data.get("date_of_death") if data.get("is_deceased") else None,
        email=None if data.get("is_deceased") else email,
        created_by=requester,
    )
    if data.get("photo"):
        person.photo = data["photo"]
    person.save()
    return person, True, person.email


def _place(requester, tree, anchor, target, role, data):
    """Put ``target`` into the family units around ``anchor`` as their parent, child, sibling or partner."""
    in_tree = tree.contains(target.id)
    if role == "parent":
        if in_tree and target.id in tree.descendants_of(anchor.id):
            raise FamilyError(f"{target.display_name} is a descendant of {anchor.display_name}.", code="cycle")
        fam = tree.birth_family(anchor.id)
        if fam is None:
            fam = Family.objects.create(created_by=requester)
            FamilyChild.objects.create(family=fam, person=anchor, created_by=requester)
        if target.id in fam.partner_ids:
            raise FamilyError("They are already linked as a parent.", code="exists")
        target_gender = person_details(target)["gender"]
        for pid in fam.partner_ids:
            other = tree.people.get(pid) or Person.objects.get(id=pid)
            if target_gender in ("male", "female") and person_details(other)["gender"] == target_gender:
                word = "father" if target_gender == "male" else "mother"
                raise FamilyError(
                    f"{anchor.display_name} already has a {word} in the tree.", code="parent_exists"
                )
        if fam.partner1_id is None:
            fam.partner1 = target
        elif fam.partner2_id is None:
            fam.partner2 = target
        else:
            raise FamilyError(f"{anchor.display_name} already has two parents.", code="parents_full")
        fam.save()

    elif role == "child":
        if in_tree and target.id in tree.ancestors_of(anchor.id):
            raise FamilyError(f"{target.display_name} is an ancestor of {anchor.display_name}.", code="cycle")
        lineage = data.get("lineage") or "biological"
        family_id = data.get("family_id")
        own = tree.families_as_partner(anchor.id)
        if family_id:
            fam = next((f for f in own if str(f.id) == str(family_id)), None)
            if fam is None:
                raise FamilyError("Choose one of their partnerships.", code="bad_family")
        elif len(own) == 1:
            fam = own[0]
        elif not own:
            fam = Family.objects.create(partner1=anchor, created_by=requester)
        else:
            raise FamilyError(
                "Who is the other parent?",
                code="choose_family",
                extra={"families": [str(f.id) for f in own]},
            )
        if any(fc.person_id == target.id for fc in tree.children.get(fam.id, [])):
            raise FamilyError("They are already linked as a child.", code="exists")
        if lineage == "biological" and FamilyChild.objects.filter(person=target, lineage="biological").exists():
            raise FamilyError(
                f"{target.display_name} already has birth parents in a tree.", code="has_parents"
            )
        FamilyChild.objects.create(family=fam, person=target, lineage=lineage, created_by=requester)

    elif role == "sibling":
        fam = tree.birth_family(anchor.id)
        if fam is None:
            fam = Family.objects.create(created_by=requester)
            FamilyChild.objects.create(family=fam, person=anchor, created_by=requester)
        if any(fc.person_id == target.id for fc in tree.children.get(fam.id, [])):
            raise FamilyError("They are already siblings.", code="exists")
        if FamilyChild.objects.filter(person=target, lineage="biological").exists():
            raise FamilyError(
                f"{target.display_name} already has parents in a tree. Add them as a child of those parents instead.",
                code="has_parents",
            )
        FamilyChild.objects.create(family=fam, person=target, created_by=requester)

    else:  # partner
        own = tree.families_as_partner(anchor.id)
        if any(target.id in f.partner_ids for f in own):
            raise FamilyError("They are already partners.", code="exists")
        open_family = next((f for f in own if len(f.partner_ids) == 1), None)
        if open_family:
            if open_family.partner1_id is None:
                open_family.partner1 = target
            else:
                open_family.partner2 = target
            open_family.save()
        else:
            Family.objects.create(
                partner1=anchor,
                partner2=target,
                union_type=data.get("union_type") or "married",
                created_by=requester,
            )


def _direct_link(tree, anchor_id, target_id):
    """How target is directly linked to anchor: (family, "partner" | "child" | "parent" | "sibling") or None."""
    for fam in tree.families_as_partner(anchor_id):
        if target_id in fam.partner_ids:
            return fam, "partner"
        if any(fc.person_id == target_id for fc in tree.children[fam.id]):
            return fam, "child"
    for fam, _ in tree.families_as_child(anchor_id):
        if target_id in fam.partner_ids:
            return fam, "parent"
        if any(fc.person_id == target_id for fc in tree.children[fam.id]):
            return fam, "sibling"
    return None


def change_relation(requester, anchor_id, target_id, relation, data=None):
    """
    Re-label how ``target`` relates to ``anchor`` (e.g. a son added as a brother by mistake):
    their current direct link is removed and they are placed again with the new relationship.
    Everyone else in the tree stays where they are.
    """
    data = dict(data or {})
    if relation not in RELATIONS:
        raise FamilyError("Unknown relationship.", code="bad_relation")
    role, implied_gender = RELATIONS[relation]
    anchor_id, target_id = _uuid(anchor_id), _uuid(target_id)
    if anchor_id == target_id:
        raise FamilyError("A person can't be their own relative.")
    me = ensure_person(requester)
    with transaction.atomic():
        tree = load_tree(me)
        require_editor(role_in_tree(me, tree))
        require_in_tree(tree, anchor_id, target_id)
        link = _direct_link(tree, anchor_id, target_id)
        if link is None:
            raise FamilyError(
                "They aren't directly related, so there's no relationship to change. Add the link instead.",
                code="not_direct",
            )
        fam, current = link
        if current == role:
            # Same kind of link: only the gendered word may differ (e.g. brother -> sister).
            pass
        else:
            # Detach the current link.
            if current in ("partner", "parent"):
                if fam.partner1_id == target_id:
                    fam.partner1 = None
                else:
                    fam.partner2 = None
                fam.save()
            else:
                FamilyChild.objects.filter(family=fam, person_id=target_id).delete()

        target = Person.objects.select_related("user__profile").get(id=target_id)
        # The relationship word implies a gender for people without an account (son -> male).
        if implied_gender and not target.user_id and target.gender != implied_gender:
            target.gender = implied_gender
            target.save(update_fields=["gender", "updated_at"])

        if current != role:
            fresh = load_tree(tree.people[anchor_id])
            anchor = fresh.people[anchor_id]
            _place(requester, fresh, anchor, target, role, data)
            _cleanup([fam.id])
    return target


def _json_placement(data):
    """The placement options of an add, in a form that can wait in the database."""
    out = {k: str(data[k]) for k in ("lineage", "family_id", "union_type") if data.get(k)}
    if data.get("not_duplicate_of"):
        out["not_duplicate_of"] = [str(i) for i in data["not_duplicate_of"]]
    return out


class _Rollback(Exception):
    pass


def _check_placement(requester, tree, anchor, target, role, data):
    """Raise the same errors adding would, without changing anything."""
    try:
        with transaction.atomic():
            _place(requester, tree, anchor, target, role, data)
            raise _Rollback
    except _Rollback:
        pass


def add_relative(requester, anchor_id, relation, data):
    """
    Add (or link) a relative of ``anchor_id``. ``relation`` is how the new person relates to the
    anchor: father, mother, parent, son, daughter, child, brother, sister, sibling, husband, wife,
    spouse. Owners and editors change the tree at once; a contributor's addition becomes a request
    the owner approves. Returns (person, invite_email, request); ``request`` is None when applied.
    """
    if relation not in RELATIONS:
        raise FamilyError("Unknown relationship.", code="bad_relation")
    role, implied_gender = RELATIONS[relation]
    if implied_gender and not data.get("gender"):
        data = {**data, "gender": implied_gender}

    anchor_id = _uuid(anchor_id)
    me = ensure_person(requester)
    with transaction.atomic():
        tree = load_tree(me)
        require_in_tree(tree, anchor_id)
        anchor = tree.people[anchor_id]
        access = role_in_tree(me, tree)
        target, created, invite_email = _resolve_target(requester, data, tree)
        if target.id == anchor.id:
            raise FamilyError("A person can't be their own relative.")

        if can_edit(access):
            if me.tree_role != access:  # starting a tree makes you its owner
                me.tree_role = access
                me.save(update_fields=["tree_role", "updated_at"])
            _place(requester, tree, anchor, target, role, data)
            return target, (invite_email if created else None), None

        _check_placement(requester, tree, anchor, target, role, data)
        if created:
            target.is_pending = True
            target.save(update_fields=["is_pending", "updated_at"])
        request = AddRequest.objects.create(
            requested_by=requester,
            anchor=anchor,
            target=target,
            target_is_new=created,
            relation=relation,
            data=_json_placement(data),
        )
    return target, None, request


@contextmanager
def tree_with_pending(me, requests):
    """
    The viewer's tree as it will look once the new people waiting for approval are in it, so they
    can be drawn as previews. Yields (tree, {person_id: request}); everything is rolled back on exit.
    Requests that no longer fit the tree are left out.
    """
    shown = {}
    if not any(r.target_is_new for r in requests):
        yield load_tree(me), shown
        return
    with transaction.atomic():
        try:
            tree = load_tree(me)
            for req in requests:
                anchor = tree.people.get(req.anchor_id)
                if not req.target_is_new or anchor is None:
                    continue
                try:
                    with transaction.atomic():
                        _place(req.requested_by, tree, anchor, req.target, RELATIONS[req.relation][0], req.data)
                except (FamilyError, IntegrityError):
                    continue
                shown[req.target_id] = req
                tree = load_tree(me)
            yield tree, shown
        finally:
            transaction.set_rollback(True)


def pending_requests(tree):
    return list(
        AddRequest.objects.filter(status="pending", anchor_id__in=list(tree.people))
        .select_related("requested_by", "anchor__user__profile", "target__user__profile")
        .order_by("created_at")
    )


def decide_request(decider, request_id, approve):
    """The owner approves (the person joins the tree) or declines; the requester may withdraw. Returns the request."""
    me = ensure_person(decider)
    with transaction.atomic():
        req = (
            AddRequest.objects.select_for_update(of=("self",))
            .select_related("requested_by", "target")
            .filter(id=_uuid(request_id), status="pending")
            .first()
        )
        if req is None:
            raise FamilyError("That request is no longer waiting.", status=404, code="not_found")
        if not approve and req.requested_by_id == decider.id:
            req.delete()  # withdrawing needs no place in the tree
            return req
        tree = load_tree(me)
        require_in_tree(tree, req.anchor_id)
        is_owner = role_in_tree(me, tree) == "owner"
        if approve and not is_owner:
            raise FamilyError("Only the tree owner can approve additions.", status=403, code="needs_owner")
        if not approve and not is_owner and req.requested_by_id != decider.id:
            raise FamilyError("Only the tree owner can decline additions.", status=403, code="needs_owner")

        if not approve:
            req.delete()  # a new person waiting only for this request goes with it
            return req

        if me.tree_role != "owner":  # an ownerless tree: whoever decides takes it over
            me.tree_role = "owner"
            me.save(update_fields=["tree_role", "updated_at"])
        target = req.target
        _place(req.requested_by, tree, tree.people[req.anchor_id], target, RELATIONS[req.relation][0], req.data)
        if target.is_pending:
            target.is_pending = False
            target.save(update_fields=["is_pending", "updated_at"])
        req.status = "approved"
        req.decided_by = decider
        req.decided_at = timezone.now()
        req.save(update_fields=["status", "decided_by", "decided_at"])
    return req


ACCESS_ROLES = ("owner", "editor", "contributor")


def set_access(requester, person_id, role):
    """
    An owner sets what a member may do: "owner" (co-owner: approves additions and manages access),
    "editor" (changes the tree directly) or "contributor" (additions wait for an owner). Owners are
    equal, so an owner can change another owner's access too. An owner can step down by changing
    their own access, but the tree always keeps at least one owner.
    """
    if role not in ACCESS_ROLES:
        raise FamilyError("Choose owner, editor or contributor.", code="bad_role")
    me = ensure_person(requester)
    with transaction.atomic():
        tree = load_tree(me)
        # Lock the owners first (in a fixed order) so two owners changing each other's access at the
        # same moment are serialised, then decide from what is committed now.
        owners = set(
            Person.objects.select_for_update()
            .filter(id__in=owner_ids(tree), tree_role="owner")
            .order_by("id")
            .values_list("id", flat=True)
        )
        if me.id not in owners and (owners or role_in_tree(me, tree) != "owner"):
            raise FamilyError("Only a tree owner can change who can edit.", status=403, code="needs_owner")
        pid = _uuid(person_id)
        require_in_tree(tree, pid)
        person = Person.objects.select_for_update().get(id=pid)
        if not person.user_id:
            raise FamilyError("They need a LegacyVerse account before they can be given access.", code="no_account")
        if person.tree_role == role:
            return person
        if pid in owners and role != "owner" and not owners - {pid}:
            raise FamilyError("A tree needs at least one owner. Make someone else an owner first.", code="last_owner")
        if not owners and pid != me.id:  # an ownerless tree: whoever hands out access takes it over
            me.tree_role = "owner"
            me.save(update_fields=["tree_role", "updated_at"])
        person.tree_role = role
        person.save(update_fields=["tree_role", "updated_at"])
    return person


def remove_link(requester, family_id, person_id):
    """Detach one person from one family unit (as partner or child)."""
    me = ensure_person(requester)
    with transaction.atomic():
        tree = load_tree(me)
        require_editor(role_in_tree(me, tree))
        fam = tree.families.get(_uuid(family_id))
        if fam is None:
            raise FamilyError("That family isn't in your tree.", status=404, code="not_in_tree")
        pid = _uuid(person_id)
        if pid in fam.partner_ids:
            if fam.partner1_id == pid:
                fam.partner1 = None
            else:
                fam.partner2 = None
            fam.save()
        else:
            deleted, _ = FamilyChild.objects.filter(family=fam, person_id=pid).delete()
            if not deleted:
                raise FamilyError("That person isn't part of this family.", status=404, code="not_member")
        _cleanup([fam.id])


def remove_person(requester, person_id):
    """
    Remove someone from the tree. People without an account are deleted with their story;
    members are only unlinked from every family unit (their account and profile stay).
    """
    me = ensure_person(requester)
    with transaction.atomic():
        tree = load_tree(me)
        pid = _uuid(person_id)
        require_in_tree(tree, pid)
        if pid == me.id:
            raise FamilyError("You can't remove yourself from the tree here.", code="self")
        person = tree.people[pid]
        if not permissions_for(requester, person, role_in_tree(me, tree))["remove"]:
            raise FamilyError(
                "Only the tree owner or an editor can remove people. Ask the owner for edit access.",
                status=403,
                code="needs_editor",
            )
        touched = [f.id for f in tree.families_as_partner(pid)] + [f.id for f, _ in tree.families_as_child(pid)]
        AddRequest.objects.filter(anchor=person).delete()  # their new people are discarded with them
        if person.user_id:
            Family.objects.filter(partner1=person).update(partner1=None)
            Family.objects.filter(partner2=person).update(partner2=None)
            FamilyChild.objects.filter(person=person).delete()
        else:
            person.delete()
        _cleanup(touched)


def update_person(requester, person_id, data):
    """
    Edit a person's details. Members set their own gender and birth date (stored on their profile);
    relatives may only record a member's death. People without an account are edited by the owner,
    an editor, or whoever added them. ``data`` holds only the fields to change.
    """
    me = ensure_person(requester)
    pid = _uuid(person_id)
    tree = load_tree(me)
    require_in_tree(tree, pid)
    person = tree.people[pid]
    perms = permissions_for(requester, person, role_in_tree(me, tree))

    if person.user_id:
        is_self = person.user_id == requester.id
        allowed = {"gender", "date_of_birth"} if is_self else (
            {"is_deceased", "date_of_death"} if perms["mark_deceased"] else set()
        )
        if set(data) - allowed:
            raise FamilyError("Only they can change their own details.", status=403, code="forbidden")
        profile = person.user.profile
        if "gender" in data:
            profile.gender = data["gender"] if data["gender"] in ("male", "female", "other") else "prefer_not_to_say"
        if "date_of_birth" in data:
            profile.date_of_birth = data["date_of_birth"]
        if "is_deceased" in data:
            profile.is_deceased = data["is_deceased"]
            if not data["is_deceased"]:
                profile.date_of_death = None
        if "date_of_death" in data:
            profile.date_of_death = data["date_of_death"]
        profile.save()
    else:
        if not perms["edit"]:
            raise FamilyError(
                "Only the tree owner or an editor can change this person. Ask the owner for edit access.",
                status=403,
                code="needs_editor",
            )
        for field in ("fullname", "gender", "date_of_birth", "is_deceased", "date_of_death", "photo"):
            if field in data:
                setattr(person, field, data[field])
        if person.is_deceased:
            person.email = None
        elif "email" in data:
            person.email = (data["email"] or "").strip().lower() or None
        if not person.is_deceased:
            person.date_of_death = None
        person.save()
    return person


def _uuid(value):
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise FamilyError("Not found.", status=404, code="not_found")

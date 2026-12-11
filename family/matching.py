"""
Duplicate detection: before someone adds a new person, find people who are probably the same one,
either already in the requester's tree or a LegacyVerse member.

Scores are 0..1 and built from explainable signals (name, birth date, gender, email, where they
already sit relative to the anchor). Every match carries the reasons shown to the user.
"""
import re
import unicodedata
from difflib import SequenceMatcher

from django.contrib.auth import get_user_model
from django.db.models import Q

from .models import DismissedMatch, Family, FamilyChild
from .services import RELATIONS, _folded, ensure_person, is_searchable_member, load_tree, person_details

User = get_user_model()

THRESHOLD = 0.75
LIMIT = 3


# ── Names ─────────────────────────────────────────────────────────────────────

def name_tokens(name):
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    return re.findall(r"[^\W_]+", text)


def _skeleton(token):
    """Rough transliteration key: Muhammad/Mohammed -> mhmd, Aisha/Ayesha -> ash, Fatimah -> ftm."""
    t = token.rstrip("h") if len(token) > 3 else token
    t = t.replace("ph", "f").replace("ou", "u").replace("ee", "i")
    head, tail = t[:1], re.sub(r"[aeiouy]", "", t[1:])
    if head in "aeiou":  # Omar/Umar/Imran-style variants differ only in the opening vowel
        head = "a"
    return re.sub(r"(.)\1+", r"\1", head + tail)


def _token_similarity(a, b):
    if a == b:
        return 1.0
    if len(a) == 1 or len(b) == 1:  # an initial
        return 0.7 if a[0] == b[0] else 0.0
    if _skeleton(a) == _skeleton(b):
        return 0.9
    ratio = SequenceMatcher(None, a, b).ratio()
    return ratio * 0.9 if ratio >= 0.8 else 0.0


def name_similarity(a, b):
    """0..1. Compares first and last names, tolerating spelling variants, initials and a swapped order."""
    if not a or not b:
        return 0.0
    if len(a) == 1 or len(b) == 1:
        return _token_similarity(a[0], b[0]) * 0.85
    first, last = _token_similarity(a[0], b[0]), _token_similarity(a[-1], b[-1])
    straight = 0.6 * first + 0.4 * last
    swapped_first, swapped_last = _token_similarity(a[0], b[-1]), _token_similarity(a[-1], b[0])
    swapped = (0.6 * swapped_first + 0.4 * swapped_last) * 0.95 if swapped_first and swapped_last else 0.0
    return max(straight, swapped)


# ── Scoring ───────────────────────────────────────────────────────────────────

def _role_towards(tree, anchor_id, person_id):
    """How ``person_id`` already relates to the anchor: parent, child, partner, sibling or None."""
    if person_id in tree.parents_of(anchor_id):
        return "parent"
    if person_id in tree.children_of(anchor_id):
        return "child"
    if any(person_id in f.partner_ids for f in tree.families_as_partner(anchor_id)):
        return "partner"
    for fam, _ in tree.families_as_child(anchor_id):
        if any(fc.person_id == person_id for fc in tree.children[fam.id]):
            return "sibling"
    return None


def _score(query, details, email=None):
    """Shared signals for a tree person or a member. Returns (score, reasons) or None if ruled out."""
    if query["email"] and email and query["email"] == email.lower():
        return 1.0, ["Same email address"]

    name = name_similarity(query["tokens"], name_tokens(details["name"]))
    if name < 0.55:
        return None
    reasons = ["Same name" if name >= 0.95 else "Similar name"]
    score = name

    gender = query["gender"]
    if gender in ("male", "female") and details["gender"] in ("male", "female") and gender != details["gender"]:
        return None

    born, theirs = query["date_of_birth"], details["birth_date"]
    if born and theirs:
        years = abs(born.year - theirs.year)
        if born == theirs:
            score += 0.2
            reasons.append("Same date of birth")
        elif years == 0:
            score += 0.15
            reasons.append("Same birth year")
        elif years == 1:
            score += 0.08
            reasons.append("Born a year apart")
        elif years > 3:
            return None

    if query["is_deceased"] is not None and bool(details["is_deceased"]) != query["is_deceased"]:
        score -= 0.15
    return score, reasons


def match_people(requester, *, fullname="", anchor_id=None, relation=None, date_of_birth=None, gender=None,
                 email=None, is_deceased=None, include_members=True):
    """
    Likely duplicates of the person about to be added, best first (at most ``LIMIT``).
    Each match: {"kind": "person", "person", "already_related", ...} or {"kind": "member", "user", ...},
    both with "score" and "reasons".
    """
    tokens = name_tokens(fullname)
    email = (email or "").strip().lower() or None
    if not tokens and not email:
        return []

    role, implied_gender = RELATIONS.get(relation, (None, None))
    query = {
        "tokens": tokens,
        "email": email,
        "gender": gender if gender in ("male", "female") else implied_gender,
        "date_of_birth": date_of_birth,
        "is_deceased": is_deceased,
    }

    me = ensure_person(requester)
    tree = load_tree(me)
    anchor_id = anchor_id if anchor_id in tree.people else None
    matches = []

    for pid, person in tree.people.items():
        if pid in (me.id, anchor_id):
            continue
        result = _score(query, person_details(person), email=person.email or (person.user.email if person.user_id else None))
        if not result:
            continue
        score, reasons = result
        already = None
        if anchor_id and role:
            existing = _role_towards(tree, anchor_id, pid)
            if existing == role:
                score += 0.1
                already = relation
                reasons.append(f"Already listed as {person_details(tree.people[anchor_id])['name'].split(' ')[0]}'s {relation}")
            elif existing:
                score -= 0.3  # already their parent/child/partner in another way: unlikely the same
        matches.append({"kind": "person", "person": person, "already_related": already, "score": score, "reasons": reasons})

    if include_members and not is_deceased:
        matches += _member_matches(requester, query, tree)

    matches = [m for m in matches if m["score"] >= THRESHOLD]
    for m in matches:
        m["score"] = round(min(m["score"], 1.0), 2)
    matches.sort(key=lambda m: m["score"], reverse=True)
    return matches[:LIMIT]


def _member_matches(requester, query, tree):
    lookup = Q()
    for token in query["tokens"]:  # any word, so a misspelt first name still finds the right surname
        if len(token) >= 2:
            lookup |= Q(name_folded__contains=token)
    if query["email"]:
        lookup |= Q(email__iexact=query["email"])
    if not lookup:
        return []
    users = (
        User.objects.annotate(name_folded=_folded("fullname"))
        .filter(lookup, is_active=True, is_staff=False, is_invited=False, is_deceased=False)
        .exclude(id=requester.id)
        .select_related("profile", "person")[:50]
    )
    out = []
    for user in users:
        if not is_searchable_member(user):
            continue
        person = getattr(user, "person", None)
        if person and person.id in tree.people:
            continue  # already scored as a tree person
        profile = getattr(user, "profile", None)
        details = {
            "name": user.fullname,
            "gender": getattr(profile, "gender", None),
            "birth_date": getattr(profile, "date_of_birth", None),
            "is_deceased": False,
        }
        result = _score(query, details, email=user.email)
        if not result:
            continue
        score, reasons = result
        in_another_tree = bool(person) and (
            Family.objects.filter(Q(partner1=person) | Q(partner2=person)).exists()
            or FamilyChild.objects.filter(person=person).exists()
        )
        out.append({"kind": "member", "user": user, "in_another_tree": in_another_tree, "score": score, "reasons": reasons})
    return out


# ── Dismissals ────────────────────────────────────────────────────────────────

def dismiss_matches(requester, person, other_ids):
    """Remember "these are different people" so they aren't suggested as duplicates (e.g. for merging)."""
    tree = load_tree(person)
    for other_id in set(other_ids) - {person.id}:
        if other_id not in tree.people:
            continue
        a, b = sorted([person.id, other_id], key=str)
        DismissedMatch.objects.get_or_create(person_a_id=a, person_b_id=b, defaults={"created_by": requester})

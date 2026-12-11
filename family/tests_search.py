"""Member search while adding a relative: names, emails, usernames, unlinked accounts, tree flags."""
from unittest import mock

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import Person
from .services import ensure_person

User = get_user_model()

URL = "/api/family/members/search/"

USERS = [
    ("ali.khan@example.com", "Ali Khan"),
    ("omar.khan@example.com", "Omar Khan"),
    ("sara.khan@gmail.com", "Sara Khan"),
    ("ahmed.raza@example.com", "Ahmed Raza"),
    ("ahmad.raza@example.com", "Ahmad Raza"),
    ("muhammad.ali@example.com", "Muhammad Ali"),
    ("mohammed.ali@example.com", "Mohammed Ali"),
    ("fatima.noor@example.com", "Fatima Noor"),
    ("fatimah.noor@outlook.com", "Fatimah Noor"),
    ("john.smith@example.com", "John Smith"),
    ("john.smithson@example.com", "John Smithson"),
    ("jane.smith@example.com", "Jane Smith"),
    ("maria.garcia@example.com", "María García"),
    ("o.brien@example.com", "Sean O'Brien"),
    ("anne.marie@example.com", "Anne-Marie Dubois"),
    ("zainab@example.com", "Zainab"),
    ("long.name@example.com", "Abdul Rahman Bin Abdullah Al Farsi"),
    ("same1@example.com", "Twin Name"),
    ("same2@example.com", "Twin Name"),
    ("upper@example.com", "UPPER CASE"),
    ("zm@example.com", "Zoë Müller"),
    ("jc@example.com", "José Çelik"),
]


def make_user(email, name, gender="male", **extra):
    user = User.objects.create_user(email=email, password="pw-12345-x", fullname=name, **extra)
    user.profile.gender = gender
    user.profile.save()
    return user


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class MemberSearchTests(APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.me = make_user("me@example.com", "Myself Requester")
        cls.users = {email: make_user(email, name) for email, name in USERS}

    def setUp(self):
        self.client.force_authenticate(self.me)

    def search(self, q):
        res = self.client.get(URL, {"q": q})
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["results"]

    def names(self, q):
        return [r["name"] for r in self.search(q)]

    # ── invited placeholders: exact email only ──────────────────────────────
    def test_invited_account_found_only_by_exact_email(self):
        make_user("shambhu@example.com", "Shambhu Nath", is_invited=True)
        for q in ("shambhu@example.com", "  Shambhu@Example.com "):
            rows = self.search(q)
            self.assertEqual([r["name"] for r in rows], ["Shambhu Nath"], q)
            self.assertEqual(rows[0]["kind"], "member")
        for q in ("Shambhu", "shambhu@exa", "shambhu nath", "shambhu@example"):
            self.assertNotIn("Shambhu Nath", self.names(q), q)

    def test_exact_email_ignores_staff_and_inactive_invited(self):
        make_user("staff@example.com", "Staff Inv", is_invited=True, is_staff=True)
        make_user("off@example.com", "Off Inv", is_invited=True, is_active=False)
        self.assertEqual(self.search("staff@example.com"), [])
        self.assertEqual(self.search("off@example.com"), [])

    # ── by name ────────────────────────────────────────────────────────────
    def test_full_name_any_case(self):
        for q in ("Ali Khan", "ali khan", "ALI KHAN", "  ali khan  "):
            self.assertIn("Ali Khan", self.names(q), q)

    def test_first_name_last_name_and_partials(self):
        self.assertEqual(sorted(self.names("khan")), ["Ali Khan", "Omar Khan", "Sara Khan"])
        self.assertIn("Fatima Noor", self.names("fati"))
        self.assertIn("Fatimah Noor", self.names("fati"))
        self.assertIn("Ahmed Raza", self.names("hmed raz"))

    def test_words_in_any_order_and_extra_spaces(self):
        self.assertEqual(self.names("khan ali"), ["Ali Khan"])
        self.assertEqual(self.names("ali    khan"), ["Ali Khan"])

    def test_exact_name_ranks_before_longer_matches(self):
        self.assertEqual(self.names("john smith")[:2], ["John Smith", "John Smithson"])

    def test_single_name_and_long_name(self):
        self.assertEqual(self.names("zainab"), ["Zainab"])
        self.assertEqual(self.names("rahman farsi"), ["Abdul Rahman Bin Abdullah Al Farsi"])

    def test_punctuation_in_names(self):
        self.assertEqual(self.names("o'brien"), ["Sean O'Brien"])
        self.assertEqual(self.names("anne-marie"), ["Anne-Marie Dubois"])
        self.assertEqual(self.names("anne-marie dubois"), ["Anne-Marie Dubois"])

    def test_duplicate_names_return_both(self):
        self.assertEqual(len(self.search("twin name")), 2)

    def test_uppercase_stored_name(self):
        self.assertEqual(self.names("upper case"), ["UPPER CASE"])

    def test_accented_query_matches_accented_name(self):
        self.assertEqual(self.names("María"), ["María García"])
        self.assertEqual(self.names("garcía"), ["María García"])

    def test_accents_ignored_both_ways(self):
        for q in ("zoe muller", "Zoë Müller", "zoë", "MÜLLER", "jose celik", "josé çelik"):
            self.assertEqual(len(self.search(q)), 1, q)

    # ── by email / username ─────────────────────────────────────────────────
    def test_full_email_any_case(self):
        self.assertEqual(self.names("ali.khan@example.com"), ["Ali Khan"])
        self.assertEqual(self.names("ALI.KHAN@Example.COM"), ["Ali Khan"])

    def test_partial_email(self):
        self.assertEqual(self.names("ali.khan@"), ["Ali Khan"])
        self.assertEqual(self.names("sara.khan@gm"), ["Sara Khan"])
        self.assertEqual(self.names("@outlook"), ["Fatimah Noor"])

    def test_email_exact_ranks_first(self):
        self.assertEqual(self.names("john.smith@example.com")[0], "John Smith")

    def test_username_search(self):
        username = self.users["jane.smith@example.com"].username
        self.assertEqual(self.names(username), ["Jane Smith"])

    # ── what must not be found ─────────────────────────────────────────────
    def test_short_or_blank_queries_return_nothing(self):
        for q in ("", " ", "a", "  x "):
            self.assertEqual(self.search(q), [], repr(q))
        self.assertEqual(self.client.get(URL).data["results"], [])

    def test_no_match(self):
        self.assertEqual(self.search("nobody-here"), [])

    def test_yourself_is_excluded(self):
        self.assertEqual(self.search("requester"), [])
        self.assertNotIn(str(self.me.id), [r["user_id"] for r in self.search("me@example.com")])

    def test_inactive_staff_deceased_and_invited_are_hidden(self):
        make_user("inactive@example.com", "Hidden Inactive", is_active=False)
        make_user("staff@example.com", "Hidden Staff", is_staff=True)
        make_user("dead@example.com", "Hidden Deceased", is_deceased=True)
        make_user("invited@example.com", "Hidden Invited", is_invited=True)
        self.assertEqual(self.search("hidden"), [])

    def test_sql_wildcards_are_literal(self):
        self.assertEqual(self.search("%%"), [])
        self.assertEqual(self.search("__"), [])

    def test_requires_login(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get(URL, {"q": "ali"}).status_code, (401, 403))

    def test_limit(self):
        for i in range(15):
            make_user(f"bulk{i}@example.com", f"Bulk Person {i}")
        self.assertEqual(len(self.search("bulk")), 8)

    # ── accounts that are not linked to the tree ────────────────────────────
    def test_account_without_tree_person_is_found_and_unflagged(self):
        omar = self.users["omar.khan@example.com"]
        self.assertFalse(Person.objects.filter(user=omar).exists())
        row = self.search("omar")[0]
        self.assertEqual(row["user_id"], str(omar.id))
        self.assertFalse(row["in_your_tree"])
        self.assertFalse(row["in_another_tree"])

    def test_account_with_empty_person_is_found(self):
        ensure_person(self.users["sara.khan@gmail.com"])
        row = self.search("sara")[0]
        self.assertFalse(row["in_your_tree"] or row["in_another_tree"])

    def test_found_member_can_be_added_and_is_then_flagged(self):
        omar = self.users["omar.khan@example.com"]
        mine = ensure_person(self.me)
        res = self.client.post(
            "/api/family/people/", {"anchor_id": str(mine.id), "relation": "brother", "user_id": str(omar.id)}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        row = self.search("omar khan")[0]
        self.assertTrue(row["in_your_tree"])
        self.assertFalse(row["in_another_tree"])

    def test_member_in_someone_elses_tree_is_flagged(self):
        omar = self.users["omar.khan@example.com"]
        self.client.force_authenticate(omar)
        self.client.post(
            "/api/family/people/", {"anchor_id": str(ensure_person(omar).id), "relation": "son", "fullname": "Zain"}, format="json"
        )
        self.client.force_authenticate(self.me)
        row = self.search("omar")[0]
        self.assertTrue(row["in_another_tree"])
        self.assertFalse(row["in_your_tree"])

    def test_person_added_without_account_then_linked_via_search(self):
        mine = ensure_person(self.me)
        res = self.client.post(
            "/api/family/people/", {"anchor_id": str(mine.id), "relation": "brother", "fullname": "Omar", "confirm_new": True},
            format="json",
        )
        pid = res.data["person_id"]
        omar = self.users["omar.khan@example.com"]
        found = self.search("omar khan")[0]
        self.assertFalse(found["in_your_tree"])  # the unlinked "Omar" is not the account
        res = self.client.post(f"/api/family/people/{pid}/link-account/", {"user_id": found["user_id"]}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(Person.objects.get(id=pid).user_id, omar.id)
        self.assertTrue(self.search("omar khan")[0]["in_your_tree"])

    def test_invited_by_email_account_appears_after_signup(self):
        make_user("later@example.com", "Later Joiner", is_invited=True)
        self.assertEqual(self.search("later joiner"), [])
        User.objects.filter(email="later@example.com").update(is_invited=False)
        self.assertEqual(self.names("later joiner"), ["Later Joiner"])


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class TreePeopleSearchTests(APITestCase):
    """People added to the tree without an account are searchable too."""

    @classmethod
    def setUpTestData(cls):
        cls.me = make_user("me@example.com", "Myself Requester")
        cls.stranger = make_user("stranger@example.com", "Stranger Danger")

    def setUp(self):
        self.client.force_authenticate(self.me)
        self.mine = ensure_person(self.me)

    def add(self, relation, name, **extra):
        res = self.client.post(
            "/api/family/people/",
            {"anchor_id": str(self.mine.id), "relation": relation, "fullname": name, "confirm_new": True, **extra},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["person_id"]

    def search(self, q):
        return self.client.get(URL, {"q": q}).data["results"]

    def test_unlinked_person_is_found_by_name(self):
        pid = self.add("brother", "Bilal Ahmed")
        for q in ("bilal", "ahmed bilal", "BILAL AHMED", "bil"):
            rows = self.search(q)
            self.assertEqual([r["person_id"] for r in rows], [pid], q)
        row = self.search("bilal")[0]
        self.assertEqual(row["kind"], "person")
        self.assertFalse(row["has_account"])
        self.assertIsNone(row["user_id"])
        self.assertTrue(row["in_your_tree"])

    def test_unlinked_person_found_by_invite_email_and_accents(self):
        pid = self.add("sister", "Zoë Müller", email="zoe.family@example.com")
        self.assertEqual([r["person_id"] for r in self.search("zoe muller")], [pid])
        self.assertEqual([r["person_id"] for r in self.search("zoe.family@")], [pid])

    def test_deceased_unlinked_person_is_found(self):
        pid = self.add("father", "Late Grandfather", is_deceased=True)
        row = self.search("late grand")[0]
        self.assertEqual(row["person_id"], pid)
        self.assertTrue(row["is_deceased"])

    def test_member_and_unlinked_person_listed_together(self):
        pid = self.add("brother", "Stranger Cousin")
        rows = self.search("stranger")
        self.assertEqual({(r["kind"], r["name"]) for r in rows}, {("member", "Stranger Danger"), ("person", "Stranger Cousin")})
        self.assertEqual({r["person_id"] for r in rows if r["kind"] == "person"}, {pid})

    def test_other_peoples_unlinked_relatives_are_not_found(self):
        self.client.force_authenticate(self.stranger)
        other = ensure_person(self.stranger)
        self.client.post(
            "/api/family/people/",
            {"anchor_id": str(other.id), "relation": "brother", "fullname": "Secret Relative", "confirm_new": True},
            format="json",
        )
        self.client.force_authenticate(self.me)
        self.assertEqual(self.search("secret"), [])

    def test_linked_person_appears_once_as_member(self):
        pid = self.add("brother", "Omar")
        res = self.client.post(f"/api/family/people/{pid}/link-account/", {"user_id": str(self.stranger.id)}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        rows = self.search("stranger")
        self.assertEqual([(r["kind"], r["person_id"]) for r in rows], [("member", pid)])
        self.assertEqual(self.search("omar"), [])  # the placeholder name is gone once linked

    def test_yourself_and_short_queries(self):
        self.assertEqual(self.search("requester"), [])
        self.add("brother", "Bilal Ahmed")
        self.assertEqual(self.search("b"), [])

    def test_member_rows_carry_person_id_when_they_have_one(self):
        row = self.search("stranger")[0]
        self.assertIsNone(row["person_id"])
        ensure_person(self.stranger)
        self.assertIsNotNone(self.search("stranger")[0]["person_id"])


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class DuplicateMatchTests(APITestCase):
    """The add-a-relative form also looks for existing members by name/email before creating a person."""

    @classmethod
    def setUpTestData(cls):
        cls.me = make_user("me@example.com", "Myself Requester")
        cls.omar = make_user("omar.khan@example.com", "Omar Khan")
        cls.sara = make_user("sara.khan@gmail.com", "Sara Khan", gender="female")

    def setUp(self):
        self.client.force_authenticate(self.me)

    def match(self, **body):
        body.setdefault("anchor_id", str(ensure_person(self.me).id))
        res = self.client.post("/api/family/people/match/", body, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["results"]

    def test_same_name_finds_unlinked_member(self):
        rows = self.match(fullname="Omar Khan", relation="brother")
        self.assertEqual([r["kind"] for r in rows], ["member"])

    def test_misspelt_first_name_still_found(self):
        self.assertTrue(self.match(fullname="Umar Khan", relation="brother"))

    def test_email_finds_member_whatever_the_name(self):
        rows = self.match(fullname="Someone Else", email="OMAR.KHAN@example.com", relation="brother")
        self.assertEqual(rows[0]["kind"], "member")

    def test_unaccented_name_finds_accented_member(self):
        make_user("jc@example.com", "José Çelik")
        self.assertEqual([r["kind"] for r in self.match(fullname="Jose Celik", relation="brother")], ["member"])

    def test_unrelated_name_finds_nothing(self):
        self.assertEqual(self.match(fullname="Totally Different", relation="brother"), [])

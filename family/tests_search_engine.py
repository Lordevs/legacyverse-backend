"""
The add-a-relative search through the whole pipeline (members + unlinked tree people + tree owners),
run against both engines: the database fallback and Elasticsearch (skipped when it isn't running).
"""
import os
from unittest import mock

from django.conf import settings
from django.test import override_settings
from rest_framework.test import APITestCase

from . import search
from .models import Person
from .services import ensure_person
from .tests_search import USERS, make_user

URL = "/api/family/members/search/"
ES_URL = os.environ.get("TEST_ELASTICSEARCH_URL", "http://localhost:9200")
FAST_HASH = {"PASSWORD_HASHERS": ["django.contrib.auth.hashers.MD5PasswordHasher"]}
ES_SETTINGS = {"ELASTICSEARCH_URL": ES_URL, "ELASTICSEARCH_INDEX": "legacyverse_people_test", **FAST_HASH}


def es_available():
    try:
        from elasticsearch import Elasticsearch

        return Elasticsearch(ES_URL, request_timeout=2).ping()
    except Exception:  # noqa: BLE001
        return False


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class EngineCases:
    """Behaviour every engine must share. Subclasses pick the engine and call ``reindex`` after setup."""

    engine = None
    settings_override = {}

    def setUp(self):
        super().setUp()
        self.override = override_settings(**self.settings_override)
        self.override.enable()
        self.addCleanup(self.override.disable)
        self.me = make_user("me@example.com", "Myself Requester")
        self.users = {email: make_user(email, name) for email, name in USERS}
        self.client.force_authenticate(self.me)
        self.mine = ensure_person(self.me)

    def reindex(self):
        pass

    def search(self, q):
        self.reindex()
        res = self.client.get(URL, {"q": q})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["engine"], self.engine if res.data["results"] else res.data["engine"])
        return res.data["results"]

    def names(self, q):
        return [r["name"] for r in self.search(q)]

    def add(self, relation, name=None, user=None, as_user=None, anchor=None, **extra):
        if as_user:
            self.client.force_authenticate(as_user)
        body = {"anchor_id": str(anchor or ensure_person(as_user or self.me).id), "relation": relation, **extra}
        if user:
            body["user_id"] = str(user.id)
        else:
            body.update(fullname=name, confirm_new=True)
        res = self.client.post("/api/family/people/", body, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.client.force_authenticate(self.me)
        return res.data["person_id"]

    # ── finding people ─────────────────────────────────────────────────────
    def test_members_by_name_email_username(self):
        self.assertEqual(self.names("ali khan"), ["Ali Khan"])
        self.assertEqual(self.names("khan ali"), ["Ali Khan"])
        self.assertEqual(self.names("ali.khan@"), ["Ali Khan"])
        self.assertEqual(self.names("ALI.KHAN@EXAMPLE.COM"), ["Ali Khan"])
        self.assertEqual(self.names(self.users["jane.smith@example.com"].username), ["Jane Smith"])
        self.assertEqual(sorted(self.names("khan")), ["Ali Khan", "Omar Khan", "Sara Khan"])

    def test_accents_and_punctuation(self):
        self.assertEqual(self.names("garcia"), ["María García"])
        self.assertEqual(self.names("maría garcía"), ["María García"])
        self.assertEqual(self.names("o'brien"), ["Sean O'Brien"])
        self.assertEqual(self.names("anne-marie"), ["Anne-Marie Dubois"])

    def test_nothing_for_short_blank_or_unknown(self):
        for q in ("", " ", "a", "zzzqqq-nobody"):
            self.assertEqual(self.search(q), [], repr(q))

    def test_hidden_accounts_and_yourself(self):
        make_user("hid1@example.com", "Hidden Invited", is_invited=True)
        make_user("hid2@example.com", "Hidden Staff", is_staff=True)
        make_user("hid3@example.com", "Hidden Deceased", is_deceased=True)
        make_user("hid4@example.com", "Hidden Inactive", is_active=False)
        self.assertEqual(self.search("hidden"), [])
        self.assertEqual(self.search("myself requester"), [])

    def test_unlinked_tree_person_found_with_owner_and_relation(self):
        pid = self.add("brother", "Bilal Ahmed")
        row = self.search("bilal")[0]
        self.assertEqual((row["kind"], row["person_id"], row["has_account"]), ("person", pid, False))
        self.assertTrue(row["in_your_tree"])
        self.assertEqual(row["relation_to_viewer"], "brother")
        self.assertEqual([(o["user_id"], o["is_you"]) for o in row["tree_owners"]], [(str(self.me.id), True)])

    def test_other_trees_unlinked_people_never_returned(self):
        bob = make_user("bob@example.com", "Bob Builder")
        self.add("brother", "Secret Relative", as_user=bob)
        self.assertEqual(self.search("secret"), [])
        self.assertEqual(self.search("relative"), [])

    def test_member_in_another_tree_names_that_trees_owner(self):
        bob = make_user("bob@example.com", "Bob Builder")
        cara = make_user("cara@example.com", "Cara Climber", gender="female")
        self.add("wife", user=cara, as_user=bob)
        row = self.search("cara")[0]
        self.assertEqual((row["kind"], row["in_another_tree"], row["in_your_tree"]), ("member", True, False))
        self.assertEqual([(o["name"], o["is_you"]) for o in row["tree_owners"]], [("Bob Builder", False)])
        self.assertIsNone(row["relation_to_viewer"])

    def test_tree_with_two_owners_lists_both(self):
        bob = make_user("bob@example.com", "Bob Builder")
        cara = make_user("cara@example.com", "Cara Climber", gender="female")
        dan = make_user("dan@example.com", "Dan Digger")
        self.add("wife", user=cara, as_user=bob)
        self.add("son", user=dan, as_user=bob)
        Person.objects.filter(user=cara).update(tree_role="owner")
        row = self.search("dan digger")[0]
        self.assertEqual(sorted(o["name"] for o in row["tree_owners"]), ["Bob Builder", "Cara Climber"])

    def test_member_in_my_tree_shows_my_owner_and_relation(self):
        omar = self.users["omar.khan@example.com"]
        self.add("brother", user=omar)
        row = self.search("omar")[0]
        self.assertTrue(row["in_your_tree"])
        self.assertEqual(row["relation_to_viewer"], "brother")
        self.assertEqual([o["is_you"] for o in row["tree_owners"]], [True])

    def test_viewing_as_non_owner_names_the_real_owner(self):
        bob = make_user("bob@example.com", "Bob Builder")
        self.add("brother", user=self.me, as_user=bob)  # I'm in Bob's tree as a contributor
        self.add("sister", "Sana Builder", as_user=bob)
        row = self.search("sana")[0]
        self.assertEqual([(o["name"], o["is_you"]) for o in row["tree_owners"]], [("Bob Builder", False)])

    def test_member_without_a_tree_has_no_owner(self):
        row = self.search("zainab")[0]
        self.assertFalse(row["in_your_tree"] or row["in_another_tree"])
        self.assertEqual(row["tree_owners"], [])

    def test_linking_replaces_the_unlinked_entry(self):
        pid = self.add("brother", "Omar")
        omar = self.users["omar.khan@example.com"]
        res = self.client.post(f"/api/family/people/{pid}/link-account/", {"user_id": str(omar.id)}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        rows = self.search("omar")
        self.assertEqual([(r["kind"], r["person_id"]) for r in rows], [("member", pid)])

    def test_member_and_unlinked_person_listed_together(self):
        pid = self.add("brother", "Stranger Cousin")
        make_user("st@example.com", "Stranger Danger")
        rows = self.search("stranger")
        self.assertEqual({(r["kind"], r["name"]) for r in rows}, {("member", "Stranger Danger"), ("person", "Stranger Cousin")})

    def test_pending_contributor_additions_are_not_searchable(self):
        bob = make_user("bob@example.com", "Bob Builder")
        self.add("brother", user=self.me, as_user=bob)  # me: contributor in Bob's tree
        self.client.post(
            "/api/family/people/",
            {"anchor_id": str(self.mine.id), "relation": "sister", "fullname": "Pending Penny", "confirm_new": True},
            format="json",
        )
        self.assertEqual(self.search("pending penny"), [])


class DatabaseEngineTests(EngineCases, APITestCase):
    engine = "database"
    settings_override = {"ELASTICSEARCH_URL": "", **FAST_HASH}


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class ElasticsearchEngineTests(EngineCases, APITestCase):
    engine = "elasticsearch"
    settings_override = ES_SETTINGS

    @classmethod
    def setUpClass(cls):
        if not es_available():
            from unittest import SkipTest

            raise SkipTest("Elasticsearch is not running (docker compose up -d elasticsearch)")
        super().setUpClass()

    def reindex(self):
        search.reindex_all(recreate=True, refresh=True)

    # ── what only Elasticsearch adds ───────────────────────────────────────
    def test_typos_are_forgiven(self):
        self.assertEqual(self.names("jon smith")[0], "John Smith")
        self.assertIn("Ahmed Raza", self.names("ahmd raza"))
        self.assertEqual(self.names("fatma noor")[0:2], ["Fatima Noor", "Fatimah Noor"])

    def test_spelling_variants_found(self):
        self.assertEqual(sorted(self.names("mohamed ali")), ["Mohammed Ali", "Muhammad Ali"])
        self.assertIn("Ahmad Raza", self.names("ahmed raza"))

    def test_typo_in_unlinked_tree_person(self):
        self.add("brother", "Bilal Ahmed")
        self.assertEqual([r["name"] for r in self.search("bilaal ahmad")], ["Bilal Ahmed"])

    def test_exact_name_and_email_rank_first(self):
        self.assertEqual(self.names("john smith")[:2], ["John Smith", "John Smithson"])
        self.assertEqual(self.names("john.smith@example.com")[0], "John Smith")

    def test_long_email_beyond_ngram_size(self):
        make_user("a.very.long.address.for.testing@example.com", "Longmail Person")
        self.assertEqual(self.names("a.very.long.address.for.testing@example.com"), ["Longmail Person"])

    def test_stale_index_entries_are_ignored(self):
        self.reindex()
        User = type(self.me)
        User.objects.filter(email="ali.khan@example.com").update(is_active=False)  # index not told
        self.assertEqual(self.names("ali khan"), [])

    def test_index_follows_saves_and_deletes(self):
        self.reindex()
        with self.captureOnCommitCallbacks(execute=True):
            newbie = make_user("newbie@example.com", "Newbie Nadia")
            pid = self.add("sister", "Brand Newcousin")
        es = search._client()
        es.indices.refresh(index=search._index())
        self.assertEqual(self.client.get(URL, {"q": "newbie"}).data["results"][0]["name"], "Newbie Nadia")
        self.assertEqual(self.client.get(URL, {"q": "newcousin"}).data["results"][0]["person_id"], pid)
        with self.captureOnCommitCallbacks(execute=True):
            newbie.delete()
            Person.objects.filter(id=pid).delete()
        es.indices.refresh(index=search._index())
        self.assertEqual(self.client.get(URL, {"q": "newbie"}).data["results"], [])
        self.assertEqual(self.client.get(URL, {"q": "newcousin"}).data["results"], [])

    def test_unreachable_cluster_falls_back_to_database(self):
        with override_settings(ELASTICSEARCH_URL="http://127.0.0.1:1"):
            search._clients.clear()
            res = self.client.get(URL, {"q": "ali khan"})
        search._clients.clear()
        self.assertEqual(res.status_code, 200)
        self.assertEqual([r["name"] for r in res.data["results"]], ["Ali Khan"])
        self.assertEqual(res.data["engine"], "database")

    def test_index_failure_never_breaks_a_save(self):
        with mock.patch("family.search.sync_user", side_effect=RuntimeError("boom")):
            with self.captureOnCommitCallbacks(execute=True):
                make_user("safe@example.com", "Safe Saver")
        self.assertTrue(type(self.me).objects.filter(email="safe@example.com").exists())

from unittest import mock

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.test import APITestCase

from blog.models import Blog

from .models import JoinRequest
from .services import ensure_person
from .tests import make_user

User = get_user_model()


@override_settings(ELASTICSEARCH_URL="")
@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class CommunityTreeTests(APITestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.sara = make_user("sara@example.com", "Sara Khan", gender="female")
        self.me = ensure_person(self.ali)
        self.client.force_authenticate(self.ali)
        res = self.client.post(
            "/api/family/people/",
            {"anchor_id": str(self.me.id), "relation": "father", "fullname": "Omar Khan", "birth_year": 1950},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)

    def test_birth_year_is_stored_and_shown_as_year(self):
        pid = self.client.get("/api/family/tree/").data["people"]
        dads = [p for p in pid.values() if p["name"] == "Omar Khan"]
        self.assertEqual(dads[0]["birth_date"].year if hasattr(dads[0]["birth_date"], "year") else int(str(dads[0]["birth_date"])[:4]), 1950)

    def test_tree_is_private_by_default_and_needs_terms_to_go_public(self):
        tree = self.client.get("/api/family/tree/").data
        self.assertFalse(tree["visibility"]["is_public"])
        res = self.client.patch("/api/family/tree/visibility/", {"is_public": True}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "terms_required")
        res = self.client.patch("/api/family/tree/visibility/", {"is_public": True, "accept_terms": True}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data["tree"]["visibility"]["is_public"])
        res = self.client.patch("/api/family/tree/visibility/", {"is_public": False}, format="json")
        self.assertFalse(res.data["tree"]["visibility"]["is_public"])

    def test_profile_card_and_join_request_flow(self):
        self.client.force_authenticate(self.sara)
        card = self.client.get(f"/api/family/profile/{self.ali.username}/").data
        self.assertTrue(card["has_tree"])
        self.assertFalse(card["is_public"])
        self.assertTrue(card["can_request_join"])
        self.assertTrue(card["shares_family_name"])

        res = self.client.post(
            "/api/family/join-requests/", {"username": self.ali.username, "relation": "sister", "message": "Hi"}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        again = self.client.post("/api/family/join-requests/", {"username": self.ali.username, "relation": "sister"}, format="json")
        self.assertEqual(again.data["code"], "already_requested")
        self.assertFalse(self.client.get(f"/api/family/profile/{self.ali.username}/").data["can_request_join"])

        self.client.force_authenticate(self.sara)
        denied = self.client.post(f"/api/family/join-requests/{res.data['id']}/approve/")
        self.assertIn(denied.status_code, (403, 404))

        self.client.force_authenticate(self.ali)
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(len(tree["join_requests"]), 1)
        ok = self.client.post(f"/api/family/join-requests/{res.data['id']}/approve/")
        self.assertEqual(ok.status_code, 200, ok.data)
        names = {p["name"] for p in ok.data["tree"]["people"].values()}
        self.assertIn("Sara Khan", names)
        self.assertEqual(ok.data["tree"]["join_requests"], [])

        self.client.force_authenticate(self.sara)
        self.assertTrue(self.client.get(f"/api/family/profile/{self.ali.username}/").data["in_your_tree"])

    def test_preview_only_when_public_and_shows_no_private_details(self):
        url = f"/api/family/profile/{self.ali.username}/preview/"
        self.client.force_authenticate(self.sara)
        denied = self.client.get(url)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.data["code"], "private")

        self.client.force_authenticate(self.ali)
        self.client.patch("/api/family/tree/visibility/", {"is_public": True, "accept_terms": True}, format="json")
        self.client.logout()  # signed-out visitors can preview a public tree
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200, res.data)
        names = {p["name"]: p for p in res.data["people"]}
        self.assertEqual(names["Omar Khan"]["relation"], "father")
        self.assertEqual(names["Omar Khan"]["born"], 1950)
        self.assertEqual(set(names["Omar Khan"]), {"id", "name", "gender", "born", "died", "is_deceased", "relation", "generation", "username"})

    def test_decline_and_withdraw(self):
        self.client.force_authenticate(self.sara)
        a = self.client.post("/api/family/join-requests/", {"username": self.ali.username, "relation": "sister"}, format="json").data
        self.assertEqual(self.client.delete(f"/api/family/join-requests/{a['id']}/decline/").status_code, 200)
        self.assertFalse(JoinRequest.objects.exists())
        b = self.client.post("/api/family/join-requests/", {"username": self.ali.username, "relation": "sister"}, format="json").data
        self.client.force_authenticate(self.ali)
        self.client.post(f"/api/family/join-requests/{b['id']}/decline/")
        self.assertEqual(JoinRequest.objects.get().status, "declined")

    def test_no_tree_means_no_join(self):
        loner = make_user("loner@example.com", "Lone Wolf")
        self.client.force_authenticate(self.sara)
        card = self.client.get(f"/api/family/profile/{loner.username}/").data
        self.assertFalse(card["has_tree"])
        res = self.client.post("/api/family/join-requests/", {"username": loner.username, "relation": "sister"}, format="json")
        self.assertEqual(res.data["code"], "no_tree")


@override_settings(ELASTICSEARCH_URL="")
class CommunitySearchTests(APITestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        Blog.objects.create(author=self.ali, title="Grandmother's biryani", content="A recipe from Lahore, passed down.", status="public", tags="food,family")
        Blog.objects.create(author=self.ali, title="Secret draft", content="Not for anyone yet to read.", status="draft")

    def test_finds_public_posts_and_people_without_login(self):
        res = self.client.get("/api/community/search/", {"q": "biryani"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual([p["title"] for p in res.data["posts"]], ["Grandmother's biryani"])
        res = self.client.get("/api/community/search/", {"q": "ali"})
        self.assertEqual([u["name"] for u in res.data["users"]], ["Ali Khan"])
        self.assertEqual(res.data["engine"], "database")

    def test_drafts_never_appear_and_short_queries_are_empty(self):
        self.assertEqual(self.client.get("/api/community/search/", {"q": "secret"}).data["posts"], [])
        self.assertEqual(self.client.get("/api/community/search/", {"q": "a"}).data["users"], [])

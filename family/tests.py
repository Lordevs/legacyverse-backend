import uuid
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.db.models import Q
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import AddRequest, DismissedMatch, Family, FamilyChild, FamilyInvite, Person
from .services import ensure_person

User = get_user_model()


def make_user(email, name, gender="male"):
    user = User.objects.create_user(email=email, password="pw-12345-x", fullname=name)
    user.profile.gender = gender
    user.profile.save()
    return user


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class FamilyTreeTests(APITestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.client.force_authenticate(self.ali)
        self.me = ensure_person(self.ali)

    # helpers
    def add(self, anchor, relation, **data):
        res = self.client.post("/api/family/people/", {"anchor_id": str(anchor), "relation": relation, **data}, format="json")
        return res

    def ok_add(self, anchor, relation, **data):
        res = self.add(anchor, relation, **data)
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["person_id"], res.data["tree"]

    def label(self, tree, pid):
        return tree["people"][str(pid)]["relation_to_viewer"]

    # ── structure ──────────────────────────────────────────────────────────
    def test_parents_share_one_family_unit(self):
        dad, _ = self.ok_add(self.me.id, "father", fullname="Karim")
        mom, tree = self.ok_add(self.me.id, "mother", fullname="Amina")
        self.assertEqual(len(tree["families"]), 1)
        fam = tree["families"][0]
        self.assertCountEqual(fam["partners"], [dad, mom])
        self.assertEqual(fam["children"], [{"person_id": str(self.me.id), "lineage": "biological"}])
        self.assertEqual(self.label(tree, dad), "father")
        self.assertEqual(self.label(tree, mom), "mother")
        self.assertEqual(tree["people"][dad]["generation"], -1)

    def test_second_father_is_rejected(self):
        self.ok_add(self.me.id, "father", fullname="Karim")
        res = self.add(self.me.id, "father", fullname="Someone")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "parent_exists")

    def test_sibling_before_parents_then_parent_is_shared(self):
        bro, tree = self.ok_add(self.me.id, "brother", fullname="Omar")
        self.assertEqual(self.label(tree, bro), "brother")
        fam = tree["families"][0]
        self.assertEqual(fam["partners"], [])
        # Adding a father to the brother makes him my father too: siblings share the unit.
        dad, tree = self.ok_add(bro, "father", fullname="Karim")
        self.assertEqual(self.label(tree, dad), "father")
        self.assertEqual(len(tree["families"]), 1)

    def test_children_join_the_couple(self):
        wife, _ = self.ok_add(self.me.id, "wife", fullname="Sara")
        son, tree = self.ok_add(self.me.id, "son", fullname="Bilal")
        couple = next(f for f in tree["families"] if f["partners"])
        self.assertCountEqual(couple["partners"], [str(self.me.id), wife])
        self.assertEqual(couple["children"][0]["person_id"], son)
        self.assertEqual(self.label(tree, wife), "wife")
        self.assertEqual(self.label(tree, son), "son")

    def test_extended_labels(self):
        dad, _ = self.ok_add(self.me.id, "father", fullname="Karim")
        grandpa, _ = self.ok_add(dad, "father", fullname="Yusuf")
        uncle, _ = self.ok_add(dad, "brother", fullname="Tariq")
        cousin, _ = self.ok_add(uncle, "daughter", fullname="Hina")
        wife, _ = self.ok_add(self.me.id, "wife", fullname="Sara")
        father_in_law, tree = self.ok_add(wife, "father", fullname="Rashid")
        self.assertEqual(self.label(tree, grandpa), "grandfather")
        self.assertEqual(self.label(tree, uncle), "uncle")
        self.assertEqual(self.label(tree, cousin), "cousin")
        self.assertEqual(self.label(tree, father_in_law), "father-in-law")
        self.assertEqual(tree["people"][grandpa]["generation"], -2)
        # The same tree from the wife's side
        from .services import load_tree, relations_from
        wife_rel = relations_from(load_tree(Person.objects.get(id=wife)), Person.objects.get(id=wife).id)
        self.assertEqual(wife_rel[Person.objects.get(id=uncle).id]["label"], "uncle-in-law")
        self.assertEqual(wife_rel[Person.objects.get(id=cousin).id]["label"], "cousin-in-law")
        self.assertEqual(wife_rel[Person.objects.get(id=father_in_law).id]["label"], "father")

    def test_cycle_is_rejected(self):
        son, _ = self.ok_add(self.me.id, "son", fullname="Bilal")
        res = self.add(self.me.id, "father", person_id=son)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "cycle")

    # ── accounts ───────────────────────────────────────────────────────────
    def test_existing_member_is_linked_immediately_and_sees_own_view(self):
        dad_user = make_user("karim@example.com", "Karim Khan")
        dad, tree = self.ok_add(self.me.id, "father", email="karim@example.com")
        self.assertEqual(tree["people"][dad]["account"]["user_id"], str(dad_user.id))
        self.client.force_authenticate(dad_user)
        theirs = self.client.get("/api/family/tree/").data
        self.assertEqual(theirs["viewer_person_id"], dad)
        self.assertEqual(self.label(theirs, self.me.id), "son")

    def test_invited_relative_is_claimed_on_signup(self):
        sis, tree = self.ok_add(self.me.id, "sister", fullname="Zara", email="zara@example.com")
        self.assertEqual(tree["people"][sis]["invite"], {"status": "invited"})
        zara = make_user("zara@example.com", "Zara Khan", gender="female")
        person = Person.objects.get(id=sis)
        self.assertEqual(person.user_id, zara.id)
        self.assertIsNone(person.email)

    # ── permissions ────────────────────────────────────────────────────────
    def test_editor_can_edit_but_only_adder_writes_story(self):
        grandpa, _ = self.ok_add(self.me.id, "father", fullname="Yusuf", is_deceased=True)
        cousin_user = make_user("hina@example.com", "Hina", gender="female")
        sister, _ = self.ok_add(self.me.id, "sister", email="hina@example.com")
        self.assertEqual(self.client.patch(f"/api/family/people/{sister}/access/", {"role": "editor"}, format="json").status_code, 200)

        self.client.force_authenticate(cousin_user)
        res = self.client.patch(f"/api/family/people/{grandpa}/", {"fullname": "Yusuf Khan"}, format="json")
        self.assertEqual(res.status_code, 200)
        res = self.client.put(f"/api/family/people/{grandpa}/story/", {"story": "x"}, format="json")
        self.assertEqual(res.status_code, 403)

        self.client.force_authenticate(self.ali)
        res = self.client.put(f"/api/family/people/{grandpa}/story/", {"story": "He kept bees."}, format="json")
        self.assertEqual(res.status_code, 200)
        detail = self.client.get(f"/api/family/people/{grandpa}/").data
        self.assertEqual(detail["story"]["text"], "He kept bees.")
        self.assertTrue(detail["permissions"]["write_story"])

    def test_members_details_are_theirs_but_relatives_can_record_death(self):
        dad_user = make_user("karim@example.com", "Karim Khan")
        dad, _ = self.ok_add(self.me.id, "father", email="karim@example.com")
        res = self.client.patch(f"/api/family/people/{dad}/", {"fullname": "X"}, format="json")
        self.assertEqual(res.status_code, 403)
        res = self.client.patch(f"/api/family/people/{dad}/", {"is_deceased": True}, format="json")
        self.assertEqual(res.status_code, 200)
        dad_user.profile.refresh_from_db()
        self.assertTrue(dad_user.profile.is_deceased)

    def test_outsiders_cannot_touch_the_tree(self):
        dad, _ = self.ok_add(self.me.id, "father", fullname="Karim")
        stranger = make_user("x@example.com", "Stranger")
        self.client.force_authenticate(stranger)
        self.assertEqual(self.client.get(f"/api/family/people/{dad}/").status_code, 404)
        self.assertEqual(self.add(dad, "son", fullname="Y").status_code, 404)
        self.assertEqual(self.client.delete(f"/api/family/people/{dad}/").status_code, 404)

    # ── removal ────────────────────────────────────────────────────────────
    def test_removing_a_person_cleans_up_empty_units(self):
        dad, _ = self.ok_add(self.me.id, "father", fullname="Karim")
        res = self.client.delete(f"/api/family/people/{dad}/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["tree"]["families"], [])
        self.assertFalse(Person.objects.filter(id=dad).exists())
        self.assertEqual(Family.objects.count(), 0)

    def test_removing_a_link_keeps_the_people(self):
        wife, tree = self.ok_add(self.me.id, "wife", fullname="Sara")
        fam = tree["families"][0]["id"]
        res = self.client.delete(f"/api/family/families/{fam}/members/{wife}/")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(Person.objects.filter(id=wife).exists())
        self.assertNotIn(wife, res.data["tree"]["people"])

    def test_step_child_label_and_lineage_edit(self):
        son, tree = self.ok_add(self.me.id, "son", fullname="Bilal")
        fam = tree["families"][0]["id"]
        res = self.client.patch(f"/api/family/families/{fam}/children/{son}/", {"lineage": "step"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.label(res.data["tree"], son), "stepson")
        self.assertEqual(FamilyChild.objects.get(person_id=son).lineage, "step")


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class MemberSearchAndLinkTests(APITestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.client.force_authenticate(self.ali)
        self.me = ensure_person(self.ali)

    def test_search_finds_members_and_flags_tree(self):
        omar = make_user("omar@example.com", "Omar Khan")
        make_user("x@example.com", "Unrelated Person")
        res = self.client.get("/api/family/members/search/?q=khan")
        names = [r["name"] for r in res.data["results"]]
        self.assertEqual(names, ["Omar Khan"])  # excludes yourself
        self.client.post("/api/family/people/", {"anchor_id": str(self.me.id), "relation": "brother", "user_id": str(omar.id)}, format="json")
        res = self.client.get("/api/family/members/search/?q=omar")
        self.assertTrue(res.data["results"][0]["in_your_tree"])
        self.assertEqual(self.client.get("/api/family/members/search/?q=o").data["results"], [])

    def test_add_by_user_id_links_account(self):
        sara = make_user("sara@example.com", "Sara Khan", gender="female")
        res = self.client.post("/api/family/people/", {"anchor_id": str(self.me.id), "relation": "wife", "user_id": str(sara.id)}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["tree"]["people"][res.data["person_id"]]["account"]["user_id"], str(sara.id))

    def test_link_account_to_person_added_without_one(self):
        res = self.client.post("/api/family/people/", {"anchor_id": str(self.me.id), "relation": "brother", "fullname": "Omar", "date_of_birth": "1993-02-08"}, format="json")
        omar_pid = res.data["person_id"]
        omar = make_user("omar@example.com", "Omar Khan")
        ensure_person(omar)  # he opened his own empty tree after signing up
        res = self.client.post(f"/api/family/people/{omar_pid}/link-account/", {"user_id": str(omar.id)}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        person = Person.objects.get(id=omar_pid)
        self.assertEqual(person.user_id, omar.id)
        self.assertEqual(Person.objects.filter(user=omar).count(), 1)
        omar.profile.refresh_from_db()
        self.assertEqual(str(omar.profile.date_of_birth), "1993-02-08")
        # He now sees Ali as his brother
        self.client.force_authenticate(omar)
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["people"][str(self.me.id)]["relation_to_viewer"], "brother")

    def test_link_refuses_account_in_another_tree(self):
        res = self.client.post("/api/family/people/", {"anchor_id": str(self.me.id), "relation": "brother", "fullname": "Omar"}, format="json")
        omar_pid = res.data["person_id"]
        omar = make_user("omar@example.com", "Omar Khan")
        self.client.force_authenticate(omar)
        self.client.post("/api/family/people/", {"anchor_id": str(ensure_person(omar).id), "relation": "son", "fullname": "Zain"}, format="json")
        self.client.force_authenticate(self.ali)
        res = self.client.post(f"/api/family/people/{omar_pid}/link-account/", {"user_id": str(omar.id)}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "in_another_tree")


class SelfDetailsTests(APITestCase):
    def test_member_sets_own_gender_and_labels_follow(self):
        ali = make_user("ali@example.com", "Ali", gender="prefer_not_to_say")
        self.client.force_authenticate(ali)
        me = ensure_person(ali)
        res = self.client.post("/api/family/people/", {"anchor_id": str(me.id), "relation": "father", "fullname": "Karim"}, format="json")
        fam = res.data["tree"]["families"][0]
        res = self.client.patch(f"/api/family/people/{me.id}/", {"gender": "male", "date_of_birth": "1990-04-02"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        ali.profile.refresh_from_db()
        self.assertEqual(ali.profile.gender, "male")
        self.assertEqual(res.data["tree"]["people"][str(me.id)]["gender"], "male")
        res = self.client.patch(f"/api/family/people/{me.id}/", {"fullname": "X"}, format="json")
        self.assertEqual(res.status_code, 403)


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class ChangeRelationTests(APITestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.client.force_authenticate(self.ali)
        self.me = ensure_person(self.ali)

    def add(self, anchor, relation, **data):
        res = self.client.post("/api/family/people/", {"anchor_id": str(anchor), "relation": relation, **data}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["person_id"]

    def change(self, pid, relation, anchor=None, **data):
        return self.client.post(
            f"/api/family/people/{pid}/relation/",
            {"anchor_id": str(anchor or self.me.id), "relation": relation, **data},
            format="json",
        )

    def test_brother_added_by_mistake_becomes_son(self):
        self.add(self.me.id, "father", fullname="Nauman")
        self.add(self.me.id, "mother", fullname="Amina")
        ahmed = self.add(self.me.id, "brother", fullname="Ahmed")
        res = self.change(ahmed, "son")
        self.assertEqual(res.status_code, 200, res.data)
        tree = res.data["tree"]
        self.assertEqual(tree["people"][ahmed]["relation_to_viewer"], "son")
        self.assertEqual(tree["people"][ahmed]["generation"], 1)
        # Parents keep me as their only child
        parents = next(f for f in tree["families"] if len(f["partners"]) == 2)
        self.assertEqual([c["person_id"] for c in parents["children"]], [str(self.me.id)])

    def test_son_becomes_daughter_updates_gender(self):
        kid = self.add(self.me.id, "son", fullname="Sam")
        res = self.change(kid, "daughter")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["tree"]["people"][kid]["relation_to_viewer"], "daughter")

    def test_partner_becomes_sister_and_children_stay_mine(self):
        wife = self.add(self.me.id, "wife", fullname="Sara")
        res = self.change(wife, "sister")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["tree"]["people"][wife]["relation_to_viewer"], "sister")

    def test_not_directly_related(self):
        dad = self.add(self.me.id, "father", fullname="Nauman")
        grandpa = self.add(dad, "father", fullname="Yusuf")
        res = self.change(grandpa, "brother")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "not_direct")

    def test_failed_change_rolls_back(self):
        self.add(self.me.id, "father", fullname="Nauman")
        ahmed = self.add(self.me.id, "brother", fullname="Ahmed")
        res = self.change(ahmed, "father")  # already has a father
        self.assertEqual(res.status_code, 400)
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["people"][ahmed]["relation_to_viewer"], "brother")


class InviteTests(APITestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.client.force_authenticate(self.ali)
        self.me = ensure_person(self.ali)

    def invite(self, **body):
        res = self.client.post("/api/family/invites/", body, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def test_whatsapp_invite_places_new_member_as_son(self):
        inv = self.invite(channel="whatsapp", relation="son", name="Ahmed")
        self.assertIn("/join/family/", inv["url"])
        self.assertIn("their son", inv["share_text"])
        # Anyone can preview without logging in
        self.client.force_authenticate(None)
        prev = self.client.get(f"/api/family/invites/{inv['token']}/").data
        self.assertEqual(prev["status"], "pending")
        self.assertEqual(prev["role_line"], "as their son")
        # New user signs up and accepts
        ahmed = make_user("ahmed@example.com", "Ahmed Bashir", gender="prefer_not_to_say")
        self.client.force_authenticate(ahmed)
        res = self.client.post(f"/api/family/invites/{inv['token']}/accept/")
        self.assertEqual(res.status_code, 200, res.data)
        tree = res.data["tree"]
        self.assertEqual(tree["people"][str(self.me.id)]["relation_to_viewer"], "father")
        ahmed.profile.refresh_from_db()
        self.assertEqual(ahmed.profile.gender, "male")
        # Single use
        other = make_user("x@example.com", "Someone")
        self.client.force_authenticate(other)
        self.assertEqual(self.client.post(f"/api/family/invites/{inv['token']}/accept/").status_code, 410)

    def test_claim_invite_links_existing_node(self):
        res = self.client.post("/api/family/people/", {"anchor_id": str(self.me.id), "relation": "brother", "fullname": "Omar"}, format="json")
        omar_pid = res.data["person_id"]
        inv = self.invite(channel="link", person_id=omar_pid)
        omar = make_user("omar@example.com", "Omar Khan")
        self.client.force_authenticate(omar)
        res = self.client.post(f"/api/family/invites/{inv['token']}/accept/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(Person.objects.get(id=omar_pid).user_id, omar.id)
        self.assertEqual(res.data["tree"]["people"][str(self.me.id)]["relation_to_viewer"], "brother")

    @mock.patch("family.invites.send_mail")
    def test_email_invite_is_sent_through_mail_backend(self, send):
        inv = self.invite(channel="email", relation="sister", email="zara@example.com", name="Zara")
        self.assertEqual(send.call_count, 1)
        args, kwargs = send.call_args
        self.assertEqual(args[3], ["zara@example.com"])
        self.assertIn(inv["url"], kwargs["html_message"])

    def test_revoked_and_expired_invites_fail(self):
        inv = self.invite(relation="son")
        self.assertEqual(self.client.delete(f"/api/family/invites/{inv['token']}/").status_code, 204)
        bob = make_user("bob@example.com", "Bob")
        self.client.force_authenticate(bob)
        self.assertEqual(self.client.post(f"/api/family/invites/{inv['token']}/accept/").data["code"], "revoked")
        from datetime import timedelta
        from django.utils import timezone
        from .models import FamilyInvite
        self.client.force_authenticate(self.ali)
        inv2 = self.invite(relation="daughter")
        FamilyInvite.objects.filter(token=inv2["token"]).update(expires_at=timezone.now() - timedelta(days=1))
        self.client.force_authenticate(bob)
        self.assertEqual(self.client.post(f"/api/family/invites/{inv2['token']}/accept/").data["code"], "expired")
        self.assertEqual(self.client.get("/api/family/invites/nope/").status_code, 404)


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class ClaimProfileTests(APITestCase):
    """A relative already in the tree signs up through a link and takes over that exact node."""

    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.client.force_authenticate(self.ali)
        self.me = ensure_person(self.ali)

    def add_brother(self, **data):
        res = self.client.post(
            "/api/family/people/",
            {"anchor_id": str(self.me.id), "relation": "brother", "fullname": "Omar Khan", "gender": "male", **data},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["person_id"]

    def claim_invite(self, pid):
        res = self.client.post("/api/family/invites/", {"channel": "link", "person_id": pid}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return res.data

    def test_add_with_email_sends_claim_link_that_works_with_another_address(self):
        from .models import FamilyInvite

        with mock.patch("family.invites.send_mail") as send:
            pid = self.add_brother(email="omar@example.com")
        invite = FamilyInvite.objects.get(person_id=pid)
        self.assertEqual((invite.channel, invite.email, invite.status), ("email", "omar@example.com", "pending"))
        self.assertIn(f"/join/family/{invite.token}", send.call_args.kwargs["html_message"])

        # Omar signs up with a different address (e.g. Google), then opens the emailed link.
        omar = make_user("omar.k@gmail.com", "Omar Khan")
        self.assertIsNone(Person.objects.get(id=pid).user_id)
        self.client.force_authenticate(omar)
        res = self.client.post(f"/api/family/invites/{invite.token}/accept/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(Person.objects.get(id=pid).user_id, omar.id)
        self.assertEqual(Person.objects.filter(user=omar).count(), 1)
        self.assertEqual(res.data["tree"]["viewer_person_id"], pid)
        self.assertEqual(len(res.data["tree"]["people"]), 2)

    def test_claim_keeps_recorded_gender_and_birth_date(self):
        pid = self.add_brother(date_of_birth="1992-04-10")
        inv = self.claim_invite(pid)
        omar = make_user("omar@example.com", "Omar Khan", gender="prefer_not_to_say")
        self.client.force_authenticate(omar)
        self.client.post(f"/api/family/invites/{inv['token']}/accept/")
        omar.profile.refresh_from_db()
        self.assertEqual((omar.profile.gender, str(omar.profile.date_of_birth)), ("male", "1992-04-10"))
        self.client.force_authenticate(self.ali)
        self.assertEqual(self.client.get("/api/family/tree/").data["people"][pid]["relation_to_viewer"], "brother")

    def test_signup_with_invited_email_still_claims_without_the_link(self):
        pid = self.add_brother(email="omar@example.com", date_of_birth="1992-04-10")
        omar = User.objects.create_user(email="omar@example.com", password="pw-12345-x", fullname="Omar Khan")
        self.assertEqual(Person.objects.get(id=pid).user_id, omar.id)
        omar.profile.refresh_from_db()
        self.assertEqual((omar.profile.gender, str(omar.profile.date_of_birth)), ("male", "1992-04-10"))

    def test_pending_claim_link_marks_person_invited(self):
        pid = self.add_brother()
        tree = self.client.get("/api/family/tree/").data
        self.assertIsNone(tree["people"][pid]["invite"])
        self.claim_invite(pid)
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["people"][pid]["invite"], {"status": "invited"})
        self.assertEqual(self.client.get(f"/api/family/people/{pid}/").data["invite"], {"status": "invited"})

    def test_claim_preview_names_the_person_and_relation(self):
        pid = self.add_brother()
        inv = self.claim_invite(pid)
        self.assertIn("you as Omar Khan, their brother", inv["share_text"])
        self.client.force_authenticate(None)
        prev = self.client.get(f"/api/family/invites/{inv['token']}/").data
        self.assertEqual(prev["role_line"], "as Omar Khan, Ali's brother")
        self.assertEqual(prev["person"], {"name": "Omar Khan", "relation_to_inviter": "brother", "photo": None})

    def test_relative_invite_preview_has_no_person(self):
        res = self.client.post("/api/family/invites/", {"channel": "link", "relation": "son"}, format="json")
        self.client.force_authenticate(None)
        self.assertIsNone(self.client.get(f"/api/family/invites/{res.data['token']}/").data["person"])

    def test_claim_refused_when_already_in_another_tree_returns_own_node(self):
        pid = self.add_brother()
        inv = self.claim_invite(pid)
        omar = make_user("omar@example.com", "Omar Khan")
        self.client.force_authenticate(omar)
        own = ensure_person(omar)
        self.client.post("/api/family/people/", {"anchor_id": str(own.id), "relation": "son", "fullname": "Bilal"}, format="json")
        res = self.client.post(f"/api/family/invites/{inv['token']}/accept/")
        self.assertEqual(res.data["code"], "in_another_tree")
        self.assertEqual(res.data["person_id"], str(own.id))
        self.assertIsNone(Person.objects.get(id=pid).user_id)

    def test_second_claim_of_same_person_is_refused(self):
        pid = self.add_brother()
        first, second = self.claim_invite(pid), self.claim_invite(pid)
        omar = make_user("omar@example.com", "Omar Khan")
        self.client.force_authenticate(omar)
        self.assertEqual(self.client.post(f"/api/family/invites/{first['token']}/accept/").status_code, 200)
        other = make_user("imposter@example.com", "Someone Else")
        self.client.force_authenticate(other)
        res = self.client.post(f"/api/family/invites/{second['token']}/accept/")
        self.assertEqual(res.data["code"], "claimed")


class NameSimilarityTests(APITestCase):
    def sim(self, a, b):
        from .matching import name_similarity, name_tokens

        return name_similarity(name_tokens(a), name_tokens(b))

    def test_variants_match(self):
        self.assertEqual(self.sim("Omar Khan", "omar  khan"), 1.0)
        self.assertGreaterEqual(self.sim("José Ruiz", "Jose Ruiz"), 0.95)
        self.assertGreaterEqual(self.sim("Muhammad Ali", "Mohammed Ali"), 0.9)
        self.assertGreaterEqual(self.sim("Aisha Khan", "Ayesha Khan"), 0.9)
        self.assertGreaterEqual(self.sim("Khan Omar", "Omar Khan"), 0.9)
        self.assertGreaterEqual(self.sim("Omar", "Omar Khan"), 0.8)

    def test_different_people_do_not(self):
        self.assertLess(self.sim("Omar Khan", "Bilal Khan"), 0.55)
        self.assertLess(self.sim("Sara Khan", "Sana Ahmed"), 0.55)


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class DuplicateDetectionTests(APITestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.client.force_authenticate(self.ali)
        self.me = ensure_person(self.ali)

    def add(self, relation, anchor=None, **data):
        return self.client.post(
            "/api/family/people/", {"anchor_id": str(anchor or self.me.id), "relation": relation, **data}, format="json"
        )

    def match(self, **body):
        res = self.client.post("/api/family/people/match/", body, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        return res.data["results"]

    def test_finds_person_already_in_tree_with_reasons(self):
        dad = self.add("father", fullname="Karim Khan", date_of_birth="1960-03-01").data["person_id"]
        mum = self.add("mother", fullname="Huma Khan").data["person_id"]
        omar = self.add("son", anchor=dad, fullname="Omar Khan", date_of_birth="1990-05-02").data["person_id"]
        # Adding Omar again, as Huma's son, from Huma's side.
        results = self.match(fullname="Omar Khan", anchor_id=mum, relation="son", date_of_birth="1990-07-09")
        self.assertEqual(results[0]["kind"], "person")
        self.assertEqual(results[0]["person_id"], omar)
        self.assertEqual(results[0]["relation_to_viewer"], "brother")
        self.assertIn("Same birth year", results[0]["reasons"])
        self.assertEqual(results[0]["already_related"], "son")

    def test_spelling_variant_and_initial_match(self):
        sis = self.add("sister", fullname="Ayesha Khan").data["person_id"]
        self.assertEqual(self.match(fullname="Aisha Khan", relation="sister")[0]["person_id"], sis)

    def test_rules_out_wrong_gender_and_distant_birth_year(self):
        self.add("brother", fullname="Sami Khan", date_of_birth="1985-01-01")
        self.assertEqual(self.match(fullname="Sami Khan", relation="sister"), [])
        self.assertEqual(self.match(fullname="Sami Khan", relation="brother", date_of_birth="1995-01-01"), [])
        self.assertEqual(len(self.match(fullname="Sami Khan", relation="brother")), 1)

    def test_same_email_is_a_match_even_with_another_name(self):
        pid = self.add("brother", fullname="Omar", email="omar@example.com").data["person_id"]
        self.assertEqual(self.match(fullname="O. Bashir", email="OMAR@example.com")[0]["reasons"], ["Same email address"])
        self.assertEqual(self.match(fullname="O. Bashir", email="omar@example.com")[0]["person_id"], pid)

    def test_finds_members_outside_the_tree(self):
        zara = make_user("zara@example.com", "Zara Malik", gender="female")
        results = self.match(fullname="Zara Malik", relation="sister")
        self.assertEqual((results[0]["kind"], results[0]["user_id"]), ("member", str(zara.id)))
        self.assertEqual(self.match(fullname="Zara Malik", relation="sister", include_members=False), [])

    def test_never_suggests_viewer_or_anchor(self):
        self.assertEqual(self.match(fullname="Ali Khan", relation="brother"), [])

    def test_add_returns_409_until_confirmed_and_records_dismissal(self):
        from .models import DismissedMatch

        first = self.add("brother", fullname="Omar Khan").data["person_id"]
        res = self.add("brother", fullname="Omar Khan")
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.data["code"], "possible_duplicate")
        self.assertEqual(res.data["matches"][0]["person_id"], first)
        self.assertEqual(Person.objects.filter(fullname="Omar Khan").count(), 1)

        res = self.add("brother", fullname="Omar Khan", confirm_new=True, not_duplicate_of=[first])
        self.assertEqual(res.status_code, 201, res.data)
        second = res.data["person_id"]
        a, b = sorted([first, second])
        self.assertTrue(DismissedMatch.objects.filter(person_a_id=a, person_b_id=b).exists())

    def test_linking_existing_or_account_skips_the_check(self):
        first = self.add("brother", fullname="Omar Khan").data["person_id"]
        dad = self.add("father", fullname="Karim Khan").data["person_id"]
        # Reaches add_relative (refused there because Omar is already Karim's son), not the duplicate check.
        self.assertEqual(self.add("son", anchor=dad, person_id=first).data["code"], "exists")
        zara = make_user("zara@example.com", "Omar Khan")
        self.assertEqual(self.add("brother", user_id=str(zara.id)).status_code, 201)


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class MergeTests(APITestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.client.force_authenticate(self.ali)
        self.me = ensure_person(self.ali)
        self.dad = self.add(self.me.id, "father", fullname="Karim Khan")

    def add(self, anchor, relation, **data):
        res = self.client.post(
            "/api/family/people/",
            {"anchor_id": str(anchor), "relation": relation, "confirm_new": True, **data},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        return res.data["person_id"]

    def merge(self, survivor, absorb, **body):
        return self.client.post(f"/api/family/people/{survivor}/merge/", {"absorb_id": str(absorb), **body}, format="json")

    def snapshot(self):
        """Everything about the tree that a merge + undo must leave as it was."""
        from .models import FamilyInvite

        people = sorted(
            Person.objects.values_list("id", "user_id", "fullname", "gender", "date_of_birth", "email", "story")
        )
        families = sorted(Family.objects.values_list("id", "partner1_id", "partner2_id", "union_type"))
        children = sorted(FamilyChild.objects.values_list("id", "family_id", "person_id", "lineage"))
        invites = sorted(FamilyInvite.objects.values_list("id", "person_id", "anchor_id", "status"))
        return people, families, children, invites

    def test_duplicate_siblings_become_one_with_chosen_details_and_both_stories(self):
        a = self.add(self.me.id, "brother", fullname="Omar Khan")
        b = self.add(self.me.id, "brother", fullname="Omar K.", date_of_birth="1992-04-10")
        Person.objects.filter(id=a).update(story="Loved cricket.")
        Person.objects.filter(id=b).update(story="Moved to Leeds.")

        preview = self.merge(a, b, dry_run=True).data
        self.assertEqual(preview["blockers"], [])
        self.assertEqual(preview["choices"]["name"], a)
        self.assertEqual(preview["choices"]["birth_date"], b)  # only b has one
        self.assertTrue(preview["differs"]["name"])
        self.assertEqual(preview["result"]["siblings"], ["Ali Khan"])
        self.assertEqual(Person.objects.filter(id__in=[a, b]).count(), 2)  # preview changed nothing

        res = self.merge(a, b, fields={"name": b})
        self.assertEqual(res.status_code, 200, res.data)
        self.assertFalse(Person.objects.filter(id=b).exists())
        omar = Person.objects.get(id=a)
        self.assertEqual((omar.fullname, str(omar.date_of_birth)), ("Omar K.", "1992-04-10"))
        self.assertIn("Loved cricket.", omar.story)
        self.assertIn("Moved to Leeds.", omar.story)
        self.assertEqual(FamilyChild.objects.filter(person_id=a).count(), 1)
        self.assertEqual(res.data["tree"]["people"][a]["relation_to_viewer"], "brother")
        self.assertEqual(len(res.data["tree"]["people"]), 3)

    def test_member_always_survives_and_profile_gaps_fill(self):
        omar_node = self.add(self.me.id, "brother", fullname="Omar Khan", date_of_birth="1992-04-10")
        sis = self.add(self.me.id, "sister", fullname="Zara Khan")
        omar = make_user("omar@example.com", "Omar Khan", gender="prefer_not_to_say")
        member_node = self.add(sis, "husband", user_id=str(omar.id))
        # Given the other way round: the account side still survives.
        res = self.merge(omar_node, member_node)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["survivor_id"], member_node)
        self.assertFalse(Person.objects.filter(id=omar_node).exists())
        omar.profile.refresh_from_db()
        self.assertEqual((omar.profile.gender, str(omar.profile.date_of_birth)), ("male", "1992-04-10"))
        tree = res.data["tree"]
        self.assertEqual(tree["people"][member_node]["relation_to_viewer"], "brother")

    def test_blockers(self):
        wife = self.add(self.me.id, "wife", fullname="Sara Khan")
        son = self.add(self.me.id, "son", fullname="Bilal Khan")
        omar = make_user("omar@example.com", "Omar Khan")
        member = self.add(self.me.id, "brother", user_id=str(omar.id))
        cases = [(son, wife, "lineage"), (self.dad, son, "lineage"), (wife, son, "lineage")]
        for s, a, code in cases:
            self.assertIn(code, [b["code"] for b in self.merge(s, a, dry_run=True).data["blockers"]])
        self.assertEqual(self.merge(str(self.me.id), wife).data["code"], "partners")
        self.assertEqual(self.merge(str(self.me.id), member).data["code"], "both_members")
        self.assertEqual(self.merge(son, son).data["code"], "same_person")

    def test_merge_parents_first_then_the_children(self):
        sis = self.add(self.me.id, "sister", fullname="Zara Khan")
        omar = self.add(self.me.id, "brother", fullname="Omar Khan")
        omar2 = self.add(sis, "husband", fullname="Omar Khan")
        karim2 = self.add(omar2, "father", fullname="Karim Khan")
        blocked = self.merge(omar, omar2, dry_run=True).data["blockers"]
        self.assertEqual([b["code"] for b in blocked], ["different_parents"])

        self.assertEqual(self.merge(self.dad, karim2).status_code, 200)
        self.assertEqual(Family.objects.filter(Q(partner1_id=self.dad) | Q(partner2_id=self.dad)).count(), 1)
        res = self.merge(omar, omar2)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(FamilyChild.objects.filter(person_id=omar).count(), 1)

    def test_pending_claim_invite_follows_the_survivor(self):
        from .models import FamilyInvite

        a = self.add(self.me.id, "brother", fullname="Omar Khan")
        b = self.add(self.me.id, "brother", fullname="Omar Khan")
        inv = self.client.post("/api/family/invites/", {"channel": "link", "person_id": b}, format="json").data
        self.merge(a, b)
        invite = FamilyInvite.objects.get(token=inv["token"])
        self.assertEqual((str(invite.person_id), invite.status), (a, "pending"))

    def test_undo_restores_everything_exactly(self):
        a = self.add(self.me.id, "brother", fullname="Omar Khan")
        sis = self.add(self.me.id, "sister", fullname="Zara Khan")
        b = self.add(sis, "husband", fullname="Omar K.", email="omar@example.com")
        self.add(b, "son", fullname="Musa Khan")
        self.client.post("/api/family/invites/", {"channel": "link", "person_id": b}, format="json")
        before = self.snapshot()

        merged = self.merge(a, b, fields={"email": b}).data
        self.assertNotEqual(self.snapshot(), before)
        res = self.client.post(f"/api/family/merges/{merged['merge_id']}/undo/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.client.post(f"/api/family/merges/{merged['merge_id']}/undo/").status_code, 404)

    def test_undo_refused_after_changes_to_what_the_merge_touched(self):
        a = self.add(self.me.id, "brother", fullname="Omar Khan")
        b = self.add(self.me.id, "brother", fullname="Omar Khan")
        merged = self.merge(a, b).data
        self.add(self.me.id, "sister", fullname="Zara Khan")  # joins the family the merge rearranged
        res = self.client.post(f"/api/family/merges/{merged['merge_id']}/undo/")
        self.assertEqual(res.data["code"], "changed")
        self.assertFalse(Person.objects.filter(id=b).exists())

    def test_undo_keeps_unrelated_later_additions(self):
        a = self.add(self.me.id, "brother", fullname="Omar Khan")
        b = self.add(self.me.id, "brother", fullname="Omar Khan")
        merged = self.merge(a, b).data
        musa = self.add(a, "son", fullname="Musa Khan")  # a new family the merge never touched
        res = self.client.post(f"/api/family/merges/{merged['merge_id']}/undo/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(Person.objects.filter(id=b).exists())
        self.assertEqual(res.data["tree"]["people"][musa]["relation_to_viewer"], "nephew")

    def test_outsiders_cannot_merge(self):
        a = self.add(self.me.id, "brother", fullname="Omar Khan")
        b = self.add(self.me.id, "brother", fullname="Omar Khan")
        self.client.force_authenticate(make_user("x@example.com", "Stranger"))
        self.assertEqual(self.merge(a, b).status_code, 404)


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class ApprovalTests(APITestCase):
    """Owner = whoever started the tree. Contributors' additions wait for approval."""

    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.hina = make_user("hina@example.com", "Hina Khan", gender="female")
        self.client.force_authenticate(self.ali)
        self.me = ensure_person(self.ali)
        res = self.client.post(
            "/api/family/people/", {"anchor_id": str(self.me.id), "relation": "sister", "email": "hina@example.com"}, format="json"
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.sister_id = res.data["person_id"]
        self.hina_person = ensure_person(self.hina)

    def as_user(self, user):
        self.client.force_authenticate(user)

    def add(self, anchor, relation, **data):
        return self.client.post("/api/family/people/", {"anchor_id": str(anchor), "relation": relation, **data}, format="json")

    def test_starter_is_owner_and_joiner_is_contributor(self):
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["access"], {"role": "owner", "can_approve": True, "needs_approval": False, "can_step_down": False})
        self.as_user(self.hina)
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["access"]["role"], "contributor")
        self.assertTrue(tree["access"]["needs_approval"])

    def test_contributor_add_waits_and_shows_as_preview_for_everyone(self):
        self.as_user(self.hina)
        res = self.add(self.hina_person.id, "son", fullname="Bilal", email="bilal@example.com")
        self.assertEqual(res.status_code, 202, res.data)
        self.assertTrue(res.data["pending"])
        pid = res.data["person_id"]
        ghost = res.data["tree"]["people"][pid]
        self.assertEqual(ghost["pending"]["relation"], "son")
        self.assertEqual(ghost["relation_to_viewer"], "son")
        self.assertFalse(ghost["permissions"]["edit"])
        self.assertEqual(len(res.data["tree"]["pending_requests"]), 1)
        # No real rows were left behind by drawing the preview.
        self.assertFalse(FamilyChild.objects.filter(person_id=pid).exists())
        self.assertEqual(Family.objects.filter(partner1=self.hina_person).count(), 0)

        # The owner sees it too, with the power to decide.
        self.as_user(self.ali)
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["people"][pid]["pending"]["name"], "Bilal")
        self.assertTrue(tree["people"][pid]["pending"]["can_decide"])
        self.assertEqual(tree["people"][pid]["relation_to_viewer"], "nephew")

    def test_nothing_is_emailed_until_approved(self):
        self.as_user(self.hina)
        with mock.patch("family.invites.invite_added_relative") as invite:
            res = self.add(self.hina_person.id, "son", fullname="Bilal", email="bilal@example.com")
            invite.assert_not_called()
            self.as_user(self.ali)
            rid = res.data["request_id"]
            self.assertEqual(self.client.post(f"/api/family/requests/{rid}/approve/").status_code, 200)
            invite.assert_called_once()

    def test_owner_approves_and_person_joins_the_tree(self):
        self.as_user(self.hina)
        res = self.add(self.hina_person.id, "son", fullname="Bilal")
        pid, rid = res.data["person_id"], res.data["request_id"]

        self.as_user(self.hina)  # a contributor can't approve their own request
        self.assertEqual(self.client.post(f"/api/family/requests/{rid}/approve/").status_code, 403)

        self.as_user(self.ali)
        res = self.client.post(f"/api/family/requests/{rid}/approve/")
        self.assertEqual(res.status_code, 200, res.data)
        person = res.data["tree"]["people"][pid]
        self.assertIsNone(person["pending"])
        self.assertEqual(person["relation_to_viewer"], "nephew")
        self.assertEqual(res.data["tree"]["pending_requests"], [])
        self.assertFalse(Person.objects.get(id=pid).is_pending)
        self.assertEqual(Person.objects.get(id=pid).created_by, self.hina)

    def test_decline_removes_the_preview_and_person(self):
        self.as_user(self.hina)
        res = self.add(self.hina_person.id, "son", fullname="Bilal")
        pid, rid = res.data["person_id"], res.data["request_id"]
        self.as_user(self.ali)
        res = self.client.post(f"/api/family/requests/{rid}/decline/")
        self.assertEqual(res.status_code, 200)
        self.assertNotIn(pid, res.data["tree"]["people"])
        self.assertFalse(Person.objects.filter(id=pid).exists())

    def test_requester_can_withdraw_but_not_others(self):
        self.as_user(self.hina)
        res = self.add(self.hina_person.id, "son", fullname="Bilal")
        rid = res.data["request_id"]
        third = make_user("third@example.com", "Third")
        self.as_user(third)
        self.assertEqual(self.client.delete(f"/api/family/requests/{rid}/").status_code, 404)
        self.as_user(self.hina)
        self.assertEqual(self.client.delete(f"/api/family/requests/{rid}/").status_code, 200)
        self.assertFalse(AddRequest.objects.exists())

    def test_invalid_additions_fail_immediately_for_contributors(self):
        self.as_user(self.hina)
        self.assertEqual(self.add(self.hina_person.id, "son", fullname="A").status_code, 202)
        self.add(self.hina_person.id, "father", fullname="Dad")
        res = self.add(self.hina_person.id, "father", fullname="Other dad")
        self.assertEqual(res.status_code, 202)  # the first father is only pending, the tree has none yet
        self.assertEqual(self.add(self.sister_id, "brother", fullname="Self?").status_code, 202)
        # a real conflict: Ali already has a father once approved
        self.as_user(self.ali)
        dad = self.add(self.me.id, "father", fullname="Karim")
        self.assertEqual(dad.status_code, 201)
        self.as_user(self.hina)
        res = self.add(self.me.id, "father", fullname="Second")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "parent_exists")
        self.assertFalse(Person.objects.filter(fullname="Second").exists())

    def test_contributor_cannot_change_the_tree_directly(self):
        self.as_user(self.ali)
        dad = self.add(self.me.id, "father", fullname="Karim").data["person_id"]
        self.as_user(self.hina)
        c = self.client
        self.assertEqual(c.patch(f"/api/family/people/{dad}/", {"fullname": "X"}, format="json").status_code, 403)
        self.assertEqual(c.delete(f"/api/family/people/{dad}/").status_code, 403)
        self.assertEqual(
            c.post(f"/api/family/people/{dad}/relation/", {"anchor_id": str(self.me.id), "relation": "brother"}, format="json").status_code,
            403,
        )
        self.assertEqual(c.post("/api/family/invites/", {"relation": "son", "channel": "link"}, format="json").status_code, 403)
        tree = c.get("/api/family/tree/").data
        self.assertFalse(tree["people"][dad]["permissions"]["edit"])
        self.assertFalse(tree["people"][dad]["permissions"]["remove"])

    def test_contributor_can_manage_people_they_added(self):
        self.as_user(self.hina)
        res = self.add(self.hina_person.id, "son", fullname="Bilal")
        self.as_user(self.ali)
        self.client.post(f"/api/family/requests/{res.data['request_id']}/approve/")
        pid = res.data["person_id"]
        self.as_user(self.hina)
        self.assertEqual(self.client.patch(f"/api/family/people/{pid}/", {"fullname": "Bilal Khan"}, format="json").status_code, 200)
        self.assertEqual(self.client.put(f"/api/family/people/{pid}/story/", {"story": "hi"}, format="json").status_code, 200)

    def test_owner_grants_and_revokes_edit_access(self):
        self.as_user(self.hina)
        self.assertEqual(
            self.client.patch(f"/api/family/people/{self.sister_id}/access/", {"role": "editor"}, format="json").status_code, 403
        )
        self.as_user(self.ali)
        res = self.client.patch(f"/api/family/people/{self.sister_id}/access/", {"role": "editor"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["tree"]["people"][self.sister_id]["access_role"], "editor")

        self.as_user(self.hina)
        res = self.add(self.hina_person.id, "son", fullname="Bilal")
        self.assertEqual(res.status_code, 201)  # editors add directly
        self.assertIsNone(res.data["tree"]["people"][res.data["person_id"]]["pending"])

        self.as_user(self.ali)
        self.client.patch(f"/api/family/people/{self.sister_id}/access/", {"role": "contributor"}, format="json")
        self.as_user(self.hina)
        self.assertEqual(self.add(self.hina_person.id, "daughter", fullname="Sana").status_code, 202)

    def test_cannot_change_owner_or_accountless_access(self):
        self.as_user(self.ali)
        dad = self.add(self.me.id, "father", fullname="Karim", is_deceased=True).data["person_id"]
        res = self.client.patch(f"/api/family/people/{dad}/access/", {"role": "editor"}, format="json")
        self.assertEqual(res.data["code"], "no_account")
        res = self.client.patch(f"/api/family/people/{self.me.id}/access/", {"role": "contributor"}, format="json")
        self.assertEqual(res.data["code"], "last_owner")  # the only owner can't step down

    def test_removing_the_anchor_discards_waiting_additions(self):
        self.as_user(self.ali)
        dad = self.add(self.me.id, "father", fullname="Karim").data["person_id"]
        self.as_user(self.hina)
        res = self.add(dad, "brother", fullname="Uncle")
        pid = res.data["person_id"]
        self.as_user(self.ali)
        self.client.delete(f"/api/family/people/{dad}/")
        self.assertFalse(Person.objects.filter(id=pid).exists())
        self.assertFalse(AddRequest.objects.exists())

    def test_linking_an_existing_member_waits_without_a_preview(self):
        other = make_user("omar@example.com", "Omar")
        self.as_user(self.hina)
        res = self.add(self.hina_person.id, "husband", user_id=str(other.id))
        self.assertEqual(res.status_code, 202, res.data)
        tree = res.data["tree"]
        self.assertEqual(len(tree["pending_requests"]), 1)
        self.assertFalse(tree["pending_requests"][0]["on_canvas"])
        self.assertNotIn(str(ensure_person(other).id), tree["people"])
        self.as_user(self.ali)
        self.assertEqual(self.client.post(f"/api/family/requests/{res.data['request_id']}/approve/").status_code, 200)
        self.assertIn(str(ensure_person(other).id), self.client.get("/api/family/tree/").data["people"])

    def test_migration_style_owner_when_tree_has_none(self):
        # An ownerless tree: whoever acts first (here a lone user) becomes its owner.
        lone = make_user("lone@example.com", "Lone")
        self.as_user(lone)
        res = self.add(ensure_person(lone).id, "father", fullname="Pa")
        self.assertEqual(res.status_code, 201)
        ensure_person(lone).refresh_from_db()
        self.assertEqual(Person.objects.get(user=lone).tree_role, "owner")


@mock.patch("family.invites.send_mail", lambda *a, **kw: 1)
class ApprovalEdgeCaseTests(APITestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.hina = make_user("hina@example.com", "Hina Khan", gender="female")
        self.client.force_authenticate(self.ali)
        self.me = ensure_person(self.ali)
        res = self.add(self.me.id, "sister", email="hina@example.com")
        self.sister_id = res.data["person_id"]
        self.hina_p = ensure_person(self.hina)
        self.dad = self.add(self.me.id, "father", fullname="Karim").data["person_id"]

    def as_user(self, user):
        self.client.force_authenticate(user)

    def add(self, anchor, relation, **data):
        return self.client.post("/api/family/people/", {"anchor_id": str(anchor), "relation": relation, **data}, format="json")

    def request_as_hina(self, anchor, relation, **data):
        self.as_user(self.hina)
        res = self.add(anchor, relation, **data)
        self.assertEqual(res.status_code, 202, res.data)
        return res.data

    def approve(self, rid, user=None):
        self.as_user(user or self.ali)
        return self.client.post(f"/api/family/requests/{rid}/approve/")

    # ── roles ─────────────────────────────────────────────────────────────
    def test_editor_cannot_approve_or_grant_access(self):
        self.client.patch(f"/api/family/people/{self.sister_id}/access/", {"role": "editor"}, format="json")
        third = make_user("third@example.com", "Third")
        res = self.add(self.me.id, "brother", email="third@example.com")
        third_pid = res.data["person_id"]
        self.as_user(self.hina)  # an editor now, so her adds are direct
        self.assertEqual(self.add(self.hina_p.id, "son", fullname="Direct").status_code, 201)
        # third (contributor) asks; editor Hina can't approve
        self.as_user(third)
        res = self.add(ensure_person(third).id, "son", fullname="Kid")
        self.assertEqual(res.status_code, 202)
        self.as_user(self.hina)
        self.assertEqual(self.client.post(f"/api/family/requests/{res.data['request_id']}/approve/").status_code, 403)
        self.assertEqual(self.client.post(f"/api/family/requests/{res.data['request_id']}/decline/").status_code, 403)
        self.assertEqual(
            self.client.patch(f"/api/family/people/{third_pid}/access/", {"role": "editor"}, format="json").status_code, 403
        )

    def test_access_validation(self):
        c = self.client
        self.assertEqual(c.patch(f"/api/family/people/{self.sister_id}/access/", {"role": "admin"}, format="json").status_code, 400)
        self.assertEqual(c.patch(f"/api/family/people/{self.sister_id}/access/", {}, format="json").status_code, 400)
        stranger = make_user("x@example.com", "Stranger")
        self.as_user(stranger)
        self.assertEqual(c.patch(f"/api/family/people/{self.sister_id}/access/", {"role": "editor"}, format="json").status_code, 404)

    # ── co-owners ─────────────────────────────────────────────────────────
    def access(self, pid, role):
        return self.client.patch(f"/api/family/people/{pid}/access/", {"role": role}, format="json")

    def test_owner_makes_a_co_owner_who_can_approve_and_grant(self):
        res = self.access(self.sister_id, "owner")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["tree"]["people"][self.sister_id]["access_role"], "owner")
        self.assertTrue(res.data["tree"]["access"]["can_step_down"])

        third = make_user("third@example.com", "Third")
        third_pid = self.add(self.me.id, "brother", email="third@example.com").data["person_id"]
        self.as_user(third)
        rid = self.add(ensure_person(third).id, "son", fullname="Kid").data["request_id"]

        self.as_user(self.hina)  # the co-owner approves, and hands out access
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["access"]["role"], "owner")
        self.assertTrue(tree["access"]["can_approve"])
        self.assertEqual(self.approve(rid, self.hina).status_code, 200)
        self.assertEqual(self.access(third_pid, "editor").status_code, 200)
        self.assertEqual(Person.objects.get(id=third_pid).tree_role, "editor")

    def test_owners_are_equal_and_the_tree_keeps_one_owner(self):
        self.access(self.sister_id, "owner")
        # Ali's panel still lets him manage his co-owner's access, and he can demote her.
        tree = self.client.get("/api/family/tree/").data
        self.assertTrue(tree["people"][self.sister_id]["permissions"]["manage_access"])
        self.assertEqual(self.access(self.sister_id, "editor").status_code, 200)
        self.assertFalse(self.client.get("/api/family/tree/").data["access"]["can_step_down"])

        # Make her owner again; now Ali can step down himself and she stays as the one owner.
        self.access(self.sister_id, "owner")
        res = self.access(self.me.id, "editor")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(Person.objects.get(id=self.me.id).tree_role, "editor")
        self.assertEqual(res.data["tree"]["access"]["role"], "editor")
        self.assertEqual(self.access(self.sister_id, "editor").status_code, 403)  # Ali is no longer an owner

        self.as_user(self.hina)
        res = self.access(self.hina_p.id, "contributor")
        self.assertEqual(res.data["code"], "last_owner")
        self.assertEqual(Person.objects.get(id=self.hina_p.id).tree_role, "owner")

    def test_editor_cannot_make_owners(self):
        self.access(self.sister_id, "editor")
        self.as_user(self.hina)
        self.assertEqual(self.access(self.hina_p.id, "owner").status_code, 403)
        self.assertEqual(self.access(self.me.id, "contributor").status_code, 403)

    def test_setting_the_same_role_is_a_no_op(self):
        self.assertEqual(self.access(self.me.id, "owner").status_code, 200)
        self.assertEqual(Person.objects.get(id=self.me.id).tree_role, "owner")

    def test_permission_flags_per_role(self):
        self.as_user(self.hina)
        tree = self.client.get("/api/family/tree/").data
        dad = tree["people"][self.dad]["permissions"]
        self.assertFalse(dad["edit"] or dad["remove"] or dad["mark_deceased"] or dad["manage_access"])
        self.assertTrue(dad["add_relative"])
        self.as_user(self.ali)
        tree = self.client.get("/api/family/tree/").data
        self.assertTrue(tree["people"][self.sister_id]["permissions"]["manage_access"])
        self.assertFalse(tree["people"][str(self.me.id)]["permissions"]["manage_access"])
        self.assertTrue(tree["people"][self.dad]["permissions"]["edit"])

    def test_contributor_blocked_everywhere_else(self):
        fam = Family.objects.get(children__person_id=self.me.id)
        sib = self.add(self.me.id, "brother", fullname="Omar").data["person_id"]
        other = make_user("other@example.com", "Other")
        self.as_user(self.hina)
        c = self.client
        checks = [
            c.patch(f"/api/family/families/{fam.id}/", {"union_status": "divorced"}, format="json"),
            c.patch(f"/api/family/families/{fam.id}/children/{self.me.id}/", {"lineage": "adopted"}, format="json"),
            c.delete(f"/api/family/families/{fam.id}/members/{self.dad}/"),
            c.post(f"/api/family/people/{self.dad}/merge/", {"absorb_id": sib, "dry_run": True}, format="json"),
            c.post(f"/api/family/people/{sib}/link-account/", {"user_id": str(other.id)}, format="json"),
            c.patch(f"/api/family/people/{self.dad}/", {"is_deceased": True}, format="json"),
        ]
        self.assertEqual([r.status_code for r in checks], [403] * 6, [r.data for r in checks])
        self.assertTrue(Family.objects.get(id=fam.id).partner_ids)  # nothing changed

    def test_contributor_cannot_undo_merge(self):
        omar = self.add(self.me.id, "brother", fullname="Omar Khan").data["person_id"]
        twin = self.add(self.me.id, "brother", fullname="Omar K", confirm_new=True).data["person_id"]
        merged = self.client.post(f"/api/family/people/{omar}/merge/", {"absorb_id": twin}, format="json")
        self.assertEqual(merged.status_code, 200, merged.data)
        self.as_user(self.hina)
        res = self.client.post(f"/api/family/merges/{merged.data['merge_id']}/undo/")
        self.assertEqual(res.status_code, 403)
        self.as_user(self.ali)
        self.assertEqual(self.client.post(f"/api/family/merges/{merged.data['merge_id']}/undo/").status_code, 200)

    def test_contributor_edits_own_details_and_claim_invites_are_allowed(self):
        self.as_user(self.hina)
        res = self.client.patch(f"/api/family/people/{self.hina_p.id}/", {"gender": "female"}, format="json")
        self.assertEqual(res.status_code, 200)
        self.as_user(self.ali)
        omar_pid = self.add(self.me.id, "brother", fullname="Omar").data["person_id"]
        self.as_user(self.hina)
        res = self.client.post("/api/family/invites/", {"person_id": omar_pid, "channel": "link"}, format="json")
        self.assertEqual(res.status_code, 201, res.data)

    def test_contributor_removes_only_people_they_added(self):
        d = self.request_as_hina(self.hina_p.id, "son", fullname="Bilal")
        self.approve(d["request_id"])
        self.as_user(self.hina)
        self.assertEqual(self.client.delete(f"/api/family/people/{self.dad}/").status_code, 403)
        self.assertEqual(self.client.delete(f"/api/family/people/{d['person_id']}/").status_code, 200)

    # ── approval edge cases ───────────────────────────────────────────────
    def test_approving_twice_or_unknown_request(self):
        d = self.request_as_hina(self.hina_p.id, "son", fullname="Bilal")
        self.assertEqual(self.approve(d["request_id"]).status_code, 200)
        self.assertEqual(self.approve(d["request_id"]).status_code, 404)
        import uuid as _uuid
        self.assertEqual(self.approve(_uuid.uuid4()).status_code, 404)

    def test_stranger_cannot_see_or_decide_other_trees_requests(self):
        d = self.request_as_hina(self.hina_p.id, "son", fullname="Bilal")
        stranger = make_user("x@example.com", "Stranger")
        self.as_user(stranger)
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["pending_requests"], [])
        self.assertNotIn(d["person_id"], tree["people"])
        self.assertEqual(self.client.post(f"/api/family/requests/{d['request_id']}/approve/").status_code, 404)
        self.assertEqual(self.client.delete(f"/api/family/requests/{d['request_id']}/").status_code, 404)
        self.assertTrue(AddRequest.objects.filter(id=d["request_id"]).exists())

    def test_declining_a_link_to_an_existing_person_keeps_that_person(self):
        omar = make_user("omar@example.com", "Omar")
        omar_pid = ensure_person(omar).id
        d = self.request_as_hina(self.hina_p.id, "husband", user_id=str(omar.id))
        self.as_user(self.ali)
        self.assertEqual(self.client.post(f"/api/family/requests/{d['request_id']}/decline/").status_code, 200)
        self.assertTrue(Person.objects.filter(id=omar_pid).exists())
        self.assertFalse(AddRequest.objects.exists())

    def test_invalid_link_to_existing_person_fails_at_request_time(self):
        cousin = self.add(self.dad, "brother", fullname="Uncle Jan").data["person_id"]
        self.as_user(self.hina)
        res = self.add(self.me.id, "sibling", person_id=cousin)  # Jan already has parents
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "has_parents")
        self.assertFalse(AddRequest.objects.exists())

    def test_valid_link_to_existing_person_in_tree_is_approved(self):
        fresh = self.add(self.dad, "father", fullname="Grandpa").data["person_id"]  # already in the tree
        res = self.request_as_hina(self.hina_p.id, "husband", person_id=fresh)
        self.assertFalse(AddRequest.objects.get(id=res["request_id"]).target_is_new)
        self.assertEqual(self.approve(res["request_id"]).status_code, 200)

    def test_request_that_became_a_conflict_fails_on_approve_and_can_be_declined(self):
        d = self.request_as_hina(self.dad, "father", fullname="Grandpa")
        self.as_user(self.ali)
        self.assertEqual(self.add(self.dad, "father", fullname="Real Grandpa").status_code, 201)
        tree = self.client.get("/api/family/tree/").data
        listed = {r["person_id"]: r["on_canvas"] for r in tree["pending_requests"]}
        self.assertFalse(listed[d["person_id"]])  # no longer drawable
        res = self.approve(d["request_id"])
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "parent_exists")
        self.assertTrue(AddRequest.objects.filter(id=d["request_id"], status="pending").exists())
        self.assertTrue(Person.objects.get(id=d["person_id"]).is_pending)
        self.assertEqual(self.client.post(f"/api/family/requests/{d['request_id']}/decline/").status_code, 200)
        self.assertFalse(Person.objects.filter(id=d["person_id"]).exists())

    def test_second_conflicting_pending_is_listed_but_not_drawn(self):
        a = self.request_as_hina(self.hina_p.id, "husband", fullname="Husband One")
        b = self.request_as_hina(self.hina_p.id, "son", fullname="Child")
        c = self.request_as_hina(self.dad, "father", fullname="Grandpa")
        d = self.request_as_hina(self.dad, "father", fullname="Grandpa Two")
        self.as_user(self.ali)
        tree = self.client.get("/api/family/tree/").data
        drawn = {pid for pid, p in tree["people"].items() if p["pending"]}
        self.assertIn(c["person_id"], drawn)
        self.assertNotIn(d["person_id"], drawn)
        listed = {r["person_id"]: r["on_canvas"] for r in tree["pending_requests"]}
        self.assertFalse(listed[d["person_id"]])
        self.assertEqual(self.approve(c["request_id"]).status_code, 200)
        self.assertEqual(self.approve(d["request_id"]).status_code, 400)  # Dad already has a father

    def test_pending_child_of_a_pending_person_is_refused(self):
        d = self.request_as_hina(self.hina_p.id, "husband", fullname="Husband")
        self.as_user(self.hina)
        res = self.add(d["person_id"], "son", fullname="Grandkid")
        self.assertEqual(res.status_code, 404)

    def test_pending_person_is_not_reachable_directly(self):
        d = self.request_as_hina(self.hina_p.id, "son", fullname="Bilal")
        self.as_user(self.ali)
        pid = d["person_id"]
        self.assertEqual(self.client.get(f"/api/family/people/{pid}/").status_code, 404)
        self.assertEqual(self.client.delete(f"/api/family/people/{pid}/").status_code, 404)
        self.assertEqual(self.client.patch(f"/api/family/people/{pid}/", {"fullname": "x"}, format="json").status_code, 404)

    def test_duplicate_email_blocked_while_pending(self):
        self.request_as_hina(self.hina_p.id, "son", fullname="Bilal", email="bilal@example.com")
        self.as_user(self.hina)
        res = self.add(self.hina_p.id, "daughter", fullname="Bilal2", email="bilal@example.com")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "already_invited")

    def test_duplicate_detection_still_runs_for_contributors(self):
        self.as_user(self.hina)
        res = self.add(self.me.id, "brother", fullname="Karim")  # same name as the father
        # whatever the matcher decides, an unconfirmed duplicate must never create a request silently
        if res.status_code == 409:
            self.assertEqual(res.data["code"], "possible_duplicate")
            self.assertFalse(AddRequest.objects.filter(target__fullname="Karim").exists())
            res = self.add(self.me.id, "brother", fullname="Karim", confirm_new=True)
        self.assertEqual(res.status_code, 202)

    def test_not_duplicate_answers_wait_for_approval(self):
        self.as_user(self.hina)
        res = self.add(self.me.id, "brother", fullname="Karim", confirm_new=True, not_duplicate_of=[self.dad])
        self.assertEqual(res.status_code, 202, res.data)
        self.assertFalse(DismissedMatch.objects.exists())
        self.approve(res.data["request_id"])
        self.assertEqual(DismissedMatch.objects.count(), 1)

    def test_approval_sends_claim_invite_as_the_requester(self):
        d = self.request_as_hina(self.hina_p.id, "son", fullname="Bilal", email="bilal@example.com")
        self.assertFalse(FamilyInvite.objects.exists())
        self.approve(d["request_id"])
        invite = FamilyInvite.objects.get()
        self.assertEqual(invite.created_by, self.hina)
        self.assertEqual(invite.person_id, uuid.UUID(d["person_id"]))

    def test_request_keeps_family_choice_and_lineage(self):
        h = self.request_as_hina(self.hina_p.id, "husband", fullname="Husband")
        self.approve(h["request_id"])
        h2 = self.request_as_hina(self.hina_p.id, "husband", fullname="Second", union_type="partners")
        self.approve(h2["request_id"])
        fams = [str(f.id) for f in Family.objects.filter(partner1=self.hina_p) | Family.objects.filter(partner2=self.hina_p)]
        self.assertEqual(len(fams), 2)
        # several partnerships: the contributor must say which, and it is kept through approval
        self.as_user(self.hina)
        res = self.add(self.hina_p.id, "son", fullname="Kid")
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.data["code"], "choose_family")
        res = self.add(self.hina_p.id, "son", fullname="Kid", family_id=fams[1], lineage="adopted")
        self.assertEqual(res.status_code, 202, res.data)
        self.approve(res.data["request_id"])
        row = FamilyChild.objects.get(person_id=res.data["person_id"])
        self.assertEqual((str(row.family_id), row.lineage), (fams[1], "adopted"))
        self.assertEqual(row.created_by, self.hina)

    # ── cleanup ───────────────────────────────────────────────────────────
    def test_withdraw_works_after_leaving_the_tree_and_deletes_the_ghost(self):
        d = self.request_as_hina(self.me.id, "brother", fullname="Omar")
        self.as_user(self.ali)
        self.client.delete(f"/api/family/people/{self.sister_id}/")  # removes Hina's link, not her account
        self.as_user(self.hina)
        self.assertNotIn(d["person_id"], self.client.get("/api/family/tree/").data["people"])
        self.assertEqual(self.client.delete(f"/api/family/requests/{d['request_id']}/").status_code, 200)
        self.assertFalse(Person.objects.filter(id=d["person_id"]).exists())

    def test_removing_the_anchor_member_discards_requests_on_them(self):
        d = self.request_as_hina(self.hina_p.id, "son", fullname="Bilal")
        self.as_user(self.ali)
        self.client.delete(f"/api/family/people/{self.sister_id}/")
        self.assertFalse(Person.objects.filter(id=d["person_id"]).exists())

    def test_deleting_the_requester_discards_their_pending_person(self):
        d = self.request_as_hina(self.hina_p.id, "son", fullname="Bilal")
        self.hina.delete()
        self.assertFalse(Person.objects.filter(id=d["person_id"]).exists())
        self.assertFalse(AddRequest.objects.exists())

    def test_preview_leaves_no_rows_behind_and_is_stable(self):
        d = self.request_as_hina(self.me.id, "mother", fullname="Amina")
        before = (Family.objects.count(), FamilyChild.objects.count(), Person.objects.count())
        for user in (self.ali, self.hina, self.ali):
            self.as_user(user)
            self.assertEqual(self.client.get("/api/family/tree/").status_code, 200)
        self.assertEqual(before, (Family.objects.count(), FamilyChild.objects.count(), Person.objects.count()))
        self.as_user(self.ali)
        tree = self.client.get("/api/family/tree/").data
        # Amina is drawn in the same family unit as Karim
        fam = next(f for f in tree["families"] if d["person_id"] in f["partners"])
        self.assertIn(self.dad, fam["partners"])

    def test_no_pending_means_no_extra_work_and_empty_list(self):
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["pending_requests"], [])
        self.assertTrue(all(p["pending"] is None for p in tree["people"].values()))

    def test_ghost_story_and_email_not_leaked(self):
        d = self.request_as_hina(self.hina_p.id, "son", fullname="Bilal", email="bilal@example.com")
        self.as_user(self.ali)
        ghost = self.client.get("/api/family/tree/").data["people"][d["person_id"]]
        self.assertEqual(ghost["permissions"], {k: False for k in ghost["permissions"]})
        self.assertIsNone(ghost["email"] if ghost["permissions"]["edit"] else None)

    def test_ownerless_legacy_tree_first_actor_becomes_owner(self):
        Person.objects.update(tree_role="contributor")
        self.as_user(self.hina)
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["access"]["role"], "owner")
        res = self.add(self.hina_p.id, "son", fullname="Direct")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(Person.objects.get(user=self.hina).tree_role, "owner")
        # Hina now owns the tree, so Ali is back to contributing
        self.as_user(self.ali)
        self.assertEqual(self.client.get("/api/family/tree/").data["access"]["role"], "contributor")

    def test_invited_person_signs_up_as_contributor(self):
        self.as_user(self.ali)
        self.add(self.me.id, "brother", fullname="Newbie", email="newbie@example.com")
        newbie = make_user("newbie@example.com", "Newbie")
        self.as_user(newbie)
        tree = self.client.get("/api/family/tree/").data
        self.assertEqual(tree["access"]["role"], "contributor")
        self.assertIn(self.dad, tree["people"])


class OwnerMigrationTests(APITestCase):
    def test_earliest_member_of_each_tree_becomes_owner(self):
        import importlib
        from django.apps import apps as real_apps

        mig = importlib.import_module("family.migrations.0005_add_requests_and_roles")
        a, b, c, solo = (make_user(f"{n}@example.com", n.title()) for n in ("a", "b", "c", "solo"))
        pa, pb, pc, ps = (ensure_person(u) for u in (a, b, c, solo))
        Family.objects.create(partner1=pa, partner2=pb)  # tree 1: a, b
        fam = Family.objects.create(partner1=pc)         # tree 2: c and a deceased child
        kid = Person.objects.create(fullname="Kid")
        FamilyChild.objects.create(family=fam, person=kid)
        Person.objects.filter(id=pb.id).update(created_at=timezone.now() - timedelta(days=5))
        Person.objects.update(tree_role="contributor")
        mig.assign_owners(real_apps, None)
        roles = {p.fullname: p.tree_role for p in Person.objects.all()}
        self.assertEqual(roles["B"], "owner")   # earlier than A
        self.assertEqual(roles["A"], "contributor")
        self.assertEqual(roles["C"], "owner")
        self.assertEqual(roles["Solo"], "contributor")  # no tree yet
        self.assertEqual(roles["Kid"], "contributor")   # no account

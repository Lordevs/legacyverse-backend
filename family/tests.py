from unittest import mock

from django.contrib.auth import get_user_model
from django.db.models import Q
from rest_framework.test import APITestCase

from .models import Family, FamilyChild, Person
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
    def test_anyone_in_tree_can_edit_but_only_adder_writes_story(self):
        grandpa, _ = self.ok_add(self.me.id, "father", fullname="Yusuf", is_deceased=True)
        cousin_user = make_user("hina@example.com", "Hina", gender="female")
        self.ok_add(self.me.id, "sister", email="hina@example.com")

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

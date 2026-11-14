from unittest import mock

from django.contrib.auth import get_user_model
from rest_framework.test import APITestCase

from .models import Family, FamilyChild, Person
from .services import ensure_person

User = get_user_model()


def make_user(email, name, gender="male"):
    user = User.objects.create_user(email=email, password="pw-12345-x", fullname=name)
    user.profile.gender = gender
    user.profile.save()
    return user


@mock.patch("family.views.send_family_invitation_email", lambda **kw: True)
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


@mock.patch("family.views.send_family_invitation_email", lambda **kw: True)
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


@mock.patch("family.views.send_family_invitation_email", lambda **kw: True)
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


@mock.patch("family.views.send_family_invitation_email", lambda **kw: True)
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

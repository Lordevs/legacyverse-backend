from django.test import TestCase

from . import agent_tools as tools
from .models import AddRequest, Person
from .services import ensure_person
from .tests import make_user


class AgentToolTests(TestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.me = ensure_person(self.ali)

    def add(self, anchor, relation, apply=True, **kw):
        return tools.add_relative(self.ali, apply, str(anchor), relation, **kw)

    def test_preview_changes_nothing(self):
        res = self.add(self.me.id, "father", apply=False, fullname="Karim Khan")
        self.assertTrue(res["ok"], res)
        self.assertFalse(res["applied"])
        self.assertNotIn("person_id", res)
        self.assertEqual(res["summary"], "Add Karim Khan as father of Ali Khan")
        self.assertFalse(Person.objects.filter(fullname="Karim Khan").exists())

    def test_apply_adds_and_summary_reflects_it(self):
        res = self.add(self.me.id, "father", fullname="Karim Khan")
        self.assertTrue(res["ok"] and res["applied"], res)
        tree = tools.get_tree_summary(self.ali)
        by_name = {p["name"]: p for p in tree["people"]}
        self.assertEqual(by_name["Karim Khan"]["relation_to_user"], "father")
        self.assertEqual(by_name["Karim Khan"]["gender"], "male")
        self.assertEqual(tree["user_role"], "owner")

    def test_errors_are_returned_not_raised(self):
        res = self.add(self.me.id, "uncle", fullname="X")
        self.assertEqual(res["code"], "bad_relation")
        res = self.add("not-a-uuid", "father", fullname="X")
        self.assertFalse(res["ok"])
        self.add(self.me.id, "father", fullname="Karim Khan")
        again = self.add(self.me.id, "father", fullname="Someone Else")
        self.assertEqual(again["code"], "parent_exists")

    def test_possible_duplicate_blocks_until_confirmed(self):
        self.add(self.me.id, "brother", fullname="Sami Khan")
        res = self.add(self.me.id, "brother", fullname="Sami Khan")
        self.assertEqual(res["code"], "possible_duplicate")
        self.assertTrue(res["matches"])
        res = self.add(self.me.id, "brother", fullname="Sami Khan", confirm_new=True)
        self.assertTrue(res["ok"], res)

    def test_refs_are_deferred_in_preview_and_rejected_on_apply(self):
        pre = self.add("$uncle", "son", apply=False, fullname="Omar Khan")
        self.assertTrue(pre["ok"] and pre["deferred"])
        post = self.add("$uncle", "son", apply=True, fullname="Omar Khan")
        self.assertEqual(post["code"], "unresolved_ref")

    def test_find_person_and_relations(self):
        self.add(self.me.id, "mother", fullname="Fatima Khan")
        found = tools.find_person(self.ali, "Fatimah")["matches"]
        self.assertEqual(found[0]["name"], "Fatima Khan")
        self.assertEqual(found[0]["relation_to_user"], "mother")
        self.assertEqual(tools.find_person(self.ali, "Zzzz")["matches"], [])

    def test_change_update_remove(self):
        pid = self.add(self.me.id, "brother", fullname="Sami Khan")["person_id"]
        res = tools.change_relation(self.ali, True, str(self.me.id), pid, "son")
        self.assertTrue(res["ok"], res)
        self.assertEqual(Person.objects.get(id=pid).gender, "male")
        res = tools.update_person(self.ali, False, pid, is_deceased=True, date_of_death="2020-01-02")
        self.assertTrue(res["ok"], res)
        self.assertFalse(Person.objects.get(id=pid).is_deceased)  # preview
        tools.update_person(self.ali, True, pid, fullname="Sami A. Khan")
        self.assertEqual(Person.objects.get(id=pid).fullname, "Sami A. Khan")
        self.assertEqual(tools.update_person(self.ali, True, pid)["code"], "nothing_to_change")
        self.assertTrue(tools.remove_person(self.ali, False, pid)["destructive"])
        self.assertTrue(Person.objects.filter(id=pid).exists())
        tools.remove_person(self.ali, True, pid)
        self.assertFalse(Person.objects.filter(id=pid).exists())

    def test_contributor_additions_become_requests(self):
        pid = self.add(self.me.id, "father", fullname="Karim Khan")["person_id"]
        sara = make_user("sara@example.com", "Sara Khan", "female")
        sara_person = ensure_person(sara)
        from .services import add_relative
        add_relative(self.ali, self.me.id, "sister", {"user_id": str(sara.id)})  # Sara joins Ali's tree
        res = tools.add_relative(sara, True, str(sara_person.id), "son", fullname="Tiny Khan")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["pending_owner_approval"])
        self.assertTrue(AddRequest.objects.filter(requested_by=sara).exists())
        self.assertTrue(tools.get_tree_summary(sara)["additions_need_owner_approval"])
        self.assertEqual(tools.remove_person(sara, True, pid)["code"], "needs_editor")


class AgentAccessToolTests(TestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.hina = make_user("hina@example.com", "Hina Khan", gender="female")
        self.me = ensure_person(self.ali)

    def link_hina(self):
        from .services import add_relative

        add_relative(self.ali, self.me.id, "sister", {"user_id": self.hina.id})
        return ensure_person(self.hina)

    def test_summary_reports_access(self):
        hina_p = self.link_hina()
        summary = tools.get_tree_summary(self.ali)
        self.assertTrue(summary["can_manage_access"] and summary["can_remove_people"])
        roles = {p["id"]: p["access_role"] for p in summary["people"]}
        self.assertEqual(roles[str(self.me.id)], "owner")
        self.assertEqual(roles[str(hina_p.id)], "contributor")
        self.assertFalse(tools.get_tree_summary(self.hina)["can_manage_access"])

    def test_set_member_access_preview_and_apply(self):
        hina_p = self.link_hina()
        res = tools.set_member_access(self.ali, False, str(hina_p.id), "owner")
        self.assertTrue(res["ok"] and not res["applied"] and res["destructive"], res)
        self.assertEqual(res["summary"], "Make Hina Khan a co-owner of the tree")
        hina_p.refresh_from_db()
        self.assertEqual(hina_p.tree_role, "contributor")
        self.assertTrue(tools.set_member_access(self.ali, True, str(hina_p.id), "owner")["applied"])
        hina_p.refresh_from_db()
        self.assertEqual(hina_p.tree_role, "owner")
        self.assertEqual(tools.set_member_access(self.ali, True, str(hina_p.id), "boss")["code"], "bad_role")

    def test_contributor_cannot_set_access(self):
        hina_p = self.link_hina()
        self.assertEqual(tools.set_member_access(self.hina, True, str(hina_p.id), "owner")["code"], "needs_owner")

    def test_list_and_decide_requests(self):
        hina_p = self.link_hina()
        added = tools.add_relative(self.hina, True, str(hina_p.id), "son", fullname="Bilal")
        self.assertTrue(added["pending_owner_approval"], added)

        listed = tools.list_pending_requests(self.ali)
        self.assertTrue(listed["can_decide"])
        self.assertEqual(len(listed["requests"]), 1)
        req = listed["requests"][0]
        self.assertEqual(req["summary"], "Add Bilal as son of Hina Khan")
        self.assertFalse(tools.list_pending_requests(self.hina)["can_decide"])
        self.assertTrue(tools.list_pending_requests(self.hina)["requests"][0]["requested_by_you"])

        self.assertEqual(tools.decide_request(self.hina, True, req["request_id"], True)["code"], "needs_owner")
        preview = tools.decide_request(self.ali, False, req["request_id"], True)
        self.assertTrue(preview["ok"] and not preview["applied"], preview)
        self.assertEqual(AddRequest.objects.get().status, "pending")

        done = tools.decide_request(self.ali, True, req["request_id"], True)
        self.assertTrue(done["ok"] and done["applied"], done)
        self.assertEqual(done["summary"], "Approve adding Bilal as son of Hina Khan")
        self.assertEqual(AddRequest.objects.get().status, "approved")
        self.assertEqual(tools.list_pending_requests(self.ali)["requests"], [])

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest import mock

from asgiref.sync import sync_to_async
from django.core import signing
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from . import agent, agent_tools
from .agent import Turn
from .models import Person
from .services import ensure_person
from .tests import make_user

PREVIEW_TOOLS = ["get_tree_summary", "find_person", "check_duplicates", "add_relative", "change_relation", "update_person", "remove_person"]


class FakeSession:
    """Stands in for the MCP server: same tool layer, no network."""

    def __init__(self, user, apply):
        self.user, self.apply = user, apply

    async def list_tools(self):
        tools = [NS(name=n, description=n, inputSchema={"type": "object"}) for n in PREVIEW_TOOLS]
        return NS(tools=tools)

    async def call_tool(self, name, args):
        args = {k: v for k, v in args.items() if k != "save_as"}
        fn = getattr(agent_tools, name)
        if name in agent.WRITE_TOOLS:
            data = await sync_to_async(fn)(self.user, self.apply, **args)
        else:
            data = await sync_to_async(fn)(self.user, **args)
        return NS(content=[NS(text=json.dumps(data, default=str))], isError=False)


@asynccontextmanager
async def fake_mcp(user, apply=False):
    yield FakeSession(user, apply)


def tool_use(id, name, **inp):
    return {"name": name, "args": inp}


def say(text):
    return Turn(stop="end", text=text)


def call(*calls):
    return Turn(stop="tool_use", calls=list(calls), content=NS(role="model", parts=[]))


@override_settings(FAMILY_AGENT_ENABLED=True, GEMINI_API_KEY="test")
class AgentFlowTests(TestCase):
    def setUp(self):
        self.ali = make_user("ali@example.com", "Ali Khan")
        self.me = ensure_person(self.ali)
        self.api = APIClient()
        self.api.force_authenticate(self.ali)
        p1 = mock.patch.object(agent, "mcp_session", fake_mcp)
        p2 = mock.patch.object(agent, "_client", lambda: object())
        p1.start(); p2.start()
        self.addCleanup(p1.stop); self.addCleanup(p2.stop)

    def script(self, *turns):
        turns = list(turns)
        seen = []

        async def fake_turn(client, system, tools, messages):
            seen.append(list(messages))
            return turns.pop(0)

        p = mock.patch.object(agent, "_llm_turn", fake_turn)
        p.start(); self.addCleanup(p.stop)
        return seen

    def chat(self, text="add my uncle"):
        return self.api.post("/api/family/agent/", {"messages": [{"role": "user", "content": text}]}, format="json")

    def uncle_script(self):
        me = str(self.me.id)
        return self.script(
            call(
                tool_use("t1", "add_relative", anchor_id=me, relation="father", fullname="Karim Khan", save_as="dad"),
                tool_use("t2", "add_relative", anchor_id="$dad", relation="brother", fullname="Rafiq Khan", save_as="uncle"),
                tool_use("t3", "add_relative", anchor_id="$uncle", relation="son", fullname="Omar Khan"),
            ),
            say("I'll add your father, his brother and his son."),
        )

    def test_plan_is_a_preview_then_apply_builds_the_tree(self):
        self.uncle_script()
        res = self.chat()
        self.assertEqual(res.status_code, 200, res.data)
        plan = res.data["plan"]
        self.assertEqual([a["summary"] for a in plan["actions"]][0], "Add Karim Khan as father of Ali Khan")
        self.assertEqual([a["deferred"] for a in plan["actions"]], [False, True, True])
        self.assertNotIn("args", plan["actions"][0])
        self.assertEqual(Person.objects.count(), 1)  # nothing written yet

        ids = [a["id"] for a in plan["actions"]]
        res = self.api.post("/api/family/agent/apply/", {"plan_token": plan["token"], "approve": ids}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(all(r["ok"] for r in res.data["results"]), res.data["results"])
        people = {p["name"]: p["relation_to_viewer"] for p in res.data["tree"]["people"].values()}
        self.assertEqual(people["Karim Khan"], "father")
        self.assertEqual(people["Rafiq Khan"], "uncle")
        self.assertEqual(people["Omar Khan"], "cousin")

    def test_only_approved_actions_run_and_dependents_fail_cleanly(self):
        self.uncle_script()
        plan = self.chat().data["plan"]
        first, second, third = (a["id"] for a in plan["actions"])
        res = self.api.post("/api/family/agent/apply/", {"plan_token": plan["token"], "approve": [first, third]}, format="json")
        results = {r["id"]: r for r in res.data["results"]}
        self.assertTrue(results[first]["ok"])
        self.assertEqual(results[third]["code"], "dependency")
        self.assertNotIn(second, results)
        names = {p["name"] for p in res.data["tree"]["people"].values()}
        self.assertEqual(names, {"Ali Khan", "Karim Khan"})

    def test_history_is_sent_and_tool_errors_reach_the_model(self):
        seen = self.script(
            call(tool_use("t1", "add_relative", anchor_id="not-a-uuid", relation="father", fullname="X")),
            say("That didn't work."),
        )
        res = self.chat()
        self.assertIsNone(res.data["plan"])
        self.assertEqual(res.data["reply"], "That didn't work.")
        answer = seen[1][-1].parts[0].function_response
        self.assertEqual(answer.name, "add_relative")
        self.assertFalse(answer.response["ok"])
        self.assertEqual(answer.response["code"], "invalid_input")

    def test_plan_token_cannot_be_forged_or_reused_by_someone_else(self):
        self.uncle_script()
        plan = self.chat().data["plan"]
        ids = [a["id"] for a in plan["actions"]]
        bad = self.api.post("/api/family/agent/apply/", {"plan_token": plan["token"] + "x", "approve": ids}, format="json")
        self.assertEqual(bad.status_code, 400)
        other = APIClient(); other.force_authenticate(make_user("eve@example.com", "Eve"))
        res = other.post("/api/family/agent/apply/", {"plan_token": plan["token"], "approve": ids}, format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(Person.objects.count(), 1)  # nothing was applied

    def test_expired_plan(self):
        self.uncle_script()
        plan = self.chat().data["plan"]
        with mock.patch.object(agent, "PLAN_MAX_AGE", -1):
            res = self.api.post("/api/family/agent/apply/", {"plan_token": plan["token"], "approve": ["x"]}, format="json")
        self.assertEqual(res.status_code, 410)

    def test_refusal_and_limits(self):
        self.script(Turn(stop="refusal"))
        res = self.chat()
        self.assertEqual(res.status_code, 200)
        self.assertIn("can't help", res.data["reply"])
        bad = self.api.post("/api/family/agent/", {"messages": [{"role": "assistant", "content": "hi"}]}, format="json")
        self.assertEqual(bad.status_code, 400)

    def test_write_cap(self):
        me = str(self.me.id)
        blocks = [tool_use(f"t{i}", "add_relative", anchor_id=me, relation="brother", fullname=f"Bro{i} Khan") for i in range(12)]
        self.script(call(*blocks), say("ok"))
        plan = self.chat().data["plan"]
        self.assertEqual(len(plan["actions"]), agent.MAX_ACTIONS)

    @override_settings(FAMILY_AGENT_ENABLED=False)
    def test_disabled_flag(self):
        self.assertEqual(self.chat().status_code, 404)

    def test_requires_login(self):
        self.assertEqual(APIClient().post("/api/family/agent/", {}, format="json").status_code, 401)


class GeminiAdapterTests(TestCase):
    """`_llm_turn` against real google-genai response objects (no network)."""

    def reply(self, parts, finish="STOP"):
        from google.genai import types

        cand = types.Candidate(content=types.Content(role="model", parts=parts), finish_reason=finish)
        resp = types.GenerateContentResponse(candidates=[cand])
        calls = []

        async def generate_content(**kw):
            calls.append(kw)
            return resp

        client = NS(aio=NS(models=NS(generate_content=generate_content)))
        return client, calls

    def run_turn(self, client, tools=()):
        from asgiref.sync import async_to_sync

        return async_to_sync(agent._llm_turn)(client, "sys", list(tools), [])

    def test_function_calls_become_a_tool_use_turn(self):
        from google.genai import types

        client, calls = self.reply([types.Part(text="Adding."), types.Part.from_function_call(name="add_relative", args={"relation": "father"})])
        turn = self.run_turn(client)
        self.assertEqual(turn.stop, "tool_use")
        self.assertEqual(turn.calls, [{"name": "add_relative", "args": {"relation": "father"}}])
        self.assertTrue(calls[0]["config"].automatic_function_calling.disable)

    def test_text_thoughts_and_finish_reasons(self):
        from google.genai import types

        client, _ = self.reply([types.Part(text="hidden", thought=True), types.Part(text=" Done. ")])
        turn = self.run_turn(client)
        self.assertEqual((turn.stop, turn.text), ("end", "Done."))
        self.assertEqual(self.run_turn(self.reply([types.Part(text="x")], "MAX_TOKENS")[0]).stop, "max_tokens")
        self.assertEqual(self.run_turn(self.reply([types.Part(text="x")], "SAFETY")[0]).stop, "refusal")

    def test_blocked_prompt_is_a_refusal(self):
        from google.genai import types

        resp = types.GenerateContentResponse(candidates=[])

        async def generate_content(**kw):
            return resp

        client = NS(aio=NS(models=NS(generate_content=generate_content)))
        self.assertEqual(self.run_turn(client).stop, "refusal")

    def test_mcp_tool_schemas_build_valid_declarations(self):
        from asgiref.sync import async_to_sync

        from .mcp_server import mcp

        listed = async_to_sync(mcp.list_tools)()
        tools = [{"name": t.name, "description": t.description or "", "input_schema": t.input_schema} for t in listed]
        decls = agent._declarations(tools)
        self.assertEqual(len(decls), 10)
        self.assertIn("anchor_id", decls[3].parameters_json_schema["properties"])

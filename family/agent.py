"""
The family tree AI agent: Gemini (tool loop) + the family MCP server.

Two phases, so nothing changes until the user approves:

1. ``plan_turn``: the model reads the user's request and calls tools against the MCP server in
   *preview* mode (writes run and are rolled back). Every successful write preview becomes a
   proposed action. The actions are signed into a plan token; the model's arguments can't be
   changed by the client afterwards.
2. ``apply_plan``: the client sends back the token and the ids the user approved. Those actions
   are replayed, in order, against the MCP server in *apply* mode. ``$refs`` (a person an earlier
   step creates) are resolved to the real ids as they appear.

The MCP server (``family/mcp_server.py``) decides who is acting (JWT) and whether writes are real
(a header). Nothing here lets the model choose either.
"""
import json
import logging
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date

import httpx
from asgiref.sync import sync_to_async
from django.conf import settings
from django.core import signing
from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from rest_framework_simplejwt.tokens import AccessToken

from . import services

logger = logging.getLogger(__name__)

WRITE_TOOLS = {
    "add_relative", "change_relation", "update_person", "remove_person", "decide_request", "set_member_access",
}
PLAN_SALT = "family-agent-plan"
PLAN_MAX_AGE = 30 * 60
MAX_ACTIONS = 10
MAX_MESSAGES = 20
MAX_MESSAGE_CHARS = 4000


class AgentError(Exception):
    def __init__(self, message, status=502, code="agent_error"):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


# ── MCP ───────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def mcp_session(user, apply=False):
    """An MCP session acting as ``user``; writes are real only when ``apply``."""
    headers = {
        "Authorization": f"Bearer {AccessToken.for_user(user)}",
        "X-Agent-Mode": "apply" if apply else "preview",
    }
    try:
        async with httpx.AsyncClient(headers=headers, timeout=60) as http:
            async with streamable_http_client(settings.FAMILY_AGENT_MCP_URL, http_client=http) as (read, write, *_):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    yield session
    except (httpx.HTTPError, OSError) as exc:
        logger.exception("Family MCP server unreachable")
        raise AgentError("The assistant is temporarily unavailable.", status=503, code="mcp_unavailable") from exc


def _tool_result(result):
    """(parsed dict, is_error) from an MCP call result."""
    text = "".join(getattr(c, "text", "") for c in result.content)
    if result.isError:
        return {"ok": False, "code": "tool_error", "error": text or "The tool failed."}, True
    try:
        return json.loads(text), False
    except ValueError:
        return {"ok": False, "code": "bad_result", "error": "Unreadable tool result."}, True


# ── Model ─────────────────────────────────────────────────────────────────────

def build_system_prompt(user):
    me = services.ensure_person(user)
    return f"""\
You help {user.fullname} build their family tree in LegacyVerse by turning what they tell you into tree changes, using the tools.

The user's own person id is {me.id}. "My mother" means the mother of that person. Today is {date.today().isoformat()}.

How to work:
- Call get_tree_summary first when the request involves anyone already in the tree, and find_person to resolve a name. Never invent ids.
- If a name matches several people, or you can't tell who is meant, ask one short question instead of guessing.
- Only record facts the user gave. Never guess dates, genders or names. Leave unknown fields out.
- Plan the whole request, then call the write tools; they are previews until the user approves, so it is safe to call them. Handle one person per call. For someone who depends on a person your plan adds, give the first call save_as="name" and use "$name" as the anchor_id later.
- If a result has code "possible_duplicate", ask the user whether it is the same person. If an error explains a problem, tell the user plainly and don't retry blindly.
- If additions_need_owner_approval is true, say the additions will be sent to the tree owner for approval.
- Never remove someone, and never change anyone's access, unless the user clearly asked.
- Owners can approve or decline waiting additions (list_pending_requests, then decide_request) and set a member's access with set_member_access: owner (co-owner), editor or contributor. If the user isn't an owner, say an owner has to do it.
- When done, reply in one or two short sentences describing what you propose. The user sees your proposed actions as a checklist, so don't repeat them one by one."""


@dataclass
class Turn:
    """One model reply, independent of the provider's response shape."""

    stop: str  # "end" | "tool_use" | "refusal" | "max_tokens"
    text: str = ""
    calls: list = field(default_factory=list)  # [{"name": str, "args": dict}]
    content: object = None  # the model's own content, appended to history as-is


def _client():
    if not settings.GEMINI_API_KEY:
        raise AgentError("The assistant isn't configured yet.", status=503, code="not_configured")
    return genai.Client(api_key=settings.GEMINI_API_KEY)


def _user_content(text):
    return types.Content(role="user", parts=[types.Part(text=text)])


def _results_content(results):
    """Tool results ([(name, data)]) as the user turn that answers the model's calls."""
    parts = [types.Part.from_function_response(name=name, response=data) for name, data in results]
    return types.Content(role="user", parts=parts)


def _declarations(tools):
    return [
        types.FunctionDeclaration(name=t["name"], description=t["description"], parameters_json_schema=t["input_schema"])
        for t in tools
    ]


async def _llm_turn(client, system, tools, messages):
    config = types.GenerateContentConfig(
        system_instruction=system,
        tools=[types.Tool(function_declarations=_declarations(tools))],
        # We run the tool loop ourselves: every call must go through the MCP session.
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        max_output_tokens=8000,
    )
    response = await client.aio.models.generate_content(model=settings.FAMILY_AGENT_MODEL, contents=messages, config=config)
    candidate = response.candidates[0] if response.candidates else None
    if candidate is None or candidate.content is None:
        return Turn(stop="refusal")  # blocked before any output
    parts = candidate.content.parts or []
    text = "".join(p.text for p in parts if p.text and not p.thought).strip()
    calls = [{"name": p.function_call.name, "args": dict(p.function_call.args or {})} for p in parts if p.function_call]
    reason = str(getattr(candidate.finish_reason, "name", candidate.finish_reason) or "")
    if calls:
        stop = "tool_use"
    elif reason == "MAX_TOKENS":
        stop = "max_tokens"
    elif reason in ("STOP", "FINISH_REASON_UNSPECIFIED", ""):
        stop = "end"
    else:  # SAFETY, PROHIBITED_CONTENT, RECITATION, ...
        stop = "refusal"
    return Turn(stop=stop, text=text, calls=calls, content=candidate.content)


def clean_history(messages):
    if not isinstance(messages, list) or not messages:
        raise AgentError("Say what you'd like to add.", status=400, code="empty")
    out = []
    for m in messages[-MAX_MESSAGES:]:
        if not isinstance(m, dict) or m.get("role") not in ("user", "assistant") or not isinstance(m.get("content"), str):
            raise AgentError("Invalid message.", status=400, code="invalid")
        out.append({"role": m["role"], "content": m["content"][:MAX_MESSAGE_CHARS]})
    while out and out[0]["role"] == "assistant":  # trimming old history must not start on a reply
        out.pop(0)
    if not out or out[-1]["role"] != "user":
        raise AgentError("Invalid conversation.", status=400, code="invalid")
    return out


async def plan_turn(user, messages):
    """Run the tool loop in preview mode. Returns {"reply": str, "plan": {...} | None}."""
    messages = clean_history(messages)
    system = await sync_to_async(build_system_prompt)(user)
    client = _client()
    actions = []

    async with mcp_session(user, apply=False) as session:
        tools = [
            {"name": t.name, "description": t.description or "", "input_schema": t.inputSchema}
            for t in (await session.list_tools()).tools
        ]
        convo = [
            types.Content(role="user" if m["role"] == "user" else "model", parts=[types.Part(text=m["content"])])
            for m in messages
        ]
        reply = ""
        for _ in range(settings.FAMILY_AGENT_MAX_STEPS):
            try:
                turn = await _llm_turn(client, system, tools, convo)
            except genai_errors.APIError as exc:
                logger.exception("Gemini API error")
                raise AgentError("The assistant couldn't answer right now. Try again.", status=502) from exc
            except httpx.HTTPError as exc:
                raise AgentError("The assistant couldn't be reached. Try again.", status=502) from exc

            reply = turn.text
            if turn.stop == "refusal":
                return {"reply": "I can't help with that request.", "plan": _sign(user, actions)}
            if turn.stop == "max_tokens":
                raise AgentError("That request was too large. Try a smaller one.", status=422, code="too_large")
            if turn.stop != "tool_use":
                return {"reply": reply, "plan": _sign(user, actions)}

            convo.append(turn.content)  # keeps the model's thought signatures intact
            results = []
            for call in turn.calls:
                name, args = call["name"], call["args"]
                if name in WRITE_TOOLS and len(actions) >= MAX_ACTIONS:
                    data = {"ok": False, "code": "too_many", "error": f"At most {MAX_ACTIONS} changes at a time."}
                else:
                    data, _ = _tool_result(await session.call_tool(name, args))
                    logger.info("family agent user=%s tool=%s ok=%s", user.id, name, data.get("ok", True))
                    if name in WRITE_TOOLS and data.get("ok"):
                        actions.append(
                            {
                                "id": uuid.uuid4().hex[:10],
                                "tool": name,
                                "args": args,
                                "summary": data.get("summary", name),
                                "destructive": bool(data.get("destructive")),
                                "deferred": bool(data.get("deferred")),
                                "pending_owner_approval": bool(data.get("pending_owner_approval")),
                            }
                        )
                results.append((name, data))
            convo.append(_results_content(results))

    return {"reply": reply or "I couldn't finish that. Try a simpler request.", "plan": _sign(user, actions)}


# ── Plans ─────────────────────────────────────────────────────────────────────

def _sign(user, actions):
    if not actions:
        return None
    token = signing.dumps(
        {"u": str(user.id), "a": [{"id": a["id"], "tool": a["tool"], "args": a["args"]} for a in actions]},
        salt=PLAN_SALT,
        compress=True,
    )
    public = [{k: v for k, v in a.items() if k != "args"} for a in actions]
    return {"token": token, "actions": public}


def _load_plan(user, token):
    try:
        data = signing.loads(token, salt=PLAN_SALT, max_age=PLAN_MAX_AGE)
    except signing.SignatureExpired as exc:
        raise AgentError("This plan expired. Ask again.", status=410, code="plan_expired") from exc
    except signing.BadSignature as exc:
        raise AgentError("Invalid plan.", status=400, code="bad_plan") from exc
    if data.get("u") != str(user.id):
        raise AgentError("Invalid plan.", status=403, code="bad_plan")
    return data["a"]


def _resolve_refs(value, refs):
    """Replace "$name" strings with real ids. Returns (value, unresolved ref or None)."""
    if isinstance(value, str) and value.startswith("$"):
        return (refs[value], None) if value in refs else (value, value)
    if isinstance(value, dict):
        out, missing = {}, None
        for k, v in value.items():
            out[k], m = _resolve_refs(v, refs)
            missing = missing or m
        return out, missing
    return value, None


async def apply_plan(user, token, approved_ids):
    """Replay the approved actions for real. Returns one result per approved action."""
    actions = _load_plan(user, token)
    approved = set(approved_ids or [])
    results, refs = [], {}
    async with mcp_session(user, apply=True) as session:
        for action in actions:
            if action["id"] not in approved:
                continue
            args, missing = _resolve_refs(action["args"], refs)
            entry = {"id": action["id"], "tool": action["tool"]}
            if missing:
                entry.update(ok=False, error="This depends on a step that wasn't approved or didn't succeed.", code="dependency")
            else:
                data, _ = _tool_result(await session.call_tool(action["tool"], args))
                logger.info("family agent apply user=%s tool=%s ok=%s", user.id, action["tool"], data.get("ok"))
                entry.update(
                    ok=bool(data.get("ok")),
                    summary=data.get("summary"),
                    error=data.get("error"),
                    code=data.get("code"),
                    pending_owner_approval=bool(data.get("pending_owner_approval")),
                )
                save_as = action["args"].get("save_as")
                if entry["ok"] and save_as and data.get("person_id"):
                    refs[save_as if save_as.startswith("$") else f"${save_as}"] = data["person_id"]
            results.append(entry)
    return results

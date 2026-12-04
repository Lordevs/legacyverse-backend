"""
MCP server exposing the family tree to the AI agent.

Runs as its own process (see ``family/mcp_app.py``). Two kinds of caller, told apart by the URL
path they use (the entry point authenticates each differently):

* the in-app assistant (Django is the MCP client and forwards the user's JWT). Writes are previews
  that roll back unless it sends ``X-Agent-Mode: apply``;
* external AI apps (Claude, ChatGPT, Gemini) that signed the user in with OAuth. Those apps show
  their own approval prompt per tool call, so writes apply directly. The sensitive ones (removing
  someone, making someone an owner) take two calls: without ``confirm=true`` they only preview.

Who is acting and whether writes are real are decided from the HTTP request, never from tool
arguments, so the model cannot change them.
"""
from contextvars import ContextVar

from asgiref.sync import sync_to_async
from mcp.server.mcpserver import MCPServer

from . import agent_tools

current_user = ContextVar("agent_current_user")
apply_mode = ContextVar("agent_apply_mode", default=False)
external_caller = ContextVar("agent_external_caller", default=False)


INSTRUCTIONS = """\
Tools for reading and editing the signed-in user's family tree in LegacyVerse.

Relationships: `relation` always says how the NEW or TARGET person relates to the ANCHOR.
`relation="father"` with `anchor_id=<Bilal>` means "the person is Bilal's father".
Use only: father, mother, parent, son, daughter, child, brother, sister, sibling, husband, wife, spouse.
Grandparents, uncles, cousins and in-laws are built from steps: add the grandfather as father of the
parent; add an uncle as brother of the parent; add a cousin as son/daughter of the uncle.

Permissions are the user's own and are enforced on every call: owners and editors change the tree
directly, contributors' additions wait for an owner, and only owners approve additions or change
anyone's access. A tree can have several owners. If a result has code needs_editor or needs_owner,
tell the user who can do it instead of retrying.

Sensitive changes (remove_person, set_member_access with role="owner") first return a preview
(`applied: false`, `needs_confirm: true`). Show the user the summary, and only after they agree call
again with `confirm=true`.

Workflow: get_tree_summary (or find_person) to get real ids, never invent ids. Every write result
says `applied`. If true, the change is saved and the result has `person_id`: use it as the anchor
for follow-up steps (a father, then his brother, then that brother's son). If false it is only a
preview: give the step `save_as` and refer to that person as "$<name>" in later steps instead.
"""


mcp = MCPServer("legacyverse-family", instructions=INSTRUCTIONS)


def _user():
    return current_user.get()


async def _call(fn, *args, **kwargs):
    return await sync_to_async(fn)(*args, **kwargs)


def _sensitive_apply(confirm):
    """
    Whether a sensitive write is real. In-app plans are already approved by the user before they
    run, so the plan's mode decides; an external app must come back with ``confirm=true``.
    """
    if external_caller.get():
        return apply_mode.get() and bool(confirm)
    return apply_mode.get()


def _with_confirm_hint(result, confirm):
    if external_caller.get() and result.get("ok") and not result.get("applied") and not confirm:
        result["needs_confirm"] = True
        result["note"] = "Not done yet. Show the user this summary; if they agree, call again with confirm=true."
    return result


@mcp.tool()
async def get_tree_summary() -> dict:
    """The user's whole tree: every person with id, name, gender, birth/death year, relation to the
    user, and direct parents/partners/children (as ids). Start here."""
    return await _call(agent_tools.get_tree_summary, _user())


@mcp.tool()
async def find_person(name: str) -> dict:
    """Find people in the tree by (approximate) name. Returns up to 6 candidates with ids and their
    relation to the user. If several match, ask the user which one."""
    return await _call(agent_tools.find_person, _user(), name)


@mcp.tool()
async def check_duplicates(
    fullname: str,
    anchor_id: str | None = None,
    relation: str | None = None,
    date_of_birth: str | None = None,
    is_deceased: bool | None = None,
) -> dict:
    """Check whether someone about to be added is probably already in the tree (or is a LegacyVerse
    member). add_relative also does this check and refuses when it finds a likely duplicate."""
    return await _call(
        agent_tools.check_duplicates, _user(), fullname, anchor_id, relation, date_of_birth, is_deceased
    )


@mcp.tool()
async def add_relative(
    anchor_id: str,
    relation: str,
    fullname: str | None = None,
    person_id: str | None = None,
    gender: str | None = None,
    date_of_birth: str | None = None,
    is_deceased: bool = False,
    date_of_death: str | None = None,
    lineage: str | None = None,
    family_id: str | None = None,
    union_type: str | None = None,
    confirm_new: bool = False,
    save_as: str | None = None,
) -> dict:
    """Add a new person (give `fullname`) or link someone already in the tree (give `person_id`) as
    `relation` of `anchor_id`. Dates are ISO (YYYY-MM-DD); never guess a date the user didn't give.
    `gender` is implied by father/mother/son/daughter/brother/sister/husband/wife.
    `lineage` (biological, adopted, step, foster) and `family_id` apply to children; if the anchor has
    several partners the result asks which family. `confirm_new=true` only after the user said a
    flagged possible duplicate is a different person. `save_as` names the new person ("$name") so
    later steps can use them as an anchor. Needs owner approval if the user is a contributor."""
    return await _call(
        agent_tools.add_relative, _user(), apply_mode.get(), anchor_id, relation, fullname, person_id, gender,
        date_of_birth, is_deceased, date_of_death, lineage, family_id, union_type, confirm_new,
    )


@mcp.tool()
async def change_relation(anchor_id: str, target_id: str, relation: str) -> dict:
    """Fix how `target_id` relates to `anchor_id` (e.g. someone added as a brother is really a son).
    Only for people who are directly linked already."""
    return await _call(agent_tools.change_relation, _user(), apply_mode.get(), anchor_id, target_id, relation)


@mcp.tool()
async def update_person(
    person_id: str,
    fullname: str | None = None,
    gender: str | None = None,
    date_of_birth: str | None = None,
    is_deceased: bool | None = None,
    date_of_death: str | None = None,
) -> dict:
    """Edit a person's details. Only pass fields the user asked to change."""
    return await _call(
        agent_tools.update_person, _user(), apply_mode.get(), person_id,
        fullname=fullname, gender=gender, date_of_birth=date_of_birth, is_deceased=is_deceased,
        date_of_death=date_of_death,
    )


@mcp.tool()
async def remove_person(person_id: str, confirm: bool = False) -> dict:
    """Remove a person from the tree. Destructive: only when the user clearly asked for it. People
    without an account are deleted with their story; members only lose their family links (their
    account stays). Allowed for tree owners and editors, and for whoever added the person. The first
    call previews; call again with confirm=true once the user has agreed."""
    result = await _call(agent_tools.remove_person, _user(), _sensitive_apply(confirm), person_id)
    return _with_confirm_hint(result, confirm)


@mcp.tool()
async def list_pending_requests() -> dict:
    """Additions to the tree waiting for an owner's approval (from contributors), with request ids."""
    return await _call(agent_tools.list_pending_requests, _user())


@mcp.tool()
async def decide_request(request_id: str, approve: bool) -> dict:
    """Approve (approve=true) or decline (approve=false) a waiting addition. Only tree owners can
    approve or decline others' requests; anyone can withdraw their own with approve=false. Get ids
    from list_pending_requests."""
    return await _call(agent_tools.decide_request, _user(), apply_mode.get(), request_id, approve)


@mcp.tool()
async def set_member_access(person_id: str, role: str, confirm: bool = False) -> dict:
    """Owners only: set what a tree member with a LegacyVerse account may do.
    role="owner": co-owner (approves additions, manages access; owners are equal);
    role="editor": changes the tree directly; role="contributor": additions wait for an owner.
    An owner can step down by setting their own role, but a tree always keeps one owner.
    Making someone an owner previews first; call again with confirm=true once the user agreed."""
    apply = _sensitive_apply(confirm) if role == "owner" else apply_mode.get()
    result = await _call(agent_tools.set_member_access, _user(), apply, person_id, role)
    return _with_confirm_hint(result, confirm) if role == "owner" else result

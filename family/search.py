"""
Search for the "add a relative" box: LegacyVerse members (accounts) and people already in the
requester's tree who have no account, each with the owner(s) of the tree they sit in.

Elasticsearch finds and ranks the candidates (typos, partial names and emails, accents, spelling
variants such as Mohammed/Muhammad). It is only an index: every hit is re-read from the database, so
visibility, tree flags and owners are always current. With ``ELASTICSEARCH_URL`` unset, or when the
cluster is unreachable, the same results come from the database search in ``services`` instead.

Index: one document per searchable member (``u:<user id>``) and one per person in a tree who has no
account (``p:<person id>``). A person's visibility is decided at query time: only people in the
searcher's own tree can be returned, so one family's unlinked relatives never leak to another.
"""
import logging
import threading

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction

from . import services
from .matching import _skeleton, name_tokens
from .models import Person

log = logging.getLogger(__name__)
User = get_user_model()

MAX_EMAIL_NGRAM = 25
OVERFETCH = 4  # ask for more hits than needed, since stale or hidden ones are dropped after the DB check

INDEX_BODY = {
    "settings": {
        "index": {"number_of_shards": 1, "number_of_replicas": 0, "max_ngram_diff": MAX_EMAIL_NGRAM - 3},
        "analysis": {
            "filter": {
                "edge_2_15": {"type": "edge_ngram", "min_gram": 2, "max_gram": 15},
                "ngram_3": {"type": "ngram", "min_gram": 3, "max_gram": MAX_EMAIL_NGRAM},
            },
            "normalizer": {"fold": {"type": "custom", "filter": ["lowercase", "asciifolding"]}},
            "analyzer": {
                "folded": {"tokenizer": "standard", "filter": ["lowercase", "asciifolding"]},
                "name_prefix": {"tokenizer": "standard", "filter": ["lowercase", "asciifolding", "edge_2_15"]},
                "substring": {"tokenizer": "keyword", "filter": ["lowercase", "asciifolding", "ngram_3"]},
                "whole": {"tokenizer": "keyword", "filter": ["lowercase", "asciifolding"]},
            },
        },
    },
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "kind": {"type": "keyword"},
            "user_id": {"type": "keyword"},
            "person_id": {"type": "keyword"},
            "name": {
                "type": "text",
                "analyzer": "folded",
                "fields": {
                    "prefix": {"type": "text", "analyzer": "name_prefix", "search_analyzer": "folded"},
                    "exact": {"type": "keyword", "normalizer": "fold"},
                },
            },
            "name_skel": {"type": "keyword"},
            "username": {"type": "text", "analyzer": "substring", "search_analyzer": "whole"},
            "email": {
                "type": "text",
                "analyzer": "substring",
                "search_analyzer": "whole",
                "fields": {"exact": {"type": "keyword", "normalizer": "fold"}},
            },
        },
    },
}


# ── Client ────────────────────────────────────────────────────────────────────

_lock = threading.Lock()
_clients = {}


def _client():
    """The Elasticsearch client, or None when search is not configured."""
    url = getattr(settings, "ELASTICSEARCH_URL", "")
    if not url:
        return None
    with _lock:
        if url not in _clients:
            from elasticsearch import Elasticsearch

            _clients[url] = Elasticsearch(
                url,
                api_key=getattr(settings, "ELASTICSEARCH_API_KEY", None) or None,
                request_timeout=getattr(settings, "ELASTICSEARCH_TIMEOUT", 3),
                max_retries=1,
            )
        return _clients[url]


def _index():
    return getattr(settings, "ELASTICSEARCH_INDEX", "legacyverse_people")


def enabled():
    return _client() is not None


# ── Documents ─────────────────────────────────────────────────────────────────

def _skeletons(name):
    return sorted({_skeleton(t) for t in name_tokens(name) if len(t) >= 3})


def member_doc(user):
    return {
        "kind": "member",
        "user_id": str(user.id),
        "person_id": None,
        "name": user.fullname,
        "name_skel": _skeletons(user.fullname),
        "username": user.username,
        "email": user.email,
    }


def person_doc(person):
    return {
        "kind": "person",
        "user_id": None,
        "person_id": str(person.id),
        "name": person.fullname,
        "name_skel": _skeletons(person.fullname),
        "username": None,
        "email": person.email or None,
    }


def _wants_user(user):
    return services.is_searchable_member(user)


def _wants_person(person):
    return not person.user_id and not person.is_pending and bool(person.fullname.strip())


def ensure_index(recreate=False):
    es = _client()
    if es is None:
        return False
    exists = es.indices.exists(index=_index())
    if exists and recreate:
        es.indices.delete(index=_index())
        exists = False
    if not exists:
        es.indices.create(index=_index(), **INDEX_BODY)
    return True


def sync_user(user, refresh=False):
    es = _client()
    if es is None:
        return
    doc_id = f"u:{user.id}"
    if _wants_user(user):
        es.index(index=_index(), id=doc_id, document=member_doc(user), refresh=refresh)
    else:
        es.options(ignore_status=404).delete(index=_index(), id=doc_id, refresh=refresh)


def sync_person(person, refresh=False):
    es = _client()
    if es is None:
        return
    doc_id = f"p:{person.id}"
    if _wants_person(person):
        es.index(index=_index(), id=doc_id, document=person_doc(person), refresh=refresh)
    else:
        es.options(ignore_status=404).delete(index=_index(), id=doc_id, refresh=refresh)


def remove(doc_id, refresh=False):
    es = _client()
    if es is not None:
        es.options(ignore_status=404).delete(index=_index(), id=doc_id, refresh=refresh)


def schedule(fn, *args):
    """Run an index update after the surrounding transaction commits; search must never break a save."""

    def run():
        try:
            fn(*args)
        except Exception:  # noqa: BLE001 - the database stays the source of truth
            log.warning("search index update failed", exc_info=True)

    if enabled():
        transaction.on_commit(run)


def reindex_all(recreate=True, refresh=True):
    """Rebuild the whole index from the database. Returns (members, people) indexed."""
    from elasticsearch.helpers import bulk

    es = _client()
    if es is None:
        raise RuntimeError("ELASTICSEARCH_URL is not set")
    ensure_index(recreate=recreate)

    def actions():
        for user in User.objects.filter(is_active=True, is_staff=False, is_invited=False, is_deceased=False).iterator():
            yield {"_index": _index(), "_id": f"u:{user.id}", "_source": member_doc(user)}
        for person in Person.objects.filter(user__isnull=True, is_pending=False).iterator():
            if _wants_person(person):
                yield {"_index": _index(), "_id": f"p:{person.id}", "_source": person_doc(person)}

    bulk(es, actions(), refresh=refresh)
    members = User.objects.filter(is_active=True, is_staff=False, is_invited=False, is_deceased=False).count()
    people = Person.objects.filter(user__isnull=True, is_pending=False).count()
    return members, people


# ── Query ─────────────────────────────────────────────────────────────────────

def _token_clause(token):
    """One typed word must be (the start of) a name word, a typo of one, a spelling variant, or in the email/username."""
    should = [{"match": {"name.prefix": {"query": token, "operator": "and", "boost": 3}}}]
    if len(token) >= 3:
        should.append(
            {"match": {"name": {"query": token, "fuzziness": "AUTO", "prefix_length": 1, "operator": "and", "boost": 4}}}
        )
        should.append({"term": {"name_skel": {"value": _skeleton(token), "boost": 0.3}}})
    if len(token) <= MAX_EMAIL_NGRAM:
        should.append({"match": {"email": {"query": token, "boost": 2}}})
        should.append({"match": {"username": {"query": token, "boost": 1.5}}})
    else:
        should.append({"term": {"email.exact": {"value": token.lower(), "boost": 6}}})
    return {"bool": {"should": should, "minimum_should_match": 1}}


def build_query(requester, query, my_person_id, tree_ids, size):
    tokens = services._search_tokens(query)
    folded = " ".join(tokens)
    return {
        "size": size,
        "_source": ["kind", "user_id", "person_id"],
        "query": {
            "bool": {
                "must": [_token_clause(t) for t in tokens],
                "should": [
                    {"term": {"email.exact": {"value": query.strip().lower(), "boost": 10}}},
                    {"term": {"name.exact": {"value": folded, "boost": 6}}},
                ],
                "filter": [
                    {
                        "bool": {
                            "should": [
                                {"term": {"kind": "member"}},
                                {
                                    "bool": {
                                        "filter": [
                                            {"term": {"kind": "person"}},
                                            {"terms": {"person_id": [str(i) for i in tree_ids]}},
                                        ]
                                    }
                                },
                            ],
                            "minimum_should_match": 1,
                        }
                    }
                ],
                "must_not": [
                    {"term": {"user_id": str(requester.id)}},
                    {"term": {"person_id": str(my_person_id)}},
                ],
            }
        },
        "sort": ["_score", {"name.exact": "asc"}],
    }


def _es_hits(requester, query, me, tree, limit):
    es = _client()
    body = build_query(requester, query, me.id, list(tree.people), limit * OVERFETCH)
    res = es.search(index=_index(), **body)
    return [h["_source"] for h in res["hits"]["hits"]]


# ── Resolving hits against the database ────────────────────────────────────────

def _rows_from_hits(hits, me, tree, limit):
    user_ids = [h["user_id"] for h in hits if h["kind"] == "member"]
    person_ids = [h["person_id"] for h in hits if h["kind"] == "person"]
    users = {
        str(u.id): u
        for u in User.objects.filter(id__in=user_ids).select_related("profile", "person")
        if services.is_searchable_member(u) and u.id != me.user_id
    }
    people = {str(p.id): p for p in Person.objects.filter(id__in=person_ids, user__isnull=True) if p.id in tree.people}
    rows = []
    for hit in hits:  # keep Elasticsearch's order
        if hit["kind"] == "member" and hit["user_id"] in users:
            rows.append(services.member_row(users[hit["user_id"]], tree.people))
        elif hit["kind"] == "person" and hit["person_id"] in people:
            rows.append({"kind": "person", "user": None, "person": people[hit["person_id"]], "in_your_tree": True, "in_another_tree": False})
        if len(rows) >= limit:
            break
    return rows


def _database_rows(requester, query, limit):
    """The same search without Elasticsearch: members and unlinked tree people, best match first."""
    members = services.search_members(requester, query, limit)
    people = services.search_tree_people(requester, query, limit)
    merged = [(r["rank"], r["user"].fullname.lower(), r) for r in members]
    merged += [
        (r["rank"], r["person"].fullname.lower(), {"kind": "person", "user": None, "person": r["person"], "in_your_tree": True, "in_another_tree": False})
        for r in people
    ]
    merged.sort(key=lambda t: (t[0], t[1]))
    return [r for _, _, r in merged[:limit]]


# ── Owners ────────────────────────────────────────────────────────────────────

def owners_of(tree, requester=None):
    """Account holders who own ``tree``. A tree nobody owns yet is the requester's own, so they act as owner."""
    owners = [p.user for p in tree.people.values() if p.user_id and p.tree_role == "owner" and not p.is_pending]
    owners.sort(key=lambda u: (u.created_at, str(u.id)))
    if not owners and requester is not None and any(p.user_id == requester.id for p in tree.people.values()):
        owners = [requester]
    return owners


def _attach_owners_and_relations(rows, requester, me, tree):
    relations = services.relations_from(tree, me.id)
    mine = owners_of(tree, requester)
    cache = {}
    for row in rows:
        person = row["person"] if row["kind"] == "person" else getattr(row["user"], "person", None)
        rel = relations.get(person.id) if person and row["in_your_tree"] else None
        row["relation_to_viewer"] = rel["label"] if rel else None
        if row["in_your_tree"]:
            row["owners"] = mine
        elif row["in_another_tree"]:
            other = services.load_tree(person)
            key = frozenset(other.people)
            if key not in cache:
                cache[key] = owners_of(other)
            row["owners"] = cache[key]
        else:
            row["owners"] = []
    return rows


# ── Entry point ───────────────────────────────────────────────────────────────

def search(requester, query, limit=8):
    """
    Members and unlinked tree people matching ``query``, best first. Each row:
    ``kind`` ("member" | "person"), ``user``, ``person``, ``in_your_tree``, ``in_another_tree``,
    ``relation_to_viewer`` and ``owners`` (the owner accounts of the tree they are in).
    """
    query = (query or "").strip()
    if len(query) < 2 or not services._search_tokens(query):
        return []
    me = services.ensure_person(requester)
    tree = services.load_tree(me)
    rows = None
    if enabled():
        try:
            rows = _rows_from_hits(_es_hits(requester, query, me, tree, limit), me, tree, limit)
            engine = "elasticsearch"
        except Exception:  # noqa: BLE001 - unreachable or misconfigured cluster: use the database
            log.warning("Elasticsearch search failed; falling back to the database", exc_info=True)
    if rows is None:
        rows, engine = _database_rows(requester, query, limit), "database"
    invited = services.find_invited_by_email(query)
    if invited and invited.id != requester.id and not any(r["user"] and r["user"].id == invited.id for r in rows):
        rows.insert(0, services.member_row(invited, tree.people))
        rows = rows[:limit]
    rows = _attach_owners_and_relations(rows, requester, me, tree)
    for row in rows:
        row["engine"] = engine
    return rows

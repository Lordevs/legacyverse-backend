"""
Community search: posts and people in one box.

Posts are indexed in their own Elasticsearch index (typos, partial words, tags, author names).
People reuse the member documents already kept in the family index (``family.search``), so there is
one source of truth for "who is a searchable member". As with the family search, Elasticsearch only
finds and ranks: every hit is re-read from the database, so drafts, deleted posts and hidden accounts
never leak. With ``ELASTICSEARCH_URL`` unset or the cluster unreachable, the database answers instead.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Case, Count, IntegerField, Q, Value, When

from family import search as family_search
from family.services import is_searchable_member

from .models import Blog

log = logging.getLogger(__name__)
User = get_user_model()

OVERFETCH = 3

INDEX_BODY = {
    "settings": {
        "index": {"number_of_shards": 1, "number_of_replicas": 0},
        "analysis": {"analyzer": {"folded": {"tokenizer": "standard", "filter": ["lowercase", "asciifolding"]}}},
    },
    "mappings": {
        "dynamic": "strict",
        "properties": {
            "blog_id": {"type": "keyword"},
            "status": {"type": "keyword"},
            "title": {"type": "text", "analyzer": "folded"},
            "content": {"type": "text", "analyzer": "folded"},
            "tags": {"type": "text", "analyzer": "folded"},
            "author": {"type": "text", "analyzer": "folded"},
            "published_at": {"type": "date"},
        },
    },
}


def _index():
    return getattr(settings, "ELASTICSEARCH_POSTS_INDEX", "legacyverse_posts")


def _client():
    return family_search._client()


def enabled():
    return _client() is not None


# ── Index upkeep ──────────────────────────────────────────────────────────────

def blog_doc(blog):
    return {
        "blog_id": str(blog.id),
        "status": blog.status,
        "title": blog.title,
        "content": (blog.content or "")[:20000],
        "tags": (blog.tags or "").replace(",", " "),
        "author": f"{blog.author.fullname} {blog.author.username}",
        "published_at": blog.published_at.isoformat() if blog.published_at else None,
    }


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


def sync_blog(blog):
    es = _client()
    if es is None:
        return
    if blog.status == "public":
        es.index(index=_index(), id=str(blog.id), document=blog_doc(blog))
    else:  # a post moved back to draft leaves the index
        es.options(ignore_status=404).delete(index=_index(), id=str(blog.id))


def remove_blog(blog_id):
    es = _client()
    if es is not None:
        es.options(ignore_status=404).delete(index=_index(), id=str(blog_id))


def reindex_all(recreate=True):
    """Rebuild the posts index. Returns the number of public posts indexed."""
    from elasticsearch.helpers import bulk

    es = _client()
    if es is None:
        raise RuntimeError("ELASTICSEARCH_URL is not set")
    ensure_index(recreate=recreate)
    posts = Blog.objects.filter(status="public").select_related("author")

    def actions():
        for blog in posts.iterator():
            yield {"_index": _index(), "_id": str(blog.id), "_source": blog_doc(blog)}

    bulk(es, actions(), refresh=True)
    return posts.count()


# ── Posts ─────────────────────────────────────────────────────────────────────

def _annotated():
    return Blog.objects.select_related("author", "author__profile").annotate(
        likes_count=Count("likes", filter=Q(likes__is_liked=True), distinct=True),
        comments_count=Count("comments", distinct=True),
        views_count=Count("views", distinct=True),
    )


def _db_posts(query, limit):
    return list(
        _annotated()
        .filter(status="public")
        .filter(
            Q(title__icontains=query)
            | Q(content__icontains=query)
            | Q(tags__icontains=query)
            | Q(author__fullname__icontains=query)
        )
        .annotate(
            relevance=Case(
                When(title__iexact=query, then=Value(100)),
                When(title__istartswith=query, then=Value(90)),
                When(title__icontains=query, then=Value(80)),
                When(tags__icontains=query, then=Value(60)),
                default=Value(50),
                output_field=IntegerField(),
            )
        )
        .order_by("-relevance", "-created_at")[:limit]
    )


def _es_posts(query, limit):
    res = _client().search(
        index=_index(),
        size=limit * OVERFETCH,
        _source=["blog_id"],
        query={
            "bool": {
                "filter": [{"term": {"status": "public"}}],
                "must": [
                    {
                        "multi_match": {
                            "query": query,
                            "fields": ["title^4", "tags^3", "author^2", "content"],
                            "fuzziness": "AUTO",
                            "prefix_length": 1,
                            "operator": "and",
                        }
                    }
                ],
                "should": [{"match_phrase": {"title": {"query": query, "boost": 3}}}],
            }
        },
    )
    ids = [h["_source"]["blog_id"] for h in res["hits"]["hits"]]
    by_id = {str(b.id): b for b in _annotated().filter(id__in=ids, status="public")}
    return [by_id[i] for i in ids if i in by_id][:limit]


def search_posts(query, limit=10):
    """Public posts matching ``query``, best first. Returns (posts, engine)."""
    if enabled():
        try:
            return _es_posts(query, limit), "elasticsearch"
        except Exception:  # noqa: BLE001 - unreachable or misconfigured cluster
            log.warning("Elasticsearch post search failed; falling back to the database", exc_info=True)
    return _db_posts(query, limit), "database"


# ── People ────────────────────────────────────────────────────────────────────

def _db_users(query, limit):
    users = User.objects.filter(is_active=True, is_staff=False, is_invited=False, is_deceased=False).filter(
        Q(fullname__icontains=query) | Q(username__icontains=query)
    )
    return list(users.select_related("profile").order_by("fullname")[:limit])


def _es_users(query, limit):
    from family.services import _search_tokens

    tokens = _search_tokens(query)
    must = [family_search._token_clause(t) for t in tokens]
    res = _client().search(
        index=family_search._index(),
        size=limit * OVERFETCH,
        _source=["user_id"],
        query={"bool": {"filter": [{"term": {"kind": "member"}}], "must": must}},
    )
    ids = [h["_source"]["user_id"] for h in res["hits"]["hits"]]
    by_id = {
        str(u.id): u for u in User.objects.filter(id__in=ids).select_related("profile") if is_searchable_member(u)
    }
    return [by_id[i] for i in ids if i in by_id][:limit]


def search_users(query, limit=5):
    """Searchable members matching ``query`` (names, usernames, typos). Returns (users, engine)."""
    if enabled():
        try:
            return _es_users(query, limit), "elasticsearch"
        except Exception:  # noqa: BLE001
            log.warning("Elasticsearch user search failed; falling back to the database", exc_info=True)
    return _db_users(query, limit), "database"

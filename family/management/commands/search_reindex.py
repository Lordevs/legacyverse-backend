from django.core.management.base import BaseCommand, CommandError

from blog import search as blog_search
from family import search


class Command(BaseCommand):
    help = "Rebuild the Elasticsearch index of members and unlinked tree people from the database."

    def add_arguments(self, parser):
        parser.add_argument("--keep", action="store_true", help="Update documents in place instead of recreating the index.")

    def handle(self, *args, **opts):
        if not search.enabled():
            raise CommandError("ELASTICSEARCH_URL is not set.")
        try:
            members, people = search.reindex_all(recreate=not opts["keep"])
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"Could not reach Elasticsearch: {exc}") from exc
        self.stdout.write(self.style.SUCCESS(f"Indexed {members} members and {people} people without an account."))
        try:
            posts = blog_search.reindex_all(recreate=not opts["keep"])
        except Exception as exc:  # noqa: BLE001
            raise CommandError(f"Could not index posts: {exc}") from exc
        self.stdout.write(self.style.SUCCESS(f"Indexed {posts} public posts."))

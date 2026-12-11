"""Seed many varied accounts to try member search by hand. Safe to re-run; ``--purge`` removes them."""
import itertools

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from family.services import ensure_person

User = get_user_model()
DOMAIN = "seed.legacyverse.test"
PASSWORD = "Seed-pass-123!"

FIRST = ["Ali", "Omar", "Sara", "Ahmed", "Ahmad", "Muhammad", "Mohammed", "Fatima", "Fatimah", "Aisha", "Ayesha",
         "Zainab", "Hassan", "Hussain", "Bilal", "Usman", "John", "Jane", "Maria", "José", "Chloé", "Anne-Marie"]
LAST = ["Khan", "Raza", "Noor", "Smith", "Smithson", "García", "O'Brien", "Dubois", "Malik", "Sheikh"]
SPECIAL = [
    ("Zainab", "zainab@" + DOMAIN, {}),
    ("Abdul Rahman Bin Abdullah Al Farsi", "long.name@" + DOMAIN, {}),
    ("Twin Name", "twin1@" + DOMAIN, {}),
    ("Twin Name", "twin2@" + DOMAIN, {}),
    ("UPPER CASE", "upper@" + DOMAIN, {}),
    ("Hidden Invited", "invited@" + DOMAIN, {"is_invited": True}),
    ("Hidden Deceased", "deceased@" + DOMAIN, {"is_deceased": True}),
    ("Hidden Inactive", "inactive@" + DOMAIN, {"is_active": False}),
]


class Command(BaseCommand):
    help = "Create ~200 test accounts for trying member search (emails @" + DOMAIN + ")."

    def add_arguments(self, parser):
        parser.add_argument("--purge", action="store_true", help="Delete the seeded accounts and their tree people.")
        parser.add_argument("--with-trees", type=int, default=20, help="How many accounts get an (empty) tree person.")

    def handle(self, *args, **opts):
        if opts["purge"]:
            deleted, _ = User.objects.filter(email__endswith="@" + DOMAIN).delete()
            self.stdout.write(f"Deleted {deleted} rows.")
            return
        rows = [(f"{f} {l}", f"{f}.{l}@{DOMAIN}".lower().replace("'", "").replace(" ", ""), {})
                for f, l in itertools.product(FIRST, LAST)]
        rows += SPECIAL
        created = 0
        for i, (name, email, extra) in enumerate(rows):
            user, new = User.objects.get_or_create(email=email, defaults={"fullname": name, **extra})
            if new:
                user.set_password(PASSWORD)
                user.save()
                created += 1
            if i < opts["with_trees"] and not extra:
                ensure_person(user)  # linked to a tree person; the rest have an account but no person yet
        self.stdout.write(self.style.SUCCESS(f"{created} new, {len(rows)} total seeded. Password: {PASSWORD}"))
